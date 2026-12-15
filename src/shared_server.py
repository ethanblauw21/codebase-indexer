"""shared_server.py: one MCP server for every registered repo, over HTTP on 127.0.0.1 (ADR-064).

    code-indexer-serve --http [--port N]        (or: python src/shared_server.py [--port N])

One long-lived process per user. Each registered repo is mounted at ``/mcp/<repo-key>`` and has its
own ``RepoContext`` (index state, generation counter, locks, watchdog), bound for the duration of
every request, so a call for one repo can't see another's index, config or files. The process
never changes its working directory.

Every request, to every path, needs ``Authorization: Bearer <token>`` (a fresh token each launch,
compared with ``hmac.compare_digest``); a missing or wrong one is a 401 before anything else is
looked at. Besides the repo mounts there are two paths: ``GET /health`` and ``POST /admin/repos``
(register a repo, body ``{"path": "<folder>"}``).

Heavy imports (torch, faiss, the tools) come after the host lock is taken, so a second server
started while one is booting costs an interpreter start and a short wait for the lock (it retries
for ``shared_host.LOCK_WAIT_S``, because a helper's "is a server up?" probe takes the lock for an
instant), and then exits.
"""
from __future__ import annotations

import blas_threads  # noqa: F401 — B-062: before anything imports numpy or faiss
import argparse
import functools
import hmac
import json
import os
import re
import socket
import sys

import shared_host

_MCP_PATH = re.compile(r"^/mcp/([a-z0-9][a-z0-9-]*-[0-9a-f]{8})/?$")
_ADMIN_BODY_MAX = 64 * 1024
_UNAUTHORIZED = {"error": "unauthorized"}      # fixed: it says nothing about why


