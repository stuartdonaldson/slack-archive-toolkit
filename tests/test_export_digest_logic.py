"""Tests for the LLM digest export: one merged document spanning every
message ever archived (or the trailing N days, via --days) across every
f3* workspace. Separate from test_export_logic.py (the per-channel-month
exporter) - different schema, same underlying fixtures.
"""
import hashlib
import json
import shutil
import sqlite3
import zipfile
from pathlib import Path

import pytest

from slackbackup import catalog_logic, channel_lock, export_logic
from slackbackup.slackdump import SlackdumpError

FIXTURE = Path(__file__).parent.parent / "scripts" / "test_fixtures" / "export-archive"
_FIXTURE_USERS = json.loads((FIXTURE / "users.json").read_text())


@pytest.fixture(autouse=True)
def _fake_list_users_fn(monkeypatch):
    """build_digest/build_monthly_digests/write_monthly_digests fall back to
    the real slackdump.list_users() (a live subprocess call) whenever a test
    doesn't pass profiles_doc/list_users_fn explicitly - same fixture roster
    _fake_convert already supplies via users.json, decoupled from any
    channel's own archive (sat-c69)."""
    monkeypatch.setattr(export_logic, "_default_list_users_fn", lambda workspace: _FIXTURE_USERS)


def _make_file_db(path: Path, files: list[dict]) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE FILE (ID TEXT, DATA TEXT, MESSAGE_ID TEXT)")
    for f in files:
        message_id = f.get("message_id")
        conn.execute("INSERT INTO FILE (ID, DATA, MESSAGE_ID) VALUES (?, ?, ?)", (f["id"], json.dumps(f), message_id))
    conn.commit()
    conn.close()

A_TS = "1775811600.000100"
A1_TS = "1775811900.000100"
A2_TS = "1775901600.000100"
B_TS = "1776686400.000100"
B1_TS = "1777708800.000100"
C_TS = "1778853600.000100"


def test_select_channels_matches_glob_excludes_others(tmp_path):
    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
        {"id": "C2", "name": "1st-f", "workspace": "f3kirkland"},
        {"id": "C3", "name": "ai-coding", "workspace": "dungeons-of-finn-hill"},
    ]))

    selected = export_logic.select_channels(channels_file, "f3*")
    assert {e["workspace"] for e in selected} == {"f3pugetsound", "f3kirkland"}


def test_select_channels_accepts_comma_separated_workspace_list(tmp_path):
    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
        {"id": "C2", "name": "1st-f", "workspace": "f3kirkland"},
        {"id": "C3", "name": "ai-coding", "workspace": "dungeons-of-finn-hill"},
    ]))

    selected = export_logic.select_channels(channels_file, "f3pugetsound,f3kirkland")
    assert {e["workspace"] for e in selected} == {"f3pugetsound", "f3kirkland"}


def test_trailing_days_range_within_month():
    assert export_logic.trailing_days_range(10, "2026-06-23") == ("2026-06-14", "2026-06-23")


def test_trailing_days_range_crosses_year_boundary():
    assert export_logic.trailing_days_range(30, "2026-01-15") == ("2025-12-17", "2026-01-15")


def test_trailing_days_range_none_means_unbounded():
    assert export_logic.trailing_days_range(None, "2026-06-23") == (None, "2026-06-23")


def test_load_job_rejects_workspaces_given_as_a_bare_string(tmp_path):
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps({
        "type": "digest", "archive_root": "/archive", "workspaces": "f3pugetsound", "out": "out-{as_of}.json",
    }))

    with pytest.raises(ValueError):
        export_logic.load_job(job_file)


def test_load_job_rejects_missing_workspaces(tmp_path):
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps({"type": "digest", "archive_root": "/archive", "out": "out-{as_of}.json"}))

    with pytest.raises(ValueError):
        export_logic.load_job(job_file)


def test_load_job_accepts_workspaces_as_a_list(tmp_path):
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps({
        "type": "digest", "archive_root": "/archive", "workspaces": ["f3pugetsound"], "out": "out-{as_of}.json",
    }))

    job = export_logic.load_job(job_file)
    assert job["workspaces"] == ["f3pugetsound"]


def test_load_job_rejects_split_by_month_without_month_placeholder(tmp_path):
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps({
        "type": "digest", "archive_root": "/archive", "workspaces": ["f3pugetsound"],
        "out": "out-{as_of}.json", "split_by_month": True,
    }))

    with pytest.raises(ValueError):
        export_logic.load_job(job_file)


def test_load_job_accepts_split_by_month_with_month_placeholder(tmp_path):
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps({
        "type": "digest", "archive_root": "/archive", "workspaces": ["f3pugetsound"],
        "out": "out-{as_of}-{month}.json", "split_by_month": True,
    }))

    job = export_logic.load_job(job_file)
    assert job["split_by_month"] is True


def test_digest_message_url():
    url = export_logic.digest_message_url("f3pugetsound", "C123", "1718990400.123456")
    assert url == "https://f3pugetsound.slack.com/archives/C123/p1718990400123456"


def test_digest_channel_url():
    url = export_logic.digest_channel_url("f3pugetsound", "C123")
    assert url == "https://f3pugetsound.slack.com/archives/C123"


def test_digest_channel_url_prefers_team_id_when_given():
    # The workspace-subdomain archives/ link doesn't reliably route to the
    # right workspace in every session; app.slack.com/client/<team_id>/...
    # (what Slack's own "Copy link" on a channel actually generates) does.
    url = export_logic.digest_channel_url("f3kirkland", "C0A6VSZ1DFB", "T0A3F37ETTP")
    assert url == "https://app.slack.com/client/T0A3F37ETTP/C0A6VSZ1DFB"


def test_select_messages_in_range_nests_threads_without_month_bucketing():
    daydir = FIXTURE
    all_messages = export_logic._load_all_messages(daydir / "helpdesk")
    users_map = export_logic._load_users_map(daydir)

    from_epoch = export_logic._date_epoch("2026-04-01", "00:00:00")
    to_epoch = export_logic._date_epoch("2026-05-31", "23:59:59")
    messages = export_logic.select_messages_in_range(all_messages, users_map, from_epoch, to_epoch)

    parent_a = next(m for m in messages if m["ts"] == A_TS)
    assert [r["ts"] for r in parent_a["replies"]] == [A1_TS, A2_TS]

    parent_b = next(m for m in messages if m["ts"] == B_TS)
    assert [r["ts"] for r in parent_b["replies"]] == [B1_TS]

    assert any(m["ts"] == C_TS for m in messages)
    assert not any(m["ts"] == A1_TS for m in messages)


def test_select_messages_in_range_includes_thread_with_parent_before_window_and_reply_inside():
    users_map = {"U0A": "Al", "U0B": "Caz"}
    all_messages = [
        {"ts": "1000.000100", "thread_ts": "1000.000100", "user": "U0A", "text": "old parent"},
        {"ts": "2000.000100", "thread_ts": "1000.000100", "user": "U0B", "text": "revived reply"},
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 1900.0, 2100.0)

    assert len(messages) == 1
    parent = messages[0]
    assert parent["ts"] == "1000.000100"
    assert parent["in_scope"] is False
    assert [r["ts"] for r in parent["replies"]] == ["2000.000100"]

    activity = export_logic._channel_activity(messages)
    assert activity["root_message_count"] == 0
    assert activity["reply_count"] == 1
    assert activity["total_message_count"] == 1
    assert activity["participant_count"] == 1  # only the replying author, U0B
    assert activity["first_message_utc"] == activity["last_message_utc"]


