"""`swarmbus observe` and `swarmbus record show`, plus the docs that describe them.

Every name from `swarmbus.observe` is imported inside the test that uses it, so
this file collects, and fails at its assertions, on a tree without the feature.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from click.testing import CliRunner

from swarmbus.cli import main
from swarmbus.message import (
    UNTRUSTED_BODY_END,
    UNTRUSTED_BODY_LABEL,
    AgentMessage,
    frame_body,
)
from swarmbus.topics import DEFAULT_TOPICS, TopicMap

ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)

LONG_BODY = ("line one\n" + "x" * 400 + "\n\x1b[31mred\n# not a heading")


def _make_record_dir(tmp_path: Path) -> tuple[Path, str, str]:
    """A dir with one message in a rotated file and one in the active file."""
    from swarmbus.observe import RecordLog, message_record

    record_dir = tmp_path / "rec"
    log = RecordLog(record_dir)
    old = AgentMessage.create(
        from_="planner", to="coder", subject="old subject", body=LONG_BODY
    )
    new = AgentMessage.create(
        from_="coder", to="planner", subject="new", body="short body"
    )
    log.append(message_record(old, "agents/coder/inbox", T0))
    log.append(message_record(new, "agents/planner/inbox", T1))  # rotates by month
    return record_dir, old.id, new.id


def _run(*args: str):
    return CliRunner().invoke(main, list(args), catch_exceptions=False)


def test_record_show_frames_the_full_body_from_a_rotated_file(tmp_path):
    record_dir, old_id, _ = _make_record_dir(tmp_path)
    assert (record_dir / "record-2026-11.jsonl").exists()

    result = _run("record", "show", "--record-dir", str(record_dir), old_id)

    assert result.exit_code == 0, result.output
    assert UNTRUSTED_BODY_LABEL in result.output
    assert UNTRUSTED_BODY_END in result.output
    assert frame_body(LONG_BODY) in result.output
    assert "x" * 400 in result.output  # not cut at the excerpt length
    assert "\x1b" not in result.output
    assert f"id: {old_id}" in result.output
    assert "to: coder" in result.output
    assert "subject: old subject" in result.output
    assert "topic: agents/coder/inbox" in result.output
    assert "recorded_at: 2026-11-30T12:00:00+00:00" in result.output


def test_record_show_exits_1_for_an_unknown_id(tmp_path):
    record_dir, _, _ = _make_record_dir(tmp_path)

    result = CliRunner().invoke(
        main, ["record", "show", "--record-dir", str(record_dir), "nope\x1b[2J"]
    )

    assert result.exit_code == 1
    assert "no recorded message with id" in result.output
    assert "\x1b" not in result.output


def test_record_show_exits_2_for_a_too_loose_record_dir(tmp_path):
    record_dir, old_id, _ = _make_record_dir(tmp_path)
    record_dir.chmod(0o755)

    result = CliRunner().invoke(
        main, ["record", "show", "--record-dir", str(record_dir), old_id]
    )

    assert result.exit_code == 2
    assert "chmod 700" in result.output
    assert UNTRUSTED_BODY_LABEL not in result.output


def test_record_show_exits_2_for_a_missing_record_dir(tmp_path):
    result = CliRunner().invoke(
        main, ["record", "show", "--record-dir", str(tmp_path / "absent"), "x"]
    )

    assert result.exit_code == 2
    assert "[swarmbus]" in result.output


def test_observe_builds_the_observer_from_its_flags_and_topic_root(tmp_path):
    with patch("swarmbus.cli.Observer") as observer:
        observer.return_value.run = AsyncMock(return_value=None)
        result = CliRunner().invoke(
            main,
            [
                "observe", "--agent-id", "recorder",
                "--record-dir", str(tmp_path / "d"),
                "--topic-root", "fleet",
                "--broker", "broker.example", "--port", "8883",
                "--username", "recorder",
            ],
        )

    assert result.exit_code == 0, result.output
    args, kwargs = observer.call_args
    assert args[0] == "recorder"
    assert str(args[1]) == str(tmp_path / "d")
    assert kwargs["topics"] == TopicMap(root="fleet")
    assert kwargs["broker"] == "broker.example"
    assert kwargs["port"] == 8883
    assert kwargs["username"] == "recorder"
    observer.return_value.run.assert_awaited_once()
    assert "recorder" in result.output and "fleet" in result.output


def test_observe_reads_the_password_from_a_password_file(tmp_path):
    secret = tmp_path / "pw"
    secret.write_text("hunter2\n")
    secret.chmod(0o600)
    with patch("swarmbus.cli.Observer") as observer:
        observer.return_value.run = AsyncMock(return_value=None)
        result = CliRunner().invoke(
            main,
            [
                "observe", "--agent-id", "recorder",
                "--record-dir", str(tmp_path / "d"),
                "--password-file", str(secret),
            ],
        )

    assert result.exit_code == 0, result.output
    assert observer.call_args.kwargs["password"] == "hunter2"
    assert "hunter2" not in result.output


def test_observe_agent_id_is_not_taken_from_the_config_file(tmp_path):
    config = tmp_path / "config.ini"
    config.write_text("[agent]\nid = planner\n")
    with patch("swarmbus.cli.Observer") as observer:
        result = CliRunner().invoke(
            main,
            [
                "--config", str(config),
                "observe", "--record-dir", str(tmp_path / "d"),
            ],
        )

    assert result.exit_code == 2
    assert "--agent-id" in result.output
    observer.assert_not_called()


def test_observe_refuses_a_reserved_agent_id_with_exit_2(tmp_path):
    result = CliRunner().invoke(
        main,
        ["observe", "--agent-id", "BAD ID", "--record-dir", str(tmp_path / "d")],
    )

    assert result.exit_code == 2
    assert "[swarmbus]" in result.output


def test_observe_reports_a_loose_record_dir_with_exit_2(tmp_path):
    from swarmbus.observe import RecordPermissionError

    with patch("swarmbus.cli.Observer") as observer:
        observer.return_value.run = AsyncMock(
            side_effect=RecordPermissionError("record dir is mode 0o755; chmod 700")
        )
        result = CliRunner().invoke(
            main,
            ["observe", "--agent-id", "recorder", "--record-dir", str(tmp_path)],
        )

    assert result.exit_code == 2
    assert "chmod 700" in result.output


def test_security_doc_names_the_broker_queue_settings_for_the_observer():
    text = (ROOT / "docs" / "security.md").read_text()
    section = text.split("### An observer login")[1].split("### Broker config")[0]
    for name in (
        "persistence true",
        "max_queued_messages",
        "max_queued_bytes",
        "queue_qos0_messages",
    ):
        assert name in section


def test_readme_says_what_a_down_observer_can_lose():
    text = (ROOT / "README.md").read_text()
    section = text.split("## Recording the bus")[1].split("## Troubleshooting")[0]
    assert "QoS 0" in section
    assert "max_queued_messages" in section


def test_observe_reports_missing_manual_ack_with_exit_2(tmp_path):
    from swarmbus.runtime import _ManualAckUnavailable

    with patch("swarmbus.cli.Observer") as observer:
        observer.return_value.run = AsyncMock(
            side_effect=_ManualAckUnavailable(
                "installed Paho client does not support manual ACK"
            )
        )
        result = CliRunner().invoke(
            main,
            ["observe", "--agent-id", "recorder", "--record-dir", str(tmp_path)],
        )

    assert result.exit_code == 2
    assert "manual ACK" in result.output
    assert isinstance(result.exception, SystemExit)


def test_observe_help_names_its_exit_on_persistent_write_errors():
    result = _run("observe", "--help")

    assert result.exit_code == 0
    assert "consecutive" in result.output


def test_record_show_prints_reply_to_and_content_type(tmp_path):
    from swarmbus.observe import RecordLog, message_record

    record_dir = tmp_path / "rec"
    log = RecordLog(record_dir)
    rich = AgentMessage.create(
        from_="planner",
        to="coder",
        subject="s",
        body="b",
        content_type="text/markdown",
        reply_to="planner-desk",
    )
    plain = AgentMessage.create(from_="planner", to="coder", subject="s", body="b")
    log.append(message_record(rich, "agents/coder/inbox", T0))
    log.append(message_record(plain, "agents/coder/inbox", T0))

    first = _run("record", "show", "--record-dir", str(record_dir), rich.id)
    second = _run("record", "show", "--record-dir", str(record_dir), plain.id)

    assert first.exit_code == 0, first.output
    assert "reply_to: planner-desk" in first.output
    assert "content-type: text/markdown" in first.output
    assert second.exit_code == 0, second.output
    assert "content-type: text/plain" in second.output
    assert "reply_to:" not in second.output


def test_readme_says_a_reused_id_on_one_topic_is_dropped():
    text = (ROOT / "README.md").read_text()
    section = text.split("## Recording the bus")[1].split("## Troubleshooting")[0]
    assert "dropped as a duplicate" in section
    assert "no capabilities field" in section


def test_observe_help_names_its_options_and_the_recorder_capability():
    result = _run("observe", "--help")

    assert result.exit_code == 0
    for text in ("--record-dir", "--password-file", "recorder", "--agent-id"):
        assert text in result.output


def test_record_show_help_names_its_argument_and_option():
    result = _run("record", "show", "--help")

    assert result.exit_code == 0
    assert "MESSAGE_ID" in result.output
    assert "--record-dir" in result.output


def test_readme_documents_both_commands():
    readme = (ROOT / "README.md").read_text()

    assert "swarmbus observe" in readme
    assert "swarmbus record show" in readme
    assert readme.index("## Recording the bus") < readme.index("## Troubleshooting")
    assert "docs/security.md" in readme[readme.index("## Recording the bus"):]


def test_security_doc_carries_the_observer_acl_lines():
    text = (ROOT / "docs" / "security.md").read_text()
    topics = DEFAULT_TOPICS

    wanted = [
        f"{topics.agents_prefix}/+/inbox",
        f"{topics.agents_prefix}/+/+/inbox",
        *topics.presence_filters(),
        *topics.registry_filters(),
        topics.broadcast,
    ]
    assert "### An observer login" in text
    section = text[text.index("### An observer login"):]
    for topic in wanted:
        assert f"topic read {topic}\n" in section, topic
    assert "swarmbus observe" in text[text.index("### Giving each swarmbus surface"):]


def test_changelog_observe_entry_has_one_home_with_one_wire_compat_section():
    changelog = (ROOT / "CHANGELOG.md").read_text()
    assert "## [Unreleased]" not in changelog

    candidates = [
        p.read_text()
        for p in sorted((ROOT / "changelog.d").glob("*.md"))
        if p.name != "README.md"
    ]
    candidates += changelog.split("\n## [")
    hits = [c for c in candidates if "swarmbus observe" in c]

    assert len(hits) == 1
    assert "swarmbus record show" in hits[0]
    assert len(re.findall(r"^### Wire-compat$", hits[0], re.M)) == 1
