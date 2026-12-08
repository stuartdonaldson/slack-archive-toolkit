"""Retention for ~/slack-exports snapshot files (sat-3to; replaces the sat-v4t
daily/weekly/monthly tiers).

Pure planning + one tiny apply step; no CLI, no Slack, no archive access.
~/slack-backups is never involved. The exports folder is an upload set for an
LLM, so it should hold about one digest per report month per job.

Digests: group = (prefix, report_month); report_month is absent for a
non-split dated digest such as f3-private-digest-{as_of}. Keep the newest VALID
snapshot plus every snapshot whose as_of is within KEEP_RECENT_DAYS of today
(a short grace window so a bad nightly run can be compared/rolled back).
A newest snapshot whose export_scope.from is after the 1st of its report
month is partial (a window that started mid-month) and must not supersede an
older complete one, so the newest snapshot that covers the whole month is
kept as well. Unreadable coverage counts as complete.
Both the old `{prefix}-digest-{as_of}-{month}` and the new
`{prefix}-digest-{month}.{as_of}` names are grouped together, so pruning is
safe in the middle of the rename migration.

Layout (Option A): the exports folder top level is the upload set, so it holds
exactly one digest per group - the newest. A superseded snapshot still inside
the recent window is MOVED to `previous/` (same name; rollback only, never
uploaded) instead of staying beside it; past the window it is deleted. When the
newest is partial, the newest complete snapshot stays at top level too: neither
alone covers the report month (the partial one lacks its start, the complete
one lacks its end), so both are read. previous/ is scanned as well, so a file
that is really the newest is moved back up and a second run changes nothing.
Only digests are moved; users/files snapshots are never placed in previous/.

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
# Retired job families kept as history (sat-060: f3-dm-* was replaced by
# f3-private-*). Their snapshots are never moved, deleted or reported.
FROZEN_PREFIXES = frozenset({"f3-dm"})
PREVIOUS_DIR = "previous"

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
    move: list[tuple[Path, Path]] = field(default_factory=list)  # (src, dst): into or out of previous/
    skipped: list[Path] = field(default_factory=list)   # not a pruned family; never touched
    invalid: list[Path] = field(default_factory=list)   # failed validation; never deleted
    notes: list[str] = field(default_factory=list)      # informational (dated snapshots kept: no fixed file yet)
    gaps: list[str] = field(default_factory=list)       # as_of months with files but no valid keeper


def inspect_snapshot(path: Path) -> Optional[Optional[str]]:
    """One parse per file: None when the file is not a JSON object; else the
    digest's export_scope.from date string (None when absent/unbounded)."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    scope = doc.get("export_scope")
    frm = scope.get("from") if isinstance(scope, dict) else None
    return frm if isinstance(frm, str) else ""   # "" = valid, coverage unknown/unbounded


def is_valid_snapshot(path: Path) -> bool:
    return inspect_snapshot(path) is not None


def list_files(exports_dir: Path) -> list[Path]:
    """Top-level entries plus the contents of previous/ (if present)."""
    files = sorted(exports_dir.iterdir())
    prev = exports_dir / PREVIOUS_DIR
    if prev.is_dir():
        files += sorted(prev.iterdir())
    return files


def _in_previous(path: Path) -> bool:
    return path.parent.name == PREVIOUS_DIR


def _top_dir(path: Path) -> Path:
    return path.parent.parent if _in_previous(path) else path.parent


def plan_prune(
    files: list[Path],
    today: date,
    include_files: bool = False,
    inspect: Callable[[Path], Optional[str]] = inspect_snapshot,
) -> PrunePlan:
    plan = PrunePlan()
    groups: dict[tuple, list[tuple[Parsed, Path]]] = {}
    present = {p.name for p in files if p.is_file() and not _in_previous(p)}
    fixed_paths = {p.name: p for p in files if p.is_file() and not _in_previous(p) and _FIXED_RE.match(p.name)}
    for path in files:
        parsed = parse_name(path.name) if path.is_file() else None
        if parsed is not None and _in_previous(path) and parsed.kind != "digest":
            parsed = None  # only digests live in previous/
        if parsed is None or parsed.prefix in FROZEN_PREFIXES or (parsed.kind == "files" and not include_files):
            plan.skipped.append(path)
            continue
        groups.setdefault((parsed.prefix, parsed.kind, parsed.report_month), []).append((parsed, path))

    inspected: dict[Path, Optional[str]] = {}

    def is_valid(path: Path) -> bool:
        if path not in inspected:
            inspected[path] = inspect(path)
            if inspected[path] is None:
                plan.invalid.append(path)
                keep(path, "invalid-untouched")
        return inspected[path] is not None

    def is_complete(parsed: Parsed, path: Path) -> bool:
        """Covers the whole report month (coverage unreadable counts as complete)."""
        frm = inspected[path]
        return parsed.report_month is None or not frm or frm <= f"{parsed.report_month}-01"

    def keep(path: Path, reason: str) -> None:
        plan.keep.setdefault(path, []).append(reason)

    def fixed_ok(prefix: str, kind: str) -> bool:
        name = f"{prefix}-{kind}.json"
        return name in present and is_valid(fixed_paths[name])

    no_fixed: list[str] = []
    for (prefix, kind, report_month), members in sorted(groups.items(), key=lambda kv: str(kv[0])):
        label = f"{prefix} {kind}" + (f" {report_month}" if report_month else "")
        # A top-level copy outranks a same-dated previous/ copy as "newest".
        members.sort(key=lambda c: (c[0].as_of, not _in_previous(c[1]), c[1].name))

        if kind in ("users", "files"):
            # Dated snapshots superseded by the fixed file; keep them all
            # until that file exists and is readable.
            if fixed_ok(prefix, kind):
                plan.delete.extend(path for _, path in members if is_valid(path))
            else:
                no_fixed.append(f"{prefix}-{kind}")
                for _, path in members:
                    keep(path, "no-fixed-file")
            continue

        newest = next((c for c in reversed(members) if is_valid(c[1])), None)
        if newest is None:
            plan.gaps.append(f"{label}: no valid snapshot")
            for _, path in members:
                keep(path, "gap")
            continue
        top = {newest[1]}   # paths that belong at top level
        keep(newest[1], "newest")
        if not is_complete(*newest):
            full = next((c for c in reversed(members) if is_valid(c[1]) and is_complete(*c)), None)
            if full:
                keep(full[1], "newest-complete")
                top.add(full[1])
        for parsed, path in members:
            if (today - parsed.as_of).days <= KEEP_RECENT_DAYS:
                keep(path, "recent")

        for _, path in members:
            if not is_valid(path):
                continue  # unreadable: never deleted or moved, even when superseded
            if path not in plan.keep:
                plan.delete.append(path)
                continue
            if (path in top) != _in_previous(path):
                continue  # already where it belongs
            dst = _top_dir(path) / (path.name if path in top else f"{PREVIOUS_DIR}/{path.name}")
            if dst.exists():
                plan.notes.append(f"{path.name}: not moved, {dst.parent.name}/ already has that name")
                continue
            plan.move.append((path, dst))

    if no_fixed:
        plan.notes.append(
            f"{len(no_fixed)} users/files families have no fixed file yet (dated snapshots kept): "
            + ", ".join(sorted(no_fixed))
        )
    return plan


def apply_plan(plan: PrunePlan) -> int:
    for path in plan.delete:
        path.unlink()
    for src, dst in plan.move:
        dst.parent.mkdir(exist_ok=True)
        src.rename(dst)
    return len(plan.delete) + len(plan.move)
