"""ADR-067: blast radius at a named commit, the "not found in the index" answer, and the
JSON program for a commit range."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import commit_graph
import commit_radius
import config
import MCPServer as M
from db import CodeDB

SRC = Path(__file__).resolve().parent.parent / "src"
ANCHOR = "src/data/sheetDraft.ts"

MAIN = {
    ANCHOR: "export function useSheetDraft() {\n  const draftState = 1;\n  return draftState;\n}\n",
    "src/data/engine.ts": ("import { useSheetDraft } from './sheetDraft';\n\n"
                           "export function boot() {\n  return useSheetDraft();\n}\n"),
    "src/ui/panel.ts": ("import { useSheetDraft } from '../data/sheetDraft';\n\n"
                        "export function panel() {\n  return useSheetDraft();\n}\n"),
    "src/data/lazy.ts": ("export async function lazy() {\n"
                         "  const mod = await import('./sheetDraft');\n  return mod;\n}\n"),
    "src/data/barrel.ts": "export * from './sheetDraft';\n",
    "src/data/legacy.js": "const draft = require('./sheetDraft');\nmodule.exports = draft;\n",
    "src/other/sheetDraft.ts": "export function other() {\n  return 0;\n}\n",
    "src/other/user.ts": ("import { other } from './sheetDraft';\n\n"
                          "export function useOther() {\n  return other();\n}\n"),
}
FEATURE = {
    ANCHOR: MAIN[ANCHOR] + "\nexport function stageSave(value: number) {\n  return value;\n}\n",
    "src/data/engine.ts": (
        "import { useSheetDraft, stageSave } from './sheetDraft';\n\n"
        "export function boot() {\n  return useSheetDraft();\n}\n\n"
        "export function startSheetSave() {\n  return stageSave(1);\n}\n"),
}
# Every file that imports ANCHOR: statically, by import(), by export-from and by require().
IMPORTERS = ["src/data/barrel.ts", "src/data/engine.ts", "src/data/lazy.ts",
             "src/data/legacy.js", "src/ui/panel.ts"]


def git(repo, *args) -> str:
    done = subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "core.autocrlf=false", *args],
        cwd=repo, capture_output=True, text=True, stdin=subprocess.DEVNULL, encoding="utf-8",
    )
    assert done.returncode == 0, f"git {' '.join(args)} failed: {done.stderr.strip()}"
    return done.stdout.strip()


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    _write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """`main` checked out; `feature`, one commit on, adds stageSave and its only caller."""
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    _write(r, {".gitignore": ".code-index/\n"})
    main = _commit(r, MAIN, "main")
    git(r, "checkout", "-q", "-b", "feature")
    feature = _commit(r, FEATURE, "stage saves")
    git(r, "checkout", "-q", "main")
    monkeypatch.chdir(r)
    return SimpleNamespace(path=r, main=main, feature=feature,
                           store=r / ".git" / commit_graph.STORE_DIRNAME)


def _fake_embed(texts, batch_size=32):
    from core import embed_dimension
    return np.ones((len(texts), embed_dimension()), dtype=np.float32)


@pytest.fixture
def shared(repo, monkeypatch):
    """The repo's shared index of `main`, built by the indexer with a stand-in embedder."""
    import core
    import incremental_indexer as ii
    index = repo.path / ".code-index"
    with monkeypatch.context() as m:
        m.setattr(core, "embed_batch", _fake_embed)
        m.setattr(ii, "summarization_enabled", lambda: False)
        m.setattr(ii, "INDEX_DIR", str(index))
        m.setattr(ii, "DB_PATH", str(index / "graph.db"))
        ii.run_incremental(str(repo.path), interactive=False)
    return index


@pytest.fixture
def loaded(shared, monkeypatch):
    """The tools reading ``shared``, with no model: semantic search finds nothing."""
    from core import DocumentStore
    db = CodeDB(str(shared / "graph.db"))
    state = SimpleNamespace(db=db, doc_store=DocumentStore(str(shared / "graph.db")))
    monkeypatch.setattr(M, "_ensure_indexes", lambda: state)
    monkeypatch.setattr(M, "_search", lambda query, top_n=10: [])
    yield shared
    db.close()


