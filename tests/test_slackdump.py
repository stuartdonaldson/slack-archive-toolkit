import json
from pathlib import Path
import subprocess

from slackbackup import slackdump


def _fake_completed(stdout):
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def test_list_channels_filters_out_dm_conversations(monkeypatch):
    # Confirmed empirically: `slackdump list channels`, even with
    # -member-only, also returns plain DM conversations - is_channel
    # false, blank name, id prefixed D instead of C.
    raw = [
        {"id": "C1", "name": "general", "is_channel": True},
        {"id": "D1", "name": "", "is_channel": False, "is_im": True},
    ]
    monkeypatch.setattr(slackdump, "_run", lambda args, timeout=None: _fake_completed(json.dumps(raw)))

    result = slackdump.list_channels(member_only=False)

    assert [c["id"] for c in result] == ["C1"]


def test_list_channels_filters_out_multi_person_dms_by_name(monkeypatch):
    # Sneakier than plain DMs: Slack reports is_channel:true for these too,
    # with a C-prefixed id - the name is the only reliable signal, and it
    # embeds every participant's real username (privacy leak, not just
    # noise, if one slips into channels.json).
    raw = [
        {"id": "C1", "name": "general", "is_channel": True},
        {"id": "C2", "name": "mpdm-alice--bob--carol-1", "is_channel": True, "is_mpim": True},
    ]
    monkeypatch.setattr(slackdump, "_run", lambda args, timeout=None: _fake_completed(json.dumps(raw)))

    result = slackdump.list_channels(member_only=False)

    assert [c["id"] for c in result] == ["C1"]


def test_list_channels_empty_output_returns_empty_list(monkeypatch):
    monkeypatch.setattr(slackdump, "_run", lambda args, timeout=None: _fake_completed(""))
    assert slackdump.list_channels(member_only=True) == []


def test_list_dms_returns_plain_and_group_dms(monkeypatch):
    raw = [
        {"id": "C1", "name": "general", "is_channel": True},
        {"id": "D1", "name": "", "is_channel": False, "is_im": True, "user": "U1"},
        {"id": "C2", "name": "mpdm-alice--bob--carol-1", "is_channel": True, "is_mpim": True},
    ]
    monkeypatch.setattr(slackdump, "_run", lambda args, timeout=None: _fake_completed(json.dumps(raw)))

    result = slackdump.list_dms()

    assert [d["id"] for d in result] == ["D1", "C2"]


def test_list_dms_excludes_group_dms_when_not_requested(monkeypatch):
    raw = [
        {"id": "D1", "name": "", "is_channel": False, "is_im": True, "user": "U1"},
        {"id": "C2", "name": "mpdm-alice--bob--carol-1", "is_channel": True, "is_mpim": True},
    ]
    monkeypatch.setattr(slackdump, "_run", lambda args, timeout=None: _fake_completed(json.dumps(raw)))

    result = slackdump.list_dms(include_group=False)

    assert [d["id"] for d in result] == ["D1"]


def test_list_dms_uses_member_only_listing(monkeypatch):
    seen_args = []

    def fake_run(args, timeout=None):
        seen_args.append(args)
        return _fake_completed("[]")

    monkeypatch.setattr(slackdump, "_run", fake_run)
    slackdump.list_dms()

    assert "-member-only" in seen_args[0]


def test_list_dms_empty_output_returns_empty_list(monkeypatch):
    monkeypatch.setattr(slackdump, "_run", lambda args, timeout=None: _fake_completed(""))
    assert slackdump.list_dms() == []


def test_list_users_returns_raw_user_objects(monkeypatch):
    raw = [
        {"id": "U1", "name": "alice.a", "real_name": "Alice Anderson"},
        {"id": "USLACKBOT", "name": "slackbot", "real_name": "Slackbot"},
    ]
    monkeypatch.setattr(slackdump, "_run", lambda args, timeout=None: _fake_completed(json.dumps(raw)))

    result = slackdump.list_users("f3pugetsound")

    assert [u["id"] for u in result] == ["U1", "USLACKBOT"]


