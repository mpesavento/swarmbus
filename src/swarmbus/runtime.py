from __future__ import annotations

import asyncio
import json
import logging
import random
import sqlite3
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal, get_args

import aiomqtt

from .archive import MessageConflictError, SQLiteMessageStore
from .bus import MAX_QUEUED_INCOMING_MESSAGES, _build_tls_context
from .message import (
    DEFAULT_HOP_LIMIT,
    DEFAULT_RATE_COOLDOWN,
    DEFAULT_RATE_LIMIT,
    AgentMessage,
    SendPriority,
    _compact_json_bytes,
    _validate_registered_agent_id,
    sanitize_field,
)
from .registry import (
    DEFAULT_STATE_PAGE_SIZE,
    AgentLifecycle,
    RegistryCache,
    RegistryRecord,
    presence_payload,
)
from .topics import DEFAULT_TOPICS, TopicMap, live_session_client_id
from .trip_alert import TripAlerter

logger = logging.getLogger(__name__)

_RECONNECT_BACKOFF_MAX = 60.0
_STORE_RETRY_BACKOFF_MAX = 60.0
_CONNECTION_STABILITY_SECONDS = 30.0
_REPLAY_SETTLE_SECONDS = 0.1
_DIRECTORY_SETTLE_SECONDS = 0.1
MAX_INBOX_MESSAGES = 10
MAX_INBOX_PAGE_BYTES = 768 * 1024
MAX_INBOX_STATE_MESSAGES = 1_000
MAX_INBOX_STATE_WAIT_SECONDS = 30.0


def _bound_inbox_page(messages: list[dict]) -> list[dict]:
    page: list[dict] = []
    serialized_bytes = 2
    for message in messages:
        added_bytes = len(_compact_json_bytes(message)) + (1 if page else 0)
        if serialized_bytes + added_bytes > MAX_INBOX_PAGE_BYTES:
            break
        page.append(message)
        serialized_bytes += added_bytes
    if messages and not page:
        raise ValueError(
            "one inbox row exceeds the serialized page limit"
        )
    return page


def _validate_inbox_state_limits(max_messages: int, wait_seconds: float) -> None:
    if (
        isinstance(max_messages, bool)
        or not isinstance(max_messages, int)
        or not 1 <= max_messages <= MAX_INBOX_STATE_MESSAGES
    ):
        raise ValueError(
            f"max_messages must be in 1..{MAX_INBOX_STATE_MESSAGES}"
        )
    if (
        isinstance(wait_seconds, bool)
        or not isinstance(wait_seconds, (int, float))
        or not 0 <= wait_seconds <= MAX_INBOX_STATE_WAIT_SECONDS
    ):
        raise ValueError(
            f"wait_seconds must be in 0..{MAX_INBOX_STATE_WAIT_SECONDS:g}"
        )


class TransportUnavailable(RuntimeError):
    """The managed runtime has no live MQTT transport."""


class PresenceRequiredError(RuntimeError):
    """Raised when a directory operation requires disabled presence."""


class RuntimeFatalError(RuntimeError):
    """The managed runtime cannot recover without operator intervention."""


class StoreUnavailable(RuntimeError):
    """The managed runtime cannot currently commit inbound messages."""


class AcknowledgementError(RuntimeError):
    """Acknowledging an MQTT delivery failed and requires reconnection."""


class _ManualAckUnavailable(RuntimeError):
    """The installed MQTT stack cannot provide manual acknowledgements."""


class RuntimeState(str, Enum):
    STOPPED = "stopped"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    STORE_DEGRADED = "store-degraded"
    FATAL = "fatal"


class DirectoryState(str, Enum):
    DISCONNECTED = "disconnected"
    SYNCING = "syncing"
    READY = "ready"


class _ManualAckAdapter:
    """Quarantine aiomqtt's private Paho handle until it grows a public API."""

    def __init__(self, client: aiomqtt.Client) -> None:
        try:
            self._paho = client._client
        except AttributeError as exc:
            raise _ManualAckUnavailable(
                "aiomqtt does not expose the Paho client required for manual ACK"
            ) from exc
        if not callable(getattr(self._paho, "manual_ack_set", None)) or not callable(
            getattr(self._paho, "ack", None)
        ):
            raise _ManualAckUnavailable(
                "installed Paho client does not support manual ACK"
            )

    def enable(self) -> None:
        self._paho.manual_ack_set(True)

    def ack(self, message: Any) -> None:
        qos = int(message.qos)
        if qos == 0:
            return
        result = self._paho.ack(message.mid, qos)
        if result not in (0, None):
            raise AcknowledgementError(
                f"Paho ACK failed with result {result}"
            )


