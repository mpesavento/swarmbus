import asyncio
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite
import pytest

from swarmbus.archive import (
    MessageConflictError,
    SQLiteArchive,
    SQLiteMessageStore,
    read_only_inbox_gauge,
    state_db_path,
)
from swarmbus.message import AgentMessage
from swarmbus.topics import TopicMap


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "test.db")


@pytest.fixture
def msg():
    return AgentMessage.create(
        from_="wren", to="sparrow",
        subject="archive test", body="stored forever",
    )


@pytest.mark.asyncio
async def test_creates_table_and_stores_message(db_path, msg):
    archive = SQLiteArchive(db_path)
    await archive.handle(msg)

    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT * FROM messages WHERE id = ?", (msg.id,)) as cur:
            row = await cur.fetchone()
    assert row is not None
    assert row[1] == "wren"   # from_agent
    assert row[5] == "stored forever"  # body


@pytest.mark.asyncio
async def test_direction_defaults_to_received(db_path, msg):
    archive = SQLiteArchive(db_path)
    await archive.handle(msg)

    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT direction FROM messages WHERE id = ?", (msg.id,)) as cur:
            row = await cur.fetchone()
    assert row[0] == "received"


@pytest.mark.asyncio
async def test_stores_content_type(db_path):
    archive = SQLiteArchive(db_path)
    msg = AgentMessage.create(
        from_="wren", to="sparrow", subject="md", body="# Hello",
        content_type="text/markdown",
    )
    await archive.handle(msg)

    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT content_type FROM messages WHERE id = ?", (msg.id,)) as cur:
            row = await cur.fetchone()
    assert row[0] == "text/markdown"


@pytest.mark.asyncio
async def test_archive_replaces_duplicate_id(db_path, msg):
    archive = SQLiteArchive(db_path)
    replacement = msg.model_copy(update={"body": "replacement"})
    await archive.handle(msg)
    await archive.handle(replacement)

    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            "SELECT COUNT(*), body FROM messages WHERE id = ?",
            (msg.id,),
        ) as cur:
            row = await cur.fetchone()
    assert row == (1, "replacement")


@pytest.mark.asyncio
async def test_creates_parent_dirs(tmp_path, msg):
    db_path = str(tmp_path / "nested" / "dir" / "archive.db")
    archive = SQLiteArchive(db_path)
    await archive.handle(msg)
    assert Path(db_path).exists()


