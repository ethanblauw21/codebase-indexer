"""B-068: a git-mode index on an alias ref warns when the alias's branch is retired.

GanttWebApp indexes ``refs/code-index/target``, a symbolic ref re-pointed by hand at
each new ``integration/staging-<date>`` branch. When nobody re-points it, the index
stays current with last cycle's branch and ``index_status`` looked fine. Now
``index_status`` and the server's instructions warn when the alias's target:

- no longer exists (deleted, or pruned by a fetch);
- has had no commit for ``alias_stale_days`` while its remote has newer commits on
  another branch;
- is older than a branch matching ``[indexer] follow``.

Also when the alias does not resolve because it was set as a short name. The check is
advisory: a git or check error gives no warning and never stops the server.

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
    lines = ["[indexer]", f'source = "git:{ALIAS}"']
    for key, value in indexer_keys.items():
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
    assert "integration/staging-1" in w and "no longer exists" in w
    assert f"Repoint it with `git symbolic-ref {ALIAS}" in w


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


def test_an_emoji_rival_branch_is_named(repo):
    commit_on(repo, LOCKED, NOW - 2 * DAY)
    [w] = warnings(repo)
    assert f"origin/{LOCKED}" in w and f"refs/remotes/origin/{LOCKED}" in w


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
    pytest.param("integration/fix(2)", "refs/remotes/origin/", {}, id="shell-characters"),
    pytest.param("integration/staging-2", "refs/remotes/origin/",
                 {"alias_stale_days": 0, "follow": "origin/integration/*"}, id="follow-remote"),
    pytest.param("integration/staging-2", "refs/heads/",
                 {"follow": "integration/*"}, id="follow-local"),
])
def test_the_printed_command_leaves_an_alias_that_resolves(repo, branch, prefix, keys):
    write_config(repo, **keys)
    commit_on(repo, branch, NOW - 2 * DAY, ref_prefix=prefix)
    [w] = warnings(repo)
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
    assert "no longer exists" in w
    assert f"`git symbolic-ref {ALIAS} {placeholder}`" in w and " <branch>" not in w


def test_an_alias_set_to_a_short_name_does_not_resolve(repo):
    # git accepts it (exit 0) and `origin/new` resolves on its own, but the alias doesn't.
    commit_on(repo, "new", NOW - 1 * DAY)
    git(repo, "symbolic-ref", ALIAS, "origin/new")
    [w] = warnings(repo)
    assert "does not resolve" in w and "full refname" in w and "no longer exists" not in w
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