class ManagedMCPRuntime:
    """One MQTT connection and persistent SQLite inbox for an MCP server."""

    def __init__(
        self,
        *,
        agent_id: str,
        broker: str = "localhost",
        port: int = 1883,
        persistent: bool = False,
        presence: bool = False,
        lifecycle: AgentLifecycle = "named",
        heartbeat_seconds: float = 60,
        stale_after_seconds: float = 180,
        capabilities: list[str] | tuple[str, ...] = (),
        state_path: str | Path,
        username: str | None = None,
        password: str | None = None,
        tls: bool = False,
        ca_cert: str | None = None,
        client_cert: str | None = None,
        client_key: str | None = None,
        store: SQLiteMessageStore | Any | None = None,
        hop_limit: int = DEFAULT_HOP_LIMIT,
        rate_limit: int = DEFAULT_RATE_LIMIT,
        rate_cooldown: float = DEFAULT_RATE_COOLDOWN,
        on_trip: list[str] | None = None,
        trip_listener: str = "mcp-server",
        topics: TopicMap = DEFAULT_TOPICS,
        topic_address: str | None = None,
    ) -> None:
        _validate_registered_agent_id(agent_id)
        # Raises unless the address is this agent id's own.
        self._live_client_id = live_session_client_id(agent_id, topic_address)
        #: Set only for a two-level address; None means the agent id itself.
        self.topic_address = (
            topic_address if topic_address and "/" in topic_address else None
        )
        if lifecycle not in {"named", "transient"}:
            raise ValueError("lifecycle must be named or transient")
        if lifecycle == "transient" and not presence:
            raise ValueError(
                "lifecycle='transient' requires presence=True "
                "(--lifecycle transient requires --presence): lifecycle "
                "describes how this identity's directory record is "
                "retired, and a presence-free runtime has no directory "
                "record, so the declaration applies to nothing. Enable "
                "presence, or use lifecycle='named' "
                "(--lifecycle named)."
            )
        if persistent and not presence:
            raise ValueError(
                "persistent=True requires presence=True (--persistent "
                "requires --presence): a persistent MQTT session makes the "
                "broker queue messages for this identity while it is "
                "away, but a presence-free identity never appears in the "
                "directory, so no operator can discover it with "
                "`swarmbus list` or retire it with `swarmbus "
                "registry-forget` and its queued backlog grows forever. "
                "Enable presence, or use persistent=False "
                "(--no-persistent) for a live-session runtime."
            )
        if heartbeat_seconds <= 0:
            raise ValueError("heartbeat_seconds must be positive")
        if stale_after_seconds < heartbeat_seconds * 2:
            raise ValueError(
                "stale_after_seconds must be at least twice heartbeat_seconds"
            )
        self.agent_id = agent_id
        self.broker = broker
        self.port = port
        self.persistent = persistent
        self.presence = presence
        self.lifecycle = lifecycle
        self.heartbeat_seconds = heartbeat_seconds
        self.username = username
        self.password = password
        self._tls_context = _build_tls_context(
            tls=tls,
            ca_cert=ca_cert,
            client_cert=client_cert,
            client_key=client_key,
        )
        self.store = store or SQLiteMessageStore(
            state_path,
            hop_limit=hop_limit,
            rate_limit=rate_limit,
            rate_cooldown=rate_cooldown,
        )
        self._trip_alerter: TripAlerter | None = (
            TripAlerter(on_trip, agent_id=agent_id, listener=trip_listener)
            if on_trip
            else None
        )
        self.topics = topics
        self.registry = RegistryCache(
            stale_after_seconds=stale_after_seconds,
            topics=self.topics,
        )
        self.started_at = datetime.now(timezone.utc)
        self.status = ""
        self.working_set: list[str] = []
        self.state_updated_at: datetime | None = None
        self.runtime_capabilities = [
            "messaging",
            "durable-inbox",
            "agent-state",
        ]
        validated_record = RegistryRecord(
            agent_id=self.agent_id,
            capabilities=list(capabilities),
            lifecycle=self.lifecycle,
            started_at=self.started_at,
            last_seen=self.started_at,
        )
        normalized_capabilities = validated_record.capabilities
        runtime_capabilities = set(self.runtime_capabilities)
        self.declared_capabilities = [
            capability
            for capability in normalized_capabilities
            if capability not in runtime_capabilities
        ]
        self._client: aiomqtt.Client | None = None
        self._connection_task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._pending_client: aiomqtt.Client | None = None
        self._pending_ack_adapter: _ManualAckAdapter | None = None
        self._ready = asyncio.Event()
        self._stopping = asyncio.Event()
        self._inbox_condition = asyncio.Condition()
        self._inbox_instance_id = uuid.uuid4().hex
        self._inbox_generation = 0
        self._state = RuntimeState.STOPPED
        self._last_fatal_error: Exception | None = None
        self._last_store_error: Exception | None = None
        self._replay_activity_at: float | None = None
        self._replay_settled = True
        self._directory_state = DirectoryState.DISCONNECTED
        self._directory_sync_deadline: float | None = None
        self._directory_generation = 0

    def _inbox_topic(self) -> str:
        return self.topics.inbox(
            self.agent_id, topic_address=self.topic_address
        )

    def _presence_topic(self) -> str:
        return self.topics.presence(
            self.agent_id, topic_address=self.topic_address
        )

    def _registry_topic(self) -> str:
        return self.topics.registry(
            self.agent_id, topic_address=self.topic_address
        )

    def _client_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "max_queued_incoming_messages": MAX_QUEUED_INCOMING_MESSAGES,
        }
        if self.presence:
            kwargs["will"] = aiomqtt.Will(
                topic=self._presence_topic(),
                payload=presence_payload(
                    self.agent_id,
                    "offline",
                    reason="connection-lost",
                    topic_address=self.topic_address,
                ),
                qos=1,
                retain=True,
            )
        if self.username is not None:
            kwargs["username"] = self.username
        if self.password is not None:
            kwargs["password"] = self.password
        if self._tls_context is not None:
            kwargs["tls_context"] = self._tls_context
        if self.persistent:
            kwargs["identifier"] = self.topics.session_client_id(self.agent_id)
            kwargs["clean_session"] = False
        elif self._live_client_id is not None:
            # A broker ACL grants a two-level address by client id.
            kwargs["identifier"] = self._live_client_id
            kwargs["clean_session"] = True
        return kwargs

    def _new_client(self) -> aiomqtt.Client:
        return aiomqtt.Client(
            self.broker,
            port=self.port,
            **self._client_kwargs(),
        )

    @property
    def state(self) -> RuntimeState:
        return self._state

    @property
    def last_fatal_error(self) -> Exception | None:
        return self._last_fatal_error

    @property
    def last_store_error(self) -> Exception | None:
        return self._last_store_error

    @property
    def connected(self) -> bool:
        return self._client is not None

    async def runtime_status(self) -> dict[str, Any]:
        connected = self.connected
        return {
            "ready": connected and self._state is RuntimeState.CONNECTED,
            "connected": connected,
            "state": self._state.value,
        }

    @property
    def directory_state(self) -> DirectoryState:
        return self._directory_state

    def _begin_directory_sync(self) -> None:
        self.registry.clear()
        self._directory_generation += 1
        self._directory_state = DirectoryState.SYNCING
        self._directory_sync_deadline = (
            asyncio.get_running_loop().time() + _DIRECTORY_SETTLE_SECONDS
        )

    def _end_directory_sync(self) -> None:
        self._directory_state = DirectoryState.DISCONNECTED
        self._directory_sync_deadline = None

    async def _settle_directory(self) -> None:
        """Wait out what is left of the post-connect settling window."""
        deadline = self._directory_sync_deadline
        if self._directory_state is not DirectoryState.SYNCING or deadline is None:
            return
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def _await_directory_ready(self) -> None:
        if not self.presence:
            raise self._presence_required("read the directory")
        if not self.connected:
            raise self._transport_unavailable()
        if self._directory_state is DirectoryState.READY:
            return
        generation = self._directory_generation
        deadline = self._directory_sync_deadline
        if deadline is None:
            raise self._transport_unavailable()
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining > 0:
            await asyncio.sleep(remaining)
        if (
            not self.connected
            or generation != self._directory_generation
            or self._directory_state is DirectoryState.DISCONNECTED
        ):
            raise self._transport_unavailable()
        self._directory_state = DirectoryState.READY

    def _record_fatal(self, exc: Exception) -> None:
        self._last_fatal_error = exc
        self._state = RuntimeState.FATAL

    def _fatal_error(self) -> RuntimeFatalError:
        assert self._last_fatal_error is not None
        return RuntimeFatalError(
            f"swarmbus managed MQTT runtime failed: {self._last_fatal_error}"
        )

    async def _advance_inbox_generation(self) -> None:
        async with self._inbox_condition:
            self._inbox_generation += 1
            self._inbox_condition.notify_all()

    async def start(self) -> None:
        """Validate capabilities, open local state, and start connecting."""
        if self._last_fatal_error is not None:
            raise self._fatal_error()
        if self._connection_task is not None:
            return

        self._state = RuntimeState.CONNECTING
        try:
            client = self._new_client()
            ack_adapter = _ManualAckAdapter(client)
            ack_adapter.enable()
        except _ManualAckUnavailable as exc:
            fatal = RuntimeFatalError(str(exc))
            self._record_fatal(fatal)
            raise fatal from exc

        try:
            await self.store.open()
        except (OSError, sqlite3.Error) as exc:
            self._last_store_error = exc
            self._state = RuntimeState.STORE_DEGRADED
            raise

        self._pending_client = client
        self._pending_ack_adapter = ack_adapter
        self._connection_task = asyncio.create_task(
            self._run_connection_loop()
        )
        self._connection_task.add_done_callback(self._connection_task_done)

    async def _run_connection_loop(self) -> None:
        try:
            await self._connection_loop()
        except Exception as exc:
            self._record_fatal(exc)
            await self._advance_inbox_generation()
            raise

    def _connection_task_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled() or self._stopping.is_set():
            return
        exc = task.exception()
        if exc is not None:
            if self._last_fatal_error is None:
                self._record_fatal(exc)
            logger.error(
                "managed MQTT runtime stopped: %s",
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            asyncio.create_task(self._advance_inbox_generation())

    def _heartbeat_task_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled() or self._stopping.is_set():
            return
        exc = task.exception() or RuntimeError(
            "managed MQTT heartbeat stopped unexpectedly"
        )
        self._record_fatal(exc)
        if self._connection_task is not None and not self._connection_task.done():
            self._connection_task.cancel()
        asyncio.create_task(self._advance_inbox_generation())

    async def wait_until_ready(self, timeout: float = 10.0) -> None:
        """Wait for the first broker connection, surfacing early task failure."""
        if self._connection_task is None:
            raise RuntimeError("swarmbus MQTT runtime has not been started")
        ready_wait = asyncio.create_task(self._ready.wait())
        try:
            done, _ = await asyncio.wait(
                {ready_wait, self._connection_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                raise TimeoutError(
                    f"swarmbus MQTT runtime did not connect within {timeout:g}s"
                )
            if self._connection_task in done:
                exc = self._connection_task.exception()
                if exc is not None:
                    if self._last_fatal_error is None:
                        self._record_fatal(exc)
                    raise self._fatal_error() from exc
        finally:
            if not ready_wait.done():
                ready_wait.cancel()

    async def stop(self) -> None:
        if self._stopping.is_set():
            return
        self._stopping.set()
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            await asyncio.gather(
                self._heartbeat_task,
                return_exceptions=True,
            )
            self._heartbeat_task = None
        destroy_session = False
        try:
            if self._client is not None and self.presence:
                try:
                    if self.lifecycle == "transient":
                        destroy_session = (
                            await self._clear_transient_retained_state()
                        )
                    else:
                        await self._publish_presence(
                            "offline",
                            reason="clean-shutdown",
                        )
                except (aiomqtt.MqttError, RuntimeError) as exc:
                    logger.warning("failed to publish shutdown state: %s", exc)
        finally:
            try:
                if self._connection_task is not None:
                    if not self._connection_task.done():
                        self._connection_task.cancel()
                    result = (
                        await asyncio.gather(
                            self._connection_task,
                            return_exceptions=True,
                        )
                    )[0]
                    if (
                        isinstance(result, Exception)
                        and self._last_fatal_error is None
                    ):
                        self._record_fatal(result)
            finally:
                self._client = None
                self._pending_client = None
                self._pending_ack_adapter = None
                # Only now is the willed connection gone, so reclaiming the
                # client id cannot make the broker publish its will.
                if destroy_session:
                    await self._destroy_persistent_session()
                try:
                    await self.store.close()
                finally:
                    if self._trip_alerter is not None:
                        await self._trip_alerter.aclose()
                if self._state is not RuntimeState.FATAL:
                    self._state = RuntimeState.STOPPED

    async def _connection_loop(self) -> None:
        backoff = 1.0
        client = self._pending_client
        ack_adapter = self._pending_ack_adapter
        self._pending_client = None
        self._pending_ack_adapter = None

        while not self._stopping.is_set():
            self._state = RuntimeState.CONNECTING
            if client is None:
                client = self._new_client()
                ack_adapter = _ManualAckAdapter(client)
                ack_adapter.enable()
            assert ack_adapter is not None

            connected_at: float | None = None
            try:
                async with client:
                    connected_at = asyncio.get_running_loop().time()
                    await client.subscribe(self._inbox_topic(), qos=1)
                    await client.subscribe(self.topics.broadcast, qos=1)
                    if self.presence:
                        self._begin_directory_sync()
                        for directory_filter in (
                            *self.topics.presence_filters(),
                            *self.topics.registry_filters(),
                        ):
                            await client.subscribe(directory_filter, qos=0)
                    self._client = client
                    if self.persistent:
                        self._replay_activity_at = (
                            asyncio.get_running_loop().time()
                        )
                        self._replay_settled = False
                    else:
                        self._replay_activity_at = None
                        self._replay_settled = True
                    if self.presence:
                        # Publish registry first: GC can age out a registry orphan,
                        # while a presence orphan has no timestamp to collect safely.
                        await self._publish_registry()
                        await self._publish_presence("online")
                        self._heartbeat_task = asyncio.create_task(
                            self._heartbeat_loop()
                        )
                        self._heartbeat_task.add_done_callback(
                            self._heartbeat_task_done
                        )
                    self._state = RuntimeState.CONNECTED
                    await self._advance_inbox_generation()
                    self._ready.set()
                    async for message in client.messages:
                        if self.persistent and not self._replay_settled:
                            self._replay_activity_at = (
                                asyncio.get_running_loop().time()
                            )
                        try:
                            await self._handle_message(message, ack_adapter)
                            backoff = 1.0
                        except AcknowledgementError as exc:
                            self._state = RuntimeState.CONNECTING
                            logger.warning(
                                "MQTT acknowledgement failed; reconnecting: %s",
                                exc,
                            )
                            break
                        except (OSError, sqlite3.Error) as exc:
                            self._state = RuntimeState.STORE_DEGRADED
                            logger.error(
                                "inbox commit failed; reconnecting for redelivery: %s",
                                exc,
                            )
                            break
            except aiomqtt.MqttError as exc:
                if self._stopping.is_set():
                    break
                self._state = RuntimeState.CONNECTING
                logger.warning(
                    "MQTT broker disconnected (%s); reconnecting in %.1fs",
                    exc,
                    backoff,
                )
            finally:
                if (
                    connected_at is not None
                    and asyncio.get_running_loop().time() - connected_at
                    >= _CONNECTION_STABILITY_SECONDS
                ):
                    backoff = 1.0
                self._client = None
                if self.presence:
                    self._end_directory_sync()
                if self._heartbeat_task is not None:
                    self._heartbeat_task.cancel()
                    await asyncio.gather(
                        self._heartbeat_task,
                        return_exceptions=True,
                    )
                    self._heartbeat_task = None
                if self._state is RuntimeState.CONNECTED:
                    self._state = RuntimeState.CONNECTING
                await self._advance_inbox_generation()

            client = None
            ack_adapter = None
            if not self._stopping.is_set():
                await asyncio.sleep(backoff + random.uniform(0, backoff * 0.1))
                backoff = min(backoff * 2, _RECONNECT_BACKOFF_MAX)

    async def _heartbeat_loop(self) -> None:
        while not self._stopping.is_set():
            await asyncio.sleep(self.heartbeat_seconds)
            if self._client is not None and self.presence:
                try:
                    await self._publish_registry()
                except (aiomqtt.MqttError, TransportUnavailable) as exc:
                    logger.warning("heartbeat registry publish failed: %s", exc)

    def _observe_sender_state(self, agent_id: str) -> dict:
        observed_at = datetime.now(timezone.utc).isoformat()
        try:
            state = self.registry.get_state(agent_id)
        except KeyError:
            return {
                "lifecycle": "unknown",
                "online": None,
                "observed_at": observed_at,
                "started_at": None,
                "capabilities": [],
            }
        lifecycle = state["lifecycle"]
        if lifecycle not in {"named", "transient"}:
            lifecycle = "unknown"
        return {
            "lifecycle": lifecycle,
            "online": state["online"],
            "observed_at": observed_at,
            "started_at": state["started_at"],
            "capabilities": state["capabilities"],
        }

    async def _store_inbox_message(
        self,
        message: AgentMessage,
        *,
        source_topic: str,
    ) -> bool:
        """Store once in persistent mode; hold and retry in live-session mode."""
        sender_provenance = self._observe_sender_state(message.from_agent)
        backoff = 1.0
        while not self._stopping.is_set():
            try:
                inserted = await self._commit_inbox_message(
                    message,
                    source_topic=source_topic,
                    sender_provenance=sender_provenance,
                )
            except (OSError, sqlite3.Error) as exc:
                self._last_store_error = exc
                self._state = RuntimeState.STORE_DEGRADED
                await self._advance_inbox_generation()
                if self.persistent:
                    raise
                logger.error(
                    "inbox commit failed; retaining delivery and retrying "
                    "in %.1fs: %s",
                    backoff,
                    exc,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _STORE_RETRY_BACKOFF_MAX)
            else:
                self._last_store_error = None
                self._state = RuntimeState.CONNECTED
                if self._trip_alerter is not None:
                    for trip in self.store.pop_trips():
                        self._trip_alerter.submit(trip)
                return inserted
        raise asyncio.CancelledError

    async def _commit_inbox_message(
        self,
        message: AgentMessage,
        *,
        source_topic: str,
        sender_provenance: dict,
    ) -> bool:
        """Commit one envelope; a reused id is recorded and dropped, not fatal.

        A peer can send two different envelopes under one ``id``. The first
        one is already in the inbox and stays there; the second is written to
        ``inbox_message_conflicts`` and reported as not inserted, so the caller
        acknowledges it and the broker does not redeliver it. A byte-identical
        redelivery still returns False from ``store`` without raising.
        """
        try:
            return await self.store.store(
                message,
                source_topic=source_topic,
                sender_provenance=sender_provenance,
            )
        except MessageConflictError:
            await self.store.record_conflict(message, source_topic=source_topic)
            logger.warning(
                "discarding message %s from %s: its id is already bound to a "
                "different envelope; the rejected envelope is recorded in "
                "inbox_message_conflicts",
                sanitize_field(message.id),
                sanitize_field(message.from_agent),
            )
            return False

    async def _handle_message(
        self,
        mqtt_message: Any,
        ack_adapter: _ManualAckAdapter | Any,
    ) -> None:
        topic = str(mqtt_message.topic)
        if self.topics.is_message_topic(
            topic,
            agent_id=self.agent_id,
            topic_address=self.topic_address,
        ):
            try:
                message = AgentMessage.from_json(mqtt_message.payload)
            except (TypeError, ValueError, UnicodeDecodeError) as exc:
                logger.warning(
                    "discarding invalid message envelope: %s", sanitize_field(exc)
                )
                ack_adapter.ack(mqtt_message)
                return
            inserted = await self._store_inbox_message(
                message,
                source_topic=topic,
            )
            if inserted:
                await self._advance_inbox_generation()
            ack_adapter.ack(mqtt_message)
            return

        if self.topics.is_registry_topic(topic):
            try:
                if mqtt_message.payload:
                    self.registry.update_registry(topic, mqtt_message.payload)
                else:
                    self.registry.remove_registry(topic)
            except (
                AttributeError,
                json.JSONDecodeError,
                TypeError,
                ValueError,
                UnicodeDecodeError,
            ) as exc:
                logger.warning("discarding invalid registry record: %s", exc)
            ack_adapter.ack(mqtt_message)
            return

        if self.topics.is_presence_topic(topic):
            try:
                if mqtt_message.payload:
                    self.registry.update_presence(topic, mqtt_message.payload)
                else:
                    self.registry.remove_presence(topic)
            except (
                AttributeError,
                json.JSONDecodeError,
                TypeError,
                ValueError,
                UnicodeDecodeError,
            ) as exc:
                logger.warning(
                    "discarding invalid presence record: %s", sanitize_field(exc)
                )
            ack_adapter.ack(mqtt_message)
            return

        ack_adapter.ack(mqtt_message)

    async def send_message(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        content_type: str = "text/plain",
        priority: SendPriority = "normal",
        in_reply_to: str | None = None,
    ) -> dict[str, str]:
        if priority not in get_args(SendPriority):
            raise ValueError("priority must be low, normal, or high")
        # A two-level recipient is found through the directory, which is
        # still filling just after a connect.
        await self._settle_directory()
        if self._client is None:
            raise self._transport_unavailable()
        hops = 0
        origin = None
        if in_reply_to:
            parent = await self.store.lookup(in_reply_to)
            if parent is None:
                hops = 1
            else:
                hops = parent["hops"] + 1
                origin = parent["origin"] or parent["from"]
        message = AgentMessage.create(
            from_=self.agent_id,
            to=to,
            subject=subject,
            body=body,
            content_type=content_type,
            priority=priority,
            in_reply_to=in_reply_to or None,
            hops=hops,
            origin=origin,
        )
        await self._client.publish(
            self.topics.route(
                to, topic_address=self.registry.topic_address(to)
            ),
            message.to_json(),
            qos=1,
            retain=False,
        )
        return {"message_id": message.id, "to": to}

    def _transport_unavailable(
        self,
    ) -> TransportUnavailable | RuntimeFatalError | StoreUnavailable:
        if self._last_fatal_error is not None:
            return self._fatal_error()
        if (
            self._state is RuntimeState.STORE_DEGRADED
            and self._last_store_error is not None
        ):
            return StoreUnavailable(
                f"swarmbus durable inbox is degraded: "
                f"{self._last_store_error}"
            )
        return TransportUnavailable(
            f"swarmbus MQTT runtime is disconnected from "
            f"{self.broker}:{self.port}"
        )

    def _presence_required(self, operation: str) -> PresenceRequiredError:
        """Build the presence-required error for a directory operation."""
        return PresenceRequiredError(
            f"swarmbus runtime {self.agent_id!r} cannot {operation}: it "
            "runs without presence (--no-presence), which makes it "
            "messaging-only -- it is not subscribed to the registry or "
            "presence topics and holds no directory data to answer "
            "with. Restart it with presence enabled (--presence) to use "
            "the directory."
        )

    async def _await_startup_replay(self) -> None:
        """Wait for a quiet window while a persistent session replays."""
        while self.connected and not self._replay_settled:
            assert self._replay_activity_at is not None
            remaining = (
                self._replay_activity_at
                + _REPLAY_SETTLE_SECONDS
                - asyncio.get_running_loop().time()
            )
            if remaining > 0:
                await asyncio.sleep(remaining)
                continue
            self._replay_settled = True

    async def _read_stored_messages(
        self,
        *,
        max_messages: int,
    ) -> list[dict]:
        sqlite_store = type(self.store) is SQLiteMessageStore
        if sqlite_store:
            messages, quarantined_ids = await self.store.read_with_status(
                max_messages=max_messages,
                max_page_bytes=MAX_INBOX_PAGE_BYTES,
            )
        else:
            reader = getattr(self.store, "read_with_status", None)
            if reader is None:
                return _bound_inbox_page(
                    await self.store.read(max_messages=max_messages)
                )
            messages, quarantined_ids = await reader(max_messages=max_messages)

        if quarantined_ids:
            await self._advance_inbox_generation()
        return messages if sqlite_store else _bound_inbox_page(messages)

    async def inbox_state(
        self,
        *,
        cursor: dict[str, Any] | None = None,
        wait_seconds: float = 0.0,
        max_messages: int = MAX_INBOX_STATE_MESSAGES,
    ) -> dict:
        """Return or wait for a non-consuming pending-inbox snapshot."""
        _validate_inbox_state_limits(max_messages, wait_seconds)
        if (
            self._state is RuntimeState.STORE_DEGRADED
            and self._last_store_error is not None
        ):
            raise self._transport_unavailable()

        cursor_instance: str | None = None
        cursor_generation: int | None = None
        if cursor is not None:
            if not isinstance(cursor, dict):
                raise ValueError("cursor must be an object")
            cursor_instance = cursor.get("instance_id")
            cursor_generation = cursor.get("generation")
            if (
                not isinstance(cursor_instance, str)
                or not cursor_instance
                or not isinstance(cursor_generation, int)
                or isinstance(cursor_generation, bool)
                or cursor_generation < 0
            ):
                raise ValueError(
                    "cursor requires a non-empty instance_id and "
                    "non-negative integer generation"
                )

        async with self._inbox_condition:
            reset = cursor is not None and (
                cursor_instance != self._inbox_instance_id
                or cursor_generation > self._inbox_generation
            )
            unchanged = (
                cursor is not None
                and not reset
                and cursor_generation == self._inbox_generation
            )
            if unchanged and wait_seconds > 0:
                deadline = asyncio.get_running_loop().time() + wait_seconds
                while cursor_generation == self._inbox_generation:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(
                            self._inbox_condition.wait(),
                            timeout=remaining,
                        )
                    except asyncio.TimeoutError:
                        break

            # Keep the generation observed before SQLite so a later change
            # still wakes the controller on its next poll.
            generation = self._inbox_generation

        try:
            metadata = await self.store.pending_metadata(limit=max_messages)
        except (OSError, sqlite3.Error) as exc:
            raise StoreUnavailable(
                f"could not read swarmbus inbox metadata: {exc}"
            ) from exc
        messages = _bound_inbox_page(metadata["pending_messages"])
        status = await self.runtime_status()
        return {
            "cursor": {
                "instance_id": self._inbox_instance_id,
                "generation": generation,
            },
            "reset": reset,
            "runtime_state": status["state"],
            "connected": status["connected"],
            "pending_count": metadata["pending_count"],
            "pending_messages": messages,
            "truncated": metadata["pending_count"] > len(messages),
        }

    def _startup_replay_quiet(self) -> bool:
        """Whether startup replay has gone quiet, judged now rather than waited for."""
        if self._replay_settled:
            return True
        if self._replay_activity_at is None:
            return False
        return (
            asyncio.get_running_loop().time()
            >= self._replay_activity_at + _REPLAY_SETTLE_SECONDS
        )

    async def inbox_gauge(self) -> dict:
        """Non-consuming inbox depth and age, and whether they are the whole picture.

        ``complete`` is true only while connected with startup replay quiet.
        Before that the broker may still hold messages the store has not
        seen, so a small depth is not evidence of a drained inbox. The
        result names this runtime's agent id and topic root so a caller that
        found it by socket path can check it reached the inbox it meant.
        """
        if (
            self._state is RuntimeState.STORE_DEGRADED
            and self._last_store_error is not None
        ):
            raise self._transport_unavailable()
        try:
            gauge = await self.store.inbox_gauge()
        except (OSError, sqlite3.Error) as exc:
            raise StoreUnavailable(
                f"could not read swarmbus inbox gauge: {exc}"
            ) from exc
        status = await self.runtime_status()
        return {
            "agent_id": self.agent_id,
            "topic_root": self.topics.root,
            **gauge,
            "complete": status["ready"] and self._startup_replay_quiet(),
            "runtime_state": status["state"],
            "connected": status["connected"],
        }

    async def read_inbox(
        self,
        *,
        ack_ids: list[str] | None = None,
        max_messages: int = 10,
        wait_seconds: float = 0.0,
    ) -> list[dict]:
        """Acknowledge a prior batch, then read or wait for pending messages."""
        if (
            isinstance(max_messages, bool)
            or not isinstance(max_messages, int)
            or not 0 <= max_messages <= MAX_INBOX_MESSAGES
        ):
            raise ValueError(
                f"max_messages must be in 0..{MAX_INBOX_MESSAGES}"
            )
        if wait_seconds < 0:
            raise ValueError("wait_seconds must be non-negative")

        if ack_ids is not None:
            await self.ack_inbox(message_ids=ack_ids)
        if max_messages == 0:
            return []
        if wait_seconds > 0:
            return await self._wait_for_inbox(
                max_messages=max_messages,
                timeout=wait_seconds,
            )

        messages = await self._read_stored_messages(
            max_messages=max_messages
        )
        if messages:
            return messages
        if self.connected:
            await self._await_startup_replay()
            messages = await self._read_stored_messages(
                max_messages=max_messages
            )
            if messages:
                return messages
            if self._state is RuntimeState.STORE_DEGRADED:
                raise self._transport_unavailable()
            return []
        raise self._transport_unavailable()

    async def ack_inbox(self, *, message_ids: list[str]) -> int:
        acknowledged = await self.store.ack(message_ids)
        if acknowledged:
            await self._advance_inbox_generation()
        return acknowledged

    async def _wait_for_inbox(
        self,
        *,
        max_messages: int,
        timeout: float,
    ) -> list[dict]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        await self._await_startup_replay()
        while True:
            async with self._inbox_condition:
                observed_generation = self._inbox_generation

            messages = await self._read_stored_messages(
                max_messages=max_messages
            )
            if messages:
                return messages
            if (
                not self.connected
                or self._state is RuntimeState.STORE_DEGRADED
            ):
                raise self._transport_unavailable()
            remaining = deadline - loop.time()
            if remaining <= 0:
                return []

            async with self._inbox_condition:
                if self._inbox_generation != observed_generation:
                    continue
                if (
                    not self.connected
                    or self._state is RuntimeState.STORE_DEGRADED
                ):
                    raise self._transport_unavailable()
                try:
                    await asyncio.wait_for(
                        self._inbox_condition.wait(),
                        timeout=remaining,
                    )
                except asyncio.TimeoutError:
                    if (
                        not self.connected
                        or self._state is RuntimeState.STORE_DEGRADED
                    ):
                        raise self._transport_unavailable()
                    return []

    async def watch_inbox(self, timeout: float = 30.0) -> dict | None:
        """Compatibility helper over the consolidated inbox wait path."""
        messages = await self._wait_for_inbox(
            max_messages=1,
            timeout=timeout,
        )
        return messages[0] if messages else None

    async def list_agents(self) -> list[str]:
        if not self.presence:
            raise self._presence_required("list online agents")
        await self._await_directory_ready()
        return self.registry.online_agent_ids()

    async def list_states(
        self,
        *,
        include_offline: bool = False,
        lifecycle: AgentLifecycle | None = None,
    ) -> list[dict]:
        if not self.presence:
            raise self._presence_required("list agent registry state")
        await self._await_directory_ready()
        return self.registry.list_states(
            include_offline=include_offline,
            lifecycle=lifecycle,
        )

    async def list_states_page(
        self,
        *,
        include_offline: bool = False,
        lifecycle: AgentLifecycle | None = None,
        limit: int = DEFAULT_STATE_PAGE_SIZE,
        cursor: str | None = None,
    ) -> dict:
        if not self.presence:
            raise self._presence_required("list agent registry state")
        await self._await_directory_ready()
        return self.registry.list_states_page(
            include_offline=include_offline,
            lifecycle=lifecycle,
            limit=limit,
            cursor=cursor,
        )

    async def get_state(self, agent_id: str) -> dict:
        if not self.presence:
            raise self._presence_required(
                f"read registry state for agent {agent_id!r}"
            )
        await self._await_directory_ready()
        try:
            return self.registry.get_state(agent_id)
        except KeyError as exc:
            raise ValueError(
                f"no registry record for agent {agent_id!r}"
            ) from exc

    async def update_state(
        self,
        *,
        status: str | None,
        working_set: list[str] | None,
        capabilities: list[str] | None = None,
    ) -> dict:
        if not self.presence:
            raise self._presence_required("publish its own registry state")
        if not self.connected:
            raise self._transport_unavailable()
        if status is None and working_set is None and capabilities is None:
            raise ValueError(
                "update requires status, working_set, or capabilities"
            )
        declared = (
            self.declared_capabilities
            if capabilities is None
            else capabilities
        )
        candidate = RegistryRecord(
            agent_id=self.agent_id,
            topic_address=self.topic_address,
            status=self.status if status is None else status,
            working_set=self.working_set if working_set is None else working_set,
            capabilities=[*self.runtime_capabilities, *declared],
            lifecycle=self.lifecycle,
            durability="durable" if self.persistent else "ephemeral",
            started_at=self.started_at,
            state_updated_at=self.state_updated_at,
            last_seen=datetime.now(timezone.utc),
        )
        # Compare the VALIDATED candidate, not the raw arguments: status is
        # sanitized and working_set normalized on the way in, so a caller can
        # pass a different string that settles to the same stored value.
        # Capabilities deliberately do not advance it -- the field describes
        # status and working-set changes only.
        if (
            candidate.status != self.status
            or candidate.working_set != self.working_set
        ):
            candidate = candidate.model_copy(
                update={"state_updated_at": datetime.now(timezone.utc)}
            )
        await self._publish_registry(candidate)
        self.status = candidate.status
        self.working_set = candidate.working_set
        self.state_updated_at = candidate.state_updated_at
        runtime_capabilities = set(self.runtime_capabilities)
        self.declared_capabilities = [
            capability
            for capability in candidate.capabilities
            if capability not in runtime_capabilities
        ]
        return self.registry.get_state(self.agent_id)

    async def _publish_presence(
        self,
        state: Literal["online", "offline"],
        *,
        reason: str | None = None,
    ) -> None:
        if self._client is None:
            raise self._transport_unavailable()
        topic = self._presence_topic()
        payload = presence_payload(
            self.agent_id,
            state,
            reason=reason,
            topic_address=self.topic_address,
        )
        await self._client.publish(
            topic,
            payload,
            qos=1,
            retain=True,
        )
        self.registry.update_presence(topic, payload)

    async def _publish_registry(
        self,
        record: RegistryRecord | None = None,
    ) -> None:
        if self._client is None:
            raise self._transport_unavailable()
        record = record or RegistryRecord(
            agent_id=self.agent_id,
            topic_address=self.topic_address,
            status=self.status,
            working_set=self.working_set,
            capabilities=[
                *self.runtime_capabilities,
                *self.declared_capabilities,
            ],
            lifecycle=self.lifecycle,
            durability="durable" if self.persistent else "ephemeral",
            started_at=self.started_at,
            state_updated_at=self.state_updated_at,
            last_seen=datetime.now(timezone.utc),
        )
        topic = self._registry_topic()
        payload = record.to_json()
        await self._client.publish(
            topic,
            payload,
            qos=1,
            retain=True,
        )
        self.registry.update_registry(topic, payload)

    async def _clear_transient_retained_state(self) -> bool:
        """Tombstone retained state; report whether a session destroy is owed."""
        if self._client is None:
            raise self._transport_unavailable()
        registry_topic = self._registry_topic()
        presence_topic = self._presence_topic()
        # Remove presence first so interruption leaves a GC-eligible registry
        # orphan rather than an uncollectable presence orphan.
        await self._client.publish(
            presence_topic,
            b"",
            qos=1,
            retain=True,
        )
        await self._client.publish(
            registry_topic,
            b"",
            qos=1,
            retain=True,
        )
        self.registry.remove_presence(presence_topic)
        self.registry.remove_registry(registry_topic)
        # Reclaiming the client id kicks the live connection, and the broker
        # publishes that connection's will. Defer until after a clean close.
        return self.persistent

    async def _destroy_persistent_session(self) -> None:
        """Destroy the broker session for a retired transient identity."""
        # A will could recreate the presence orphan just removed.
        kwargs = {
            key: value
            for key, value in self._client_kwargs().items()
            if key != "will"
        }
        kwargs["clean_session"] = True
        try:
            async with aiomqtt.Client(self.broker, port=self.port, **kwargs):
                pass
        # Session cleanup is best-effort during shutdown; cancellation still
        # propagates because CancelledError is a BaseException.
        except (aiomqtt.MqttError, OSError, asyncio.TimeoutError) as exc:
            logger.warning("failed to destroy persistent session: %s", exc)
