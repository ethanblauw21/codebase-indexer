"""Maintenance tools (ADR-061, B-075): `reindex`, `index_status`, with the helpers only they use.

Everything shared reaches this module as `srv.<name>`, looked up when the tool runs, never
`from MCPServer import <name>`: tests replace names on `MCPServer` with monkeypatch, and a name
bound here at import would no longer see the patch. tests/test_mcp_tools_split.py enforces it.
"""
import os
import re
import shutil
import sqlite3

import MCPServer as srv
import repo_context


@srv._tool(reads_index=False, destructiveHint=True, idempotentHint=False)
def reindex(changed_files_only: bool = True) -> str:
    """
    Rebuilds the index from its source: this folder's files, or, when indexer.toml sets
    `[indexer] source = "git:<ref>"`, that ref's commit, never your branch or your edits.

    Rarely needed: the server's watchdog keeps the index current on its own
    (index_status shows whether it is). Never call it to pick up branch work.

    changed_files_only=True  — incremental (default): only files added, modified, or
                               deleted since the last run. Fast.
    changed_files_only=False — full: WIPES the index, then re-embeds every file. Slow
                               (tens of minutes) and destructive; only when the index is
                               corrupted, and never from a client with a request timeout.

    Returns a summary of chunks added/updated/removed, then reloads the in-memory indexes.
    """
    from index_lock import WRITE_LOCK, IndexBusy, acquire, worktree_refusal
    # ADR-038 (B-053): parallel-work worktrees never drive a rebuild. Raised, not
    # returned, so the client sees isError rather than a successful refusal.
    refusal = worktree_refusal(srv._repo_root())
    if refusal:
        raise RuntimeError(f"reindex refused: {refusal}")
    # ADR-036: a watchdog reindex in flight in this process finishes first; this one
    # then runs alone. ADR-038: a run in ANOTHER process is not waited on (it can take
    # an hour); the call fails at once and names it.
    with srv._slot().reindex_lock:
        if repo_context.current() is not None:
            return _reindex_via_writer(changed_files_only)      # ADR-064 §4: a shared server's write
        INDEX_DIR = srv._index_dir()
        try:
            with acquire(INDEX_DIR, WRITE_LOCK, "reindex tool"):
                return srv._reindex(changed_files_only)
        except IndexBusy as exc:
            raise RuntimeError(
                f"reindex refused: another process is writing this index ({exc}). "
                f"Its run picks up the current files; call index_status after it finishes."
            ) from exc


def _reindex_via_writer(changed_files_only: bool) -> str:
    """A shared server's `reindex` (ADR-064 §4): the write runs in a hidden child whose working
    directory is this repo, which takes `write.lock` itself. This process then swaps in the
    state it wrote, the same swap the watchdog uses. Call it holding the repo's `reindex_lock`."""
    import repo_writer
    ctx = repo_context.current()
    code, text = repo_writer.run_writer(ctx.root, ["reindex"] if changed_files_only
                                        else ["reindex", "--full"])
    if code == repo_writer.BUSY:
        raise RuntimeError(
            f"reindex refused: another process is writing this index ({text}). "
            f"Its run picks up the current files; call index_status after it finishes.")
    if code != 0:
        raise RuntimeError(f"reindex failed (the writer exited {code}):\n{text}")
    srv._reload_indexes()
    return text


def _freshness_target(cwd: str) -> tuple[str | None, str]:
    """``(ref, target)``: the ref a git-mode index follows (None in folder mode), and the
    revision the index is current against (``ref or "HEAD"``, ADR-042 §5). One definition
    for ``index_status`` and ``reindex``, which used to disagree (ADR-056)."""
    from index_location import git_ref
    try:
        ref = git_ref(cwd)
    except ValueError:
        ref = None
    return ref, ref or "HEAD"


