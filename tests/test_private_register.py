"""sat-060: kind, prune scoping, opt-in add, untracked report."""
import json

import pytest

from slackbackup import channel_logic, private_logic


def write_json(path, data):
    path.write_text(json.dumps(data))


def _fake_status(known):
    return lambda: {"known": known, "others": []}


def _patch_listing(monkeypatch, dms, workspaces=("f3pugetsound",)):
    monkeypatch.setattr(
        private_logic.workspace_logic, "status",
        _fake_status([{"name": w, "registered": True} for w in workspaces]),
    )
    monkeypatch.setattr(private_logic.slackdump, "select_workspace_or_die", lambda ws: None)
    monkeypatch.setattr(private_logic.slackdump, "list_dms", lambda include_group=True: dms)


def test_register_matching_adds_entries_with_kind_dm(tmp_path, monkeypatch):
    private_file = tmp_path / "private.json"
    _patch_listing(monkeypatch, [{"id": "D1", "name": "", "is_im": True, "user": "U1"},
                                 {"id": "C2", "name": "mpdm-a--b-1", "is_mpim": True}])
    private_logic.register_matching("f3pugetsound", private_file)
    assert {e["kind"] for e in json.loads(private_file.read_text())} == {"dm"}


def test_register_matching_never_prunes_private_channels(tmp_path, monkeypatch):
    private_file = tmp_path / "private.json"
    write_json(private_file, [
        {"id": "D1", "name": "dm-U1", "workspace": "f3pugetsound", "kind": "dm"},
        {"id": "CPRIV", "name": "secret", "workspace": "f3pugetsound", "kind": "private_channel"},
        {"id": "CKIND", "name": "oldshape", "workspace": "f3pugetsound"},  # no kind -> private_channel
    ])
    _patch_listing(monkeypatch, [{"id": "D9", "name": "", "is_im": True, "user": "U9"}])  # D1 gone
    result = private_logic.register_matching("f3pugetsound", private_file)
    assert [e["id"] for e in result["removed"]] == ["D1"]
    saved = json.loads(private_file.read_text())
    assert [(e["id"], e["kind"]) for e in saved] == [("CPRIV", "private_channel"), ("CKIND", "private_channel"), ("D9", "dm")]


def test_empty_dm_listing_prunes_nothing(tmp_path, monkeypatch, capsys):
    private_file = tmp_path / "private.json"
    entries = [{"id": "D1", "name": "dm-U1", "workspace": "f3pugetsound", "kind": "dm"}]
    write_json(private_file, entries)
    _patch_listing(monkeypatch, [])  # transient failure shape
    result = private_logic.register_matching("f3pugetsound", private_file)
    assert result["removed"] == []
    assert json.loads(private_file.read_text()) == entries
    assert "empty DM listing" in capsys.readouterr().err


def test_dm_prefixed_channel_name_is_not_a_dm():
    entry = {"id": "C7", "name": "dm-planning", "workspace": "w"}
    assert channel_logic.entry_kind(entry) == "public_channel"
    assert channel_logic.entry_kind(entry, default="private_channel") == "private_channel"


def test_load_derives_kind_for_old_shape_entries(tmp_path):
    # previous release's dms.json shape: {id, name, workspace} only
    private_file = tmp_path / "private.json"
    write_json(private_file, [
        {"id": "D1", "name": "dm-U1", "workspace": "w"},
        {"id": "C2", "name": "mpdm-a--b-1", "workspace": "w"},
        {"id": "C3", "name": "otb-red-eye-reps?", "workspace": "w"},
    ])
    assert [e["kind"] for e in private_logic.load(private_file)] == ["dm", "dm", "private_channel"]
    assert private_logic.load(tmp_path / "missing.json") == []
    channel_logic.validate(private_file)  # old shape still validates


def test_validate_rejects_unknown_kind(tmp_path):
    f = tmp_path / "private.json"
    write_json(f, [{"id": "C1", "name": "x", "workspace": "w", "kind": "bogus"}])
    with pytest.raises(channel_logic.ChannelError, match="invalid kind"):
        channel_logic.validate(f)


