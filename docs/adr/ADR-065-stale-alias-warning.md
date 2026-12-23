# ADR-065: Warn When a Git-Mode Alias Points at a Retired or Missing Branch

**Status:** accepted (merged 2026-12-23)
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
  It only reads (`git symbolic-ref`, `log`, `rev-parse`, `for-each-ref`, `remote`); it never
  moves the alias. Git output is decoded as UTF-8 with `errors="replace"` (here and in
  `ref_display`), so a branch name outside the Windows locale codec cannot crash the server.
- **Only an alias is checked.** If `git symbolic-ref -q <ref>` fails, `<ref>` is a plain branch
  or ref and the check returns nothing.
- **Trigger 1, B-068's age rule, off until a repo sets `alias_stale_days`.** The target is a remote-tracking branch (`refs/remotes/<remote>/…`),
  its tip commit is more than `[indexer] alias_stale_days` days old (committer date), and another
  branch on the **same remote** has a newer tip. The warning names that branch and its date.
- **Trigger 2, B-068's pattern rule.** `[indexer] follow` is a glob matched (case-sensitive
  `fnmatch`) against the names of local and remote-tracking branches without `refs/heads/` or
  `refs/remotes/`, for example `origin/integration/staging-*`. A match other than the target whose
  tip is newer than the target's warns. Both triggers can fire together.
- **`follow` never points backwards.** When the target itself matches `follow`, a match counts only
  if its tip is newer **and** its name sorts after the target's. Names are compared without
  `refs/heads/` or `refs/remotes/<remote>/`, with digit runs as numbers (`staging-10` after
  `staging-9`); an equal name does not count. So a late hotfix on an old staging branch is not
  suggested, and trigger 1 ignores such a branch too (rivals that do not match `follow` are chosen
  as before). When the target does not match `follow`, only the newer-tip rule applies. Of several
  matches, the warning names the one that sorts last, not the one with the latest tip.
  **Limit:** a series whose names do not sort in time order may get no `follow` warning.
  **Limit:** a loose glob also matches suffixed branches. `staging-*` can pick a bot's
  `staging-2026-12-01-99`, which sorts after `staging-2026-12-01`; `staging-????-??-??` matches
  only the dated names.
- **An alias that does not resolve warns.** The check resolves the alias itself, not only its
  target's text. If the target is a full refname, the warning says the branch does not exist here
  (deleted, pruned or not fetched yet): the check never fetches, so it can't tell which. If not, the
  alias was set as a short name (git accepts `git symbolic-ref <alias> origin/new` with exit 0, but
  the alias then resolves to nothing): the warning says the alias does not resolve and that the full
  refname is needed. Either way the index stays on the last commit it read. B-068's two triggers do
  not name this case, but the task's objective does (a missing branch).
- **A command is complete only when it is safe to paste.** Git allows `'`, `$`, `;`, `&`, `(` and
  curly quotes in ref names, and no one quoting is right for Git Bash, PowerShell and cmd.exe alike.
  So there is no quoting: `git symbolic-ref <alias> <full refname>` (`refs/remotes/…`, or
  `refs/heads/…` for a local `follow` match) is printed, unquoted, only when the alias and the
  refname both match `[A-Za-z0-9][A-Za-z0-9._/-]*` as a whole. Otherwise, and when there is no
  branch to name, the command holds a placeholder, `refs/remotes/<remote>/<branch>` (or
  `refs/heads/<branch>` for a local match), and the warning asks for the branch's full refname,
  quoted for the user's shell. The remote is filled in when it is known and passes the same test.
  When the alias fails, every part is a placeholder, so nothing real follows `<alias>`, which a
  shell reads as a redirect.
- **Names in the text are escaped.** Every alias, target and rival name in the warning keeps its
  ASCII letters, digits and `._/-`, and its non-ASCII letters, marks, numbers and other symbols (so
  an emoji stays readable). Every other character (quotes, dashes, spaces, controls, format and bidi
  characters) is written `\uXXXX` or `\UXXXXXXXX`; git forbids a backslash in names, so that is
  unambiguous. Comparisons and git calls use the names as git has them, and git's output is split
  on `\n` only, so a name holding U+0085 or U+2028 is read whole. This covers the warning only:
  `ref_display`'s `(→ <target>)` still shows the target as git has it.
- **Git errors give no warning.** A timeout, a git that fails to start, or an unexpected exit code
  is silence. "Does not exist here" and "does not resolve" need git's positive answer that the ref
  is missing (`git rev-parse --verify --quiet` exiting 1).
- **Config.** Two new `[indexer]` keys, shipped in `indexer.toml` with the code defaults
  (`tests/test_config_drift.py`): `alias_stale_days = 0` (trigger 1 is off at `0` or less;
  fractions count, so `0.5` is half a day; `inf`, `-inf` and `nan` are refused) and `follow = ""`
  (off). B-068 wrote the pattern key as `[index] follow`; it lives under `[indexer]` beside
  `source` and `ref_poll_s`. A wrong type or a non-finite number raises `ValueError`.
