"""The observer peer, driven through a fake MQTT client (no broker).

Every name from `swarmbus.observe` is imported inside the test that uses it, so
this file collects, and fails at its assertions, on a tree without the peer.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from swarmbus.message import AgentMessage

UTC = timezone.utc
T0 = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)

DEFAULT_FILTERS = {
    "agents/+/inbox",
    "agents/+/+/inbox",
    "agents/broadcast",
    "agents/+/presence",
    "agents/+/+/presence",
    "swarmbus/registry/+",
    "swarmbus/registry/+/+",
}


class _FakePaho:
    def __init__(self, on_ack=None):
        self.enabled = None
        self.acks = []
        self.on_ack = on_ack

    def manual_ack_set(self, enabled):
        self.enabled = enabled

    def ack(self, mid, qos):
        if self.on_ack is not None:
            self.on_ack(mid)
        self.acks.append((mid, qos))
        return 0


class _FakeClient:
    """Stands in for aiomqtt.Client: scripted inbound messages, recorded calls."""

    def __init__(self, script=(), on_ack=None):
        self._script = list(script)
        self._client = _FakePaho(on_ack)
        self.published = []
        self.subscribed = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def publish(self, topic, payload=None, qos=0, retain=False, **kw):
        self.published.append((topic, payload, qos, retain))

    async def subscribe(self, topic, qos=0, **kw):
        self.subscribed.append((topic, qos))

    @property
    def messages(self):
        async def gen():
            for message in self._script:
                yield message

        return gen()


def _delivery(topic, payload, mid):
    if not isinstance(payload, bytes):
        payload = payload.encode()
    return SimpleNamespace(topic=topic, payload=payload, qos=1, mid=mid)


def _msg(from_, to, body="hello", **kw):
    msg = AgentMessage.create(from_, to, "subj", body, **kw)
    return msg.model_copy(update={"ts": T0})


def _records(record_dir):
    from swarmbus.observe import iter_records

    return list(iter_records(record_dir))


def _presence(agent, state="online", reason=None, address=None):
    from swarmbus.registry import presence_payload

    return presence_payload(agent, state, reason=reason, topic_address=address)


def _registry(agent, capabilities=(), address=None):
    from swarmbus.registry import RegistryRecord

    return RegistryRecord(
        agent_id=agent,
        topic_address=address,
        started_at=T0,
        last_seen=datetime.now(UTC),
        capabilities=list(capabilities),
    ).to_json()


def _observer(tmp_path, observer_id="recorder", **kw):
    from swarmbus.observe import Observer

    kw.setdefault("clock", lambda: T0)
    return Observer(observer_id, tmp_path / "rec", **kw)


async def _run(observer, script, *, fake=None):
    fake = fake or _FakeClient(script)
    with patch("swarmbus.observe.aiomqtt.Client", return_value=fake) as client_cls:
        await observer.run(reconnect_initial=0.01, reconnect_max=0.02)
    return fake, client_cls


# --- subscriptions and session ----------------------------------------------


def test_subscriptions_cover_every_inbox_presence_registry_and_broadcast(tmp_path):
    observer = _observer(tmp_path)
    assert set(observer.subscriptions()) == DEFAULT_FILTERS
    assert len(observer.subscriptions()) == len(DEFAULT_FILTERS)


def test_subscriptions_sit_under_a_topic_root(tmp_path):
    from swarmbus.topics import TopicMap

    observer = _observer(tmp_path, topics=TopicMap(root="fleet"))
    assert set(observer.subscriptions()) == {
        "fleet/agents/+/inbox",
        "fleet/agents/+/+/inbox",
        "agents/broadcast",
        "fleet/agents/+/presence",
        "fleet/agents/+/+/presence",
        "fleet/swarmbus/registry/+",
        "fleet/swarmbus/registry/+/+",
    }


async def test_run_subscribes_messages_at_qos1_and_state_at_qos0_on_a_persistent_session(
    tmp_path,
):
    fake, client_cls = await _run(_observer(tmp_path), [])
    assert {topic for topic, _ in fake.subscribed} == DEFAULT_FILTERS
    assert dict(fake.subscribed) == {
        "agents/+/inbox": 1,
        "agents/+/+/inbox": 1,
        "agents/broadcast": 1,
        "agents/+/presence": 0,
        "agents/+/+/presence": 0,
        "swarmbus/registry/+": 0,
        "swarmbus/registry/+/+": 0,
    }
    assert len(fake.subscribed) == 7
    kwargs = client_cls.call_args.kwargs
    assert kwargs["identifier"] == "swarmbus-recorder"
    assert kwargs["clean_session"] is False
    assert fake._client.enabled is True  # manual ack on before connecting


async def test_a_rooted_run_subscribes_state_at_qos0(tmp_path):
    from swarmbus.topics import TopicMap

    observer = _observer(tmp_path, topics=TopicMap(root="fleet"))
    fake, _ = await _run(observer, [])
    assert dict(fake.subscribed) == {
        "fleet/agents/+/inbox": 1,
        "fleet/agents/+/+/inbox": 1,
        "agents/broadcast": 1,
        "fleet/agents/+/presence": 0,
        "fleet/agents/+/+/presence": 0,
        "fleet/swarmbus/registry/+": 0,
        "fleet/swarmbus/registry/+/+": 0,
    }


async def test_run_session_id_carries_the_topic_root(tmp_path):
    from swarmbus.topics import TopicMap

    observer = _observer(tmp_path, topics=TopicMap(root="fleet"))
    fake, client_cls = await _run(observer, [])
    assert client_cls.call_args.kwargs["identifier"] == "swarmbus-recorder@fleet"
    assert client_cls.call_args.kwargs["clean_session"] is False
    assert {t for t, _ in fake.subscribed} >= {"fleet/agents/+/inbox"}


async def test_run_sets_an_offline_last_will_on_its_own_presence(tmp_path):
    _, client_cls = await _run(_observer(tmp_path), [])
    will = client_cls.call_args.kwargs["will"]
    assert will.topic == "agents/recorder/presence"
    assert will.retain is True and will.qos == 1
    assert json.loads(will.payload)["state"] == "offline"


def test_a_reserved_observer_id_is_refused(tmp_path):
    from swarmbus.observe import Observer

    with pytest.raises(ValueError):
        Observer("broadcast", tmp_path / "rec")


# --- announcing itself --------------------------------------------------------


async def test_run_publishes_a_recorder_registry_record_and_online_presence(tmp_path):
    from swarmbus.registry import PresenceRecord, RegistryRecord

    fake, _ = await _run(_observer(tmp_path), [])
    published = {topic: payload for topic, payload, _, _ in fake.published}

    registry = RegistryRecord.from_mqtt(
        "swarmbus/registry/recorder", published["swarmbus/registry/recorder"]
    )
    assert registry.capabilities == ["recorder"]
    assert registry.agent_id == "recorder"

    retained = {topic: (qos, retain) for topic, _, qos, retain in fake.published}
    assert retained["swarmbus/registry/recorder"] == (1, True)
    online = [
        PresenceRecord.model_validate_json(payload)
        for topic, payload, _, _ in fake.published
        if topic == "agents/recorder/presence"
    ]
    assert online[0].state == "online"
    # and the clean shutdown publishes offline last
    assert online[-1].state == "offline"


# --- recording ----------------------------------------------------------------


async def test_records_a_message_on_a_two_level_address(tmp_path):
    msg = _msg("alice", "flock__wren")
    observer = _observer(tmp_path)
    await _run(observer, [_delivery("agents/flock/wren/inbox", msg.to_json(), 1)])
    [record] = _records(tmp_path / "rec")
    assert record["kind"] == "message"
    assert record["topic"] == "agents/flock/wren/inbox"
    assert record["envelope"]["id"] == msg.id
    assert record["envelope"]["to"] == "flock__wren"
    assert record["recorded_at"] == T0.isoformat()


async def test_records_a_message_on_a_rooted_inbox(tmp_path):
    from swarmbus.topics import TopicMap

    msg = _msg("alice", "coder")
    observer = _observer(tmp_path, topics=TopicMap(root="fleet"))
    await _run(observer, [_delivery("fleet/agents/coder/inbox", msg.to_json(), 1)])
    [record] = _records(tmp_path / "rec")
    assert record["topic"] == "fleet/agents/coder/inbox"
    assert record["envelope"]["id"] == msg.id


async def test_records_a_broadcast(tmp_path):
    msg = _msg("alice", "broadcast")
    await _run(_observer(tmp_path), [_delivery("agents/broadcast", msg.to_json(), 1)])
    [record] = _records(tmp_path / "rec")
    assert record["topic"] == "agents/broadcast"


async def test_markdown_is_written_beside_the_log(tmp_path):
    msg = _msg("alice", "bob", body="markdown body")
    await _run(_observer(tmp_path), [_delivery("agents/bob/inbox", msg.to_json(), 1)])
    texts = [p.read_text() for p in (tmp_path / "rec").glob("conversation-*.md")]
    assert len(texts) == 1 and "markdown body" in texts[0]


async def test_an_invalid_envelope_is_not_recorded_but_is_acked(tmp_path):
    fake = _FakeClient([_delivery("agents/bob/inbox", "not json", 7)])
    await _run(_observer(tmp_path), None, fake=fake)
    assert _records(tmp_path / "rec") == []
    assert fake._client.acks == [(7, 1)]


async def test_never_records_its_own_presence_or_registry_topics(tmp_path):
    script = [
        _delivery("agents/recorder/presence", _presence("recorder"), 1),
        _delivery(
            "swarmbus/registry/recorder", _registry("recorder", ["recorder"]), 2
        ),
    ]
    await _run(_observer(tmp_path), script)
    assert _records(tmp_path / "rec") == []


async def test_a_presence_change_is_recorded_once_not_per_retained_repeat(tmp_path):
    script = [
        _delivery("agents/wren/presence", _presence("wren"), 1),
        _delivery("agents/wren/presence", _presence("wren"), 2),
        _delivery(
            "agents/wren/presence", _presence("wren", "offline", reason="bye"), 3
        ),
        _delivery("agents/wren/presence", "", 4),  # cleared: not a change
    ]
    await _run(_observer(tmp_path), script)
    records = _records(tmp_path / "rec")
    assert [(r["kind"], r["agent_id"], r["state"]) for r in records] == [
        ("presence", "wren", "online"),
        ("presence", "wren", "offline"),
    ]
    assert records[1]["reason"] == "bye"
    day = (tmp_path / "rec" / "presence-2026-12-28.md").read_text()
    assert day.count("online") == 1 and "offline" in day


async def test_a_two_level_presence_records_its_address(tmp_path):
    script = [
        _delivery(
            "agents/flock/wren/presence",
            _presence("flock__wren", address="flock/wren"),
            1,
        )
    ]
    await _run(_observer(tmp_path), script)
    [record] = _records(tmp_path / "rec")
    assert record["agent_id"] == "flock__wren"
    assert record["topic_address"] == "flock/wren"


async def test_directory_joins_and_leaves_are_recorded_heartbeats_are_not(tmp_path):
    script = [
        _delivery("swarmbus/registry/coder", _registry("coder", ["builder"]), 1),
        _delivery("swarmbus/registry/coder", _registry("coder", ["builder"]), 2),
        _delivery("swarmbus/registry/coder", "", 3),
        _delivery("swarmbus/registry/coder", "", 4),  # already gone
        _delivery("swarmbus/registry/ghost", "", 5),  # never joined
    ]
    await _run(_observer(tmp_path), script)
    records = _records(tmp_path / "rec")
    assert [(r["kind"], r["event"], r["agent_id"]) for r in records] == [
        ("directory", "join", "coder"),
        ("directory", "leave", "coder"),
    ]
    assert records[0]["capabilities"] == ["builder"]
    assert records[1]["capabilities"] == []
    assert records[0]["topic"] == "swarmbus/registry/coder"


async def test_an_invalid_registry_or_presence_payload_is_skipped(tmp_path):
    script = [
        _delivery("swarmbus/registry/coder", "{nope", 1),
        _delivery("agents/wren/presence", '{"state": "sideways"}', 2),
        # a payload naming another agent than its topic is refused too
        _delivery("agents/wren/presence", _presence("someone-else"), 3),
    ]
    fake = _FakeClient(script)
    await _run(_observer(tmp_path), None, fake=fake)
    assert _records(tmp_path / "rec") == []
    assert [mid for mid, _ in fake._client.acks] == [1, 2, 3]


async def test_a_redelivered_message_is_recorded_once(tmp_path):
    msg = _msg("alice", "bob")
    script = [
        _delivery("agents/bob/inbox", msg.to_json(), 1),
        _delivery("agents/bob/inbox", msg.to_json(), 1),
    ]
    fake = _FakeClient(script)
    await _run(_observer(tmp_path), None, fake=fake)
    assert len(_records(tmp_path / "rec")) == 1
    assert fake._client.acks == [(1, 1), (1, 1)]  # both are acknowledged


async def test_the_same_id_on_two_topics_is_two_records(tmp_path):
    msg = _msg("alice", "broadcast")
    script = [
        _delivery("agents/broadcast", msg.to_json(), 1),
        _delivery("agents/bob/inbox", msg.to_json(), 2),
    ]
    await _run(_observer(tmp_path), script)
    assert len(_records(tmp_path / "rec")) == 2


async def test_a_restart_does_not_record_a_message_it_already_has(tmp_path):
    msg = _msg("alice", "bob")
    delivery = _delivery("agents/bob/inbox", msg.to_json(), 1)
    await _run(_observer(tmp_path), [delivery])
    await _run(_observer(tmp_path), [delivery])
    assert len(_records(tmp_path / "rec")) == 1


async def test_a_restart_does_not_record_a_presence_it_already_has(tmp_path):
    delivery = _delivery("agents/wren/presence", _presence("wren"), 1)
    await _run(_observer(tmp_path), [delivery])
    await _run(_observer(tmp_path), [delivery])
    assert len(_records(tmp_path / "rec")) == 1


# --- acknowledgement ----------------------------------------------------------


async def test_a_message_is_acked_only_after_its_line_is_written(tmp_path):
    msg = _msg("alice", "bob")
    log = tmp_path / "rec" / "record.jsonl"
    seen_at_ack = {}

    def on_ack(mid):
        seen_at_ack[mid] = log.read_text() if log.exists() else ""

    fake = _FakeClient(
        [_delivery("agents/bob/inbox", msg.to_json(), 9)], on_ack=on_ack
    )
    await _run(_observer(tmp_path), None, fake=fake)
    assert fake._client.acks == [(9, 1)]
    assert msg.id in seen_at_ack[9]
    assert seen_at_ack[9].endswith("\n")


def test_handle_returns_true_once_the_message_may_be_acked(tmp_path):
    observer = _observer(tmp_path)
    observer.open()
    msg = _msg("alice", "bob")
    assert observer.handle("agents/bob/inbox", msg.to_json()) is True
    assert observer.handle("agents/bob/inbox", msg.to_json()) is True
    assert observer.handle("agents/bob/inbox", b"\xff not json") is True
    assert len(_records(tmp_path / "rec")) == 1


async def test_a_failed_append_is_not_acked_and_the_redelivery_is_recorded(tmp_path):
    from swarmbus.observe import RecordLog

    msg = _msg("alice", "bob")
    first = _FakeClient([_delivery("agents/bob/inbox", msg.to_json(), 3)])
    second = _FakeClient([_delivery("agents/bob/inbox", msg.to_json(), 3)])
    observer = _observer(tmp_path)

    real_append = RecordLog.append
    calls = {"n": 0}

    def flaky(self, record):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
        return real_append(self, record)

    with (
        patch("swarmbus.observe.aiomqtt.Client", side_effect=[first, second]),
        patch.object(RecordLog, "append", flaky),
    ):
        await observer.run(reconnect_initial=0.01, reconnect_max=0.02)

    assert first._client.acks == []  # left unacknowledged: the broker redelivers
    assert second._client.acks == [(3, 1)]
    [record] = _records(tmp_path / "rec")
    assert record["envelope"]["id"] == msg.id
    assert (tmp_path / "rec" / "record.jsonl").read_bytes().endswith(b"\n")


def test_a_failed_append_does_not_mark_the_message_seen(tmp_path):
    from swarmbus.observe import RecordLog

    observer = _observer(tmp_path)
    observer.open()
    msg = _msg("alice", "bob")
    with patch.object(RecordLog, "append", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            observer.handle("agents/bob/inbox", msg.to_json())
    assert observer.handle("agents/bob/inbox", msg.to_json()) is True
    assert len(_records(tmp_path / "rec")) == 1


def test_a_markdown_write_error_is_only_a_warning(tmp_path):
    observer = _observer(tmp_path)
    observer.open()
    msg = _msg("alice", "bob")
    with patch("swarmbus.observe.append_markdown", side_effect=OSError("nope")):
        assert observer.handle("agents/bob/inbox", msg.to_json()) is True
    assert len(_records(tmp_path / "rec")) == 1


async def test_a_broker_disconnect_reconnects_with_backoff(tmp_path):
    import aiomqtt

    class _Dropping(_FakeClient):
        async def __aenter__(self):
            raise aiomqtt.MqttError("gone")

    msg = _msg("alice", "bob")
    good = _FakeClient([_delivery("agents/bob/inbox", msg.to_json(), 1)])
    with patch("swarmbus.observe.aiomqtt.Client", side_effect=[_Dropping(), good]):
        await _observer(tmp_path).run(reconnect_initial=0.01, reconnect_max=0.02)
    assert len(_records(tmp_path / "rec")) == 1
    assert good._client.acks == [(1, 1)]


def test_open_replays_the_log_and_rerenders_markdown(tmp_path):
    from swarmbus.observe import Observer

    observer = _observer(tmp_path)
    observer.open()
    msg = _msg("alice", "bob", body="kept")
    observer.handle("agents/bob/inbox", msg.to_json())
    for path in (tmp_path / "rec").glob("*.md"):
        path.unlink()

    again = Observer("recorder", tmp_path / "rec", clock=lambda: T0)
    again.open()
    assert again.handle("agents/bob/inbox", msg.to_json()) is True
    texts = [p.read_text() for p in (tmp_path / "rec").glob("conversation-*.md")]
    assert len(texts) == 1 and "kept" in texts[0]
    assert len(_records(tmp_path / "rec")) == 1


# --- the recipient comes from the topic, one read at open ----------------------


async def test_a_spoofed_to_is_recorded_under_the_topic_recipient(tmp_path):
    msg = _msg("alice", "carol")
    await _run(_observer(tmp_path), [_delivery("agents/bob/inbox", msg.to_json(), 1)])
    [path] = (tmp_path / "rec").glob("conversation-*.md")
    text = path.read_text()
    assert "→ `bob` ⚠ (envelope to: `carol`)" in text
    assert "- topic: `agents/bob/inbox`\n" in text
    assert "→ `carol`" not in text
    [record] = _records(tmp_path / "rec")
    assert record["envelope"]["to"] == "carol"


async def test_a_rooted_inbox_recipient_comes_from_the_topic(tmp_path):
    from swarmbus.topics import TopicMap

    spoofed = _msg("alice", "carol")
    honest = _msg("alice", "bob")
    observer = _observer(tmp_path, topics=TopicMap(root="fleet"))
    await _run(
        observer,
        [
            _delivery("fleet/agents/bob/inbox", spoofed.to_json(), 1),
            _delivery("fleet/agents/bob/inbox", honest.to_json(), 2),
        ],
    )
    texts = [p.read_text() for p in (tmp_path / "rec").glob("conversation-*.md")]
    [first] = [t for t in texts if spoofed.id in t]
    [second] = [t for t in texts if honest.id in t]
    assert "→ `bob` ⚠ (envelope to: `carol`)" in first
    assert "→ `bob`\n" in second and "⚠" not in second


def test_open_reads_the_log_once(tmp_path):
    from swarmbus.observe import Observer, iter_records

    observer = _observer(tmp_path)
    observer.open()
    msg = _msg("alice", "bob")
    observer.handle("agents/bob/inbox", msg.to_json())

    again = Observer("recorder", tmp_path / "rec", clock=lambda: T0)
    with patch("swarmbus.observe.iter_records", wraps=iter_records) as spy:
        again.open()
    assert spy.call_count == 1
    assert ("agents/bob/inbox", msg.id) in again.view.seen_messages
    assert list((tmp_path / "rec").glob("conversation-*.md"))


# --- persistent local errors end the run -------------------------------------


async def test_a_permission_error_during_a_run_exits_without_reconnecting(tmp_path):
    from swarmbus.observe import RecordLog, RecordPermissionError

    msg = _msg("alice", "bob")
    first = _FakeClient([_delivery("agents/bob/inbox", msg.to_json(), 3)])
    second = _FakeClient([])
    observer = _observer(tmp_path)

    with (
        patch(
            "swarmbus.observe.aiomqtt.Client", side_effect=[first, second]
        ) as client_cls,
        patch.object(
            RecordLog,
            "append",
            side_effect=RecordPermissionError("record file is mode 0o644; chmod 600"),
        ),
    ):
        with pytest.raises(RecordPermissionError):
            await observer.run(reconnect_initial=0.01, reconnect_max=0.02)

    assert client_cls.call_count == 1
    assert first._client.acks == []
    assert second.published == []
    states = [
        json.loads(payload)["state"]
        for topic, payload, _qos, _retain in first.published
        if topic == "agents/recorder/presence"
    ]
    assert states == ["online", "offline"]


async def test_a_persistent_write_error_gives_up_after_bounded_retries(tmp_path):
    import errno

    from swarmbus.observe import RecordLog, RecordWriteError

    msg = _msg("alice", "bob")
    fakes = [
        _FakeClient([_delivery("agents/bob/inbox", msg.to_json(), n)])
        for n in range(1, 5)
    ]
    observer = _observer(tmp_path)

    with (
        patch("swarmbus.observe.aiomqtt.Client", side_effect=fakes) as client_cls,
        patch.object(
            RecordLog,
            "append",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ),
    ):
        with pytest.raises(RecordWriteError) as info:
            await observer.run(
                reconnect_initial=0.01, reconnect_max=0.02, max_write_failures=3
            )

    assert isinstance(info.value, OSError)
    assert "3" in str(info.value)
    assert "No space left on device" in str(info.value)
    assert client_cls.call_count == 3
    assert all(fake._client.acks == [] for fake in fakes)


async def test_a_successful_write_resets_the_write_failure_count(tmp_path):
    from swarmbus.observe import RecordLog

    a = _msg("alice", "bob", body="first")
    b = _msg("alice", "bob", body="second")

    def deliver(*msgs):
        return _FakeClient(
            [_delivery("agents/bob/inbox", m.to_json(), i) for i, m in enumerate(msgs)]
        )

    fakes = [
        deliver(a),
        deliver(a),
        deliver(a, b),
        deliver(b),
        deliver(b),
        _FakeClient([]),
    ]
    real_append = RecordLog.append
    calls = {"n": 0}

    def flaky(self, record):
        calls["n"] += 1
        if calls["n"] in (1, 2, 4, 5):
            raise OSError("disk hiccup")
        return real_append(self, record)

    observer = _observer(tmp_path)
    with (
        patch("swarmbus.observe.aiomqtt.Client", side_effect=fakes),
        patch.object(RecordLog, "append", flaky),
    ):
        await observer.run(
            reconnect_initial=0.01, reconnect_max=0.02, max_write_failures=3
        )

    ids = sorted(r["envelope"]["id"] for r in _records(tmp_path / "rec"))
    assert ids == sorted([a.id, b.id])
