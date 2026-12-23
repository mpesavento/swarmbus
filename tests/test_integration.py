# tests/test_integration.py
"""End-to-end tests against a real mosquitto broker (via the
`mosquitto_broker` session fixture in conftest.py).

These tests exercise the wire protocol, retained-message semantics, and
handler side-effects -- things mocks cannot verify. Each test spins up
agents, drives a scenario, then cancels listeners cleanly.

Scenarios not yet covered (deliberately -- see README or issues):
  * Reconnect after unclean broker restart -- unit-tested in test_bus.py
  * LWT on unclean TCP abort -- cannot reliably force from test code
"""
import asyncio
import inspect
import json
import os
import sqlite3
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiomqtt
import pytest

from swarmbus.archive import SQLiteArchive, SQLiteMessageStore
from swarmbus.bus import AgentBus
from swarmbus.handlers.base import BaseHandler
from swarmbus._compat import asyncio_timeout
from swarmbus.handlers.direct_invoke import DirectInvocationHandler
from swarmbus.handlers.file_bridge import FileBridgeHandler
from swarmbus.maintenance import RegistryMaintenance
from swarmbus.mcp_server import create_mcp_app
from swarmbus.message import AgentMessage
from swarmbus.registry import PresenceRecord, RegistryRecord
from swarmbus.runtime import ManagedMCPRuntime, PresenceRequiredError
from swarmbus.topics import DEFAULT_TOPICS, TopicMap


class CollectingHandler(BaseHandler):
    def __init__(self):
        self.received: list[AgentMessage] = []
        self._event = asyncio.Event()

    async def handle(self, msg: AgentMessage) -> None:
        self.received.append(msg)
        self._event.set()

    async def wait_for_message(self, timeout: float = 3.0) -> None:
        await asyncio.wait_for(self._event.wait(), timeout=timeout)
        self._event.clear()


async def _stop(task: asyncio.Task) -> None:
    """Cancel a listen task and swallow the resulting CancelledError/MqttError."""
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


async def _clear_retained(host: str, port: int, topics: list[str]) -> None:
    """Publish empty retained payloads to clear state between tests.

    Retained messages survive broker restarts and can leak between tests
    when the session-scoped broker fixture is shared. This is idempotent.
    """
    async with aiomqtt.Client(host, port=port) as client:
        for topic in topics:
            await client.publish(topic, payload=b"", qos=1, retain=True)


async def _read_retained(
    host: str,
    port: int,
    topics: list[str],
    *,
    settle: float = 0.5,
    window: float = 1.0,
) -> dict[str, bytes]:
    """Snapshot retained payloads for the given topics.

    A cleared topic delivers nothing, so a missing key means tombstoned.
    The collection window outlasts the settle delay so a broker-side
    publish that lands late (a Last Will) still registers.
    """
    await asyncio.sleep(settle)
    seen: dict[str, bytes] = {}
    async with aiomqtt.Client(host, port=port) as client:
        for topic in topics:
            await client.subscribe(topic, qos=1)
        try:
            async with asyncio_timeout(window):
                async for msg in client.messages:
                    seen[str(msg.topic)] = msg.payload
        except asyncio.TimeoutError:
            pass
    return seen


def _describe_retained(retained: dict[str, bytes]) -> str:
    return json.dumps(
        {topic: payload.decode() for topic, payload in retained.items()},
        indent=2,
        sort_keys=True,
    )


async def _start_listener(bus: AgentBus) -> asyncio.Task:
    """Start a listener after proving its subscriptions are active."""
    handlers = bus._handlers
    ready = CollectingHandler()
    bus._handlers = [ready]

    async def listen_and_clear_probe() -> None:
        try:
            await bus.listen()
        finally:
            await _clear_retained(
                bus.broker,
                bus.port,
                [bus.topics.inbox(bus.agent_id)],
            )

    task = asyncio.create_task(listen_and_clear_probe())
    probe = AgentBus(
        agent_id="readiness",
        broker=bus.broker,
        port=bus.port,
        retain=True,
        topics=bus.topics,
    )
    try:
        await probe.send(to=bus.agent_id, subject="ready", body="ready")
        await ready.wait_for_message()
    except BaseException:
        await _stop(task)
        raise
    finally:
        bus._handlers = handlers
    return task


@pytest.fixture
async def listening_agent(mosquitto_broker):
    """Start listeners and clean up their retained presence."""
    host, port = mosquitto_broker
    started: list[tuple[str, asyncio.Task]] = []

    async def start(agent_id, *handlers, **kwargs):
        bus = AgentBus(agent_id=agent_id, broker=host, port=port, **kwargs)
        task = await _start_listener(bus)
        for handler in handlers:
            bus.register_handler(handler)
        started.append((agent_id, task))
        return bus

    yield start

    for _, task in reversed(started):
        await _stop(task)
    await _clear_retained(
        host,
        port,
        [
            topic
            for agent_id, _ in started
            for topic in (
                DEFAULT_TOPICS.inbox(agent_id),
                DEFAULT_TOPICS.presence(agent_id),
            )
        ],
    )


@pytest.mark.asyncio
async def test_send_receive_roundtrip(mosquitto_broker, listening_agent):
    host, port = mosquitto_broker
    handler = CollectingHandler()
    await listening_agent("sparrow", handler)

    sender = AgentBus(agent_id="wren", broker=host, port=port, retain=False)
    await sender.send(to="sparrow", subject="ping", body="hello from wren")
    await handler.wait_for_message(timeout=3.0)

    assert len(handler.received) == 1
    msg = handler.received[0]
    assert msg.from_agent == "wren"
    assert msg.subject == "ping"
    assert msg.body == "hello from wren"


@pytest.mark.asyncio
async def test_a_topic_root_keeps_two_fleets_apart_on_one_broker(mosquitto_broker):
    """One agent id under two roots: each hears only its own root's directed
    messages, and a broadcast reaches both."""
    host, port = mosquitto_broker
    fleet = TopicMap(root="fleet")
    h_plain, h_fleet = CollectingHandler(), CollectingHandler()

    plain = AgentBus(agent_id="sparrow", broker=host, port=port)
    rooted = AgentBus(agent_id="sparrow", broker=host, port=port, topics=fleet)
    plain.register_handler(h_plain)
    rooted.register_handler(h_fleet)
    plain_sender = AgentBus(agent_id="wren", broker=host, port=port)
    rooted_sender = AgentBus(
        agent_id="wren", broker=host, port=port, topics=fleet
    )

    t_plain = await _start_listener(plain)
    t_rooted = await _start_listener(rooted)
    try:
        await rooted_sender.send(to="sparrow", subject="rooted", body="x")
        await h_fleet.wait_for_message(timeout=3.0)
        await plain_sender.send(to="sparrow", subject="plain", body="x")
        await h_plain.wait_for_message(timeout=3.0)

        # The unrooted listener was connected when the rooted message went
        # out, and received only the later, unrooted one.
        assert [m.subject for m in h_plain.received] == ["plain"]
        assert [m.subject for m in h_fleet.received] == ["rooted"]

        await rooted_sender.send(to="broadcast", subject="all", body="x")
        await asyncio.gather(
            h_plain.wait_for_message(timeout=3.0),
            h_fleet.wait_for_message(timeout=3.0),
        )
        assert h_plain.received[-1].subject == "all"
        assert h_fleet.received[-1].subject == "all"
    finally:
        await _stop(t_plain)
        await _stop(t_rooted)
        await _clear_retained(host, port, [
            topic
            for topics in (DEFAULT_TOPICS, fleet)
            for topic in (
                topics.presence("sparrow"),
                topics.registry("sparrow"),
            )
        ])


@pytest.mark.asyncio
async def test_markdown_body_preserved(mosquitto_broker, listening_agent):
    host, port = mosquitto_broker
    handler = CollectingHandler()
    await listening_agent("sparrow", handler)

    sender = AgentBus(agent_id="wren", broker=host, port=port, retain=False)
    body = "# Report\n```python\nprint('hi')\n```\n> Note: tested."

    await sender.send(
        to="sparrow", subject="report",
        body=body, content_type="text/markdown",
    )
    await handler.wait_for_message(timeout=3.0)

    assert handler.received[0].body == body
    assert handler.received[0].content_type == "text/markdown"


# ---------------------------------------------------------------------------
# Protocol-level e2e
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_broadcast_delivered_to_all_subscribers(mosquitto_broker):
    """One `to='broadcast'` publish must reach every listening agent."""
    host, port = mosquitto_broker
    h_a, h_b = CollectingHandler(), CollectingHandler()

    agent_a = AgentBus(agent_id="alpha", broker=host, port=port, retain=False)
    agent_b = AgentBus(agent_id="beta", broker=host, port=port, retain=False)
    agent_a.register_handler(h_a)
    agent_b.register_handler(h_b)

    sender = AgentBus(agent_id="gamma", broker=host, port=port, retain=False)

    t_a = await _start_listener(agent_a)
    t_b = await _start_listener(agent_b)

    try:
        await sender.send(to="broadcast", subject="all-hands", body="everyone read this")
        await asyncio.gather(
            h_a.wait_for_message(timeout=3.0),
            h_b.wait_for_message(timeout=3.0),
        )
        assert h_a.received[0].body == "everyone read this"
        assert h_b.received[0].body == "everyone read this"
        assert h_a.received[0].to == "broadcast"
    finally:
        await _stop(t_a)
        await _stop(t_b)
        await _clear_retained(host, port, [
            "agents/alpha/presence", "agents/beta/presence",
        ])


