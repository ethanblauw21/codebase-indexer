#!/usr/bin/env python3
"""Dependency-pair equivalence gate: Dependabot #112 (transformers 4.57.6 -> 5.10.1).

The same CPU, offline gate that cleared #110 (fd58b57), run on master c1dbe85's pins.
Two arms are built, each in its own absolute-path venv under ``%TEMP%\\dep_gate``:

    baseline   c1dbe85's pyproject.toml, byte for byte (transformers==4.57.6)
    candidate  the same file with ONLY the transformers pin changed to 5.10.1

Each arm gets its own ``git archive`` copy of the tree (the tripwire hardcodes
``benchmarks/real_repo/index/<repo>`` relative to its own file and reuses an index if
``graph.db`` exists, so the arms must never share a tree). The same fixed probes run in
both arms, through the repo's own code paths in that arm's ``src/``:

    embeddings  bge-code-v1 via core.embed_batch (documents) and core.embed (queries,
                with the shipped query instruction)
    reranker    Qwen3-Reranker-0.6B via hybrid_retriever.load_reranker(...).predict
    summaries   Qwen2.5-Coder-1.5B-Instruct via summarizer._worker_init/_worker_summarize,
                greedy, with the shipped max_new_tokens
    tripwire    tools/real_repo_tripwire.py --verbose on p-queue, run in each arm tree

Every model and tripwire child runs offline on the CPU: HF_HUB_OFFLINE=1,
TRANSFORMERS_OFFLINE=1, CUDA_VISIBLE_DEVICES=-1, CODE_INDEXER_DEVICE=cpu. Only ``warm``
may reach the Hub. Every subprocess hides its console window.

Each step is resumable and skips work already on disk, so each fits in one tool call:

    python tools/dep_pair_gate.py setup   [--arm baseline|candidate|both] [--python PY]
    python tools/dep_pair_gate.py warm
    python tools/dep_pair_gate.py probe   [--arm ...] [--kind embeddings|reranker|summaries|all]
    python tools/dep_pair_gate.py tripwire [--arm ...]
    python tools/dep_pair_gate.py compare [--out tools/results/dep_gate_transformers-5.10.1.json]
    python tools/dep_pair_gate.py verify-raw RECORD     # recompute RECORD from the raw files
    python tools/dep_pair_gate.py --check RECORD        # JSON only: complete, verdict follows

A load or run failure in either arm makes that comparison ``equivalent: false`` with the
error text (its last 2,000 characters). It is never skipped. The verdict is "merge" only
if all four comparisons are equivalent and the baseline tripwire clears its floor.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Fixed inputs of the gate
# ---------------------------------------------------------------------------

BASE_COMMIT = "c1dbe85c8004326fd1bb3e9b917fa3d037ba752b"
PIN_OLD = '"transformers==4.57.6"'
PIN_NEW = '"transformers==5.10.1"'
EXPECTED_VERSIONS = {
    "baseline": {"transformers": "4.57.6", "sentence-transformers": "5.7.0"},
    "candidate": {"transformers": "5.10.1", "sentence-transformers": "5.7.0"},
}
TORCH_INDEX = "https://download.pytorch.org/whl/cpu"
ARMS = ("baseline", "candidate")
KINDS = ("embeddings", "reranker", "summaries")
COMPARISONS = ("embeddings", "reranker", "summaries", "tripwire")

THRESHOLDS = {
    "embeddings": {"max_abs_diff": 1e-4, "min_cosine": 0.9999},
    "reranker": {"max_abs_score_diff": 1e-4},
    "summaries": {"identical": True},
    "tripwire": {"mrr10_floor": 0.45},
}
PRIOR_EVIDENCE = {
    "source": "Dependabot PR #112 CI tripwire",
    "pr": 112,
    "run_id": 48329407357,
    "mrr10": 0.1053,
    "floor": 0.45,
    "n": 24,
    "queries_missed": 19,
}
# reproduces_ci: the local candidate also fails the floor, with MRR@10 and misses near CI's.
REPRODUCE_MRR_TOLERANCE = 0.05
REPRODUCE_MISS_TOLERANCE = 3

# Environment of every model and tripwire child.
MODEL_ENV = {
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "CUDA_VISIBLE_DEVICES": "-1",
    "CODE_INDEXER_DEVICE": "cpu",
}
_EXTRA_ENV = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}

TIMEOUT_S = {"embeddings": 1800, "reranker": 1800, "summaries": 7200, "tripwire": 14400}
ERROR_TAIL = 2000
PROBE_SEED = 0

WARM_MODELS = ("Qwen/Qwen3-Reranker-0.6B", "Qwen/Qwen2.5-Coder-1.5B-Instruct")
CACHED_MODELS = ("BAAI/bge-code-v1",)  # must already be cached; never downloaded here

# ---------------------------------------------------------------------------
# Probe set (fixed, committed here, identical in both arms)
# ---------------------------------------------------------------------------

EMBED_DOCS = [
    {"id": "d-py-bsearch", "text": (
        "def binary_search(items, target):\n"
        "    lo, hi = 0, len(items) - 1\n"
        "    while lo <= hi:\n"
        "        mid = (lo + hi) // 2\n"
        "        if items[mid] == target:\n"
        "            return mid\n"
        "        if items[mid] < target:\n"
        "            lo = mid + 1\n"
        "        else:\n"
        "            hi = mid - 1\n"
        "    return -1\n")},
    {"id": "d-py-lru", "text": (
        "class LRUCache:\n"
        "    def __init__(self, capacity):\n"
        "        self.capacity = capacity\n"
        "        self.data = OrderedDict()\n"
        "\n"
        "    def get(self, key):\n"
        "        if key not in self.data:\n"
        "            return None\n"
        "        self.data.move_to_end(key)\n"
        "        return self.data[key]\n"
        "\n"
        "    def put(self, key, value):\n"
        "        self.data[key] = value\n"
        "        self.data.move_to_end(key)\n"
        "        if len(self.data) > self.capacity:\n"
        "            self.data.popitem(last=False)\n")},
    {"id": "d-ts-debounce", "text": (
        "export function debounce<T extends (...args: any[]) => void>(fn: T, ms: number) {\n"
        "  let timer: ReturnType<typeof setTimeout> | undefined;\n"
        "  return (...args: Parameters<T>) => {\n"
        "    if (timer) clearTimeout(timer);\n"
        "    timer = setTimeout(() => fn(...args), ms);\n"
        "  };\n"
        "}\n")},
    {"id": "d-js-retry", "text": (
        "async function fetchWithRetry(url, retries = 3, delayMs = 200) {\n"
        "  for (let attempt = 0; attempt <= retries; attempt++) {\n"
        "    try {\n"
        "      const res = await fetch(url);\n"
        "      if (res.ok) return await res.json();\n"
        "    } catch (err) {\n"
        "      if (attempt === retries) throw err;\n"
        "    }\n"
        "    await new Promise((r) => setTimeout(r, delayMs * 2 ** attempt));\n"
        "  }\n"
        "}\n")},
    {"id": "d-cs-ext", "text": (
        "public static class StringExtensions\n"
        "{\n"
        "    public static string Truncate(this string value, int maxLength)\n"
        "    {\n"
        "        if (string.IsNullOrEmpty(value)) return value;\n"
        "        return value.Length <= maxLength ? value : value.Substring(0, maxLength);\n"
        "    }\n"
        "}\n")},
    {"id": "d-cpp-clamp", "text": (
        "template <typename T>\n"
        "constexpr T clamp(T value, T lo, T hi) {\n"
        "    return value < lo ? lo : (value > hi ? hi : value);\n"
        "}\n")},
    {"id": "d-sql-orders", "text": (
        "SELECT customer_id, COUNT(*) AS orders, SUM(total) AS revenue\n"
        "FROM orders\n"
        "WHERE created_at >= DATE '2026-01-01'\n"
        "GROUP BY customer_id\n"
        "HAVING COUNT(*) > 5\n"
        "ORDER BY revenue DESC;\n")},
    {"id": "d-py-csv", "text": (
        "def read_rows(path):\n"
        "    with open(path, newline='', encoding='utf-8') as fh:\n"
        "        reader = csv.DictReader(fh)\n"
        "        return [{k.strip(): v.strip() for k, v in row.items()} for row in reader]\n")},
    {"id": "d-ts-pq", "text": (
        "export class PriorityQueue<T> {\n"
        "  private items: { priority: number; value: T }[] = [];\n"
        "\n"
        "  enqueue(value: T, priority = 0): void {\n"
        "    const index = this.items.findIndex((i) => i.priority < priority);\n"
        "    const entry = { priority, value };\n"
        "    if (index === -1) this.items.push(entry);\n"
        "    else this.items.splice(index, 0, entry);\n"
        "  }\n"
        "\n"
        "  dequeue(): T | undefined {\n"
        "    return this.items.shift()?.value;\n"
        "  }\n"
        "}\n")},
    {"id": "d-py-merge", "text": (
        "def merge_sorted(a, b):\n"
        "    out, i, j = [], 0, 0\n"
        "    while i < len(a) and j < len(b):\n"
        "        if a[i] <= b[j]:\n"
        "            out.append(a[i]); i += 1\n"
        "        else:\n"
        "            out.append(b[j]); j += 1\n"
        "    return out + a[i:] + b[j:]\n")},
]
EMBED_QUERIES = [
    {"id": "q-bsearch", "text": "binary search in a sorted list"},
    {"id": "q-retry", "text": "retry a failed http request with exponential backoff"},
    {"id": "q-debounce", "text": "limit how often a function is called while events keep firing"},
    {"id": "q-lru", "text": "evict the least recently used entry when the cache is full"},
    {"id": "q-clamp", "text": "restrict a value to a minimum and maximum"},
    {"id": "q-pq", "text": "add an item to a priority queue keeping it ordered"},
]

_DOC = {d["id"]: d["text"] for d in EMBED_DOCS}
RERANK_PAIRS = [
    {"id": "r1-hit", "query": "binary search in a sorted list", "doc": _DOC["d-py-bsearch"]},
    {"id": "r1-miss", "query": "binary search in a sorted list", "doc": _DOC["d-sql-orders"]},
    {"id": "r2-hit", "query": "retry a failed http request with exponential backoff", "doc": _DOC["d-js-retry"]},
    {"id": "r2-miss", "query": "retry a failed http request with exponential backoff", "doc": _DOC["d-cpp-clamp"]},
    {"id": "r3-hit", "query": "evict the least recently used entry when the cache is full", "doc": _DOC["d-py-lru"]},
    {"id": "r3-miss", "query": "evict the least recently used entry when the cache is full", "doc": _DOC["d-cs-ext"]},
    {"id": "r4-hit", "query": "add an item to a priority queue keeping it ordered", "doc": _DOC["d-ts-pq"]},
    {"id": "r4-miss", "query": "add an item to a priority queue keeping it ordered", "doc": _DOC["d-py-csv"]},
]

SUMMARY_CHUNKS = [
    {"id": "s-py-merge", "text": _DOC["d-py-merge"]},
    {"id": "s-ts-debounce", "text": _DOC["d-ts-debounce"]},
    {"id": "s-cs-truncate", "text": _DOC["d-cs-ext"]},
    {"id": "s-py-csv", "text": _DOC["d-py-csv"]},
]

PROBE_SET_ID = "dep-gate-probes-v1"
PROBE_SET_SHA256 = hashlib.sha256(json.dumps(
    {"docs": EMBED_DOCS, "queries": EMBED_QUERIES, "pairs": RERANK_PAIRS, "chunks": SUMMARY_CHUNKS},
    sort_keys=True).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Subprocess helper: the ONLY place a child process is started. Hides its window.
# ---------------------------------------------------------------------------

def _hide() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.Popen(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_hide()).wait()
    else:
        proc.kill()


class Result:
    def __init__(self, rc, text, timed_out, seconds):
        self.rc, self.text, self.timed_out, self.seconds = rc, text, timed_out, seconds

    @property
    def ok(self) -> bool:
        return self.rc == 0 and not self.timed_out


def spawn(cmd, *, cwd=None, env=None, timeout=None, log: Path | None = None) -> Result:
    t0 = time.time()
    proc = subprocess.Popen([str(c) for c in cmd], cwd=cwd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, **_hide())
    timed_out = False
    try:
        raw, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        raw, _ = proc.communicate()
    text = raw.decode("utf-8", "replace")
    if timed_out:
        text += f"\n[dep_pair_gate] timed out after {timeout}s and was killed\n"
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(text, encoding="utf-8")
    return Result(None if timed_out else proc.returncode, text, timed_out, time.time() - t0)


def tail(text: str, n: int = ERROR_TAIL) -> str:
    return text[-n:]


def model_env() -> dict:
    """Environment for every model and tripwire child: offline, CPU only."""
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    env.update(_EXTRA_ENV)
    env.update(MODEL_ENV)
    return env


def online_env() -> dict:
    """Environment for ``warm`` only: the one step allowed to reach the Hub."""
    env = model_env()
    env.pop("HF_HUB_OFFLINE", None)
    env.pop("TRANSFORMERS_OFFLINE", None)
    return env


def pip_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONPATH", "PYTHONHOME")}
    env.update({"PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1", "PYTHONUTF8": "1"})
    return env


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(__file__).resolve()
DEFAULT_RECORD = REPO_ROOT / "tools" / "results" / "dep_gate_transformers-5.10.1.json"


def work_root(args=None) -> Path:
    given = getattr(args, "work", None)
    if given:
        return Path(given).resolve()
    return (Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "dep_gate").resolve()


class ArmPaths:
    def __init__(self, work: Path, arm: str):
        self.arm = arm
        self.base = work / arm
        self.tree = self.base / "tree"
        self.venv = self.base / "venv"
        self.py = self.venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.raw = self.base / "raw"
        self.logs = self.base / "logs"
        self.setup = self.base / "setup.json"
        self.tree_info = self.base / "tree.json"
        self.torch_ok = self.base / "torch.ok"
        self.install_ok = self.base / "install.ok"

    def ensure(self) -> None:
        for d in (self.base, self.raw, self.logs):
            d.mkdir(parents=True, exist_ok=True)


def sel_arms(arg: str) -> tuple[str, ...]:
    return ARMS if arg == "both" else (arg,)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                    encoding="utf-8")


def norm_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# ---------------------------------------------------------------------------
# setup: per-arm tree and venv
# ---------------------------------------------------------------------------

def pyproject_diff(base_text: str, cand_text: str) -> list[dict]:
    """Differing lines between two pyproject.toml texts, as [{line, baseline, candidate}]."""
    a, b = base_text.splitlines(), cand_text.splitlines()
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        for k in range(max(i2 - i1, j2 - j1)):
            out.append({"line": i1 + k + 1,
                        "baseline": a[i1 + k] if i1 + k < i2 else None,
                        "candidate": b[j1 + k] if j1 + k < j2 else None})
    return out


def assert_one_line_diff(base_text: str, cand_text: str) -> list[dict]:
    diff = pyproject_diff(base_text, cand_text)
    if len(diff) != 1:
        raise SystemExit(f"pyproject.toml differs on {len(diff)} lines between the arms, expected 1: {diff}")
    d = diff[0]
    if PIN_OLD not in (d["baseline"] or "") or PIN_NEW not in (d["candidate"] or ""):
        raise SystemExit(f"the one differing line is not the transformers pin: {d}")
    if (d["baseline"] or "").replace(PIN_OLD, PIN_NEW) != d["candidate"]:
        raise SystemExit(f"the differing line changes more than the pin: {d}")
    return diff


def tree_digest(tree: Path) -> tuple[str, int]:
    """sha256 over every file's path and bytes, except pyproject.toml (the one allowed diff)."""
    h, n = hashlib.sha256(), 0
    for p in sorted(tree.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(tree).as_posix()
        if rel == "pyproject.toml":
            continue
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(p.read_bytes()).digest())
        n += 1
    return h.hexdigest(), n