@pytest.mark.asyncio
async def test_message_store_reads_until_explicit_ack(db_path, msg):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        inserted = await store.store(msg, source_topic="agents/sparrow/inbox")
        assert inserted is True

        first = await store.read()
        assert [item["id"] for item in first] == [msg.id]
        assert await store.ack([msg.id]) == 1
        assert await store.read() == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_message_store_preserves_receiver_observed_sender_state(db_path, msg):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        provenance = {
            "lifecycle": "transient",
            "online": True,
            "observed_at": "2026-10-01T12:00:00+00:00",
            "started_at": "2026-10-01T11:00:00+00:00",
            "capabilities": ["messaging", "development.files.write"],
        }
        await store.store(
            msg,
            source_topic="agents/sparrow/inbox",
            sender_provenance=provenance,
        )

        stored = await store.read()

        assert stored[0]["sender_state_observed"] == provenance
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_unacknowledged_message_survives_reads_and_restart(db_path, msg):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        await store.store(msg, source_topic="agents/sparrow/inbox")

        first = await store.read()
        second = await store.read()

        assert [item["id"] for item in first] == [msg.id]
        assert [item["id"] for item in second] == [msg.id]
    finally:
        await store.close()

    restarted = SQLiteMessageStore(db_path)
    await restarted.open()
    try:
        assert [item["id"] for item in await restarted.read()] == [msg.id]
        assert await restarted.ack([msg.id]) == 1
        assert await restarted.ack([msg.id]) == 0
        assert await restarted.read() == []
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_duplicate_delivery_does_not_reset_consumed_state(db_path, msg):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        assert await store.store(msg, source_topic="agents/sparrow/inbox") is True
        assert len(await store.read()) == 1
        assert await store.ack([msg.id]) == 1

        assert await store.store(msg, source_topic="agents/sparrow/inbox") is False
        assert await store.read() == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_conflicting_duplicate_message_id_is_rejected(db_path, msg):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        await store.store(msg, source_topic="agents/sparrow/inbox")
        conflicting = msg.model_copy(update={"body": "different envelope"})

        with pytest.raises(MessageConflictError, match="different envelope"):
            await store.store(
                conflicting,
                source_topic="agents/sparrow/inbox",
            )

        stored = await store.read()
        assert [item["body"] for item in stored] == [msg.body]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_record_conflict_keeps_original_and_lists_rejected(db_path, msg):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        topic = "agents/sparrow/inbox"
        await store.store(msg, source_topic=topic)
        rejected = msg.model_copy(update={"subject": "reused id"})
        with pytest.raises(MessageConflictError):
            await store.store(rejected, source_topic=topic)

        await store.record_conflict(rejected, source_topic=topic)
        await store.record_conflict(rejected, source_topic=topic)

        conflicts = await store.list_conflicts()
        assert [
            (c["id"], c["from"], c["source_topic"], c["subject"])
            for c in conflicts
        ] == [(msg.id, "wren", topic, "reused id")]
        assert all(c["recorded_at"] for c in conflicts)
        assert await store.list_conflicts(limit=1) == conflicts[:1]

        # The first envelope is untouched: still readable and acknowledgeable.
        assert [item["subject"] for item in await store.read()] == [msg.subject]
        assert await store.ack([msg.id]) == 1
        async with aiosqlite.connect(db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM inbox_message_quarantine"
            ) as cursor:
                assert (await cursor.fetchone())[0] == 0
            async with db.execute(
                "SELECT version FROM swarmbus_schema WHERE component = 'inbox'"
            ) as cursor:
                assert (await cursor.fetchone())[0] == 3
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_pending_metadata_is_non_consuming_and_omits_content(db_path, msg):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        await store.store(msg, source_topic="agents/sparrow/inbox")

        state = await store.pending_metadata()

        assert state["pending_count"] == 1
        assert state["truncated"] is False
        assert state["pending_messages"] == [
            {
                "id": msg.id,
                "from": msg.from_agent,
                "received_at": state["pending_messages"][0]["received_at"],
                "priority": msg.priority,
                "untrusted": True,
            }
        ]
        assert "body" not in state["pending_messages"][0]
        assert "subject" not in state["pending_messages"][0]
        assert [item["id"] for item in await store.read()] == [msg.id]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_message_store_preserves_causal_envelope_fields(db_path):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        message = AgentMessage.create(
            from_="wren",
            to="sparrow",
            subject="reply",
            body="handled",
            in_reply_to="parent-1",
            hops=3,
            origin="planner",
        )
        await store.store(message, source_topic="agents/sparrow/inbox")

        stored = (await store.read())[0]

        assert stored["in_reply_to"] == "parent-1"
        assert stored["hops"] == 3
        assert stored["origin"] == "planner"
        assert stored["envelope_version"] == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_concurrent_acknowledgements_are_idempotent(db_path, msg):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        await store.store(msg, source_topic="agents/sparrow/inbox")
        left, right = await asyncio.gather(
            store.ack([msg.id]),
            store.ack([msg.id]),
        )
        assert left + right == 1
        assert await store.read() == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_message_store_preserves_archive_without_importing(db_path, msg):
    archive = SQLiteArchive(db_path)
    await archive.handle(msg)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA user_version = 37")
        await db.commit()

    Path(db_path).chmod(0o600)
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        async with aiosqlite.connect(db_path) as db:
            async with db.execute("PRAGMA table_info(messages)") as cursor:
                columns = {row[1] for row in await cursor.fetchall()}
            async with db.execute(
                "SELECT body FROM messages WHERE id = ?",
                (msg.id,),
            ) as cursor:
                archive_row = await cursor.fetchone()
            async with db.execute(
                "SELECT COUNT(*) FROM inbox_messages"
            ) as cursor:
                inbox_count = (await cursor.fetchone())[0]
            async with db.execute(
                """SELECT version FROM swarmbus_schema
                   WHERE component = 'inbox'"""
            ) as cursor:
                inbox_version = (await cursor.fetchone())[0]
            async with db.execute("PRAGMA user_version") as cursor:
                user_version = (await cursor.fetchone())[0]

        assert columns == {
            "id",
            "from_agent",
            "to_agent",
            "ts",
            "subject",
            "body",
            "content_type",
            "priority",
            "reply_to",
            "direction",
            "error",
        }
        assert archive_row == (msg.body,)
        assert inbox_count == 0
        assert inbox_version == 3
        assert user_version == 37
        assert await store.read() == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_message_store_migrates_v1_inbox_to_sender_provenance(db_path):
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """CREATE TABLE swarmbus_schema (
                component TEXT PRIMARY KEY,
                version INTEGER NOT NULL
            )"""
        )
        await db.execute(
            """INSERT INTO swarmbus_schema (component, version)
               VALUES ('inbox', 1)"""
        )
        await db.execute(
            """CREATE TABLE inbox_messages (
                id TEXT PRIMARY KEY,
                from_agent TEXT NOT NULL,
                to_agent TEXT NOT NULL,
                ts TEXT NOT NULL,
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                content_type TEXT NOT NULL DEFAULT 'text/plain',
                priority TEXT NOT NULL DEFAULT 'normal',
                reply_to TEXT,
                received_at TEXT NOT NULL,
                source_topic TEXT NOT NULL,
                acknowledged_at TEXT
            )"""
        )
        await db.commit()

    Path(db_path).chmod(0o600)
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        async with aiosqlite.connect(db_path) as db:
            async with db.execute(
                "PRAGMA table_info(inbox_messages)"
            ) as cursor:
                columns = {row[1] for row in await cursor.fetchall()}
            async with db.execute(
                """SELECT version FROM swarmbus_schema
                   WHERE component = 'inbox'"""
            ) as cursor:
                version = (await cursor.fetchone())[0]

        assert {
            "sender_lifecycle_observed",
            "sender_online_observed",
            "sender_registry_observed_at",
            "sender_started_at_observed",
            "sender_capabilities_observed",
            "envelope",
        } <= columns
        assert version == 3
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_message_store_migrates_v2_rows_to_full_envelopes(db_path, msg):
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """CREATE TABLE swarmbus_schema (
                component TEXT PRIMARY KEY,
                version INTEGER NOT NULL
            )"""
        )
        await db.execute(
            """INSERT INTO swarmbus_schema (component, version)
               VALUES ('inbox', 2)"""
        )
        await db.execute(
            """CREATE TABLE inbox_messages (
                id TEXT PRIMARY KEY,
                from_agent TEXT NOT NULL,
                to_agent TEXT NOT NULL,
                ts TEXT NOT NULL,
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                content_type TEXT NOT NULL DEFAULT 'text/plain',
                priority TEXT NOT NULL DEFAULT 'normal',
                reply_to TEXT,
                received_at TEXT NOT NULL,
                source_topic TEXT NOT NULL,
                acknowledged_at TEXT,
                sender_lifecycle_observed TEXT NOT NULL DEFAULT 'unknown',
                sender_online_observed INTEGER,
                sender_registry_observed_at TEXT,
                sender_started_at_observed TEXT,
                sender_capabilities_observed TEXT NOT NULL DEFAULT '[]'
            )"""
        )
        await db.execute(
            """INSERT INTO inbox_messages (
                id, from_agent, to_agent, ts, subject, body,
                content_type, priority, reply_to, received_at, source_topic
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                msg.id,
                msg.from_agent,
                msg.to,
                msg.ts.isoformat(),
                msg.subject,
                msg.body,
                msg.content_type,
                msg.priority,
                msg.reply_to,
                msg.ts.isoformat(),
                "agents/sparrow/inbox",
            ),
        )
        await db.commit()

    Path(db_path).chmod(0o600)
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        async with aiosqlite.connect(db_path) as db:
            async with db.execute(
                """SELECT version FROM swarmbus_schema
                   WHERE component = 'inbox'"""
            ) as cursor:
                version = (await cursor.fetchone())[0]
            async with db.execute(
                "SELECT envelope FROM inbox_messages WHERE id = ?",
                (msg.id,),
            ) as cursor:
                envelope = (await cursor.fetchone())[0]

        assert version == 3
        assert envelope is None
        assert await store.store(msg, source_topic="agents/sparrow/inbox") is False
        rows = await store.read()
        assert [row["id"] for row in rows] == [msg.id]
        assert rows[0]["in_reply_to"] is None
        assert rows[0]["hops"] == 0
        assert rows[0]["origin"] is None
        assert rows[0]["envelope_version"] == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_message_store_rejects_newer_schema(db_path):
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """CREATE TABLE swarmbus_schema (
                component TEXT PRIMARY KEY,
                version INTEGER NOT NULL
            )"""
        )
        await db.execute(
            """INSERT INTO swarmbus_schema (component, version)
               VALUES ('inbox', 4)"""
        )
        await db.commit()

    Path(db_path).chmod(0o600)
    store = SQLiteMessageStore(db_path)

    with pytest.raises(RuntimeError, match="inbox schema 4 is newer"):
        await store.open()


@pytest.mark.asyncio
async def test_failed_inbox_migration_rolls_back(monkeypatch, db_path, msg):
    archive = SQLiteArchive(db_path)
    await archive.handle(msg)
    monkeypatch.setattr(
        "swarmbus.archive._CREATE_QUARANTINE_TABLE",
        "CREATE TABLE invalid SQL",
    )
    store = SQLiteMessageStore(db_path, managed=False)

    with pytest.raises(aiosqlite.Error):
        await store.open()

    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            "SELECT body FROM messages WHERE id = ?",
            (msg.id,),
        ) as cursor:
            archive_row = await cursor.fetchone()
        async with db.execute(
            """SELECT name FROM sqlite_master
               WHERE type = 'table'
                 AND name IN (
                     'inbox_messages',
                     'inbox_message_conflicts',
                     'inbox_message_quarantine',
                     'swarmbus_schema'
                 )
               ORDER BY name"""
        ) as cursor:
            migration_tables = await cursor.fetchall()

    assert archive_row == (msg.body,)
    assert migration_tables == []


@pytest.mark.asyncio
async def test_managed_store_creates_private_state(tmp_path):
    state_dir = tmp_path / "managed"
    db_path = state_dir / "inbox.sqlite3"

    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_managed_store_rejects_unsafe_existing_directory(tmp_path):
    state_dir = tmp_path / "managed"
    state_dir.mkdir(mode=0o755)
    state_dir.chmod(0o755)
    db_path = state_dir / "inbox.sqlite3"

    store = SQLiteMessageStore(db_path)

    with pytest.raises(PermissionError, match="directory.*0o700"):
        await store.open()
    assert not db_path.exists()


@pytest.mark.asyncio
async def test_managed_store_rejects_unsafe_existing_database(tmp_path):
    state_dir = tmp_path / "managed"
    state_dir.mkdir(mode=0o700)
    state_dir.chmod(0o700)
    db_path = state_dir / "inbox.sqlite3"
    db_path.touch(mode=0o644)
    db_path.chmod(0o644)

    store = SQLiteMessageStore(db_path)

    with pytest.raises(PermissionError, match="database.*0o600"):
        await store.open()


@pytest.mark.asyncio
async def test_managed_store_tolerates_state_dir_created_by_a_racing_daemon(
    tmp_path, monkeypatch
):
    state_dir = tmp_path / "managed"
    state_dir.mkdir(mode=0o700)
    state_dir.chmod(0o700)
    db_path = state_dir / "inbox.sqlite3"

    real_exists = Path.exists

    def racing_exists(self, *args, **kwargs):
        if self == state_dir:
            return False
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", racing_exists)

    real_require_mode = SQLiteMessageStore._require_mode
    checked = []

    def spy(path, expected, label):
        checked.append((path, expected, label))
        real_require_mode(path, expected, label)

    monkeypatch.setattr(SQLiteMessageStore, "_require_mode", staticmethod(spy))

    store = SQLiteMessageStore(db_path)
    try:
        await store.open()
    finally:
        await store.close()

    assert (state_dir, 0o700, "directory") in checked
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_managed_store_race_still_rejects_unsafe_state_dir(tmp_path, monkeypatch):
    state_dir = tmp_path / "managed"
    state_dir.mkdir(mode=0o755)
    state_dir.chmod(0o755)
    db_path = state_dir / "inbox.sqlite3"

    real_exists = Path.exists

    def racing_exists(self, *args, **kwargs):
        if self == state_dir:
            return False
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", racing_exists)

    store = SQLiteMessageStore(db_path)

    with pytest.raises(PermissionError, match="directory.*0o700"):
        await store.open()
    # The losing daemon must not chmod a directory it did not create.
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o755
    assert not db_path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("link", ["live", "dangling"])
async def test_managed_store_rejects_symlinked_state_dir(tmp_path, link):
    target = tmp_path / "real"
    if link == "live":
        target.mkdir(mode=0o700)
        target.chmod(0o700)
    state_dir = tmp_path / "managed"
    state_dir.symlink_to(target, target_is_directory=True)

    store = SQLiteMessageStore(state_dir / "inbox.sqlite3")

    with pytest.raises(PermissionError, match="must not be a symlink"):
        await store.open()
    if link == "dangling":
        assert not target.exists()


@pytest.mark.asyncio
async def test_archive_preserves_caller_managed_permissions(tmp_path, msg):
    archive_dir = tmp_path / "shared"
    archive_dir.mkdir(mode=0o755)
    archive_dir.chmod(0o755)
    db_path = archive_dir / "archive.sqlite3"
    db_path.touch(mode=0o644)
    db_path.chmod(0o644)

    archive = SQLiteArchive(str(db_path))
    await archive.handle(msg)

    assert stat.S_IMODE(archive_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o644


@pytest.mark.asyncio
async def test_read_quarantines_invalid_row_and_continues(db_path, msg):
    second = AgentMessage.create(
        from_="finch",
        to="sparrow",
        subject="valid after poison",
        body="deliver me",
    )
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        await store.store(msg, source_topic="agents/sparrow/inbox")
        await store.store(second, source_topic="agents/sparrow/inbox")
        async with aiosqlite.connect(db_path) as db:
            await db.execute(
                "UPDATE inbox_messages SET from_agent = ? WHERE id = ?",
                ("INVALID!", msg.id),
            )
            await db.commit()

        drained = await store.read(max_messages=1)

        assert [item["id"] for item in drained] == [second.id]
        assert await store.ack([second.id]) == 1
        assert await store.read(max_messages=1) == []
        async with aiosqlite.connect(db_path) as db:
            async with db.execute(
                """SELECT inbox_messages.id, inbox_messages.acknowledged_at,
                          inbox_message_quarantine.quarantined_at,
                          inbox_message_quarantine.error
                   FROM inbox_messages
                   JOIN inbox_message_quarantine
                     ON inbox_message_quarantine.message_id = inbox_messages.id
                   WHERE inbox_messages.id = ?""",
                (msg.id,),
            ) as cursor:
                row = await cursor.fetchone()
        assert row[0] == msg.id
        assert row[1] is None
        assert row[2] is not None
        assert "inbox envelope does not match its indexed projection" in row[3]
        assert msg.body not in row[3]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_message_store_rows_are_marked_untrusted(db_path, msg):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        await store.store(msg, source_topic="agents/sparrow/inbox")
        rows = await store.read()
        assert rows[0]["untrusted"] is True
        assert rows[0]["body"] == msg.body
        assert rows[0]["subject"] == msg.subject
    finally:
        await store.close()


def _chain_msg(sender, hops, subject="chain"):
    return AgentMessage.create(
        from_=sender, to="sparrow", subject=subject, body="b", hops=hops,
    )


@pytest.mark.asyncio
async def test_store_holds_past_hop_limit_and_trips_sender(db_path):
    topic = "agents/sparrow/inbox"
    store = SQLiteMessageStore(db_path, managed=False, hop_limit=4)
    at_limit = _chain_msg("wren", 4, "at-limit")
    past = _chain_msg("wren", 5, "past")
    fresh_wren = _chain_msg("wren", 0, "fresh-wren")
    fresh_robin = _chain_msg("robin", 0, "fresh-robin")

    assert await store.store(at_limit, source_topic=topic) is True
    assert await store.store(past, source_topic=topic) is False
    assert await store.store(past, source_topic=topic) is False
    assert await store.store(fresh_wren, source_topic=topic) is False
    assert await store.store(fresh_robin, source_topic=topic) is True

    rows = await store.read()
    assert [r["subject"] for r in rows] == ["at-limit", "fresh-robin"]
    assert set(rows[0]) == {
        "id", "from", "to", "ts", "subject", "body",
        "content_type", "priority", "reply_to", "in_reply_to", "hops",
        "origin", "envelope_version", "untrusted", "sender_state_observed",
    }

    holds = await store.list_holds()
    assert [(t["sender"], t["message_id"]) for t in holds["tripped"]] == [("wren", past.id)]
    assert holds["held_count"] == 2
    assert {(h["id"], h["reason"]) for h in holds["held"]} == {
        (past.id, "hop-limit"), (fresh_wren.id, "sender-tripped"),
    }

    reopened = SQLiteMessageStore(db_path, managed=False, hop_limit=4)
    assert await reopened.admit(_chain_msg("wren", 0), source_topic=topic) is False
    assert await reopened.reset_trips("wren") == 1
    assert await reopened.reset_trips("wren") == 0
    after = _chain_msg("wren", 0, "after-reset")
    assert await reopened.store(after, source_topic=topic) is True
    assert [r["subject"] for r in await reopened.read()] == [
        "at-limit", "fresh-robin", "after-reset",
    ]


@pytest.mark.asyncio
async def test_admit_records_messages_for_lookup(db_path):
    topic = "agents/sparrow/inbox"
    store = SQLiteMessageStore(db_path, managed=False, hop_limit=4)
    parent = AgentMessage.create(from_="wren", to="sparrow", subject="p", body="b", hops=3, origin="planner")
    held = AgentMessage.create(from_="robin", to="sparrow", subject="h", body="b", hops=5)

    assert await store.admit(parent, source_topic=topic) is True
    assert await store.admit(parent, source_topic=topic) is True
    assert await store.admit(held, source_topic=topic) is False

    assert await store.lookup(parent.id) == {"from": "wren", "hops": 3, "origin": "planner"}
    assert (await store.lookup(held.id))["hops"] == 5
    assert await store.lookup("unknown-id") is None


@pytest.mark.asyncio
async def test_admit_holds_hops_beyond_sqlite_integer_range(db_path):
    store = SQLiteMessageStore(db_path, managed=False, hop_limit=4)
    huge = AgentMessage.create(from_="wren", to="sparrow", subject="huge", body="b", hops=2**70)

    assert await store.admit(huge, source_topic="agents/sparrow/inbox") is False

    holds = await store.list_holds()
    assert [t["sender"] for t in holds["tripped"]] == ["wren"]
    assert holds["held_count"] == 1


@pytest.mark.asyncio
async def test_admit_treats_reused_id_with_a_different_envelope_as_conflict(db_path):
    topic = "agents/sparrow/inbox"
    store = SQLiteMessageStore(db_path, managed=False, hop_limit=4)
    first = AgentMessage.create(from_="wren", to="sparrow", subject="first", body="b")
    changed = first.model_copy(update={"subject": "changed"})
    other_sender = first.model_copy(update={"from_agent": "robin"})

    assert await store.admit(first, source_topic=topic) is True
    assert await store.admit(first, source_topic=topic) is True
    assert await store.admit(changed, source_topic=topic) is False
    assert await store.admit(changed, source_topic=topic) is False
    assert await store.admit(other_sender, source_topic=topic) is False

    conflicts = await store.list_conflicts(limit=100)
    assert sorted((c["from"], c["subject"]) for c in conflicts) == [
        ("robin", "first"), ("wren", "changed"),
    ]
    assert await store.lookup(first.id) == {"from": "wren", "hops": 0, "origin": "wren"}
    assert (await store.list_holds())["held_count"] == 0


@pytest.mark.asyncio
async def test_tripped_sender_cannot_reuse_an_admitted_id(db_path):
    topic = "agents/sparrow/inbox"
    store = SQLiteMessageStore(db_path, managed=False, hop_limit=4)
    old = _chain_msg("wren", 0, "old")
    assert await store.admit(old, source_topic=topic) is True
    assert await store.admit(_chain_msg("wren", 5, "past"), source_topic=topic) is False

    assert await store.admit(old.model_copy(update={"hops": 50}), source_topic=topic) is False
    assert await store.admit(old, source_topic=topic) is False

    holds = await store.list_holds()
    assert holds["held_count"] == 2
    assert {h["reason"] for h in holds["held"]} == {"hop-limit", "sender-tripped"}


@pytest.mark.asyncio
async def test_admit_reads_a_holds_v1_database_and_migrates_it(db_path):
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "CREATE TABLE swarmbus_schema (component TEXT PRIMARY KEY, version INTEGER NOT NULL)"
        )
        await db.execute("INSERT INTO swarmbus_schema VALUES ('holds', 1)")
        await db.execute(
            """CREATE TABLE admitted_messages (id TEXT PRIMARY KEY, from_agent TEXT NOT NULL,
               hops INTEGER NOT NULL, origin TEXT, seen_at TEXT NOT NULL)"""
        )
        await db.execute(
            """CREATE TABLE held_messages (id TEXT PRIMARY KEY, from_agent TEXT NOT NULL,
               hops INTEGER NOT NULL, reason TEXT NOT NULL, source_topic TEXT NOT NULL,
               held_at TEXT NOT NULL, envelope TEXT NOT NULL)"""
        )
        await db.execute(
            "INSERT INTO admitted_messages VALUES ('legacy-1', 'wren', 2, 'planner', ?)", (now,)
        )
        await db.commit()

    store = SQLiteMessageStore(db_path, managed=False, hop_limit=4)
    base = AgentMessage.create(from_="wren", to="sparrow", subject="s", body="b", hops=2)
    same = base.model_copy(update={"id": "legacy-1"})
    other = base.model_copy(update={"id": "legacy-1", "from_agent": "robin"})
    topic = "agents/sparrow/inbox"

    assert await store.admit(same, source_topic=topic) is True
    assert await store.admit(other, source_topic=topic) is False
    assert await store.admit(_chain_msg("kestrel", 0), source_topic=topic) is True
    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            "SELECT version FROM swarmbus_schema WHERE component = 'holds'"
        ) as cursor:
            assert (await cursor.fetchone())[0] == 2


@pytest.mark.asyncio
async def test_conflicts_are_recorded_once_per_envelope_and_capped(db_path):
    topic = "agents/sparrow/inbox"
    store = SQLiteMessageStore(db_path, managed=False)
    store.CONFLICTS_MAX_ROWS = 3
    original = AgentMessage.create(from_="wren", to="sparrow", subject="original", body="b")
    assert await store.store(original, source_topic=topic) is True
    reused = original.model_copy(update={"subject": "reused"})

    for _ in range(5):
        await store.record_conflict(reused, source_topic=topic)
    assert len(await store.list_conflicts(limit=100)) == 1

    for i in range(5):
        await store.record_conflict(
            original.model_copy(update={"subject": f"v{i}"}), source_topic=topic,
        )
    assert [c["subject"] for c in await store.list_conflicts(limit=100)] == ["v4", "v3", "v2"]
    assert (await store.list_holds())["conflict_count"] == 3


@pytest.mark.asyncio
async def test_open_dedupes_conflict_rows_written_before_the_key(db_path):
    store = SQLiteMessageStore(db_path, managed=False)
    await store.open()
    async with aiosqlite.connect(db_path) as db:
        await db.execute("DROP INDEX inbox_message_conflicts_once")
        for _ in range(3):
            await db.execute(
                "INSERT INTO inbox_message_conflicts VALUES (?, ?, ?, ?, ?)",
                ("dup", "wren", "agents/sparrow/inbox",
                 "2026-10-16T00:00:00+00:00", json.dumps({"subject": "x"})),
            )
        await db.commit()

    again = SQLiteMessageStore(db_path, managed=False)
    assert len(await again.list_conflicts(limit=100)) == 1


@pytest.mark.asyncio
async def test_admitted_messages_age_out_after_retention(db_path):
    topic = "agents/sparrow/inbox"
    store = SQLiteMessageStore(db_path, managed=False)
    old = _chain_msg("wren", 0, "old")
    recent = _chain_msg("wren", 0, "recent")
    assert await store.admit(old, source_topic=topic) is True
    assert await store.admit(recent, source_topic=topic) is True
    stale = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()

    async def make_stale(message_id):
        async with aiosqlite.connect(db_path) as db:
            await db.execute(
                "UPDATE admitted_messages SET seen_at = ? WHERE id = ?", (stale, message_id),
            )
            await db.commit()

    await make_stale(old.id)
    reopened = SQLiteMessageStore(db_path, managed=False)
    assert await reopened.lookup(recent.id) is not None
    assert await reopened.lookup(old.id) is None
    assert (await reopened.list_holds())["admitted_count"] == 1

    reopened.PRUNE_EVERY_ADMISSIONS = 2
    await make_stale(recent.id)
    assert await reopened.admit(_chain_msg("robin", 0, "a"), source_topic=topic) is True
    assert await reopened.lookup(recent.id) is not None
    assert await reopened.admit(_chain_msg("robin", 0, "b"), source_topic=topic) is True
    assert await reopened.lookup(recent.id) is None


@pytest.mark.asyncio
async def test_held_envelopes_are_capped_per_tripped_sender_and_in_total(db_path):
    topic = "agents/sparrow/inbox"
    store = SQLiteMessageStore(db_path, managed=False, hop_limit=0)
    store.HELD_FULL_ENVELOPES_PER_SENDER = 2
    store.HELD_MAX_ROWS = 3  # unprotected rows; the trip row is protected and not counted
    trip = _chain_msg("wren", 1, "trip")
    after = [_chain_msg("wren", 0, f"after-{i}") for i in range(4)]

    assert await store.admit(trip, source_topic=topic) is False
    for m in after:
        assert await store.admit(m, source_topic=topic) is False

    holds = await store.list_holds()
    assert holds["held_count"] == 4
    assert holds["held_by_sender"] == [{"sender": "wren", "count": 4}]
    assert {h["id"] for h in holds["held"]} == {trip.id, after[1].id, after[2].id, after[3].id}

    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            "SELECT id, stub, envelope FROM held_messages"
        ) as cursor:
            rows = {r[0]: (r[1], json.loads(r[2])) for r in await cursor.fetchall()}
    assert rows[trip.id][0] == 0 and rows[trip.id][1]["body"] == "b"
    assert rows[after[1].id][0] == 0 and rows[after[1].id][1]["body"] == "b"
    assert rows[after[3].id][0] == 1
    assert "body" not in rows[after[3].id][1]
    assert rows[after[3].id][1]["subject"] == "after-3"
    assert (await store.lookup(after[3].id))["hops"] == 0
    assert await store.admit(after[0], source_topic=topic) is False


@pytest.mark.asyncio
async def test_state_db_uses_wal_a_30s_busy_timeout_and_private_sidecar_files(tmp_path):
    from unittest.mock import patch

    real_connect = aiosqlite.connect
    timeouts = []

    def spy(*args, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        return real_connect(*args, **kwargs)

    store = SQLiteMessageStore(tmp_path / "state" / "sparrow.sqlite3")
    topic = "agents/sparrow/inbox"
    old_umask = os.umask(0o022)
    try:
        with patch("swarmbus.archive.aiosqlite.connect", side_effect=spy):
            assert await store.admit(_chain_msg("wren", 0, "one"), source_topic=topic) is True
        assert timeouts and all(t == 30.0 for t in timeouts)

        async with real_connect(store.db_path) as reader:
            async with reader.execute("PRAGMA journal_mode") as cursor:
                assert (await cursor.fetchone())[0] == "wal"
            async with reader.execute("SELECT COUNT(*) FROM admitted_messages") as cursor:
                assert (await cursor.fetchone())[0] == 1
            assert await store.admit(_chain_msg("wren", 0, "two"), source_topic=topic) is True
            for suffix in ("-wal", "-shm"):
                side = Path(f"{store.db_path}{suffix}")
                assert side.exists(), suffix
                assert stat.S_IMODE(side.stat().st_mode) == 0o600, suffix
    finally:
        os.umask(old_umask)

@pytest.mark.parametrize(
    ("column", "value", "error_fragments"),
    [
        (
            "sender_capabilities_observed",
            "{not-json",
            ("JSON", "Expecting"),
        ),
        ("sender_lifecycle_observed", "ephemeral", ("lifecycle",)),
    ],
)
@pytest.mark.asyncio
async def test_read_quarantines_invalid_sender_provenance(
    db_path,
    msg,
    column,
    value,
    error_fragments,
):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        await store.store(msg, source_topic="agents/sparrow/inbox")
        async with aiosqlite.connect(db_path) as db:
            await db.execute(
                f"""UPDATE inbox_messages
                    SET {column} = ?
                    WHERE id = ?""",
                (value, msg.id),
            )
            await db.commit()

        assert await store.read() == []

        async with aiosqlite.connect(db_path) as db:
            async with db.execute(
                """SELECT error FROM inbox_message_quarantine
                   WHERE message_id = ?""",
                (msg.id,),
            ) as cursor:
                row = await cursor.fetchone()
        assert row is not None
        assert any(fragment in row[0] for fragment in error_fragments)
    finally:
        await store.close()

INBOX = "agents/sparrow/inbox"
BROADCAST = "agents/broadcast"


def _rate_store(db_path, now, **kw):
    kw.setdefault("rate_limit", 2)
    kw.setdefault("rate_cooldown", 600)
    return SQLiteMessageStore(db_path, managed=False, clock=lambda: now[0], **kw)


def _from(sender, subject="m", hops=0):
    return AgentMessage.create(from_=sender, to="sparrow", subject=subject, body="b", hops=hops)


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


@pytest.mark.asyncio
async def test_rate_limit_holds_sender_for_cooldown_then_admits_again(db_path):
    now = [1000.0]
    store = _rate_store(db_path, now)
    over = _from("wren", "3")

    assert await store.store(_from("wren", "1"), source_topic=INBOX) is True
    assert await store.store(_from("wren", "2"), source_topic=INBOX) is True
    assert await store.store(over, source_topic=INBOX) is False
    assert await store.store(_from("robin", "r"), source_topic=INBOX) is True

    holds = await store.list_holds()
    assert holds["tripped"] == []
    assert [(c["sender"], c["message_id"], c["until"]) for c in holds["cooling"]] == [
        ("wren", over.id, _iso(1600.0)),
    ]
    assert [(h["id"], h["reason"]) for h in holds["held"]] == [(over.id, "rate-limit")]

    now[0] = 1599.0
    assert await store.admit(_from("wren", "still"), source_topic=INBOX) is False
    now[0] = 1600.0
    assert await store.store(_from("wren", "after"), source_topic=INBOX) is True
    assert await store.store(over, source_topic=INBOX) is False
    assert (await store.list_holds())["cooling"] == []
    assert [r["subject"] for r in await store.read()] == ["1", "2", "r", "after"]


@pytest.mark.asyncio
async def test_rate_bucket_refills_caps_its_burst_and_survives_clock_jumps(db_path):
    now = [0.0]
    store = _rate_store(db_path, now, rate_cooldown=0)

    async def burst(n):
        return [await store.admit(_from("wren"), source_topic=INBOX) for _ in range(n)]

    assert await burst(3) == [True, True, False]
    assert (await store.list_holds())["cooling"] == []
    now[0] = 20.0      # 2 per 60 s: one token every 30 s
    assert await burst(1) == [False]
    now[0] = 45.0
    assert await burst(1) == [True]
    now[0] = 10_000.0  # a long silence refills to the burst size and no more
    assert await burst(3) == [True, True, False]
    now[0] = 5_000.0   # the clock jumps back: no refill, nothing negative
    assert await burst(1) == [False]
    now[0] = 5_031.0
    assert await burst(1) == [True]


@pytest.mark.asyncio
async def test_cooldown_never_outlasts_one_cooldown_after_the_clock_jumps_back(db_path):
    now = [10_000.0]
    store = _rate_store(db_path, now)

    async def burst(n):
        return [await store.admit(_from("wren"), source_topic=INBOX) for _ in range(n)]

    assert await burst(3) == [True, True, False]
    now[0] = 0.0
    assert await burst(1) == [False]
    assert [c["until"] for c in (await store.list_holds())["cooling"]] == [_iso(600.0)]
    now[0] = 600.0
    assert await burst(3) == [True, True, False]
    assert [c["until"] for c in (await store.list_holds())["cooling"]] == [_iso(1200.0)]


@pytest.mark.asyncio
async def test_broadcast_is_held_but_never_trips_its_sender(db_path):
    now = [0.0]
    store = _rate_store(db_path, now, hop_limit=4)
    deep = _from("wren", "deep", hops=9)
    flood = _from("wren", "b3")

    assert await store.admit(deep, source_topic=BROADCAST) is False
    assert await store.admit(_from("wren", "b1"), source_topic=BROADCAST) is True
    assert await store.admit(_from("wren", "b2"), source_topic=BROADCAST) is True
    assert await store.admit(flood, source_topic=BROADCAST) is False
    assert await store.admit(_from("wren", "d1"), source_topic=INBOX) is True
    holds = await store.list_holds()
    assert holds["tripped"] == [] and holds["cooling"] == []
    assert {(h["id"], h["reason"]) for h in holds["held"]} == {
        (deep.id, "hop-limit"), (flood.id, "rate-limit"),
    }

    assert await store.admit(_from("robin", hops=9), source_topic=INBOX) is False
    assert await store.admit(_from("robin"), source_topic=BROADCAST) is False
    assert await store.admit(_from("wren", "d2"), source_topic=INBOX) is True
    assert await store.admit(_from("wren", "d3"), source_topic=INBOX) is False
    now[0] = 60.0      # the broadcast bucket is full again, but wren is cooling
    assert await store.admit(_from("wren", "b4"), source_topic=BROADCAST) is False
    holds = await store.list_holds()
    assert [t["sender"] for t in holds["tripped"]] == ["robin"]
    assert [c["sender"] for c in holds["cooling"]] == ["wren"]


@pytest.mark.asyncio
async def test_two_listeners_on_one_state_db_share_one_bucket(db_path):
    now = [0.0]
    daemon, watch = _rate_store(db_path, now), _rate_store(db_path, now)
    one = _from("wren", "1")

    assert await daemon.admit(one, source_topic=INBOX) is True
    assert await watch.admit(one, source_topic=INBOX) is True   # counted once
    assert await watch.admit(_from("wren", "2"), source_topic=INBOX) is True
    assert await daemon.admit(_from("wren", "3"), source_topic=INBOX) is False
    assert [c["sender"] for c in (await watch.list_holds())["cooling"]] == ["wren"]

    assert await watch.reset_trips("wren") == 1
    assert (await daemon.list_holds())["cooling"] == []
    assert await daemon.admit(_from("wren", "4"), source_topic=INBOX) is True


@pytest.mark.asyncio
async def test_pop_trips_reports_each_new_trip_once(db_path):
    topic = "agents/sparrow/inbox"
    store = SQLiteMessageStore(db_path, managed=False, hop_limit=1)
    assert store.pop_trips() == []

    past = _chain_msg("wren", 2, "past")
    assert await store.admit(past, source_topic=topic) is False
    assert await store.admit(past, source_topic=topic) is False  # redelivery
    assert await store.admit(_chain_msg("wren", 0, "after"), source_topic=topic) is False
    robin = _chain_msg("robin", 3, "robin-past")
    assert await store.store(robin, source_topic=topic) is False
    assert await store.admit(_chain_msg("robin", 1, "robin-ok"), source_topic=topic) is False

    trips = store.pop_trips()
    assert [(t.sender, t.kind, t.message_id, t.hops, t.source_topic, t.until) for t in trips] == [
        ("wren", "hop-limit", past.id, 2, topic, None),
        ("robin", "hop-limit", robin.id, 3, topic, None),
    ]
    assert store.pop_trips() == []

    other = SQLiteMessageStore(db_path, managed=False, hop_limit=1)
    assert await other.admit(_chain_msg("wren", 9), source_topic=topic) is False
    assert other.pop_trips() == []

    assert await store.reset_trips("wren") == 1
    again = _chain_msg("wren", 5, "again")
    assert await other.admit(again, source_topic=topic) is False
    assert [t.message_id for t in other.pop_trips()] == [again.id]
    assert store.pop_trips() == []


@pytest.mark.asyncio
async def test_pop_trips_reports_a_rate_limit_trip_once_per_cooldown(db_path):
    inbox, broadcast = "agents/sparrow/inbox", "agents/broadcast"
    now = [1000.0]
    store = SQLiteMessageStore(
        db_path, managed=False, rate_limit=2, rate_cooldown=600, clock=lambda: now[0],
    )

    def wren(subject):
        return _chain_msg("wren", 0, subject)

    def robin(subject, hops=0):
        return _chain_msg("robin", hops, subject)

    assert [await store.admit(wren(s), source_topic=inbox) for s in ("1", "2")] == [True, True]
    over = wren("3")
    assert await store.admit(over, source_topic=inbox) is False
    assert await store.admit(wren("4"), source_topic=inbox) is False  # cooling
    now[0] = 1200.0
    assert await store.admit(wren("5"), source_topic=inbox) is False  # still cooling
    until = datetime.fromtimestamp(1600.0, timezone.utc).isoformat()
    assert [(t.sender, t.kind, t.message_id, t.until) for t in store.pop_trips()] == [
        ("wren", "rate-limit", over.id, until),
    ]

    # Broadcasts are held but never trip anyone, so they never alert.
    assert await store.admit(robin("deep", hops=99), source_topic=broadcast) is False
    assert [await store.admit(robin(s), source_topic=broadcast) for s in ("b1", "b2", "b3")] == [
        True, True, False,
    ]
    assert store.pop_trips() == []

    now[0] = 1600.0  # cool-down over: a full bucket, then one new trip
    assert [await store.admit(wren(s), source_topic=inbox) for s in ("6", "7")] == [True, True]
    again = wren("8")
    assert await store.admit(again, source_topic=inbox) is False
    assert [(t.kind, t.message_id) for t in store.pop_trips()] == [("rate-limit", again.id)]


@pytest.mark.asyncio
async def test_channel_metrics_counts_one_window_per_sender_and_caps_the_listing(db_path):
    now = [100_000.0]
    store = _rate_store(db_path, now, rate_limit=3, hop_limit=4)

    empty = await store.channel_metrics(window=600, limit=2)
    assert (empty["admitted"], empty["sender_count"], empty["max_hops"]) == (0, 0, None)
    assert (empty["senders"], empty["held"], empty["future_rows"]) == ([], {}, 0)

    now[0] = 99_000.0                       # 1000 s ago: outside a 600 s window
    assert await store.admit(_from("old", hops=4), source_topic=INBOX) is True
    now[0] = 100_000.0
    for sender, hops in (("wren", 1), ("wren", 3), ("wren", 2), ("robin", 0), ("jay", 0), ("jay", 1)):
        assert await store.admit(_from(sender, hops=hops), source_topic=INBOX) is True
    assert await store.admit(_from("wren"), source_topic=INBOX) is False          # rate-limit
    assert await store.admit(_from("kite", hops=6), source_topic=INBOX) is False  # hop-limit

    m = await store.channel_metrics(window=600, limit=2)
    assert m["window_seconds"] == 600
    assert (m["admitted"], m["sender_count"], m["max_hops"]) == (6, 3, 3)
    assert m["senders"] == [
        {"sender": "wren", "admitted": 3, "per_minute": 0.3, "max_hops": 3},
        {"sender": "jay", "admitted": 2, "per_minute": 0.2, "max_hops": 1},
    ]
    assert m["held"] == {"hop-limit": 1, "rate-limit": 1}
    assert m["held_max_hops"] == 6
    assert m["future_rows"] == 0
    assert (await store.channel_metrics(window=600, limit=0))["senders"] == []

    now[0] = 99_500.0                       # the clock moves back 500 s
    m = await store.channel_metrics(window=600, limit=10)
    assert (m["admitted"], m["max_hops"], m["future_rows"]) == (1, 4, 6)
    assert m["held"] == {}

    with pytest.raises(ValueError):
        await store.channel_metrics(window=0)


def test_state_db_path_is_named_for_the_agent_scope(tmp_path):
    # The unrooted literals: an existing deployment keeps the file it has.
    assert state_db_path(tmp_path, "rx") == tmp_path / "rx.sqlite3"
    assert state_db_path(tmp_path, "rx", topics=TopicMap()) == tmp_path / "rx.sqlite3"

    assert (
        state_db_path(tmp_path, "rx", topics=TopicMap(root="fleet"))
        == tmp_path / "rx@fleet.sqlite3"
    )
    # A multi-level root stays one path segment, so the db is one file in
    # the state dir rather than a tree under it.
    assert (
        state_db_path(tmp_path, "rx", topics=TopicMap(root="fleet/prod"))
        == tmp_path / "rx@fleet%2Fprod.sqlite3"
    )

    assert state_db_path("~/state", "rx") == Path.home() / "state" / "rx.sqlite3"


@pytest.mark.asyncio
async def test_pending_inbox_count_reports_unacknowledged_rows(db_path, msg):
    store = SQLiteMessageStore(db_path)
    await store.open()
    try:
        assert await store.pending_inbox_count() == 0
        assert await store.store(msg, source_topic="agents/sparrow/inbox") is True
        assert await store.pending_inbox_count() == 1
        assert await store.ack([msg.id]) == 1
        assert await store.pending_inbox_count() == 0
    finally:
        await store.close()


def _gauge_store(db_path, now):
    return SQLiteMessageStore(db_path, managed=False, clock=lambda: now[0])


async def _set_inbox_column(db_path, message_id, column, value):
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            f"UPDATE inbox_messages SET {column} = ? WHERE id = ?",
            (value, message_id),
        )
        await db.commit()


@pytest.mark.asyncio
async def test_inbox_gauge_reports_an_empty_inbox_without_an_age(db_path):
    store = _gauge_store(db_path, [1_000_000.0])

    assert await store.inbox_gauge() == {
        "depth": 0,
        "age": "empty",
        "oldest_received_at": None,
        "oldest_age_seconds": None,
    }


@pytest.mark.asyncio
async def test_inbox_gauge_counts_and_ages_only_deliverable_rows(db_path):
    base = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    store = _gauge_store(db_path, [(base + timedelta(minutes=10)).timestamp()])
    acked, poisoned, oldest, newest = (
        _from(sender, sender) for sender in ("acked", "poisoned", "oldest", "newest")
    )
    for minutes, message in enumerate((acked, poisoned, oldest, newest)):
        assert await store.store(
            message, source_topic=INBOX, received_at=base + timedelta(minutes=minutes),
        ) is True
    assert await store.ack([acked.id]) == 1
    await _set_inbox_column(db_path, poisoned.id, "from_agent", "INVALID!")
    assert [row["id"] for row in await store.read()] == [oldest.id, newest.id]

    assert await store.inbox_gauge() == {
        "depth": 2,
        "age": "known",
        "oldest_received_at": (base + timedelta(minutes=2)).isoformat(),
        "oldest_age_seconds": 480.0,
    }


@pytest.mark.asyncio
async def test_inbox_gauge_counts_an_unread_bad_row_and_never_quarantines(db_path):
    received = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    store = _gauge_store(db_path, [(received + timedelta(minutes=5)).timestamp()])
    message = _from("wren", "poisoned")
    await store.store(message, source_topic=INBOX, received_at=received)
    await _set_inbox_column(db_path, message.id, "from_agent", "INVALID!")

    gauge = await store.inbox_gauge()

    assert (gauge["depth"], gauge["age"], gauge["oldest_age_seconds"]) == (1, "known", 300.0)
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT COUNT(*) FROM inbox_message_quarantine") as cursor:
            assert (await cursor.fetchone())[0] == 0
    assert await store.read() == []
    assert (await store.inbox_gauge())["depth"] == 0


@pytest.mark.parametrize(
    "received_at",
    ["not-a-timestamp", "2026-12-20T11:00:00", "2026-12-20T12:30:00+00:00"],
    ids=["unparseable", "naive", "after-now"],
)
@pytest.mark.asyncio
async def test_inbox_gauge_keeps_depth_but_not_age_when_the_oldest_is_unknown(
    db_path, received_at,
):
    base = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    store = _gauge_store(db_path, [(base + timedelta(minutes=10)).timestamp()])
    first, second = _from("wren", "first"), _from("robin", "second")
    await store.store(first, source_topic=INBOX, received_at=base)
    await store.store(second, source_topic=INBOX, received_at=base + timedelta(minutes=1))
    await _set_inbox_column(db_path, first.id, "received_at", received_at)

    assert await store.inbox_gauge() == {
        "depth": 2,
        "age": "unknown",
        "oldest_received_at": None,
        "oldest_age_seconds": None,
    }


@pytest.mark.asyncio
async def test_inbox_gauge_orders_receipt_times_by_instant_not_text(db_path):
    pacific = timezone(timedelta(hours=-8))
    store = _gauge_store(
        db_path, [datetime(2026, 12, 20, 19, 0, tzinfo=timezone.utc).timestamp()],
    )
    # As text, 10:00-08:00 (18:00 UTC) sorts before 17:00+00:00.
    later, earlier = _from("wren", "later"), _from("robin", "earlier")
    await store.store(
        later, source_topic=INBOX, received_at=datetime(2026, 12, 20, 10, 0, tzinfo=pacific),
    )
    await store.store(
        earlier, source_topic=INBOX,
        received_at=datetime(2026, 12, 20, 17, 0, tzinfo=timezone.utc),
    )

    gauge = await store.inbox_gauge()

    assert gauge["oldest_received_at"] == "2026-12-20T17:00:00+00:00"
    assert gauge["oldest_age_seconds"] == 7200.0


@pytest.mark.asyncio
async def test_read_only_inbox_gauge_matches_the_store_and_writes_nothing(db_path):
    received = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    now = [(received + timedelta(minutes=5)).timestamp()]
    store = _gauge_store(db_path, now)
    await store.store(_from("wren", "one"), source_topic=INBOX, received_at=received)
    expected = await store.inbox_gauge()
    before = Path(db_path).read_bytes()

    assert await read_only_inbox_gauge(db_path, clock=lambda: now[0]) == expected
    assert Path(db_path).read_bytes() == before


@pytest.mark.asyncio
async def test_read_only_inbox_gauge_refuses_rather_than_migrates_an_old_schema(db_path):
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "CREATE TABLE swarmbus_schema (component TEXT PRIMARY KEY, version INTEGER NOT NULL)"
        )
        await db.execute("INSERT INTO swarmbus_schema VALUES ('inbox', 1)")
        await db.execute(
            """CREATE TABLE inbox_messages (
                id TEXT PRIMARY KEY, received_at TEXT NOT NULL, acknowledged_at TEXT
            )"""
        )
        await db.commit()

    with pytest.raises(aiosqlite.Error, match="inbox_message_quarantine"):
        await read_only_inbox_gauge(db_path)

    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            "SELECT version FROM swarmbus_schema WHERE component = 'inbox'"
        ) as cursor:
            assert (await cursor.fetchone())[0] == 1
        async with db.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'inbox_message_quarantine'"
        ) as cursor:
            assert await cursor.fetchone() is None
