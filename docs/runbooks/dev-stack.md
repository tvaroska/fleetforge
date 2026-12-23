# Runbook — the standalone dev stack

The whole product on one machine: Traefik + Postgres + MinIO + Mosquitto + api +
ingestor + frontend. It is **both** the everyday dev loop and the V2 self-host
artifact (`design/production.md` → *Two deployment artifacts, deliberately*). This is exactly why it is the dev environment: an artifact you use every day cannot rot.

```bash
cp -n .env.example .env    # first time only
just up                    # dev shape: hot reload + Vite dev server
just up-prod               # production shape: built images, nginx, no bind mounts
just down                  # stop
just nuke                  # stop AND wipe the database, broker sessions, bucket
just logs api              # follow one service
just stack-check           # parse both compose files
```

## Ports

All host ports are overridable in `.env`. 80/443 are deliberately **not** published
. This is a shared dev machine.

| Host port | Env var | Serves |
|---|---|---|
| 8080 | `FF_HTTP_PORT` | Traefik `web` → frontend → SPA **and** `/v1/*` (one origin) |
| 8081 | `FF_TRAEFIK_DASHBOARD_PORT` | Traefik dashboard / API (`--api.insecure`, dev only) |
| 8883 | `FF_MQTT_PORT` | Traefik `mqtt` TCP entrypoint → `mosquitto:1883` |
| 9000 | `FF_MINIO_PORT` | MinIO S3 API |
| 9001 | `FF_MINIO_CONSOLE_PORT` | MinIO console |
| 5433 | — | Postgres (5432 belongs to an unrelated `bridge-postgres` container) |

The API has **no host port and no Traefik router**. The only way to reach it is
`http://localhost:8080/v1/...`, through nginx in the frontend container. That is
what makes "no CORS" structural rather than configured.

The broker has **no host port either**. Everything goes through Traefik's `mqtt`
entrypoint. Thus, the dev path and the prod path are the same path.

## Broker authentication (R0-sec-1)

**`allow_anonymous false`. Every client authenticates, including yours**. Two
mechanisms, both consulted by the broker, and **allow wins**:

| Mechanism | File | Decides |
|---|---|---|
| dynamic-security plugin | `/mosquitto/data/dynamic-security.json` (data volume) | *who exists* and what their password is — written by `POST /v1/enroll` |
| `acl_file` | `mosquitto/acl` | *what anyone can do* — the two `%u` pattern rules |

The ACL rules are **not** in a dynsec role: Mosquitto 2.0's plugin has no `%u`
substitution (DECISIONS.md 2026-09-08). The `device` role exists and is deliberately
empty. `createClient` requires a role name and nothing more.

Four credentials exist before any board enrolls, all created by
`mosquitto/bootstrap.sh` in the `mosquitto-init` one-shot:

| Username (`.env`) | Role | Can |
|---|---|---|
| `MQTT_DYNSEC_USERNAME` (`ff-admin`) | dynsec `admin` | create clients, read `$SYS` — the API and the healthcheck |
| `MQTT_INGESTOR_USERNAME` (`ff-ingestor`) | `ingestor` | subscribe/receive `ff/v1/d/+/up/#`, nothing else |
| `MQTT_COMMAND_USERNAME` (`ff-commander`) | `commander` | send `ff/v1/d/+/dn/#` and nothing else — the API's deploy publisher (R1-be-2) |
| a device id | `device` (empty) | write `ff/v1/d/<its own id>/up/#`, read `…/dn/#` |

The commander can **not** subscribe or receive anything. The ingestor is the only
subscriber. A leaked deploy credential must not be able to forge `up/status`. It is
also a separate credential from `ff-admin` on purpose. The dynsec admin is broker-root
over `$CONTROL`. This is not a privilege the deploy path needs.

Prove the whole matrix against the running broker at any time:

```bash
just broker-check          # provisions two ffff… throwaways, prints SELFTEST OK
```

It is deliberately not part of `just test` (that must not need a broker).

## Is deploy actually possible? (S0-infra-9)

The api container's healthcheck is `/v1/readyz`, not `/v1/healthz`. It is `unhealthy`,
and the body names the gap. Meanwhile, the database is unreachable **or** any
deploy-mandatory setting is missing: the object store, `ARTIFACT_URL_SECRET`,
`PUBLIC_BASE_URL`, `MQTT_COMMAND_*`. Set `SECRETS_ENCRYPTION_KEY` separately from
`ARTIFACT_URL_SECRET` (see `.env.example`) so rotating artifact-download HMAC keys never
invalidates encrypted `project_secrets`, OTel headers, or CI webhook headers. This is because `frontend` waits for a healthy api, a gap
also means the dashboard never starts on a fresh `up`. Ask the API directly:

