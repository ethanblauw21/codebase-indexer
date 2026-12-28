"""change_scan.py — reading a ref, a diff, a specifier or a symbol name (ADR-067).

Shared by the MCP tools, which answer from the shared index, and by the per-commit graph
and its JSON program, which must not import ``MCPServer``. Standard library only.
"""
from __future__ import annotations

import re

_UNSAFE_REF_RE = re.compile(r"[\s\x00-\x1f\x7f]")


def check_ref_shape(ref: str) -> str:
    """``ref`` stripped; refuses an empty, option-like or malformed one before git sees it."""
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("ref is required: a branch, tag or commit such as 'main'")
    if ref.startswith("-") or _UNSAFE_REF_RE.search(ref) or len(ref) > 256:
        raise ValueError(f"ref {ref!r} is not a git ref (refs cannot start with '-' or "
                         "contain whitespace or control characters)")
    return ref


# ---------------------------------------------------------------------------
# Module specifiers (B-037)
# ---------------------------------------------------------------------------

# A quoted module specifier after `from`, `import`, `require(` or `import(`: the forms
# the JS/TS adapter does not turn into IMPORTS edges (it records `import ... from` only).
# Negated classes keep one match inside one string on one line. The pattern it replaces,
# `(import|require).*?['"].*?NAME.*?['"]` with DOTALL, backtracked across the whole file
# whenever a file did not import NAME: ~20 s for a 150K-char file, 10-20 min per call.
SPECIFIER_RE = re.compile(r"""\b(?:from|import|require)\s*\(?\s*(['"])([^'"\r\n]+)\1""")


# ---------------------------------------------------------------------------
# Symbol names
# ---------------------------------------------------------------------------

def last_part(name: str) -> str:
    """``method`` for ``Class.method``, ``Class::method`` or ``method()``."""
    parts = [p for p in re.split(r"::|\.|#", name.strip().removesuffix("()")) if p]
    return parts[-1] if parts else name.strip()


def name_in_text(name: str, text: str) -> bool:
    """Whether ``text`` holds ``name``'s last part as a whole identifier."""
    return re.search(rf"(?<![\w$]){re.escape(last_part(name))}(?![\w$])", text) is not None


# ---------------------------------------------------------------------------
# Diffs (ADR-050)
# ---------------------------------------------------------------------------

# `git diff` in the shape diff_hunks reads.
DIFF_ARGS = ("-c", "core.quotePath=false", "diff", "-U0", "--no-color", "--no-ext-diff",
             "--no-textconv", "--no-prefix", "--relative", "-M")


def diff_hunks(diff: str) -> list[dict]:
    """Per file of a ``git diff -U0``: its old and new paths, status and new-side changes.

    ``ranges`` are new-side line ranges added or changed; ``points`` are new-side lines
    after which old lines were only deleted. Header lines are read only before a file's
    first hunk, so a deleted line that starts with ``--`` is not mistaken for one.
    """
    files: list[dict] = []
    cur: dict | None = None
    in_header = False
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            cur = {"old": None, "new": None, "status": "modified", "ranges": [], "points": []}
            files.append(cur)
            in_header = True
            continue
        if cur is None:
            continue
        if in_header and not line.startswith("@@"):
            if line.startswith("new file mode"):
                cur["status"] = "added"
            elif line.startswith("deleted file mode"):
                cur["status"] = "deleted"
            elif line.startswith("rename from "):
                cur["status"], cur["old"] = "renamed", line[len("rename from "):]
            elif line.startswith("rename to "):
                cur["new"] = line[len("rename to "):]
            elif line.startswith("--- "):
                cur["old"] = None if line[4:] == "/dev/null" else line[4:]
            elif line.startswith("+++ "):
                cur["new"] = None if line[4:] == "/dev/null" else line[4:]
            continue
        m = hunk_re.match(line)
        if m:
            in_header = False
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            if count:
                cur["ranges"].append((start, start + count - 1))
            else:
                cur["points"].append(start)
    return files


def touched(locs: list[dict], ranges: list[tuple[int, int]], points: list[int]) -> list[dict]:
    """The symbols a change falls in: in a symbol's own lines, not only a nested one's.

    A one-line edit in a method reports the method, not also its class. A pure deletion
    counts only strictly inside a symbol (``start <= after < end``).
    """
    hit = []
    for i, loc in enumerate(locs):
        s, e = loc["start_line"], loc["end_line"]
        if not (any(a <= e and b >= s for a, b in ranges) or any(s <= p < e for p in points)):
            continue
        kids = [(k["start_line"], k["end_line"]) for j, k in enumerate(locs)
                if j != i and s <= k["start_line"] and k["end_line"] <= e
                and (k["start_line"], k["end_line"]) != (s, e)]

        def own(n: int) -> bool:
            return not any(a <= n <= b for a, b in kids)

        if any(own(n) for a, b in ranges for n in range(max(a, s), min(b, e) + 1)) or \
                any(s <= p < e and not any(a <= p < b for a, b in kids) for p in points):
            hit.append(loc)
    return hit
