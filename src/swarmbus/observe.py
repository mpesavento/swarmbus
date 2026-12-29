"""Record broker-visible swarmbus traffic: an append-only JSONL log plus markdown rendered from it."""
# src/swarmbus/observe.py
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
import unicodedata
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiomqtt

from .bus import MAX_QUEUED_INCOMING_MESSAGES, AgentBus
from .message import AgentMessage, _escape_control, sanitize_field
from .registry import PresenceRecord, RegistryRecord, presence_payload
from .runtime import AcknowledgementError, _ManualAckAdapter
from .topics import (
    BROADCAST_AGENT_ID,
    DEFAULT_TOPICS,
    INBOX_LEAF,
    SINGLE_LEVEL_WILDCARD,
    TopicMap,
    agent_id_for_topic_address,
)

logger = logging.getLogger(__name__)

RECORD_MAX_BYTES = 64 * 1024 * 1024
EXCERPT_CHARS = 280
RECORDER_CAPABILITY = "recorder"
MAX_WRITE_FAILURES = 5
MESSAGE_QOS = 1  # inboxes and broadcast: the broker queues them while we are down
STATE_QOS = 0  # presence and registry: heartbeats must not fill that queue
ACTIVE_LOG = "record.jsonl"
RECORD_SCHEMA = 1
_DIR_MODE = 0o700
_FILE_MODE = 0o600
_ROTATED_RE = re.compile(r"^record-(\d{4})-(\d{2})(?:-(\d+))?\.jsonl$")
_NO_VALUE = "(none)"


class RecordPermissionError(PermissionError):
    """The record dir or one of its files is not private to this user."""


class RecordWriteError(OSError):
    """Writing the record kept failing; the observer gave up."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """An aware UTC datetime; a naive one is read as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_time(text: str) -> datetime:
    return _as_utc(datetime.fromisoformat(text))


# ---------------------------------------------------------------------------
# permissions
# ---------------------------------------------------------------------------


def check_record_dir(path: str | Path) -> Path:
    """Return the record dir, or raise if it is missing or not private. Never creates."""
    path = Path(path).expanduser()
    if path.is_symlink():
        raise RecordPermissionError(f"record dir must not be a symlink: {path}")
    try:
        info = path.stat()
    except FileNotFoundError:
        raise RecordPermissionError(f"record dir does not exist: {path}") from None
    if not stat.S_ISDIR(info.st_mode):
        raise RecordPermissionError(f"record dir is not a directory: {path}")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        raise RecordPermissionError(
            f"record dir {path} has mode {oct(mode)}; it can hold sensitive "
            f"message bodies, so make it private: chmod 700 {path}"
        )
    return path


def ensure_record_dir(path: str | Path) -> Path:
    """Create the record dir 0700 when missing, then check it."""
    path = Path(path).expanduser()
    try:
        path.mkdir(mode=_DIR_MODE, parents=True)
    except FileExistsError:
        pass
    else:
        # The umask may have narrowed the mode mkdir was given.
        os.chmod(path, _DIR_MODE)
    return check_record_dir(path)


def check_record_file(path: str | Path) -> None:
    """Raise unless ``path`` is a regular, non-symlink file with no group/other bits."""
    path = Path(path)
    if path.is_symlink():
        raise RecordPermissionError(f"record file must not be a symlink: {path}")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise RecordPermissionError(f"record file is not a regular file: {path}")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        raise RecordPermissionError(
            f"record file {path} has mode {oct(mode)}; make it private: "
            f"chmod 600 {path}"
        )


def _open_flags(flags: int) -> int:
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return flags


def _exists(path: Path) -> bool:
    return path.is_symlink() or path.exists()


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


# ---------------------------------------------------------------------------
# record shapes
# ---------------------------------------------------------------------------


def _base(kind: str, topic: str, recorded_at: datetime) -> dict[str, Any]:
    return {
        "schema": RECORD_SCHEMA,
        "kind": kind,
        "recorded_at": _as_utc(recorded_at).isoformat(),
        "topic": topic,
    }


