"""ADR-066: tools/cpu_dtype_bench.py and its --check. No model, network or GPU."""
import importlib.util
import json
import math
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import summarizer as sm   # noqa: E402

_spec = importlib.util.spec_from_file_location("cpu_dtype_bench",
                                               ROOT / "tools" / "cpu_dtype_bench.py")
bench = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench)

# Seconds per chunk each dtype takes in the made-up results: float32 is fastest.
TIMES = {"float16": 10.0, "float32": 5.0, "bfloat16": 7.0}
LENGTHS = [("short", 200), ("short", 300), ("middle", 1200), ("middle", 1500),
           ("long", 3200), ("long", 3500)]


@pytest.fixture
def ship(monkeypatch):
    """Make the class ship ``dtype`` on CPU, whatever its real default is today."""
    original = sm.IsolatedChunkSummarizer.__init__

    def _ship(dtype):
        def init(self, *args, **kwargs):
            kwargs.setdefault("dtype", dtype)
            original(self, *args, **kwargs)
        monkeypatch.setattr(sm.IsolatedChunkSummarizer, "__init__", init)
    return _ship


def _chunks():
    return [{"id": i, "sha256": f"hash{i}", "class": name, "prompt_tokens": tokens}
            for i, (name, tokens) in enumerate(LENGTHS, 1)]


def make_results():
    chunks = _chunks()
    dtypes = {}
    for name, seconds in TIMES.items():
        dtypes[name] = {
            "loaded_dtype": name, "load_s": 3.0, "peak_memory_mb": None,
            "timings": [{"chunk_id": c["id"], "sha256": c["sha256"],
                         "prompt_tokens": c["prompt_tokens"],
                         "runs": [{"seconds": seconds, "new_tokens": 160} for _ in range(2)]}
                        for c in chunks],
        }
    return {
        "schema": bench.SCHEMA, "complete": True, "device": "cpu",
        "model_id": sm.summarizer_model_id(), "batch_size": 1, "new_tokens": 160, "repeats": 2,
        "environment": {"cpu_name": "Test CPU", "torch_threads": 8, "torch": "2.0",
                        "transformers": "4.0"},
        "chunks": chunks, "dtypes": dtypes, "projection": None,
    }


def run_check(tmp_path, results, capsys):
    path = tmp_path / "results.json"
    path.write_text(json.dumps(results), encoding="utf-8")
    code = bench.main(["--check", str(path)])
    return code, capsys.readouterr().out


# ── --check ─────────────────────────────────────────────────────────────────

def test_complete_results_with_the_fastest_dtype_shipped_pass(tmp_path, capsys, ship):
    ship("float32")
    code, out = run_check(tmp_path, make_results(), capsys)
    assert code == 0, out
    assert "float32" in out


def test_verdict_flips_with_the_shipped_dtype(tmp_path, capsys, ship):
    results = make_results()
    ship("float32")
    assert run_check(tmp_path, results, capsys)[0] == 0
    ship("float16")
    code, out = run_check(tmp_path, results, capsys)
    assert code == 1
    assert "float16" in out and "not the fastest" in out and "float32" in out


def test_shipped_dtype_is_read_from_the_class(ship):
    real = sm.IsolatedChunkSummarizer(device="cpu")
    assert bench.shipped_cpu_dtype() == (real._dtype, real._model_id)
    ship("bfloat16")
    assert bench.shipped_cpu_dtype()[0] == "bfloat16"


def test_shipped_dtype_that_was_not_measured_fails(tmp_path, capsys, ship):
    ship("bfloat16")
    results = make_results()
    del results["dtypes"]["bfloat16"]
    code, out = run_check(tmp_path, results, capsys)
    assert code == 1 and "bfloat16, was not measured" in out


def test_each_chunk_counts_once_by_its_median(tmp_path, capsys, ship):
    ship("float32")
    results = make_results()
    results["repeats"] = 3
    for name, entry in results["dtypes"].items():
        for timing in entry["timings"]:
            timing["runs"].append(dict(timing["runs"][0]))
    results["dtypes"]["float32"]["timings"][0]["runs"][0]["seconds"] = 500.0   # one outlier
    assert run_check(tmp_path, results, capsys)[0] == 0


def test_missing_file(tmp_path, capsys):
    assert bench.main(["--check", str(tmp_path / "nothing.json")]) == 1
    assert "results file is missing" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["{not json", "", "[1, 2]"])
def test_unreadable_json(tmp_path, capsys, text):
    path = tmp_path / "bad.json"
    path.write_text(text, encoding="utf-8")
    assert bench.main(["--check", str(path)]) == 1
    assert "FAIL:" in capsys.readouterr().out


