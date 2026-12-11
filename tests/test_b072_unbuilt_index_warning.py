"""B-072 (ADR-062): no chunker warning on an index where no build has finished.

An absent `chunker_version` key meant "built before B-029" and also "nothing built
yet", and the second got "older than v2 … Run a full re-index". A build has finished
once `index_meta` has `last_verified_at` (ADR-025 §4); before that there is no
warning, and `index_status` says to run `reindex`. A built index without the key
still warns.
"""
import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import incremental_indexer  # noqa: E402
import MCPServer as M  # noqa: E402
from db import CodeDB  # noqa: E402

WARNING_TEXT = ("older than v2", "chunker v", "full re-index")


@pytest.fixture
def empty_index(tmp_path, monkeypatch):
    """An empty graph.db in INDEX_DIR, with the FAISS tiers, retrieval and tokenizer stubbed."""
    monkeypatch.setattr(incremental_indexer, "INDEX_DIR", str(tmp_path))
    db = CodeDB(str(tmp_path / "graph.db"))
    empty = SimpleNamespace(ntotal=0)
    monkeypatch.setattr(M, "_ensure_indexes",
                        lambda: SimpleNamespace(tiers=(empty,) * 3, db=db))
    monkeypatch.setattr(M, "_search", lambda query, top_n=10: [])
    monkeypatch.setattr(M, "embed_tokenizer", SimpleNamespace(count_tokens=len))
    yield db
    db.close()


def _no_warning(text: str) -> None:
    for s in WARNING_TEXT:
        assert s not in text, s


def test_index_status_on_an_unbuilt_index_says_to_reindex(empty_index):
    out = M.index_status()
    _no_warning(out)
    assert "no index built yet" in out
    assert "files_total:         0\n" in out


def test_search_on_an_unbuilt_index_carries_no_warning(empty_index):
    _no_warning(M.semantic_code_search("hello"))
    result = json.loads(M.semantic_code_search("hello", format="json"))
    assert "warning" in result and result["warning"] is None


def test_a_built_index_without_a_version_still_warns(empty_index):
    empty_index.meta_set("last_verified_at", "2026-12-11T00:00:00Z")
    warning = incremental_indexer.chunker_version_warning(empty_index)
    assert warning is not None and "older than v2" in warning
    out = M.index_status()
    assert warning in out
    assert "no index built yet" not in out


def test_a_built_index_at_the_current_version_does_not_warn(empty_index):
    empty_index.meta_set("last_verified_at", "2026-12-11T00:00:00Z")
    empty_index.meta_set(incremental_indexer.CHUNKER_VERSION_KEY,
                         str(incremental_indexer.CHUNKER_VERSION))
    assert incremental_indexer.chunker_version_warning(empty_index) is None