def test_select_messages_in_range_no_in_scope_key_when_parent_and_replies_inside_window():
    users_map = {"U0A": "Al", "U0B": "Caz"}
    all_messages = [
        {"ts": "1000.000100", "thread_ts": "1000.000100", "user": "U0A", "text": "parent"},
        {"ts": "1100.000100", "thread_ts": "1000.000100", "user": "U0B", "text": "reply"},
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    assert len(messages) == 1
    assert "in_scope" not in messages[0]
    assert "in_scope" not in messages[0]["replies"][0]

    activity = export_logic._channel_activity(messages)
    assert activity["root_message_count"] == 1
    assert activity["reply_count"] == 1
    assert activity["participant_count"] == 2


def test_select_messages_in_range_excludes_thread_when_parent_and_replies_all_before_window():
    users_map = {"U0A": "Al", "U0B": "Caz"}
    all_messages = [
        {"ts": "1000.000100", "thread_ts": "1000.000100", "user": "U0A", "text": "parent"},
        {"ts": "1100.000100", "thread_ts": "1000.000100", "user": "U0B", "text": "reply"},
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 5000.0, 6000.0)

    assert messages == []


def test_select_messages_in_range_sets_local_path_on_message_file_when_blob_exists(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    upload_dir = channel_dir / "__uploads" / "F0BBJTND1KR"
    upload_dir.mkdir(parents=True)
    (upload_dir / "1014.jpg").write_bytes(b"\xff\xd8\xff")
    users_map = {"U0A": "Al"}
    all_messages = [
        {
            "ts": "1000.000100", "user": "U0A", "text": "parent",
            "files": [{"id": "F0BBJTND1KR", "name": "1014.jpg", "filetype": "jpg", "permalink": "https://x"}],
        },
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0, channel_dir=channel_dir)

    assert messages[0]["files"][0]["local_path"] == (
        "f3pugetsound/ao-active-book-club/__uploads/F0BBJTND1KR/1014.jpg"
    )


def test_select_messages_in_range_message_file_local_path_none_when_blob_missing(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    users_map = {"U0A": "Al"}
    all_messages = [
        {
            "ts": "1000.000100", "user": "U0A", "text": "parent",
            "files": [{"id": "F0BBJTND1KR", "name": "1014.jpg", "filetype": "jpg", "permalink": "https://x"}],
        },
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0, channel_dir=channel_dir)

    assert messages[0]["files"][0]["local_path"] is None


def test_select_messages_in_range_omits_local_path_when_no_channel_dir():
    users_map = {"U0A": "Al"}
    all_messages = [
        {
            "ts": "1000.000100", "user": "U0A", "text": "parent",
            "files": [{"id": "F0BBJTND1KR", "name": "1014.jpg", "filetype": "jpg", "permalink": "https://x"}],
        },
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    assert "local_path" not in messages[0]["files"][0]


def test_select_messages_in_range_carries_reactions_when_present():
    users_map = {"U0A": "Al"}
    all_messages = [
        {
            "ts": "1000.000100", "user": "U0A", "text": "parent",
            "reactions": [{"name": "+1", "count": 2, "users": ["U0A", "U0B"]}],
        },
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    assert messages[0]["reactions"] == [{"name": "+1", "count": 2, "users": ["U0A", "U0B"]}]


def test_select_messages_in_range_omits_reactions_key_when_absent():
    users_map = {"U0A": "Al"}
    all_messages = [{"ts": "1000.000100", "user": "U0A", "text": "parent"}]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    assert "reactions" not in messages[0]


def test_select_messages_in_range_carries_edited_as_utc():
    users_map = {"U0A": "Al"}
    all_messages = [
        {
            "ts": "1000.000100", "user": "U0A", "text": "parent",
            "edited": {"user": "U0A", "ts": "1000.000200"},
        },
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    assert messages[0]["edited"] == {"user": "U0A", "at_utc": export_logic._format_utc(1000.0002)}


def test_select_messages_in_range_carries_subtype_verbatim():
    users_map = {"U0A": "Al"}
    all_messages = [
        {"ts": "1000.000100", "user": "U0A", "text": "joined", "subtype": "channel_join"},
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    assert messages[0]["subtype"] == "channel_join"


def test_select_messages_in_range_unfurl_from_permalink_parses_target_channel_and_ts():
    users_map = {"U0A": "Al"}
    all_messages = [
        {
            "ts": "1000.000100", "user": "U0A", "text": "look at this",
            "attachments": [
                {
                    "is_msg_unfurl": True,
                    "from_url": "https://f3pugetsound.slack.com/archives/C123/p1778086219226429",
                    "author_name": "Caz",
                    "text": "the earlier quoted message",
                },
            ],
        },
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    unfurl = messages[0]["unfurls"][0]
    assert unfurl["url"] == "https://f3pugetsound.slack.com/archives/C123/p1778086219226429"
    assert unfurl["author_name"] == "Caz"
    assert unfurl["quoted_text"] == "the earlier quoted message"
    assert unfurl["target_channel_id"] == "C123"
    assert unfurl["target_ts"] == "1778086219.226429"


def test_select_messages_in_range_other_attachment_emits_url_and_title():
    users_map = {"U0A": "Al"}
    all_messages = [
        {
            "ts": "1000.000100", "user": "U0A", "text": "check this out",
            "attachments": [
                {"from_url": "https://example.com/page", "title": "Example Page"},
            ],
        },
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    assert messages[0]["unfurls"] == [{"url": "https://example.com/page", "title": "Example Page"}]


def test_select_messages_in_range_attachment_without_url_or_title_link_is_skipped():
    users_map = {"U0A": "Al"}
    all_messages = [
        {
            "ts": "1000.000100", "user": "U0A", "text": "no link here",
            "attachments": [{"fallback": "some fallback text with no url"}],
        },
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    assert "unfurls" not in messages[0]


def _fake_convert(channel_dir: Path, out_dir: Path) -> None:
    """Stands in for slackdump.convert_export: copies the pre-converted
    fixture day-files/users.json for whichever channel `channel_dir`'s name
    points at, keyed by directory name (helpdesk is the only fixture
    channel; tests reuse it under different workspace/channel labels by
    naming tmp dirs "helpdesk")."""
    shutil.copytree(FIXTURE / "helpdesk", out_dir / "helpdesk")
    shutil.copy(FIXTURE / "users.json", out_dir / "users.json")


def test_build_digest_merges_across_workspaces_chronologically(tmp_path):
    archive_root = tmp_path / "archive"
    for ws in ("f3pugetsound", "f3kirkland"):
        channel_dir = archive_root / ws / "helpdesk"
        channel_dir.mkdir(parents=True)
        (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
        {"id": "C2", "name": "helpdesk", "workspace": "f3kirkland"},
        {"id": "C3", "name": "ai-coding", "workspace": "dungeons-of-finn-hill"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    assert result["schema_version"] == "slack-llm-digest-v7"
    assert {c["workspace"] for c in result["channels"]} == {"f3pugetsound", "f3kirkland"}

    ts_values = [float(m["ts"]) for m in result["messages"]]
    assert ts_values == sorted(ts_values)

    parent_a = next(m for m in result["messages"] if m["ts"] == A_TS and m["workspace"] == "f3pugetsound")
    assert parent_a["channel_id"] == "C1"
    assert parent_a["message_url"] == "https://f3pugetsound.slack.com/archives/C1/p1775811600000100"
    # v3 drops posted_at_utc: redundant with posted_at_local (whose offset
    # preserves UTC derivability) and with ts itself (SlackBackup-1sx).
    assert "posted_at_utc" not in parent_a
    assert "posted_at_local" in parent_a
    assert parent_a["replies"][0]["message_url"].startswith("https://f3pugetsound.slack.com/archives/C1/")
    assert "posted_at_utc" not in parent_a["replies"][0]

    # No top-level merged author/users table - identity stays per-message.
    assert "users" not in result
    assert "authors" not in result

    # Fixture display names ("Al", "Caz", ...) carry no leadership signal.
    assert result["leadership"] == {"profile_role_matches": [], "by_region": [], "former_by_region": []}


def test_build_digest_thread_rollup_fields_on_parent_message(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    parent_a = next(m for m in result["messages"] if m["ts"] == A_TS)
    # parent_a (U0A) has two replies, both from U0B - 2 distinct
    # participants across root + replies, not 3.
    assert parent_a["reply_count"] == 2
    assert parent_a["thread_participant_count"] == 2
    assert parent_a["thread_last_reply_utc"] == "2026-04-11T10:00:00Z"

    parent_b = next(m for m in result["messages"] if m["ts"] == B_TS)
    assert parent_b["reply_count"] == 1
    assert parent_b["thread_participant_count"] == 2
    assert parent_b["thread_last_reply_utc"] == "2026-05-02T08:00:00Z"

    standalone_c = next(m for m in result["messages"] if m["ts"] == C_TS)
    assert "reply_count" not in standalone_c


def test_build_digest_manifest_describes_counting_rules(tmp_path):
    archive_root = tmp_path / "archive"
    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    assert result["manifest"]["workspaces_included"] == 0
    assert "root_message_count" in result["manifest"]["counting_rules"]
    assert result["manifest"]["known_limitations"]


def test_build_digest_workspace_activity_index_excludes_bot_channel_from_human_variant(tmp_path):
    archive_root = tmp_path / "archive"
    active_dir = archive_root / "f3pugetsound" / "helpdesk"
    active_dir.mkdir(parents=True)
    (active_dir / "slackdump.sqlite").write_bytes(b"")
    bot_dir = archive_root / "f3pugetsound" / "bot-logs"
    bot_dir.mkdir(parents=True)
    (bot_dir / "slackdump.sqlite").write_bytes(b"")
    quiet_dir = archive_root / "f3pugetsound" / "quiet"
    quiet_dir.mkdir(parents=True)
    (quiet_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
        {"id": "C2", "name": "bot-logs", "workspace": "f3pugetsound"},
        {"id": "C3", "name": "quiet", "workspace": "f3pugetsound"},
    ]))

    def convert_fn(channel_dir: Path, out_dir: Path) -> None:
        if channel_dir.name == "bot-logs":
            (out_dir / "bot-logs").mkdir(parents=True)
            day = out_dir / "bot-logs" / "2026-06-01.json"
            day.write_text(json.dumps([
                {"type": "message", "bot_id": "BBOT1", "username": "Log Bot", "ts": "1780300800.000100",
                 "text": "bot-only channel, 500 messages worth of logs"},
            ]))
            (out_dir / "users.json").write_text("[]")
        elif channel_dir.name == "quiet":
            (out_dir / "quiet").mkdir(parents=True)
            (out_dir / "users.json").write_text("[]")
        else:
            _fake_convert(channel_dir, out_dir)

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", convert_fn,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    index = next(w for w in result["workspace_activity_index"] if w["workspace"] == "f3pugetsound")
    assert index["channel_count"] == 3
    assert index["active_channel_count"] == 2
    assert index["inactive_channel_count"] == 1
    assert index["inactive_channels"] == ["quiet"]
    # bot-logs has more total messages than helpdesk would on its own in a
    # single-message comparison, but here helpdesk (8) beats bot-logs (1)
    # on total_message_count, so most_active_channel is still helpdesk -
    # the human-exclusion only matters when a bot channel would otherwise win.
    assert index["most_active_channel"]["channel"] == "helpdesk"
    assert index["most_active_human_channel"]["channel"] == "helpdesk"


def test_build_digest_most_active_human_channel_excludes_bot_posting_as_ordinary_user(tmp_path):
    """Regression for the real f3kirkland nation_bot_logs bot: it posts
    via an ordinary "U..." user account flagged is_bot in the roster, not
    via Slack's legacy bot_id field, so only the roster's is_bot flag (not
    a bot_id-prefix check) catches it."""
    archive_root = tmp_path / "archive"
    quiet_human_dir = archive_root / "f3pugetsound" / "quiet-human"
    quiet_human_dir.mkdir(parents=True)
    (quiet_human_dir / "slackdump.sqlite").write_bytes(b"")
    bot_dir = archive_root / "f3pugetsound" / "bot-logs"
    bot_dir.mkdir(parents=True)
    (bot_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "quiet-human", "workspace": "f3pugetsound"},
        {"id": "C2", "name": "bot-logs", "workspace": "f3pugetsound"},
    ]))

    def convert_fn(channel_dir: Path, out_dir: Path) -> None:
        out = out_dir / channel_dir.name
        out.mkdir(parents=True)
        if channel_dir.name == "bot-logs":
            (out / "2026-06-01.json").write_text(json.dumps([
                {"type": "message", "user": "U0BOT", "ts": f"178030{i:04d}.000100", "text": f"log line {i}"}
                for i in range(5)
            ]))
        else:
            (out / "2026-06-02.json").write_text(json.dumps([
                {"type": "message", "user": "U0A", "ts": "1780387200.000100", "text": "one human post"},
            ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", convert_fn,
        catalog_cache_dir=tmp_path / "empty-cache",
        list_users_fn=lambda ws: [
            {"id": "U0A", "name": "alice.a", "real_name": "Alice Anderson", "profile": {"display_name": "Al"}},
            {"id": "U0BOT", "name": "f3_nation", "real_name": "F3 Nation", "profile": {}, "is_bot": True},
        ],
    )

    index = next(w for w in result["workspace_activity_index"] if w["workspace"] == "f3pugetsound")
    assert index["most_active_channel"]["channel"] == "bot-logs"
    assert index["most_active_human_channel"]["channel"] == "quiet-human"


def test_build_digest_most_active_channel_excludes_bot_only_channel_when_it_would_otherwise_win(tmp_path):
    archive_root = tmp_path / "archive"
    quiet_human_dir = archive_root / "f3pugetsound" / "quiet-human"
    quiet_human_dir.mkdir(parents=True)
    (quiet_human_dir / "slackdump.sqlite").write_bytes(b"")
    bot_dir = archive_root / "f3pugetsound" / "bot-logs"
    bot_dir.mkdir(parents=True)
    (bot_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "quiet-human", "workspace": "f3pugetsound"},
        {"id": "C2", "name": "bot-logs", "workspace": "f3pugetsound"},
    ]))

    def convert_fn(channel_dir: Path, out_dir: Path) -> None:
        out = out_dir / channel_dir.name
        out.mkdir(parents=True)
        (out_dir / "users.json").write_text(json.dumps([
            {"id": "U0A", "name": "alice.a", "real_name": "Alice Anderson", "profile": {"display_name": "Al"}},
        ]))
        if channel_dir.name == "bot-logs":
            (out / "2026-06-01.json").write_text(json.dumps([
                {"type": "message", "bot_id": "BBOT1", "username": "Log Bot", "ts": f"178030{i:04d}.000100",
                 "text": f"log line {i}"}
                for i in range(5)
            ]))
        else:
            (out / "2026-06-02.json").write_text(json.dumps([
                {"type": "message", "user": "U0A", "ts": "1780387200.000100", "text": "one human post"},
            ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", convert_fn,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    index = next(w for w in result["workspace_activity_index"] if w["workspace"] == "f3pugetsound")
    assert index["most_active_channel"]["channel"] == "bot-logs"
    assert index["most_active_human_channel"]["channel"] == "quiet-human"


CANVAS_FILE = {
    "id": "F05KESM0B7C", "name": "Upcoming_Q_Schedule", "title": "Upcoming Q/Schedule",
    "mimetype": "application/vnd.slack-docs", "filetype": "quip", "pretty_type": "Canvas",
    "user": "U77PPNBFD", "created": 1690756854, "size": 2776,
    "permalink": "https://f3pugetsound.slack.com/docs/T78NKT50E/F05KESM0B7C",
}
IMAGE_FILE = {
    "id": "F0BBJTND1KR", "name": "1014.jpg", "title": "1014.jpg", "mimetype": "image/jpeg",
    "filetype": "jpg", "pretty_type": "JPEG", "user": "U01FVGV2QJZ", "created": 1700000500, "size": 605011,
    "permalink": "https://f3pugetsound.slack.com/files/U05DA6X8ZUZ/F0BBJTND1KR/1014.jpg",
}


def test_load_channel_files_includes_canvases_and_images(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE, IMAGE_FILE])

    files = export_logic._load_channel_files(channel_dir)

    assert [f["id"] for f in files] == ["F05KESM0B7C", "F0BBJTND1KR"]
    canvas = files[0]
    assert canvas["name"] == "Upcoming_Q_Schedule"
    assert canvas["title"] == "Upcoming Q/Schedule"
    assert canvas["pretty_type"] == "Canvas"
    assert canvas["creator"] == "U77PPNBFD"
    assert canvas["created_at"] == "2023-07-30T22:40:54Z"
    assert canvas["permalink"] == CANVAS_FILE["permalink"]


def test_load_channel_files_image_has_no_content_even_when_blob_exists(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    upload_dir = channel_dir / "__uploads" / "F0BBJTND1KR"
    upload_dir.mkdir(parents=True)
    (upload_dir / "1014.jpg").write_bytes(b"\xff\xd8\xff")
    _make_file_db(channel_dir / "slackdump.sqlite", [IMAGE_FILE])

    files = export_logic._load_channel_files(channel_dir)

    assert files[0]["content"] is None
    assert files[0]["local_path"] == "f3pugetsound/ao-active-book-club/__uploads/F0BBJTND1KR/1014.jpg"


def test_load_channel_files_sets_local_path_only_when_file_exists_on_disk(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    upload_dir = channel_dir / "__uploads" / "F05KESM0B7C"
    upload_dir.mkdir(parents=True)
    (upload_dir / "Upcoming_Q_Schedule").write_text("<html>schedule</html>")
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE])

    files = export_logic._load_channel_files(channel_dir)

    assert files[0]["local_path"] == "f3pugetsound/ao-active-book-club/__uploads/F05KESM0B7C/Upcoming_Q_Schedule"


def test_html_to_text_extracts_blocks_and_table_cells():
    raw = (
        "<div class=\"quip-canvas-content\"><h1>Schedule</h1>"
        "<p>Intro line.</p>"
        "<table><tr><td>Date</td><td>Q</td></tr>"
        "<tr><td>May 31</td><td><a>@U123</a></td></tr></table></div>"
    )
    text = export_logic._html_to_text(raw)
    assert "Schedule" in text.splitlines()
    assert "Intro line." in text
    assert "Date | Q" in text
    assert "May 31 | @U123" in text


def test_extract_file_content_parses_html_like_mimetype(tmp_path):
    path = tmp_path / "Upcoming_Q_Schedule"
    path.write_text("<p>Read this</p>")
    content = export_logic._extract_file_content("application/vnd.slack-docs", path)
    assert content == "Read this"


def test_extract_file_content_reads_plain_text_verbatim(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("plain notes\nline two")
    content = export_logic._extract_file_content("text/plain", path)
    assert content == "plain notes\nline two"


def test_extract_file_content_none_for_unsupported_mimetype(tmp_path):
    path = tmp_path / "movie.mp4"
    path.write_bytes(b"fake video bytes")
    assert export_logic._extract_file_content("video/mp4", path) is None


def test_extract_file_content_none_when_no_local_path():
    assert export_logic._extract_file_content("text/plain", None) is None


def test_extract_file_content_never_reads_bytes_of_an_unsupported_mimetype(tmp_path, monkeypatch):
    """sat-svu regression: the real OOM cause behind sat-811's repeated kill
    wasn't cross-channel accumulation, it was this function calling
    path.read_text() on every unsupported mimetype (images, video) before
    checking whether it was even text-shaped - harmless for a small file, but
    a several-hundred-MB video blob got fully decoded into memory just to be
    discarded. Proven here by making read_text unreachable rather than by
    provisioning an actual huge fixture file."""
    path = tmp_path / "movie.mp4"
    path.write_bytes(b"fake video bytes")

    def _boom(*args, **kwargs):
        raise AssertionError("read_text must not be called for an unsupported mimetype")

    monkeypatch.setattr(Path, "read_text", _boom)

    assert export_logic._extract_file_content("video/mp4", path) is None


_MINIMAL_PDF = b"""%PDF-1.4
1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj
2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj
3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>endobj
4 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj
5 0 obj<</Length 44>>
stream
BT /F1 12 Tf 10 100 Td (Hello world) Tj ET
endstream
endobj
xref
0 6
0000000000 65535 f
trailer<</Size 6/Root 1 0 R>>
startxref
0
%%EOF
"""


def test_extract_file_content_extracts_pdf_text(tmp_path):
    path = tmp_path / "report.pdf"
    path.write_bytes(_MINIMAL_PDF)
    content = export_logic._extract_file_content("application/pdf", path)
    assert content is not None
    assert "Hello world" in content


def test_extract_file_content_none_for_corrupt_pdf(tmp_path):
    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-1.4 not actually a pdf")
    assert export_logic._extract_file_content("application/pdf", path) is None


def test_extract_file_content_extracts_docx_text(tmp_path):
    path = tmp_path / "notes.docx"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            "word/document.xml",
            '<w:document xmlns:w="ns"><w:body><w:p><w:r><w:t>Hello docx</w:t></w:r></w:p></w:body></w:document>',
        )
    content = export_logic._extract_file_content(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document", path
    )
    assert content == "Hello docx"


def test_extract_file_content_extracts_pptx_text(tmp_path):
    path = tmp_path / "slides.pptx"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("ppt/slides/slide1.xml", '<p:sld xmlns:a="ns"><a:t>Hello pptx</a:t></p:sld>')
    content = export_logic._extract_file_content(
        "application/vnd.openxmlformats-officedocument.presentationml.presentation", path
    )
    assert content == "Hello pptx"


def test_extract_file_content_extracts_xlsx_shared_strings(tmp_path):
    path = tmp_path / "sheet.xlsx"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("xl/sharedStrings.xml", '<sst xmlns="ns"><si><t>Hello xlsx</t></si></sst>')
    content = export_logic._extract_file_content(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", path
    )
    assert content == "Hello xlsx"


def test_extract_file_content_none_for_corrupt_office_zip(tmp_path):
    path = tmp_path / "notes.docx"
    path.write_bytes(b"not actually a zip")
    content = export_logic._extract_file_content(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document", path
    )
    assert content is None


def test_load_channel_files_includes_extracted_content_for_canvas(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    upload_dir = channel_dir / "__uploads" / "F05KESM0B7C"
    upload_dir.mkdir(parents=True)
    (upload_dir / "Upcoming_Q_Schedule").write_text("<h1>Upcoming Q/Schedule</h1><p>Coverage needed.</p>")
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE])

    files = export_logic._load_channel_files(channel_dir)

    assert "Upcoming Q/Schedule" in files[0]["content"]
    assert "Coverage needed." in files[0]["content"]


def test_load_channel_files_content_is_none_when_blob_never_downloaded(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE])

    files = export_logic._load_channel_files(channel_dir)

    assert files[0]["content"] is None


def test_load_channel_files_local_path_is_none_when_blob_was_never_downloaded(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE])

    files = export_logic._load_channel_files(channel_dir)

    assert files[0]["local_path"] is None


def test_load_channel_files_dedupes_by_id_across_resume_cycles(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE, CANVAS_FILE])

    files = export_logic._load_channel_files(channel_dir)

    assert len(files) == 1


def test_load_channel_files_returns_empty_for_malformed_or_missing_archive(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    assert export_logic._load_channel_files(channel_dir) == []  # no slackdump.sqlite at all

    (channel_dir / "slackdump.sqlite").write_bytes(b"")  # 0-byte placeholder
    assert export_logic._load_channel_files(channel_dir) == []


def _make_workspace_db(path: Path, team_id: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE WORKSPACE (ID INTEGER PRIMARY KEY, TEAM_ID TEXT)")
    conn.execute("INSERT INTO WORKSPACE (TEAM_ID) VALUES (?)", (team_id,))
    conn.commit()
    conn.close()


def test_load_team_id_reads_workspace_table(tmp_path):
    channel_dir = tmp_path / "f3kirkland" / "ao-ruck-mountain"
    channel_dir.mkdir(parents=True)
    _make_workspace_db(channel_dir / "slackdump.sqlite", "T0A3F37ETTP")

    assert export_logic._load_team_id(channel_dir) == "T0A3F37ETTP"


def test_load_team_id_returns_none_for_malformed_or_missing_archive(tmp_path):
    channel_dir = tmp_path / "f3kirkland" / "ao-ruck-mountain"
    channel_dir.mkdir(parents=True)
    assert export_logic._load_team_id(channel_dir) is None  # no slackdump.sqlite at all

    (channel_dir / "slackdump.sqlite").write_bytes(b"")  # 0-byte placeholder
    assert export_logic._load_team_id(channel_dir) is None


def test_build_digest_includes_all_files_per_channel_images_and_non_image(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)

    db_path = channel_dir / "slackdump.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE FILE (ID TEXT, DATA TEXT, MESSAGE_ID TEXT)")
    conn.execute("INSERT INTO FILE (ID, DATA, MESSAGE_ID) VALUES (?, ?, ?)", (CANVAS_FILE["id"], json.dumps(CANVAS_FILE), None))
    conn.execute("INSERT INTO FILE (ID, DATA, MESSAGE_ID) VALUES (?, ?, ?)", (IMAGE_FILE["id"], json.dumps(IMAGE_FILE), None))
    conn.commit()
    conn.close()

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "ao-active-book-club", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    meta = next(c for c in result["channels"] if c["channel_id"] == "C1")
    assert [f["id"] for f in meta["files"]] == ["F05KESM0B7C", "F0BBJTND1KR"]


def test_build_digest_enriches_channels_meta_from_catalog_cache(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    cache_dir = tmp_path / "cache"
    catalog = catalog_logic.load(cache_dir, "f3pugetsound")
    catalog["channels"]["C1"] = {
        "member": True, "name": "helpdesk", "description": "Ask anything here",
        "topic": "Read the pinned FAQ first", "purpose": "Ask anything here",
        "is_private": False, "is_archived": False, "creator": "U999", "created": 1700000000,
    }
    catalog_logic.save(cache_dir, "f3pugetsound", catalog)

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=cache_dir,
    )

    meta = next(c for c in result["channels"] if c["channel_id"] == "C1")
    # topic and description (Slack's purpose, renamed to match Slack's UI
    # label) are kept distinct - no merged field (dropped in v6, see
    # ADR-0007) to collapse them
    assert meta["topic"] == "Read the pinned FAQ first"
    assert meta["description"] == "Ask anything here"
    assert meta["creator"] == "U999"
    assert meta["created_at"] == "2023-11-14T22:13:20Z"


def test_build_digest_channel_context_is_none_when_catalog_never_warmed(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "never-warmed-cache",
    )

    meta = next(c for c in result["channels"] if c["channel_id"] == "C1")
    assert meta == {
        "workspace": "f3pugetsound", "channel": "helpdesk", "channel_id": "C1", "status": "ok",
        "channel_url": "https://f3pugetsound.slack.com/archives/C1", "files": [], "kind": "public_channel",
        "topic": None, "description": None, "creator": None, "created_at": None,
        "root_message_count": 5, "reply_count": 3, "total_message_count": 8, "participant_count": 7,
        "first_message_utc": "2026-04-10T09:00:00Z", "last_message_utc": "2026-06-05T12:00:00Z",
        "activity_status": "active", "activity_status_basis": "has messages during export_scope",
    }


def test_build_digest_leadership_includes_workspace_admin_without_title_match(tmp_path):
    """A Slack workspace admin/owner is an authoritative leadership signal
    on its own - they should surface in leadership even if their display
    name carries no F3 title keyword."""
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
        list_users_fn=lambda ws: _FIXTURE_USERS + [{
            "id": "UADMIN", "name": "plainjane", "real_name": "Plain Jane",
            "profile": {"display_name": "Jane"}, "is_admin": True, "is_owner": False,
        }],
    )

    matches = result["leadership"]["profile_role_matches"]
    admin_entry = next(m for m in matches if m["id"] == "UADMIN")
    assert admin_entry["slack_roles"] == ["admin"]
    assert admin_entry["derived"] is None
    # No derived role/region to group by - doesn't appear in by_region.
    assert result["leadership"]["by_region"] == []


def test_build_digest_leadership_pulled_from_full_roster_not_just_posters(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
        list_users_fn=lambda ws: _FIXTURE_USERS + [{
            "id": "ULEADER", "name": "columbia", "real_name": "Real Columbia",
            "profile": {"display_name": "Columbia - Cascades Region Nantan"},
        }],
    )

    # The leader never posted in-range, so doesn't appear in messages...
    assert not any(m.get("user") == "ULEADER" for m in result["messages"])
    # ...but still surfaces in leadership, since that's scanned from the
    # full roster, not just posters.
    assert result["leadership"]["profile_role_matches"] == [
        {
            "id": "ULEADER",
            "workspace": "f3pugetsound",
            "display_name": "Columbia - Cascades Region Nantan",
            "real_name": "Real Columbia",
            "title": None,
            "slack_roles": [],
            "derived": {
                "possible_f3_name": "Columbia",
                "possible_region": "F3 Cascades",
                "possible_roles": [
                    {
                        "position": "Nantan", "basis": "display_name", "confidence": "medium_high",
                        "needs_confirmation": True, "status": "unclear", "is_current": None,
                        "modifier_detected": None, "source_text": "Columbia - Cascades Region Nantan",
                    }
                ],
            },
        }
    ]
    assert result["leadership"]["by_region"] == [
        {
            "region": "F3 Cascades",
            "roles": [
                {
                    "position": "Nantan",
                    "f3_name": "Columbia",
                    "status": "unclear",
                    "is_current": None,
                    "confidence": "medium_high",
                    "basis": "display_name",
                    "seen_in_workspaces": ["f3pugetsound"],
                    "source_display_names": ["Columbia - Cascades Region Nantan"],
                    "source_profile_ids": ["ULEADER"],
                    "needs_confirmation": True,
                }
            ],
        }
    ]
    assert result["leadership"]["former_by_region"] == []


def test_build_digest_leadership_dedupes_same_person_across_workspaces(tmp_path):
    archive_root = tmp_path / "archive"
    for ws in ("f3pugetsound", "f3kirkland"):
        channel_dir = archive_root / ws / "helpdesk"
        channel_dir.mkdir(parents=True)
        (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
        {"id": "C2", "name": "helpdesk", "workspace": "f3kirkland"},
    ]))

    def list_users_with_leader(workspace: str) -> list[dict]:
        # Same person, same self-reported role, separate per-workspace
        # account id - this is the duplication reported in
        # docs/llm-leadership-improvement.md.
        return _FIXTURE_USERS + [{
            "id": f"ULEADER-{workspace}", "name": "columbia", "real_name": "Real Columbia",
            "profile": {"display_name": "Columbia - Cascades Region Nantan"},
        }]

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache", list_users_fn=list_users_with_leader,
    )

    assert len(result["leadership"]["profile_role_matches"]) == 2  # one per workspace account
    by_region = result["leadership"]["by_region"]
    assert len(by_region) == 1
    role = by_region[0]["roles"][0]
    assert role["position"] == "Nantan"
    assert role["f3_name"] == "Columbia"
    assert role["seen_in_workspaces"] == ["f3kirkland", "f3pugetsound"]
    assert set(role["source_profile_ids"]) == {"ULEADER-f3kirkland", "ULEADER-f3pugetsound"}
    assert role["needs_confirmation"] is True


def test_build_digest_missing_archive_is_soft_skip(tmp_path):
    archive_root = tmp_path / "archive"  # no channel dirs created at all

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    assert result["channels"] == [
        {
            "workspace": "f3pugetsound", "channel": "helpdesk", "channel_id": "C1", "status": "missing_archive",
            "channel_url": "https://f3pugetsound.slack.com/archives/C1",
            "files": [], "kind": "public_channel", "topic": None, "description": None, "creator": None, "created_at": None,
        }
    ]
    assert result["messages"] == []


def test_build_digest_skips_locked_channel_and_continues(tmp_path):
    # sat-7k9: export shares the per-channel lock with backup/dedupe, so it
    # never reads a channel mid-write (e.g. mid-resume/dedupe). A locked
    # channel is a soft skip (like missing_archive), not a hard failure -
    # other channels must still get exported.
    archive_root = tmp_path / "archive"
    for ws in ("f3pugetsound", "f3kirkland"):
        channel_dir = archive_root / ws / "helpdesk"
        channel_dir.mkdir(parents=True)
        (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
        {"id": "C2", "name": "helpdesk", "workspace": "f3kirkland"},
    ]))

    locked_channel_dir = archive_root / "f3kirkland" / "helpdesk"
    with channel_lock.channel_lock(locked_channel_dir):
        result = export_logic.build_digest(
            channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
            catalog_cache_dir=tmp_path / "empty-cache",
        )

    statuses = {c["workspace"]: c["status"] for c in result["channels"]}
    assert statuses == {"f3pugetsound": "ok", "f3kirkland": "locked"}
    assert len(result["messages"]) > 0  # the unlocked channel's messages still made it in