def _drop_chunks(results, ids):
    results["chunks"] = [c for c in results["chunks"] if c["id"] not in ids]
    for entry in results["dtypes"].values():
        entry["timings"] = [t for t in entry["timings"] if t["chunk_id"] not in ids]


def _timing(results, dtype="float32"):
    return results["dtypes"][dtype]["timings"][0]


def _set_time(value):
    return lambda r: _timing(r)["runs"][0].update(seconds=value)


BROKEN = {
    "no float16": (lambda r: r["dtypes"].pop("float16"), "float16 was not measured"),
    "no float32": (lambda r: r["dtypes"].pop("float32"), "float32 was not measured"),
    "no short": (lambda r: _drop_chunks(r, {1, 2}), "0 short chunk(s)"),
    "no middle": (lambda r: _drop_chunks(r, {3, 4}), "0 middle chunk(s)"),
    "no long": (lambda r: _drop_chunks(r, {5, 6}), "0 long chunk(s)"),
    "one long": (lambda r: _drop_chunks(r, {6}), "1 long chunk(s)"),
    "mislabelled": (lambda r: r["chunks"][5].update(prompt_tokens=800), "length class"),
    "chunk not timed": (lambda r: r["dtypes"]["float32"]["timings"].pop(), "same chunks"),
    "another chunk": (lambda r: _timing(r).update(chunk_id=99), "same chunks"),
    "another text": (lambda r: _timing(r).update(sha256="other"), "same text"),
    "another length": (lambda r: _timing(r).update(prompt_tokens=201), "same text"),
    "new tokens differ": (lambda r: _timing(r)["runs"][1].update(new_tokens=80),
                          "new-token count differs"),
    "batch of 4": (lambda r: r.update(batch_size=4), "batch size"),
    "no batch size": (lambda r: r.pop("batch_size"), "batch size"),
    "no load time": (lambda r: r["dtypes"]["float16"].pop("load_s"), "no load time"),
    "zero load time": (lambda r: r["dtypes"]["float16"].update(load_s=0), "no load time"),
    "no times": (lambda r: _timing(r).pop("runs"), "0 of 2 timings"),
    "a repeat short": (lambda r: _timing(r)["runs"].pop(), "1 of 2 timings"),
    "null time": (_set_time(None), "not a positive number"),
    "zero time": (_set_time(0), "not a positive number"),
    "negative time": (_set_time(-1.0), "not a positive number"),
    "nan time": (_set_time(math.nan), "not a positive number"),
    "infinite time": (_set_time(math.inf), "not a positive number"),
    "no cpu name": (lambda r: r["environment"].pop("cpu_name"), "CPU name"),
    "no thread count": (lambda r: r["environment"].pop("torch_threads"), "thread count"),
    "no torch": (lambda r: r["environment"].pop("torch"), "torch version"),
    "no transformers": (lambda r: r["environment"].pop("transformers"), "transformers version"),
    "wrong loaded dtype": (lambda r: r["dtypes"]["float16"].update(loaded_dtype="float32"),
                           "loaded as 'float32'"),
    "another model": (lambda r: r.update(model_id="someone/else"), "the code ships"),
    "measured on a GPU": (lambda r: r.update(device="cuda"), "not measured on the CPU"),
    "unfinished run": (lambda r: r.update(complete=False), "did not finish"),
    "wrong shape": (lambda r: r.update(dtypes=["float16", "float32"]), "malformed"),
}


@pytest.mark.parametrize("case", BROKEN)
def test_incomplete_results_fail_with_a_reason(case, tmp_path, capsys, ship):
    ship("float32")
    mutate, reason = BROKEN[case]
    results = make_results()
    mutate(results)
    code, out = run_check(tmp_path, results, capsys)
    assert code == 1
    assert reason in out


def test_check_exit_status_on_the_command_line(tmp_path):
    done = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "cpu_dtype_bench.py"),
         "--check", str(tmp_path / "nothing.json")],
        capture_output=True, text=True, timeout=120, creationflags=bench._no_window())
    assert done.returncode == 1
    assert "results file is missing" in done.stdout


def test_help_describes_run_projection_and_check(capsys):
    with pytest.raises(SystemExit) as stop:
        bench.main(["--help"])
    assert stop.value.code == 0
    out = capsys.readouterr().out
    for option in ("--out", "--dtypes", "--repeats", "--new-tokens", "--project", "--check"):
        assert option in out
    assert "--child" not in out


# ── the loaded dtype ────────────────────────────────────────────────────────

class _Param:
    def __init__(self, dtype):
        self.dtype = dtype

    def is_floating_point(self):
        return True