def git_blob(path: str) -> bytes:
    r = subprocess.Popen(["git", "-C", str(REPO_ROOT), "show", f"{BASE_COMMIT}:{path}"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_hide())
    out, err = r.communicate()
    if r.returncode != 0:
        raise SystemExit(f"git show {BASE_COMMIT}:{path} failed: {err.decode('utf-8', 'replace')}")
    return out


def setup_tree(ap: ArmPaths) -> dict:
    if ap.tree_info.exists() and (ap.tree / "pyproject.toml").exists():
        return read_json(ap.tree_info)
    import shutil
    if ap.tree.exists():
        shutil.rmtree(ap.tree)
    ap.ensure()
    archive = ap.base / "tree.zip"
    r = spawn(["git", "-C", REPO_ROOT, "archive", "--format=zip", "-o", archive, BASE_COMMIT])
    if not r.ok:
        raise SystemExit(f"git archive {BASE_COMMIT} failed: {tail(r.text)}")
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(ap.tree)
    archive.unlink()

    pp = ap.tree / "pyproject.toml"
    base_bytes = git_blob("pyproject.toml")
    on_disk = pp.read_bytes()
    if on_disk.replace(b"\r\n", b"\n") != base_bytes.replace(b"\r\n", b"\n"):
        raise SystemExit("archived pyproject.toml does not match the base commit's blob")
    if ap.arm == "candidate":
        if on_disk.count(PIN_OLD.encode()) != 1:
            raise SystemExit(f"expected exactly one {PIN_OLD} in pyproject.toml")
        pp.write_bytes(on_disk.replace(PIN_OLD.encode(), PIN_NEW.encode()))
        assert_one_line_diff(base_bytes.decode("utf-8"), pp.read_bytes().decode("utf-8"))
    digest, nfiles = tree_digest(ap.tree)
    info = {"commit": BASE_COMMIT, "files_excluding_pyproject": nfiles, "tree_digest": digest,
            "pyproject_sha256": hashlib.sha256(pp.read_bytes()).hexdigest()}
    write_json(ap.tree_info, info)
    return info


def _pip(ap: ArmPaths, name: str, *pip_args) -> Result:
    return spawn([ap.py, "-m", "pip", *pip_args], env=pip_env(), timeout=3600,
                 log=ap.logs / f"pip_{name}.log")


def _py_out(ap: ArmPaths, code: str) -> str:
    r = spawn([ap.py, "-I", "-c", code], env=pip_env(), timeout=300)
    if not r.ok:
        raise SystemExit(f"{ap.arm}: venv python failed: {tail(r.text)}")
    return r.text.strip()


def parse_freeze(lines) -> dict:
    out = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "==" in line:
            name, ver = line.split("==", 1)
        elif " @ " in line:
            name, ver = line.split(" @ ", 1)
            ver = "@ " + ver
        else:
            name, ver = line, ""
        out[norm_name(name)] = ver
    return out


def setup_venv(ap: ArmPaths, base_python: str, base_torch: str | None) -> dict:
    """Build one arm's venv. Returns the setup record (ok False + error text on failure)."""
    rec = {"arm": ap.arm, "ok": False, "stage": "venv", "error": None, "base_python": base_python}

    def fail(stage: str, r: Result) -> dict:
        rec.update(stage=stage, error=tail(r.text))
        write_json(ap.setup, rec)
        return rec

    if not ap.py.exists():
        r = spawn([base_python, "-m", "venv", ap.venv], env=pip_env(), timeout=900, log=ap.logs / "venv.log")
        if not r.ok:
            return fail("venv", r)

    rec["stage"] = "torch"
    if not ap.torch_ok.exists():
        spec = f"torch=={base_torch}" if base_torch else "torch"
        r = _pip(ap, "torch", "install", spec, "--index-url", TORCH_INDEX)
        if not r.ok:
            return fail("torch", r)
        ap.torch_ok.write_text(_py_out(ap, "import importlib.metadata as m; print(m.version('torch'))"),
                               encoding="utf-8")

    rec["stage"] = "install"
    if not ap.install_ok.exists():
        r = _pip(ap, "install", "install", str(ap.tree))
        if not r.ok:
            return fail("install", r)
        ap.install_ok.write_text("ok", encoding="utf-8")

    rec["stage"] = "freeze"
    r = _pip(ap, "freeze", "freeze")
    if not r.ok:
        return fail("freeze", r)
    freeze = []
    for line in r.text.splitlines():
        if norm_name(line.split("==")[0].split(" @ ")[0]) == "code-indexer":
            line = "code-indexer @ <arm tree>"  # a local path; the arm tree differs by design
        freeze.append(line)
    fz = parse_freeze(freeze)
    rec["python_version"] = _py_out(ap, "import sys; print(sys.version.split()[0])")
    rec["python_full"] = _py_out(ap, "import sys; print(sys.version)")
    rec["versions"] = {k: fz.get(k) for k in ("transformers", "sentence-transformers", "torch")}
    rec["key_packages"] = {k: fz.get(k) for k in (
        "tokenizers", "huggingface-hub", "safetensors", "numpy", "accelerate", "faiss-cpu")}
    rec["freeze"] = freeze
    rec.update(ok=True, stage="done")
    write_json(ap.setup, rec)
    return rec


def cmd_setup(args) -> int:
    work = work_root(args)
    if sys.version_info < (3, 11) and not args.python:
        raise SystemExit("python >= 3.11 required (pyproject requires-python); pass --python")
    base_python = args.python or sys.executable
    base_torch = None
    ok = True
    for arm in ARMS:  # baseline first: the candidate installs the SAME torch build
        if arm not in sel_arms(args.arm):
            if arm == "baseline" and ArmPaths(work, arm).torch_ok.exists():
                base_torch = ArmPaths(work, arm).torch_ok.read_text(encoding="utf-8").strip()
            continue
        ap = ArmPaths(work, arm)
        ap.ensure()
        info = setup_tree(ap)
        print(f"[{arm}] tree ok: {info['files_excluding_pyproject']} files, digest {info['tree_digest'][:12]}")
        if arm == "candidate" and base_torch is None:
            bt = ArmPaths(work, "baseline").torch_ok
            if not bt.exists():
                raise SystemExit("candidate needs the baseline's torch build first: run setup --arm baseline")
            base_torch = bt.read_text(encoding="utf-8").strip()
        rec = setup_venv(ap, base_python, base_torch)
        if arm == "baseline" and ap.torch_ok.exists():
            base_torch = ap.torch_ok.read_text(encoding="utf-8").strip()
        if rec["ok"]:
            print(f"[{arm}] venv ok: python {rec['python_version']}, torch {rec['versions']['torch']}, "
                  f"transformers {rec['versions']['transformers']}, "
                  f"sentence-transformers {rec['versions']['sentence-transformers']}")
        else:
            ok = False
            print(f"[{arm}] SETUP FAILED at {rec['stage']}:\n{rec['error']}")
            if arm == "baseline":
                print("the baseline is the control: fix it before building the candidate")
                return 1
    pp = {a: work / a / "tree" / "pyproject.toml" for a in ARMS}
    if all(p.exists() for p in pp.values()):
        diff = assert_one_line_diff(pp["baseline"].read_text(encoding="utf-8"),
                                    pp["candidate"].read_text(encoding="utf-8"))
        print(f"pyproject.toml differs on exactly one line (line {diff[0]['line']}): "
              f"{diff[0]['baseline'].strip()} -> {diff[0]['candidate'].strip()}")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# warm: the only step allowed to reach the HF Hub
# ---------------------------------------------------------------------------

def cmd_warm(args) -> int:
    work = work_root(args)
    ap = ArmPaths(work, "baseline")
    if not ap.py.exists():
        raise SystemExit("run setup first: warm uses the baseline venv's huggingface_hub")
    r = spawn([ap.py, "-I", SCRIPT, "_worker", "warm"], cwd=ap.tree, env=online_env(),
              timeout=7200, log=ap.logs / "warm.log")
    print(tail(r.text, 3000))
    return 0 if r.ok else 1


def worker_warm(_args) -> int:
    from huggingface_hub import snapshot_download
    for repo in CACHED_MODELS:
        try:
            path = snapshot_download(repo, local_files_only=True)
            print(f"cached: {repo} -> {path}")
        except Exception as exc:  # noqa: BLE001
            print(f"NOT CACHED: {repo} ({type(exc).__name__}); this step does not download it")
            return 1
    for repo in WARM_MODELS:
        try:
            path = snapshot_download(repo, local_files_only=True)
            print(f"already cached: {repo} -> {path}")
        except Exception:  # noqa: BLE001
            print(f"downloading {repo} ...", flush=True)
            path = snapshot_download(repo)
            print(f"downloaded: {repo} -> {path}")
    return 0


# ---------------------------------------------------------------------------
# probes: worker side (runs inside an arm's venv, cwd = the arm tree)
# ---------------------------------------------------------------------------

def _worker_info(module_names) -> dict:
    import importlib.metadata as md
    info = {"python": sys.version.split()[0],
            "probe_set_id": PROBE_SET_ID, "probe_set_sha256": PROBE_SET_SHA256,
            "env": {k: os.environ.get(k) for k in MODEL_ENV},
            "versions_seen": {}, "modules": {}}
    for pkg in ("transformers", "sentence-transformers", "torch"):
        try:
            info["versions_seen"][pkg] = md.version(pkg)
        except md.PackageNotFoundError:
            info["versions_seen"][pkg] = None
    import torch
    info["torch_cuda_build"] = torch.version.cuda
    info["cuda_available"] = bool(torch.cuda.is_available())
    tree = os.path.realpath(os.getcwd())
    for name in module_names:
        mod = sys.modules.get(name)
        f = getattr(mod, "__file__", None)
        info["modules"][name] = {"in_arm_tree": bool(f) and os.path.realpath(f).startswith(tree)}
    return info


def worker_probe(args) -> int:
    root = os.getcwd()
    sys.path.insert(0, os.path.join(root, "src"))
    import torch
    torch.manual_seed(PROBE_SEED)
    t0 = time.time()
    if args.kind == "embeddings":
        import core
        docs = core.embed_batch([d["text"] for d in EMBED_DOCS])
        rows = [{"id": d["id"], "kind": "document", "vec": v.tolist()} for d, v in zip(EMBED_DOCS, docs)]
        for q in EMBED_QUERIES:
            rows.append({"id": q["id"], "kind": "query", "vec": core.embed(q["text"]).tolist()})
        model = getattr(core, "_embed_model", None)
        out = {"rows": rows, "model_id": core.embed_model_id(), "device": getattr(core, "_embed_device", None),
               "dtype": str(next(model.parameters()).dtype) if model is not None else None,
               "query_instruct": core._emb_cfg().get("query_instruct", core._DEFAULT_QUERY_INSTRUCT)}
        mods = ("core",)
    elif args.kind == "reranker":
        import config
        import hybrid_retriever as hr
        from device import resolve_device
        device = resolve_device()
        model_id = config.load_indexer_config().get("reranker", {}).get("model_id", hr._DEFAULT_RERANKER_MODEL_ID)
        reranker = hr.load_reranker(model_id, device=device)  # the call hybrid_retriever makes
        pairs = [(p["query"], p["doc"]) for p in RERANK_PAIRS]
        scores = reranker.predict(pairs, batch_size=min(32, len(pairs)))  # as hybrid_retriever._rerank
        out = {"scores": [{"id": p["id"], "score": float(s)} for p, s in zip(RERANK_PAIRS, scores)],
               "model_id": model_id, "device": device, "reranker_class": type(reranker).__name__}
        mods = ("hybrid_retriever", "reranker", "config")
    elif args.kind == "summaries":
        import inspect
        import config
        import summarizer as sm
        from device import resolve_device
        device = resolve_device()
        shipped = inspect.signature(sm.IsolatedChunkSummarizer.__init__).parameters["dtype"].default
        dtype = args.dtype or shipped
        model_id = config.summarizer_model_id()
        sm._worker_init(model_id, device, dtype)
        results, stats = sm._worker_summarize([c["text"] for c in SUMMARY_CHUNKS], sm._MAX_NEW_TOKENS, 1, 0)
        out = {"summaries": [{"id": c["id"], "text": s} for c, s in zip(SUMMARY_CHUNKS, results)],
               "stats": stats, "model_id": model_id, "device": device, "dtype": dtype,
               "dtype_is_shipped_default": dtype == shipped, "max_new_tokens": sm._MAX_NEW_TOKENS,
               "greedy": True}
        mods = ("summarizer", "config")
    else:
        raise SystemExit(f"unknown probe kind {args.kind}")
    out.update(_worker_info(mods))
    out["seconds"] = round(time.time() - t0, 1)
    write_json(Path(args.out), out)
    print(f"[dep_pair_gate] {args.kind} probe wrote {args.out} in {out['seconds']}s")
    return 0


# ---------------------------------------------------------------------------
# probes and tripwire: orchestrator side
# ---------------------------------------------------------------------------

def _setup_ok(ap: ArmPaths) -> tuple[bool, str | None]:
    if not ap.setup.exists():
        return False, "setup has not been run for this arm"
    rec = read_json(ap.setup)
    return (True, None) if rec.get("ok") else (False, f"setup failed at {rec.get('stage')}: {rec.get('error')}")


def cmd_probe(args) -> int:
    work = work_root(args)
    kinds = KINDS if args.kind == "all" else (args.kind,)
    rc = 0
    for arm in sel_arms(args.arm):
        ap = ArmPaths(work, arm)
        ok, why = _setup_ok(ap)
        if not ok:
            print(f"[{arm}] cannot probe: {why}")
            rc = 1
            continue
        for kind in kinds:
            out, failed = ap.raw / f"{kind}.json", ap.raw / f"{kind}.failed.json"
            if out.exists():
                print(f"[{arm}] {kind}: already done")
                continue
            if failed.exists() and not args.retry:
                print(f"[{arm}] {kind}: failed earlier (see {failed.name}); --retry to run again")
                continue
            cmd = [ap.py, "-I", SCRIPT, "_worker", "probe", "--kind", kind, "--out", out]
            if kind == "summaries" and args.summ_dtype:
                cmd += ["--dtype", args.summ_dtype]
            print(f"[{arm}] {kind}: running ...", flush=True)
            r = spawn(cmd, cwd=ap.tree, env=model_env(), timeout=TIMEOUT_S[kind], log=ap.logs / f"probe_{kind}.log")
            if r.ok and out.exists():
                failed.unlink(missing_ok=True)
                print(f"[{arm}] {kind}: ok in {r.seconds:.0f}s")
            else:
                write_json(failed, {"kind": kind, "arm": arm, "exit_code": r.rc, "timed_out": r.timed_out,
                                    "error_tail": tail(r.text), "seconds": round(r.seconds, 1)})
                print(f"[{arm}] {kind}: FAILED (exit {r.rc}); recorded as a failed comparison input\n{tail(r.text, 600)}")
    return rc


_TRIPWIRE_RE = re.compile(r"\[tripwire\] (\S+) arm (\S+): mrr@10 = ([0-9.]+) \(floor ([0-9.]+), n=(\d+)\)")
_QUERY_RE = re.compile(r"^\s*\[B\] (HIT |miss) mrr=([0-9.]+) ndcg=([0-9.]+)  (.*)$")


def parse_tripwire(text: str) -> dict | None:
    m = _TRIPWIRE_RE.search(text)
    if not m:
        return None
    per_query = [(g[0].strip(), float(g[1]), g[3]) for g in
                 (mm.groups() for mm in (_QUERY_RE.match(l) for l in text.splitlines()) if mm)]
    n = int(m.group(5))
    if len(per_query) != n:
        return None
    missed = [q for tag, _mrr, q in per_query if tag == "miss"]
    return {"repo": m.group(1), "arm_graded": m.group(2), "mrr10": float(m.group(3)),
            "floor": float(m.group(4)), "n": n, "misses": len(missed), "missed_queries": missed}


def _index_counts(tree: Path) -> dict | None:
    db = tree / "benchmarks" / "real_repo" / "index" / "p-queue" / "graph.db"
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("files", "symbols", "chunks", "edges") if t in have}
        finally:
            con.close()
    except sqlite3.Error:
        return None


