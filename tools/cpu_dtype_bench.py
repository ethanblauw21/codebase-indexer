"""cpu_dtype_bench.py — time the summarizer on the CPU in float16, float32 and bfloat16 (ADR-066).

A run loads the shipped summarizer model once per dtype, each in its own child process, and times
the same chunks of this checkout's own src/ with the production prompt, batch size 1, greedy
decoding and a forced number of new tokens. ``--check`` reads a results file back, loads no model,
and fails unless the CPU dtype the code ships is the fastest one measured.

    python tools/cpu_dtype_bench.py [--out FILE] [--project DIR] [--dtypes ...]
    python tools/cpu_dtype_bench.py --check FILE
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
# This checkout's src/, ahead of any installed code-indexer package.
sys.path.insert(0, str(SRC_DIR))

SCHEMA = 1
DEFAULT_OUT = REPO_ROOT / "tools" / "results" / "cpu_dtype_bench.json"
DTYPES = ("float16", "float32", "bfloat16")
REQUIRED_DTYPES = ("float16", "float32")
DEFAULT_REPEATS = 2
DEFAULT_NEW_TOKENS = 160
PER_CLASS = 2
# length class -> (fewest prompt tokens, most, the length picked toward)
CLASSES = {
    "short":  (1,    400,  250),
    "middle": (900,  2000, 1400),
    "long":   (3000, None, 3500),
}

_clock = time.perf_counter


class BenchError(RuntimeError):
    """A run or a check that cannot pass; the message is the reason."""


def _no_window() -> int:
    """creationflags that keep a child process from opening a console window."""
    if sys.platform != "win32":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ─────────────────────────────────────────────────────────────────────────────
# The machine
# ─────────────────────────────────────────────────────────────────────────────

def cpu_name() -> str | None:
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except Exception:  # noqa: BLE001 — fall through to what platform knows
        pass
    return platform.processor() or platform.machine() or None


def peak_memory_mb() -> int | None:
    """This process's peak resident memory in MiB, or None if it can't be read."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                    (name, ctypes.c_size_t) for name in (
                        "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                        "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                        "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]

            # Own handles with declared types: an undeclared 64-bit handle is truncated.
            kernel32 = ctypes.WinDLL("kernel32")
            psapi = ctypes.WinDLL("psapi")
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            counters = Counters()
            counters.cb = ctypes.sizeof(counters)
            if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(),
                                              ctypes.byref(counters), counters.cb):
                return None
            return int(counters.PeakWorkingSetSize // 2**20)
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(peak // (2**20 if sys.platform == "darwin" else 2**10))
    except Exception:  # noqa: BLE001 — reported as null
        return None


def git_sha(path: Path) -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True,
                             text=True, timeout=30, creationflags=_no_window())
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


# ─────────────────────────────────────────────────────────────────────────────
# Chunks and prompts
# ─────────────────────────────────────────────────────────────────────────────

def prompt_for(tok, code: str) -> str:
    """The production prompt for one chunk."""
    import summarizer as sm
    return tok.apply_chat_template(sm._messages(code), tokenize=False, add_generation_prompt=True)


def count_tokens(tok, prompt: str) -> int:
    return len(tok([prompt])["input_ids"][0])


def collect_chunks(files) -> list[dict]:
    """The distinct texts pass 1 would summarize from ``files``: (rel_path, content) pairs."""
    import incremental_indexer as ii
    from config import summarizer_tiers
    from stable_id import TIER_NUM, stable_id

    tiers = summarizer_tiers()
    seen: dict[str, dict] = {}
    for rel, content in files:
        for tier, chunks in ii.chunk_all_tiers(rel, content).items():
            if TIER_NUM[tier] not in tiers:
                continue
            for chunk in chunks:
                text = ii.summary_text(chunk.text)
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                seen.setdefault(sha, {
                    "id": stable_id(tier, rel, chunk.scope), "sha256": sha, "file": rel,
                    "tier": tier, "scope": chunk.scope, "text": text,
                })
    return list(seen.values())


def pick_chunks(candidates: list[dict]) -> list[dict]:
    """PER_CLASS chunks of each length class, the ones nearest its target length."""
    picked = []
    for name, (low, high, target) in CLASSES.items():
        fits = [c for c in candidates
                if c["prompt_tokens"] >= low and (high is None or c["prompt_tokens"] <= high)]
        if len(fits) < PER_CLASS:
            raise BenchError(f"only {len(fits)} {name} chunk(s) found, need {PER_CLASS}")
        fits.sort(key=lambda c: (abs(c["prompt_tokens"] - target), c["id"]))
        picked.extend(dict(c, **{"class": name}) for c in fits[:PER_CLASS])
    return picked


def projection_inputs(tok, project: Path) -> dict:
    """The prompt lengths of ``project``'s first worker group: its longest texts.

    The project's files are only read as text; nothing in it is run.
    """
    import summarizer as sm
    from scan_policy import PROJECT_EXTS, PROJECT_FILES
    from source import WorkingTreeSource

    source = WorkingTreeSource(str(project))
    files = [rel for rel in sorted(source.list(quiet=True))
             if Path(rel).suffix.lower() not in PROJECT_EXTS
             and Path(rel).name not in PROJECT_FILES]
    texts = collect_chunks((rel, source.read(rel)) for rel in files)
    if not texts:
        raise BenchError(f"no chunks to project onto in {project}")
    # Pass 1 sends the longest texts first, measured in characters.
    longest = sorted(texts, key=lambda c: (-len(c["text"]), c["sha256"]))[:sm._GROUP_SIZE]
    return {
        "project": str(project),
        "project_git_sha": git_sha(project),
        "texts_total": len(texts),
        "prompt_tokens": [count_tokens(tok, prompt_for(tok, c["text"])) for c in longest],
    }


def build_plan(model_id: str, project: Path | None) -> dict:
    """The chunks every dtype is timed on, and what to project onto. Loads no model."""
    from transformers import AutoTokenizer
    tok = AutoTokenizer.from_pretrained(model_id, trust_remote_code=True)
    own = collect_chunks(
        (path.relative_to(REPO_ROOT).as_posix(), path.read_text(encoding="utf-8", errors="ignore"))
        for path in sorted(SRC_DIR.rglob("*.py")))
    for chunk in own:
        chunk["prompt_tokens"] = count_tokens(tok, prompt_for(tok, chunk["text"]))
    return {
        "chunks": pick_chunks(own),
        "projection": projection_inputs(tok, project) if project else None,
    }


# ─────────────────────────────────────────────────────────────────────────────
# The child: one dtype
# ─────────────────────────────────────────────────────────────────────────────

def check_loaded_dtype(model, label: str) -> str:
    """Refuse a model whose parameters are not the dtype its timings will be filed under."""
    found = sorted({str(p.dtype).removeprefix("torch.")
                    for p in model.parameters() if p.is_floating_point()})
    if found != [label]:
        raise BenchError(f"loaded parameters are {', '.join(found) or 'none'}, not {label}")
    return found[0]


def _load_bfloat16(sm, model_id: str) -> None:
    """``_worker_init``'s load in bfloat16, which it would silently load as float32."""
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer
    tok = AutoTokenizer.from_pretrained(model_id, trust_remote_code=True)
    tok.padding_side = "left"
    if tok.pad_token_id is None:
        tok.pad_token = tok.eos_token
    model = AutoModelForCausalLM.from_pretrained(
        model_id, device_map="cpu", torch_dtype=torch.bfloat16, trust_remote_code=True)
    model.eval()
    sm._w_tok, sm._w_model, sm._w_device = tok, model, "cpu"


def load_model(model_id: str, dtype: str) -> str:
    """Load the summarizer on the CPU in ``dtype``; returns the dtype found in the model."""
    import summarizer as sm
    if dtype == "bfloat16":
        _load_bfloat16(sm, model_id)
    else:
        sm._worker_init(model_id, "cpu", dtype)
    return check_loaded_dtype(sm._w_model, dtype)


def generate(prompt: str, new_tokens: int) -> int:
    """One greedy generation of exactly ``new_tokens``; returns how many came out."""
    import torch
    import summarizer as sm
    enc = sm._w_tok([prompt], return_tensors="pt", padding=True).to(sm._w_model.device)
    with torch.inference_mode():
        out = sm._w_model.generate(
            **enc,
            min_new_tokens=new_tokens,
            max_new_tokens=new_tokens,
            do_sample=False,
            temperature=None,
            top_p=None,
            top_k=None,
            pad_token_id=sm._w_tok.pad_token_id,
        )
    return int(out.shape[1] - enc["input_ids"].shape[1])


def runtime_info() -> dict:
    import torch
    import transformers
    return {"python": platform.python_version(), "torch": torch.__version__,
            "transformers": transformers.__version__, "torch_threads": torch.get_num_threads()}


def _timed(prompt: str, new_tokens: int) -> float:
    started = _clock()
    produced = generate(prompt, new_tokens)
    seconds = _clock() - started
    if produced != new_tokens:
        raise BenchError(f"generated {produced} tokens, not the forced {new_tokens}")
    return seconds


def run_child(dtype: str, plan_path: Path, out_path: Path) -> None:
    import summarizer as sm
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    chunks, new_tokens, repeats = plan["chunks"], plan["new_tokens"], plan["repeats"]

    started = _clock()
    loaded = load_model(plan["model_id"], dtype)
    load_s = _clock() - started
    print(f"  [{dtype}] loaded in {load_s:.1f} s", flush=True)

    prompts = [prompt_for(sm._w_tok, c["text"]) for c in chunks]
    for chunk, prompt in zip(chunks, prompts):
        if count_tokens(sm._w_tok, prompt) != chunk["prompt_tokens"]:
            raise BenchError(f"prompt length of chunk {chunk['id']} changed between processes")

    # One untimed warm-up, on the shortest prompt.
    generate(min(zip(chunks, prompts), key=lambda cp: cp[0]["prompt_tokens"])[1], new_tokens)
    print(f"  [{dtype}] warm-up done", flush=True)

    timings = []
    for n, (chunk, prompt) in enumerate(zip(chunks, prompts), 1):
        runs = []
        for r in range(1, repeats + 1):
            seconds = _timed(prompt, new_tokens)
            runs.append({"seconds": seconds, "new_tokens": new_tokens})
            print(f"  [{dtype}] chunk {n}/{len(chunks)} ({chunk['class']}, "
                  f"{chunk['prompt_tokens']} tokens) run {r}/{repeats}: {seconds:.1f} s",
                  flush=True)
        timings.append({"chunk_id": chunk["id"], "sha256": chunk["sha256"],
                        "prompt_tokens": chunk["prompt_tokens"], "runs": runs})

    _write_json(out_path, {
        "runtime": runtime_info(),
        "result": {"loaded_dtype": loaded, "load_s": load_s,
                   "peak_memory_mb": peak_memory_mb(), "timings": timings},
    })


# ─────────────────────────────────────────────────────────────────────────────
# The parent
# ─────────────────────────────────────────────────────────────────────────────

def spawn_child(dtype: str, plan_path: Path, out_path: Path) -> int:
    """Time one dtype in its own process, relaying its output. Returns its exit code."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "--child", dtype,
           "--plan", str(plan_path), "--child-out", str(out_path)]
    env = dict(os.environ, CUDA_VISIBLE_DEVICES="-1", CODE_INDEXER_DEVICE="cpu",
               PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    # Piped, not inherited: a child with no console window has nowhere else to print.
    with subprocess.Popen(cmd, cwd=str(REPO_ROOT), env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          encoding="utf-8", errors="replace",
                          creationflags=_no_window()) as proc:
        try:
            for line in proc.stdout:
                print(line, end="", flush=True)
            return proc.wait()
        except BaseException:
            proc.kill()
            raise


def fit_line(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Least-squares (intercept, slope) of y against x."""
    mean_x = statistics.fmean(x for x, _ in points)
    mean_y = statistics.fmean(y for _, y in points)
    spread = sum((x - mean_x) ** 2 for x, _ in points)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in points) / spread if spread else 0.0
    return mean_y - slope * mean_x, slope


