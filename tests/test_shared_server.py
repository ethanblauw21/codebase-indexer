"""ADR-064: one shared HTTP server for every registered repo.

The in-process tests run the real ASGI app under uvicorn on a loopback port, with the models
replaced by a stub retriever that opens the bound repo's own graph.db, and talk to it with the
real MCP client. Every test redirects `CODE_INDEXER_SHARED_DIR` and `LOCALAPPDATA` to a temp
folder and builds scratch repos with scratch indexes; none touches this repo's index. The one
test that starts the server as a separate process (the killed-server test) imports the whole
stack twice, so it takes about half a minute.
"""
from __future__ import annotations

import ast
import http.client
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import MCPServer as M  # noqa: E402
import config  # noqa: E402
import connect  # noqa: E402
import core  # noqa: E402
import index_location  # noqa: E402
import index_lock  # noqa: E402
import repo_context  # noqa: E402
import repo_writer  # noqa: E402
import shared_host  # noqa: E402
import shared_server  # noqa: E402
from ast_chunker import parse_file  # noqa: E402
from db import CodeDB  # noqa: E402
from source import md5_file  # noqa: E402

SRC = Path(__file__).resolve().parent.parent / "src"
NEW_MODULES = ("shared_server.py", "shared_host.py", "connect.py", "repo_writer.py", "repo_context.py")


# ── fixtures ─────────────────────────────────────────────────────────────────

