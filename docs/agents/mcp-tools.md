# MCP tool details (what_writes, trace_data_flow, verify_candidate_edges, lookups, communities)

Moved from src/CLAUDE.md, verbatim (source lines 152-203). Read when working on this area.

### MCP Tools (`src/mcp_tools/<module>.py`)

The tools live in `src/mcp_tools/`, one module per intent (ADR-061). `MCPServer.py` is the entry
point and holds the shared state (`IndexState`, the helpers two or more groups use); it re-exports
every tool.

Seventeen AI-facing tools grouped by intent:

- **Search**: `semantic_code_search`, `find_similar_code`
- **Lookup**: `get_file_outline`, `get_symbol_source`, `changed_symbols`
- **Impact**: `analyze_blast_radius`, `detect_pattern_violations`
- **Tracing**: `trace_data_flow`, `investigate_architecture`, `what_writes`
- **Discovery**: `find_test_coverage`, `find_dead_code`, `find_unabstracted_collection_reads`, `map_module_communities`, `verify_candidate_edges`
- **Maintenance**: `reindex`, `index_status`

**`what_writes` is the only tool here that does no retrieval at all** (ADR-013). Given a
PLC tag it returns every routine that writes it, with rung numbers, straight out of the
resolved `writes` edges — no embedder, no RRF, no reranker, and the answer is *complete*
rather than top-k. It is grouped under Tracing but it is not `trace_data_flow`'s sibling:
that tool detects producers by regex over chunk text. Do not "unify" them — routing an
exactly-resolved relation through the ranked surface can only lose writers (ADR-019's
hop-decay finding).

`trace_data_flow` buckets a data name's chunks into definitions, producers, transformers
and consumers. Its Firestore/Next.js rules are inline in the tool and unchanged; every other
language's rules come from its adapter's `data_flow_rules()` (ADR-053): `{name}`-templated
regexes for `definition` and `producer`, gated by an optional `file_marker` (Apps Script's
rules apply only to files that use `SpreadsheetApp`/`PropertiesService`). Rule hits are swept
across the whole doc store, not just the ranked top-80. Add a language's idioms to its adapter,
not to the tool. The shared SQL rules are in `adapters/base.py`.

`verify_candidate_edges` (ADR-023) reports edge-aware three-state verdicts over
candidate (name-based / unresolved) call edges. `index_status` (ADR-025) reports
index freshness — `last_verified_at`, `last_indexed_commit` vs HEAD, and files whose
content changed within a window — for agents and downstream context hubs.

The three **Lookup** tools (ADR-050) answer straight from the symbol table, like
`what_writes`: no retrieval and no model. `get_symbol_source` never serves the stored
copy of a symbol. It reads the file through `source.py` from what the index was built
from (the indexed commit in git mode) and checks it against the stored text: it serves
the symbol in place, serves it from its new lines when it moved, or refuses when it
changed. `changed_symbols` diffs with git from the ref's merge base; the ref is
validated before git sees it, and every git call has a timeout.

**`analyze_blast_radius` answers only about code it has** (ADR-067). Without `ref`, a target that
is neither a symbol of the anchor file nor a whole identifier in its indexed text gets "not found
in the index", with the indexed commit and no dependents: a file's importers don't depend on a name
the file doesn't have. `Class.method` counts by its last part, so a concept name such as a state
variable still works. A folder in `anchor_file` has to match; a bare file name matches every file
of that name.

With `ref` (branch, tag or commit) it answers from that commit's own symbol, call and import
graph (`src/commit_graph.py`), parsed from git objects with no checkout. It lists call-graph
callers and importers as separate groups, matches by exact path and FQN, and names files that
failed to parse. Nothing is chunked or embedded, so semantic matches (parallel implementations)
are not covered. The shared index is not read, written or loaded (`_tool(unbound_with="ref")`), so
it works where that index is old or missing. A C# `using` names a namespace, not a file, so a C#
anchor has no importers at a commit.

The graph is stored in `<git common dir>/code-index-commits/<full sha>/`, shared by all worktrees.
The 5 most recently used are kept, only directories this feature marked are removed, and a change
to the parser code, a grammar or the scan settings rebuilds. The first call for a commit parses the
whole repo (about 50 s for 381 files on the author's laptop, 2026-12-29). A client with a short
tool timeout may give up on a large repo's first call, and other read tools of the same repo wait
while it runs.

The same graph is available without an MCP client: `code-indexer-radius` (`src/commit_radius.py`)
prints, as JSON, the symbols a range (`X`, `A..B`, `A...B`) changed, each with its callers,
unverified callers and importers. `code-indexer-radius --help` documents every field.

`map_module_communities` (ADR-006) is the whole-graph structural view: it reads the
SQLite edge graph, runs Louvain community detection + betweenness centrality over it
(`src/graph_analytics.py`, pure NetworkX), and renders a community map + god-object
report (`src/graph_report.py`). Inspired by Graphify (MIT); reimplemented natively
over our EXTRACTED edges. **Its nodes are the repo's own symbols and files** (ADR-053):
`get_graph_edges()` drops every edge whose target is neither, so an unresolved `append` or an
external `import os` is not a community member, and it binds a bare EXTENDS/IMPLEMENTS base
name to the in-repo type of that name. Both it and `trace_data_flow` raise, so the client sees
`isError`, when no index has been built. Output is explicitly exploratory — its quality bar is
deferred to ADR-008.

Tool docstrings are intentionally written for AI consumption — they describe *when* to call the tool, not just what it does.
