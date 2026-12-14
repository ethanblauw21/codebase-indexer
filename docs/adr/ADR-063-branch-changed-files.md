# ADR-063: Mark Search Hits in Files the Caller's Branch Changed

**Status:** accepted (merged in #114, 2026-12-11)
**Date:** 2026-12-11
**Branch:** `feature/adr-063-branch-changed-files`
**Reviewer:** @edb
**Backlog:** [B-066](../backlog.md#b-066) option 1
**Related:** [B-052](../backlog.md#b-052) (left this gap open), [ADR-042](./ADR-042-index-a-commit.md) (git-mode source), [ADR-050](./ADR-050-symbol-table-read-tools.md) (`changed_symbols`, whose diff code this reuses), [ADR-056](./ADR-056-reindex-reports-freshness-against-its-source.md) (never compare against the folder's `HEAD` in git mode; quote no commit in the instructions), [ADR-060](./ADR-060-format-json.md) (`format="json"`)

## Context

The index covers one base ref (git mode, ADR-042) or one folder. A session working on a branch is
told to `Read` every file its branch changed, and it follows that so closely that it never calls the
index. On 2026-11-02 two live repos (InventoryApp-V2 on `origin/flowchart` and short-lived fix
branches; GanttWebApp in worktrees off `master` and `staging`) answered every question with
`git show` and `git grep` against their branch, and made no index call at all (B-066). Their
base indexes were right. What they lacked was a way to tell which hits to trust.

B-066 ranks two answers. Option 1 asks git which files the branch changed and tells the caller which
hits those are; it needs no embedding. Option 2 embeds the branch's changed files into a side index and
merges it at query time. The survey found that short-lived branches need only option 1.

## Decision

This ADR builds **B-066 option 1**.

- **`ref` is an optional argument** of `semantic_code_search` and `investigate_architecture`: a branch,
  tag or commit. Left out, both tools run the code they run today and print byte-for-byte what they
  print today, in text and in JSON.
- **The changed files are `git diff --name-only <index commit>...<ref>`**: the files `ref` changed since
  it left the indexed code, from the merge base of `ref` and the index commit. The helper checks `ref`
  with `_check_ref_shape` and `_verify_ref` before any other git call, and runs every git call through
  `_git_run` (so `_GIT_TIMEOUT` applies). A bad or unknown `ref` raises, before any search runs; it is
  never answered with unmarked results.
- **Which index commit.** Chosen the way `changed_symbols` chooses its side, from `index_meta`. In git
  mode (`source` starts with `git:`) it is the recorded `last_indexed_commit`; with none recorded the
  call raises, and in git mode nothing falls back to the folder's `HEAD` (ADR-056). In worktree mode it
  is the folder's `HEAD`. When git finds no merge base (unrelated histories), the diff runs between
  the index commit and `ref` directly, so every file that differs counts as changed.
- **Paths are named as the index stores them:** repo-relative, POSIX, from the server's folder
  (`--relative`, `core.quotePath=false`, NUL-separated). The diff runs with `--no-renames`, so a file
  the branch deleted or renamed away is listed under its old path. The index may still hold hits in
  it, and those must be marked too.
- **Hits in changed files are marked and kept, not dropped** (@edb, 2026-12-11: "Mark and keep").
  Dropping would cost recall, and a marked hit still tells the caller where to look and when the base
  is still good. A marked hit reads `changed on `<ref>`: Read it at that ref`.
  - `semantic_code_search` text: on the hit's `--- FILE: … ---` line, and on its entry in the list
    of hits that did not fit the budget. The mark is part of the block, so the token budget counts it.
  - `semantic_code_search` JSON: only when `ref` is given, each hit and each skipped entry gets
    `"changed_on_ref": true|false`, and the object gets `ref`, `changed_files` (a count) and
    `changed_without_hits` (a list of paths, capped at 50). Without `ref` the keys are exactly `query`,
    `warning`, `hits`, `max_tokens` and `skipped`, as now.
  - `investigate_architecture`: each marked `<evidence>` tag gets `changed_on="<ref>"` and the same
    line inside it, and a section lists the changed files that have no hits. The same path set marks
    both tools.
- **Changed files with no hit are listed by path.** A file the branch added is not in the index at all,
  so it can't be a hit; it is exactly the file a caller must `Read`. "No hit" means no retrieved chunk
  (kept or skipped) in that file. The list is capped at 50 paths with a count of the rest.
- **The server instructions and both tools' docstrings tell a session on a branch to pass `ref`**
  instead of skipping the index or reading around it. They name no commit (ADR-056). Uncommitted edits
  are still not covered, because a ref is a commit: the instructions keep telling the session to `Read`
  those.

**Out of scope:**

- **Option 2**, the per-branch overlay: nothing is embedded for the branch, and no index is written.
- **V2's `flowchart` second index** (B-066's "only one second index is wanted"). That is a separate
  rule for which index a session gets.
- **The grep-level pass over the changed files at `ref`** (B-066 option 1's last clause). It is a
  follow-up (@edb, 2026-12-11: "Follow up"). Listing the changed files with no hit already sends the
  caller to `Read` them.
- Other tools. `changed_symbols` is untouched.

## Consequences

**Better:** a session on a branch can use the index. It sees which hits are stale for its branch and
which are still good, instead of dropping the index altogether. Nothing is embedded, so the cost is
one `git merge-base` and one `git diff --name-only` per call. When `ref` is left out, nothing runs
that didn't run before.

**Worse:**
- A marked hit still shows the indexed text. The caller must `Read` the file at `ref` to see the
  branch's version. Without the grep pass, a changed file with no hit is only named.
- The diff is one-sided: files the base changed after `ref` left it are not marked, though a hit in
  one shows newer code than the branch has. Merge or rebase the base first.
- A branch that changes many files lists only the first 50 no-hit paths; the count says how many more.
- The marks are counted in the token budget, so a hit near the edge of the budget can be pushed into
  the "did not fit" list (where it is still marked) by the mark's own tokens.

## Implementation Log

- [x] Helper beside `_git_run`, `_check_ref_shape` and `_verify_ref` in `src/MCPServer.py`.
- [x] `semantic_code_search` and `investigate_architecture` take `ref`; text and JSON packing mark hits.
- [x] Docstrings and both branches of `_server_instructions()` say to pass `ref`.
      `tests/test_index_a_commit.py::test_instructions_name_the_ref_but_no_commit` asserted the old
      `git diff --name-only main...HEAD` hint, which the instructions no longer carry; it now asserts
      the pointer to `ref`. Its no-commit and length assertions are unchanged.
- [x] `tests/test_b066_branch_changed_files.py`.

### Test runs (2026-12-11, Windows, Python 3.14.4)

- Done-check (`tests/test_b066_branch_changed_files.py tests/test_symbol_tools.py
  tests/test_index_freshness.py tests/test_search_budget.py tests/test_dedupe_results.py -q`):
  **116 passed**.
- Tests that pin the instruction wording (`test_index_a_commit.py`, `test_index_writer_lock.py`,
  `test_safety_tool_surface.py`) with the new file: 85 passed.
- Full suite (`python -m pytest tests/ -q`): **1076 passed, 2 skipped, 1 failed**, 255 s.
  The one failure is `tests/test_adapter_snapshots.py::test_snapshot_matches_golden[sample.cpp]`
  (the C++ adapter's symbol order differs from its golden snapshot). **Pre-existing:** it fails the
  same way with `src/` and `tests/` checked out at the base commit e2e42ac, and this branch changes
  no `src/` file but `MCPServer.py`, which that test never imports.

### MCP Inspector run (2026-12-11)

`@modelcontextprotocol/inspector@2.8.0`, `--cli`, stdio, started through `cmd /c` with output
redirected to files. Server env: `-e CODE_INDEXER_DEVICE=cpu -e HF_HUB_OFFLINE=1` (plus `HF_HOME`
for the local model cache). The index is a scratch repo under `%TEMP%\b066-insp-ZKuPFc`: `main`
holds `pkg/lib.py` and `pkg/stay.py`; branch `work` edits `pkg/lib.py` and adds `pkg/new.py`.
The index was built from that folder with `HF_HUB_OFFLINE=1 CODE_INDEXER_DEVICE=cpu` (101 s, 2
files); it is not this repo's index or a live one. `reindex` was never called. Shape of each
command:

```
cd /d %TEMP%\b066-insp-ZKuPFc && npx -y @modelcontextprotocol/inspector@2.8.0 --cli python src\MCPServer.py \
  -e CODE_INDEXER_DEVICE=cpu -e HF_HOME=<cache> -e HF_HUB_OFFLINE=1 \
  --method tools/call --tool-name semantic_code_search \
  --tool-arg "query=how is the order total calculated" --tool-arg ref=work
```

| Call | Exit | Result |
|---|---|---|
| `tools/list --strict --format json` | 0 | 17 tools; `ref` is an optional string on `semantic_code_search` and `investigate_architecture`; every tool but `reindex` has `readOnlyHint: true`; the two edited descriptions are 712 and 876 characters (the longest, `map_module_communities`, is 1,266 and unchanged) |
| `index_status` | 0 | 2 files, vectors equal chunk rows, `last_indexed_commit` equals the scratch repo's `HEAD` (`main`) |
| `semantic_code_search` without `ref` | 0 | no mark, no branch line, nothing after the hits |
| `semantic_code_search` with `ref=work` | 0 | marks and note below |
| same, `format=json` | 0 | `changed_on_ref` on each hit; new top-level keys below |
| `semantic_code_search` with `ref=-x` | 5 | `isError: true`: `ref '-x' is not a git ref (refs cannot start with '-' or contain whitespace or control characters)` |
| `investigate_architecture` with `ref=work` | 0 | `changed_on="work"` on the `pkg/lib.py` evidence; `pkg/new.py` listed |

`semantic_code_search` with `ref=work` (text):

```
Branch `work`: 2 file(s) changed since the indexed code; hits in them are marked.

--- FILE: pkg/lib.py | SCOPE: pkg/lib.py::calculate_order_total | changed on `work`: Read it at that ref ---
...
--- FILE: pkg/stay.py | SCOPE: pkg/stay.py::format_invoice ---
...
[Note: 1 file(s) changed on `work` have no hit here; Read them at that ref:]
  - pkg/new.py
```

With `format=json`: the `pkg/lib.py` hits carry `"changed_on_ref": true`, the `pkg/stay.py` hits
`"changed_on_ref": false`, and the object ends `"ref": "work", "changed_files": 2,
"changed_without_hits": ["pkg/new.py"]`. Without `ref` the object keeps its five keys (`query`,
`warning`, `hits`, `max_tokens`, `skipped`); `tests/test_b066_branch_changed_files.py` pins that,
and the Inspector run did not call the JSON form without `ref`.

The raw outputs are in the link's `files/inspector/` folder, outside the repo.