def _snapshot(index: Path) -> tuple:
    conn = sqlite3.connect(str(index / "graph.db"))
    try:
        dump = "\n".join(conn.iterdump())
    finally:
        conn.close()
    faiss_files = {p.name: p.read_bytes() for p in index.glob("*.faiss")}
    assert faiss_files, "the fixture built no FAISS index"
    return dump, faiss_files, sorted(p.name for p in index.iterdir())


def _section(out: str, start: str, end: str | None = None) -> str:
    body = out.split(start, 1)[1]
    return body.split(end, 1)[0] if end else body


# ── without ref: "not found in the index" ────────────────────────────────────

def test_a_symbol_missing_from_the_index_is_not_found_and_lists_no_dependent(repo, loaded):
    out = M.analyze_blast_radius(ANCHOR, "stageSave")

    assert f"`stageSave` not found in the index: {ANCHOR}" in out
    assert f"Indexed commit: {repo.main}" in out
    assert "ref=" in out and "No dependents are listed" in out
    assert "DEPENDENTS (" not in out
    for importer in IMPORTERS:
        assert importer not in out


def test_an_anchor_that_is_not_indexed_says_so_and_lists_no_dependent(repo, loaded):
    out = M.analyze_blast_radius("src/data/gone.ts", "useSheetDraft")

    assert "'src/data/gone.ts' not found in the index: no indexed file has that path" in out
    assert "DEPENDENTS (" not in out and "src/ui/panel.ts" not in out


def test_an_index_with_no_recorded_commit_says_none_is_recorded(repo, loaded):
    M._db()._conn.execute("DELETE FROM index_meta WHERE key = 'last_indexed_commit'")
    assert "Indexed commit: none recorded" in M.analyze_blast_radius(ANCHOR, "stageSave")


def test_a_name_in_the_indexed_text_but_no_symbol_still_gets_the_analysis(repo, loaded):
    assert not M._resolve_symbol_fqns("draftState")
    out = M.analyze_blast_radius(ANCHOR, "draftState")

    assert "not found in the index" not in out
    assert "1. ORIGIN POINT:" in out and "src/ui/panel.ts" in _section(out, "2. DIRECT DEPENDENTS")


@pytest.mark.parametrize("name", ["Drafts.useSheetDraft", "useSheetDraft()", "a::useSheetDraft"])
def test_a_qualified_name_counts_as_present_by_its_last_part(repo, loaded, name):
    assert "not found in the index" not in M.analyze_blast_radius(ANCHOR, name)


def test_part_of_a_longer_identifier_is_not_the_name(repo, loaded):
    assert "`draft` not found in the index" in M.analyze_blast_radius(ANCHOR, "draft")


def test_a_folder_in_the_anchor_keeps_a_same_named_file_out(repo, loaded):
    # `other` is defined only in src/other/sheetDraft.ts
    out = M.analyze_blast_radius(ANCHOR, "other")
    assert f"`other` not found in the index: {ANCHOR} has no symbol" in out
    assert "DEPENDENTS (" not in out

    out = M.analyze_blast_radius("src/new/sheetDraft.ts", "useSheetDraft")
    assert "'src/new/sheetDraft.ts' not found in the index: no indexed file has that path" in out
    assert "DEPENDENTS (" not in out


def test_the_anchor_may_be_a_bare_name_or_a_longer_path(repo, loaded, tmp_path):
    for anchor in ("sheetDraft.ts", "data/sheetDraft.ts", "./" + ANCHOR, str(repo.path / ANCHOR),
                   str(tmp_path / "another-worktree" / ANCHOR), f"repo/{ANCHOR}"):
        out = M.analyze_blast_radius(anchor, "useSheetDraft")
        assert "not found in the index" not in out, anchor


# ── without ref: unchanged for a symbol the anchor has ───────────────────────

