"""commit_graph.py — one commit's symbol, call and import graph (ADR-067).

Parsed from git objects with no checkout. Nothing is chunked or embedded. A commit's graph
lives in ``<git common dir>/code-index-commits/<full sha>/``: beside the shared index, never
in it. Every path and database is passed in, and ``MCPServer`` is not imported, so a shared
server (ADR-064) can call this for any repo and the JSON program can call it with no server.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from importlib import metadata

import config
from ast_chunker import parse_file
from call_resolver import resolve_call_edges
from change_scan import SPECIFIER_RE, check_ref_shape, last_part
from db import EDGE_CONFIDENCE_FLOOR, CodeDB
from import_resolver import ImportResolver, resolve_python_imports
from index_location import git_common_dir
from scan_policy import PROJECT_EXTS, scan_policy
from source import GitCommitSource, GitError, resolve_ref
from source import _git as git_output

STORE_DIRNAME = "code-index-commits"
MARKER = "commit-graph.json"     # only a directory holding this is ever removed
KEEP = 5
_FEATURE = "code-indexer commit graph (ADR-067)"
_STALE_BUILD_S = 24 * 3600       # an unfinished build this old was killed

# What a stored graph depends on, besides the scan settings; the adapters' own imports too.
_CODE = ("adapters", "ast_chunker.py", "call_resolver.py", "category_tagger.py",
         "change_scan.py", "commit_graph.py", "db.py", "import_resolver.py", "scan_policy.py",
         "source.py", "type_resolver.py")
_GRAMMARS = ("tree-sitter", "tree-sitter-python", "tree-sitter-typescript",
             "tree-sitter-javascript", "tree-sitter-c-sharp", "tree-sitter-cpp")

_WEB_EXTS = ImportResolver.EXTENSIONS + (".mjs", ".cjs")
_C_EXTS = (".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl")
_INCLUDE_RE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*"([^"\n]+)"', re.MULTILINE)


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def repo_top(path: str) -> str:
    """The top folder of the git checkout holding ``path``."""
    try:
        out = git_output(path, "rev-parse", "--show-toplevel")
    except GitError as exc:
        raise ValueError(f"{path} is not inside a git checkout ({exc})") from exc
    return os.path.normpath(out.decode("utf-8", errors="replace").strip())


def resolve_commit(repo_path: str, ref: str) -> str:
    """The full SHA of the commit ``ref`` names. ValueError if it names none."""
    ref = check_ref_shape(ref)
    try:
        return resolve_ref(repo_path, ref)
    except GitError as exc:
        raise ValueError(f"ref {ref!r} does not name a commit in this repository "
                         "(fetch it first?)") from exc


def store_dir(repo_path: str) -> str:
    common = git_common_dir(repo_path)
    if common is None:
        raise ValueError(f"{repo_path} is not inside a git repository")
    return os.path.join(common, STORE_DIRNAME)


def fingerprint(repo_path: str) -> str:
    """Changes when the parsing code, a grammar or the scan settings do."""
    h = hashlib.sha256()
    here = os.path.dirname(os.path.abspath(__file__))
    files: list[str] = []
    for name in _CODE:
        path = os.path.join(here, name)
        if os.path.isdir(path):
            files += [os.path.join(path, f) for f in os.listdir(path) if f.endswith(".py")]
        else:
            files.append(path)
    for path in sorted(files):
        with open(path, "rb") as fh:
            h.update(os.path.basename(path).encode() + fh.read().replace(b"\r\n", b"\n"))
    for package in _GRAMMARS:
        try:
            version = metadata.version(package)
        except metadata.PackageNotFoundError:
            version = "?"
        h.update(f"{package}={version};".encode())
    policy = scan_policy(repo_path)
    h.update(json.dumps([sorted(policy.ignore_dirs), sorted(policy.ignore_root_dirs),
                         sorted(policy.extensions), sorted(policy.ignore_files),
                         policy.index_dir_name]).encode())
    return h.hexdigest()[:20]


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

def _write_marker(directory: str, data: dict) -> None:
    partial = os.path.join(directory, MARKER + ".tmp")
    with open(partial, "w", encoding="utf-8") as fh:
        json.dump({"feature": _FEATURE, **data}, fh)
    os.replace(partial, os.path.join(directory, MARKER))


def _read_marker(directory: str) -> dict | None:
    """The marker of a directory this feature made, else None."""
    try:
        with open(os.path.join(directory, MARKER), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("feature") == _FEATURE else None


def _usable(directory: str, sha: str, stamp: str) -> dict | None:
    marker = _read_marker(directory)
    if (marker and marker.get("state") == "complete" and marker.get("commit") == sha
            and marker.get("fingerprint") == stamp
            and os.path.isfile(os.path.join(directory, "graph.db"))):
        return marker
    return None


def _delete(directory: str) -> None:
    """Delete as much as can be, the marker last: what stays is still recognised."""
    try:
        for name in os.listdir(directory):
            if name != MARKER:
                path = os.path.join(directory, name)
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
        os.remove(os.path.join(directory, MARKER))
        os.rmdir(directory)
    except OSError:
        pass                      # the next prune tries again


def _remove(directory: str) -> bool:
    """Rename a directory away, then delete it, so a delete that fails part way never
    leaves a damaged entry under a commit's name. False when it is in use (Windows)."""
    trash = os.path.join(os.path.dirname(directory), f".trash-{uuid.uuid4().hex}")
    try:
        os.rename(directory, trash)
    except OSError:
        return False
    _delete(trash)
    return True


