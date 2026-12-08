#!/usr/bin/env python3
"""One-time migration to the private register (sat-060).

  1. dms.json -> private.json, every entry gaining `kind` (id D* or
     mpdm- name -> dm, else private_channel). Names/ids are unchanged
     (the name is the archive directory slug), so ~/slack-backups needs no move.
  2. each --move-from-channels WORKSPACE/NAME entry (default
     f3pugetsound/admin-itqs) moves from channels.json into private.json as
     kind=private_channel.
  3. jobs/f3-dm-digest.json -> jobs/f3-private-digest.json with
     channels_file dms.json -> private.json and the f3-dm- output names
     (out, users_out, files_out) -> f3-private-.

Ordering guarantee: a target is written (and re-read) before its source is
changed or deleted, so an interrupted run never loses data; re-running is
safe (steps whose source is gone are reported as already done). ~/slack-
exports is not touched: existing f3-dm-* outputs stay as history (export
prune ignores that family). Past digests keep admin-itqs (no scrubbing).

    python3 scripts/migrate-to-private.py --dry-run     # preview
    python3 scripts/migrate-to-private.py               # do it
Paths default to the repo's dms.json / private.json / channels.json / jobs/.
"""
import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from slackbackup import channel_logic, private_logic  # noqa: E402

OLD_JOB, NEW_JOB = "f3-dm-digest.json", "f3-private-digest.json"


def migrate(
    dms_file: Path, private_file: Path, channels_file: Path, jobs_dir: Path,
    move_from_channels: list[str], dry_run: bool,
) -> tuple[int, list[str]]:
    """Returns (exit_code, report lines). Nothing is written when dry_run."""
    out: list[str] = []
    say = out.append
    tag = "[dry-run] would " if dry_run else ""

    # --- 1. dms.json -> private.json
    if dms_file.exists() and private_file.exists():
        return 1, [f"ERROR: both {dms_file} and {private_file} exist; resolve by hand (nothing changed)"]
    if dms_file.exists():
        entries = private_logic.load(dms_file)
        say(f"{tag}write {private_file} with {len(entries)} entries "
            f"({sum(e['kind'] == 'dm' for e in entries)} dm, "
            f"{sum(e['kind'] == 'private_channel' for e in entries)} private_channel) from {dms_file}")
    elif private_file.exists():
        entries = private_logic.load(private_file)
        say(f"{dms_file} already migrated; {private_file} has {len(entries)} entries")
    else:
        return 1, [f"ERROR: neither {dms_file} nor {private_file} exists (nothing changed)"]

    # --- 2. move private channels out of channels.json
    channels = channel_logic.load(channels_file)
    moved = []
    for spec in move_from_channels:
        workspace, _, name = spec.partition("/")
        hit = next((c for c in channels if c["workspace"] == workspace and c["name"] == name), None)
        if hit is None:
            say(f"{spec}: not in {channels_file} (already moved?)")
            continue
        moved.append(hit)
        if not any(e["id"] == hit["id"] and e["workspace"] == workspace for e in entries):
            entries.append({"id": hit["id"], "name": name, "workspace": workspace, "kind": "private_channel"})
        say(f"{tag}move {spec} ({hit['id']}) from {channels_file} to {private_file} as private_channel")

    if moved and len(moved) == len(channels):
        return 1, [f"ERROR: moving {', '.join(move_from_channels)} would leave {channels_file} empty (nothing changed)"]

    # --- 3. job file
    old_job, new_job = jobs_dir / OLD_JOB, jobs_dir / NEW_JOB
    job_doc = None
    if old_job.exists() and new_job.exists():
        return 1, [f"ERROR: both {old_job} and {new_job} exist; resolve by hand (nothing changed)"]
    if old_job.exists():
        job_doc = json.loads(old_job.read_text())
        cf = job_doc.get("channels_file")
        if isinstance(cf, str) and Path(cf).name == "dms.json":
            job_doc["channels_file"] = str(Path(cf).with_name("private.json"))
        for key in ("out", "users_out", "files_out"):
            if key in job_doc:
                job_doc[key] = job_doc[key].replace("f3-dm-", "f3-private-")
        say(f"{tag}write {new_job} (channels_file={job_doc.get('channels_file')}) and remove {old_job}")
    else:
        say(f"{old_job} not present (already migrated or no job)")

    if dry_run:
        return 0, out

    # Writes: targets first, verified, then sources.
    if dms_file.exists() or moved:
        channel_logic.save(private_file, entries)
        if private_logic.load(private_file) != entries:
            return 1, out + [f"ERROR: {private_file} read-back mismatch; sources left untouched"]
    if dms_file.exists():
        dms_file.unlink()
        say(f"removed {dms_file}")
    if moved:
        moved_keys = {(m["id"], m["workspace"]) for m in moved}
        channel_logic.save(channels_file, [c for c in channels if (c["id"], c["workspace"]) not in moved_keys])
    if job_doc is not None:
        tmp = new_job.with_suffix(".tmp")
        tmp.write_text(json.dumps(job_doc, indent=2) + "\n")
        tmp.replace(new_job)
        if json.loads(new_job.read_text()) != job_doc:
            return 1, out + [f"ERROR: {new_job} read-back mismatch; {old_job} left in place"]
        old_job.unlink()
    say("done")
    return 0, out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dms-file", type=Path, default=REPO / "dms.json")
    ap.add_argument("--private-file", type=Path, default=REPO / "private.json")
    ap.add_argument("--channels-file", type=Path, default=REPO / "channels.json")
    ap.add_argument("--jobs-dir", type=Path, default=REPO / "jobs")
    ap.add_argument("--move-from-channels", action="append", metavar="WORKSPACE/NAME",
                    help="private channel to move from channels.json (repeatable; default f3pugetsound/admin-itqs)")
    ap.add_argument("--dry-run", action="store_true", help="report what would change; write nothing")
    args = ap.parse_args(argv)
    code, lines = migrate(
        args.dms_file, args.private_file, args.channels_file, args.jobs_dir,
        args.move_from_channels or ["f3pugetsound/admin-itqs"], args.dry_run,
    )
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main())
