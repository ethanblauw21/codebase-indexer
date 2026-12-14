"""ADR-061: the 17 MCP tools live in `src/mcp_tools/`, one module per intent, and reach
`MCPServer`'s state only through the module object, at call time.

Why it needs a guard: about 50 `monkeypatch.setattr(M, "<name>", ...)` calls in `tests/` replace
`MCPServer` module globals. A tool module that did `from MCPServer import _db` would bind the
real `_db` at import, the patch would no longer reach it, and some tests would pass against
whatever real state happens to be loaded. So:

  (a) no `from MCPServer import` in any `mcp_tools` module, at any nesting level, and no
      `import MCPServer` that is not `import MCPServer as srv`;
  (b) no tool module over 650 lines;
  (c) `M.<tool> is mcp_tools.<group>.<tool>` for all 17 tools;
  (d) the in-process `tools/list` (names, order, descriptions, schemas, annotations) equals
      `tests/fixtures/mcp_tools_list_baseline.json`, captured from master before the move.

Plus: no patch-target name is bound at import time or called bare in a tool module, and
`python src/MCPServer.py` runs the one `MCPServer` the tool modules import.
"""
import ast
import importlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TOOLS_DIR = SRC / "mcp_tools"
BASELINE = ROOT / "tests" / "fixtures" / "mcp_tools_list_baseline.json"

MAX_LINES = 650
SCRIPT_RUN_DEADLINE_S = 120   # the script-run server must answer tools/list within this

# The group of every tool: ADR-061 rule 1, and the groups in src/CLAUDE.md.
GROUPS = {
    "search": ("semantic_code_search", "find_similar_code"),
    "lookup": ("get_file_outline", "get_symbol_source", "changed_symbols"),
    "impact": ("analyze_blast_radius", "detect_pattern_violations"),
    "tracing": ("trace_data_flow", "investigate_architecture"),
    "plc": ("what_writes",),   # tracing.py with it is 763 lines: over MAX_LINES (ADR-061 rule 5)
    "discovery": ("find_test_coverage", "find_dead_code", "find_unabstracted_collection_reads",
                  "map_module_communities", "verify_candidate_edges"),
    "maintenance": ("reindex", "index_status"),
}

# Every `MCPServer` attribute that tests replace with monkeypatch.setattr (step 4 of the ADR-061
# build, re-measured with tests/ at 24ec19a). A tool module must reach each of these as
# `srv.<name>`, looked up when the tool runs, never bound when the module is imported.
PATCHED = frozenset({
    "_ensure_indexes", "_search", "_reload_indexes", "_reindex", "_db", "embed_tokenizer",
    "_state", "_index_built", "_git_run", "HybridRetriever", "_texts_by_file", "_start_observer",
    "_restore_index", "_get_hybrid_retriever", "_faiss_stamp", "_caller_evidence",
    "_WATCH_RETRY_S", "IterativeRetriever",
})


def _module_files() -> list[Path]:
    """Every `src/mcp_tools/*.py`. Fails when the package is missing, so the guards below
    cannot pass by checking nothing."""
    files = sorted(TOOLS_DIR.glob("*.py"))
    assert files, f"{TOOLS_DIR} has no modules yet"
    missing = {f"{g}.py" for g in GROUPS} - {f.name for f in files}
    assert not missing, f"missing tool modules: {sorted(missing)}"
    return files


def _tools_list() -> list[dict]:
    """The in-process tools/list, in the shape the baseline was captured in."""
    import MCPServer as M
    tools = anyio.run(M.mcp.list_tools)
    out = [
        {
            "name": t.name,
            "description": t.description,
            "inputSchema": t.inputSchema,
            "annotations": (t.annotations.model_dump(mode="json", exclude_none=True)
                            if t.annotations else None),
        }
        for t in tools
    ]
    return json.loads(json.dumps(out, sort_keys=True, ensure_ascii=False))   # same normal form as the file


# (a) --------------------------------------------------------------------------------------

def test_no_module_imports_names_from_mcpserver():
    bad = []
    for f in _module_files():
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"), filename=str(f))):
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "MCPServer":
                bad.append(f"{f.name}:{node.lineno} from MCPServer import ...")
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name == "MCPServer" and a.asname != "srv":
                        bad.append(f"{f.name}:{node.lineno} import MCPServer"
                                   f"{' as ' + a.asname if a.asname else ''} (only `as srv` is allowed)")
    assert not bad, "a name imported from MCPServer is bound at import time, so a " \
                    "monkeypatch.setattr(M, ...) no longer reaches it: " + "; ".join(bad)


# (b) --------------------------------------------------------------------------------------

def test_no_module_is_over_the_size_limit():
    big = {f.name: n for f in _module_files()
           if (n := len(f.read_text(encoding="utf-8").splitlines())) > MAX_LINES}
    assert not big, f"over {MAX_LINES} lines (ADR-061 rule 5: move what_writes to plc.py): {big}"


# (c) --------------------------------------------------------------------------------------

def test_every_tool_is_the_group_modules_function():
    import MCPServer as M
    _module_files()
    named = [t for tools in GROUPS.values() for t in tools]
    assert len(named) == len(set(named)) == 17
    baseline_names = {t["name"] for t in json.loads(BASELINE.read_text(encoding="utf-8"))}
    assert set(named) == baseline_names, "the group map in this test does not name the 17 tools"
    wrong = []
    for group, tools in GROUPS.items():
        mod = importlib.import_module(f"mcp_tools.{group}")
        for tool in tools:
            if getattr(M, tool, None) is not getattr(mod, tool, object()):
                wrong.append(f"M.{tool} is not mcp_tools.{group}.{tool}")
    assert not wrong, "; ".join(wrong)


