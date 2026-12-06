"""Tests for scripts/migrate-export-names.py (sat-3to)."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "migrate_export_names", Path(__file__).resolve().parent.parent / "scripts" / "migrate-export-names.py"
)
migrate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migrate)


def _touch(d, *names):
    for n in names:
        (d / n).write_text("{}")


def _names(d):
    return sorted(p.name for p in d.iterdir())


def test_dry_run_changes_nothing(tmp_path, capsys):
    _touch(tmp_path, "f3-dev-digest-2026-08-17-2026-05.json", "f3-dev-users-2026-08-17.json")
    before = _names(tmp_path)
    assert migrate.main(["--exports-dir", str(tmp_path)]) == 0
    assert _names(tmp_path) == before
    assert "dry run" in capsys.readouterr().out


def test_apply_renames_digests_and_newest_users_files(tmp_path):
    _touch(
        tmp_path,
        "f3-dev-digest-2026-08-17-2026-05.json", "f3-dev-digest-2026-08-18-2026-05.json",
        "f3-dev-users-2026-08-17.json", "f3-dev-users-2026-08-19.json",
        "f3-dev-files-2026-08-17.json", "f3-dev-files-2026-08-19.json",
        "f3-dm-digest-2026-09-05.json", "f3-dm-users-2026-09-05.json",
    )
    assert migrate.main(["--exports-dir", str(tmp_path), "--apply"]) == 0
    assert _names(tmp_path) == sorted([
        "f3-dev-digest-2026-05.2026-08-17.json", "f3-dev-digest-2026-05.2026-08-18.json",
        "f3-dev-users.json", "f3-dev-users-2026-08-17.json",   # older dated snapshot left for prune
        "f3-dev-files.json", "f3-dev-files-2026-08-17.json",
        "f3-dm-digest-2026-09-05.json", "f3-dm-users.json",    # non-split digest keeps its name
    ])


def test_pugetsound_literal_month_files_become_fixed_names(tmp_path):
    _touch(tmp_path, "f3-pugetsound-users-{month}.json", "f3-pugetsound-files-{month}.json",
           "f3-pugetsound-users-2026-08.json")
    renames, notes = migrate.plan_migration(sorted(tmp_path.iterdir()))
    assert sorted((s.name, d.name) for s, d in renames) == [
        ("f3-pugetsound-files-{month}.json", "f3-pugetsound-files.json"),
        ("f3-pugetsound-users-{month}.json", "f3-pugetsound-users.json"),
    ]
    assert any("f3-pugetsound-users-2026-08.json" in n for n in notes)  # legacy month-named leftover reported


def test_never_overwrites_existing_target(tmp_path):
    _touch(tmp_path, "f3-dev-users.json", "f3-dev-users-2026-08-19.json",
           "f3-dev-digest-2026-08-17-2026-05.json", "f3-dev-digest-2026-05.2026-08-17.json")
    (tmp_path / "f3-dev-users.json").write_text('{"keep": 1}')
    renames, notes = migrate.plan_migration(sorted(tmp_path.iterdir()))
    assert renames == []
    assert len([n for n in notes if n.startswith("SKIP")]) == 2
    migrate.main(["--exports-dir", str(tmp_path), "--apply"])
    assert (tmp_path / "f3-dev-users.json").read_text() == '{"keep": 1}'


def test_stray_reported_not_touched_and_llm_context_ignored(tmp_path):
    _touch(tmp_path, "f3-dm-digest-f3nation-2026-09-05.json")
    (tmp_path / "llm-context").mkdir()
    renames, notes = migrate.plan_migration(sorted(tmp_path.iterdir()))
    assert renames == []
    assert notes == ["STRAY (unrecognised, not touched): f3-dm-digest-f3nation-2026-09-05.json"]
    assert _names(tmp_path) == ["f3-dm-digest-f3nation-2026-09-05.json", "llm-context"]


def test_prefixes_are_independent(tmp_path):
    _touch(tmp_path, "f3-dev-users-2026-08-19.json", "f3-plateau-users-2026-08-17.json")
    renames, _ = migrate.plan_migration(sorted(tmp_path.iterdir()))
    assert sorted(d.name for _, d in renames) == ["f3-dev-users.json", "f3-plateau-users.json"]


def test_literal_month_file_not_chosen_as_newest_is_reported_leftover(tmp_path):
    _touch(tmp_path, "f3-pugetsound-users-{month}.json", "f3-pugetsound-users-2099-01-01.json")
    renames, notes = migrate.plan_migration(sorted(tmp_path.iterdir()))
    assert [d.name for _, d in renames] == ["f3-pugetsound-users.json"]
    assert any(n.startswith("LEFTOVER") and "f3-pugetsound-users-{month}.json" in n for n in notes)


def test_current_scheme_and_non_split_dated_digest_are_not_strays(tmp_path):
    _touch(tmp_path, "f3-dev-digest-2026-05.2026-08-17.json", "f3-dm-digest-2026-09-05.json",
           "f3-dev-users.json", "f3-dev-files.json", "f3-dev-files.prev.json")
    assert migrate.plan_migration(sorted(tmp_path.iterdir())) == ([], [])


def test_any_unrecognised_file_is_a_stray(tmp_path):
    _touch(tmp_path, "notes.txt", "f3-dm-digest-f3nation-2026-09-05.json")
    _, notes = migrate.plan_migration(sorted(tmp_path.iterdir()))
    assert sorted(notes) == [
        "STRAY (unrecognised, not touched): f3-dm-digest-f3nation-2026-09-05.json",
        "STRAY (unrecognised, not touched): notes.txt",
    ]


def test_previous_subdirectory_is_ignored(tmp_path):
    _touch(tmp_path, "f3-dev-digest-2026-05.2026-08-19.json")
    (tmp_path / "previous").mkdir()
    (tmp_path / "previous" / "f3-dev-digest-2026-08-17-2026-05.json").write_text("{}")
    assert migrate.plan_migration(sorted(tmp_path.iterdir())) == ([], [])
