"""ADR-066: the summarizer's dtype, group size and timeout follow the device. No model or GPU."""
import concurrent.futures
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import incremental_indexer as ii  # noqa: E402
import model_host               # noqa: E402
import summarizer as sm         # noqa: E402
from db import CodeDB           # noqa: E402

# device -> the dtype it loads in when none is named
DEFAULTS = [("cpu", "float32"), ("cuda", "float16"), ("cuda:0", "float16"), ("mps", "float16")]


def _spawned_initargs(monkeypatch, **kwargs):
    """The initargs a real worker pool would get, and the summarizer that asked for it."""
    seen = {}

    class FakePool:
        def __init__(self, **kw):
            seen.update(kw)

        def shutdown(self, **_kw):
            pass

    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", FakePool)
    summ = sm.IsolatedChunkSummarizer(model_id="m", **kwargs)
    summ._ensure_executor()
    summ._shutdown()
    return seen["initargs"], summ


@pytest.mark.parametrize("device, dtype", DEFAULTS)
def test_default_dtype_reaches_the_worker(device, dtype, monkeypatch):
    initargs, summ = _spawned_initargs(monkeypatch, device=device)
    assert initargs == ("m", device, dtype)
    assert summ._dtype == dtype


@pytest.mark.parametrize("device, dtype", DEFAULTS)
def test_default_dtype_follows_the_resolved_device(device, dtype, monkeypatch):
    monkeypatch.setenv("CODE_INDEXER_DEVICE", device)
    initargs, _summ = _spawned_initargs(monkeypatch)
    assert initargs == ("m", device, dtype)


@pytest.mark.parametrize("device", ["cpu", "cuda"])
@pytest.mark.parametrize("named", ["float16", "float32"])
def test_an_explicit_dtype_wins_on_either_device(device, named, monkeypatch):
    initargs, summ = _spawned_initargs(monkeypatch, device=device, dtype=named)
    assert initargs == ("m", device, named)
    assert summ._dtype == named


@pytest.mark.parametrize("device, dtype", DEFAULTS)
def test_the_model_host_loads_the_devices_dtype(device, dtype, monkeypatch):
    monkeypatch.setenv("CODE_INDEXER_DEVICE", device)
    loaded = []
    monkeypatch.setattr(sm, "_worker_init", lambda *a: loaded.append(a))
    host = model_host.TorchBackend()
    host.load(model_host.SUMMARIZER)
    assert loaded == [(host.summarizer_model_id, device, dtype)]


class _Recorder:
    """An executor that answers every job and notes its size and the timeout waited."""

    def __init__(self):
        self.sizes = []
        self.timeouts = []

    def submit(self, _fn, codes, *_args):
        self.sizes.append(len(codes))
        recorder = self

        class Future:
            def result(self, timeout=None):
                recorder.timeouts.append(timeout)
                return [f"sum:{c}" for c in codes], {"summarized": len(codes)}

        return Future()

    def shutdown(self, wait=True, cancel_futures=False):
        pass


def _run_groups(device, n):
    recorder = _Recorder()
    summ = sm.IsolatedChunkSummarizer(device=device, executor_factory=lambda: recorder)
    codes = [f"c{i}" for i in range(n)]
    assert summ.summarize_batch(codes) == [f"sum:{c}" for c in codes]
    return recorder


def test_cpu_groups_are_small_and_get_longer_per_chunk():
    recorder = _run_groups("cpu", 20)
    assert recorder.sizes == [8, 8, 4]
    # 120 s pause allowance + 60 s + 180 s a chunk
    assert recorder.timeouts == [1620.0, 1620.0, 900.0]


@pytest.mark.parametrize("device", ["cuda", "cuda:0"])
def test_cuda_groups_and_timeouts_are_unchanged(device):
    recorder = _run_groups(device, 200)
    assert recorder.sizes == [96, 96, 8]
    assert recorder.timeouts == [1620.0, 1620.0, 300.0]


def test_group_timeout_without_a_device_keeps_the_cuda_values():
    """tools/cpu_dtype_bench.py calls it this way."""
    assert sm._GROUP_SIZE == 96
    assert sm._group_timeout_s(96) == 1620.0
    assert sm._group_timeout_s(1) == 195.0


# Pass 1 writes the cache and reports only when a summarize_batch call returns.

def _write_many_chunks(tmp_path):
    """A file with more distinct chunk texts than one 192-text slice holds."""
    body = "\n\n".join(f"def f{i}(x):\n    return x + {i}\n" for i in range(250))
    (tmp_path / "mod.py").write_text(body, encoding="utf-8")


class _StopsOnTheSecondJob(_Recorder):
    def submit(self, fn, codes, *args):
        if self.sizes:
            raise KeyboardInterrupt
        self.first = list(codes)
        return super().submit(fn, codes, *args)


def test_a_stopped_cpu_run_keeps_the_finished_group(tmp_path):
    _write_many_chunks(tmp_path)
    executor = _StopsOnTheSecondJob()
    summ = sm.IsolatedChunkSummarizer(device="cpu", executor_factory=lambda: executor)
    with CodeDB(str(tmp_path / "graph.db")) as db:
        with pytest.raises(KeyboardInterrupt):
            ii.run_summarization_pass(["mod.py"], str(tmp_path), db, summ)
        cached = [r[0] for r in db._conn.execute("SELECT summary FROM chunk_summaries")]
    assert len(cached) == 8
    assert sorted(cached) == sorted(f"sum:{c}" for c in executor.first)


@pytest.mark.parametrize("device, step", [("cpu", 8), ("cuda", 192)])
def test_pass_one_caches_each_cpu_group_and_each_192_on_cuda(device, step, tmp_path, monkeypatch):
    _write_many_chunks(tmp_path)
    summ = sm.IsolatedChunkSummarizer(device=device, executor_factory=_Recorder)
    writes = []
    with CodeDB(str(tmp_path / "graph.db")) as db:
        real = db.cache_summaries
        monkeypatch.setattr(db, "cache_summaries",
                            lambda pairs: (writes.append(len(pairs)), real(pairs)))
        assert ii.run_summarization_pass(["mod.py"], str(tmp_path), db, summ) == 0
    total = sum(writes)
    assert total > 192
    assert writes[:-1] == [step] * (len(writes) - 1)
    assert 0 < writes[-1] <= step


class _Dead(_Recorder):
    def submit(self, *_args):
        raise RuntimeError("worker died")


def test_a_dead_worker_is_counted_for_every_text_pass_one_asked_for(tmp_path):
    """The `Pass 1 summarizer:` line counts the slices sent after the worker was given up on."""
    _write_many_chunks(tmp_path)
    summ = sm.IsolatedChunkSummarizer(device="cpu", executor_factory=_Dead)
    with CodeDB(str(tmp_path / "graph.db")) as db:
        missing = ii.run_summarization_pass(["mod.py"], str(tmp_path), db, summ)
    assert missing > 192
    assert summ.stats.empty_error == missing
