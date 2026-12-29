"""Replay a blast-radius case at one commit on a throwaway clone (ADR-067).

Clones --source into a new temp folder (no checkout, no hardlinks), asks
`analyze_blast_radius` for the symbol's radius at --commit, runs the JSON program over
--range, and checks that --expect-caller is a verified caller in both. An importer, an
unverified caller or a semantic match does not count. --source is only read.

Give commits as IDs: in the clone, a branch of --source is named origin/<branch>.

    python tools/commit_radius_replay.py --source ../app --commit 1a2b3c4d \\
        --range 0f9e8d7c..1a2b3c4d --anchor src/a.ts --symbol save --expect-caller src/b.ts::run

Exit status: 0 both show the caller, 1 one of them does not, 2 the replay could not run.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))


def tool_callers(answer: str) -> list[str]:
    """The verified call-graph callers in an `analyze_blast_radius` answer at a commit."""
    parts = answer.split("\n2. CALL-GRAPH CALLERS", 1)
    if len(parts) < 2:
        return []
    section = parts[1].split("\n3. IMPORTERS", 1)[0]
    return [line[2:] for line in section.split("\n") if line.startswith("- ")]


def report_callers(report: dict, anchor: str, symbol: str) -> list[str]:
    """The verified callers the JSON program gives for ``anchor``'s ``symbol``."""
    from change_scan import last_part
    anchor = anchor.replace("\\", "/")
    return [caller["symbol"]
            for entry in report["symbols"]
            if entry["name"] == last_part(symbol)
            and (entry["file"] == anchor or entry["file"].endswith("/" + anchor))
            for caller in entry["callers"]]


def _remove_clone(folder: str) -> None:
    """Delete the folder this script made. git's pack files are read-only on Windows."""
    for parent, _, names in os.walk(folder):
        for name in names:
            try:
                os.chmod(os.path.join(parent, name), stat.S_IREAD | stat.S_IWRITE)
            except OSError:
                pass
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        print(f"could not remove {folder}: {exc}", file=sys.stderr)


def _run(command: list[str]) -> str:
    done = subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL,
                          encoding="utf-8", errors="replace")
    if done.returncode != 0:
        raise RuntimeError(f"{' '.join(command[:3])} ... failed ({done.returncode}): "
                           f"{done.stderr.strip()[-2000:]}")
    return done.stdout


def replay(args: argparse.Namespace, folder: str) -> int:
    import config
    import MCPServer

    clone = os.path.join(folder, "clone")
    start = time.perf_counter()
    _run(["git", "clone", "--quiet", "--no-hardlinks", "--no-checkout",
          os.path.abspath(args.source), clone])
    print(f"clone: {time.perf_counter() - start:.1f} s", flush=True)

    start = time.perf_counter()
    with config.bind_root(clone):
        answer = MCPServer.analyze_blast_radius(args.anchor, args.symbol, ref=args.commit)
    seconds = time.perf_counter() - start
    print(answer)
    print(f"\ncommit {args.commit}: {seconds:.1f} s for analyze_blast_radius, parse included",
          flush=True)

    start = time.perf_counter()
    report = json.loads(_run([sys.executable, str(SRC / "commit_radius.py"),
                              "--repo", clone, args.range]))
    print(f"range {args.range}: {time.perf_counter() - start:.1f} s for the JSON program; "
          f"{len(report['symbols'])} changed symbols, {report['graph']['files']} files, "
          f"{len(report['parse_failures'])} parse failures")

    found = {"analyze_blast_radius": tool_callers(answer),
             "the JSON program": report_callers(report, args.anchor, args.symbol)}
    for where, callers in found.items():
        print(f"verified callers of {args.symbol} per {where}: {', '.join(callers) or 'none'}")
    missing = [where for where, callers in found.items() if args.expect_caller not in callers]
    if missing:
        print(f"FAIL: {args.expect_caller} is not a verified caller per {' or '.join(missing)}")
        return 1
    print(f"PASS: {args.expect_caller} is a verified caller per both")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", required=True, help="the repo to clone; only read")
    parser.add_argument("--commit", required=True, help="the commit analyze_blast_radius reads")
    parser.add_argument("--range", required=True, help="the range the JSON program reports")
    parser.add_argument("--anchor", required=True, help="the file that defines the symbol")
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--expect-caller", required=True, help="<file>::<name>")
    args = parser.parse_args(argv)
    # the answer can hold characters the console's own encoding lacks
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    folder = tempfile.mkdtemp(prefix="commit-radius-replay-")
    try:
        return replay(args, folder)
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"commit_radius_replay: {exc}", file=sys.stderr)
        return 2
    finally:
        _remove_clone(folder)


if __name__ == "__main__":
    sys.exit(main())
