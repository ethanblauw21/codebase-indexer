# The shared HTTP server (ADR-064)

Reference for `code-indexer-serve --http` and `code-indexer-connect`. The decisions and their reasons
are in [ADR-064](../adr/ADR-064-shared-http-server.md); how to set it up is in the
[README](../../README.md#one-shared-server-for-every-repo-http).

## What runs

One Python process per user, bound to `127.0.0.1` (never another address), serving every registered
repo. `python src/MCPServer.py` and `code-indexer-serve` without `--http` are the stdio server and are
unchanged.

| Path | Needs | What it does |
|---|---|---|
| `/mcp/<repo-key>` | token | The MCP endpoint (streamable HTTP) for one repo. An unknown key is a 404. |
| `/health` | token | `{"ok": true, "pid": ..., "repos": [keys]}`. |
| `/admin/repos` | token | `POST {"path": "<folder>"}` registers a repo and returns its `key`; `GET` lists them. |

**Every** request needs `Authorization: Bearer <token>`. A missing or wrong token is a 401 with a fixed
body, for every path, before routing. The token is compared with `hmac.compare_digest`.

## Files

In `%LOCALAPPDATA%\code-indexer\shared-server\` (override with `CODE_INDEXER_SHARED_DIR`):

| File | Holds |
|---|---|
| `server.lock` | An OS lock held while the server process lives. One server per user. The OS frees it when the process dies. A starting server retries it for 2 s (the helpers' probes take it for an instant) before it decides another server owns it. |
| `token` | This launch's bearer token. New on every launch. Never in an argv, an environment variable, a log or a tool result. |
| `server.json` | `{"port", "pid", "started_at"}`, written once the server is listening. |
| `repos.json` | Registered repo roots, so a restarted server mounts them again. |
| `server.log` | The server's output. It never holds the token. |

The port is 47531 unless `--port N` or `CODE_INDEXER_HTTP_PORT` says otherwise (`0` takes a free one,
which is what the tests use). A busy port stops the server with a line in `server.log`; it does not
pick another, because that would break every static URL.

## Repo keys and per-repo state

The key is `<slug>-<8 hex>`: the folder name lower-cased with other characters turned into `-` (at most
24), then the first 8 digits of the SHA-256 of the folder's real path. The same folder always has the
same URL. `code-indexer-connect --print-url [--repo <path>]` prints it.

Each repo has its own `RepoContext` (`src/repo_context.py`): index state and generation counter, load,
reload and reindex locks, read limiter and watchdog. A request binds its repo's context for the length
of the call, so a call for repo A never reads repo B's index, config or files, and a reindex of A
doesn't block reads on B. The server never calls `os.chdir`. ADR-038's `write.lock` and `watch.lock` are
per index directory, as before.

A repo's index directory is resolved from the repo, not the server's working directory: `[indexer]
index_dir` in the repo's `indexer.toml` (default `.code-index`) or, in git mode, the repository's
common git directory.

## Writes

A watchdog run or the `reindex` tool starts `src/repo_writer.py` as a hidden child with
`cwd=<repo root>`, so the indexer sees the same working directory a stdio server's reindex does. The
child takes the repo's `write.lock` itself and exits 75 if another process holds it. When it ends, the
server reloads that repo's state with the ADR-047 swap: a call already running keeps the generation it
bound.

## One embedder per server

The query embedder is process-wide. Registering a repo whose `[embeddings]` (`model_id`, `dimension`,
`dtype`, `max_seq_length`, `query_instruct`) differ from the server's is refused with a 409 that names
the key, and nothing is mounted.

## `code-indexer-connect`

Claude Code's `headersHelper` for the entry. It checks that the lock is held **and** `/health` answers;
if not, it starts `shared_server.py` hidden and detached (`CREATE_NO_WINDOW`), waits up to 8 s,
registers the repo and prints `{"Authorization": "Bearer <token>"}`. The helper changes no file itself:
the server takes the lock, removes the old `server.json`, writes the new token, then binds. The server
starts with the interpreter that runs the helper. Exit codes: 0 header printed, 1 no token or registration failed,
2 the server refused the repo (message on stderr).

## When something is wrong

| Symptom | Look at |
|---|---|
| 401 on every call | The token changed (the server restarted). Claude Code re-runs the helper on a 401; reconnect the session if it doesn't. |
| The server shows disconnected on the first session after a cold start or a crash | The server was still importing (6.6 to 10.9 s measured) and the helper waits 8 s at most. Claude Code is not known to retry a refused first connect: run `/mcp` and reconnect. The helper then finds the server up and registers the repo. |
| A repo's URL answers 404 | The repo isn't registered: run `code-indexer-connect --repo <path>`. |
| 409 when registering | The repo's `[embeddings]` differ from the server's; the message names the keys. Use stdio for that repo. |
| Server won't start | `server.log` in the shared directory. A second server exits quietly when the lock is held. |
| Stop the server | End the process named in `server.json`. The lock and the token's validity go with it; the next `code-indexer-connect` starts a new one. |
