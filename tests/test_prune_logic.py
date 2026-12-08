"""Tests for prune_logic (newest-per-report-month retention of ~/slack-exports
snapshots, sat-3to) and the `export prune` CLI handler.

today is pinned to 2026-11-20 unless a test says otherwise; the recent
window is as_of >= 2026-11-06 (14 days).
"""
import argparse
import json
from datetime import date
from pathlib import Path

from slackbackup import export, prune_logic

TODAY = date(2026, 11, 20)


def _digest(tmp_path, as_of, month="2026-05", prefix="f3-dev", content="{}"):
    p = tmp_path / f"{prefix}-digest-{as_of}-{month}.json"
    p.write_text(content)
    return p


def _plan(tmp_path, **kw):
    kw.setdefault("today", TODAY)
    return prune_logic.plan_prune(sorted(tmp_path.iterdir()), **kw)


def _names(paths):
    return sorted(p.name for p in paths)


# ---- parse_name -----------------------------------------------------------

def test_parse_old_digest_scheme():
    p = prune_logic.parse_name("f3-dev-digest-2026-08-17-2026-05.json")
    assert (p.prefix, p.kind, p.as_of, p.report_month) == ("f3-dev", "digest", date(2026, 8, 17), "2026-05")


def test_parse_new_digest_scheme():
    p = prune_logic.parse_name("f3-pugetsound-digest-2026-11.2026-11-05.json")
    assert (p.prefix, p.kind, p.as_of, p.report_month) == ("f3-pugetsound", "digest", date(2026, 11, 5), "2026-11")


def test_parse_dm_digest_and_users_have_no_report_month():
    d = prune_logic.parse_name("f3-private-digest-2026-11-01.json")
    u = prune_logic.parse_name("f3-dev-users-2026-08-19.json")
    assert (d.prefix, d.kind, d.report_month) == ("f3-private", "digest", None)
    assert (u.prefix, u.kind, u.report_month) == ("f3-dev", "users", None)


def test_parse_unrecognised_names_return_none():
    for name in (
        "f3-pugetsound-users-{month}.json",
        "f3-private-digest-f3nation-2026-09-05.json",
        "llm-context",
        "notes.txt",
    ):
        assert prune_logic.parse_name(name) is None


# ---- digest retention: newest valid + anything within 14 days ---------------

def test_keeps_newest_and_everything_within_14_days(tmp_path):
    # TODAY 2026-11-20: cutoff is as_of >= 2026-11-06.
    for d in ("2026-10-01", "2026-10-30", "2026-11-05", "2026-11-06", "2026-11-12", "2026-11-19"):
        _digest(tmp_path, d)
    plan = _plan(tmp_path)
    assert _names(plan.delete) == [
        "f3-dev-digest-2026-10-01-2026-05.json",
        "f3-dev-digest-2026-10-30-2026-05.json",
        "f3-dev-digest-2026-11-05-2026-05.json",
    ]


def test_old_report_month_keeps_only_its_newest(tmp_path):
    for d in ("2026-08-17", "2026-08-18", "2026-08-19"):
        _digest(tmp_path, d)
    plan = _plan(tmp_path)
    assert _names(plan.delete) == ["f3-dev-digest-2026-08-17-2026-05.json", "f3-dev-digest-2026-08-18-2026-05.json"]
    assert plan.keep[tmp_path / "f3-dev-digest-2026-08-19-2026-05.json"] == ["newest"]


def test_old_and_new_digest_names_group_together(tmp_path):
    (tmp_path / "f3-dev-digest-2026-08-17-2026-05.json").write_text("{}")
    (tmp_path / "f3-dev-digest-2026-05.2026-08-19.json").write_text("{}")
    assert _names(_plan(tmp_path).delete) == ["f3-dev-digest-2026-08-17-2026-05.json"]


def test_groups_are_independent_by_prefix_kind_and_report_month(tmp_path):
    for m in ("2026-05", "2026-06", "2026-07"):
        _digest(tmp_path, "2026-08-17", month=m)
    _digest(tmp_path, "2026-08-17", prefix="f3-plateau")
    assert _plan(tmp_path).delete == []


def test_dm_digest_without_report_month_keeps_newest_plus_recent(tmp_path):
    for d in ("2026-09-05", "2026-09-09", "2026-11-10", "2026-11-19"):
        (tmp_path / f"f3-private-digest-{d}.json").write_text("{}")
    assert _names(_plan(tmp_path).delete) == ["f3-private-digest-2026-09-05.json", "f3-private-digest-2026-09-09.json"]


# ---- partial newest must not supersede a complete older snapshot -----------

def _scoped(tmp_path, as_of, frm, month="2026-05"):
    return _digest(tmp_path, as_of, month=month, content=json.dumps({"export_scope": {"from": frm, "month": month}}))


