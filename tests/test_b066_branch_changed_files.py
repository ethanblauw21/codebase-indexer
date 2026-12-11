"""ADR-063 (B-066 option 1): `ref` on semantic_code_search and investigate_architecture
marks hits in files the caller's branch changed, keeps them, and lists changed files that
have no hit.

Each fixture builds a temporary git repository (main at v1, a `work` branch that changes
files) and a small CodeDB beside it, as test_symbol_tools.py does. The retriever is stubbed
(`_search`, `_get_hybrid_retriever`), so no model loads and nothing is embedded.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import MCPServer as M
from ast_chunker import parse_file
from db import CodeDB
from hybrid_retriever import RetrievedChunk
from source import md5_file

LIB_V1 = "def beta(x):\n    return x + 1\n"
LIB_V2 = "def beta(x):\n    return x + 2\n"
STAY = "def stay():\n    return 1\n"
UNI_V1 = "def uni():\n    return 'a'\n"
UNI_V2 = "def uni():\n    return 'b'\n"

MARK = "changed on `work`: Read it at that ref"


def git(repo, *args) -> str:
    done = subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "core.autocrlf=false", *args],
        cwd=repo, capture_output=True, text=True, stdin=subprocess.DEVNULL, encoding="utf-8",
    )
    assert done.returncode == 0, f"git {' '.join(args)} failed: {done.stderr.strip()}"
    return done.stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def _index(db: CodeDB, root: Path, rels: list[str]) -> None:
    for rel in rels:
        result = parse_file(rel, (root / rel).read_text(encoding="utf-8"))
        db.upsert_file(rel, md5_file(str(root / rel)), result.symbols, result.edges,
                       references=result.references)


def _chunk(file: str, scope: str | None = None, body: str = "def f():\n    return 1\n"):
    scope = scope or f"{file}::f"
    return RetrievedChunk(faiss_id=1, score=0.5, file=file, scope=scope, tier="tier1_surgical",
                          text=f"File: {file}\nScope: {scope}\nLines: 1-2\n\nCode:\n{body}",
                          source="semantic")


class _Retrieval:
    """What the stubbed retriever returns, and how often it was asked."""

    def __init__(self):
        self.chunks: list = []
        self.calls = 0

    def retrieve(self, query, *args, **kwargs):
        self.calls += 1
        return list(self.chunks)


@pytest.fixture
def branched(tmp_path, monkeypatch):
    """`main` at v1 (checked out, indexed as a folder). `work`, branched from it, changes
    lib.py and the non-ASCII file, adds new.py, deletes gone.py and renames old_name.py."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    files = {"pkg/lib.py": LIB_V1, "pkg/stay.py": STAY, "pkg/gone.py": "def gone():\n    pass\n",
             "pkg/old_name.py": "def old():\n    return 0\n", "pkg/ünï.py": UNI_V1,
             "README.md": "v1\n"}
    for rel, text in files.items():
        _write(repo, rel, text)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "v1")
    v1 = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "work")
    _write(repo, "pkg/lib.py", LIB_V2)
    _write(repo, "pkg/ünï.py", UNI_V2)
    _write(repo, "pkg/new.py", "def fresh():\n    return 0\n")
    (repo / "pkg" / "gone.py").unlink()
    git(repo, "mv", "pkg/old_name.py", "pkg/renamed.py")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "work")
    git(repo, "checkout", "-q", "main")

    db = CodeDB(str(tmp_path / "graph.db"))
    _index(db, repo, [r for r in files if r.endswith(".py")])
    db.meta_set("source", "worktree")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(M, "_db", lambda: db)
    monkeypatch.setattr(M, "_ensure_indexes", lambda: None)

    retrieval = _Retrieval()
    monkeypatch.setattr(M, "_search", lambda query, top_n=10: retrieval.retrieve(query))
    monkeypatch.setattr(M, "_get_hybrid_retriever", lambda: SimpleNamespace(
        retrieve=lambda q, **kw: retrieval.retrieve(q), _reranker_enabled=False,
        _reranker_failed=False, _reranker_model_id=""))
    monkeypatch.setattr(M, "embed_tokenizer", SimpleNamespace(count_tokens=len))
    import incremental_indexer
    monkeypatch.setattr(incremental_indexer, "chunker_version_warning", lambda db: "")
    yield SimpleNamespace(repo=repo, db=db, v1=v1, retrieval=retrieval)
    db.close()


def _hits(out: dict) -> dict[str, bool]:
    return {h["file"]: h["changed_on_ref"] for h in out["hits"]}


# ── the mark, in text and in JSON ────────────────────────────────────────────

