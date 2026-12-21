from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import stat
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator, Callable, Literal, Optional

import aiosqlite
from pydantic import BaseModel, Field, ValidationError

from .handlers.base import BaseHandler
from .message import (
    DEFAULT_HOP_LIMIT,
    DEFAULT_RATE_COOLDOWN,
    DEFAULT_RATE_LIMIT,
    RATE_WINDOW,
    AgentMessage,
    _compact_json_bytes,
    sanitize_field,
)
from .topics import BROADCAST_TOPIC, DEFAULT_TOPICS, TopicMap

logger = logging.getLogger(__name__)

_SQLITE_MAX_INTEGER = 2**63 - 1
_MAX_PENDING_TRIPS = 256


def state_db_path(
    state_dir: str | Path,
    agent_id: str,
    topics: TopicMap = DEFAULT_TOPICS,
) -> Path:
    """Path of one agent's SQLite state db (inbox, holds, admitted ids).

    Named for the agent scope rather than the agent id alone: the same id
    under two roots is two agents on one broker, and one file would merge
    their inboxes, holds and rate-limit state.
    """
    return Path(state_dir).expanduser() / f"{topics.agent_scope(agent_id)}.sqlite3"


@dataclass(frozen=True)
class TripEvent:
    """One sender newly tripped by this store (not a message held after it)."""

    sender: str
    kind: str              # "hop-limit" (hop_trips row) or "rate-limit" (rate_holds row)
    message_id: str        # the message that tripped it
    hops: int
    origin: str | None
    source_topic: str
    tripped_at: str        # ISO 8601: hop_trips.tripped_at, or rate_holds.held_at
    until: str | None = None   # rate-limit: held_until as ISO UTC; hop-limit: None (a person resets it)

_CREATE_ARCHIVE_TABLE = """
CREATE TABLE IF NOT EXISTS messages (
    id          TEXT PRIMARY KEY,
    from_agent  TEXT NOT NULL,
    to_agent    TEXT NOT NULL,
    ts          TEXT NOT NULL,
    subject     TEXT NOT NULL,
    body        TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'text/plain',
    priority    TEXT NOT NULL DEFAULT 'normal',
    reply_to    TEXT,
    direction   TEXT NOT NULL DEFAULT 'received',
    error       TEXT
)
"""

_CREATE_INBOX_TABLE = """
CREATE TABLE IF NOT EXISTS inbox_messages (
    id              TEXT PRIMARY KEY,
    from_agent      TEXT NOT NULL,
    to_agent        TEXT NOT NULL,
    ts              TEXT NOT NULL,
    subject         TEXT NOT NULL,
    body            TEXT NOT NULL,
    content_type    TEXT NOT NULL DEFAULT 'text/plain',
    priority        TEXT NOT NULL DEFAULT 'normal',
    reply_to        TEXT,
    envelope        TEXT,
    received_at     TEXT NOT NULL,
    source_topic    TEXT NOT NULL,
    acknowledged_at TEXT,
    sender_lifecycle_observed TEXT NOT NULL DEFAULT 'unknown',
    sender_online_observed INTEGER,
    sender_registry_observed_at TEXT,
    sender_started_at_observed TEXT,
    sender_capabilities_observed TEXT NOT NULL DEFAULT '[]'
)
"""

_CREATE_SCHEMA_TABLE = """
CREATE TABLE IF NOT EXISTS swarmbus_schema (
    component TEXT PRIMARY KEY,
    version   INTEGER NOT NULL
)
"""

_CREATE_QUARANTINE_TABLE = """
CREATE TABLE IF NOT EXISTS inbox_message_quarantine (
    message_id     TEXT PRIMARY KEY REFERENCES inbox_messages(id),
    quarantined_at TEXT NOT NULL,
    error          TEXT NOT NULL
)
"""

_CREATE_CONFLICTS_TABLE = """
CREATE TABLE IF NOT EXISTS inbox_message_conflicts (
    message_id   TEXT NOT NULL,       -- the id already bound to another envelope
    from_agent   TEXT NOT NULL,
    source_topic TEXT NOT NULL,
    recorded_at  TEXT NOT NULL,
    envelope     TEXT NOT NULL        -- msg.to_json() of the rejected message
)
"""

_CREATE_HELD_TABLE = """
CREATE TABLE IF NOT EXISTS held_messages (
    id           TEXT PRIMARY KEY,
    from_agent   TEXT NOT NULL,
    hops         INTEGER NOT NULL,
    reason       TEXT NOT NULL,      -- 'hop-limit' | 'sender-tripped' | 'rate-limit'
    source_topic TEXT NOT NULL,
    held_at      TEXT NOT NULL,
    envelope     TEXT NOT NULL,      -- msg.to_json(), or a stub without the body
    stub         INTEGER NOT NULL DEFAULT 0
)
"""

_CREATE_TRIPS_TABLE = """
CREATE TABLE IF NOT EXISTS hop_trips (
    sender     TEXT PRIMARY KEY,
    tripped_at TEXT NOT NULL,
    message_id TEXT NOT NULL         -- the message that tripped it
)
"""

_CREATE_ADMITTED_TABLE = """
CREATE TABLE IF NOT EXISTS admitted_messages (
    id         TEXT PRIMARY KEY,
    from_agent TEXT NOT NULL,
    hops       INTEGER NOT NULL,
    origin     TEXT,
    seen_at    TEXT NOT NULL,
    envelope_sha256 TEXT             -- NULL only on rows migrated from v1
)
"""

_CREATE_RATE_BUCKETS_TABLE = """
CREATE TABLE IF NOT EXISTS rate_buckets (
    sender       TEXT NOT NULL,
    source_topic TEXT NOT NULL,     -- one bucket per (sender, topic it arrived on)
    tokens       REAL NOT NULL,
    updated_at   REAL NOT NULL,     -- epoch seconds from self._clock()
    PRIMARY KEY (sender, source_topic)
)
"""

_CREATE_RATE_HOLDS_TABLE = """
CREATE TABLE IF NOT EXISTS rate_holds (
    sender      TEXT PRIMARY KEY,
    held_until  REAL NOT NULL,      -- epoch seconds
    held_at     TEXT NOT NULL,      -- ISO UTC
    message_id  TEXT NOT NULL       -- the message that went over
)
"""

_INBOX_MESSAGE_COLUMNS = """
id, from_agent, to_agent, ts, subject, body, content_type, priority, reply_to
"""

_SENDER_PROVENANCE_COLUMNS = """
sender_lifecycle_observed, sender_online_observed,
sender_registry_observed_at, sender_started_at_observed,
sender_capabilities_observed
"""


