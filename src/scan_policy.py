"""scan_policy.py — the single decision point for "does the indexer look at this file?"

**Why this module exists (ADR-026 §2).** The scan gate has two consumers that must
never disagree:

- :func:`incremental_indexer.scan_disk` walks the tree and sees directory entries.
- ``MCPServer._CodeChangeHandler._is_relevant`` receives a bare path string on every
  filesystem event and never touches the disk.

Before this module the second re-implemented the first by hand, importing raw
constants inside a function body. A hand-mirrored rule is a rule that can drift, and
a *shared accessor* would not have been enough — that synchronizes values, not
behaviour. Both consumers now call the same predicate.

**Leaf placement is load-bearing, not cosmetic.** This module imports only ``os``,
``dataclasses``, ``fnmatch`` and ``config``. A policy helper living in ``incremental_indexer`` and
imported by ``config`` deadlocks at import time, and would surface only through the
server's function-local import path — the hardest possible place to see it.

**Cache semantics.** The resolved policy is cached per scan root, like
``core.py::_emb_cfg()``. Tests that write a temporary ``indexer.toml`` must call
:func:`reset` — and, if they also touch ``[summarization]`` or ``[embeddings]``,
``config.reset_config_cache()`` and ``core``'s own cache, which are separate.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import cached_property

from config import current_root, find_config_path, index_dir_setting, load_indexer_config

# ---------------------------------------------------------------------------
# Defaults — one home per knob (ADR-026 §8)
#
# These are the ONLY defaults for the scan gate. `indexer.toml`'s [ignore] block
# documents them; tests/test_config_drift.py enforces that the two agree.
# ---------------------------------------------------------------------------

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset({
    # JavaScript / TypeScript build and dependency output
    ".next", "node_modules", "dist", "build",
    "playwright-report", "test-results",

    # Python environments and caches (ADR-026 §3). Their absence is B-001: index any
    # Python repo with an in-tree virtualenv and the scan chunks, embeds and graphs
    # the whole of site-packages as if it were the user's code.
    #
    # Bare `env` is deliberately NOT here — `src/env/` is ordinary source in too many
    # projects. A virtualenv under any other name (`.venv-3.12`, a conda prefix) needs
    # one line of `extra_dirs`, which is exactly the escape hatch this ADR adds.
    "venv", ".venv", "site-packages", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".eggs", "htmlcov",

    # Editor, tooling and infrastructure state
    ".continue", ".claude", ".vs", ".vscode",
    "Modelfiles", ".github", ".firebase", ".idx", "genkit",

    # .NET build output (ADR-052 §2, B-063). `obj` is MSBuild's intermediate tree —
    # 38% of AcadeDesignTools' `.cs` files were generated `obj/` output. Bare `bin` is
    # NOT here: `bin/*.py` and `bin/*.js` are real scripts in Python and npm projects.
    # MSBuild writes `bin/<Configuration>/` or `bin/<Platform>/<Configuration>/`, so the
    # multi-segment entries below match only that (consecutive directory names, any depth).
    "obj", "bin/Debug", "bin/Release", "bin/x64", "bin/x86",
})

DEFAULT_IGNORE_ROOT_DIRS: frozenset[str] = frozenset({"functions"})

# Source extensions the scan chunks + embeds. C#/C++ have full Tier-A adapters
# (ADR-003; adapters/__init__.py registers .cs/.cpp/.cc/.cxx/.h/.hpp) and ADR-017 §1
# lists them as Tier A, so the gate has to admit them or the Tier-A claim is a
# statement about code that never runs.
DEFAULT_INDEXABLE_EXTS: frozenset[str] = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx",     # Tier-A: JS/TS/Python
    ".gs",                                    # Apps Script: the JS adapter (ADR-052 §1)
    ".cs",                                    # Tier-A: C#
    ".cpp", ".cc", ".cxx", ".h", ".hpp",      # Tier-A: C++ (.h routed to the C++ adapter)
    ".cshtml", ".razor",                      # Razor/Blazor: text only, no adapter (ADR-052 §3)
})

# File-name patterns never scanned, whatever the extension knob says (ADR-052 §4, B-018):
# files that typically hold credentials. `fnmatch` over the case-folded file name; a `!`
# pattern re-includes. Narrow on purpose — `*key*.json` would take `keyboard.json`, and
# `*credentials*` without `.json` would take `credentials.py`, which is ordinary source.
DEFAULT_IGNORE_FILES: frozenset[str] = frozenset({
    ".env", ".env.*", "!.env.example", "!.env.sample", "!.env.template",
    "*credentials*.json", "client_secret*.json",
    "*service[-_]account*.json", "serviceaccount*.json", "*firebase-adminsdk*.json",
    "*-" + "[0-9a-f]" * 12 + ".json",        # gcloud key download: <project>-<12 hex>.json
    "secrets.json",
    "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
})

# Project descriptor files: edges only, no chunking or embedding. Not operator knobs —
# these name a *capability* of the adapters, not a preference about a tree.
PROJECT_EXTS: frozenset[str] = frozenset({".csproj", ".sln"})
PROJECT_FILES: frozenset[str] = frozenset({"compile_commands.json"})

# Excluded regardless of configuration (ADR-026 §1). Not knobs: indexing `.git`
# means embedding packfiles, and indexing the index means the index contains itself.
#
# `.code-index` is the default index directory. ADR-042 wired `[indexer].index_dir`,
# so a policy also excludes the configured directory's name (`index_dir_name`).
ALWAYS_IGNORED_DIRS: frozenset[str] = frozenset({".git", ".code-index"})


def _fold(name: str) -> str:
    """Normalization applied to directory names on both sides of a comparison.

    Case-folded (ADR-026 §3). Matching used to be exact, so ``Dist/`` and
    ``Node_Modules/`` walked straight through a list containing ``dist`` and
    ``node_modules`` — on Windows and macOS, where those are the *same directory
    name*. It is a function so the normalization cannot be applied to one side of a
    comparison and not the other, which is the usual way this bug is written.
    """
    return name.casefold()


# ---------------------------------------------------------------------------
# Config resolution: extra_* extends, the bare key replaces
# ---------------------------------------------------------------------------

def _as_str_list(value: object, key: str) -> list[str]:
    """Validate a config value is a list of strings, or raise naming the key.

    ``dirs = "foo"`` is the failure this catches: a bare string is iterable, so
    without the check it would silently resolve to the character set
    ``{"f", "o"}`` and exclude nothing anybody meant.
    """
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(
            f"[ignore].{key} must be a list of strings, got {value!r}. "
            f"Example: {key} = [\"one\", \"two\"]"
        )
    return list(value)


def _extend(defaults: frozenset[str], values: list[str], key: str) -> frozenset[str]:
    """``extra_*``: add each entry to the defaults, and remove each ``!name`` from them.

    ``!`` drops one built-in default without a bare-key replacement, which would freeze
    every later default (ADR-052). A ``!name`` that matches no default raises: it removes
    nothing, and a typo there would otherwise keep indexing what the user meant to drop.
    Matching is folded like every directory comparison.
    """
    removed: set[str] = set()
    for value in values:
        if not value.startswith("!"):
            continue
        hits = {d for d in defaults if _fold(d) == _fold(value[1:])}
        if not hits:
            raise ValueError(
                f"[ignore].{key}: `{value}` names no built-in default, so it removes "
                f"nothing. `!` drops a default; to add an entry, leave the `!` off."
            )
        removed |= hits
    added = {v for v in values if not v.startswith("!")}
    return (frozenset(defaults) - removed) | frozenset(added)


def _resolve(block: dict, key: str, defaults: frozenset[str], *,
             removable: bool = True) -> frozenset[str]:
    """Apply the ADR-026 §1 precedence table to one knob.

    ============  =============  =========================================
    bare key      ``extra_*``    result
    ============  =============  =========================================
    absent        absent         defaults
    absent        present        defaults union extra
    present       absent         the bare value; defaults discarded
    present       present        ``ValueError`` naming both keys
    ============  =============  =========================================

    An explicitly empty list is honored as written and is *not* the same as an
    absent key: ``extra_dirs = []`` is a no-op and ``dirs = []`` means "exclude
    nothing" — legal, destructive, and exactly what someone asking for it asked for.

    With ``removable`` (every knob but ``files``, whose ``!`` is a pattern re-include), a
    ``!name`` entry in ``extra_*`` removes that one default (:func:`_extend`). In the bare
    key it raises: the bare key already replaces the defaults, so there is nothing to remove.

    Both keys set is an error rather than a silent precedence because there is no
    reading of "extend *and* replace" a user could have meant, and guessing is how
    the defect this ADR removes was born in the first place.
    """
    extra_key = f"extra_{key}"
    bare = block.get(key)
    extra = block.get(extra_key)

    if bare is not None and extra is not None:
        raise ValueError(
            f"[ignore] sets both `{key}` and `{extra_key}`. They mean opposite things "
            f"— `{key}` replaces the built-in defaults, `{extra_key}` adds to them — "
            f"so there is no combined reading. Keep one."
        )

    if bare is not None:
        values = _as_str_list(bare, key)
        negated = sorted(v for v in values if v.startswith("!"))
        if removable and negated:
            raise ValueError(
                f"[ignore].{key} replaces the defaults, so {negated} has nothing to "
                f"remove. Use `{extra_key}` to drop one default and keep the rest."
            )
        return frozenset(values)
    if extra is not None:
        values = _as_str_list(extra, extra_key)
        if removable:
            return _extend(defaults, values, extra_key)
        return frozenset(defaults) | frozenset(values)
    return frozenset(defaults)


def _resolve_exts(block: dict, defaults: frozenset[str]) -> frozenset[str]:
    """Same precedence as :func:`_resolve`, plus extension-shaped validation.

    Extensions are lower-cased here because both consumers compare against
    ``Path(name).suffix.lower()``. The leading dot is required rather than inferred:
    ``extensions = ["rs"]`` would match nothing at all, and failing loudly at load
    beats a config that quietly indexes zero files.
    """
    resolved = _resolve(block, "extensions", defaults)
    bad = sorted(e for e in resolved if not e.startswith("."))
    if bad:
        raise ValueError(
            f"[ignore].extensions entries must start with a dot: {bad}. "
            f"Write \".rs\", not \"rs\"."
        )
    return frozenset(e.lower() for e in resolved)


def _resolve_files(block: dict, defaults: frozenset[str]) -> frozenset[str]:
    """Same precedence as :func:`_resolve`, for file-name patterns.

    A pattern with a ``/`` raises: these match the file's *name*, so
    ``config/secret.json`` would match nothing and exclude nothing, silently.
    """
    resolved = _resolve(block, "files", defaults, removable=False)
    bad = sorted(p for p in resolved if "/" in p or "\\" in p)
    if bad:
        raise ValueError(
            f"[ignore].files patterns match a file name, not a path: {bad}. "
            f"Exclude a directory with `extra_dirs` instead."
        )
    return resolved


# ---------------------------------------------------------------------------
# The policy object
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ScanPolicy:
    """A resolved answer to "what does the indexer look at, in this tree?"."""

    root: str                          # absolute; the directory the scan is anchored to
    config_path: str | None            # the indexer.toml this came from, if any
    ignore_dirs: frozenset[str]        # excluded at any depth
    ignore_root_dirs: frozenset[str]   # excluded at the repository root only
    extensions: frozenset[str]         # chunked + embedded
    ignore_files: frozenset[str] = DEFAULT_IGNORE_FILES   # file-name patterns; `!` re-includes
    project_exts: frozenset[str] = PROJECT_EXTS
    project_files: frozenset[str] = PROJECT_FILES
    index_dir_name: str = ".code-index"   # [indexer].index_dir's last component (ADR-042)

    # -- directory-level ---------------------------------------------------

    @cached_property
    def _folded_dirs(self) -> frozenset[str]:
        always = ALWAYS_IGNORED_DIRS | {self.index_dir_name}
        return frozenset(_fold(d) for d in (self.ignore_dirs | always))

    @cached_property
    def _folded_root_dirs(self) -> frozenset[str]:
        return frozenset(_fold(d) for d in self.ignore_root_dirs)

    @cached_property
    def _folded_dir_paths(self) -> tuple[tuple[str, ...], ...]:
        """Multi-segment `ignore_dirs` entries (`bin/Debug`), as folded name tuples."""
        return tuple(
            tuple(_fold(p) for p in d.strip("/").split("/"))
            for d in self.ignore_dirs if "/" in d.strip("/")
        )

    @cached_property
    def _folded_file_patterns(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """(exclude, re-include) file-name patterns, folded once."""
        pats = [_fold(p) for p in self.ignore_files]
        return (tuple(p for p in pats if not p.startswith("!")),
                tuple(p[1:] for p in pats if p.startswith("!")))

    def is_ignored_dir(self, name: str, *, at_root: bool = False) -> bool:
        """Whether ``os.walk`` should prune a directory entry named ``name``.

        Folded once at construction rather than per comparison — this runs for every
        directory in the walk.
        """
        folded = _fold(name)
        if folded in self._folded_dirs:
            return True
        return at_root and folded in self._folded_root_dirs

    def prune(self, dirs: list[str], *, at_root: bool) -> None:
        """Prune ``os.walk``'s ``dirs`` list **in place**.

        In place is not a style choice: ``os.walk`` only honors mutation of the list
        it handed you. A ``dirs = [...]`` rebinding inside the loop compiles, reads
        correctly, and silently does nothing.
        """
        dirs[:] = [d for d in dirs if not self.is_ignored_dir(d, at_root=at_root)]

    # -- path-level --------------------------------------------------------

    def _under_ignored_dir(self, rel_path: str) -> bool:
        parts = rel_path.split("/")
        if not parts:
            return False
        if parts[0] and self.is_ignored_dir(parts[0], at_root=True) and len(parts) > 1:
            return True
        if any(self.is_ignored_dir(part) for part in parts[:-1]):
            return True
        return self._under_ignored_dir_path(parts[:-1])

    def _under_ignored_dir_path(self, dir_parts: list[str]) -> bool:
        """A multi-segment entry matches consecutive directory names at any depth.

        Path-level only: :meth:`prune` sees one name at a time, so the walk descends into
        `bin/Debug/` and this rejects every file under it.
        """
        if not self._folded_dir_paths:
            return False
        folded = [_fold(p) for p in dir_parts]
        for seq in self._folded_dir_paths:
            n = len(seq)
            if any(tuple(folded[i:i + n]) == seq for i in range(len(folded) - n + 1)):
                return True
        return False

    def is_ignored_file(self, rel_path: str) -> bool:
        """Does the file's name match an `ignore_files` pattern (ADR-052 §4)?"""
        name = _fold(rel_path.rsplit("/", 1)[-1])
        exclude, keep = self._folded_file_patterns
        return (any(fnmatchcase(name, p) for p in exclude)
                and not any(fnmatchcase(name, p) for p in keep))

    def is_indexable(self, rel_path: str) -> bool:
        """Is this repo-relative path a source file the scan chunks and embeds?"""
        if self._under_ignored_dir(rel_path) or self.is_ignored_file(rel_path):
            return False
        return _suffix(rel_path) in self.extensions

    def is_scannable(self, rel_path: str) -> bool:
        """Is this path picked up by the scan *at all* — source or project descriptor?

        Broader than :meth:`is_indexable` by exactly the descriptor files, which are
        parsed for edges but never chunked or embedded.
        """
        if self._under_ignored_dir(rel_path) or self.is_ignored_file(rel_path):
            return False
        name = rel_path.rsplit("/", 1)[-1]
        return (
            _suffix(rel_path) in self.extensions
            or _suffix(rel_path) in self.project_exts
            or name in self.project_files
        )

    # -- reporting ---------------------------------------------------------

    def describe(self) -> str:
        """One line for the startup log (ADR-026 §2).

        A cached config that needs a restart to re-read is acceptable for a local
        tool. One that fails invisibly is not — this is what makes "why is that
        directory in my index?" a question you can answer by reading the log.
        """
        origin = self.config_path or "built-in defaults (no indexer.toml found)"
        return (
            f"[scan] config={origin} root={self.root} "
            f"ignore_dirs={len(self.ignore_dirs)} "
            f"ignore_root_dirs={sorted(self.ignore_root_dirs)} "
            f"extensions={len(self.extensions)} "
            f"ignore_files={len(self.ignore_files)}"
        )


