if __name__ != "MCPServer":
    # Every way of loading this file except `import MCPServer` hands over to the importable
    # module, before this file defines anything. The tool modules do `import MCPServer as srv`:
    # were this file to import them under another name, they would load a SECOND copy (its own
    # IndexState, _bound and _read_limiter, the loose state ADR-047 removed) and fail on the
    # half-built first. Two other names reach here:
    #   `__main__`     `python src/MCPServer.py`: serve, then exit.
    #   `__mp_main__`  a spawned multiprocessing child (the summarizer's ProcessPoolExecutor, on
    #                  Windows) re-runs the main script under this name. It must neither serve
    #                  nor exit, and the tool imports and _order_tools() at the bottom run only
    #                  for the real module, so it cannot hit a KeyError there.
    import MCPServer
    if __name__ == "__main__":
        MCPServer.main()
        raise SystemExit

import blas_threads  # noqa: F401 — B-062: before anything imports numpy or faiss
import contextlib
import contextvars
import functools
import os
import re
import sqlite3
import json
import threading
from dataclasses import dataclass, field
from typing import Annotated, Literal

import anyio
from mcp.server.fastmcp import FastMCP
from pydantic import Field

import config
import repo_context

# ---------------------------------------------------------------------------
# Index state (ADR-047)
# ---------------------------------------------------------------------------
# The loaded index is ONE immutable IndexState, swapped as a single reference
# under _reload_lock. Every tool call binds the state current at its entry
# (_bind_index) and reads only that one for the rest of the call, so a watchdog
# or ref-poller swap mid-call can't mix generations (#52): the call finishes
# against the state it started with, and the next call sees the new one.
_reload_lock = threading.Lock()

try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler
    _WATCHDOG_AVAILABLE = True
except ImportError:
    _WATCHDOG_AVAILABLE = False
from core import embed_tokenizer, DocumentStore  # noqa: F401 — embed_tokenizer: tests patch it here, the search tools read srv.embed_tokenizer
from hybrid_retriever import HybridRetriever, RetrievedChunk
from iterative_retriever import IterativeRetriever

def _server_instructions(repo_path: str | None = None) -> str:
    """What every connected agent is told about this index (ADR-038, B-053).

    Names the folder or the ref the index is built from, so an agent working on another
    branch or worktree knows which hits to distrust. Quotes no commit: a client reads
    this once, at connect, so a commit here goes stale while the session runs (ADR-056).
    Kept short: every session pays for it.
    """
    from index_location import git_ref
    repo_path = repo_path or config.current_root()      # ADR-064: the bound repo, else the cwd
    try:
        ref = git_ref(repo_path)
    except ValueError:
        ref = None
    # ADR-049 (B-021 point 3): when to reach for the index instead of Grep.
    routing = ("For how the rest of the codebase works, where a symbol is used, what writes a "
               "field, or blast radius, call `semantic_code_search`, `trace_data_flow`, "
               "`what_writes` or `analyze_blast_radius` before Grep; use Grep for exact "
               "strings. "
               # ADR-050 open question 2: answer from the symbol table before a full Read.
               "Call `get_file_outline` before Reading a whole file, and `get_symbol_source` "
               "for one function (indexed version). ")
    if ref is not None:
        # ADR-042 §5: the index is a commit, read from git, not any folder.
        from index_location import alias_warnings, ref_display
        try:
            warned = alias_warnings(repo_path, ref)     # B-068: a retired alias target
        except Exception:                               # advisory: never stops the server
            warned = []                                 # index_status reports the error
        alias = "".join(f"⚠️ WARNING: {w} " for w in warned)
        return (
            alias +
            f"This code index reflects {ref_display(repo_path, ref)}, read straight from git: not this "
            "folder's working tree, and not your branch. On a branch, pass `ref` to "
            "`semantic_code_search` or `investigate_architecture` instead of skipping the "
            "index: hits in files it changed are marked, and changed files with no hit are "
            f"listed. Read those at that ref, and any uncommitted edits. {routing}"
            f"It follows {ref} on its own when that ref moves; do not call "
            "`reindex` to pick up branch work. `index_status` reports the indexed commit "
            "and freshness."
        )
    return (
        f"This code index reflects ONE checkout: {repo_path}. "
        "It does not see edits in other branches or worktrees. On another branch, pass `ref` "
        "to `semantic_code_search` or `investigate_architecture` instead of skipping the "
        "index: hits in files it changed are marked, and changed files with no hit are "
        f"listed. Read those at that ref, and any uncommitted edits. {routing}"
        "Never call `reindex` from a git worktree made for separate or parallel work; it "
        "refuses there, and one server per index keeps it current on its own. "
        "`index_status` reports the indexed commit and freshness."
    )


# Initialize MCP Server
mcp = FastMCP("Local Codebase RAG", instructions=_server_instructions())

@dataclass(frozen=True, eq=False)
class IndexState:
    """One loaded generation of the index: everything a tool call reads.

    The retriever owns the only in-memory copy of the chunks (its DocumentStore)
    and of the FAISS indexes. The server used to load a second copy of both for
    its own scans and counts (#63).
    """
    retriever: "HybridRetriever"
    stamp: tuple                 # _faiss_stamp() taken before this state was loaded
    generation: int
    _iterative: list = field(default_factory=list, repr=False)
    _iterative_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def doc_store(self) -> "DocumentStore":
        return self.retriever._doc_store

    @property
    def db(self):                # the retriever's CodeDB
        return self.retriever._db

    @property
    def tiers(self) -> tuple:
        r = self.retriever
        return (r._tier1, r._tier2, r._tier3)

    def iterative(self) -> "IterativeRetriever":
        """The iterative retriever over this generation, built on first use."""
        with self._iterative_lock:
            if not self._iterative:
                self._iterative.append(IterativeRetriever(self.retriever, self.retriever._db))
            return self._iterative[0]


# Lazy: loaded on the first tool call, so the MCP handshake completes at once
# even when the FAISS indexes are large.
_state: IndexState | None = None
_generation = 0
_load_lock = threading.Lock()        # one initial load, even if two calls race to it
# The state a tool call bound at entry (ADR-047). Unset outside a tool call.
_bound: contextvars.ContextVar["IndexState | None"] = contextvars.ContextVar(
    "index_state", default=None)