def _freshness_line(db_path: str) -> str:
    """One line saying whether the index matches its target, or "" when git can't say."""
    import subprocess
    from db import CodeDB
    ref, target = _freshness_target(srv._repo_root())
    try:
        with CodeDB(db_path) as db:
            last = db.meta_get("last_indexed_commit")
        curr = subprocess.check_output(
            ["git", "rev-parse", target], text=True, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, cwd=srv._repo_root()
        ).strip()
    except (sqlite3.Error, FileNotFoundError, subprocess.CalledProcessError):
        return ""   # no index, git not installed, not a repo, or the ref is gone
    if not last:
        return ""
    if ref is not None:
        from index_location import ref_display
        target = ref_display(srv._repo_root(), ref)
    if last == curr:
        return f"index: {last[:8]} (== {target}; current)\n"
    return (f"index: {last[:8]}  {target}: {curr[:8]}  ⚠️ STALE"
            + (" (the watching server follows it)" if ref else "") + "\n")


def _reindex(changed_files_only: bool, reload: bool = True) -> str:
    """The body of `reindex`. Call it holding `_reindex_lock`.

    ``reload=False`` is the shared server's writer child (ADR-064): it writes the index and
    leaves the in-memory reload to the server process that asked.
    """
    import sys
    import io
    import os
    import sqlite3
    from incremental_indexer import run_incremental, TIER_CONFIGS
    from db import CodeDB
    INDEX_DIR = srv._index_dir()

    print(f"\n[MCP] reindex: changed_files_only={changed_files_only}")

    # ADR-056: freshness is reported after the run, against the index's own target. The
    # pre-run "INDEX STALENESS DETECTED" block compared the folder's HEAD in git mode too,
    # and advised a full rebuild that the incremental run makes pointless.
    db_path = os.path.join(INDEX_DIR, "graph.db")

    _preserved: dict[str, tuple] = {}
    _backup_dir = None
    if not changed_files_only:
        # #50: keep a copy of the index to restore if the rebuild raises (embedder OOM,
        # a failed model download), rather than leaving it empty until the next rerun.
        # ADR-049: a backup a killed run left behind is restored here, never deleted.
        _backup_dir = _snapshot_index(INDEX_DIR, db_path)
        # Wipe all index state so run_incremental treats everything as new
        if os.path.exists(db_path):
            with CodeDB(db_path) as _db:
                # ADR-025 §3: capture content stamps BEFORE the wipe. A full rebuild
                # makes every file look "new", so §2 back-dating alone would reset
                # dirty and history-less files to now()/NULL. Restored by hash match
                # after re-ingest (below), leaving genuinely-changed files re-stamped.
                try:
                    for _row in _db._conn.execute(
                        "SELECT path, content_hash, content_changed_at, authored_at FROM files"
                    ).fetchall():
                        _preserved[_row[0]] = (_row[1], _row[2], _row[3])
                except sqlite3.Error:
                    _preserved = {}
                with _db._tx() as _cur:
                    _cur.execute("DELETE FROM edges")
                    _cur.execute("DELETE FROM files")   # CASCADE removes symbols + chunks
        for _tier_name, _, _ in TIER_CONFIGS:
            _fp = os.path.join(INDEX_DIR, f"{_tier_name}.faiss")
            if os.path.exists(_fp):
                os.remove(_fp)
        # doc_store.json was retired in H2; chunk payloads live in graph.db

    # Run the indexer, capturing its console output to return as the tool result
    _captured = io.StringIO()
    _old_stdout = sys.stdout
    sys.stdout = _captured
    try:
        # interactive=False (ADR-026 §5): stdout is captured and there is no human on
        # the other end, so a bulk deletion is reported in the tool result and skipped
        # rather than blocking the server on a prompt nobody can see.
        run_incremental(interactive=False)
    except BaseException:
        if _backup_dir is not None:
            sys.stdout = _old_stdout
            srv._restore_index(_backup_dir, INDEX_DIR, db_path)
            # ADR-049: removed only once the restore has finished; a kill before
            # this line leaves the backup for the next full rebuild to restore.
            shutil.rmtree(_backup_dir, ignore_errors=True)
            if reload:
                srv._reload_indexes()
            print("[MCP] reindex: full rebuild failed; the previous index was restored")
        raise
    finally:
        sys.stdout = _old_stdout
    if _backup_dir is not None:
        # run_incremental returned, so the new index is saved: the backup is done.
        shutil.rmtree(_backup_dir, ignore_errors=True)

    # Reload in-memory state so subsequent MCP tool calls see the updated index. The
    # same swap the watchdog uses, so both retrievers are reset (#51).
    if reload:
        srv._reload_indexes()

    # ADR-025 §3: restore preserved stamps for files whose content survived the full
    # rebuild unchanged (hash match). Genuinely-changed files keep the git-backdated
    # stamp run_incremental just wrote. HEAD itself is recorded into index_meta by
    # run_incremental() from the shared chokepoint — the last_indexed_commit.txt write
    # is retired, which is what makes the CLI and MCP entry points finally agree.
    if not changed_files_only and _preserved:
        try:
            with CodeDB(db_path) as _db:
                with _db._tx() as _cur:
                    for _p, (_h, _cc, _au) in _preserved.items():
                        _cur.execute(
                            "UPDATE files SET content_changed_at = ?, authored_at = ? "
                            "WHERE path = ? AND content_hash = ?",
                            (_cc, _au, _p, _h),
                        )
        except sqlite3.Error as exc:
            # Files keep the git-backdated stamps the rebuild wrote; say so (#54).
            print(f"[MCP] could not restore {len(_preserved)} preserved freshness "
                  f"stamps after the rebuild: {exc}")

    mode = "Incremental" if changed_files_only else "Full"
    output = _captured.getvalue().strip()
    return (
        f"--- REINDEX ({mode}) COMPLETE ---\n\n"
        f"{output}\n\n"
        f"{_freshness_line(db_path)}"
        "In-memory indexes reloaded. All MCP tools now reflect the updated index."
    )


