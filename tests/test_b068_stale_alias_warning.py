"""B-068: a git-mode index on an alias ref warns when the alias's branch is retired.

GanttWebApp indexes ``refs/code-index/target``, a symbolic ref re-pointed by hand at
each new ``integration/staging-<date>`` branch. When nobody re-points it, the index
stays current with last cycle's branch and ``index_status`` looked fine. Now
``index_status`` and the server's instructions warn when the alias's target:

- no longer exists (deleted, or pruned by a fetch);
- has had no commit for ``alias_stale_days`` while its remote has newer commits on
  another branch;
- is older than a branch matching ``[indexer] follow``.

Every test builds a throwaway git repo; remote-tracking branches are made with
``git update-ref`` (no network, no clone). No model loads.
"""
from __future__ import annotations

import os
import subprocess
import time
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