class _DefaultSlot:
    """The stdio server's one repo: the module globals above, under the names a `RepoContext` has.

    ADR-064. `_slot()` hands back the bound repo's `RepoContext` in a shared server and this in
    stdio, so the state functions below are written once. Reading the globals at call time (not
    copying them) is what lets the tests that patch `MCPServer._state` keep patching it.
    """

    @property
    def state(self):
        return _state

    @state.setter
    def state(self, value):
        global _state
        _state = value

    @property
    def generation(self):
        return _generation

    @generation.setter
    def generation(self, value):
        global _generation
        _generation = value

    @property
    def load_lock(self):
        return _load_lock

    @property
    def reload_lock(self):
        return _reload_lock

    @property
    def reindex_lock(self):
        return _reindex_lock

    @property
    def read_limiter(self):
        return _read_limiter

    @read_limiter.setter
    def read_limiter(self, value):
        global _read_limiter
        _read_limiter = value

    @property
    def observers(self):
        return _observers


_DEFAULT_SLOT = _DefaultSlot()


def _slot():
    """The repo this call reads: the bound `RepoContext` (shared server), else the module globals."""
    return repo_context.current() or _DEFAULT_SLOT


def _repo_root() -> str:
    """The folder the index is of: the bound repo's root, else the working directory (stdio)."""
    return config.current_root()


def _index_dir() -> str:
    """The index directory of this call's repo: absolute when a repo is bound, else
    `incremental_indexer.INDEX_DIR` (read when called, as the tools always did)."""
    ctx = repo_context.current()
    if ctx is not None:
        return ctx.index_dir
    from incremental_indexer import INDEX_DIR
    return INDEX_DIR


def _faiss_stamp(index_dir: str | None = None) -> tuple:
    """(name, mtime_ns, size) of every saved FAISS index: changes whenever any process saves."""
    if index_dir is None:
        from index_location import index_dir as _index_dir   # ADR-042 §3
        index_dir = _index_dir()
    try:
        names = sorted(n for n in os.listdir(index_dir) if n.endswith(".faiss"))
    except OSError:
        return ()
    stamp = []
    for n in names:
        try:
            st = os.stat(os.path.join(index_dir, n))
        except OSError:
            continue
        stamp.append((n, st.st_mtime_ns, st.st_size))
    return tuple(stamp)


def _load_state() -> IndexState:
    """Build a new generation from disk (slow: reads FAISS files and SQLite)."""
    slot = _slot()
    stamp = _faiss_stamp()      # taken first: a save during the load triggers one more reload
    retriever = HybridRetriever()
    with slot.reload_lock:
        slot.generation += 1
        return IndexState(retriever=retriever, stamp=stamp, generation=slot.generation)


def _ensure_indexes() -> IndexState:
    """The current state, loading it on first use and reloading it when another
    process has saved since it was loaded."""
    slot = _slot()
    st = slot.state
    if st is None:
        with slot.load_lock:
            if slot.state is None:
                slot.state = _load_state()
            return slot.state
    # ADR-038 (B-033 fix 3): another process (the watching server, or a terminal
    # build) saved since this server loaded; serve the new vectors, not the old.
    if _faiss_stamp() != st.stamp:
        print("[MCP] The index was saved by another process; reloading.")
        _reload_indexes()
    return slot.state


def _index() -> IndexState:
    """The state this tool call is reading: the one bound at its entry, or, outside
    a tool call, the current one."""
    return _bound.get() or _ensure_indexes()


def _bind_index(fn):
    """Run ``fn`` against one IndexState from start to finish (ADR-047, #52).

    Binds the current state at entry unless the caller already bound one, so a
    tool that calls another tool reads the same generation.
    """
    @functools.wraps(fn)
    def bound(*args, **kwargs):
        if _bound.get() is not None:
            return fn(*args, **kwargs)
        token = _bound.set(_ensure_indexes())
        try:
            return fn(*args, **kwargs)
        finally:
            _bound.reset(token)
    return bound


# Read tools run one at a time, off the event loop (ADR-047, #53). One at a time,
# as they always have: they share one SQLite connection and a few lazily built
# caches. `reindex` is outside this limiter, so a long rebuild doesn't hold up
# searches, which keep reading the state they bound until the swap.
_read_limiter: "anyio.CapacityLimiter | None" = None


def _tool(*, reads_index: bool = True, **hints):
    """Register ``fn`` as an MCP tool that runs in a worker thread.

    FastMCP calls a plain ``def`` tool directly on the event loop, so one slow
    call stalled every other request on the server (#53). The registered tool is
    an ``async`` wrapper that runs the function in a thread. A tool that reads the
    index is bound to one IndexState and takes the read limiter; `reindex`
    (``reads_index=False``) does neither: it would only load the index it is
    about to rebuild, and a rebuild must not hold up searches. The module keeps
    the plain function, so the TUI and the tests still call it directly.

    ADR-049: ``readOnlyHint`` is ``reads_index``, so every read tool declares it
    without its author doing anything; a writer passes its other annotations
    (``destructiveHint=...``) as ``hints``. The wrapper redacts secrets from the
    returned text, so only what leaves the server is scrubbed: the plain
    function's output is unchanged. Every session pays for the listing (B-019),
    so the docstring is sent dedented, and without the ``{"result": string}``
    output schema FastMCP would generate for a ``-> str`` tool.
    """
    import inspect
    from mcp.types import ToolAnnotations
    from redact import redact
    if "readOnlyHint" in hints:
        raise TypeError("readOnlyHint is derived from reads_index")
    annotations = ToolAnnotations(readOnlyHint=reads_index, **hints)

    def register(fn):
        bound = _bind_index(fn) if reads_index else fn

        @functools.wraps(fn)
        async def run_in_thread(*args, **kwargs):
            call = functools.partial(bound, *args, **kwargs)
            if not reads_index:
                out = await anyio.to_thread.run_sync(call)
            else:
                slot = _slot()          # one limiter per repo: repo B's reads never queue behind A's
                if slot.read_limiter is None:
                    slot.read_limiter = anyio.CapacityLimiter(1)
                out = await anyio.to_thread.run_sync(call, limiter=slot.read_limiter)
            if not isinstance(out, str):
                return out
            if kwargs.get("format") == "json":
                # json.dumps escapes quotes as \", which the quoted-value patterns
                # (secret-assignment, aws-secret-key) need bare: redact the strings
                # inside, then re-encode.
                out = _json(_redact_leaves(json.loads(out), redact))
            return redact(out)

        mcp.tool(description=inspect.cleandoc(fn.__doc__ or ""), annotations=annotations,
                 structured_output=False)(run_in_thread)
        return bound
    return register

