"""Retention for ~/slack-exports snapshot files (sat-3to; replaces the sat-v4t
daily/weekly/monthly tiers).

Pure planning + one tiny apply step; no CLI, no Slack, no archive access.
~/slack-backups is never involved. The exports folder is an upload set for an
LLM, so it should hold about one digest per report month per job.

Digests: group = (prefix, report_month); report_month is absent for a
non-split dated digest such as f3-dm-digest-{as_of}. Keep the newest VALID
snapshot plus every snapshot whose as_of is within KEEP_RECENT_DAYS of today
(a short grace window so a bad nightly run can be compared/rolled back).
Both the old `{prefix}-digest-{as_of}-{month}` and the new
`{prefix}-digest-{month}.{as_of}` names are grouped together, so pruning is
safe in the middle of the rename migration.

Users: the fixed `{prefix}-users.json` is the live file; dated
`{prefix}-users-{as_of}.json` snapshots are deletable once it exists and
parses, otherwise left alone.

Files: the fixed `{prefix}-files.json` sidecar and its `.prev.json` copy are
cumulative and cannot be regenerated, so they are never touched. Dated
`{prefix}-files-{as_of}.json` snapshots are deleted only with include_files,
and only when the fixed sidecar exists and parses.

Safety: candidates are validated lazily (must parse as a JSON object); an
invalid file is never deleted, and a group with no valid snapshot is reported
as a gap and left entirely alone. Unrecognised names (and llm-context/) are
never touched.
"""
import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Callable, Optional

KEEP_RECENT_DAYS = 14

_DATE = r"(?P<d>\d{4}-\d{2}-\d{2})"
_MONTH = r"(?P<m>\d{4}-\d{2})"
# Order matters only for readability: the three patterns cannot match the same name.
_OLD_DIGEST_RE = re.compile(rf"^(?P<prefix>.+)-(?P<kind>digest)-{_DATE}-{_MONTH}\.json$")
_NEW_DIGEST_RE = re.compile(rf"^(?P<prefix>.+)-(?P<kind>digest)-{_MONTH}\.{_DATE}\.json$")
_SNAPSHOT_RE = re.compile(rf"^(?P<prefix>.+)-(?P<kind>digest|users|files)-{_DATE}\.json$")
# Fixed-name (undated) users file and files sidecar, plus the sidecar's .prev copy.
_FIXED_RE = re.compile(r"^(?P<prefix>.+)-(?P<kind>users|files)(?P<prev>\.prev)?\.json$")


@dataclass(frozen=True)
class Parsed:
    prefix: str
    kind: str
    as_of: date
    report_month: Optional[str]


def parse_name(name: str) -> Optional[Parsed]:
    """Parses a snapshot filename in either digest naming scheme (or the
    users/files/dm-digest `{prefix}-{kind}-{as_of}.json` form). Returns None
    for anything else (placeholders, directories, other file families)."""
    for pattern in (_OLD_DIGEST_RE, _NEW_DIGEST_RE, _SNAPSHOT_RE):
        m = pattern.match(name)
        if not m:
            continue
        try:
            as_of = date.fromisoformat(m["d"])
        except ValueError:
            return None
        return Parsed(m["prefix"], m["kind"], as_of, m.groupdict().get("m"))
    return None


@dataclass
class PrunePlan:
    keep: dict[Path, list[str]] = field(default_factory=dict)  # path -> reasons
    delete: list[Path] = field(default_factory=list)
    skipped: list[Path] = field(default_factory=list)   # not a pruned family; never touched
    invalid: list[Path] = field(default_factory=list)   # failed validation; never deleted
    notes: list[str] = field(default_factory=list)      # informational (dated snapshots kept: no fixed file yet)
    gaps: list[str] = field(default_factory=list)       # as_of months with files but no valid keeper


def is_valid_snapshot(path: Path) -> bool:
    try:
        return isinstance(json.loads(path.read_text()), dict)
    except (OSError, ValueError):
        return False


def plan_prune(
    files: list[Path],
    today: date,
    include_files: bool = False,
    validate: Callable[[Path], bool] = is_valid_snapshot,
) -> PrunePlan:
    plan = PrunePlan()
    groups: dict[tuple, list[tuple[Parsed, Path]]] = {}
    present = {p.name for p in files if p.is_file()}
    fixed_paths = {p.name: p for p in files if p.is_file() and _FIXED_RE.match(p.name)}
    for path in files:
        parsed = parse_name(path.name) if path.is_file() else None
        if parsed is None or (parsed.kind == "files" and not include_files):
            plan.skipped.append(path)
            continue
        groups.setdefault((parsed.prefix, parsed.kind, parsed.report_month), []).append((parsed, path))

    valid_cache: dict[Path, bool] = {}

    def is_valid(path: Path) -> bool:
        if path not in valid_cache:
            valid_cache[path] = validate(path)
            if not valid_cache[path]:
                plan.invalid.append(path)
                keep(path, "invalid-untouched")
        return valid_cache[path]

    def keep(path: Path, reason: str) -> None:
        plan.keep.setdefault(path, []).append(reason)

    def fixed_ok(prefix: str, kind: str) -> bool:
        name = f"{prefix}-{kind}.json"
        return name in present and validate(fixed_paths[name])

    for (prefix, kind, report_month), members in sorted(groups.items(), key=lambda kv: str(kv[0])):
        label = f"{prefix} {kind}" + (f" {report_month}" if report_month else "")
        members.sort(key=lambda c: (c[0].as_of, c[1].name))

        if kind in ("users", "files"):
            # Dated snapshots superseded by the fixed file; keep them all
            # until that file exists and is readable.
            if fixed_ok(prefix, kind):
                plan.delete.extend(path for _, path in members if is_valid(path))
            else:
                plan.notes.append(f"{label}: fixed {prefix}-{kind}.json missing or unreadable; dated snapshots kept")
                for _, path in members:
                    keep(path, "no-fixed-file")
            continue

        for parsed, path in members:
            if (today - parsed.as_of).days <= KEEP_RECENT_DAYS:
                keep(path, "recent")
        newest = next((c for c in reversed(members) if is_valid(c[1])), None)
        if newest is None:
            plan.gaps.append(f"{label}: no valid snapshot")
            for _, path in members:
                keep(path, "gap")
            continue
        keep(newest[1], "newest")

        for _, path in members:
            # An unreadable file is never deleted, even when superseded.
            if path not in plan.keep and is_valid(path):
                plan.delete.append(path)

    return plan


def apply_plan(plan: PrunePlan) -> int:
    for path in plan.delete:
        path.unlink()
    return len(plan.delete)
