#!/usr/bin/env python3
"""One-time migration of ~/slack-exports to the sat-3to naming scheme.

  digest: {prefix}-digest-{as_of}-{month}.json -> {prefix}-digest-{month}.{as_of}.json
  users:  newest {prefix}-users-{as_of}.json   -> {prefix}-users.json
  files:  newest {prefix}-files-{as_of}.json   -> {prefix}-files.json

For f3-pugetsound the literal files `f3-pugetsound-users-{month}.json` and
`f3-pugetsound-files-{month}.json` (written by the old job's {month} bug on
every nightly run) are the newest and become the fixed names. Older dated
users/files snapshots are left in place for `export prune` to clear. A
target that already exists is never overwritten (the source is left and
reported). Every non-directory file the script neither renames nor
recognises as current-scheme (new-scheme digest, dated non-split digest,
fixed users/files/.prev) is reported as STRAY and never touched, e.g.
f3-dm-digest-f3nation-2026-09-05.json and f3-pugetsound-users-2026-08.json.
A literal `-{month}.json` file that is not chosen as newest is reported as
LEFTOVER.

Only the exports folder is touched; ~/slack-backups is never involved.
Dry run by default.

    python3 scripts/migrate-export-names.py            # preview
    python3 scripts/migrate-export-names.py --apply    # do it
"""
import argparse
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from slackbackup import prune_logic  # noqa: E402

DEFAULT_EXPORTS_DIR = Path("~/slack-exports").expanduser()
_LITERAL_MONTH_RE = re.compile(r"^(?P<prefix>.+)-(?P<kind>users|files)-\{month\}\.json$")


def plan_migration(files: list[Path]) -> tuple[list[tuple[Path, Path]], list[str]]:
    """Returns (renames, notes). Pure: looks at names (and mtime only to
    rank a literal-{month} file against dated ones)."""
    files = [f for f in files if f.is_file()]
    names = {f.name for f in files}
    renames: list[tuple[Path, Path]] = []
    notes: list[str] = []
    claimed: set[str] = set()  # targets already planned this run

    def add(src: Path, dst: Path) -> None:
        if dst.name in names or dst.name in claimed:
            notes.append(f"SKIP (target exists, never overwritten): {src.name} -> {dst.name}")
            return
        claimed.add(dst.name)
        renames.append((src, dst))

    snapshots: dict[tuple[str, str], list[tuple[date, Path]]] = {}
    for f in files:
        parsed = prune_logic.parse_name(f.name)
        if parsed is not None and prune_logic._OLD_DIGEST_RE.match(f.name):
            add(f, f.with_name(f"{parsed.prefix}-digest-{parsed.report_month}.{parsed.as_of.isoformat()}.json"))
        elif parsed is not None and parsed.kind in ("users", "files"):
            snapshots.setdefault((parsed.prefix, parsed.kind), []).append((parsed.as_of, f))
        elif (m := _LITERAL_MONTH_RE.match(f.name)):
            # Newest by construction: the old job rewrote it every night.
            mtime = date.fromtimestamp(f.stat().st_mtime)
            snapshots.setdefault((m["prefix"], m["kind"]), []).append((mtime, f))
        elif not _is_current_scheme(f.name, parsed):
            notes.append(f"STRAY (unrecognised, not touched): {f.name}")

    for (prefix, kind), cands in sorted(snapshots.items()):
        # A literal-{month} file wins ties against a dated snapshot of the same day.
        cands.sort(key=lambda c: (c[0], "{month}" in c[1].name))
        add(cands[-1][1], cands[-1][1].with_name(f"{prefix}-{kind}.json"))
        for _, other in cands[:-1]:
            if _LITERAL_MONTH_RE.match(other.name):
                notes.append(f"LEFTOVER (literal {{month}} file not chosen as newest, not touched): {other.name}")
    return renames, notes


def _is_current_scheme(name: str, parsed) -> bool:
    """True for a name this script need not report: a new-scheme digest, a
    dated non-split digest (e.g. f3-dm-digest-{as_of}.json), or a fixed
    users/files/.prev file. Everything else it neither renames nor
    recognises is a STRAY - e.g. f3-dm-digest-f3nation-2026-09-05.json,
    whose `f3nation` makes it match no job's naming."""
    if parsed is not None and parsed.kind == "digest":
        return True
    return bool(prune_logic._NEW_DIGEST_RE.match(name) or prune_logic._FIXED_RE.match(name))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exports-dir", default=str(DEFAULT_EXPORTS_DIR), help=f"defaults to {DEFAULT_EXPORTS_DIR}")
    ap.add_argument("--apply", action="store_true", help="perform the renames (default: dry run)")
    args = ap.parse_args(argv)

    exports_dir = Path(args.exports_dir).expanduser()
    renames, notes = plan_migration(sorted(exports_dir.iterdir()))
    for src, dst in renames:
        print(f"{'rename' if args.apply else 'would rename'}: {src.name} -> {dst.name}")
        if args.apply:
            if dst.exists():  # raced with a nightly run; never overwrite
                print(f"SKIP (target appeared): {dst.name}")
                continue
            src.rename(dst)
    for note in notes:
        print(note)
    digests = sum(1 for s, _ in renames if "-digest-" in s.name)
    print(f"{len(renames)} rename(s) ({digests} digest, {len(renames) - digests} users/files), {len(notes)} note(s)"
          + ("" if args.apply else " - dry run, pass --apply to act"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
