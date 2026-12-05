#!/usr/bin/env python3
"""Per-channel archive/resume and multi-channel runs. Ported from
backup.sh + run-backups.sh.
"""
from __future__ import annotations

import hashlib
import heapq
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path

from . import bot_images_logic, catalog_logic, channel_lock, channel_logic, selector_logic, slackdump


# Tiered backup cadence (SlackBackup-2ut). MODIFIABLE — the whole point is
# this is easy to tune. Each row is (min_age_weeks, cadence_days); the oldest
# (last) row whose min_age_weeks <= the channel's last-activity age wins.
# Rows must stay ordered youngest -> oldest (ascending min_age_weeks) and the
# first must be (0, ...) so every channel matches at least one row.
# Channels with no recorded last activity (empty / never posted) use the LAST
# (oldest) row's cadence. Max cadence sits far inside Slack's ~90-day retention,
# so backing off can never lose messages - only delay detection by a few days.
BACKUP_CADENCE_TIERS = [
    (0, 1),    # < 8 wk  -> every night
    (8, 2),    # 8-12 wk -> every other day
    (12, 10),  # > 12 wk -> every 10 days
]


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str, file=None) -> None:
    # flush=True: stdout is fully block-buffered (not line-buffered) once
    # redirected to a file/pipe rather than a tty - without this, a log
    # tailed via `tail -f` during a long-running backup looks stale for
    # minutes at a time, only catching up when the buffer fills or the
    # process exits.
    print(f"{_ts()} {msg}", file=file, flush=True)


def _cadence_days_for_age(age_weeks: float | None) -> int:
    """How many days apart this channel should be checked, given its
    last-activity age in weeks. `None` (empty / never posted) -> the oldest
    tier's cadence. See BACKUP_CADENCE_TIERS."""
    if age_weeks is None:
        return BACKUP_CADENCE_TIERS[-1][1]
    for min_age_weeks, cadence_days in reversed(BACKUP_CADENCE_TIERS):
        if age_weeks >= min_age_weeks:
            return cadence_days
    return BACKUP_CADENCE_TIERS[0][1]  # unreachable while first row is (0, ...)


def _parse_date(value: str | None) -> date | None:
    """Date portion of an ISO8601 catalog timestamp ('2026-06-20T00:00:00Z' or
    a bare '2026-06-20'), or None if absent/blank. Week granularity is all the
    cadence math needs, so the time-of-day and 'Z' suffix are ignored."""
    if not value:
        return None
    return date.fromisoformat(value[:10])


def _stagger_due(channel_id: str, cadence_days: int, epoch_day: int) -> bool:
    """Deterministic phase so a tier's members spread evenly across their
    interval instead of all firing on the same night: due iff
    hash(channel_id) mod cadence_days == epoch_day mod cadence_days. Uses a
    stable hash (not Python's salted hash()) so a channel's due-night is the
    same across processes and runs."""
    if cadence_days <= 1:
        return True
    phase = int(hashlib.sha1(channel_id.encode()).hexdigest(), 16) % cadence_days
    return epoch_day % cadence_days == phase


def should_check_tonight(entry: dict, record: dict | None, today: date) -> bool:
    """Pure cadence filter: should this channel be backed up on `today`?
    Answerable entirely from the catalog record (last_posted drives the tier;
    last_checked the backstop) - the channel's sqlite is never opened on a
    skip. Active channels (youngest tier, 1-day cadence) are always due.
    Dormant/empty channels are due on their staggered night, and unconditionally
    due if last_checked has aged past their cadence (downtime backstop) or was
    never recorded - so a skip can never push a channel past Slack's retention
    window."""
    record = record or {}
    last_posted = _parse_date(record.get("last_posted"))
    age_weeks = None if last_posted is None else (today - last_posted).days / 7.0
    cadence_days = _cadence_days_for_age(age_weeks)

    last_checked = _parse_date(record.get("last_checked"))
    if last_checked is None or (today - last_checked).days >= cadence_days:
        return True
    return _stagger_due(entry["id"], cadence_days, today.toordinal())


def channel_dir(archive_root: Path, workspace: str, channel_slug: str) -> Path:
    # Keyed by <workspace>/<slug>, not slug alone - two different channels
    # in different workspaces sharing a slug must not collide into one
    # archive.
    return archive_root / workspace / channel_slug


