"""Tests for scripts/migrate-to-private.py (sat-060). Fixtures only - never live files."""
import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "migrate_to_private", Path(__file__).resolve().parent.parent / "scripts" / "migrate-to-private.py"
)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)

JOB = {
    "type": "digest", "channels_file": "dms.json", "workspaces": ["*"], "days": None, "split_by_month": False,
    "out": "~/slack-exports/f3-dm-digest-{as_of}.json",
    "users_out": "~/slack-exports/f3-dm-users.json", "files_out": "~/slack-exports/f3-dm-files.json",
    "leadership_handler": "none",
}


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "jobs").mkdir()
    (tmp_path / "dms.json").write_text(json.dumps([  # current (previous-release) shape: no kind
        {"id": "D1", "name": "dm-U1", "workspace": "w"},
        {"id": "C2", "name": "mpdm-a--b-1", "workspace": "w"},
        {"id": "C3", "name": "otb-red-eye-reps?", "workspace": "w"},
    ]))
    (tmp_path / "channels.json").write_text(json.dumps([
        {"id": "C9", "name": "general", "workspace": "f3pugetsound"},
        {"id": "CIT", "name": "admin-itqs", "workspace": "f3pugetsound"},
    ]))
    (tmp_path / "jobs" / "f3-dm-digest.json").write_text(json.dumps(JOB))
    return tmp_path


def _argv(t, *extra):
    return ["--dms-file", str(t / "dms.json"), "--private-file", str(t / "private.json"),
            "--channels-file", str(t / "channels.json"), "--jobs-dir", str(t / "jobs"), *extra]


def _snapshot(t):
    return {p.relative_to(t).as_posix(): p.read_text() for p in sorted(t.rglob("*")) if p.is_file()}


def test_dry_run_changes_nothing(tree, capsys):
    before = _snapshot(tree)
    assert mig.main(_argv(tree, "--dry-run")) == 0
    assert _snapshot(tree) == before
    assert "[dry-run] would write" in capsys.readouterr().out


def test_apply_migrates_everything(tree):
    assert mig.main(_argv(tree)) == 0
    assert not (tree / "dms.json").exists()
    private = json.loads((tree / "private.json").read_text())
    assert [(e["id"], e["name"], e["kind"]) for e in private] == [
        ("D1", "dm-U1", "dm"), ("C2", "mpdm-a--b-1", "dm"),
        ("C3", "otb-red-eye-reps?", "private_channel"), ("CIT", "admin-itqs", "private_channel"),
    ]
    assert [c["name"] for c in json.loads((tree / "channels.json").read_text())] == ["general"]
    assert not (tree / "jobs" / "f3-dm-digest.json").exists()
    job = json.loads((tree / "jobs" / "f3-private-digest.json").read_text())
    assert job["channels_file"] == "private.json"
    assert job["out"] == "~/slack-exports/f3-private-digest-{as_of}.json"
    assert job["users_out"].endswith("f3-private-users.json") and job["files_out"].endswith("f3-private-files.json")
    assert job["days"] is None and job["leadership_handler"] == "none"


def test_rerun_after_apply_is_a_no_op(tree):
    mig.main(_argv(tree))
    before = _snapshot(tree)
    assert mig.main(_argv(tree)) == 0
    assert _snapshot(tree) == before


def test_both_register_files_present_aborts_unchanged(tree):
    (tree / "private.json").write_text("[]")
    before = _snapshot(tree)
    code, lines = mig.migrate(tree / "dms.json", tree / "private.json", tree / "channels.json",
                              tree / "jobs", ["f3pugetsound/admin-itqs"], dry_run=False)
    assert code == 1 and "both" in lines[0]
    assert _snapshot(tree) == before


def test_source_survives_when_target_not_written(tree, monkeypatch):
    # an exception while writing the target must leave every source intact
    def boom(path, entries):
        raise OSError("disk full")
    monkeypatch.setattr(mig.channel_logic, "save", boom)
    before = _snapshot(tree)
    with pytest.raises(OSError):
        mig.main(_argv(tree))
    assert _snapshot(tree) == before


def test_refuses_to_empty_channels_json(tree):
    (tree / "channels.json").write_text(json.dumps([{"id": "CIT", "name": "admin-itqs", "workspace": "f3pugetsound"}]))
    before = _snapshot(tree)
    assert mig.main(_argv(tree)) == 1
    assert _snapshot(tree) == before


def test_job_channels_file_rewritten_only_for_exact_dms_json(tree):
    job = {k: v for k, v in JOB.items() if k != "channels_file"}
    (tree / "jobs" / "f3-dm-digest.json").write_text(json.dumps(job))
    assert mig.main(_argv(tree)) == 0
    assert "channels_file" not in json.loads((tree / "jobs" / "f3-private-digest.json").read_text())


def test_old_dms_json_with_dm_prefixed_private_channel_is_not_a_dm(tree):
    (tree / "dms.json").write_text(json.dumps([{"id": "C5", "name": "dm-planning", "workspace": "w"}]))
    assert mig.main(_argv(tree)) == 0
    kinds = {e["id"]: e["kind"] for e in json.loads((tree / "private.json").read_text())}
    assert kinds["C5"] == "private_channel"