def test_a_hit_in_a_file_the_branch_changed_is_marked_in_text(branched):
    branched.retrieval.chunks = [_chunk("pkg/lib.py"), _chunk("pkg/stay.py")]
    out = M.semantic_code_search("beta", ref="work")

    blocks = out.split("--- FILE: ")[1:]
    changed = [b for b in blocks if b.startswith("pkg/lib.py")]
    assert len(changed) == 1 and MARK in changed[0].splitlines()[0]


def test_a_hit_in_an_unchanged_file_is_not_marked(branched):
    branched.retrieval.chunks = [_chunk("pkg/lib.py"), _chunk("pkg/stay.py")]
    out = M.semantic_code_search("beta", ref="work")

    stay = [b for b in out.split("--- FILE: ")[1:] if b.startswith("pkg/stay.py")][0]
    assert "changed on" not in stay.split("\n\n")[0]
    assert out.count(MARK) == 1


def test_a_changed_hit_is_kept_not_dropped(branched):
    branched.retrieval.chunks = [_chunk("pkg/lib.py"), _chunk("pkg/stay.py")]
    out = json.loads(M.semantic_code_search("beta", format="json", ref="work"))
    assert [h["file"] for h in out["hits"]] == ["pkg/lib.py", "pkg/stay.py"]


def test_json_flags_each_hit_and_lists_the_changed_files_with_no_hit(branched):
    branched.retrieval.chunks = [_chunk("pkg/lib.py"), _chunk("pkg/stay.py")]
    out = json.loads(M.semantic_code_search("beta", format="json", ref="work"))

    assert _hits(out) == {"pkg/lib.py": True, "pkg/stay.py": False}
    assert out["ref"] == "work"
    assert out["changed_files"] == 6
    assert out["changed_without_hits"] == ["pkg/gone.py", "pkg/new.py", "pkg/old_name.py",
                                           "pkg/renamed.py", "pkg/ünï.py"]


def test_a_changed_file_with_no_hit_is_listed_by_path_in_text(branched):
    branched.retrieval.chunks = [_chunk("pkg/lib.py")]
    out = M.semantic_code_search("beta", ref="work")

    assert "5 file(s) changed on `work` have no hit here" in out
    for path in ("pkg/new.py", "pkg/gone.py", "pkg/ünï.py"):
        assert f"  - {path}\n" in out
    assert "  - pkg/lib.py\n" not in out                 # it has a hit


def test_a_file_the_branch_deleted_or_renamed_away_still_marks_its_hits(branched):
    """The index may still hold chunks of a file that no longer exists on the branch."""
    branched.retrieval.chunks = [_chunk("pkg/gone.py"), _chunk("pkg/old_name.py")]
    out = json.loads(M.semantic_code_search("old", format="json", ref="work"))
    assert _hits(out) == {"pkg/gone.py": True, "pkg/old_name.py": True}
    assert "pkg/gone.py" not in out["changed_without_hits"]
    assert "pkg/renamed.py" in out["changed_without_hits"]       # the new name has no hit


def test_a_non_ascii_path_is_named_as_the_index_stores_it(branched):
    branched.retrieval.chunks = [_chunk("pkg/ünï.py")]
    out = json.loads(M.semantic_code_search("uni", format="json", ref="work"))
    assert _hits(out) == {"pkg/ünï.py": True}


def test_a_hit_that_did_not_fit_the_budget_is_marked_and_not_listed_as_a_miss(branched):
    big = _chunk("pkg/lib.py", body="x = 1\n" * 2000)           # 12 000 chars > the 4000 budget
    branched.retrieval.chunks = [big, _chunk("pkg/stay.py")]

    as_json = json.loads(M.semantic_code_search("beta", format="json", ref="work"))
    assert as_json["skipped"] == [{"file": "pkg/lib.py", "scope": "pkg/lib.py::f",
                                   "changed_on_ref": True}]
    assert "pkg/lib.py" not in as_json["changed_without_hits"]

    text = M.semantic_code_search("beta", ref="work")
    assert f"  - pkg/lib.py | pkg/lib.py::f | {MARK}\n" in text
    assert "  - pkg/lib.py\n" not in text.split("have no hit here")[-1]


def test_the_header_says_how_many_files_changed(branched):
    branched.retrieval.chunks = [_chunk("pkg/stay.py")]
    assert "Branch `work`: 6 file(s) changed since the indexed code" in \
        M.semantic_code_search("stay", ref="work")


def test_a_branch_that_changed_nothing_says_the_base_is_current(branched):
    branched.retrieval.chunks = [_chunk("pkg/lib.py")]
    out = M.semantic_code_search("beta", ref="main")            # main is the index side
    assert "no file changed since the indexed code" in out
    assert "changed on" not in out
    assert json.loads(M.semantic_code_search("beta", format="json", ref="main"))[
        "changed_files"] == 0