def test_list_users_passes_workspace_and_json_flags(monkeypatch):
    seen_args = []

    def fake_run(args, timeout=None):
        seen_args.append(args)
        return _fake_completed("[]")

    monkeypatch.setattr(slackdump, "_run", fake_run)
    slackdump.list_users("f3nation")

    args = seen_args[0]
    assert args[:2] == ["list", "users"]
    assert "-workspace" in args and args[args.index("-workspace") + 1] == "f3nation"
    assert "-format" in args and args[args.index("-format") + 1] == "JSON"
    assert "-no-json" in args


def test_list_users_empty_output_returns_empty_list(monkeypatch):
    monkeypatch.setattr(slackdump, "_run", lambda args, timeout=None: _fake_completed(""))
    assert slackdump.list_users("f3pugetsound") == []


def test_list_users_failure_raises(monkeypatch):
    monkeypatch.setattr(
        slackdump, "_run", lambda args, timeout=None: subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="boom",
        ),
    )
    try:
        slackdump.list_users("f3pugetsound")
        assert False, "expected SlackdumpError"
    except slackdump.SlackdumpError:
        pass


def test_list_channels_failure_raises(monkeypatch):
    monkeypatch.setattr(
        slackdump, "_run",
        lambda args, timeout=None: subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="boom"),
    )
    try:
        slackdump.list_channels(member_only=False)
        assert False, "expected SlackdumpError"
    except slackdump.SlackdumpError as exc:
        assert "boom" in str(exc)


def test_dedupe_passes_message_key_mode_and_execute(monkeypatch, tmp_path):
    captured = {}

    def _run(args, timeout=None):
        captured["args"] = args
        return _fake_completed("Removed messages: 0\n")

    monkeypatch.setattr(slackdump, "_run", _run)

    slackdump.dedupe(tmp_path / "f3test" / "general")

    assert captured["args"] == [
        "tools", "dedupe", "-mode", "message-key", "-execute", str(tmp_path / "f3test" / "general"),
    ]


def test_dedupe_parses_removed_message_count(monkeypatch, tmp_path):
    # Real `tools dedupe -execute` stdout (2026-08-08, sat-9hq): a plain
    # "Duplicate ..." summary, an ANSI-colored INFO log line, then a plain
    # "Removed ..." summary - only the last is parsed.
    stdout = (
        "Duplicate messages: 158\n"
        "Duplicate channels: 12\n"
        "\x1b[90m2026-08-08 07:18:23\x1b[0m \x1b[1;32mINFO\x1b[0m dedupe execute\n"
        "Removed messages: 158\n"
        "Removed channels: 12\n"
    )
    monkeypatch.setattr(slackdump, "_run", lambda args, timeout=None: _fake_completed(stdout))

    assert slackdump.dedupe(tmp_path) == 158


def test_dedupe_no_removed_line_returns_zero(monkeypatch, tmp_path):
    monkeypatch.setattr(slackdump, "_run", lambda args, timeout=None: _fake_completed("Duplicate messages: 0\n"))
    assert slackdump.dedupe(tmp_path) == 0


def test_dedupe_failure_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(
        slackdump, "_run",
        lambda args, timeout=None: subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="boom"),
    )
    try:
        slackdump.dedupe(tmp_path)
        assert False, "expected SlackdumpError"
    except slackdump.SlackdumpError as exc:
        assert "boom" in str(exc)


# --- subprocess timeout (sat-hh0) ---------------------------------------
# Observed 2026-08-09: `slackdump tools dedupe -mode message-key -execute`
# pegged at 100% CPU for 24+ minutes on a 966-message channel (weasel-shakers,
# similar scale, deduped in 185s for comparison) - a genuine algorithmic hang
# in slackdump itself, not I/O-blocked. Nothing bounded it. archive/resume/
# dedupe now pass an explicit timeout to _run(); subprocess.run's own timeout
# handling kills the child and raises TimeoutExpired, which _run converts to
# the same SlackdumpError callers already handle (backup_logic's per-channel
# catch, _dedupe_quietly) - no caller-side change needed.

def test_run_timeout_raises_slackdump_error(monkeypatch):
    def _fake_run(cmd, capture_output, text, timeout):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    try:
        slackdump._run(["tools", "dedupe"], timeout=5)
        assert False, "expected SlackdumpError"
    except slackdump.SlackdumpError as exc:
        assert "timed out" in str(exc)
        assert "5" in str(exc)