class _Model:
    def __init__(self, *dtypes):
        self._dtypes = dtypes

    def parameters(self):
        return [_Param(d) for d in self._dtypes]


def test_a_matching_dtype_is_accepted():
    assert bench.check_loaded_dtype(_Model("torch.bfloat16"), "bfloat16") == "bfloat16"


@pytest.mark.parametrize("loaded", [("torch.float32",), ("torch.float16", "torch.float32"), ()])
def test_a_dtype_that_does_not_match_its_label_is_rejected(loaded):
    with pytest.raises(bench.BenchError, match="not float16"):
        bench.check_loaded_dtype(_Model(*loaded), "float16")


def test_load_rejects_what_the_worker_loaded_as_something_else(monkeypatch):
    calls = []
    monkeypatch.setattr(sm, "_w_model", None)

    def fake_init(model_id, device, dtype):
        calls.append((model_id, device, dtype))
        sm._w_model = _Model("torch.float32")
    monkeypatch.setattr(sm, "_worker_init", fake_init)
    with pytest.raises(bench.BenchError, match="float32, not float16"):
        bench.load_model("m", "float16")
    assert calls == [("m", "cpu", "float16")]


def test_bfloat16_does_not_go_through_the_worker_loader(monkeypatch):
    monkeypatch.setattr(sm, "_w_model", None)
    monkeypatch.setattr(sm, "_worker_init", lambda *a: pytest.fail("would load float32"))
    monkeypatch.setattr(bench, "_load_bfloat16",
                        lambda s, _id: setattr(s, "_w_model", _Model("torch.bfloat16")))
    assert bench.load_model("m", "bfloat16") == "bfloat16"


# ── the run ─────────────────────────────────────────────────────────────────

class _Tok:
    """A tokenizer whose prompt length is what the chunk's text says it is."""

    def apply_chat_template(self, messages, **_kw):
        return messages[-1]["content"]

    def __call__(self, prompts):
        return {"input_ids": [[0] * int(p.rsplit("=", 1)[1]) for p in prompts]}


def _plan(model_id, _project):
    chunks = [dict(c, text=f"code tokens={c['prompt_tokens']}", file="f.py", tier="t",
                   scope=f"s{c['id']}") for c in _chunks()]
    return {"chunks": chunks, "projection": {
        "project": "p", "project_git_sha": "abc", "texts_total": 200,
        "prompt_tokens": [2000] * 96}}


@pytest.fixture
def fake_models(monkeypatch):
    """The whole run with no model: children run in-process against a fake clock."""
    state = {"now": 0.0, "dtype": None}

    def load(_model_id, dtype):
        state["dtype"] = dtype
        state["now"] += 3.0
        return dtype

    def generate(_prompt, new_tokens):
        state["now"] += TIMES[state["dtype"]]
        return new_tokens

    def child(dtype, plan_path, out_path):
        return bench.main(["--child", dtype, "--plan", str(plan_path),
                           "--child-out", str(out_path)])

    monkeypatch.setattr(sm, "_w_tok", _Tok())
    monkeypatch.setattr(bench, "build_plan", _plan)
    monkeypatch.setattr(bench, "load_model", load)
    monkeypatch.setattr(bench, "generate", generate)
    monkeypatch.setattr(bench, "spawn_child", child)
    monkeypatch.setattr(bench, "_clock", lambda: state["now"])
    monkeypatch.setattr(bench, "runtime_info", lambda: {
        "python": "3", "torch": "2.0", "transformers": "4.0", "torch_threads": 8})


def test_a_finished_run_passes_its_own_check(tmp_path, capsys, ship, fake_models):
    ship("float32")
    out = tmp_path / "results" / "run.json"
    assert bench.main(["--out", str(out), "--project", str(tmp_path)]) == 0
    assert bench.main(["--check", str(out)]) == 0, capsys.readouterr().out

    data = json.loads(out.read_text(encoding="utf-8"))
    assert list(data["dtypes"]) == list(bench.DTYPES)
    assert [c["id"] for c in data["chunks"]] == [1, 2, 3, 4, 5, 6]
    assert all("text" not in c for c in data["chunks"])           # no source in the results
    assert data["environment"]["torch_threads"] == 8
    assert {"omp_num_threads", "mkl_num_threads", "os"} <= set(data["environment"])
    assert data["dtypes"]["float16"]["load_s"] == 3.0
    runs = data["dtypes"]["float16"]["timings"][0]["runs"]
    assert runs == [{"seconds": 10.0, "new_tokens": 160}] * 2

    projection = data["projection"]
    assert projection["label"].startswith("PROJECTION")
    assert projection["group_texts"] == 96
    assert projection["group_timeout_s"] == sm._group_timeout_s(96)
    assert projection["dtypes"]["float32"]["projected_generate_s"] == pytest.approx(96 * 5.0)
    assert projection["dtypes"]["float32"]["projected_with_load_s"] == pytest.approx(96 * 5.0 + 3)