@pytest.mark.asyncio
async def test_reply_to_roundtrip(mosquitto_broker):
    """A sends with reply_to=A; B receives, replies via reply_to; A gets reply."""
    host, port = mosquitto_broker
    h_a, h_b = CollectingHandler(), CollectingHandler()

    agent_a = AgentBus(agent_id="ayy", broker=host, port=port, retain=False)
    agent_a.register_handler(h_a)
    agent_b = AgentBus(agent_id="bee", broker=host, port=port, retain=False)
    agent_b.register_handler(h_b)

    t_a = await _start_listener(agent_a)
    t_b = await _start_listener(agent_b)

    try:
        # A asks B a question, stamped with reply_to
        await agent_a.send(
            to="bee", subject="question",
            body="what's the ETA?", reply_to="ayy",
        )
        await h_b.wait_for_message(timeout=3.0)

        inbound = h_b.received[0]
        assert inbound.reply_to == "ayy"

        # B replies to the reply_to address
        await agent_b.send(
            to=inbound.reply_to,
            subject=f"re: {inbound.subject}",
            body="ETA 2026-04-20",
        )
        await h_a.wait_for_message(timeout=3.0)

        reply = h_a.received[0]
        assert reply.from_agent == "bee"
        assert reply.subject == "re: question"
        assert reply.body == "ETA 2026-04-20"
    finally:
        await _stop(t_a)
        await _stop(t_b)
        await _clear_retained(host, port, [
            "agents/ayy/presence", "agents/bee/presence",
        ])


@pytest.mark.asyncio
async def test_persistent_client_multiple_sends(mosquitto_broker):
    """`async with AgentBus()` reuses one client across sends; all arrive."""
    host, port = mosquitto_broker
    handler = CollectingHandler()
    received_bodies: list[str] = []

    class _AllMessages(BaseHandler):
        async def handle(self, msg: AgentMessage) -> None:
            received_bodies.append(msg.body)
            handler._event.set()  # reuse event for progress

    receiver = AgentBus(agent_id="rx", broker=host, port=port, retain=False)
    receiver.register_handler(_AllMessages())

    t = await _start_listener(receiver)

    try:
        async with AgentBus(agent_id="tx", broker=host, port=port) as sender:
            for i in range(5):
                await sender.send(to="rx", subject=f"m{i}", body=f"body-{i}")

        # Wait until all 5 arrive (or timeout at 3s)
        deadline = asyncio.get_event_loop().time() + 3.0
        while len(received_bodies) < 5 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.05)

        assert received_bodies == [f"body-{i}" for i in range(5)]
    finally:
        await _stop(t)
        await _clear_retained(host, port, ["agents/rx/presence"])


@pytest.mark.asyncio
async def test_durable_runtime_replays_offline_delivery_across_restarts(
    mosquitto_broker,
    tmp_path,
):
    """A persistent consumer must durably receive an offline delivery."""
    host, port = mosquitto_broker
    state_path = tmp_path / "consumer.sqlite3"
    runtimes: list[ManagedMCPRuntime] = []

    def new_runtime() -> ManagedMCPRuntime:
        runtime = ManagedMCPRuntime(
            agent_id="consumer",
            broker=host,
            port=port,
            persistent=True,
            presence=True,
            state_path=state_path,
        )
        runtimes.append(runtime)
        return runtime

    try:
        subscriber = new_runtime()
        await subscriber.start()
        await subscriber.wait_until_ready()
        await subscriber.stop()

        sender = AgentBus(
            agent_id="sender",
            broker=host,
            port=port,
            retain=False,
        )
        await sender.send(
            to="consumer",
            subject="offline",
            body="queued while receiver was offline",
        )

        replayer = new_runtime()
        await replayer.start()
        await replayer.wait_until_ready()

        deadline = asyncio.get_running_loop().time() + 3.0
        unread = 0
        while asyncio.get_running_loop().time() < deadline:
            with sqlite3.connect(state_path) as db:
                unread = db.execute(
                    """SELECT COUNT(*) FROM inbox_messages
                       WHERE acknowledged_at IS NULL"""
                ).fetchone()[0]
            if unread == 1:
                break
            await asyncio.sleep(0.05)
        assert unread == 1

        await replayer.stop()

        drainer = new_runtime()
        await drainer.start()
        await drainer.wait_until_ready()
        app = create_mcp_app(drainer)
        messages = await app._tool_fns["read_inbox"]()

        assert len(messages) == 1
        assert messages[0]["from"] == "sender"
        assert messages[0]["to"] == "consumer"
        assert messages[0]["subject"] == "offline"
        assert messages[0]["body"] == "queued while receiver was offline"
    finally:
        for runtime in reversed(runtimes):
            await runtime.stop()
        async with aiomqtt.Client(
            host,
            port=port,
            identifier="swarmbus-consumer",
            clean_session=True,
        ):
            pass
        await _clear_retained(
            host,
            port,
            [
                DEFAULT_TOPICS.registry("consumer"),
                DEFAULT_TOPICS.presence("consumer"),
            ],
        )


@pytest.mark.asyncio
async def test_durable_runtime_redelivers_after_first_store_failure(
    mosquitto_broker,
    tmp_path,
):
    """A failed persistent write must remain unacked and redeliver exactly once."""
    host, port = mosquitto_broker
    state_path = tmp_path / "receiver.sqlite3"

    class _FailOnceStore(SQLiteMessageStore):
        def __init__(self, path):
            super().__init__(path)
            self.attempts = 0

        async def store(
            self,
            msg,
            *,
            source_topic,
            received_at=None,
            sender_provenance=None,
        ):
            self.attempts += 1
            if self.attempts == 1:
                raise sqlite3.OperationalError("injected first-write failure")
            return await super().store(
                msg,
                source_topic=source_topic,
                received_at=received_at,
                sender_provenance=sender_provenance,
            )

    store = _FailOnceStore(state_path)
    runtime = ManagedMCPRuntime(
        agent_id="receiver",
        broker=host,
        port=port,
        persistent=True,
        presence=True,
        state_path=state_path,
        store=store,
    )
    try:
        await runtime.start()
        await runtime.wait_until_ready()
        sender = AgentBus(
            agent_id="sender",
            broker=host,
            port=port,
            retain=False,
        )
        await sender.send(
            to="receiver",
            subject="retry",
            body="commit after broker redelivery",
        )

        deadline = asyncio.get_running_loop().time() + 5.0
        row_count = 0
        while asyncio.get_running_loop().time() < deadline:
            with sqlite3.connect(state_path) as db:
                row_count = db.execute(
                    "SELECT COUNT(*) FROM inbox_messages"
                ).fetchone()[0]
            if store.attempts >= 2 and row_count == 1:
                break
            await asyncio.sleep(0.05)

        assert store.attempts >= 2
        assert row_count == 1
        messages = await runtime.read_inbox()
        assert len(messages) == 1
        assert messages[0]["body"] == "commit after broker redelivery"
    finally:
        await runtime.stop()
        async with aiomqtt.Client(
            host,
            port=port,
            identifier="swarmbus-receiver",
            clean_session=True,
        ):
            pass
        await _clear_retained(
            host,
            port,
            [
                DEFAULT_TOPICS.registry("receiver"),
                DEFAULT_TOPICS.presence("receiver"),
            ],
        )


@pytest.mark.asyncio
async def test_retained_presence_late_subscriber(mosquitto_broker):
    """Late subscriber to agents/+/presence must see who's currently online."""
    host, port = mosquitto_broker

    agent = AgentBus(agent_id="earlybird", broker=host, port=port, retain=False)
    t = await _start_listener(agent)

    try:
        # A separate client subscribes *after* agent is online.
        seen: dict[str, str] = {}
        async with aiomqtt.Client(host, port=port) as client:
            await client.subscribe("agents/+/presence", qos=0)
            try:
                async with asyncio_timeout(1.0):
                    async for msg in client.messages:
                        data = json.loads(msg.payload)
                        seen[data["agent_id"]] = data["state"]
                        if "earlybird" in seen:
                            break
            except asyncio.TimeoutError:
                pass

        assert seen.get("earlybird") == "online"
    finally:
        await _stop(t)
        await _clear_retained(
            host,
            port,
            [
                DEFAULT_TOPICS.registry("earlybird"),
                DEFAULT_TOPICS.presence("earlybird"),
            ],
        )