def pinned_output(monkeypatch, tmp_path) -> str:
    """The answer over fixed stubs. Uses only names the base commit (221d76f) also has, so
    ``PINNED`` can be checked against it."""
    texts = {"src/scan_policy.py": "def helper():\n    pass\n",
             "src/user.py": "import scan_policy\nscan_policy.helper()\n",
             "src/other.py": "def helper_like():\n    return 'helper'\n"}
    db = CodeDB(str(tmp_path / "pinned.db"))
    with db._tx() as cur:
        cur.execute("INSERT INTO edges(source_fqn, target, kind, resolved_target) "
                    "VALUES ('src/user.py', 'scan_policy', 'IMPORTS', 'src/scan_policy.py')")
    hits = [SimpleNamespace(file=f, scope="Full File_part_1", text=t) for f, t in texts.items()]
    node = SimpleNamespace(fqn="src/user.py::main", file_path="src/user.py")
    maybe = SimpleNamespace(fqn="src/other.py::maybe", file_path="src/other.py")
    monkeypatch.setattr(M, "_ensure_indexes", lambda: None)
    monkeypatch.setattr(M, "_db", lambda: db)
    monkeypatch.setattr(M, "_texts_by_file", lambda: texts)
    monkeypatch.setattr(M, "_search", lambda query, top_n=10: hits)
    monkeypatch.setattr(M, "_caller_evidence", lambda s, a="": ([node], [maybe]))
    try:
        return M.analyze_blast_radius("scan_policy.py", "helper")
    finally:
        db.close()


PINNED = (
    '--- BLAST RADIUS ANALYSIS ---\n'
    'ANCHOR: scan_policy.py | SYMBOL: helper\n'
    '\n'
    '1. ORIGIN POINT:\n'
    '- src/scan_policy.py\n'
    '  [Evidence]: Contains symbol `helper` + Origin Anchor\n'
    '  [Snippet]: def helper():     pass...\n'
    '\n'
    '2. DIRECT DEPENDENTS (Import Graph Validated):\n'
    '- src/user.py\n'
    '  [Evidence]: Contains symbol `helper` + Imports `scan_policy`\n'
    '  [Snippet]: import scan_policy scan_policy.helper()...\n'
    '\n'
    '3. PARALLEL IMPLEMENTATIONS (Semantic/Pattern Matches):\n'
    '- src/other.py\n'
    '  [Evidence]: Contains symbol `helper` + Semantic Pattern Match (No direct imports)\n'
    "  [Snippet]: def helper_like():     return 'helper'...\n"
    '\n'
    '4. UNDERLYING PRIMITIVES (Directionally Validated):\n'
    '  [No anchor-imported primitives detected]\n'
    '\n'
    '5. CALL-GRAPH DEPENDENTS (resolved edges — verified):\n'
    '- src/user.py::main\n'
    '  [File]: src/user.py\n'
    '\n'
    '6. UNVERIFIED NEIGHBOURS (candidate edges — expand radius, review separately):\n'
    '- src/other.py::maybe\n'
    '  [File]: src/other.py\n'
    '\n'
    '    INSTRUCTIONS FOR AI AGENT:\n'
    '    Review the categories and [Evidence] tags.\n'
    '    1. For Direct Dependents, explain how a change to the anchor might break them.\n'
    '    2. For Parallel Implementations, point out if they use the same pattern and should be refactored to match.\n'
    '    3. For Primitives, explain if the core UI components need to be adjusted to support the change.\n'
    '    '
)


def test_without_ref_a_symbol_the_anchor_has_gets_the_base_output_exactly(monkeypatch, tmp_path):
    assert pinned_output(monkeypatch, tmp_path) == PINNED


# ── with ref ─────────────────────────────────────────────────────────────────

def test_a_branch_only_symbol_is_found_with_its_caller_through_ref(repo):
    out = M.analyze_blast_radius(ANCHOR, "stageSave", ref="feature")

    assert f"COMMIT: {repo.feature} (ref feature)" in out
    assert f"[Symbol]: {ANCHOR}::stageSave" in out
    callers = _section(out, "2. CALL-GRAPH CALLERS", "3. IMPORTERS")
    assert "- src/data/engine.ts::startSheetSave" in callers
    assert "boot" not in callers                            # calls another symbol
    assert "parallel implementations) are not covered" in out
    listed = _section(out, "3. IMPORTERS", "\n\n").splitlines()[1:]
    assert listed == [f"- {f}" for f in IMPORTERS]