def test_tool_modules_share_the_one_mcpserver():
    """Each module's `srv` is the module object the tests patch, not a second copy."""
    import MCPServer as M
    for group in GROUPS:
        mod = importlib.import_module(f"mcp_tools.{group}")
        assert mod.srv is M, f"mcp_tools.{group}.srv is not the imported MCPServer"


# (d) --------------------------------------------------------------------------------------

def test_tools_list_equals_the_baseline():
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    now = _tools_list()
    assert [t["name"] for t in now] == [t["name"] for t in baseline], "tool order changed"
    for new, old in zip(now, baseline):
        assert new == old, f"tools/list entry for {old['name']} changed"
    assert now == baseline


# No patch target is bound at import time ---------------------------------------------------

def _attr_of_srv(node) -> str | None:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "srv":
        return node.attr
    return None


def _local_names(fn) -> set[str]:
    """Names a function binds itself (arguments, assignments, `with ... as`, imports), not
    looking inside nested functions. `_reindex` has a local `_db` that shadows the global."""
    a = fn.args
    names = {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs}
    names |= {x.arg for x in (a.vararg, a.kwarg) if x is not None}
    stack = list(fn.body)
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(n.name)
            continue
        if isinstance(n, ast.Lambda):
            continue
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            names.add(n.id)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            names.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            names |= {(x.asname or x.name).split(".")[0] for x in n.names}
        stack.extend(ast.iter_child_nodes(n))
    return names


def _bare_patch_targets(tree) -> list[ast.Name]:
    """Loads of a patch-target name that resolve to the module, not to a local of the function."""
    found: list[ast.Name] = []

    def visit(node, local: frozenset[str]):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local = local | _local_names(node)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) \
                and node.id in PATCHED and node.id not in local:
            found.append(node)
        for child in ast.iter_child_nodes(node):
            visit(child, local)

    visit(tree, frozenset())
    return found


def test_patch_targets_are_looked_up_when_the_tool_runs():
    bare, captured = [], []
    for f in _module_files():
        tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
        # a patch target called or read bare: the monkeypatch would not reach it
        bare += [f"{f.name}:{n.lineno} {n.id}" for n in _bare_patch_targets(tree)]
        # import-time evaluation: module-level statements, decorators and default values
        at_import: list[ast.AST] = []
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                at_import += stmt.decorator_list + stmt.args.defaults
                at_import += [d for d in stmt.args.kw_defaults if d is not None]
            elif isinstance(stmt, ast.ClassDef):
                at_import += stmt.decorator_list + stmt.bases
            elif not isinstance(stmt, (ast.Import, ast.ImportFrom)):
                at_import.append(stmt)
        for expr in at_import:
            for node in ast.walk(expr):
                if (name := _attr_of_srv(node)) in PATCHED:
                    captured.append(f"{f.name}:{node.lineno} srv.{name}")
    assert not bare, "use srv.<name> for patch targets: " + "; ".join(bare)
    assert not captured, "patch target read at import time: " + "; ".join(captured)


# The script path: `python src/MCPServer.py` -----------------------------------------------

def test_running_the_script_serves_all_tools_from_one_module(tmp_path):
    """`__main__` hands over to `import MCPServer`, so the tool modules and the server share
    one `IndexState` (ADR-047). A second copy of the file would fail to import the tool
    modules, which wait on the first. Driven over the wire, in a process of its own."""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "CODE_INDEXER_DEVICE": "cpu",
           "HF_HUB_OFFLINE": "1"}
    proc = subprocess.Popen(
        [sys.executable, str(SRC / "MCPServer.py")], cwd=tmp_path, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    # A server that writes a lot to stderr fills the pipe and stalls when nobody reads it, and a
    # blocking read of stdout never returns when the server stalls. So stderr is drained by a
    # thread, stdout is read by another that feeds a queue, and the test waits on the queue
    # under one overall deadline: a stalled server is killed and fails the test, with the
    # stderr tail, instead of hanging the suite.
    stderr_chunks: list[bytes] = []
    stdout_lines: queue.Queue = queue.Queue()

    def drain_stderr():
        stderr_chunks.append(proc.stderr.read())

    def read_stdout():
        for line in proc.stdout:
            stdout_lines.put(line)
        stdout_lines.put(None)   # EOF: the server exited

    drainer = threading.Thread(target=drain_stderr, daemon=True)
    reader = threading.Thread(target=read_stdout, daemon=True)
    drainer.start()
    reader.start()

    def send(msg):
        proc.stdin.write((json.dumps(msg) + "\n").encode())
        proc.stdin.flush()

    names, seen = None, []
    try:
        deadline = time.monotonic() + SCRIPT_RUN_DEADLINE_S
        try:
            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"}}})
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        except OSError:
            pass   # the server already exited; the assertion below reports its stderr
        while names is None:
            try:
                line = stdout_lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                break   # the deadline passed with no answer
            if line is None:
                break
            seen.append(line)
            msg = json.loads(line)
            if msg.get("id") == 2:
                names = [t["name"] for t in msg["result"]["tools"]]
    finally:
        if names is None:
            proc.kill()   # stalled or dead: do not wait for it
        else:
            try:
                proc.stdin.close()
                proc.wait(60)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
        proc.wait()
        drainer.join(10)
        reader.join(10)
        err = b"".join(stderr_chunks).decode("utf-8", "replace")
    baseline = [t["name"] for t in json.loads(BASELINE.read_text(encoding="utf-8"))]
    assert names == baseline, (f"script run served {names!r} within {SCRIPT_RUN_DEADLINE_S}s; "
                               f"stdout {seen!r}; stderr tail {err[-2000:]!r}")