def prune(store: str, keep_sha: str, keep: int = KEEP) -> None:
    """Keep the ``keep`` most recently used graphs, ``keep_sha``'s always among them."""
    try:
        names = os.listdir(store)
    except OSError:
        return
    others: list[tuple[float, str]] = []
    for name in names:
        path = os.path.join(store, name)
        marker = _read_marker(path)
        if marker is None:
            continue              # not ours
        if name.startswith(".trash-"):
            _delete(path)
        elif name.startswith(".building-"):
            if time.time() - marker.get("started", 0) > _STALE_BUILD_S:
                _remove(path)
        elif name == marker.get("commit") and name != keep_sha:
            try:
                others.append((os.path.getmtime(os.path.join(path, MARKER)), path))
            except OSError:
                continue
    for _, path in sorted(others, reverse=True)[max(keep - 1, 0):]:
        _remove(path)


# ---------------------------------------------------------------------------
# The build
# ---------------------------------------------------------------------------

def _require_readable(name: str, ext: str, text: str) -> None:
    """Raise for input whose adapter would swallow the error and return nothing, so that
    `_build` reports the file. Each is read here the way its adapter reads it."""
    if name == "compile_commands.json":
        if not isinstance(json.loads(text), list):
            raise ValueError("not a JSON array of compile commands")
    elif ext == ".csproj":
        ET.fromstring(re.sub(r'\s+xmlns="[^"]+"', "", text))
    elif ext == ".l5x":
        ET.fromstring(text)


def _ingest(db: CodeDB, resolver: ImportResolver, rel: str, blob: str, text: str) -> None:
    """One file's symbols and edges, as `incremental_indexer` stores them, minus chunks."""
    name = rel.rsplit("/", 1)[-1]
    ext = os.path.splitext(rel)[1].lower()
    _require_readable(name, ext, text)
    if name == "compile_commands.json":
        from adapters.cpp_adapter import _CPP_PROJECT_RESOLVER
        db.upsert_file(rel, blob, [], _CPP_PROJECT_RESOLVER.parse(rel, text.encode("utf-8")).edges)
        return
    result = parse_file(rel, text)
    if ext in PROJECT_EXTS:
        db.upsert_file(rel, blob, [], result.edges)
        return
    for edge in result.edges:
        if edge.kind == "import":
            resolved = resolver.resolve(edge.target, rel)
            if resolved:
                edge.resolved_target = resolved
            if ext in ImportResolver.EXTENSIONS:
                edge.external = resolver.classify(edge.target, resolved)
    db.upsert_file(rel, blob, result.symbols, result.edges, {},
                   result.references, result.symbol_types)