def test_run_without_timeout_is_unaffected(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda cmd, capture_output, text, timeout: _fake_completed("ok"))
    assert slackdump._run(["workspace", "list"]).stdout == "ok"


def test_archive_passes_archive_timeout(monkeypatch, tmp_path):
    captured = {}

    def _run(args, timeout=None):
        captured["timeout"] = timeout
        return _fake_completed("")

    monkeypatch.setattr(slackdump, "_run", _run)
    slackdump.archive("C1", tmp_path)
    assert captured["timeout"] == slackdump.ARCHIVE_TIMEOUT_SECONDS


def test_archive_passes_channel_users_flag(monkeypatch, tmp_path):
    captured = {}

    def _run(args, timeout=None):
        captured["args"] = args
        return _fake_completed("")

    monkeypatch.setattr(slackdump, "_run", _run)
    slackdump.archive("C1", tmp_path)
    assert "-channel-users" in captured["args"]


def test_resume_passes_resume_timeout(monkeypatch, tmp_path):
    captured = {}

    def _run(args, timeout=None):
        captured["timeout"] = timeout
        return _fake_completed("")

    monkeypatch.setattr(slackdump, "_run", _run)
    slackdump.resume(tmp_path)
    assert captured["timeout"] == slackdump.RESUME_TIMEOUT_SECONDS


def test_resume_passes_channel_users_flag(monkeypatch, tmp_path):
    captured = {}

    def _run(args, timeout=None):
        captured["args"] = args
        return _fake_completed("")

    monkeypatch.setattr(slackdump, "_run", _run)
    slackdump.resume(tmp_path)
    assert "-channel-users" in captured["args"]


def test_dedupe_passes_dedupe_timeout(monkeypatch, tmp_path):
    captured = {}

    def _run(args, timeout=None):
        captured["timeout"] = timeout
        return _fake_completed("Removed messages: 0\n")

    monkeypatch.setattr(slackdump, "_run", _run)
    slackdump.dedupe(tmp_path)
    assert captured["timeout"] == slackdump.DEDUPE_TIMEOUT_SECONDS


def test_archive_timeout_propagates_as_slackdump_error(monkeypatch, tmp_path):
    def _fake_run(cmd, capture_output, text, timeout):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    try:
        slackdump.archive("C1", tmp_path)
        assert False, "expected SlackdumpError"
    except slackdump.SlackdumpError as exc:
        assert "timed out" in str(exc)


def test_convert_export_passes_files_false(monkeypatch, tmp_path):
    # sat-tdv: convert -f export copies attachment blobs by default and
    # aborts the whole channel if one referenced blob is missing on disk
    # (e.g. manually deleted to reclaim space). The digest pipeline never
    # reads convert's copied attachments - -files=false must always be
    # passed so a missing blob can't fail conversion.
    captured = {}

    def _run(args, timeout=None):
        captured["args"] = args
        return _fake_completed("")

    monkeypatch.setattr(slackdump, "_run", _run)

    channel_dir = tmp_path / "f3test" / "general"
    out_dir = tmp_path / "out"
    slackdump.convert_export(channel_dir, out_dir)

    assert captured["args"] == [
        "convert", "-f", "export", "-files=false", "-o", str(out_dir), str(channel_dir),
    ]


def test_convert_export_failure_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(
        slackdump, "_run",
        lambda args, timeout=None: subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="boom"),
    )
    try:
        slackdump.convert_export(tmp_path, tmp_path / "out")
        assert False, "expected SlackdumpError"
    except slackdump.SlackdumpError as exc:
        assert "boom" in str(exc)


def _capture_resume_argv(monkeypatch, tmp_path, **kwargs):
    captured = {}

    def _run(args, timeout=None):
        captured["args"] = args
        return _fake_completed("")

    monkeypatch.setattr(slackdump, "_run", _run)
    slackdump.resume(tmp_path, **kwargs)
    return captured["args"]


def test_resume_default_is_recent_thread_scan(monkeypatch, tmp_path):
    assert _capture_resume_argv(monkeypatch, tmp_path) == [
        "resume", "-channel-users", "-threads", "-skip-stale-threads", "p90d", str(tmp_path),
    ]


