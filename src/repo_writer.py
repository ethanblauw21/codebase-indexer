"""repo_writer.py: a shared server's write path, one repo at a time (ADR-064 §4).

The shared server never changes its working directory, and the indexing code reads
``incremental_indexer.REPO_PATH`` and ``INDEX_DIR`` (set at import from the working directory),
starts a summarizer pool that re-reads the config from its own working directory, and calls git
without a ``cwd``. So a repo's write does not run in the server process: it runs here, in a hidden
child started with ``cwd=<repo root>``, which is the exact environment a stdio server's `reindex`
has today.

    python repo_writer.py incremental          the watchdog's run
    python repo_writer.py reindex [--full]     the `reindex` tool's run, without the in-memory reload

The child takes the repo's ``write.lock`` itself (so the server process must not hold it), exits
``BUSY`` if another process has it, and prints what the run printed. A ``reindex`` prints its
result after ``RESULT_MARK``.

The parent side, ``run_writer``, is standard library only.
"""
from __future__ import annotations

import os
import subprocess
import sys

BUSY = 75                       # EX_TEMPFAIL: another process holds write.lock
RESULT_MARK = "--- WRITER RESULT ---"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run_writer(root: str, args: list[str], timeout: float | None = None) -> tuple[int, str]:
    """Run one write for the repo at ``root`` in a hidden child. Returns ``(exit code, text)``.

    ``text`` is the run's result when it printed one, else everything it printed. The child's
    log goes to this process's stdout, which is the shared server's log.
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", os.path.abspath(__file__), *args],
        cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, creationflags=_NO_WINDOW, timeout=timeout,
    )
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    log, mark, result = text.rpartition(RESULT_MARK)
    if mark:
        if log.strip():
            print(log.strip(), flush=True)
        return proc.returncode, result.strip()
    return proc.returncode, text


def _main(argv: list[str]) -> int:
    import blas_threads  # noqa: F401 — B-062: before anything imports numpy or faiss
    from utf8_stdio import utf8_stdio
    utf8_stdio()
    from index_lock import WRITE_LOCK, IndexBusy, acquire, describe_holder, holder, try_acquire
    from incremental_indexer import INDEX_DIR, run_incremental

    mode = argv[0] if argv else ""
    if mode == "incremental":
        lock = try_acquire(INDEX_DIR, WRITE_LOCK, "watchdog")
        if lock is None:
            print(describe_holder(holder(INDEX_DIR, WRITE_LOCK) or {}))
            return BUSY
        with lock:
            run_incremental(interactive=False)      # ADR-026 §5: nobody is watching
        return 0
    if mode == "reindex":
        import MCPServer as srv
        changed_only = "--full" not in argv[1:]
        try:
            with acquire(INDEX_DIR, WRITE_LOCK, "reindex tool"):
                result = srv._reindex(changed_only, reload=False)
        except IndexBusy as exc:
            print(exc)
            return BUSY
        print(RESULT_MARK)
        print(result)
        return 0
    print(f"usage: repo_writer.py incremental | reindex [--full] (got {mode!r})", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
