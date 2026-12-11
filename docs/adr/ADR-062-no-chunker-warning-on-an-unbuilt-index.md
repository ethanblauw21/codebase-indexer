# ADR-062: No Chunker Warning on an Index That Was Never Built

**Status:** proposed
**Date:** 2026-12-11
**Branch:** `fix/b072-unbuilt-index-warning`
**Reviewer:** @edb
**Backlog:** [B-072](../backlog.md#b-072)
**Related:** [B-029](../backlog.md#b-029) (the chunker version marker), [ADR-025](./ADR-025-index-freshness-metadata.md) §4 (`last_verified_at` means a build finished), [ADR-056](./ADR-056-reindex-reports-freshness-against-its-source.md) (same class of misleading advice, B-070)

## Context

`chunker_version_warning(db)` reads `chunker_version` from `index_meta`. When the key is absent it
says the index "was built by a chunker older than v2" and advises a full re-index. An absent key
means two different things: an index built before B-029 recorded the version (the case the wording
was written for), or an index where no build has ever finished. ADR-056's Inspector check on an
empty scratch folder (2026-11-02) showed the second case: `index_status` reported
`files_total: ?` and the "older than v2 … Run a full re-index" line, and `semantic_code_search` puts
the same line above its empty results (text) or in its `warning` field (`format="json"`). Nothing
exists to re-index "fully", and the claim is false. It bites on a new repo's first session.

ADR-025 §4 already defines "a build has finished here": `index_meta` has `last_verified_at`, written
only at the end of a completed run. `_index_built()` in `src/MCPServer.py` uses that test.

## Decision

- **The fix is in `chunker_version_warning()`, once.** When `last_verified_at` is absent it returns
  `None` before comparing versions. No tool gets its own special case, so `index_status`,
  `semantic_code_search` (text and JSON) and `run_incremental()`'s console line all follow.
- **`index_status` says what to do instead.** On an unbuilt index the `chunker_version:` line is
  replaced by `no index built yet; run \`reindex\``, and `files_total` reads `0` rather than `?`.
  Every other line, and the whole output on a built index, is unchanged.
- **A built index still warns.** With `last_verified_at` set and no `chunker_version` key (built
  before B-029), or an older version, the warning is exactly what it is today.
- **A first build killed midway reads as unbuilt.** It never wrote `last_verified_at`, so it gets
  "no index built yet; run `reindex`" instead of "chunker too old" (@edb, 2026-12-11: ok). The next
  run that finishes sets `last_verified_at` without recording a version (it is not a fresh build),
  so from then on the index warns as unknown-chunker, which is the protection B-029 wants.

## Consequences

**Better:** a new repo's first session no longer sends an agent to a full rebuild of nothing;
`index_status` gives the right next step and a real file count.
**Worse:** between a killed first build and the next completed run, the partial index carries no
chunker warning. It is labelled unbuilt instead, which is the more accurate statement, and the
first completed run restores the warning.

## Implementation Log

- [x] `chunker_version_warning()` returns `None` when `last_verified_at` is absent.
- [x] `index_status`: unbuilt wording and `files_total: 0`.
- [x] Killed-build test in `tests/test_chunker_version.py` updated with its reason: no warning
      after the kill, and a warning once the follow-up run completes.
- [x] New `tests/test_b072_unbuilt_index_warning.py`: unbuilt `index_status`; unbuilt
      `semantic_code_search` text and `format="json"` (`warning` is null); a built index with no
      `chunker_version` still warns in both the function and `index_status`; current version, no warning.
- [x] Test runs recorded (below).
- [x] MCP Inspector run on an empty scratch folder recorded (below).

**2026-12-11, tests** (Windows, CPU):
- `python -m pytest tests/test_b072_unbuilt_index_warning.py tests/test_chunker_version.py tests/test_index_status_since.py tests/test_index_state.py -q`:
  **20 passed**.
- `python -m pytest tests/ -q`: **1044 passed, 1 failed, 2 skipped** (277.9 s). The failure is
  `test_adapter_snapshots.py::test_snapshot_matches_golden[sample.cpp]` (a C++ `owns` edge differs
  from the golden). It fails the same way with this branch's two `src/` files restored to the base
  commit `11d2d8b` (1 failed, 5 passed in that file), so it predates this change. `tree-sitter-cpp` is
  unpinned in `pyproject.toml` and `requirements.txt`; a newer grammar is the likely cause. Not
  touched here.

**2026-12-11, MCP Inspector 2.8.0** (`--cli`, stdio). The server ran from a new empty folder under
`%TEMP%` (`b072-insp-*`, no `.code-index`, `git rev-parse` exit 128: not a repository). Each call
went through `cmd /c` (started from Node with `windowsHide`, because this session has no PowerShell
tool). The `.code-index` folder in the scratch folder afterwards is the empty `graph.db` that binding
creates (ADR-047). **`reindex` was never called.** Output JSON is kept outside the worktree, in the
link's `files/inspector/` folder.

```
cmd /c "cd /d %TEMP%\b072-insp-zqefA8 && npx -y @modelcontextprotocol/inspector@2.8.0 --cli python D:\worktrees\indexer\l-20261211-155413-f0eb\src\MCPServer.py -e CODE_INDEXER_DEVICE=cpu --method tools/list --strict --format json 1> 1_tools_list.json 2> 1_tools_list.err"
cmd /c "cd /d %TEMP%\b072-insp-zqefA8 && npx -y @modelcontextprotocol/inspector@2.8.0 --cli python D:\worktrees\indexer\l-20261211-155413-f0eb\src\MCPServer.py -e CODE_INDEXER_DEVICE=cpu --method tools/call --tool-name index_status 1> 2_index_status.json 2> 2_index_status.err"
cmd /c "cd /d %TEMP%\b072-insp-KgUm8y && npx -y @modelcontextprotocol/inspector@2.8.0 --cli python D:\worktrees\indexer\l-20261211-155413-f0eb\src\MCPServer.py -e CODE_INDEXER_DEVICE=cpu -e HF_HOME=D:\dev-cache\huggingface -e HF_HUB_OFFLINE=1 --method tools/call --tool-name semantic_code_search --tool-arg query=hello 1> 3_semantic_code_search_hfhome.json 2> 3_semantic_code_search_hfhome.err"
```

- `tools/list --strict --format json`: **exit 0**, 17 tools, 16 with `readOnlyHint` (all but `reindex`).
- `index_status`: **exit 0**, `isError: false`:
  ```
  --- INDEX STATUS ---
  last_verified_at:    (never recorded)
  files_total:         0
  no index built yet; run `reindex`
  last_indexed_commit: (none recorded)
  tier1_vectors:       0 (== chunk rows)
  ...
  ```
- `semantic_code_search query=hello`: **exit 0** (17.3 s), `isError: false`, text
  `"--- VECTOR DATABASE RESULTS FOR: 'hello' ---\n\n"` with no warning line.
- Extra: the same call with `format=json` (in `%TEMP%\b072-insp-Mnztoc`): **exit 0**, `isError: false`,
  `{"query": "hello", "warning": null, "hits": [], "max_tokens": 4000, "skipped": []}`.
- None of the outputs contains `older than v2`, `chunker v` or `full re-index`.
- Afterwards no `node` or `python` process whose command line names the Inspector, this worktree's
  `MCPServer.py` or a `b072-insp` folder was running.

**Notes:**
- **The first two `semantic_code_search` attempts timed out** (exit 1, Inspector's 60 s request
  limit), with only `-e CODE_INDEXER_DEVICE=cpu`. Inspector starts the server with a short list of
  allowed environment variables, so the server didn't get this machine's `HF_HOME`
  (`D:\dev-cache\huggingface`). It looked in the default `~/.cache/huggingface`, began downloading
  bge-code-v1 there ("Fetching 2 files: 0%"), and was killed. Passing `HF_HOME` and
  `HF_HUB_OFFLINE=1` with `-e` fixed it. A partial copy is in
  `C:\Users\edb\.cache\huggingface\hub\models--BAAI--bge-code-v1` (shard 2 and one `.incomplete`
  blob). Earlier Inspector runs may have written part of it. It is outside this repo and was left in
  place. Future Inspector runs that load a model on this machine
  need the same two `-e` values.