def test_build_digest_skips_convert_failed_channel_and_continues(tmp_path):
    # sat-d38: -channel-users (sat-c69) can leave a channel's local S_USER
    # table empty (its only participant unresolvable), which makes `convert
    # -f export` fail hard ("empty users data base") - one such channel must
    # not abort the whole digest, same soft-skip treatment as locked/
    # missing_archive above.
    archive_root = tmp_path / "archive"
    for ws in ("f3pugetsound", "f3kirkland"):
        channel_dir = archive_root / ws / "helpdesk"
        channel_dir.mkdir(parents=True)
        (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
        {"id": "C2", "name": "helpdesk", "workspace": "f3kirkland"},
    ]))

    def flaky_convert(channel_dir: Path, out_dir: Path) -> None:
        if channel_dir.parent.name == "f3kirkland":
            raise SlackdumpError("empty users data base")
        _fake_convert(channel_dir, out_dir)

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", flaky_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    statuses = {c["workspace"]: c["status"] for c in result["channels"]}
    assert statuses == {"f3pugetsound": "ok", "f3kirkland": "convert_failed"}
    assert len(result["messages"]) > 0  # the unaffected channel's messages still made it in


def test_build_digest_zero_message_archive_skips_convert_and_is_ok(tmp_path):
    # sat-7ub: a zero-message archive has an empty S_USER, so `convert` would
    # fail "empty users data base" - skip convert, report status ok.
    import sqlite3
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "quiet"
    channel_dir.mkdir(parents=True)
    conn = sqlite3.connect(channel_dir / "slackdump.sqlite")
    conn.execute("CREATE TABLE MESSAGE (ID INTEGER)")
    conn.commit()
    conn.close()
    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([{"id": "C1", "name": "quiet", "workspace": "f3pugetsound"}]))

    def boom(channel_dir: Path, out_dir: Path) -> None:
        raise AssertionError("convert must not run for a zero-message archive")

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", boom,
        catalog_cache_dir=tmp_path / "empty-cache",
    )
    assert [c["status"] for c in result["channels"]] == ["ok"]
    assert result["messages"] == []


