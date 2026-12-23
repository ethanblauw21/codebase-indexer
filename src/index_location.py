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

A leaf module: ``os``, ``subprocess`` and ``config`` (plus ``fnmatch``, ``re``, ``time``
and ``unicodedata``).
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import time
import unicodedata

import config

GIT_INDEX_DIRNAME = "code-index"

# A name that matches this whole (fullmatch) can be pasted unquoted into Git Bash,
# PowerShell or cmd.exe. Any other name is never printed as part of a command (B-068).
_PASTEABLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")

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
            cwd=repo_path, capture_output=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ref
    target = out.stdout.strip() if out.returncode == 0 else ""
    return f"{ref} (→ {target})" if target else ref


def _git(repo_path: str, *args: str) -> tuple[int, list[str]] | None:
    """``git <args>``'s exit code and non-empty output lines, or None when git times out or
    can't start. Only ``\\n`` ends a line: a ref name may hold U+0085 or U+2028, which
    ``str.splitlines`` would cut at."""
    try:
        out = subprocess.run(
            ["git", *args], cwd=repo_path, capture_output=True, encoding="utf-8",
            errors="replace", stdin=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.returncode, [line for line in out.stdout.split("\n") if line]


def _git_lines(repo_path: str, *args: str) -> list[str] | None:
    """``git <args>``'s output lines, or None when git fails or can't run."""
    done = _git(repo_path, *args)
    return done[1] if done is not None and done[0] == 0 else None


def _branch_tips(repo_path: str, *patterns: str) -> list[tuple[str, int]] | None:
    """``(full name, committer time)`` for every branch under ``patterns``, leaving out
    symbolic refs (``origin/HEAD``) and refs that name no commit."""
    lines = _git_lines(
        repo_path, "for-each-ref",
        "--format=%(refname)%00%(symref)%00%(objecttype)%00%(committerdate:unix)", *patterns)
    if lines is None:
        return None
    tips = []
    for line in lines:
        parts = line.split("\0")
        if len(parts) != 4:
            continue
        full, symref, kind, when = parts
        if symref or kind != "commit" or not when.isdigit():
            continue
        tips.append((full, int(when)))
    return tips


def _day(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _short_name(full: str) -> str:
    """``full`` without ``refs/heads/`` or ``refs/remotes/``: what ``follow`` matches."""
    for prefix in ("refs/heads/", "refs/remotes/"):
        if full.startswith(prefix):
            return full[len(prefix):]
    return full


def _series_key(full: str) -> list:
    """Orders the branches of a ``follow`` series: the name without ``refs/heads/`` or
    ``refs/remotes/<remote>/``, digit runs compared as numbers (staging-10 after staging-9)."""
    name = _short_name(full)
    if full.startswith("refs/remotes/"):
        name = name.split("/", 1)[-1]
    # re.split on a group puts the digit runs at the odd places.
    return [int(part) if i % 2 else part for i, part in enumerate(re.split(r"([0-9]+)", name))]


def _shown(name: str) -> str:
    """``name`` for the warning's text. ASCII outside ``_PASTEABLE``'s characters, and any
    non-ASCII character that is not a letter, mark, number or other symbol (curly quotes,
    dashes, spaces, controls, format and bidi characters), is written ``\\uXXXX`` or
    ``\\UXXXXXXXX``. Git forbids a backslash in names, so the escape is unambiguous."""
    def one(char: str) -> str:
        if char.isascii():
            keep = char.isalnum() or char in "._/-"
        else:
            category = unicodedata.category(char)
            keep = category[0] in "LMN" or category == "So"
        if keep:
            return char
        return f"\\u{ord(char):04X}" if ord(char) <= 0xFFFF else f"\\U{ord(char):08X}"

    return "".join(map(one, name))


def _repoint_command(ref: str, full: str | None = None, remote: str | None = None) -> str:
    """The ``git symbolic-ref`` command that re-points ``ref``, in backticks.

    It is complete only when ``ref`` and ``full`` are both ``_PASTEABLE``. Otherwise the
    names that are not filled in are placeholders, followed by the advice to quote the
    real ones. ``full`` is the branch to re-point to, when there is one; ``remote`` is
    the remote to show when there is none.
    """
    if full and full.startswith("refs/remotes/"):
        remote = full.split("/")[2]
    safe_ref = bool(_PASTEABLE.fullmatch(ref))
    if safe_ref and full and _PASTEABLE.fullmatch(full):
        return f"`git symbolic-ref {ref} {full}`"
    if full and full.startswith("refs/heads/"):
        blank = "refs/heads/<branch>"
    else:
        # After `<alias>` nothing real is printed: it could be read as a redirect.
        known = safe_ref and remote and _PASTEABLE.fullmatch(remote)
        blank = f"refs/remotes/{remote if known else '<remote>'}/<branch>"
    ask = "the branch's full refname" if safe_ref else "the alias and the branch's full refname"
    return (f"`git symbolic-ref {ref if safe_ref else '<alias>'} {blank}` "
            f"(put in {ask}, quoted for your shell)")


def _unresolved(repo_path: str, ref: str, target: str) -> str:
    """The warning for an alias that git says does not resolve."""
    stays = "the index stays on the last commit it read"
    if target.startswith("refs/"):
        remote = target.split("/")[2] if target.startswith("refs/remotes/") else None
        return (f"alias {_shown(ref)} points to {_shown(_short_name(target))}, which does not "
                f"exist here (deleted, pruned or not fetched yet); {stays}. Repoint it with "
                f"{_repoint_command(ref, remote=remote)}.")
    # A short name such as origin/new: git stored it, but only resolves full refnames there.
    full = _git_lines(repo_path, "rev-parse", "--verify", "--quiet", "--symbolic-full-name", target)
    if full and full[0].startswith("refs/"):
        command = _repoint_command(ref, full[0])
    else:
        remotes = _git_lines(repo_path, "remote") or []
        remote = next((r for r in remotes if target.startswith(f"{r}/")), None)
        command = _repoint_command(ref, remote=remote)
    return (f"alias {_shown(ref)} does not resolve: its target is {_shown(target)}, which is not "
            f"a full refname, and symbolic-ref needs the full refname; {stays}. Repoint it with "
            f"{command}.")


def alias_warnings(repo_path: str, ref: str, *, now: float | None = None) -> list[str]:
    """What is wrong with a git-mode alias ref's target, one sentence each (B-068).

    Only an alias (a symbolic ref, such as GanttWebApp's ``refs/code-index/target``) is
    checked; a plain ref, ``HEAD`` and ``<remote>/HEAD`` get ``[]``. It warns when:

    - the alias does not resolve: its target does not exist here (deleted, pruned or not
      fetched yet), or was set as a short name (``origin/new``) instead of a full refname;
    - the target's newest commit is over ``[indexer] alias_stale_days`` days old while
      another branch on the same remote has a newer commit (remote-tracking targets only;
      off by default);
    - a branch matching ``[indexer] follow`` has a newer commit than the target.

    "Newer" compares the branch tips' committer dates. When the target itself matches
    ``follow``, a matching branch is only suggested if its name also sorts after the
    target's (``_series_key``), so a late hotfix on an old branch is not a way back.
    It never fetches and never re-points the alias. Anything git can't answer gives no
    warning. Names in the text go through ``_shown`` and a command is complete only when
    its names are safe to paste; comparisons and git calls use the names as git has them.
    """
    if ref.rsplit("/", 1)[-1] == "HEAD":
        return []                                   # HEAD, <remote>/HEAD: git moves them
    sym = _git_lines(repo_path, "symbolic-ref", "-q", ref)
    if not sym:
        return []                                   # not an alias, or git can't say
    target = sym[0]                                 # as is: strip() would eat a U+0085
    short = _shown(_short_name(target))

    # The alias itself, not its target's text: a short-name target resolves, the alias doesn't.
    found = _git(repo_path, "rev-parse", "--verify", "--quiet", ref)
    if found is not None and found[0] == 1:         # git's "there is no such ref"
        return [_unresolved(repo_path, ref, target)]
    if found is None or found[0] != 0:
        return []
    tip = _git_lines(repo_path, "log", "-1", "--format=%ct", f"{ref}^{{commit}}", "--")
    if not tip or not tip[0].strip().isdigit():
        return []                                   # not a commit, or git can't say
    tip_at = int(tip[0].strip())
    now = time.time() if now is None else now
    warnings = []

    days = config.alias_stale_days(repo_path)
    pattern = config.follow_pattern(repo_path)

    def follows(full: str) -> bool:
        return fnmatch.fnmatchcase(_short_name(full), pattern)

    series = _series_key(target) if pattern and follows(target) else None

    def backwards(full: str) -> bool:
        return series is not None and follows(full) and _series_key(full) <= series

    def repoint(full: str) -> str:
        return f"repoint it with {_repoint_command(ref, full)}"

    if days > 0 and target.startswith("refs/remotes/") and now - tip_at > days * 86400:
        remote = target.split("/")[2]
        others = [(full, at) for full, at in _branch_tips(repo_path, f"refs/remotes/{remote}/") or []
                  if full != target and at > tip_at and not backwards(full)]
        if others:
            full, at = max(others, key=lambda t: t[1])
            shown = int(days) if days == int(days) else days
            warnings.append(
                f"alias {_shown(ref)} points to {short}, which has had no commit since "
                f"{_day(tip_at)} (over {shown} days), while {_shown(_short_name(full))} has "
                f"commits from {_day(at)}; if {short} is retired, {repoint(full)}.")

    if pattern:
        matches = [(full, at) for full, at in
                   _branch_tips(repo_path, "refs/heads/", "refs/remotes/") or []
                   if full != target and at > tip_at and follows(full) and not backwards(full)]
        if matches:
            full, at = max(matches, key=lambda t: (_series_key(t[0]), t[1], t[0]))
            warnings.append(
                f"alias {_shown(ref)} points to {short}, but {_shown(_short_name(full))} matches "
                f"[indexer].follow = {pattern!r} and has newer commits ({_day(at)}); "
                f"if that is the current branch, {repoint(full)}.")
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