# ADR-060 (B-073): one `format` argument, described once, shared by every tool that takes
# it. Every connected session pays for each tool's schema (B-019), so keep this short.
OutputFormat = Annotated[Literal["text", "json"], Field(
    description='"text" (default) or "json": a JSON string for programs to parse.')]


def _check_format(format: str) -> None:
    """Refuse an unknown format on a direct call too (MCP clients are refused by the schema)."""
    if format not in ("text", "json"):
        raise ValueError(f'format must be "text" or "json", not {format!r}')


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _redact_leaves(obj, redact):
    """``obj`` with ``redact`` applied to every string in it, keys excepted."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, list):
        return [_redact_leaves(v, redact) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_leaves(v, redact) for k, v in obj.items()}
    return obj


def get_clean_scope(doc):
    """
    AST-Style Scope Recovery: converts anonymous_part_X to a navigable label.
    Tries three strategies in order:
      1. Named declaration (function/class/const/interface/type)
      2. Arrow-function or variable assignment
      3. Filename fallback — always navigable, never misleading
    """
    scope = doc.get('scope', 'Unknown')
    if "anonymous_part" in scope.lower():
        named_parent = re.search(
            r'(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function|class)\s+([a-zA-Z_$][\w$]*)'
            r'|(?:export\s+)?(?:const|let|var)\s+([a-zA-Z_$][\w$]*)\s*(?:=|:)'
            r'|(?:interface|type)\s+([a-zA-Z_$][\w$]*)',
            doc['text']
        )
        if named_parent:
            name = named_parent.group(1) or named_parent.group(2) or named_parent.group(3)
            return f"Near: {name}"
        file_name = doc['file'].replace('\\', '/').split('/')[-1]
        file_base = re.sub(r'\.[^.]+$', '', file_name)
        return f"In: {file_base}"
    return scope

# --- THE SECRET SAUCE: The Docstring ---
# Claude Code and Continue.dev read this exact string.
# We must explicitly tell Claude WHY this is better than its native `grep`.
_CHUNK_LINES_RE = re.compile(r"^Lines: (\d+)-(\d+)$", re.MULTILINE)
# ADR-063 (B-066 option 1). ``branch`` is ``(ref, changed paths)`` from
# _branch_changed_files, or None: every helper below does exactly what it did before
# when it is None, so a call without ``ref`` prints what it always printed.
_NO_HIT_LIST_MAX = 50        # changed files with no hit listed by path; the rest are counted


def _norm_path(path: str) -> str:
    """A chunk's file as the repo-relative POSIX path git and the index use."""
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _changed_mark(ref: str) -> str:
    return f"changed on `{ref}`: Read it at that ref"


def _is_changed(branch, file: str) -> bool:
    return branch is not None and _norm_path(file) in branch[1]


def _branch_line(branch) -> str:
    """One line saying what the branch check found, and so when the base is still good."""
    ref, changed = branch
    if not changed:
        return f"Branch `{ref}`: no file changed since the indexed code; the hits below are current for it."
    return (f"Branch `{ref}`: {len(changed)} file(s) changed since the indexed code; "
            "hits in them are marked.")


def _no_hit_files(branch, chunks) -> list[str]:
    """The changed files none of the retrieved chunks (kept or skipped) came from."""
    hit = {_norm_path(c.file) for c in chunks}
    return sorted(branch[1] - hit)


def _no_hit_lines(branch, chunks) -> list[str]:
    """The text form of _no_hit_files, one path per line; empty when there are none."""
    files = _no_hit_files(branch, chunks)
    if not files:
        return []
    lines = [f"[Note: {len(files)} file(s) changed on `{branch[0]}` have no hit here; "
             "Read them at that ref:]\n"]
    lines += [f"  - {p}\n" for p in files[:_NO_HIT_LIST_MAX]]
    if len(files) > _NO_HIT_LIST_MAX:
        lines.append(f"  … {len(files) - _NO_HIT_LIST_MAX} more\n")
    return lines


# ---------------------------------------------------------------------------
# investigate_architecture — Agentic high-level investigation tool
# ---------------------------------------------------------------------------

# The retriever belongs to the IndexState. Reranking is off by default (see
# [reranker].enabled in indexer.toml); HybridRetriever() reads that config.
def _get_hybrid_retriever() -> HybridRetriever:
    return _index().retriever


def _search(query: str, top_n: int = 10) -> list[RetrievedChunk]:
    """Shared retrieval surface (ADR-023 §1).

    Every retrieval-backed MCP tool routes candidate generation through the
    Retrieve-Traverse-Rerank pipeline instead of raw multi-tier FAISS search, so
    the resolved call graph + import-corroboration (ADR-021) and the honest
    Wave-0 ranking (ADR-007) reach every tool — not just investigate_architecture.
    Returns RTR ``RetrievedChunk``s (``.file/.scope/.tier/.text/.source/.corroborated``);
    tools keep their own formatting and post-filters. ``top_n`` widens the pool for
    scan-style tools that need breadth.
    """
    return _get_hybrid_retriever().retrieve(query, top_n=top_n)


# ---------------------------------------------------------------------------
# ADR-023 §3 — edge-aware verdict support (ADR-017 §7 three-state rule)
# ---------------------------------------------------------------------------

def _db():
    """The shared ``CodeDB`` behind the RTR pipeline — the verdict tools' direct
    edge-graph read for the candidate/resolved split (ADR-017 §7)."""
    return _index().db


