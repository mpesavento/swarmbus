from __future__ import annotations

import asyncio
import json
import os
import re as _re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import aiomqtt
import click
from pydantic import ValidationError

from .archive import SQLiteMessageStore, state_db_path
from .bus import DEFAULT_OUTBOX_KEEP, DEFAULT_OUTBOX_MAX_BYTES, AgentBus
from .config import ConfigError, LoadedConfig, load_config
from .handlers.file_bridge import FileBridgeHandler
from .handlers.direct_invoke import DEFAULT_INVOKE_TIMEOUT, DirectInvocationHandler
from .handlers.persistent import PersistentListenerHandler
from .maintenance import RegistryMaintenance
from .runtime import _ManualAckUnavailable
from .observe import RECORDER_CAPABILITY, Observer, check_record_dir, find_messages
from .local_rpc import (
    LocalRPCDaemonMismatch,
    LocalRPCError,
    LocalRPCOwnershipError,
    LocalRPCStartTimeout,
    daemon_settings,
    ensure_daemon,
    probe_daemon,
    run_mcp_daemon,
    run_mcp_proxy,
)
from .mcp_server import _MCP_AVAILABLE
from .message import (
    DEFAULT_HOP_LIMIT,
    DEFAULT_RATE_COOLDOWN,
    DEFAULT_RATE_LIMIT,
    UNTRUSTED_METADATA_LABEL,
    _validate_agent_id,
    _validate_registered_agent_id,
    frame_body,
    sanitize_field,
)
from .topics import (
    DEFAULT_TOPICS,
    UNIT_PREFIX,
    UNIT_SUFFIX,
    TopicMap,
    topic_address_for_agent,
)
from .trip_alert import TripAlerter


_DOCTOR_UNVERIFIED_EXIT_CODE = 3


@click.group()
@click.option("--config", "config_path", default=None, envvar="SWARMBUS_CONFIG",
              help="INI file of defaults for host settings (broker, agent id, limits, outbox). "
                   "Flags and env vars beat it. Default ~/.swarmbus/config.ini when present. "
                   "[env: SWARMBUS_CONFIG]")
@click.pass_context
def main(ctx: click.Context, config_path: str | None) -> None:
    """swarmbus — reactive MQTT messaging for AI agents."""
    try:
        loaded = load_config(config_path)
    except ConfigError as exc:
        click.echo(f"[swarmbus] {exc}", err=True)
        ctx.exit(2)
    for warning in loaded.warnings:
        click.echo(f"[swarmbus] warning: {warning}", err=True)
    ctx.obj = loaded
    # topic_root is left out: _resolve_topic_root reads the file itself,
    # because ranking an empty SWARMBUS_TOPIC_ROOT above the file needs the
    # absent-vs-empty distinction a default_map entry would hide.
    defaults = {k: v for k, v in loaded.params.items() if k != "topic_root"}
    ctx.default_map = {
        name: {k: v for k, v in defaults.items() if k in {p.name for p in cmd.params}}
        for name, cmd in main.commands.items()
    }


def _config() -> LoadedConfig:
    """The root group's loaded config, or an empty one when a subcommand runs bare."""
    obj = click.get_current_context().find_root().obj
    return obj if isinstance(obj, LoadedConfig) else LoadedConfig()


# ---------------------------------------------------------------------------


class _PortType(click.ParamType):
    name = "integer"

    def convert(self, value, param, ctx):
        if value == "":
            return None
        return click.INT.convert(value, param, ctx)


def _empty_is_unset(ctx, param, value):
    """An empty --broker / --port counts as not given, so the config file's
    value and then the built-in default apply; the Claude Code plugin passes
    both even when its settings are empty (#84)."""
    if value is None or value == "":
        configured = ctx.lookup_default(param.name)
        return configured if configured is not None else param.default
    return value


def _broker_address_options(func):
    """Apply --broker and --port (rendered in that order) to a Click command."""
    func = click.option(
        "--port", type=_PortType(), default=1883, show_default=True,
        callback=_empty_is_unset,
    )(func)
    func = click.option(
        "--broker", default="localhost", show_default=True,
        callback=_empty_is_unset,
    )(func)
    return func


def _broker_auth_options(func):
    """Apply --username / --password / --ca-cert / --client-cert /
    --client-key / --tls to a Click command.

    Stacked in reverse so the rendered --help order matches the listing
    above (Click decorators apply bottom-up).
    """
    func = click.option(
        "--tls/--no-tls",
        default=False,
        envvar="SWARMBUS_BROKER_TLS",
        help="Enable TLS without mTLS (CA from system trust unless "
             "--ca-cert is set). [env: SWARMBUS_BROKER_TLS]",
    )(func)
    func = click.option(
        "--client-key",
        default=None,
        envvar="SWARMBUS_BROKER_CLIENT_KEY",
        help="Path to client TLS key for mTLS. Set with --client-cert. "
             "[env: SWARMBUS_BROKER_CLIENT_KEY]",
    )(func)
    func = click.option(
        "--client-cert",
        default=None,
        envvar="SWARMBUS_BROKER_CLIENT_CERT",
        help="Path to client TLS certificate for mTLS. Set with "
             "--client-key. [env: SWARMBUS_BROKER_CLIENT_CERT]",
    )(func)
    func = click.option(
        "--ca-cert",
        default=None,
        envvar="SWARMBUS_BROKER_CA_CERT",
        help="Path to a CA bundle that signs the broker certificate. "
             "Implies TLS. [env: SWARMBUS_BROKER_CA_CERT]",
    )(func)
    func = click.option(
        "--password",
        default=None,
        envvar="SWARMBUS_BROKER_PASSWORD",
        help="Broker password. [env: SWARMBUS_BROKER_PASSWORD]",
    )(func)
    func = click.option(
        "--username",
        default=None,
        envvar="SWARMBUS_BROKER_USERNAME",
        help="Broker username. [env: SWARMBUS_BROKER_USERNAME]",
    )(func)
    return func


_TOPIC_ROOT_ENVVAR = "SWARMBUS_TOPIC_ROOT"


def _resolve_topic_root(ctx, param, value) -> str:
    """Resolve the root from the flag, else the env var, else the config file.

    Click supplies none of it. Its env lookup treats an empty variable as
    unset, while an exported empty root is a request for the unrooted layout
    that has to beat a root in the config file. Ranking the sources here also
    leaves `value is None` as the whole test for "no flag was passed":
    `ctx.get_parameter_source` is not usable for it, because click 8.4.0
    returns None from it for every source while a callback is running.
    """
    if value is not None:
        raw, hint = value, None
    elif _TOPIC_ROOT_ENVVAR in os.environ:
        # Name where the value came from: a root out of the environment is
        # not a flag the user can see on the command line.
        raw, hint = os.environ[_TOPIC_ROOT_ENVVAR], _TOPIC_ROOT_ENVVAR
    else:
        # Already normalized by config.py, which reports an unusable root as
        # the config error it is.
        return str(_config().params.get("topic_root", ""))
    try:
        return TopicMap(root=raw).root
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint=hint) from exc


def _topic_root_option(func):
    """Apply --topic-root to a Click command.

    One shared option, because every process on a broker has to agree on
    the root: a command left without it publishes and subscribes in a
    namespace nobody else is in, and MQTT reports no error for that. An
    explicit empty value selects the unrooted layout, even over a root set
    in the config file, and so does an empty SWARMBUS_TOPIC_ROOT.

    The env var is deliberately not Click's `envvar`: the callback reads it,
    so an exported empty root stays distinguishable from an absent one.
    """
    return click.option(
        "--topic-root",
        default=None,
        callback=_resolve_topic_root,
        help="Namespace prefix for the agent and registry topics, e.g. "
             "'fleet' gives fleet/agents/<id>/inbox. Empty (the default) "
             "keeps the unrooted layout, and an empty SWARMBUS_TOPIC_ROOT "
             "selects it even when the config file sets a root. Broadcast "
             "is never rooted. Every swarmbus process on a broker must use "
             "the same root. [env: SWARMBUS_TOPIC_ROOT]",
    )(func)


_TOPIC_ADDRESS_META_KEY = "swarmbus.topic_address"


def _store_topic_address(ctx, _param, value):
    ctx.meta[_TOPIC_ADDRESS_META_KEY] = value or None


def _configured_topic_address(agent_id: str) -> str | None:
    """Return this command's validated two-level topic address."""
    address = click.get_current_context().meta[_TOPIC_ADDRESS_META_KEY]
    if address is None:
        return None
    try:
        topic_address_for_agent(agent_id, address)
    except ValueError as exc:
        raise click.UsageError(f"--topic-address: {exc}") from exc
    return address if "/" in address else None



def _state_dir_option(func):
    return click.option(
        "--state-dir",
        default="~/.local/state/swarmbus",
        envvar="SWARMBUS_STATE_DIR",
        show_default=True,
        help="Directory for the agent's SQLite state db, one file per agent "
             "and topic root. [env: SWARMBUS_STATE_DIR]",
    )(func)


def _hop_limit_option(func):
    return click.option(
        "--hop-limit",
        type=click.IntRange(min=0),
        default=DEFAULT_HOP_LIMIT,
        envvar="SWARMBUS_HOP_LIMIT",
        show_default=True,
        help="Hold any message more than this many replies deep and hold every "
             "later message from its sender until a person resets it with "
             "`swarmbus held`. [env: SWARMBUS_HOP_LIMIT]",
    )(func)


def _rate_limit_options(func):
    func = click.option(
        "--rate-cooldown",
        type=click.FloatRange(min=0),
        default=DEFAULT_RATE_COOLDOWN,
        envvar="SWARMBUS_RATE_COOLDOWN",
        show_default=True,
        help="Seconds a sender that went over --rate-limit stays held. "
             "[env: SWARMBUS_RATE_COOLDOWN]",
    )(func)
    return click.option(
        "--rate-limit",
        type=click.IntRange(min=0),
        default=DEFAULT_RATE_LIMIT,
        envvar="SWARMBUS_RATE_LIMIT",
        show_default=True,
        help="Most messages one sender may deliver per 60 s on each topic (its "
             "inbox, broadcast). A sender that goes over is held for "
             "--rate-cooldown seconds, then admitted again on its own. 0 turns "
             "it off. [env: SWARMBUS_RATE_LIMIT]",
    )(func)


def _on_trip_option(func):
    return click.option(
        "--on-trip", "on_trip", default=None, envvar="SWARMBUS_ON_TRIP",
        help="Command run once, in the background, each time a sender is newly "
             "tripped (SWARMBUS_TRIP_* variables describe the trip; no stdin). "
             "Killed after 30s. [env: SWARMBUS_ON_TRIP]",
    )(func)


def _trip_alerter(on_trip: str | None, agent_id: str, listener: str) -> TripAlerter | None:
    if on_trip is None or not on_trip.strip():
        return None
    return TripAlerter(shlex.split(on_trip), agent_id=agent_id, listener=listener)


def _resolve_outbox(
    explicit: str | None, agent_id: str, configured: str | None = None
) -> str | None:
    """Resolve the outbox path with this precedence:

    1. `--outbox` flag (passed in `explicit`) — highest.
    2. `SWARMBUS_OUTBOX_<UPPER_AGENT_ID>` — agent-scoped env var. Hyphens in
       the agent-id become underscores so `coder-beta` → `SWARMBUS_OUTBOX_CODER_BETA`.
    3. `SWARMBUS_OUTBOX` — shared env var. Supports `{agent_id}` template.
    4. `[outbox] path` from the config file (passed in `configured`).
    5. None — no archive.

    The agent-scoped form exists so shells that leak a plain `SWARMBUS_OUTBOX`
    to multiple agent processes can still pin each agent to its own file.
    """
    if explicit is not None:
        return explicit
    scoped_key = "SWARMBUS_OUTBOX_" + agent_id.replace("-", "_").upper()
    scoped = os.environ.get(scoped_key)
    if scoped is not None:
        return scoped
    return os.environ.get("SWARMBUS_OUTBOX") or configured


