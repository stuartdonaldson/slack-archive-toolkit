"""sat-060: digest channel records carry `kind`; dm/private_channel records
carry `participants`."""
import json
import shutil
from pathlib import Path

from slackbackup import export_logic

FIXTURE = Path(__file__).parent.parent / "scripts" / "test_fixtures" / "export-archive"
FIXTURE_AUTHORS = ["U0A", "U0B", "U0C", "U0D", "U0E", "U0F"]  # authors in the helpdesk fixture
_STUB_PROFILES_DOC = {"schema_version": "slack-user-profiles-v1", "workspaces": []}


def _fake_convert(channel_dir: Path, out_dir: Path) -> None:
    shutil.copytree(FIXTURE / "helpdesk", out_dir / "helpdesk")
    shutil.copy(FIXTURE / "users.json", out_dir / "users.json")


def _setup(tmp_path, entries):
    archive_root = tmp_path / "archive"
    for e in entries:
        if e["name"] == "no-archive":
            continue
        d = archive_root / e["workspace"] / e["name"]
        d.mkdir(parents=True)
        (d / "slackdump.sqlite").write_bytes(b"")
    channels_file = tmp_path / "private.json"
    channels_file.write_text(json.dumps(entries))
    return channels_file, archive_root


ENTRIES = [
    {"id": "D1", "name": "dm-U0Z", "workspace": "f3a", "kind": "dm"},
    {"id": "C2", "name": "mpdm-x--y-1", "workspace": "f3a", "kind": "dm"},
    {"id": "C3", "name": "secret", "workspace": "f3a", "kind": "private_channel"},
    {"id": "C4", "name": "general", "workspace": "f3a", "kind": "public_channel"},
    {"id": "C5", "name": "oldshape", "workspace": "f3a"},  # hand-added, no kind: private register default
    {"id": "D6", "name": "dm-U0Y", "workspace": "f3a"},  # old dms.json shape: no kind
    {"id": "D7", "name": "no-archive", "workspace": "f3a", "kind": "dm"},
]


def _by_id(doc):
    return {c["channel_id"]: c for c in doc["channels"]}


def _check(by_id):
    assert by_id["D1"]["kind"] == "dm"
    assert by_id["D1"]["participants"] == sorted(FIXTURE_AUTHORS + ["U0Z"])  # authors + 1:1 counterpart
    assert by_id["C2"]["kind"] == "dm"
    assert by_id["C2"]["participants"] == FIXTURE_AUTHORS  # group DM: no counterpart id
    assert by_id["C3"]["kind"] == "private_channel"
    assert by_id["C3"]["participants"] == FIXTURE_AUTHORS
    assert by_id["C4"]["kind"] == "public_channel" and "participants" not in by_id["C4"]
    assert by_id["C5"]["kind"] == "private_channel" and by_id["C5"]["participants"] == FIXTURE_AUTHORS
    assert by_id["D6"]["kind"] == "dm" and "U0Y" in by_id["D6"]["participants"]
    assert by_id["D7"]["status"] == "missing_archive"
    assert by_id["D7"]["kind"] == "dm" and by_id["D7"]["participants"] == []


def test_build_digest_kind_and_participants(tmp_path):
    channels_file, archive_root = _setup(tmp_path, ENTRIES)
    doc = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache", profiles_doc=_STUB_PROFILES_DOC,
    )
    _check(_by_id(doc))


def test_participants_span_whole_archive_not_just_export_scope(tmp_path):
    channels_file, archive_root = _setup(tmp_path, ENTRIES[2:3])
    doc = export_logic.build_digest(
        channels_file, archive_root, "f3*", 1, "2026-06-23", _fake_convert,  # 1-day window: no fixture messages in range
        catalog_cache_dir=tmp_path / "empty-cache", profiles_doc=_STUB_PROFILES_DOC,
    )
    assert doc["messages"] == []
    assert _by_id(doc)["C3"]["participants"] == FIXTURE_AUTHORS


def test_sharded_gather_kind_and_participants_incl_resume(tmp_path):
    channels_file, archive_root = _setup(tmp_path, ENTRIES)
    spill = tmp_path / "spill"
    args = (channels_file, archive_root, "f3*", None, "2026-06-23")
    meta, *_ = export_logic.gather_and_shard_digest_data(
        *args, _fake_convert, tmp_path / "empty-cache", None, _STUB_PROFILES_DOC, spill,
    )
    _check({c["channel_id"]: c for c in meta})

    calls = []

    def counting(channel_dir, out_dir):
        calls.append(channel_dir.name)
        _fake_convert(channel_dir, out_dir)

    # resumed: participants come from the done marker, no re-convert
    meta, *_ = export_logic.gather_and_shard_digest_data(
        *args, counting, tmp_path / "empty-cache", None, _STUB_PROFILES_DOC, spill, resume=True,
    )
    assert calls == []
    _check({c["channel_id"]: c for c in meta})

    # a pre-sat-060 (empty) marker is not trusted for a private conversation: it is re-read
    (spill / "done" / "f3a__C3").write_text("")
    meta, *_ = export_logic.gather_and_shard_digest_data(
        *args, counting, tmp_path / "empty-cache", None, _STUB_PROFILES_DOC, spill, resume=True,
    )
    assert calls == ["secret"]
    _check({c["channel_id"]: c for c in meta})

    # a marker holding [] (written while the channel was public) is re-read too
    calls.clear()
    (spill / "done" / "f3a__C3").write_text("[]")
    meta, *_ = export_logic.gather_and_shard_digest_data(
        *args, counting, tmp_path / "empty-cache", None, _STUB_PROFILES_DOC, spill, resume=True,
    )
    assert calls == ["secret"]
    _check({c["channel_id"]: c for c in meta})


def test_channels_json_entries_stay_public_even_when_named_dm(tmp_path):
    # channels.json shape: no kind anywhere -> nothing becomes a dm by name alone
    channels_file, archive_root = _setup(tmp_path, [
        {"id": "C8", "name": "dm-requests", "workspace": "f3a"},
        {"id": "C9", "name": "general", "workspace": "f3a"},
    ])
    doc = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache", profiles_doc=_STUB_PROFILES_DOC,
    )
    for cid in ("C8", "C9"):
        rec = _by_id(doc)[cid]
        assert rec["kind"] == "public_channel" and "participants" not in rec


def test_user_index_resolves_participants(tmp_path):
    channels_file, archive_root = _setup(tmp_path, ENTRIES[2:3])
    profiles = {
        "schema_version": "slack-user-profiles-v1",
        "workspaces": [{"workspace": "f3a", "status": "ok", "profiles": [
            {"id": "U0A", "display_name": "Al", "slack_roles": [], "is_bot": False}]}],
    }
    doc = export_logic.build_digest(
        channels_file, archive_root, "f3*", 1, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache", profiles_doc=profiles,
    )
    assert "U0A" in doc["user_index"]["f3a"]