def _resolve_symbol_fqns(symbol: str, anchor_file: str = "") -> list[str]:
    """Resolve a bare symbol name to FQN(s), optionally scoped to a file basename.

    FQNs are ``path::symbol`` (see ``db.search_symbols``). When ``anchor_file`` is
    given we keep only FQNs defined in a file with that basename, so callers of a
    same-named symbol in a *different* file don't leak into the verdict.
    """
    matches = [s.fqn for s in _db().search_symbols(symbol) if s.name == symbol]
    if anchor_file:
        base = anchor_file.lower().replace("\\", "/").split("/")[-1]
        scoped = [
            f for f in matches
            if f.split("::", 1)[0].lower().replace("\\", "/").split("/")[-1] == base
        ]
        if scoped:
            return scoped
    return matches


def _caller_evidence(symbol: str, anchor_file: str = "") -> tuple[list, list]:
    """Return ``(verified, candidate)`` caller ``CallGraphNode``s for ``symbol``.

    Callers reaching the symbol only through low-confidence (name-based /
    unresolved) edges are firewalled into the second list — the safe-direction
    rule (ADR-017 §7) keys on this split. Deduped by caller FQN; a caller verified
    through any confident edge is never also counted as candidate.

    ADR-008 §5: the split gates on ``CallGraphNode.confidence`` (the ``MAX``
    effective confidence over reaching edges) against ``EDGE_CONFIDENCE_FLOOR``,
    not the coarse boolean. Under the derived mapping this is identical to the old
    ``node.candidate`` split, but a producer-graded candidate edge at/above the
    floor now correctly reads as verified.
    """
    from db import EDGE_CONFIDENCE_FLOOR
    db = _db()
    verified: dict[str, object] = {}
    candidate: dict[str, object] = {}
    for fqn in _resolve_symbol_fqns(symbol, anchor_file):
        for node in db.get_callers(fqn):
            below_floor = getattr(node, "confidence", 1.0) < EDGE_CONFIDENCE_FLOOR
            (candidate if below_floor else verified)[node.fqn] = node
    for f in list(candidate):        # a confident sighting wins over a candidate one
        if f in verified:
            del candidate[f]
    return list(verified.values()), list(candidate.values())


# ---------------------------------------------------------------------------
# Import relationships for analyze_blast_radius / find_dead_code (B-037)
# ---------------------------------------------------------------------------

# Extensions a module specifier may carry that are not part of the module's name.
_MODULE_EXTS = {
    ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".gs",
    ".py", ".pyi", ".cs", ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp",
}

# A quoted module specifier after `from`, `import`, `require(` or `import(`: the forms
# the JS/TS adapter does not turn into IMPORTS edges (it records `import ... from` only).
# Negated classes keep one match inside one string on one line. The pattern it replaces,
# `(import|require).*?['"].*?NAME.*?['"]` with DOTALL, backtracked across the whole file
# whenever a file did not import NAME: ~20 s for a 150K-char file, 10-20 min per call.
_SPECIFIER_RE = re.compile(r"""\b(?:from|import|require)\s*\(?\s*(['"])([^'"\r\n]+)\1""")


def _module_stem(spec: str) -> str:
    """The name a module specifier or file path refers to, for matching one to the other.

    './lib/foo.js' → 'foo', '@/lib/bar/index' → 'bar', 'pkg.mod' (Python) → 'mod',
    'src/scan_policy.py' → 'scan_policy'. Lower-cased. Matching whole names means
    './foobar' no longer counts as importing 'foo', as the old substring test did.
    """
    s = spec.strip().replace("\\", "/").rstrip("/").lower()
    last = s.rsplit("/", 1)[-1]
    root, ext = os.path.splitext(last)
    if ext in _MODULE_EXTS:
        last = root
    elif "/" not in s:
        last = last.rsplit(".", 1)[-1]      # dotted Python path: pkg.mod, .mod → mod
    if last == "index" and "/" in s:
        return _module_stem(s.rsplit("/", 1)[0])
    return last


def _texts_by_file() -> dict[str, str]:
    """Every indexed file's chunk text, joined, in one pass over the doc store."""
    parts: dict[str, list[str]] = {}
    for d in _index().doc_store.docs.values():
        parts.setdefault(d['file'], []).append(d['text'])
    return {f: "\n".join(p) for f, p in parts.items()}


def _specifier_stems(text: str) -> set[str]:
    return {_module_stem(m.group(2)) for m in _SPECIFIER_RE.finditer(text)}


def _is_anchor_path(anchor_file: str, path: str) -> bool:
    """Whether ``path`` is the anchor file: same file name, compared whole.

    A substring test counted 'tests/test_scan_policy.py' as the anchor 'scan_policy.py',
    so blast radius listed that importer as the origin and find_dead_code skipped it.
    """
    def name(p: str) -> str:
        return p.lower().replace("\\", "/").split("/")[-1]
    return name(path) == name(anchor_file)


def _import_relations(anchor_file: str, texts: dict[str, str]) -> tuple[set[str], set[str]]:
    """``(importers, imported)`` for ``anchor_file``.

    ``importers`` are the files that import the anchor; ``imported`` holds the module
    stems the anchor itself imports. Both come from the graph's IMPORTS edges (every
    Python import, and ES imports) plus the quoted specifiers in the file text
    (``require()``, ``import()``, re-exports), so neither source's gaps decide alone.
    """
    anchor_stem = _module_stem(anchor_file)
    anchor_paths = {f for f in texts if _is_anchor_path(anchor_file, f)}

    importers: set[str] = set()
    imported: set[str] = set()
    for source, target, resolved in _db().get_import_edges():
        if _module_stem(resolved or target) == anchor_stem:
            importers.add(source)
        if source in anchor_paths:
            imported.add(_module_stem(resolved or target))
    for path, text in texts.items():
        stems = _specifier_stems(text)
        if path in anchor_paths:
            imported |= stems
        elif anchor_stem in stems:
            importers.add(path)
    return importers - anchor_paths, imported


# --- Layer classification (mirrors trace_data_flow logic) ---

