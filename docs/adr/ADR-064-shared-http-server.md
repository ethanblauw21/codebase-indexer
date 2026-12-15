# ADR-064: One Shared Local HTTP Server for All Repos

**Status:** proposed
**Date:** 2026-12-15
**Branch:** `feature/adr-064-shared-http-server`
**Reviewer:** @edb
**Backlog:** [B-080](../backlog.md#b-080)
**Related:** [ADR-038](./ADR-038-one-writer-and-one-watchdog-per-index.md) (one writer and one watchdog per index), [ADR-047](./ADR-047-one-index-state-per-call.md) (one `IndexState` per call), [ADR-028](./ADR-028-central-model-host.md) (the host files, lock, token and loopback bind this reuses), [ADR-061](./ADR-061-split-mcpserver-by-intent.md) (the tool modules), [ADR-042](./ADR-042-index-a-commit.md) (git mode)

## Context

Every Claude session whose MCP config names the indexer starts its own stdio server. On 2026-12-14
the laptop held four of them: 4 Python processes and 2.7 GB, one per session, each started when its
session opened (a burst of process starts that Cortex XDR scans). They load the same stack and, for
sessions in the same repo, the same FAISS indexes.

The server cannot simply be shared today, because it serves exactly one folder and learns which from
the process's working directory:

- `MCPServer` keeps one `_state`, one `_generation`, one `_reindex_lock`, one read limiter and one list
  of watchdog observers as module globals.
- `index_location.index_dir()` resolves once and caches the answer. `incremental_indexer` sets
  `REPO_PATH = os.getcwd()` and `INDEX_DIR` at import. `config.find_config_path`, `scan_policy` and
  `index_location` all default their start folder to `os.getcwd()`. About 40 call sites read the
  working directory directly (`lookup.py`, `maintenance.py`, `discovery.py`, `tracing.py`,
  `_git_run`, `_server_instructions`).
- A worktree-mode index directory is a *relative* path (`.code-index`) that resolves against the
  working directory at each use. Tests and the tools rely on that.

The four copies were at least SOPCentral and GanttWebApp, so "one server per repo" would not reach one
process. The server has to serve several repos at once.

## Decision

`code-indexer-serve --http` runs one long-lived server per user. It serves every registered repo, each
under its own URL, behind a per-launch bearer token. A new `code-indexer-connect` helper starts it on
demand and hands a session the header. Stdio mode is unchanged.

### 1. How a session gets its header (checked against the Claude Code docs, 2026-12-15)

Source: `https://code.claude.com/docs/en/mcp.md`, "Use dynamic headers for custom authentication".

- An `http`-type entry takes a **`headersHelper`**: a command whose stdout is a JSON object of string
  key-value pairs. Claude Code runs it **when connecting** (session start and reconnect), fresh each
  time, never cached, and merges the result over the static `headers`. It gives up after **10 s**.
  The same helper is **re-run on a 401 or 403** from a tool call, and the call is retried once with the
  fresh headers.
- So the helper runs **before** the connection and can start the server. It has 10 s, so
  `code-indexer-connect` waits at most 8 s for the server to answer and prints the headers either way
  (the token file is written before the heavy imports).
- **The limit, stated plainly.** The docs say the helper is re-run on connect and on a 401 or 403 from
  a tool call. They do not say Claude Code retries an initial HTTP connect that was refused, and this ADR
  does not rely on it. A server still importing when the session connects refuses the connection, and the
  helper, which ran before the server answered, has not registered the repo either. So **the first session
  after a cold start or a crash can come up with this server disconnected**, and `/mcp` reconnect fixes
  it: that runs the helper again, which finds the server up, registers the repo and prints the header.
  Measured from the server's spawn to `/health` answering (this laptop, CPU, pythoncore-3.14, five starts in
  a scratch shared dir, Log (d)): **10.9 s** for the first, coldest start and **6.6 to 6.9 s** for the four
  after it, against the helper's 8 s cap and Claude Code's 10 s limit. A start with a warm file cache fits
  (a crash recovery, a server restart); the first start after a reboot usually does not. Starting the
  server before the first session removes the limit: run `code-indexer-connect` once by hand, or a logon
  task, which is a follow-up and @edb's call.