```bash
curl -s localhost:${FF_HTTP_PORT:-8080}/v1/readyz    # {"status":"not-ready","missing":[…]} on a gap
```

`readyz` proves the settings are present. The release gate proves they **work**: a
signed download link through `PUBLIC_BASE_URL` → the API → the store, then the broker
matrix above. Run it from the host, not inside the container (`PUBLIC_BASE_URL` is a
host-side origin, the same one a board uses):

```bash
just deploy-check          # readyz → probe blob → signed link → bytes match, then broker-check
just deploy-check-prod     # the same, inside fleetforge-api on prod. Run after every deploy
```

Each half prints `SELFTEST OK` or exits non-zero with a diagnosis. Both 2026-09-23
findings fail it (ops-log F-2026-09-23-001/002).

## Publish a test message

```bash
# As the dynsec admin (the default): fine for reading, useless for writing up/*.
just mqtt-sub                      # defaults to ff/v1/d/+/up/#

# As a board — username = device_id, password = the `mqtt_password` that
# POST /v1/enroll returned for it. That value exists NOWHERE else: not in
# Postgres, not in a log. Lose it and the board re-enrolls.
just mqtt-pub 'ff/v1/d/a4cf12b3de90/up/announce' '{"proto":1}' 0 a4cf12b3de90 "$PW_A"
just mqtt-pub 'ff/v1/d/a4cf12b3de90/up/presence' '{"online":true}' 1 a4cf12b3de90 "$PW_A"
docker compose logs -f ingestor    # the ingestor is the only subscriber
```

**The admin credential cannot publish a device's `up/*`**. The `%u` patterns bind to
the *username*. `ff-admin` is not a device id — so `just mqtt-pub` without the
last two arguments connects fine and is then **silently dropped**. See failure 5.

To hand-send a command the way the API does, use the commander credential — the admin
cannot do this either, and its publish drops just as silently:

```bash
just mqtt-pub "ff/v1/d/a4cf12b3de90/dn/cmd" '{"id":"spike","type":"noop"}' 1 \
  "$MQTT_COMMAND_USERNAME" "$MQTT_COMMAND_PASSWORD"
```

**Do not reach for `mosquitto_pub`/`mosquitto_sub` here**. The mosquitto CLI clients
switch to TLS whenever the port is 8883 and offer no flag to turn it off, so against
the plaintext dev broker they fail with `Error: Protocol error` /
`A TLS error occurred` — which looks exactly like a broken TCP router and is not.
The `just mqtt-*` recipes use paho (already installed as an `aiomqtt` dependency).
Inside the broker container the port is 1883, so the CLI works there — which is the
one place to get a **reason code**:

```bash
docker compose exec -T mosquitto sh -c "mosquitto_pub -V 5 -h 127.0.0.1 \
  -u a4cf12b3de90 -P '$PW_A' -q 1 -d -t ff/v1/d/b0b0b0b0b0b0/up/hb -m x | grep PUBACK"
#  => RC:135  Not authorized     (RC:0 or RC:16 = allowed)
```

## Watch a device come online

The ingestor only ever **updates** device rows. It never creates one, because the
only way into the registry is a burned enrollment token (`POST /v1/enroll`, R0-be-4).
**Since R0-sec-1 that is also the only way to get a broker credential**, so seeding a
row with `INSERT INTO devices` no longer buys you anything. The fake board has no
password and its publishes drop. Enroll for real (`$TOKEN` is the admin
session from the next block):

```bash
BASE=http://localhost:${FF_HTTP_PORT:-8080}
DEV=aabbccddeeff
psql() { docker compose exec -T postgres psql -U fleetforge -d fleetforge -Aqt "$@"; }

ET=$(curl -sS -X POST "$BASE/v1/enrollment-tokens" -H "Authorization: Bearer $TOKEN" \
     -H 'content-type: application/json' -d '{}' | jq -r .token)
PW=$(curl -sS -X POST "$BASE/v1/enroll" -H 'content-type: application/json' \
     -d "{\"token\":\"$ET\",\"device_id\":\"$DEV\",\"platform_type\":\"esp32c6\",
          \"link_type\":\"wifi\",\"power_class\":\"always_on\",\"proto\":1}" \
     | jq -r .mqtt_password)      # the only copy — keep it in the shell, not in a file

just mqtt-pub "ff/v1/d/$DEV/up/announce" '{"proto":1,"platform_type":"esp32c6","fw_version":"1.4.2","link_type":"wifi","power_class":"always_on"}' 0 "$DEV" "$PW"
# The SSE frame for this announce carries "online":null until the presence publish (S0-bug-2).
psql -c "SELECT fw_version, last_seen, presence_reported FROM devices WHERE device_id='$DEV';"
#  => 1.4.2 | a timestamp | (empty — announce says nothing about presence)

just mqtt-pub "ff/v1/d/$DEV/up/presence" '{"online":true}' 1 "$DEV" "$PW"  # retained
psql -c "SELECT presence_reported FROM devices WHERE device_id='$DEV';"     # => t
```

