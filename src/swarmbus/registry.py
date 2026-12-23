from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .message import _compact_json_bytes, _validate_agent_id, sanitize_field
from .topics import (
    DEFAULT_TOPICS,
    TopicMap,
    agent_id_for_topic_address,
    topic_address_for_agent,
)

MAX_STATUS_LENGTH = 280
MAX_WORKING_SET_ENTRIES = 64
MAX_WORKING_SET_LENGTH = 1024
MAX_CAPABILITY_ENTRIES = 64
MAX_CAPABILITY_LENGTH = 128
DEFAULT_STATE_PAGE_SIZE = 50
MAX_STATE_PAGE_SIZE = 100
MAX_STATE_PAGE_BYTES = 768 * 1024
AgentLifecycle = Literal["named", "transient"]
_STATE_CURSOR_PREFIX = b"swarmbus-state-v1:"


def _encode_state_cursor(agent_id: str) -> str:
    return base64.urlsafe_b64encode(
        _STATE_CURSOR_PREFIX + agent_id.encode("utf-8")
    ).decode("ascii").rstrip("=")


def _decode_state_cursor(cursor: str) -> str:
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("cursor must be a non-empty opaque string")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = base64.b64decode(
            padded,
            altchars=b"-_",
            validate=True,
        )
        if not payload.startswith(_STATE_CURSOR_PREFIX):
            raise ValueError
        agent_id = payload[len(_STATE_CURSOR_PREFIX):].decode("utf-8")
        return _validate_agent_id(agent_id)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid agent-state cursor") from exc


#: Payload key holding the first-sighting stamp maintenance writes onto a
#: presence record that has no registry record to age against.
PRESENCE_FIRST_SEEN_OFFLINE_KEY = "first_seen_offline"


def _normalize_string_list(
    value: object,
    *,
    field_name: str,
    max_items: int,
    max_item_length: int,
) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list of strings")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"{field_name} must contain only strings")
        item = sanitize_field(item).strip()
        if not item:
            raise ValueError(f"{field_name} entries cannot be empty")
        if len(item) > max_item_length:
            raise ValueError(
                f"{field_name} entries cannot exceed "
                f"{max_item_length} characters"
            )
        if item not in seen:
            if len(normalized) >= max_items:
                raise ValueError(f"{field_name} cannot exceed {max_items} entries")
            seen.add(item)
            normalized.append(item)
    return normalized


