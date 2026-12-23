"""B-068: a git-mode index on an alias ref warns when the alias's branch is retired.

GanttWebApp indexes ``refs/code-index/target``, a symbolic ref re-pointed by hand at
each new ``integration/staging-<date>`` branch. When nobody re-points it, the index
stays current with last cycle's branch and ``index_status`` looked fine. Now
``index_status`` and the server's instructions warn when the alias's target:

- does not exist here (deleted, pruned or not fetched yet);
- has had no commit for ``alias_stale_days`` while its remote has newer commits on
  another branch (off by default);
- is older than a branch matching ``[indexer] follow``.

Also when the alias does not resolve because it was set as a short name. The check is
advisory: a git or check error gives no warning and never stops the server.

Ref names may hold characters a shell acts on. A command is printed complete only when
its names are safe to paste; other names are shown escaped. Those names are test data:
they go to git as arguments and are never run through a shell.

Every test builds a throwaway git repo; remote-tracking branches are made with
``git update-ref`` (no network, no clone). No model loads.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
import incremental_indexer
import index_location
from db import CodeDB

DAY = 86400
NOW = 1_800_000_000                     # 2027-01-15, fixed so the tests don't age
ALIAS = "refs/code-index/target"


def git(repo, *args, when: int | None = None) -> str:
    env = dict(os.environ)
    if when is not None:
        stamp = f"@{when} +0000"
        env.update(GIT_COMMITTER_DATE=stamp, GIT_AUTHOR_DATE=stamp)
    done = subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=repo, capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env,
    )
    assert done.returncode == 0, f"git {' '.join(args)} failed: {done.stderr.strip()}"
    return done.stdout.strip()


def commit_on(repo, branch: str, when: int, *, ref_prefix: str = "refs/remotes/origin/") -> str:
    """A commit dated ``when`` on ``<ref_prefix><branch>``, built on the main commit."""
    base = git(repo, "rev-parse", "main")
    tree = git(repo, "rev-parse", "main^{tree}")
    sha = git(repo, "commit-tree", tree, "-p", base, "-m", f"{branch} work", when=when)
    git(repo, "update-ref", ref_prefix + branch, sha)
    return sha


def write_config(repo, **indexer_keys) -> None:
    """The age check is off by default; these tests turn it on at 14 days unless they pass a value
    (``None`` leaves the key out)."""
    indexer_keys.setdefault("alias_stale_days", 14)
    lines = ["[indexer]", f'source = "git:{ALIAS}"']
    for key, value in indexer_keys.items():
        if value is None:
            continue
        lines.append(f"{key} = {value!r}".replace("'", '"'))
    (repo / "indexer.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    config.reset_config_cache()
    index_location.reset()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """main with one commit dated 60 days before NOW; the alias points at
    origin/integration/staging-1, whose tip is 30 days old."""
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    git(r, "add", "a.py")
    git(r, "commit", "-q", "-m", "init", when=NOW - 60 * DAY)
    commit_on(r, "integration/staging-1", NOW - 30 * DAY)
    git(r, "symbolic-ref", ALIAS, "refs/remotes/origin/integration/staging-1")
    write_config(r)
    monkeypatch.chdir(r)
    yield r
    config.reset_config_cache()
    index_location.reset()


def warnings(repo, ref=ALIAS):
    return index_location.alias_warnings(str(repo), ref, now=NOW)


# ── the three triggers ───────────────────────────────────────────────────────

def test_a_fresh_alias_with_no_rival_gives_no_warning(repo):
    assert warnings(repo) == []


def test_an_old_target_warns_when_the_remote_has_newer_commits_elsewhere(repo):
    commit_on(repo, "integration/staging-2", NOW - 2 * DAY)
    [w] = warnings(repo)
    assert "integration/staging-1" in w and "origin/integration/staging-2" in w
    assert "over 14 days" in w and f"git symbolic-ref {ALIAS}" in w


def test_the_age_check_is_off_by_default(repo):
    commit_on(repo, "integration/staging-2", NOW - 2 * DAY)
    assert len(warnings(repo)) == 1
    write_config(repo, alias_stale_days=None)
    assert "alias_stale_days" not in (repo / "indexer.toml").read_text(encoding="utf-8")
    assert warnings(repo) == []


def test_an_old_target_alone_on_its_remote_gives_no_warning(repo):
    # Nothing newer anywhere: a quiet repository, not a retired branch.
    assert warnings(repo) == []


def test_a_target_younger_than_the_threshold_gives_no_warning(repo):
    commit_on(repo, "integration/staging-1", NOW - 5 * DAY)
    commit_on(repo, "feature", NOW - 1 * DAY)
    assert warnings(repo) == []


def test_alias_stale_days_sets_the_threshold_and_zero_turns_it_off(repo):
    commit_on(repo, "feature", NOW - 1 * DAY)
    write_config(repo, alias_stale_days=45)
    assert warnings(repo) == []                       # 30 days old, under 45
    write_config(repo, alias_stale_days=7)
    assert len(warnings(repo)) == 1
    write_config(repo, alias_stale_days=0)
    assert warnings(repo) == []


def test_origin_head_and_other_remotes_do_not_count_as_newer_work(repo):
    commit_on(repo, "feature", NOW - 1 * DAY, ref_prefix="refs/remotes/upstream/")
    commit_on(repo, "feature", NOW - 1 * DAY, ref_prefix="refs/heads/")
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD",
        "refs/remotes/origin/integration/staging-1")
    assert warnings(repo) == []


def test_a_target_that_no_longer_exists_warns(repo):
    git(repo, "update-ref", "-d", "refs/remotes/origin/integration/staging-1")
    [w] = warnings(repo)
    assert "integration/staging-1" in w and "does not exist here" in w
    assert f"Repoint it with `git symbolic-ref {ALIAS}" in w


def test_a_never_fetched_branch_is_not_called_deleted(repo):
    # The alias can name a branch that exists on the remote and was never fetched here.
    git(repo, "symbolic-ref", ALIAS, "refs/remotes/origin/integration/staging-2")
    [w] = warnings(repo)
    assert "which does not exist here (deleted, pruned or not fetched yet)" in w
    assert "no longer exists" not in w


def test_a_newer_branch_matching_follow_warns(repo):
    write_config(repo, alias_stale_days=0, follow="origin/integration/staging-*")
    assert warnings(repo) == []                       # only the target matches
    commit_on(repo, "integration/staging-2", NOW - 20 * DAY)
    [w] = warnings(repo)
    assert "origin/integration/staging-2" in w
    assert "origin/integration/staging-*" in w


def test_follow_ignores_older_and_non_matching_branches(repo):
    write_config(repo, alias_stale_days=0, follow="origin/integration/staging-*")
    commit_on(repo, "integration/staging-0", NOW - 90 * DAY)      # older: no
    commit_on(repo, "feature/x", NOW - 1 * DAY)                   # newer, no match: no
    assert warnings(repo) == []


def test_both_triggers_can_fire_together(repo):
    write_config(repo, follow="origin/integration/staging-*")
    commit_on(repo, "integration/staging-2", NOW - 1 * DAY)
    assert len(warnings(repo)) == 2


# ── what is not checked (the quieter choice) ─────────────────────────────────

def test_a_plain_ref_is_never_checked(repo):
    write_config(repo, follow="origin/integration/staging-*")
    commit_on(repo, "integration/staging-2", NOW - 1 * DAY)
    assert warnings(repo, "refs/remotes/origin/integration/staging-1") == []
    assert warnings(repo, "main") == []


def test_head_refs_are_not_aliases(repo):
    # HEAD follows the checkout and <remote>/HEAD the remote's default branch: git moves
    # them, nobody sets them by hand, so B-068's warning does not apply.
    write_config(repo, follow="origin/integration/staging-*")
    commit_on(repo, "integration/staging-2", NOW - 1 * DAY)
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/integration/staging-1")
    assert warnings(repo, "HEAD") == []
    assert warnings(repo, "refs/remotes/origin/HEAD") == []
    assert warnings(repo, "origin/HEAD") == []


def test_an_alias_to_a_local_branch_gets_no_age_check(repo):
    # "The remote" is undefined for a local target, so only `follow` applies to it.
    commit_on(repo, "staging-1", NOW - 30 * DAY, ref_prefix="refs/heads/")
    git(repo, "symbolic-ref", ALIAS, "refs/heads/staging-1")
    commit_on(repo, "feature", NOW - 1 * DAY)
    assert warnings(repo) == []


def test_outside_a_git_repository_there_is_no_warning(tmp_path):
    assert index_location.alias_warnings(str(tmp_path), ALIAS, now=NOW) == []


@pytest.mark.parametrize("key, value", [("alias_stale_days", "soon"), ("follow", 3)])
def test_a_bad_key_is_an_error(repo, key, value):
    write_config(repo, **{key: value})
    with pytest.raises(ValueError, match=f"\\[indexer\\].{key}"):
        warnings(repo)


# ── where the warning shows ──────────────────────────────────────────────────

@pytest.fixture
def retired(repo):
    """The alias's target retired against real time: a new staging branch was cut
    yesterday and the old one hasn't moved for 30 days."""
    now = int(time.time())
    commit_on(repo, "integration/staging-1", now - 30 * DAY)
    commit_on(repo, "integration/staging-2", now - 1 * DAY)
    return repo