def test_the_no_hit_list_is_capped_and_counted():
    branch = ("work", frozenset(f"f{i:03d}.py" for i in range(60)))
    out = M._pack_json([], len, 4000, branch)
    assert out["changed_files"] == 60 and len(out["changed_without_hits"]) == 50
    text = M._pack_results("", [], len, 4000, branch)
    assert "60 file(s) changed on `work` have no hit here" in text
    assert text.count("\n  - f") == 50 and "… 10 more" in text


# ── a bad ref is an error, not unmarked results ──────────────────────────────

@pytest.mark.parametrize("ref", ["-x", "--output=x", "main --output=x", "ma\nin"])
def test_an_option_like_ref_raises_before_any_search(branched, ref):
    branched.retrieval.chunks = [_chunk("pkg/lib.py")]
    with pytest.raises(ValueError, match="is not a git ref"):
        M.semantic_code_search("beta", ref=ref)
    with pytest.raises(ValueError, match="is not a git ref"):
        M.investigate_architecture("beta", ref=ref)
    assert branched.retrieval.calls == 0
    assert not (branched.repo / "x").exists()


def test_an_unknown_ref_raises_before_any_search(branched):
    branched.retrieval.chunks = [_chunk("pkg/lib.py")]
    with pytest.raises(ValueError, match="does not name a commit"):
        M.semantic_code_search("beta", ref="no-such-branch")
    with pytest.raises(ValueError, match="does not name a commit"):
        M.investigate_architecture("beta", ref="no-such-branch", deep=False)
    with pytest.raises(ValueError, match="does not name a commit"):
        M.semantic_code_search("beta", format="json", ref="no-such-branch")
    assert branched.retrieval.calls == 0


def test_an_empty_ref_raises_rather_than_being_ignored(branched):
    with pytest.raises(ValueError, match="ref is required"):
        M.semantic_code_search("beta", ref="")


# ── without ref, nothing changes ─────────────────────────────────────────────

def test_without_ref_the_text_has_no_mark_and_is_exactly_the_old_output(branched):
    chunk = _chunk("pkg/lib.py")
    branched.retrieval.chunks = [chunk]
    out = M.semantic_code_search("beta")
    assert out == ("--- VECTOR DATABASE RESULTS FOR: 'beta' ---\n\n"
                   f"--- FILE: pkg/lib.py | SCOPE: pkg/lib.py::f ---\n{chunk.text}\n\n")


def test_without_ref_the_json_keys_are_exactly_the_old_ones(branched):
    branched.retrieval.chunks = [_chunk("pkg/lib.py"), _chunk("pkg/big.py", body="x = 1\n" * 2000)]
    out = json.loads(M.semantic_code_search("beta", format="json"))
    assert list(out) == ["query", "warning", "hits", "max_tokens", "skipped"]
    assert "changed_on_ref" not in out["hits"][0]
    assert out["skipped"] == [{"file": "pkg/big.py", "scope": "pkg/big.py::f"}]


def test_without_ref_no_git_call_is_made(branched, monkeypatch):
    branched.retrieval.chunks = [_chunk("pkg/lib.py")]
    monkeypatch.setattr(M, "_git_run", lambda *a: pytest.fail(f"git {a} ran without a ref"))
    M.semantic_code_search("beta")
    M.semantic_code_search("beta", format="json")
    M.investigate_architecture("beta")


# ── investigate_architecture ─────────────────────────────────────────────────

def test_investigate_marks_changed_evidence_and_lists_the_rest(branched):
    branched.retrieval.chunks = [_chunk("pkg/lib.py"), _chunk("pkg/stay.py")]
    out = M.investigate_architecture("beta", ref="work")

    lib = re.search(r'<evidence source="pkg/lib\.py".*?</evidence>', out, re.S).group(0)
    stay = re.search(r'<evidence source="pkg/stay\.py".*?</evidence>', out, re.S).group(0)
    assert 'changed_on="work"' in lib and MARK in lib
    assert "changed_on" not in stay and "changed on" not in stay
    assert "### Changed on `work`, no hit (5)" in out
    assert "- pkg/new.py" in out and "- pkg/gone.py" in out and "- pkg/lib.py" not in out
    assert "Branch `work`: 6 file(s) changed since the indexed code" in out


def test_investigate_without_ref_has_no_mark(branched):
    branched.retrieval.chunks = [_chunk("pkg/lib.py")]
    out = M.investigate_architecture("beta")
    assert "changed_on" not in out and "changed on" not in out and "Branch `" not in out


def test_investigate_with_no_evidence_still_lists_the_changed_files(branched):
    out = M.investigate_architecture("beta", ref="work")
    assert "No evidence found in the index" in out
    assert "  - pkg/new.py\n" in out and "Branch `work`: 6 file(s) changed" in out


# ── which commit the diff starts from ────────────────────────────────────────