def test_build_digest_former_leaders_go_to_former_by_region(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
        list_users_fn=lambda ws: _FIXTURE_USERS + [{
            "id": "UFORMER", "name": "ex_nantan", "real_name": "Old Leader",
            "profile": {"display_name": "OldLeader", "title": "Former Cascades Nantan"},
        }],
    )

    assert result["leadership"]["by_region"] == []
    former = result["leadership"]["former_by_region"]
    assert len(former) == 1
    role = former[0]["roles"][0]
    assert role["position"] == "Nantan"
    assert role["status"] == "former"
    assert role["is_current"] is False


def test_load_channel_files_message_attached_file_carries_message_ts(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)

    file_with_message = CANVAS_FILE.copy()
    file_with_message["id"] = "F_WITH_MESSAGE"
    _make_file_db(channel_dir / "slackdump.sqlite", [file_with_message])

    # Manually add MESSAGE_ID to the database since _make_file_db uses the message_id key
    # We need to update the database directly
    db_path = channel_dir / "slackdump.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE FILE SET MESSAGE_ID = ? WHERE ID = ?", ("1234567890.000001", "F_WITH_MESSAGE"))
    conn.commit()
    conn.close()

    files = export_logic._load_channel_files(channel_dir)

    assert len(files) == 1
    assert files[0]["message_ts"] == "1234567890.000001"


def test_load_channel_files_channel_canvas_omits_message_ts(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE])

    files = export_logic._load_channel_files(channel_dir)

    assert len(files) == 1
    assert "message_ts" not in files[0]


def test_load_channel_files_dedupes_prefers_message_attached_over_channel_canvas(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)

    # Create two rows for the same file: one with MESSAGE_ID, one without
    db_path = channel_dir / "slackdump.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE FILE (ID TEXT, DATA TEXT, MESSAGE_ID TEXT)")
    # First row: channel canvas (MESSAGE_ID is null)
    conn.execute("INSERT INTO FILE (ID, DATA, MESSAGE_ID) VALUES (?, ?, ?)",
                 (CANVAS_FILE["id"], json.dumps(CANVAS_FILE), None))
    # Second row: same file attached to a message
    conn.execute("INSERT INTO FILE (ID, DATA, MESSAGE_ID) VALUES (?, ?, ?)",
                 (CANVAS_FILE["id"], json.dumps(CANVAS_FILE), "1234567890.000001"))
    conn.commit()
    conn.close()

    files = export_logic._load_channel_files(channel_dir)

    assert len(files) == 1
    assert files[0]["message_ts"] == "1234567890.000001"


def test_build_digest_channel_url_present_on_ok_channels(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    meta = next(c for c in result["channels"] if c["channel_id"] == "C1")
    assert meta["channel_url"] == "https://f3pugetsound.slack.com/archives/C1"
    assert meta["status"] == "ok"


def test_build_digest_channel_url_uses_team_id_when_workspace_table_present(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3kirkland" / "ao-ruck-mountain"
    channel_dir.mkdir(parents=True)
    _make_workspace_db(channel_dir / "slackdump.sqlite", "T0A3F37ETTP")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C0A6VSZ1DFB", "name": "ao-ruck-mountain", "workspace": "f3kirkland"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    meta = next(c for c in result["channels"] if c["channel_id"] == "C0A6VSZ1DFB")
    assert meta["channel_url"] == "https://app.slack.com/client/T0A3F37ETTP/C0A6VSZ1DFB"


def test_build_digest_channel_url_present_on_missing_archive_channels(tmp_path):
    archive_root = tmp_path / "archive"

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    meta = next(c for c in result["channels"] if c["channel_id"] == "C1")
    assert meta["channel_url"] == "https://f3pugetsound.slack.com/archives/C1"
    assert meta["status"] == "missing_archive"


def test_build_digest_emeritus_in_display_name_goes_to_former_by_region(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
        list_users_fn=lambda ws: _FIXTURE_USERS + [{
            "id": "UEMERITUS", "name": "padre", "real_name": "Padre",
            # Sanitized real-world format: modifier after role, trailing noise after " - "
            "profile": {"display_name": "Padre - Seattle Region Nantan Emeritus - 206.555.1234"},
        }],
    )

    assert result["leadership"]["by_region"] == []
    former = result["leadership"]["former_by_region"]
    assert len(former) == 1
    role = former[0]["roles"][0]
    assert role["status"] == "emeritus"
    assert role["is_current"] is False


def test_build_digest_title_high_role_wins_confidence_and_currency(tmp_path):
    # A profile carrying both a display-name (medium_high) and an explicit
    # title (high) role for the same region/position merges into one rollup
    # group. The group must report the title's "high" confidence (not the
    # display name's "medium_high") and, since its status resolves to
    # "current", is_current must be True - not None.
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
        list_users_fn=lambda ws: _FIXTURE_USERS + [{
            "id": "ULEADER", "name": "columbia", "real_name": "Real Columbia",
            "profile": {
                "display_name": "Columbia - Cascades Region Nantan",
                "title": "Cascades Nantan",
            },
        }],
    )

    by_region = result["leadership"]["by_region"]
    assert len(by_region) == 1
    role = by_region[0]["roles"][0]
    assert role["position"] == "Nantan"
    assert role["confidence"] == "high"
    assert role["status"] == "current"
    assert role["is_current"] is True
    assert result["leadership"]["former_by_region"] == []


def test_enrich_for_digest_reply_has_thread_ts_parent_does_not():
    """Replies carry thread_ts equal to parent ts; roots have no thread_ts."""
    parent = {"ts": "1000.000100", "user": "U0A", "text": "parent message"}
    reply = {"ts": "1100.000100", "user": "U0B", "text": "reply"}
    parent["replies"] = [reply]

    export_logic._enrich_for_digest(parent, "f3pugetsound", "helpdesk", "C1")

    assert "thread_ts" not in parent
    assert parent["posted_at_local"] == export_logic._format_local_pacific(1000.0001)
    assert reply["thread_ts"] == "1000.000100"
    assert reply["posted_at_local"] == export_logic._format_local_pacific(1100.0001)
    assert "posted_at_utc" not in parent
    assert "posted_at_utc" not in reply


def test_extract_mentions_order_and_dedupe():
    text = "hey <@U0B> and <@U0A>, also <@U0B> again"
    assert export_logic._extract_mentions(text) == ["U0B", "U0A"]


def test_extract_mentions_empty_when_no_tokens():
    assert export_logic._extract_mentions("no mentions here, just <#C123> and <!here>") == []


def test_extract_links_bare_url_has_null_label():
    links = export_logic._extract_links("check <https://example.com/page>")
    assert links == [{"url": "https://example.com/page", "label": None, "type": "external"}]


def test_extract_links_labeled_url():
    links = export_logic._extract_links("see <https://example.com/page|the docs>")
    assert links[0]["label"] == "the docs"
    assert links[0]["type"] == "external"


def test_extract_links_slack_message_link_yields_target_channel_and_ts():
    text = "look at <https://f3pugetsound.slack.com/archives/C123/p1778086219226429|this>"
    links = export_logic._extract_links(text)
    assert links[0]["type"] == "slack_message"
    assert links[0]["target_channel_id"] == "C123"
    assert links[0]["target_ts"] == "1778086219.226429"


def test_extract_links_slack_file_link():
    text = "doc <https://f3pugetsound.slack.com/files/U0A/F123/canvas>"
    links = export_logic._extract_links(text)
    assert links[0]["type"] == "slack_file"


def test_select_messages_in_range_carries_mentions_and_links():
    users_map = {"U0A": "Al"}
    all_messages = [
        {
            "ts": "1000.000100", "user": "U0A",
            "text": "hey <@U0B> check <https://example.com/page>",
        },
    ]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    assert messages[0]["mentions"] == ["U0B"]
    assert messages[0]["links"] == [{"url": "https://example.com/page", "label": None, "type": "external"}]
    # text is untouched - raw tokens survive verbatim.
    assert messages[0]["text"] == "hey <@U0B> check <https://example.com/page>"


def test_select_messages_in_range_omits_mentions_and_links_keys_when_absent():
    users_map = {"U0A": "Al"}
    all_messages = [{"ts": "1000.000100", "user": "U0A", "text": "plain text"}]

    messages = export_logic.select_messages_in_range(all_messages, users_map, 900.0, 1200.0)

    assert "mentions" not in messages[0]
    assert "links" not in messages[0]


def test_build_digest_user_index_includes_mentioned_never_posting_user_excludes_unreferenced(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    def convert_fn(channel_dir: Path, out_dir: Path) -> None:
        out = out_dir / "helpdesk"
        out.mkdir(parents=True)
        (out / "2026-06-01.json").write_text(json.dumps([
            {"type": "message", "user": "U0A", "ts": "1780300800.000100", "text": "hey <@U0MENTIONED>"},
        ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", convert_fn,
        catalog_cache_dir=tmp_path / "empty-cache",
        list_users_fn=lambda ws: [
            {"id": "U0A", "name": "alice.a", "real_name": "Alice Anderson", "profile": {"display_name": "Al"}},
            {"id": "U0MENTIONED", "name": "mo", "real_name": "Mo Mentioned",
             "profile": {"display_name": "Mo"}},
            {"id": "U0UNUSED", "name": "un", "real_name": "Un Referenced",
             "profile": {"display_name": "Un"}},
        ],
    )

    ws_index = result["user_index"]["f3pugetsound"]
    assert ws_index["U0A"] == {"display_name": "Al", "is_bot": False}
    assert ws_index["U0MENTIONED"] == {"display_name": "Mo", "is_bot": False}
    assert "U0UNUSED" not in ws_index


def test_build_digest_user_index_scoped_per_workspace_for_shared_user_id(tmp_path):
    archive_root = tmp_path / "archive"
    for ws in ("f3pugetsound", "f3kirkland"):
        channel_dir = archive_root / ws / "helpdesk"
        channel_dir.mkdir(parents=True)
        (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
        {"id": "C2", "name": "helpdesk", "workspace": "f3kirkland"},
    ]))

    def convert_fn(channel_dir: Path, out_dir: Path) -> None:
        out = out_dir / "helpdesk"
        out.mkdir(parents=True)
        (out / "2026-06-01.json").write_text(json.dumps([
            {"type": "message", "user": "U0SAME", "ts": "1780300800.000100", "text": "hi"},
        ]))

    def list_users_fn(workspace: str) -> list[dict]:
        display_name = "Puget Al" if workspace == "f3pugetsound" else "Kirkland Al"
        return [{"id": "U0SAME", "name": "same", "real_name": "Same Real Name",
                 "profile": {"display_name": display_name}}]

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", convert_fn,
        catalog_cache_dir=tmp_path / "empty-cache", list_users_fn=list_users_fn,
    )

    assert result["user_index"]["f3pugetsound"]["U0SAME"]["display_name"] == "Puget Al"
    assert result["user_index"]["f3kirkland"]["U0SAME"]["display_name"] == "Kirkland Al"


def test_enrich_for_digest_posted_at_local_has_dst_offset():
    """January timestamp shows -08:00 offset; July shows -07:00."""
    # 2026-01-15 00:00:00 UTC = epoch 1736899200
    jan_ts = 1736899200.000100
    # 2026-07-15 00:00:00 UTC = epoch 1752604800
    jul_ts = 1752604800.000100

    jan_local = export_logic._format_local_pacific(jan_ts)
    jul_local = export_logic._format_local_pacific(jul_ts)

    assert "-08:00" in jan_local
    assert "-07:00" in jul_local


# --- Block Kit mention/link extraction (SlackBackup-rie) ---
# Bot-posted backblasts (F3 Nation/PAXminer crosspost) put the *PAX*: line
# with its <@U...> mentions in blocks[0].text.text; top-level text is a
# narrative-only fallback. Extraction must cover both sources.


def test_clean_extracts_mentions_from_block_section_text():
    msg = {
        "ts": "1783887179.871339", "bot_id": "B0A3N3YRWE8", "username": "F3 Nation",
        "text": "narrative fallback with no pax list",
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn",
             "text": "*PAX*: <@U0AAA>, <@U0BBB>, Singlet, Van Winkle"}},
        ],
    }

    cleaned = export_logic._clean(msg, {}, evidence=True)

    assert cleaned["mentions"] == ["U0AAA", "U0BBB"]
    assert cleaned["text"] == "narrative fallback with no pax list"