def test_the_instructions_line_warns(retired):
    import MCPServer
    text = MCPServer._server_instructions(str(retired))
    assert text.startswith("⚠️ WARNING: alias refs/code-index/target points to "
                           "origin/integration/staging-1")
    assert "origin/integration/staging-2" in text


def test_the_instructions_line_is_unchanged_when_the_alias_is_fine(repo):
    import MCPServer
    commit_on(repo, "integration/staging-1", int(time.time()) - DAY)
    text = MCPServer._server_instructions(str(repo))
    assert "WARNING" not in text and text.startswith("This code index reflects")


def test_a_bad_key_does_not_break_the_instructions(retired):
    import MCPServer
    write_config(retired, alias_stale_days="soon")
    assert MCPServer._server_instructions(str(retired)).startswith("This code index reflects")


@pytest.fixture
def status(retired, tmp_path, monkeypatch):
    """index_status against an empty index folder, read in the retired repo."""
    import MCPServer as M
    index = tmp_path / "index"
    index.mkdir()
    with CodeDB(str(index / "graph.db")):
        pass
    monkeypatch.setattr(incremental_indexer, "INDEX_DIR", str(index))
    empty = SimpleNamespace(ntotal=0)
    monkeypatch.setattr(M, "_ensure_indexes", lambda: SimpleNamespace(tiers=(empty,) * 3))
    return lambda: M.index_status()


