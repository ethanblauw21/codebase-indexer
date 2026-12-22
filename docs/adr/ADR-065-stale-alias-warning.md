# ADR-065: Warn When a Git-Mode Alias Points at a Retired or Missing Branch

**Status:** proposed
**Date:** 2026-12-22
**Branch:** `cloud/b068-stale-alias-warning`
**Reviewer:** @edb
**Backlog:** [B-068](../backlog.md#b-068)
**Related:** [ADR-042](./ADR-042-index-a-commit.md) (git-mode source), [ADR-056](./ADR-056-reindex-reports-freshness-against-its-source.md) (freshness against the indexed ref), [B-066](../backlog.md#b-066)

## Context

A git-mode index reads `[indexer] source = "git:<ref>"`. GanttWebApp sets `<ref>` to an alias, a
symbolic ref set by hand (`git symbolic-ref refs/code-index/target
refs/remotes/origin/integration/staging-<date>`). Each cycle a new staging branch is cut. The old
one stops moving, the alias still points at it, and the index stays "current" with a branch nobody
works on. `index_status` reports a finished run on the alias, and the server's instructions line
names the alias's target, so nothing looks wrong.

## Decision

- **One check, `index_location.alias_warnings(repo_path, ref)`.** It returns a list of warning
  strings, empty when there is nothing to say. `index_status` prints each as a `⚠️ ALIAS:` line,
  and `_server_instructions()` puts each in front of the git-mode instructions as `⚠️ WARNING: …`.
  It only reads (`git symbolic-ref`, `log`, `rev-parse`, `for-each-ref`); it never moves the alias.
- **Only an alias is checked.** If `git symbolic-ref -q <ref>` fails, `<ref>` is a plain branch
  or ref and the check returns nothing.
- **Trigger 1, B-068's age rule.** The target is a remote-tracking branch (`refs/remotes/<remote>/…`),
  its tip commit is more than `[indexer] alias_stale_days` days old (committer date), and another
  branch on the **same remote** has a newer tip. The warning names that branch and its date and
  gives the `git symbolic-ref` command to repoint.
- **Trigger 2, B-068's pattern rule.** `[indexer] follow` is a glob matched (case-sensitive
  `fnmatch`) against the short names of local and remote-tracking branches, for example
  `origin/integration/staging-*`. A match other than the target whose tip is newer than the
  target's warns. Both triggers can fire together.
- **A target that no longer exists warns.** If the alias points at a branch that was deleted or
  pruned, the warning says so; the index stays on the last commit it read. B-068's two triggers do
  not name this case, but the task's objective does ("a branch that no longer exists").
- **Config.** Two new `[indexer]` keys, shipped in `indexer.toml` with the code defaults
  (`tests/test_config_drift.py`): `alias_stale_days = 14` (`0` or less turns trigger 1 off) and
  `follow = ""` (off). B-068 wrote the pattern key as `[index] follow`; it lives under
  `[indexer]` beside `source` and `ref_poll_s`. A wrong type raises `ValueError`; `index_status`
  shows it as `alias check skipped: …`, and the instructions line drops the warning quietly.
- **Warn only; never auto-follow.** B-068's "watch for": following a pattern would switch to a new
  branch with a large diff without anyone asking. That stays @edb's call.

### Quieter choices where B-068 leaves a case open

Each gives no warning:

1. A plain (non-symbolic) ref, and `HEAD` or `<remote>/HEAD`: those are symbolic, but git moves
   them (the checkout, the remote's default branch); nobody sets them by hand.
2. An alias whose target is a local branch (`refs/heads/…`): no age check, because "the remote has
   newer commits elsewhere" has no remote to compare against. `follow` still applies.
3. Branches on other remotes, `<remote>/HEAD` and other symbolic refs, and non-commit refs are not
   rivals for trigger 1.
4. "Hasn't moved" is measured by the tip's committer date, not by the reflog (a fetch that moves
   nothing leaves no trace, and reflogs expire).
5. "Newer" means a strictly later committer date on the rival's tip.
6. Any git error (no repository, a timeout) means no warning.

## Consequences

**Better:** a session on a retired staging alias sees the warning in its first instructions and in
`index_status`, with the command that fixes it.
**Worse:** two to four extra `git` calls per `index_status` and per instructions build, each with a
10 s timeout (milliseconds on a normal repo). The instructions are built at connect, so a branch cut
mid-session shows only in `index_status`. With the default of 14 days, a target that is quiet for
two weeks while another branch on the remote moves (a feature branch, a hotfix) warns too; the
wording says "if … is retired", and `alias_stale_days = 0` turns that trigger off.

### Open for review

- The default `alias_stale_days = 14`. The quietest choice is `0` (off until a repo opts in).
- Whether trigger 1 should consider only branches that look like the target (same prefix), which
  `follow` already does when set.

## Implementation Log

- [x] `config.alias_stale_days()`, `config.follow_pattern()`; defaults shipped in `indexer.toml`;
      both keys added to `tests/test_config_drift.py`.
- [x] `index_location.alias_warnings()` and its git helpers.
- [x] `index_status` (`src/mcp_tools/maintenance.py`) prints `⚠️ ALIAS:` lines.
- [x] `_server_instructions()` (`src/MCPServer.py`) leads with `⚠️ WARNING:` lines.
- [x] New `tests/test_b068_stale_alias_warning.py` (22 tests), each on a throwaway git repo with
      dated commits: both triggers, thresholds, rivals that don't count, a deleted target, a plain
      ref and `HEAD`, outside a repository, bad config, the instructions line and `index_status`.
- [x] Test runs recorded (below).

**2026-12-22, tests** (Linux cloud container, CPU, `HF_HUB_OFFLINE=1`; no model downloads):
- `python -m pytest tests/test_b068_stale_alias_warning.py tests/test_config_drift.py -q`: **33 passed**.
- `python -m pytest --tb=short -q` on this branch: **1108 passed, 51 failed, 2 skipped** (165.7 s).
- The same command on the base commit `c70d252` (a separate worktree): **1086 passed, 51 failed,
  2 skipped**. The 51 failures are the same tests on both. 33 of them raise "couldn't connect to
  huggingface.co" (tokenizer and model files, not reachable from this container); the rest are in
  the same model-backed indexing and summarization tests (`test_two_pass_summarization`,
  `test_summary_index`, `test_heal_missing_vectors`, `test_index_a_commit`, …). None is in a file
  this branch changes.
- `flake8 src` with CI's flags (`.github/workflows/ci.yml`): clean. Bare `flake8 src` (79-column
  default) is not clean on the base either; the branch adds only E501 lines, none over 120 columns.
