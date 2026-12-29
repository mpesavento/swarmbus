# Broker auth + TLS for swarmbus

While solutions such as Tailscale can provide out of the box protection for a MQTT deployment, this is not always an option. This doc covers hardening swarmbus with mTLS and/or user credentials (env vars, flags, what to put in a systemd unit).

If you're on a tailnet, see [cross-machine-tailscale.md](cross-machine-tailscale.md) instead — it's a strictly easier model.

---

## What swarmbus exposes

Every CLI subcommand that opens a broker connection (`send`, `start`, `read`, `watch`, `list`, `mcp-server`, `doctor`) accepts the same six options. Each maps to an env-var fallback so you can set credentials once in a systemd unit's `Environment=` block instead of typing flags everywhere.

| CLI flag         | Env var                       | Purpose                                                                                |
|------------------|-------------------------------|----------------------------------------------------------------------------------------|
| `--username`     | `SWARMBUS_BROKER_USERNAME`    | MQTT username.                                                                         |
| `--password`     | `SWARMBUS_BROKER_PASSWORD`    | MQTT password.                                                                         |
| `--ca-cert`      | `SWARMBUS_BROKER_CA_CERT`     | CA bundle that signed the broker cert. Implies TLS.                                    |
| `--client-cert`  | `SWARMBUS_BROKER_CLIENT_CERT` | Client certificate for mTLS. Must be set together with `--client-key`.                 |
| `--client-key`   | `SWARMBUS_BROKER_CLIENT_KEY`  | Client key for mTLS. Must be set together with `--client-cert`.                        |
| `--tls/--no-tls` | `SWARMBUS_BROKER_TLS`         | Enable TLS without mTLS (CA from system trust). Implied automatically by any cert flag. |

Set `SWARMBUS_BROKER_TLS=1` (or `true` / `yes`) when the broker uses a cert that chains to a CA already in the system trust store and you don't want to ship a separate `--ca-cert`. If `--ca-cert`, `--client-cert`, or `--client-key` is set, TLS engages whether or not `--tls` is also passed.

The Python API mirrors the CLI:

```python
from swarmbus.bus import AgentBus

bus = AgentBus(
    agent_id="laptop-cc",
    broker="mqtt.example.com",
    port=8883,
    username="laptop-cc",
    password="…",
    ca_cert="/etc/ssl/certs/internal-ca.crt",  # or tls=True for system trust
)

# mTLS
bus = AgentBus(
    agent_id="laptop-cc",
    broker="mqtt.example.com",
    port=8883,
    username="laptop-cc",
    password="…",
    ca_cert="/etc/ssl/certs/internal-ca.crt",
    client_cert="/etc/ssl/private/laptop-cc.crt",
    client_key="/etc/ssl/private/laptop-cc.key",
)
```

Misconfigurations (e.g. `client_cert` without `client_key`, unreadable cert files) raise at construction time, not on the first network call — so a broken `swarmbus start` fails loudly at boot rather than silently sitting in a reconnect loop.

---

## systemd unit example

Once the broker is hardened, the cleanest way to keep credentials out of process arguments is to set them in the unit's `Environment=` block:

```ini
# ~/.config/systemd/user/swarmbus-laptop-cc.service
[Unit]
Description=swarmbus listener (laptop-cc)
After=network-online.target

[Service]
Type=simple
Environment=SWARMBUS_BROKER_USERNAME=laptop-cc
Environment=SWARMBUS_BROKER_PASSWORD=…
Environment=SWARMBUS_BROKER_TLS=1
# Or, if the broker cert isn't in the system trust store:
# Environment=SWARMBUS_BROKER_CA_CERT=/etc/ssl/certs/internal-ca.crt
ExecStart=/usr/local/bin/swarmbus start \
    --agent-id laptop-cc \
    --broker mqtt.example.com --port 8883 \
    --inbox %h/sync/laptop-cc-inbox.md \
    --persistent
Restart=on-failure

[Install]
WantedBy=default.target
```

The same `SWARMBUS_BROKER_*` vars work for the MCP sidecar registered with Claude Code or any other MCP host — set them in the host's MCP server `env` block.