@pytest.mark.asyncio
async def test_agent_state_mcp_tool_sees_online_agents(
    mosquitto_broker,
    tmp_path,
):
    """End-to-end: the managed runtime exposes retained online presence."""
    host, port = mosquitto_broker

    a = AgentBus(agent_id="one", broker=host, port=port, retain=False)
    b = AgentBus(agent_id="two", broker=host, port=port, retain=False)
    t_a = await _start_listener(a)
    t_b = await _start_listener(b)

    runtime = ManagedMCPRuntime(
        agent_id="observer",
        broker=host,
        port=port,
        presence=True,
        heartbeat_seconds=0.02,
        state_path=tmp_path / "observer.sqlite3",
    )
    try:
        await runtime.start()
        await runtime.wait_until_ready()
        app = create_mcp_app(runtime)
        for _ in range(20):
            states = await app._tool_fns["agent_state"](action="list")
            result = {state["agent_id"] for state in states["items"]}
            if {"one", "two", "observer"}.issubset(result):
                break
            await asyncio.sleep(0.05)
        assert {"one", "two", "observer"}.issubset(result)

        observer = await app._tool_fns["agent_state"](
            action="get",
            agent_id="observer",
        )
        first_heartbeat = observer["last_seen"]
        for _ in range(20):
            await asyncio.sleep(0.01)
            observer = await app._tool_fns["agent_state"](
                action="get",
                agent_id="observer",
            )
            if observer["last_seen"] > first_heartbeat:
                break
        assert observer["last_seen"] > first_heartbeat
        assert observer["online"] is True
        assert observer["lifecycle"] == "named"
        assert observer["durability"] == "ephemeral"

        states = await app._tool_fns["agent_state"](action="list")
        assert sorted(
            state["agent_id"] for state in states["items"]
        ) == await runtime.list_agents()
    finally:
        await runtime.stop()
        await _stop(t_a)
        await _stop(t_b)
        await _clear_retained(host, port, [
            "agents/one/presence", "agents/two/presence",
            DEFAULT_TOPICS.registry("observer"),
            DEFAULT_TOPICS.presence("observer"),
        ])


@pytest.mark.asyncio
async def test_messaging_only_runtime_gets_no_directory_on_real_broker(
    mosquitto_broker,
    tmp_path,
):
    """Messaging-only runtimes exchange mail without directory state."""
    host, port = mosquitto_broker

    collected = CollectingHandler()
    peer = AgentBus(
        agent_id="visible-peer",
        broker=host,
        port=port,
        retain=False,
    )
    peer.register_handler(collected)
    listener = await _start_listener(peer)

    runtime = ManagedMCPRuntime(
        agent_id="quiet-peer",
        broker=host,
        port=port,
        state_path=tmp_path / "quiet-peer.sqlite3",
    )
    try:
        await runtime.start()
        await runtime.wait_until_ready()
        app = create_mcp_app(runtime)

        await app._tool_fns["send_message"](
            to="visible-peer",
            subject="still routable",
            body="messaging survives the directory refusal",
        )
        await collected.wait_for_message(timeout=5.0)

        with pytest.raises(PresenceRequiredError):
            await runtime.list_agents()
        with pytest.raises(PresenceRequiredError):
            await app._tool_fns["agent_state"](action="list")

        assert collected.received[0].subject == "still routable"
        assert runtime.registry.list_states(include_offline=True) == []
    finally:
        await runtime.stop()
        await _stop(listener)
        await _clear_retained(host, port, [
            DEFAULT_TOPICS.presence("visible-peer"),
            DEFAULT_TOPICS.registry("quiet-peer"),
            DEFAULT_TOPICS.presence("quiet-peer"),
        ])


# ---------------------------------------------------------------------------
# Two-level topic addresses -- the broker's own wildcard and ACL matching
# ---------------------------------------------------------------------------

def _session(host, port, tmp_path, name, **kwargs) -> ManagedMCPRuntime:
    """Runtime for agent ``flock__<name>`` at the address ``flock/<name>``."""
    return ManagedMCPRuntime(
        agent_id=f"flock__{name}",
        topic_address=f"flock/{name}",
        broker=host,
        port=port,
        presence=True,
        state_path=tmp_path / f"{name}.sqlite3",
        **kwargs,
    )


def _address_topics(
    name: str, topics: TopicMap = DEFAULT_TOPICS
) -> tuple[str, str]:
    """Presence and registry topics of ``_session(name)``."""
    build = {"topic_address": f"flock/{name}"}
    agent_id = f"flock__{name}"
    return topics.presence(agent_id, **build), topics.registry(agent_id, **build)


