#!/usr/bin/env python3
"""private.json load/save/registration - the private-conversation counterpart
to channel_logic.py's channels.json handling (sat-060; formerly dms.json).

private.json holds every non-public conversation the archive account is
in: DMs and group DMs (kind `dm`, auto-registered nightly) and private
channels the operator opted in to (kind `private_channel`, added only by
`private add`). It is deliberately a SEPARATE file from channels.json, in
the same {id, name, workspace} shape (plus `kind`) channel_logic.validate()/
load()/save() already handle - reused unchanged here rather than duplicated.
Keeping the two files separate is what keeps private content out of every
channels.json-driven (public) digest without any extra filtering logic:
nothing downstream (backup_logic.run, export_logic.select_channels)
distinguishes "channel" from "DM" by file - it only ever sees whichever
tracked-list file it was pointed at.

The `name` is the archive directory slug (backup_logic.channel_dir) and is
never rewritten: `kind` carries the type instead.
"""
from __future__ import annotations

import shlex
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import backup_logic, catalog_logic, channel_logic, selector_logic, slackdump, workspace_logic
from .channel_logic import ChannelError, KIND_DM, KIND_PRIVATE_CHANNEL


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load(private_file: Path) -> list[dict]:
    """channel_logic.load plus a derived `kind` for entries that predate the
    field (id D* or mpdm- name -> dm, else private_channel). Missing
    file -> []. The derived kind is in-memory until the file is next saved."""
    entries = channel_logic.load(private_file)
    return [{**e, "kind": channel_logic.entry_kind(e, default=KIND_PRIVATE_CHANNEL)} for e in entries]


def _dm_name(entry: dict) -> str:
    """A tracked-list entry needs a non-empty `name` (channel_logic.validate()
    requires it, and it doubles as the archive directory slug - see
    backup_logic.channel_dir()). Slack's raw listing gives a group DM a
    usable name already (`mpdm-...`). A plain 1:1 DM's raw name is always
    blank, so it's synthesized from the other participant's user id, which
    Slack's `is_im` entries always carry as `user`."""
    if entry.get("is_im"):
        return f"dm-{entry.get('user') or entry['id']}"
    return entry["name"]


def register_matching(
    workspace_glob: str, private_file: Path, include_group: bool = True,
) -> dict:
    """Bulk-discovers DM (and, unless include_group is False, group-DM)
    conversations across every registered workspace matching
    `workspace_glob`, and reconciles the kind=dm entries of `private_file`
    against them - mirrors channel_logic.register_matching's add/prune shape.
    Always the cheap member-only tier (see slackdump.list_dms).

    Only kind=dm entries are ever pruned: opted-in private channels are
    absent from the DM listing by construction and must survive it. A DM no
    longer present in the fresh listing is pruned as "removed"/"missing" -
    the listing is a complete membership snapshot.

    Returns {"added": [...], "removed": [...], "workspaces_checked": [...],
    "workspaces_skipped_unregistered": [...]}.
    """
    status = workspace_logic.status()
    matched_workspaces = [w for w in status["known"] if selector_logic.matches_selector(workspace_glob, w["name"])]
    workspaces_checked = sorted(w["name"] for w in matched_workspaces if w["registered"])
    workspaces_skipped = sorted(w["name"] for w in matched_workspaces if not w["registered"])

    entries = load(private_file)
    existing = {(e["id"], e["workspace"]) for e in entries}
    added = []
    removed = []

    for workspace in workspaces_checked:
        slackdump.select_workspace_or_die(workspace)
        raw_dms = slackdump.list_dms(include_group=include_group)
        live_ids = {dm["id"] for dm in raw_dms}
        if not live_ids and any(e["workspace"] == workspace and e["kind"] == KIND_DM for e in entries):
            # An empty listing while DMs are tracked is far likelier a
            # transient slackdump/auth failure than every DM closing at once.
            print(f"private register-matching: WARNING {workspace}: empty DM listing; "
                  "pruning skipped for this workspace", file=sys.stderr)
            continue

        for dm in raw_dms:
            if (dm["id"], workspace) in existing:
                continue
            name = _dm_name(dm)
            entries.append({"id": dm["id"], "name": name, "workspace": workspace, "kind": KIND_DM})
            existing.add((dm["id"], workspace))
            added.append({"id": dm["id"], "name": name, "workspace": workspace})

        kept_entries = []
        for entry in entries:
            if entry["workspace"] != workspace or entry["kind"] != KIND_DM or entry["id"] in live_ids:
                kept_entries.append(entry)
                continue
            removed.append({"id": entry["id"], "name": entry["name"], "workspace": workspace, "reason": "missing"})
            existing.discard((entry["id"], workspace))
        entries = kept_entries

    if added or removed:
        channel_logic.save(private_file, entries)

    return {
        "added": added,
        "removed": removed,
        "workspaces_checked": workspaces_checked,
        "workspaces_skipped_unregistered": workspaces_skipped,
    }