class RegistrationError(Exception):
    """A repo that can't be mounted: ``status`` is the HTTP status, ``key`` its URL key if known."""

    def __init__(self, status: int, message: str, key: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.key = key


def embeddings_mismatch(root: str) -> list[str]:
    """The ``[embeddings]`` keys of the repo at ``root`` that differ from the server's embedder.

    The server embeds queries with one embedder (ADR-064 §5): the code defaults, which are what
    ``indexer.toml`` ships (tests/test_config_drift.py). A repo that sets any of these to something
    else would be searched with the wrong vectors, so it is refused instead.
    """
    import config
    import core
    defaults = {
        "model_id": core._DEFAULT_MODEL_ID,
        "dimension": core._DEFAULT_DIMENSION,
        "dtype": core._DEFAULT_DTYPE,
        "max_seq_length": core._DEFAULT_MAX_SEQ_LENGTH,
        "query_instruct": core._DEFAULT_QUERY_INSTRUCT,
    }
    try:
        cfg = config.load_indexer_config(root).get("embeddings", {})
    except Exception as exc:        # a TOML syntax error: say which file, not the contents
        raise RegistrationError(400, f"indexer.toml in {root} could not be read: {type(exc).__name__}")
    return [k for k, default in defaults.items() if k in cfg and cfg[k] != default]


class _Mounted:
    def __init__(self, ctx, manager) -> None:
        self.ctx = ctx
        self.manager = manager


class SharedServer:
    """The ASGI application: the token check, the two admin paths, and the repo mounts."""

    def __init__(self, token: str, base_server, *, watch: bool = True, on_ready=None) -> None:
        import anyio
        self._token = token.encode("utf-8")
        self._base = base_server            # the low-level Server that holds the tools
        self._watch = watch
        self._on_ready = on_ready
        self._repos: dict[str, _Mounted] = {}
        self._tg = None
        self._register_lock = anyio.Lock()

    # ── registry ────────────────────────────────────────────────────────────

    def contexts(self) -> dict:
        """key -> RepoContext, for the repos mounted now."""
        return {key: m.ctx for key, m in self._repos.items()}

    async def register(self, root: str) -> tuple[str, bool]:
        """Mount the repo at ``root``. Returns ``(key, newly mounted)``; raises RegistrationError."""
        import copy
        import anyio
        import MCPServer as srv
        import repo_context
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
        from mcp.server.transport_security import TransportSecuritySettings

        root = os.path.abspath(root)
        key = repo_context.repo_key(root)
        if not os.path.isdir(root):
            raise RegistrationError(400, "the path is not an existing folder", key)
        mismatch = await anyio.to_thread.run_sync(embeddings_mismatch, root)
        if mismatch:
            raise RegistrationError(
                409, f"{key}: [embeddings] {', '.join(mismatch)} differ from this server's embedder "
                     "(the defaults); serve this repo over stdio instead", key)
        async with self._register_lock:
            if key in self._repos:
                return key, False
            ctx = repo_context.RepoContext(root, key)
            server = copy.copy(self._base)      # shares the tool handlers; instructions are per repo
            server.instructions = await anyio.to_thread.run_sync(srv._server_instructions, root)
            manager = StreamableHTTPSessionManager(
                app=server,
                security_settings=TransportSecuritySettings(
                    enable_dns_rebinding_protection=True,
                    allowed_hosts=["127.0.0.1:*", "localhost:*"],
                    allowed_origins=["http://127.0.0.1:*", "http://localhost:*"]),
            )
            await self._tg.start(self._run_manager, manager)
            self._repos[key] = _Mounted(ctx, manager)
            shared_host.save_repos([m.ctx.root for m in self._repos.values()])
        if self._watch:
            await anyio.to_thread.run_sync(self._start_watch, ctx)
        print(f"[shared-server] mounted {root} at /mcp/{key}", flush=True)
        return key, True

    @staticmethod
    def _start_watch(ctx) -> None:
        import MCPServer as srv
        import repo_context
        try:
            with repo_context.bind(ctx):
                srv.start_watchdog(ctx.root)
        except Exception as exc:        # a repo without a watchdog is still served
            print(f"[shared-server] watchdog for {ctx.key} not started: {type(exc).__name__}: {exc}",
                  flush=True)

    @staticmethod
    async def _run_manager(manager, *, task_status) -> None:
        import anyio
        async with manager.run():
            task_status.started()
            await anyio.sleep_forever()

    # ── ASGI ────────────────────────────────────────────────────────────────

    async def __call__(self, scope, receive, send) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self._lifespan(receive, send)
        elif kind == "http":
            await self._http(scope, receive, send)
        else:
            raise RuntimeError(f"unsupported ASGI scope {kind!r}")

    async def _lifespan(self, receive, send) -> None:
        import anyio
        async with anyio.create_task_group() as tg:
            self._tg = tg
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    for root in shared_host.load_repos():
                        try:
                            await self.register(root)
                        except RegistrationError as exc:
                            print(f"[shared-server] not remounted: {exc}", flush=True)
                    if self._on_ready is not None:
                        self._on_ready()
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    break
            tg.cancel_scope.cancel()
        await send({"type": "lifespan.shutdown.complete"})

    def _authorized(self, scope) -> bool:
        given = b""
        for name, value in scope.get("headers", ()):
            if name == b"authorization":
                if value[:7].lower() == b"bearer ":
                    given = value[7:].strip()
                break
        return hmac.compare_digest(given, self._token)

    async def _http(self, scope, receive, send) -> None:
        if not self._authorized(scope):
            await _json(send, 401, _UNAUTHORIZED, {b"www-authenticate": b"Bearer"})
            return
        path, method = scope["path"], scope["method"]
        if path == "/health":
            await _json(send, 200, {"ok": True, "pid": os.getpid(), "repos": sorted(self._repos)})
            return
        if path == "/admin/repos":
            await self._admin_repos(method, receive, send)
            return
        found = _MCP_PATH.match(path)
        mounted = self._repos.get(found.group(1)) if found else None
        if mounted is None:
            await _json(send, 404, {"error": "no such repo or path"})
            return
        import repo_context
        with repo_context.bind(mounted.ctx):
            await mounted.manager.handle_request(scope, receive, send)

    async def _admin_repos(self, method, receive, send) -> None:
        if method == "GET":
            await _json(send, 200, {"repos": {k: c.root for k, c in self.contexts().items()}})
            return
        if method != "POST":
            await _json(send, 405, {"error": "method not allowed"})
            return
        body = b""
        while True:
            msg = await receive()
            body += msg.get("body", b"")
            if len(body) > _ADMIN_BODY_MAX:
                await _json(send, 413, {"error": "body too large"})
                return
            if not msg.get("more_body"):
                break
        try:
            path = json.loads(body.decode("utf-8")).get("path")
        except (ValueError, AttributeError):
            path = None
        if not isinstance(path, str) or not path:
            await _json(send, 400, {"error": 'expected {"path": "<repo folder>"}'})
            return
        try:
            key, created = await self.register(path)
        except RegistrationError as exc:
            await _json(send, exc.status, {"error": str(exc), "key": exc.key})
            return
        await _json(send, 200, {"key": key, "created": created})


async def _json(send, status: int, body: dict, extra: dict | None = None) -> None:
    data = json.dumps(body).encode("utf-8")
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]
    headers.extend((extra or {}).items())
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": data})