def _until(cond, timeout=30.0, what="the condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def make_repo(root: Path, word: str, *, index_dir: str = ".code-index") -> Path:
    """A git repo holding app.py (returning `word`) and a finished scratch index of it."""
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True, stdin=subprocess.DEVNULL,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    text = f'def top():\n    return "{word}"\n'
    (root / "app.py").write_text(text, encoding="utf-8")
    if index_dir != ".code-index":
        (root / "indexer.toml").write_text(f'[indexer]\nindex_dir = "{index_dir}"\n', encoding="utf-8")
    (root / index_dir).mkdir()
    db = CodeDB(str(root / index_dir / "graph.db"))
    parsed = parse_file("app.py", text)
    db.upsert_file("app.py", md5_file(str(root / "app.py")), parsed.symbols, parsed.edges,
                   references=parsed.references)
    db.meta_set("source", "worktree")
    db.meta_set("last_verified_at", "2026-12-15T00:00:00Z")
    db.close()
    return root


class _StubRetriever:
    """HybridRetriever without models: opens the graph.db of the repo bound when it is built."""

    def __init__(self):
        index = index_location.index_dir()
        assert os.path.isabs(index), f"a bound repo's index dir is absolute, got {index!r}"
        self.built_for = config.current_root()
        self._db = CodeDB(os.path.join(index, "graph.db"))
        self._doc_store = SimpleNamespace(docs={})
        self._tier1 = self._tier2 = self._tier3 = SimpleNamespace(ntotal=0)


class _Live:
    """The app under uvicorn on a free loopback port, in a thread."""

    def __init__(self, app):
        import uvicorn
        self.sock = shared_server._bind_loopback(0)
        self.port = self.sock.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning", access_log=False,
            lifespan="on", ws="none"))
        self.thread = threading.Thread(target=lambda: self.server.run(sockets=[self.sock]), daemon=True)

    def start(self):
        self.thread.start()
        _until(lambda: self.server.started, what="the server to start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(30)
        self.sock.close()


class _Shared:
    def __init__(self, app, live, token):
        self.app, self.live, self.token = app, live, token
        self.port = live.port

    def register(self, root) -> str:
        status, body = shared_host.request(self.port, self.token, "POST", "/admin/repos",
                                           {"path": str(root)})
        assert status == 200, body
        return body["key"]

    def url(self, key) -> str:
        return f"http://127.0.0.1:{self.port}/mcp/{key}"

    def call(self, key, tool, args=None, token=None):
        """One MCP session: initialize, call `tool`, close. Returns (InitializeResult, text)."""
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        async def go():
            headers = {"Authorization": f"Bearer {token or self.token}"}
            async with streamablehttp_client(self.url(key), headers=headers) as (r, w, _sid):
                async with ClientSession(r, w) as session:
                    init = await session.initialize()
                    res = await session.call_tool(tool, args or {})
                    return init, res

        init, res = anyio.run(go)
        return init, "".join(getattr(c, "text", "") for c in res.content), res.isError


@pytest.fixture
def env(tmp_path, monkeypatch):
    """The shared directory, LOCALAPPDATA and the process-wide caches, all redirected."""
    monkeypatch.setenv("CODE_INDEXER_SHARED_DIR", str(tmp_path / "shared"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(core, "_emb_cfg_cache", None)       # build_app resets it; restored after
    monkeypatch.setattr(M, "HybridRetriever", _StubRetriever)
    monkeypatch.setattr(M, "_state", None)
    index_location.reset()
    yield tmp_path
    index_location.reset()


def _start(env, monkeypatch, *, watch=False):
    monkeypatch.setattr(shared_host, "load_repos", lambda: [])
    token = "throwaway-" + secrets.token_hex(12)
    app = shared_server.build_app(token, watch=watch)
    live = _Live(app)
    live.start()
    return _Shared(app, live, token)


@pytest.fixture
def shared(env, monkeypatch):
    s = _start(env, monkeypatch)
    yield s
    s.live.stop()


@pytest.fixture
def two_repos(env, shared):
    a = make_repo(env / "repo-a", "alpha", index_dir=".idx-a")      # its own config picks its index dir
    b = make_repo(env / "repo-b", "bravo")
    return a, b, shared.register(a), shared.register(b)


# ── (a) the token ────────────────────────────────────────────────────────────

def _raw(port, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8"), dict(resp.getheaders())
    finally:
        conn.close()


def test_a_missing_or_wrong_token_is_a_401_on_every_path(shared, two_repos, capfd):
    _, _, key_a, _ = two_repos
    init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}})
    mcp_headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    wrong = {"Authorization": "Bearer " + "x" * len(shared.token)}
    near = {"Authorization": "Bearer " + shared.token[:-1]}
    scheme = {"Authorization": "Basic " + shared.token}
    bodies = []
    for path, method, body in [("/health", "GET", None), ("/admin/repos", "POST", "{}"),
                               (f"/mcp/{key_a}", "POST", init), ("/mcp/nobody-00000000", "POST", init),
                               ("/", "GET", None), ("/nowhere", "GET", None)]:
        for extra in ({}, wrong, near, scheme):
            status, text, headers = _raw(shared.port, method, path, {**mcp_headers, **extra}, body)
            assert status == 401, (path, extra, status, text)
            assert json.loads(text) == {"error": "unauthorized"}
            assert headers.get("www-authenticate") == "Bearer"
            bodies.append(text + json.dumps(headers))
    # the right token gets through, and an unknown repo is then a 404, not a 401
    status, _, _ = _raw(shared.port, "POST", "/mcp/nobody-00000000",
                        {**mcp_headers, "Authorization": f"Bearer {shared.token}"}, init)
    assert status == 404
    out = capfd.readouterr()
    assert shared.token not in out.out + out.err + "".join(bodies)


def test_the_token_is_compared_in_constant_time():
    src = (SRC / "shared_server.py").read_text(encoding="utf-8")
    assert "hmac.compare_digest" in src and "==" not in re.search(
        r"def _authorized.*?return (.*)", src, re.S).group(1).split("\n")[0]


def test_an_mcp_client_with_the_token_lists_every_tool_in_order(two_repos, shared):
    _, _, key_a, _ = two_repos

    async def go():
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        headers = {"Authorization": f"Bearer {shared.token}"}
        async with streamablehttp_client(shared.url(key_a), headers=headers) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return [t.name for t in (await s.list_tools()).tools]

    assert anyio.run(go) == list(M._TOOL_ORDER)


# ── (b) per-repo state ───────────────────────────────────────────────────────

def test_two_repos_have_their_own_state_generation_and_locks(two_repos, shared):
    a, b, key_a, key_b = two_repos
    assert key_a != key_b and key_a == repo_context.repo_key(str(a))
    for key, word in ((key_a, "alpha"), (key_b, "bravo")):
        _, text, is_error = shared.call(key, "get_symbol_source", {"symbol": "top"})
        assert not is_error and f'return "{word}"' in text
    ca, cb = shared.app.contexts()[key_a], shared.app.contexts()[key_b]
    assert ca.state is not cb.state and ca.state.generation == cb.state.generation == 1
    assert ca.state.retriever.built_for == str(a) and cb.state.retriever.built_for == str(b)
    for name in ("load_lock", "reload_lock", "reindex_lock", "observers"):
        assert getattr(ca, name) is not getattr(cb, name), name
    assert ca.index_dir == str(a / ".idx-a") and cb.index_dir == str(b / ".code-index")
    assert M._state is None, "the stdio globals are not the shared server's state"


def test_a_write_lock_held_on_one_repo_does_not_block_another(two_repos, shared):
    _, _, key_a, key_b = two_repos
    ca, cb = shared.app.contexts()[key_a], shared.app.contexts()[key_b]
    probe = ("import sys; sys.path.insert(0, sys.argv[1]); import index_lock; "
             "h = index_lock.try_acquire(sys.argv[2], index_lock.WRITE_LOCK, 'probe'); "
             "print('free' if h else 'busy')")

    def other_process_sees(index_dir):
        done = subprocess.run([sys.executable, "-c", probe, str(SRC), index_dir], capture_output=True,
                              text=True, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return done.stdout.strip()

    with index_lock.acquire(ca.index_dir, index_lock.WRITE_LOCK, "test"):
        assert other_process_sees(ca.index_dir) == "busy"
        assert other_process_sees(cb.index_dir) == "free"
    assert other_process_sees(ca.index_dir) == "free"


@pytest.mark.skipif(not M._WATCHDOG_AVAILABLE, reason="watchdog not installed")
def test_each_repo_gets_its_own_watchdog(env, monkeypatch):
    started = []
    monkeypatch.setattr(M, "_start_observer", lambda repo, debounce, lock: started.append(
        (repo, lock.path, repo_context.current())) or f"observer-{len(started)}")
    s = _start(env, monkeypatch, watch=True)
    try:
        a = make_repo(env / "repo-a", "alpha")
        b = make_repo(env / "repo-b", "bravo")
        key_a, key_b = s.register(a), s.register(b)
    finally:
        s.live.stop()
    assert sorted(r for r, _, _ in started) == sorted([str(a), str(b)])
    assert len({lock for _, lock, _ in started}) == 2          # two watch.lock files, one per index
    assert all(lock.startswith(r) for r, lock, _ in started)
    assert {ctx.key for _, _, ctx in started} == {key_a, key_b}


# ── (c) a read during a reindex ──────────────────────────────────────────────

def test_reads_answer_during_a_reindex_and_the_swap_is_one_generation(two_repos, shared, monkeypatch):
    a, b, key_a, key_b = two_repos
    for key in (key_a, key_b):
        shared.call(key, "get_symbol_source", {"symbol": "top"})
    ca, cb = shared.app.contexts()[key_a], shared.app.contexts()[key_b]
    before_a, before_b = ca.state, cb.state

    started, release, ran = threading.Event(), threading.Event(), []

    def fake_writer(root, args, timeout=None):
        ran.append((root, list(args)))
        started.set()
        assert release.wait(60), "the test never released the writer"
        return 0, "--- REINDEX (Incremental) COMPLETE ---"

    monkeypatch.setattr(repo_writer, "run_writer", fake_writer)
    result = {}
    t = threading.Thread(target=lambda: result.update(r=shared.call(key_a, "reindex")))
    t.start()
    try:
        assert started.wait(60)
        for _ in range(6):      # both repos answer, from the generation they had, while A writes
            assert 'return "alpha"' in shared.call(key_a, "get_symbol_source", {"symbol": "top"})[1]
            assert 'return "bravo"' in shared.call(key_b, "get_symbol_source", {"symbol": "top"})[1]
            assert ca.state is before_a and cb.state is before_b
    finally:
        release.set()
        t.join(60)
    assert ran == [(str(a), ["reindex"])]
    assert "COMPLETE" in result["r"][1] and not result["r"][2]
    assert ca.state is not before_a and ca.state.generation == before_a.generation + 1
    assert cb.state is before_b                                  # B was never swapped


def test_a_call_that_straddles_a_swap_reads_one_generation(two_repos, shared):
    _, _, key_a, key_b = two_repos
    for key in (key_a, key_b):
        shared.call(key, "get_symbol_source", {"symbol": "top"})
    ca, cb = shared.app.contexts()[key_a], shared.app.contexts()[key_b]
    seen = {}

    def straddle():
        with repo_context.bind(ca):
            @M._bind_index
            def tool():
                first = M._index()
                M._reload_indexes()             # the watchdog (or a reindex) swaps mid-call
                seen["pair"] = (first, M._index(), M._get_hybrid_retriever())
            tool()
            seen["after"] = M._index()

    t = threading.Thread(target=straddle)
    t.start()
    t.join(30)
    first, second, retriever = seen["pair"]
    assert first is second and retriever is first.retriever
    assert seen["after"] is not first and seen["after"].generation == first.generation + 1
    assert cb.state.generation == 1 and M._state is None


def test_the_watchdog_run_in_a_shared_server_writes_in_a_child_and_reloads_only_its_repo(
        two_repos, shared, monkeypatch):
    a, b, key_a, key_b = two_repos
    for key in (key_a, key_b):
        shared.call(key, "get_symbol_source", {"symbol": "top"})
    ca, cb = shared.app.contexts()[key_a], shared.app.contexts()[key_b]
    before_a, before_b = ca.state, cb.state
    calls = []
    monkeypatch.setattr(repo_writer, "run_writer",
                        lambda root, args, timeout=None: calls.append((root, list(args))) or (0, ""))
    M._ReindexDebouncer(delay=0.0, ctx=ca)._fire()          # what the timer thread runs
    assert calls == [(str(a), ["incremental"])]
    assert ca.state is not before_a and cb.state is before_b


def test_a_busy_write_lock_makes_the_writer_child_exit_75(tmp_path):
    repo = make_repo(tmp_path / "repo", "alpha")
    with index_lock.acquire(str(repo / ".code-index"), index_lock.WRITE_LOCK, "test holder"):
        code, text = repo_writer.run_writer(str(repo), ["incremental"], timeout=240)
    assert code == repo_writer.BUSY and "test holder" in text


# ── (d) closing a client leaves the server up ────────────────────────────────

def test_closing_a_client_session_leaves_the_server_running(two_repos, shared):
    _, _, key_a, _ = two_repos
    for _ in range(3):      # each call opens a session and closes it (DELETE) on the way out
        _, text, _ = shared.call(key_a, "get_symbol_source", {"symbol": "top"})
        assert 'return "alpha"' in text
        status, body = shared_host.request(shared.port, shared.token, "GET", "/health")
        assert status == 200 and body["ok"] and key_a in body["repos"]
    assert shared.live.thread.is_alive()


# ── isolation: one repo's calls never read another's index, config or files ──

def test_a_call_for_one_repo_never_reads_another(two_repos, shared):
    a, b, key_a, key_b = two_repos
    errors = []

    def hammer(key, word, other):
        try:
            for _ in range(15):
                init, text, is_error = shared.call(key, "get_symbol_source", {"symbol": "top"})
                assert not is_error and f'return "{word}"' in text and other not in text
                assert init.instructions and str(tmp_root(key)) in init.instructions
                assert str(tmp_root(other_key(key))) not in init.instructions
        except BaseException as exc:    # noqa: BLE001 — surfaced below
            errors.append(exc)

    roots = {key_a: a, key_b: b}
    tmp_root = roots.__getitem__
    other_key = lambda k: key_b if k == key_a else key_a   # noqa: E731
    threads = [threading.Thread(target=hammer, args=(key_a, "alpha", "bravo")),
               threading.Thread(target=hammer, args=(key_b, "bravo", "alpha"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(180)
    assert not errors, errors
    # the config each repo's call used was its own: A's indexer.toml moved A's index
    ca, cb = shared.app.contexts()[key_a], shared.app.contexts()[key_b]
    assert (ca.state.retriever.built_for, cb.state.retriever.built_for) == (str(a), str(b))
    assert ca.index_dir != cb.index_dir


def test_the_shared_server_never_changes_directory(env, monkeypatch):
    here = os.getcwd()

    def refuse(path):
        raise AssertionError(f"os.chdir({path!r}) in the shared server")

    monkeypatch.setattr(os, "chdir", refuse)
    s = _start(env, monkeypatch)
    try:
        repo = make_repo(env / "repo-a", "alpha")
        key = s.register(repo)
        assert 'return "alpha"' in s.call(key, "get_symbol_source", {"symbol": "top"})[1]
    finally:
        s.live.stop()
    assert os.getcwd() == here
    for name in NEW_MODULES:
        assert "os.chdir" not in (SRC / name).read_text(encoding="utf-8"), name


def test_a_repo_with_another_embedder_is_refused_and_not_mounted(shared, env):
    odd = make_repo(env / "odd", "alpha")
    (odd / "indexer.toml").write_text('[embeddings]\nmodel_id = "some/other-model"\n', encoding="utf-8")
    status, body = shared_host.request(shared.port, shared.token, "POST", "/admin/repos",
                                       {"path": str(odd)})
    key = repo_context.repo_key(str(odd))
    assert status == 409 and key in body["error"] and "model_id" in body["error"]
    assert shared_host.request(shared.port, shared.token, "GET", f"/mcp/{key}")[0] == 404
    same = make_repo(env / "same", "bravo")         # spelling the defaults is not a difference
    (same / "indexer.toml").write_text(
        f'[embeddings]\nmodel_id = "{core._DEFAULT_MODEL_ID}"\ndimension = {core._DEFAULT_DIMENSION}\n',
        encoding="utf-8")
    assert shared.register(same)


def test_a_path_that_is_not_a_folder_is_a_400(shared, env):
    status, body = shared_host.request(shared.port, shared.token, "POST", "/admin/repos",
                                       {"path": str(env / "missing")})
    assert status == 400 and "folder" in body["error"]


def test_repo_keys_are_stable_and_distinct(tmp_path):
    one, two = tmp_path / "a" / "App", tmp_path / "b" / "App"
    one.mkdir(parents=True)
    two.mkdir(parents=True)
    assert repo_context.repo_key(str(one)) == repo_context.repo_key(str(one))
    assert repo_context.repo_key(str(one)) != repo_context.repo_key(str(two))
    assert repo_context.KEY_RE.match(repo_context.repo_key(str(one)))
    assert repo_context.repo_key(str(one)).startswith("app-")


# ── stdio is the single-root case ────────────────────────────────────────────

def test_unbound_the_root_and_index_dir_are_the_working_directory_as_before(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    index_location.reset()
    assert config.bound_root() is None and config.current_root() == os.getcwd()
    assert repo_context.current() is None and M._slot() is M._DEFAULT_SLOT
    assert M._repo_root() == os.getcwd()
    assert index_location.index_dir() == config.DEFAULT_INDEX_DIR      # still relative, as before
    index_location.reset()


def test_the_default_slot_reads_and_writes_the_module_globals(monkeypatch):
    monkeypatch.setattr(M, "_state", None)
    monkeypatch.setattr(M, "_generation", 7)
    slot = M._slot()
    assert slot.state is None and slot.generation == 7
    slot.generation += 1
    sentinel = object()
    slot.state = sentinel
    assert M._generation == 8 and M._state is sentinel
    assert slot.reindex_lock is M._reindex_lock and slot.observers is M._observers


# ── the helper and the files ─────────────────────────────────────────────────

def test_each_launch_writes_a_fresh_token_and_server_json_under_the_shared_dir(env):
    lock = shared_host.acquire_lock()
    assert lock is not None and shared_host.acquire_lock() is None and shared_host.lock_is_held()
    first = shared_host.write_fresh_token()
    second = shared_host.write_fresh_token()
    shared_host.write_server_json(4321)
    assert first != second and shared_host.read_token() == second and len(second) >= 43
    assert shared_host.read_server_json()["port"] == 4321
    assert Path(shared_host.shared_file("token")).parent == env / "shared"
    shared_host.release_lock(lock)
    assert not shared_host.lock_is_held()


def test_connect_starts_the_server_hidden_and_without_the_token_on_its_command_line(env, monkeypatch):
    shared_host.write_fresh_token()
    token = shared_host.read_token()
    seen = []

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            seen.append((cmd, kwargs))

    monkeypatch.setattr(connect.subprocess, "Popen", FakePopen)
    connect.start_server()
    cmd, kwargs = seen[0]
    assert token not in " ".join(cmd) and not any(token in str(v) for v in kwargs.values())
    assert cmd[-1].endswith("shared_server.py")
    assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["cwd"] == shared_host.work_dir()
    if sys.platform == "win32":
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
    else:
        assert kwargs["start_new_session"] is True


def test_connect_prints_the_header_for_a_server_that_is_up(shared, env, monkeypatch, capsys):
    repo = make_repo(env / "repo-a", "alpha")
    monkeypatch.setattr(shared_host, "healthy", lambda timeout=1.5: True)
    monkeypatch.setattr(shared_host, "read_server_json", lambda: {"port": shared.port})
    monkeypatch.setattr(shared_host, "read_token", lambda: shared.token)
    assert connect.main(["--repo", str(repo), "--wait", "2"]) == 0
    # The server runs inside this process and logs to stdout too; the helper's output is the last line.
    printed = capsys.readouterr().out.strip().splitlines()
    assert json.loads(printed[-1]) == {"Authorization": f"Bearer {shared.token}"}
    assert repo_context.repo_key(str(repo)) in shared.app.contexts()       # and it registered the repo


def test_connect_print_url_names_the_repo_key(env, capsys):
    repo = env / "somewhere"
    repo.mkdir()
    assert connect.main(["--repo", str(repo), "--print-url"]) == 0
    url = capsys.readouterr().out.strip()
    assert url == f"http://127.0.0.1:{shared_host.DEFAULT_PORT}/mcp/{repo_context.repo_key(str(repo))}"


def test_only_the_loopback_address_is_bound_and_every_child_hides_its_window():
    binds, spawns = [], []
    for name in NEW_MODULES:
        source = (SRC / name).read_text(encoding="utf-8")
        assert "0.0.0.0" not in source and "INADDR_ANY" not in source, name
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr == "bind" and ast.unparse(node.func.value) != "repo_context":
                binds.append((name, ast.unparse(node.args[0])))
            if node.func.attr in ("run", "Popen", "call", "check_output", "check_call") and \
                    ast.unparse(node.func.value) == "subprocess":
                spawns.append((name, {k.arg for k in node.keywords}))
    assert binds == [("shared_server.py", "('127.0.0.1', port)")]
    assert spawns and all({"creationflags"} & kws or {"start_new_session"} & kws for _, kws in spawns), spawns


# ── a starting server and the helpers' lock probes ───────────────────────────

def _main_in_a_thread(monkeypatch):
    """`shared_server.main(["--port", "0"])` in a thread. Returns (thread, its return values, the uvicorn
    servers it built, so a test can ask the real server to stop)."""
    import uvicorn
    import utf8_stdio
    monkeypatch.setattr(utf8_stdio, "utf8_stdio", lambda: None)     # don't re-wrap pytest's captured streams
    servers, result = [], []
    real = uvicorn.Server

    class Recording(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)

    monkeypatch.setattr(uvicorn, "Server", Recording)
    return threading.Thread(target=lambda: result.append(shared_server.main(["--port", "0"])),
                            daemon=True), result, servers


def test_a_starting_server_waits_out_a_probe_that_holds_the_lock_for_a_moment(env, monkeypatch):
    """Review 1, item 1: every helper's "is a server up?" check takes server.lock for an instant, and a
    crashed server's replacement is started by exactly that kind of helper. The new server must not take
    one such instant for another server's ownership and exit, because nothing would respawn it."""
    held = shared_host.acquire_lock()
    assert held is not None
    thread, result, servers = _main_in_a_thread(monkeypatch)
    stop_probing = threading.Event()

    def probe():                                    # four sessions opening at once, polling the lock
        while not stop_probing.is_set():
            shared_host.lock_is_held()
            time.sleep(0.005)

    prober = threading.Thread(target=probe, daemon=True)
    prober.start()
    thread.start()
    try:
        time.sleep(0.6)                             # main() is inside its retries: the lock is held
        assert result == [] and shared_host.read_server_json() is None
        shared_host.release_lock(held)              # the window ends while main() is still acquiring
        _until(lambda: shared_host.read_server_json() is not None, timeout=60, what="the server to come up")
        status, body = shared_host.request(shared_host.read_server_json()["port"], shared_host.read_token(),
                                           "GET", "/health")
        assert status == 200 and body["ok"] is True
        assert result == []                         # still serving, it did not exit
    finally:
        stop_probing.set()
        for server in servers:
            server.should_exit = True
        thread.join(60)
        prober.join(10)
    assert result == [0]
    assert shared_host.read_server_json() is None and not shared_host.lock_is_held()


def test_a_server_that_never_gets_the_lock_exits_quietly_after_the_wait(env, monkeypatch, capsys):
    monkeypatch.setattr(shared_host, "LOCK_WAIT_S", 0.3)
    held = shared_host.acquire_lock()
    started = time.monotonic()
    try:
        assert shared_server.main(["--port", "0"]) == 0
        assert time.monotonic() - started >= 0.3                    # it did wait
        assert "another server holds server.lock" in capsys.readouterr().out
        assert shared_host.read_token() is None and shared_host.read_server_json() is None
        assert shared_host.lock_is_held()                           # and left the real owner's lock alone
    finally:
        shared_host.release_lock(held)


# ── (e) a killed server is replaced, with a new token ────────────────────────

def test_after_the_server_is_killed_the_helper_starts_a_new_one_with_a_new_token(env, monkeypatch, capsys):
    monkeypatch.setenv("CODE_INDEXER_HTTP_PORT", "0")           # any free port
    monkeypatch.setenv("CODE_INDEXER_DEVICE", "cpu")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    repo = make_repo(env / "repo-a", "alpha")
    pids = []

    def run_connect():
        assert connect.main(["--repo", str(repo), "--wait", "120"]) == 0
        header = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        info = shared_host.read_server_json()
        pids.append(info["pid"])
        return header["Authorization"].removeprefix("Bearer "), info

    try:
        token1, info1 = run_connect()
        status, body = shared_host.request(info1["port"], token1, "GET", "/health")
        assert status == 200 and repo_context.repo_key(str(repo)) in body["repos"]
        os.kill(info1["pid"], 9)
        _until(lambda: not shared_host.lock_is_held(), what="the OS to drop the killed server's lock")
        assert not shared_host.healthy()
        token2, info2 = run_connect()
        assert token2 != token1 and info2["pid"] != info1["pid"]
        assert shared_host.request(info2["port"], token2, "GET", "/health")[0] == 200
        # the old token no longer opens anything
        assert shared_host.request(info2["port"], token1, "GET", "/health")[0] == 401
        log = Path(shared_host.shared_file("server.log")).read_text(encoding="utf-8", errors="replace")
        assert token1 not in log and token2 not in log
    finally:
        for pid in pids:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