def project_group(dtypes: dict, inputs: dict, new_tokens: int) -> dict:
    """What the timings predict for one worker group of the project's longest texts."""
    import summarizer as sm
    lengths = inputs["prompt_tokens"]
    out = {
        "label": "PROJECTION, not a measurement: a straight-line fit of seconds against prompt "
                 f"tokens, with every text generating all {new_tokens} new tokens",
        "project": inputs["project"],
        "project_git_sha": inputs["project_git_sha"],
        "texts_total": inputs["texts_total"],
        "group_texts": len(lengths),
        "group_timeout_s": sm._group_timeout_s(len(lengths)),
        "dtypes": {},
    }
    for name, entry in dtypes.items():
        points = [(t["prompt_tokens"], run["seconds"])
                  for t in entry["timings"] for run in t["runs"]]
        intercept, slope = fit_line(points)
        floor = min(seconds for _, seconds in points)    # the line may dip below zero
        total = sum(max(floor, intercept + slope * n) for n in lengths)
        out["dtypes"][name] = {
            "intercept_s": intercept, "seconds_per_prompt_token": slope,
            "projected_generate_s": total, "projected_with_load_s": total + entry["load_s"],
        }
    return out


def _totals(dtypes: dict) -> dict[str, float]:
    """Seconds to do every chunk once, per dtype: the sum of each chunk's median run."""
    return {name: sum(statistics.median(r["seconds"] for r in t["runs"])
                      for t in entry["timings"])
            for name, entry in dtypes.items()}