def test_index_status_warns(status):
    out = status()
    [line] = [ln for ln in out.splitlines() if ln.startswith("⚠️ ALIAS:")]
    assert "origin/integration/staging-1" in line and "origin/integration/staging-2" in line


def test_index_status_has_no_alias_line_when_the_alias_is_fine(status, retired):
    git(retired, "symbolic-ref", ALIAS, "refs/remotes/origin/integration/staging-2")
    assert "ALIAS" not in status()


def test_index_status_names_a_bad_key(status, retired):
    write_config(retired, follow=3)
    assert "⚠️ ALIAS:            alias check skipped: [indexer].follow" in status()


# ── non-ASCII branch names ───────────────────────────────────────────────────
# 🔐 ends in byte 0x90, which the Windows locale codec (cp1252) cannot decode.

LOCKED = "feature/🔐-login"
QUOTE_IT = "full refname, quoted for your shell"


def test_an_emoji_rival_branch_is_named(repo):
    # The name stays readable in the text; the command takes a placeholder for it.
    commit_on(repo, LOCKED, NOW - 2 * DAY)
    [w] = warnings(repo)
    assert f"origin/{LOCKED}" in w and f"refs/remotes/origin/{LOCKED}" not in w
    assert f"`git symbolic-ref {ALIAS} refs/remotes/origin/<branch>`" in w
    assert QUOTE_IT in w