Watch the same thing the dashboard sees — the SSE stream (R0-be-5). Log in first.
`curl` will not send the `Secure` session cookie over plain http, so take the token
out of the `Set-Cookie` and use the bearer transport (same credential, R0-be-1):

```bash
BASE=http://localhost:${FF_HTTP_PORT:-8080}
TOKEN=$(curl -sSi -X POST "$BASE/v1/auth/login" -H 'Content-Type: application/json' \
        -d '{"password":"fleetforge-dev-only"}' \
        | grep -i '^set-cookie:' | sed -E 's/.*ff_session=([^;]+).*/\1/')

# terminal 1 — `-N` is essential: curl buffers otherwise and you will blame nginx
curl -N -H "Authorization: Bearer $TOKEN" "$BASE/v1/events"
#   : connected
#   retry: 2000
# terminal 2
just mqtt-pub "ff/v1/d/$DEV/up/hb" '{"fw_version":"1.4.2"}' 0 "$DEV" "$PW"
# terminal 1, within ~2 s:
#   data: {"v":1,"type":"device.heartbeat","device_id":"aabbccddeeff","at":"…","online":true,"fw_version":"1.4.2"}
# and a `: keepalive` comment every 15 s while nothing happens.
# A deploy transition is a `device.deploy` frame carrying the transaction (R4-be-2):
#   data: {"v":1,"type":"device.deploy",…,"cmd_id":"…","state":"confirmed","is_terminal":true,"detail":null}
# `detail` is set only when `is_terminal`. Open the stream BEFORE the deploy POST: there
# is no replay, so a missed frame is only recoverable through `GET /v1/devices`.
```

The event is only a hint. The fleet view is `curl -sS -H "Authorization: Bearer
$TOKEN" "$BASE/v1/devices"`, which recomputes presence on read (a sleepy board goes
offline with no event at all).

**Is it the API or the database**? Bisect with psql, which prints notifications when
the command it is running returns — so give it a sleep to publish into:

```bash
docker compose exec -T postgres psql -U fleetforge -d fleetforge \
  -c "LISTEN ff_events" -c "SELECT pg_sleep(20)"
#   Asynchronous notification "ff_events" with payload
#   {"v":1,"type":"device.heartbeat",…}
```

Two results that look like bugs and are not: publishing for a device that is not in
`devices` logs *"ignoring message from unregistered or decommissioned device"* and
creates nothing (that is the enrollment boundary), and a `docker compose restart
ingestor` replays every **retained** `announce`/`presence` without moving `last_seen`
. A replay is not evidence that a board is alive.

The dev container has no `--reload`: after editing `src/`, run
`docker compose restart ingestor`.

## Simulated boards (R0-test-1)

Everything above is a board typed out by hand. `just sim` is the same six steps (enroll, connect, announce, presence, heartbeat, goodbye) run by a process. This is
how the fleet view, the SSE stream and the presence rules get exercised before
R0-fw-1 exists. It needs the stack up and an enrollment token, exactly like a real
board does.

```bash
BASE=http://localhost:${FF_HTTP_PORT:-8080}          # $TOKEN: the admin session, above
newtoken() { curl -sS -X POST "$BASE/v1/enrollment-tokens" -H "Authorization: Bearer $TOKEN" \
             -H 'content-type: application/json' -d '{}' | jq -r .token; }

just sim --token "$(newtoken)" --name blinker --heartbeat-interval 5 --duration 40
#  enroll   200 http://localhost:8080/v1/enroll -> device_id 2ea26f5ddc68
#  state    .sim/2ea26f5ddc68.json (0600)
#  connect  localhost:8883 as 2ea26f5ddc68 (client_id=…, clean_session=False, will=…)
#  publish  ff/v1/d/2ea26f5ddc68/up/announce (qos 1, retain)
#  publish  ff/v1/d/2ea26f5ddc68/up/hb (qos 1, no retain)     … every 5 s
#  goodbye  ff/v1/d/2ea26f5ddc68/up/presence {"online":false} (qos 1, retain)
```

