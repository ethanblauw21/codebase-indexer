"""shared_host.py: the files one shared server leaves for its clients (ADR-064 §6).

A sibling of ``model_host``'s host files (ADR-028), in ``%LOCALAPPDATA%\\code-indexer\\shared-server``
(``CODE_INDEXER_SHARED_DIR`` overrides it; the tests use that):

  server.lock   an OS file lock held for the life of the server process. The OS drops it when the
                process dies, so a killed server leaves nothing to clean up, and a second server
                finds it held and exits.
  token         the bearer token of the LAUNCH that holds the lock. A fresh one each launch.
  server.json   ``{"port", "pid", "started_at"}``, written once the server is listening.
  repos.json    the registered repo roots, so a restarted server remounts them.
  server.log    the server's output. It never holds the token.

Standard library only, so ``code-indexer-connect`` (which runs on every session start, under
Claude Code's 10 s limit) does not pay for the indexer's imports.
"""
from __future__ import annotations

import http.client
import json
import os
import secrets
import sys
import time

DEFAULT_PORT = 47531
LOOPBACK = "127.0.0.1"     # the only address anything here connects to or binds


def shared_dir() -> str:
    """Per-user directory for the files above. Under %LOCALAPPDATA%, whose ACL limits it to this user."""
    forced = os.environ.get("CODE_INDEXER_SHARED_DIR")
    if forced:
        return forced
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "code-indexer", "shared-server")


def shared_file(name: str) -> str:
    return os.path.join(shared_dir(), name)


def work_dir() -> str:
    """The server's working directory: neutral, so nothing can read a repo through it by accident."""
    path = shared_file("work")
    os.makedirs(path, exist_ok=True)
    return path


def port_setting(cli_port: int | None = None) -> int:
    """``--port``, else ``CODE_INDEXER_HTTP_PORT``, else the fixed default. 0 means any free port."""
    if cli_port is not None:
        return cli_port
    env = os.environ.get("CODE_INDEXER_HTTP_PORT")
    return int(env) if env and env.strip() else DEFAULT_PORT


# ── the host lock ────────────────────────────────────────────────────────────

def acquire_lock():
    """Hold server.lock for the life of the process, or return None if another server has it."""
    path = shared_file("server.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fh = open(path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


LOCK_WAIT_S = 2.0        # how long a starting server keeps trying before it decides another one owns the lock
_LOCK_POLL_S = 0.05


def acquire_lock_wait(wait_s: float | None = None):
    """``acquire_lock``, retried for ``wait_s`` (default ``LOCK_WAIT_S``) before giving up.

    The lock is also taken, for an instant, by every helper that asks "is a server up?" (``lock_is_held``,
    and ``healthy`` through it). A starting server that tried exactly once could land in one of those
    instants and exit as if another server owned the lock, and the helper that started it never
    respawns. A real owner holds the lock for the life of its process, so a few seconds of retries cost
    a second server one pause and a crashed server's replacement nothing.
    """
    deadline = time.monotonic() + (LOCK_WAIT_S if wait_s is None else wait_s)
    while True:
        fh = acquire_lock()
        if fh is not None or time.monotonic() >= deadline:
            return fh
        time.sleep(_LOCK_POLL_S)


def release_lock(fh) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    fh.close()


def lock_is_held() -> bool:
    """True while a server process holds server.lock."""
    fh = acquire_lock()
    if fh is None:
        return True
    release_lock(fh)
    return False


# ── the token ────────────────────────────────────────────────────────────────

def write_fresh_token() -> str:
    """Make a new token for this launch and put it where clients read it. Call holding the lock.

    Written to a temporary file and moved into place, so a client never reads half of it. The
    value is returned to the server process and written nowhere else: not an argv, an
    environment variable, a log line or an exception message.
    """
    os.makedirs(shared_dir(), exist_ok=True)
    token = secrets.token_urlsafe(32)
    path = shared_file("token")
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    os.replace(tmp, path)
    return token


def read_token() -> str | None:
    try:
        with open(shared_file("token"), encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


# ── server.json and repos.json ───────────────────────────────────────────────

def write_server_json(port: int) -> None:
    path = shared_file("server.json")
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"port": port, "pid": os.getpid(), "started_at": time.time()}, fh)
    os.replace(tmp, path)


def read_server_json() -> dict | None:
    try:
        with open(shared_file("server.json"), encoding="utf-8") as fh:
            info = json.load(fh)
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) and isinstance(info.get("port"), int) else None


def remove_server_json() -> None:
    try:
        os.remove(shared_file("server.json"))
    except OSError:
        pass


def load_repos() -> list[str]:
    try:
        with open(shared_file("repos.json"), encoding="utf-8") as fh:
            roots = json.load(fh)
    except (OSError, ValueError):
        return []
    return [r for r in roots if isinstance(r, str)] if isinstance(roots, list) else []


def save_repos(roots: list[str]) -> None:
    path = shared_file("repos.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(sorted(set(roots)), fh)
    os.replace(tmp, path)


# ── talking to a running server ──────────────────────────────────────────────

def request(port: int, token: str, method: str, path: str, body: dict | None = None,
            timeout: float = 3.0) -> tuple[int, dict]:
    """One authenticated request to the loopback server. Returns ``(status, json body)``.

    Connection errors propagate as ``OSError``; a body that is not JSON comes back as ``{}``.
    """
    conn = http.client.HTTPConnection(LOOPBACK, port, timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {token}"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            data = {}
        return resp.status, data if isinstance(data, dict) else {}
    finally:
        conn.close()


def healthy(timeout: float = 1.5) -> bool:
    """True when the lock is held and the recorded server answers /health with the recorded token."""
    info, token = read_server_json(), read_token()
    if info is None or token is None or not lock_is_held():
        return False
    try:
        status, _ = request(info["port"], token, "GET", "/health", timeout=timeout)
    except (OSError, http.client.HTTPException):
        return False
    return status == 200
