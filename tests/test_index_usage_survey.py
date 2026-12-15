"""
tools/index_usage_survey.py re-runs the B-066 usage survey from Claude Code transcripts. It must
count only codebase-indexer tool calls, print nothing but counts and metadata (a query can carry
pasted code or a secret, B-067), and never read the real ~/.claude in a test.

Every run here goes through the committed fixtures in tests/fixtures/index_usage_survey/:
  C--proj-alpha/aaaa1111.jsonl  branch feature/x, cwd ...\\alpha-wt: 5 codebase-indexer calls (1 with ref)
                                and noise: other tools, a text mention, a malformed line, a bare array
  C--proj-beta/bbbb2222.jsonl   branch main (last call has no branch or cwd): 3 calls (1 with ref)
  C--proj-beta/bbbb3333.jsonl   a session with no calls
  C--proj-beta/subagents/...    nested, must not be read
  stray.jsonl                   directly in the projects dir, must not be read
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import index_usage_survey  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "index_usage_survey"
SENTINEL = "SECRET-SENTINEL-123"
REAL_DEFAULT = index_usage_survey.default_projects_dir  # only builds a Path; reads nothing


@pytest.fixture(autouse=True)
def never_use_the_real_projects_dir(monkeypatch):
    """(f) A test that forgets --projects-dir must fail, not read ~/.claude."""
    def refuse():
        raise AssertionError("tests must pass --projects-dir pointing at the fixtures")
    monkeypatch.setattr(index_usage_survey, "default_projects_dir", refuse)


def _run(capsys, *args: str) -> tuple[int, str, str]:
    code = index_usage_survey.main(["--projects-dir", str(FIXTURES), *args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _rows(out: str) -> list[dict[str, str]]:
    return [
        dict(token.split("=", 1) for token in line.split())
        for line in out.splitlines() if line.startswith("project=")
    ]


def _total(out: str) -> dict[str, str]:
    (line,) = [line for line in out.splitlines() if line.startswith("TOTAL ")]
    return dict(token.split("=", 1) for token in line.split()[1:])


# (a) calls with and without ref are counted

def test_counts_calls_with_and_without_ref_by_project_branch_session_tool(capsys):
    code, out, _ = _run(capsys)
    assert code == 0
    rows = {(r["project"], r["branch"], r["session"], r["tool"]): r for r in _rows(out)}
    assert rows[("C--proj-alpha", "feature/x", "aaaa1111", "semantic_code_search")]["calls"] == "2"
    assert rows[("C--proj-alpha", "feature/x", "aaaa1111", "semantic_code_search")]["with_ref"] == "1"
    assert rows[("C--proj-alpha", "feature/x", "aaaa1111", "find_symbol")]["with_ref"] == "0"
    assert rows[("C--proj-beta", "main", "bbbb2222", "semantic_code_search")]["with_ref"] == "1"
    assert rows[("C--proj-beta", "main", "bbbb2222", "find_symbol")]["calls"] == "1"
    total = _total(out)
    assert (total["calls"], total["with_ref"], total["sessions"]) == ("8", "2", "2")


def test_rows_carry_cwd_basename_and_dates_and_dash_for_missing_fields(capsys):
    _, out, _ = _run(capsys)
    rows = {(r["session"], r["tool"]): r for r in _rows(out)}
    assert rows[("aaaa1111", "semantic_code_search")]["cwd"] == "alpha-wt"  # from a Windows path
    assert rows[("aaaa1111", "semantic_code_search")]["dates"] == "2026-12-14"
    assert rows[("bbbb2222", "find_symbol")]["cwd"] == "beta"  # from a POSIX path
    assert rows[("bbbb2222", "semantic_code_search")]["cwd"] == "beta"  # trailing slash
    assert rows[("bbbb2222", "index_status")]["branch"] == "-"
    assert rows[("bbbb2222", "index_status")]["cwd"] == "-"
    assert rows[("aaaa1111", "index_status")]["dates"] == "unknown"  # no timestamp, no window


def test_tool_name_has_the_prefix_removed(capsys):
    _, out, _ = _run(capsys)
    assert "mcp__codebase-indexer__" not in out
    assert {r["tool"] for r in _rows(out)} == {
        "semantic_code_search", "find_symbol", "index_status", "reindex",
    }


def test_input_that_is_not_an_object_counts_as_no_ref():
    result = index_usage_survey.survey(FIXTURES)
    reindex = [c for c in result.calls if c.tool == "reindex"]
    assert len(reindex) == 1 and reindex[0].has_ref is False
    status = [c for c in result.calls if c.tool == "index_status" and c.session == "aaaa1111"]
    assert len(status) == 1 and status[0].has_ref is False  # no input key at all


# (b) other tools are ignored

def test_other_tools_and_other_servers_are_ignored():
    result = index_usage_survey.survey(FIXTURES)
    assert {c.tool for c in result.calls} == {
        "semantic_code_search", "find_symbol", "index_status", "reindex",
    }
    # alpha holds a Read call, an mcp__other__search call (both with ref), a tool_result and a text
    # item that name the prefix: none of them is a codebase-indexer tool_use.
    alpha = [c for c in result.calls if c.session == "aaaa1111"]
    assert len(alpha) == 5


# (c) the --since / --until window

def test_since_drops_earlier_calls_and_calls_without_a_timestamp(capsys):
    _, out, _ = _run(capsys, "--since", "2026-12-14T10:00:00Z")
    total = _total(out)
    assert (total["calls"], total["with_ref"]) == ("6", "2")  # alpha 3 + beta 3, not the 09:00 call
    assert "unknown" not in out


def test_until_is_exclusive_and_since_is_inclusive(capsys):
    _, out, _ = _run(capsys, "--since", "2026-12-14T11:00:00Z", "--until", "2026-12-14T11:00:01Z")
    total = _total(out)
    assert (total["calls"], total["with_ref"]) == ("1", "1")  # the 11:00:00 call, which has ref
    _, out, _ = _run(capsys, "--since", "2026-12-14T11:00:01Z", "--until", "2026-12-14T11:10:00Z")
    assert _total(out)["calls"] == "0"  # 11:10:00 is excluded by --until


def test_until_alone_keeps_only_earlier_calls(capsys):
    _, out, _ = _run(capsys, "--until", "2026-12-14T10:00:00Z")
    total = _total(out)
    assert (total["calls"], total["with_ref"]) == ("1", "0")


def test_window_covering_two_days(capsys):
    _, out, _ = _run(capsys, "--since", "2026-12-14T10:00:00Z", "--until", "2026-12-16T00:00:00Z")
    total = _total(out)
    assert (total["calls"], total["with_ref"]) == ("5", "2")  # beta's 2026-12-16T00:00:00Z call is out


def test_a_zone_in_the_timestamp_is_honoured(capsys):
    # 06:00-05:00 is 11:00Z, so this window starts exactly at the with-ref call.
    _, out, _ = _run(capsys, "--since", "2026-12-14T06:00:00-05:00", "--until", "2026-12-14T07:00:00-05:00")
    assert _total(out)["calls"] == "2"  # 11:00 and 11:10


def test_a_timestamp_without_a_zone_is_local_time_compared_in_utc():
    expected = datetime(2026, 12, 14, 10, 0).astimezone(timezone.utc)
    parsed = index_usage_survey.parse_when("2026-12-14T10:00")
    assert parsed == expected and parsed.utcoffset().total_seconds() == 0
    assert index_usage_survey.parse_when("2026-12-14T10:00Z") == datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)


def test_empty_window_prints_an_explicit_zero_line(capsys):
    code, out, _ = _run(capsys, "--since", "2027-01-01T00:00:00Z")
    assert code == 0
    assert "0 codebase-indexer tool calls matched" in out
    assert _total(out)["calls"] == "0" and _total(out)["with_ref"] == "0"
    assert _rows(out) == []


def test_projects_dir_with_no_transcripts_prints_the_zero_line(tmp_path, capsys):
    code = index_usage_survey.main(["--projects-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0 and "0 codebase-indexer tool calls matched" in out


def test_bad_timestamp_is_an_argument_error(capsys):
    with pytest.raises(SystemExit) as caught:
        _run(capsys, "--since", "not-a-time")
    assert caught.value.code == 2


# (d) no input value or message text is ever printed

def test_sentinel_is_in_the_fixtures_but_never_in_the_output(capsys):
    in_fixtures = sum(SENTINEL in p.read_text(encoding="utf-8") for p in FIXTURES.rglob("*.jsonl"))
    assert in_fixtures >= 3  # the test would be vacuous otherwise
    for args in ([], ["--since", "2026-12-14T10:00:00Z"], ["--until", "2026-12-14T10:00:00Z"]):
        _, out, err = _run(capsys, *args)
        assert SENTINEL not in out and SENTINEL not in err
        assert "SECRET" not in out and "query" not in out


def test_sentinel_is_not_held_in_the_records():
    result = index_usage_survey.survey(FIXTURES)
    assert SENTINEL not in repr(result.calls)
    assert all(isinstance(c.has_ref, bool) for c in result.calls)
    assert index_usage_survey.Call._fields == (
        "project", "branch", "cwd", "session", "date", "tool", "has_ref",
    )


# (e) malformed lines are skipped

def test_malformed_and_odd_lines_are_skipped_without_losing_the_rest(capsys):
    result = index_usage_survey.survey(FIXTURES)
    assert result.bad_lines == 2  # the truncated JSON line and the bare array
    # the reindex call sits after both bad lines and is still found
    assert any(c.tool == "reindex" for c in result.calls)
    _, out, _ = _run(capsys)
    assert _total(out)["bad_lines"] == "2"


def test_unreadable_file_is_counted_and_skipped(tmp_path, capsys):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "good.jsonl").write_text(
        '{"timestamp":"2026-12-14T11:00:00Z","message":{"content":[{"type":"tool_use",'
        '"name":"mcp__codebase-indexer__find_symbol","input":{}}]}}\n', encoding="utf-8")
    (project / "broken.jsonl").mkdir()  # a directory named like a transcript cannot be opened
    code = index_usage_survey.main(["--projects-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert _total(out)["calls"] == "1" and _total(out)["unreadable_files"] == "1"


# (f) the projects dir is always the fixture dir

def test_only_top_level_transcripts_of_each_project_are_read(capsys):
    _, out, _ = _run(capsys)
    assert {r["session"] for r in _rows(out)} == {"aaaa1111", "bbbb2222"}  # not cccc4444, not stray
    assert _total(out)["files_scanned"] == "3"


def test_a_test_that_omits_projects_dir_fails_instead_of_reading_the_real_one():
    with pytest.raises(AssertionError, match="--projects-dir"):
        index_usage_survey.main([])


def test_default_projects_dir_is_the_claude_projects_folder():
    assert REAL_DEFAULT() == Path.home() / ".claude" / "projects"


def test_missing_projects_dir_is_an_error(tmp_path, capsys):
    code = index_usage_survey.main(["--projects-dir", str(tmp_path / "nope")])
    captured = capsys.readouterr()
    assert code == 2 and "not found" in captured.err and captured.out == ""


# read-only

def test_fixtures_are_not_modified():
    before = {p: p.read_bytes() for p in FIXTURES.rglob("*.jsonl")}
    index_usage_survey.survey(FIXTURES)
    assert {p: p.read_bytes() for p in FIXTURES.rglob("*.jsonl")} == before


def test_script_has_no_write_calls():
    source = Path(index_usage_survey.__file__).read_text(encoding="utf-8")
    for needle in (".write(", ".write_text(", ".write_bytes(", "os.remove", "unlink(", "shutil", "subprocess"):
        assert needle not in source, needle
    assert 'open(path, "r"' in source


def test_help_lists_the_options(capsys):
    with pytest.raises(SystemExit) as caught:
        index_usage_survey.main(["--help"])
    assert caught.value.code == 0
    out = capsys.readouterr().out
    for option in ("--projects-dir", "--since", "--until"):
        assert option in out