def test_partial_newest_keeps_older_complete_snapshot(tmp_path):
    _scoped(tmp_path, "2026-08-10", "2026-05-01")    # complete, older
    _scoped(tmp_path, "2026-08-11", "2026-05-01")    # complete, second
    _scoped(tmp_path, "2026-08-19", "2026-05-12")    # newest but window started mid-month
    plan = _plan(tmp_path)
    assert _names(plan.delete) == ["f3-dev-digest-2026-08-10-2026-05.json"]
    assert plan.keep[tmp_path / "f3-dev-digest-2026-08-11-2026-05.json"] == ["newest-complete"]


def test_complete_newest_supersedes_older_as_before(tmp_path):
    _scoped(tmp_path, "2026-08-10", "2026-05-01")
    _scoped(tmp_path, "2026-08-19", "2026-04-20")    # window started before the month: complete
    assert _names(_plan(tmp_path).delete) == ["f3-dev-digest-2026-08-10-2026-05.json"]


def test_unreadable_or_unbounded_coverage_counts_as_complete(tmp_path):
    _digest(tmp_path, "2026-08-10")                  # "{}" - no export_scope
    _scoped(tmp_path, "2026-08-19", None)            # null from = unbounded
    assert _names(_plan(tmp_path).delete) == ["f3-dev-digest-2026-08-10-2026-05.json"]


def test_all_partial_keeps_only_newest(tmp_path):
    _scoped(tmp_path, "2026-08-10", "2026-05-09")
    _scoped(tmp_path, "2026-08-19", "2026-05-12")
    assert _names(_plan(tmp_path).delete) == ["f3-dev-digest-2026-08-10-2026-05.json"]


# ---- users: fixed file supersedes dated snapshots -----------------------------

def test_dated_users_deleted_once_fixed_users_exists(tmp_path):
    (tmp_path / "f3-dev-users.json").write_text("{}")
    for d in ("2026-08-17", "2026-11-19"):
        (tmp_path / f"f3-dev-users-{d}.json").write_text("{}")
    plan = _plan(tmp_path)
    assert _names(plan.delete) == ["f3-dev-users-2026-08-17.json", "f3-dev-users-2026-11-19.json"]
    assert tmp_path / "f3-dev-users.json" in plan.skipped


def test_dated_users_kept_without_fixed_users_or_with_unreadable_one(tmp_path):
    (tmp_path / "f3-dev-users-2026-08-17.json").write_text("{}")
    assert _plan(tmp_path).delete == []
    (tmp_path / "f3-dev-users.json").write_text("")
    assert _plan(tmp_path).delete == []


def test_fixed_users_of_another_prefix_does_not_unlock_deletion(tmp_path):
    (tmp_path / "f3-plateau-users.json").write_text("{}")
    (tmp_path / "f3-dev-users-2026-08-17.json").write_text("{}")
    assert _plan(tmp_path).delete == []


# ---- idempotence / safety ---------------------------------------------------

def test_apply_then_replan_is_noop(tmp_path):
    for d in ("2026-08-17", "2026-08-18", "2026-10-30", "2026-10-31", "2026-11-02", "2026-11-19"):
        _digest(tmp_path, d)
    plan = _plan(tmp_path)
    assert plan.delete
    prune_logic.apply_plan(plan)
    assert _plan(tmp_path).delete == []


def test_zero_byte_newest_is_never_deleted_and_next_valid_is_kept(tmp_path):
    _digest(tmp_path, "2026-08-17")
    bad = _digest(tmp_path, "2026-08-19", content="")
    plan = _plan(tmp_path)
    assert bad not in plan.delete and bad in plan.invalid
    assert "f3-dev-digest-2026-08-17-2026-05.json" in {p.name for p in plan.keep}
    assert plan.delete == []


def test_non_object_json_is_invalid(tmp_path):
    _digest(tmp_path, "2026-08-17", content="[1, 2]")
    _digest(tmp_path, "2026-08-18")
    plan = _plan(tmp_path)
    assert _names(plan.invalid) == ["f3-dev-digest-2026-08-17-2026-05.json"]
    assert plan.delete == []


def test_month_with_no_valid_snapshot_is_a_gap_and_nothing_in_it_is_deleted(tmp_path):
    _digest(tmp_path, "2026-08-17", content="")
    _digest(tmp_path, "2026-08-18", content="{bad")
    plan = _plan(tmp_path)
    assert plan.delete == []
    assert len(plan.gaps) == 1 and "2026-05" in plan.gaps[0]


# ---- scope ------------------------------------------------------------------