def _tracked_ids(*files: Path) -> set[tuple[str, str]]:
    return {(e["id"], e["workspace"]) for f in files for e in channel_logic.load(f)}


def untracked_private_channels(
    workspace_glob: str, private_file: Path, channels_file: Path,
    cache_dir: Path = catalog_logic.DEFAULT_CACHE_DIR,
) -> list[dict]:
    """Every private channel the account is a member of (catalog member and
    is_private) in a registered workspace matching `workspace_glob` that is
    in neither `private_file` nor `channels_file`. Member-only (fast) tier:
    cheap, and the only tier that can say who is a member. Sorted by
    (workspace, name). Returns [{id, name, workspace}, ...]."""
    status = workspace_logic.status()
    workspaces = sorted(
        w["name"] for w in status["known"]
        if w["registered"] and selector_logic.matches_selector(workspace_glob, w["name"])
    )
    tracked = _tracked_ids(private_file, channels_file)
    rows = []
    for workspace in workspaces:
        data = catalog_logic.refresh_fast(workspace, cache_dir=cache_dir)
        for channel_id, ch in data["channels"].items():
            if ch.get("member") and ch.get("is_private") and (channel_id, workspace) not in tracked:
                rows.append({"id": channel_id, "name": ch["name"], "workspace": workspace})
    return sorted(rows, key=lambda r: (r["workspace"], r["name"]))


PROBE_TIMEOUT_SECONDS = 180  # one channel's recent window; a hung call must not stall the nightly run


def probe_activity(workspace: str, channel_id: str, days: int, now: datetime | None = None) -> dict | None:
    """Recent activity of one channel: archives only the last `days` days
    into a throwaway directory (nothing is kept) and reads the result.
    Returns {"count": n, "last": "YYYY-MM-DD" | None}, or None when the
    probe failed (never raises: an unprobeable channel must not abort the
    report). Caller has selected `workspace` already."""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    try:
        with tempfile.TemporaryDirectory(prefix="slackbackup-probe-") as tmp:
            slackdump.archive(channel_id, Path(tmp), time_from=since, timeout=PROBE_TIMEOUT_SECONDS)
            db = Path(tmp) / "slackdump.sqlite"
            if not db.exists():
                return {"count": 0, "last": None}
            count = backup_logic._message_count(db)
            last = backup_logic._max_message_ts(db) if count else None
    except Exception:  # one unprobeable channel must never abort the report
        return None
    return {"count": count, "last": last[:10] if last else None}


def attach_activity(rows: list[dict], days: int, now: datetime | None = None) -> list[dict]:
    """Adds an "activity" key (probe_activity's result) to each row, probing
    one channel at a time, and re-sorts: channels with recent messages first
    (newest last-message first), the rest by (workspace, name)."""
    selected, selected_ok = None, False
    for row in rows:
        if row["workspace"] != selected:
            selected = row["workspace"]
            try:
                slackdump.select_workspace_or_die(selected)
                selected_ok = True
            except SystemExit:  # an expired session in one workspace must not lose the whole report
                selected_ok = False
        row["activity"] = probe_activity(row["workspace"], row["id"], days, now) if selected_ok else None
    rows = sorted(rows, key=lambda r: (r["workspace"], r["name"]))
    live = [r for r in rows if r["activity"] and r["activity"]["count"]]
    rest = [r for r in rows if r not in live]
    # stable sort: newest last-message first, ties keep (workspace, name) order
    live.sort(key=lambda r: r["activity"]["last"] or "", reverse=True)
    return live + rest