def test_clean_mentions_ordered_across_text_then_blocks_deduped():
    msg = {
        "ts": "1000.000100", "user": "U0X",
        "text": "shout out <@U0AAA>",
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": "*PAX*: <@U0AAA>, <@U0CCC>"}},
        ],
    }

    cleaned = export_logic._clean(msg, {"U0X": "Al"}, evidence=True)

    assert cleaned["mentions"] == ["U0AAA", "U0CCC"]


def test_clean_extracts_links_from_block_section_text():
    msg = {
        "ts": "1000.000100", "user": "U0X", "text": "see below",
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn",
             "text": "sign up at <https://example.com/q-sheet|the Q sheet>"}},
        ],
    }

    cleaned = export_logic._clean(msg, {"U0X": "Al"}, evidence=True)

    assert cleaned["links"] == [
        {"url": "https://example.com/q-sheet", "label": "the Q sheet", "type": "external"},
    ]


# --- Cross-workspace mention index (SlackBackup-du5) ---
# Top-level digest "mentions" key: inverted index keyed by canonical F3
# name; only message ts stored, grouped workspace -> channel; counts,
# first/last, and URLs are derived downstream. Deterministic identity
# unification (email_hash / normalized F3 name + support); conflicting
# evidence is never merged, only flagged.


def _mentions_profiles_doc(*ws_profiles):
    return {
        "schema_version": "slack-user-profiles-v1",
        "workspaces": [
            {"workspace": ws, "status": "ok", "profiles": profiles}
            for ws, profiles in ws_profiles
        ],
    }


def _mention_profile(uid, display_name, *, name=None, real_name=None, email_hash=None, f3_name=None):
    profile = {
        "id": uid, "name": name, "real_name": real_name, "display_name": display_name,
        "title": None, "deleted": False, "slack_roles": [], "email_hash": email_hash,
    }
    if f3_name is not None:
        profile["derived_leadership"] = {"possible_f3_name": f3_name}
    return profile


def _digest_msg(ts, workspace, channel, channel_id, mentions, replies=None):
    msg = {
        "ts": ts, "user": "U0POSTER", "text": "…", "workspace": workspace,
        "channel": channel, "channel_id": channel_id,
    }
    if mentions:
        msg["mentions"] = mentions
    if replies:
        msg["replies"] = replies
    return msg


def test_mentions_index_basic_single_workspace_entry():
    profiles = _mentions_profiles_doc(
        ("f3kirkland", [_mention_profile("U0BUS", "Bus Boy")]),
    )
    messages = [
        _digest_msg("1783887179.871339", "f3kirkland", "ao-heritage-park", "C0A6DGHR7D3", ["U0BUS"]),
    ]

    index = export_logic.build_mentions_index(messages, profiles)

    entry = index["Bus Boy"]
    assert entry["aliases"] == ["Bus Boy"]
    assert entry["accounts"] == [["f3kirkland", "U0BUS"]]
    assert entry["match_confidence"] == "high"
    channel = entry["workspaces"]["f3kirkland"]["channels"]["C0A6DGHR7D3"]
    assert channel["name"] == "ao-heritage-park"
    assert channel["message_ts"] == ["1783887179.871339"]


def test_mentions_index_stores_only_ts_no_urls_or_text():
    profiles = _mentions_profiles_doc(("f3kirkland", [_mention_profile("U0BUS", "Bus Boy")]))
    messages = [_digest_msg("1000.000100", "f3kirkland", "ao-x", "C1", ["U0BUS"])]

    index = export_logic.build_mentions_index(messages, profiles)

    dumped = json.dumps(index)
    assert "slack.com" not in dumped
    assert "message_url" not in dumped
    assert "text" not in index["Bus Boy"]["workspaces"]["f3kirkland"]["channels"]["C1"]


def test_mentions_index_merges_accounts_on_email_hash_high_confidence():
    profiles = _mentions_profiles_doc(
        ("f3kirkland", [_mention_profile("U0AA", "Bus Boy", email_hash="abc123def456")]),
        ("f3redmond", [_mention_profile("U0BB", "BusBoy", email_hash="abc123def456")]),
    )
    messages = [
        _digest_msg("1000.000100", "f3kirkland", "ao-x", "C1", ["U0AA"]),
        _digest_msg("2000.000100", "f3redmond", "ao-y", "C2", ["U0BB"]),
    ]

    index = export_logic.build_mentions_index(messages, profiles)

    assert len(index) == 1
    entry = next(iter(index.values()))
    assert entry["accounts"] == [["f3kirkland", "U0AA"], ["f3redmond", "U0BB"]]
    assert entry["match_confidence"] == "high"
    assert set(entry["workspaces"]) == {"f3kirkland", "f3redmond"}


def test_mentions_index_merges_f3_name_from_profile_variants_with_real_name_support():
    """"Pure LEAD" display in one workspace (f3 name parsed out of the role
    suffix) matches plain "Pure" in another; matching real_name upgrades the
    merge to high confidence."""
    profiles = _mentions_profiles_doc(
        ("f3kirkland", [_mention_profile("U0AA", "Pure LEAD", real_name="Pat Smith", f3_name="Pure")]),
        ("f3redmond", [_mention_profile("U0BB", "Pure", real_name="Pat Smith")]),
    )
    messages = [
        _digest_msg("1000.000100", "f3kirkland", "ao-x", "C1", ["U0AA"]),
        _digest_msg("2000.000100", "f3redmond", "ao-y", "C2", ["U0BB"]),
    ]

    index = export_logic.build_mentions_index(messages, profiles)

    assert len(index) == 1
    entry = next(iter(index.values()))
    assert entry["accounts"] == [["f3kirkland", "U0AA"], ["f3redmond", "U0BB"]]
    assert entry["match_confidence"] == "high"
    assert "Pure LEAD" in entry["aliases"] and "Pure" in entry["aliases"]


def test_mentions_index_folds_simple_name_variants_medium_without_support():
    """Case/space/punctuation/hyphen variants normalize together; with no
    email or real-name support the merge is medium confidence."""
    profiles = _mentions_profiles_doc(
        ("f3kirkland", [_mention_profile("U0AA", "Bus Boy")]),
        ("f3redmond", [_mention_profile("U0BB", "bus-boy")]),
    )
    messages = [
        _digest_msg("1000.000100", "f3kirkland", "ao-x", "C1", ["U0AA"]),
        _digest_msg("2000.000100", "f3redmond", "ao-y", "C2", ["U0BB"]),
    ]

    index = export_logic.build_mentions_index(messages, profiles)

    assert len(index) == 1
    entry = next(iter(index.values()))
    assert entry["accounts"] == [["f3kirkland", "U0AA"], ["f3redmond", "U0BB"]]
    assert entry["match_confidence"] == "medium"
    assert sorted(entry["aliases"]) == ["Bus Boy", "bus-boy"]


def test_mentions_index_conflict_not_merged_flagged_ambiguous():
    """Same normalized name but different email hashes AND different real
    names: two different PAX sharing an F3 name. Never merged; one key with
    unmerged identity clusters."""
    profiles = _mentions_profiles_doc(
        ("f3kirkland", [_mention_profile("U0AA", "Mulligan", real_name="Alex North", email_hash="aaaa11112222")]),
        ("f3seattle", [_mention_profile("U0BB", "Mulligan", real_name="Chris South", email_hash="bbbb33334444")]),
    )
    messages = [
        _digest_msg("1000.000100", "f3kirkland", "ao-x", "C1", ["U0AA"]),
        _digest_msg("2000.000100", "f3seattle", "ao-y", "C2", ["U0BB"]),
    ]

    index = export_logic.build_mentions_index(messages, profiles)

    assert len(index) == 1
    entry = index["Mulligan"]
    assert entry["match_confidence"] == "ambiguous"
    identities = entry["identities"]
    assert len(identities) == 2
    all_accounts = [acct for ident in identities for acct in ident["accounts"]]
    assert sorted(map(tuple, all_accounts)) == [("f3kirkland", "U0AA"), ("f3seattle", "U0BB")]
    assert "accounts" not in entry


def test_mentions_index_groups_ts_per_channel_including_reply_mentions():
    profiles = _mentions_profiles_doc(("f3kirkland", [_mention_profile("U0BUS", "Bus Boy")]))
    reply = {"ts": "1500.000100", "user": "U0R", "text": "…", "workspace": "f3kirkland",
             "channel": "ao-x", "channel_id": "C1", "mentions": ["U0BUS"], "thread_ts": "1400.000100"}
    messages = [
        _digest_msg("1400.000100", "f3kirkland", "ao-x", "C1", None, replies=[reply]),
        _digest_msg("1000.000100", "f3kirkland", "ao-x", "C1", ["U0BUS"]),
        _digest_msg("2000.000100", "f3kirkland", "ao-other", "C2", ["U0BUS"]),
    ]

    index = export_logic.build_mentions_index(messages, profiles)

    channels = index["Bus Boy"]["workspaces"]["f3kirkland"]["channels"]
    assert channels["C1"]["message_ts"] == ["1000.000100", "1500.000100"]
    assert channels["C2"]["message_ts"] == ["2000.000100"]


def test_mentions_index_scoped_to_mentioned_users_only():
    profiles = _mentions_profiles_doc(
        ("f3kirkland", [_mention_profile("U0BUS", "Bus Boy"), _mention_profile("U0NOPE", "Never Mentioned")]),
    )
    messages = [_digest_msg("1000.000100", "f3kirkland", "ao-x", "C1", ["U0BUS"])]

    index = export_logic.build_mentions_index(messages, profiles)

    assert list(index) == ["Bus Boy"]


def test_mentions_index_unknown_uid_without_profile_keyed_by_uid():
    profiles = _mentions_profiles_doc(("f3kirkland", []))
    messages = [_digest_msg("1000.000100", "f3kirkland", "ao-x", "C1", ["U0GONE"])]

    index = export_logic.build_mentions_index(messages, profiles)

    entry = index["U0GONE"]
    assert entry["accounts"] == [["f3kirkland", "U0GONE"]]
    assert entry["match_confidence"] == "unknown"


def test_clean_user_emits_email_hash_never_raw_email():
    raw = {
        "id": "U0AA", "name": "pat.smith", "real_name": "Pat Smith",
        "profile": {"display_name": "Bus Boy", "email": "Pat.Smith@Example.com"},
    }

    cleaned = export_logic._clean_user(raw)

    import hashlib
    expected = hashlib.sha256(b"pat.smith@example.com").hexdigest()[:12]
    assert cleaned["email_hash"] == expected
    assert "Pat.Smith@Example.com" not in json.dumps(cleaned)
    assert "email" not in cleaned


def test_clean_user_email_hash_none_when_no_email():
    raw = {"id": "U0AA", "name": "bot", "profile": {"display_name": "Botty"}}

    cleaned = export_logic._clean_user(raw)

    assert cleaned["email_hash"] is None


def test_build_digest_emits_top_level_mentions_index(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    assert result["schema_version"] == "slack-llm-digest-v7"
    assert isinstance(result["mentions"], dict)
    assert "mentions_index" in result["manifest"]["counting_rules"]


def _single_channel_digest_setup(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))
    return channels_file, archive_root


def test_partition_messages_by_month_buckets_by_root_ts_not_reply_ts():
    root = {"ts": B_TS, "workspace": "f3pugetsound", "channel_id": "C1", "replies": [{"ts": B1_TS}]}
    standalone = {"ts": C_TS, "workspace": "f3pugetsound", "channel_id": "C1"}

    buckets = export_logic.partition_messages_by_month([root, standalone])

    assert buckets["2026-04"] == [root]
    assert buckets["2026-05"] == [standalone]
    # The cross-month reply (B1, dated 2026-05) stays nested under its
    # April parent rather than spawning its own May entry.
    assert root["replies"][0]["ts"] == B1_TS