# ── the process ──────────────────────────────────────────────────────────────

def _bind_loopback(port: int) -> socket.socket:
    """The one bind in the code: 127.0.0.1, never another address. Port 0 takes a free one."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform == "win32":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)   # nobody shares the port
    sock.bind(("127.0.0.1", port))
    return sock


def build_app(token: str, *, watch: bool = True, on_ready=None) -> SharedServer:
    """The application, over the tools already registered on ``MCPServer.mcp``."""
    import core
    import MCPServer as srv
    core._emb_cfg_cache = {}        # ADR-064 §5: this server embeds with the defaults, whatever cwd says
    return SharedServer(token, srv.mcp._mcp_server, watch=watch, on_ready=on_ready)


async def _run(app: SharedServer, sock: socket.socket) -> None:
    import anyio
    import uvicorn
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", access_log=False,
        lifespan="on", ws="none"))
    done = anyio.Event()

    async def serve() -> None:
        try:
            await server.serve(sockets=[sock])
        finally:
            done.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(serve)
        while not (server.started or done.is_set()):
            await anyio.sleep(0.05)
        if server.started:
            shared_host.write_server_json(port)         # last: clients trust it as "listening"
            print(f"[shared-server] pid {os.getpid()} listening on 127.0.0.1:{port}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="code-indexer-serve --http",
                                     description="One shared MCP server for every registered repo.")
    parser.add_argument("--port", type=int, default=None,
                        help=f"loopback port (default {shared_host.DEFAULT_PORT}; 0 = any free port)")
    args = parser.parse_args(argv)

    lock = shared_host.acquire_lock_wait()      # before the heavy imports: see the module docstring
    if lock is None:
        print("[shared-server] another server holds server.lock; exiting", flush=True)
        return 0
    try:
        from utf8_stdio import utf8_stdio
        utf8_stdio()
        shared_host.remove_server_json()        # a killed predecessor's; never pair its port with a new token
        token = shared_host.write_fresh_token()
        try:
            sock = _bind_loopback(shared_host.port_setting(args.port))
        except OSError as exc:
            print(f"[shared-server] cannot bind 127.0.0.1:{shared_host.port_setting(args.port)}: "
                  f"{exc.strerror or type(exc).__name__}", flush=True)
            return 1
        import anyio
        import MCPServer                        # noqa: F401 — registers the tools
        app = build_app(token)
        try:
            anyio.run(_run, app, sock)
        finally:
            sock.close()
        return 0
    finally:
        shared_host.remove_server_json()
        shared_host.release_lock(lock)


if __name__ == "__main__":
    sys.exit(main())