def run_bench(out: Path, dtypes: list[str], repeats: int, new_tokens: int,
              project: Path | None) -> None:
    import config

    results = {
        "schema": SCHEMA,
        "complete": False,
        "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_sha": git_sha(REPO_ROOT),
        "model_id": None,
        "device": "cpu",
        "batch_size": 1,
        "new_tokens": new_tokens,
        "repeats": repeats,
        "environment": {
            "cpu_name": cpu_name(),
            "cpu_count": os.cpu_count(),
            "os": platform.platform(),
            "omp_num_threads": os.environ.get("OMP_NUM_THREADS"),
            "mkl_num_threads": os.environ.get("MKL_NUM_THREADS"),
        },
        "chunks": [],
        "dtypes": {},
        "projection": None,
    }
    # From here until the last write, --check refuses the file.
    _write_json(out, results)

    model_id = results["model_id"] = config.summarizer_model_id()
    print(f"Choosing chunks for {model_id} ...", flush=True)
    plan = dict(build_plan(model_id, project), model_id=model_id,
                new_tokens=new_tokens, repeats=repeats)
    results["chunks"] = [{k: v for k, v in c.items() if k != "text"} for c in plan["chunks"]]
    for c in plan["chunks"]:
        print(f"  {c['class']:<6} {c['prompt_tokens']:>5} tokens  {c['file']}  {c['scope']}")

    with tempfile.TemporaryDirectory() as scratch:
        plan_path = Path(scratch) / "plan.json"
        _write_json(plan_path, plan)
        for dtype in dtypes:
            print(f"Timing {dtype} ...", flush=True)
            child_out = Path(scratch) / f"{dtype}.json"
            code = spawn_child(dtype, plan_path, child_out)
            if code != 0:
                raise BenchError(f"the {dtype} child process exited with {code}")
            child = json.loads(child_out.read_text(encoding="utf-8"))
            results["environment"].update(child["runtime"])
            results["dtypes"][dtype] = child["result"]
            _write_json(out, results)

    if plan["projection"]:
        results["projection"] = project_group(results["dtypes"], plan["projection"], new_tokens)
    results["complete"] = True
    _write_json(out, results)

    print("\nSeconds to do every chunk once:")
    for name, total in sorted(_totals(results["dtypes"]).items(), key=lambda kv: kv[1]):
        print(f"  {name:<9} {total:9.1f}")
    projection = results["projection"]
    if projection:
        print(f"Projected (not measured) seconds for a group of {projection['group_texts']}, "
              f"load included, against a limit of {projection['group_timeout_s']:.0f}:")
        for name, p in projection["dtypes"].items():
            print(f"  {name:<9} {p['projected_with_load_s']:9.0f}")
    print(f"Wrote {out}")