_LAYER_RULES = [
    (lambda p, t: any(x in p for x in ["firebase/admin", "lib/admin"]),  "DATABASE"),
    (lambda p, t: "firebase/functions" in p or "functions/src" in p,     "CLOUD_FUNCTION"),
    (lambda p, t: "'use client'" in t or (p.endswith(".tsx") and "use client" in t), "CLIENT_COMPONENT"),
    (lambda p, t: "app/" in p and p.endswith("page.tsx") and "'use client'" not in t, "SERVER_COMPONENT"),
    (lambda p, t: any(x in p for x in ["lib/", "types/", "models/"]),    "CORE_LIB"),
]


def _detect_layer(file_path: str, text: str) -> str:
    norm = file_path.lower().replace("\\", "/")
    for test, label in _LAYER_RULES:
        if test(norm, text):
            return label
    return "UTILITY"


# --- Relationship-type classifier for <evidence type="..."> ---

# --- Architectural risk detectors ---

# ---------------------------------------------------------------------------
# H6 — externalized risk rules
# ---------------------------------------------------------------------------

def _require_built_index(tool: str) -> str:
    """The index directory, or raise so the client sees ``isError`` (ADR-053 §4).

    A built index has ``last_verified_at`` (ADR-025 §4). The empty ``graph.db`` that
    binding the index at a tool's entry creates (ADR-047) does not count.
    """
    INDEX_DIR = _index_dir()
    if not _index_built(INDEX_DIR):
        raise RuntimeError(
            f"{tool}: no index has been built in {INDEX_DIR}. Run `reindex` first, then "
            f"call this tool again.")
    return INDEX_DIR


# ---------------------------------------------------------------------------
# File watchdog — auto-reindex on source changes
# ---------------------------------------------------------------------------

# ADR-036: one run_incremental at a time in this process. The watchdog and the
# reindex tool both take it, so a save during a running reindex waits for that
# run to finish instead of starting a second one beside it (B-032). Other
# processes on the same index are B-033.
_reindex_lock = threading.Lock()


# ---------------------------------------------------------------------------
# ADR-050 — answers straight from the symbol table: a file's outline, one
# symbol's source, the symbols a diff touched. No retrieval and no model.
# ---------------------------------------------------------------------------

_GIT_TIMEOUT = 30            # seconds, for every git call changed_symbols makes
def _index_source(db) -> tuple[str, str | None]:
    """(``index_meta.source``, the indexed commit): what the index was built from."""
    return db.meta_get("source") or "worktree", db.meta_get("last_indexed_commit")


def _git_run(*args: str) -> str:
    """``git <args>`` in the repo; its stdout. Raises RuntimeError with git's own message."""
    import subprocess
    try:
        done = subprocess.run(
            ["git", *args], cwd=_repo_root(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=_GIT_TIMEOUT,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("git is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git {args[0]} timed out after {_GIT_TIMEOUT} s") from exc
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.strip() or f'exit {done.returncode}'}")
    return done.stdout


_UNSAFE_REF_RE = re.compile(r"[\s\x00-\x1f\x7f]")


def _check_ref_shape(ref: str) -> str:
    """``ref`` stripped; refuses an empty, option-like or malformed one before git sees it."""
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("ref is required: a branch, tag or commit such as 'main'")
    if ref.startswith("-") or _UNSAFE_REF_RE.search(ref) or len(ref) > 256:
        raise ValueError(f"ref {ref!r} is not a git ref (refs cannot start with '-' or "
                         "contain whitespace or control characters)")
    return ref


def _verify_ref(ref: str) -> str:
    """The commit ``ref`` names, after _check_ref_shape."""
    ref = _check_ref_shape(ref)
    try:
        return _git_run("rev-parse", "--verify", "--quiet", "--end-of-options",
                        f"{ref}^{{commit}}").strip()
    except RuntimeError as exc:
        raise ValueError(f"ref {ref!r} does not name a commit in this repository "
                         "(fetch it first?)") from exc


def _branch_changed_files(ref: str) -> tuple[str, frozenset[str]]:
    """``(ref, the files it changed since it left the indexed code)``: ADR-063, B-066 option 1.

    That is ``git diff --name-only <index commit>...<ref>``: from the merge base of the two
    to ``ref``. ``ref`` is checked and verified before any other git call; a bad or unknown
    one raises. The index commit is chosen as ``changed_symbols`` chooses its side: in git
    mode the recorded ``last_indexed_commit`` (none recorded raises, and git mode never falls
    back to the folder's ``HEAD``, ADR-056); in worktree mode the folder's ``HEAD``.
    Paths are repo-relative POSIX, as the index stores them. ``--no-renames`` lists a file
    renamed away under its old path too, since the index may still hold hits in it.
    """
    ref = _check_ref_shape(ref)
    tip = _verify_ref(ref)
    label, commit = _index_source(_db())
    if label.startswith("git:"):
        if not commit:
            raise RuntimeError(f"This index reads {label} but records no last_indexed_commit.")
        index_commit = commit
    else:
        try:
            index_commit = _git_run("rev-parse", "--verify", "HEAD").strip()
        except RuntimeError as exc:
            raise RuntimeError("This folder has no commit yet, so there is nothing to compare "
                               f"{ref!r} against.") from exc
    try:
        base = _git_run("merge-base", tip, index_commit).strip() or index_commit
    except RuntimeError:
        base = index_commit                     # unrelated histories: everything that differs
    out = _git_run("-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", "-z",
                   "--no-ext-diff", "--relative", base, tip, "--")
    return ref, frozenset(_norm_path(p) for p in out.split("\0") if p)


def _reload_indexes() -> None:
    """Hot-swap the index after a reindex run, or a save by another process.

    The new IndexState is built outside the lock, so the slow load doesn't block
    anything, then swapped in as one reference. A call already running keeps the
    state it bound at entry (ADR-047); the old state is freed when the last such
    call returns.
    """
    slot = _slot()
    new = _load_state()
    with slot.reload_lock:
        slot.state = new


class _ReindexDebouncer:
    """
    Collapses a burst of rapid file-change events into a single reindex call.

    A formatter run, a git checkout, or a multi-file save can fire dozens of
    events in under a second.  Without debouncing each event would spawn a
    separate run_incremental() invocation that races the previous one for the
    SQLite lock.  Instead, every incoming event resets a timer; the reindex
    fires only after `delay` seconds of silence.

    The timer only collapses a burst. An event that arrives while a reindex is
    running starts a new timer, so the run itself takes `_reindex_lock`: the
    follow-up waits for the one in flight (ADR-036). At most one run waits;
    later events fold into it, since it reads the disk only once it starts.
    """

    def __init__(self, delay: float = 3.0, ctx=None) -> None:
        self._ctx    = ctx      # ADR-064: the repo a shared server's debouncer works for
        self._delay  = delay
        self._timer: threading.Timer | None = None
        self._lock   = threading.Lock()
        self._queued = False    # a fired run is waiting for _reindex_lock

    def schedule(self, delay: float | None = None) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self._delay if delay is None else delay, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self) -> None:
        # A timer thread inherits no context: a shared server's debouncer binds its own repo.
        with (repo_context.bind(self._ctx) if self._ctx is not None else contextlib.nullcontext()):
            self._fire_bound()

    def _fire_bound(self) -> None:
        with self._lock:
            self._timer = None
            if self._queued:
                return          # the queued run scans the disk when it starts, so it sees this change too
            self._queued = True
        try:
            from datetime import datetime  # B-049: stamp the watchdog's start/complete lines
            from index_lock import WRITE_LOCK, describe_holder, holder, try_acquire
            INDEX_DIR = _index_dir()
            with _slot().reindex_lock:
                with self._lock:
                    self._queued = False    # from here on, a new change needs a new run
                # ADR-038 (B-033): a first build is an hour of GPU work nobody sees
                # from inside a server. Only a finished build is kept current here.
                if not _index_built(INDEX_DIR):
                    print("[Watchdog] No finished index here yet; skipped. Build it once "
                          "with `code-indexer` from a terminal.")
                    return
                if self._ctx is not None:
                    # ADR-064: a shared server runs the write in a child whose working directory
                    # is this repo (it takes write.lock itself, so this process must not hold it).
                    import repo_writer
                    print(f"\n[{datetime.now():%H:%M:%S}] [Watchdog] Change detected — "
                          f"running incremental reindex...")
                    code, text = repo_writer.run_writer(self._ctx.root, ["incremental"])
                    if code == repo_writer.BUSY:
                        print(f"[Watchdog] Another process is writing this index ({text}); "
                              f"retrying in {_BUSY_RETRY_S:.0f} s.")
                        self.schedule(_BUSY_RETRY_S)
                        return
                    if text:
                        print(text)
                    if code != 0:
                        raise RuntimeError(f"the reindex process exited {code}")
                    _reload_indexes()
                else:
                    from incremental_indexer import run_incremental
                    lock = try_acquire(INDEX_DIR, WRITE_LOCK, "watchdog")
                    if lock is None:
                        print(f"[Watchdog] Another process is writing this index "
                              f"({describe_holder(holder(INDEX_DIR, WRITE_LOCK) or {})}); "
                              f"retrying in {_BUSY_RETRY_S:.0f} s.")
                        self.schedule(_BUSY_RETRY_S)
                        return
                    with lock:
                        print(f"\n[{datetime.now():%H:%M:%S}] [Watchdog] Change detected — "
                              f"running incremental reindex...")
                        run_incremental(interactive=False)   # ADR-026 §5 — nobody is watching
                        _reload_indexes()
            print(f"[{datetime.now():%H:%M:%S}] [Watchdog] Reindex complete — "
                  f"in-memory indexes reloaded.\n")
        except Exception as exc:
            print(f"[Watchdog] Reindex failed: {exc}\n")