@pytest.mark.parametrize("stopped_by", [KeyboardInterrupt, "child failure"])
def test_an_unfinished_run_leaves_a_file_check_refuses(
        stopped_by, tmp_path, capsys, ship, fake_models, monkeypatch):
    ship("float32")
    out = tmp_path / "run.json"
    out.write_text(json.dumps(make_results()), encoding="utf-8")     # an older, passing file
    assert bench.main(["--check", str(out)]) == 0
    finish = bench.spawn_child

    def stop_after_two(dtype, plan_path, out_path):
        if dtype != "bfloat16":
            return finish(dtype, plan_path, out_path)
        if stopped_by is KeyboardInterrupt:
            raise KeyboardInterrupt
        return 1
    monkeypatch.setattr(bench, "spawn_child", stop_after_two)
    if stopped_by is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            bench.main(["--out", str(out)])
    else:
        assert bench.main(["--out", str(out)]) == 1
    capsys.readouterr()

    assert bench.main(["--check", str(out)]) == 1
    assert "did not finish" in capsys.readouterr().out


def test_a_generation_that_stops_early_fails_the_child(monkeypatch):
    monkeypatch.setattr(bench, "generate", lambda _p, n: n - 1)
    with pytest.raises(bench.BenchError, match="not the forced 160"):
        bench._timed("prompt", 160)


@pytest.mark.parametrize("platform,flags", [("win32", 0x08000000), ("linux", 0)])
def test_child_processes_open_no_window_and_see_no_gpu(platform, flags, monkeypatch, tmp_path):
    seen = {}

    class FakeProc:
        stdout = ["a line\n"]

        def __init__(self, cmd, **kwargs):
            seen.update(kwargs, cmd=cmd)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def wait(self):
            return 0

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "Popen", FakeProc)
    assert bench.spawn_child("float32", tmp_path / "plan.json", tmp_path / "out.json") == 0
    assert seen["creationflags"] == flags
    assert seen["env"]["CUDA_VISIBLE_DEVICES"] == "-1"
    assert seen["stdout"] == subprocess.PIPE
    assert seen["cmd"][0] == sys.executable
    assert seen["cmd"][2:4] == ["--child", "float32"]
    assert os.path.samefile(seen["cmd"][1], ROOT / "tools" / "cpu_dtype_bench.py")


# ── choosing chunks ─────────────────────────────────────────────────────────

def _candidates():
    return [{"id": i, "sha256": str(i), "prompt_tokens": tokens} for i, tokens in
            enumerate([120, 240, 260, 390, 700, 950, 1350, 1450, 2500, 3100, 3450, 3600], 1)]


def test_chunk_choice_is_the_same_in_any_order():
    picked = bench.pick_chunks(_candidates())
    assert picked == bench.pick_chunks(list(reversed(_candidates())))
    assert [(c["class"], c["prompt_tokens"]) for c in picked] == [
        ("short", 240), ("short", 260), ("middle", 1350), ("middle", 1450),
        ("long", 3450), ("long", 3600)]


def test_too_few_long_chunks_stops_the_run():
    with pytest.raises(bench.BenchError, match="long"):
        bench.pick_chunks([c for c in _candidates() if c["prompt_tokens"] < 3200])


def test_projection_reads_the_longest_texts_of_the_project(monkeypatch, tmp_path):
    import incremental_indexer as ii
    (tmp_path / ".git").mkdir()                  # its own repo: no config from above
    for i in range(sm._GROUP_SIZE + 4):
        (tmp_path / f"f{i:03}.py").write_text("§" * (i + 1), encoding="utf-8")
    monkeypatch.setattr(ii, "chunk_all_tiers", lambda rel, content: {
        "tier1_surgical": [types.SimpleNamespace(text=content, scope=rel)]})

    class Tok(_Tok):
        def apply_chat_template(self, messages, **_kw):
            # "§" is in no part of the production prompt, so this counts the file's text.
            return "tokens=" + str(messages[-1]["content"].count("§"))

    got = bench.projection_inputs(Tok(), tmp_path)
    assert got["texts_total"] == sm._GROUP_SIZE + 4
    assert got["prompt_tokens"] == list(range(sm._GROUP_SIZE + 4, 4, -1))