def test_entry_kind_channels_json_default_is_public():
    assert channel_logic.entry_kind({"id": "C1", "name": "general", "workspace": "w"}) == "public_channel"
    assert channel_logic.entry_kind({"id": "D1", "name": "dm-U1", "workspace": "w"}) == "dm"


def _catalog(channels):
    return {"channels": {cid: {"name": n, "member": m, "is_private": p} for cid, n, m, p in channels}}


def _patch_catalog(monkeypatch, catalogs):
    monkeypatch.setattr(private_logic.catalog_logic, "refresh_fast", lambda ws, cache_dir=None: catalogs[ws])
    monkeypatch.setattr(private_logic.catalog_logic, "set_registered_at", lambda *a, **k: None)


def test_untracked_private_channels_excludes_tracked_public_and_nonmember(tmp_path, monkeypatch):
    private_file, channels_file = tmp_path / "private.json", tmp_path / "channels.json"
    write_json(private_file, [{"id": "C1", "name": "p1", "workspace": "w", "kind": "private_channel"}])
    write_json(channels_file, [{"id": "C2", "name": "admin-itqs", "workspace": "w"}])
    _patch_listing(monkeypatch, [], workspaces=("w",))
    _patch_catalog(monkeypatch, {"w": _catalog([
        ("C1", "p1", True, True), ("C2", "admin-itqs", True, True), ("C3", "new-priv", True, True),
        ("C4", "pub", True, False), ("C5", "not-mine", False, True),
    ])})
    rows = private_logic.untracked_private_channels("*", private_file, channels_file)
    assert rows == [{"id": "C3", "name": "new-priv", "workspace": "w"}]


def test_add_appends_private_channel_entry(tmp_path, monkeypatch):
    private_file, channels_file = tmp_path / "private.json", tmp_path / "channels.json"
    _patch_catalog(monkeypatch, {"w": _catalog([("C3", "new-priv", True, True)])})
    assert private_logic.add("w", "#new-priv", private_file, channels_file) == ("C3", "new-priv")
    assert json.loads(private_file.read_text()) == [
        {"id": "C3", "name": "new-priv", "workspace": "w", "kind": "private_channel"}]


def test_add_persists_derived_kind_of_existing_entries(tmp_path, monkeypatch):
    private_file, channels_file = tmp_path / "private.json", tmp_path / "channels.json"
    write_json(private_file, [{"id": "D1", "name": "dm-U1", "workspace": "w"},
                              {"id": "C2", "name": "old-priv", "workspace": "w"}])
    _patch_catalog(monkeypatch, {"w": _catalog([("C3", "new-priv", True, True)])})
    private_logic.add("w", "new-priv", private_file, channels_file)
    assert [e["kind"] for e in json.loads(private_file.read_text())] == ["dm", "private_channel", "private_channel"]


@pytest.mark.parametrize("query,needle", [
    ("pub", "public channel"), ("not-mine", "not a channel this account is a member of"),
    ("ghost", "no channel matching"), ("tracked-priv", "already tracked"), ("pub-tracked", "already tracked"),
])
def test_add_refusals(tmp_path, monkeypatch, query, needle):
    private_file, channels_file = tmp_path / "private.json", tmp_path / "channels.json"
    write_json(private_file, [{"id": "C6", "name": "tracked-priv", "workspace": "w", "kind": "private_channel"}])
    write_json(channels_file, [{"id": "C7", "name": "pub-tracked", "workspace": "w"}])
    _patch_catalog(monkeypatch, {"w": _catalog([
        ("C4", "pub", True, False), ("C5", "not-mine", False, True),
        ("C6", "tracked-priv", True, True), ("C7", "pub-tracked", True, True),
    ])})
    with pytest.raises(channel_logic.ChannelError, match=needle):
        private_logic.add("w", query, private_file, channels_file)
    assert len(json.loads(private_file.read_text())) == 1
