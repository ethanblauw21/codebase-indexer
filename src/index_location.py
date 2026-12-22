"""Where this process's index lives (ADR-042 §3).

Worktree mode (the default) keeps today's layout exactly: ``[indexer] index_dir``,
default ``.code-index``, returned as given, so a relative path still resolves against
the working directory at each use (tests and the MCP server rely on that).

Git mode (``[indexer] source = "git:<ref>"``) indexes a commit, not a folder, so the
index belongs to the repository: ``<git common dir>/code-index``, an absolute path
that is the same from the main folder and every linked worktree.

Resolved once per process from the working directory, like ``REPO_PATH``. Tests
that change directory or config call ``reset()``.

ADR-064: a shared server binds a repo root per call (``config.bind_root``). Then the
answer is resolved from that root, cached per root, and **absolute**: it does not
depend on the process's working directory, which the shared server never changes.

A leaf module: ``os``, ``subprocess`` and ``config`` (plus ``fnmatch`` and ``time``).
"""
from __future__ import annotations

import fnmatch
import os
import subprocess
import time

import config

GIT_INDEX_DIRNAME = "code-index"

_cached: str | None = None
_cached_by_root: dict[str, str] = {}      # ADR-064: one answer per bound repo root


def git_common_dir(path: str) -> str | None:
    """Absolute ``git rev-parse --git-common-dir`` for ``path``, or None outside git."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=path, capture_output=True, text=True, timeout=10,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    line = out.stdout.strip()
    return os.path.normpath(line) if out.returncode == 0 and line else None


def git_ref(start_dir: str | None = None) -> str | None:
    """The ref git mode indexes (``origin/main`` for ``"git:origin/main"``), or None in worktree mode."""
    source = config.index_source(start_dir)
    return source[len("git:"):] if source.startswith("git:") else None


def ref_display(repo_path: str, ref: str) -> str:
    """``ref``, plus what it points to when it is a symbolic ref.

    A repository whose shared baseline is a series of dated branches (GanttWebApp's
    ``integration/staging-<date>``) indexes a local alias re-pointed each cycle. The
    index is "current" for the alias either way, so naming its target is what shows
    a cycle that was never re-pointed.
    """
    try:
        out = subprocess.run(
            ["git", "symbolic-ref", "-q", "--short", ref],
            cwd=repo_path, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ref
    target = out.stdout.strip() if out.returncode == 0 else ""
    return f"{ref} (→ {target})" if target else ref


def _git_lines(repo_path: str, *args: str) -> list[str] | None:
    """``git <args>``'s output lines, or None when git fails or can't run."""
    try:
        out = subprocess.run(
            ["git", *args], cwd=repo_path, capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.splitlines() if out.returncode == 0 else None


def _branch_tips(repo_path: str, *patterns: str) -> list[tuple[str, str, int]] | None:
    """``(full name, short name, committer time)`` for every branch under ``patterns``,
    leaving out symbolic refs (``origin/HEAD``) and refs that name no commit."""
    lines = _git_lines(
        repo_path, "for-each-ref",
        "--format=%(refname)%00%(refname:short)%00%(symref)%00%(objecttype)%00"
        "%(committerdate:unix)", *patterns)
    if lines is None:
        return None
    tips = []
    for line in lines:
        parts = line.split("\0")
        if len(parts) != 5:
            continue
        full, short, symref, kind, when = parts
        if symref or kind != "commit" or not when.isdigit():
            continue
        tips.append((full, short, int(when)))
    return tips


def _day(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def alias_warnings(repo_path: str, ref: str, *, now: float | None = None) -> list[str]:
    """What is wrong with a git-mode alias ref's target, one sentence each (B-068).

    Only an alias (a symbolic ref, such as GanttWebApp's ``refs/code-index/target``) is
    checked; a plain ref, ``HEAD`` and ``<remote>/HEAD`` get ``[]``. It warns when:

    - the target branch no longer exists (deleted, or pruned by a fetch);
    - the target's newest commit is over ``[indexer] alias_stale_days`` days old while
      another branch on the same remote has a newer commit (remote-tracking targets only);
    - a branch matching ``[indexer] follow`` has a newer commit than the target.

    "Newer" compares the branch tips' committer dates. It never fetches and never
    re-points the alias. Anything git can't answer gives no warning.
    """
    if ref.rsplit("/", 1)[-1] == "HEAD":
        return []                                   # HEAD, <remote>/HEAD: git moves them
    sym = _git_lines(repo_path, "symbolic-ref", "-q", ref)
    if not sym or not sym[0].strip():
        return []                                   # not an alias, or git can't say
    target = sym[0].strip()
    short = target
    for prefix in ("refs/heads/", "refs/remotes/"):
        if target.startswith(prefix):
            short = target[len(prefix):]
            break
    repoint = f"repoint it with `git symbolic-ref {ref} <branch>`"

    tip = _git_lines(repo_path, "log", "-1", "--format=%ct", f"{target}^{{commit}}", "--")
    if not tip or not tip[0].strip().isdigit():
        if _git_lines(repo_path, "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}"):
            return []                               # it exists; git just gave no date
        return [f"alias {ref} points to {short}, which no longer exists (deleted or "
                f"pruned); the index stays on the last commit it read. R{repoint[1:]}."]
    tip_at = int(tip[0].strip())
    now = time.time() if now is None else now
    warnings = []

    days = config.alias_stale_days(repo_path)
    if days > 0 and target.startswith("refs/remotes/") and now - tip_at > days * 86400:
        remote = target[len("refs/remotes/"):].split("/", 1)[0]
        others = [t for t in (_branch_tips(repo_path, f"refs/remotes/{remote}/") or [])
                  if t[0] != target and t[2] > tip_at]
        if others:
            newest = max(others, key=lambda t: t[2])
            warnings.append(
                f"alias {ref} points to {short}, which has had no commit since "
                f"{_day(tip_at)} (over {days} days), while {newest[1]} has commits from "
                f"{_day(newest[2])}; if {short} is retired, {repoint}.")

    pattern = config.follow_pattern(repo_path)
    if pattern:
        matches = [t for t in (_branch_tips(repo_path, "refs/heads/", "refs/remotes/") or [])
                   if t[0] != target and t[2] > tip_at and fnmatch.fnmatchcase(t[1], pattern)]
        if matches:
            newest = max(matches, key=lambda t: t[2])
            warnings.append(
                f"alias {ref} points to {short}, but {newest[1]} matches "
                f"[indexer].follow = {pattern!r} and has newer commits ({_day(newest[2])}); "
                f"if that is the current branch, {repoint}.")
    return warnings


def resolve_index_dir(repo_path: str | None = None) -> str:
    """Compute the index directory for ``repo_path`` (default: the bound root, else cwd). No caching."""
    repo_path = repo_path or config.current_root()
    if git_ref(repo_path) is None:
        return config.index_dir_setting(repo_path)
    common = git_common_dir(repo_path)
    if common is None:
        raise ValueError(f"[indexer].source is {config.index_source(repo_path)!r}, "
                         f"but {repo_path!r} is not inside a git repository")
    return os.path.join(common, GIT_INDEX_DIRNAME)


def index_dir() -> str:
    """This process's index directory, resolved from the working directory on first use.

    With a repo root bound (ADR-064) it is that repo's, as an absolute path.
    """
    root = config.bound_root()
    if root is not None:
        found = _cached_by_root.get(root)
        if found is None:
            found = _cached_by_root[root] = os.path.normpath(
                os.path.join(root, resolve_index_dir(root)))     # absolute stays as it is
        return found
    global _cached
    if _cached is None:
        _cached = resolve_index_dir()
    return _cached


def reset() -> None:
    """Forget the resolved directory (tests that change cwd or config)."""
    global _cached
    _cached = None
    _cached_by_root.clear()