def message_record(msg: AgentMessage, topic: str, recorded_at: datetime) -> dict[str, Any]:
    record = _base("message", topic, recorded_at)
    record["envelope"] = json.loads(msg.to_json())
    return record


def presence_record(
    agent_id: str,
    topic_address: str | None,
    state: str,
    reason: str | None,
    topic: str,
    recorded_at: datetime,
) -> dict[str, Any]:
    record = _base("presence", topic, recorded_at)
    record.update(
        agent_id=agent_id, topic_address=topic_address, state=state, reason=reason
    )
    return record


def directory_record(
    agent_id: str,
    topic_address: str | None,
    event: str,
    capabilities: list[str],
    topic: str,
    recorded_at: datetime,
) -> dict[str, Any]:
    record = _base("directory", topic, recorded_at)
    record.update(
        agent_id=agent_id,
        topic_address=topic_address,
        event=event,
        capabilities=list(capabilities),
    )
    return record


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------


def record_files(record_dir: str | Path) -> list[Path]:
    """Rotated logs oldest first, then the active log."""
    record_dir = Path(record_dir)
    rotated: list[tuple[tuple[int, int, int], str]] = []
    for entry in os.listdir(record_dir):
        match = _ROTATED_RE.match(entry)
        if match:
            year, month, number = match.groups()
            rotated.append(((int(year), int(month), int(number or 1)), entry))
    rotated.sort()
    files = [record_dir / name for _, name in rotated]
    active = record_dir / ACTIVE_LOG
    if _exists(active):
        files.append(active)
    for path in files:
        check_record_file(path)
    return files


def iter_records(record_dir: str | Path) -> Iterator[dict[str, Any]]:
    """Every JSON-object line of every log, in order."""
    for path in record_files(record_dir):
        with open(path, "rb") as handle:
            # Binary iteration splits on b"\n" only, never on other separators.
            for number, line in enumerate(handle, start=1):
                line = line.rstrip(b"\n")
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    record = None
                if not isinstance(record, dict):
                    logger.warning(
                        "skipping a line in %s:%d that is not a JSON object",
                        path.name,
                        number,
                    )
                    continue
                yield record


def find_messages(record_dir: str | Path, message_id: str) -> list[dict[str, Any]]:
    """Every recorded message whose envelope id equals ``message_id`` exactly."""
    found = []
    for record in iter_records(record_dir):
        envelope = record.get("envelope")
        if (
            record.get("kind") == "message"
            and isinstance(envelope, dict)
            and envelope.get("id") == message_id
        ):
            found.append(record)
    return found


# ---------------------------------------------------------------------------
# the writer
# ---------------------------------------------------------------------------