The `device_id` comes from `--name` (stable across runs, and a *locally
administered* MAC, so it can never collide with real silicon). The board's broker
password goes to `.sim/<device_id>.json`, mode 0600 — **that file is the only
copy**, exactly like the NVS on a real board, so the second run needs no token:

```bash
just sim --name blinker --duration 10       # => state  reusing .sim/… (no enrollment)
just sim --name blinker --forget …          # deliberately re-enroll (needs a new token,
                                            #   or the same one inside the 600 s grace window)
```

`.sim/` stays in .gitignore. It holds live fleet credentials. Treat it like a key file, and
if you delete one, that board needs a fresh single-use token.

Things worth simulating that are awkward by hand:

```bash
# The Last Will. os._exit(1) with no DISCONNECT is what makes the BROKER publish
# {"online":false} — a clean shutdown never fires a will, which is why the normal
# path publishes its own goodbye instead.
just sim --name blinker --heartbeat-interval 5 --crash-after 15
sleep 3 && curl -sS "$BASE/v1/devices" -H "Authorization: Bearer $TOKEN" | jq -c '.devices[]|{device_id,online}'

# A sleepy board: wake, publish, disconnect, sleep. Presence is then derived from
# last_seen (2.5 x the wake interval), so after it stops the board stays online for
# ~25 s and flips with NO message and NO SSE event — presence is computed on read.
just sim --token "$(newtoken)" --name frame --power-class sleepy --wake-interval 10 --awake-s 3

# The network a board is on (agent 0.4.6). A wifi sim announces sim-wifi / 1 unless
# told otherwise; ethernet announces null / null. The next session overwrites both.
just sim --name blinker --ssid shed --known-networks 2 --duration 10

# The board measurements (R2b-be-6). A no-flag sim announces all three as null, like
# agent <= 0.4.6; the next session overwrites all three, so a dropped flag clears it.
just sim --name blinker --flash-chip-size 4194304 --partition-sha 1fa67e6bbd034e434d04e9d6f4f52bbe899361602cd498573eb3bde97d1559ed --rollback-capable true --duration 10

# A bad link: seeded latency before every publish, so a run is reproducible.
just sim --name blinker --link slow --seed 7 --heartbeat-interval 5

# Three boards at once. `fleet` issues its own tokens, so it needs the admin
# PASSWORD (never the hash); it prints token ids, never token plaintexts.
FF_ADMIN_PASSWORD=fleetforge-dev-only just sim-fleet 3 --heartbeat-interval 5

# From inside the stack — the only path that reaches mosquitto:1883 directly.
# --api-base is the api's own listener (nginx lives in the frontend container) and
# --state-dir must be writable: /app is root-owned and read-only to appuser.
docker compose exec -T api python -m fleetforge.simulator run --token "$(newtoken)" \
  --name incontainer --api-base http://127.0.0.1:8000 --host mosquitto --port 1883 \
  --heartbeat-interval 5 --duration 20 --state-dir /tmp/sim
```

### Sending a verb (R5-be-2)

A sim that announces the R5 verbs carries them out and answers on `up/ack`; one that does not
(`--capabilities ota` alone) models a pre-R5 agent, and the API refuses to send it a verb
(409) or an `apply: "on_command"` deploy (409 `no_apply_capability`).

`--safe-window` picks the board's rule: `auto` (always safe), `hold` (never: apply, rollback
and reboot are answered `deferred` and never act, an `apply: auto` stage parks for good), or
`file:PATH` (R5-test-1: safe while PATH exists; unsafe it defers like `hold`, and creating the
file releases what waited, polled every 250 ms like the firmware). `just selftest-window-e2e`
drives exactly that through the real stack (7 scenarios, no browser).