# ─────────────────────────────────────────────────────────────────────────────
# --check
# ─────────────────────────────────────────────────────────────────────────────

def shipped_cpu_dtype() -> tuple[str, str]:
    """(dtype, model id) the indexer's summarizer would use on a CPU, read from the code."""
    import summarizer as sm
    shipped = sm.IsolatedChunkSummarizer(device="cpu")
    dtype = getattr(shipped, "_dtype", None)
    if dtype not in DTYPES:
        raise BenchError(f"can't tell which dtype IsolatedChunkSummarizer ships on CPU: {dtype!r}")
    return dtype, shipped._model_id


def _need(condition, reason: str) -> None:
    if not condition:
        raise BenchError(reason)


def _positive(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def check_results(data: dict, shipped: str, model_id: str) -> str:
    """Return the verdict line for complete results that back ``shipped``; raise otherwise."""
    _need(isinstance(data, dict), "results are not a JSON object")
    _need(data.get("schema") == SCHEMA, f"unknown results schema {data.get('schema')!r}")
    _need(data.get("complete") is True, "the run did not finish (complete is not true)")
    _need(data.get("device") == "cpu", "results were not measured on the CPU")
    _need(data.get("model_id") == model_id,
          f"results are for model {data.get('model_id')!r}, the code ships {model_id!r}")
    _need(_count(data.get("batch_size")) and data["batch_size"] == 1, "batch size is not 1")
    new_tokens, repeats = data.get("new_tokens"), data.get("repeats")
    _need(_count(new_tokens), "new-token count is missing")
    _need(_count(repeats), "repeat count is missing")

    env = data.get("environment") or {}
    for key, what in (("cpu_name", "CPU name"), ("torch", "torch version"),
                      ("transformers", "transformers version")):
        _need(isinstance(env.get(key), str) and env[key].strip(), f"{what} is missing")
    _need(_count(env.get("torch_threads")), "thread count is missing")

    chunks = {}
    for chunk in data.get("chunks") or []:
        low, high, _target = CLASSES.get(chunk.get("class"), (None, None, None))
        tokens = chunk.get("prompt_tokens")
        _need(low is not None and _count(tokens) and tokens >= low
              and (high is None or tokens <= high),
              f"chunk {chunk.get('id')} has no valid length class")
        _need(chunk.get("id") not in chunks and chunk.get("sha256"),
              f"chunk {chunk.get('id')} is listed twice or has no text hash")
        chunks[chunk["id"]] = chunk
    for name in CLASSES:
        have = sum(c["class"] == name for c in chunks.values())
        _need(have >= PER_CLASS, f"{have} {name} chunk(s), need {PER_CLASS}")

    dtypes = data.get("dtypes") or {}
    for name in REQUIRED_DTYPES:
        _need(name in dtypes, f"{name} was not measured")
    for name, entry in dtypes.items():
        _need(entry.get("loaded_dtype") == name,
              f"{name} timings came from a model loaded as {entry.get('loaded_dtype')!r}")
        _need(_positive(entry.get("load_s")), f"{name} has no load time")
        timings = entry.get("timings") or []
        _need(len(timings) == len(chunks) and {t.get("chunk_id") for t in timings} == set(chunks),
              f"{name} was not timed on the same chunks")
        for timing in timings:
            chunk = chunks[timing["chunk_id"]]
            _need(timing.get("sha256") == chunk["sha256"]
                  and timing.get("prompt_tokens") == chunk["prompt_tokens"],
                  f"{name} was not timed on the same text for chunk {chunk['id']}")
            runs = timing.get("runs") or []
            _need(len(runs) == repeats,
                  f"{name} chunk {chunk['id']}: {len(runs)} of {repeats} timings are there")
            for run in runs:
                _need(run.get("new_tokens") == new_tokens,
                      f"{name} chunk {chunk['id']}: new-token count differs")
                _need(_positive(run.get("seconds")),
                      f"{name} chunk {chunk['id']}: time {run.get('seconds')!r} is not a "
                      "positive number")

    totals = _totals(dtypes)
    _need(shipped in totals, f"the shipped CPU dtype, {shipped}, was not measured")
    fastest = min(totals, key=totals.get)
    _need(totals[shipped] <= totals[fastest],
          f"the shipped CPU dtype, {shipped} ({totals[shipped]:.1f} s), is not the fastest "
          f"measured: {fastest} took {totals[fastest]:.1f} s")
    return (f"the shipped CPU dtype, {shipped}, is the fastest measured ("
            + ", ".join(f"{n} {t:.1f} s" for n, t in sorted(totals.items(), key=lambda kv: kv[1]))
            + ")")


def check_file(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise BenchError(f"results file is missing: {path}") from None
    except OSError as exc:
        raise BenchError(f"can't read {path}: {exc}") from None
    except ValueError as exc:
        raise BenchError(f"{path} is not valid JSON: {exc}") from None
    shipped, model_id = shipped_cpu_dtype()
    try:
        return check_results(data, shipped, model_id)
    except BenchError:
        raise
    except Exception as exc:  # noqa: BLE001 — a shape nothing above expected
        raise BenchError(f"malformed results: {type(exc).__name__}: {exc}") from None


# ─────────────────────────────────────────────────────────────────────────────
# Command line
# ─────────────────────────────────────────────────────────────────────────────

def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Time the summarizer on the CPU in each dtype (ADR-066). Without --check "
                    "this runs the benchmark, which loads the real model once per dtype.")
    run = parser.add_argument_group("run")
    run.add_argument("--out", default=str(DEFAULT_OUT), metavar="FILE",
                     help="results file to write (default: tools/results/cpu_dtype_bench.json)")
    run.add_argument("--dtypes", nargs="+", choices=DTYPES, default=list(DTYPES),
                     help="dtypes to time (default: all three)")
    run.add_argument("--repeats", type=_positive_int, default=DEFAULT_REPEATS, metavar="N",
                     help=f"timed generations per chunk and dtype (default: {DEFAULT_REPEATS})")
    run.add_argument("--new-tokens", type=_positive_int, default=DEFAULT_NEW_TOKENS, metavar="N",
                     help=f"tokens every generation must produce (default: {DEFAULT_NEW_TOKENS})")
    projection = parser.add_argument_group("projection")
    projection.add_argument("--project", metavar="DIR",
                            help="also project the time for one worker group of this repo's "
                                 "longest chunk texts (its files are only read)")
    check = parser.add_argument_group("check")
    check.add_argument("--check", metavar="FILE",
                       help="load no model; exit 0 only if FILE is complete and the CPU dtype "
                            "the code ships is the fastest it measured")
    parser.add_argument("--child", choices=DTYPES, help=argparse.SUPPRESS)
    parser.add_argument("--plan", help=argparse.SUPPRESS)
    parser.add_argument("--child-out", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    # Paths are the caller's; the config is this checkout's, so resolve them before moving.
    out = Path(args.out).resolve()
    checked = Path(args.check).resolve() if args.check else None
    project = Path(args.project).resolve() if args.project else None
    cwd = os.getcwd()
    try:
        if args.child:
            run_child(args.child, Path(args.plan), Path(args.child_out))
            return 0
        os.chdir(REPO_ROOT)
        if checked:
            print(f"OK: {check_file(checked)}")
            return 0
        if project and not project.is_dir():
            raise BenchError(f"--project is not a directory: {project}")
        run_bench(out, list(dict.fromkeys(args.dtypes)), args.repeats, args.new_tokens, project)
        return 0
    except BenchError as exc:
        print(f"FAIL: {exc}", flush=True)
        return 1
    finally:
        os.chdir(cwd)


if __name__ == "__main__":
    sys.exit(main())