### Persisting credentials via `swarmbus init`

`swarmbus init` accepts the same six broker auth flags. When any are supplied (or read from the matching `SWARMBUS_BROKER_*` env var), they're written into a systemd drop-in at `~/.config/systemd/user/swarmbus-<agent-id>.service.d/auth.conf` (mode 0600), which systemd merges with the main unit at daemon-reload time. The main `ExecStart` line stays clean.

Under a topic root the unit carries the root, and the drop-in directory follows it: `swarmbus-<agent-id>:<root>.service.d/auth.conf`. systemd silently ignores a drop-in whose directory does not match its unit, so credentials left in the unrooted path never reach a rooted daemon. The root is escaped here rather than spelled as it is in the MQTT client id (`swarmbus-<id>@<root>`), because systemd reads `@` as a template-instance separator; characters outside `A-Za-z0-9._-` become `:` followed by two hex digits.

```bash
swarmbus init --agent-id laptop-cc \
  --broker mqtt.example.com \
  --username laptop-cc \
  --password "$(pass mqtt/laptop-cc)" \
  --tls
```

Re-running `init` without auth flags **does not** delete an existing drop-in — that's a deliberate guard against accidentally wiping credentials with a bare `init` re-run. Delete `auth.conf` manually if you intend to drop the credentials.

---

## One login per agent on a single box

On one host every agent talks to the same broker on `127.0.0.1`. With anonymous access, any local process can read every agent's inbox and publish as any agent. Give each agent id its own mosquitto login and let the broker limit what that login can do.

### Password file

Use `mosquitto_passwd`. The username is exactly the agent id. `-c` creates the file and overwrites any existing one, so use it for the first agent only.

```bash
sudo mosquitto_passwd -c /etc/mosquitto/swarmbus.passwd planner   # first agent only: -c overwrites
sudo mosquitto_passwd /etc/mosquitto/swarmbus.passwd coder        # each further agent
sudo mosquitto_passwd /etc/mosquitto/swarmbus.passwd maintenance  # registry maintenance
```

### ACL file

```
# /etc/mosquitto/swarmbus.acl
# Every agent login: read its own inbox; publish/read its own presence
# and registry record. %u must equal the agent id.
pattern read agents/%u/inbox
pattern readwrite agents/%u/presence
pattern write swarmbus/registry/%u

# One block per agent id: send to any inbox, see every agent's
# presence and registry record, and send/receive broadcasts.
user planner
topic write agents/+/inbox
topic read agents/+/presence
topic read swarmbus/registry/+
topic readwrite agents/broadcast

user coder
topic write agents/+/inbox
topic read agents/+/presence
topic read swarmbus/registry/+
topic readwrite agents/broadcast

# Dedicated operator identity: no inbox or broadcast access.
user maintenance
topic readwrite agents/+/presence
topic readwrite swarmbus/registry/+
```

- **`%u`, not `%c`.** swarmbus sets the client id to `swarmbus-<id>` (`swarmbus-<id>@<root>` under a topic root) only in persistent mode. Every other one-level connection gets a random client id from the MQTT library, so a `%c` pattern would match nothing. The username is the one thing every connection carries, which is why it must equal the agent id. Two-level sessions are the exception; see "One login, many sessions" below.
- **Literal shared rules sit under `user`.** The `%u` `pattern` lines apply to every authenticated user. Literal `topic` lines before the first `user` line apply only to anonymous clients, so the remaining shared permissions are repeated in one `user` block per agent id. Add a block when you add an agent. Mosquitto 2.1 logs a startup warning for every `pattern` line that has no `%u` or `%c`.

### With a topic root