```bash
just sim --token "$(newtoken)" --name verbs --heartbeat-interval 5 \
  --capabilities ota apply cancel rollback reboot          # add --safe-window hold (or file:/tmp/open) to see `deferred`
ID=$(PYTHONPATH=src uv run python -c 'from fleetforge.simulator.device import derive_device_id as d; print(d("verbs"))')
CMD=$(curl -sS -X POST "$BASE/v1/devices/$ID/deploy" -H "Authorization: Bearer $TOKEN" \
      -H 'content-type: application/json' -d '{"version":"1.5.0","apply":"on_command"}' | jq -r .cmd_id)
# … once GET /v1/devices shows deploy.state == "staged":
curl -sS -X POST "$BASE/v1/devices/$ID/deploys/$CMD/apply" -H "Authorization: Bearer $TOKEN"
curl -sS "$BASE/v1/devices" -H "Authorization: Bearer $TOKEN" | jq '.devices[]|select(.device_id=="'$ID'")|.last_command'
```

`last_command.result` is `null` until the board answers, and stays `null` for a board that
never will; the server never waits, retries or expires a command. A `rollback` of a confirmed
image is its own transaction under the command's id (`deploy.cmd_id == command_id`, no
`sent_by`), out of the deploy KPIs.

Every expected failure prints one `SIMULATOR FAILED: <Type>: <message>` line and
exits non-zero — a rejected token, a used token, an unreachable broker, a `sleepy`
board with no `--wake-interval` (refused *before* the token is presented, so nothing
is burned). A traceback is a bug.

## Failures you will actually hit

**1. Traefik returns 404 for the dashboard. But the container is up**.
Traefik silently skips containers that are not `healthy`. Check
`docker inspect fleetforge-frontend --format '{{json .State.Health}}'`. Two probes
were already fixed this way. `node:22-slim` ships neither `wget` nor `curl`,
and nginx listens on IPv4 only. Thus, a probe against `localhost` resolves to `::1`
and triggers a refusal. Use `127.0.0.1` in container healthchecks.

**2. Traefik returns 502 and the container is healthy**.
The `traefik.docker.network` label does not match the real compose-prefixed network
name. Confirm with `docker network ls` (expected: `fleetforge_frontend` for the
frontend, `fleetforge_backend` for mosquitto).

**3. The API cannot reach Postgres: "connection refused" on `localhost:5433`**.
Somebody added `env_file: .env` to a service. `.env` holds the **host** database
URL. Containers get `postgres:5432` set explicitly in `docker-compose.yml`, and
pydantic-settings gives real environment variables precedence over `.env` values.
Delete the `env_file:`.

**4. "port is already allocated"**.
5432 belongs to `bridge-postgres`. Override the `FF_*_PORT` values in `.env`.
Postgres itself stays on 5433 because alembic, pytest and `just db-up` all assume it.

**5. Something MQTT does not work, and nothing says why**. Three distinct symptoms:

*"Connection Refused: not authorized" / `[code:135]` at connect* — authentication.
No credential, a wrong password, or a username the broker does not know. The broker
log says `client … disconnected, not authorised`. For a board this usually means it
enrolled during the `NullProvisioner` era (see below), or somebody wiped the
`fleetforge_mosquitto` volume without re-enrolling.

*A publish that "succeeds" and never arrives* — authorization. **In MQTT 3.1.1 there
is no reason code**: paho reports success and the broker drops the message. Neither
does the broker log say so at the default log level. `Denied PUBLISH` is
`MOSQ_LOG_DEBUG` in 2.0.22 and `mosquitto.conf` enables only
error/warning/notice/information (enable `log_type debug` logs every topic, not
worth it). Get the truth with `mosquitto_pub -V 5 -d` from **inside** the container
(recipe above): `RC:135` is the denial. The usual cause is publishing as the dynsec
admin instead of as the device, or a topic under another device's id.

*`Error saving Dynamic security plugin config` / `not writable`* — ownership.
`dynamic-security.json` must be `mosquitto:mosquitto` `0600`. Root-owned, the plugin
applies enrollments **in memory only** and loses every device credential on the next
restart while the API reports success. `mosquitto/bootstrap.sh` fixes it. Check with
`docker compose exec -T mosquitto ls -l /mosquitto/data/dynamic-security.json` and
`docker compose logs mosquitto | grep -ci "not writable"` (must be `0`).

Two lines in the broker log are **expected and harmless**: `chown:
/mosquitto/config/acl: Read-only file system` from the entrypoint (it is a `:ro` bind
mount from the repo, on purpose) and the matching "world readable / owner is not
mosquitto" warnings about that file.

**5b. A device enrolled before R0-sec-1 cannot connect, and cannot be fixed**.
Those enrollments ran through `NullProvisioner`: the broker never stored a
credential. The password only ever existed in the enrollment response. Thus, the
server cannot re-provision one the board would know. Find them with `SELECT device_id
FROM devices WHERE broker_provisioned_at IS NULL` — the only fix is re-enrollment
with a fresh `ffe_` token.