class RegistryRecord(BaseModel):
    schema_version: Literal[1] = 1
    agent_id: str
    #: Set only by an agent at a two-level address. Readers take the address
    #: from the topic; this is the same value for whoever reads the payload.
    topic_address: str | None = None
    status: str = ""
    working_set: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    lifecycle: AgentLifecycle = "named"
    durability: Literal["durable", "ephemeral", "unknown"] = "unknown"
    started_at: datetime
    state_updated_at: datetime | None = None
    last_seen: datetime

    @field_validator("agent_id")
    @classmethod
    def validate_agent_id(cls, value: str) -> str:
        return _validate_agent_id(value)

    @field_validator("started_at", "state_updated_at", "last_seen")
    @classmethod
    def validate_aware_timestamp(
        cls, value: datetime | None
    ) -> datetime | None:
        # state_updated_at is absent on records from runtimes that predate it.
        if value is not None and (
            value.tzinfo is None or value.utcoffset() is None
        ):
            raise ValueError("registry timestamps must be timezone-aware")
        return value

    @field_validator("status", mode="before")
    @classmethod
    def validate_status(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("status must be a string")
        sanitized = sanitize_field(value)
        if len(sanitized) > MAX_STATUS_LENGTH:
            raise ValueError(f"status exceeds {MAX_STATUS_LENGTH} characters")
        return sanitized

    @field_validator("working_set", mode="before")
    @classmethod
    def normalize_working_set(cls, value: object) -> list[str]:
        return _normalize_string_list(
            value,
            field_name="working_set",
            max_items=MAX_WORKING_SET_ENTRIES,
            max_item_length=MAX_WORKING_SET_LENGTH,
        )

    @field_validator("capabilities", mode="before")
    @classmethod
    def normalize_capabilities(cls, value: object) -> list[str]:
        return _normalize_string_list(
            value,
            field_name="capabilities",
            max_items=MAX_CAPABILITY_ENTRIES,
            max_item_length=MAX_CAPABILITY_LENGTH,
        )

    @model_validator(mode="after")
    def validate_topic_address(self) -> "RegistryRecord":
        topic_address_for_agent(self.agent_id, self.topic_address)
        return self

    @property
    def resolved_topic_address(self) -> str:
        return self.topic_address or self.agent_id

    def to_json(self) -> str:
        # A record without an address stays byte-identical to the ones older
        # runtimes publish.
        return self.model_dump_json(
            exclude={"topic_address"} if self.topic_address is None else None
        )

    @classmethod
    def from_mqtt(
        cls,
        topic: str,
        payload: str | bytes,
        *,
        topics: TopicMap = DEFAULT_TOPICS,
    ) -> "RegistryRecord":
        # Topic ownership is authoritative; reject conflicting payload identity.
        topic_address = topics.registry_address(topic)
        topic_agent = agent_id_for_topic_address(topic_address)
        record = cls.model_validate_json(payload)
        if record.agent_id != topic_agent:
            raise ValueError(
                f"registry agent_id {record.agent_id!r} does not match "
                f"topic agent {topic_agent!r}"
            )
        if record.topic_address not in (None, topic_address):
            raise ValueError(
                f"registry topic_address {record.topic_address!r} does not "
                f"match topic address {topic_address!r}"
            )
        if topic_address != record.agent_id:
            record = record.model_copy(update={"topic_address": topic_address})
        return record


class PresenceRecord(BaseModel):
    schema_version: Literal[1] = 1
    agent_id: str
    topic_address: str | None = None
    state: Literal["online", "offline"]
    connected_at: datetime | None = None
    reason: str | None = None
    #: When maintenance first observed this record offline with no registry
    #: record to age against. Written by GC, never by the agent itself.
    first_seen_offline: datetime | None = None

    @field_validator("agent_id")
    @classmethod
    def validate_agent_id(cls, value: str) -> str:
        return _validate_agent_id(value)

    @field_validator("reason", mode="before")
    @classmethod
    def validate_reason(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("reason must be a string")
        return sanitize_field(value)

    @field_validator("first_seen_offline")
    @classmethod
    def validate_aware_first_seen_offline(
        cls,
        value: datetime | None,
    ) -> datetime | None:
        # Retention is computed from this field, so a naive value would make
        # the subtraction raise mid-collection. Reject it as malformed here.
        if value is not None and (
            value.tzinfo is None or value.utcoffset() is None
        ):
            raise ValueError("first_seen_offline must be timezone-aware")
        return value

    @model_validator(mode="after")
    def validate_topic_address(self) -> "PresenceRecord":
        topic_address_for_agent(self.agent_id, self.topic_address)
        return self

    @property
    def resolved_topic_address(self) -> str:
        return self.topic_address or self.agent_id

    def to_json(self) -> str:
        return self.model_dump_json(exclude_none=True)

    @classmethod
    def from_mqtt(
        cls,
        topic: str,
        payload: str | bytes,
        *,
        topics: TopicMap = DEFAULT_TOPICS,
    ) -> "PresenceRecord":
        # Apply the same topic-identity check as RegistryRecord.
        topic_address = topics.presence_address(topic)
        topic_agent = agent_id_for_topic_address(topic_address)

        data = json.loads(payload)
        if "agent_id" not in data and "agent" in data:
            # Every key the current schema keeps has to be carried across, or
            # it is silently dropped on read: a stamp that does not survive
            # this translation would be rewritten on every maintenance pass.
            data = {
                "schema_version": 1,
                "agent_id": data["agent"],
                "topic_address": data.get("topic_address"),
                "state": data.get("status"),
                "connected_at": data.get("connected_at"),
                "reason": data.get("reason"),
                PRESENCE_FIRST_SEEN_OFFLINE_KEY: data.get(
                    PRESENCE_FIRST_SEEN_OFFLINE_KEY
                ),
            }
        record = cls.model_validate(data)
        if record.agent_id != topic_agent:
            raise ValueError(
                f"presence agent_id {record.agent_id!r} does not match "
                f"topic agent {topic_agent!r}"
            )
        if record.topic_address not in (None, topic_address):
            raise ValueError(
                f"presence topic_address {record.topic_address!r} does not "
                f"match topic address {topic_address!r}"
            )
        if topic_address != record.agent_id:
            record = record.model_copy(update={"topic_address": topic_address})
        return record


def presence_payload(
    agent_id: str,
    state: Literal["online", "offline"],
    *,
    reason: str | None = None,
    topic_address: str | None = None,
) -> str:
    """Serialize the current presence payload."""
    return PresenceRecord(
        agent_id=agent_id,
        topic_address=topic_address,
        state=state,
        connected_at=(
            datetime.now(timezone.utc) if state == "online" else None
        ),
        reason=reason,
    ).to_json()


def stamp_presence_payload(
    payload: str | bytes,
    *,
    first_seen_offline: datetime,
) -> str:
    """Add the first-seen-offline stamp to an observed presence payload.

    Edits the payload as observed instead of re-serializing a
    ``PresenceRecord``: older records carry different keys, and rebuilding
    them from the current schema would rewrite them while claiming only to
    add a timestamp. Callers decide *whether* to stamp (see
    :func:`orphan_presence_action`); this only writes it.
    """

    if first_seen_offline.tzinfo is None or (
        first_seen_offline.utcoffset() is None
    ):
        raise ValueError("first_seen_offline must be timezone-aware")
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise ValueError("presence payload must be a JSON object")
    return json.dumps(
        {
            **data,
            PRESENCE_FIRST_SEEN_OFFLINE_KEY: first_seen_offline.isoformat(),
        }
    )


class OrphanPresenceAction(str, Enum):
    """What maintenance owes one presence record with no registry record."""

    ONLINE = "online"
    STAMP = "stamp"
    WAIT = "wait"
    COLLECT = "collect"


def orphan_presence_action(
    *,
    presence: PresenceRecord,
    now: datetime,
    retention_seconds: float,
) -> OrphanPresenceAction:
    """Decide the next action for a presence record with no registry record.

    Such a record has no registry ``last_seen`` to age against, so the first
    pass that sees one offline stamps ``first_seen_offline`` into the
    retained payload and later passes age from that stamp.

    A stamped record is only ever aged, never stamped again: re-stamping
    would reset the clock on every pass, so its age could never exceed one
    maintenance interval and it would never be collected. That also makes
    this idempotent, and makes a stamp dated ahead of the clock wait rather
    than be rewritten.
    """

    if retention_seconds <= 0:
        raise ValueError("retention_seconds must be positive")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    if presence.state == "online":
        return OrphanPresenceAction.ONLINE
    first_seen = presence.first_seen_offline
    if first_seen is None:
        return OrphanPresenceAction.STAMP
    if (now - first_seen).total_seconds() > retention_seconds:
        return OrphanPresenceAction.COLLECT
    return OrphanPresenceAction.WAIT


class PresenceEvidence(str, Enum):
    """Strength of the retained evidence about an identity's presence."""

    ONLINE = "online"
    OFFLINE = "offline"
    UNCONFIRMED = "unconfirmed"


def presence_evidence(
    *,
    record: RegistryRecord | None,
    presence: PresenceRecord | None,
    now: datetime,
    stale_after_seconds: float,
) -> PresenceEvidence:
    if stale_after_seconds <= 0:
        raise ValueError("stale_after_seconds must be positive")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if presence is None:
        return PresenceEvidence.UNCONFIRMED
    if presence.state == "offline":
        return PresenceEvidence.OFFLINE
    if record is None:
        return PresenceEvidence.ONLINE
    age_seconds = (now - record.last_seen).total_seconds()
    if age_seconds < 0 or age_seconds <= stale_after_seconds:
        return PresenceEvidence.ONLINE
    return PresenceEvidence.UNCONFIRMED


class GCDecisionReason(str, Enum):
    """Why a registry record was preserved or selected for transient GC."""

    ELIGIBLE = "eligible"
    NAMED = "named"
    UNKNOWN_DURABILITY = "unknown-durability"
    ONLINE = "online"
    UNCONFIRMED = "unconfirmed"
    WITHIN_RETENTION = "within-retention"
    CLOCK_SKEW = "clock-skew"


class TransientGCDecision(BaseModel):
    agent_id: str
    eligible: bool
    reason: GCDecisionReason
    age_seconds: float


def transient_gc_decision(
    *,
    record: RegistryRecord,
    presence: PresenceRecord | None,
    now: datetime,
    stale_after_seconds: float,
    retention_seconds: float,
) -> TransientGCDecision:
    """Return the deletion decision for one validated registry snapshot."""

    if stale_after_seconds <= 0:
        raise ValueError("stale_after_seconds must be positive")
    if retention_seconds <= stale_after_seconds:
        raise ValueError(
            "retention_seconds must be longer than stale_after_seconds"
        )
    if presence is not None and presence.agent_id != record.agent_id:
        raise ValueError(
            f"presence agent_id {presence.agent_id!r} does not match "
            f"registry agent_id {record.agent_id!r}"
        )
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if record.last_seen.tzinfo is None or record.last_seen.utcoffset() is None:
        raise ValueError("registry last_seen must be timezone-aware")

    age_seconds = (now - record.last_seen).total_seconds()
    decision = {
        "agent_id": record.agent_id,
        "age_seconds": age_seconds,
    }

    if record.durability == "unknown":
        return TransientGCDecision(
            **decision,
            eligible=False,
            reason=GCDecisionReason.UNKNOWN_DURABILITY,
        )
    if record.lifecycle == "named":
        return TransientGCDecision(
            **decision,
            eligible=False,
            reason=GCDecisionReason.NAMED,
        )
    if age_seconds < 0:
        return TransientGCDecision(
            **decision,
            eligible=False,
            reason=GCDecisionReason.CLOCK_SKEW,
        )
    evidence = presence_evidence(
        record=record,
        presence=presence,
        now=now,
        stale_after_seconds=stale_after_seconds,
    )
    if evidence is PresenceEvidence.ONLINE:
        return TransientGCDecision(
            **decision,
            eligible=False,
            reason=GCDecisionReason.ONLINE,
        )
    if evidence is PresenceEvidence.UNCONFIRMED:
        return TransientGCDecision(
            **decision,
            eligible=False,
            reason=GCDecisionReason.UNCONFIRMED,
        )
    if age_seconds <= retention_seconds:
        return TransientGCDecision(
            **decision,
            eligible=False,
            reason=GCDecisionReason.WITHIN_RETENTION,
        )
    return TransientGCDecision(
        **decision,
        eligible=True,
        reason=GCDecisionReason.ELIGIBLE,
    )


class RegistryCache:
    """In-memory view of retained directory records, keyed by topic address."""

    def __init__(
        self,
        *,
        stale_after_seconds: float,
        topics: TopicMap = DEFAULT_TOPICS,
    ) -> None:
        if stale_after_seconds <= 0:
            raise ValueError("stale_after_seconds must be positive")
        self.stale_after_seconds = stale_after_seconds
        self.topics = topics
        self._registry: dict[str, RegistryRecord] = {}
        self._presence: dict[str, PresenceRecord] = {}

    def clear(self) -> None:
        self._registry.clear()
        self._presence.clear()

    def update_registry(self, topic: str, payload: str | bytes) -> RegistryRecord:
        record = RegistryRecord.from_mqtt(topic, payload, topics=self.topics)
        self._registry[record.resolved_topic_address] = record
        return record

    def update_presence(self, topic: str, payload: str | bytes) -> PresenceRecord:
        record = PresenceRecord.from_mqtt(topic, payload, topics=self.topics)
        self._presence[record.resolved_topic_address] = record
        return record

    def remove_registry(self, topic: str) -> None:
        self._registry.pop(self.topics.registry_address(topic), None)

    def remove_presence(self, topic: str) -> None:
        self._presence.pop(self.topics.presence_address(topic), None)

    def addresses(self, agent_id: str) -> tuple[str, ...]:
        addresses = {
            address
            for address, record in self._registry.items()
            if record.agent_id == agent_id
        }
        addresses.update(
            address
            for address, record in self._presence.items()
            if record.agent_id == agent_id
        )
        return tuple(sorted(addresses))

    def _presence_evidence_at(
        self,
        address: str,
        *,
        now: datetime,
    ) -> PresenceEvidence:
        return presence_evidence(
            record=self._registry.get(address),
            presence=self._presence.get(address),
            now=now,
            stale_after_seconds=self.stale_after_seconds,
        )

    def _preferred_address(
        self,
        agent_id: str,
        *,
        now: datetime | None = None,
    ) -> str:
        addresses = self.addresses(agent_id)
        if not addresses:
            raise KeyError(agent_id)
        current = now or datetime.now(timezone.utc)
        earliest = datetime.min.replace(tzinfo=timezone.utc)

        def rank(address: str) -> tuple[bool, datetime, datetime, str]:
            record = self._registry.get(address)
            presence = self._presence.get(address)
            return (
                self._presence_evidence_at(address, now=current)
                is PresenceEvidence.ONLINE,
                record.last_seen if record else earliest,
                (
                    presence.connected_at
                    if presence and presence.connected_at
                    else earliest
                ),
                address,
            )

        return max(addresses, key=rank)

    def topic_address(self, agent_id: str) -> str:
        """Where to reach an agent: its live, freshest observed address.

        An unseen agent falls back to one level for compatibility with
        existing ids that contain the namespace separator.
        """
        try:
            return self._preferred_address(agent_id)
        except KeyError:
            return agent_id

    def _is_online(self, agent_id: str, *, now: datetime | None = None) -> bool:
        current = now or datetime.now(timezone.utc)
        return any(
            self._presence_evidence_at(address, now=current)
            is PresenceEvidence.ONLINE
            for address in self.addresses(agent_id)
        )

    def online_agent_ids(self) -> list[str]:
        agent_ids = {
            record.agent_id
            for record in (*self._registry.values(), *self._presence.values())
        }
        return sorted(
            agent_id for agent_id in agent_ids if self._is_online(agent_id)
        )

    def get_state(self, agent_id: str) -> dict:
        current = datetime.now(timezone.utc)
        address = self._preferred_address(agent_id, now=current)
        record = self._registry.get(address)
        presence = self._presence.get(address)
        evidence = self._presence_evidence_at(address, now=current)
        state = {
            "agent_id": agent_id,
            "online": self._is_online(agent_id, now=current),
            "presence_evidence": evidence.value,
            "untrusted": True,
            "status": record.status if record else "",
            "working_set": list(record.working_set) if record else [],
            "capabilities": list(record.capabilities) if record else [],
            "lifecycle": record.lifecycle if record else "unknown",
            "durability": record.durability if record else "unknown",
            "started_at": record.started_at.isoformat() if record else None,
            "state_updated_at": (
                record.state_updated_at.isoformat()
                if record and record.state_updated_at
                else None
            ),
            "last_seen": record.last_seen.isoformat() if record else None,
        }
        if address != agent_id:
            state["topic_address"] = address
        if presence and presence.state == "offline" and presence.reason:
            state["offline_reason"] = presence.reason
        return state

    def list_states(
        self,
        *,
        include_offline: bool = False,
        lifecycle: AgentLifecycle | None = None,
    ) -> list[dict]:
        agent_ids = sorted({
            record.agent_id
            for record in (*self._registry.values(), *self._presence.values())
        })
        states = [self.get_state(agent_id) for agent_id in agent_ids]
        if lifecycle is not None:
            states = [
                state for state in states
                if state["lifecycle"] == lifecycle
            ]
        if include_offline:
            return states
        return [state for state in states if state["online"]]

    def list_states_page(
        self,
        *,
        include_offline: bool = False,
        lifecycle: AgentLifecycle | None = None,
        limit: int = DEFAULT_STATE_PAGE_SIZE,
        cursor: str | None = None,
    ) -> dict:
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= MAX_STATE_PAGE_SIZE
        ):
            raise ValueError(
                f"limit must be in 1..{MAX_STATE_PAGE_SIZE}"
            )
        after_agent_id = (
            _decode_state_cursor(cursor) if cursor is not None else None
        )
        states = self.list_states(
            include_offline=include_offline,
            lifecycle=lifecycle,
        )
        if after_agent_id is not None:
            states = [
                state
                for state in states
                if state["agent_id"] > after_agent_id
            ]

        items: list[dict] = []
        # The cap covers the items array. The 1 MiB RPC frame leaves room
        # for the page object, cursor, and RPC envelope.
        serialized_bytes = 2
        for state in states:
            item_bytes = len(_compact_json_bytes(state))
            if item_bytes + 2 > MAX_STATE_PAGE_BYTES:
                state = {
                    "agent_id": state["agent_id"],
                    "online": state["online"],
                    "lifecycle": state["lifecycle"],
                    "oversized": True,
                    "untrusted": True,
                }
                item_bytes = len(_compact_json_bytes(state))
            added_bytes = item_bytes + (1 if items else 0)
            if serialized_bytes + added_bytes > MAX_STATE_PAGE_BYTES:
                break
            items.append(state)
            serialized_bytes += added_bytes
            if len(items) == limit:
                break

        if states and not items:
            raise ValueError(
                "one agent-state row exceeds the serialized page limit"
            )
        next_cursor = (
            _encode_state_cursor(items[-1]["agent_id"])
            if len(items) < len(states)
            else None
        )
        return {"items": items, "next_cursor": next_cursor}