- **The check never stops the server.** Any exception from it is caught at both call sites:
  `index_status` shows `alias check skipped: …` in an otherwise full report, and the instructions
  keep their normal text without the warning.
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
7. An alias that resolves to something that is not a commit: the ref exists, so it is not reported
   as missing.

## Consequences

**Better:** when the retired branch is gone, or the repo sets `follow` or `alias_stale_days`, a
session on a retired staging alias sees the warning in its first instructions and in
`index_status`, with the command that fixes it (with a placeholder where a name is unsafe to paste).
**Worse:** three to five extra `git` calls per `index_status` and per instructions build, each with a
10 s timeout (milliseconds on a normal repo). The instructions are built at connect, so a branch cut
mid-session shows only in `index_status`. With `alias_stale_days` set to, say, 14, a target that is quiet for
two weeks while another branch on the remote moves (a feature branch, a hotfix) warns too; the
wording says "if … is retired". That is why the trigger is off by default (2026-12-23). With it off
and no `follow` set, a retired branch that still exists here gives no warning.

### Open for review

- Whether trigger 1 should be on by default, and at how many days.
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

**2026-12-23, review-fix round** (Windows 11, Python 3.14.4, CPU with `CUDA_VISIBLE_DEVICES=-1`,
`HF_HUB_OFFLINE=1`, `PYTHONUTF8` unset):
- [x] Fixed: UTF-8 decoding (a `feature/🔐-login` remote branch killed the server at import), the
      `<branch>` placeholder in the command, an alias set to a short name going unreported,
      `alias_stale_days` `inf`/`nan`/fractions, git errors reported as a deleted branch, `follow`
      and the age rule suggesting an older branch, and call sites that caught only `ValueError`.
- `python -m pytest tests/test_b068_stale_alias_warning.py tests/test_config_drift.py
  tests/test_index_a_commit.py -q`: **80 passed** (86.9 s).
- The new tests on the old code: the tree of `c201c27` extracted to a temp folder, this branch's
  test file copied over it, and that file run there: **26 failed, 23 passed**. The 26 are every new
  test but one; the 23 are the 22 earlier tests and `test_a_target_outside_follow_needs_only_a_newer_tip`,
  which guards behaviour that did not change.
- `flake8 src` with CI's flags: clean.
- MCP Inspector 2.8.0 (`--cli`, stdio), on a throwaway git-mode repo with a
  `origin/feature/🔐-login` branch and an alias on a 30-day-old staging branch, its small index
  built with the fake embedder and summaries off. The remote-tracking branches came from cloning a
  scratch source repo. `tools/list --strict` exited 0 (17 tools; `index_status` keeps
  `readOnlyHint`). `index_status` returned `isError: false` with a `⚠️ ALIAS:` line whose command is
  `git symbolic-ref refs/code-index/target refs/remotes/origin/feature/🔐-login`.
  `since=garbage` returned `isError: true`.

**2026-12-23, review-fix round 2** (same machine and environment):
- [x] Fixed: (1) `shlex.quote` quoting was wrong for PowerShell and cmd.exe (a curly quote ends a
      PowerShell string), replaced by the allowlist, placeholders and escaped names; (2)
      `str.splitlines` and `.strip()` cut names holding U+0085 or U+2028; (3) a branch never
      fetched here was reported as deleted; (4) `indexer.toml` now warns that `staging-*` can pick a
      suffixed branch.
- `python -m pytest tests/test_b068_stale_alias_warning.py tests/test_config_drift.py
  tests/test_index_a_commit.py -q`: **118 passed** (260 s).
- The new test file on b553d0e's `src/` (that tree extracted to a temp folder, this test file
  copied over it): **41 failed, 46 passed**. Fix 1: 30 (the 18
  `test_an_unsafe_name_is_shown_escaped_…` cases, the unsafe target, follow, local, alias (5) and
  remote (3) tests, and the emoji rival). Fix 2: 6 (`test_a_rival_name_is_not_cut`,
  `test_a_target_name_is_not_cut`). Fix 3: 5 (`test_a_never_fetched_branch_is_not_called_deleted`,
  `test_a_target_that_no_longer_exists_warns` and the three missing-target cases). The two fix 4
  glob tests pass there: they confirm existing behaviour.
- The fix 2 tests also expect escaped names, so fix 2 alone was checked: on a copy of the new
  `src/` with only `splitlines()` and `.strip()` put back, **7 failed, 80 passed** (the six above and
  the `control` unsafe-name case).
- `flake8 src` with CI's flags: clean.
- MCP Inspector 2.8.0 (`--cli`, stdio), on a throwaway git-mode repo with no index built and a rival
  branch `origin/feature/x’;Set-Content(‘pwned.txt’)(1);’`. `tools/list --strict` exited 0 (17 tools;
  `index_status` keeps `readOnlyHint`). `index_status` returned `isError: false` with a `⚠️ ALIAS:`
  line showing the name as `\u`-escapes and the command with `refs/remotes/origin/<branch>`.
  `since=garbage` returned `isError: true`.
- [x] 2026-12-23: `alias_stale_days` now defaults to `0`, so trigger 1 is off until a repo sets it.
  `tests/test_b068_stale_alias_warning.py` and `tests/test_config_drift.py`: 98 passed.