**6. An SSE stream connects and stays empty** — `: connected` and keepalives arrive,
device events never do. The `LISTEN` connection is down (the fan-out itself is
in-process and cannot half-work). Check that the API has one:
`docker compose exec -T postgres psql -U fleetforge -d fleetforge -c "SELECT
application_name, state FROM pg_stat_activity WHERE
application_name='fleetforge-events';"` — expect one row **per api worker**, `idle`.
Then `docker compose logs api | grep ff_events`: `listening on ff_events` at startup,
and a reconnect warning for every blip since. If psql *does* see the notification
(bisect above) and the stream does not, it is the API. If neither does, it is the
ingestor or the broker. Note that a reconnect deliberately **ends every open stream** —
the client must reconnect and re-read `GET /v1/devices`.

**7. The frontend container fails to start after a `package.json` change**.
The dev `node_modules` lives in the `ff_node_modules` named volume, seeded once from
the image. Re-seed it with `just rebuild frontend`, or `docker volume rm
fleetforge_ff_node_modules` after `just down`.

## Host workflow (no stack required)

`just db-up` starts Postgres alone, which is all `just migrate` and `just test`
need. Keep it that way: no test can call to `docker compose`.

### Set the admin password

`.env.example` ships a working dev value: the argon2id hash of the obviously-fake
password **`fleetforge-dev-only`**. `cp -n .env.example .env` and login works out of
the box. To use your own:

```bash
just admin-password        # prompts twice, echoes nothing, prints the PHC string
```

Paste the printed line into `.env` **exactly as printed — single-quoted**:

```
ADMIN_PASSWORD_HASH='$argon2id$v=19$m=19456,t=2,p=1$...'
```

Then `just up` and check the container actually received it:

```bash
docker compose config | grep -i ADMIN_PASSWORD_HASH
#  correct:  ADMIN_PASSWORD_HASH: $$argon2id$$v=19$$m=19456,t=2,p=1$$...
#  broken:   ADMIN_PASSWORD_HASH: =19=19456...
```

**Why the quotes matter**. A PHC string is full of `$`, and docker compose
interpolates `$argon2id` / `$v` / `$m` as (empty) variables. Unquoted, the container
receives a truncated string, `argon2` rejects it as an invalid hash, and **every
login returns 401 with nothing in the logs to explain it**. `python-dotenv` strips
the surrounding single quotes, so the one quoted line serves both the host process
and compose interpolation.

The value is a *hash*, never a password. The API cannot recover the plaintext
from it — losing the password means minting a new hash. Production sets its own in
`services/prod/.env` (ask before changing that file). Without the variable, the
`api` service refuses to start (`${ADMIN_PASSWORD_HASH:?…}`) — deliberately, since a
default admin credential is worse than a stack that will not boot.

**Logging in:**

```bash
curl -i -c /tmp/ff.jar -X POST http://localhost:8080/v1/auth/login \
  -H 'content-type: application/json' -d '{"password":"fleetforge-dev-only"}'
curl -b /tmp/ff.jar http://localhost:8080/v1/auth/me
```

The cookie value *is* an ordinary admin token. The same string works as
`Authorization: Bearer …`. Revoke a session with `POST /v1/auth/logout`, or directly:
`UPDATE admin_tokens SET revoked_at = now() WHERE id = '<uuid>'` — the next request
is a 401, with no restart and no waiting.

Five failed logins in 60 s from one client IP (or 30 across all of them) return 429
until the window passes. The counter is per API process, so `docker compose restart
api` clears it.

### Set the artifact download secret (R1-be-3)

`ARTIFACT_URL_SECRET` is mandatory in compose, so on an existing `.env` that predates
R1-be-3 **`just up`, `just minio-up` and `just stack-check` all fail** with:

```
error while interpolating services.api.environment.ARTIFACT_URL_SECRET:
required variable ARTIFACT_URL_SECRET is missing a value
```

Fix it once:

```bash
just artifact-secret        # prints 32 bytes of hex; paste into .env
# ARTIFACT_URL_SECRET=<the hex>
# PUBLIC_BASE_URL=http://localhost:8080
```