def test_files_sidecars_and_unrecognised_names_untouched_by_default(tmp_path):
    for d in ("2026-08-17", "2026-08-18"):
        (tmp_path / f"f3-dev-files-{d}.json").write_text("{}")
    (tmp_path / "f3-dev-files.json").write_text("{}")
    (tmp_path / "f3-dev-files.prev.json").write_text("{}")
    (tmp_path / "f3-pugetsound-users-{month}.json").write_text("{}")
    (tmp_path / "f3-private-digest-f3nation-2026-09-05.json").write_text("{}")
    (tmp_path / "llm-context").mkdir()
    plan = _plan(tmp_path)
    assert plan.delete == []
    assert {p.name for p in plan.skipped} >= {
        "f3-dev-files-2026-08-17.json", "f3-dev-files-2026-08-18.json", "f3-dev-files.json",
        "f3-dev-files.prev.json", "f3-pugetsound-users-{month}.json",
        "f3-private-digest-f3nation-2026-09-05.json", "llm-context",
    }


def test_include_files_deletes_dated_snapshots_only_when_fixed_sidecar_parses(tmp_path):
    for d in ("2026-08-17", "2026-08-18"):
        (tmp_path / f"f3-dev-files-{d}.json").write_text("{}")
    assert _plan(tmp_path, include_files=True).delete == []   # no fixed sidecar: keep all
    (tmp_path / "f3-dev-files.json").write_text("{trunc")
    assert _plan(tmp_path, include_files=True).delete == []   # unparseable sidecar: keep all
    (tmp_path / "f3-dev-files.json").write_text("{}")
    plan = _plan(tmp_path, include_files=True)
    assert _names(plan.delete) == ["f3-dev-files-2026-08-17.json", "f3-dev-files-2026-08-18.json"]
    assert not any(p.name.startswith("f3-dev-files.") for p in plan.delete)


# ---- CLI handler --------------------------------------------------------------

def _args(tmp_path, **kw):
    d = dict(exports_dir=str(tmp_path), today="2026-11-20", apply=False, include_files=False)
    d.update(kw)
    return argparse.Namespace(**d)


def test_cli_dry_run_is_default_and_deletes_nothing(tmp_path, capsys):
    for d in ("2026-08-17", "2026-08-18"):
        _digest(tmp_path, d)
    assert export._prune(_args(tmp_path)) == 0
    assert len(list(tmp_path.iterdir())) == 2
    assert "dry run" in capsys.readouterr().err.lower()


def test_cli_apply_deletes_and_exits_zero(tmp_path):
    for d in ("2026-08-17", "2026-08-18"):
        _digest(tmp_path, d)
    assert export._prune(_args(tmp_path, apply=True)) == 0
    assert _names(tmp_path.iterdir()) == ["f3-dev-digest-2026-08-18-2026-05.json"]


def test_cli_exits_nonzero_on_monthly_gap_and_does_not_delete(tmp_path):
    _digest(tmp_path, "2026-08-17", content="")
    _digest(tmp_path, "2026-08-18", content="{bad")
    assert export._prune(_args(tmp_path, apply=True)) == 1
    assert len(list(tmp_path.iterdir())) == 2


def test_cli_registered_under_export_group():
    from slackbackup import cli
    args = cli.build_parser().parse_args(["export", "prune", "--apply", "--today", "2026-11-20"])
    assert args.handler is export._prune and args.apply is True


def test_missing_fixed_files_produce_one_summary_note(tmp_path):
    for prefix in ("f3-dev", "f3-plateau", "f3-nation"):
        (tmp_path / f"{prefix}-users-2026-08-17.json").write_text("{}")
    plan = _plan(tmp_path)
    assert plan.delete == [] and len(plan.notes) == 1
    assert "3 users/files families" in plan.notes[0] and "f3-dev-users" in plan.notes[0]


# ---- previous/ rollback folder (top level = upload set) ------------------------

def _plan_all(tmp_path, **kw):
    kw.setdefault("today", TODAY)
    return prune_logic.plan_prune(prune_logic.list_files(tmp_path), **kw)


def _prev_digest(tmp_path, as_of, month="2026-05", prefix="f3-dev", content="{}"):
    d = tmp_path / "previous"
    d.mkdir(exist_ok=True)
    p = d / f"{prefix}-digest-{month}.{as_of}.json"
    p.write_text(content)
    return p


def _tree(tmp_path):
    return sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file())


