#!/usr/bin/env python3
"""Thin subprocess wrapper around the `slackdump` binary. Every call to the
binary in this project goes through here so call sites stay one-liners and
so tests can monkeypatch `_run` instead of mocking subprocess directly.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path


# Timeouts (SlackBackup sat-hh0). Observed 2026-08-09: `slackdump tools
# dedupe -mode message-key -execute` pegged at 100% CPU for 24+ minutes on a
# 966-message channel (weasel-shakers, similar scale, deduped in 185s for
# comparison) - a genuine algorithmic hang in slackdump itself, not
# I/O-blocked or WSL2-host-sleep (a separate, cosmetic wall-clock-gap
# phenomenon also seen the same night). Nothing bounded it: these calls ran
# via subprocess.run with no timeout, so one pathological channel could
# block an entire nightly run indefinitely. dedupe is a local sqlite-only
# operation (no network) and should always be fast even on large channels,
# so it gets a tight bound; archive/resume do real network I/O + file
# downloads and can legitimately run long on a channel's first-ever full
# archive, so they get generous bounds. All three are MODIFIABLE - tune if
# a legitimately large channel starts tripping one.
DEDUPE_TIMEOUT_SECONDS = 900  # 15 min - local-only; should be seconds normally
# 1 hour. Measured 2026-12-05 (sat-ax0): a full -threads sweep of f3seattle/2nd-f
# (79 known threads) took 72s, the p90d "recent" scan 42s - cost scales with
# thread count, ~1s/thread, so even a 1000-thread channel stays well inside this.
RESUME_TIMEOUT_SECONDS = 3600
ARCHIVE_TIMEOUT_SECONDS = 7200  # 2 hours - first-ever full history + files


# Thread re-scan modes for resume() (sat-ax0). Plain `resume` only re-reads
# the p1w lookback window, so late replies to older threads are never fetched.
# `-threads` re-reads every known thread regardless of -lookback.
THREAD_SCAN_RECENT = "recent"  # -threads, skipping threads quiet for > STALE_THREAD_WINDOW
THREAD_SCAN_FULL = "full"  # -threads over every known thread (periodic sweep / backfill)
THREAD_SCAN_MODES = (THREAD_SCAN_RECENT, THREAD_SCAN_FULL)
# ISO 8601 duration for -skip-stale-threads: threads whose latest reply is older
# than this are skipped in "recent" mode. 90 days is the user's explicit decision
# (sat-ax0), not 30.
STALE_THREAD_WINDOW = "p90d"


# sat-55f: a near-zero retention makes slackdump treat its channel cache as
# always expired, so `list channels` always hits the API. See _list_raw().
CHAN_CACHE_BYPASS_RETENTION = "1ns"


class SlackdumpError(RuntimeError):
    pass


def _run(args: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["slackdump", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        # subprocess.run already killed the child before raising this -
        # nothing left running to clean up.
        raise SlackdumpError(
            f"slackdump {' '.join(args)} timed out after {timeout}s (killed)"
        ) from exc


def select_workspace_or_die(workspace: str) -> None:
    """Tries `workspace` as-is, then with/without a '.slack.com' suffix -
    slackdump registers workspaces under either form depending on how they
    were imported, and a raw `-workspace` flag does not retry both forms
    itself (see docs/references/slackdump-cli-notes.md).
    """
    candidates = [workspace]
    if workspace.endswith(".slack.com"):
        candidates.append(workspace[: -len(".slack.com")])
    else:
        candidates.append(workspace + ".slack.com")

    for candidate in candidates:
        if _run(["workspace", "select", candidate]).returncode == 0:
            return
    raise SlackdumpError(
        f"could not select workspace '{workspace}' (tried as given, and with/without .slack.com)"
    )


def workspace_list() -> str:
    return _run(["workspace", "list"]).stdout


def workspace_import(env_file: Path) -> None:
    result = _run(["workspace", "import", str(env_file)])
    if result.returncode != 0:
        raise SlackdumpError(f"slackdump workspace import failed: {result.stderr}")


def _list_raw(member_only: bool) -> list[dict]:
    """`list channels [-member-only] -format JSON`, unfiltered. Always
    bypasses slackdump's own internal channel-list cache
    (~/.cache/slackdump/channels-<teamid>.cache, 20-minute default): it is
    ONE file per workspace shared by both tiers, so a -member-only call
    followed within 20 minutes by a full call returned the member-only list
    (and vice versa) - the sat-55f "truncated full listing" seen nightly
    since 2026-08-10, which also promoted every channel to member=True in
    the catalog. -no-chan-cache alone does NOT stop the cached read in
    slackdump 4.4.2; -chan-cache-retention 1ns does (verified A/B, sat-55f).
    Both are passed. We maintain our own catalog cache already, so
    slackdump's internal one is pure redundant risk. Always passes -no-json
    so it doesn't also drop a `channels-<team>.json` file into the current
    directory as a side effect.

    Shared by list_channels() (which filters DMs OUT) and list_dms() (which
    filters everything else out) - one subprocess call, two views of the
    same raw listing, so neither caller pays for a second API round trip.
    """
    args = [
        "list", "channels", "-format", "JSON", "-no-json",
        "-no-chan-cache", "-chan-cache-retention", CHAN_CACHE_BYPASS_RETENTION,
    ]
    if member_only:
        args.append("-member-only")
    result = _run(args)
    if result.returncode != 0:
        raise SlackdumpError(f"slackdump list channels failed: {result.stderr}")
    text = result.stdout.strip()
    return json.loads(text) if text else []


def list_channels(member_only: bool) -> list[dict]:
    """Real channels only - never a DM. Confirmed empirically (even with
    -member-only): the raw listing also returns DM conversations -
    is_channel:false, blank name, id prefixed D instead of C. Multi-person
    DMs (group chats) are sneakier: Slack reports is_channel:true for them
    too, with a C-prefixed id - the only reliable signal is the name, which
    Slack always prefixes "mpdm-" and embeds the real usernames of every
    participant in (a privacy leak, not just noise, if these slip into
    channels.json). Filter both out here so no caller (catalog/channel
    registration) ever sees them, on either tier. See list_dms() for the
    complementary view that surfaces exactly what this filters out.
    """
    entries = _list_raw(member_only)
    return [e for e in entries if e.get("is_channel") and not e.get("name", "").startswith("mpdm-")]


def list_dms(include_group: bool = True) -> list[dict]:
    """Plain (`is_im`) and, unless `include_group` is False, group
    (`is_mpim`/`mpdm-`-named) DM conversations - the complement of
    list_channels()'s filter, see there for the raw-shape details. Always
    uses the cheap member-only tier: a DM/group-DM conversation only
    appears in a listing you're a member of by definition (there is no
    "public DM" to discover via the expensive full-tier scan), so there is
    never a reason to pay list_channels'/register_matching's full-scan cost
    here.
    """
    entries = _list_raw(member_only=True)
    ims = [e for e in entries if e.get("is_im")]
    if not include_group:
        return ims
    mpims = [e for e in entries if e.get("is_mpim") or e.get("name", "").startswith("mpdm-")]
    return ims + mpims


def list_users(workspace: str) -> list[dict]:
    """`list users -format JSON -workspace <workspace>`, raw Slack user
    objects (same shape `_clean_user` already consumes from `convert -f
    export`'s users.json) - one call per workspace, independent of any
    channel's own archive. See export_logic.build_user_profiles(): this
    replaces piggybacking the full-roster export on a single "representative"
    archived channel, which broke once archive()/resume() started passing
    -channel-users (a DM's own roster is just its 1-3 participants).
    """
    result = _run(["list", "users", "-format", "JSON", "-no-json", "-workspace", workspace])
    if result.returncode != 0:
        raise SlackdumpError(f"slackdump list users failed: {result.stderr}")
    text = result.stdout.strip()
    return json.loads(text) if text else []


def search_files(term: str, out_dir: Path) -> bool:
    return _run(["search", "files", "-o", str(out_dir), term]).returncode == 0


def search_messages(query_terms: list[str], out_dir: Path) -> bool:
    return _run(["search", "messages", "-o", str(out_dir), *query_terms]).returncode == 0


def archive(channel_id: str, out_dir: Path, time_from: str | None = None, timeout: float | None = None) -> None:
    """`time_from` (YYYY-MM-DDTHH:MM:SS, UTC) limits the fetch to messages at
    or after it - used by the untracked-private-channel activity probe
    (sat-ate); the normal backup path leaves it None. `timeout` overrides
    the (long) archive timeout for such short probes."""
    # -channel-users: skip fetching the full workspace user directory into
    # this channel's own S_USER table - confirmed (sat-c69) to dominate
    # archive/resume time on a large workspace (11k+ users, ~150-250s/channel
    # vs ~13-15s on a small one) regardless of the channel's own size. Safe
    # once export_logic.build_user_profiles() gets the full roster from its
    # own dedicated slackdump.list_users() call instead of a channel's cache.
    time_args = ["-time-from", time_from] if time_from else []
    result = _run(
        ["archive", "-channel-users", *time_args, "-o", str(out_dir), channel_id],
        timeout=timeout or ARCHIVE_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise SlackdumpError(f"slackdump archive failed: {result.stderr}")


def resume(channel_dir: Path, thread_scan: str = THREAD_SCAN_RECENT) -> None:
    # -dedupe deliberately never passed: confirmed to delete thread-root
    # rows (SlackBackup-d3r). Accept duplicate rows across resume cycles -
    # dedupe(), below, cleans them up as a separate, verified-safe step.
    # -channel-users: see archive()'s comment above - same rationale.
    if thread_scan not in THREAD_SCAN_MODES:
        raise ValueError(f"unknown thread_scan mode: {thread_scan!r}")
    args = ["resume", "-channel-users", "-threads"]
    if thread_scan == THREAD_SCAN_RECENT:
        args += ["-skip-stale-threads", STALE_THREAD_WINDOW]
    result = _run([*args, str(channel_dir)], timeout=RESUME_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise SlackdumpError(f"slackdump resume failed: {result.stderr}")


def dedupe(channel_dir: Path) -> int:
    """Removes duplicate MESSAGE/CHANNEL/CHANNEL_USER/FILE rows that
    `resume`'s lookback window re-inserts every cycle (SlackBackup-9hq).
    Returns the number of message rows removed.

    This is the standalone `slackdump tools dedupe` command, NOT the buggy
    `resume -dedupe` flag `resume()` above deliberately avoids - confirmed
    (2026-08-08, sat-9hq) on a real archive that `-mode message-key -execute`
    here collapses duplicate rows down to one per distinct message `ts`
    while leaving IS_PARENT=1 thread-root rows intact, unlike the inline
    flag's confirmed thread-root-deletion bug. `-mode message-key` (vs.
    the default `exact`) collapses by (channel, ts) even if Slack-regenerated
    fields differ between fetches, keeping the latest copy.
    """
    result = _run(
        ["tools", "dedupe", "-mode", "message-key", "-execute", str(channel_dir)],
        timeout=DEDUPE_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise SlackdumpError(f"slackdump tools dedupe failed: {result.stderr}")
    for line in result.stdout.splitlines():
        if line.startswith("Removed messages:"):
            count_text = line.split(":", 1)[1].strip()
            try:
                return int(count_text)
            except ValueError:
                # A future/different slackdump build changing this line's
                # format (e.g. adding a trailing annotation) must not abort
                # the whole nightly batch over one channel's dedupe count -
                # treat as SlackdumpError so every existing caller's
                # except-and-skip handling covers it too.
                raise SlackdumpError(
                    f"slackdump tools dedupe: unparseable 'Removed messages' line: {line!r}"
                )
    return 0


def convert_export(channel_dir: Path, out_dir: Path) -> None:
    """`convert -f export` takes the archive *directory* (containing
    slackdump.sqlite) as its source, not the .sqlite file path itself.

    -files=false: the digest pipeline is text-only and never reads the
    export's copied attachments - export_logic reads file blobs straight
    from the archive's own __uploads/ + FILE table (_load_channel_files),
    independent of convert. Without this flag, convert copies every
    attachment and aborts the whole channel (exit 006) the moment one
    referenced blob is missing on disk (e.g. manually deleted to reclaim
    space) - "copy error: file ID=...: file does not exist" - even though
    file *metadata* in the message JSON is unaffected either way (sat-tdv)."""
    result = _run(["convert", "-f", "export", "-files=false", "-o", str(out_dir), str(channel_dir)])
    if result.returncode != 0 and "empty users data base" in (result.stderr or ""):
        result = _convert_with_stub_user(channel_dir, out_dir)
    if result.returncode != 0:
        raise SlackdumpError(f"slackdump convert -f export failed: {result.stderr}")


def _convert_with_stub_user(channel_dir: Path, out_dir: Path) -> subprocess.CompletedProcess:
    """Retry convert on a temp COPY of the archive with one stub S_USER row.

    -channel-users only stores users that authored messages; a channel whose
    messages are all bot posts (no `user` field) leaves S_USER empty and
    convert refuses ("empty users data base"), dropping real messages from
    every digest (sat-1aq). The real archive is never modified. The stub is
    never matched by a message, so it only satisfies convert's non-empty check.
    """
    src = channel_dir / "slackdump.sqlite"
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy2(src, Path(tmp) / "slackdump.sqlite")
        conn = sqlite3.connect(Path(tmp) / "slackdump.sqlite")
        try:
            # convert reads users only from type-3 (users) chunks.
            sess = conn.execute("SELECT MIN(SESSION_ID) FROM CHUNK").fetchone()[0] or 1
            cur = conn.execute(
                "INSERT INTO CHUNK (UNIX_TS, SESSION_ID, TYPE_ID, NUM_REC, FINAL) VALUES (0, ?, 3, 1, 1)",
                (sess,),
            )
            conn.execute(
                "INSERT INTO S_USER (ID, CHUNK_ID, IDX, USERNAME, DATA) VALUES (?, ?, 0, ?, ?)",
                ("U00STUBUSER", cur.lastrowid, "stub",
                 json.dumps({"id": "U00STUBUSER", "name": "stub", "deleted": False}).encode()),
            )
            conn.commit()
        finally:
            conn.close()
        return _run(["convert", "-f", "export", "-files=false", "-o", str(out_dir), tmp])
