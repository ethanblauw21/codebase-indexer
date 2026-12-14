# ADR-061: Split `MCPServer.py`'s Tools into Modules by Intent

**Status:** accepted
**Date:** 2026-11-12
**Branch:** `feature/adr-061-split-mcpserver`
**Reviewer:** @edb
**Backlog:** [B-075](../backlog.md#b-075)
**Depends on:** #102 (ADR-057, B-076), #107 (ADR-059, B-074) and #108 (ADR-060, B-073). All three
edit the tools this moves, and all three are merged to master (checked 2026-12-11). So are
#113 (ADR-062) and #114 (ADR-063), which also edit `MCPServer.py`.
**Depended on by:** none yet

## Context

`src/MCPServer.py` is 3,861 lines on master (24ec19a, 2026-12-11; it was 3,540 when this was
written on 2026-11-12, before #102, #107, #108, #113 and #114 landed) and holds all 17 tools,
the `_tool` decorator, the ADR-047 `IndexState` snapshot, the shared retrieval helpers, the
watchdog and the server setup. Every tool change touches it.

Measured on the B-073 branch (tool bodies only):

| Group (`src/CLAUDE.md`) | Tools | Tool lines | Helpers used only by this group |
|---|---|---|---|
| Search | `semantic_code_search`, `find_similar_code` | 174 | `_fit_budget`, `_pack_json`, `_pack_results`, `_chunk_lines` |
| Lookup | `get_file_outline`, `get_symbol_source`, `changed_symbols` | 249 | `_indexed_path`, `_signature`, `_nesting`, `_locate`, `_match_symbols`, `_open_source`, `_source_label`, `_file_unchanged`, `_require_index`, `_git_run`, `_check_ref_shape`, `_verify_ref`, `_diff_hunks`, `_touched` (~290) |
| Impact | `analyze_blast_radius`, `detect_pattern_violations` | 281 | `_module_stem` |
| Tracing | `trace_data_flow`, `investigate_architecture`, `what_writes` | 454 | `_analyze_risks`, `_classify_relationship`, `_data_flow_rules`, `_rule_entry`, `_rule_match`, `_focused_snippet`, `_layer_tag`, `_trace_layer` (~190) |
| Discovery | `find_test_coverage`, `find_dead_code`, `find_unabstracted_collection_reads`, `map_module_communities`, `verify_candidate_edges` | 502 | `_get_test_patterns`, `_test_dir_relates` |
| Maintenance | `reindex`, `index_status` | 199 | `_reindex`, `_freshness_target` |

Each group with its own helpers is about 200 to 650 lines.

### The trap: tests patch `MCPServer`'s module globals

Tests replace `MCPServer` attributes about 50 times: `_ensure_indexes` (12), `_reload_indexes` (7),
`_search` (5), `_reindex` (5), `_db` (4), `_state` (3), and ten others once or twice. A tool moved to
`mcp_tools/lookup.py` that does `from MCPServer import _db` binds the real `_db` at import time.
`monkeypatch.setattr(M, "_db", fake)` then no longer reaches it. Some tests fail. Others pass while
reading whatever real state is there, which is worse.

### A second trap: `python src/MCPServer.py`

Run as a script, the module is `__main__`. A tool module that does `import MCPServer` then loads a
**second** copy, with its own `IndexState`, `_bound` and `_read_limiter`: the loose second state
ADR-047 removed.

## Decision

1. **A package `src/mcp_tools/`**, one module per group above: `search.py`, `lookup.py`,
   `impact.py`, `tracing.py`, `discovery.py`, `maintenance.py`. Each tool moves with the helpers only
   its group uses. Shared helpers stay in `MCPServer.py`: `_tool`, `IndexState`/`_bind_index`/
   `_ensure_indexes`, `_db`, `_index`, `_search`, `get_clean_scope`, `_texts_by_file`,
   `_caller_evidence`, `_import_relations`, `_is_anchor_path`, `_detect_layer`,
   `_require_built_index`, `OutputFormat`/`_check_format`/`_json`, plus the watchdog, instructions
   and `main`.
2. **Tool modules reach shared state through the module object, at call time.**
   `import MCPServer as srv` at the top, then `srv._db()`, `srv._search(...)` and
   `@srv._tool()`. Attribute lookup at call time means every existing `monkeypatch.setattr(M, …)`
   keeps working unchanged. Never `from MCPServer import _db`. A test enforces that: it parses
   each `mcp_tools/*.py` and fails on any `from MCPServer import`.
3. **`MCPServer.py` imports the tool modules last**, after the shared helpers exist, in today's
   tool order, so FastMCP registers the 17 tools in the same order and `tools/list` is
   byte-identical. It re-exports every tool and every helper a test patches or calls
   (`from mcp_tools.lookup import get_file_outline, _signature, …`), so `M.get_file_outline(...)`,
   the TUI and the tests keep calling plain functions.
4. **One copy of the module, however it starts.** `if __name__ == "__main__":` becomes
   `import MCPServer; MCPServer.main()`, so a script run uses the same module object the tool
   modules import. `code-indexer-serve = "MCPServer:main"` is unchanged.
5. **Size limit: 650 lines per tool module**, checked by a test. Tracing is the one near it. If it
   grows past the limit, `what_writes` moves to its own `plc.py` (it is unlike its group anyway:
   ADR-013, no retrieval).

## Consequences

**Better:** a tool change opens one 200–650-line file. Review diffs stop colliding in one file.
**Worse:** a circular import by design (MCPServer → mcp_tools → MCPServer), safe only because the
tool modules read `srv.*` at call time. Rule 2's test is what keeps it safe.
**Neutral:** no behaviour, schema or output change.

## Alternatives Considered

| Option | Why rejected |
|--------|-------------|
| Shared state in a new `server_state.py`, tests re-pointed at it | changes ~50 patch targets; a missed one passes silently against real state |
| `from MCPServer import …` in the tool modules | breaks every patch the tests rely on (above) |
| Split now, before #102 / B-074 / B-073 merge | all three PRs would have to be redone on moved code; the backlog item says do whichever lands first, then the other |
| One module per tool (17 files) | many 40-line files; the intent groups are what `src/CLAUDE.md` and the server instructions already use |

## Implementation Log

- [x] Inspector `tools/list --strict --format json` on master (24ec19a), saved as the baseline.
- [x] `src/mcp_tools/` with the six modules; move tools and group-only helpers; re-exports in `MCPServer.py`.
- [x] `__main__` runs `MCPServer.main()` through the imported module.
- [x] Tests: no `from MCPServer import` in `mcp_tools/`; each tool module ≤ 650 lines;
      `M.<tool> is mcp_tools.<group>.<tool>` for all 17; tools/list equals the baseline.
- [x] Full suite unchanged; Inspector `tools/list` byte-identical; one `tools/call` per module.
- [x] `src/CLAUDE.md` "MCP Tools" section names the modules.

### What was built (2026-12-11, on master 24ec19a)

`MCPServer.py` went from 3,861 to 1,139 lines. Seven modules in `src/mcp_tools/`, all under the
650-line limit: `search.py` 276, `impact.py` 294, `plc.py` 135, `maintenance.py` 417,
`lookup.py` 539, `discovery.py` 570, `tracing.py` 637, plus the 8-line `__init__.py`.

- **`plc.py` exists.** With `what_writes` in it, tracing would have been 763 lines, so `what_writes`
  went to `plc.py` (Decision 5). `tracing.py` is 637 lines without it.
- **The helper table above is out of date.** Helpers were measured at 24ec19a, not taken from the
  table. A helper used by more than one group stayed in `MCPServer.py`: `_git_run`, `_verify_ref` and
  `_check_ref_shape` (search, lookup and tracing all use them), and the ADR-063 branch-change helpers.
  A script checked every moved name against the other modules: 0 cross-group uses.
- **Patch targets.** Every name a test patches on `M` is reached from the tool modules as
  `srv.<name>`. `_reindex` and `_restore_index` moved with maintenance, are re-exported from
  `MCPServer`, and every call to them goes through `srv.`. The split test also parses each module and
  fails on a bare patch-target name, or on `srv.<patch target>` evaluated at import time (a decorator,
  a default value, a module-level statement). It skips a name that a function binds itself
  (`_reindex` has `with CodeDB(...) as _db`, which shadows the global); a negative control confirmed
  it still flags a real bare use. No `setattr(M, …)` line in `tests/` was removed or re-pointed.
- **`__main__`** is `import MCPServer; MCPServer.main()`. `tests/test_mcp_tools_split.py` runs
  `python src/MCPServer.py` over the wire and checks all 17 tools are served from one module.
  `pyproject.toml` is unchanged (`find_packages('src')` already finds `mcp_tools`).
- **Order of commits:** the baseline (`be91330`) and the split test (`29fe2fe`, red) come before the
  first commit that creates `src/mcp_tools/` (`2ff3845`, search). One group per commit after that.

### Existing tests changed (two files, 7 lines)

- `tests/test_deletion_guard.py::test_both_unattended_callers_pass_interactive_false` parsed
  `MCPServer.py` for `run_incremental(...)` calls. One of the two call sites is in `_reindex`, which
  moved, so it now parses `MCPServer.py` and `mcp_tools/maintenance.py`. It still asserts exactly two
  call sites, both with `interactive=False`.
- `tests/test_scan_policy.py::test_this_repo_scans_to_source_only` bounds the in-scope file count at
  200. The scan found 196 files at 24ec19a and finds 205 now (8 modules in `src/mcp_tools/` plus the
  split test), so the bound is 250. The incident it guards against was 613 files.

### Run 1: full suite

| Checkout | Result |
|---|---|
| Branch HEAD, the done-check (`pytest tests/ -q -p no:cacheprovider`, `sample.cpp` deselected) | **1083 passed, 2 skipped, 0 failed**, 1 deselected, exit 0 (347 s) |
| 24ec19a, pristine, same machine and drive (`D:\`), nothing deselected | 1076 passed, 2 skipped, **1 failed**: `test_snapshot_matches_golden[sample.cpp]` |

The difference, 1083 − 1076 = 7, is the 7 tests in `tests/test_mcp_tools_split.py`.

**The `sample.cpp` failure is already there at 24ec19a, and it depends on where the checkout lives,
not on this change.** `tools/capture_snapshots.py` sorts parse edges by `(source_fqn, target, kind)`
while `source_fqn` of an include edge is still the absolute file path, and only afterwards replaces
that path with the bare fixture name. The golden file was captured under a `C:\…` path, which sorts
before `Core::…` (`:` < `o`), so the three `#include` edges come first. Under a `D:\…` path they sort
after `Core::…` and the two lists differ in order only: both hold the same 15 edges. Evidence:

- 24ec19a in a worktree on `D:\`: fails. 24ec19a in a worktree under `C:\Users\…\Temp`: passes (4 of 4 runs).
- The branch HEAD on `D:\`: fails (4 of 4 runs, and under three `PYTHONHASHSEED` values).
- Each of the 8 commits from the search move (`2ff3845`) to the `src/CLAUDE.md` one (`0bd02c3`),
  checked out under `C:\`: passes. So no move changed it.

The fix would be to sort after `_portable` (in `tools/`, outside this change), so it is left alone.

### Run 2: Inspector `tools/list`

`@modelcontextprotocol/inspector@2.8.0`, `--cli --method tools/list --strict --format json`, started
with `cmd /c "… 1> out.json 2> out.err"`, the server run as `python src\MCPServer.py` (the script
path), working directory the scratch repo below, `CODE_INDEXER_DEVICE=cpu HF_HUB_OFFLINE=1`.

- Master (24ec19a, before any move): exit 0, 18,533 bytes.
- This branch: exit 0, 18,533 bytes, **`cmp` reports the two files byte-identical**.

The in-process check (`tests/fixtures/mcp_tools_list_baseline.json`, `asyncio.run(M.mcp.list_tools())`)
also matches, in order.

### Run 3: one `tools/call` per module, scratch index

Scratch git repo of 5 small Python files with an index built under `%TEMP%\adr061-a7d9\scratch-repo`
(`CODE_INDEXER_DEVICE=cpu HF_HUB_OFFLINE=1`; the embedder runs on the CPU for these queries). Same
Inspector, same script-path server. **`reindex` was never called**, against this repo's index or any
other: the maintenance check is `index_status`. A "valid" call returns a result; a "bad" call leaves out a required argument
(or gives `limit=abc`) and must come back as an MCP error, which FastMCP raises while it validates the
arguments, before the tool body runs. So the bad calls check registration and schema, the valid calls
check the moved code.

| Module | Tool | Valid call | Bad call |
|---|---|---|---|
| `search.py` | `semantic_code_search` | exit 0, `isError` false: ranked results, with `src/storage.py::save_order` first | exit 5, `isError` true: `query` required |
| `lookup.py` | `get_file_outline` | exit 0: `src/orders.py` outline, 3 symbols | exit 5: `file` required |
| `impact.py` | `analyze_blast_radius` | exit 0: blast radius report for `save_order` | exit 5: 2 validation errors |
| `tracing.py` | `trace_data_flow` | exit 0: report for `save_order` (every section "No entries detected" on this tiny repo) | exit 5: `target_symbol` required |
| `plc.py` | `what_writes` | exit 0: "No read or write edge targets 'orders'" (no PLC tags in this repo; the empty path ran) | exit 5: `tag` required |
| `discovery.py` | `find_dead_code` | exit 0: `legacy_report` is a verified dead-code candidate | exit 5: `symbol` required |
| `maintenance.py` | `index_status` | exit 0: files_total 5, chunker_version 3 (== current), last_indexed_commit == HEAD | exit 5: `limit` not a valid integer |

The first attempts at this run failed for reasons in the driver, not the server (a mangled path, and
the Inspector's server environment lacking the Hugging Face cache location); both were fixed in the
driver and the 14 calls above are from the corrected run.

**Notes:**
- 2026-12-14: `/code-review high` of #106 (review t-20261211-213633-7ead) found seven problems; all
  are fixed on this branch, and Status is now `accepted`:
  1. **`__mp_main__` (the blocking one).** On Windows a spawned `ProcessPoolExecutor` child re-runs
     the main script under the name `__mp_main__`. The top guard handled only `__main__`, so the
     child ran the whole file and the bottom `_order_tools()` raised `KeyError: 'semantic_code_search'`
     (the tool modules had not been imported into that copy). The summarizer pool died with
     `BrokenProcessPool` and empty summaries were written, whenever the server ran as
     `python src/MCPServer.py`. Now the top guard hands over to `import MCPServer` for every
     `__name__` other than `"MCPServer"`, calls `main()` and exits only for `"__main__"`, and the
     `from mcp_tools.* import` block and `_order_tools()` run only for `"MCPServer"`. `_TOOL_ORDER`,
     the tool bodies, names, order and schemas are unchanged. Regression test:
     `tests/test_adr061_review_fixes.py::test_script_run_server_can_start_a_spawn_pool_job`.
  2. `pyproject.toml` `py-modules` now lists every top-level `src/*.py` module (it was missing
     `blas_threads`, `config`, `index_lock`, `redact`, `index_location`, `device`, `fusion`,
     `source`, `scan_policy`, `model_client`, `model_host`, `reranker`, `call_resolver` and
     `type_resolver`, so an installed `code-indexer-serve` failed on import; this predates the
     split). `test_py_modules_lists_every_top_level_src_module` pins it.
  3. `tools/eval_retrieval.py`: the `risk-rules` query now expects `src/mcp_tools/tracing.py`.
  4. `test_running_the_script_serves_all_tools_from_one_module` drains stderr in a thread and
     reads stdout under a 120 s deadline; a stalled server is killed and fails the test with its
     stderr tail, instead of hanging the suite.
  5. This Status line and the Decision heading no longer say `proposed`.
  6. B-075 reads `**done** (#106, ADR-061)`.
  7. `README.md`, `docs/agents/mcp-tools.md` and `docs/agents/architecture.md` say the tools live
     in `src/mcp_tools/<module>.py` and that `MCPServer.py` is the entry point and shared state.

  **Spawn regression test, before and after** (`CODE_INDEXER_DEVICE=cpu HF_HUB_OFFLINE=1`,
  Python 3.14 on Windows; the test runs `src/MCPServer.py` through `runpy` as `__main__`, so
  `sys.modules["__main__"].__file__` is `src/MCPServer.py`, then has that process start a spawn
  `ProcessPoolExecutor` and wait on `submit(os.getpid)`).
  - With `bacda40`'s `src/MCPServer.py` (`git checkout bacda40 -- src/MCPServer.py`, then restored):
    `1 failed in 40.09s`. The spawn child, re-running the file as `__mp_main__`:
    ```
    File ".../src/MCPServer.py", line 1139, in <module>
        _order_tools()
    File ".../src/MCPServer.py", line 1133, in _order_tools
        ordered = {name: registry[name] for name in _TOOL_ORDER}   # KeyError names a missing tool
    KeyError: 'semantic_code_search'
    ```
    and in the parent: `concurrent.futures.process.BrokenProcessPool: A process in the process pool
    was terminated abruptly while the future was running or pending.`
  - With the fixed file: `tests/test_adr061_review_fixes.py` and `tests/test_mcp_tools_split.py`,
    `9 passed in 38.12s`.
  - The full suite, with `test_snapshot_matches_golden[sample.cpp]` deselected as before (it fails
    at the base from `D:\`; see Run 1): `1085 passed, 2 skipped, 1 deselected in 321.77s`, and the
    grep checks of the done-check pass.

  **Inspector** (`@modelcontextprotocol/inspector@2.8.0`, `--cli`, the server run as
  `python src/MCPServer.py` with `--cwd` the scratch repo from Run 2 and Run 3 above,
  `CODE_INDEXER_DEVICE=cpu HF_HUB_OFFLINE=1`; the output was piped into a comparison script, not
  saved to a file, so Inspector's own exit codes were not captured):
  - `tools/list --strict --format json`: 17 tools, names equal to the baseline's 17 in order, and the
    output (18,532 bytes) byte-identical to the master output saved in Run 2 (`list_master.json`).
  - `tools/call index_status`: `isError: false`; `files_total: 5`, `chunker_version: 3 (== current)`,
    `last_indexed_commit: 18a2ec0e (== HEAD; index current)`, vectors equal to chunk rows.
  - `tools/call index_status --tool-arg limit=abc`: `isError: true`
    (`1 validation error for index_statusArguments … limit … Input should be a valid integer`), and
    Inspector reported `tool_is_error`.
- 2026-12-11: built on master 24ec19a, and the log above filled in.
- 2026-11-12: planned, not built. The task allowed stopping at a plan if this was too big to finish
  well in one day. It also lands on top of three open PRs that edit the same functions, so building
  it now would mean redoing them.