- The helper's working directory is the project directory for a project `.mcp.json` (so
  `code-indexer-connect` defaults `--repo` to its own working directory) and `~/.claude` for a user-scope
  entry (which must pass `--repo <path>`).
- For a project `.mcp.json` the helper runs **without credential-looking environment variables** and
  only **after the folder is trusted**; until then the server connects with its static headers alone
  (and gets a 401). So the helper reads the token from its file, never from the environment, and the
  docs tell the user to trust the folder first.
- `claude mcp add --transport http <name> <url> --header "Authorization: Bearer <token>"` takes only a
  static header. A static token would be stale after the next launch, so the documented form is the
  `.mcp.json` entry with `headersHelper`; the CLI form is documented for the URL and a manual header.

### 2. Repo-key routing

Each registered repo is mounted at **`/mcp/<repo-key>`**. The key is `<slug>-<8 hex>`: the slug is the
folder name lower-cased with runs of other characters turned into `-` (at most 24 characters), the hex is
the first 8 digits of the SHA-256 of the folder's real path, case-folded. It is computed from the path, so
the same folder always has the same URL and two folders named `app` never collide.
`code-indexer-connect --print-url` prints the URL for a repo.

A repo is **registered** by `code-indexer-connect --repo <path>` (the default is the working directory).
The helper posts the path to `POST /admin/repos`, behind the same token. The server checks that it is an
existing directory and that its `[embeddings]` match the server's (section 5), adds it to the registry
and to `repos.json` in the shared directory, so a restarted server remounts it. An unknown key is a 404,
after the token check.

### 3. The per-repo state registry (stdio is the single-root case)

`repo_context.RepoContext` holds everything that is per repo: `root`, `index_dir`, `state`, `generation`,
`load_lock`, `reload_lock`, `reindex_lock`, the read limiter and the watchdog's observers. A
`contextvars.ContextVar` names the current one.

- **Shared server:** each request is handled with its repo's context bound (a pure ASGI gateway sets it
  before handing the request to that repo's `StreamableHTTPSessionManager`; the session task, the tool
  threads from `anyio.to_thread` and the watchdog threads all inherit or are given it explicitly).
- **Stdio:** nothing is bound. `MCPServer`'s functions use a `_DefaultSlot` that reads and writes the
  existing module globals (`_state`, `_generation`, `_reload_lock`, `_load_lock`, `_reindex_lock`,
  `_read_limiter`), so every existing test that patches `M._state` and the rest works unchanged, and the
  stdio server runs the code it runs today.

Per repo, then: its own `IndexState`s, generation counter, watchdog (and `watch.lock`), `write.lock`,
`reindex_lock` and read limiter. A read on repo A takes A's limiter; B's reads are never queued behind it
(the limiter exists because one SQLite connection is shared per repo). ADR-047's bind-at-entry rule and
ADR-038's two index locks are unchanged: they were always per index directory.

### 4. Avoiding the working directory

**Decision: reads use an ambient per-call root; writes run in a hidden child process with
`cwd=<repo root>`.**

- **Reads.** `config.current_root()` returns the bound repo root, or `os.getcwd()` when none is bound.
  It replaces `os.getcwd()` wherever the working directory meant "the repo": `config.find_config_path`,
  `scan_policy`, `index_location` (`resolve_index_dir`, and `index_dir()`, whose cache is keyed by root
  and which returns an **absolute** path when a root is bound), `model_client._project`, and every
  call site in the tool modules (through `srv._repo_root()`). `INDEX_DIR` reads in `MCPServer` and the
  tools go through `srv._index_dir()`: the bound repo's index directory, else `incremental_indexer.INDEX_DIR`
  exactly as before. With no root bound everything is byte-for-byte what it was. **The shared server never
  calls `os.chdir`**: the process's working directory is a neutral folder under the shared directory.
