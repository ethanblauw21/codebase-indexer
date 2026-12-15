#!/usr/bin/env python3
"""Count how often Claude sessions called the codebase-indexer MCP tools (B-066 re-run).

Reads Claude Code transcripts, `<projects-dir>/*/*.jsonl`, read-only. It counts only content
items of type `tool_use` whose name starts with `mcp__codebase-indexer__`. For each one it keeps
exactly: the project folder name, the entry's `gitBranch`, the basename of its `cwd`, the session
file stem, the date, the tool name without the prefix, and `has_ref` (whether "ref" is a key of the
call's `input`). No other `input` value and no message text is read into a record, printed or
written, because a query can carry pasted code or a secret (B-067's open question).

Limits: only the top-level transcript files are read (`<dir>/*/*.jsonl`), so sub-agent transcripts
in deeper folders are not counted, and a resumed session that copied history into a new file counts
those calls twice.

Usage:
    python tools/index_usage_survey.py --since 2026-12-14T10:00 --until 2026-12-14T21:00
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, NamedTuple, Optional

TOOL_PREFIX = "mcp__codebase-indexer__"


class Call(NamedTuple):
    project: str
    branch: str
    cwd: str
    session: str
    date: str
    tool: str
    has_ref: bool


def default_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def parse_when(text: str) -> datetime:
    """Parse an ISO timestamp to an aware UTC datetime. No zone in the text means local time."""
    value = datetime.fromisoformat(text.strip())
    if value.tzinfo is None:
        value = value.astimezone()  # attach the local zone
    return value.astimezone(timezone.utc)


def _clean(value: object) -> str:
    """A metadata string on one line, or '' when the field is absent or not a string."""
    return " ".join(value.split()) if isinstance(value, str) else ""


def _basename(path: object) -> str:
    text = _clean(path)
    return re.split(r"[\\/]", text.rstrip("\\/"))[-1] if text else ""


def _entry_time(entry: dict) -> Optional[datetime]:
    raw = entry.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        return parse_when(raw)
    except ValueError:
        return None


def _calls_in_entry(entry: dict) -> Iterator[tuple[str, bool]]:
    """Yield (tool name without prefix, has_ref) for each codebase-indexer tool_use in an entry."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "tool_use":
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.startswith(TOOL_PREFIX):
            continue
        arguments = item.get("input")
        # Only the presence of the key is looked at; no value leaves this expression.
        yield name[len(TOOL_PREFIX):], isinstance(arguments, dict) and "ref" in arguments


class Survey:
    """The calls found, plus how many lines or files could not be read."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.bad_lines = 0
        self.unreadable_files = 0
        self.files = 0


def survey(
    projects_dir: Path,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
) -> Survey:
    """Scan `<projects_dir>/*/*.jsonl` for codebase-indexer calls in [since, until)."""
    result = Survey()
    for path in sorted(Path(projects_dir).glob("*/*.jsonl")):
        result.files += 1
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if TOOL_PREFIX not in line:
                        continue  # cheap filter: most lines can't hold a codebase-indexer call
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        result.bad_lines += 1
                        continue
                    if not isinstance(entry, dict):
                        result.bad_lines += 1
                        continue
                    when = _entry_time(entry)
                    if since is not None or until is not None:
                        if when is None:
                            continue
                        if since is not None and when < since:
                            continue
                        if until is not None and when >= until:
                            continue
                    for tool, has_ref in _calls_in_entry(entry):
                        result.calls.append(Call(
                            project=path.parent.name,
                            branch=_clean(entry.get("gitBranch")),
                            cwd=_basename(entry.get("cwd")),
                            session=path.stem,
                            date=when.date().isoformat() if when else "unknown",
                            tool=tool,
                            has_ref=has_ref,
                        ))
        except OSError:
            result.unreadable_files += 1
    return result


def format_report(result: Survey) -> list[str]:
    groups: dict[tuple[str, str, str, str], dict] = defaultdict(
        lambda: {"calls": 0, "with_ref": 0, "cwd": set(), "dates": set()}
    )
    for call in result.calls:
        group = groups[(call.project, call.branch, call.session, call.tool)]
        group["calls"] += 1
        group["with_ref"] += call.has_ref
        group["cwd"].add(call.cwd)
        group["dates"].add(call.date)
    lines = []
    for (project, branch, session, tool), group in sorted(groups.items()):
        lines.append(
            f"project={project} branch={branch or '-'} cwd={','.join(sorted(group['cwd'])) or '-'} "
            f"session={session} tool={tool} dates={','.join(sorted(group['dates']))} "
            f"calls={group['calls']} with_ref={group['with_ref']}"
        )
    total = len(result.calls)
    with_ref = sum(call.has_ref for call in result.calls)
    sessions = len({(call.project, call.session) for call in result.calls})
    if total == 0:
        lines.append("0 codebase-indexer tool calls matched")
    lines.append(
        f"TOTAL calls={total} with_ref={with_ref} sessions={sessions} files_scanned={result.files} "
        f"bad_lines={result.bad_lines} unreadable_files={result.unreadable_files}"
    )
    return lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Count codebase-indexer MCP tool calls in Claude Code transcripts. Counts only: the "
            "tool name and whether the call passed `ref`; no query or message text is printed."
        ),
    )
    parser.add_argument(
        "--projects-dir", type=Path, default=None,
        help="folder holding <project>/<session>.jsonl (default: ~/.claude/projects)",
    )
    parser.add_argument(
        "--since", default=None,
        help="ISO timestamp; count calls at or after it (no zone = local time, compared in UTC)",
    )
    parser.add_argument(
        "--until", default=None,
        help="ISO timestamp; count calls before it (no zone = local time, compared in UTC)",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        since = parse_when(args.since) if args.since else None
        until = parse_when(args.until) if args.until else None
    except ValueError as exc:
        parser.error(f"bad timestamp: {exc}")
    projects_dir = args.projects_dir if args.projects_dir is not None else default_projects_dir()
    if not Path(projects_dir).is_dir():
        print(f"projects dir not found: {projects_dir}", file=sys.stderr)
        return 2
    for line in format_report(survey(projects_dir, since, until)):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