# ADR-038: how long a watchdog waits before retrying when another process is writing.
_BUSY_RETRY_S = 60.0
# ADR-038: how often a server without the watch lock checks whether it has freed up.
_WATCH_RETRY_S = 60.0


def _index_built(index_dir: str) -> bool:
    """True once a build has finished here: index_meta has last_verified_at (ADR-025 §4)."""
    db_path = os.path.abspath(os.path.join(index_dir, "graph.db"))
    if not os.path.exists(db_path):
        return False
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute(
                "SELECT value FROM index_meta WHERE key = 'last_verified_at'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return bool(row and row[0])


if _WATCHDOG_AVAILABLE:
    class _CodeChangeHandler(FileSystemEventHandler):
        """
        Filters OS filesystem events down to indexable source files, then
        schedules a debounced reindex.

        Shares the inclusion/exclusion decision with
        `incremental_indexer.scan_disk()` by calling the same `scan_policy` export
        (ADR-026 §2). It used to re-implement that logic by hand from the raw
        constants, which is a rule that can drift — and had.

        Handles created, modified, deleted, and moved (rename) events.
        """

        def __init__(self, debouncer: _ReindexDebouncer, repo_root: str) -> None:
            self._debouncer  = debouncer
            self._repo_root  = repo_root.replace("\\", "/")

        def _is_relevant(self, path: str) -> bool:
            from scan_policy import scan_policy
            try:
                rel = os.path.relpath(path, self._repo_root).replace("\\", "/")
            except ValueError:
                return False  # different drive — can't be under repo root
            if rel.startswith("../"):
                return False  # outside the repo root entirely
            return scan_policy(self._repo_root).is_scannable(rel)

        def _maybe_schedule(self, path: str) -> None:
            if self._is_relevant(path):
                self._debouncer.schedule()

        def on_created(self, event):
            if not event.is_directory:
                self._maybe_schedule(event.src_path)

        def on_modified(self, event):
            if not event.is_directory:
                self._maybe_schedule(event.src_path)

        def on_deleted(self, event):
            if not event.is_directory:
                self._maybe_schedule(event.src_path)

        def on_moved(self, event):
            if not event.is_directory:
                # Fire if either endpoint is relevant (rename into/out-of scope)
                if self._is_relevant(event.src_path) or self._is_relevant(event.dest_path):
                    self._debouncer.schedule()


def start_watchdog(repo_path: str | None = None, debounce_seconds: float = 3.0):
    """
    Start a background file watcher that triggers an incremental reindex
    whenever an indexable source file changes.

    Uses ReadDirectoryChangesW on Windows (zero CPU overhead — kernel pushes
    events; the process does not poll).

    Returns the running Observer, or None if watchdog is not installed.
    """
    if not _WATCHDOG_AVAILABLE:
        print("[Watchdog] 'watchdog' package not found — auto-reindex disabled.")
        print("           pip install watchdog")
        return None

    if repo_path is None:
        repo_path = _repo_root()

    # ADR-038 (B-053): no watchdog in a worktree made for parallel work.
    from index_lock import WATCH_LOCK, describe_holder, holder, try_acquire, worktree_refusal
    refusal = worktree_refusal(repo_path)
    if refusal:
        print(f"[Watchdog] Off: {refusal}")
        return None

    # ADR-038: one watchdog per index. The others serve the read tools, and one of
    # them takes over when the watching server exits (the OS frees its lock).
    from index_location import index_dir as _index_dir
    index_dir = os.path.join(repo_path, _index_dir())    # absolute in git mode (ADR-042 §3)
    watch_lock = try_acquire(index_dir, WATCH_LOCK, "watchdog")
    if watch_lock is None:
        print(f"[Watchdog] Standby — another server watches this index "
              f"({describe_holder(holder(index_dir, WATCH_LOCK) or {})}); "
              f"checking again every {_WATCH_RETRY_S:.0f} s.")
        _retry_watch(repo_path, debounce_seconds, index_dir)
        return None

    return _start_observer(repo_path, debounce_seconds, watch_lock)


def _retry_watch(repo_path: str, debounce_seconds: float, index_dir: str) -> None:
    """Try for the watch lock again in _WATCH_RETRY_S, until this server gets it."""
    from index_lock import WATCH_LOCK, try_acquire

    def _attempt() -> None:
        lock = try_acquire(index_dir, WATCH_LOCK, "watchdog")
        if lock is None:
            _retry_watch(repo_path, debounce_seconds, index_dir)
            return
        print("[Watchdog] The watching server exited; this one takes over.")
        _start_observer(repo_path, debounce_seconds, lock)

    ctx = repo_context.current()

    def _attempt_as_repo() -> None:
        # A timer thread inherits no context: bind the repo this retry was started for.
        with (repo_context.bind(ctx) if ctx is not None else contextlib.nullcontext()):
            _attempt()

    timer = threading.Timer(_WATCH_RETRY_S, _attempt_as_repo)
    timer.daemon = True
    timer.start()


_observers: list = []   # observers started after startup, kept alive with their locks


def _start_observer(repo_path: str, debounce_seconds: float, watch_lock):
    from index_location import git_ref
    ref = git_ref(repo_path)
    if ref is not None:
        return _start_ref_poller(repo_path, ref, watch_lock)
    ctx       = repo_context.current()      # None in stdio; a shared server's repo otherwise
    debouncer = _ReindexDebouncer(delay=debounce_seconds, ctx=ctx)
    handler   = _CodeChangeHandler(debouncer, repo_path)
    observer  = Observer()
    observer.schedule(handler, repo_path, recursive=True)
    observer.daemon = True
    observer.start()
    _slot().observers.append((observer, watch_lock))   # the lock is held for the life of the process
    print(f"[Watchdog] Active — watching '{repo_path}' (debounce={debounce_seconds}s)")
    return observer


class _RefPoller:
    """Git mode's watchdog (ADR-042 §4): follow a ref instead of watching files.

    Every ``interval`` seconds, resolve the ref (a local ``git rev-parse``, about
    10 ms) and compare it with the commit the index was built from. When it moved,
    the debouncer runs the usual incremental reindex, under the same locks and the
    same "only a finished index" rule as the file watcher. Nothing touches the
    network: the index follows the ref once anything on the machine fetches.
    """

    def __init__(self, repo_path: str, ref: str, interval: float,
                 debouncer: "_ReindexDebouncer", ctx=None) -> None:
        self.ctx = ctx          # ADR-064: the repo a shared server's poller works for
        self.repo_path = repo_path
        self.ref = ref
        self.interval = interval
        self.debouncer = debouncer
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="ref-poller", daemon=True)

    def indexed_commit(self) -> str | None:
        db_path = os.path.abspath(os.path.join(
            self.ctx.index_dir if self.ctx is not None else _index_dir(), "graph.db"))
        if not os.path.exists(db_path):
            return None
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            try:
                row = con.execute("SELECT value FROM index_meta "
                                  "WHERE key = 'last_indexed_commit'").fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            return None
        return row[0] if row else None

    def check(self) -> bool:
        """Schedule a reindex if the ref moved. True if one was scheduled."""
        from source import GitError, resolve_ref
        try:
            current = resolve_ref(self.repo_path, self.ref)
        except GitError:
            return False            # the ref is gone for now (mid-fetch); look again later
        if current == self.indexed_commit():
            return False
        print(f"[Watchdog] {self.ref} moved to {current[:10]}; reindexing.")
        self.debouncer.schedule(0.0)
        return True

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.check()
            except Exception as exc:        # never let the poller die quietly
                print(f"[Watchdog] ref check failed: {exc}")

    def start(self) -> "_RefPoller":
        self.thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()