def test_importers_of_a_same_named_file_elsewhere_are_not_mixed_in(repo):
    here = M.analyze_blast_radius(ANCHOR, "useSheetDraft", ref="feature")
    there = M.analyze_blast_radius("src/other/sheetDraft.ts", "other", ref="feature")

    assert "src/other/user.ts" not in here
    assert _section(there, "3. IMPORTERS").strip().splitlines()[1:] == ["- src/other/user.ts"]


def test_an_ambiguous_anchor_name_lists_the_candidates(repo):
    with pytest.raises(ValueError, match="matches 2 files") as err:
        M.analyze_blast_radius("sheetDraft.ts", "stageSave", ref="feature")
    assert ANCHOR in str(err.value) and "src/other/sheetDraft.ts" in str(err.value)


def test_a_symbol_missing_at_the_commit_names_that_commit(repo):
    out = M.analyze_blast_radius(ANCHOR, "stageSave", ref="main")

    assert f"`stageSave` not found in the index of commit {repo.main}" in out
    assert "No dependents are listed" in out and "IMPORTERS" not in out


def test_a_file_missing_at_the_commit_names_that_commit(repo):
    out = M.analyze_blast_radius("src/data/nope.ts", "stageSave", ref="feature")
    assert f"not found in the index of commit {repo.feature}" in out and "IMPORTERS" not in out


def test_a_concept_name_at_a_commit_still_gets_importers(repo):
    out = M.analyze_blast_radius(ANCHOR, "draftState", ref="feature")
    assert "is not a symbol defined here" in out and "- src/ui/panel.ts" in out


@pytest.mark.parametrize("ref, why", [("no-such-branch", "does not name a commit"),
                                      ("--output=x", "is not a git ref"),
                                      ("", "ref is required")])
def test_a_bad_ref_raises(repo, ref, why):
    with pytest.raises(ValueError, match=why):
        M.analyze_blast_radius(ANCHOR, "stageSave", ref=ref)
    assert not repo.store.exists() or not any(repo.store.iterdir())


def test_a_ref_call_leaves_the_shared_index_unchanged_and_loads_nothing(repo, shared,
                                                                       monkeypatch):
    import core
    monkeypatch.setattr(core, "_get_embed_model",           # the only place the model loads
                        lambda *a, **k: pytest.fail("the embedding model was used"))
    monkeypatch.setattr(M, "_state", None)
    before = _snapshot(shared)

    out = M.analyze_blast_radius(ANCHOR, "stageSave", ref="feature")

    assert "startSheetSave" in out
    assert M._state is None, "a ref call loaded the shared index"
    assert _snapshot(shared) == before
    assert (repo.store / repo.feature / "graph.db").is_file()


def test_a_positional_ref_loads_nothing_either(repo, monkeypatch):
    monkeypatch.setattr(M, "_ensure_indexes", lambda: pytest.fail("the shared index was loaded"))
    assert "startSheetSave" in M.analyze_blast_radius(ANCHOR, "stageSave", "feature")


def test_a_ref_call_in_a_repo_with_no_index_creates_none(repo, monkeypatch):
    monkeypatch.setattr(M, "_state", None)
    M.analyze_blast_radius(ANCHOR, "stageSave", ref="feature")
    assert not (repo.path / ".code-index").exists()