def test_resume_full_thread_scan_has_no_stale_filter(monkeypatch, tmp_path):
    argv = _capture_resume_argv(monkeypatch, tmp_path, thread_scan="full")
    assert argv == ["resume", "-channel-users", "-threads", str(tmp_path)]


def test_resume_never_passes_dedupe(monkeypatch, tmp_path):
    for mode in slackdump.THREAD_SCAN_MODES:
        assert "-dedupe" not in _capture_resume_argv(monkeypatch, tmp_path, thread_scan=mode)


def test_resume_rejects_unknown_thread_scan(monkeypatch, tmp_path):
    import pytest

    with pytest.raises(ValueError):
        _capture_resume_argv(monkeypatch, tmp_path, thread_scan="bogus")


def test_list_channels_bypasses_slackdump_channel_cache_on_both_tiers(monkeypatch):
    # sat-55f: slackdump shares one channel cache per workspace across the
    # member-only and full tiers, and -no-chan-cache alone does not stop the
    # cached read - only a near-zero -chan-cache-retention does.
    seen_args = []

    def fake_run(args, timeout=None):
        seen_args.append(args)
        return _fake_completed("[]")

    monkeypatch.setattr(slackdump, "_run", fake_run)
    slackdump.list_channels(member_only=True)
    slackdump.list_channels(member_only=False)
    slackdump.list_dms()

    for args in seen_args:
        i = args.index("-chan-cache-retention")
        assert args[i + 1] == slackdump.CHAN_CACHE_BYPASS_RETENTION == "1ns"
        assert "-no-chan-cache" in args


def test_archive_time_from_is_passed_only_when_given(monkeypatch, tmp_path):
    captured = {}

    def _run(args, timeout=None):
        captured["args"] = args
        return _fake_completed("")

    monkeypatch.setattr(slackdump, "_run", _run)
    slackdump.archive("C1", tmp_path)
    assert "-time-from" not in captured["args"]
    slackdump.archive("C1", tmp_path, time_from="2026-09-09T12:00:00")
    args = captured["args"]
    assert args[args.index("-time-from") + 1] == "2026-09-09T12:00:00"
    assert args[-1] == "C1"


def test_convert_export_retries_with_stub_user_on_empty_users(monkeypatch, tmp_path):
    # sat-1aq: all-bot-message channel -> empty S_USER -> convert refuses.
    # Retry on a temp copy with a stub users chunk; the real archive is untouched.
    import sqlite3
    channel_dir = tmp_path / "ws" / "chan"
    channel_dir.mkdir(parents=True)
    db = channel_dir / "slackdump.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(
        """CREATE TABLE CHUNK (ID INTEGER PRIMARY KEY, UNIX_TS INTEGER NOT NULL, SESSION_ID INTEGER NOT NULL,
            TYPE_ID SMALLINT NOT NULL, NUM_REC INTEGER NOT NULL DEFAULT 0, FINAL SMALLINT NOT NULL DEFAULT 0);
           CREATE TABLE S_USER (ID TEXT NOT NULL, CHUNK_ID INTEGER NOT NULL, IDX INTEGER NOT NULL,
            USERNAME TEXT NOT NULL, DATA BLOB NOT NULL);
           INSERT INTO CHUNK (UNIX_TS, SESSION_ID, TYPE_ID) VALUES (0, 1, 0);"""
    )
    conn.commit()
    conn.close()

    calls = []

    def _run(args, timeout=None):
        calls.append(args)
        if len(calls) == 1:
            return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="empty users data base")
        src = Path(args[-1]) / "slackdump.sqlite"
        c = sqlite3.connect(src)
        assert c.execute("SELECT COUNT(*) FROM S_USER").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM CHUNK WHERE TYPE_ID = 3").fetchone()[0] == 1
        c.close()
        return _fake_completed("")

    monkeypatch.setattr(slackdump, "_run", _run)
    slackdump.convert_export(channel_dir, tmp_path / "out")

    assert len(calls) == 2
    c = sqlite3.connect(db)
    assert c.execute("SELECT COUNT(*) FROM S_USER").fetchone()[0] == 0  # real archive untouched
    c.close()