def _start_ref_poller(repo_path: str, ref: str, watch_lock):
    from config import index_ref_poll_s
    ctx = repo_context.current()
    poller = _RefPoller(repo_path, ref, index_ref_poll_s(), _ReindexDebouncer(delay=0.0, ctx=ctx),
                        ctx=ctx)
    poller.start()
    _slot().observers.append((poller, watch_lock))     # the lock is held for the life of the process
    from index_location import ref_display
    print(f"[Watchdog] Active — following {ref_display(repo_path, ref)} "
          f"(checked every {poller.interval:.0f} s)")
    return poller


def _utf8_stdio() -> None:
    """Make print() safe for the indexer's own output under an MCP client (ADR-036).

    A client that launches this server over stdio on Windows gives it pipes, and a
    pipe's text encoding is the ANSI code page (cp1252), not UTF-8. The indexer's
    first line is a "━━" banner, so every watchdog reindex died on its first print
    with UnicodeEncodeError. The protocol is unaffected: it has its own UTF-8
    writer on a private copy of the pipe (see _claim_stdout). The body is shared with
    the code-indexer CLI (ADR-043).
    """
    from utf8_stdio import utf8_stdio
    utf8_stdio()


def _detach_stdin() -> None:
    """Keep the MCP stdin pipe away from every child process (ADR-036).

    On Windows a process started without handle inheritance still gets its
    parent's standard input handle. The MCP transport keeps a read pending on
    that pipe, and a spawned child that touches its stdin at startup waits
    behind that read forever. multiprocessing's bootstrap closes stdin, so the
    summarizer's worker (IsolatedChunkSummarizer) hung at startup: every
    watchdog reindex with summaries on stalled at "[summarize]", with the
    worker at 11 MB and no CPU. ADR-031's git calls hung the same way.

    The transport gets a private, non-inheritable copy of the pipe, and fd 0
    (and with it the process's standard input handle) becomes NUL. Children
    then inherit NUL, and nothing else in this process reads stdin.
    """
    import io
    import sys
    if os.name != "nt":
        return
    try:
        fd = os.dup(0)
    except OSError:
        return          # no stdin at all; nothing to protect
    nul = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nul, 0)     # the CRT also points STD_INPUT_HANDLE at NUL
    os.close(nul)
    sys.stdin = io.TextIOWrapper(io.BufferedReader(io.FileIO(fd, "rb")),
                                 encoding="utf-8", errors="replace")


