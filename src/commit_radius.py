"""commit_radius.py — a commit range's changed symbols, their callers and importers, as JSON.

ADR-067 §3. No MCP client, no server, no index and no model: the range's end commit is parsed
from git objects (`commit_graph`). Installed as ``code-indexer-radius``; from a checkout,
``python src/commit_radius.py --repo <path> A..B``.
"""
from __future__ import annotations

import blas_threads  # noqa: F401 — B-062: before anything imports numpy or faiss
import argparse
import contextlib
import json
import sys

from change_scan import DIFF_ARGS, check_ref_shape, diff_hunks, touched
from commit_graph import open_commit_graph, repo_top, resolve_commit
from source import _git as git_output

_HELP = """\
range:
  X        the commit X, compared with its first parent
  A..B     A compared with B directly
  A...B    B compared with its merge base with A
  An empty side of A..B or A...B means HEAD.

The end commit (X or B) is parsed from git objects; nothing is checked out or embedded, so
there are no semantic matches. The graph is kept in <git common dir>/code-index-commits/<sha>/
(the 5 most recently used). The first run for a commit parses the whole repo.

Output is one JSON object on stdout; progress goes to stderr.
  repo                  top folder of the checkout
  range                 the range as given
  base                  full SHA compared from (git's empty tree for a root commit)
  commit                full SHA compared to, whose code the answer describes
  semantic_matches      always "not covered"
  graph.files           files parsed
  graph.seconds         seconds spent parsing, or opening the stored graph
  graph.reused          true when a stored graph was used
  symbols[]             every symbol whose own lines the range changed or added
    .symbol             fully qualified name, <file>::<name>
    .name               bare name
    .kind               function, method, class, ...
    .file               repo-relative path
    .file_status        modified, added or renamed
    .start_line         first line at `commit`
    .end_line           last line at `commit`
    .callers[]          direct callers through resolved calls: {symbol, file}
    .unverified_callers[]  callers reached only through candidate edges: {symbol, file}
    .importers[]        files that import .file
  deleted[]             paths deleted in the range
  unindexed[]           changed paths the parser does not cover (ignored, not a parsed
                        language, or failed to parse)
  no_symbols[]          changed, parsed paths where no symbol's own lines changed
  parse_failures[]      {file, error}: files anywhere in the commit that failed to parse, so
                        their symbols, calls and imports are missing from this answer

Symbols deleted within the range are not listed: they do not exist at `commit`.
Exit status: 0 on success, 2 on a bad ref, outside git, or when git fails.
"""


def _parent_of(repo: str, sha: str) -> str:
    """``sha``'s first parent, or git's empty tree for a root commit."""
    header = git_output(repo, "cat-file", "commit", sha).decode("utf-8", "replace").split("\n\n")[0]
    parents = [line[len("parent "):] for line in header.split("\n") if line.startswith("parent ")]
    if not parents:
        return git_output(repo, "hash-object", "-t", "tree", "--stdin").decode().strip()
    try:
        return resolve_commit(repo, parents[0])
    except ValueError as exc:
        raise ValueError(f"the first parent of {sha[:10]} is not in this clone "
                         "(a shallow clone? fetch more history)") from exc


def resolve_range(repo: str, rev_range: str) -> tuple[str, str]:
    """``(base, commit)`` full SHAs for ``X``, ``A..B`` or ``A...B``."""
    text = check_ref_shape(rev_range)
    for dots in ("...", ".."):
        if dots in text:
            left, right = (resolve_commit(repo, side or "HEAD") for side in text.split(dots, 1))
            if dots == "...":
                left = git_output(repo, "merge-base", left, right).decode().strip()
            return left, right
    commit = resolve_commit(repo, text)
    return _parent_of(repo, commit), commit


def _changed_files(repo: str, base: str, commit: str) -> list[tuple[str, str, str]]:
    """``(status letter, old path, new path)`` for every file the diff touches, binary and
    mode-only changes included, which a patch's ``+++`` lines leave out."""
    fields = git_output(repo, "diff", "--name-status", "-z", "-M", "--no-ext-diff",
                        base, commit, "--").decode("utf-8", "replace").split("\0")
    out, i = [], 0
    while i < len(fields) - 1:
        status = fields[i][:1]
        paths = 2 if status in ("R", "C") else 1
        out.append((status, fields[i + 1], fields[i + paths]))
        i += 1 + paths
    return out


def _caller_rows(nodes) -> list[dict]:
    return [{"symbol": n.fqn, "file": n.file_path or n.fqn.split("::", 1)[0]} for n in nodes]


def build_report(repo_path: str, rev_range: str) -> dict:
    """The JSON object `--help` documents."""
    repo = repo_top(repo_path)
    base, commit = resolve_range(repo, rev_range)
    files = _changed_files(repo, base, commit)
    patch = git_output(repo, *DIFF_ARGS, base, commit, "--").decode("utf-8", "replace")
    # git ends a header path that holds a space with a tab
    hunks = {f["new"].rstrip("\t"): f for f in diff_hunks(patch) if f["new"]}

    symbols, deleted, unindexed, no_symbols = [], [], [], []
    with open_commit_graph(repo, commit) as graph:
        for letter, old, path in files:
            if letter == "D":
                deleted.append(old)
                continue
            if graph.db.get_file_record(path) is None:
                unindexed.append(path)
                continue
            locs = graph.db.get_file_symbol_locations(path)
            if letter not in ("A", "C"):
                hunk = hunks.get(path, {"ranges": [], "points": []})
                locs = touched(locs, hunk["ranges"], hunk["points"])
            if not locs:
                no_symbols.append(path)
                continue
            importers = graph.importers(path)
            status = {"A": "added", "C": "added", "R": "renamed"}.get(letter, "modified")
            for loc in locs:
                verified, unverified = graph.callers(loc["fqn"])
                symbols.append({
                    "symbol": loc["fqn"], "name": loc["name"], "kind": loc["kind"],
                    "file": path, "file_status": status,
                    "start_line": loc["start_line"], "end_line": loc["end_line"],
                    "callers": _caller_rows(verified),
                    "unverified_callers": _caller_rows(unverified),
                    "importers": importers,
                })
        return {
            "repo": repo, "range": rev_range, "base": base, "commit": commit,
            "semantic_matches": "not covered",
            "graph": {"files": graph.files, "seconds": round(graph.seconds, 2),
                      "reused": not graph.built},
            "symbols": symbols, "deleted": deleted, "unindexed": unindexed,
            "no_symbols": no_symbols, "parse_failures": graph.failed,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="code-indexer-radius", epilog=_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Print, as JSON, the symbols a commit range changed with their callers "
                    "and importers.")
    parser.add_argument("range", help="X, A..B or A...B (see below)")
    parser.add_argument("--repo", default=".", help="a folder in the git checkout (default: .)")
    args = parser.parse_args(argv)
    try:
        with contextlib.redirect_stdout(sys.stderr):      # stdout carries the JSON only
            report = build_report(args.repo, args.range)
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"code-indexer-radius: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