def _resolve_specifier(resolver: ImportResolver, spec: str, rel: str) -> str | None:
    found = resolver.resolve(spec, rel)
    if found is None:
        stem, ext = os.path.splitext(spec)
        if ext.lower() in (".js", ".jsx", ".mjs", ".cjs"):   # ESM TypeScript: './a.js' is a.ts
            found = resolver.resolve(stem, rel)
    return found


def _resolve_include(spec: str, rel: str, files, by_name: dict) -> str | None:
    """The file ``#include "spec"`` in ``rel`` means: beside it, from the root, or the
    only file whose path ends with it."""
    spec = spec.replace("\\", "/")
    for candidate in (posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec)), spec):
        if candidate in files:
            return candidate
    hits = [p for p in by_name.get(spec.rsplit("/", 1)[-1], []) if p.endswith("/" + spec)]
    return hits[0] if len(hits) == 1 else None


def _build(repo_path: str, sha: str, stamp: str, directory: str, progress) -> dict:
    """Parse commit ``sha`` into ``directory``/graph.db and return its marker."""
    started = time.time()
    _write_marker(directory, {"state": "building", "commit": sha, "started": started})
    source = GitCommitSource(repo_path, sha)
    db = None
    try:
        files = source.list(quiet=True)
        progress(f"[commit-graph] parsing {len(files)} files at {sha[:10]} ...")
        db = CodeDB(os.path.join(directory, "graph.db"))
        resolver = ImportResolver(repo_path, source=source)
        by_name: dict[str, list[str]] = {}
        for rel in files:
            by_name.setdefault(rel.rsplit("/", 1)[-1], []).append(rel)
        links: set[tuple[str, str]] = set()     # (importing file, imported file)
        failed: list[dict] = []
        for rel, blob in sorted(files.items()):
            try:
                text = source.read(rel)
                _ingest(db, resolver, rel, blob, text)
                ext = os.path.splitext(rel)[1].lower()
                if ext in _WEB_EXTS:
                    links.update((rel, _resolve_specifier(resolver, m.group(2), rel))
                                 for m in SPECIFIER_RE.finditer(text))
                elif ext in _C_EXTS:
                    links.update((rel, _resolve_include(m.group(1), rel, files, by_name))
                                 for m in _INCLUDE_RE.finditer(text))
            except Exception as exc:            # reported, never dropped silently
                failed.append({"file": rel, "error": f"{type(exc).__name__}: {exc}"[:200]})
        resolve_python_imports(db)
        resolve_call_edges(db)
        links.update((s, resolved) for s, _, resolved in db.get_import_edges())
        with db._tx() as cur:
            cur.execute("CREATE TABLE module_links(source TEXT NOT NULL, target TEXT NOT NULL,"
                        " PRIMARY KEY(target, source))")
            cur.executemany("INSERT INTO module_links(source, target) VALUES(?, ?)",
                            [(s, t) for s, t in links if t in files and s != t])
        db.meta_set("last_indexed_commit", sha)
        db.meta_set("source", f"git:{sha}")
        db._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        if db is not None:
            db.close()
        source.close()
    marker = {"state": "complete", "commit": sha, "fingerprint": stamp, "started": started,
              "files": len(files), "failed": failed}
    _write_marker(directory, marker)
    return marker


# ---------------------------------------------------------------------------
# A commit's graph
# ---------------------------------------------------------------------------