def _claim_stdout():
    """Keep stdout for the protocol alone; everything else goes to stderr (B-039).

    The MCP spec says a stdio server must not write anything to stdout that is not
    a protocol message. The tools print progress, a watchdog reindex prints its
    whole log, and a child process (the summarizer's worker, git) inherits stdout.
    All of it reached the client as lines that are not JSON-RPC, and the Python
    client logged a validation error for each one.

    The protocol gets a private, non-inheritable copy of the pipe, and fd 1 (and
    with it the process's standard output handle) becomes stderr, the channel the
    spec gives servers for logging. print() and children then write there with no
    change to them. Returns the protocol's writer, or None to leave stdout alone.
    """
    import io
    import sys
    try:
        sys.stdout.flush()
        fd = os.dup(1)
        os.dup2(2, 1)
    except OSError:
        return None     # no usable stdout/stderr; let the transport use sys.stdout
    return io.TextIOWrapper(io.BufferedWriter(io.FileIO(fd, "wb")), encoding="utf-8")


async def _serve_stdio(protocol_out) -> None:
    """FastMCP.run_stdio_async, with the protocol written to ``protocol_out``."""
    import anyio
    from mcp.server.stdio import stdio_server
    stdout = anyio.wrap_file(protocol_out) if protocol_out is not None else None
    async with stdio_server(stdout=stdout) as (read_stream, write_stream):
        await mcp._mcp_server.run(
            read_stream, write_stream, mcp._mcp_server.create_initialization_options()
        )


def main(argv: list[str] | None = None) -> None:
    import sys
    args = sys.argv[1:] if argv is None else list(argv)
    if "--http" in args:
        # ADR-064: one shared server for every registered repo, over HTTP on 127.0.0.1.
        import shared_server
        raise SystemExit(shared_server.main([a for a in args if a != "--http"]))
    import anyio
    _utf8_stdio()
    _detach_stdin()
    protocol_out = _claim_stdout()
    start_watchdog()
    anyio.run(_serve_stdio, protocol_out)


# ---------------------------------------------------------------------------
# The tools (ADR-061)
# ---------------------------------------------------------------------------
# They live in mcp_tools/, one module per intent, and reach everything above through
# `import MCPServer as srv`, at call time. This block comes last, after every shared helper
# exists, and re-exports each tool and each moved helper that tests call, so M.<name> and the
# TUI's getattr(srv, tool_id) keep working. Never import a name FROM this module in mcp_tools/:
# tests patch names here, and a name bound at import no longer sees the patch.
if __name__ == "MCPServer":   # not for `__mp_main__`, a spawn child's copy of this file (see the top)
    from mcp_tools.search import (  # noqa: E402,F401
        semantic_code_search, find_similar_code, _pack_json, _pack_results,
    )
    from mcp_tools.impact import (  # noqa: E402,F401
        analyze_blast_radius, detect_pattern_violations,
    )
    from mcp_tools.tracing import (  # noqa: E402,F401
        trace_data_flow, investigate_architecture, _focused_snippet, _query_terms,
    )
    from mcp_tools.plc import (  # noqa: E402,F401
        what_writes,
    )
    from mcp_tools.discovery import (  # noqa: E402,F401
        find_test_coverage, find_dead_code, verify_candidate_edges, find_unabstracted_collection_reads, map_module_communities, _test_dir_relates,
    )
    from mcp_tools.maintenance import (  # noqa: E402,F401
        reindex, index_status, _freshness_target, _reindex, _restore_index, _snapshot_index,
    )
    from mcp_tools.lookup import (  # noqa: E402,F401
        get_file_outline, get_symbol_source, changed_symbols, _diff_hunks, _signature,
    )

# The tools register as their modules are imported, one module at a time, but tools/list has
# always been in this order, and the groups interleave in it (find_test_coverage sits between
# Tracing's tools and Maintenance's). Put the registry back in that order; a test pins it.
_TOOL_ORDER = (
    "semantic_code_search",
    "find_similar_code",
    "analyze_blast_radius",
    "detect_pattern_violations",
    "trace_data_flow",
    "investigate_architecture",
    "find_test_coverage",
    "reindex",
    "index_status",
    "find_dead_code",
    "verify_candidate_edges",
    "what_writes",
    "find_unabstracted_collection_reads",
    "map_module_communities",
    "get_file_outline",
    "get_symbol_source",
    "changed_symbols",
)


def _order_tools() -> None:
    registry = mcp._tool_manager._tools
    ordered = {name: registry[name] for name in _TOOL_ORDER}   # KeyError names a missing tool
    ordered.update((n, t) for n, t in registry.items() if n not in ordered)   # a later tool goes last
    registry.clear()
    registry.update(ordered)


if __name__ == "MCPServer":
    _order_tools()