def _suffix(rel_path: str) -> str:
    name = rel_path.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    return name[dot:].lower() if dot > 0 else ""


# ---------------------------------------------------------------------------
# Cached resolution
# ---------------------------------------------------------------------------

_cache: dict[str, ScanPolicy] = {}


def reset() -> None:
    """Drop every cached policy. Tests that write an ``indexer.toml`` must call this."""
    _cache.clear()


def scan_policy(start_dir: str | None = None) -> ScanPolicy:
    """Resolve (and cache) the scan policy anchored at ``start_dir``.

    The anchor is **the directory containing ``indexer.toml``**, not the caller's cwd
    (ADR-026 §6). ``MCPServer`` sets ``repo_path = os.getcwd()`` and is sometimes
    launched from ``src/``; resolved from cwd, ``extra_root_dirs = ["benchmarks"]``
    would be matched against ``src/`` and quietly do nothing.
    """
    key = os.path.abspath(start_dir or current_root())
    cached = _cache.get(key)
    if cached is not None:
        return cached

    config_path = find_config_path(key)
    root = os.path.dirname(config_path) if config_path else key
    block = (load_indexer_config(key) or {}).get("ignore", {}) or {}

    policy = ScanPolicy(
        root=root,
        config_path=config_path,
        ignore_dirs=_resolve(block, "dirs", DEFAULT_IGNORE_DIRS),
        ignore_root_dirs=_resolve(block, "root_dirs", DEFAULT_IGNORE_ROOT_DIRS),
        extensions=_resolve_exts(block, DEFAULT_INDEXABLE_EXTS),
        ignore_files=_resolve_files(block, DEFAULT_IGNORE_FILES),
        index_dir_name=os.path.basename(os.path.normpath(index_dir_setting(key))),
    )
    _cache[key] = policy
    return policy


def is_indexable(rel_path: str, start_dir: str | None = None) -> bool:
    """Module-level convenience over :meth:`ScanPolicy.is_indexable`."""
    return scan_policy(start_dir).is_indexable(rel_path)


def is_scannable(rel_path: str, start_dir: str | None = None) -> bool:
    """Module-level convenience over :meth:`ScanPolicy.is_scannable`."""
    return scan_policy(start_dir).is_scannable(rel_path)