def test_a_bound_repo_gets_the_data_and_the_process_state_is_unchanged(repo, tmp_path,
                                                                       monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    before = (M._index_dir(), M._state, M._bound.get(), os.getcwd())

    with config.bind_root(str(repo.path)):
        out = M.analyze_blast_radius(ANCHOR, "stageSave", ref="feature")

    assert "src/data/engine.ts::startSheetSave" in out
    assert (repo.store / repo.feature / "graph.db").is_file()
    assert not list(elsewhere.iterdir())
    assert (M._index_dir(), M._state, M._bound.get(), os.getcwd()) == before


def test_a_file_that_fails_to_parse_is_reported(repo, monkeypatch, capsys):
    real = commit_graph.parse_file

    def boom(rel, text):
        if rel == "src/ui/panel.ts":
            raise RecursionError("too deep")
        return real(rel, text)

    monkeypatch.setattr(commit_graph, "parse_file", boom)
    out = M.analyze_blast_radius(ANCHOR, "stageSave", ref="feature")
    assert "1 file(s) failed to parse" in out and "src/ui/panel.ts" in out

    report = _report(repo, capsys, f"{repo.main}..feature")
    assert report["parse_failures"] == [{"file": "src/ui/panel.ts",
                                         "error": "RecursionError: too deep"}]


# Their adapters return nothing for these instead of raising.
BROKEN = {
    "app/Broken.csproj": "<Project><ItemGroup></Project>\n",
    "compile_commands.json": '[{"file": "a.cpp",\n',
    "native/compile_commands.json": "{}\n",
    "plc/Broken.L5X": "<RSLogix5000Content>\n",
}
READABLE = {
    "app/Good.csproj": ('\ufeff<Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003">'
                        "\n</Project>\n"),
    "tools/compile_commands.json": "[]\n",
}


def test_a_project_file_its_adapter_would_drop_silently_is_reported(repo, capsys):
    git(repo.path, "checkout", "-q", "feature")
    head = _commit(repo.path, {**BROKEN, **READABLE}, "project files")
    git(repo.path, "checkout", "-q", "main")
    (repo.path / "indexer.toml").write_text('[ignore]\nextra_extensions = [".l5x"]\n',
                                            encoding="utf-8")

    out = M.analyze_blast_radius(ANCHOR, "stageSave", ref=head)
    assert f"{len(BROKEN)} file(s) failed to parse" in out
    assert all(path in out for path in BROKEN)
    report = _report(repo, capsys, head)
    assert sorted(f["file"] for f in report["parse_failures"]) == sorted(BROKEN)


# ── the store ────────────────────────────────────────────────────────────────

def _open(repo, ref):
    return commit_graph.open_commit_graph(str(repo.path), ref, progress=lambda m: None)


def test_a_second_call_reuses_the_graph_until_the_fingerprint_changes(repo, monkeypatch):
    with _open(repo, "feature") as first:
        assert first.built
    with _open(repo, "feature") as second:
        assert not second.built
    monkeypatch.setattr(commit_graph, "fingerprint", lambda path: "another parser")
    with _open(repo, "feature") as third:
        assert third.built
    assert [p.name for p in repo.store.iterdir()] == [repo.feature]


@pytest.mark.parametrize("module", ["type_resolver.py", "category_tagger.py", "scan_policy.py"])
def test_a_change_to_a_module_the_parse_uses_changes_the_fingerprint(repo, tmp_path,
                                                                     monkeypatch, module):
    copy = tmp_path / "parser"
    shutil.copytree(SRC, copy, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(commit_graph, "__file__", str(copy / "commit_graph.py"))
    before = commit_graph.fingerprint(str(repo.path))
    with open(copy / module, "a", encoding="utf-8") as fh:
        fh.write("\n# changed\n")
    assert commit_graph.fingerprint(str(repo.path)) != before


def test_a_build_that_fails_leaves_nothing_behind(repo, monkeypatch):
    monkeypatch.setattr(commit_graph, "resolve_call_edges",
                        lambda db: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        _open(repo, "feature")
    assert list(repo.store.iterdir()) == []


def test_pruning_keeps_five_and_leaves_an_unmarked_directory_alone(repo):
    foreign = repo.store / ("f" * 40)
    foreign.mkdir(parents=True)
    (foreign / "keep.txt").write_text("not ours", encoding="utf-8")
    shas = []
    for i in range(7):
        sha = _commit(repo.path, {"src/n.ts": f"export function n() {{ return {i}; }}\n"}, f"n{i}")
        shas.append(sha)
        with _open(repo, sha):
            pass
        marker = repo.store / sha / commit_graph.MARKER
        os.utime(marker, (1_000_000 + i, 1_000_000 + i))    # distinct, in build order
    with _open(repo, shas[-1]):
        pass

    names = {p.name for p in repo.store.iterdir()}
    assert names == set(shas[-commit_graph.KEEP:]) | {foreign.name}
    assert (foreign / "keep.txt").read_text(encoding="utf-8") == "not ours"


def test_pruning_skips_a_graph_that_is_open(repo, monkeypatch):
    with _open(repo, "main") as held:
        monkeypatch.setattr(commit_graph, "KEEP", 1)
        commit_graph.prune(str(repo.store), repo.feature, keep=1)
        with _open(repo, "feature"):
            pass
        assert held.db.get_file_record(ANCHOR)              # still readable
    assert (repo.store / repo.feature).is_dir()


# ── the JSON program ─────────────────────────────────────────────────────────

def _report(repo, capsys, rev_range: str) -> dict:
    capsys.readouterr()
    assert commit_radius.main(["--repo", str(repo.path), rev_range]) == 0
    return json.loads(capsys.readouterr().out)


def test_json_for_a_one_commit_range(repo, capsys):
    report = _report(repo, capsys, repo.feature)

    assert report["base"] == repo.main and report["commit"] == repo.feature
    assert report["semantic_matches"] == "not covered"
    by_name = {s["name"]: s for s in report["symbols"]}
    assert set(by_name) == {"stageSave", "startSheetSave"}
    stage = by_name["stageSave"]
    assert stage["symbol"] == f"{ANCHOR}::stageSave" and stage["file_status"] == "modified"
    assert stage["callers"] == [{"symbol": "src/data/engine.ts::startSheetSave",
                                 "file": "src/data/engine.ts"}]
    assert stage["unverified_callers"] == []
    assert stage["importers"] == IMPORTERS
    assert report["deleted"] == report["unindexed"] == report["parse_failures"] == []


def test_the_program_runs_without_the_mcp_server(repo):
    code = ("import sys, commit_radius; rc = commit_radius.main(sys.argv[1:]); "
            "assert 'MCPServer' not in sys.modules, 'MCPServer was imported'; "
            "import core; assert core._embed_model is None, 'the embedding model was loaded'; "
            "sys.exit(rc)")
    done = subprocess.run(
        [sys.executable, "-c", code, "--repo", str(repo.path), "feature"],
        env={**os.environ, "PYTHONPATH": str(SRC)}, capture_output=True, text=True,
        stdin=subprocess.DEVNULL, encoding="utf-8")
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["commit"] == repo.feature


def test_two_and_three_dot_ranges_and_the_path_lists(repo, capsys):
    git(repo.path, "checkout", "-q", "feature")
    (repo.path / "src/other/user.ts").unlink()
    (repo.path / "logo.png").write_bytes(b"\x89PNG\x00\x01")
    git(repo.path, "mv", "src/ui/panel.ts", "src/ui/my panel.ts")
    head = _commit(repo.path, {"notes.md": "# notes\n",
                               "src/data/barrel.ts": "// all of it\nexport * from './sheetDraft';\n"},
                   "shuffle")
    git(repo.path, "checkout", "-q", "main")
    moved = _commit(repo.path, {"src/late.ts": "export function late() {}\n"}, "main moves on")

    merged = _report(repo, capsys, f"main...{head}")
    assert merged["base"] == repo.main
    assert merged["deleted"] == ["src/other/user.ts"]
    assert set(merged["unindexed"]) == {"logo.png", "notes.md"}
    assert set(merged["no_symbols"]) == {"src/data/barrel.ts", "src/ui/my panel.ts"}
    assert {s["name"] for s in merged["symbols"]} == {"stageSave", "startSheetSave"}

    direct = _report(repo, capsys, f"main..{head}")
    assert direct["base"] == moved and "src/late.ts" in direct["deleted"]


def test_an_edit_in_a_renamed_file_reports_its_symbol(repo, capsys):
    git(repo.path, "mv", "src/ui/panel.ts", "src/ui/my panel.ts")
    _commit(repo.path, {"src/ui/my panel.ts": MAIN["src/ui/panel.ts"].replace(
        "return useSheetDraft();", "return useSheetDraft() + 1;")}, "rename and edit")

    [symbol] = _report(repo, capsys, "HEAD")["symbols"]
    assert symbol["name"] == "panel" and symbol["file"] == "src/ui/my panel.ts"
    assert symbol["file_status"] == "renamed"


def test_every_changed_symbol_is_listed_past_25(repo, capsys):
    body = "".join(f"export function f{i}() {{ return {i}; }}\n" for i in range(40))
    _commit(repo.path, {"src/many.ts": body}, "many")
    report = _report(repo, capsys, "HEAD")
    assert len(report["symbols"]) == 40
    assert {s["file_status"] for s in report["symbols"]} == {"added"}
    assert all({"callers", "unverified_callers", "importers"} <= s.keys() for s in report["symbols"])


def test_a_root_commit_is_compared_with_the_empty_tree(repo, capsys):
    root = git(repo.path, "rev-list", "--max-parents=0", "main")
    report = _report(repo, capsys, root)
    assert {"useSheetDraft", "boot"} <= {s["name"] for s in report["symbols"]}


@pytest.mark.parametrize("args, why", [(["nope"], "does not name a commit"),
                                       (["a..--x"], "does not name a commit"),
                                       (["--repo", ".", "HEAD;x y"], "is not a git ref")])
def test_a_bad_range_exits_non_zero_with_a_message(repo, capsys, args, why):
    assert commit_radius.main(args) != 0
    out, err = capsys.readouterr()
    assert out == "" and why in err


def test_outside_git_exits_non_zero_with_a_message(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert commit_radius.main(["--repo", str(tmp_path), "HEAD"]) != 0
    out, err = capsys.readouterr()
    assert out == "" and "not inside a git checkout" in err


# ── the replay script ────────────────────────────────────────────────────────

def test_the_replay_passes_on_the_caller_and_fails_on_a_file_that_only_imports(repo, tmp_path,
                                                                                capsys,
                                                                                monkeypatch):
    monkeypatch.syspath_prepend(str(SRC.parent / "tools"))
    import commit_radius_replay as replay
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(replay.tempfile, "tempdir", str(scratch))
    args = ["--source", str(repo.path), "--commit", repo.feature,
            "--range", f"{repo.main}..{repo.feature}", "--anchor", ANCHOR, "--symbol", "stageSave"]

    assert replay.main([*args, "--expect-caller", "src/data/engine.ts::startSheetSave"]) == 0
    assert "PASS: " in capsys.readouterr().out
    # boot is in a file that imports the anchor, and calls a different symbol of it
    assert replay.main([*args, "--expect-caller", "src/data/engine.ts::boot"]) == 1
    assert "FAIL: src/data/engine.ts::boot is not a verified caller" in capsys.readouterr().out
    assert not list(scratch.iterdir()), "a clone was left behind"
    assert not (repo.path / ".code-index").exists() and not repo.store.exists()


def test_the_replay_prints_an_answer_the_console_encoding_cannot_hold(repo):
    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    code = ("import sys, commit_radius_replay as r, commit_graph\n"
            "real = commit_graph.parse_file\n"
            "def parse(rel, text):\n"
            "    if rel == 'src/ui/panel.ts':\n"
            "        raise RecursionError('too deep')\n"
            "    return real(rel, text)\n"
            "commit_graph.parse_file = parse\n"
            "sys.exit(r.main(sys.argv[1:]))\n")
    env["PYTHONPATH"] = os.pathsep.join([str(SRC.parent / "tools"), str(SRC)])
    done = subprocess.run(
        [sys.executable, "-c", code, "--source", str(repo.path), "--commit", repo.feature,
         "--range", repo.feature, "--anchor", ANCHOR, "--symbol", "stageSave",
         "--expect-caller", "src/data/engine.ts::startSheetSave"],
        env=env, capture_output=True, stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")
    assert done.returncode == 0, done.stderr
    assert "failed to parse at this commit" in done.stdout


def test_help_documents_every_field(repo, capsys):
    report = _report(repo, capsys, "feature")
    with pytest.raises(SystemExit):
        commit_radius.main(["--help"])
    help_text = capsys.readouterr().out
    fields = set(report) | set(report["graph"]) | set(report["symbols"][0]) | {"error"}
    for field in fields:
        assert field in help_text, field
    assert "Symbols deleted within the range are not listed" in help_text