def test_recent_superseded_moves_to_previous_and_old_is_deleted(tmp_path):
    for d in ("2026-10-01", "2026-11-05", "2026-11-12", "2026-11-19"):
        _digest(tmp_path, d)
    plan = _plan_all(tmp_path)
    assert _names(plan.delete) == ["f3-dev-digest-2026-10-01-2026-05.json", "f3-dev-digest-2026-11-05-2026-05.json"]
    assert [(s.name, d.parent.name) for s, d in plan.move] == [("f3-dev-digest-2026-11-12-2026-05.json", "previous")]
    prune_logic.apply_plan(plan)
    assert _tree(tmp_path) == ["f3-dev-digest-2026-11-19-2026-05.json", "previous/f3-dev-digest-2026-11-12-2026-05.json"]


def test_previous_older_than_window_is_deleted(tmp_path):
    _digest(tmp_path, "2026-11-19")
    _prev_digest(tmp_path, "2026-11-01")
    plan = _plan_all(tmp_path)
    assert [p.name for p in plan.delete] == ["f3-dev-digest-2026-05.2026-11-01.json"] and plan.move == []


def test_newest_in_previous_is_moved_back_up(tmp_path):
    _digest(tmp_path, "2026-11-12")
    newer = _prev_digest(tmp_path, "2026-11-19")
    plan = _plan_all(tmp_path)
    assert (newer, tmp_path / newer.name) in plan.move
    assert (tmp_path / "f3-dev-digest-2026-11-12-2026-05.json", tmp_path / "previous" / "f3-dev-digest-2026-11-12-2026-05.json") in plan.move


def test_apply_twice_is_idempotent(tmp_path):
    for d in ("2026-10-01", "2026-11-12", "2026-11-19"):
        _digest(tmp_path, d)
    _prev_digest(tmp_path, "2026-11-18")
    (tmp_path / "f3-private-digest-2026-11-15.json").write_text("{}")
    (tmp_path / "f3-private-digest-2026-11-19.json").write_text("{}")
    prune_logic.apply_plan(_plan_all(tmp_path))
    after_first = _tree(tmp_path)
    plan = _plan_all(tmp_path)
    assert plan.delete == [] and plan.move == []
    prune_logic.apply_plan(plan)
    assert _tree(tmp_path) == after_first
    assert "f3-private-digest-2026-11-19.json" in after_first and "previous/f3-private-digest-2026-11-15.json" in after_first


def test_partial_newest_keeps_complete_one_at_top_level_too(tmp_path):
    _scoped(tmp_path, "2026-11-12", "2026-05-01")    # complete, in window
    _scoped(tmp_path, "2026-11-18", "2026-05-01")    # complete, in window, superseded
    _scoped(tmp_path, "2026-11-19", "2026-05-12")    # newest, partial
    plan = _plan_all(tmp_path)
    assert [s.name for s, _ in plan.move] == ["f3-dev-digest-2026-11-12-2026-05.json"]
    assert plan.delete == []


def test_previous_non_digest_and_unknown_files_untouched(tmp_path):
    _digest(tmp_path, "2026-11-19")
    prev = tmp_path / "previous"
    prev.mkdir()
    (prev / "f3-dev-users-2026-08-01.json").write_text("{}")
    (prev / "notes.txt").write_text("x")
    plan = _plan_all(tmp_path)
    assert plan.delete == [] and plan.move == []


def test_move_never_overwrites_existing_target(tmp_path):
    top = _digest(tmp_path, "2026-11-12")
    (tmp_path / "previous").mkdir()
    (tmp_path / "previous" / top.name).write_text("old")
    _digest(tmp_path, "2026-11-19")
    plan = _plan_all(tmp_path)
    assert plan.move == [] and any("not moved" in n for n in plan.notes)


def test_cli_prints_moves_and_apply_performs_them(tmp_path, capsys):
    for d in ("2026-11-12", "2026-11-19"):
        _digest(tmp_path, d)
    assert export._prune(_args(tmp_path)) == 0
    err = capsys.readouterr().err
    assert "would move" in err and "move 1" in err and _names(tmp_path.iterdir()) == [
        "f3-dev-digest-2026-11-12-2026-05.json", "f3-dev-digest-2026-11-19-2026-05.json"]
    assert export._prune(_args(tmp_path, apply=True)) == 0
    assert _tree(tmp_path) == ["f3-dev-digest-2026-11-19-2026-05.json", "previous/f3-dev-digest-2026-11-12-2026-05.json"]
    capsys.readouterr()
    assert export._prune(_args(tmp_path, apply=True)) == 0
    assert "delete 0, move 0" in capsys.readouterr().err


def test_retired_f3_dm_family_is_frozen_history(tmp_path):
    # sat-060: f3-dm-* outputs were replaced by f3-private-*; the old ones stay untouched.
    for d in ("2026-09-05", "2026-09-09", "2026-11-10", "2026-11-19"):
        (tmp_path / f"f3-dm-digest-{d}.json").write_text("{}")
    plan = _plan(tmp_path)
    assert plan.delete == [] and plan.move == []
