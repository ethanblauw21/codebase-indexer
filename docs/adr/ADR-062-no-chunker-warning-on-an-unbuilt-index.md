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

- [ ] `chunker_version_warning()` returns `None` when `last_verified_at` is absent.
- [ ] `index_status`: unbuilt wording and `files_total: 0`.
- [ ] Killed-build test in `tests/test_chunker_version.py` updated with its reason.
- [ ] New `tests/test_b072_unbuilt_index_warning.py`.
- [ ] Test runs recorded.
- [ ] MCP Inspector run on an empty scratch folder recorded.