def cmd_tripwire(args) -> int:
    work = work_root(args)
    rc = 0
    for arm in sel_arms(args.arm):
        ap = ArmPaths(work, arm)
        ok, why = _setup_ok(ap)
        if not ok:
            print(f"[{arm}] cannot run the tripwire: {why}")
            rc = 1
            continue
        out, failed = ap.raw / "tripwire.json", ap.raw / "tripwire.failed.json"
        if out.exists():
            print(f"[{arm}] tripwire: already done")
            continue
        if failed.exists() and not args.retry:
            print(f"[{arm}] tripwire: failed earlier (see {failed.name}); --retry to run again")
            continue
        cmd = [ap.py, "tools/real_repo_tripwire.py", "--verbose"]
        print(f"[{arm}] tripwire: running (clones p-queue at its pinned SHA, builds this arm's index) ...", flush=True)
        r = spawn(cmd, cwd=ap.tree, env=model_env(), timeout=TIMEOUT_S["tripwire"], log=ap.logs / "tripwire.log")
        parsed = parse_tripwire(r.text) if not r.timed_out and r.rc in (0, 1) else None
        if parsed is None:
            write_json(failed, {"arm": arm, "exit_code": r.rc, "timed_out": r.timed_out,
                                "error_tail": tail(r.text), "seconds": round(r.seconds, 1)})
            print(f"[{arm}] tripwire: FAILED (exit {r.rc}); recorded as a failed comparison input\n{tail(r.text, 600)}")
            continue
        corpus = ap.tree / "benchmarks" / "real_repo" / "corpus" / "p-queue"
        sha = spawn(["git", "-C", corpus, "rev-parse", "HEAD"])
        parsed.update(exit_code=r.rc, seconds=round(r.seconds, 1), env=dict(MODEL_ENV),
                      command="python tools/real_repo_tripwire.py --verbose",
                      corpus_sha=sha.text.strip() if sha.ok else None,
                      index_counts=_index_counts(ap.tree), stdout_tail=tail(r.text))
        failed.unlink(missing_ok=True)
        write_json(out, parsed)
        print(f"[{arm}] tripwire: mrr@10 {parsed['mrr10']:.4f} (floor {parsed['floor']}, n={parsed['n']}, "
              f"misses {parsed['misses']}), exit {r.rc}")
    return rc