def _one_line(text: str) -> str:
    """Collapses every whitespace/line-break run so text can sit in a
    single `# comment` line and never start a new shell line."""
    return " ".join(str(text).split())


def _activity_phrase(activity: dict | None, days: int | None) -> str:
    if days is None:
        return ""
    if activity is None:
        return " - activity unknown"
    if not activity["count"]:
        return f" - no messages in {days}d"
    n = activity["count"]
    return f" - {n} message{'s' if n != 1 else ''} in {days}d, last {activity['last']}"


def render_report_script(rows: list[dict], private_file: str, activity_days: int | None = None) -> str:
    """The untracked-private-channel report as a runnable /bin/sh script
    (sat-ate): per channel a comment (workspace, name, id, recent activity
    when `rows` carry it) then the exact `private add` command, all
    shell-quoted. `report | sh` opts every listed channel in."""
    lines = [
        "#!/bin/sh",
        "# Private channels this account belongs to that are not tracked.",
        "# Run this script (or delete the lines you do not want first) to opt them in.",
    ]
    if not rows:
        lines.append("# (none)")
    for row in rows:
        lines.append("")
        lines.append(
            f"# {_one_line(row['workspace'])} / {_one_line(row['name'])} ({_one_line(row['id'])})"
            f"{_activity_phrase(row.get('activity'), activity_days)}"
        )
        lines.append(
            f"./slackbackup private add {shlex.quote(row['workspace'])} {shlex.quote(row['id'])} "
            f"--private-file {shlex.quote(private_file)}"
        )
    return "\n".join(lines) + "\n"


def add(
    workspace: str, query: str, private_file: Path, channels_file: Path,
    cache_dir: Path = catalog_logic.DEFAULT_CACHE_DIR,
) -> tuple[str, str]:
    """Opts a private channel the account is a member of in to tracking:
    appends it to `private_file` as kind=private_channel. Resolved via the
    member-only catalog. Raises ChannelError for an unknown channel, a
    non-member, a public channel, or one already tracked in `private_file`
    or `channels_file`. Returns (channel_id, channel_name)."""
    query = query.lstrip("#")
    data = catalog_logic.refresh_fast(workspace, cache_dir=cache_dir)
    members = {cid: ch for cid, ch in data["channels"].items() if ch.get("member")}
    matches = [(query, members[query])] if query in members else catalog_logic.match_channels(members, query)
    if not matches:
        if catalog_logic.match_channels(data["channels"], query):
            raise ChannelError(f"'{query}' in '{workspace}' is not a channel this account is a member of")
        raise ChannelError(f"no channel matching '{query}' found in workspace '{workspace}'")
    if len(matches) > 1:
        names = ", ".join(f"{cid} ({ch['name']})" for cid, ch in matches)
        raise ChannelError(f"'{query}' matched more than one channel in '{workspace}': {names}")

    channel_id, channel = matches[0]
    if not channel.get("is_private"):
        raise ChannelError(
            f"'{channel['name']}' in '{workspace}' is a public channel; "
            f"register it with: channel register {workspace} {channel['name']}"
        )
    for path in (private_file, channels_file):
        if (channel_id, workspace) in _tracked_ids(path):
            raise ChannelError(f"'{channel['name']}' ({channel_id}) in '{workspace}' is already tracked in {path}")

    entries = load(private_file)
    entries.append({"id": channel_id, "name": channel["name"], "workspace": workspace, "kind": KIND_PRIVATE_CHANNEL})
    channel_logic.save(private_file, entries)
    catalog_logic.set_registered_at(cache_dir, workspace, channel_id, _now_iso())
    return channel_id, channel["name"]