def test_build_monthly_digests_keeps_late_reply_with_parent_month(tmp_path):
    channels_file, archive_root = _single_channel_digest_setup(tmp_path)

    results = export_logic.build_monthly_digests(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    april = results["2026-04"]
    april_ts = {m["ts"] for m in april["messages"]}
    assert april_ts == {A_TS, B_TS}
    parent_b = next(m for m in april["messages"] if m["ts"] == B_TS)
    assert parent_b["replies"][0]["ts"] == B1_TS

    may = results["2026-05"]
    may_ts = {m["ts"] for m in may["messages"]}
    # Standalone C is May's only root; B1 (the cross-month reply) never
    # appears as its own top-level entry in May - only nested under B.
    assert may_ts == {C_TS}
    assert all(m["ts"] != B1_TS for m in may["messages"])


def test_build_monthly_digests_stamps_month_on_export_scope(tmp_path):
    channels_file, archive_root = _single_channel_digest_setup(tmp_path)

    results = export_logic.build_monthly_digests(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    for month, doc in results.items():
        assert doc["export_scope"]["month"] == month
        assert doc["schema_version"] == "slack-llm-digest-v7"


def test_build_monthly_digests_recomputes_channel_activity_per_month(tmp_path):
    channels_file, archive_root = _single_channel_digest_setup(tmp_path)

    results = export_logic.build_monthly_digests(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    april_channel = next(c for c in results["2026-04"]["channels"] if c["channel"] == "helpdesk")
    # A (replies A1, A2) + B (reply B1, cross-month) = 2 roots, 3 replies.
    assert april_channel["root_message_count"] == 2
    assert april_channel["reply_count"] == 3

    may_channel = next(c for c in results["2026-05"]["channels"] if c["channel"] == "helpdesk")
    # C is May's only root; B1 (April parent's reply) is not double-counted
    # here - it's already counted under April's bucket.
    assert may_channel["root_message_count"] == 1
    assert may_channel["reply_count"] == 0


def test_build_monthly_digests_matches_build_digest_totals(tmp_path):
    channels_file, archive_root = _single_channel_digest_setup(tmp_path)

    full = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )
    monthly = export_logic.build_monthly_digests(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    total_roots = sum(len(doc["messages"]) for doc in monthly.values())
    assert total_roots == len(full["messages"])
    assert sorted(monthly) == ["2026-04", "2026-05", "2026-06"]


# --- sat-811 Phase 1: files_out sidecar (schema v4) ---


def test_digest_file_view_strips_content_and_blob_fields_keeps_archive_status():
    """archive_status moves INTO the digest (sat-4uf) so has_content: false
    is self-explanatory without a sidecar lookup - only the extracted text
    itself and its sidecar-only provenance fields stay sidecar-only."""
    full = {
        "id": "F1", "name": "notes.txt", "content": "hello", "content_sha256": "abc",
        "archive_status": "content_extracted", "blob_captured_at": "2026-01-01T00:00:00Z",
    }
    view = export_logic._digest_file_view(full)
    assert "content" not in view
    assert "content_sha256" not in view
    assert "blob_captured_at" not in view
    assert view["archive_status"] == "content_extracted"
    assert view["has_content"] is True
    assert view["id"] == "F1"


def test_digest_file_view_has_content_false_when_content_is_none():
    view = export_logic._digest_file_view({"id": "F1", "content": None})
    assert view["has_content"] is False


def test_build_digest_channel_files_lose_content_but_gain_has_content(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    upload_dir = channel_dir / "__uploads" / "F05KESM0B7C"
    upload_dir.mkdir(parents=True)
    (upload_dir / "Upcoming_Q_Schedule").write_text("<p>Coverage needed.</p>")
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE, IMAGE_FILE])

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "ao-active-book-club", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    meta = next(c for c in result["channels"] if c["channel_id"] == "C1")
    canvas = next(f for f in meta["files"] if f["id"] == "F05KESM0B7C")
    image = next(f for f in meta["files"] if f["id"] == "F0BBJTND1KR")
    assert "content" not in canvas
    assert canvas["has_content"] is True
    assert canvas["archive_status"] == "content_extracted"
    assert image["has_content"] is False
    # sat-4uf: has_content: false is self-explanatory from the digest alone -
    # no sidecar lookup needed to learn why (blob never downloaded here).
    assert image["archive_status"] == "no_blob"


def test_load_channel_files_sets_content_sha256_and_archive_status(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    upload_dir = channel_dir / "__uploads" / "F05KESM0B7C"
    upload_dir.mkdir(parents=True)
    (upload_dir / "Upcoming_Q_Schedule").write_text("<p>Coverage needed.</p>")
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE, IMAGE_FILE])

    files = export_logic._load_channel_files(channel_dir)

    canvas = next(f for f in files if f["id"] == "F05KESM0B7C")
    image = next(f for f in files if f["id"] == "F0BBJTND1KR")
    assert canvas["archive_status"] == "content_extracted"
    assert canvas["content_sha256"] == hashlib.sha256(canvas["content"].encode("utf-8")).hexdigest()
    assert image["archive_status"] == "no_blob"  # blob never downloaded in this fixture
    assert image["content_sha256"] is None


def test_load_channel_files_archive_status_tombstone_when_mode_is_tombstone(tmp_path):
    channel_dir = tmp_path / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    tombstoned = {**CANVAS_FILE, "id": "FDEAD1", "mode": "tombstone"}
    _make_file_db(channel_dir / "slackdump.sqlite", [tombstoned])

    files = export_logic._load_channel_files(channel_dir)

    assert files[0]["archive_status"] == "tombstone"


# --- sat-4uf: routine unsupported-media classification and the files_out
# sidecar inclusion rule (slack-llm-files-v2) ---


def test_is_ordinary_unsupported_media_true_for_image_video_audio_mimetypes():
    assert export_logic._is_ordinary_unsupported_media("image/jpeg", "jpg") is True
    assert export_logic._is_ordinary_unsupported_media("video/quicktime", "mov") is True
    assert export_logic._is_ordinary_unsupported_media("audio/mpeg", "mp3") is True


def test_is_ordinary_unsupported_media_false_for_pdf_and_unrecognized_mimetypes():
    assert export_logic._is_ordinary_unsupported_media("application/pdf", "pdf") is False
    assert export_logic._is_ordinary_unsupported_media("application/octet-stream", "bin") is False


def test_is_ordinary_unsupported_media_falls_back_to_filetype_when_mimetype_missing():
    assert export_logic._is_ordinary_unsupported_media(None, "heic") is True
    assert export_logic._is_ordinary_unsupported_media("", "mp4") is True
    assert export_logic._is_ordinary_unsupported_media(None, "pdf") is False
    assert export_logic._is_ordinary_unsupported_media(None, None) is False


def test_sidecar_worth_keeping_true_for_content_extracted_regardless_of_mimetype():
    entry = {"archive_status": "content_extracted", "mimetype": "image/jpeg", "filetype": "jpg"}
    assert export_logic._sidecar_worth_keeping(entry) is True


def test_sidecar_worth_keeping_true_for_tombstone_regardless_of_mimetype():
    entry = {"archive_status": "tombstone", "mimetype": "image/jpeg", "filetype": "jpg"}
    assert export_logic._sidecar_worth_keeping(entry) is True


def test_sidecar_worth_keeping_false_for_no_blob_ordinary_media():
    entry = {"archive_status": "no_blob", "mimetype": "image/jpeg", "filetype": "jpg"}
    assert export_logic._sidecar_worth_keeping(entry) is False


def test_sidecar_worth_keeping_false_for_unsupported_type_ordinary_media():
    entry = {"archive_status": "unsupported_type", "mimetype": "video/quicktime", "filetype": "mov"}
    assert export_logic._sidecar_worth_keeping(entry) is False


def test_sidecar_worth_keeping_true_for_no_blob_non_media_mimetype():
    """A PDF that never downloaded is exceptional - it should have had
    extractable text - unlike an ordinary image with no blob."""
    entry = {"archive_status": "no_blob", "mimetype": "application/pdf", "filetype": "pdf"}
    assert export_logic._sidecar_worth_keeping(entry) is True


def test_sidecar_worth_keeping_true_when_archive_status_missing():
    """Conservative default for entries with no archive_status set at all
    (e.g. synthetic/older callers) - unknown is kept, not treated as routine."""
    assert export_logic._sidecar_worth_keeping({"id": "F1"}) is True


def _canvas_update_message(ts: str, editor_text: str, file_id: str) -> dict:
    return {
        "type": "message", "subtype": "tabbed_canvas_updated", "user": "USLACKBOT", "ts": ts,
        "blocks": [
            {"type": "rich_text", "elements": [
                {"type": "rich_text_section", "elements": [
                    {"type": "text", "text": f"{editor_text} made updates to a canvas tab: "},
                    {"type": "canvas", "Raw": json.dumps({"type": "canvas", "file_id": file_id})},
                ]},
            ]},
        ],
    }


def test_parse_canvas_update_message_extracts_editor_and_file_id():
    msg = _canvas_update_message("1780000000.000100", "Daniel Hüsch", "F05KESM0B7C")
    parsed = export_logic._parse_canvas_update_message(msg)
    assert parsed == {"file_id": "F05KESM0B7C", "editor_name": "Daniel Hüsch", "ts": "1780000000.000100"}


def test_parse_canvas_update_message_unwraps_double_wrapped_raw_from_slackdump_export():
    """Regression: `slackdump convert -f export` has no native struct for
    this rich_text sub-element, so it round-trips it through its own
    generic {"type":..., "Raw": <json-string>} wrapper on top of whatever
    was already in the archive - observed 2 levels deep on a real
    f3nation message (sat-811 §9), not the 1 level a raw sqlite row
    shows."""
    double_wrapped = {
        "type": "message", "subtype": "tabbed_canvas_updated", "user": "USLACKBOT", "ts": "1780000000.000100",
        "blocks": [
            {"type": "rich_text", "elements": [
                {"type": "rich_text_section", "elements": [
                    {"type": "text", "text": "James Carroll made updates to a canvas tab: "},
                    {"type": "canvas", "Raw": json.dumps({
                        "type": "canvas",
                        "Raw": json.dumps({"type": "canvas", "file_id": "F0A7R2GS743"}),
                    })},
                ]},
            ]},
        ],
    }
    parsed = export_logic._parse_canvas_update_message(double_wrapped)
    assert parsed == {"file_id": "F0A7R2GS743", "editor_name": "James Carroll", "ts": "1780000000.000100"}


def test_parse_canvas_update_message_none_for_other_subtypes():
    assert export_logic._parse_canvas_update_message({"subtype": "channel_join", "ts": "1.0"}) is None


def test_parse_canvas_update_message_none_when_block_shape_unrecognized():
    msg = {"type": "message", "subtype": "tabbed_canvas_updated", "user": "USLACKBOT", "ts": "1.0", "blocks": []}
    assert export_logic._parse_canvas_update_message(msg) is None


def test_resolve_canvas_event_resolves_single_editor_unambiguously():
    profiles = {"U1": {"id": "U1", "real_name": "Daniel Hüsch"}}
    event = {"ts": "1780000000.000100", "editor_name": "Daniel Hüsch", "channel": "ao-book-club", "channel_id": "C1"}
    resolved = export_logic._resolve_canvas_event(event, profiles)
    assert resolved["editor_user_id"] == "U1"
    assert resolved["editor_match_confidence"] == "high"
    assert resolved["message_ts"] == "1780000000.000100"


def test_resolve_canvas_event_never_guesses_compound_editor():
    profiles = {"U1": {"id": "U1", "real_name": "Daniel Hüsch"}, "U2": {"id": "U2", "real_name": "Justin Kinney"}}
    event = {
        "ts": "1780000000.000100", "editor_name": "Daniel Hüsch and Justin Kinney",
        "channel": "ao-book-club", "channel_id": "C1",
    }
    resolved = export_logic._resolve_canvas_event(event, profiles)
    assert "editor_user_id" not in resolved
    assert "editor_match_confidence" not in resolved
    assert resolved["editor_name"] == "Daniel Hüsch and Justin Kinney"


def _canvas_update_convert_fn(channel_dir: Path, out_dir: Path) -> None:
    """A convert_fn stand-in producing one human root message plus one
    tabbed_canvas_updated system message referencing CANVAS_FILE."""
    out = out_dir / channel_dir.name
    out.mkdir(parents=True)
    (out_dir / "users.json").write_text(json.dumps([
        {"id": "U1", "name": "daniel", "real_name": "Daniel Hüsch", "profile": {"display_name": "Daniel"}},
    ]))
    (out / "2026-06-02.json").write_text(json.dumps([
        {"type": "message", "user": "U1", "ts": "1780387200.000100", "text": "morning post"},
        _canvas_update_message("1780387300.000100", "Daniel Hüsch", CANVAS_FILE["id"]),
    ]))


def test_gather_digest_data_strips_canvas_update_messages_and_fixes_counts(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE])

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "ao-active-book-club", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _canvas_update_convert_fn,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    assert all(m.get("subtype") != "tabbed_canvas_updated" for m in result["messages"])
    meta = next(c for c in result["channels"] if c["channel_id"] == "C1")
    assert meta["root_message_count"] == 1  # the canvas notice no longer counts
    assert meta["participant_count"] == 1  # USLACKBOT excluded


def test_gather_digest_data_files_out_sink_collects_content_and_modification_history(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE])

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "ao-active-book-club", "workspace": "f3pugetsound"},
    ]))

    sink: list[dict] = []
    export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _canvas_update_convert_fn,
        catalog_cache_dir=tmp_path / "empty-cache", files_out_sink=sink,
        list_users_fn=lambda ws: [
            {"id": "U1", "name": "daniel", "real_name": "Daniel Hüsch", "profile": {"display_name": "Daniel"}},
        ],
    )

    entry = next(f for f in sink if f["id"] == CANVAS_FILE["id"])
    assert entry["workspace"] == "f3pugetsound"
    assert entry["channel_id"] == "C1"
    assert entry["modification_history_completeness"] == "partial"
    event = entry["modification_history"][0]
    assert event["editor_name"] == "Daniel Hüsch"
    assert event["editor_user_id"] == "U1"
    assert event["message_ts"] == "1780387300.000100"


def test_merge_files_out_first_run_stamps_first_seen_at_no_content_changed(tmp_path):
    entries = [{"workspace": "f3pugetsound", "channel_id": "C1", "id": "F1", "content_sha256": "abc"}]
    doc = export_logic.merge_files_out(entries, None, "2026-07-01T00:00:00Z")

    assert doc["schema_version"] == "slack-llm-files-v2"
    assert doc["files"][0]["first_seen_at"] == "2026-07-01T00:00:00Z"
    assert doc["files"][0]["content_changed_at"] is None


def test_merge_files_out_carries_forward_first_seen_at_unchanged_content(tmp_path):
    entries = [{"workspace": "f3pugetsound", "channel_id": "C1", "id": "F1", "content_sha256": "abc"}]
    previous = {"files": [{
        "workspace": "f3pugetsound", "channel_id": "C1", "id": "F1", "content_sha256": "abc",
        "first_seen_at": "2026-01-01T00:00:00Z", "content_changed_at": None,
    }]}

    doc = export_logic.merge_files_out(entries, previous, "2026-07-01T00:00:00Z")

    assert doc["files"][0]["first_seen_at"] == "2026-01-01T00:00:00Z"
    assert doc["files"][0]["content_changed_at"] is None