- **Writes.** `run_incremental` and `_reindex` read `incremental_indexer.REPO_PATH` and `INDEX_DIR`, which
  are set at import; they also start the summarizer's `ProcessPoolExecutor` (a spawn on Windows, which
  re-reads the config from its own working directory), call `git` without a `cwd`, and write relative
  paths. Threading a root through 1,700 lines and every child it starts would touch the indexing path this
  ADR is not about, and a missed call would write one repo's vectors into another's index. A child with
  `cwd=<root>` has the exact environment a stdio server's `reindex` has today, grandchildren included.
  `src/repo_writer.py` is that child: `incremental` (the watchdog's run) or `reindex [--full]` (the tool's
  run, the same `_reindex` body, without the in-memory reload). It takes the repo's `write.lock` itself
  (a second process holds it, so the parent does not), exits 75 if another process holds it, and prints
  what the run printed. The parent captures that, then reloads **its own** repo's state with the swap
  ADR-047 already defines (new state built outside the lock, one reference swap; a call in flight keeps
  the state it bound).
- **Not threaded through, and why that is safe.** The embedder (`core._emb_cfg`) and the model-host
  switch stay process-wide; section 5 makes a repo with a different embedder refuse to register instead.
  The summarizer, `[summarization]` and the scan gate's *write-side* callers only run in the child.

### 5. One embedder per server

The query embedder is one in-process singleton (or the model host), so one server has one embedder. At
registration the repo's `[embeddings]` (`model_id`, `dimension`, `dtype`, `max_seq_length`,
`query_instruct`, each with its code default) is compared with the server's own; a difference is a
**409 naming the key**, and nothing is mounted. Vectors from another embedder load without error and are
wrong, which is the failure `MultiIndexManager`'s dimension check only partly catches.

### 6. The token, the host lock and `server.json`