@main.command()
@click.option("--agent-id", required=True, help="This agent's ID")
@click.option(
    "--to",
    "to_agent",
    required=True,
    help="Target agent ID, or the literal 'broadcast' to publish to every "
         "listening peer.",
)
@click.option("--subject", required=True, help="Message subject")
@click.option("--body", default=None, help="Message body as a string")
@click.option(
    "--body-file",
    type=click.File("r"),
    default=None,
    help="Read message body from a file (use '-' for stdin)",
)
@_broker_address_options
@click.option("--content-type", default="text/plain", show_default=True)
@click.option(
    "--priority",
    type=click.Choice(["low", "normal", "high"], case_sensitive=False),
    default="normal",
    show_default=True,
    help="Envelope priority. `high` is the gate for reactive wake wrappers "
         "(examples/claude-code-wake.sh, examples/openclaw-wake.sh) — use "
         "sparingly: it triggers a real reasoning turn on the recipient.",
)
@click.option("--reply-to", "reply_to", default=None, help="Agent id for the peer to reply to (defaults to unset)")
@click.option(
    "--outbox",
    "outbox",
    default=None,
    help="Append each sent message to this file (audit trail). Supports "
         "`{agent_id}` template. Resolution order: --outbox > "
         "SWARMBUS_OUTBOX_<UPPER_AGENT_ID> > SWARMBUS_OUTBOX > "
         "[outbox] path in the config file.",
)
@click.option(
    "--outbox-max-bytes",
    "outbox_max_bytes",
    type=click.IntRange(min=0),
    default=DEFAULT_OUTBOX_MAX_BYTES,
    envvar="SWARMBUS_MAX_OUTBOX_BYTES",
    show_default=True,
    help="Before an append would take the outbox past this many bytes, rename "
         "it to <name>.<UTC time>Z<suffix> and start a new one. 0 never "
         "rotates. [env: SWARMBUS_MAX_OUTBOX_BYTES]",
)
@click.option(
    "--outbox-keep",
    "outbox_keep",
    type=click.IntRange(min=0),
    default=DEFAULT_OUTBOX_KEEP,
    envvar="SWARMBUS_KEEP_OUTBOX_FILES",
    show_default=True,
    help="Rotated outbox files to keep; older ones are deleted. 0 keeps "
         "every one. [env: SWARMBUS_KEEP_OUTBOX_FILES]",
)
@click.option(
    "--in-reply-to",
    "in_reply_to",
    default=None,
    help="Id of the message this answers; its hops are looked up in this "
         "agent's state db. Defaults to $SWARMBUS_ID when run inside a "
         "swarmbus wake.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Send even when this message's hops are past --hop-limit; the "
         "receiver will hold it and trip you.",
)
@_hop_limit_option
@_state_dir_option
@_topic_root_option
@_broker_auth_options
@click.pass_context
def send(
    ctx: click.Context,
    agent_id: str,
    to_agent: str,
    subject: str,
    body: str | None,
    body_file: click.File | None,
    broker: str,
    port: int,
    content_type: str,
    priority: str,
    reply_to: str | None,
    outbox: str | None,
    outbox_max_bytes: int,
    outbox_keep: int,
    in_reply_to: str | None,
    force: bool,
    hop_limit: int,
    state_dir: str,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Send a message to another agent.

    Body can be supplied inline (--body) or read from a file (--body-file).
    Use '--body-file -' to read from stdin:

    \b
    swarmbus send --agent-id planner --to coder --subject report --body "short text"
    swarmbus send --agent-id planner --to coder --subject report --body-file report.md
    swarmbus send --agent-id planner --to coder --subject report --body-file -
    cat report.md | swarmbus send --agent-id planner --to coder --subject report --body-file -

    Exit 0 when sent; 2 on a usage, state db or broker error; 3, sending
    nothing, when this message's hops would be past --hop-limit (the
    receiver would hold it and trip you; --force sends it anyway).
    On success it prints `Sent to <to> (message_id <id>)`; a reply to that
    message carries the id as `in_reply_to`.
    """
    if body is not None and body_file is not None:
        raise click.UsageError("--body and --body-file are mutually exclusive")
    if body is None and body_file is None:
        raise click.UsageError("One of --body or --body-file is required")

    if body_file is not None:
        body = body_file.read()

    env_hops = os.environ.get("SWARMBUS_HOPS") or None
    if env_hops is not None and not _re.fullmatch(r"[0-9]+", env_hops):
        raise click.UsageError(
            f"SWARMBUS_HOPS must be a non-negative integer, got {env_hops!r}"
        )

    topics = TopicMap(root=topic_root)
    # Building the bus validates --agent-id before a path is built from it.
    bus = AgentBus(
        agent_id=agent_id,
        broker=broker,
        port=port,
        username=username,
        password=password,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        topics=topics,
    )

    parent_id = in_reply_to or os.environ.get("SWARMBUS_ID") or None
    local = None
    if parent_id:
        db = state_db_path(state_dir, agent_id, topics)
        if db.exists():
            try:
                local = asyncio.run(SQLiteMessageStore(db).lookup(parent_id))
            except (OSError, sqlite3.Error, RuntimeError) as exc:
                click.echo(f"[swarmbus] cannot read state db {db}: {exc}", err=True)
                sys.exit(2)

    # The larger parent count wins, so neither source can lower it.
    known = []
    if env_hops is not None:
        known.append(int(env_hops))
    if local is not None:
        known.append(local["hops"])
    if known:
        hops = 1 + max(known)
    else:
        hops = 1 if parent_id else 0

    if hops > hop_limit:
        if not force:
            click.echo(
                f"[swarmbus] not sent: this message would be hops {hops}, past the "
                f"hop limit {hop_limit}; the receiver would hold it and every later "
                "message from you. Stop replying and tell your operator. "
                "(--force sends it anyway.)",
                err=True,
            )
            sys.exit(3)
        click.echo(
            f"[swarmbus] warning: sending hops {hops}, past the hop limit "
            f"{hop_limit} (--force)",
            err=True,
        )

    if local is not None:
        origin = local["origin"] or local["from"]
    else:
        origin = os.environ.get("SWARMBUS_ORIGIN") or agent_id

    resolved_outbox = _resolve_outbox(outbox, agent_id, _config().outbox_path)
    try:
        message_id = asyncio.run(bus.send(
            to=to_agent,
            subject=subject,
            body=body,
            content_type=content_type,
            priority=priority.lower(),
            reply_to=reply_to,
            outbox_path=resolved_outbox,
            outbox_max_bytes=outbox_max_bytes,
            outbox_keep=outbox_keep,
            in_reply_to=parent_id,
            hops=hops,
            origin=origin,
        ))
    except aiomqtt.MqttError as exc:
        click.echo(f"[swarmbus] broker unreachable ({broker}:{port}): {exc}", err=True)
        sys.exit(2)
    except ValidationError as exc:
        raise click.UsageError(f"invalid message: {sanitize_field(exc)}")
    click.echo(f"Sent to {to_agent} (message_id {message_id})")


@main.command()
@click.option("--agent-id", required=True, help="This agent's ID")
@_broker_address_options
@click.option("--inbox", default=None, help="Path for file bridge (inbox.md)")
@click.option("--invoke", "invoke_cmd", default=None, help="Command to invoke on message")
@click.option(
    "--invoke-timeout",
    type=click.FloatRange(min=0),
    default=DEFAULT_INVOKE_TIMEOUT,
    envvar="SWARMBUS_INVOKE_TIMEOUT",
    show_default=True,
    help="Seconds a --invoke command may run before the daemon kills it "
         "(and everything it spawned) and goes on to the next message. "
         "0 waits forever. [env: SWARMBUS_INVOKE_TIMEOUT]",
)
@click.option(
    "--persistent/--no-persistent",
    default=True,
    show_default=True,
    help="Use an MQTT persistent session so queued QoS1 messages survive "
         "daemon restarts. Disable only if another process holds this "
         "agent's persistent session on this topic root.",
)
@_state_dir_option
@_hop_limit_option
@_rate_limit_options
@_on_trip_option
@_topic_root_option
@_broker_auth_options
def start(
    agent_id: str,
    broker: str,
    port: int,
    inbox: str | None,
    invoke_cmd: str | None,
    invoke_timeout: float,
    persistent: bool,
    state_dir: str,
    hop_limit: int,
    rate_limit: int,
    rate_cooldown: float,
    on_trip: str | None,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Start the swarmbus listener daemon."""
    from . import __version__

    topics = TopicMap(root=topic_root)
    holds_db = state_db_path(state_dir, agent_id, topics)
    bus = AgentBus(
        agent_id=agent_id,
        broker=broker,
        port=port,
        persistent=persistent,
        username=username,
        password=password,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        hold_store=SQLiteMessageStore(
            holds_db,
            hop_limit=hop_limit,
            rate_limit=rate_limit,
            rate_cooldown=rate_cooldown,
        ),
        trip_alerter=_trip_alerter(on_trip, agent_id, "start"),
        topics=topics,
    )

    if inbox:
        bus.register_handler(FileBridgeHandler(inbox))
    if invoke_cmd:
        bus.register_handler(DirectInvocationHandler(
            command=shlex.split(invoke_cmd), timeout=invoke_timeout,
        ))

    bus.register_handler(PersistentListenerHandler())

    # Verbose startup line — all the state a reader of journalctl needs to
    # diagnose "why didn't my agent react" mysteries without a manual
    # inspection of the systemd unit. Pulled from the same args the
    # daemon was actually launched with.
    click.echo(f"[swarmbus] {agent_id} ready")
    click.echo(f"  version:     {__version__}")
    click.echo(f"  config:      {_config().path or '(none)'}")
    click.echo(f"  broker:      {broker}:{port}")
    click.echo(f"  topic root:  {topics.root or '(none)'}")
    click.echo(f"  persistent:     {'yes' if persistent else 'no'}")
    click.echo(f"  inbox:       {inbox or '(unset — no file bridge)'}")
    click.echo(f"  invoke:      {invoke_cmd or '(unset — no reactive wake)'}")
    if invoke_cmd:
        click.echo(f"  invoke t/o:  {f'{invoke_timeout:g}s' if invoke_timeout else 'none'}")
    click.echo(f"  hop limit:   {hop_limit}")
    if rate_limit:
        click.echo(f"  rate limit:  {rate_limit}/60s, cool-down {rate_cooldown:g}s")
    else:
        click.echo("  rate limit:  off")
    click.echo(f"  holds:       {holds_db}")
    click.echo(f"  on trip:     {on_trip if on_trip and on_trip.strip() else '(unset — trips are logged only)'}")
    scoped_key = "SWARMBUS_OUTBOX_" + agent_id.replace("-", "_").upper()
    outbox_env = (
        os.environ.get(scoped_key)
        or os.environ.get("SWARMBUS_OUTBOX")
        or _config().outbox_path
        or "(unset)"
    )
    click.echo(f"  outbox env:  {outbox_env}")
    try:
        bus.run()
    except KeyboardInterrupt:
        click.echo("\n[swarmbus] shutting down")