@srv._tool()
def index_status(since: str = "1d", limit: int = 20) -> str:
    """Report index freshness and which files changed recently (ADR-025 §6).

    Use this to answer "what changed in this codebase lately?" and "is the index
    current with the code?", e.g. before trusting the other tools on recently
    edited files. Timestamps are ISO-8601 UTC; paths are repo-relative.

    `since` is a relative window ("1d", "12h", "30m") or an ISO-8601 timestamp.
    Lists files whose CONTENT changed after it (not when they were re-indexed);
    files with no git history are left out. `limit` caps the list at its newest
    entries (default 20; 0 lists all); the count shown is always the full one.

    Reports: last_verified_at, last_indexed_commit vs current HEAD (with the files
    that diverged when stale), files_total, and the recent-change list.
    """
    import os
    import subprocess
    from datetime import datetime, timedelta, timezone
    from incremental_indexer import CHUNKER_VERSION, chunker_version_warning
    from db import CodeDB
    INDEX_DIR = srv._index_dir()

    db_path = os.path.join(INDEX_DIR, "graph.db")
    if not os.path.exists(db_path):
        return "No index found — run reindex first."

    def _utc(ts: str) -> datetime | None:
        """An ISO-8601 timestamp as an aware UTC datetime; naive means UTC."""
        try:
            dt = datetime.fromisoformat(ts.strip())
        except ValueError:
            return None
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)

    def _parse_since(s: str) -> datetime:
        """A relative window ("7d", "12h", "30m") or an ISO-8601 timestamp → UTC cutoff.

        Anything else is an error. It used to pass through as a text cutoff, so
        since="garbage" reported "0 files changed" as if that were an answer.
        """
        s = (s or "").strip()
        m = re.fullmatch(r"(\d+)\s*([dhm])", s)
        if m:
            n, unit = int(m.group(1)), m.group(2)
            delta = {
                "d": timedelta(days=n),
                "h": timedelta(hours=n),
                "m": timedelta(minutes=n),
            }[unit]
            return datetime.now(timezone.utc) - delta
        dt = _utc(s)
        if dt is None:
            raise ValueError(
                f"since={s!r} is not a window like '7d', '12h', '30m' or an "
                "ISO-8601 timestamp like '2026-07-15T00:00:00Z'"
            )
        return dt

    cutoff_dt = _parse_since(since)
    cutoff = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    with CodeDB(db_path) as db:
        built         = bool(db.meta_get("last_verified_at"))  # ADR-025 §4
        last_verified = db.meta_get("last_verified_at") or "(never recorded)"
        last_commit   = db.meta_get("last_indexed_commit")
        # B-072 (ADR-062): nothing built yet is 0 files, not an unknown count.
        files_total   = (db.meta_get("files_total") or "?") if built else "0"
        version_warning = chunker_version_warning(db)
        stamped = db._conn.execute(
            "SELECT path, content_changed_at FROM files WHERE content_changed_at IS NOT NULL"
        ).fetchall()
    # Compared as instants, not strings: stamps carry the committer's offset
    # ("…T16:30:47-05:00") and a text comparison against a UTC cutoff was off by it.
    recent = [(path, ts, _utc(ts)) for path, ts in stamped]
    rows = [(path, ts) for path, ts, dt in sorted(
        (r for r in recent if r[2] is not None and r[2] > cutoff_dt),
        key=lambda r: r[2], reverse=True)]

    lines = [
        "--- INDEX STATUS ---",
        f"last_verified_at:    {last_verified}",
        f"files_total:         {files_total}",
        (version_warning or f"chunker_version:     {CHUNKER_VERSION} (== current)") if built
        else "no index built yet; run `reindex`",
    ]

    # ADR-042 §5: a git-mode index is current when it matches its ref, not HEAD.
    ref, target = _freshness_target(srv._repo_root())
    if last_commit:
        try:
            curr = subprocess.check_output(
                ["git", "rev-parse", target], text=True, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, cwd=srv._repo_root()
            ).strip()
            if ref is not None:
                from index_location import ref_display
                lines.append(f"source:              git:{ref_display(srv._repo_root(), ref)} "
                             "(a commit, not this folder)")
            if curr == last_commit:
                lines.append(f"last_indexed_commit: {last_commit[:8]} (== {target}; index current)")
            else:
                lines.append(
                    f"last_indexed_commit: {last_commit[:8]}  {target}: {curr[:8]}  ⚠️ STALE"
                    + ("  (the watching server follows it)" if ref else "")
                )
                try:
                    diverged = subprocess.check_output(
                        ["git", "diff", "--name-only", last_commit, target],
                        text=True, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, cwd=srv._repo_root(),
                    ).strip()
                    for f in diverged.splitlines():
                        if f:
                            lines.append(f"    diverged: {f}")
                except subprocess.CalledProcessError:
                    pass
            if ref is not None:
                # What the caller's own checkout changed against the indexed commit:
                # the files to Read rather than trust the index for.
                try:
                    mine = subprocess.check_output(
                        ["git", "diff", "--name-only", f"{last_commit}...HEAD"],
                        text=True, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, cwd=srv._repo_root(),
                    ).split()
                    lines.append(
                        f"your HEAD vs index:  {len(mine)} file(s) differ — list them with "
                        f"`git diff --name-only {last_commit[:10]}...HEAD`, plus uncommitted "
                        f"edits; Read those instead of trusting index hits"
                    )
                except subprocess.CalledProcessError:
                    pass
        except (FileNotFoundError, subprocess.CalledProcessError):
            lines.append(
                f"last_indexed_commit: {last_commit[:8]} ({target} comparison unavailable)"
            )
    else:
        lines.append("last_indexed_commit: (none recorded)")

    # B-068: an alias that still points at a retired or deleted branch looks current.
    if ref is not None:
        from index_location import alias_warnings
        try:
            warned = alias_warnings(srv._repo_root(), ref)
        except Exception as exc:                        # advisory: a bad alias key, or a bug
            warned = [f"alias check skipped: {exc}"]
        lines.extend(f"⚠️ ALIAS:            {w}" for w in warned)

    # B-028: each FAISS index must hold exactly one vector per chunk row. Since
    # ADR-037 every reindex repairs a difference (a run killed before its save), so a
    # mismatch that survives a reindex is a bug.
    with CodeDB(db_path) as db:
        row_counts = dict(db._conn.execute(
            "SELECT tier, COUNT(*) FROM chunks GROUP BY tier"
        ).fetchall())
    for tier_num, idx in enumerate(srv._index().tiers, start=1):
        rows_n = row_counts.get(tier_num, 0)
        if idx.ntotal == rows_n:
            lines.append(f"tier{tier_num}_vectors:       {idx.ntotal} (== chunk rows)")
        else:
            lines.append(
                f"tier{tier_num}_vectors:       {idx.ntotal}  chunk rows: {rows_n}  "
                "⚠️ MISMATCH — the next reindex repairs it (ADR-037)"
            )

    lines.append(f"\nfiles with content changed since {cutoff}  ({len(rows)}):")
    # Every connected session reads this output, and a bulk change (a merge, a
    # source switch) listed hundreds of files. The newest `limit` are shown.
    shown = rows if limit <= 0 else rows[:limit]
    if shown:
        lines.extend(f"    {ts}  {path}" for path, ts in shown)
    else:
        lines.append("    (none)")
    if len(shown) < len(rows):
        lines.append(f"    … {len(rows) - len(shown)} more; pass limit=0 to list all, "
                     "or a shorter `since`")

    return "\n".join(lines)