Reused from `model_host.py`, in a sibling directory, `%LOCALAPPDATA%\code-indexer\shared-server\`
(`~/.local/state/code-indexer/shared-server` without `LOCALAPPDATA`; `CODE_INDEXER_SHARED_DIR`
overrides it, which is what the tests use). `shared_host.py` (standard library only, so the helper stays
light) owns it:

- **`server.lock`**: an OS file lock held for the life of the server process, released by the OS when it
  dies, so a killed server leaves no stale lock. One server per user; a second one exits quietly.
- **`token`**: a **fresh** `secrets.token_urlsafe(32)` **every launch** (not create-once like the model
  host's), written under the lock to a temporary file and moved into place, mode 0600, inside the
  per-user directory whose ACL already limits it to this user. It is never put in an argv, an environment
  variable, a log line, an exception message or a tool result. Every request needs
  `Authorization: Bearer <token>`, compared with `hmac.compare_digest`; a missing or wrong one is a 401
  with a fixed body, for **every** path, including `/health` and unknown paths.
- **`server.json`**: `{"port", "pid", "started_at"}`, written last, once the socket is bound and the
  server is about to serve; removed on a clean exit.
- **127.0.0.1 only.** The one bind in the code is `sock.bind(("127.0.0.1", port))` with a literal
  address; uvicorn is handed the socket and `host="127.0.0.1"`. The default port is **47531**, fixed so a
  `.mcp.json` URL can be static; `CODE_INDEXER_HTTP_PORT` or `--port` changes it, and `--port 0` takes a
  free one (tests, the measurements). A busy port exits with a line in `server.log`, not a fallback port,
  because a fallback would break every static URL.
- **Logs.** `server.log` in the same directory; the access log is off and no header is ever logged.
  A test searches the captured server output and every response for the token.

### 7. `code-indexer-connect`

`connect.py` (standard library only) ensures the server is up, registers the repo, and prints
`{"Authorization": "Bearer <token>"}` on stdout. A server is considered up when `server.lock` is held
**and** `GET /health` with the token answers. If `server.json` is missing, the lock is free, or the probe
fails, it starts one, once per run: `sys.executable shared_server.py`, hidden and detached, and then polls
`/health` for up to 8 s. **The helper changes no file itself.** The new server does it, in this order: it
takes `server.lock`, **retrying for 2 s** (`shared_host.LOCK_WAIT_S`), then removes a killed predecessor's
`server.json`, writes a fresh `token`, and only then binds the port, so a stale `server.json` is never
read with a new token. The retry is needed because the helpers' own probes (`lock_is_held`, and `healthy`
through it) take the lock for an instant; a server that tried once could land in one, exit as if another
server owned the lock, and the helper that started it would never respawn it. A second server that finds
the lock held by a real owner waits its 2 s and exits quietly.
**The interpreter is the one that runs the helper**: it is documented, not hard-coded. Install with
`pip install -e .` in the interpreter you want the server on; **pythoncore-3.14 is recommended**, which
keeps VectorEnv's CPU-only torch out of a server every repo uses (B-051).

On Windows the server is started with `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`, not
`DETACHED_PROCESS` as `model_client._spawn` does: a detached process has no console, so each `git`
child it starts (the server runs many) would open its own console window. With `CREATE_NO_WINDOW` the
server has a hidden console that its children inherit. The repo-writer child uses `CREATE_NO_WINDOW`
too, and every `subprocess` call this ADR adds passes it.

### 8. Defaults for the open questions

| Question | Default |
|---|---|
| One process for all repos? | Yes, per-repo URL paths. |
| Which interpreter? | The one that runs `code-indexer-connect`; documented, not hard-coded. pythoncore-3.14 recommended. |
| Started how? | On demand through the connect helper only. No logon task. |
| The 4-session measurement | Simulated here (4 stdio servers against 1 shared server and 4 HTTP client sessions, scratch indexes). The live switch is @edb's step. |
| Push | No push by this ADR's builder beyond what the intake grants. |
| `test_snapshot_matches_golden[sample.cpp]` | Stays deselected, as on #106. |

## Follow-ups (each left to @edb; nothing here touches them)

- **segmem** (8 copies on 2026-12-14) and the **Node MCPs**: the same shared-server pattern. Not started.
- **A logon task** that starts the server at sign-in. System configuration; needs @edb's OK.
- **Switching the live registrations** (SOPCentral, GanttWebApp, InventoryApp-V2, this repo; `~/.claude.json`,
  each repo's `.mcp.json`) from stdio to the HTTP entry, and the real-session after-measurement.
- **Model host's token** stays create-once. Whether it should rotate like this one is not decided here.

## Consequences

- One Python process (plus its repo-writer children while a reindex runs) replaces one per session, and
  sessions in one repo share one in-memory index.
- Registering a repo is one extra step (`code-indexer-connect --repo`), made by the helper itself.
- Anything that can read the per-user token file can call every tool on every registered repo. That is the
  same trust as the model host's token, and the same user.
- A reindex now costs a process start (the child). Watchdog runs were already seconds to minutes.
- A repo whose `[embeddings]` differ from the server's cannot be served by it; it keeps using stdio.
- The first session after a cold start or a crash may come up disconnected and need `/mcp` reconnect
  (section 1, "The limit, stated plainly").

## Alternatives considered

- **Thread the root through `incremental_indexer` and every write path.** Rejected for the reasons in
  section 4: the blast radius is the indexing path, and the summarizer's spawn child would still read the
  wrong config.
- **One server per repo.** Does not reach one process (the measured copies were two different repos).
- **A static token (created once).** Simpler, but a token that survives every launch and every crash
  leaks forever once read; a fresh one per launch costs only the helper, which Claude Code already
  re-runs on connect and on a 401.
- **`os.chdir` per request.** Not thread-safe: the process has one working directory and tool calls run in
  threads.

## Test plan

`tests/test_shared_server.py`, all on temp dirs with `CODE_INDEXER_SHARED_DIR` and `LOCALAPPDATA`
redirected, never this repo's index: (a) no token and a wrong token are each a 401; (b) two repo keys
have distinct `IndexState`s, generation counters, watchdogs and write locks, and a write lock held on A
does not block B; (c) a read on A during A's reindex sees one generation, and B answers meanwhile; (d)
closing a client session leaves the server up; (e) after the server process is killed,
`code-indexer-connect` starts a new one with a different token; a starting server whose lock is held for
a moment (and probed in a loop, as four sessions opening at once do) retries and comes up, and one whose
lock is never freed exits quietly after the wait; plus: repo A's tool call never reads
repo B's index, config or files; the shared server never calls `os.chdir`; the token is in no captured
log, response or argv. The five MCP Inspector steps and the measurements are in the Implementation Log.

## Implementation Log

### Commits

1. `e996e02` this ADR (`proposed`) and B-080.
2. `cc21d17` the implementation: `src/repo_context.py`, `shared_host.py`, `shared_server.py`,
   `repo_writer.py`, `connect.py`; the per-repo root and index dir threaded through `src/mcp_tools/*.py` and
   `MCPServer.py`; the `code-indexer-connect` script and the new modules in `pyproject.toml`;
   `tests/test_shared_server.py`.
3. The reference page `docs/agents/shared-server.md`, the README section, the roadmap and docs-map lines, and
   this log.

No existing test file changed (`git diff c1dbe85..HEAD --stat -- tests/` lists only
`tests/test_shared_server.py`).

### Measured on

Windows 11 (10.0.26300), 14 logical CPUs, laptop on the interpreter this ADR recommends:
`C:\Users\edb\AppData\Local\Python\pythoncore-3.14-64\python.exe` (3.14.4), torch 2.9.0+cu129 (CUDA built,
`cuda_available=False`: the runs set `CODE_INDEXER_DEVICE=cpu` and `CUDA_VISIBLE_DEVICES=-1`), faiss 1.14.3.
Everything below ran on CPU against two scratch repos (`repo-a`: `auth.py`, `session.py`, `test_auth.py`,
`unused.py`; `repo-b`: `billing.py`, `ledger.py`, `test_billing.py`), each `git init` + one commit, each
indexed once with `python -X utf8 src/incremental_indexer.py` (summarization off), under a scratch shared
dir (`CODE_INDEXER_SHARED_DIR`). Never this repo's `.code-index`. The scripts and their outputs are kept
with the review (`evidence/` in the link's files folder); `.cache/adr-064/` in the worktree (git-ignored)
holds the same JSON.

One trap for the next person: scratch repos with `.py` files placed *inside* the worktree make
`tests/test_scan_policy.py::test_this_repo_scans_to_source_only` fail (`.cache` becomes a scanned tree). The
Inspector run's scratch repos were deleted afterwards and the 4-session run's were built under the job's temp
folder instead.

### (a) The five MCP Inspector steps

`npx -y @modelcontextprotocol/inspector@2.8.0 --cli ...`, pinned, from a driver that wrote each call as
`cmd /s /c "npx ... 1> out.json 2> out.err"` (the form in `~/.claude/docs/mcp-inspector.md`; the driver was a
Python script, not a PowerShell prompt). The server was `code-indexer-serve --http` started by
`code-indexer-connect` against the scratch shared dir; the bearer token was that scratch server's own fresh
per-launch token, passed with `--header` (it appears on the Inspector's command line, which is why it must
be a throwaway) and dead as soon as the scratch server was stopped. Every saved output was searched for the
token before it was kept: none held it; the server's log (425,683 characters) held neither the token nor
`Bearer `.

1. **List, strict, exit 0.** `--server-url http://127.0.0.1:<port>/mcp/<repo-key> --transport http --method
   tools/list --strict --format json`: exit 0, 17 tools. The same listing from the stdio server
   (`python src/MCPServer.py`, `--cwd` the scratch repo) is byte-identical JSON, same names in the same order.
2. **Every tool, valid and bad arguments.** 37 calls, one valid and at least one bad per tool (a missing
   required argument, a bad type, or a name that is not there; 17 tools, no tool without a case). Every valid
   call exited 0 with `isError: false`; every bad one exited 5 with `isError: true` and an
   `Error executing tool ...` body, none a success carrying an error message. `reindex` was called with
   `changed_files_only=true` on a scratch index only (13.9 s). Repo A's saved answers never mention repo B's
   content (a search of all of them for `billing`, `Invoice` and `ledger` finds nothing).
3. **No token, and a wrong token: exit 3 both.** The Inspector reports it as `auth_required` ("Interactive
   OAuth requires a TTY"): it treats any 401 as an OAuth challenge. The 401 itself, with
   `WWW-Authenticate: Bearer`, is asserted in `tests/test_shared_server.py` (a), for every path.
4. **The listing.** 16 tools declare `readOnlyHint: true`; `reindex` is the one write tool
   (`readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: false`); none is missing the hint. Total
   description text 11,987 characters over 17 tools, the largest `map_module_communities` (1,266),
   `find_test_coverage` (1,079), `what_writes` (961), `investigate_architecture` (876): unchanged from
   stdio, since the descriptions are the same objects. `reindex` has no gate that hides it today, and all 17
   tools are listed.
5. **Saved.** `inspector/` (listing, no-token and wrong-token output, `calls/` with a `.json` and `.err`
   per call), and the covering pytest is `tests/test_shared_server.py`.

### (b) 4 stdio servers against 1 shared server plus 4 HTTP sessions

Driver `stageE_measure.py` (the Python `mcp` client standing in for four Claude Code sessions), CPU, same
per-session workload in both conditions: `initialize`, `tools/list`, `get_file_outline`, `index_status`.
Sessions 1-2 on repo A and 3-4 on repo B (two repos, as on 2026-12-14). Working set is psutil's `rss` (the
Windows working set), private is the process's private bytes, both summed over the server's Python processes;
the driver is not counted. Working sets of processes that share DLL pages double count in a plain sum, which
is why private bytes are listed too.

- Stdio: each session spawns `python src/MCPServer.py` with `cwd=<repo>`.
- Shared: `code-indexer-connect --repo <repo> --wait 90` for each repo (the first starts the server hidden
  and detached; the second finds it up), then four `streamablehttp_client` sessions to
  `http://127.0.0.1:<port>/mcp/<repo-key>` with the bearer header.

| After the workload | Python processes | Working set | Private bytes |
|---|---|---|---|
| 4 stdio servers | 4 (736-740 MB each) | 2,955 MB | 4,724 MB |
| 1 shared server, 4 HTTP sessions | 1 | 740 MB | 1,183 MB |

All 8 sessions listed 17 tools. The two helper calls (repo A starts the server, repo B finds it up) took
10.6 s in total, ending with the server answering `/health`. I did not time the stdio start-up separately,
so there is no start-up comparison. When the four HTTP sessions closed the server stayed up
(`healthy()` true, 741 MB).

What this does not show: neither condition had searched yet. One `semantic_code_search` on the shared server
loads its CPU embedder once, for every repo: 5,885 MB working set, 7,288 MB private (about 5.1 GB more).
A stdio server loads its own copy at its first search, so four searching stdio sessions would each pay
that. I did not run it (four CPU embedders is about 20 GB more), so the saving at search time is inferred
from the one-search figure, not measured. On GPU the embedder lives elsewhere and the figures differ; this
ADR's measurements are CPU only, as the contract requires. The live switch, and a real-session
after-measurement, are @edb's step.

### (c) A read during a reindex

Driver `stageF_reindex_reads.py` against the running scratch server: two HTTP sessions on repo A (one
reading, one calling `reindex(changed_files_only=True)` after a new file was written) and one on repo B. The
readers alternate `get_file_outline` and `index_status` as fast as they can while the reindex runs.

- Reindex of A: 29.8 s, `isError=false`.
- During it: A answered 312 reads and B 316, **0 errors on either**.
- All 156 `get_file_outline` answers on A held the file's outline (the read never saw a missing file).
- `index_status` on A reported `(files, tier1, tier2, tier3 vectors)` = `(6, 10, 6, 6)` until the swap and
  `(7, 12, 7, 7)` after it, in that order and nothing in between: each answer is one generation, never a
  mix such as 6 files with 12 vectors. B stayed `(3, 5, 3, 3)` throughout.
- B's `get_file_outline` latency while A reindexed: median 16 ms, max 113 ms (idle median 9 ms).
- After the reindex, the new file's outline was served on A.

The reindex ran in the repo-writer child with `cwd=<repo root>` (section 4); the server's own working
directory never changed. The same property is pinned in the suite by
`test_reads_answer_during_a_reindex_and_the_swap_is_one_generation`,
`test_a_call_that_straddles_a_swap_reads_one_generation` and
`test_the_shared_server_never_changes_directory`. The check ran three times: the first two runs had script
faults (the status parser read the wrong keys; the last assertion looked up the name of a file left from the
first run), no server fault. The numbers above are the third, clean, run.

### (d) Cold start: spawn to `/health`

Driver `stageG_coldstart.py`: `connect.start_server()` (the helper's own spawn) in a scratch shared dir on
CPU, then `shared_host.healthy()` polled every 50 ms; the server was killed between runs and each run started
a new one. No repo was registered, so no model loaded: this is the interpreter, the imports and the bind,
which is what the helper's 8 s wait races.

| Start | 1 (coldest) | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|
| Spawn to `/health` | 10.92 s | 6.94 s | 6.90 s | 6.75 s | 6.62 s |

Four of five fit the 8 s cap. The coldest start, 10.9 s, did not, and is past Claude Code's 10 s limit
for the helper too, so no longer wait would help. That is why section 1 says the first session after a cold start can come up
disconnected, instead of leaning on a retry the docs do not describe.

### Review 1 (three items, all taken)

1. **A starting server could exit on a helper's lock probe.** `shared_server.main` tried `server.lock`
   once; the helpers' `lock_is_held()` and `healthy()` take it for an instant. `main` now calls
   `shared_host.acquire_lock_wait()`, which retries every 50 ms for `LOCK_WAIT_S` (2 s) before deciding
   another server owns it. Two tests: `test_a_starting_server_waits_out_a_probe_that_holds_the_lock_for_a_moment`
   runs the real `main()` in a thread, holds the lock for 0.6 s with a thread probing it every 5 ms, releases
   it while `main()` is still acquiring, and asserts the server answers `/health`, keeps serving, and exits 0
   with its files removed when stopped. With the wait set to 0 it fails (`main()` returns at once with
   "another server holds server.lock"). `test_a_server_that_never_gets_the_lock_exits_quietly_after_the_wait`
   covers the real owner: it waits, exits 0, writes no token or `server.json` and leaves the lock alone.
2. **ADR section 7 did not match `connect.py`.** The code is right and the ADR now describes it: the helper
   changes no file; the server takes the lock, removes the old `server.json`, writes a fresh token, then binds.
3. **The retry claim.** Section 1 and the README no longer say Claude Code re-runs the helper after a refused
   first connect. They state the limit, and (d) records the measured cold start against the 8 s cap.

### The suite

`python -m pytest tests/test_shared_server.py tests/ -q --deselect
"tests/test_adapter_snapshots.py::test_snapshot_matches_golden[sample.cpp]"`: **1,109 passed, 2 skipped,
1 deselected, 0 failed** (7 min 16 s, CPU). `tests/test_shared_server.py` is 24 of them. An earlier run,
while scratch repos with `.py` files still sat in `.cache/`, had 1 failure
(`test_this_repo_scans_to_source_only`); it passes once they are gone, as the trap above says.