def test_merge_files_out_stamps_content_changed_at_when_sha_differs(tmp_path):
    entries = [{"workspace": "f3pugetsound", "channel_id": "C1", "id": "F1", "content_sha256": "xyz"}]
    previous = {"files": [{
        "workspace": "f3pugetsound", "channel_id": "C1", "id": "F1", "content_sha256": "abc",
        "first_seen_at": "2026-01-01T00:00:00Z", "content_changed_at": None,
    }]}

    doc = export_logic.merge_files_out(entries, previous, "2026-07-01T00:00:00Z")

    assert doc["files"][0]["first_seen_at"] == "2026-01-01T00:00:00Z"
    assert doc["files"][0]["content_changed_at"] == "2026-07-01T00:00:00Z"


def test_merge_files_out_last_modified_at_is_max_of_modification_history():
    entries = [{
        "workspace": "f3pugetsound", "channel_id": "C1", "id": "F1", "content_sha256": "abc",
        "modification_history": [{"at": "2026-03-01T00:00:00Z"}, {"at": "2026-07-01T00:00:00Z"}],
    }]
    doc = export_logic.merge_files_out(entries, None, "2026-07-02T00:00:00Z")
    assert doc["files"][0]["last_modified_at"] == "2026-07-01T00:00:00Z"


def test_merge_files_out_is_additive_carries_forward_entry_out_of_this_runs_scan():
    """A file recorded in a prior run but absent from this run's entries
    (channel fell outside a --workspace/--channel selector, its 90-day
    Slack retention window expired, or its archive is transiently
    missing) stays in the sidecar unchanged rather than being dropped -
    the sidecar must not destroy its own record of a file Slack has
    already destroyed."""
    entries: list[dict] = []  # nothing seen this run - e.g. a narrow --channel selector
    previous = {"files": [{
        "workspace": "f3pugetsound", "channel_id": "C1", "id": "F1", "content_sha256": "abc",
        "first_seen_at": "2026-01-01T00:00:00Z", "content_changed_at": None,
    }]}

    doc = export_logic.merge_files_out(entries, previous, "2026-07-01T00:00:00Z")

    assert len(doc["files"]) == 1
    assert doc["files"][0] == previous["files"][0]  # carried forward byte-for-byte


def test_merge_files_out_skips_malformed_prior_entries():
    entries = [{"workspace": "f3pugetsound", "channel_id": "C1", "id": "F1", "content_sha256": "abc"}]
    previous = {"files": [
        {"id": "F2"},  # missing workspace/channel_id - malformed, must not raise or leak into output
        "not-a-dict",
        {"workspace": "f3pugetsound", "channel_id": "C1", "id": "F1", "content_sha256": "abc",
         "first_seen_at": "2026-01-01T00:00:00Z", "content_changed_at": None},
    ]}

    doc = export_logic.merge_files_out(entries, previous, "2026-07-01T00:00:00Z")

    assert [f["id"] for f in doc["files"]] == ["F1"]
    assert doc["files"][0]["first_seen_at"] == "2026-01-01T00:00:00Z"


def test_merge_files_out_ignores_non_dict_previous_sidecar():
    entries = [{"workspace": "f3pugetsound", "channel_id": "C1", "id": "F1", "content_sha256": "abc"}]

    doc = export_logic.merge_files_out(entries, "garbage", "2026-07-01T00:00:00Z")

    assert doc["files"][0]["first_seen_at"] == "2026-07-01T00:00:00Z"


def test_merge_files_out_drops_routine_media_entry_from_this_runs_entries():
    entries = [{
        "workspace": "f3pugetsound", "channel_id": "C1", "id": "F1",
        "archive_status": "unsupported_type", "mimetype": "image/jpeg", "filetype": "jpg",
    }]

    doc = export_logic.merge_files_out(entries, None, "2026-07-01T00:00:00Z")

    assert doc["files"] == []


def test_merge_files_out_keeps_non_media_no_blob_entry_from_this_runs_entries():
    entries = [{
        "workspace": "f3pugetsound", "channel_id": "C1", "id": "F1",
        "archive_status": "no_blob", "mimetype": "application/pdf", "filetype": "pdf",
    }]

    doc = export_logic.merge_files_out(entries, None, "2026-07-01T00:00:00Z")

    assert [f["id"] for f in doc["files"]] == ["F1"]


def test_merge_files_out_prunes_routine_media_entry_carried_from_previous_sidecar():
    """sat-4uf: the sidecar self-cleans on merge - a legacy image/video/audio
    no_blob/unsupported_type record from before this change drops out the
    next time the sidecar is written, even though nothing this run touches
    that file (it's out of this run's --workspace/--channel scope)."""
    previous = {"files": [{
        "workspace": "f3pugetsound", "channel_id": "C1", "id": "F1",
        "archive_status": "unsupported_type", "mimetype": "image/jpeg", "filetype": "jpg",
        "first_seen_at": "2026-01-01T00:00:00Z", "content_changed_at": None,
    }]}

    doc = export_logic.merge_files_out([], previous, "2026-07-01T00:00:00Z")

    assert doc["files"] == []


def test_merge_files_out_still_carries_forward_non_media_entry_out_of_scope():
    previous = {"files": [{
        "workspace": "f3pugetsound", "channel_id": "C1", "id": "F1",
        "archive_status": "no_blob", "mimetype": "application/pdf", "filetype": "pdf",
        "first_seen_at": "2026-01-01T00:00:00Z", "content_changed_at": None,
    }]}

    doc = export_logic.merge_files_out([], previous, "2026-07-01T00:00:00Z")

    assert doc["files"] == previous["files"]


# --- consistency metrics (sat-ejk.6: deterministic referential-integrity
# counts over the digest's own channels/messages/user_index) ---


def test_compute_consistency_counts_duplicate_channel_ids():
    channels_out = [
        {"workspace": "f3pugetsound", "channel_id": "C1", "files": []},
        {"workspace": "f3pugetsound", "channel_id": "C1", "files": []},
        {"workspace": "f3pugetsound", "channel_id": "C2", "files": []},
        {"workspace": "f3kirkland", "channel_id": "C1", "files": []},  # different workspace, not a duplicate
    ]

    result = export_logic._compute_consistency(channels_out, [], {})

    assert result["channel_id_duplicate_count"] == 1


def test_compute_consistency_file_reference_and_has_content_split():
    channels_out = [
        {"workspace": "f3pugetsound", "channel_id": "C1", "files": [
            {"id": "F1", "has_content": True},
            {"id": "F2", "has_content": False},
            {"id": "F3", "has_content": False},
        ]},
    ]

    result = export_logic._compute_consistency(channels_out, [], {})

    assert result["file_reference_count"] == 3
    assert result["file_has_content_true_count"] == 1
    assert result["file_has_content_false_count"] == 2


def test_compute_consistency_file_archive_status_counts():
    """sat-4uf: has_content's true/false split doesn't say *why* a file has
    no content - archive_status_counts breaks that out so a consumer can
    tell routine unsupported media apart from an exceptional failure
    without re-deriving it from individual file entries."""
    channels_out = [
        {"workspace": "f3pugetsound", "channel_id": "C1", "files": [
            {"id": "F1", "has_content": True, "archive_status": "content_extracted"},
            {"id": "F2", "has_content": False, "archive_status": "unsupported_type"},
            {"id": "F3", "has_content": False, "archive_status": "unsupported_type"},
            {"id": "F4", "has_content": False, "archive_status": "no_blob"},
            {"id": "F5", "has_content": False, "archive_status": "tombstone"},
        ]},
    ]

    result = export_logic._compute_consistency(channels_out, [], {})

    assert result["file_archive_status_counts"] == {
        "content_extracted": 1, "unsupported_type": 2, "no_blob": 1, "tombstone": 1,
    }


def test_compute_consistency_file_message_ts_matched_against_digest_messages():
    channels_out = [
        {"workspace": "f3pugetsound", "channel_id": "C1", "files": [
            {"id": "F1", "has_content": True, "message_ts": "1000.0001"},  # matches the root below
            {"id": "F2", "has_content": False, "message_ts": "9999.0001"},  # no matching message
            {"id": "F3", "has_content": False},  # no message_ts at all - not counted as present
        ]},
    ]
    messages_slice = [
        {"ts": "1000.0001", "workspace": "f3pugetsound", "channel_id": "C1", "replies": [
            {"ts": "1000.0002", "workspace": "f3pugetsound", "channel_id": "C1"},
        ]},
    ]

    result = export_logic._compute_consistency(channels_out, messages_slice, {})

    assert result["file_message_ts_present_count"] == 2
    assert result["file_message_ts_matched_count"] == 1
    assert result["file_message_ts_unmatched_count"] == 1


def test_compute_consistency_file_message_ts_matches_a_reply_too():
    channels_out = [
        {"workspace": "f3pugetsound", "channel_id": "C1", "files": [
            {"id": "F1", "has_content": True, "message_ts": "1000.0002"},  # matches the reply, not the root
        ]},
    ]
    messages_slice = [
        {"ts": "1000.0001", "workspace": "f3pugetsound", "channel_id": "C1", "replies": [
            {"ts": "1000.0002", "workspace": "f3pugetsound", "channel_id": "C1"},
        ]},
    ]

    result = export_logic._compute_consistency(channels_out, messages_slice, {})

    assert result["file_message_ts_matched_count"] == 1
    assert result["file_message_ts_unmatched_count"] == 0


def test_compute_consistency_in_scope_false_orphan_flags_a_parent_with_no_replies():
    # select_messages_in_range never actually produces this shape (an
    # in_scope: false parent always carries the reply that pulled it in) -
    # this exercises the sanity check as an invariant, not a reachable
    # real-world case.
    messages_slice = [
        {"ts": "1000.0001", "workspace": "f3pugetsound", "channel_id": "C1", "in_scope": False},
    ]

    result = export_logic._compute_consistency([], messages_slice, {})

    assert result["in_scope_false_orphan_count"] == 1


def test_compute_consistency_in_scope_false_with_replies_is_not_an_orphan():
    messages_slice = [
        {"ts": "1000.0001", "workspace": "f3pugetsound", "channel_id": "C1", "in_scope": False,
         "replies": [{"ts": "1000.0002", "workspace": "f3pugetsound", "channel_id": "C1"}]},
    ]

    result = export_logic._compute_consistency([], messages_slice, {})

    assert result["in_scope_false_orphan_count"] == 0


def test_compute_consistency_mention_unresolved_against_user_index():
    messages_slice = [
        {"ts": "1000.0001", "workspace": "f3pugetsound", "channel_id": "C1", "mentions": ["U1", "U2"]},
    ]
    user_index = {"f3pugetsound": {"U1": {"display_name": "Al", "is_bot": False}}}

    result = export_logic._compute_consistency([], messages_slice, user_index)

    assert result["mention_unresolved_count"] == 1


def test_compute_consistency_mention_resolved_when_present_in_user_index():
    messages_slice = [
        {"ts": "1000.0001", "workspace": "f3pugetsound", "channel_id": "C1", "mentions": ["U1"]},
    ]
    user_index = {"f3pugetsound": {"U1": {"display_name": "Al", "is_bot": False}}}

    result = export_logic._compute_consistency([], messages_slice, user_index)

    assert result["mention_unresolved_count"] == 0


def test_compute_consistency_includes_interpretation_notes():
    result = export_logic._compute_consistency([], [], {})

    assert "scope" in result["notes"]
    assert "in_scope_false_orphan_count" in result["notes"]
    assert "mention_unresolved_count" in result["notes"]
    assert "file_message_ts_unmatched_count" in result["notes"]


def test_build_digest_emits_consistency_block(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "helpdesk"
    channel_dir.mkdir(parents=True)
    (channel_dir / "slackdump.sqlite").write_bytes(b"")

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "helpdesk", "workspace": "f3pugetsound"},
    ]))

    result = export_logic.build_digest(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    assert result["consistency"]["channel_id_duplicate_count"] == 0
    assert result["consistency"]["in_scope_false_orphan_count"] == 0
    assert "consistency" in result["manifest"]["counting_rules"]


# --- sat-811 Phase 2 / sat-svu: month-sharded spill ---


def _multi_channel_digest_setup(tmp_path, workspaces=("f3aaa", "f3bbb", "f3ccc")):
    """Three channels (one per workspace, alphabetically-ordered to match
    both channels.json's declaration order and the spill's glob-sorted
    read-back order - see the parity test below) all backed by the same
    3-month "helpdesk" fixture via _fake_convert, giving >=3 channels x
    >=2 months from existing fixture data."""
    archive_root = tmp_path / "archive"
    entries = []
    for ws in workspaces:
        channel_dir = archive_root / ws / "helpdesk"
        channel_dir.mkdir(parents=True)
        (channel_dir / "slackdump.sqlite").write_bytes(b"")
        entries.append({"id": f"C-{ws}", "name": "helpdesk", "workspace": ws})

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps(entries))
    return channels_file, archive_root


_STUB_PROFILES_DOC = {"schema_version": "slack-user-profiles-v1", "workspaces": []}