# ---------------------------------------------------------------------------
# compare: build the record
# ---------------------------------------------------------------------------

def _finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def load_raw(ap: ArmPaths, kind: str):
    """('ok', data) | ('failed', error text) | ('missing', None)."""
    if (ap.raw / f"{kind}.json").exists():
        return "ok", read_json(ap.raw / f"{kind}.json")
    if (ap.raw / f"{kind}.failed.json").exists():
        f = read_json(ap.raw / f"{kind}.failed.json")
        return "failed", tail(f"exit {f.get('exit_code')}"
                              + (" (timed out)" if f.get("timed_out") else "") + "\n" + f.get("error_tail", ""))
    return "missing", None


def _arm_input(arm: str, setup: dict, state: str, data):
    """(data, error) for one arm of one comparison."""
    if not setup.get("ok"):
        return None, tail(f"{arm} install failed at {setup.get('stage')}: {setup.get('error')}")
    if state == "failed":
        return None, data
    return data, None


def cmp_embeddings(a, b, errs) -> dict:
    c = {"name": "embeddings", "thresholds": THRESHOLDS["embeddings"], "error": errs or None,
         "max_abs_diff": None, "min_cosine": None, "n_rows": None, "dim": None, "n_bit_identical": None}
    if not errs:
        ra, rb = a["rows"], b["rows"]
        if [r["id"] for r in ra] != [r["id"] for r in rb] or any(len(x["vec"]) != len(y["vec"]) for x, y in zip(ra, rb)):
            c["error"] = {"compare": "the two arms returned different rows or dimensions"}
        else:
            mx, mincos, ident = 0.0, 1.0, 0
            for x, y in zip(ra, rb):
                diffs = [abs(p - q) for p, q in zip(x["vec"], y["vec"])]
                mx = max(mx, max(diffs))
                dot = sum(p * q for p, q in zip(x["vec"], y["vec"]))
                nx, ny = math.sqrt(sum(p * p for p in x["vec"])), math.sqrt(sum(q * q for q in y["vec"]))
                mincos = min(mincos, dot / (nx * ny) if nx and ny else float("nan"))
                ident += x["vec"] == y["vec"]
            c.update(max_abs_diff=mx if math.isfinite(mx) else None,
                     min_cosine=mincos if math.isfinite(mincos) else None,
                     n_rows=len(ra), dim=len(ra[0]["vec"]), n_bit_identical=ident)
            if c["max_abs_diff"] is None or c["min_cosine"] is None:
                c["error"] = {"compare": "non-finite values in the embeddings"}
    c["equivalent"] = eval_embeddings(c)
    return c