def _max_message_ts(db_path: Path) -> str | None:
    """Real last-post time (ISO8601 UTC) from this archive's own message
    data, or None if there's no data to read (0 messages, or a malformed/
    placeholder file) - the caller falls back to registered_at instead of
    writing a bogus value in that case."""
    if not db_path.exists():
        # sqlite3.connect() would silently create an empty file here -
        # never do that as a side effect of just reading.
        return None
    try:
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute("SELECT MAX(ts) FROM MESSAGE").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    return datetime.fromtimestamp(float(row[0]), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_last_backup(target_dir: Path) -> None:
    """Record the last successful backup of `target_dir` as a git-durable UTC
    stamp in `<target_dir>/.last_backup` (file content, not mtime - mtime does
    not survive a clone/checkout). The monthly exporter reads this to seal
    quiet/empty recent months as complete instead of falling back to the
    message high-water mark, which otherwise rewrites a quiet channel's last
    active month on every run (SlackBackup-026)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / ".last_backup").write_text(_ts() + "\n")


def _dedupe_channel_user_fast(db_path: Path) -> int:
    """Direct-SQL fast-path dedupe of the CHANNEL_USER table (SlackBackup
    sat-ece). `slackdump tools dedupe -mode message-key -execute` writes
    every join NULL-safe (`A.col = B.col OR (A.col IS NULL AND B.col IS
    NULL)`) so it generically supports entities with nullable key columns -
    this defeats SQLite's ability to use an index seek. On channels whose
    CHANNEL_USER table has grown very large (100k+ rows - observed
    f3nation/3rd-f at 245,975, f3nation/1st-f at 263,310, f3nation/comz-
    nation at 162,690, 2026-08-09) that query plan pegs the CLI at its
    DEDUPE_TIMEOUT_SECONDS bound and gets killed. CHANNEL_ID/USER_ID are
    NOT NULL in our schema (see the CREATE TABLE in this project's own
    archives), so the NULL-safety is unneeded overhead here - a plain-
    equality GROUP BY against the same table finished in 85ms against
    245,975 rows in manual testing, vs. 900s+ via the CLI.

    Semantically equivalent to slackdump's own "by key" dedupe for this
    table: group by (CHANNEL_ID, USER_ID), keep only the row with
    MAX(CHUNK_ID) per group, delete the rest. Called *before* the CLI
    dedupe (see _dedupe_quietly) so that by the time the CLI's own
    CHANNEL_USER pass runs, the table has already shrunk to its real
    (non-duplicated) size - keeping that pass fast even though the CLI has
    no per-table flag to skip CHANNEL_USER outright (checked via `slackdump
    help tools dedupe` - no such flag exists). We deliberately do NOT
    reimplement dedupe for MESSAGE/S_USER/CHANNEL/FILE - those have stayed
    fast via the CLI in every real archive observed so far.

    Not implemented here (sat-ece, optional/cosmetic): slackdump's own
    dedupe also prunes now-empty CHUNK rows that referenced purely-
    duplicate CHANNEL_USER rows (`prunableChunkIDs`/`deleteChunksByID` in
    its Go source). That's table hygiene, not correctness - skipped to keep
    this fast path minimal; the CLI dedupe that still runs afterward covers
    CHUNK pruning for the tables it fully owns.

    Returns 0 (no-op) if the file or the CHANNEL_USER table doesn't exist
    yet - mirrors _max_message_ts's contract of never side-effect-creating
    the file just by looking."""
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        cur = conn.execute(
            """
            DELETE FROM CHANNEL_USER
            WHERE (CHANNEL_ID, USER_ID, CHUNK_ID) NOT IN (
                SELECT CHANNEL_ID, USER_ID, MAX(CHUNK_ID)
                FROM CHANNEL_USER
                GROUP BY CHANNEL_ID, USER_ID
            )
            """
        )
        removed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
    except sqlite3.OperationalError:
        # No CHANNEL_USER table (e.g. a fresh/empty archive, or a database
        # produced by a slackdump mode that never creates it) - nothing to
        # dedupe, not an error.
        return 0
    finally:
        conn.close()
    return removed


def _dedupe_channel_user_fast_quietly(channel_directory: Path) -> None:
    """Runs _dedupe_channel_user_fast against this channel's archive,
    swallowing failure the same way _dedupe_quietly does for the CLI
    dedupe - a housekeeping step must never turn an otherwise-successful
    resume into a reported channel failure."""
    db_path = channel_directory / "slackdump.sqlite"
    try:
        removed = _dedupe_channel_user_fast(db_path)
    except sqlite3.Error as exc:
        _log(f"backup: channel_user dedupe failed for {channel_directory} (non-fatal, continuing): {exc}")
        return
    if removed:
        _log(f"backup: dedupe removed {removed} duplicate channel_user row(s) from {channel_directory}")


# Channels whose CLI dedupe failed during the current run() (sat-ax0): the
# failure stays non-fatal, but is logged as a WARNING and counted in the
# end-of-run summary so accumulating duplicate rows don't go unnoticed.
_dedupe_failures: list[str] = []


def _dedupe_quietly(channel_directory: Path) -> None:
    """Runs the CHANNEL_USER fast path, then slackdump.dedupe() (the CLI's
    `tools dedupe -mode message-key -execute`) after a resume, each
    swallowing its own failure - a housekeeping step that trims accumulated
    duplicate rows (SlackBackup-9hq, sat-ece) must never turn an otherwise-
    successful resume into a reported channel failure. Logged either way so
    a persistent dedupe problem is still visible in the nightly log, just
    not fatal to the run. Fast path runs first - see
    _dedupe_channel_user_fast's docstring for why running it before the CLI
    call is what keeps the CLI's own CHANNEL_USER pass from timing out."""
    _dedupe_channel_user_fast_quietly(channel_directory)
    try:
        removed = slackdump.dedupe(channel_directory)
    except slackdump.SlackdumpError as exc:
        _dedupe_failures.append(str(channel_directory))
        _log(
            f"backup: WARNING dedupe failed for {channel_directory} - duplicate rows remain "
            f"(non-fatal, continuing): {exc}",
            file=sys.stderr,
        )
        return
    if removed:
        _log(f"backup: dedupe removed {removed} duplicate message row(s) from {channel_directory}")


def _backfill_bot_images_quietly(channel_directory: Path) -> None:
    """Downloads any newly-posted F3 bot backblast/preblast images (Block
    Kit image blocks - see bot_images_logic) after an archive/resume, same
    non-fatal pattern as _dedupe_quietly: a stalled/failed download must
    never turn an otherwise-successful backup into a reported failure.
    Idempotent and cheap (usually 0-1 new image per channel per night), so
    safe to run on every backup_channel() call rather than gating it behind
    a separate cadence (SlackBackup sat-i2j)."""
    try:
        stats = bot_images_logic.backfill_channel(channel_directory, log=_log)
    except Exception as exc:  # noqa: BLE001 - network/db step must never fail the backup
        _log(f"backup: bot-image backfill failed for {channel_directory} (non-fatal, continuing): {exc}")
        return
    if stats.downloaded:
        _log(f"backup: bot-image backfill downloaded {stats.downloaded} new image(s) for {channel_directory}")


def _check_thread_scan(thread_scan: str) -> None:
    if thread_scan not in slackdump.THREAD_SCAN_MODES:
        raise channel_logic.ChannelError(
            f"invalid thread_scan {thread_scan!r}; expected one of {slackdump.THREAD_SCAN_MODES}"
        )


def backup_channel(
    channel_id: str,
    channel_slug: str,
    workspace: str,
    archive_root: Path,
    full: bool = False,
    cache_dir: Path = catalog_logic.DEFAULT_CACHE_DIR,
    thread_scan: str = slackdump.THREAD_SCAN_RECENT,
) -> str:
    """Returns "archive" or "resume" - which path was taken, for the
    caller's own summary/tally. A full re-sync always counts as "archive".

    Raises channel_lock.ChannelLockedError (sat-7k9) if another live
    process already holds this channel's lock - e.g. a manual mid-day run
    colliding with a still-running nightly, or vice versa. Callers
    processing a batch (see run(), below) treat that as skip-and-continue,
    same as slackdump.SlackdumpError."""
    _check_thread_scan(thread_scan)
    slackdump.select_workspace_or_die(workspace)
    archive_root.mkdir(parents=True, exist_ok=True)
    channel_directory = channel_dir(archive_root, workspace, channel_slug)

    with channel_lock.channel_lock(channel_directory):
        if full:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            full_dir = archive_root / workspace / f"{channel_slug}-full-{stamp}"
            _log(
                f"backup: full re-sync requested — archiving into fresh dir {full_dir} "
                "(incremental archive untouched)"
            )
            slackdump.archive(channel_id, full_dir)
            catalog_logic.update_last_posted(cache_dir, workspace, channel_id, _max_message_ts(full_dir / "slackdump.sqlite"))
            _backfill_bot_images_quietly(full_dir)
            _write_last_backup(full_dir)
            return "archive"

        db_path = channel_directory / "slackdump.sqlite"

        if not db_path.exists():
            _log(f"backup: no existing archive — running full archive into {channel_directory}")
            slackdump.archive(channel_id, channel_directory)
            catalog_logic.update_last_posted(cache_dir, workspace, channel_id, _max_message_ts(db_path))
            _backfill_bot_images_quietly(channel_directory)
            _write_last_backup(channel_directory)
            return "archive"

        try:
            count = _message_count(db_path)
        except sqlite3.Error:
            # Malformed/unreadable local file - treat the same as "empty",
            # since there's no usable checkpoint for resume either way.
            count = 0

        if count == 0:
            # resume reads its continuation point from this file's own
            # session/chunk bookkeeping; a 0-message archive has none, so
            # resume always errors before even calling the API (see
            # SlackBackup-8ew) - it can never self-heal even after the
            # channel gets real posts. archive is only safe against an
            # empty/new directory (re-running it over an existing one
            # duplicates data - slackdump-cli-notes.md), so wipe the stale
            # empty dir first rather than archiving on top of it. Safe to
            # do while the lock is held: the lock file itself lives as a
            # *sibling* of channel_directory (channel_lock.lock_path_for),
            # not inside it, so this rmtree can't delete our own lock.
            _log(
                f"backup: existing archive at {db_path} has 0 messages — resume cannot "
                "continue from an empty checkpoint; wiping and re-archiving fresh"
            )
            shutil.rmtree(channel_directory)
            slackdump.archive(channel_id, channel_directory)
            catalog_logic.update_last_posted(cache_dir, workspace, channel_id, _max_message_ts(db_path))
            _backfill_bot_images_quietly(channel_directory)
            _write_last_backup(channel_directory)
            return "archive"

        if not _has_resume_checkpoint(db_path):
            # sat-zg9: real local messages exist, but none are linked to a
            # TYPE_ID=0 (channel-timeline) chunk - resume derives its
            # continuation checkpoint only from that chunk type, so it
            # errors "003 (Invalid Parameters): the archive does not contain
            # any data" before ever calling the Slack API, forever, on every
            # future run (confirmed: an empty type-0 chunk is not enough:
            # resume needs a MESSAGE row actually linked to one). This
            # happens when a channel's only surviving messages are thread
            # replies (TYPE_ID=1) - e.g. its channel-timeline history aged
            # out of Slack's retention while thread replies to it did not.
            # Rather than resume (which can never work here) or the
            # existing wipe-and-re-archive self-heal (which would destroy
            # real history a fresh archive might come back shorter than -
            # Slack's 90-day window shrinking over time is normal, not a
            # sign the local copy is wrong), archive fresh into a scratch
            # dir and copy over only genuinely new rows, never touching or
            # replacing anything already on disk.
            _log(
                f"backup: {db_path} has real messages but no resume checkpoint "
                "(no TYPE_ID=0-linked row) — reconciling via a scratch archive + diff "
                "instead of resume"
            )
            with tempfile.TemporaryDirectory() as scratch:
                scratch_dir = Path(scratch) / "scratch"
                slackdump.archive(channel_id, scratch_dir)
                copied = _copy_new_messages(scratch_dir / "slackdump.sqlite", db_path, channel_id)
            _log(
                f"backup: reconciled {copied} new message(s) for {channel_id} via archive+diff "
                "fallback (no resume checkpoint)"
            )
            catalog_logic.update_last_posted(cache_dir, workspace, channel_id, _max_message_ts(db_path))
            _backfill_bot_images_quietly(channel_directory)
            _write_last_backup(channel_directory)
            return "reconciled"

        _log(f"backup: existing archive found at {db_path} — resuming")
        # -dedupe deliberately never passed: confirmed to delete thread-root
        # rows (SlackBackup-d3r). Accept duplicate rows across resume cycles -
        # cleaned up immediately below via the separate, verified-safe
        # `tools dedupe` command instead (SlackBackup-9hq).
        slackdump.resume(channel_directory, thread_scan)
        _dedupe_quietly(channel_directory)
        catalog_logic.update_last_posted(cache_dir, workspace, channel_id, _max_message_ts(db_path))
        _backfill_bot_images_quietly(channel_directory)
        _write_last_backup(channel_directory)
        return "resume"


def _interleave_by_workspace(entries: list[dict]) -> list[dict]:
    """Reorders entries (each already sorted most-recent-first *within* its
    own workspace by the caller) so consecutive channels alternate across
    workspaces as much as possible, minimizing back-to-back calls against
    the same workspace's Slack rate-limit bucket - confirmed per-workspace,
    not global, so spreading calls across workspaces lets one workspace's
    bucket refill while we work another. Greedy: always take next from
    whichever workspace currently has the most entries left (classic
    "task scheduler" / "reorganize string" approach - optimal spacing for
    uneven group sizes), only repeating the immediately preceding workspace
    when no other workspace has anything left."""
    queues: dict[str, list[dict]] = {}
    for entry in entries:
        queues.setdefault(entry["workspace"], []).append(entry)

    heap = [(-len(items), ws) for ws, items in queues.items()]
    heapq.heapify(heap)

    result: list[dict] = []
    last_ws: str | None = None
    while heap:
        neg_count, ws = heapq.heappop(heap)
        if ws == last_ws and heap:
            neg_count2, ws2 = heapq.heappop(heap)
            heapq.heappush(heap, (neg_count, ws))
            neg_count, ws = neg_count2, ws2

        result.append(queues[ws].pop(0))
        last_ws = ws
        if queues[ws]:
            heapq.heappush(heap, (-len(queues[ws]), ws))

    return result


def run(
    channels_file: Path,
    archive_root: Path,
    full: bool = False,
    cache_dir: Path = catalog_logic.DEFAULT_CACHE_DIR,
    today: date | None = None,
    workspace_selector: str | None = None,
    channel_selector: str | None = None,
    thread_scan: str = slackdump.THREAD_SCAN_RECENT,
) -> bool:
    """Returns True if every channel backed up successfully. Within each
    workspace, channels are ordered most-recently-active first (real
    last_posted if a backup has ever found message data, else the
    registered_at fallback - see catalog_logic.effective_recency) - so if
    the run is interrupted, the channels we have the most reason to care
    about have already been covered. Across workspaces, channels are then
    interleaved (see _interleave_by_workspace) rather than processed one
    workspace at a time, since Slack's rate limit is per-workspace - this
    spreads calls out so one workspace's bucket has time to refill while
    others are being worked, instead of exhausting one bucket completely
    before moving to the next."""
    _check_thread_scan(thread_scan)
    _dedupe_failures.clear()
    entries = channel_logic.validate(channels_file)

    # Optional subset selectors (same comma-separated glob semantics as
    # `export digest --workspace` - see selector_logic.matches_selector).
    # Applied before the catalog warm-up and cadence/recency pipeline so
    # everything downstream only ever sees the requested subset. An explicit
    # selector that matches nothing is an error rather than a silent no-op,
    # so a typo'd workspace/channel name doesn't look like a successful run
    # that quietly backed up zero channels.
    if workspace_selector is not None:
        entries = [e for e in entries if selector_logic.matches_selector(workspace_selector, e["workspace"])]
    if channel_selector is not None:
        entries = [e for e in entries if selector_logic.matches_selector(channel_selector, e["name"])]
    if (workspace_selector is not None or channel_selector is not None) and not entries:
        parts = []
        if workspace_selector is not None:
            parts.append(f"--workspace '{workspace_selector}'")
        if channel_selector is not None:
            parts.append(f"--channel '{channel_selector}'")
        raise channel_logic.ChannelError(
            f"no channels in {channels_file} match {' and '.join(parts)}"
        )

    # Warm each workspace's fast- and full-tier catalog, but don't let one
    # workspace with an expired session abort the whole multi-workspace run -
    # skip it and carry on with the rest (its channels would only fail
    # downstream anyway). Fast tier catches newly-joined-as-member channels
    # (merge_fast is the only path that sets member=True); full tier fills in
    # metadata (topic/purpose/creator/created) and discovers non-member public
    # channels. refresh_full has its own TTL so calling it every run is safe -
    # it no-ops when the cache is fresh.
    skipped_workspaces: dict[str, str] = {}
    for workspace in sorted({entry["workspace"] for entry in entries}):
        try:
            catalog_logic.refresh_fast(workspace, cache_dir=cache_dir)
            catalog_logic.refresh_full(workspace, cache_dir=cache_dir)
        except slackdump.SlackdumpError as exc:
            _log(
                f"backup run: skipping workspace '{workspace}' - catalog refresh failed "
                f"(session likely expired; re-register it): {exc}",
                file=sys.stderr,
            )
            skipped_workspaces[workspace] = str(exc)

    if skipped_workspaces:
        entries = [e for e in entries if e["workspace"] not in skipped_workspaces]

    catalog_cache: dict[str, dict] = {}
    for entry in entries:
        workspace = entry["workspace"]
        if workspace not in catalog_cache:
            catalog_cache[workspace] = catalog_logic.load(cache_dir, workspace)

    all_ok = not skipped_workspaces
    counts = {"archive": 0, "resume": 0, "reconciled": 0, "failed": 0, "skipped": 0, "locked": 0}
    run_start = time.monotonic()
    today = datetime.now(timezone.utc).date() if today is None else today
    today_iso = today.isoformat()

    # Cadence filter runs first, against the full unsorted/uninterleaved entry
    # list, so the recency sort, interleaving, and per-workspace progress
    # counters below only ever see channels actually being checked tonight -
    # skipped channels no longer distort the interleaving order or inflate
    # the X/Y counts of the channels that do get processed.
    total_entries = len(entries)
    sweep = thread_scan == slackdump.THREAD_SCAN_FULL
    due_entries = []
    for entry in entries:
        workspace = entry["workspace"]
        record = catalog_cache[workspace].get("channels", {}).get(entry["id"], {})
        # -full always re-syncs; the cadence filter only governs incremental runs.
        # A full thread sweep (sat-ax0) also bypasses it, else cadence-skipped
        # dormant channels would miss the sweep/backfill.
        if not full and not sweep and not should_check_tonight(entry, record, today):
            _log(
                f"backup run: skipping {entry['name']} ({entry['id']}) in {workspace} "
                "- not due tonight (cadence)"
            )
            catalog_logic.record_check(cache_dir, workspace, entry["id"], today_iso, "skip")
            counts["skipped"] += 1
            continue
        due_entries.append(entry)

    entries = sorted(
        due_entries,
        key=lambda e: catalog_logic.effective_recency(catalog_cache[e["workspace"]], e["id"]),
        reverse=True,
    )
    entries = _interleave_by_workspace(entries)

    # Per-workspace progress: X/Y where Y is how many channels this run handles
    # for the workspace and X the running position within it. Entries interleave
    # across workspaces (see _interleave_by_workspace), so a workspace's X values
    # are not consecutive in the log - the counter is what makes progress through
    # each workspace legible.
    ws_totals: dict[str, int] = {}
    for entry in entries:
        ws_totals[entry["workspace"]] = ws_totals.get(entry["workspace"], 0) + 1
    ws_seen: dict[str, int] = {ws: 0 for ws in ws_totals}

    for entry in entries:
        workspace = entry["workspace"]
        ws_seen[workspace] += 1
        progress = f"[{ws_seen[workspace]}/{ws_totals[workspace]} in {workspace}]"

        _log(f"backup run: backing up {entry['name']} ({entry['id']}) in {workspace} {progress}")
        channel_start = time.monotonic()
        try:
            kind = backup_channel(
                entry["id"], entry["name"], workspace, archive_root, full, cache_dir=cache_dir,
                thread_scan=thread_scan,
            )
            elapsed = time.monotonic() - channel_start
            _log(f"backup run: finished {entry['name']} in {workspace} ({kind}, {elapsed:.1f}s)")
            counts[kind] += 1
            catalog_logic.record_check(cache_dir, workspace, entry["id"], today_iso, kind)
        except slackdump.SlackdumpError as exc:
            elapsed = time.monotonic() - channel_start
            _log(
                f"backup run: backup failed for {entry['name']} ({entry['id']}) after {elapsed:.1f}s: {exc}",
                file=sys.stderr,
            )
            all_ok = False
            counts["failed"] += 1
            catalog_logic.record_check(cache_dir, workspace, entry["id"], today_iso, "failed")
        except channel_lock.ChannelLockedError as exc:
            # Another live process already holds this channel's lock (sat-
            # 7k9) - e.g. a manual mid-day run colliding with a still-
            # running nightly. Not a real failure, just contention: skip
            # and continue, same as SlackdumpError, so one busy channel
            # can't stall the batch.
            elapsed = time.monotonic() - channel_start
            _log(
                f"backup run: skipping {entry['name']} ({entry['id']}) in {workspace} after "
                f"{elapsed:.1f}s - {exc}",
                file=sys.stderr,
            )
            all_ok = False
            counts["locked"] += 1
            catalog_logic.record_check(cache_dir, workspace, entry["id"], today_iso, "locked")

    total_elapsed = time.monotonic() - run_start
    skipped_note = (
        f", {len(skipped_workspaces)} workspace(s) skipped" if skipped_workspaces else ""
    )
    _log(
        f"backup run: done - {total_entries} channel(s), {counts['archive']} archive(s), "
        f"{counts['resume']} resume(s), {counts['reconciled']} reconciled (no resume checkpoint), "
        f"{counts['skipped']} not-due skip(s), "
        f"{counts['locked']} locked skip(s), "
        f"{counts['failed']} failure(s), {len(_dedupe_failures)} dedupe failure(s){skipped_note}, {total_elapsed / 60:.1f} min total"
    )
    return all_ok


def _message_count(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM MESSAGE").fetchone()[0]
    finally:
        conn.close()


def _has_resume_checkpoint(db_path: Path) -> bool:
    """True iff at least one MESSAGE row is linked (via CHUNK_ID) to a CHUNK
    with TYPE_ID=0 - Slack's channel-timeline chunk type, and the one
    `slackdump resume` reads its continuation checkpoint from (sat-zg9).
    Confirmed against real production archives: a healthy channel has
    MESSAGE rows joined to TYPE_ID=0 chunks; the 8 broken channels this was
    built for (e.g. f3nation-dev/codex) have none - every surviving row
    joins only to TYPE_ID=1 (thread-reply) chunks, because their
    channel-timeline history aged out of Slack's retention while thread
    replies to it did not. An empty TYPE_ID=0 chunk (no MESSAGE row linked)
    is NOT sufficient - confirmed by direct test, resume still rejects it.
    Fails open (True) on any schema surprise or missing file, so an
    unexpected DB shape falls back to the existing plain resume() path
    rather than silently rerouting into the fallback."""
    if not db_path.exists():
        return True
    try:
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM MESSAGE JOIN CHUNK ON MESSAGE.CHUNK_ID = CHUNK.ID "
                "WHERE CHUNK.TYPE_ID = 0"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return True
    return bool(row and row[0] > 0)


def _copy_new_messages(scratch_db: Path, target_db: Path, channel_id: str) -> int:
    """Diffs `scratch_db` (a fresh, checkpoint-free `archive` of `channel_id`
    into a scratch dir) against `target_db` (the real on-disk archive) by
    (CHANNEL_ID, TS) - Slack's own natural per-channel message key, the same
    key `tools dedupe -mode message-key` already trusts - and copies over
    ONLY the MESSAGE rows not already present in `target_db`. Copied rows
    land in a brand-new SESSION + CHUNK(s) in `target_db`, one CHUNK per
    distinct original TYPE_ID, so a genuine new top-level post (TYPE_ID=0)
    restores a real resume checkpoint while a new thread reply (TYPE_ID=1)
    stays correctly typed. Never deletes or replaces anything already on
    disk - this is purely additive, matching the shape of every other
    reconciliation step in this pipeline (resume, dedupe, bot-image
    backfill: diff what's new, append it, never compare-and-replace).
    Also copies any FILE rows newly referenced by copied messages (INSERT
    OR IGNORE, keyed by FILE id, consistent with FILE ids being treated as
    globally unique elsewhere in this pipeline). Returns the number of
    MESSAGE rows copied."""
    if not scratch_db.exists():
        return 0

    scratch = sqlite3.connect(scratch_db)
    target = sqlite3.connect(target_db)
    try:
        existing_ts = {
            row[0]
            for row in target.execute("SELECT TS FROM MESSAGE WHERE CHANNEL_ID = ?", (channel_id,))
        }
        rows = scratch.execute(
            """
            SELECT m.ID, m.CHANNEL_ID, m.TS, m.PARENT_ID, m.THREAD_TS, m.LATEST_REPLY,
                   m.IS_PARENT, m.IDX, m.NUM_FILES, m.TXT, m.DATA, c.TYPE_ID
            FROM MESSAGE m JOIN CHUNK c ON m.CHUNK_ID = c.ID
            WHERE m.CHANNEL_ID = ?
            """,
            (channel_id,),
        ).fetchall()
        new_rows = [r for r in rows if r[2] not in existing_ts]
        if not new_rows:
            return 0

        now_unix_ns = int(time.time() * 1_000_000_000)
        session_cur = target.execute(
            "INSERT INTO SESSION (MODE, ARGS, FINISHED) VALUES ('reconcile', ?, 1)",
            (f"sat-zg9 archive+diff fallback for {channel_id}",),
        )
        session_id = session_cur.lastrowid

        chunk_id_by_type: dict[int, int] = {}
        copied = 0
        new_ids = []
        for (mid, chan, ts, parent_id, thread_ts, latest_reply, is_parent, idx, num_files, txt, data, type_id) in new_rows:
            if type_id not in chunk_id_by_type:
                chunk_cur = target.execute(
                    "INSERT INTO CHUNK (UNIX_TS, SESSION_ID, TYPE_ID, NUM_REC, FINAL, CHANNEL_ID) "
                    "VALUES (?, ?, ?, 0, 1, ?)",
                    (now_unix_ns, session_id, type_id, chan),
                )
                chunk_id_by_type[type_id] = chunk_cur.lastrowid
            chunk_id = chunk_id_by_type[type_id]
            target.execute(
                """
                INSERT OR IGNORE INTO MESSAGE
                    (ID, CHUNK_ID, CHANNEL_ID, TS, PARENT_ID, THREAD_TS, LATEST_REPLY,
                     IS_PARENT, IDX, NUM_FILES, TXT, DATA)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (mid, chunk_id, chan, ts, parent_id, thread_ts, latest_reply, is_parent, idx, num_files, txt, data),
            )
            target.execute("UPDATE CHUNK SET NUM_REC = NUM_REC + 1 WHERE ID = ?", (chunk_id,))
            copied += 1
            new_ids.append(mid)

        if new_ids:
            placeholders = ",".join("?" * len(new_ids))
            file_rows = scratch.execute(
                f"""
                SELECT ID, CHANNEL_ID, MESSAGE_ID, THREAD_ID, IDX, MODE, FILENAME, URL, DATA, SIZE
                FROM FILE WHERE MESSAGE_ID IN ({placeholders})
                """,
                new_ids,
            ).fetchall()
            file_chunk_id = None
            for (fid, chan, message_id, thread_id, idx, mode, filename, url, data, size) in file_rows:
                if file_chunk_id is None:
                    file_chunk_cur = target.execute(
                        "INSERT INTO CHUNK (UNIX_TS, SESSION_ID, TYPE_ID, NUM_REC, FINAL, CHANNEL_ID) "
                        "VALUES (?, ?, 2, 0, 1, ?)",
                        (now_unix_ns, session_id, chan),
                    )
                    file_chunk_id = file_chunk_cur.lastrowid
                target.execute(
                    """
                    INSERT OR IGNORE INTO FILE
                        (ID, CHUNK_ID, CHANNEL_ID, MESSAGE_ID, THREAD_ID, IDX, MODE, FILENAME, URL, DATA, SIZE)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (fid, file_chunk_id, chan, message_id, thread_id, idx, mode, filename, url, data, size),
                )
                target.execute("UPDATE CHUNK SET NUM_REC = NUM_REC + 1 WHERE ID = ?", (file_chunk_id,))

        target.commit()
    finally:
        scratch.close()
        target.close()
    return copied


def _local_status(db_path: Path) -> dict:
    """Read-only, local-only (no API call): message count and last-modified
    time of a channel's archive, if it exists."""
    if not db_path.exists():
        return {"archived": False, "message_count": None, "last_modified": None}

    count = _message_count(db_path)
    mtime = datetime.fromtimestamp(db_path.stat().st_mtime, tz=timezone.utc)
    return {
        "archived": True,
        "message_count": count,
        "last_modified": mtime.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def list_status(channels_file: Path, archive_root: Path) -> list[dict]:
    """One row per tracked channel: {id, name, workspace, archived,
    message_count, last_modified}. Entirely local - no API calls."""
    entries = channel_logic.validate(channels_file)
    rows = []
    for entry in entries:
        db_path = channel_dir(archive_root, entry["workspace"], entry["name"]) / "slackdump.sqlite"
        status = _local_status(db_path)
        rows.append({**entry, **status})
    return rows


def sync_catalog_from_local(
    channels_file: Path,
    archive_root: Path,
    cache_dir: Path = catalog_logic.DEFAULT_CACHE_DIR,
) -> dict:
    """Backfills the catalog's last_posted/registered_at purely from local
    archives already on disk - no API calls, safe to run any time (e.g.
    after interrupting a `backup run` mid-flight, when many channels were
    actually backed up by the now-dead process before it had this
    bookkeeping wired in). For each tracked channel: if its local archive
    has real message data, stamp last_posted from MAX(ts); otherwise stamp
    registered_at with now (set_registered_at is idempotent - a no-op if
    a real registered_at is already on record, so this never clobbers a
    true earlier value, it just ensures every channel has *some* recency
    signal). Returns {"last_posted": n, "registered_at": m, "total": t}."""
    entries = channel_logic.validate(channels_file)
    counts = {"last_posted": 0, "registered_at": 0, "total": len(entries)}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for entry in entries:
        db_path = channel_dir(archive_root, entry["workspace"], entry["name"]) / "slackdump.sqlite"
        last_posted = _max_message_ts(db_path)
        if last_posted:
            catalog_logic.update_last_posted(cache_dir, entry["workspace"], entry["id"], last_posted)
            counts["last_posted"] += 1
        else:
            catalog_logic.set_registered_at(cache_dir, entry["workspace"], entry["id"], now)
            counts["registered_at"] += 1

    return counts
