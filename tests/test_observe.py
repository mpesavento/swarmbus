"""Storage and rendering for `swarmbus observe` (JSONL log + markdown).

Every name from `swarmbus.observe` is imported inside the test that uses it, so
this file collects, and fails at its assertions, on a tree without the module.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
from datetime import datetime, timezone

import pytest

from swarmbus.message import AgentMessage

UTC = timezone.utc
T0 = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)
HOSTILE = "# Head\n[x](http://e)\n![i](http://e/p.png)\n<script>\n```\n\x1b[31m\u202e\r"


def _msg(from_, to, subject="subj", body="hello", *, ts=None, **kw) -> AgentMessage:
    msg = AgentMessage.create(from_, to, subject, body, **kw)
    return msg.model_copy(update={"ts": ts or T0})


def _conv_name(origin: str, root_id: str) -> str:
    digest = hashlib.sha256(f"{origin}\n{root_id}".encode()).hexdigest()
    return f"conversation-{digest[:16]}.md"


def _record_dir(tmp_path):
    path = tmp_path / "rec"
    return path


def _presence(agent, state="online", at=T0, address=None):
    from swarmbus.observe import presence_record

    return presence_record(
        agent, address, state, None, f"agents/{agent}/presence", at
    )


def _md_files(record_dir):
    return {p.name: p.read_bytes() for p in sorted(record_dir.glob("*.md"))}


# --- grouping ---------------------------------------------------------------


def test_reply_chain_shares_one_conversation_file():
    from swarmbus.observe import RecordView, message_record

    root = _msg("alice", "bob", "plan", "hi")
    r1 = _msg("bob", "alice", in_reply_to=root.id, hops=1, origin="alice")
    r2 = _msg("alice", "bob", in_reply_to=r1.id, hops=2, origin="alice")
    view = RecordView()
    outputs = [
        view.apply(message_record(m, "agents/bob/inbox", T0)) for m in (root, r1, r2)
    ]
    names = {name for out in outputs for name, _ in out}
    assert names == {_conv_name("alice", root.id)}
    text = "".join(t for out in outputs for _, t in out)
    assert text.count("# Conversation") == 1
    assert text.count("\n### ") + text.startswith("### ") == 3
    assert "in reply to" not in text


def test_root_conversation_text_is_exact():
    from swarmbus.observe import RecordView, message_record

    root = _msg("alice", "bob", "hello", "hi there", ts=datetime(2026, 12, 28, 9, 15, 30, tzinfo=UTC))
    ((name, text),) = RecordView().apply(message_record(root, "agents/bob/inbox", T0))
    assert name == _conv_name("alice", root.id)
    assert text == (
        f"# Conversation `{root.id}`\n"
        "\n"
        "- origin: `alice`\n"
        "\n"
        "### 2026-12-28 09:15:30 UTC · `alice` → `bob`\n"
        "- subject: `hello`\n"
        "- hops: 0\n"
        f"- id: `{root.id}`\n"
        "- excerpt: `hi there`\n"
        "\n"
    )


def test_broadcast_target_is_plain_text_and_naive_ts_reads_as_utc():
    from swarmbus.observe import RecordView, message_record

    msg = _msg("alice", "broadcast", ts=datetime(2026, 12, 28, 9, 15, 30))
    ((_, text),) = RecordView().apply(message_record(msg, "agents/broadcast", T0))
    assert "### 2026-12-28 09:15:30 UTC · `alice` → broadcast\n" in text


def test_reply_with_unseen_parent_gets_its_own_file_naming_in_reply_to():
    from swarmbus.observe import RecordView, message_record

    root = _msg("alice", "bob")
    orphan = _msg("bob", "alice", in_reply_to="gone-id", hops=1, origin="alice")
    view = RecordView()
    (root_out,) = view.apply(message_record(root, "agents/bob/inbox", T0))
    ((name, text),) = view.apply(message_record(orphan, "agents/alice/inbox", T0))
    assert name == _conv_name("alice", orphan.id)
    assert name != root_out[0]
    assert "- in reply to: `gone-id` (not in this record)\n" in text
    assert f"# Conversation `{orphan.id}`" in text


def test_pre_0_2_1_envelope_gets_its_own_file():
    from swarmbus.observe import RecordView, message_record

    data = json.loads(AgentMessage.create("old", "bob", "s", "b").to_json())
    for key in ("envelope_version", "origin", "in_reply_to", "hops"):
        data.pop(key)
    legacy = AgentMessage.model_validate(data)
    other = _msg("alice", "bob")
    view = RecordView()
    view.apply(message_record(other, "agents/bob/inbox", T0))
    ((name, text),) = view.apply(message_record(legacy, "agents/bob/inbox", T0))
    assert name == _conv_name("old", legacy.id)
    assert "- origin: `old`\n" in text
    assert "in reply to" not in text


def test_seen_messages_tracks_topic_and_id():
    from swarmbus.observe import RecordView, message_record

    msg = _msg("alice", "bob")
    view = RecordView()
    view.apply(message_record(msg, "agents/bob/inbox", T0))
    assert view.seen_messages == {("agents/bob/inbox", msg.id)}
    assert view.conversation_of[msg.id] == ("alice", msg.id)


# --- excerpt and markdown safety --------------------------------------------


def test_short_body_in_full_long_body_cut_with_ellipsis_outside_span():
    from swarmbus.observe import EXCERPT_CHARS, excerpt

    assert EXCERPT_CHARS == 280
    assert excerpt("0123456789") == "`0123456789`"
    body = "abcdefghij" * 50
    assert excerpt(body) == "`" + body[:280] + "`…"
    assert excerpt("x" * 280) == "`" + "x" * 280 + "`"


def test_hostile_body_renders_inert_on_one_line():
    from swarmbus.observe import RecordView, message_record

    msg = _msg("alice", "bob", "weird", HOSTILE)
    ((_, text),) = RecordView().apply(message_record(msg, "agents/bob/inbox", T0))
    for bad in ("\x1b", "\u202e", "\r"):
        assert bad not in text
    for line in text.splitlines():
        if line.startswith("#"):
            assert line.startswith("# Conversation ") or line.startswith("### ")
    (line,) = [ln for ln in text.split("\n") if ln.startswith("- excerpt: ")]
    for escape in (r"\x0a", r"\x1b", r"\u202e", r"\x0d"):
        assert escape in line
    match = re.fullmatch(r"- excerpt: (`+) ?(.*?) ?(`+)", line)
    assert match
    fence, inner = match.group(1), match.group(2)
    assert match.group(3) == fence
    longest = max(len(run) for run in re.findall("`+", inner))
    assert len(fence) > longest


def test_wire_values_render_in_code_spans():
    from swarmbus.observe import _code_span

    assert _code_span("a__b") == "`a__b`"
    assert _code_span("") == "(none)"
    assert _code_span("a`b") == "``a`b``"
    assert _code_span("`a") == "`` `a ``"
    assert _code_span(" a") == "`  a `"


def test_wire_fields_are_sanitized_and_spanned():
    from swarmbus.observe import RecordView, message_record

    msg = _msg("a__b", "bob", "sub\nject `x`", "b")
    ((_, text),) = RecordView().apply(message_record(msg, "agents/bob/inbox", T0))
    assert "`a__b` → `bob`" in text
    assert "- subject: `` sub ject `x` ``\n" in text


# --- presence / directory -----------------------------------------------------


def test_presence_and_directory_render_into_a_day_file():
    from swarmbus.observe import RecordView, directory_record, presence_record

    topic = "agents/flock/wren/presence"
    records = [
        presence_record("flock__wren", "flock/wren", "online", None, topic, T0),
        presence_record(
            "coder", None, "offline", "connection-lost", "agents/coder/presence",
            datetime(2026, 12, 28, 10, 5, 7, tzinfo=UTC),
        ),
        directory_record(
            "coder", None, "join", ["review", "a`b"], "swarmbus/registry/coder",
            datetime(2026, 12, 28, 10, 6, 0, tzinfo=UTC),
        ),
        directory_record(
            "coder", None, "leave", [], "swarmbus/registry/coder",
            datetime(2026, 12, 28, 11, 0, 0, tzinfo=UTC),
        ),
    ]
    view = RecordView()
    outs = [out for rec in records for out in view.apply(rec)]
    assert {name for name, _ in outs} == {"presence-2026-12-28.md"}
    assert "".join(t for _, t in outs) == (
        "# Presence 2026-12-28 (UTC)\n"
        "\n"
        "- 10:00:00 UTC · `flock__wren` at `flock/wren` online\n"
        "- 10:05:07 UTC · `coder` offline (`connection-lost`)\n"
        "- 10:06:00 UTC · `coder` joined the directory (capabilities: `review`, ``a`b``)\n"
        "- 11:00:00 UTC · `coder` left the directory\n"
    )
    assert view.presence_state == {"flock/wren": "online", "coder": "offline"}
    assert view.directory == set()


def test_presence_event_on_a_new_day_starts_a_new_file():
    from swarmbus.observe import RecordView, directory_record, presence_record

    view = RecordView()
    view.apply(presence_record("a", None, "online", None, "agents/a/presence", T0))
    next_day = datetime(2026, 12, 29, 0, 0, 1, tzinfo=UTC)
    ((name, text),) = view.apply(
        presence_record("a", None, "offline", None, "agents/a/presence", next_day)
    )
    assert name == "presence-2026-12-29.md"
    assert text == "# Presence 2026-12-29 (UTC)\n\n- 00:00:01 UTC · `a` offline\n"
    view.apply(directory_record("a", None, "join", [], "swarmbus/registry/a", next_day))
    assert view.directory == {"a"}


def test_join_without_capabilities_has_no_parenthesis():
    from swarmbus.observe import RecordView, directory_record

    ((_, text),) = RecordView().apply(
        directory_record("a", None, "join", [], "swarmbus/registry/a", T0)
    )
    assert text.endswith("- 10:00:00 UTC · `a` joined the directory\n")


# --- log: rotation, reading, torn writes ------------------------------------


def test_rotates_by_size_without_losing_records(tmp_path):
    from swarmbus.observe import RecordLog, find_messages, iter_records, message_record

    d = _record_dir(tmp_path)
    log = RecordLog(d, max_bytes=1)
    msgs = [_msg("alice", "bob", body=f"b{i}") for i in range(3)]
    records = [message_record(m, "agents/bob/inbox", T0) for m in msgs]
    for rec in records:
        log.append(rec)
    assert sorted(p.name for p in d.iterdir()) == [
        "record-2026-12-2.jsonl",
        "record-2026-12.jsonl",
        "record.jsonl",
    ]
    assert list(iter_records(d)) == records
    (found,) = find_messages(d, msgs[0].id)
    assert found == records[0]
    assert find_messages(d, msgs[0].id[:8]) == []
    assert find_messages(d, "nope") == []


def test_rotates_by_calendar_month(tmp_path):
    from swarmbus.observe import RecordLog, directory_record, iter_records

    d = _record_dir(tmp_path)
    log = RecordLog(d)
    nov = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
    dec = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    r1 = directory_record("a", None, "join", [], "swarmbus/registry/a", nov)
    r2 = directory_record("b", None, "join", [], "swarmbus/registry/b", dec)
    log.append(r1)
    log.append(r2)
    assert sorted(p.name for p in d.iterdir()) == ["record-2026-11.jsonl", "record.jsonl"]
    assert json.loads((d / "record-2026-11.jsonl").read_bytes()) == r1
    assert list(iter_records(d)) == [r1, r2]
    # A new writer learns the active month from the file's first line.
    r3 = directory_record("c", None, "join", [], "swarmbus/registry/c", datetime(2027, 1, 2, tzinfo=UTC))
    RecordLog(d).append(r3)
    assert (d / "record-2026-12.jsonl").exists()
    assert list(iter_records(d)) == [r1, r2, r3]


def test_iter_records_orders_rotated_files_numerically(tmp_path):
    from swarmbus.observe import iter_records, record_files

    d = _record_dir(tmp_path)
    d.mkdir(mode=0o700)
    for name, tag in [
        ("record-2026-12-10.jsonl", 4),
        ("record-2026-12-2.jsonl", 2),
        ("record-2026-12.jsonl", 1),
        ("record-2027-01.jsonl", 5),
        ("record.jsonl", 6),
        ("record-2026-12-3.jsonl", 3),
    ]:
        path = d / name
        path.write_text(json.dumps({"tag": tag}) + "\n")
        path.chmod(0o600)
    assert [r["tag"] for r in iter_records(d)] == [1, 2, 3, 4, 5, 6]
    assert record_files(d)[-1].name == "record.jsonl"


def test_open_repairs_a_torn_tail_and_reader_skips_it(tmp_path, caplog):
    from swarmbus.observe import RecordLog, iter_records

    d = _record_dir(tmp_path)
    d.mkdir(mode=0o700)
    active = d / "record.jsonl"
    active.write_bytes(b'{"schema":1,"kind":"presence","recorded_at":"2026-12-28T10:00:00+00:00"}\n{"schema":1,"ki')
    active.chmod(0o600)
    log = RecordLog(d)
    assert active.read_bytes().endswith(b"\n")
    rec = _presence("a")
    log.append(rec)
    with caplog.at_level("WARNING"):
        records = list(iter_records(d))
    assert len(records) == 2 and records[-1] == rec
    assert any("record" in r.message for r in caplog.records)


def test_reader_splits_on_newline_only(tmp_path):
    from swarmbus.observe import RecordLog, iter_records, message_record

    d = _record_dir(tmp_path)
    log = RecordLog(d)
    msg = _msg("alice", "bob", body="line1\u2028line2\x0bx\x85y\x1c")
    rec = message_record(msg, "agents/bob/inbox", T0)
    log.append(rec)
    assert list(iter_records(d)) == [rec]
    assert (d / "record.jsonl").read_bytes().count(b"\n") == 1


def test_failed_append_is_rolled_back_and_retry_is_whole(tmp_path, monkeypatch):
    from swarmbus.observe import RecordLog, iter_records

    d = _record_dir(tmp_path)
    log = RecordLog(d)
    r1, r2 = _presence("a"), _presence("b")
    log.append(r1)
    before = (d / "record.jsonl").read_bytes()

    real_write = os.write

    def torn_write(fd, data):
        real_write(fd, data[: len(data) // 2])
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as m:
        m.setattr(os, "write", torn_write)
        with pytest.raises(OSError):
            log.append(r2)
    assert (d / "record.jsonl").read_bytes() == before
    log.append(r2)
    assert list(iter_records(d)) == [r1, r2]
    assert (d / "record.jsonl").read_bytes().count(b"\n") == 2


def test_failed_append_with_failed_truncate_is_repaired_by_next_append(tmp_path, monkeypatch):
    from swarmbus.observe import RecordLog, iter_records

    d = _record_dir(tmp_path)
    log = RecordLog(d)
    r1, r2 = _presence("a"), _presence("b")
    log.append(r1)

    real_write = os.write

    def torn_write(fd, data):
        real_write(fd, data[: len(data) // 2])
        raise OSError(errno.EIO, "io error")

    def broken_truncate(fd, size):
        raise OSError(errno.EIO, "truncate failed")

    with monkeypatch.context() as m:
        m.setattr(os, "write", torn_write)
        m.setattr(os, "ftruncate", broken_truncate)
        with pytest.raises(OSError):
            log.append(r2)
    assert not (d / "record.jsonl").read_bytes().endswith(b"\n")
    log.append(r2)
    raw = (d / "record.jsonl").read_bytes()
    assert raw.endswith(b"\n")
    assert list(iter_records(d)) == [r1, r2]
    # The torn prefix sits alone on its own line.
    assert raw.count(b"\n") == 3


# --- permissions --------------------------------------------------------------


def test_fresh_dir_and_files_are_private(tmp_path):
    from swarmbus.observe import RecordLog, RecordView, append_markdown, render_record

    d = tmp_path / "a" / "rec"
    old = os.umask(0)
    try:
        log = RecordLog(d)
        view = RecordView()
        rec = _presence("a")
        log.append(rec)
        for name, text in view.apply(rec):
            append_markdown(d, name, text)
        render_record(d)
    finally:
        os.umask(old)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    names = sorted(p.name for p in d.iterdir())
    assert names == ["presence-2026-12-28.md", "record.jsonl"]
    for p in d.iterdir():
        assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_loose_dir_is_refused(tmp_path):
    from swarmbus.observe import RecordLog, RecordPermissionError, check_record_dir

    d = _record_dir(tmp_path)
    d.mkdir()
    d.chmod(0o755)
    with pytest.raises(RecordPermissionError, match="chmod 700"):
        RecordLog(d)
    with pytest.raises(RecordPermissionError, match="0o755"):
        check_record_dir(d)
    assert issubclass(RecordPermissionError, PermissionError)


def test_missing_dir_and_symlinked_dir_are_refused(tmp_path):
    from swarmbus.observe import RecordPermissionError, check_record_dir

    with pytest.raises(RecordPermissionError):
        check_record_dir(tmp_path / "missing")
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(RecordPermissionError):
        check_record_dir(link)


def test_loose_active_log_is_refused(tmp_path):
    from swarmbus.observe import RecordLog, RecordPermissionError, iter_records

    d = _record_dir(tmp_path)
    RecordLog(d).append(_presence("a"))
    (d / "record.jsonl").chmod(0o644)
    with pytest.raises(RecordPermissionError, match="chmod 600"):
        RecordLog(d)
    with pytest.raises(RecordPermissionError):
        list(iter_records(d))


def test_symlinked_log_is_refused(tmp_path):
    from swarmbus.observe import RecordLog, RecordPermissionError

    d = _record_dir(tmp_path)
    d.mkdir(mode=0o700)
    target = tmp_path / "elsewhere.jsonl"
    target.write_text("")
    target.chmod(0o600)
    (d / "record.jsonl").symlink_to(target)
    with pytest.raises(RecordPermissionError):
        RecordLog(d)


def test_render_refuses_loose_markdown_and_leaves_it_alone(tmp_path):
    from swarmbus.observe import (
        RecordLog,
        RecordPermissionError,
        RecordView,
        message_record,
        render_record,
    )

    d = _record_dir(tmp_path)
    log = RecordLog(d)
    msg = _msg("alice", "bob")
    rec = message_record(msg, "agents/bob/inbox", T0)
    log.append(rec)
    ((name, _),) = RecordView().apply(rec)
    other = _presence("a")
    log.append(other)
    existing = d / name
    existing.write_text("operator notes\n")
    existing.chmod(0o644)
    with pytest.raises(RecordPermissionError, match="chmod 600"):
        render_record(d)
    assert existing.read_text() == "operator notes\n"
    assert stat.S_IMODE(existing.stat().st_mode) == 0o644
    assert not list(d.glob(".*.tmp"))
    assert not (d / "presence-2026-12-28.md").exists()


def test_render_refuses_symlinked_markdown(tmp_path):
    from swarmbus.observe import RecordLog, RecordPermissionError, render_record

    d = _record_dir(tmp_path)
    RecordLog(d).append(_presence("a"))
    target = tmp_path / "victim.md"
    target.write_text("keep")
    (d / "presence-2026-12-28.md").symlink_to(target)
    with pytest.raises(RecordPermissionError):
        render_record(d)
    assert target.read_text() == "keep"
    assert not list(d.glob(".*.tmp"))


def test_render_refuses_loose_stale_temp_file_and_leaves_it_alone(tmp_path):
    from swarmbus.observe import RecordLog, RecordPermissionError, render_record

    d = _record_dir(tmp_path)
    RecordLog(d).append(_presence("a"))
    stale = d / ".presence-2026-12-28.md.tmp"
    stale.write_text("operator notes\n")
    stale.chmod(0o644)
    with pytest.raises(RecordPermissionError, match="chmod 600"):
        render_record(d)
    assert stale.read_text() == "operator notes\n"
    assert not (d / "presence-2026-12-28.md").exists()


def test_render_refuses_symlinked_stale_temp_file(tmp_path):
    from swarmbus.observe import RecordLog, RecordPermissionError, render_record

    d = _record_dir(tmp_path)
    RecordLog(d).append(_presence("a"))
    target = tmp_path / "victim.md"
    target.write_text("keep")
    (d / ".presence-2026-12-28.md.tmp").symlink_to(target)
    with pytest.raises(RecordPermissionError):
        render_record(d)
    assert target.read_text() == "keep"
    assert (d / ".presence-2026-12-28.md.tmp").is_symlink()
    assert not (d / "presence-2026-12-28.md").exists()


def test_render_replaces_private_stale_temp_file(tmp_path):
    from swarmbus.observe import RecordLog, render_record

    d = _record_dir(tmp_path)
    RecordLog(d).append(_presence("a"))
    stale = d / ".presence-2026-12-28.md.tmp"
    stale.write_text("junk")
    stale.chmod(0o600)
    render_record(d)
    assert (d / "presence-2026-12-28.md").read_text().startswith("# Presence")
    assert not stale.exists()


# --- full re-render -----------------------------------------------------------


def test_full_render_is_byte_identical_to_incremental(tmp_path):
    from swarmbus.observe import (
        RecordLog,
        RecordView,
        append_markdown,
        directory_record,
        message_record,
        render_record,
    )

    root = _msg("alice", "bob", "plan", HOSTILE)
    reply = _msg("bob", "alice", "re", "ok", in_reply_to=root.id, hops=1, origin="alice")
    orphan = _msg("carol", "alice", "x", "y", in_reply_to="gone", hops=1, origin="dave")
    bcast = _msg("alice", "broadcast", "all", "z" * 400)
    topic = "agents/alice/inbox"
    records = [
        message_record(root, "agents/bob/inbox", T0),
        _presence("bob"),
        message_record(reply, topic, T0),
        directory_record("bob", None, "join", ["x"], "swarmbus/registry/bob", T0),
        message_record(orphan, topic, T0),
        message_record(bcast, "agents/broadcast", T0),
        _presence("bob", "offline", datetime(2026, 12, 29, 1, 2, 3, tzinfo=UTC)),
        message_record(root, "agents/bob/inbox", T0),  # same id seen again
    ]
    d = _record_dir(tmp_path)
    log, view = RecordLog(d), RecordView()
    for rec in records:
        log.append(rec)
        for name, text in view.apply(rec):
            append_markdown(d, name, text)
    incremental = _md_files(d)
    # root chain, orphan, broadcast, and two presence days
    assert len(incremental) == 5
    render_record(d)
    assert _md_files(d) == incremental
    for p in d.glob("*.md"):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert not list(d.glob(".*.tmp"))


# --- the recipient comes from the topic ---------------------------------------


def test_a_spoofed_to_heading_names_the_topic_recipient_and_the_envelope_to():
    from swarmbus.observe import RecordView, message_record

    msg = _msg("alice", "carol")
    ((_, text),) = RecordView().apply(message_record(msg, "agents/bob/inbox", T0))
    assert (
        "### 2026-12-28 10:00:00 UTC · `alice` → `bob` ⚠ (envelope to: `carol`)\n"
        "- subject: `subj`\n"
        "- hops: 0\n"
        f"- id: `{msg.id}`\n"
        "- topic: `agents/bob/inbox`\n"
        "- excerpt: `hello`\n"
        "\n"
    ) in text


def test_recipient_from_the_topic_covers_broadcast_two_levels_and_a_root():
    from swarmbus.observe import RecordView, message_record
    from swarmbus.topics import TopicMap

    def render(to, topic, view=None):
        ((_, text),) = (view or RecordView()).apply(
            message_record(_msg("alice", to), topic, T0)
        )
        return text

    assert "→ `bob` ⚠ (envelope to: broadcast)" in render("broadcast", "agents/bob/inbox")
    assert "→ broadcast ⚠ (envelope to: `carol`)" in render("carol", "agents/broadcast")
    ok = render("flock__wren", "agents/flock/wren/inbox")
    assert "→ `flock__wren`\n" in ok and "⚠" not in ok
    assert "→ `flock__wren` ⚠ (envelope to: `carol`)" in render(
        "carol", "agents/flock/wren/inbox"
    )
    rooted = TopicMap(root="fleet")
    ok = render("bob", "fleet/agents/bob/inbox", RecordView(topics=rooted))
    assert "⚠" not in ok
    assert "→ `bob` ⚠ (envelope to: `carol`)" in render(
        "carol", "fleet/agents/bob/inbox", RecordView(topics=rooted)
    )


def test_a_duplicate_log_line_renders_once(tmp_path):
    from swarmbus.observe import RecordLog, RecordView, message_record, render_record

    msg = _msg("alice", "bob")
    rec = message_record(msg, "agents/bob/inbox", T0)
    view = RecordView()
    assert view.apply(rec)
    assert view.apply(rec) == []

    d = _record_dir(tmp_path)
    log = RecordLog(d)
    log.append(rec)
    log.append(rec)
    render_record(d)
    [path] = d.glob("conversation-*.md")
    lines = path.read_text().splitlines()
    assert sum(1 for line in lines if line.startswith("### ")) == 1