When the swarm runs under a topic root (`--topic-root fleet`, see [configuration.md](configuration.md#topic-root)), put the root in front of every agent and registry line. Broadcast stays unrooted:

```
pattern read fleet/agents/%u/inbox
pattern readwrite fleet/agents/%u/presence
pattern write fleet/swarmbus/registry/%u

user planner
topic write fleet/agents/+/inbox
topic read fleet/agents/+/presence
topic read fleet/swarmbus/registry/+
topic readwrite agents/broadcast
```

- **A root is a namespace, not a secret.** Anyone who can read a process's flags, environment or config file knows it. The login and the ACL are what keep one swarm out of another's topics.
- **A wrong root fails silently.** A process started without the root, or with another one, connects without error. The broker drops what it publishes and delivers it nothing, as under "Silent denials" below.
- **Broadcast crosses roots.** `agents/broadcast` is one topic for every swarm on the broker. Leave that line out for a swarm that must not exchange broadcasts with the others.

### One login, many sessions

The recipe above needs a login for every agent id. That does not work for short-lived sessions with generated ids. Give those sessions one shared login and a two-level topic address instead (`--topic-address`, see [configuration.md](configuration.md#two-level-topic-address)). An agent `flock__wren` at the address `flock/wren` logs in as `flock` and connects with the MQTT client id `wren` — the address's second level. `%u` then matches the login and `%c` the session, naming that session's topics and no other's.

⚠️ **Both halves of this are load-bearing, and the second is not in mosquitto's documentation.** A substitution token must occupy a whole topic level in the pattern — that part is documented. A substituted *value* must also stay within a single level: mosquitto 2.1 compares `%c` against one level and fails if the value runs past the separator, and its unit tests classify a slash-bearing client id alongside `+` and `#`. So the client id cannot be the whole `flock/wren` address. Mosquitto 2.0.x expanded the value into a buffer before matching and did accept it, which is why a `%c`-only recipe appears to work on older brokers and silently grants nothing on 2.1.

```
# Each session of a login: read its own inbox; publish/read its own
# presence and registry record. %u is the login, %c the session.
pattern read agents/%u/%c/inbox
pattern readwrite agents/%u/%c/presence
pattern write swarmbus/registry/%u/%c

# One block per shared login: send to any session's inbox and see every
# session's presence and registry record.
user flock
topic write agents/+/+/inbox
topic read agents/+/+/presence
topic read swarmbus/registry/+/+
```

Start each session with `--agent-id <login>__<session>`, `--topic-address <login>/<session>` and `--username <login>`.

- **Not with `--persistent`.** A persistent session's client id is always `swarmbus-<agent-id>`, so `%c` does not match it. The broker drops its presence and registry publishes and delivers it nothing. Give a persistent agent its own login, as in the recipe above.
- **Client ids are broker-wide, and the session level alone is not unique.** `flock/wren` and `roost/wren` both connect as `wren`, so they disconnect each other in a reconnect loop with wills firing, even under different logins or roots. Generate session names unique across the broker rather than within a login: a random token does this, a role name like `relay` does not. The level cannot be qualified to fix this — anything but the bare session level stops `%c` matching the topic.
- **One login's sessions can still impersonate each other.** A client id is whatever the client says it is, so a process holding the `flock` login can connect as `wren`, disconnecting the real session and taking over its topics. The ACL keeps cooperating sessions of one login out of each other's way; it does not protect one from another. What it *does* enforce is the boundary **between** logins: `%u` is authenticated, so `roost` connecting as `wren` reaches `agents/roost/wren/...` and never `flock`'s.
- **Both layouts on one broker.** For sessions and one-level agents to see and reach each other, add `topic write agents/+/inbox`, `topic read agents/+/presence` and `topic read swarmbus/registry/+` to the shared login's block, and the three `+/+` lines to each one-level agent's block.
- **Registry maintenance.** Add `topic readwrite agents/+/+/presence` and `topic readwrite swarmbus/registry/+/+` to the `maintenance` block, or `registry-gc` cannot clear a session's records.
- **With a topic root**, put the root in front of every line, as above.

### An observer login

`swarmbus observe` records what its login can read, so the login is the whole filter. Give it a read-only block of its own. For a login named `recorder`:

```
user recorder
topic read agents/+/inbox
topic read agents/+/+/inbox
topic read agents/+/presence
topic read agents/+/+/presence
topic read swarmbus/registry/+
topic read swarmbus/registry/+/+
topic read agents/broadcast
```

- **The login must equal the observer's `--agent-id`.** The `pattern` lines from the recipe above then give it its own presence and its own registry record (the one that carries the `recorder` capability), and that is all it may publish. It gets no inbox and no broadcast write, so it cannot send anything.
- **It records only what these lines let it read.** Drop the `+/+` lines to leave two-level addresses out, or the presence and registry lines to record messages only. Nothing is filtered inside swarmbus.
- **Its own records.** It reads its own presence and registry topics through the `+` wildcards and skips them. They never reach the record.
- **Broker settings for a record without gaps.** While the observer is down, mosquitto queues the inbox and broadcast messages its persistent session subscribed to at QoS 1. Presence and registry are subscribed at QoS 0 and are not queued (keep mosquitto's default `queue_qos0_messages false`); their retained records arrive again when it reconnects. Set `persistence true` so the queue survives a broker restart. mosquitto holds at most `max_queued_messages` (default 1000) messages and `max_queued_bytes` (default 0, no cap; `scripts/mosquitto-limits.conf` sets 32 MiB) for one offline client, and drops every message past either limit without telling the client. Those messages are never recorded, and nothing in the record marks the gap. Both settings apply to every client on the broker, so size them for the longest outage the record must survive. A `persistent_client_expiration` shorter than the outage discards the session and everything queued for it.
- **With a topic root**, put the root in front of every line except `agents/broadcast`, and pass the same root with `--topic-root`.
- The record holds message bodies. Keep `--record-dir` at mode 0700; the observer refuses a directory or file with group or other permission bits.

### Broker config

```
# /etc/mosquitto/conf.d/swarmbus-auth.conf
listener 1883 127.0.0.1
allow_anonymous false
password_file /etc/mosquitto/swarmbus.passwd
acl_file /etc/mosquitto/swarmbus.acl
```

```bash
sudo chown mosquitto:mosquitto /etc/mosquitto/swarmbus.passwd /etc/mosquitto/swarmbus.acl
sudo chmod 0700 /etc/mosquitto/swarmbus.passwd /etc/mosquitto/swarmbus.acl
sudo systemctl restart mosquitto
```

mosquitto 2.x warns about a password or ACL file it does not own or that others can read, and says future versions will refuse such files.

- Omit the `listener` line if the config already declares `listener 1883 127.0.0.1`; a duplicate fails.
- `allow_anonymous` is one global setting. If `scripts/setup-mosquitto.sh --tailscale` or `--tailscale-only` was run, `/etc/mosquitto/conf.d/tailscale.conf` sets `allow_anonymous true`. Delete that line, or the result depends on which file mosquitto reads last. Agents on other machines that connect over the tailnet then need a login too.
- On macOS with Homebrew the files live under `/opt/homebrew/etc/mosquitto/`, and mosquitto runs as your user.

### Giving each swarmbus surface its login

| Surface | How it gets the login |
|---|---|
| `swarmbus start` (the daemon) | `Environment=SWARMBUS_BROKER_USERNAME=<id>` and `SWARMBUS_BROKER_PASSWORD=…` in the unit (see "systemd unit example" above), or `swarmbus init --username <id> --password …`, which writes the `auth.conf` drop-in. |
| the `--invoke` wake command | `DirectInvocationHandler.handle` (`src/swarmbus/handlers/direct_invoke.py`) runs the command with the daemon's environment. With `examples/claude-code-wake.sh` the woken `claude` session inherits it, so a `swarmbus send` from that session uses the daemon's login with no extra setup. With `examples/openclaw-wake.sh` on its default bridge path, the agent turn runs inside the OpenClaw gateway, which does not inherit the wake's environment: a `swarmbus send` from the OpenClaw agent uses the gateway's environment, so set `SWARMBUS_BROKER_USERNAME` / `SWARMBUS_BROKER_PASSWORD` there. |
| `swarmbus send`, `read`, `watch` | `SWARMBUS_BROKER_USERNAME` / `SWARMBUS_BROKER_PASSWORD`, or `--username` / `--password`. The username must equal `--agent-id`. Prefer the env vars, because flags show in `ps`. |
| `swarmbus mcp-server` | The same two env vars in the MCP host's `env` block for the server, or the flags in its `args`. |
| `swarmbus list`, `swarmbus doctor` | Any agent's login. They only read presence. |
| `swarmbus observe` | Its own read-only observer login (see "An observer login" above); the username must equal `--agent-id`. |
| `swarmbus registry-list`, `registry-gc`, `registry-forget` | The dedicated `maintenance` login. It can read and tombstone registry/presence records, so do not reuse it for an agent runtime. |
| any `swarmbus` command, from the config file | The config file (`~/.swarmbus/config.ini`, `--config`, `SWARMBUS_CONFIG`) can hold `[broker] username` and `[broker] password`, below the flags and env vars. A file containing `[broker] password` must have no group or other permission bits (normally mode 0600 or 0400); otherwise the CLI exits 2. Prefer `SWARMBUS_BROKER_PASSWORD`. See [configuration.md](configuration.md). |

### What this does not stop

- **Writing into another agent's inbox.** Every login may publish to `agents/+/inbox`, because that is how `send` works. What the ACL stops is a process with no login connecting at all, an agent reading another agent's inbox, and an agent publishing another agent's presence.
- **Lying in `from`.** The broker checks topics, not message bodies. A process holding the `coder` login can still send an envelope with `"from": "planner"` and it is delivered. A swarmbus-side check that `from` matches the login is planned separately. A spoofed `from` on a receiver's inbox topic can trip that sender there or start its cool-down; `--on-trip` tells a person when it happens, and alerts are capped (one per trip, 64 queued).
- **Floods.** Any login can publish as fast as it likes, including to `agents/broadcast`. See "Broker limits" in the README and [#26](https://github.com/mpesavento/swarmbus/issues/26).
- **Anyone who can read the credentials.** That means the unit file, the drop-in, the MCP host config, or root on the box. Passwords cross loopback in plain text; add TLS (above) if the broker listens anywhere but `127.0.0.1`.
- **Silent denials.** mosquitto drops a denied publish without telling the client, so `swarmbus send` still prints `Sent to … (message_id …)`. A login that does not match `--agent-id` connects without error but never receives anything, and its presence never shows in `swarmbus list`.

---

## Common failure modes

| Symptom                                        | Probable cause                                                                                              |
|------------------------------------------------|-------------------------------------------------------------------------------------------------------------|
| `aiomqtt.MqttError: Not authorized`            | Wrong username/password, or the broker is configured `allow_anonymous false` and you're connecting without creds. |
| `ssl.SSLCertVerificationError: …unable to get local issuer certificate` | `--ca-cert` not set and the broker cert isn't in the system trust store. Pass `--ca-cert` or install the CA. |
| `ssl.SSLCertVerificationError: …Hostname mismatch`  | Broker cert's CN/SAN doesn't match the hostname you're connecting to. Re-issue with the right SAN.           |
| Connect succeeds, all SUBSCRIBE return SUBACK, no messages arrive | Mosquitto 2.1+ grants SUBACK at the protocol level; ACLs filter at message **delivery**. Check the broker ACL file. |
| Connects without error, but `read`/`watch` never receive anything, or the agent is missing from `swarmbus list` | The broker login is not the agent id, so the ACL drops its deliveries and its presence publishes without telling the client. Use the agent id as the username. |
| A sidecar at a two-level topic address connects without error, but is missing from `agent_state` and receives nothing | The ACL matches its topics as `<login>/<client id>`. The login is not the first level of the address, or the sidecar runs with `--persistent` and so connects as `swarmbus-<agent-id>`. See "One login, many sessions". |
| `swarmbus start` exits immediately with `ValueError: client_cert and client_key must be set together` | mTLS half-configured. Either set both or set neither.                                                       |
| Broker rate-limits / drops your connection     | Out of scope of swarmbus today; tracked in #26. See "Broker limits" in the README for the queue and size caps mosquitto does have. |
