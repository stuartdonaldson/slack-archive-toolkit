"""sat-060: CLI wiring for the `private` group and its deprecated `dm` alias."""
import json

from slackbackup import cli, private_logic


def test_report_untracked_is_a_runnable_script_with_diagnostics_on_stderr(tmp_path, monkeypatch, capsys):
    private_file = tmp_path / "private.json"
    monkeypatch.setattr(
        private_logic, "untracked_private_channels",
        lambda ws, pf, cf: [{"id": "C3", "name": "new-priv", "workspace": "f3kirkland"}],
    )
    assert cli.main(["private", "report-untracked", "*", "--private-file", str(private_file)]) == 0
    cap = capsys.readouterr()
    lines = cap.out.splitlines()
    assert lines[0] == "#!/bin/sh"
    assert "# f3kirkland / new-priv (C3)" in lines
    assert f"./slackbackup private add f3kirkland C3 --private-file {private_file}" in lines
    assert all(l == "" or l.startswith(("#", "./slackbackup private add ")) for l in lines)
    assert "1 private channel(s) not tracked" in cap.err and "not tracked" not in cap.out.replace("not tracked.", "")


def test_report_untracked_activity_flag_probes_and_reports(tmp_path, monkeypatch, capsys):
    rows = [{"id": "C1", "name": "stale", "workspace": "w"}, {"id": "C2", "name": "live", "workspace": "w"}]
    monkeypatch.setattr(private_logic, "untracked_private_channels", lambda ws, pf, cf: [dict(r) for r in rows])
    seen = {}
    def attach(r, days):
        seen["days"] = days
        r[0]["activity"] = {"count": 0, "last": None}
        r[1]["activity"] = {"count": 4, "last": "2026-11-29"}
        return [r[1], r[0]]
    monkeypatch.setattr(private_logic, "attach_activity", attach)
    assert cli.main(["private", "report-untracked", "w", "--private-file", "p.json",
                     "--activity", "--activity-days", "30"]) == 0
    out = capsys.readouterr().out
    assert seen["days"] == 30
    assert "# w / live (C2) - 4 messages in 30d, last 2026-11-29" in out
    assert "# w / stale (C1) - no messages in 30d" in out
    assert out.index("live") < out.index("stale")


def test_report_untracked_without_activity_does_not_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(private_logic, "untracked_private_channels", lambda ws, pf, cf: [])
    monkeypatch.setattr(private_logic, "attach_activity", lambda *a: (_ for _ in ()).throw(AssertionError("probed")))
    assert cli.main(["private", "report-untracked", "*", "--private-file", "p.json"]) == 0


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