def eval_embeddings(c) -> bool:
    t = c["thresholds"]
    return (not c["error"] and _finite(c["max_abs_diff"]) and _finite(c["min_cosine"])
            and c["max_abs_diff"] <= t["max_abs_diff"] and c["min_cosine"] >= t["min_cosine"])


def cmp_reranker(a, b, errs) -> dict:
    c = {"name": "reranker", "thresholds": THRESHOLDS["reranker"], "error": errs or None,
         "max_abs_score_diff": None, "n_pairs": None, "n_identical": None, "scores": None}
    if not errs:
        sa, sb = a["scores"], b["scores"]
        if [s["id"] for s in sa] != [s["id"] for s in sb]:
            c["error"] = {"compare": "the two arms scored different pairs"}
        else:
            diffs = [abs(x["score"] - y["score"]) for x, y in zip(sa, sb)]
            mx = max(diffs) if diffs else float("nan")
            c.update(max_abs_score_diff=mx if math.isfinite(mx) else None, n_pairs=len(sa),
                     n_identical=sum(x["score"] == y["score"] for x, y in zip(sa, sb)),
                     scores=[{"id": x["id"], "baseline": x["score"], "candidate": y["score"]} for x, y in zip(sa, sb)])
            if c["max_abs_score_diff"] is None:
                c["error"] = {"compare": "non-finite reranker scores"}
    c["equivalent"] = eval_reranker(c)
    return c


def eval_reranker(c) -> bool:
    return (not c["error"] and _finite(c["max_abs_score_diff"])
            and c["max_abs_score_diff"] <= c["thresholds"]["max_abs_score_diff"])


def cmp_summaries(a, b, errs) -> dict:
    c = {"name": "summaries", "thresholds": THRESHOLDS["summaries"], "error": errs or None,
         "identical": None, "n": None, "n_differing": None, "items": None}
    if not errs:
        sa, sb = a["summaries"], b["summaries"]
        bad = [s["id"] for s in sa + sb if not isinstance(s["text"], str) or not s["text"].strip()]
        if [s["id"] for s in sa] != [s["id"] for s in sb]:
            c["error"] = {"compare": "the two arms summarized different chunks"}
        elif bad:
            c["error"] = {"compare": f"empty or missing summaries for {sorted(set(bad))}: not a usable comparison"}
        else:
            items = [{"id": x["id"], "same": x["text"] == y["text"], "baseline": x["text"], "candidate": y["text"]}
                     for x, y in zip(sa, sb)]
            nd = sum(not i["same"] for i in items)
            c.update(identical=nd == 0, n=len(items), n_differing=nd, items=items)
    c["equivalent"] = eval_summaries(c)
    return c


def eval_summaries(c) -> bool:
    return (not c["error"] and c["identical"] is True and c["n_differing"] == 0
            and isinstance(c["n"], int) and c["n"] > 0)


def tripwire_side(state, data, err) -> dict:
    if err or state != "ok":
        return {"error": err or "tripwire did not run", "mrr10": None, "n": None, "misses": None,
                "exit_code": None, "missed_queries": None}
    return {"error": None, "mrr10": data["mrr10"], "n": data["n"], "misses": data["misses"],
            "exit_code": data["exit_code"], "missed_queries": data["missed_queries"]}