`.env.example` ships an obviously-fake value that works for dev. The secret is the HMAC
key behind the **public** `GET /v1/artifact/{sha256}/bin` endpoint (the signature in the
link is the board's only credential) so there is deliberately no default in compose.
`PUBLIC_BASE_URL` is the origin a *device* must reach. The host copy in `.env` is what
`just artifact-url <sha256>` signs with. The container's copy comes from
`FF_PUBLIC_BASE_URL` (default `http://localhost:${FF_HTTP_PORT}`). Rotating the secret
invalidates every link in flight — at most `SIGNED_URL_TTL_S` of staged deploys, which
simply re-deploy.

```bash
SHA=$(curl -sb /tmp/ff.jar http://localhost:8080/v1/artifact/... )   # or from the 201
URL=$(just artifact-url "$SHA")          # the whole link, nothing else, on stdout
curl -sSL -o /tmp/fw.bin "$URL"          # 307 from the API, 200 from MinIO
just artifact-url "$SHA" --ttl 1         # a link that expires while you watch -> 403
```

## Object storage

The dev stack runs MinIO with a `fleetforge` bucket created at startup by the
`minio-init` one-shot. Round-trip it without booting the whole stack:

```bash
just minio-up && just storage-check     # put → get → signed URL → delete, SELFTEST OK
```

Full details, the GCS side and the provisioning recipe:
[artifact-storage.md](artifact-storage.md).

**The signed URL's host is `localhost:9000`, never `minio:9000`**. A presigned S3 URL
signs the `Host` header. Thus, the URL cannot be rewritten after signing. That is why the
`api` service sets *two* endpoints: `S3_ENDPOINT_URL=http://minio:9000` for its own I/O
and `S3_PUBLIC_ENDPOINT_URL=http://localhost:${FF_MINIO_PORT}` for the URLs it issues.
Run the selftest inside the container and it says it could not get the URL it printed:

```bash
docker compose exec -T api python -m fleetforge.storage selftest
```

That is correct — `localhost:9000` inside the api container is that container's own
loopback. Copy the printed URL and `curl` it from the host. You get 200. A **403 or 404**
would be a real failure (bad signature, expired, or no permission). A **connection
refused from inside the container** is the design working.

Two more things worth knowing before you lose an hour:

* **`.env` holds the HOST values** (`S3_ENDPOINT_URL=http://localhost:9000`), used by
  `just storage-check` and the object-store tests. The containers get their own values
  from `docker-compose.yml`. Same trap as `DATABASE_URL`: never add `env_file: .env` to
  the `api` service.
* **`tests/test_object_store_minio.py` skips itself** when nothing answers on
  `localhost:9000`. A green `just test` thus does *not* mean the real backend was
  exercised — run `just minio-up` first, and check the run does not say `3 skipped`.

## Local-CA TLS (DNS-free LAN) and optional per-device mTLS

For self-hosted LAN or air-gapped stacks without public DNS or ACME, `fleetforge tls init`
mints an ECDSA P-256 root CA (under the 1023-byte `ff_cfg` `ca` cap), a DNS/IP SAN server
leaf (`localhost` and `127.0.0.1` included unless `--no-default-sans` is passed),
`fullchain.pem`, and an initial empty `crl/crl.pem` (with an RFC 5280 `CRLNumber`
extension). Private keys are written `0600` (inside a `0700` output directory; `crl/` is
`0755`) and never printed.

```bash
uv run python -m fleetforge.cli tls init \
  --out-dir ./secrets/tls \
  --host fleetforge.local \
  --ip 192.168.1.50

# Re-issue only the server leaf later without re-flashing boards' CA anchor:
uv run python -m fleetforge.cli tls init \
  --out-dir ./secrets/tls --ip 192.168.1.50 --reuse-ca --force
```

Start the TLS overlay (HTTPS on `${FF_HTTPS_PORT:-8443}`, MQTTS on `${FF_MQTTS_PORT:-8884}`;
set `FF_MQTT_PORT=1883 FF_MQTTS_PORT=8883` if you want MQTTS on standard port 8883):

```bash
# Ensure non-root container UIDs (nginx 101, mosquitto 1883) can read server.key
# via your host group/ACL before starting. The overlay mounts individual files only:
# ca.key is never mounted into any container (only crl/ is mounted writable on api).
FF_PUBLIC_BASE_URL=https://192.168.1.50:8443 \
  docker compose -f docker-compose.yml -f docker/docker-compose.tls.yml up -d
```

Bake the public `ca.pem` trust anchor into a board's `ff_cfg` partition (firmware uses
`ca` instead of the Mozilla bundle when present; note that if `GET /v1/artifact/{sha}/bin`
redirects to an external HTTPS object store such as GCS, that store must be trusted by the
same CA or served over your local MinIO/reverse proxy):