def _parse_receipt_time(value: object) -> datetime | None:
    """An inbox row's received_at as aware UTC, or None when it cannot be trusted."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


async def _scan_inbox_gauge(db: aiosqlite.Connection, now: datetime) -> dict:
    """Depth and oldest receipt time of the deliverable inbox rows on `db`.

    One statement, so depth and age describe one snapshot, streamed so
    memory stays flat as depth grows. A row the reader would quarantine on
    decode still counts until it is read. Age is ``unknown`` when any
    deliverable row's receipt time is unparseable, naive or later than now:
    that row could be the oldest, and no age is better than a wrong or
    negative one.
    """
    depth = 0
    oldest: datetime | None = None
    established = True
    async with db.execute(
        """SELECT received_at FROM inbox_messages
           WHERE acknowledged_at IS NULL
             AND NOT EXISTS (
                 SELECT 1
                 FROM inbox_message_quarantine
                 WHERE message_id = inbox_messages.id
             )"""
    ) as cursor:
        async for (received_at,) in cursor:
            depth += 1
            received = _parse_receipt_time(received_at)
            if received is None or received > now:
                established = False
            elif oldest is None or received < oldest:
                oldest = received
    if depth == 0:
        age = "empty"
    elif established:
        age = "known"
    else:
        age = "unknown"
    known = age == "known"
    return {
        "depth": depth,
        "age": age,
        "oldest_received_at": oldest.isoformat() if known else None,
        "oldest_age_seconds": (now - oldest).total_seconds() if known else None,
    }


async def read_only_inbox_gauge(
    db_path: str | Path,
    *,
    clock: Callable[[], float] = time.time,
) -> dict:
    """``SQLiteMessageStore.inbox_gauge`` of an existing state db, opened read-only.

    No schema setup, migration, WAL switch or prune, so a reader that must
    not write a runtime's state can still look at it. A db this version
    cannot read raises ``sqlite3.Error`` instead of being upgraded.
    """
    uri = f"{Path(db_path).expanduser().absolute().as_uri()}?mode=ro"
    async with aiosqlite.connect(uri, uri=True) as db:
        return await _scan_inbox_gauge(
            db, datetime.fromtimestamp(clock(), timezone.utc)
        )


_INBOX_V1_TO_V2 = (
    """ALTER TABLE inbox_messages
       ADD COLUMN sender_lifecycle_observed TEXT NOT NULL DEFAULT 'unknown'""",
    """ALTER TABLE inbox_messages
       ADD COLUMN sender_online_observed INTEGER""",
    """ALTER TABLE inbox_messages
       ADD COLUMN sender_registry_observed_at TEXT""",
    """ALTER TABLE inbox_messages
       ADD COLUMN sender_started_at_observed TEXT""",
    """ALTER TABLE inbox_messages
       ADD COLUMN sender_capabilities_observed TEXT NOT NULL DEFAULT '[]'""",
)

_INBOX_V2_TO_V3 = (
    """ALTER TABLE inbox_messages ADD COLUMN envelope TEXT""",
)


class SenderStateObserved(BaseModel):
    lifecycle: Literal["named", "transient", "unknown"] = "unknown"
    online: bool | None = None
    observed_at: datetime | None = None
    started_at: datetime | None = None
    capabilities: list[str] = Field(default_factory=list)


class MessageConflictError(RuntimeError):
    """A stable message ID was reused for a different envelope."""


class SQLiteMessageStore:
    """Durable inbound message store for the managed MCP runtime."""

    SCHEMA_COMPONENT = "inbox"
    SCHEMA_VERSION = 3
    HOLDS_SCHEMA_COMPONENT = "holds"
    HOLDS_SCHEMA_VERSION = 2
    _MANAGED_DIRECTORY_MODE = 0o700
    _MANAGED_DATABASE_MODE = 0o600
    _BUSY_TIMEOUT_SECONDS = 30.0

    ADMITTED_RETENTION_DAYS = 30
    PRUNE_EVERY_ADMISSIONS = 1000
    HELD_FULL_ENVELOPES_PER_SENDER = 50
    HELD_MAX_ROWS = 10_000
    CONFLICTS_MAX_ROWS = 200
    STUB_SUBJECT_CHARS = 200
    _STUB_KEYS = (
        "id", "from", "to", "ts", "subject", "hops", "origin", "in_reply_to",
    )

    def __init__(
        self,
        db_path: str | Path,
        *,
        managed: bool = True,
        hop_limit: int = DEFAULT_HOP_LIMIT,
        rate_limit: int = DEFAULT_RATE_LIMIT,
        rate_cooldown: float = DEFAULT_RATE_COOLDOWN,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if hop_limit < 0:
            raise ValueError("hop_limit must not be negative")
        if rate_limit < 0:
            raise ValueError("rate_limit must not be negative")
        if rate_cooldown < 0:
            raise ValueError("rate_cooldown must not be negative")
        self.hop_limit = hop_limit
        self.rate_limit = rate_limit
        self.rate_cooldown = rate_cooldown
        self._clock = clock
        self.db_path = Path(db_path).expanduser()
        self._managed = managed
        self._open_lock = asyncio.Lock()
        self._inbox_lock = asyncio.Lock()
        self._opened = False
        self._admissions_since_prune = 0
        self._new_trips: deque[TripEvent] = deque(maxlen=_MAX_PENDING_TRIPS)

    @contextlib.asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(
            self.db_path, timeout=self._BUSY_TIMEOUT_SECONDS
        ) as db:
            await db.execute("PRAGMA synchronous=FULL")
            yield db

    @staticmethod
    def _require_mode(path: Path, expected: int, label: str) -> None:
        if path.is_symlink():
            raise PermissionError(f"managed {label} must not be a symlink: {path}")
        path_stat = path.stat()
        if label == "directory" and not stat.S_ISDIR(path_stat.st_mode):
            raise PermissionError(f"managed state directory is not a directory: {path}")
        if label == "database" and not stat.S_ISREG(path_stat.st_mode):
            raise PermissionError(f"managed database is not a regular file: {path}")
        actual = stat.S_IMODE(path_stat.st_mode)
        if actual != expected:
            raise PermissionError(
                f"managed {label} {path} has mode {oct(actual)}; "
                f"required {oct(expected)}"
            )

    def _prepare_path(self) -> None:
        parent = self.db_path.parent
        if not self._managed:
            parent.mkdir(parents=True, exist_ok=True)
            return

        # Two daemons can start at once on a fresh host, so creation must not be
        # a check-then-create: whoever loses the mkdir leaves the winner's
        # directory (or one that already existed) exactly as it is, and the mode
        # check below still runs on it.
        try:
            parent.mkdir(mode=self._MANAGED_DIRECTORY_MODE, parents=True)
        except FileExistsError:
            pass
        else:
            # The umask may have narrowed the mode mkdir was given.
            os.chmod(parent, self._MANAGED_DIRECTORY_MODE)
        self._require_mode(parent, self._MANAGED_DIRECTORY_MODE, "directory")

        if self.db_path.exists() or self.db_path.is_symlink():
            self._require_mode(
                self.db_path,
                self._MANAGED_DATABASE_MODE,
                "database",
            )
            return

        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(self.db_path, flags, self._MANAGED_DATABASE_MODE)
        except FileExistsError:
            self._require_mode(
                self.db_path,
                self._MANAGED_DATABASE_MODE,
                "database",
            )
        else:
            try:
                os.fchmod(fd, self._MANAGED_DATABASE_MODE)
            finally:
                os.close(fd)

    async def open(self) -> None:
        async with self._open_lock:
            if self._opened:
                return
            self._prepare_path()
            self._admissions_since_prune = 0
            async with self._connect() as db:
                # The journal mode cannot change inside a transaction.
                async with db.execute("PRAGMA journal_mode=WAL") as cursor:
                    mode_row = await cursor.fetchone()
                mode = str(mode_row[0]).lower() if mode_row else ""
                if mode != "wal":
                    logger.warning(
                        "state db %s did not switch to WAL mode (journal mode "
                        "is %r); readers may block the listener",
                        self.db_path,
                        mode,
                    )
                await db.execute("BEGIN IMMEDIATE")
                committed = False
                try:
                    await db.execute(_CREATE_SCHEMA_TABLE)
                    async with db.execute(
                        """SELECT version FROM swarmbus_schema
                           WHERE component = ?""",
                        (self.SCHEMA_COMPONENT,),
                    ) as cursor:
                        row = await cursor.fetchone()
                    schema_version = row[0] if row is not None else None
                    if (
                        schema_version is not None
                        and schema_version > self.SCHEMA_VERSION
                    ):
                        raise RuntimeError(
                            f"{self.SCHEMA_COMPONENT} schema {schema_version} "
                            f"is newer than supported version "
                            f"{self.SCHEMA_VERSION}"
                        )

                    await db.execute(_CREATE_INBOX_TABLE)
                    await db.execute(_CREATE_QUARANTINE_TABLE)
                    await db.execute(_CREATE_CONFLICTS_TABLE)
                    async with db.execute(
                        """SELECT 1 FROM sqlite_master
                           WHERE type = 'index'
                             AND name = 'inbox_message_conflicts_once'"""
                    ) as cursor:
                        has_conflict_key = await cursor.fetchone() is not None
                    if not has_conflict_key:
                        await db.execute(
                            """DELETE FROM inbox_message_conflicts
                               WHERE rowid NOT IN (
                                   SELECT MIN(rowid)
                                   FROM inbox_message_conflicts
                                   GROUP BY message_id, envelope
                               )"""
                        )
                        await db.execute(
                            """CREATE UNIQUE INDEX inbox_message_conflicts_once
                               ON inbox_message_conflicts(message_id, envelope)"""
                        )
                    await self._cap_conflicts(db)

                    async with db.execute(
                        """SELECT version FROM swarmbus_schema
                           WHERE component = ?""",
                        (self.HOLDS_SCHEMA_COMPONENT,),
                    ) as cursor:
                        holds_row = await cursor.fetchone()
                    holds_version = holds_row[0] if holds_row is not None else None
                    if (
                        holds_version is not None
                        and holds_version > self.HOLDS_SCHEMA_VERSION
                    ):
                        raise RuntimeError(
                            f"holds schema {holds_version} is newer than "
                            f"supported version {self.HOLDS_SCHEMA_VERSION}"
                        )
                    await db.execute(_CREATE_HELD_TABLE)
                    await db.execute(_CREATE_TRIPS_TABLE)
                    await db.execute(_CREATE_ADMITTED_TABLE)
                    await db.execute(_CREATE_RATE_BUCKETS_TABLE)
                    await db.execute(_CREATE_RATE_HOLDS_TABLE)
                    if holds_version == 1:
                        await self._migrate_holds_v1(db)
                    await db.execute(
                        """CREATE INDEX IF NOT EXISTS admitted_messages_seen_at
                           ON admitted_messages(seen_at)"""
                    )
                    await db.execute(
                        """CREATE INDEX IF NOT EXISTS held_messages_sender
                           ON held_messages(from_agent, stub)"""
                    )
                    await self._prune_admitted(db)
                    if holds_version is None:
                        await db.execute(
                            """INSERT INTO swarmbus_schema
                               (component, version) VALUES (?, ?)""",
                            (
                                self.HOLDS_SCHEMA_COMPONENT,
                                self.HOLDS_SCHEMA_VERSION,
                            ),
                        )
                    elif holds_version == 1:
                        await db.execute(
                            """UPDATE swarmbus_schema SET version = ?
                               WHERE component = ?""",
                            (
                                self.HOLDS_SCHEMA_VERSION,
                                self.HOLDS_SCHEMA_COMPONENT,
                            ),
                        )
                    if schema_version == 1:
                        for statement in _INBOX_V1_TO_V2:
                            await db.execute(statement)
                    if schema_version in {1, 2}:
                        for statement in _INBOX_V2_TO_V3:
                            await db.execute(statement)
                        await db.execute(
                            """UPDATE swarmbus_schema
                               SET version = ?
                               WHERE component = ?""",
                            (
                                self.SCHEMA_VERSION,
                                self.SCHEMA_COMPONENT,
                            ),
                        )
                    elif schema_version is None:
                        await db.execute(
                            """INSERT INTO swarmbus_schema
                               (component, version) VALUES (?, ?)""",
                            (
                                self.SCHEMA_COMPONENT,
                                self.SCHEMA_VERSION,
                            ),
                        )
                    await db.commit()
                    committed = True
                finally:
                    if not committed:
                        await db.rollback()
            self._opened = True

    @staticmethod
    async def _columns(db: aiosqlite.Connection, table: str) -> set[str]:
        async with db.execute(f"PRAGMA table_info({table})") as cursor:
            return {r[1] for r in await cursor.fetchall()}

    async def _migrate_holds_v1(self, db: aiosqlite.Connection) -> None:
        if "envelope_sha256" not in await self._columns(db, "admitted_messages"):
            await db.execute(
                "ALTER TABLE admitted_messages ADD COLUMN envelope_sha256 TEXT"
            )
        if "stub" not in await self._columns(db, "held_messages"):
            await db.execute(
                "ALTER TABLE held_messages "
                "ADD COLUMN stub INTEGER NOT NULL DEFAULT 0"
            )

    async def _prune_admitted(self, db: aiosqlite.Connection) -> None:
        cutoff = (
            datetime.fromtimestamp(self._clock(), timezone.utc)
            - timedelta(days=self.ADMITTED_RETENTION_DAYS)
        ).isoformat()
        await db.execute(
            "DELETE FROM admitted_messages WHERE seen_at < ?", (cutoff,)
        )

    async def _cap_conflicts(self, db: aiosqlite.Connection) -> None:
        await db.execute(
            """DELETE FROM inbox_message_conflicts
               WHERE rowid NOT IN (
                   SELECT rowid FROM inbox_message_conflicts
                   ORDER BY recorded_at DESC, rowid DESC
                   LIMIT ?
               )""",
            (self.CONFLICTS_MAX_ROWS,),
        )

    async def _cap_held(self, db: aiosqlite.Connection) -> None:
        """Drop the oldest unprotected held rows past HELD_MAX_ROWS.

        A row is protected when it is the message that tripped a sender.
        """
        async with db.execute(
            """SELECT COUNT(*) FROM held_messages
               WHERE id NOT IN (SELECT message_id FROM hop_trips)"""
        ) as cursor:
            unprotected = (await cursor.fetchone())[0]
        excess = unprotected - self.HELD_MAX_ROWS
        if excess > 0:
            await db.execute(
                """DELETE FROM held_messages WHERE rowid IN (
                       SELECT rowid FROM held_messages
                       WHERE id NOT IN (SELECT message_id FROM hop_trips)
                       ORDER BY held_at, rowid
                       LIMIT ?
                   )""",
                (excess,),
            )

    async def close(self) -> None:
        self._opened = False

    async def _ensure_open(self) -> None:
        if not self._opened:
            await self.open()

    async def _admit_in(
        self,
        db: aiosqlite.Connection,
        msg: AgentMessage,
        *,
        source_topic: str,
        trips: list[TripEvent],
    ) -> bool:
        """Decide admission on a connection whose transaction is already open."""
        now_ts = self._clock()
        now = datetime.fromtimestamp(now_ts, timezone.utc).isoformat()
        broadcast = source_topic == BROADCAST_TOPIC
        hops = min(msg.hops, _SQLITE_MAX_INTEGER)
        sha = hashlib.sha256(msg.to_json().encode("utf-8")).hexdigest()

        self._admissions_since_prune += 1
        if self._admissions_since_prune >= self.PRUNE_EVERY_ADMISSIONS:
            await self._prune_admitted(db)
            self._admissions_since_prune = 0

        async with db.execute(
            "SELECT 1 FROM held_messages WHERE id = ?", (msg.id,)
        ) as cursor:
            if await cursor.fetchone() is not None:
                return False

        async with db.execute(
            "SELECT 1 FROM hop_trips WHERE sender = ?", (msg.from_agent,)
        ) as cursor:
            tripped = await cursor.fetchone() is not None
        if tripped:
            await self._hold_sender_message(
                db,
                msg,
                reason="sender-tripped",
                hops=hops,
                source_topic=source_topic,
                now=now,
            )
            await self._cap_held(db)
            logger.debug(
                "holding message %s from tripped sender %s",
                sanitize_field(msg.id),
                sanitize_field(msg.from_agent),
            )
            return False

        async with db.execute(
            """SELECT from_agent, hops, envelope_sha256
               FROM admitted_messages WHERE id = ?""",
            (msg.id,),
        ) as cursor:
            admitted_row = await cursor.fetchone()
        if admitted_row is not None:
            stored_from, stored_hops, stored_sha = admitted_row
            if stored_sha is None:
                # Migrated from holds v1: no hash, so compare what was kept.
                redelivery = stored_from == msg.from_agent and stored_hops == hops
            else:
                redelivery = stored_sha == sha
            if redelivery:
                return True
            if await self._record_conflict_in(
                db, msg, source_topic=source_topic, now=now
            ):
                logger.warning(
                    "discarding message %s from %s: its id is already bound "
                    "to a different envelope; recorded in "
                    "inbox_message_conflicts",
                    sanitize_field(msg.id),
                    sanitize_field(msg.from_agent),
                )
            return False

        if msg.hops > self.hop_limit and broadcast:
            await self._hold_sender_message(
                db,
                msg,
                reason="hop-limit",
                hops=hops,
                source_topic=source_topic,
                now=now,
            )
            await self._cap_held(db)
            logger.warning(
                "holding broadcast %s from %s: hops=%s is past the hop "
                "limit %s; a broadcast never trips its sender",
                sanitize_field(msg.id),
                sanitize_field(msg.from_agent),
                msg.hops,
                self.hop_limit,
            )
            return False

        if msg.hops > self.hop_limit:
            await db.execute(
                """INSERT INTO held_messages
                   (id, from_agent, hops, reason, source_topic, held_at,
                    envelope, stub)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 0)""",
                (
                    msg.id,
                    msg.from_agent,
                    hops,
                    "hop-limit",
                    source_topic,
                    now,
                    msg.to_json(),
                ),
            )
            await db.execute(
                """INSERT INTO hop_trips (sender, tripped_at, message_id)
                   VALUES (?, ?, ?)""",
                (msg.from_agent, now, msg.id),
            )
            trips.append(
                TripEvent(
                    sender=msg.from_agent,
                    kind="hop-limit",
                    message_id=msg.id,
                    hops=msg.hops,
                    origin=msg.origin,
                    source_topic=source_topic,
                    tripped_at=now,
                )
            )
            await self._cap_held(db)
            sender =sanitize_field(msg.from_agent)
            logger.error(
                "hop limit %s exceeded: holding message %s from %s "
                "(hops=%s, origin=%s); every message from %s is held until "
                "a person runs: swarmbus held --agent-id <this agent> "
                "--reset %s",
                self.hop_limit,
                sanitize_field(msg.id),
                sender,
                msg.hops,
                sanitize_field(msg.origin),
                sender,
                sender,
            )
            return False

        if self.rate_limit > 0:
            async with db.execute(
                "SELECT held_until FROM rate_holds WHERE sender = ?",
                (msg.from_agent,),
            ) as cursor:
                hold_row = await cursor.fetchone()
            if hold_row is not None:
                held_until = hold_row[0]
                if now_ts < held_until:
                    if held_until - now_ts > self.rate_cooldown:
                        # The clock jumped back: never hold past one cool-down.
                        await db.execute(
                            "UPDATE rate_holds SET held_until = ? "
                            "WHERE sender = ?",
                            (now_ts + self.rate_cooldown, msg.from_agent),
                        )
                    await self._hold_sender_message(
                        db,
                        msg,
                        reason="rate-limit",
                        hops=hops,
                        source_topic=source_topic,
                        now=now,
                    )
                    await self._cap_held(db)
                    logger.debug(
                        "holding message %s from cooling sender %s",
                        sanitize_field(msg.id),
                        sanitize_field(msg.from_agent),
                    )
                    return False
                await db.execute(
                    "DELETE FROM rate_holds WHERE sender = ?",
                    (msg.from_agent,),
                )
                await db.execute(
                    "DELETE FROM rate_buckets WHERE sender = ?",
                    (msg.from_agent,),
                )

            async with db.execute(
                """SELECT tokens, updated_at FROM rate_buckets
                   WHERE sender = ? AND source_topic = ?""",
                (msg.from_agent, source_topic),
            ) as cursor:
                bucket_row = await cursor.fetchone()
            tokens, updated_at = (
                (float(self.rate_limit), now_ts)
                if bucket_row is None
                else (bucket_row[0], bucket_row[1])
            )
            elapsed = max(0.0, now_ts - updated_at)
            tokens = min(
                float(self.rate_limit),
                tokens + elapsed * self.rate_limit / RATE_WINDOW,
            )
            admit = tokens >= 1 - 1e-9
            if admit:
                tokens -= 1
            await db.execute(
                """INSERT INTO rate_buckets
                   (sender, source_topic, tokens, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(sender, source_topic) DO UPDATE SET
                       tokens = excluded.tokens,
                       updated_at = excluded.updated_at""",
                (msg.from_agent, source_topic, tokens, now_ts),
            )
            if not admit:
                await self._hold_sender_message(
                    db,
                    msg,
                    reason="rate-limit",
                    hops=hops,
                    source_topic=source_topic,
                    now=now,
                )
                await self._cap_held(db)
                if broadcast or self.rate_cooldown <= 0:
                    logger.debug(
                        "holding message %s from %s: over the rate limit",
                        sanitize_field(msg.id),
                        sanitize_field(msg.from_agent),
                    )
                    return False
                held_until = now_ts + self.rate_cooldown
                await db.execute(
                    """INSERT OR REPLACE INTO rate_holds
                       (sender, held_until, held_at, message_id)
                       VALUES (?, ?, ?, ?)""",
                    (msg.from_agent, held_until, now, msg.id),
                )
                trips.append(
                    TripEvent(
                        sender=msg.from_agent,
                        kind="rate-limit",
                        message_id=msg.id,
                        hops=msg.hops,
                        origin=msg.origin,
                        source_topic=source_topic,
                        tripped_at=now,
                        until=datetime.fromtimestamp(
                            held_until, timezone.utc
                        ).isoformat(),
                    )
                )
                sender = sanitize_field(msg.from_agent)
                logger.warning(
                    "rate limit %s per %ss exceeded by %s: holding message "
                    "%s and every message from %s until %s; they are "
                    "admitted again on their own after that",
                    self.rate_limit,
                    f"{RATE_WINDOW:g}",
                    sender,
                    sanitize_field(msg.id),
                    sender,
                    datetime.fromtimestamp(held_until, timezone.utc).isoformat(),
                )
                return False

        await db.execute(
            """INSERT INTO admitted_messages
               (id, from_agent, hops, origin, seen_at, envelope_sha256)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (msg.id, msg.from_agent, hops, msg.origin, now, sha),
        )
        return True

    async def _hold_sender_message(
        self,
        db: aiosqlite.Connection,
        msg: AgentMessage,
        *,
        reason: str,
        hops: int,
        source_topic: str,
        now: str,
    ) -> None:
        async with db.execute(
            """SELECT COUNT(*) FROM held_messages
               WHERE from_agent = ? AND reason = ?
                 AND stub = 0""",
            (msg.from_agent, reason),
        ) as cursor:
            full = (await cursor.fetchone())[0]
        if full < self.HELD_FULL_ENVELOPES_PER_SENDER:
            stub = 0
            envelope = msg.to_json()
        else:
            stub = 1
            data = json.loads(msg.to_json())
            kept = {k: data[k] for k in self._STUB_KEYS if k in data}
            kept["subject"] = str(kept.get("subject", ""))[
                : self.STUB_SUBJECT_CHARS
            ]
            kept["stub"] = True
            envelope = json.dumps(kept)
        await db.execute(
            """INSERT INTO held_messages
               (id, from_agent, hops, reason, source_topic, held_at,
                envelope, stub)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                msg.id,
                msg.from_agent,
                hops,
                reason,
                source_topic,
                now,
                envelope,
                stub,
            ),
        )

    async def _record_conflict_in(
        self,
        db: aiosqlite.Connection,
        msg: AgentMessage,
        *,
        source_topic: str,
        now: str,
    ) -> bool:
        """Record a rejected envelope once; return whether a row was added."""
        cursor = await db.execute(
            """INSERT OR IGNORE INTO inbox_message_conflicts
               (message_id, from_agent, source_topic, recorded_at, envelope)
               VALUES (?, ?, ?, ?, ?)""",
            (msg.id, msg.from_agent, source_topic, now, msg.to_json()),
        )
        inserted = cursor.rowcount == 1
        if inserted:
            await self._cap_conflicts(db)
        return inserted

    async def admit(self, msg: AgentMessage, *, source_topic: str) -> bool:
        """Record a message and return whether it may be delivered."""
        await self._ensure_open()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            committed = False
            trips: list[TripEvent] = []
            try:
                admitted = await self._admit_in(
                    db, msg, source_topic=source_topic, trips=trips
                )
                await db.commit()
                committed = True
            finally:
                if not committed:
                    await db.rollback()
        self._new_trips.extend(trips)
        return admitted

    def pop_trips(self) -> list[TripEvent]:
        """Return and forget the trips this instance committed since the last call."""
        trips = list(self._new_trips)
        self._new_trips.clear()
        return trips

    async def store(
        self,
        msg: AgentMessage,
        *,
        source_topic: str,
        received_at: datetime | None = None,
        sender_provenance: dict | None = None,
    ) -> bool:
        """Commit one inbound message, returning whether it was newly inserted."""
        await self._ensure_open()
        received = received_at or datetime.now(timezone.utc)
        observed = SenderStateObserved.model_validate(
            sender_provenance
            if sender_provenance is not None
            else {
                "lifecycle": "unknown",
                "online": None,
                "observed_at": received,
            }
        )
        legacy_envelope = (
            msg.id,
            msg.from_agent,
            msg.to,
            msg.ts.isoformat(),
            msg.subject,
            msg.body,
            msg.content_type,
            msg.priority,
            msg.reply_to,
        )
        serialized_envelope = msg.to_json()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            committed = False
            trips: list[TripEvent] = []
            try:
                async with db.execute(
                    f"""SELECT {_INBOX_MESSAGE_COLUMNS}, envelope
                        FROM inbox_messages
                        WHERE id = ?""",
                    (msg.id,),
                ) as existing_cursor:
                    existing = await existing_cursor.fetchone()
                if existing is not None:
                    stored_envelope = existing[-1]
                    same_envelope = (
                        json.loads(stored_envelope)
                        == json.loads(serialized_envelope)
                        if stored_envelope is not None
                        else tuple(existing[:-1]) == legacy_envelope
                    )
                    if not same_envelope:
                        raise MessageConflictError(
                            f"message ID {msg.id!r} is already bound to "
                            "a different envelope"
                        )
                    await db.commit()
                    committed = True
                    return False

                if not await self._admit_in(
                    db, msg, source_topic=source_topic, trips=trips
                ):
                    await db.commit()
                    committed = True
                    self._new_trips.extend(trips)
                    return False

                await db.execute(
                    """INSERT INTO inbox_messages
                       (id, from_agent, to_agent, ts, subject, body,
                        content_type, priority, reply_to, envelope, received_at,
                        source_topic, sender_lifecycle_observed,
                        sender_online_observed, sender_registry_observed_at,
                        sender_started_at_observed,
                        sender_capabilities_observed)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        *legacy_envelope,
                        serialized_envelope,
                        received.isoformat(),
                        source_topic,
                        observed.lifecycle,
                        (
                            None
                            if observed.online is None
                            else int(observed.online)
                        ),
                        (
                            observed.observed_at.isoformat()
                            if observed.observed_at
                            else None
                        ),
                        (
                            observed.started_at.isoformat()
                            if observed.started_at
                            else None
                        ),
                        json.dumps(observed.capabilities),
                    ),
                )
                await db.commit()
                committed = True
                self._new_trips.extend(trips)
                return True
            finally:
                if not committed:
                    await db.rollback()

    async def record_conflict(
        self,
        msg: AgentMessage,
        *,
        source_topic: str,
        recorded_at: datetime | None = None,
    ) -> bool:
        """Durably note a message whose id is already bound to another envelope.

        The stored envelope is untouched; the rejected one is kept in
        ``inbox_message_conflicts`` so a person can see who reused the id.
        Each id and envelope is kept once; returns whether a row was added.
        """
        await self._ensure_open()
        recorded = recorded_at or datetime.now(timezone.utc)
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            committed = False
            try:
                inserted = await self._record_conflict_in(
                    db,
                    msg,
                    source_topic=source_topic,
                    now=recorded.isoformat(),
                )
                await db.commit()
                committed = True
            finally:
                if not committed:
                    await db.rollback()
        return inserted

    async def list_conflicts(self, limit: int = 20) -> list[dict]:
        """Return the newest recorded id conflicts, newest first."""
        await self._ensure_open()
        async with self._connect() as db:
            async with db.execute(
                """SELECT message_id, from_agent, source_topic, recorded_at,
                          envelope
                   FROM inbox_message_conflicts
                   ORDER BY recorded_at DESC, rowid DESC
                   LIMIT ?""",
                (limit,),
            ) as cursor:
                return [
                    {
                        "id": r[0],
                        "from": r[1],
                        "source_topic": r[2],
                        "recorded_at": r[3],
                        "subject": json.loads(r[4]).get("subject"),
                    }
                    for r in await cursor.fetchall()
                ]

    async def list_holds(self, limit: int = 20) -> dict:
        """Report tripped and cooling senders and the newest held messages."""
        await self._ensure_open()
        async with self._connect() as db:
            async with db.execute(
                """SELECT sender, held_until, message_id
                   FROM rate_holds WHERE held_until > ?
                   ORDER BY held_until""",
                (self._clock(),),
            ) as cursor:
                cooling = [
                    {
                        "sender": r[0],
                        "until": datetime.fromtimestamp(
                            r[1], timezone.utc
                        ).isoformat(),
                        "message_id": r[2],
                    }
                    for r in await cursor.fetchall()
                ]
            async with db.execute(
                """SELECT sender, tripped_at, message_id
                   FROM hop_trips ORDER BY tripped_at"""
            ) as cursor:
                tripped = [
                    {"sender": r[0], "tripped_at": r[1], "message_id": r[2]}
                    for r in await cursor.fetchall()
                ]
            async with db.execute("SELECT COUNT(*) FROM held_messages") as cursor:
                held_count = (await cursor.fetchone())[0]
            async with db.execute(
                """SELECT id, from_agent, hops, reason, held_at, envelope
                   FROM held_messages
                   ORDER BY held_at DESC, rowid DESC
                   LIMIT ?""",
                (limit,),
            ) as cursor:
                held = [
                    {
                        "id": r[0],
                        "from": r[1],
                        "hops": r[2],
                        "reason": r[3],
                        "held_at": r[4],
                        "subject": json.loads(r[5]).get("subject"),
                    }
                    for r in await cursor.fetchall()
                ]
            async with db.execute(
                """SELECT from_agent, COUNT(*) FROM held_messages
                   GROUP BY from_agent
                   ORDER BY COUNT(*) DESC, from_agent ASC"""
            ) as cursor:
                held_by_sender = [
                    {"sender": r[0], "count": r[1]}
                    for r in await cursor.fetchall()
                ]
            async with db.execute(
                "SELECT COUNT(*) FROM admitted_messages"
            ) as cursor:
                admitted_count = (await cursor.fetchone())[0]
            async with db.execute(
                "SELECT COUNT(*) FROM inbox_message_conflicts"
            ) as cursor:
                conflict_count = (await cursor.fetchone())[0]
        return {
            "tripped": tripped,
            "cooling": cooling,
            "held_count": held_count,
            "held": held,
            "held_by_sender": held_by_sender,
            "admitted_count": admitted_count,
            "conflict_count": conflict_count,
        }

    async def channel_metrics(self, window: float = 900.0, limit: int = 10) -> dict:
        """Traffic this receiver admitted and held in the last `window` seconds."""
        if window <= 0:
            raise ValueError("window must be positive")
        if limit < 0:
            raise ValueError("limit must not be negative")
        await self._ensure_open()
        now_ts = self._clock()
        now = datetime.fromtimestamp(now_ts, timezone.utc).isoformat()
        cutoff = datetime.fromtimestamp(now_ts - window, timezone.utc).isoformat()
        async with self._connect() as db:
            async with db.execute(
                """SELECT COUNT(*), COUNT(DISTINCT from_agent), MAX(hops)
                   FROM admitted_messages WHERE seen_at >= ? AND seen_at <= ?""",
                (cutoff, now),
            ) as cursor:
                admitted, sender_count, max_hops = await cursor.fetchone()
            async with db.execute(
                """SELECT from_agent, COUNT(*), MAX(hops)
                   FROM admitted_messages WHERE seen_at >= ? AND seen_at <= ?
                   GROUP BY from_agent ORDER BY COUNT(*) DESC, from_agent ASC
                   LIMIT ?""",
                (cutoff, now, limit),
            ) as cursor:
                senders = [
                    {
                        "sender": r[0],
                        "admitted": r[1],
                        "per_minute": round(r[1] * 60 / window, 2),
                        "max_hops": r[2],
                    }
                    for r in await cursor.fetchall()
                ]
            async with db.execute(
                "SELECT COUNT(*) FROM admitted_messages WHERE seen_at > ?",
                (now,),
            ) as cursor:
                future_rows = (await cursor.fetchone())[0]
            async with db.execute(
                """SELECT reason, COUNT(*), MAX(hops)
                   FROM held_messages WHERE held_at >= ? AND held_at <= ?
                   GROUP BY reason ORDER BY reason""",
                (cutoff, now),
            ) as cursor:
                held_rows = await cursor.fetchall()
        return {
            "window_seconds": window,
            "since": cutoff,
            "admitted": admitted,
            "sender_count": sender_count,
            "max_hops": max_hops,
            "senders": senders,
            "held": {r[0]: r[1] for r in held_rows},
            "held_max_hops": max((r[2] for r in held_rows), default=None),
            "future_rows": future_rows,
        }

    async def lookup(self, message_id: str) -> dict | None:
        """Return from/hops/origin of an admitted or held message, if known."""
        await self._ensure_open()
        async with self._connect() as db:
            async with db.execute(
                """SELECT from_agent, hops, origin
                   FROM admitted_messages WHERE id = ?""",
                (message_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is not None:
                return {"from": row[0], "hops": row[1], "origin": row[2]}
            async with db.execute(
                """SELECT from_agent, hops, envelope
                   FROM held_messages WHERE id = ?""",
                (message_id,),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "from": row[0],
            "hops": row[1],
            "origin": json.loads(row[2]).get("origin"),
        }

    async def reset_trips(self, sender: str | None = None) -> int:
        """Clear one sender's trip and cool-down, or every one; held messages stay held."""
        await self._ensure_open()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            committed = False
            try:
                if sender is None:
                    cursor = await db.execute("DELETE FROM hop_trips")
                    removed = cursor.rowcount
                    cursor = await db.execute("DELETE FROM rate_holds")
                    removed += cursor.rowcount
                    await db.execute("DELETE FROM rate_buckets")
                else:
                    cursor = await db.execute(
                        "DELETE FROM hop_trips WHERE sender = ?", (sender,)
                    )
                    removed = cursor.rowcount
                    cursor = await db.execute(
                        "DELETE FROM rate_holds WHERE sender = ?", (sender,)
                    )
                    removed += cursor.rowcount
                    await db.execute(
                        "DELETE FROM rate_buckets WHERE sender = ?", (sender,)
                    )
                await db.commit()
                committed = True
            finally:
                if not committed:
                    await db.rollback()
        return removed

    @staticmethod
    def _deserialize_row(row: aiosqlite.Row) -> dict:
        if row["envelope"] is not None:
            message = AgentMessage.from_json(row["envelope"])
            envelope_projection = (
                message.id,
                message.from_agent,
                message.to,
                message.ts.isoformat(),
                message.subject,
                message.body,
                message.content_type,
                message.priority,
                message.reply_to,
            )
            stored_projection = (
                row["id"],
                row["from_agent"],
                row["to_agent"],
                row["ts"],
                row["subject"],
                row["body"],
                row["content_type"],
                row["priority"],
                row["reply_to"],
            )
            if envelope_projection != stored_projection:
                raise ValueError(
                    "inbox envelope does not match its indexed projection"
                )
        else:
            message = AgentMessage(
                id=row["id"],
                **{
                    "from": row["from_agent"],
                    "to": row["to_agent"],
                    "ts": row["ts"],
                    "subject": row["subject"],
                    "body": row["body"],
                    "content_type": row["content_type"],
                    "priority": row["priority"],
                    "reply_to": row["reply_to"],
                },
            )
        payload = message.model_dump(by_alias=True, mode="json")
        payload["untrusted"] = True
        sender_state = SenderStateObserved.model_validate(
            {
                "lifecycle": row["sender_lifecycle_observed"],
                "online": (
                    None
                    if row["sender_online_observed"] is None
                    else bool(row["sender_online_observed"])
                ),
                "observed_at": row["sender_registry_observed_at"],
                "started_at": row["sender_started_at_observed"],
                "capabilities": json.loads(
                    row["sender_capabilities_observed"] or "[]"
                ),
            }
        )
        payload["sender_state_observed"] = {
            "lifecycle": sender_state.lifecycle,
            "online": sender_state.online,
            "observed_at": (
                sender_state.observed_at.isoformat()
                if sender_state.observed_at
                else None
            ),
            "started_at": (
                sender_state.started_at.isoformat()
                if sender_state.started_at
                else None
            ),
            "capabilities": sender_state.capabilities,
        }
        return payload

    @staticmethod
    def _quarantine_error(exc: Exception) -> str:
        if not isinstance(exc, ValidationError):
            return f"{type(exc).__name__}: {exc}"

        details = []
        for error in exc.errors(
            include_url=False,
            include_context=False,
            include_input=False,
        ):
            location = ".".join(str(part) for part in error["loc"])
            details.append(f"{location}: {error['msg']}")
        return "; ".join(details)

    async def pending_inbox_count(self) -> int:
        """How many delivered inbox rows are still waiting to be acknowledged.

        Counts what `read` would offer, without deserializing a row or
        quarantining anything, so a caller can report a backlog read-only.
        """
        await self._ensure_open()
        async with self._connect() as db:
            return await self._pending_inbox_count(db)

    @staticmethod
    async def _pending_inbox_count(db: aiosqlite.Connection) -> int:
        async with db.execute(
            """SELECT COUNT(*) FROM inbox_messages
               WHERE acknowledged_at IS NULL
                 AND NOT EXISTS (
                     SELECT 1
                     FROM inbox_message_quarantine
                     WHERE message_id = inbox_messages.id
                 )"""
        ) as cursor:
            return (await cursor.fetchone())[0]

    async def read_with_status(
        self,
        max_messages: int = 10,
        *,
        max_page_bytes: int | None = None,
    ) -> tuple[list[dict], list[str]]:
        """Read pending rows and report rows newly quarantined while decoding."""
        if max_messages < 1:
            raise ValueError("max_messages must be at least 1")
        if max_page_bytes is not None and max_page_bytes < 2:
            raise ValueError("max_page_bytes must fit a JSON array")
        await self._ensure_open()
        messages: list[dict] = []
        quarantined_ids: list[str] = []
        serialized_bytes = 2
        page_full = False
        async with self._inbox_lock:
            async with self._connect() as db:
                db.row_factory = aiosqlite.Row
                await db.execute("BEGIN IMMEDIATE")
                committed = False
                try:
                    last_rowid = 0
                    while not page_full and len(messages) < max_messages:
                        remaining = max_messages - len(messages)
                        async with db.execute(
                            f"""SELECT rowid AS inbox_rowid,
                                       {_INBOX_MESSAGE_COLUMNS}, envelope,
                                       {_SENDER_PROVENANCE_COLUMNS}
                                FROM inbox_messages
                                WHERE rowid > ?
                                  AND acknowledged_at IS NULL
                                  AND NOT EXISTS (
                                      SELECT 1
                                      FROM inbox_message_quarantine
                                      WHERE message_id = inbox_messages.id
                                  )
                                ORDER BY rowid
                                LIMIT ?""",
                            (last_rowid, remaining),
                        ) as cursor:
                            rows = await cursor.fetchall()
                        if not rows:
                            break
                        last_rowid = rows[-1]["inbox_rowid"]

                        quarantined = []
                        quarantine_time = datetime.now(timezone.utc).isoformat()
                        for row in rows:
                            try:
                                message = self._deserialize_row(row)
                                row_bytes = 0
                                if max_page_bytes is not None:
                                    row_bytes = len(_compact_json_bytes(message))
                                    if row_bytes + 2 > max_page_bytes:
                                        raise ValueError(
                                            "inbox row exceeds the serialized page limit"
                                        )
                            except (TypeError, ValueError) as exc:
                                quarantined.append(
                                    (
                                        quarantine_time,
                                        self._quarantine_error(exc),
                                        row["id"],
                                    )
                                )
                                quarantined_ids.append(row["id"])
                            else:
                                added_bytes = row_bytes + (1 if messages else 0)
                                if (
                                    max_page_bytes is not None
                                    and serialized_bytes + added_bytes > max_page_bytes
                                ):
                                    page_full = True
                                    break
                                messages.append(message)
                                serialized_bytes += added_bytes

                        if quarantined:
                            await db.executemany(
                                """INSERT INTO inbox_message_quarantine
                                   (quarantined_at, error, message_id)
                                   VALUES (?, ?, ?)
                                   ON CONFLICT(message_id) DO NOTHING""",
                                quarantined,
                            )
                    await db.commit()
                    committed = True
                finally:
                    if not committed:
                        await db.rollback()
        return messages, quarantined_ids

    async def read(
        self,
        max_messages: int = 10,
        *,
        max_page_bytes: int | None = None,
    ) -> list[dict]:
        """Read pending rows and quarantine malformed or oversized rows."""
        messages, _ = await self.read_with_status(
            max_messages=max_messages, max_page_bytes=max_page_bytes,
        )
        return messages

    async def pending_metadata(self, limit: int = 1000) -> dict:
        """Return a bounded, non-consuming view of pending inbox metadata."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        await self._ensure_open()
        async with self._inbox_lock:
            async with self._connect() as db:
                await db.execute("BEGIN")
                pending_count = await self._pending_inbox_count(db)
                async with db.execute(
                    """SELECT id, from_agent, received_at, priority
                       FROM inbox_messages
                       WHERE acknowledged_at IS NULL
                         AND NOT EXISTS (
                             SELECT 1
                             FROM inbox_message_quarantine
                             WHERE message_id = inbox_messages.id
                         )
                       ORDER BY rowid DESC
                       LIMIT ?""",
                    (limit,),
                ) as cursor:
                    rows = await cursor.fetchall()
        return {
            "pending_count": pending_count,
            "pending_messages": [
                {
                    "id": row[0],
                    "from": row[1],
                    "received_at": row[2],
                    "priority": row[3],
                    "untrusted": True,
                }
                for row in rows
            ],
            "truncated": pending_count > len(rows),
        }

    async def inbox_gauge(self) -> dict:
        """Depth and oldest receipt time of the deliverable inbox; consumes nothing."""
        await self._ensure_open()
        async with self._connect() as db:
            return await _scan_inbox_gauge(
                db, datetime.fromtimestamp(self._clock(), timezone.utc)
            )

    async def ack(self, message_ids: list[str]) -> int:
        """Acknowledge messages after the caller has durably handled them."""
        unique_ids: list[str] = []
        seen: set[str] = set()
        for message_id in message_ids:
            if not isinstance(message_id, str) or not message_id:
                raise ValueError("message_ids must contain non-empty strings")
            if message_id not in seen:
                seen.add(message_id)
                unique_ids.append(message_id)
        if not unique_ids:
            return 0

        await self._ensure_open()
        acknowledged_at = datetime.now(timezone.utc).isoformat()
        acknowledged = 0
        async with self._inbox_lock:
            async with self._connect() as db:
                await db.execute("BEGIN IMMEDIATE")
                committed = False
                try:
                    for message_id in unique_ids:
                        cursor = await db.execute(
                            """UPDATE inbox_messages
                               SET acknowledged_at = ?
                               WHERE id = ?
                                 AND acknowledged_at IS NULL
                                 AND NOT EXISTS (
                                     SELECT 1
                                     FROM inbox_message_quarantine
                                     WHERE message_id = inbox_messages.id
                                 )""",
                            (acknowledged_at, message_id),
                        )
                        acknowledged += cursor.rowcount
                    await db.commit()
                    committed = True
                finally:
                    if not committed:
                        await db.rollback()
        return acknowledged


class SQLiteArchive(BaseHandler):
    """Compatibility archive with the released table and replacement behavior."""

    def __init__(self, db_path: str) -> None:
        self.db_path = Path(db_path).expanduser()

    async def handle(self, msg: AgentMessage) -> None:
        await self.archive(msg, direction="received")

    async def archive(
        self,
        msg: AgentMessage,
        direction: str = "received",
        error: Optional[str] = None,
    ) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(_CREATE_ARCHIVE_TABLE)
            await db.execute(
                """INSERT OR REPLACE INTO messages
                   (id, from_agent, to_agent, ts, subject, body,
                    content_type, priority, reply_to, direction, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                    direction,
                    error,
                ),
            )
            await db.commit()