def _snapshot_index(index_dir: str, db_path: str) -> str:
    """Copy graph.db and every .faiss file in `index_dir` to a backup directory.

    The database is copied with SQLite's backup API, which reads a consistent
    snapshot through the WAL. Returns the backup directory.

    ADR-049 (B-057): a backup that already exists was left by a full rebuild that
    never finished, so it is the good copy and the live index is suspect. It is
    restored and reused, never deleted. A new snapshot is copied into a
    ``.partial`` directory and renamed into place only once complete, so a
    ``.partial`` left behind was killed before the wipe and is safe to discard.
    """
    backup_dir = os.path.join(index_dir, ".pre-full-reindex")
    if os.path.isdir(backup_dir):
        print("[MCP] reindex: an earlier full rebuild never finished; restoring the "
              "index it backed up before starting this one")
        srv._restore_index(backup_dir, index_dir, db_path)
        return backup_dir
    partial = backup_dir + ".partial"
    shutil.rmtree(partial, ignore_errors=True)
    os.makedirs(partial)
    if os.path.exists(db_path):
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(os.path.join(partial, "graph.db"))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
    for name in os.listdir(index_dir):
        if name.endswith(".faiss"):
            shutil.copy2(os.path.join(index_dir, name), os.path.join(partial, name))
    os.replace(partial, backup_dir)
    return backup_dir


def _restore_index(backup_dir: str, index_dir: str, db_path: str) -> None:
    """Put back what `_snapshot_index` saved. The backup is kept: it is copied,
    never moved, so a restore killed partway can simply be run again (ADR-049)."""
    saved_db = os.path.join(backup_dir, "graph.db")
    if os.path.exists(saved_db):
        src = sqlite3.connect(saved_db)
        dst = sqlite3.connect(db_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
    saved_faiss = {n for n in os.listdir(backup_dir) if n.endswith(".faiss")}
    for name in os.listdir(index_dir):
        if name.endswith(".faiss") and name not in saved_faiss:
            os.remove(os.path.join(index_dir, name))
    for name in saved_faiss:
        tmp = os.path.join(index_dir, name + ".restoring")
        shutil.copy2(os.path.join(backup_dir, name), tmp)
        os.replace(tmp, os.path.join(index_dir, name))