async def _until_seen(
    runtime: ManagedMCPRuntime, agent_id: str, timeout: float = 5.0
) -> dict:
    """Wait for ``agent_id`` to reach ``runtime``'s directory."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        try:
            return await runtime.get_state(agent_id)
        except ValueError:
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_one_and_two_level_agents_find_and_reach_each_other(
    mosquitto_broker,
    tmp_path,
):
    """Neither is told where the other lives. Each reads it from the
    directory, which only fills if the broker matches both layouts."""
    host, port = mosquitto_broker
    finch = _session(host, port, tmp_path, "finch", lifecycle="transient")
    plain = ManagedMCPRuntime(
        agent_id="one-level-peer",
        broker=host,
        port=port,
        presence=True,
        state_path=tmp_path / "one-level-peer.sqlite3",
    )
    finch_topics = _address_topics("finch")
    try:
        for runtime in (finch, plain):
            await runtime.start()
            await runtime.wait_until_ready()

        seen = await _until_seen(plain, "flock__finch")
        assert seen["topic_address"] == "flock/finch"
        await plain.send_message(to="flock__finch", subject="down", body="x")
        inbound = await finch.read_inbox(wait_seconds=5)
        assert [(m["from"], m["subject"]) for m in inbound] == [
            ("one-level-peer", "down")
        ]

        seen = await _until_seen(finch, "one-level-peer")
        assert "topic_address" not in seen
        await finch.send_message(
            to="one-level-peer",
            subject="up",
            body="x",
            in_reply_to=inbound[0]["id"],
        )
        reply = await plain.read_inbox(wait_seconds=5)
        assert [(m["from"], m["subject"]) for m in reply] == [
            ("flock__finch", "up")
        ]

        # `swarmbus list` reads presence alone, with no registry record.
        listed = await AgentBus.probe(host, port).list_agents()
        assert {"flock__finch", "one-level-peer"} <= set(listed)

        await finch.stop()
        retained = await _read_retained(host, port, list(finch_topics))
        assert retained == {}, (
            "transient shutdown left retained state at its address: "
            f"{_describe_retained(retained)}"
        )
    finally:
        await finch.stop()
        await plain.stop()
        await _clear_retained(host, port, [
            *finch_topics,
            DEFAULT_TOPICS.presence("one-level-peer"),
            DEFAULT_TOPICS.registry("one-level-peer"),
        ])


@pytest.mark.asyncio
async def test_per_session_acl_tells_one_logins_sessions_apart(
    mosquitto_acl_broker,
    tmp_path,
):
    """Two sessions share a login. Each takes its client id from its topic
    address, which is all the broker has to grant them separate topics."""
    host, port = mosquitto_acl_broker
    shared_login = {"username": "flock", "lifecycle": "transient"}
    wren = _session(host, port, tmp_path, "wren", **shared_login)
    lark = _session(host, port, tmp_path, "lark", **shared_login)
    wren_presence, _ = _address_topics("wren")
    try:
        for runtime in (wren, lark):
            await runtime.start()
            await runtime.wait_until_ready()

        # lark can only know of wren if the broker let wren announce itself.
        await _until_seen(lark, "flock__wren")
        await lark.send_message(to="flock__wren", subject="hello", body="x")
        inbound = await wren.read_inbox(wait_seconds=5)
        assert [(m["from"], m["subject"]) for m in inbound] == [
            ("flock__lark", "hello")
        ]

        # Control: the same login under another client id may not write
        # wren's presence, so the grant is per session and is enforced.
        async with aiomqtt.Client(
            host, port=port, username="flock", identifier="magpie"
        ) as other_session:
            await other_session.publish(
                wren_presence, b"", qos=1, retain=True
            )
        retained = await _read_retained(host, port, [wren_presence])
        assert wren_presence in retained
    finally:
        await wren.stop()
        await lark.stop()


@pytest.mark.asyncio
async def test_per_session_acl_does_not_admit_a_persistent_session(
    mosquitto_acl_broker,
    tmp_path,
):
    """A persistent session keeps the client id ``swarmbus-<agent-id>`` at
    any address, so a grant keyed on the address passes it by. The live
    session beside it shows the same broker admitting one that matches."""
    host, port = mosquitto_acl_broker
    shared_login = {"username": "flock", "lifecycle": "transient"}
    live = _session(host, port, tmp_path, "swift", **shared_login)
    durable = _session(
        host, port, tmp_path, "owl", persistent=True, **shared_login
    )
    live_presence, live_registry = _address_topics("swift")
    durable_topics = _address_topics("owl")
    try:
        for runtime in (live, durable):
            await runtime.start()
            await runtime.wait_until_ready()

        retained = await _read_retained(
            host, port, [live_presence, live_registry, *durable_topics]
        )
        assert set(retained) == {live_presence, live_registry}, (
            _describe_retained(retained)
        )
    finally:
        await durable.stop()
        await live.stop()


@pytest.mark.asyncio
async def test_per_session_acl_keeps_one_login_out_of_anothers_session(
    mosquitto_acl_broker,
):
    """A second login may not take another login's session by client id.

    A client id is only ever what the client claims, so the grant is anchored
    on the authenticated login: ``agents/%u/%c/...`` puts ``roost`` connecting
    as ``wren`` on its own topics and never on ``flock``'s.
    """
    host, port = mosquitto_acl_broker
    presence, registry = _address_topics("wren")
    # An earlier test in this session-scoped broker leaves presence retained.
    await _clear_retained(host, port, [presence, registry])
    async with aiomqtt.Client(
        host, port=port, username="roost", identifier="wren"
    ) as other_login:
        await other_login.publish(presence, b"squatted", qos=1, retain=True)
        await other_login.publish(registry, b"squatted", qos=1, retain=True)
    retained = await _read_retained(host, port, [presence, registry])
    assert retained == {}, _describe_retained(retained)


@pytest.mark.asyncio
async def test_registry_gc_collects_a_crashed_two_level_session_on_real_broker(
    mosquitto_broker,
    tmp_path,
):
    """A crash leaves the last registry record and the Last Will retained at
    the two-level address. GC is told neither the agent nor the address."""
    host, port = mosquitto_broker
    # A root of its own, so this GC collects nothing another test left.
    topics = TopicMap(root="address-gc")
    crashed = _session(
        host, port, tmp_path, "crashed", lifecycle="transient", topics=topics
    )
    presence_topic, registry_topic = _address_topics("crashed", topics)
    try:
        await crashed.start()
        await crashed.wait_until_ready()
        last_record = (
            await _read_retained(host, port, [registry_topic])
        )[registry_topic]
        will = crashed._client_kwargs()["will"]
        assert will.topic == presence_topic
        await crashed.stop()
        # The runtime's own bytes, put back where a crash would leave them.
        async with aiomqtt.Client(host, port=port) as client:
            await client.publish(
                registry_topic, last_record, qos=1, retain=True
            )
            await client.publish(
                presence_topic, will.payload, qos=1, retain=True
            )

        maintenance = RegistryMaintenance(
            broker=host,
            port=port,
            topics=topics,
            snapshot_seconds=0.2,
        )
        listed = await maintenance.list_registry(stale_after_seconds=60)
        assert [
            (identity.agent_id, identity.topic_address)
            for identity in listed.identities
        ] == [("flock__crashed", "flock/crashed")]

        report = await maintenance.gc_transient(
            now=datetime.now(timezone.utc) + timedelta(hours=1),
            stale_after_seconds=60,
            retention_seconds=300,
            batch_size=10,
        )

        assert report.deleted_agent_ids == ["flock__crashed"]
        retained = await _read_retained(
            host, port, [presence_topic, registry_topic]
        )
        assert retained == {}, _describe_retained(retained)
    finally:
        await crashed.stop()
        await _clear_retained(host, port, [presence_topic, registry_topic])


@pytest.mark.asyncio
async def test_registry_forget_retires_a_two_level_agent_on_real_broker(
    mosquitto_broker,
    tmp_path,
):
    """forget is given the agent id alone. Where its records are retained
    is for forget to find."""
    host, port = mosquitto_broker
    retired = _session(host, port, tmp_path, "retired")
    presence_topic, registry_topic = _address_topics("retired")
    try:
        await retired.start()
        await retired.wait_until_ready()
        await retired.stop()
        left_behind = await _read_retained(
            host, port, [presence_topic, registry_topic]
        )
        assert set(left_behind) == {presence_topic, registry_topic}

        maintenance = RegistryMaintenance(
            broker=host,
            port=port,
            snapshot_seconds=0.2,
        )
        report = await maintenance.forget("flock__retired")

        assert report.deleted is True
        retained = await _read_retained(
            host, port, [presence_topic, registry_topic]
        )
        assert retained == {}, _describe_retained(retained)
    finally:
        await retired.stop()
        await _clear_retained(host, port, [presence_topic, registry_topic])


# ---------------------------------------------------------------------------
# Handler e2e -- side effects on disk / DB / subprocess
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_file_bridge_handler_writes_to_disk(mosquitto_broker, tmp_path):
    """FileBridgeHandler appends received messages to a real file."""
    host, port = mosquitto_broker
    inbox = tmp_path / "inbox.md"

    receiver = AgentBus(agent_id="fb-rx", broker=host, port=port, retain=False)
    receiver.register_handler(FileBridgeHandler(str(inbox)))
    # Need a way to know the write landed -- add a barrier handler.
    barrier = CollectingHandler()
    receiver.register_handler(barrier)

    sender = AgentBus(agent_id="fb-tx", broker=host, port=port, retain=False)
    t = await _start_listener(receiver)

    try:
        await sender.send(to="fb-rx", subject="hello", body="written to disk")
        await barrier.wait_for_message(timeout=3.0)

        text = inbox.read_text()
        assert "written to disk" in text
        assert "From: fb-tx" in text
        assert "hello" in text
    finally:
        await _stop(t)
        await _clear_retained(host, port, ["agents/fb-rx/presence"])


@pytest.mark.asyncio
async def test_sqlite_archive_handler_persists_message(mosquitto_broker, tmp_path):
    """SQLiteArchive logs each received message to SQLite."""
    import sqlite3

    host, port = mosquitto_broker
    db_path = tmp_path / "archive.db"

    receiver = AgentBus(agent_id="sql-rx", broker=host, port=port, retain=False)
    receiver.register_handler(SQLiteArchive(str(db_path)))
    barrier = CollectingHandler()
    receiver.register_handler(barrier)

    sender = AgentBus(agent_id="sql-tx", broker=host, port=port, retain=False)
    t = await _start_listener(receiver)

    try:
        await sender.send(to="sql-rx", subject="archived", body="row in sqlite")
        await barrier.wait_for_message(timeout=3.0)

        with sqlite3.connect(db_path) as con:
            rows = con.execute(
                "SELECT from_agent, to_agent, subject, body, direction FROM messages"
            ).fetchall()
        assert len(rows) == 1
        from_agent, to_agent, subject, body, direction = rows[0]
        assert from_agent == "sql-tx"
        assert to_agent == "sql-rx"
        assert subject == "archived"
        assert body == "row in sqlite"
        assert direction == "received"
    finally:
        await _stop(t)
        await _clear_retained(host, port, ["agents/sql-rx/presence"])


@pytest.mark.asyncio
async def test_direct_invocation_handler_fires_subprocess(mosquitto_broker, tmp_path):
    """DirectInvocationHandler runs a command with body on stdin and env vars set."""
    host, port = mosquitto_broker
    out_file = tmp_path / "invocation.log"

    # Use a trivial shell command: cat stdin + env var into a file.
    # shell=False is enforced in the handler, so argv is a real exec.
    script = tmp_path / "capture.sh"
    script.write_text(
        "#!/bin/bash\n"
        f'echo "FROM=$SWARMBUS_FROM SUBJECT=$SWARMBUS_SUBJECT" >> "{out_file}"\n'
        f'cat >> "{out_file}"\n'
        f'echo >> "{out_file}"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    receiver = AgentBus(agent_id="di-rx", broker=host, port=port, retain=False)
    receiver.register_handler(DirectInvocationHandler(command=[str(script)]))
    barrier = CollectingHandler()
    receiver.register_handler(barrier)

    sender = AgentBus(agent_id="di-tx", broker=host, port=port, retain=False)
    t = await _start_listener(receiver)

    try:
        await sender.send(to="di-rx", subject="trigger", body="payload-on-stdin")
        await barrier.wait_for_message(timeout=3.0)

        text = out_file.read_text()
        assert "FROM=di-tx SUBJECT=trigger" in text
        assert "payload-on-stdin" in text
    finally:
        await _stop(t)
        await _clear_retained(host, port, ["agents/di-rx/presence"])


@pytest.mark.asyncio
async def test_presence_lifecycle_online_then_offline(mosquitto_broker):
    """Happy-path LWT / presence test: agent publishes online on subscribe,
    then publishes offline when the listen loop is cancelled cleanly.

    We can't force an unclean TCP abort from test code, but we can verify
    the graceful path end-to-end against a real broker: announce, yield
    the online presence to a probe subscriber, shut down, yield the offline
    presence retained."""
    host, port = mosquitto_broker

    agent = AgentBus(agent_id="presence-tester", broker=host, port=port)
    listen_task = await _start_listener(agent)

    # Probe: subscribe to the presence topic and read the retained payload.
    async def _read_presence():
        async with aiomqtt.Client(host, port=port) as client:
            await client.subscribe("agents/presence-tester/presence", qos=0)
            try:
                async with asyncio_timeout(0.5):
                    async for mqtt_msg in client.messages:
                        return json.loads(mqtt_msg.payload)
            except asyncio.TimeoutError:
                return None
        return None

    online_payload = await _read_presence()
    assert online_payload is not None
    assert online_payload.get("agent_id") == "presence-tester"
    assert online_payload.get("state") == "online"

    # Graceful shutdown -- exercises the close path, not LWT.
    await _stop(listen_task)
    await agent.disconnect()

    offline_payload = await _read_presence()
    assert offline_payload is not None
    assert offline_payload.get("agent_id") == "presence-tester"
    assert offline_payload.get("state") == "offline"

    await _clear_retained(
        host,
        port,
        [
            DEFAULT_TOPICS.registry("presence-tester"),
            DEFAULT_TOPICS.presence("presence-tester"),
        ],
    )


@pytest.mark.asyncio
async def test_non_retained_message_lost_when_no_subscriber(
    mosquitto_broker,
    listening_agent,
):
    """Documented invariant: directed messages default to retain=False,
    so sends that arrive while no subscriber is connected are dropped.
    This is the entire reason we recommend running a listener daemon.

    The second send is the control. Zero received is also what a listener
    that never subscribed, a send that silently failed, or a sender and
    receiver disagreeing about the topic produce, so the absence above
    only means anything once the same bus and the same handler have been
    shown to deliver."""
    host, port = mosquitto_broker

    # Send to an agent with no listener running.
    sender = AgentBus(agent_id="lost-sender", broker=host, port=port, retain=False)
    await sender.send(to="lost-receiver", subject="lost", body="never seen")

    handler = CollectingHandler()
    await listening_agent("lost-receiver", handler)

    assert len(handler.received) == 0, (
        f"Expected 0 messages for non-retained lost send, got "
        f"{len(handler.received)}. This would mean the default retain "
        f"semantics have changed, which is a breaking wire protocol change."
    )

    await sender.send(to="lost-receiver", subject="live", body="arrives now")
    await handler.wait_for_message(timeout=3.0)

    assert [msg.subject for msg in handler.received] == ["live"]


@pytest.mark.asyncio
async def test_send_receive_large_body_at_limit(mosquitto_broker):
    """64KB is the documented envelope body cap. Verify a body at that
    limit round-trips through MQTT + handler cleanly. This catches any
    regression that would silently truncate or reject large bodies on the
    wire (distinct from the unit test in test_message.py which only
    validates the size-check on construct)."""
    host, port = mosquitto_broker
    handler = CollectingHandler()

    receiver = AgentBus(agent_id="big-rx", broker=host, port=port, retain=False)
    receiver.register_handler(handler)

    sender = AgentBus(agent_id="big-tx", broker=host, port=port, retain=False)

    listen_task = await _start_listener(receiver)

    # Leave room for envelope overhead -- body alone can be the full 64KB.
    body = "x" * (64 * 1024)

    try:
        await sender.send(to="big-rx", subject="big", body=body)
        await handler.wait_for_message(timeout=5.0)
        assert len(handler.received) == 1
        assert len(handler.received[0].body) == 64 * 1024
        assert handler.received[0].body == body
    finally:
        await _stop(listen_task)
        await _clear_retained(host, port, ["agents/big-rx/presence"])


@pytest.mark.asyncio
async def test_transient_registry_gc_removes_retained_state_on_real_broker(
    mosquitto_broker,
):
    host, port = mosquitto_broker
    topics = TopicMap(root="gc-acceptance")
    now = datetime.now(timezone.utc)
    registry = RegistryRecord(
        agent_id="expired-worker",
        lifecycle="transient",
        durability="ephemeral",
        started_at=now - timedelta(hours=1),
        last_seen=now - timedelta(minutes=20),
    )
    presence = PresenceRecord(
        agent_id="expired-worker",
        state="offline",
        reason="shutdown",
    )
    retained_topics = [
        topics.registry("expired-worker"),
        topics.presence("expired-worker"),
    ]
    await _clear_retained(host, port, retained_topics)

    try:
        async with aiomqtt.Client(host, port=port) as client:
            await client.publish(
                retained_topics[0],
                registry.to_json(),
                qos=1,
                retain=True,
            )
            await client.publish(
                retained_topics[1],
                presence.to_json(),
                qos=1,
                retain=True,
            )

        maintenance = RegistryMaintenance(
            broker=host,
            port=port,
            topics=topics,
            snapshot_seconds=0.2,
        )
        report = await maintenance.gc_transient(
            now=now,
            stale_after_seconds=60,
            retention_seconds=300,
            batch_size=10,
        )

        assert report.deleted_agent_ids == ["expired-worker"]

        async with aiomqtt.Client(host, port=port) as client:
            for topic in retained_topics:
                await client.subscribe(topic, qos=1)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    anext(client.messages),
                    timeout=0.2,
                )
    finally:
        await _clear_retained(host, port, retained_topics)


@pytest.mark.asyncio
async def test_transient_gc_stamps_then_collects_orphan_presence_on_real_broker(
    mosquitto_broker,
):
    """A retained presence record with no registry record is collectable
    only because GC stamps its first sighting: run one stamps, a run past
    retention collects, and the run in between leaves the stamp alone."""
    host, port = mosquitto_broker
    topics = TopicMap(root="gc-orphan-acceptance")
    agent_id = "orphan-worker"
    presence_topic = topics.presence(agent_id)
    now = datetime.now(timezone.utc)
    presence = PresenceRecord(
        agent_id=agent_id,
        state="offline",
        reason="shutdown",
    )
    await _clear_retained(host, port, [presence_topic])

    try:
        async with aiomqtt.Client(host, port=port) as client:
            await client.publish(
                presence_topic,
                presence.to_json(),
                qos=1,
                retain=True,
            )

        maintenance = RegistryMaintenance(
            broker=host,
            port=port,
            topics=topics,
            snapshot_seconds=0.2,
        )
        first = await maintenance.gc_transient(
            now=now,
            stale_after_seconds=60,
            retention_seconds=300,
            batch_size=10,
        )

        assert first.orphan_stamped_agent_ids == [agent_id]
        assert first.orphan_collected == 0
        retained = await _read_retained(host, port, [presence_topic])
        assert presence_topic in retained, _describe_retained(retained)
        stamped = PresenceRecord.from_mqtt(
            presence_topic,
            retained[presence_topic],
            topics=topics,
        )
        assert stamped.first_seen_offline is not None
        assert stamped.reason == "shutdown"

        second = await maintenance.gc_transient(
            now=now + timedelta(seconds=60),
            stale_after_seconds=60,
            retention_seconds=300,
            batch_size=10,
        )

        assert second.orphan_waiting == 1
        assert second.orphan_stamped == 0
        assert second.orphan_collected == 0
        unchanged = await _read_retained(host, port, [presence_topic])
        assert presence_topic in unchanged, _describe_retained(unchanged)
        assert (
            PresenceRecord.from_mqtt(
                presence_topic,
                unchanged[presence_topic],
                topics=topics,
            ).first_seen_offline
            == stamped.first_seen_offline
        )

        third = await maintenance.gc_transient(
            now=stamped.first_seen_offline + timedelta(seconds=301),
            stale_after_seconds=60,
            retention_seconds=300,
            batch_size=10,
        )

        assert third.orphan_collected_agent_ids == [agent_id]
        assert third.orphan_stamped == 0
        collected = await _read_retained(host, port, [presence_topic])
        assert presence_topic not in collected, _describe_retained(collected)
    finally:
        await _clear_retained(host, port, [presence_topic])


@pytest.mark.asyncio
async def test_registry_list_reports_orphan_wait_after_a_real_gc_stamp(
    mosquitto_broker,
):
    """The stamp GC leaves on the broker is the only record of how long an
    orphan has been waiting, so the listing has to read it back."""
    host, port = mosquitto_broker
    topics = TopicMap(root="orphan-list-acceptance")
    agent_id = "listed-orphan"
    presence_topic = topics.presence(agent_id)
    now = datetime.now(timezone.utc)
    await _clear_retained(host, port, [presence_topic])

    try:
        async with aiomqtt.Client(host, port=port) as client:
            await client.publish(
                presence_topic,
                PresenceRecord(agent_id=agent_id, state="offline").to_json(),
                qos=1,
                retain=True,
            )

        maintenance = RegistryMaintenance(
            broker=host,
            port=port,
            topics=topics,
            snapshot_seconds=0.2,
        )

        before = await maintenance.list_registry(
            now=now,
            stale_after_seconds=60,
        )

        assert [orphan.agent_id for orphan in before.orphans] == [agent_id]
        assert before.orphans[0].first_seen_offline is None
        assert before.orphans[0].offline_age_seconds is None

        stamped = await maintenance.gc_transient(
            now=now,
            stale_after_seconds=60,
            retention_seconds=300,
            batch_size=10,
        )

        assert stamped.orphan_stamped_agent_ids == [agent_id]

        later = now + timedelta(seconds=120)
        after = await maintenance.list_registry(
            now=later,
            stale_after_seconds=60,
        )

        assert [orphan.agent_id for orphan in after.orphans] == [agent_id]
        orphan = after.orphans[0]
        assert orphan.first_seen_offline is not None
        assert orphan.offline_age_seconds > 0
        assert orphan.offline_age_seconds == (
            later - orphan.first_seen_offline
        ).total_seconds()
        # An orphan has no registry record, so it must not show up as one.
        assert after.identities == []
    finally:
        await _clear_retained(host, port, [presence_topic])


@pytest.mark.asyncio
async def test_durable_session_queues_message_until_reconnect(
    mosquitto_broker,
):
    """Confirm persistent persistent identities receive queued mail."""
    host, port = mosquitto_broker
    agent_id = "queued-session-control"
    client_id = f"swarmbus-{agent_id}"
    inbox_topic = DEFAULT_TOPICS.inbox(agent_id)

    async with aiomqtt.Client(
        host,
        port=port,
        identifier=client_id,
        clean_session=True,
    ):
        pass

    try:
        async with aiomqtt.Client(
            host,
            port=port,
            identifier=client_id,
            clean_session=False,
        ) as client:
            await client.subscribe(inbox_topic, qos=1)

        async with aiomqtt.Client(host, port=port) as publisher:
            await publisher.publish(
                inbox_topic,
                AgentMessage.create(
                    from_="sender",
                    to=agent_id,
                    subject="queued",
                    body="must survive the disconnect",
                ).to_json(),
                qos=1,
                retain=False,
            )

        async with aiomqtt.Client(
            host,
            port=port,
            identifier=client_id,
            clean_session=False,
        ) as client:
            delivered = await asyncio.wait_for(
                anext(client.messages),
                timeout=3.0,
            )

        replayed = AgentMessage.from_json(delivered.payload)
        assert str(delivered.topic) == inbox_topic
        assert replayed.subject == "queued"
        assert replayed.body == "must survive the disconnect"
    finally:
        async with aiomqtt.Client(
            host,
            port=port,
            identifier=client_id,
            clean_session=True,
        ):
            pass


@pytest.mark.asyncio
async def test_two_topic_roots_keep_one_agent_ids_sessions_apart(
    mosquitto_broker,
):
    """One agent id, persistent under two roots on one broker: each session
    keeps its own queue. The multi-level root also proves the broker accepts
    a client identifier carrying ``@`` and ``%``."""
    host, port = mosquitto_broker
    agent_id = "twin-root-receiver"
    roots = {
        "to-prod": TopicMap(root="fleet/prod"),
        "to-lab": TopicMap(root="lab"),
    }
    buses = {
        subject: AgentBus(
            agent_id=agent_id,
            broker=host,
            port=port,
            persistent=True,
            topics=topics,
        )
        for subject, topics in roots.items()
    }

    try:
        # Subscribe both sessions before publishing: the broker queues QoS1
        # mail against a subscription made on an earlier connection.
        for bus in buses.values():
            assert await bus.watch_inbox(timeout=0.2) is None

        async with aiomqtt.Client(host, port=port) as publisher:
            # Reverse order: one shared session would hand the first receiver
            # the other root's message.
            for subject in reversed(list(buses)):
                await publisher.publish(
                    roots[subject].inbox(agent_id),
                    AgentMessage.create(
                        from_="sender",
                        to=agent_id,
                        subject=subject,
                        body="belongs to one root only",
                    ).to_json(),
                    qos=1,
                    retain=False,
                )

        delivered = await asyncio.gather(
            *(bus.watch_inbox(timeout=5.0) for bus in buses.values())
        )

        assert [msg["subject"] for msg in delivered] == list(buses)
    finally:
        for topics in roots.values():
            async with aiomqtt.Client(
                host,
                port=port,
                identifier=topics.session_client_id(agent_id),
                clean_session=True,
            ):
                pass
        await _clear_retained(
            host,
            port,
            [
                topic
                for topics in roots.values()
                for topic in (
                    topics.presence(agent_id),
                    topics.registry(agent_id),
                )
            ],
        )


@pytest.mark.asyncio
async def test_transient_durable_shutdown_destroys_queued_session(
    mosquitto_broker,
    tmp_path,
):
    """Clean transient shutdown destroys queued persistent-session mail."""
    host, port = mosquitto_broker
    agent_id = "transient-persistent-exit"
    client_id = f"swarmbus-{agent_id}"
    inbox_topic = DEFAULT_TOPICS.inbox(agent_id)
    runtime = ManagedMCPRuntime(
        agent_id=agent_id,
        broker=host,
        port=port,
        persistent=True,
        presence=True,
        lifecycle="transient",
        state_path=tmp_path / "transient.sqlite3",
    )

    try:
        await runtime.start()
        await runtime.wait_until_ready()
        await runtime.stop()

        async with aiomqtt.Client(host, port=port) as publisher:
            await publisher.publish(
                inbox_topic,
                AgentMessage.create(
                    from_="sender",
                    to=agent_id,
                    subject="queued",
                    body="must not outlive the erased identity",
                ).to_json(),
                qos=1,
                retain=False,
            )

        async with aiomqtt.Client(
            host,
            port=port,
            identifier=client_id,
            clean_session=False,
        ) as client:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    anext(client.messages),
                    timeout=0.5,
                )
    finally:
        await runtime.stop()
        async with aiomqtt.Client(
            host,
            port=port,
            identifier=client_id,
            clean_session=True,
        ):
            pass
        await _clear_retained(
            host,
            port,
            [
                DEFAULT_TOPICS.registry(agent_id),
                DEFAULT_TOPICS.presence(agent_id),
            ],
        )


@pytest.mark.asyncio
async def test_transient_nondurable_clean_stop_tombstones_presence(
    mosquitto_broker,
    tmp_path,
):
    """A clean non-durable transient stop() leaves both retained topics
    empty even though its Last Will stays armed to the end."""
    host, port = mosquitto_broker
    agent_id = "transient-ephemeral-exit"
    presence_topic = DEFAULT_TOPICS.presence(agent_id)
    registry_topic = DEFAULT_TOPICS.registry(agent_id)
    await _clear_retained(host, port, [presence_topic, registry_topic])
    runtime = ManagedMCPRuntime(
        agent_id=agent_id,
        broker=host,
        port=port,
        persistent=False,
        presence=True,
        lifecycle="transient",
        state_path=tmp_path / "transient-ephemeral.sqlite3",
    )

    try:
        await runtime.start()
        await runtime.wait_until_ready()

        online = await _read_retained(
            host,
            port,
            [presence_topic, registry_topic],
        )
        assert json.loads(online[presence_topic])["state"] == "online"
        assert json.loads(online[registry_topic])["lifecycle"] == "transient"

        # Absence after shutdown only means something if a will was armed.
        will = runtime._client_kwargs()["will"]
        assert will.topic == presence_topic
        assert json.loads(will.payload)["reason"] == "connection-lost"

        await runtime.stop()

        retained = await _read_retained(
            host,
            port,
            [presence_topic, registry_topic],
        )
        assert retained == {}, (
            "non-durable transient shutdown left retained state: "
            f"{_describe_retained(retained)}"
        )

    finally:
        await runtime.stop()
        await _clear_retained(host, port, [presence_topic, registry_topic])


@pytest.mark.asyncio
async def test_transient_durable_clean_stop_tombstones_presence(
    mosquitto_broker,
    tmp_path,
):
    """A clean durable transient stop() leaves no retained state.

    Destroying the session reclaims the client id, which kicks the live
    connection and makes the broker publish its will onto the presence
    topic. Deferring the destroy until after that connection closes is
    what keeps the tombstone; stripping the will from the reclaiming
    client does not, because the will that fires belongs to the kicked
    one.
    """
    host, port = mosquitto_broker
    agent_id = "transient-durable-presence"
    client_id = f"swarmbus-{agent_id}"
    presence_topic = DEFAULT_TOPICS.presence(agent_id)
    registry_topic = DEFAULT_TOPICS.registry(agent_id)
    await _clear_retained(host, port, [presence_topic, registry_topic])
    runtime = ManagedMCPRuntime(
        agent_id=agent_id,
        broker=host,
        port=port,
        persistent=True,
        presence=True,
        lifecycle="transient",
        state_path=tmp_path / "transient-durable.sqlite3",
    )

    try:
        await runtime.start()
        await runtime.wait_until_ready()

        online = await _read_retained(
            host,
            port,
            [presence_topic, registry_topic],
        )
        assert json.loads(online[presence_topic])["state"] == "online"
        assert json.loads(online[registry_topic])["durability"] == "durable"

        await runtime.stop()

        retained = await _read_retained(
            host,
            port,
            [presence_topic, registry_topic],
        )

        assert retained == {}, (
            "transient durable shutdown left retained state instead of "
            f"tombstones: {_describe_retained(retained)}"
        )
    finally:
        await runtime.stop()
        async with aiomqtt.Client(
            host,
            port=port,
            identifier=client_id,
            clean_session=True,
        ):
            pass
        await _clear_retained(host, port, [presence_topic, registry_topic])


@pytest.mark.asyncio
async def test_registry_forget_destroys_queued_durable_session(
    mosquitto_broker,
):
    """The absence here is only meaningful against the control above,
    which proves this broker queues QoS1 mail for an offline session."""
    host, port = mosquitto_broker
    agent_id = "retired-session-acceptance"
    client_id = f"swarmbus-{agent_id}"
    inbox_topic = DEFAULT_TOPICS.inbox(agent_id)

    async with aiomqtt.Client(
        host,
        port=port,
        identifier=client_id,
        clean_session=True,
    ):
        pass

    try:
        async with aiomqtt.Client(
            host,
            port=port,
            identifier=client_id,
            clean_session=False,
        ) as client:
            await client.subscribe(inbox_topic, qos=1)

        async with aiomqtt.Client(host, port=port) as publisher:
            await publisher.publish(
                inbox_topic,
                AgentMessage.create(
                    from_="sender",
                    to=agent_id,
                    subject="queued",
                    body="must be destroyed with retired session",
                ).to_json(),
                qos=1,
                retain=False,
            )
            # Supply offline evidence so forget uses the normal interlock path.
            await publisher.publish(
                DEFAULT_TOPICS.presence(agent_id),
                PresenceRecord(agent_id=agent_id, state="offline").to_json(),
                qos=1,
                retain=True,
            )

        maintenance = RegistryMaintenance(
            broker=host,
            port=port,
            snapshot_seconds=0.2,
        )
        report = await maintenance.forget(agent_id)

        assert report.session_destroyed is True
        assert report.deleted is True

        async with aiomqtt.Client(
            host,
            port=port,
            identifier=client_id,
            clean_session=False,
        ) as client:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    anext(client.messages),
                    timeout=0.2,
                )
    finally:
        async with aiomqtt.Client(
            host,
            port=port,
            identifier=client_id,
            clean_session=True,
        ):
            pass
        await _clear_retained(
            host,
            port,
            [
                DEFAULT_TOPICS.registry(agent_id),
                DEFAULT_TOPICS.presence(agent_id),
            ],
        )


@pytest.mark.asyncio
async def test_registry_forget_spares_the_same_id_under_another_root(
    mosquitto_broker,
):
    """Forget retires one root's identity only: a live session for the same
    agent id under another root keeps its queued mail."""
    host, port = mosquitto_broker
    agent_id = "cross-root-survivor"
    live = TopicMap(root="fleet")
    retired = TopicMap(root="lab")
    bus = AgentBus(
        agent_id=agent_id,
        broker=host,
        port=port,
        persistent=True,
        topics=live,
    )

    try:
        assert await bus.watch_inbox(timeout=0.2) is None

        async with aiomqtt.Client(host, port=port) as publisher:
            await publisher.publish(
                live.inbox(agent_id),
                AgentMessage.create(
                    from_="sender",
                    to=agent_id,
                    subject="queued",
                    body="must outlive another root's forget",
                ).to_json(),
                qos=1,
                retain=False,
            )
            # Offline evidence under the retired root only, so forget there
            # takes its normal interlock path.
            await publisher.publish(
                retired.presence(agent_id),
                PresenceRecord(agent_id=agent_id, state="offline").to_json(),
                qos=1,
                retain=True,
            )

        maintenance = RegistryMaintenance(
            broker=host,
            port=port,
            snapshot_seconds=0.2,
            topics=retired,
        )
        report = await maintenance.forget(agent_id)

        assert report.session_destroyed is True

        delivered = await bus.watch_inbox(timeout=5.0)

        assert delivered is not None
        assert delivered["subject"] == "queued"
    finally:
        for topics in (live, retired):
            async with aiomqtt.Client(
                host,
                port=port,
                identifier=topics.session_client_id(agent_id),
                clean_session=True,
            ):
                pass
        await _clear_retained(
            host,
            port,
            [
                topic
                for topics in (live, retired)
                for topic in (
                    topics.presence(agent_id),
                    topics.registry(agent_id),
                )
            ],
        )


@pytest.mark.asyncio
async def test_registry_forget_is_idempotent_for_absent_identity(
    mosquitto_broker,
):
    host, port = mosquitto_broker
    agent_id = "already-retired-session"
    await _clear_retained(
        host,
        port,
        [
            DEFAULT_TOPICS.registry(agent_id),
            DEFAULT_TOPICS.presence(agent_id),
        ],
    )
    maintenance = RegistryMaintenance(
        broker=host,
        port=port,
        snapshot_seconds=0.05,
    )

    report = await maintenance.forget(agent_id)

    assert report.already_absent is True
    assert report.rechecked is True
    assert report.refused is False
    assert report.deleted is False
    assert report.session_destroyed is False


@pytest.mark.asyncio
async def test_mcp_tools_expose_expected_signatures(tmp_path):
    """MCP tool signatures are a public contract -- anything consuming
    swarmbus via MCP (Claude Code sidecar, Cursor, custom clients) breaks
    if a tool name or parameter name changes. Assert the full tool shape."""
    assert list(inspect.signature(create_mcp_app).parameters) == ["runtime"]

    runtime = ManagedMCPRuntime(
        agent_id="sig-check",
        state_path=tmp_path / "sig-check.sqlite3",
    )
    app = create_mcp_app(runtime)

    expected = {
        "send_message",
        "read_inbox",
        "agent_state",
    }
    assert set(app._tool_fns.keys()) == expected

    send_sig = inspect.signature(app._tool_fns["send_message"])
    # Positional/keyword params the LLM wire protocol depends on.
    assert set(send_sig.parameters.keys()) >= {"to", "subject", "body", "content_type"}

    read_sig = inspect.signature(app._tool_fns["read_inbox"])
    assert list(read_sig.parameters) == [
        "ack_ids",
        "max_messages",
        "wait_seconds",
    ]
    assert read_sig.parameters["ack_ids"].default is None
    assert read_sig.parameters["max_messages"].default == 10
    assert read_sig.parameters["wait_seconds"].default == 0.0

    state_sig = inspect.signature(app._tool_fns["agent_state"])
    assert list(state_sig.parameters) == [
        "action",
        "agent_id",
        "status",
        "working_set",
        "capabilities",
        "include_offline",
        "lifecycle",
        "limit",
        "cursor",
    ]
    assert state_sig.parameters["limit"].default is None
    assert state_sig.parameters["cursor"].default is None


def _watch_persistent(host, port, agent_id, *extra):
    from click.testing import CliRunner
    from swarmbus.cli import main

    return CliRunner().invoke(main, [
        "watch", "--agent-id", agent_id, "--broker", host, "--port", str(port),
        "--persistent", *extra,
    ])


def _cli_send(host, port, to, subject, body):
    from click.testing import CliRunner
    from swarmbus.cli import main

    result = CliRunner().invoke(main, [
        "send", "--agent-id", "pw-sender", "--to", to,
        "--broker", host, "--port", str(port),
        "--subject", subject, "--body", body,
    ])
    assert result.exit_code == 0, result.output


def _drop_session(host, port, agent_id):
    async def _go():
        async with aiomqtt.Client(
            host, port=port,
            identifier=f"swarmbus-{agent_id}",
            clean_session=True,
        ):
            pass

    asyncio.run(_go())


def test_watch_persistent_delivers_message_sent_while_no_watch_running(mosquitto_broker):
    host, port = mosquitto_broker
    agent = "pw-single"
    try:
        assert _watch_persistent(host, port, agent, "--timeout", "0.5").exit_code == 1
        assert _watch_persistent(host, port, agent, "--timeout", "0.5").exit_code == 1
        _cli_send(host, port, agent, "while-away", "hello later")
        result = _watch_persistent(host, port, agent, "--json", "--timeout", "5")
        assert result.exit_code == 0, result.output
        msg = json.loads(result.stdout)
        assert msg["subject"] == "while-away"
        assert msg["body"] == "hello later"
    finally:
        _drop_session(host, port, agent)


def test_watch_persistent_three_offline_messages_arrive_one_per_watch_in_order(
    mosquitto_broker,
):
    host, port = mosquitto_broker
    agent = "pw-three"
    subjects = ["queued-one", "queued-two", "queued-three"]
    try:
        assert _watch_persistent(host, port, agent, "--timeout", "0.5").exit_code == 1
        for subject in subjects:
            _cli_send(host, port, agent, subject, "body of " + subject)
        received = []
        for _ in subjects:
            result = _watch_persistent(host, port, agent, "--json", "--timeout", "5")
            assert result.exit_code == 0, result.output
            received.append(json.loads(result.stdout))
        assert [m["subject"] for m in received] == subjects
        assert len({m["id"] for m in received}) == 3
        assert _watch_persistent(host, port, agent, "--timeout", "1").exit_code == 1
    finally:
        _drop_session(host, port, agent)


def test_watch_persistent_first_ever_run_does_not_see_earlier_message(mosquitto_broker):
    host, port = mosquitto_broker
    agent = "pw-first"
    try:
        _cli_send(host, port, agent, "before", "sent before any session")
        assert _watch_persistent(host, port, agent, "--timeout", "1").exit_code == 1
        _cli_send(host, port, agent, "after", "sent after registration")
        result = _watch_persistent(host, port, agent, "--json", "--timeout", "5")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["subject"] == "after"
    finally:
        _drop_session(host, port, agent)


def test_watch_persistent_multiline_body_survives_queue(mosquitto_broker):
    host, port = mosquitto_broker
    agent = "pw-lines"
    body = "line one\nline two\n\nline four"
    try:
        assert _watch_persistent(host, port, agent, "--timeout", "0.5").exit_code == 1
        _cli_send(host, port, agent, "multi", body)
        result = _watch_persistent(host, port, agent, "--json", "--timeout", "5")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["body"] == body
    finally:
        _drop_session(host, port, agent)


def test_watch_persistent_holds_past_hop_limit_and_does_not_redeliver(
    mosquitto_broker, tmp_path,
):
    from click.testing import CliRunner
    from swarmbus.cli import main

    host, port = mosquitto_broker
    agent = "pw-hops"
    state = ["--state-dir", str(tmp_path / "state")]
    try:
        assert _watch_persistent(host, port, agent, *state, "--timeout", "0.5").exit_code == 1
        storm = CliRunner().invoke(main, [
            "send", "--agent-id", "pw-storm", "--to", agent,
            "--broker", host, "--port", str(port),
            "--subject", "storm", "--body", "again", "--force",
        ], env={"SWARMBUS_ID": "parent-1", "SWARMBUS_HOPS": "8", "SWARMBUS_ORIGIN": "pw-storm"})
        assert storm.exit_code == 0, storm.output
        _cli_send(host, port, agent, "calm", "fresh chain")

        result = _watch_persistent(host, port, agent, *state, "--json", "--timeout", "5")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["subject"] == "calm"
        assert _watch_persistent(host, port, agent, *state, "--timeout", "1").exit_code == 1

        held = CliRunner().invoke(main, ["held", "--agent-id", agent, *state, "--json"])
        assert held.exit_code == 0, held.output
        assert [t["sender"] for t in json.loads(held.stdout)["tripped"]] == ["pw-storm"]
    finally:
        _drop_session(host, port, agent)


def test_watch_to_watch_replies_accumulate_hops_and_trip_the_limit(
    mosquitto_broker, tmp_path, monkeypatch,
):
    from click.testing import CliRunner
    from swarmbus.cli import main

    for key in ("SWARMBUS_ID", "SWARMBUS_HOPS", "SWARMBUS_ORIGIN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SWARMBUS_HOP_LIMIT", "4")
    host, port = mosquitto_broker
    a, b = "pw-chain-a", "pw-chain-b"
    state = ["--state-dir", str(tmp_path / "state")]
    broker = ["--broker", host, "--port", str(port)]

    def send(sender, to, subject, extra=(), env=None):
        result = CliRunner().invoke(main, [
            "send", "--agent-id", sender, "--to", to, *broker, *state,
            "--subject", subject, "--body", subject, *extra,
        ], env=env or {})
        assert result.exit_code == 0, result.output

    def watch(agent, timeout="5"):
        return _watch_persistent(host, port, agent, *state, "--json", "--timeout", timeout)

    try:
        assert watch(a, "0.5").exit_code == 1
        assert watch(b, "0.5").exit_code == 1

        send(b, a, "three", env={"SWARMBUS_ID": "root", "SWARMBUS_HOPS": "2"})
        got_a = watch(a)
        assert got_a.exit_code == 0, got_a.output
        three = json.loads(got_a.stdout)
        assert three["hops"] == 3

        send(a, b, "four", ["--in-reply-to", three["id"]])
        got_b = watch(b)
        assert got_b.exit_code == 0, got_b.output
        four = json.loads(got_b.stdout)
        assert (four["hops"], four["in_reply_to"]) == (4, three["id"])

        send(b, a, "five", ["--in-reply-to", four["id"], "--force"])
        assert watch(a, "1").exit_code == 1

        held = CliRunner().invoke(main, ["held", "--agent-id", a, *state, "--json"])
        assert held.exit_code == 0, held.output
        data = json.loads(held.stdout)
        assert [t["sender"] for t in data["tripped"]] == [b]
        assert [h["hops"] for h in data["held"]] == [5]
    finally:
        _drop_session(host, port, a)
        _drop_session(host, port, b)


@pytest.mark.asyncio
async def test_persistent_daemon_redelivers_after_hold_check_failure(mosquitto_broker, tmp_path):
    host, port = mosquitto_broker
    store = SQLiteMessageStore(tmp_path / "state" / "pd-hold.sqlite3", hop_limit=4)
    real_admit = store.admit
    failures = []
    failure_seen = asyncio.Event()

    async def fail_once(msg, *, source_topic):
        if not failures:
            failures.append(msg.id)
            failure_seen.set()
            raise OSError("disk I/O error")
        return await real_admit(msg, source_topic=source_topic)

    store.admit = fail_once
    handler = CollectingHandler()
    receiver = AgentBus(
        agent_id="pd-hold", broker=host, port=port, persistent=True, hold_store=store,
    )
    receiver.register_handler(handler)

    async with aiomqtt.Client(
        host,
        port=port,
        identifier="swarmbus-pd-hold",
        clean_session=False,
    ) as client:
        await client.subscribe(receiver.topics.inbox(receiver.agent_id), qos=1)

    sender = AgentBus(agent_id="pd-sender", broker=host, port=port)
    await sender.send(to="pd-hold", subject="survives", body="b")
    task = asyncio.create_task(receiver.listen(reconnect_initial=0.05))
    try:
        await asyncio.wait_for(failure_seen.wait(), timeout=5.0)
        await handler.wait_for_message(timeout=5.0)
        assert [m.subject for m in handler.received] == ["survives"]
        assert failures == [handler.received[0].id]
    finally:
        await _stop(task)
        async with aiomqtt.Client(
            host, port=port, identifier="swarmbus-pd-hold", clean_session=True,
        ):
            pass
        await _clear_retained(host, port, ["agents/pd-hold/presence"])

def test_list_agents_tool_is_gone(tmp_path):
    """The MCP surface exposes agent_state instead of list_agents."""
    runtime = ManagedMCPRuntime(
        agent_id="gone-check",
        state_path=tmp_path / "gone-check.sqlite3",
    )

    assert "list_agents" not in create_mcp_app(runtime)._tool_fns
    assert inspect.iscoroutinefunction(runtime.list_agents)
    assert inspect.iscoroutinefunction(AgentBus.probe().list_agents)

def test_read_holds_retained_message_past_hop_limit_and_records_admitted_one(
    mosquitto_broker, tmp_path,
):
    from click.testing import CliRunner
    from swarmbus.cli import main

    host, port = mosquitto_broker
    agent = "pr-read-hops"
    state_dir = tmp_path / "state"
    state = ["--state-dir", str(state_dir)]
    read = ["read", "--agent-id", agent, "--broker", host, "--port", str(port), *state,
            "--hop-limit", "4", "--json"]

    async def retain(sender, subject, hops):
        bus = AgentBus(agent_id=sender, broker=host, port=port, retain=True)
        await bus.send(to=agent, subject=subject, body=subject, hops=hops, origin="planner")

    async def clear():
        async with aiomqtt.Client(host, port=port) as client:
            await client.publish(AgentBus.topics.inbox(agent), payload=b"", qos=1, retain=True)

    try:
        asyncio.run(retain("pr-storm", "storm", 5))
        first = CliRunner().invoke(main, read)
        assert first.exit_code == 0, first.output
        assert json.loads(first.stdout) == []

        asyncio.run(retain("pr-calm", "calm", 2))
        second = CliRunner().invoke(main, read)
        assert second.exit_code == 0, second.output
        [calm] = json.loads(second.stdout)
        assert (calm["subject"], calm["hops"]) == ("calm", 2)

        held = CliRunner().invoke(main, ["held", "--agent-id", agent, *state, "--json"])
        assert held.exit_code == 0, held.output
        assert [t["sender"] for t in json.loads(held.stdout)["tripped"]] == ["pr-storm"]
        store = SQLiteMessageStore(state_dir / f"{agent}.sqlite3")
        assert asyncio.run(store.lookup(calm["id"])) == {
            "from": "pr-calm", "hops": 2, "origin": "planner",
        }
    finally:
        asyncio.run(clear())


def test_watch_persistent_rate_limits_a_flooding_sender(mosquitto_broker, tmp_path):
    from click.testing import CliRunner
    from swarmbus.cli import main

    host, port = mosquitto_broker
    agent = "pw-rate"
    state = ["--state-dir", str(tmp_path / "state")]
    opts = [*state, "--rate-limit", "2", "--json"]
    try:
        assert _watch_persistent(host, port, agent, *opts, "--timeout", "0.5").exit_code == 1
        for subject in ("one", "two", "three"):
            _cli_send(host, port, agent, subject, "flood")
        calm = CliRunner().invoke(main, [
            "send", "--agent-id", "pw-calm", "--to", agent,
            "--broker", host, "--port", str(port), "--subject", "calm", "--body", "b",
        ])
        assert calm.exit_code == 0, calm.output

        got = []
        for _ in range(3):
            result = _watch_persistent(host, port, agent, *opts, "--timeout", "5")
            assert result.exit_code == 0, result.output
            got.append(json.loads(result.stdout)["subject"])
        assert got == ["one", "two", "calm"]
        assert _watch_persistent(host, port, agent, *opts, "--timeout", "1").exit_code == 1

        held = CliRunner().invoke(main, ["held", "--agent-id", agent, *state, "--json"])
        data = json.loads(held.stdout)
        assert data["tripped"] == []
        assert [c["sender"] for c in data["cooling"]] == ["pw-sender"]
    finally:
        _drop_session(host, port, agent)