class RecordLog:
    """The only writer of the JSONL log."""

    def __init__(
        self,
        record_dir: str | Path,
        *,
        max_bytes: int = RECORD_MAX_BYTES,
    ) -> None:
        self.record_dir = ensure_record_dir(record_dir)
        self.max_bytes = max_bytes
        self.active = self.record_dir / ACTIVE_LOG
        self.needs_repair = False
        if _exists(self.active):
            check_record_file(self.active)
            self._repair_tail()
        else:
            os.close(self._open_active())
        self.active_month = self._read_active_month()

    # -- helpers --

    def _open_active(self) -> int:
        flags = _open_flags(os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        return os.open(self.active, flags, _FILE_MODE)

    def _size(self) -> int:
        try:
            return self.active.stat().st_size
        except FileNotFoundError:
            return 0

    def _repair_tail(self) -> None:
        """Terminate a torn last line so the next record starts on its own line."""
        size = self._size()
        if not size:
            return
        with open(self.active, "rb") as handle:
            handle.seek(size - 1)
            last = handle.read(1)
        if last != b"\n":
            fd = self._open_active()
            try:
                _write_all(fd, b"\n")
                os.fsync(fd)
            finally:
                os.close(fd)

    def _read_active_month(self) -> str | None:
        if not self._size():
            return None
        with open(self.active, "rb") as handle:
            first = handle.readline()
        try:
            return _parse_time(json.loads(first)["recorded_at"]).strftime("%Y-%m")
        except (ValueError, KeyError, TypeError):
            # An unreadable first line: file the log under the month it was last written.
            mtime = datetime.fromtimestamp(self.active.stat().st_mtime, timezone.utc)
            return mtime.strftime("%Y-%m")

    def _rotate(self) -> None:
        month = self.active_month or _utc_now().strftime("%Y-%m")
        target = self.record_dir / f"record-{month}.jsonl"
        number = 2
        while _exists(target):
            target = self.record_dir / f"record-{month}-{number}.jsonl"
            number += 1
        os.rename(self.active, target)
        self.active_month = None

    # -- the one write path --

    def append(self, record: dict[str, Any]) -> None:
        line = (
            json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n"
        ).encode("ascii")
        try:
            month = _parse_time(record["recorded_at"]).strftime("%Y-%m")
        except (KeyError, TypeError, ValueError):
            month = _utc_now().strftime("%Y-%m")

        if _exists(self.active):
            check_record_file(self.active)
        if self.needs_repair:
            self._repair_tail()
            self.needs_repair = False
        size = self._size()
        if size and (
            size + len(line) > self.max_bytes
            or (self.active_month is not None and month != self.active_month)
        ):
            self._rotate()

        fd = self._open_active()
        try:
            start = os.fstat(fd).st_size
            try:
                _write_all(fd, line)
                os.fsync(fd)
            except OSError:
                # Leave no partial line behind: a redelivered message would
                # otherwise be glued onto the torn one.
                try:
                    os.ftruncate(fd, start)
                except OSError:
                    self.needs_repair = True
                raise
        finally:
            os.close(fd)
        if self.active_month is None:
            self.active_month = month


# ---------------------------------------------------------------------------
# markdown
# ---------------------------------------------------------------------------


def _code_span(text: str) -> str:
    """Wrap ``text`` in an inline code span no backtick inside it can close."""
    if not text:
        return _NO_VALUE
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text[0] in "` " or text[-1] in "` " else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _span(value: object) -> str:
    return _code_span(sanitize_field(value))


def excerpt(body: str) -> str:
    """The first EXCERPT_CHARS of a body as one inert code span."""
    shown = "".join(
        _escape_control(ch)
        if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp")
        else ch
        for ch in body[:EXCERPT_CHARS]
    )
    text = _code_span(shown)
    if len(body) > EXCERPT_CHARS:
        text += "…"
    return text


def _conversation_name(origin: str, root_id: str) -> str:
    digest = hashlib.sha256(f"{origin}\n{root_id}".encode("utf-8", "surrogatepass"))
    return f"conversation-{digest.hexdigest()[:16]}.md"


def _encode_markdown(text: str) -> bytes:
    return text.encode("utf-8", errors="backslashreplace")


def _topic_recipient(topics: TopicMap, topic: str) -> str | None:
    """The agent id a message topic addresses, or None if it names none."""
    if topic == topics.broadcast:
        return BROADCAST_AGENT_ID
    prefix = f"{topics.agents_prefix}/"
    suffix = f"/{INBOX_LEAF}"
    if topic.startswith(prefix) and topic.endswith(suffix):
        try:
            return agent_id_for_topic_address(topic[len(prefix) : -len(suffix)])
        except ValueError:
            return None
    return None


class RecordView:
    """In-memory state built by applying records in log order."""

    def __init__(self, topics: TopicMap = DEFAULT_TOPICS) -> None:
        self.topics = topics
        self.conversation_of: dict[str, tuple[str, str]] = {}
        self.seen_messages: set[tuple[str, str]] = set()
        self.presence_state: dict[str, str] = {}
        self.directory: set[str] = set()
        self._conversations: set[tuple[str, str]] = set()
        self._days: set[str] = set()

    def apply(self, record: dict[str, Any]) -> list[tuple[str, str]]:
        """Update the state and return (file name, markdown to append)."""
        kind = record.get("kind")
        try:
            if kind == "message":
                return self._apply_message(record)
            if kind == "presence":
                return self._apply_presence(record)
            if kind == "directory":
                return self._apply_directory(record)
        except (KeyError, TypeError, ValueError, AttributeError):
            logger.warning("skipping a malformed %s record", sanitize_field(kind))
            return []
        logger.warning("skipping a record of unknown kind %s", sanitize_field(kind))
        return []

    # -- messages --

    def _apply_message(self, record: dict[str, Any]) -> list[tuple[str, str]]:
        env = record["envelope"]
        topic = str(record["topic"])
        msg_id = str(env["id"])
        if (topic, msg_id) in self.seen_messages:
            return []  # a duplicated log line renders once
        from_agent = str(env["from"])
        to = str(env["to"])
        when = _parse_time(env["ts"])
        hops = int(env.get("hops") or 0)
        origin = env.get("origin")
        in_reply_to = env.get("in_reply_to")
        body = str(env.get("body") or "")

        key = self.conversation_of.get(in_reply_to) if in_reply_to else None
        if key is None:
            key = (str(origin or from_agent), msg_id)
        name = _conversation_name(*key)
        is_new = key not in self._conversations

        parts = []
        if is_new:
            parts.append(
                f"# Conversation {_span(key[1])}\n\n- origin: {_span(key[0])}\n\n"
            )

        def target_for(value: str) -> str:
            return BROADCAST_AGENT_ID if value == BROADCAST_AGENT_ID else _span(value)

        # The topic is what the broker routed on; the envelope's `to` is the
        # sender's claim, so a disagreement is shown, not hidden.
        recipient = _topic_recipient(self.topics, topic)
        heading_to = target_for(recipient) if recipient is not None else _span(topic)
        mismatch = recipient != to
        if mismatch:
            heading_to += f" \u26a0 (envelope to: {target_for(to)})"
        parts.append(
            f"### {when.strftime('%Y-%m-%d %H:%M:%S')} UTC · "
            f"{_span(from_agent)} → {heading_to}\n"
            f"- subject: {_span(env.get('subject'))}\n"
            f"- hops: {hops}\n"
            f"- id: {_span(msg_id)}\n"
        )
        if mismatch:
            parts.append(f"- topic: {_span(topic)}\n")
        if is_new and in_reply_to:
            parts.append(f"- in reply to: {_span(in_reply_to)} (not in this record)\n")
        parts.append(f"- excerpt: {excerpt(body)}\n\n")

        self._conversations.add(key)
        self.conversation_of.setdefault(msg_id, key)
        self.seen_messages.add((topic, msg_id))
        return [(name, "".join(parts))]

    # -- presence and directory --

    def _day_header(self, day: str) -> str:
        if day in self._days:
            return ""
        self._days.add(day)
        return f"# Presence {day} (UTC)\n\n"

    def _bullet(self, record: dict[str, Any], detail: str) -> tuple[str, str]:
        when = _parse_time(record["recorded_at"])
        day = when.strftime("%Y-%m-%d")
        name = f"presence-{day}.md"
        agent = str(record["agent_id"])
        address = record.get("topic_address")
        line = f"- {when.strftime('%H:%M:%S')} UTC · {_span(agent)}"
        if address:
            line += f" at {_span(address)}"
        line += f" {detail}\n"
        return name, self._day_header(day) + line

    @staticmethod
    def _address(record: dict[str, Any]) -> str:
        return str(record.get("topic_address") or record["agent_id"])

    def _apply_presence(self, record: dict[str, Any]) -> list[tuple[str, str]]:
        state = str(record["state"])
        reason = record.get("reason")
        if state == "online":
            detail = "online"
        else:
            detail = "offline" + (f" ({_span(reason)})" if reason else "")
        address = self._address(record)
        entry = self._bullet(record, detail)
        self.presence_state[address] = state
        return [entry]

    def _apply_directory(self, record: dict[str, Any]) -> list[tuple[str, str]]:
        event = record["event"]
        address = self._address(record)
        if event == "join":
            caps = [str(c) for c in record.get("capabilities") or []]
            detail = "joined the directory"
            if caps:
                detail += f" (capabilities: {', '.join(_span(c) for c in caps)})"
            entry = self._bullet(record, detail)
            self.directory.add(address)
        elif event == "leave":
            entry = self._bullet(record, "left the directory")
            self.directory.discard(address)
        else:
            raise ValueError(f"unknown directory event {event!r}")
        return [entry]


def append_markdown(record_dir: str | Path, name: str, text: str) -> None:
    """Append rendered markdown to one file (0600, never through a symlink)."""
    path = Path(record_dir) / name
    if _exists(path):
        check_record_file(path)
    fd = os.open(path, _open_flags(os.O_WRONLY | os.O_APPEND | os.O_CREAT), _FILE_MODE)
    try:
        _write_all(fd, _encode_markdown(text))
    finally:
        os.close(fd)


def render_record(
    record_dir: str | Path, *, topics: TopicMap = DEFAULT_TOPICS
) -> RecordView:
    """Rewrite every markdown file from the JSONL, atomically per file.

    Returns the view built on the way, so a caller needs no second read.
    """
    record_dir = check_record_dir(record_dir)
    view = RecordView(topics)
    chunks: dict[str, list[str]] = {}
    for record in iter_records(record_dir):
        for name, text in view.apply(record):
            chunks.setdefault(name, []).append(text)

    # Refuse before replacing anything.
    for name in chunks:
        dest = record_dir / name
        if _exists(dest):
            check_record_file(dest)

    for name, texts in chunks.items():
        dest = record_dir / name
        tmp = record_dir / f".{name}.tmp"
        if _exists(tmp):
            # A stale temp file from an interrupted render: only ours (a
            # private regular file) may be replaced; anything else is refused.
            check_record_file(tmp)
            tmp.unlink()
        fd = os.open(
            tmp, _open_flags(os.O_WRONLY | os.O_CREAT | os.O_EXCL), _FILE_MODE
        )
        try:
            try:
                _write_all(fd, _encode_markdown("".join(texts)))
                os.fsync(fd)
            finally:
                os.close(fd)
            if _exists(dest):
                check_record_file(dest)
            os.replace(tmp, dest)
        except BaseException:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
            raise
    return view


# ---------------------------------------------------------------------------
# the observer peer
# ---------------------------------------------------------------------------


class _RecorderBus(AgentBus):
    """An AgentBus whose retained registry record announces the recorder role.

    The capability rides in the registry record, which already has a
    ``capabilities`` field; the presence payload has none, so it is untouched.
    """

    def _registry_record(self, started_at: datetime) -> RegistryRecord:
        return super()._registry_record(started_at).model_copy(
            update={"capabilities": [RECORDER_CAPABILITY]}
        )


class Observer:
    """An ordinary peer that records every topic its broker login may read."""

    def __init__(
        self,
        observer_id: str,
        record_dir: str | Path,
        *,
        broker: str = "localhost",
        port: int = 1883,
        username: str | None = None,
        password: str | None = None,
        tls: bool = False,
        ca_cert: str | None = None,
        client_cert: str | None = None,
        client_key: str | None = None,
        topics: TopicMap = DEFAULT_TOPICS,
        clock: Callable[[], datetime] | None = None,
        max_bytes: int = RECORD_MAX_BYTES,
        registry_heartbeat_seconds: float = 60.0,
    ) -> None:
        # Validates the id (reserved words included); touches no disk.
        self.bus = _RecorderBus(
            agent_id=observer_id,
            broker=broker,
            port=port,
            persistent=True,
            username=username,
            password=password,
            tls=tls,
            ca_cert=ca_cert,
            client_cert=client_cert,
            client_key=client_key,
            registry_heartbeat_seconds=registry_heartbeat_seconds,
            topics=topics,
        )
        self.observer_id = observer_id
        self.record_dir = Path(record_dir).expanduser()
        self.topics = topics
        self.clock = clock or _utc_now
        self.max_bytes = max_bytes
        self.log: RecordLog | None = None
        self.view = RecordView(topics)

    def qos_subscriptions(self) -> list[tuple[str, int]]:
        """Every (topic filter, QoS) the observer subscribes to.

        Inboxes and broadcast are QoS 1, so the broker queues a message sent
        while the observer is down. Presence and registry are QoS 0: agents'
        heartbeats would otherwise fill the broker's offline queue, and their
        retained records arrive again on reconnect anyway.
        """
        topics = self.topics
        return [
            (
                f"{topics.agents_prefix}/{SINGLE_LEVEL_WILDCARD}/{INBOX_LEAF}",
                MESSAGE_QOS,
            ),
            (
                f"{topics.agents_prefix}/{SINGLE_LEVEL_WILDCARD}/"
                f"{SINGLE_LEVEL_WILDCARD}/{INBOX_LEAF}",
                MESSAGE_QOS,
            ),
            (topics.broadcast, MESSAGE_QOS),
            *((f, STATE_QOS) for f in topics.presence_filters()),
            *((f, STATE_QOS) for f in topics.registry_filters()),
        ]

    def subscriptions(self) -> list[str]:
        """Every topic filter the observer subscribes to (QoS in `qos_subscriptions`)."""
        return [topic_filter for topic_filter, _ in self.qos_subscriptions()]

    def open(self) -> None:
        """Open the log, rebuild the view from it and re-render the markdown."""
        self.log = RecordLog(self.record_dir, max_bytes=self.max_bytes)
        self.view = render_record(self.record_dir, topics=self.topics)

    # -- handling --

    def _is_message_topic(self, topic: str) -> bool:
        return topic == self.topics.broadcast or (
            topic.startswith(f"{self.topics.agents_prefix}/")
            and topic.endswith(f"/{INBOX_LEAF}")
        )

    def handle(self, topic: str, payload: str | bytes) -> bool:
        """Record one delivery. True once it may be acknowledged.

        An ``OSError`` from the JSONL append propagates: the delivery is then
        not acknowledged, so the broker sends it again.
        """
        if self.log is None:
            self.open()
        if self._is_message_topic(topic):
            return self._handle_message(topic, payload)
        if self.topics.is_registry_topic(topic):
            return self._handle_registry(topic, payload)
        if self.topics.is_presence_topic(topic):
            return self._handle_presence(topic, payload)
        return True

    def _now(self) -> datetime:
        return _as_utc(self.clock())

    def _commit(self, record: dict[str, Any]) -> None:
        assert self.log is not None
        # The log first: the view and the markdown follow only a durable line.
        self.log.append(record)
        for name, text in self.view.apply(record):
            try:
                append_markdown(self.record_dir, name, text)
            except OSError as exc:
                logger.warning(
                    "markdown write to %s failed (the next start re-renders): %s",
                    sanitize_field(name),
                    exc,
                )

    def _handle_message(self, topic: str, payload: str | bytes) -> bool:
        try:
            msg = AgentMessage.from_json(payload)
        except Exception as exc:
            logger.warning(
                "Discarding invalid message envelope on %s: %s",
                sanitize_field(topic),
                sanitize_field(exc),
            )
            return True
        if (topic, msg.id) in self.view.seen_messages:
            return True  # a redelivery, or a retained repeat
        self._commit(message_record(msg, topic, self._now()))
        return True

    def _handle_registry(self, topic: str, payload: str | bytes) -> bool:
        try:
            address = self.topics.registry_address(topic)
            if address == self.observer_id:
                return True
            topic_address = address if "/" in address else None
            if not payload:
                if address in self.view.directory:
                    self._commit(
                        directory_record(
                            agent_id_for_topic_address(address),
                            topic_address,
                            "leave",
                            [],
                            topic,
                            self._now(),
                        )
                    )
                return True
            record = RegistryRecord.from_mqtt(topic, payload, topics=self.topics)
        except ValueError as exc:  # pydantic's ValidationError is one
            logger.warning(
                "Discarding invalid registry record on %s: %s",
                sanitize_field(topic),
                sanitize_field(exc),
            )
            return True
        if address not in self.view.directory:
            self._commit(
                directory_record(
                    record.agent_id,
                    topic_address,
                    "join",
                    list(record.capabilities),
                    topic,
                    self._now(),
                )
            )
        return True

    def _handle_presence(self, topic: str, payload: str | bytes) -> bool:
        if not payload:
            return True  # a cleared retained record is not a state change
        try:
            address = self.topics.presence_address(topic)
            if address == self.observer_id:
                return True
            record = PresenceRecord.from_mqtt(topic, payload, topics=self.topics)
        except ValueError as exc:
            logger.warning(
                "Discarding invalid presence record on %s: %s",
                sanitize_field(topic),
                sanitize_field(exc),
            )
            return True
        if self.view.presence_state.get(address) != record.state:
            self._commit(
                presence_record(
                    record.agent_id,
                    address if "/" in address else None,
                    record.state,
                    record.reason,
                    topic,
                    self._now(),
                )
            )
        return True

    # -- the connection --

    async def run(
        self,
        reconnect_initial: float = 1.0,
        reconnect_max: float = 60.0,
        max_write_failures: int = MAX_WRITE_FAILURES,
    ) -> None:
        """Record until the message stream ends; reconnect on broker errors.

        A write error leaves the message unacknowledged and reconnects with a
        growing delay, so the broker redelivers it. A record dir or file that
        is no longer private (`RecordPermissionError`) ends the run at once.
        After `max_write_failures` consecutive failed writes the run raises
        `RecordWriteError`; a successful write resets that count.
        """
        self.open()
        bus = self.bus
        topics = self.topics
        will = aiomqtt.Will(
            topic=topics.presence(self.observer_id),
            payload=presence_payload(
                self.observer_id, "offline", reason="connection-lost"
            ),
            qos=1,
            retain=True,
        )
        started_at = datetime.now(timezone.utc)
        backoff = reconnect_initial
        write_failures = 0
        while True:
            client_cm = aiomqtt.Client(
                bus.broker,
                port=bus.port,
                **bus._aiomqtt_kwargs(),
                identifier=topics.session_client_id(self.observer_id),
                clean_session=False,
                will=will,
                max_queued_incoming_messages=MAX_QUEUED_INCOMING_MESSAGES,
            )
            # Before connecting: the broker replays queued messages right
            # after CONNACK, before our SUBSCRIBE.
            adapter = _ManualAckAdapter(client_cm)
            adapter.enable()
            left = False
            try:
                async with client_cm as client, bus._identity_lease(
                    client, started_at
                ):
                    for topic_filter, qos in self.qos_subscriptions():
                        await client.subscribe(topic_filter, qos=qos)
                    if write_failures == 0:
                        backoff = reconnect_initial
                    async for mqtt_msg in client.messages:
                        try:
                            self.handle(str(mqtt_msg.topic), mqtt_msg.payload)
                        except RecordPermissionError:
                            raise  # not private any more: reconnecting won't fix it
                        except OSError as exc:
                            write_failures += 1
                            if write_failures >= max_write_failures:
                                raise RecordWriteError(
                                    f"record write failed {write_failures} times "
                                    f"in a row; giving up: {exc}"
                                ) from exc
                            # Unacknowledged: the broker redelivers it, and
                            # everything queued behind it, on reconnect.
                            logger.error(
                                "record write failed on %s (%d of %d); "
                                "reconnecting in %.1fs: %s",
                                sanitize_field(mqtt_msg.topic),
                                write_failures,
                                max_write_failures,
                                backoff,
                                exc,
                            )
                            left = True
                            break
                        write_failures = 0
                        try:
                            adapter.ack(mqtt_msg)
                        except AcknowledgementError as exc:
                            logger.warning(
                                "MQTT acknowledgement failed; reconnecting: %s",
                                exc,
                            )
                            left = True
                            break
                if not left:
                    return  # the iterator ended cleanly
            except aiomqtt.MqttError as exc:
                logger.warning(
                    "MQTT broker disconnected (%s); reconnecting in %.1fs",
                    exc,
                    backoff,
                )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, reconnect_max)
