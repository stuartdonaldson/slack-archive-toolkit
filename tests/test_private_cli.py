"""sat-060: CLI wiring for the `private` group and its deprecated `dm` alias."""
import json

from slackbackup import cli, private_logic


def test_report_untracked_prints_workspace_name_id_and_copyable_command(tmp_path, monkeypatch, capsys):
    private_file = tmp_path / "private.json"
    monkeypatch.setattr(
        private_logic, "untracked_private_channels",
        lambda ws, pf, cf: [{"id": "C3", "name": "new-priv", "workspace": "f3kirkland"}],
    )
    assert cli.main(["private", "report-untracked", "*", "--private-file", str(private_file)]) == 0
    out = capsys.readouterr().out
    assert "f3kirkland new-priv (C3)" in out
    assert f"./slackbackup private add f3kirkland C3 --private-file {private_file}" in out


def test_add_refusal_exits_1_with_message(tmp_path, monkeypatch, capsys):
    def refuse(*a, **k):
        raise private_logic.ChannelError("'pub' in 'w' is a public channel")
    monkeypatch.setattr(private_logic, "add", refuse)
    assert cli.main(["private", "add", "w", "pub", "--private-file", str(tmp_path / "p.json")]) == 1
    assert "public channel" in capsys.readouterr().err


def test_dm_alias_still_works_and_warns(tmp_path, capsys):
    f = tmp_path / "private.json"
    f.write_text(json.dumps([{"id": "D1", "name": "dm-U1", "workspace": "w"}]))
    assert cli.main(["dm", "validate", str(f)]) == 0
    assert "deprecated" in capsys.readouterr().err
    assert cli.main(["private", "validate", str(f)]) == 0
    assert capsys.readouterr().err == ""


def test_dms_file_option_is_accepted_as_alias(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        private_logic, "register_matching",
        lambda ws, path, include_group=True: seen.update(path=path) or
        {"added": [], "removed": [], "workspaces_checked": [], "workspaces_skipped_unregistered": []},
    )
    cli.main(["dm", "register-matching", "*", "--dms-file", str(tmp_path / "x.json")])
    assert seen["path"] == tmp_path / "x.json"
