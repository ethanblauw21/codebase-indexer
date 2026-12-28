"""ADR-066: the summarizer's dtype, group size and timeout follow the device. No model or GPU."""
import concurrent.futures
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import model_host               # noqa: E402
import summarizer as sm         # noqa: E402

# device -> the dtype it loads in when none is named
DEFAULTS = [("cpu", "float32"), ("cuda", "float16"), ("cuda:0", "float16")]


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
