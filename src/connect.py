"""connect.py: `code-indexer-connect`, the header helper for the shared server (ADR-064 §7).

Claude Code runs a `headersHelper` command when it connects an HTTP MCP server, before the
connection, and merges the JSON object the command prints into the request headers. This helper:

  1. makes sure the shared server is up, starting it hidden and detached when it isn't (the lock
     is free, `server.json` is missing, or the recorded server doesn't answer its health probe);
  2. registers the repo with it (`--repo`, default the working directory), so its URL exists;
  3. prints ``{"Authorization": "Bearer <token>"}``.

The token is the one thing this prints on purpose, and only to the caller's stdout. It is never an
argv, an environment variable or a log line. Claude Code gives a helper 10 s, so the wait for a
cold server is capped at 8 s: the header is printed either way. A server still booting (6.6 to
10.9 s measured, ADR-064 Log (d)) refuses the connect that follows, and Claude Code is not known to
retry that: the session may come up disconnected until `/mcp` reconnect runs this helper again.

The helper changes no file itself: the server it starts takes the lock, removes the old
``server.json``, writes the fresh token and then binds (ADR-064 section 7).

Standard library plus ``repo_context`` (for the URL key); no indexer imports.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import time

import repo_context
import shared_host

_WAIT_S = 8.0
_POLL_S = 0.25


def start_server() -> None:
    """Start the shared server hidden and detached; it takes server.lock itself and exits if it
    isn't first. Its output goes to server.log, and its working directory is a neutral folder."""
    cmd = [sys.executable, "-X", "utf8",
           os.path.join(os.path.dirname(os.path.abspath(__file__)), "shared_server.py")]
    os.makedirs(shared_host.shared_dir(), exist_ok=True)
    kwargs = dict(cwd=shared_host.work_dir(), stdin=subprocess.DEVNULL, close_fds=True)
    with open(shared_host.shared_file("server.log"), "ab") as log:
        kwargs.update(stdout=log, stderr=subprocess.STDOUT)
        if sys.platform == "win32":
            # CREATE_NO_WINDOW, not DETACHED_PROCESS: a detached process has no console, so each git
            # child the server starts would open its own window. This one has a hidden console.
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            try:    # leave Claude Code's job object, if it lets us, so the server outlives the session
                subprocess.Popen(cmd, creationflags=flags | 0x01000000, **kwargs)   # CREATE_BREAKAWAY_FROM_JOB
            except OSError:
                subprocess.Popen(cmd, creationflags=flags, **kwargs)
        else:
            subprocess.Popen(cmd, start_new_session=True, **kwargs)


def ensure_server(wait_s: float = _WAIT_S) -> bool:
    """Wait for a healthy server, starting one if none is running. True once it answers."""
    deadline = time.monotonic() + wait_s
    started = False
    while True:
        if shared_host.healthy():
            return True
        if not started and not shared_host.lock_is_held():
            start_server()
            started = True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="code-indexer-connect",
        description="Header helper for the shared indexer server: start it if needed, register "
                    "the repo, print the Authorization header as JSON.")
    parser.add_argument("--repo", default=None, help="the repo's folder (default: the working directory)")
    parser.add_argument("--print-url", action="store_true",
                        help="print the repo's MCP URL and exit (starts nothing)")
    parser.add_argument("--wait", type=float, default=_WAIT_S,
                        help=f"seconds to wait for a cold server (default {_WAIT_S:g}; Claude Code allows 10)")
    args = parser.parse_args(argv)

    repo = os.path.abspath(args.repo or os.getcwd())
    key = repo_context.repo_key(repo)
    if args.print_url:
        info = shared_host.read_server_json()
        port = info["port"] if info and shared_host.lock_is_held() else shared_host.port_setting()
        print(f"http://127.0.0.1:{port}/mcp/{key}")
        return 0

    up = ensure_server(args.wait)
    info, token = shared_host.read_server_json(), shared_host.read_token()
    if token is None:
        print("code-indexer-connect: the shared server wrote no token; see server.log in "
              f"{shared_host.shared_dir()}", file=sys.stderr)
        return 1
    if up and info is not None:
        try:
            status, body = shared_host.request(info["port"], token, "POST", "/admin/repos",
                                               {"path": repo}, timeout=5.0)
        except (OSError, http.client.HTTPException) as exc:
            print(f"code-indexer-connect: registering {repo} failed: {type(exc).__name__}",
                  file=sys.stderr)
            return 1
        if status != 200:
            print(f"code-indexer-connect: {body.get('error', f'HTTP {status}')}", file=sys.stderr)
            return 2
    else:
        # A cold server is still importing (6.6 to 10.9 s measured). Print the header anyway: the
        # connect that follows is refused, and the repo is not registered yet. `/mcp` reconnect runs
        # this helper again, which finds the server up and registers it.
        print("code-indexer-connect: the shared server is still starting; reconnect (/mcp) or run "
              f"this again to register {repo}", file=sys.stderr)
    print(json.dumps({"Authorization": f"Bearer {token}"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