```bash
python3 agent/tools/ff_cfg.py \
  --out .qemu/ff_cfg.bin \
  --api-base https://192.168.1.50:8443 \
  --mqtt-uri mqtts://192.168.1.50:8884 \
  --ssid "<SSID>" --psk "<PSK>" \
  --token "<ffe_...>" \
  --ca ./secrets/tls/ca.pem
```

Run the self-test window E2E harness against the local-CA HTTPS endpoint (it forwards
`SSL_CERT_FILE` and `FF_CA_CERT` to the simulated boards):

```bash
uv run python scripts/selftest_window_e2e.py \
  https://127.0.0.1:8443 /tmp/ff-r5-tls --ca-cert ./secrets/tls/ca.pem
```

### Optional per-device X.509 mTLS (S-3)

Enable per-device client certificates on Mosquitto (`require_certificate true`,
`use_identity_as_username true`, `crlfile`) and HTTPS artifact downloads
(`MTLS_ARTIFACT_MODE=optional|required`):

```bash
MTLS_PROXY_SECRET="$(openssl rand -hex 32)"
printf 'proxy_set_header X-FF-MTLS-Proxy-Token "%s";\n' "$MTLS_PROXY_SECRET" \
  > ./secrets/tls/mtls-proxy-token.conf
chmod 0640 ./secrets/tls/mtls-proxy-token.conf

# In .env (base64-encoded PEM avoids multiline quoting issues):
#   MTLS_ENABLED=true
#   MTLS_CA_CERT_PEM=$(base64 -w0 ./secrets/tls/ca.pem)
#   MTLS_CA_KEY_PEM=$(base64 -w0 ./secrets/tls/ca.key)
#   MTLS_ARTIFACT_MODE=required
#   MTLS_PROXY_SECRET=<same hex secret>
#   FF_NGINX_TLS_CONF=nginx-mtls.conf
#   FF_MOSQUITTO_TLS_CONF=mosquitto-mtls.conf
#   FF_MTLS_PROXY_TOKEN_CONF=./secrets/tls/mtls-proxy-token.conf

docker compose -f docker-compose.yml -f docker/docker-compose.tls.yml up -d
```

When `FF_MTLS_PROXY_TOKEN_CONF` is unset, the overlay mounts
`docker/tls/mtls-proxy-token.empty.conf`, which strips `X-FF-MTLS-Proxy-Token`.
For strict mTLS, also firewall or stop Traefik's plaintext `FF_MQTT_PORT` and
`FF_HTTP_PORT` listeners so clients cannot bypass `FF_MQTTS_PORT` / `FF_HTTPS_PORT`.

* **Enroll:** build firmware with `CONFIG_FF_MTLS_ENABLED=y` (or pass `csr_pem` to
  `POST /v1/enroll`). The server strips all CSR subject/extension claims and signs a
  `clientAuth` leaf with `CN=<device_id>`.
* **Rotate & revoke:** operators use `GET /v1/devices/{id}/certs`,
  `POST /v1/devices/{id}/certs/rotate`, and
  `POST /v1/devices/{id}/certs/{serial_hex}/revoke`; enrolled boards can self-rotate via
  `POST /v1/device-certs/rotate` (HTTP Basic). Decommissioning, project transfer, and
  re-enrollment automatically revoke active certificates and rewrite `MTLS_CRL_PATH`.
* **CRL refresh & reload:** `api` mounts only `./secrets/tls/crl` (`rw`,
  `MTLS_CRL_PATH=/etc/fleetforge/crl/crl.pem`; ensure `api`'s `appuser` can write inside
  `./secrets/tls/crl/`), rewrites the CRL on revocation, and runs a background refresh on
  startup and every `max(60s, MTLS_CRL_TTL_HOURS * 3600 / 3)`. `nginx-mtls.conf`
  intentionally omits `ssl_crl` because `GET /v1/artifact/{sha}/bin` checks live
  revocation in Postgres on every request (and rejects `proto=http` when
  `MTLS_ARTIFACT_MODE=required`), avoiding stale-CRL `400` responses. Because `api` does
  not signal the broker container, send `SIGHUP` to `mosquitto` after a revocation or
  periodic refresh (and disconnect any already-open session if immediate cutoff is
  needed; with `use_identity_as_username true`, Mosquitto 2.0.22 accepts cert-only
  connections without checking the dynsec password, so CRL reload is required to block a
  revoked certificate on MQTTS even after `key_compromise` clears `mqtt_password_hash`):

```bash
docker compose kill -s HUP mosquitto
```