def test_gather_and_shard_flushes_each_channel_before_converting_the_next(tmp_path):
    channels_file, archive_root = _multi_channel_digest_setup(tmp_path)
    spill_dir = tmp_path / "spill"
    shard_counts_before_convert: list[int] = []

    def spy_convert(channel_dir: Path, out_dir: Path) -> None:
        months_root = spill_dir / "months"
        shards = list(months_root.glob("*/*.ndjson")) if months_root.exists() else []
        shard_counts_before_convert.append(len(shards))
        _fake_convert(channel_dir, out_dir)

    # A precomputed (stub) profiles_doc so build_user_profiles' own
    # one-conversion-per-workspace call doesn't interleave with (and
    # confuse counting of) the per-channel conversions under test.
    export_logic.gather_and_shard_digest_data(
        channels_file, archive_root, "f3*", None, "2026-06-23", spy_convert,
        tmp_path / "empty-cache", None, _STUB_PROFILES_DOC, spill_dir,
    )

    # Channel 1 converts before anything is spilled; channel 2 converts
    # only after channel 1's shards already sit on disk; channel 3 only
    # after both prior channels' shards do - proves the gather phase
    # never holds more than one channel's messages resident at a time
    # (each is flushed to disk and released before the next is read).
    assert shard_counts_before_convert[0] == 0
    assert shard_counts_before_convert[1] >= 1
    assert shard_counts_before_convert[2] >= shard_counts_before_convert[1]


def test_gather_and_shard_spill_layout_matches_design(tmp_path):
    channels_file, archive_root = _multi_channel_digest_setup(tmp_path)
    spill_dir = tmp_path / "spill"

    channels_meta, months_seen, _, _, _ = export_logic.gather_and_shard_digest_data(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        tmp_path / "empty-cache", None, None, spill_dir,
    )

    assert months_seen == {"2026-04", "2026-05", "2026-06"}
    assert len(channels_meta) == 3
    for month in months_seen:
        shards = list((spill_dir / "months" / month).glob("*.ndjson"))
        assert len(shards) >= 1
    for ws in ("f3aaa", "f3bbb", "f3ccc"):
        assert (spill_dir / "done" / f"{ws}__C-{ws}").exists()
    assert (spill_dir / "files.ndjson").exists()


def test_gather_and_shard_skips_locked_channel_and_continues(tmp_path):
    # sat-7k9, same reasoning as build_digest's equivalent test.
    channels_file, archive_root = _multi_channel_digest_setup(tmp_path)
    spill_dir = tmp_path / "spill"

    locked_channel_dir = archive_root / "f3bbb" / "helpdesk"
    with channel_lock.channel_lock(locked_channel_dir):
        channels_meta, months_seen, _, _, _ = export_logic.gather_and_shard_digest_data(
            channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
            tmp_path / "empty-cache", None, None, spill_dir,
        )

    statuses = {c["workspace"]: c["status"] for c in channels_meta}
    assert statuses == {"f3aaa": "ok", "f3bbb": "locked", "f3ccc": "ok"}
    assert months_seen == {"2026-04", "2026-05", "2026-06"}  # unlocked channels still contributed


def test_gather_and_shard_skips_convert_failed_channel_and_continues(tmp_path):
    # sat-d38, same reasoning as build_digest's equivalent test.
    channels_file, archive_root = _multi_channel_digest_setup(tmp_path)
    spill_dir = tmp_path / "spill"

    def flaky_convert(channel_dir: Path, out_dir: Path) -> None:
        if channel_dir.parent.name == "f3bbb":
            raise SlackdumpError("empty users data base")
        _fake_convert(channel_dir, out_dir)

    channels_meta, months_seen, _, _, _ = export_logic.gather_and_shard_digest_data(
        channels_file, archive_root, "f3*", None, "2026-06-23", flaky_convert,
        tmp_path / "empty-cache", None, None, spill_dir,
    )

    statuses = {c["workspace"]: c["status"] for c in channels_meta}
    assert statuses == {"f3aaa": "ok", "f3bbb": "convert_failed", "f3ccc": "ok"}
    assert months_seen == {"2026-04", "2026-05", "2026-06"}  # unaffected channels still contributed


def test_write_monthly_digests_matches_build_monthly_digests(tmp_path):
    channels_file, archive_root = _multi_channel_digest_setup(tmp_path)

    expected = export_logic.build_monthly_digests(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert,
        catalog_cache_dir=tmp_path / "empty-cache-a",
    )

    out_template = str(tmp_path / "streamed-{month}.json")
    written = export_logic.write_monthly_digests(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert, out_template,
        catalog_cache_dir=tmp_path / "empty-cache-b",
    )

    assert sorted(p.name for p in written) == sorted(f"streamed-{month}.json" for month in expected)
    assert sorted(expected) == ["2026-04", "2026-05", "2026-06"]
    for month, expected_doc in expected.items():
        streamed_doc = json.loads((tmp_path / f"streamed-{month}.json").read_text())
        # generated_at is a live wall-clock timestamp on both sides -
        # excluded from the comparison, everything else must match exactly.
        assert {**streamed_doc, "generated_at": None} == {**expected_doc, "generated_at": None}


def test_write_monthly_digests_uses_own_temporary_spill_dir_and_cleans_up(tmp_path):
    channels_file, archive_root = _multi_channel_digest_setup(tmp_path)
    out_template = str(tmp_path / "streamed-{month}.json")

    written = export_logic.write_monthly_digests(
        channels_file, archive_root, "f3*", None, "2026-06-23", _fake_convert, out_template,
        catalog_cache_dir=tmp_path / "empty-cache",
    )

    assert len(written) == 3
    for path in written:
        assert path.exists()
    # No spill directory left behind in tmp_path itself (a fresh
    # TemporaryDirectory elsewhere is used and removed on success).
    assert not any(p.name == "spill" for p in tmp_path.iterdir())


def test_write_monthly_digests_writes_files_out_sidecar_from_spill(tmp_path):
    archive_root = tmp_path / "archive"
    channel_dir = archive_root / "f3pugetsound" / "ao-active-book-club"
    channel_dir.mkdir(parents=True)
    _make_file_db(channel_dir / "slackdump.sqlite", [CANVAS_FILE])

    channels_file = tmp_path / "channels.json"
    channels_file.write_text(json.dumps([
        {"id": "C1", "name": "ao-active-book-club", "workspace": "f3pugetsound"},
    ]))

    files_out_path = tmp_path / "files-out.json"
    export_logic.write_monthly_digests(
        channels_file, archive_root, "f3*", None, "2026-06-23", _canvas_update_convert_fn,
        str(tmp_path / "streamed-{month}.json"), catalog_cache_dir=tmp_path / "empty-cache",
        files_out_path=files_out_path,
    )

    doc = json.loads(files_out_path.read_text())
    assert doc["schema_version"] == "slack-llm-files-v2"
    entry = next(f for f in doc["files"] if f["id"] == CANVAS_FILE["id"])
    assert entry["modification_history_completeness"] == "partial"
    assert entry["modification_history"][0]["editor_name"] == "Daniel Hüsch"


def test_gather_and_shard_resume_skips_done_channel_and_recovers_its_months(tmp_path):
    channels_file, archive_root = _multi_channel_digest_setup(tmp_path, workspaces=("f3aaa", "f3bbb"))
    spill_dir = tmp_path / "spill"

    convert_calls: list[Path] = []

    def counting_convert(channel_dir: Path, out_dir: Path) -> None:
        convert_calls.append(channel_dir)
        _fake_convert(channel_dir, out_dir)

    export_logic.gather_and_shard_digest_data(
        channels_file, archive_root, "f3*", None, "2026-06-23", counting_convert,
        tmp_path / "empty-cache", None, _STUB_PROFILES_DOC, spill_dir,
    )
    assert len(convert_calls) == 2

    # Simulate the first run having been interrupted right after f3aaa
    # finished: drop f3bbb's done marker (and its shards, as a real crash
    # mid-write would leave them incomplete/absent) so only f3aaa looks done.
    (spill_dir / "done" / "f3bbb__C-f3bbb").unlink()
    for shard in spill_dir.glob("months/*/f3bbb__C-f3bbb.ndjson"):
        shard.unlink()

    convert_calls.clear()
    channels_meta, months_seen, _, _, _ = export_logic.gather_and_shard_digest_data(
        channels_file, archive_root, "f3*", None, "2026-06-23", counting_convert,
        tmp_path / "empty-cache", None, _STUB_PROFILES_DOC, spill_dir, resume=True,
    )

    assert [c.parent.name for c in convert_calls] == ["f3bbb"]
    assert months_seen == {"2026-04", "2026-05", "2026-06"}
    assert len(channels_meta) == 2


# ---- sat-3to: whole-month window, placeholder validation, atomic/.prev writes ----

def _job(tmp_path, **extra):
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps({
        "type": "digest", "archive_root": "/archive", "workspaces": ["f3x"],
        "out": "x-digest-{month}.{as_of}.json", "split_by_month": True, **extra,
    }))
    return job_file


def test_months_window_days_starts_on_the_first_of_the_oldest_month():
    # months=4 at 2026-12-05: Sep 1 .. Dec 5 = 30 + 31 + 30 + 5
    assert export_logic.months_window_days(4, "2026-12-05") == 96
    assert export_logic.trailing_days_range(96, "2026-12-05")[0] == "2026-09-01"


def test_months_window_days_one_is_current_month_and_crosses_year():
    assert export_logic.months_window_days(1, "2026-12-05") == 5
    days = export_logic.months_window_days(3, "2026-01-15")
    assert export_logic.trailing_days_range(days, "2026-01-15")[0] == "2025-11-01"


def test_resolve_window_days_precedence():
    assert export_logic.resolve_window_days("2026-12-05", 30, 4, all_months=True) is None
    assert export_logic.resolve_window_days("2026-12-05", None, 4) == 96
    assert export_logic.resolve_window_days("2026-12-05", 30) == 30
    assert export_logic.resolve_window_days("2026-12-05", None) is None


def test_load_job_months_and_days_are_mutually_exclusive(tmp_path):
    with pytest.raises(ValueError, match="mutually exclusive"):
        export_logic.load_job(_job(tmp_path, months=4, days=30))
    assert export_logic.load_job(_job(tmp_path, months=4, days=None))["months"] == 4


@pytest.mark.parametrize("bad", [0, -1, "4", 2.5, True])
def test_load_job_rejects_bad_months(tmp_path, bad):
    with pytest.raises(ValueError, match="months"):
        export_logic.load_job(_job(tmp_path, months=bad))


@pytest.mark.parametrize("key", ["users_out", "files_out"])
def test_load_job_rejects_month_or_unknown_placeholder_in_users_files_out(tmp_path, key):
    with pytest.raises(ValueError, match="placeholder"):
        export_logic.load_job(_job(tmp_path, **{key: "~/e/f3-x-{month}.json"}))
    with pytest.raises(ValueError, match="placeholder"):
        export_logic.load_job(_job(tmp_path, **{key: "~/e/f3-x-{bogus}.json"}))
    assert export_logic.load_job(_job(tmp_path, **{key: "~/e/f3-x-{as_of}.json"}))
    assert export_logic.load_job(_job(tmp_path, **{key: "~/e/f3-x.json"}))


def test_load_job_rejects_unknown_placeholder_in_out(tmp_path):
    with pytest.raises(ValueError, match="placeholder"):
        export_logic.load_job(_job(tmp_path, out="x-{month}-{nope}.json"))


def _sc(n, tag=0):
    return {"files": [{"id": f"F{i}"} for i in range(n)], "tag": tag}


def test_write_files_sidecar_copies_readable_previous_to_prev(tmp_path):
    path = tmp_path / "f3-x-files.json"
    export_logic.write_files_sidecar(path, _sc(2, 1))
    assert not (tmp_path / "f3-x-files.prev.json").exists()
    prev = export_logic.write_files_sidecar(path, _sc(3, 2))
    assert prev == tmp_path / "f3-x-files.prev.json"
    assert json.loads(prev.read_text()) == _sc(2, 1)
    assert json.loads(path.read_text()) == _sc(3, 2)
    assert not list(tmp_path.glob(".*.tmp"))


def test_write_files_sidecar_does_not_clobber_good_prev_with_corrupt_current(tmp_path):
    path = tmp_path / "f3-x-files.json"
    export_logic.write_files_sidecar(path, _sc(2, 1))
    export_logic.write_files_sidecar(path, _sc(3, 2))
    path.write_text("{trunc")
    export_logic.write_files_sidecar(path, _sc(4, 3))
    assert json.loads((tmp_path / "f3-x-files.prev.json").read_text()) == _sc(2, 1)
    assert json.loads(path.read_text()) == _sc(4, 3)


def test_write_files_sidecar_shrunken_current_leaves_prev_alone_and_warns(tmp_path, capsys):
    path = tmp_path / "f3-x-files.json"
    prev_path = tmp_path / "f3-x-files.prev.json"
    export_logic.write_files_sidecar(path, _sc(5, 1))
    export_logic.write_files_sidecar(path, _sc(5, 2))        # prev now 5 files
    export_logic.write_files_sidecar(path, _sc(2, 3))        # current shrank to 2
    capsys.readouterr()
    assert export_logic.write_files_sidecar(path, _sc(2, 4)) is None   # current (2) < prev (5)
    err = capsys.readouterr().err
    assert "5 files" in err and "only 2" in err
    assert len(json.loads(prev_path.read_text())["files"]) == 5


def test_atomic_write_text_cleans_up_temp_on_failure(tmp_path, monkeypatch):
    target = tmp_path / "out.json"
    def boom(*a, **k):
        raise OSError("replace failed")
    monkeypatch.setattr(export_logic.os, "replace", boom)
    with pytest.raises(OSError):
        export_logic.atomic_write_text(target, "x")
    assert list(tmp_path.iterdir()) == []


def test_load_job_placeholder_error_names_the_fix(tmp_path):
    with pytest.raises(ValueError, match="fixed name such as"):
        export_logic.load_job(_job(tmp_path, users_out="~/e/f3-x-users-{month}.json"))