def cmp_tripwire(sides: dict) -> dict:
    floor = THRESHOLDS["tripwire"]["mrr10_floor"]
    errs = {arm: s["error"] for arm, s in sides.items() if s["error"]}
    c = {"name": "tripwire", "thresholds": THRESHOLDS["tripwire"], "floor": floor,
         "baseline": {k: v for k, v in sides["baseline"].items() if k != "error"},
         "candidate": {k: v for k, v in sides["candidate"].items() if k != "error"},
         "error": errs or None}
    c["equivalent"], c["baseline_ok"], c["inconclusive"] = eval_tripwire(c)
    return c


def eval_tripwire(c) -> tuple[bool, bool, bool]:
    floor = c["floor"]
    b, k = c["baseline"].get("mrr10"), c["candidate"].get("mrr10")
    err = c.get("error")
    baseline_ok = bool(_finite(b) and b >= floor and not (err or {}).get("baseline"))
    equivalent = bool(not err and _finite(k) and k >= floor)
    return equivalent, baseline_ok, not baseline_ok


def _fmt(x) -> str:
    return "n/a" if x is None else f"{x:.4g}"


def reproduces_ci(cand_mrr, cand_misses, floor) -> bool:
    return bool(_finite(cand_mrr) and cand_misses is not None and cand_mrr < floor
                and abs(cand_mrr - PRIOR_EVIDENCE["mrr10"]) <= REPRODUCE_MRR_TOLERANCE
                and abs(cand_misses - PRIOR_EVIDENCE["queries_missed"]) <= REPRODUCE_MISS_TOLERANCE)


REPRODUCES_RULE = (f"local candidate MRR@10 < floor and within {REPRODUCE_MRR_TOLERANCE} of CI's "
                   f"{PRIOR_EVIDENCE['mrr10']} and misses within {REPRODUCE_MISS_TOLERANCE} of CI's "
                   f"{PRIOR_EVIDENCE['queries_missed']}")


def decide(comps: dict) -> tuple[str, str, bool]:
    """(verdict, one-line reason, inconclusive) from the four comparisons."""
    failed = [n for n in COMPARISONS if comps[n]["equivalent"] is not True]
    incon = bool(comps["tripwire"]["inconclusive"])
    if not failed and not incon:
        base = comps["tripwire"]["baseline"]["mrr10"]
        return "merge", (f"all four comparisons equivalent; baseline tripwire MRR@10 {_fmt(base)} "
                         f">= floor {_fmt(comps['tripwire']['floor'])}"), False
    parts = []
    if failed:
        trip = comps["tripwire"]
        g = lambda n, k: comps[n].get(k)  # noqa: E731
        detail = {"embeddings": f"max_abs_diff {_fmt(g('embeddings', 'max_abs_diff'))}, min_cosine {_fmt(g('embeddings', 'min_cosine'))}",
                  "reranker": f"max_abs_score_diff {_fmt(g('reranker', 'max_abs_score_diff'))}",
                  "summaries": f"{g('summaries', 'n_differing')} differing",
                  "tripwire": f"candidate MRR@10 {_fmt((trip.get('candidate') or {}).get('mrr10'))} vs floor {_fmt(trip.get('floor'))}"}
        parts.append("not equivalent: " + ", ".join(
            f"{n} ({'load/run error' if comps[n]['error'] else detail[n]})" for n in failed))
    if incon:
        parts.append("inconclusive: the baseline tripwire is below the floor or did not run")
    return "close", "; ".join(parts), incon


def build_record(work: Path) -> dict:
    aps = {arm: ArmPaths(work, arm) for arm in ARMS}
    setups = {}
    for arm, ap in aps.items():
        if not ap.setup.exists() or not ap.tree_info.exists():
            raise SystemExit(f"{arm}: run setup first")
        setups[arm] = read_json(ap.setup)
    raws = {arm: {k: load_raw(aps[arm], k) for k in (*KINDS, "tripwire")} for arm in ARMS}
    missing = [f"{a}/{k}" for a in ARMS for k, (s, _d) in raws[a].items() if s == "missing" and setups[a].get("ok")]
    if missing:
        raise SystemExit("not run yet (run probe/tripwire first): " + ", ".join(missing))

    base_pp = (aps["baseline"].tree / "pyproject.toml").read_text(encoding="utf-8")
    cand_pp = (aps["candidate"].tree / "pyproject.toml").read_text(encoding="utf-8")
    pdiff = assert_one_line_diff(base_pp, cand_pp)
    infos = {arm: read_json(aps[arm].tree_info) for arm in ARMS}

    def inputs(kind):
        got, errs = {}, {}
        for arm in ARMS:
            state, data = raws[arm][kind]
            got[arm], err = _arm_input(arm, setups[arm], state, data)
            if err:
                errs[arm] = err
        return got, errs

    comps = {}
    for kind, fn in (("embeddings", cmp_embeddings), ("reranker", cmp_reranker), ("summaries", cmp_summaries)):
        got, errs = inputs(kind)
        comps[kind] = fn(got["baseline"], got["candidate"], errs)
    got, errs = inputs("tripwire")
    comps["tripwire"] = cmp_tripwire({arm: tripwire_side(raws[arm]["tripwire"][0], got[arm], errs.get(arm)) for arm in ARMS})
    trip_candidate = comps["tripwire"]["candidate"]
    trip_data = {arm: (raws[arm]["tripwire"][1] if raws[arm]["tripwire"][0] == "ok" else None) for arm in ARMS}

    verdict, reason, incon = decide(comps)
    arms_out = {}
    for arm in ARMS:
        s = setups[arm]
        probes = {}
        for kind in KINDS:
            state, data = raws[arm][kind]
            if state == "ok":
                probes[kind] = {"ok": True, "seconds": data.get("seconds"), "env": data.get("env"),
                                "device": data.get("device"), "dtype": data.get("dtype"),
                                "model_id": data.get("model_id"), "cuda_available": data.get("cuda_available"),
                                "versions_seen": data.get("versions_seen"),
                                "modules_in_arm_tree": {k: v["in_arm_tree"] for k, v in data["modules"].items()},
                                "probe_set_sha256": data.get("probe_set_sha256")}
            else:
                probes[kind] = {"ok": False, "error": data}
        tw = trip_data[arm]
        arms_out[arm] = {
            "pyproject_pin": EXPECTED_VERSIONS[arm]["transformers"],
            "install_ok": bool(s.get("ok")), "install_error": None if s.get("ok") else tail(f"{s.get('stage')}: {s.get('error')}"),
            "python_version": s.get("python_version"), "versions": s.get("versions"),
            "key_packages": s.get("key_packages"), "freeze": s.get("freeze"),
            "tree": infos[arm], "probes": probes,
            "tripwire_run": None if tw is None else {k: tw[k] for k in (
                "exit_code", "seconds", "env", "command", "corpus_sha", "index_counts")},
        }
    frz = {arm: parse_freeze(arms_out[arm]["freeze"] or []) for arm in ARMS}
    fdiff = freeze_diff(frz["baseline"], frz["candidate"])
    rec = {
        "schema": "dep-pair-gate/1",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "subject": {"pr": 112, "package": "transformers", "from": "4.57.6", "to": "5.10.1",
                    "base_commit": BASE_COMMIT,
                    "baseline": "master c1dbe85 pyproject.toml, unchanged",
                    "candidate": "the same file with only the transformers pin changed"},
        "method": {"probe_set_id": PROBE_SET_ID, "probe_set_sha256": PROBE_SET_SHA256,
                   "probe_sizes": {"embedding_documents": len(EMBED_DOCS), "embedding_queries": len(EMBED_QUERIES),
                                   "reranker_pairs": len(RERANK_PAIRS), "summary_chunks": len(SUMMARY_CHUNKS)},
                   "env": dict(MODEL_ENV), "thresholds": THRESHOLDS, "work_dir": "%TEMP%\\dep_gate\\<arm>",
                   "torch_index": TORCH_INDEX},
        "pyproject_diff": pdiff,
        "tree_digest_equal": infos["baseline"]["tree_digest"] == infos["candidate"]["tree_digest"],
        "arms": arms_out,
        "freeze_diff": fdiff,
        "comparisons": comps,
        "prior_evidence": dict(PRIOR_EVIDENCE),
        "reproduces_ci": reproduces_ci(trip_candidate["mrr10"], trip_candidate["misses"], comps["tripwire"]["floor"]),
        "local_candidate_mrr10": trip_candidate["mrr10"],
        "local_candidate_misses": trip_candidate["misses"],
        "local_candidate_n": trip_candidate["n"],
        "reproduces_ci_rule": REPRODUCES_RULE,
        "inconclusive": incon,
        "verdict": verdict,
        "verdict_reason": reason,
    }
    return rec


