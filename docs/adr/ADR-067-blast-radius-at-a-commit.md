# ADR-067: Blast Radius at a Named Commit, and "Not Found" Said Plainly

**Status:** accepted
**Date:** 2026-12-28
**Branch:** `feature/adr-067-commit-blast-radius`
**Reviewer:** @edb
**Backlog:** [B-083](../backlog.md#b-083)
**Depends on:** [ADR-042](./ADR-042-index-a-commit.md) (`GitCommitSource`, which reads one commit's tree from git objects; already built)
**Depended on by:** none yet
**Prior art:** [ADR-042 §8](./ADR-042-index-a-commit.md) (the reserved overlay), [ADR-063](./ADR-063-branch-changed-files.md) (a `ref` argument that says which search hits a branch changed)

## Context

`analyze_blast_radius` answers from the shared index, which holds one commit. Asked about code on a
later branch, it cannot say that it doesn't know the code. On 2026-12-28, GanttWebApp's index was at
`ae3472461d`. `stageSave` in `src/data/sheetDraft.ts` exists only on a later branch, yet the tool
listed 12 importers of the file as its dependents. At `837e0432` the real caller is `startSheetSave`
in `src/data/engine.ts`, which the tool showed only as a semantic match.

Two separate faults: the tool lists a file's importers as dependents of a name the file doesn't
have, and there is no way to ask about the commit under review.

ADR-063 takes a `ref` but only marks which hits are stale. ADR-042 §8 reserves an embedded overlay of
a branch's differences; it is not built, and embedding is the expensive part. Callers and importers
come from the parsed graph, which needs no embedding.

## Decision

### 1. `analyze_blast_radius` takes an optional `ref`

A branch, tag or commit. The answer comes from a separate graph parsed from that commit. The shared
index is not read, written or loaded, so a `ref` call works where the index is old or missing.
The answer names the resolved commit and lists importers and call-graph callers as separate groups.
**Nothing is embedded for a commit, so semantic matches (parallel implementations) are not covered,
and the answer says so.**

Every read tool is normally bound to the shared index before it runs, which opens its `graph.db`
(creating it where there is none) and loads its FAISS files. `_tool(unbound_with="ref")` skips that
when `ref` is passed. The tool keeps `readOnlyHint`: a `ref` call writes only its own cache under
the git directory.

### 2. Without `ref`, a name the anchor doesn't have is "not found in the index"

The name counts as present when the anchor's symbol table has it, or the anchor's indexed text holds
it as a whole identifier, so a concept name such as a state variable still works. A qualified name
such as `Class.method` counts as present if its last part is. Otherwise the answer says
"not found in the index", names the indexed commit from `index_meta` (or says none is recorded),
suggests `ref`, and lists no dependents. An anchor file that isn't indexed gets the same treatment.

Folders given in `anchor_file` have to match an indexed file, so a same-named file elsewhere cannot
make a name count as present. A bare file name matches every file of that name.

This is the only output change for a caller who passes no `ref`.

### 3. A JSON program for a commit range

`code-indexer-radius` (`src/commit_radius.py`) prints the changed symbols of a commit range, each
with its verified callers, unverified callers and importers. It needs no MCP client, and it parses
the range's end commit the same way.

### 4. The per-commit graph

- Files are read with `GitCommitSource`, parsed with `ast_chunker.parse_file`, and their imports and
  calls resolved as an index build does, into a SQLite graph of its own. No chunks, no vectors.
- It lives in `<git common dir>/code-index-commits/<full sha>/`. The five most recently used are
  kept. Only directories carrying this feature's marker file are ever removed.
- It is built in a uniquely named sibling directory and renamed into place when complete, so a
  killed or concurrent build never leaves a half-built graph that gets used.
- The marker records the commit and a fingerprint of the parser code, grammar versions and scan
  settings. A different fingerprint rebuilds.

### 5. Lookups at a commit are by exact path and FQN

An import resolved to another file with the same base name is not an importer. Importers come from
the graph's import edges, and from `require()`, `import()`, `export … from` and C/C++ quoted includes
resolved to a file. C# `using` names a namespace, not a file, so a C# anchor has no importers at a
commit; its callers are still listed. A file whose parse fails is named in the answer and the JSON.

## Consequences

**Better:** a reviewer can ask about the exact commit under review, and a wrong "12 dependents"
answer becomes a plain "not found".

**Worse:** the first call for a commit parses the whole tree (about 30 s for 380 files in a planning
trial), and a client with a short timeout may give up on a large repo's first call. Each kept commit
costs disk space in the repo's git directory. The answer at a commit has no semantic matches.

**Neutral:** the store is shared by all of a repository's worktrees. A clone without the untracked
`indexer.toml` is parsed with the built-in scan defaults.

## Alternatives Considered

| Option | Why rejected |
|--------|-------------|
| Embed the commit (ADR-042 §8's overlay) | Callers and importers don't need vectors, and the motivating branch differs from the indexed commit by hundreds of files. |
| Move the shared index to the commit | Every other session on the repo would suddenly read a branch. |
| Parse in memory on each call | Pays the full parse on every call; a review asks several questions about one commit. |
| Match importers by file name, as the shared-index path does | Two files with one name would share importers, at a commit where exact paths are known. |

## Implementation Log

- [x] Per-commit graph builder and store
- [x] `ref` and the "not found" answer in `analyze_blast_radius`
- [x] JSON program for a commit range
- [x] Replay on a GanttWebApp clone at `837e0432`
- [x] Full test suite
- [x] MCP Inspector on a scratch index

**Notes:**

- **Replay (2026-12-29).** `tools/commit_radius_replay.py` on a fresh clone of GanttWebApp, parsed
  with the built-in scan defaults. At `837e0432`: 381 files, 0 parse failures,
  `analyze_blast_radius` 52.5 s with the parse (clone 0.5 s, not included). The JSON program over
  `3bdfd874..837e0432` took 13.5 s on the stored graph and listed 7 changed symbols. Both give
  `src/data/engine.ts::startSheetSave` as the verified caller of `stageSave`; the 11 importers are
  listed apart.
- **First-call cost.** The first call for a commit parses the whole repo (52.5 s above, against the
  30 s of the planning trial). A client with a short tool timeout may give up on a large repo's
  first call, and other read tools of the same repo wait while it runs.
- **Full suite (2026-12-29).** Four concurrent groups covering all 84 test files: 1,266 passed,
  2 skipped, 1 failed. The failure, `test_adapter_snapshots.py` for `sample.cpp`, predates this
  change: a clean export of `221d76fe` fails the same way when checked out on D: and passes on C:.
  The snapshot sorts edges by the fixture's absolute path before shortening it, so their order
  depends on the drive letter. Not fixed here. One answer string changed after the run; the tests of
  the changed modules and the replay passed again (180 passed).
- **Review round 1 (2026-12-29).** The fingerprint now also covers `type_resolver.py`,
  `category_tagger.py` and `scan_policy.py`. The `.csproj`, `compile_commands.json` and `.l5x`
  adapters return nothing for input they can't read, so the build reads those files itself and lists
  the bad ones as parse failures. An L5X fragment export, which the adapter refuses on purpose, isn't
  listed. After this change the tests of the changed modules passed (184) and so did the replay
  (48.8 s); the full suite was not run again.
- **MCP Inspector 2.8.0 (2026-12-29),** stdio, scratch repo and index in a temp folder, embedder on
  CUDA. `tools/list --strict` exit 0, 17 tools, `ref` optional. A `ref` call returned the
  branch-only symbol with its caller; the same call without `ref` returned "not found in the index"
  with the indexed commit; a bad `ref` and a missing `target_symbol` returned `isError: true`.