def test_an_emoji_alias_target_is_displayed_and_checked(repo):
    commit_on(repo, LOCKED, int(time.time()) - DAY)
    git(repo, "symbolic-ref", ALIAS, f"refs/remotes/origin/{LOCKED}")
    assert index_location.ref_display(str(repo), ALIAS) == f"{ALIAS} (→ origin/{LOCKED})"
    import MCPServer
    text = MCPServer._server_instructions(str(repo))
    assert f"(→ origin/{LOCKED})" in text and "WARNING" not in text


def test_importing_the_server_survives_an_emoji_branch(retired):
    commit_on(retired, LOCKED, int(time.time()) - 3600)     # the newest rival
    env = dict(os.environ, CUDA_VISIBLE_DEVICES="-1", HF_HUB_OFFLINE="1",
               PYTHONPATH=str(Path(config.__file__).parent))
    env.pop("PYTHONUTF8", None)                             # it would hide the defect
    done = subprocess.run(
        [sys.executable, "-c",
         "import sys, MCPServer; sys.stdout.reconfigure(encoding='utf-8'); "
         "print(MCPServer.mcp.instructions)"],
        cwd=retired, env=env, capture_output=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, timeout=300)
    assert done.returncode == 0, done.stderr
    assert f"origin/{LOCKED}" in done.stdout


# ── the repoint command ──────────────────────────────────────────────────────

def printed_command(warning: str) -> list[str]:
    """The one `git symbolic-ref <alias> <ref>` command a warning prints, as argv."""
    [command] = re.findall(r"`(git symbolic-ref [^`]+)`", warning)
    return shlex.split(command)


@pytest.mark.parametrize("branch, prefix, keys", [
    pytest.param("integration/staging-2", "refs/remotes/origin/", {}, id="age"),
    pytest.param("integration/Fix_2.1-rc", "refs/remotes/origin/", {}, id="every-safe-character"),
    pytest.param("integration/staging-2", "refs/remotes/origin/",
                 {"alias_stale_days": 0, "follow": "origin/integration/*"}, id="follow-remote"),
    pytest.param("integration/staging-2", "refs/heads/",
                 {"follow": "integration/*"}, id="follow-local"),
])
def test_the_printed_command_leaves_an_alias_that_resolves(repo, branch, prefix, keys):
    write_config(repo, **keys)
    commit_on(repo, branch, NOW - 2 * DAY, ref_prefix=prefix)
    [w] = warnings(repo)
    assert f"`git symbolic-ref {ALIAS} {prefix}{branch}`" in w       # unquoted, as pasted
    assert QUOTE_IT not in w
    command = printed_command(w)
    assert command == ["git", "symbolic-ref", ALIAS, prefix + branch]
    git(repo, *command[1:])
    git(repo, "rev-parse", "--verify", f"{ALIAS}^{{commit}}")
    assert git(repo, "symbolic-ref", ALIAS) == prefix + branch


@pytest.mark.parametrize("target, placeholder", [
    ("refs/remotes/origin/gone", "refs/remotes/origin/<branch>"),
    ("refs/remotes/upstream/gone", "refs/remotes/upstream/<branch>"),
    ("refs/heads/gone", "refs/remotes/<remote>/<branch>"),
])
def test_a_missing_target_shows_the_full_form_of_the_command(repo, target, placeholder):
    git(repo, "symbolic-ref", ALIAS, target)
    [w] = warnings(repo)
    assert "does not exist here" in w
    assert f"`git symbolic-ref {ALIAS} {placeholder}`" in w and " <branch>" not in w
    assert QUOTE_IT in w