def freeze_diff(a: dict, b: dict) -> list[dict]:
    out = []
    for name in sorted(set(a) | set(b)):
        if name == "code-indexer":
            continue
        if a.get(name) != b.get(name):
            out.append({"package": name, "baseline": a.get(name), "candidate": b.get(name),
                        "kind": "intended" if name == "transformers" else "transitive"})
    return out


def cmd_compare(args) -> int:
    rec = build_record(work_root(args))
    out = Path(args.out)
    write_json(out, rec)
    print(f"wrote {out}")
    for n in COMPARISONS:
        print(f"  {n}: equivalent={rec['comparisons'][n]['equivalent']}")
    print(f"  reproduces_ci={rec['reproduces_ci']} (local candidate MRR@10 {rec['local_candidate_mrr10']}, "
          f"misses {rec['local_candidate_misses']})")
    print(f"verdict: {rec['verdict']}: {rec['verdict_reason']}")
    problems = check_record(rec)
    if problems:
        print("the record fails its own check:\n  " + "\n  ".join(problems))
        return 1
    return 0


def cmd_verify_raw(args) -> int:
    given = read_json(Path(args.record))
    fresh = build_record(work_root(args))
    for rec in (given, fresh):
        rec.pop("generated_at", None)
    if given == fresh:
        print("verify-raw: the record matches the raw files under the work dir")
        return 0
    diffs = []

    def walk(a, b, path):
        if isinstance(a, dict) and isinstance(b, dict):
            for k in sorted(set(a) | set(b)):
                walk(a.get(k), b.get(k), f"{path}.{k}")
        elif a != b:
            diffs.append(f"{path}: record={str(a)[:80]!r} raw={str(b)[:80]!r}")
    walk(given, fresh, "$")
    print("verify-raw: the record differs from the raw files:\n  " + "\n  ".join(diffs[:30]))
    return 1


# ---------------------------------------------------------------------------
# --check: JSON only
# ---------------------------------------------------------------------------

def check_record(rec: dict) -> list[str]:
    """Problems found in a record (empty list = complete and its verdict follows from its numbers)."""
    P: list[str] = []

    def need(obj, key, where, kind=None):
        if not isinstance(obj, dict) or key not in obj:
            P.append(f"missing {where}.{key}")
            return None
        v = obj[key]
        if kind is bool and not isinstance(v, bool):
            P.append(f"{where}.{key} must be a boolean, got {v!r}")
        return v

    if not isinstance(rec, dict):
        return ["the record is not a JSON object"]
    if rec.get("schema") != "dep-pair-gate/1":
        P.append("schema is not dep-pair-gate/1")
    subj = rec.get("subject", {})
    if subj.get("base_commit") != BASE_COMMIT:
        P.append("subject.base_commit is not c1dbe85")
    if subj.get("pr") != 112 or subj.get("from") != "4.57.6" or subj.get("to") != "5.10.1":
        P.append("subject is not PR 112 transformers 4.57.6 -> 5.10.1")

    # method: offline, CPU, thresholds
    method = rec.get("method", {})
    for k, v in MODEL_ENV.items():
        if (method.get("env") or {}).get(k) != v:
            P.append(f"method.env.{k} is not {v!r}")
    if method.get("thresholds") != THRESHOLDS:
        P.append("method.thresholds are not the contract's thresholds")

    # the arms differ in exactly one pyproject line, the transformers pin
    pd = rec.get("pyproject_diff")
    if not (isinstance(pd, list) and len(pd) == 1 and PIN_OLD in (pd[0].get("baseline") or "")
            and (pd[0].get("baseline") or "").replace(PIN_OLD, PIN_NEW) == pd[0].get("candidate")):
        P.append("pyproject_diff is not exactly the one transformers pin line")
    if rec.get("tree_digest_equal") is not True:
        P.append("the two arm trees are not identical apart from pyproject.toml")

    arms = rec.get("arms", {})
    installed = {}
    for arm in ARMS:
        a = arms.get(arm)
        if not isinstance(a, dict):
            P.append(f"missing arms.{arm}")
            continue
        installed[arm] = a.get("install_ok") is True
        if a.get("install_ok") is True:
            v = a.get("versions") or {}
            if not a.get("python_version"):
                P.append(f"arms.{arm}.python_version is empty")
            for pkg in ("transformers", "sentence-transformers", "torch"):
                if not v.get(pkg):
                    P.append(f"arms.{arm}.versions.{pkg} is empty")
            for pkg, want in EXPECTED_VERSIONS[arm].items():
                if v.get(pkg) != want:
                    P.append(f"arms.{arm}.versions.{pkg} is {v.get(pkg)!r}, expected {want!r}")
            if not isinstance(a.get("freeze"), list) or not a["freeze"]:
                P.append(f"arms.{arm}.freeze is empty")
            for kind, p in (a.get("probes") or {}).items():
                if p.get("ok") is True:
                    for k, want in MODEL_ENV.items():
                        if (p.get("env") or {}).get(k) != want:
                            P.append(f"arms.{arm}.probes.{kind}.env.{k} is not {want!r}")
                    if p.get("cuda_available") is not False:
                        P.append(f"arms.{arm}.probes.{kind} ran with CUDA available")
                    if p.get("device") != "cpu":
                        P.append(f"arms.{arm}.probes.{kind}.device is {p.get('device')!r}, not cpu")
                    seen = p.get("versions_seen") or {}
                    for pkg in ("transformers", "sentence-transformers", "torch"):
                        if seen.get(pkg) != v.get(pkg):
                            P.append(f"arms.{arm}.probes.{kind} saw {pkg} {seen.get(pkg)!r}, venv has {v.get(pkg)!r}")
                    if not all((p.get("modules_in_arm_tree") or {}).values()):
                        P.append(f"arms.{arm}.probes.{kind} loaded repo modules from outside its arm tree")
                    if p.get("probe_set_sha256") != PROBE_SET_SHA256:
                        P.append(f"arms.{arm}.probes.{kind} ran a different probe set")
            tw = a.get("tripwire_run")
            if tw is not None:
                for k, want in MODEL_ENV.items():
                    if (tw.get("env") or {}).get(k) != want:
                        P.append(f"arms.{arm}.tripwire_run.env.{k} is not {want!r}")
        elif not a.get("install_error"):
            P.append(f"arms.{arm}: install failed but install_error is empty")
    if all(installed.get(a) for a in ARMS):
        va, vb = arms["baseline"]["versions"], arms["candidate"]["versions"]
        if va["torch"] != vb["torch"]:
            P.append(f"torch differs between the arms ({va['torch']} vs {vb['torch']})")
        if va["sentence-transformers"] != vb["sentence-transformers"]:
            P.append("sentence-transformers differs between the arms")
        fa, fb = (parse_freeze(arms[a]["freeze"]) for a in ARMS)
        if freeze_diff(fa, fb) != rec.get("freeze_diff"):
            P.append("freeze_diff does not match the two freezes")
        if not any(d.get("package") == "transformers" for d in rec.get("freeze_diff", [])):
            P.append("freeze_diff does not list transformers")

    # the four comparisons
    comps = rec.get("comparisons", {})
    for name in COMPARISONS:
        c = comps.get(name)
        if not isinstance(c, dict):
            P.append(f"missing comparisons.{name}")
            continue
        eq = need(c, "equivalent", f"comparisons.{name}", bool)
        if name == "embeddings":
            for k in ("max_abs_diff", "min_cosine"):
                need(c, k, "comparisons.embeddings")
            exp = eval_embeddings({**c, "thresholds": THRESHOLDS["embeddings"], "error": c.get("error")}) if "max_abs_diff" in c and "min_cosine" in c else None
        elif name == "reranker":
            need(c, "max_abs_score_diff", "comparisons.reranker")
            exp = eval_reranker({**c, "thresholds": THRESHOLDS["reranker"], "error": c.get("error")}) if "max_abs_score_diff" in c else None
        elif name == "summaries":
            for k in ("identical", "n_differing", "n"):
                need(c, k, "comparisons.summaries")
            exp = eval_summaries({**c, "error": c.get("error")}) if all(k in c for k in ("identical", "n_differing", "n")) else None
        else:
            for k in ("baseline", "candidate", "floor", "inconclusive", "baseline_ok"):
                need(c, k, "comparisons.tripwire")
            exp = None
            if all(k in c for k in ("baseline", "candidate", "floor")):
                if c["floor"] != THRESHOLDS["tripwire"]["mrr10_floor"]:
                    P.append("comparisons.tripwire.floor is not 0.45")
                for arm in ARMS:
                    for k in ("mrr10", "n", "misses", "exit_code"):
                        need(c[arm], k, f"comparisons.tripwire.{arm}")
                e, bo, inc = eval_tripwire(c)
                exp = e
                if c.get("baseline_ok") is not bo or c.get("inconclusive") is not inc:
                    P.append("comparisons.tripwire baseline_ok/inconclusive do not follow from its numbers")
        if isinstance(eq, bool) and exp is not None and eq != exp:
            P.append(f"comparisons.{name}.equivalent is {eq} but its numbers give {exp}")
        err = c.get("error")
        if eq is False and not err and name != "tripwire" and not _numbers_failed(name, c):
            P.append(f"comparisons.{name} is not equivalent but records no error text and passing numbers")
        if err is not None:
            if not isinstance(err, dict) or not any(isinstance(v, str) and v for v in err.values()):
                P.append(f"comparisons.{name}.error must map an arm to its error text")
            elif any(len(v) > ERROR_TAIL + 200 for v in err.values() if isinstance(v, str)):
                P.append(f"comparisons.{name}.error is longer than the last {ERROR_TAIL} characters")
            if eq is True:
                P.append(f"comparisons.{name} has an error but is marked equivalent")
        if name == "tripwire" and not all(installed.get(a) for a in ARMS) and eq is True:
            P.append("tripwire marked equivalent although an arm failed to install")
    if not all(installed.get(a) for a in ARMS):
        for name in COMPARISONS:
            if (comps.get(name) or {}).get("equivalent") is True:
                P.append(f"comparisons.{name} is equivalent although an arm failed to install")

    # prior evidence and whether the local run reproduces it
    pe = rec.get("prior_evidence")
    if pe != PRIOR_EVIDENCE:
        P.append(f"prior_evidence is not run 48329407357 (MRR@10 0.1053, floor 0.45, 19 of 24 missed): {pe}")
    for k in ("reproduces_ci", "local_candidate_mrr10", "local_candidate_misses"):
        if k not in rec:
            P.append(f"missing {k}")
    if isinstance(rec.get("reproduces_ci"), bool):
        trip = comps.get("tripwire") or {}
        cand = trip.get("candidate") or {}
        if rec.get("local_candidate_mrr10") != cand.get("mrr10") or rec.get("local_candidate_misses") != cand.get("misses"):
            P.append("local_candidate_* does not match comparisons.tripwire.candidate")
        if rec["reproduces_ci"] != reproduces_ci(cand.get("mrr10"), cand.get("misses"), trip.get("floor", 0.45)):
            P.append("reproduces_ci does not follow from the local candidate's numbers")
    elif "reproduces_ci" in rec:
        P.append("reproduces_ci must be true or false")

    # the verdict follows from the comparisons
    if all(isinstance(comps.get(n), dict) and isinstance(comps[n].get("equivalent"), bool) for n in COMPARISONS) \
            and isinstance(comps["tripwire"].get("inconclusive"), bool):
        verdict, reason, incon = decide(comps)
        if rec.get("verdict") != verdict:
            P.append(f"verdict is {rec.get('verdict')!r} but the comparisons give {verdict!r}")
        if rec.get("verdict_reason") != reason:
            P.append("verdict_reason does not match the comparisons")
        if rec.get("inconclusive") is not incon:
            P.append("inconclusive does not follow from the tripwire comparison")
    if rec.get("verdict") not in ("merge", "close"):
        P.append("verdict must be 'merge' or 'close'")
    return P