@pytest.fixture
def moved_on(branched):
    """The index is built from v1 in git mode, then main moves on: its HEAD is v2, which
    changes stay.py, and `later` branches from that HEAD and changes lib.py.
    From the indexed commit `later` differs in both files; from HEAD only in lib.py."""
    repo = branched.repo
    _write(repo, "pkg/stay.py", STAY.replace("1", "2"))
    git(repo, "commit", "-q", "-am", "main moves")
    git(repo, "checkout", "-q", "-b", "later")
    _write(repo, "pkg/lib.py", LIB_V2.replace("2", "3"))
    git(repo, "commit", "-q", "-am", "later")
    git(repo, "checkout", "-q", "main")
    branched.db.meta_set("source", "git:main")
    branched.db.meta_set("last_indexed_commit", branched.v1)
    return branched


def test_git_mode_diffs_from_the_indexed_commit_not_the_folders_head(moved_on):
    moved_on.retrieval.chunks = [_chunk("pkg/stay.py"), _chunk("pkg/lib.py")]
    out = json.loads(M.semantic_code_search("stay", format="json", ref="later"))
    # stay.py changed after the indexed commit, so the index's copy is behind `later`.
    assert _hits(out) == {"pkg/stay.py": True, "pkg/lib.py": True}
    assert out["changed_files"] == 2


def test_worktree_mode_diffs_from_head(moved_on):
    moved_on.db.meta_set("source", "worktree")
    moved_on.retrieval.chunks = [_chunk("pkg/stay.py"), _chunk("pkg/lib.py")]
    out = json.loads(M.semantic_code_search("stay", format="json", ref="later"))
    assert _hits(out) == {"pkg/stay.py": False, "pkg/lib.py": True}
    assert out["changed_files"] == 1


def test_git_mode_never_asks_git_for_head_and_checks_the_ref_first(moved_on, monkeypatch):
    calls: list[tuple] = []
    real = M._git_run

    def spy(*args):
        calls.append(args)
        return real(*args)

    monkeypatch.setattr(M, "_git_run", spy)
    M.semantic_code_search("stay", ref="later")

    assert calls[0] == ("rev-parse", "--verify", "--quiet", "--end-of-options", "later^{commit}")
    assert all("HEAD" not in a for a in calls)
    assert [a[0] for a in calls[1:]] == ["merge-base", "-c"]        # merge-base, then the diff
    assert calls[1][2] == moved_on.v1                               # from the indexed commit
    assert "--no-renames" in calls[2] and "--relative" in calls[2]


def test_git_mode_with_no_recorded_commit_raises_rather_than_using_head(moved_on):
    moved_on.db.meta_set("last_indexed_commit", "")
    with pytest.raises(RuntimeError, match="records no last_indexed_commit"):
        M.semantic_code_search("stay", ref="later")
    with pytest.raises(RuntimeError, match="records no last_indexed_commit"):
        M.investigate_architecture("stay", ref="later")


def test_unrelated_histories_count_every_differing_file(branched):
    repo = branched.repo
    git(repo, "checkout", "-q", "--orphan", "island")
    git(repo, "rm", "-rf", "-q", ".")
    _write(repo, "pkg/lib.py", "def other():\n    pass\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "island")
    git(repo, "checkout", "-q", "main")

    ref, changed = M._branch_changed_files("island")
    assert ref == "island"
    assert "pkg/lib.py" in changed and "pkg/stay.py" in changed       # removed on the island


# ── the words the tools use to send a session here ───────────────────────────

_HASH = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")


@pytest.mark.parametrize("name", ["semantic_code_search", "investigate_architecture"])
def test_the_tool_listing_tells_a_branch_session_to_pass_ref(name):
    import anyio
    (tool,) = [t for t in anyio.run(M.mcp.list_tools) if t.name == name]
    assert "pass ref" in tool.description and "instead of skipping the index" in tool.description
    assert "ref" in tool.inputSchema["properties"]
    assert "ref" not in tool.inputSchema.get("required", [])
    assert not _HASH.search(tool.description)


@pytest.mark.parametrize("git_mode", [False, True])
def test_both_instruction_branches_say_to_pass_ref_and_quote_no_commit(tmp_path, monkeypatch, git_mode):
    import index_location
    monkeypatch.setattr(index_location, "git_ref", lambda path: "main" if git_mode else None)
    monkeypatch.setattr(index_location, "ref_display", lambda path, ref: ref, raising=False)
    text = M._server_instructions(str(tmp_path))
    assert "pass `ref`" in text and "instead of skipping the index" in text
    assert "`semantic_code_search`" in text and "`investigate_architecture`" in text
    assert not _HASH.search(text.replace(str(tmp_path), ""))
    assert len(text.replace(str(tmp_path), "")) < 900     # every connected session pays for this