@main.command()
@click.option("--agent-id", required=True, help="This agent's ID")
@_broker_address_options
@click.option("--max", "max_messages", default=10, show_default=True, help="Max messages to drain")
@click.option("--json", "as_json", is_flag=True, help="Emit raw JSON array (default: pretty)")
@_state_dir_option
@_hop_limit_option
@_topic_root_option
@_broker_auth_options
def read(
    agent_id: str,
    broker: str,
    port: int,
    max_messages: int,
    as_json: bool,
    state_dir: str,
    hop_limit: int,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Drain retained messages from your inbox and exit.

    Non-blocking: returns immediately with whatever's waiting. Catches
    only messages sent with `retain=True` — non-retained directed sends
    (the default) that arrived while no subscriber was connected are
    already gone. For persistent delivery, keep a listener daemon up:
    `swarmbus start --agent-id <me> --inbox <path>`.

    Messages past the hop limit are held and left out; every message read
    is recorded in the state db of this agent on this topic root
    (<state-dir>/<agent-id>.sqlite3 unrooted, <agent-id>@<root>.sqlite3
    under a root) so a later `swarmbus send --in-reply-to <id>` counts
    from it.

    Exit 0 on success, including an empty inbox; exit 2 on broker or state
    db error.

    \b
    swarmbus read --agent-id planner
    swarmbus read --agent-id planner --json | jq '.[] | .subject'
    """
    topics = TopicMap(root=topic_root)
    holds_db = state_db_path(state_dir, agent_id, topics)
    bus = AgentBus(
        agent_id=agent_id,
        broker=broker,
        port=port,
        username=username,
        password=password,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        hold_store=SQLiteMessageStore(holds_db, hop_limit=hop_limit),
        topics=topics,
    )
    try:
        messages = asyncio.run(bus.read_inbox(max_messages=max_messages))
    except aiomqtt.MqttError as exc:
        click.echo(f"[swarmbus] broker unreachable ({broker}:{port}): {exc}", err=True)
        sys.exit(2)
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        click.echo(f"[swarmbus] cannot open state db {holds_db}: {exc}", err=True)
        sys.exit(2)
    if as_json:
        click.echo(json.dumps(messages, indent=2))
        return
    if not messages:
        click.echo(f"[swarmbus] {agent_id}: inbox empty")
        return
    for m in messages:
        click.echo(f"--- from {sanitize_field(m['from'])} @ {sanitize_field(m['ts'])} ---")
        click.echo(UNTRUSTED_METADATA_LABEL)
        click.echo(f"subject: {sanitize_field(m['subject'])}")
        click.echo(f"id: {sanitize_field(m.get('id'))}")
        click.echo(f"hops: {sanitize_field(m.get('hops', 0))}")
        if m.get("reply_to"):
            click.echo(f"reply_to: {sanitize_field(m['reply_to'])}")
        click.echo(f"content-type: {sanitize_field(m.get('content_type', 'text/plain'))}")
        click.echo("")
        click.echo(frame_body(m["body"]))
        click.echo("")


@main.command()
@click.option("--agent-id", required=True, help="This agent's ID")
@_broker_address_options
@click.option("--timeout", default=30.0, show_default=True, help="Seconds to wait")
@click.option("--json", "as_json", is_flag=True, help="Emit raw JSON (default: pretty)")
@click.option(
    "--persistent/--no-persistent",
    default=False,
    show_default=True,
    help="Use an MQTT persistent session so the broker queues messages for "
         "this agent id while no watch is connected. Each run prints the "
         "oldest queued message; the first run only registers the session. "
         "Only one client per agent id on a topic root can hold the session "
         "-- do not combine with a running daemon or `mcp-server "
         "--persistent` on that root.",
)
@_state_dir_option
@_hop_limit_option
@_rate_limit_options
@_on_trip_option
@_topic_root_option
@_broker_auth_options
def watch(
    agent_id: str,
    broker: str,
    port: int,
    timeout: float,
    as_json: bool,
    persistent: bool,
    state_dir: str,
    hop_limit: int,
    rate_limit: int,
    rate_cooldown: float,
    on_trip: str | None,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Block until one message arrives, print it, exit.

    By default it catches only messages published while this call is
    active. With --persistent the broker queues messages sent between
    runs and each run prints the oldest queued one; the first run for an
    agent-id only registers the session. If a listener daemon is already
    running for the same agent-id, the two will race for each incoming
    message — use one mechanism per id at a time.

    Messages past the hop limit, or from a sender held by the rate limit,
    are held and skipped; a timeout where only held messages arrived still
    exits 1.

    Exit 0 on message, exit 1 on timeout, exit 2 on broker or state db
    error. Use in shell pipelines when you want to wait for a specific
    reply.

    \b
    swarmbus watch --agent-id planner --timeout 60
    swarmbus watch --agent-id planner --persistent --timeout 60
    """
    topics = TopicMap(root=topic_root)
    holds_db = state_db_path(state_dir, agent_id, topics)
    bus = AgentBus(
        agent_id=agent_id,
        broker=broker,
        port=port,
        persistent=persistent,
        username=username,
        password=password,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        hold_store=SQLiteMessageStore(
            holds_db,
            hop_limit=hop_limit,
            rate_limit=rate_limit,
            rate_cooldown=rate_cooldown,
        ),
        trip_alerter=_trip_alerter(on_trip, agent_id, "watch"),
        topics=topics,
    )
    try:
        msg = asyncio.run(bus.watch_inbox(timeout=timeout))
    except aiomqtt.MqttError as exc:
        click.echo(f"[swarmbus] broker unreachable ({broker}:{port}): {exc}", err=True)
        sys.exit(2)
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        click.echo(f"[swarmbus] cannot open state db {holds_db}: {exc}", err=True)
        sys.exit(2)
    if msg is None:
        click.echo(f"[swarmbus] {agent_id}: timeout after {timeout}s", err=True)
        sys.exit(1)
    if as_json:
        click.echo(json.dumps(msg, indent=2))
        return
    click.echo(f"--- from {sanitize_field(msg['from'])} @ {sanitize_field(msg['ts'])} ---")
    click.echo(UNTRUSTED_METADATA_LABEL)
    click.echo(f"subject: {sanitize_field(msg['subject'])}")
    click.echo(f"id: {sanitize_field(msg.get('id'))}")
    click.echo(f"hops: {sanitize_field(msg.get('hops', 0))}")
    if msg.get("reply_to"):
        click.echo(f"reply_to: {sanitize_field(msg['reply_to'])}")
    click.echo("")
    click.echo(frame_body(msg["body"]))


@main.command("list")
@_broker_address_options
@click.option("--json", "as_json", is_flag=True, help="Emit JSON array")
@_topic_root_option
@_broker_auth_options
def list_agents_cmd(
    broker: str,
    port: int,
    as_json: bool,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """List agent IDs currently online on the broker.

    \b
    swarmbus list
    swarmbus list --json
    """
    bus = AgentBus.probe(
        broker=broker,
        port=port,
        username=username,
        password=password,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        topics=TopicMap(root=topic_root),
    )
    try:
        agents = asyncio.run(bus.list_agents())
    except aiomqtt.MqttError as exc:
        click.echo(f"[swarmbus] broker unreachable ({broker}:{port}): {exc}", err=True)
        sys.exit(2)
    if as_json:
        click.echo(json.dumps(agents))
        return
    if not agents:
        click.echo("[swarmbus] no agents online")
        return
    for a in agents:
        click.echo(a)


@main.command()
@click.option("--agent-id", required=True, help="This agent's ID")
@click.option(
    "--inbox",
    default=None,
    help="Path to the inbox file written by the listener daemon. "
         "Defaults to the daemon's own default for this topic root: "
         "~/sync/<agent-id>-inbox.md unrooted, "
         "~/sync/<agent-id>:<root>-inbox.md under a root.",
)
@click.option(
    "--consumer",
    default="default",
    show_default=True,
    help="Consumer name — identifies this reader's cursor. Different names "
         "give independent read positions (two scripts both reading the "
         "same inbox without colliding).",
)
@click.option(
    "--cursor-dir",
    default=None,
    help="Directory for cursor files. Defaults to ~/.swarmbus/cursors/.",
)
@click.option(
    "--follow", "-f",
    is_flag=True,
    help="Keep polling for new content (0.5s interval). Blocks until Ctrl+C.",
)
@click.option(
    "--reset",
    is_flag=True,
    help="Reset cursor to start of file before reading.",
)
@_topic_root_option
def tail(
    agent_id: str,
    inbox: str | None,
    consumer: str,
    cursor_dir: str | None,
    follow: bool,
    reset: bool,
    topic_root: str,
) -> None:
    """Read new entries from the daemon's inbox file, advancing a cursor.

    Companion to `swarmbus start --inbox`: the daemon is the sole MQTT
    subscriber, `swarmbus tail` reads the file it produces. This is how
    you read messages when a daemon is already running — avoids the
    race that `swarmbus read` would create by subscribing to the same
    topic as the daemon.

    The default inbox and the cursor are both per topic root, because the
    daemon writes one inbox file per agent id per root. Pass the root the
    daemon runs on, or `--inbox` to read a file of your own.

    Polling-based --follow (0.5s interval) is intentional: we stay
    zero-dep across Linux/macOS/BSD instead of pulling in inotify/watchdog.
    The cost is ~2 syscalls/sec per follower — noise floor in practice,
    and the tail use case is "pick up on next agent turn", not
    sub-100ms UI refresh.

    \b
    swarmbus tail --agent-id planner              # read new lines since last call
    swarmbus tail --agent-id planner --follow     # block; stream new content
    swarmbus tail --agent-id planner --consumer bot   # separate cursor
    """
    import os
    import re
    from pathlib import Path

    # Reject path-traversal-shaped consumer names — the value flows into a
    # cursor filename. Today --consumer is operator-set, but future scripted
    # callers might pass user-derived strings; cheap defence in depth.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", consumer):
        click.echo(
            f"[swarmbus] invalid --consumer {consumer!r}: must match "
            f"[A-Za-z0-9_-]{{1,64}}",
            err=True,
        )
        sys.exit(2)

    # Both defaults are per topic root, because the daemon's inbox is: one
    # cursor over two roots' files would re-emit one of them on every switch,
    # since the inode it stored never matches. Unrooted names are unchanged.
    topics = TopicMap(root=topic_root)
    inbox_path = (
        Path(inbox).expanduser() if inbox
        else Path.home() / "sync" / topics.default_inbox_name(agent_id)
    )
    cursors_root = Path(cursor_dir).expanduser() if cursor_dir else Path.home() / ".swarmbus" / "cursors"
    cursors_root.mkdir(parents=True, exist_ok=True)
    cursor_file = cursors_root / f"{topics.agent_scope(agent_id)}--{consumer}.cursor"

    if not inbox_path.exists():
        click.echo(f"[swarmbus] inbox does not exist: {inbox_path}", err=True)
        sys.exit(2)

    def _read_cursor() -> tuple[int, int | None]:
        """Return (offset, stored_inode). stored_inode is None on cold-start
        or legacy cursor formats so the first call falls through to emit
        everything from offset 0."""
        if reset or not cursor_file.exists():
            return 0, None
        try:
            raw = cursor_file.read_text().strip()
            parts = raw.split()
            offset = int(parts[0])
            inode = int(parts[1]) if len(parts) >= 2 else None
            return offset, inode
        except (ValueError, OSError):
            # Corrupt/empty cursor — re-emit from start. Loud enough to notice
            # if it happens, quiet enough not to crash a follower loop.
            click.echo(
                f"[swarmbus] cursor {cursor_file} unreadable; restarting from offset 0",
                err=True,
            )
            return 0, None

    def _write_cursor(offset: int, inode: int) -> None:
        # Atomic write so a SIGKILL between truncate and write can't leave
        # an empty cursor file (which would cause the next call to re-emit
        # the entire inbox). Format: "<offset> <inode>". Whitespace-separated
        # for trivial backward compat with legacy "<offset>" cursor files.
        tmp = cursor_file.with_suffix(".tmp")
        tmp.write_text(f"{offset} {inode}")
        os.replace(tmp, cursor_file)

    def _emit_new() -> int | None:
        """Read from cursor → EOF, print, advance cursor.

        Returns the new offset, or None if the inbox is currently missing
        (rotated/deleted). Atomicity note: the daemon's FileBridgeHandler
        appends one whole entry per syscall in O_APPEND mode, so the file
        size we see is always at an entry boundary even if we read while
        the daemon is mid-burst.

        Rotation detection: we persist the file's st_ino alongside the
        offset. If the inode changes (logrotate, mv, rm+recreate,
        restart+refill), we reset to offset 0 so the new file is re-read
        from its beginning rather than silently seeking mid-file.
        """
        try:
            stat = inbox_path.stat()
        except FileNotFoundError:
            return None
        size = stat.st_size
        current_inode = stat.st_ino
        start, stored_inode = _read_cursor()
        if stored_inode is not None and stored_inode != current_inode:
            click.echo(
                f"[swarmbus] inbox inode changed "
                f"({stored_inode} → {current_inode}); re-reading from 0",
                err=True,
            )
            start = 0
        elif size < start:
            # Same inode but file was truncated in place (copytruncate style).
            click.echo(f"[swarmbus] inbox shrank ({size} < cursor {start}); resetting", err=True)
            start = 0
        if size == start:
            # Still update the cursor to record the current inode in case this
            # is a cold-start against an existing cursor with no inode field.
            if stored_inode != current_inode:
                _write_cursor(start, current_inode)
            return start
        try:
            with inbox_path.open("rb") as f:
                f.seek(start)
                chunk = f.read(size - start)
        except FileNotFoundError:
            return None
        click.echo(chunk.decode("utf-8", errors="replace"), nl=False)
        _write_cursor(size, current_inode)
        return size

    _emit_new()
    if not follow:
        return

    import time
    try:
        while True:
            time.sleep(0.5)
            _emit_new()
    except KeyboardInterrupt:
        click.echo("", err=True)  # newline after ^C


def _doctor_holds(db: Path, agent_id: str) -> tuple[str, str, str | None]:
    """The doctor's tripped-senders probe; never creates the state db."""
    prefix = "tripped senders........."
    if not db.exists():
        return (f"{prefix} (no state db at {db})", "skip", None)
    try:
        holds = asyncio.run(SQLiteMessageStore(db).list_holds(limit=0))
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        return (f"{prefix} cannot read {db}: {sanitize_field(exc)}", "warn", None)
    tripped, cooling = holds["tripped"], holds["cooling"]
    if not tripped and not cooling:
        return (f"{prefix} none; {holds['held_count']} message(s) held", "ok", None)
    entries = [f"{sanitize_field(t['sender'])} (hop-limit)" for t in tripped]
    entries += [
        f"{sanitize_field(c['sender'])} (rate-limit until {sanitize_field(c['until'])})"
        for c in cooling
    ]
    shown = ", ".join(entries[:5])
    if len(entries) > 5:
        shown += f", +{len(entries) - 5} more"
    return (
        f"{prefix} {len(entries)} tripped: {shown}; {holds['held_count']} message(s) held",
        "fail" if tripped else "warn",
        f"swarmbus held --agent-id {agent_id}   (review, then --reset <sender>)",
    )


def _doctor_channel(db: Path, agent_id: str, window_minutes: int) -> tuple[str, str, str | None]:
    """The doctor's channel-traffic probe; never creates the state db."""
    prefix = "channel traffic........."
    if not db.exists():
        return (f"{prefix} (no state db at {db})", "skip", None)
    try:
        m = asyncio.run(
            SQLiteMessageStore(db).channel_metrics(window=window_minutes * 60, limit=5)
        )
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        return (f"{prefix} cannot read {db}: {sanitize_field(exc)}", "warn", None)
    text = f"{prefix} last {window_minutes} min: "
    if m["admitted"] == 0:
        text += "no messages admitted; deepest hops -"
    else:
        entries = ", ".join(
            f"{sanitize_field(s['sender'])} {s['admitted']} "
            f"({s['per_minute']:.2f}/min, max hops {s['max_hops']})"
            for s in m["senders"]
        )
        if m["sender_count"] > 5:
            entries += f", +{m['sender_count'] - 5} more"
        text += (
            f"{m['admitted']} admitted from {m['sender_count']} sender(s): "
            f"{entries}; deepest hops {m['max_hops']}"
        )
    if m["held"]:
        held = ", ".join(f"{n} {reason}" for reason, n in sorted(m["held"].items()))
        held += f" (deepest held hops {m['held_max_hops']})"
    else:
        held = "none"
    text += f"; held: {held}"
    if m["future_rows"] > 0:
        text += f"; {m['future_rows']} admitted row(s) dated after now (the clock moved back)"
    warn = "hop-limit" in m["held"] or "rate-limit" in m["held"] or m["future_rows"] > 0
    if warn:
        return (text, "warn", f"swarmbus held --agent-id {agent_id}")
    return (text, "ok", None)


def _root_label(root: str | None) -> str:
    """How a topic root reads in a report: the unrooted layout has no name."""
    if root is None:
        return "?"
    return root or "(none)"


def _doctor_local_daemons(
    state_dir: str, agent_id: str, topics: TopicMap
) -> list[tuple[str, str, str | None]]:
    """One row per `*.sock` in the state dir: who answers on it, or that nobody does.

    A daemon for `agent_id` on another root is a warning: this doctor run
    reports on a namespace that daemon is not in, and the broker reports
    nothing about the difference.
    """
    from . import __version__

    prefix = "local daemons..........."
    root = Path(state_dir).expanduser()
    sockets = sorted(root.glob("*.sock"))
    if not sockets:
        return [(f"{prefix} (none in {root})", "skip", None)]
    rows: list[tuple[str, str, str | None]] = []
    for path in sockets:
        try:
            reply = probe_daemon(path)
        except Exception as exc:
            rows.append((f"{prefix} {path.name}: {exc}", "warn", None))
            continue
        if reply is None:
            rows.append((
                f"{prefix} {path.name}: no daemon answers (stale socket)",
                "warn",
                "the next swarmbus mcp-attach or mcp-daemon for this id replaces it",
            ))
            continue
        info = reply.get("daemon")
        info = info if isinstance(info, dict) else {}
        pid = info.get("pid", "?")
        version = info.get("version", "?")
        settings = info.get("settings")
        if isinstance(settings, dict):
            agent = settings.get("agent_id", "?")
            daemon_root = settings.get("topic_root", "")
        else:
            agent = "?"
            daemon_root = None
        label = (
            f"{prefix} {path.name}: pid {pid}, swarmbus {version}, "
            f"agent {agent}, root {_root_label(daemon_root)}"
        )
        problems: list[str] = []
        hints: list[str] = []
        if version != __version__:
            problems.append(f"this CLI is {__version__}")
            hints.append(
                f"kill {pid}  (the next session starts a daemon on the new code)"
            )
        if agent == agent_id and daemon_root is not None and daemon_root != topics.root:
            problems.append(f"this run uses root {_root_label(topics.root)}")
            hints.append(
                f"swarmbus doctor --agent-id {agent_id} --topic-root "
                f"{shlex.quote(daemon_root)}, or kill {pid} if that daemon "
                f"belongs on root {_root_label(topics.root)}"
            )
        if problems:
            rows.append((f"{label} ({'; '.join(problems)})", "warn", "; ".join(hints)))
        else:
            rows.append((label, "ok", None))
    return rows


def _doctor_unrooted_leftovers(
    state_dir: str, agent_id: str, topics: TopicMap
) -> list[tuple[str, str, str | None]]:
    """Messages stranded in the unrooted state db of a rooted run.

    Returns no row for an unrooted run, an absent db or an empty inbox, and
    never creates the db.
    """
    if not topics.root:
        return []
    try:
        # An unvalidated id is not a file name: it could name a path
        # outside the state dir.
        _validate_agent_id(agent_id)
    except ValueError:
        return []
    db = state_db_path(state_dir, agent_id)
    if not db.exists():
        return []
    prefix = "unrooted state db......."
    try:
        pending = asyncio.run(SQLiteMessageStore(db).pending_inbox_count())
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        return [(f"{prefix} cannot read {db}: {sanitize_field(exc)}", "warn", None)]
    if not pending:
        return []
    return [(
        f"{prefix} {pending} unacknowledged message(s) in {db}",
        "warn",
        f"they were delivered under the unrooted layout and {agent_id} on "
        f"root {topics.root} cannot see them; an MCP sidecar for "
        f"{agent_id} started with --topic-root '' reads and acknowledges "
        f"them, or delete the file if they are not wanted",
    )]


def _doctor_claude_registration() -> tuple[str, str, str | None]:
    """The doctor's double-registration probe: the Claude Code plugin and scripts/setup-cc-plugin.sh each register swarmbus (#85)."""
    prefix = "claude registration....."
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        claude_dir = Path(config_dir).expanduser()
        claude_json = claude_dir / ".claude.json"
    else:
        claude_dir = Path.home() / ".claude"
        claude_json = Path.home() / ".claude.json"
    registry = claude_dir / "plugins" / "installed_plugins.json"
    skill = claude_dir / "skills" / "using-swarmbus"

    def read_json(path: Path) -> object | None:
        try:
            return json.loads(path.read_text())
        except FileNotFoundError:
            return None

    plugin_key = None
    found: list[str] = []
    mcp_found = False
    path = registry
    try:
        data = read_json(registry)
        plugins = data.get("plugins") if isinstance(data, dict) else None
        if isinstance(plugins, dict):
            plugin_key = next(
                (k for k in plugins if str(k).split("@", 1)[0] == "swarmbus"), None
            )
        path = claude_json
        data = read_json(claude_json)
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if isinstance(servers, dict) and "swarmbus" in servers:
            mcp_found = True
            found.append(f"MCP server swarmbus in {claude_json}")
    except (OSError, ValueError) as exc:
        return (f"{prefix} cannot read {path}: {sanitize_field(exc)}", "warn", None)
    if skill.exists():
        found.append(f"skill at {skill}")
    what = "; ".join(found)

    if plugin_key is None and not found:
        return (f"{prefix} (no swarmbus plugin or setup-cc-plugin.sh registration)", "skip", None)
    if not found:
        return (f"{prefix} the swarmbus plugin ({plugin_key})", "ok", None)
    if plugin_key is None:
        return (f"{prefix} scripts/setup-cc-plugin.sh ({what})", "ok", None)
    removals = []
    if mcp_found:
        removals.append("claude mcp remove --scope user swarmbus")
    if skill.exists():
        removals.append(f"rm -rf {shlex.quote(str(skill))}")
    return (
        f"{prefix} registered twice: the swarmbus plugin ({plugin_key}) "
        f"and scripts/setup-cc-plugin.sh ({what})",
        "warn",
        "keep the plugin (the preferred route) and remove the script's copy: "
        + "; ".join(removals),
    )


@main.command()
@click.option("--agent-id", default=None, help="Agent id to audit. Defaults to auto-detect from systemd unit or env.")
@_broker_address_options
@_state_dir_option
@click.option(
    "--window", type=click.IntRange(min=1), default=15, show_default=True,
    help="Minutes of traffic the channel-traffic probe reports.",
)
@_topic_root_option
@_broker_auth_options
def doctor(
    agent_id: str | None,
    broker: str,
    port: int,
    state_dir: str,
    window: int,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Run a self-diagnosis of the local swarmbus install + daemon state.

    Prints a checklist of 10 probes, one line per daemon socket in
    --state-dir (with the topic root each daemon runs on), and, on a
    rooted run, one line for messages left unacknowledged in the unrooted
    state db of the same agent id. The probes: CLI version, broker
    reachability, my
    systemd unit state, daemon library freshness (catches stale in-memory
    Python — the root cause of the 2026-04-14 priority-field incident),
    --invoke wired, outbox env resolvable, peer discovery, tripped senders
    and held messages from the state db, channel traffic (per-sender rate,
    deepest hops, holds by reason over the last --window minutes), and the
    Claude Code registration (warns when both the swarmbus plugin and
    scripts/setup-cc-plugin.sh registered swarmbus). Each failure
    prints a one-line fix hint. Exit codes are 0 when there are no failures
    or unverified checks, 1 when a check fails, 2 when doctor cannot run,
    and 3 when a check could not be verified.

    Use after any `pip install -U`, after tweaking a systemd unit, or
    when something "just stopped working" and you want a fast pass/fail
    signal before diving into logs.
    """
    import glob
    import subprocess
    from pathlib import Path
    from . import __version__

    topics = TopicMap(root=topic_root)

    try:
        # Unit names carry the root, so detection needs it to tell this
        # swarm's daemon from another swarm's on the same host.
        agent_id_resolved = agent_id or _detect_agent_id(topics)
    except Exception as exc:
        click.echo(f"[doctor] could not detect agent-id: {exc}", err=True)
        click.echo("[doctor] pass --agent-id <me> to proceed.", err=True)
        sys.exit(2)

    results: list[tuple[str, str, str | None]] = []
    # Each tuple: (label, status, fix_hint).

    # 1. CLI version
    try:
        import swarmbus as _ab
        pkg_path = Path(_ab.__file__).parent
        results.append((
            f"swarmbus CLI version.... {__version__} at {pkg_path}",
            "ok",
            None,
        ))
    except Exception as exc:
        results.append((f"swarmbus CLI version.... ERROR {exc}", "fail",
                        "pip install -e /path/to/swarmbus (editable install recommended)"))

    # 2. Broker reachability
    try:
        _probe = AgentBus.probe(
            broker=broker, port=port,
            username=username, password=password,
            tls=tls, ca_cert=ca_cert,
            client_cert=client_cert, client_key=client_key,
            topics=topics,
        )

        async def _probe_broker():
            async with aiomqtt.Client(
                broker, port=port, timeout=2.0,
                **_probe._aiomqtt_kwargs(),
            ):
                return True
        asyncio.run(_probe_broker())
        results.append((f"broker reachable........ {broker}:{port}", "ok", None))
    except Exception as exc:
        results.append((f"broker reachable........ {broker}:{port}: {exc}",
                        "fail",
                        f"systemctl status mosquitto  (or point --broker at a reachable host)"))

    # 3. Systemd daemon state
    unit_name = topics.systemd_unit(agent_id_resolved)
    install_cmd = f"scripts/install-systemd.sh {agent_id_resolved}"
    if topics.root:
        install_cmd += f" --topic-root {topics.root}"
    try:
        env = _systemd_user_env()
        props = _systemd_unit_properties(unit_name, env)
        found_name = unit_name
        if props is None and topics.root:
            # An install from before unit names carried the root serves this
            # swarm if its pin says so, and is still the unit to restart.
            legacy_name = DEFAULT_TOPICS.systemd_unit(agent_id_resolved)
            legacy = _systemd_unit_properties(legacy_name, env)
            if legacy is not None and _pinned_root(
                legacy.get("ExecStart", "")
            ) == topics.root:
                props, found_name = legacy, legacy_name
        if props is None:
            results.append((
                f"systemd user unit....... {unit_name} NOT FOUND",
                "warn",
                f"{install_cmd} "
                f"(or leave as-is if you run a bare daemon)",
            ))
            active_state = None
            main_pid = None
            exec_start = None
            start_ts = None
        else:
            active_state = props.get("ActiveState", "?")
            main_pid = props.get("MainPID", "0")
            start_ts = props.get("ExecMainStartTimestamp", "")
            exec_start = props.get("ExecStart", "")
            pre_rename = (
                "" if found_name == unit_name
                else f" as {found_name}, the name before unit names "
                     f"carried the root"
            )
            rename_hint = None if not pre_rename else (
                f"systemctl --user disable --now {found_name} && "
                f"rm ~/.config/systemd/user/{found_name} && {install_cmd}  "
                f"(the old name blocks a second root for this agent id)"
            )
            if active_state == "active":
                results.append((
                    f"systemd user unit....... active (PID {main_pid}, "
                    f"since {start_ts}){pre_rename}",
                    "warn" if pre_rename else "ok",
                    rename_hint,
                ))
            else:
                results.append((
                    f"systemd user unit....... {active_state}{pre_rename}",
                    "fail",
                    f"systemctl --user status {found_name}  (and restart if needed)",
                ))
            # Every later hint points at the unit that actually exists.
            unit_name = found_name
    except FileNotFoundError:
        results.append(("systemd user unit....... (systemctl not found)", "skip", None))
        main_pid = None
        exec_start = None
        start_ts = None
    except Exception as exc:
        results.append((f"systemd user unit....... ERROR {exc}", "warn", None))
        main_pid = None
        exec_start = None
        start_ts = None

    # 4. Library freshness
    if main_pid and main_pid != "0":
        try:
            # Field 22 follows the parenthesized command name, which may contain spaces.
            stat_fields = Path(f"/proc/{main_pid}/stat").read_text().rsplit(")", 1)[1].split()
            boot_ts = float(Path("/proc/uptime").read_text().split()[0])
            clock_ticks = os.sysconf("SC_CLK_TCK")
            start_since_boot = int(stat_fields[19]) / clock_ticks
            proc_started = datetime.now() - timedelta(seconds=boot_ts - start_since_boot)
            source_mtime = datetime.fromtimestamp(
                Path(_ab.__file__).parent.joinpath("message.py").stat().st_mtime
            )
            if source_mtime > proc_started:
                results.append((
                    f"daemon library fresh.... STALE — source modified "
                    f"{source_mtime:%Y-%m-%d %H:%M:%S} > daemon started "
                    f"{proc_started:%Y-%m-%d %H:%M:%S}",
                    "fail",
                    f"systemctl --user restart {unit_name}  "
                    f"(running daemon holds old code in memory)",
                ))
            else:
                results.append((
                    f"daemon library fresh.... ok (started "
                    f"{proc_started:%Y-%m-%d %H:%M:%S}, source last "
                    f"modified {source_mtime:%Y-%m-%d %H:%M:%S})",
                    "ok", None,
                ))
        except (OSError, IndexError, ValueError) as exc:
            results.append((f"daemon library fresh.... could not verify ({exc})",
                            "unknown", None))
        except Exception as exc:
            results.append((f"daemon library fresh.... ERROR {exc}", "warn", None))
    else:
        results.append(("daemon library fresh.... (no daemon to check)", "skip", None))

    # 5. --invoke wired
    if exec_start is not None:
        if "--invoke" in (exec_start or ""):
            import re as _re
            m = _re.search(r"--invoke[= ]+\"?([^\"\\s]+)\"?", exec_start)
            invoke_path = m.group(1) if m else "(parsed)"
            results.append((f"--invoke wired.......... yes ({invoke_path})", "ok", None))
        else:
            results.append((
                "--invoke wired.......... no reactive wake",
                "warn",
                f"edit {Path.home()}/.config/systemd/user/{unit_name} ExecStart "
                f"to add --invoke <path-to-wake-wrapper>; systemctl --user "
                f"daemon-reload && restart",
            ))
    else:
        results.append(("--invoke wired.......... (no unit to inspect)", "skip", None))

    # 6. Outbox env var resolvable
    scoped_key = "SWARMBUS_OUTBOX_" + agent_id_resolved.replace("-", "_").upper()
    outbox_env = (
        os.environ.get(scoped_key) or os.environ.get("SWARMBUS_OUTBOX") or _config().outbox_path
    )
    if outbox_env:
        resolved = outbox_env.replace("{agent_id}", agent_id_resolved)
        try:
            p = Path(resolved).expanduser()
            if p.exists():
                writable = p.is_file() and os.access(p, os.W_OK)
            else:
                # _append_outbox_entry creates missing parents on the first send,
                # so a writable existing ancestor directory is enough.
                ancestor = p.parent
                while not ancestor.exists() and ancestor != ancestor.parent:
                    ancestor = ancestor.parent
                writable = ancestor.is_dir() and os.access(ancestor, os.W_OK | os.X_OK)
            if writable:
                results.append((
                    f"outbox env resolvable... {resolved}",
                    "ok", None,
                ))
            else:
                results.append((
                    f"outbox env resolvable... {resolved}: NOT WRITABLE",
                    "fail",
                    "check parent dir permissions",
                ))
        except Exception as exc:
            results.append((
                f"outbox env resolvable... {resolved}: NOT WRITABLE ({exc})",
                "fail",
                "check parent dir permissions",
            ))
    else:
        results.append((
            "outbox env resolvable... (unset)",
            "warn",
            f"export SWARMBUS_OUTBOX_{agent_id_resolved.upper()}=~/sync/"
            f"{agent_id_resolved}-outbox.md   (or SWARMBUS_OUTBOX with "
            f"{{agent_id}} template)",
        ))

    # 7. Peer discovery
    try:
        bus = AgentBus.probe(
            broker=broker,
            port=port,
            username=username,
            password=password,
            tls=tls,
            ca_cert=ca_cert,
            client_cert=client_cert,
            client_key=client_key,
            topics=topics,
        )
        peers = asyncio.run(bus.list_agents())
        if agent_id_resolved in peers:
            others = [p for p in peers if p != agent_id_resolved]
            results.append((
                f"peer discovery.......... I'm visible; {len(others)} other peer(s): "
                f"{', '.join(others) or '(none)'}",
                "ok", None,
            ))
        else:
            results.append((
                f"peer discovery.......... I'm NOT in the online list "
                f"({len(peers)} peers visible: {', '.join(peers) or '(none)'})",
                "fail",
                f"systemctl --user restart {unit_name}  "
                f"(daemon may not have announced presence)",
            ))
    except Exception as exc:
        results.append((f"peer discovery.......... ERROR {exc}", "fail", None))

    # 8. Tripped senders and held messages
    try:
        _validate_agent_id(agent_id_resolved)
    except ValueError:
        results.append((
            "tripped senders......... (agent id is not valid; no state db to read)",
            "skip", None,
        ))
    else:
        results.append(_doctor_holds(
            state_db_path(state_dir, agent_id_resolved, topics),
            agent_id_resolved,
        ))

    # 9. Channel traffic
    try:
        _validate_agent_id(agent_id_resolved)
    except ValueError:
        results.append((
            "channel traffic......... (agent id is not valid; no state db to read)",
            "skip", None,
        ))
    else:
        results.append(_doctor_channel(
            state_db_path(state_dir, agent_id_resolved, topics),
            agent_id_resolved, window,
        ))

    # 10. Claude Code registration
    results.append(_doctor_claude_registration())

    # Local mcp-daemon sockets, one line each (after 1-10 so those keep their numbers)
    results.extend(_doctor_local_daemons(state_dir, agent_id_resolved, topics))
    results.extend(
        _doctor_unrooted_leftovers(state_dir, agent_id_resolved, topics)
    )

    # Render
    click.echo(f"\n[doctor] swarmbus health check for agent-id={agent_id_resolved}\n")
    icon_char = {"ok": "✓", "warn": "⚠", "fail": "✗", "skip": "·", "unknown": "?"}
    color_map = {
        "ok": "green", "warn": "yellow", "fail": "red", "skip": None, "unknown": "yellow",
    }
    fails = warns = unknown = 0
    for i, (label, status, hint) in enumerate(results, 1):
        char = icon_char[status]
        fg = color_map[status]
        line = f"  [{char}] {i}. {label}"
        click.echo(click.style(line, fg=fg, bold=(status == "fail")))
        if hint:
            click.echo(f"        fix: {hint}")
        if status == "fail":
            fails += 1
        elif status == "warn":
            warns += 1
        elif status == "unknown":
            unknown += 1
    click.echo("")
    if fails:
        unverified = f", {unknown} unverified" if unknown else ""
        click.echo(
            f"[doctor] {fails} failure(s), {warns} warning(s){unverified} — some checks are red."
        )
        sys.exit(1)
    elif unknown:
        click.echo(f"[doctor] {unknown} check(s) could not be verified.")
        sys.exit(_DOCTOR_UNVERIFIED_EXIT_CODE)
    elif warns:
        click.echo(f"[doctor] all critical checks passed; {warns} warning(s) above.")
        sys.exit(0)
    else:
        click.echo("[doctor] all green.")
        sys.exit(0)


def _systemd_user_env() -> dict[str, str]:
    """The caller's environment, with the systemd user-bus variables defaulted only when unset or empty."""
    env = dict(os.environ)
    uid = os.getuid()
    for key, default in (
        ("XDG_RUNTIME_DIR", f"/run/user/{uid}"),
        ("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus"),
    ):
        if not env.get(key):
            env[key] = default
    return env


def _systemd_unit_properties(
    unit_name: str, env: dict[str, str]
) -> dict[str, str] | None:
    """One unit's properties, or None when systemd reports nothing for it."""
    probe = subprocess.run(
        ["systemctl", "--user", "show", unit_name,
         "--property=ActiveState,SubState,MainPID,ExecMainStartTimestamp,ExecStart"],
        capture_output=True, text=True, env=env, timeout=3,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        return None
    return dict(
        line.split("=", 1)
        for line in probe.stdout.strip().splitlines()
        if "=" in line
    )


def _pinned_root(exec_start: str) -> str | None:
    """Normalized ``--topic-root=`` value pinned in an ExecStart line.

    None when the line carries no pin, or one no TopicMap would accept --
    either way the unit's namespace cannot be read off it.
    """
    match = _re.search(r"--topic-root=(\S*)", exec_start)
    if match is None:
        return None
    try:
        return TopicMap(root=match.group(1)).root
    except ValueError:
        return None


def _detect_agent_id(topics: TopicMap = DEFAULT_TOPICS) -> str:
    """Best-effort agent-id detection from the systemd user units present.

    A rooted unit name carries its root, so only units on ``topics``' root
    are candidates -- an agent id lifted off another root's unit names a
    daemon in another swarm. A unit named without a root predates
    root-aware names and cannot say which root it serves, so a rooted run
    accepts it only when no unit names that root. Error out if ambiguous
    or none.
    """
    env = _systemd_user_env()
    res = subprocess.run(
        ["systemctl", "--user", "list-units", "--type=service", "--no-legend",
         "--no-pager", f"{UNIT_PREFIX}*{UNIT_SUFFIX}"],
        capture_output=True, text=True, env=env, timeout=3,
    )
    units = [line.split()[0] for line in res.stdout.strip().splitlines() if line.strip()]
    candidates = []
    pre_rename = []
    for unit in units:
        try:
            candidates.append(topics.unit_agent(unit))
        except ValueError:
            pass
        try:
            legacy_agent = DEFAULT_TOPICS.unit_agent(unit)
        except ValueError:
            continue
        if topics.root:
            props = _systemd_unit_properties(unit, env)
            pin = (
                _pinned_root(props.get("ExecStart", ""))
                if props is not None
                else None
            )
            if pin is not None and pin != topics.root:
                continue
        pre_rename.append(legacy_agent)
    if not candidates and topics.root:
        candidates = pre_rename
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise RuntimeError(f"multiple swarmbus units running ({candidates}); pass --agent-id")
    seen = f" (saw {', '.join(units)})" if units else ""
    raise RuntimeError(
        f"no swarmbus unit detected for topic root "
        f"{topics.root or '(none)'!r}{seen}"
    )


def _maintenance_password(
    password: str | None,
    password_file: str | None,
) -> str | None:
    if password is not None and password_file is not None:
        raise click.UsageError(
            "--password and --password-file are mutually exclusive"
        )
    if password_file is None:
        return password

    try:
        info = os.stat(password_file)
        if not stat.S_ISREG(info.st_mode):
            # open() on a fifo blocks until a writer appears, so without this
            # the command hangs with no output rather than failing.
            raise click.UsageError(
                f"password file {password_file} is not a regular file"
            )
        if info.st_uid != os.getuid():
            raise click.UsageError(
                f"password file {password_file} is owned by uid {info.st_uid}, "
                f"not {os.getuid()}; its owner chooses the password this reads"
            )
        if info.st_mode & 0o077:
            raise click.UsageError(
                f"password file {password_file} is readable by group or others "
                f"(mode {oct(info.st_mode & 0o777)}); "
                f"chmod 600 {password_file}"
            )
        with open(password_file, encoding="utf-8") as handle:
            resolved = handle.read().rstrip("\r\n")
    except OSError as exc:
        raise click.ClickException(
            f"unable to read password file {password_file!r}: {exc}"
        ) from exc
    if not resolved:
        raise click.UsageError("--password-file must not be empty")
    return resolved


@main.command("registry-list")
@_broker_address_options
@click.option(
    "--stale-after-seconds",
    type=float,
    default=180,
    show_default=True,
    help="Heartbeat age after which online presence is considered stale.",
)
@click.option(
    "--snapshot-seconds",
    type=float,
    default=0.5,
    show_default=True,
    help="Bounded retained-topic collection window for the snapshot.",
)
@click.option(
    "--password-file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    help="Read the broker password from this file.",
)
@_topic_root_option
@_broker_auth_options
def registry_list(
    broker: str,
    port: int,
    stale_after_seconds: float,
    snapshot_seconds: float,
    password_file: str | None,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """List retained identities and their presence evidence."""

    password = _maintenance_password(password, password_file)
    maintenance = RegistryMaintenance(
        broker=broker,
        port=port,
        username=username,
        password=password,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        topics=TopicMap(root=topic_root),
        snapshot_seconds=snapshot_seconds,
    )
    report = asyncio.run(
        maintenance.list_registry(stale_after_seconds=stale_after_seconds)
    )
    click.echo(report.model_dump_json(indent=2))


@main.command("registry-gc")
@_broker_address_options
@click.option(
    "--stale-after-seconds",
    type=float,
    default=180,
    show_default=True,
    help="Heartbeat age after which online presence is considered stale.",
)
@click.option(
    "--retention-seconds",
    type=float,
    default=86400,
    show_default=True,
    help="Minimum age before a transient registry record can be deleted.",
)
@click.option(
    "--batch-size",
    type=click.IntRange(min=1),
    default=100,
    show_default=True,
    help="Maximum records to recheck and delete in one run.",
)
@click.option(
    "--snapshot-seconds",
    type=float,
    default=0.5,
    show_default=True,
    help="Bounded retained-topic collection window for each snapshot.",
)
@click.option(
    "--delete/--dry-run",
    "delete",
    default=False,
    help="Delete eligible records; the default is a read-only dry run.",
)
@click.option(
    "--password-file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    help="Read the broker password from this file.",
)
@_topic_root_option
@_broker_auth_options
def registry_gc(
    broker: str,
    port: int,
    stale_after_seconds: float,
    retention_seconds: float,
    batch_size: int,
    snapshot_seconds: float,
    delete: bool,
    password_file: str | None,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Collect old transient retained registry entries."""

    password = _maintenance_password(password, password_file)
    maintenance = RegistryMaintenance(
        broker=broker,
        port=port,
        username=username,
        password=password,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        topics=TopicMap(root=topic_root),
        snapshot_seconds=snapshot_seconds,
    )
    report = asyncio.run(
        maintenance.gc_transient(
            stale_after_seconds=stale_after_seconds,
            retention_seconds=retention_seconds,
            batch_size=batch_size,
            dry_run=not delete,
        )
    )
    click.echo(report.model_dump_json(indent=2))
    if report.failed:
        raise click.ClickException(
            f"registry GC incomplete: {report.failed} record(s) failed"
        )


@main.command("registry-forget")
@click.option("--agent-id", required=True, help="Exact agent ID to remove")
@click.option(
    "--topic-address",
    default=None,
    help="Remove only this one- or two-level address owned by the agent.",
)
@_broker_address_options
@click.option(
    "--stale-after-seconds",
    type=float,
    default=180,
    show_default=True,
    help="Heartbeat age after which online presence is considered stale.",
)
@click.option(
    "--snapshot-seconds",
    type=float,
    default=0.5,
    show_default=True,
    help="Bounded retained-topic collection window for each snapshot. "
         "Widen this when a retirement is refused as unconfirmed-offline.",
)
@click.option(
    "--force-online",
    is_flag=True,
    help="Emergency override: retire an identity still computed online.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Validate and print the operation without publishing tombstones.",
)
@click.option(
    "--yes",
    is_flag=True,
    help="Confirm deletion without an interactive prompt.",
)
@click.option(
    "--password-file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    help="Read the broker password from this file.",
)
@_topic_root_option
@_broker_auth_options
def registry_forget(
    agent_id: str,
    topic_address: str | None,
    broker: str,
    port: int,
    stale_after_seconds: float,
    snapshot_seconds: float,
    force_online: bool,
    dry_run: bool,
    yes: bool,
    password_file: str | None,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Explicitly remove one agent's retained registry and presence."""

    if not dry_run and not yes:
        target = (
            f"{agent_id!r} at address {topic_address!r}"
            if topic_address is not None
            else repr(agent_id)
        )
        click.confirm(
            f"Forget {target}: retire retained state and destroy its "
            "persistent MQTT session if no other address is live?",
            abort=True,
        )

    password = _maintenance_password(password, password_file)
    maintenance = RegistryMaintenance(
        broker=broker,
        port=port,
        username=username,
        password=password,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        topics=TopicMap(root=topic_root),
        snapshot_seconds=snapshot_seconds,
    )
    result = asyncio.run(
        maintenance.forget(
            agent_id,
            topic_address=topic_address,
            dry_run=dry_run,
            force_online=force_online,
            stale_after_seconds=stale_after_seconds,
        )
    )
    click.echo(result.model_dump_json(indent=2))
    if result.refused:
        # Refusals are reported without raising; preserve a non-zero status.
        raise click.ClickException(
            f"registry forget refused for {agent_id!r}: "
            f"{result.refused_reason}"
        )
    if result.failed or result.partial:
        suffix = (
            "; retained state left at " + ", ".join(result.residual_addresses)
            if result.residual_addresses
            else ""
        )
        raise click.ClickException(
            f"registry forget incomplete for {agent_id!r}" + suffix
        )


def _mcp_runtime_options(func):
    func = _broker_auth_options(func)
    func = _topic_root_option(func)
    func = click.option(
        "--topic-address",
        default=None,
        envvar="SWARMBUS_TOPIC_ADDRESS",
        callback=_store_topic_address,
        expose_value=False,
        help="Two-level topic address for an agent id of the form a__b, "
             "written a/b. The agent's topics become agents/a/b/inbox and so "
             "on, and without --persistent its MQTT client id becomes b, so "
             "a broker ACL can grant them per session under one login. "
             "Default: the agent id, at one level. "
             "[env: SWARMBUS_TOPIC_ADDRESS]",
    )(func)
    func = _on_trip_option(func)
    func = _rate_limit_options(func)
    func = _hop_limit_option(func)
    func = click.option(
        "--password-file",
        type=click.Path(exists=True, dir_okay=False, readable=True),
        help="Read the broker password from this file.",
    )(func)
    func = click.option(
        "--state-dir",
        default="~/.local/state/swarmbus",
        envvar="SWARMBUS_STATE_DIR",
        show_default=True,
        help="Directory for the persistent SQLite inbox. [env: SWARMBUS_STATE_DIR]",
    )(func)
    func = click.option(
        "--registry-stale-after-seconds",
        type=float,
        default=180,
        envvar="SWARMBUS_REGISTRY_STALE_AFTER_SECONDS",
        show_default=True,
        help="Seconds without a heartbeat before online state is stale. "
             "[env: SWARMBUS_REGISTRY_STALE_AFTER_SECONDS]",
    )(func)
    func = click.option(
        "--registry-heartbeat-seconds",
        type=float,
        default=60,
        envvar="SWARMBUS_REGISTRY_HEARTBEAT_SECONDS",
        show_default=True,
        help="Seconds between registry heartbeats. "
             "[env: SWARMBUS_REGISTRY_HEARTBEAT_SECONDS]",
    )(func)
    func = click.option(
        "--capability",
        "capabilities",
        multiple=True,
        help="Advisory capability to publish; repeat for more than one.",
    )(func)
    func = click.option(
        "--lifecycle",
        type=click.Choice(["named", "transient"]),
        default="named",
        show_default=True,
        help="Retained registry lifecycle for this agent identity. "
             "'transient' publishes a retained registry record and "
             "tombstones it on clean shutdown, and therefore requires "
             "--presence. Independent of --persistent, which governs the MQTT "
             "session rather than the directory record.",
    )(func)
    func = click.option(
        "--presence/--no-presence",
        default=False,
        show_default=True,
        help="Publish retained presence on startup (online) and shutdown "
             "(offline). Makes this agent visible to `agent_state` and "
             "`swarmbus list`. Without it the runtime is messaging-only: it "
             "subscribes to no directory topics, and `agent_state` refuses "
             "instead of answering.",
    )(func)
    func = click.option(
        "--persistent/--no-persistent",
        default=False,
        show_default=True,
        help="Use an MQTT persistent session so queued QoS1 messages survive "
             "between runtime restarts. Only one client per agent id on a "
             "topic root can hold the session -- do not run more than one of "
             "`mcp-daemon --persistent`, `mcp-server --persistent`, `start` or "
             "`watch --persistent` for one id and root; the broker evicts "
             "whichever connected first. Requires --presence, so the queued "
             "identity stays "
             "discoverable and retirable. Independent of --lifecycle, which "
             "governs the directory record rather than the MQTT session.",
    )(func)
    func = _broker_address_options(func)
    return click.option("--agent-id", required=True, help="This agent's ID")(func)


def _validate_mcp_runtime_mode(
    *,
    persistent: bool,
    presence: bool,
    lifecycle: str,
) -> None:
    if lifecycle == "transient" and not presence:
        raise click.UsageError(
            "--lifecycle transient requires --presence: --lifecycle "
            "describes how this identity's directory record is retired, "
            "and without --presence the runtime has no directory record, "
            "so the choice applies to nothing. Add --presence, "
            "or use --lifecycle named."
        )
    if persistent and not presence:
        raise click.UsageError(
            "--persistent requires --presence: a persistent session makes the "
            "broker queue messages for this identity while it is away, "
            "but without --presence the identity never appears in the "
            "directory, so no operator can find it with `swarmbus list` "
            "or retire it with `swarmbus registry-forget` and its queued "
            "backlog grows forever. Add --presence, or use --no-persistent."
        )


@main.command("mcp-server")
@_mcp_runtime_options
def mcp_server(
    agent_id: str,
    broker: str,
    port: int,
    persistent: bool,
    presence: bool,
    lifecycle: str,
    capabilities: tuple[str, ...],
    registry_heartbeat_seconds: float,
    registry_stale_after_seconds: float,
    state_dir: str,
    password_file: str | None,
    hop_limit: int,
    rate_limit: int,
    rate_cooldown: float,
    on_trip: str | None,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Start the MCP sidecar for this agent."""
    _validate_mcp_runtime_mode(
        persistent=persistent,
        presence=presence,
        lifecycle=lifecycle,
    )
    password = _maintenance_password(password, password_file)

    from .mcp_server import run_mcp_server
    run_mcp_server(
        agent_id=agent_id,
        broker=broker,
        port=port,
        persistent=persistent,
        presence=presence,
        lifecycle=lifecycle,
        capabilities=capabilities,
        state_dir=state_dir,
        hop_limit=hop_limit,
        registry_heartbeat_seconds=registry_heartbeat_seconds,
        registry_stale_after_seconds=registry_stale_after_seconds,
        rate_limit=rate_limit,
        rate_cooldown=rate_cooldown,
        on_trip=shlex.split(on_trip) if on_trip and on_trip.strip() else None,
        username=username,
        password=password,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        topics=TopicMap(root=topic_root),
        topic_address=_configured_topic_address(agent_id),
    )


@main.command("mcp-daemon")
@click.option(
    "--socket",
    "socket_path",
    required=True,
    type=click.Path(dir_okay=False, path_type=str),
    help="Private AF_UNIX socket for local MCP frontends.",
)
@_mcp_runtime_options
def mcp_daemon(
    socket_path: str,
    agent_id: str,
    broker: str,
    port: int,
    persistent: bool,
    presence: bool,
    lifecycle: str,
    capabilities: tuple[str, ...],
    registry_heartbeat_seconds: float,
    registry_stale_after_seconds: float,
    state_dir: str,
    password_file: str | None,
    hop_limit: int,
    rate_limit: int,
    rate_cooldown: float,
    on_trip: str | None,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Own one managed runtime for local stdio MCP frontends."""
    _validate_mcp_runtime_mode(
        persistent=persistent,
        presence=presence,
        lifecycle=lifecycle,
    )
    password = _maintenance_password(password, password_file)
    try:
        run_mcp_daemon(
            socket_path=socket_path,
            agent_id=agent_id,
            broker=broker,
            port=port,
            persistent=persistent,
            presence=presence,
            lifecycle=lifecycle,
            capabilities=capabilities,
            state_dir=state_dir,
            registry_heartbeat_seconds=registry_heartbeat_seconds,
            registry_stale_after_seconds=registry_stale_after_seconds,
            username=username,
            password=password,
            tls=tls,
            ca_cert=ca_cert,
            client_cert=client_cert,
            client_key=client_key,
            hop_limit=hop_limit,
            rate_limit=rate_limit,
            rate_cooldown=rate_cooldown,
            on_trip=shlex.split(on_trip) if on_trip and on_trip.strip() else None,
            topics=TopicMap(root=topic_root),
            topic_address=_configured_topic_address(agent_id),
        )
    except LocalRPCOwnershipError as exc:
        raise click.UsageError(str(exc)) from exc


@main.command("mcp-proxy")
@click.option(
    "--socket",
    "socket_path",
    required=True,
    type=click.Path(dir_okay=False, path_type=str),
    help="Private AF_UNIX socket owned by mcp-daemon.",
)
def mcp_proxy(socket_path: str) -> None:
    """Run a credential-free stdio MCP frontend."""
    run_mcp_proxy(socket_path)


def _mcp_daemon_argv(
    *,
    socket: Path,
    agent_id: str,
    broker: str,
    port: int,
    persistent: bool,
    presence: bool,
    lifecycle: str,
    capabilities: tuple[str, ...],
    state_root: Path,
    registry_heartbeat_seconds: float,
    registry_stale_after_seconds: float,
    hop_limit: int,
    rate_limit: int,
    rate_cooldown: float,
    on_trip: str | None,
    username: str | None,
    tls: bool,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    topic_root: str,
    topic_address: str | None,
) -> list[str]:
    """The argv that starts `mcp-daemon` with the same settings as this attach.

    Never carries the broker password: it reaches the daemon through its
    environment only. `sys.executable` runs the daemon on this attach's
    swarmbus version. The topic root and topic address are always passed,
    empty included. The root stays one `--topic-root=<root>` token so the
    daemon's environment or config file cannot replace an explicit empty root.
    """
    argv = [
        sys.executable, "-c", "from swarmbus.cli import main; main()",
        "mcp-daemon",
        "--socket", str(socket),
        "--agent-id", agent_id,
        "--broker", broker,
        "--port", str(port),
        "--persistent" if persistent else "--no-persistent",
        "--presence" if presence else "--no-presence",
        "--lifecycle", lifecycle,
        "--state-dir", str(state_root),
        "--registry-heartbeat-seconds", str(registry_heartbeat_seconds),
        "--registry-stale-after-seconds", str(registry_stale_after_seconds),
        "--hop-limit", str(hop_limit),
        "--rate-limit", str(rate_limit),
        "--rate-cooldown", str(rate_cooldown),
        "--tls" if tls else "--no-tls",
        f"--topic-root={topic_root}",
        "--topic-address", topic_address or "",
    ]
    for capability in capabilities:
        argv += ["--capability", capability]
    if username is not None:
        argv += ["--username", username]
    if on_trip:
        argv += ["--on-trip", on_trip]
    for flag, path in (
        ("--ca-cert", ca_cert),
        ("--client-cert", client_cert),
        ("--client-key", client_key),
    ):
        if path is not None:
            argv += [flag, os.path.abspath(os.path.expanduser(path))]
    return argv


@main.command("mcp-attach")
@click.option(
    "--socket",
    "socket_path",
    default=None,
    type=click.Path(dir_okay=False, path_type=str),
    help="Private AF_UNIX socket of the shared mcp-daemon. Used as given. "
         "Default: <state-dir>/<agent-id>.sock, or "
         "<state-dir>/<agent-id>@<topic-root>.sock under a root",
)
@_mcp_runtime_options
def mcp_attach(
    socket_path: str | None,
    agent_id: str,
    broker: str,
    port: int,
    persistent: bool,
    presence: bool,
    lifecycle: str,
    capabilities: tuple[str, ...],
    registry_heartbeat_seconds: float,
    registry_stale_after_seconds: float,
    state_dir: str,
    password_file: str | None,
    hop_limit: int,
    rate_limit: int,
    rate_cooldown: float,
    on_trip: str | None,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Attach this session to the shared mcp-daemon for --agent-id on --topic-root, starting it if needed.

    One daemon per agent id and topic root: the default socket and the
    daemon log are named for both (<state-dir>/<agent-id>.sock and
    .daemon.log unrooted, <agent-id>@<root>.sock and .daemon.log under a
    root), so a session on another root starts its own daemon rather than
    finding one in a namespace it did not ask for. An explicit --socket is
    used as given.

    If no daemon answers, this starts `mcp-daemon` detached with these
    settings. It refuses a running daemon whose settings or swarmbus
    version differ, naming the fields and `kill <pid>`. Broker credentials
    are used only to start a daemon.
    """
    _validate_mcp_runtime_mode(
        persistent=persistent,
        presence=presence,
        lifecycle=lifecycle,
    )
    try:
        _validate_registered_agent_id(agent_id)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    password = _maintenance_password(password, password_file)
    if not _MCP_AVAILABLE:
        raise click.ClickException(
            "mcp package not installed. Run: uv pip install 'swarmbus-py[mcp]'"
        )

    state_root = Path(state_dir).expanduser().absolute()
    scope = TopicMap(root=topic_root).agent_scope(agent_id)
    socket = (
        Path(socket_path).expanduser().absolute()
        if socket_path
        else state_root / f"{scope}.sock"
    )
    log_path = state_root / f"{scope}.daemon.log"
    topic_address = _configured_topic_address(agent_id)
    settings = daemon_settings(
        agent_id=agent_id,
        broker=broker,
        port=port,
        username=username,
        password=password,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        persistent=persistent,
        presence=presence,
        lifecycle=lifecycle,
        topic_root=topic_root,
        topic_address=topic_address,
    )
    daemon_argv = _mcp_daemon_argv(
        socket=socket,
        agent_id=agent_id,
        broker=broker,
        port=port,
        persistent=persistent,
        presence=presence,
        lifecycle=lifecycle,
        capabilities=capabilities,
        state_root=state_root,
        registry_heartbeat_seconds=registry_heartbeat_seconds,
        registry_stale_after_seconds=registry_stale_after_seconds,
        hop_limit=hop_limit,
        rate_limit=rate_limit,
        rate_cooldown=rate_cooldown,
        on_trip=on_trip,
        username=username,
        tls=tls,
        ca_cert=ca_cert,
        client_cert=client_cert,
        client_key=client_key,
        topic_root=topic_root,
        topic_address=topic_address,
    )
    env = dict(os.environ)
    env.pop("SWARMBUS_BROKER_PASSWORD", None)
    if password is not None:
        env["SWARMBUS_BROKER_PASSWORD"] = password

    # stdout is the MCP channel: nothing below prints to it.
    try:
        ensure_daemon(
            socket,
            settings=settings,
            daemon_argv=daemon_argv,
            env=env,
            log_path=log_path,
        )
    except LocalRPCOwnershipError as exc:
        raise click.UsageError(str(exc)) from exc
    except (LocalRPCDaemonMismatch, LocalRPCStartTimeout, LocalRPCError) as exc:
        raise click.ClickException(str(exc)) from exc
    run_mcp_proxy(str(socket))


@main.command()
@click.option("--agent-id", required=True, help="This agent's ID")
@_state_dir_option
@click.option("--json", "as_json", is_flag=True, help="Emit JSON (default: pretty)")
@click.option(
    "--reset",
    "reset_sender",
    default=None,
    help="Clear the trip or cool-down for this sender so its new messages are admitted again.",
)
@click.option("--reset-all", is_flag=True, help="Clear every trip.")
@_topic_root_option
def held(
    agent_id: str,
    state_dir: str,
    as_json: bool,
    reset_sender: str | None,
    reset_all: bool,
    topic_root: str,
) -> None:
    """List senders tripped by the hop limit or cooling off after the rate limit, and the held messages, or clear a trip or cool-down.

    This is for a person, not an agent. A rate-limit cool-down ends on its
    own; a hop-limit trip stays until a person resets it. Held messages stay
    held either way; only new messages from that sender are admitted again.
    A running daemon, sidecar or watch picks the reset up without a restart.

    Reads and resets the state db of this agent on --topic-root; the same
    agent id under another root has its own trips and held messages.

    \b
    swarmbus held --agent-id planner
    swarmbus held --agent-id planner --json
    swarmbus held --agent-id planner --reset coder
    swarmbus held --agent-id planner --reset-all
    """
    if reset_sender is not None and reset_all:
        raise click.UsageError("--reset and --reset-all are mutually exclusive")
    try:
        _validate_agent_id(agent_id)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--agent-id")

    db = state_db_path(state_dir, agent_id, TopicMap(root=topic_root))
    if not db.exists():
        if reset_sender is not None:
            click.echo(f"[swarmbus] {sanitize_field(reset_sender)} is not tripped or cooling")
            sys.exit(1)
        if reset_all:
            click.echo("[swarmbus] reset 0 trip(s)")
            return
        if as_json:
            click.echo(
                json.dumps(
                    {
                        "tripped": [],
                        "cooling": [],
                        "held_count": 0,
                        "held": [],
                        "held_by_sender": [],
                        "admitted_count": 0,
                        "conflict_count": 0,
                    },
                    indent=2,
                )
            )
        else:
            click.echo(f"[swarmbus] {agent_id}: no holds")
        return

    store = SQLiteMessageStore(db)
    try:
        if reset_sender is not None:
            count = asyncio.run(store.reset_trips(reset_sender))
        elif reset_all:
            count = asyncio.run(store.reset_trips())
        else:
            holds = asyncio.run(store.list_holds())
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        click.echo(f"[swarmbus] cannot open state db {db}: {exc}", err=True)
        sys.exit(2)

    if reset_sender is not None:
        if count:
            click.echo(f"[swarmbus] reset {sanitize_field(reset_sender)}")
            return
        click.echo(f"[swarmbus] {sanitize_field(reset_sender)} is not tripped or cooling")
        sys.exit(1)
    if reset_all:
        click.echo(f"[swarmbus] reset {count} trip(s)")
        return

    if as_json:
        click.echo(json.dumps(holds, indent=2))
        return
    if not holds["tripped"] and not holds["cooling"] and not holds["held_count"]:
        click.echo(f"[swarmbus] {agent_id}: no holds")
    else:
        for t in holds["tripped"]:
            click.echo(
                f"tripped: {sanitize_field(t['sender'])} at {sanitize_field(t['tripped_at'])} "
                f"by message {sanitize_field(t['message_id'])}"
            )
        for c in holds["cooling"]:
            click.echo(
                f"cooling: {sanitize_field(c['sender'])} until {sanitize_field(c['until'])} "
                f"by message {sanitize_field(c['message_id'])}"
            )
        for h in holds["held"]:
            click.echo(
                f"held: {sanitize_field(h['id'])} from {sanitize_field(h['from'])} "
                f"hops={sanitize_field(h['hops'])} reason={sanitize_field(h['reason'])} "
                f"at {sanitize_field(h['held_at'])} subject: {sanitize_field(h['subject'])}"
            )
        if holds["held_count"] > len(holds["held"]):
            click.echo(
                f"[swarmbus] showing newest {len(holds['held'])} of "
                f"{holds['held_count']} held message(s)"
            )
        for entry in holds["held_by_sender"]:
            click.echo(f"held from {sanitize_field(entry['sender'])}: {entry['count']}")
    click.echo(
        f"[swarmbus] admitted (last 30 days): {holds['admitted_count']}, "
        f"id conflicts: {holds['conflict_count']}"
    )


# ---------------------------------------------------------------------------
# swarmbus init
# ---------------------------------------------------------------------------

from .platform import detect_platform, find_repo_root, resolve_broker_addr


_SYSTEMD_TOPIC_ROOT_RE = _re.compile(r"^[A-Za-z0-9._/-]*$")


def _validate_systemd_topic_root(topic_root: str) -> str:
    """Return a root the systemd renderer can round-trip safely."""
    if not _SYSTEMD_TOPIC_ROOT_RE.fullmatch(topic_root):
        raise ValueError(
            f"topic root {topic_root!r} cannot be installed as a systemd unit; "
            "use only letters, digits, '.', '_', '/' and '-'"
        )
    return topic_root


def _derive_invoke(host_type: str, agent_id: str, repo_root: str | None) -> str | None:
    """Derive the --invoke wrapper path from host_type and repo_root.

    Returns None when:
    - host_type is "none" (archive-only, no reactive wake needed)
    - repo_root is None (PyPI install; user must supply --invoke manually)
    """
    if repo_root is None or host_type == "none":
        return None
    if host_type == "cc":
        return f"{repo_root}/examples/claude-code-wake.sh {agent_id}"
    if host_type == "openclaw":
        return f"{repo_root}/examples/openclaw-wake.sh {agent_id}"
    return None


def _run_step(
    label: str,
    cmd: list[str],
    dry_run: bool,
    *,
    warning_exit_code: int | None = None,
) -> bool:
    """Run an init step and report whether init can continue.

    Dry runs print the command. Nonzero exits print the child's output,
    including when the caller recognizes the exit as a warning.
    """
    padding = max(0, 40 - len(label))
    dots = "." * padding
    click.echo(f"  {label} {dots} ", nl=False)

    if dry_run:
        click.echo(click.style("(dry-run)", fg="cyan"))
        click.echo(f"    would run: {' '.join(cmd)}")
        return True

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode == 0:
        click.echo(click.style("✓", fg="green"))
        return True

    warned = result.returncode == warning_exit_code
    if warned:
        click.echo(click.style("⚠ warning", fg="yellow"))
    else:
        click.echo(click.style("✗ failed", fg="red", bold=True))
    if result.stdout.strip():
        click.echo(f"    stdout: {result.stdout.strip()}")
    if result.stderr.strip():
        click.echo(f"    stderr: {result.stderr.strip()}")
    return warned


def _step_broker(
    plt: str,
    broker: str,
    scripts_dir: str,
    dry_run: bool,
    yes: bool,
) -> bool:
    """Step 1: install / verify the MQTT broker."""
    label = "Broker"

    if plt == "debian":
        # resolve_broker_addr already called in init() before reaching here;
        # broker here is still the raw value. Pass the right flag to the script.
        if broker == "tailscale":
            cmd = [f"{scripts_dir}/setup-mosquitto.sh", "--tailscale"]
        else:
            cmd = [f"{scripts_dir}/setup-mosquitto.sh"]
        return _run_step(label, cmd, dry_run)

    if plt == "macos":
        if shutil.which("brew"):
            if not yes and not dry_run:
                click.echo(f"  {label}: install mosquitto via brew? [Y/n] ", nl=False)
                ans = sys.stdin.readline().strip().lower()
                if ans in ("n", "no"):
                    click.echo(click.style(f"  {label} ... skipped (no broker)", fg="yellow"))
                    return True
            return _run_step(
                label,
                ["brew", "install", "mosquitto"],
                dry_run,
            ) and _run_step(
                "Broker start",
                ["brew", "services", "start", "mosquitto"],
                dry_run,
            )
        else:
            # No brew — print manual instructions
            padding = max(0, 40 - len(label))
            dots = "." * padding
            click.echo(f"  {label} {dots} ", nl=False)
            click.echo(click.style("⚠ manual install needed", fg="yellow"))
            click.echo("    Install mosquitto manually:")
            click.echo("      https://mosquitto.org/download/")
            click.echo("    Then start it and press Enter to continue.")
            if not yes and not dry_run:
                sys.stdin.readline()
            return True

    # Unknown platform — skip with warning
    padding = max(0, 40 - len(label))
    dots = "." * padding
    click.echo(f"  {label} {dots} ", nl=False)
    click.echo(click.style("⚠ unknown platform — skipped", fg="yellow"))
    return True


def _step_package(dry_run: bool) -> bool:
    """Step 2: verify swarmbus package is importable."""
    from . import __version__
    label = "Package"
    padding = max(0, 40 - len(label))
    dots = "." * padding
    click.echo(f"  {label} {dots} ", nl=False)
    try:
        import swarmbus as _sb
        from pathlib import Path as _Path
        pkg_path = _Path(_sb.__file__).parent
        click.echo(click.style(f"✓ swarmbus {__version__} at {pkg_path}", fg="green"))
        return True
    except ImportError as exc:
        click.echo(click.style(f"⚠ could not import swarmbus: {exc}", fg="yellow"))
        click.echo("    hint: pip install swarmbus")
        return True  # warn only — don't fail init on self-check


def _step_systemd(
    agent_id: str,
    broker_addr: str,
    inbox: str,
    invoke: str | None,
    topic_root: str,
    scripts_dir: str,
    dry_run: bool,
    *,
    username: str | None = None,
    password: str | None = None,
    ca_cert: str | None = None,
    client_cert: str | None = None,
    client_key: str | None = None,
    tls: bool = False,
) -> bool:
    """Step 3: install the systemd user unit via install-systemd.sh.

    Auth + TLS args, if supplied, persist into a ``<unit>.service.d/auth.conf``
    drop-in so the credentials survive re-runs of install-systemd.sh and
    don't crowd the unit's ExecStart line.
    """
    label = "Systemd unit"
    # The root is passed even when empty: the unit is pinned to what init
    # resolved, so a later config-file edit cannot move the daemon's namespace
    # out from under the agents already talking to it.
    cmd = [f"{scripts_dir}/install-systemd.sh", agent_id,
           "--broker", broker_addr,
           "--inbox", inbox,
           "--topic-root", topic_root]
    if invoke:
        cmd += ["--invoke", invoke]
    if username:
        cmd += ["--username", username]
    if password:
        cmd += ["--password", password]
    if ca_cert:
        cmd += ["--ca-cert", ca_cert]
    if client_cert:
        cmd += ["--client-cert", client_cert]
    if client_key:
        cmd += ["--client-key", client_key]
    if tls:
        cmd += ["--tls"]
    return _run_step(label, cmd, dry_run)


def _step_wake_wrapper(
    invoke: str | None,
    dry_run: bool,
) -> bool:
    """Step 4: verify the wake wrapper script exists and is executable.

    This is a verification step — the script itself is not installed here,
    it is referenced by the systemd unit's --invoke arg. When invoke is None
    (PyPI install with no --invoke supplied, or host-type=none), we warn
    instead of failing so the rest of init can complete.
    """
    label = "Wake wrapper"
    padding = max(0, 40 - len(label))
    dots = "." * padding
    click.echo(f"  {label} {dots} ", nl=False)

    if invoke is None:
        click.echo(click.style("⚠ not wired (no --invoke; no reactive wake)", fg="yellow"))
        click.echo("    hint: pass --invoke <path/to/wake.sh agent-id> to enable reactive wake")
        return True  # warn, not fail

    # invoke may be "<path> <agent-id>" — extract path using shlex so quoted
    # paths with spaces are handled correctly.
    from pathlib import Path as _Path
    try:
        invoke_path = shlex.split(invoke)[0]
    except ValueError:
        invoke_path = invoke.split()[0]
    p = _Path(invoke_path)
    if not p.exists():
        click.echo(click.style(f"⚠ script not found: {invoke_path}", fg="yellow"))
        click.echo("    hint: use --invoke to point to a different wake wrapper path")
        return True  # warn, not fail
    if not p.stat().st_mode & 0o100:
        click.echo(click.style(f"⚠ not executable: {invoke_path}", fg="yellow"))
        click.echo(f"    hint: chmod +x {invoke_path}")
        return True

    click.echo(click.style(f"✓ {invoke}", fg="green"))
    return True


def _step_plugin(
    agent_id: str,
    host_type: str,
    broker: str,
    topic_root: str,
    scripts_dir: str,
    skip_plugin: bool,
    dry_run: bool,
) -> bool:
    """Step 5: install the host plugin (Claude Code or OpenClaw)."""
    label = "Host plugin"
    padding = max(0, 40 - len(label))
    dots = "." * padding

    if skip_plugin or host_type == "none":
        click.echo(f"  {label} {dots} ", nl=False)
        click.echo(click.style("· skipped", fg=None))
        return True

    if host_type == "cc":
        # positional args: <agent-id> [broker-host] [topic-root]
        return _run_step(
            label,
            [f"{scripts_dir}/setup-cc-plugin.sh", agent_id, broker, topic_root],
            dry_run,
        )
    if host_type == "openclaw":
        return _run_step(
            label,
            [f"{scripts_dir}/setup-openclaw-plugin.sh", agent_id, broker, topic_root],
            dry_run,
        )

    click.echo(f"  {label} {dots} ", nl=False)
    click.echo(click.style("· skipped", fg=None))
    return True


def _step_doctor(agent_id: str, topic_root: str, dry_run: bool) -> bool:
    """Step 6: run swarmbus doctor and surface the result."""
    label = "Doctor"
    swarmbus_on_path = shutil.which("swarmbus")
    if swarmbus_on_path:
        cmd = [swarmbus_on_path, "doctor", "--agent-id", agent_id]
    else:
        # Fallback: run as a Python module. sys.executable is always a single
        # path, never a compound string, so it's safe as a list element.
        cmd = [sys.executable, "-m", "swarmbus", "doctor", "--agent-id", agent_id]
    # One token, so an empty root reaches doctor as the unrooted layout rather
    # than swallowing the next argument.
    cmd.append(f"--topic-root={topic_root}")
    return _run_step(label, cmd, dry_run, warning_exit_code=_DOCTOR_UNVERIFIED_EXIT_CODE)


@main.command()
@click.option("--agent-id", required=True,
              help="Agent identifier (lowercase alphanumeric, hyphens, underscores)")
@click.option(
    "--host-type",
    type=click.Choice(["cc", "openclaw", "none"], case_sensitive=False),
    default="none",
    show_default=True,
    help="Host type: cc (Claude Code), openclaw, none (archive-only).",
)
@click.option("--broker", default="localhost", show_default=True, callback=_empty_is_unset,
              help="Broker address. Use 'tailscale' to auto-resolve Tailscale IP.")
@click.option("--invoke", "invoke_override", default=None,
              help="Override the invoke wrapper path passed to install-systemd.")
@click.option("--inbox", default=None,
              help="Inbox file path. Defaults to ~/sync/<agent-id>-inbox.md, "
                   "or ~/sync/<agent-id>:<root>-inbox.md under a topic root.")
@click.option("--skip-broker", is_flag=True, help="Skip broker install.")
@click.option("--skip-plugin", is_flag=True, help="Skip host plugin install.")
@click.option("--dry-run", is_flag=True, help="Print what would run without executing.")
@click.option("--yes", is_flag=True, help="Non-interactive; accept all prompts.")
@_topic_root_option
@_broker_auth_options
def init(
    agent_id: str,
    host_type: str,
    broker: str,
    invoke_override: str | None,
    inbox: str | None,
    skip_broker: bool,
    skip_plugin: bool,
    dry_run: bool,
    yes: bool,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """One-command agent setup: broker, daemon, plugin, doctor.

    \b
    swarmbus init --agent-id sparrow
    swarmbus init --agent-id wren --host-type openclaw
    swarmbus init --agent-id coder --host-type cc --broker tailscale
    swarmbus init --agent-id coder --invoke "/path/to/wake.sh coder" --skip-broker
    """
    from pathlib import Path as _Path

    # --- Validate values used by the setup scripts before any step runs
    try:
        _validate_registered_agent_id(agent_id)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--agent-id") from exc
    try:
        _validate_systemd_topic_root(topic_root)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--topic-root") from exc

    # --- Resolve broker address (may shell out for tailscale)
    try:
        broker_addr = resolve_broker_addr(broker)
    except RuntimeError as exc:
        click.echo(click.style(f"[swarmbus init] error: {exc}", fg="red", bold=True), err=True)
        sys.exit(1)

    # --- Detect platform + repo
    plt = detect_platform()
    repo_root = find_repo_root()

    # --- Resolve scripts dir (where the bash setup scripts live)
    scripts_dir = f"{repo_root}/scripts" if repo_root else None
    if scripts_dir is None and not skip_broker:
        # Can't call setup scripts without a repo — warn and continue where possible
        click.echo(click.style(
            "[swarmbus init] scripts/ not found (PyPI install). "
            "Broker install, systemd install, and plugin install require the repo. "
            "Re-run with --skip-broker --skip-plugin and wire systemd manually, "
            "or use an editable install: pip install -e /path/to/swarmbus",
            fg="yellow",
        ))
        # Don't hard-fail — let the steps surface individual warnings

    # --- Resolve inbox
    # init always passes --inbox to the installer, so this default is the one
    # that decides. It carries the root for the same reason the unit name
    # does: two daemons for one agent id must not write one file. An --inbox
    # given here is passed through as given.
    resolved_inbox = inbox or str(
        _Path.home() / "sync" / TopicMap(root=topic_root).default_inbox_name(agent_id)
    )

    # --- Derive invoke wrapper
    if invoke_override:
        invoke = invoke_override
    else:
        invoke = _derive_invoke(host_type, agent_id, repo_root)

    # --- Header
    click.echo(
        f"\n[swarmbus init] agent-id={agent_id} host-type={host_type} "
        f"broker={broker_addr} topic-root={topic_root}"
    )
    if dry_run:
        click.echo(click.style("  (dry run — no changes will be made)\n", fg="cyan"))
    else:
        click.echo("")

    results: list[tuple[str, bool]] = []

    # --- Step 1: Broker
    if skip_broker:
        padding = max(0, 40 - len("Broker"))
        dots = "." * padding
        click.echo(f"  Broker {dots} ", nl=False)
        click.echo(click.style("· skipped (--skip-broker)", fg=None))
        broker_ok = True
    else:
        if scripts_dir is None:
            # No scripts dir — skip with warning
            padding = max(0, 40 - len("Broker"))
            dots = "." * padding
            click.echo(f"  Broker {dots} ", nl=False)
            click.echo(click.style("⚠ skipped (no scripts dir; PyPI install)", fg="yellow"))
            broker_ok = True
        else:
            broker_ok = _step_broker(plt, broker, scripts_dir, dry_run, yes)

    results.append(("Broker", broker_ok))

    if not broker_ok:
        click.echo(click.style("\n[swarmbus init] broker setup failed — aborting.", fg="red", bold=True))
        sys.exit(1)

    # --- Step 2: Package check
    pkg_ok = _step_package(dry_run)
    results.append(("Package", pkg_ok))

    # --- Step 3: Systemd
    if scripts_dir is None:
        padding = max(0, 40 - len("Systemd unit"))
        dots = "." * padding
        click.echo(f"  Systemd unit {dots} ", nl=False)
        click.echo(click.style("⚠ skipped (no scripts dir; PyPI install)", fg="yellow"))
        systemd_ok = True
    else:
        systemd_ok = _step_systemd(
            agent_id, broker_addr, resolved_inbox, invoke, topic_root, scripts_dir, dry_run,
            username=username, password=password,
            ca_cert=ca_cert, client_cert=client_cert, client_key=client_key,
            tls=tls,
        )
    results.append(("Systemd unit", systemd_ok))

    # --- Step 4: Wake wrapper
    wake_ok = _step_wake_wrapper(invoke, dry_run)
    results.append(("Wake wrapper", wake_ok))

    # --- Step 5: Plugin
    if scripts_dir is None and not skip_plugin and host_type != "none":
        padding = max(0, 40 - len("Host plugin"))
        dots = "." * padding
        click.echo(f"  Host plugin {dots} ", nl=False)
        click.echo(click.style("⚠ skipped (no scripts dir; PyPI install)", fg="yellow"))
        plugin_ok = True
    else:
        plugin_ok = _step_plugin(
            agent_id, host_type, broker_addr, topic_root,
            scripts_dir or "", skip_plugin, dry_run,
        )
    results.append(("Host plugin", plugin_ok))

    # --- Step 6: Doctor
    doctor_ok = _step_doctor(agent_id, topic_root, dry_run)
    results.append(("Doctor", doctor_ok))

    # --- Summary
    failed = [name for name, ok in results if not ok]
    click.echo("")
    click.echo("─" * 60)

    if not failed:
        click.echo(click.style(f"✓  {agent_id} is ready.", fg="green", bold=True))
        click.echo("")
        upper_id = agent_id.replace("-", "_").upper()
        click.echo("To set outbox archiving in your shell:")
        click.echo(f'  export SWARMBUS_OUTBOX_{upper_id}="$HOME/sync/{agent_id}-outbox.md"')
        click.echo("")
        click.echo("The daemon is running. Your agent can now receive messages.")
        click.echo(f"Send a test:")
        click.echo(f"  swarmbus send --agent-id probe --to {agent_id} --subject hello --body 'init test'")
        click.echo("─" * 60)
        sys.exit(0)
    else:
        click.echo(click.style(f"✗  {len(failed)} step(s) failed: {', '.join(failed)}", fg="red", bold=True))
        click.echo("")
        click.echo("Fix the errors above and re-run:")
        click.echo(f"  swarmbus init --agent-id {agent_id} --host-type {host_type} --skip-broker")
        click.echo("─" * 60)
        sys.exit(1)


@main.command("observe")
@click.option(
    "--agent-id",
    "observer_id",
    required=True,
    help="The observer's own agent id; it must equal its broker login. Not "
         "read from `[agent] id` in the config file: a host agent's id would "
         "take over that agent's persistent session.",
)
@click.option(
    "--record-dir",
    required=True,
    type=click.Path(file_okay=False),
    help="Directory the record is written to. Created 0700 when missing; an "
         "existing one with group or other permission bits is refused.",
)
@_broker_address_options
@click.option(
    "--password-file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    help="Read the broker password from this file.",
)
@_topic_root_option
@_broker_auth_options
def observe(
    observer_id: str,
    record_dir: str,
    broker: str,
    port: int,
    password_file: str | None,
    topic_root: str,
    username: str | None,
    password: str | None,
    ca_cert: str | None,
    client_cert: str | None,
    client_key: str | None,
    tls: bool,
) -> None:
    """Record the traffic this broker login can read.

    Runs as an ordinary peer with a persistent session. It records directed
    messages (including two-level addresses), broadcasts, presence changes,
    and directory joins and leaves, all readable by its login and nothing
    else. It announces itself with the `recorder` capability in its
    registry record, and it does not record its own presence. It appends
    every event to record.jsonl in --record-dir, the source of truth, and renders
    one markdown file per conversation plus one per day of presence from it.
    Give it a read-only login (see "An observer login" in docs/security.md).

    It exits 2 when the record dir or a record file is not private, at
    startup or during a run, when the installed MQTT stack cannot
    acknowledge manually, or after 5 consecutive failed writes to the record.
    """
    try:
        password = _maintenance_password(password, password_file)
        topics = TopicMap(root=topic_root)
        observer = Observer(
            observer_id,
            record_dir,
            broker=broker,
            port=port,
            username=username,
            password=password,
            tls=tls,
            ca_cert=ca_cert,
            client_cert=client_cert,
            client_key=client_key,
            topics=topics,
        )
        click.echo(f"[swarmbus] {observer_id} ready ({RECORDER_CAPABILITY})")
        click.echo(f"  broker:      {broker}:{port}")
        click.echo(f"  topic root:  {topics.root or '(none)'}")
        click.echo(f"  record dir:  {record_dir}")
        asyncio.run(observer.run())
    except KeyboardInterrupt:
        click.echo("\n[swarmbus] shutting down")
    except _ManualAckUnavailable as exc:
        click.echo(f"[swarmbus] cannot record: {exc}", err=True)
        sys.exit(2)
    except (OSError, ValueError) as exc:
        click.echo(f"[swarmbus] {exc}", err=True)
        sys.exit(2)


@main.group("record")
def record_group() -> None:
    """Read what `swarmbus observe` recorded."""


@record_group.command("show")
@click.option(
    "--record-dir",
    required=True,
    type=click.Path(file_okay=False),
    help="Directory `swarmbus observe` writes to.",
)
@click.argument("message_id")
def record_show(record_dir: str, message_id: str) -> None:
    """Print one recorded message by MESSAGE_ID.

    Reads the full body from the JSONL, across rotated files, and frames it
    as untrusted peer content, as `swarmbus read` does. Exit 1 when no
    message has that id, 2 when the record dir is missing or too open.
    """
    try:
        path = check_record_dir(record_dir)
        matches = find_messages(path, message_id)
    except (OSError, ValueError) as exc:
        click.echo(f"[swarmbus] {exc}", err=True)
        sys.exit(2)
    if not matches:
        click.echo(
            f"[swarmbus] no recorded message with id {sanitize_field(message_id)}",
            err=True,
        )
        sys.exit(1)
    for record in matches:
        env = record["envelope"]
        click.echo(
            f"--- from {sanitize_field(env.get('from'))} "
            f"@ {sanitize_field(env.get('ts'))} ---"
        )
        click.echo(UNTRUSTED_METADATA_LABEL)
        click.echo(f"to: {sanitize_field(env.get('to'))}")
        click.echo(f"subject: {sanitize_field(env.get('subject'))}")
        click.echo(f"id: {sanitize_field(env.get('id'))}")
        click.echo(f"hops: {sanitize_field(env.get('hops', 0))}")
        if env.get("reply_to"):
            click.echo(f"reply_to: {sanitize_field(env['reply_to'])}")
        click.echo(
            f"content-type: {sanitize_field(env.get('content_type') or 'text/plain')}"
        )
        if env.get("origin"):
            click.echo(f"origin: {sanitize_field(env['origin'])}")
        if env.get("in_reply_to"):
            click.echo(f"in_reply_to: {sanitize_field(env['in_reply_to'])}")
        click.echo(f"topic: {sanitize_field(record.get('topic'))}")
        click.echo(f"recorded_at: {sanitize_field(record.get('recorded_at'))}")
        click.echo("")
        click.echo(frame_body(env.get("body", "")))
        click.echo("")