class CommitGraph:
    """Exact-path, exact-FQN lookups in one commit's graph. Close it after use."""

    def __init__(self, repo_path: str, sha: str, directory: str, marker: dict,
                 *, built: bool, temporary: bool = False) -> None:
        self.repo_path = repo_path
        self.sha = sha
        self.directory = directory
        self.files: int = marker["files"]
        self.failed: list[dict] = marker["failed"]
        self.built = built                  # False: the stored graph was reused
        self.seconds = 0.0
        self._temporary = temporary         # could not be stored: removed on close
        self.db = CodeDB(os.path.join(directory, "graph.db"))
        self.source = GitCommitSource(repo_path, sha)

    def close(self) -> None:
        self.db.close()
        self.source.close()
        if self._temporary:
            _remove(self.directory)

    def __enter__(self) -> "CommitGraph":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def find_file(self, file: str) -> str | None:
        """The path ``file`` names at this commit: an exact repo-relative (or absolute)
        path, else the one file whose path ends with it. None if no file does."""
        p = (file or "").strip().replace("\\", "/")
        top = self.repo_path.replace("\\", "/").rstrip("/")
        if p.lower().startswith(top.lower() + "/"):
            p = p[len(top) + 1:]
        while p.startswith("./"):
            p = p[2:]
        p = p.strip("/")
        if not p:
            raise ValueError("a file is required: a repo-relative path such as 'src/db.py'")
        if self.db.get_file_record(p):
            return p
        hits = self.db.find_file_paths(p)
        if len(hits) > 1:
            raise ValueError(f"'{file}' matches {len(hits)} files at commit {self.sha[:10]}; "
                             "pass one of:\n" + "".join(f"  {h}\n" for h in hits))
        return hits[0] if hits else None

    def symbols_named(self, path: str, name: str) -> list[dict]:
        """``path``'s symbols called ``name``: an exact ``Class.method``, else its last part."""
        locs = self.db.get_file_symbol_locations(path)
        exact = [loc for loc in locs if loc["fqn"].split("::", 1)[-1] == name]
        return exact or [loc for loc in locs if loc["name"] == last_part(name)]

    def importers(self, path: str) -> list[str]:
        """The files that import exactly ``path``."""
        rows = self.db._conn.execute(
            "SELECT source FROM module_links WHERE target = ? ORDER BY source", (path,))
        return [r[0] for r in rows]

    def callers(self, fqn: str) -> tuple[list, list]:
        """``(verified, unverified)`` direct callers of ``fqn`` (ADR-008 §5)."""
        verified, unverified = [], []
        for node in self.db.get_callers(fqn):
            (verified if node.confidence >= EDGE_CONFIDENCE_FLOOR else unverified).append(node)
        return (sorted(verified, key=lambda n: n.fqn), sorted(unverified, key=lambda n: n.fqn))


def _open_or_build(repo_path: str, sha: str, progress) -> CommitGraph:
    store = store_dir(repo_path)
    final = os.path.join(store, sha)
    stamp = fingerprint(repo_path)
    marker = _usable(final, sha, stamp)
    if marker is not None:
        try:
            os.utime(os.path.join(final, MARKER))      # most recently used: prune keeps it
            return CommitGraph(repo_path, sha, final, marker, built=False)
        except FileNotFoundError:
            pass                                        # pruned meanwhile: build it again
    os.makedirs(store, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix=f".building-{sha[:10]}-", dir=store)
    try:
        marker = _build(repo_path, sha, stamp, scratch, progress)
    except BaseException:
        _remove(scratch)
        raise
    current = _usable(final, sha, stamp)               # another build finished first
    if current is None:
        if _read_marker(final) is not None:
            _remove(final)                              # built by older code or settings
        try:
            os.rename(scratch, final)                   # complete, or not there at all
            return CommitGraph(repo_path, sha, final, marker, built=True)
        except OSError:
            current = _usable(final, sha, stamp)
    if current is None:                                 # the old one is in use
        return CommitGraph(repo_path, sha, scratch, marker, built=True, temporary=True)
    _remove(scratch)
    return CommitGraph(repo_path, sha, final, current, built=True)


def open_commit_graph(repo_path: str, ref: str, progress=_log) -> CommitGraph:
    """The graph of the commit ``ref`` names in the repo holding ``repo_path``, parsed now
    if none is stored. ValueError for a bad ref or a folder outside git."""
    top = repo_top(repo_path)
    sha = resolve_commit(top, ref)
    start = time.perf_counter()
    with config.bind_root(top):             # an adapter that reads config reads this repo's
        graph = _open_or_build(top, sha, progress)
    graph.seconds = time.perf_counter() - start
    prune(os.path.dirname(graph.directory), sha)
    return graph