def _numbers_failed(name: str, c: dict) -> bool:
    """True if a comparison with no error text fails on its numbers (so no error is needed)."""
    t = THRESHOLDS
    if name == "embeddings":
        return not eval_embeddings({**c, "thresholds": t["embeddings"], "error": None})
    if name == "reranker":
        return not eval_reranker({**c, "thresholds": t["reranker"], "error": None})
    return not eval_summaries({**c, "error": None})


def cmd_check(path: str) -> int:
    try:
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"check FAILED: cannot read {path}: {exc}")
        return 1
    try:
        problems = check_record(rec)
    except (KeyError, TypeError, AttributeError, IndexError, ValueError) as exc:
        problems = [f"the record is malformed ({type(exc).__name__}: {exc})"]
    if problems:
        print(f"check FAILED ({len(problems)} problem(s)):")
        for p in problems:
            print(f"  - {p}")
        return 1
    comps = rec["comparisons"]
    print(f"check OK: verdict {rec['verdict']!r} follows from the four comparisons "
          + ", ".join(f"{n}={comps[n]['equivalent']}" for n in COMPARISONS))
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", metavar="RECORD", help="check a record's completeness and verdict (reads only the JSON)")
    ap.add_argument("--work", help="work dir (default %%TEMP%%\\dep_gate)")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("setup", help="build the per-arm trees and venvs")
    p.add_argument("--arm", choices=(*ARMS, "both"), default="both")
    p.add_argument("--python", help="base interpreter for the venvs (default: this one)")
    p = sub.add_parser("warm", help="download the two uncached models (the only online step)")
    p = sub.add_parser("probe", help="run the model probes in an arm's venv, offline on the CPU")
    p.add_argument("--arm", choices=(*ARMS, "both"), default="both")
    p.add_argument("--kind", choices=(*KINDS, "all"), default="all")
    p.add_argument("--retry", action="store_true", help="run again a probe that failed earlier")
    p.add_argument("--summ-dtype", choices=("float16", "float32"),
                   help="summarizer dtype (default: IsolatedChunkSummarizer's shipped default)")
    p = sub.add_parser("tripwire", help="run tools/real_repo_tripwire.py in an arm's tree")
    p.add_argument("--arm", choices=(*ARMS, "both"), default="both")
    p.add_argument("--retry", action="store_true")
    p = sub.add_parser("compare", help="compare the arms and write the record")
    p.add_argument("--out", default=str(DEFAULT_RECORD))
    p = sub.add_parser("verify-raw", help="recompute a record from the raw files and diff it")
    p.add_argument("record")
    p = sub.add_parser("_worker")  # internal: runs inside an arm's venv
    p.add_argument("what", choices=("probe", "warm"))
    p.add_argument("--kind")
    p.add_argument("--out")
    p.add_argument("--dtype")

    args = ap.parse_args()
    if args.check:
        return cmd_check(args.check)
    if args.cmd == "setup":
        return cmd_setup(args)
    if args.cmd == "warm":
        return cmd_warm(args)
    if args.cmd == "probe":
        return cmd_probe(args)
    if args.cmd == "tripwire":
        return cmd_tripwire(args)
    if args.cmd == "compare":
        return cmd_compare(args)
    if args.cmd == "verify-raw":
        return cmd_verify_raw(args)
    if args.cmd == "_worker":
        return worker_warm(args) if args.what == "warm" else worker_probe(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