def test_an_alias_set_to_a_short_name_does_not_resolve(repo):
    # git accepts it (exit 0) and `origin/new` resolves on its own, but the alias doesn't.
    commit_on(repo, "new", NOW - 1 * DAY)
    git(repo, "symbolic-ref", ALIAS, "origin/new")
    [w] = warnings(repo)
    assert "does not resolve" in w and "full refname" in w and "does not exist here" not in w
    command = printed_command(w)
    assert command == ["git", "symbolic-ref", ALIAS, "refs/remotes/origin/new"]
    git(repo, *command[1:])
    git(repo, "rev-parse", "--verify", f"{ALIAS}^{{commit}}")


@pytest.mark.parametrize("target, placeholder", [
    ("origin/typo", "refs/remotes/origin/<branch>"),       # `origin` is a configured remote
    ("typo", "refs/remotes/<remote>/<branch>"),
])
def test_a_short_name_that_names_nothing_shows_the_full_form(repo, target, placeholder):
    git(repo, "config", "remote.origin.url", "https://example.invalid/r.git")
    git(repo, "symbolic-ref", ALIAS, target)
    [w] = warnings(repo)
    assert "does not resolve" in w and f"`git symbolic-ref {ALIAS} {placeholder}`" in w


# ── alias_stale_days ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")], ids=repr)
def test_a_non_finite_alias_stale_days_is_an_error(repo, value):
    write_config(repo, alias_stale_days=value)
    with pytest.raises(ValueError, match="\\[indexer\\].alias_stale_days"):
        config.alias_stale_days(str(repo))


