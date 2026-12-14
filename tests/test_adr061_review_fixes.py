"""ADR-061 review fixes (`/code-review high` on PR #106).

1. A spawned `ProcessPoolExecutor` child re-runs the main script under the name `__mp_main__`
   (Windows, and macOS, always use spawn; Linux when asked). `src/MCPServer.py` handled only
   `__main__` at the top, so the child loaded the whole file, and the bottom `_order_tools()`
   raised `KeyError: 'semantic_code_search'`. The summarizer pool then died with
   `BrokenProcessPool` and empty summaries were written, whenever the server ran as
   `python src/MCPServer.py`.
2. `pyproject.toml` `py-modules` must list every top-level `src/*.py` module: an installed
   `code-indexer-serve` imports `blas_threads`, `config`, `redact` and more at load.
"""
import os
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

# What the driver runs inside the script-run server. `main` is replaced, so no server starts;
# the process is still `python <driver>` -> runpy.run_path(src/MCPServer.py, "__main__"), so a
# spawn child sees sys.modules['__main__'].__file__ == src/MCPServer.py and re-runs that file
# as `__mp_main__`, exactly as it does for `python src/MCPServer.py`.
_DRIVER = '''\
import multiprocessing
import os
import runpy
import sys
from concurrent.futures import ProcessPoolExecutor

SRC = {src!r}
sys.path.insert(0, SRC)
import MCPServer


def _pool_job_from_the_script_run_server():
    main_file = os.path.normcase(os.path.abspath(sys.modules["__main__"].__file__))
    print("MAIN_FILE=" + main_file, flush=True)
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as pool:
        child_pid = pool.submit(os.getpid).result(timeout={job_timeout})
    print("PARENT_PID=%d" % os.getpid(), flush=True)
    print("CHILD_PID=%d" % child_pid, flush=True)


MCPServer.main = _pool_job_from_the_script_run_server
if __name__ == "__main__":
    runpy.run_path(os.path.join(SRC, "MCPServer.py"), run_name="__main__")
'''


def test_script_run_server_can_start_a_spawn_pool_job(tmp_path):
    """The summarizer's pool, started from `python src/MCPServer.py`: a spawn child imports
    `MCPServer.py` as `__mp_main__` and must not build a second server or exit."""
    job_timeout = 90
    driver = tmp_path / "driver.py"
    driver.write_text(_DRIVER.format(src=str(SRC), job_timeout=job_timeout), encoding="utf-8")
    env = {**os.environ, "CODE_INDEXER_DEVICE": "cpu", "HF_HUB_OFFLINE": "1",
           "PYTHONIOENCODING": "utf-8"}
    try:
        done = subprocess.run([sys.executable, str(driver)], cwd=tmp_path, env=env,
                              capture_output=True, timeout=job_timeout + 60)
    except subprocess.TimeoutExpired as e:
        raise AssertionError(
            "the script-run server hung; stderr tail "
            f"{(e.stderr or b'').decode('utf-8', 'replace')[-2000:]!r}") from None
    out = done.stdout.decode("utf-8", "replace")
    err = done.stderr.decode("utf-8", "replace")
    assert done.returncode == 0, f"exit {done.returncode}; stdout {out[-1000:]!r}; stderr tail {err[-3000:]!r}"
    got = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    assert got.get("MAIN_FILE") == os.path.normcase(str(SRC / "MCPServer.py")), \
        f"__main__.__file__ is not src/MCPServer.py: {got.get('MAIN_FILE')!r}"
    assert got.get("CHILD_PID") and got["CHILD_PID"] != got.get("PARENT_PID"), \
        f"the pool job did not run in a child process: {got}"


def test_py_modules_lists_every_top_level_src_module():
    """A module left out of `py-modules` imports fine from a checkout (pythonpath = src) and
    fails with ModuleNotFoundError once installed."""
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    listed = cfg["tool"]["setuptools"]["py-modules"]
    on_disk = {p.stem for p in SRC.glob("*.py")}
    assert len(listed) == len(set(listed)), "py-modules lists a module twice"
    assert set(listed) == on_disk, (
        f"missing from py-modules: {sorted(on_disk - set(listed))}; "
        f"listed but not in src/: {sorted(set(listed) - on_disk)}")
    # packages.find (where = ["src"]) picks the tool modules up only if this is a package
    assert (SRC / "mcp_tools" / "__init__.py").is_file(), "src/mcp_tools is not a package"
    assert cfg["tool"]["setuptools"]["packages"]["find"]["where"] == ["src"]