def test_a_fraction_of_a_day_is_honoured(repo):
    write_config(repo, alias_stale_days=0.5)
    commit_on(repo, "feature", NOW - 3600)
    commit_on(repo, "integration/staging-1", NOW - DAY // 4)    # younger than half a day
    assert warnings(repo) == []
    commit_on(repo, "integration/staging-1", NOW - DAY)
    [w] = warnings(repo)
    assert "over 0.5 days" in w


# ── git errors ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("failure", ["timeout", "cannot start", "exit 128"])
def test_a_git_error_while_checking_the_target_gives_no_warning(repo, monkeypatch, failure):
    real = subprocess.run

    def failing(command, *args, **kwargs):
        if command[1] not in ("rev-parse", "log"):
            return real(command, *args, **kwargs)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
        if failure == "cannot start":
            raise FileNotFoundError("git")
        return subprocess.CompletedProcess(command, 128, "", "fatal: something else")

    monkeypatch.setattr(subprocess, "run", failing)
    assert warnings(repo) == []


# ── follow never points backwards ────────────────────────────────────────────

@pytest.mark.parametrize("keys", [
    pytest.param({"follow": "origin/integration/staging-*"}, id="both-triggers"),
    pytest.param({"follow": "origin/integration/staging-*", "alias_stale_days": 0}, id="follow"),
])
def test_a_late_hotfix_on_an_older_branch_is_not_suggested(repo, keys):
    write_config(repo, **keys)
    commit_on(repo, "integration/staging-2", NOW - 30 * DAY)
    git(repo, "symbolic-ref", ALIAS, "refs/remotes/origin/integration/staging-2")
    commit_on(repo, "integration/staging-1", NOW - 1 * DAY)     # the hotfix
    assert warnings(repo) == []


def test_a_branch_with_an_equal_name_is_not_suggested(repo):
    write_config(repo, follow="*integration/staging-*")
    commit_on(repo, "integration/staging-1", NOW - 1 * DAY, ref_prefix="refs/heads/")
    assert warnings(repo) == []


def test_follow_names_the_match_that_sorts_last_with_digits_as_numbers(repo):
    write_config(repo, alias_stale_days=0, follow="origin/integration/staging-*")
    commit_on(repo, "integration/staging-8", NOW - 30 * DAY)
    git(repo, "symbolic-ref", ALIAS, "refs/remotes/origin/integration/staging-8")
    commit_on(repo, "integration/staging-7", NOW - 3600)        # latest tip, but older branch
    commit_on(repo, "integration/staging-9", NOW - 1 * DAY)
    commit_on(repo, "integration/staging-10", NOW - 5 * DAY)    # sorts after 9 as a number
    [w] = warnings(repo)
    assert printed_command(w)[-1] == "refs/remotes/origin/integration/staging-10"


def test_a_target_outside_follow_needs_only_a_newer_tip(repo):
    write_config(repo, alias_stale_days=0, follow="origin/a-release/*")
    commit_on(repo, "a-release/1", NOW - 1 * DAY)     # sorts before the target's name
    [w] = warnings(repo)
    assert "origin/a-release/1" in w


# ── names a shell could act on ───────────────────────────────────────────────

def packed_ref(repo, full: str, sha: str):
    """``full`` at ``sha``, written into packed-refs: git on Windows can't make a loose ref
    file for ``"``, ``|``, ``<`` or ``>``. Returns a function that takes it out again."""
    path = repo / ".git" / "packed-refs"
    before = path.read_bytes() if path.exists() else b""
    path.write_bytes(before + f"{sha} {full}\n".encode())
    return lambda: path.write_bytes(before)


def make_rival(repo, branch: str):
    """A branch on origin newer than the alias's target; returns how to delete it."""
    full = f"refs/remotes/origin/{branch}"
    if any(char in branch for char in '"|<>'):
        sha = commit_on(repo, "scratch", NOW - 2 * DAY, ref_prefix="refs/scratch/")
        return packed_ref(repo, full, sha)
    commit_on(repo, branch, NOW - 2 * DAY)
    return lambda: git(repo, "update-ref", "-d", full)


@pytest.mark.parametrize("name, shown", [
    pytest.param("x’;Set-Content(‘pwned.txt’)(1);’",
                 r"x\u2019\u003BSet-Content\u0028\u2018pwned.txt\u2019\u0029\u00281\u0029"
                 r"\u003B\u2019", id="curly-single-quotes"),
    pytest.param("say-“hi”", r"say-\u201Chi\u201D", id="curly-double-quotes"),
    pytest.param("it's", r"it\u0027s", id="single-quote"),
    pytest.param('a"b', r"a\u0022b", id="double-quote"),
    pytest.param("a|b", r"a\u007Cb", id="pipe"),
    pytest.param("a<b>c", r"a\u003Cb\u003Ec", id="angle-brackets"),
    pytest.param("a$HOME", r"a\u0024HOME", id="dollar"),
    pytest.param("a`id`", r"a\u0060id\u0060", id="backtick"),
    pytest.param("a;b", r"a\u003Bb", id="semicolon"),
    pytest.param("a&b", r"a\u0026b", id="ampersand"),
    pytest.param("fix(2)", r"fix\u00282\u0029", id="parentheses"),
    pytest.param("%PATH%", r"\u0025PATH\u0025", id="percent"),
    pytest.param("a\u00a0b\u3000c", r"a\u00A0b\u3000c", id="spaces-like"),
    pytest.param("a\u0085b", r"a\u0085b", id="control"),
    pytest.param("a\u202eb\u2014c", r"a\u202Eb\u2014c", id="bidi-and-dash"),
    pytest.param("a\U000e0041b", r"a\U000E0041b", id="format-outside-the-bmp"),
    pytest.param("🔐-login", "🔐-login", id="emoji"),
    pytest.param("café-2", "café-2", id="non-ascii-letter"),
])
def test_an_unsafe_name_is_shown_escaped_and_never_put_in_a_command(repo, name, shown):
    branch, full = f"feature/{name}", f"refs/remotes/origin/feature/{name}"

    def check(warning):
        assert f"origin/feature/{shown}" in warning
        assert f"`git symbolic-ref {ALIAS} refs/remotes/origin/<branch>`" in warning
        assert QUOTE_IT in warning and warning.count("git symbolic-ref") == 1
        assert full not in warning and (name == shown or name not in warning)
        assert not [c for c in name if not c.isascii() and c not in shown and c in warning]

    delete = make_rival(repo, branch)                       # a newer branch to suggest
    [w] = warnings(repo)
    check(w)
    git(repo, "symbolic-ref", ALIAS, f"origin/{branch}")    # its short name: git can expand it
    [w] = warnings(repo)
    assert "does not resolve" in w
    check(w)
    git(repo, "symbolic-ref", ALIAS, full)                  # the alias's own branch, gone
    delete()
    [w] = warnings(repo)
    assert "does not exist here" in w
    check(w)


def test_an_unsafe_target_is_shown_escaped_and_a_safe_rival_still_gets_the_command(repo):
    commit_on(repo, "feature/a&b", NOW - 30 * DAY)
    git(repo, "symbolic-ref", ALIAS, "refs/remotes/origin/feature/a&b")
    commit_on(repo, "integration/staging-2", NOW - 2 * DAY)
    [w] = warnings(repo)
    assert r"points to origin/feature/a\u0026b, which has had no commit since" in w
    assert r"if origin/feature/a\u0026b is retired" in w and "a&b" not in w
    assert f"`git symbolic-ref {ALIAS} refs/remotes/origin/integration/staging-2`" in w


def test_an_unsafe_follow_match_is_shown_escaped(repo):
    write_config(repo, alias_stale_days=0, follow="origin/feature/*")
    commit_on(repo, "feature/a&b", NOW - 2 * DAY)
    [w] = warnings(repo)
    assert r"but origin/feature/a\u0026b matches" in w and "a&b" not in w
    assert f"`git symbolic-ref {ALIAS} refs/remotes/origin/<branch>`" in w and QUOTE_IT in w


def test_an_unsafe_local_follow_match_gets_the_local_placeholder(repo):
    write_config(repo, follow="staging-*")
    commit_on(repo, "staging-2&x", NOW - 2 * DAY, ref_prefix="refs/heads/")
    [w] = warnings(repo)
    assert r"but staging-2\u0026x matches" in w and "staging-2&x" not in w
    assert f"`git symbolic-ref {ALIAS} refs/heads/<branch>`" in w and QUOTE_IT in w


@pytest.mark.parametrize("target, rival_prefix, blank", [
    pytest.param("refs/remotes/origin/integration/staging-1", "refs/remotes/origin/",
                 "refs/remotes/<remote>/<branch>", id="remote-rival"),
    pytest.param("refs/remotes/origin/integration/staging-1", "refs/heads/",
                 "refs/heads/<branch>", id="local-rival"),
    pytest.param("refs/remotes/origin/gone", None, "refs/remotes/<remote>/<branch>",
                 id="missing-target"),
    pytest.param("origin/integration/staging-1", None, "refs/remotes/<remote>/<branch>",
                 id="short-name"),
    pytest.param("origin/typo", None, "refs/remotes/<remote>/<branch>", id="short-typo"),
])
def test_an_unsafe_alias_gets_a_command_of_placeholders_only(repo, target, rival_prefix, blank):
    alias = "refs/code-index/a$(id)"
    git(repo, "config", "remote.origin.url", "https://example.invalid/r.git")
    git(repo, "symbolic-ref", alias, target)
    if rival_prefix:
        write_config(repo, follow="*integration/staging-*")
        commit_on(repo, "integration/staging-2", NOW - 2 * DAY, ref_prefix=rival_prefix)
    found = warnings(repo, alias)
    assert found
    for w in found:
        assert r"alias refs/code-index/a\u0024\u0028id\u0029 " in w and "a$(id)" not in w
        assert f"`git symbolic-ref <alias> {blank}`" in w and QUOTE_IT in w


@pytest.mark.parametrize("target, rival", [
    pytest.param("refs/remotes/or$gin/main", "main-2", id="rival"),
    pytest.param("refs/remotes/or$gin/gone", None, id="missing-target"),
    pytest.param("or$gin/typo", None, id="short-typo"),
])
def test_an_unsafe_remote_name_is_left_out_of_the_command(repo, target, rival):
    git(repo, "config", "remote.or$gin.url", "https://example.invalid/r.git")
    commit_on(repo, "main", NOW - 30 * DAY, ref_prefix="refs/remotes/or$gin/")
    git(repo, "symbolic-ref", ALIAS, target)
    if rival:
        commit_on(repo, rival, NOW - 2 * DAY, ref_prefix="refs/remotes/or$gin/")
    [w] = warnings(repo)
    assert f"`git symbolic-ref {ALIAS} refs/remotes/<remote>/<branch>`" in w
    assert QUOTE_IT in w and "or$gin" not in w and r"or\u0024gin/" in w


# ── names are read whole ─────────────────────────────────────────────────────
# str.splitlines ends a line at U+0085 and U+2028, and str.strip drops a U+0085.

CUT_NAMES = [
    pytest.param("a\u0085b", r"a\u0085b", id="u0085"),
    pytest.param("a\u2028b", r"a\u2028b", id="u2028"),
    pytest.param("end\u0085", r"end\u0085", id="ends-in-u0085"),
]


@pytest.mark.parametrize("name, shown", CUT_NAMES)
def test_a_rival_name_is_not_cut(repo, name, shown):
    commit_on(repo, f"feature/{name}", NOW - 2 * DAY)
    [w] = warnings(repo)
    assert f"while origin/feature/{shown} has commits from" in w


@pytest.mark.parametrize("name, shown", CUT_NAMES)
def test_a_target_name_is_not_cut(repo, name, shown):
    commit_on(repo, f"feature/{name}", NOW - 30 * DAY)
    git(repo, "symbolic-ref", ALIAS, f"refs/remotes/origin/feature/{name}")
    commit_on(repo, "integration/staging-2", NOW - 2 * DAY)
    [w] = warnings(repo)
    assert f"points to origin/feature/{shown}, which has had no commit since" in w


# ── what a follow glob picks up ──────────────────────────────────────────────

@pytest.mark.parametrize("pattern, suggested", [
    ("origin/integration/staging-????-??-??", "staging-2026-12-01"),
    ("origin/integration/staging-*", "staging-2026-12-01-99"),     # a bot's suffixed branch
])
def test_question_marks_in_follow_leave_out_a_suffixed_branch(repo, pattern, suggested):
    write_config(repo, alias_stale_days=0, follow=pattern)
    commit_on(repo, "integration/staging-2026-11-15", NOW - 30 * DAY)
    git(repo, "symbolic-ref", ALIAS, "refs/remotes/origin/integration/staging-2026-11-15")
    commit_on(repo, "integration/staging-2026-12-01", NOW - 5 * DAY)
    commit_on(repo, "integration/staging-2026-12-01-99", NOW - 1 * DAY)
    [w] = warnings(repo)
    assert f"but origin/integration/{suggested} matches" in w
    assert printed_command(w)[-1] == f"refs/remotes/origin/integration/{suggested}"


# ── the check never stops the server ─────────────────────────────────────────

@pytest.fixture
def broken_check(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(index_location, "alias_warnings", boom)


def test_an_unexpected_error_does_not_break_the_instructions(retired, broken_check):
    import MCPServer
    text = MCPServer._server_instructions(str(retired))
    assert text.startswith("This code index reflects") and "WARNING" not in text


def test_an_unexpected_error_does_not_break_index_status(status, broken_check):
    out = status()
    assert "⚠️ ALIAS:            alias check skipped: boom" in out
    assert "tier3_vectors:" in out and "files with content changed since" in out
