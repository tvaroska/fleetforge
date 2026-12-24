default:
    @just --list

# ── The dev loop ─────────────────────────────────────────────────────────────

# Full stack with hot reload (docker-compose.override.yml is applied automatically).
up:
    docker compose up -d --build
    @echo "dashboard+api: http://localhost:${FF_HTTP_PORT:-8080}  ·  traefik: http://localhost:${FF_TRAEFIK_DASHBOARD_PORT:-8081}  ·  mqtt: localhost:${FF_MQTT_PORT:-8883}  ·  minio: http://localhost:${FF_MINIO_PORT:-9000}"

# The production-shaped stack: built images, nginx, no bind mounts, no --reload.
# Run this before committing — it is what keeps the V2 self-host artifact honest.
up-prod:
    docker compose -f docker-compose.yml up -d --build

down:
    docker compose down

# Also wipes the database, the broker's persisted sessions and the MinIO bucket.
nuke:
    docker compose down -v

logs service="":
    docker compose logs -f --tail=100 {{service}}

rebuild service="":
    docker compose build --no-cache {{service}}
    docker compose up -d {{service}}

# ── Talking to the broker ────────────────────────────────────────────────────
#
# READ THIS BEFORE REACHING FOR mosquitto_pub: the mosquitto CLI clients force
# TLS whenever the port is 8883, with no flag to turn it off. The dev broker is
# plaintext behind Traefik's `mqtt` entrypoint (8883 is TLS in production only),
# so `mosquitto_pub -p 8883` fails with "A TLS error occurred" and looks like a
# broken router. These two recipes use paho — already installed, via aiomqtt.

# EVERY BROKER CLIENT NOW AUTHENTICATES (R0-sec-1) — `allow_anonymous false`.
# `user`/`password` default to $MQTT_DYNSEC_USERNAME/$MQTT_DYNSEC_PASSWORD from the
# environment (`.env`), which is the dynsec ADMIN.
#
# THE ADMIN CANNOT PUBLISH A DEVICE'S up/* — the admin role carries no publish
# grant and the `%u` patterns in mosquitto/acl bind to the *username*, which is the
# device_id. To publish as a board, pass its credential: the username is the
# device_id and the password is the `mqtt_password` that `POST /v1/enroll` returned
# for it (it exists nowhere else). A denied publish is INVISIBLE in MQTT 3.1.1 —
# paho reports success and the broker drops it silently.
#
# The payload travels in the environment, not in the python source: a JSON body is
# full of double quotes, and inside a double-quoted shell word the shell eats them —
# the broker then receives `{proto:1,…}` and the ingestor logs a JSONDecodeError that
# looks like an ingest bug. `retain=1` publishes retained state (announce/presence).
#     just mqtt-pub 'ff/v1/d/a4cf12b3de90/up/hb' '{}' 0 a4cf12b3de90 "$PW_A"
mqtt-pub topic message='{}' retain='0' user='' password='':
    @FF_PUB_TOPIC='{{topic}}' FF_PUB_MESSAGE='{{message}}' FF_PUB_RETAIN='{{retain}}' FF_PUB_USER='{{user}}' FF_PUB_PASSWORD='{{password}}' uv run python -c 'import os, dotenv, paho.mqtt.publish as publish; dotenv.load_dotenv(); t = os.environ["FF_PUB_TOPIC"]; u = os.environ["FF_PUB_USER"] or os.environ["MQTT_DYNSEC_USERNAME"]; p = os.environ["FF_PUB_PASSWORD"] or os.environ["MQTT_DYNSEC_PASSWORD"]; publish.single(t, os.environ["FF_PUB_MESSAGE"], qos=1, retain=os.environ["FF_PUB_RETAIN"] == "1", hostname="127.0.0.1", port=int(os.environ.get("FF_MQTT_PORT", "8883")), auth={"username": u, "password": p}); print("published to " + t + " as " + u)'

# Read authorisation is enforced on DELIVERY, not on SUBSCRIBE: subscribing as a
# device to a filter it may not read still SUBACKs, and simply never delivers.
mqtt-sub topic='ff/v1/d/+/up/#' user='' password='':
    @FF_SUB_TOPIC='{{topic}}' FF_SUB_USER='{{user}}' FF_SUB_PASSWORD='{{password}}' uv run python -c 'import os, dotenv, paho.mqtt.subscribe as subscribe; dotenv.load_dotenv(); u = os.environ["FF_SUB_USER"] or os.environ["MQTT_DYNSEC_USERNAME"]; p = os.environ["FF_SUB_PASSWORD"] or os.environ["MQTT_DYNSEC_PASSWORD"]; subscribe.callback(lambda c, u_, m: print(m.topic, m.payload.decode("utf-8", "replace")), os.environ["FF_SUB_TOPIC"], qos=1, hostname="127.0.0.1", port=int(os.environ.get("FF_MQTT_PORT", "8883")), auth={"username": u, "password": p})'

# The live broker ACL matrix: per-device credentials + the two pattern rules.
# Both the T2 harness for R0-sec-1 and the ops answer to "is broker authz still
# what we think it is?". Needs the stack up (`just up`); prints no password.
# PYTHONPATH=src for the same reason as `admin-password`.
broker-check *args:
    PYTHONPATH=src uv run python -m fleetforge.broker selftest {{args}}

# The deploy RELEASE GATE (S0-infra-9): could a board download firmware right now, and
# may the API command it? A signed link through PUBLIC_BASE_URL → the API → the store,
# then the broker matrix. Each half prints `SELFTEST OK` or exits non-zero; it is red
# for both 2026-09-23 findings (ops-log F-2026-09-23-001/002). Needs the stack up, and
# runs on the HOST in dev — PUBLIC_BASE_URL is the host-side origin, as for a board.
deploy-check:
    PYTHONPATH=src uv run python -m fleetforge.deploycheck
    just broker-check

# The same gate on prod, inside the API container (it has the GCS settings; the host
# has no checkout). Run it after every fleetforge deploy.
deploy-check-prod:
    ssh prod 'cd /opt/boris/prod && docker compose exec -T fleetforge-api python -m fleetforge.deploycheck && docker compose exec -T fleetforge-api python -m fleetforge.broker selftest'

# Cheap syntax gate for both compose files (dev shape and production shape).
stack-check:
    docker compose config -q
    docker compose -f docker-compose.yml config -q

# ── Host workflow (works without the full stack) ─────────────────────────────

# Start the dev Postgres (host port 5433) and wait for it to accept connections.
db-up:
    docker compose up -d postgres
    @until docker compose exec -T postgres pg_isready -U fleetforge >/dev/null 2>&1; do sleep 1; done

db-down:
    docker compose down

migrate:
    uv run alembic upgrade head

# Hash an admin password for ADMIN_PASSWORD_HASH (prompts twice, never echoes).
# Paste the printed SINGLE-QUOTED line into .env: compose eats the `$` segments
# of an unquoted argon2 PHC string, and the login then can never succeed.
# PYTHONPATH=src because the project is deliberately not installed as a package
# (see the Dockerfile header) — same reason pytest sets `pythonpath`.
admin-password:
    PYTHONPATH=src uv run python -m fleetforge.auth hash-password

# Mint an ARTIFACT_URL_SECRET (R1-be-3) — the HMAC key the PUBLIC download endpoint
# authorizes with. Paste it into .env; the stack refuses to start without one
# (`${ARTIFACT_URL_SECRET:?}`). Rotating it kills every link in flight, which is at
# most SIGNED_URL_TTL_S of staged deploys — they simply re-deploy.
artifact-secret:
    @uv run python -c 'import secrets; print(secrets.token_hex(32))'

# Generate or inspect ECDSA P-256 firmware signing keys, sign a .bin, or verify a
# detached `ecdsa-p256-sha256:<base64_der>` signature (R6-SEC-1, R6-SEC-2).
#     just signing-key keygen --out-dir secrets/signing
#     just signing-key sign path/to/firmware.bin --key secrets/signing/signing-key.pem
#     just signing-key verify path/to/firmware.bin "$SIG"
signing-key *args:
    @PYTHONPATH=src uv run python -m fleetforge.signing {{args}}

# Sign a public download URL for one artifact digest, by hand. stdout is the URL and
# nothing else, so `URL=$(just artifact-url $SHA)` works; the secret is never printed.
# Reads ARTIFACT_URL_SECRET and PUBLIC_BASE_URL from .env — the HOST values, so the
# URL points at the published port, not at `api:8000`.
#     just artifact-url $SHA                    # SIGNED_URL_TTL_S (30 min)
#     just artifact-url $SHA --ttl 1            # expires while you watch
#     just artifact-url $SHA --base-url http://10.0.2.2:8080   # for a QEMU guest
artifact-url sha256 *args:
    @PYTHONPATH=src uv run python -m fleetforge.artifact_urls mint {{sha256}} {{args}}

# MinIO on its own. `just up` starts it too; this is the short path for the
# object-store tests and `just storage-check`, which need nothing else running.
minio-up:
    docker compose up -d minio minio-init
    @until curl -fsS http://localhost:${FF_MINIO_PORT:-9000}/minio/health/live >/dev/null 2>&1; do sleep 1; done

# Round-trip the configured object store: put / get / signed_url / delete.
# PYTHONPATH=src for the same reason as `admin-password` — the project is
# deliberately not installed as a package. Prints the bucket, never a credential.
#     just storage-check                       # the backend the environment selects
#     just storage-check --backend gcs         # force one
#     just storage-check --ttl 5 --keep        # a short-lived URL, object left behind
storage-check *args:
    PYTHONPATH=src uv run python -m fleetforge.storage selftest {{args}}

# ── Capacity (R0-infra-4) ────────────────────────────────────────────────────
#
# Is this box out of headroom? Reads /proc and cgroup v2 directly — no docker
# stats, no credentials, no project venv needed, so the SAME script runs here
# and on prod over ssh. Stdlib only, and it must stay that way (prod has
# python3 3.11 and nothing else).
#
#     just capacity-check                        # one sample, this box
#     just capacity-check --watch 900 --interval 30
#     just capacity-check-prod                   # 15 min window on prod
#
# MEASURE IN THE PRODUCTION SHAPE (`just up-prod`). `just up` runs the Vite dev
# server in the frontend container and reads ~48 M against a 64 M limit; prod
# runs nginx and reads ~6 M.
capacity-check *args:
    uv run python scripts/capacity_snapshot.py {{args}}

# Same script, piped to prod — there is no checkout there.
capacity-check-prod *args:
    ssh prod 'python3 - --watch 900 --interval 30 {{args}}' < scripts/capacity_snapshot.py

# ── Update flow end to end (R2b-test-3) ──────────────────────────────────────
#
# Flow 2 (upload, pre-check, deploy to confirmed, deploy to rolled back) played through
# the real dashboard in a real Chromium against the dev stack (`just up`), with simulated
# boards, plus the adoption of a detected partition profile (R3-fe-1). Prints PASS/FAIL per
# scenario, `N/7 pass`, and the good, broken and adopted cmd_ids. Evidence:
# /tmp/ff-r2b-test-3/ (a .txt and a .png per scenario (element shots), the simulator logs, run.json).
# Leaves three simulated boards, five labels and one adopted partition profile per run in the
# dev DB; deletes nothing (except its own pending profile when the adopt scenario fails).
# `E2E_BREAK=<scenario id> just update-e2e` flips one expectation: the run must then FAIL.
# The admin password comes from $FF_ADMIN_PASSWORD or the repo-root .env, never argv.
#
#     just update-e2e
#     just update-e2e http://localhost:8088 /tmp/somewhere-else
#
# Play Flow 2 against the dev stack with simulated boards (exit 0 = all seven scenarios pass).
update-e2e *args:
    cd frontend && node scripts/update-flow-e2e.mjs {{args}}

# ── Fleet health end to end (R4-fe-1) ────────────────────────────────────────
#
# The fleet table's Health cell in a real Chromium against the dev stack (`just up`), with
# two simulated boards: one that announces `reset_reason: panic` and records a metric every
# 2 s, and a poweron control. Scenarios: panic-badge, health-fields, live-metric (the metric
# rises with no reload), traps. Prints PASS/FAIL per scenario and `N/4 pass`. Evidence:
# /tmp/ff-r4-fe-1/ (a .txt and a row .png per scenario, the simulator logs, run.json).
# Leaves two simulated boards per run in the dev DB; deletes nothing.
# `E2E_BREAK=<scenario id> just health-e2e` flips one expectation: the run must then FAIL.
# Exit 0 all pass, 1 a scenario failed, 2 setup failed. The admin password comes from
# $FF_ADMIN_PASSWORD or the repo-root .env, never argv.
#
#     just health-e2e
#     just health-e2e http://localhost:8088 /tmp/somewhere-else
#
# Play the Health cell against the dev stack with simulated boards (exit 0 = all four pass).
health-e2e *args:
    cd frontend && node scripts/fleet-health-e2e.mjs {{args}}

# ── Device log end to end (R4-fe-2) ──────────────────────────────────────────
#
# The per-device log tail in a real Chromium against the dev stack (`just up`), with two
# simulated boards. Nothing on a device sends `up/log` yet (R4-fw-3), so `up/log` batches
# are published AS the talker board, with its own broker credential, which a python child
# reads from .sim/ (never argv, never printed), through the real broker, ingestor and DB.
# Scenarios: tail-order, levels, untrusted-text, live-line (a new batch shows within 5 s
# with no reload), gap-marker, switch-board, api-agrees, traps. Prints PASS/FAIL per
# scenario and `N/8 pass`. Evidence: /tmp/ff-r4-fe-2/ (a .txt and a section .png per
# scenario, the simulator logs, run.json). Leaves two simulated boards per run and the
# talker's log lines in the dev DB; deletes nothing.
# `E2E_BREAK=<scenario id> just log-e2e` flips one expectation: the run must then FAIL.
# Exit 0 all pass, 1 a scenario failed, 2 setup failed. The admin password comes from
# $FF_ADMIN_PASSWORD or the repo-root .env, never argv; the broker is 127.0.0.1:$FF_MQTT_PORT.
#
#     just log-e2e
#     just log-e2e http://localhost:8088 /tmp/somewhere-else
#
# Play the device log tail against the dev stack with simulated boards (exit 0 = all eight pass).
log-e2e *args:
    cd frontend && node scripts/device-log-e2e.mjs {{args}}

# ── Command controls end to end (R5-fe-1) ────────────────────────────────────
#
# The self-test result, the safe-window wording and the Apply / Cancel update / Reboot
# controls in a real Chromium against the dev stack (`just up`), with three simulated boards:
# V (ota apply cancel rollback reboot selftest, fails the self-test of a `-stfail` image), H
# (the same with --safe-window hold) and L (legacy, `ota` only). Scenarios: selftest-passed,
# selftest-failed, apply, cancel, apply-waits, auto-hold, reboot, refused-and-legacy, traps.
# Prints PASS/FAIL per scenario, `N/9 pass`, the cmd_ids and the command ids. Evidence:
# /tmp/ff-r5-fe-1/ (a .txt and an element .png per scenario, the simulator logs, run.json).
# Leaves three simulated boards and seven labels per run in the dev DB; deletes nothing.
# `E2E_BREAK=<scenario id> just commands-e2e` flips one expectation: the run must then FAIL.
# Exit 0 all pass, 1 a scenario failed, 2 setup failed. The admin password comes from
# $FF_ADMIN_PASSWORD or the repo-root .env, never argv.
#
#     just commands-e2e
#     just commands-e2e http://localhost:8088 /tmp/somewhere-else
#
# Play the R5 command controls against the dev stack with simulated boards (exit 0 = all nine pass).
commands-e2e *args:
    cd frontend && node scripts/commands-e2e.mjs {{args}}

# ── Self-test rollback and the safe window, simulated (R5-test-1) ────────────
#
# No browser, no QEMU: two simulated boards through the real api, broker, ingestor and DB.
# V (ota apply cancel rollback reboot selftest, fails the self-test of a `-stfail` image) and
# W (the same with --safe-window file:<out>/W.safe: safe while the file exists, so the script
# opens the window by creating it). Scenarios: selftest-passed, selftest-failed, apply-now,
# apply-waits (deferred, 15 s parked, then confirmed within 20 s of the window opening, steps
# in order, the answer still deferred), cancel-waiting, auto-waits, traps. Prints PASS/FAIL per
# scenario and `N/7 pass`. Evidence: /tmp/ff-r5-test-1/ (run.json, the simulator logs). Leaves
# two simulated boards and seven labels per run in the dev DB; deletes nothing.
# `E2E_BREAK=<scenario id> just selftest-window-e2e` flips one expectation: the run must then
# FAIL. Exit 0 all pass, 1 a scenario failed, 2 setup failed. The admin password comes from
# $FF_ADMIN_PASSWORD or the repo-root .env, never argv. Plain python3: the script is stdlib-only.
#
#     just selftest-window-e2e
#     just selftest-window-e2e http://localhost:8088 /tmp/somewhere-else
#
# Play the failing self-test and the safe-window apply with simulated boards (exit 0 = all seven pass).
selftest-window-e2e *args:
    python3 -u scripts/selftest_window_e2e.py {{ args }}

# ── Simulated boards (R0-test-1) ─────────────────────────────────────────────
#
# A fake ESP32 that enrolls, connects, announces, holds presence and heartbeats,
# so R0-be-2/3/4/5 and the dashboard can be exercised before R0-fw-1 exists.
# Needs the stack up (`just up`). PYTHONPATH=src for the same reason as
# `admin-password` — the project is deliberately not installed as a package.
#
# THE FIRST RUN NEEDS AN ENROLLMENT TOKEN and burns it; every later run reuses
# the credential in `.sim/` (gitignored, 0600) and enrolls nothing. That file is
# the ONLY copy of the board's `mqtt_password`: `POST /v1/enroll` returns it once
# and it exists nowhere else — not in Postgres, not in a log, not in dynsec.
# Delete one and that board needs a fresh token (`--forget` does it deliberately).
#
#     TOKEN=$(curl -sS -X POST localhost:8080/v1/enrollment-tokens \
#             -H "Authorization: Bearer $FFA" -H 'content-type: application/json' \
#             -d '{}' | jq -r .token)
#     just sim --token "$TOKEN" --name blinker --heartbeat-interval 5
#     just sim --name blinker --duration 30          # reuses .sim/, no token needed
#     just sim --name blinker --crash-after 15       # ungraceful: the broker's LWT fires
#     just sim --token "$TOKEN" --name sleeper --power-class sleepy --wake-interval 20
sim *args:
    PYTHONPATH=src uv run python -m fleetforge.simulator run {{args}}

# N boards at once, issuing their own single-use tokens (so needs the admin
# PASSWORD — --admin-password or $FF_ADMIN_PASSWORD — never the hash). Prints
# token ids, never token plaintexts. Names are sim-01, sim-02, …
#     just sim-fleet 5 --heartbeat-interval 5 --duration 120
sim-fleet count='3' *args='':
    PYTHONPATH=src uv run python -m fleetforge.simulator fleet --count {{count}} {{args}}

# `agent/tools/` is linted too: those two scripts decide whether a firmware bundle is
# flashable, and they run inside the ESP-IDF container where nothing else checks them.
# They import stdlib only, on purpose — the IDF image has no uv and no project venv.
# `scripts/` is also linted: capacity_snapshot.py is piped to prod over ssh and must
# run with Python 3.11+ stdlib only, no project dependencies.
lint:
    uv run --no-sync ruff check --no-cache src/ tests/ alembic/ agent/tools/ scripts/ linux_agent/ edge_relay/ examples/agent_ui/
    uv run --no-sync ruff format --check src/ tests/ alembic/ agent/tools/ scripts/ linux_agent/ edge_relay/ examples/agent_ui/

typecheck:
    uv run --no-sync mypy --config-file pyproject.toml src/ tests/ alembic/ agent/tools/ scripts/ linux_agent/ edge_relay/
    MYPYPATH=src uv run --no-sync mypy --config-file pyproject.toml --explicit-package-bases examples/agent_ui/

# Unified local & CI gate (`scripts/ci_gate.sh`; fails unless PostgreSQL is reachable).
test:
    bash scripts/ci_gate.sh

# The frontend's own type check + production build.
frontend-build:
    cd frontend && npm ci && npm run build

# The frontend's own test suite. SEPARATE from `frontend-build` because the vitest
# config lives in frontend/vitest.config.ts, which the frontend container never reads
# (see that file's header) — so `npm run build` cannot and must not run it.
frontend-test:
    cd frontend && npm ci && npm test

# ── Release: app images to Artifact Registry (R0-infra-5) ────────────────────
#
# TWO images, not three. `fleetforge` runs both the api and the ingestor — they
# are the same code with a different command, exactly as docker-compose.yml
# builds them from one `fleetforge:dev`. Splitting them would mean two builds of
# identical layers and two chances for the pair to drift.
#
# The firmware pipeline is a different thing entirely — see R0-infra-2.
#
#     just build                  # build, verify, push both images
#     just build-images           # build only, nothing leaves the machine
#
# `latest_tag` follows the estate convention (content/justfile): the newest git
# tag, or `latest` when there are none yet. Cut a tag before releasing if you
# want the deploy log to say something more useful than `latest`.

registry := env_var_or_default("REGISTRY", "us-central1-docker.pkg.dev/sites-470716/containers")
latest_tag := `git describe --tags --abbrev=0 2>/dev/null || echo "latest"`

# Build, verify and push both app images. Runs the T1 gate first — a broken
# build must not reach the registry, because prod pulls by tag.
#
# NO agent/dist gate here any more (S0-infra-6): the image ships no firmware at
# all, so an empty `agent/dist` cannot make a bad app image. The freshness gate
# moved to where the staleness actually escapes — `just agent-publish`, which is
# now the only way a bundle reaches a flasher (S0-infra-2's v0.3.0 incident).
#
# It WARNS, and never fails, when prod's agent index lags agent/version.txt
# (S0-infra-10): publish bundles BEFORE deploying, and `build` runs before deploy.
build: test frontend-build frontend-test _build-images _verify-images _push-images
    @echo ""
    @echo "✓ {{ registry }}/fleetforge:{{ latest_tag }}"
    @echo "✓ {{ registry }}/fleetforge-frontend:{{ latest_tag }}"
    -just agent-check-prod --warn-only

# Both images carry the commit and build time they were made from, which is what
# `/v1/healthz` and the dashboard footer report. Without these a deployed image can
# only say "0.4.0", and two different builds of 0.4.0 are indistinguishable from the
# outside — the state that had us reflashing a board to fix a publish that never
# reached prod's store.
_build-images:
    @echo "Building images for tag: {{ latest_tag }}"
    DOCKER_BUILDKIT=1 docker build \
        --target=production \
        --build-arg SOURCE_COMMIT=$(git rev-parse HEAD) \
        --build-arg BUILT_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ) \
        -t {{ registry }}/fleetforge:{{ latest_tag }} \
        -t {{ registry }}/fleetforge:latest \
        -f Dockerfile .
    DOCKER_BUILDKIT=1 docker build \
        --target=production \
        --build-arg SOURCE_COMMIT=$(git rev-parse HEAD) \
        --build-arg BUILT_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ) \
        -t {{ registry }}/fleetforge-frontend:{{ latest_tag }} \
        -t {{ registry }}/fleetforge-frontend:latest \
        frontend

# Prove each image is more than a successful `docker build` before pushing it.
#
# NOT `nginx -t` for the frontend: nginx resolves `proxy_pass http://api:8000`
# at CONFIG LOAD, so the syntax check fails with "host not found in upstream"
# on any machine without an api — including this one. That is real behaviour,
# not a test artefact (it is why the frontend image cannot run alone in prod),
# but it makes `nginx -t` useless as a standalone gate. Check the payload the
# builder stage was supposed to produce instead.
_verify-images:
    @echo ""
    @echo "Verifying images..."
    docker run --rm {{ registry }}/fleetforge:{{ latest_tag }} \
        python -c "from fleetforge.api.main import create_app; create_app(); print('  api image OK')"
    docker run --rm --entrypoint sh {{ registry }}/fleetforge-frontend:{{ latest_tag }} \
        -c 'test -s /usr/share/nginx/html/index.html && ls /usr/share/nginx/html/assets/*.js >/dev/null && echo "  frontend image OK"'

_push-images:
    @echo ""
    @echo "Pushing images..."
    docker push {{ registry }}/fleetforge:{{ latest_tag }}
    docker push {{ registry }}/fleetforge:latest
    docker push {{ registry }}/fleetforge-frontend:{{ latest_tag }}
    docker push {{ registry }}/fleetforge-frontend:latest

# ── Agent firmware: per-target bundles to Artifact Registry (R0-infra-2) ─────
#
# OFF-BOX ONLY. Never run any of this on `prod`: design/production.md → *Capacity*
# — the production VM cannot hold a ~9 GB ESP-IDF image, and building there would
# take the fleet's broker down with it. This is the FIRMWARE pipeline; `just build`
# above is the APP IMAGE pipeline (R0-infra-5). They ship different artifacts.
#
# DISK IS THE #1 FAILURE MODE on this box. `espressif/idf:v5.5.5` unpacks to ~8.9 GB
# and the pull needs headroom on top of that; a pull that runs out of space fails
# with "failed to register layer: no space left on device" after ten minutes.
# Reclaim with exactly these, in this order, and check before pulling:
#
#     docker builder prune -af      # build cache only
#     docker container prune -f     # stopped containers
#     docker image prune -f         # dangling only
#     df -h /                       # want >= 12 G before the first pull
#
# NEVER `docker image prune -a`, `docker system prune -a` or `docker volume prune`
# here: this box hosts other projects' images and 31 volumes, and deleting them is
# not this repo's call.
#
# THE IDF PIN IS A DIGEST and the tag beside it is documentation. Bumping it changes
# firmware behaviour on every board flashed afterwards, so it is a DECISIONS.md
# entry, not a version bump — docs/runbooks/agent-build.md.
#
#     just agent-build esp32        # bundle -> agent/dist/esp32/
#     just agent-build-all          # every target in `agent_targets`
#     just agent-verify esp32       # decode the built table, re-hash every part
#     just agent-push esp32         # same build, pushed as an OCI image

agent_targets := "esp32 esp32s3 esp32c3 esp32c6 esp32h2"
idf_image := "espressif/idf:v5.5.5@sha256:a9231d0697ab8f7517cc072e93b7c83e04907bfbfba80b6440d7dbbf90665cf2"

# sha256 of `qemu-system-xtensa` INSIDE the pinned image (esp_develop_9.2.2_20260417).
#
# The image pin above is not enough on its own: **Docker verifies a digest on `pull`,
# not on `run`**, so a locally damaged or replaced layer is used silently and the pin
# reads as a guarantee it does not give. The emulator is the one file in that image
# whose behaviour decides whether a boot means anything, so it is hashed before every
# run — see docs/runbooks/agent-qemu.md -> *What we know about the boot-loop panic*.
# Bump this only alongside `idf_image`, and record both in DECISIONS.md.
qemu_sha256 := "50813d894756c1448b8742e1d8db21e3cce0f4e85b56fe53e36760b941cb7f17"

# Build one target into agent/dist/<target>/ (bootloader, partition table, otadata,
# app, the resolved sdkconfig and manifest.json with byte offsets + sha256s).
#
# `--output type=local` rather than a bind-mounted `docker run`: BuildKit writes the
# result as the invoking user, and nothing root-owned lands in the repo.
agent-build target="esp32" production="0" primary_pubkey="" secondary_pubkey="":
    #!/usr/bin/env bash
    set -euo pipefail
    echo "Building agent firmware for {{ target }} (this takes a few minutes)…"
    mkdir -p agent/dist/{{ target }}
    KEY_ARGS=()
    if [[ -n "{{ primary_pubkey }}" || -n "{{ secondary_pubkey }}" ]]; then
        if [[ -z "{{ primary_pubkey }}" || -z "{{ secondary_pubkey }}" ]]; then
            echo "error: pass both primary_pubkey and secondary_pubkey PEM files" >&2
            exit 2
        fi
        KEY_ARGS+=(--build-arg "FF_OTA_SIGNING_PUBKEY_PRIMARY_PEM=$(cat "{{ primary_pubkey }}")")
        KEY_ARGS+=(--build-arg "FF_OTA_SIGNING_PUBKEY_SECONDARY_PEM=$(cat "{{ secondary_pubkey }}")")
    fi
    DOCKER_BUILDKIT=1 docker build \
        --target export \
        --output type=local,dest=agent/dist/{{ target }} \
        --build-arg IDF_IMAGE={{ idf_image }} \
        --build-arg IDF_TARGET={{ target }} \
        --build-arg FF_OTA_PRODUCTION_BUILD={{ production }} \
        --build-arg SOURCE_COMMIT="$(git rev-parse HEAD)" \
        "${KEY_ARGS[@]}" \
        agent
    just agent-verify {{ target }} {{ if production == "1" { "--production" } else { "" } }}

agent-build-all:
    #!/usr/bin/env bash
    set -euo pipefail
    for target in {{ agent_targets }}; do
        just agent-build "$target"
        # Each target leaves 150–300 MB of BuildKit cache behind; on this box that
        # is the difference between four targets and two.
        docker builder prune -f >/dev/null
    done

# Prove a bundle is what its manifest says: every part re-hashed, the partition
# table decoded from the BINARY (not read off the CSV), the bootloader posture
# greped out of the RESOLVED config. This is the T2 gate for a firmware build.
agent-verify target="esp32" flags="":
    python3 agent/tools/verify_bundle.py {{ flags }} agent/dist/{{ target }}
    # The table the bootloader will actually read, decoded from the BINARY by IDF's
    # own tool — not read off partitions.csv, which is the input, not the artifact.
    docker run --rm -v "$PWD/agent/dist/{{ target }}:/d:ro" --entrypoint bash {{ idf_image }} -c \
        '. $IDF_PATH/export.sh >/dev/null 2>&1 && python $IDF_PATH/components/partition_table/gen_esp32part.py /d/partition-table.bin'
    @echo "BUNDLE OK: {{ target }}"

# Opt-in Hardware Secure Boot v2 build for newly flashed boards only (`ab-4m-sb2-v1`).
# One-way irreversible eFuse burn; requires external signing before flashing.
agent-build-secureboot target="esp32" primary_pubkey="" secondary_pubkey="":
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ -z "{{ primary_pubkey }}" || -z "{{ secondary_pubkey }}" ]]; then
        echo "error: Secure Boot v2 requires production primary_pubkey and secondary_pubkey PEM files" >&2
        exit 2
    fi
    out_dir="agent/dist/{{ target }}.ab-4m-sb2-v1"
    mkdir -p "$out_dir"
    DOCKER_BUILDKIT=1 docker build \
        --target export \
        --output type=local,dest="$out_dir" \
        --build-arg IDF_IMAGE={{ idf_image }} \
        --build-arg IDF_TARGET={{ target }} \
        --build-arg FF_SECURE_BOOT_V2=1 \
        --build-arg FF_OTA_PRODUCTION_BUILD=1 \
        --build-arg "FF_OTA_SIGNING_PUBKEY_PRIMARY_PEM=$(cat "{{ primary_pubkey }}")" \
        --build-arg "FF_OTA_SIGNING_PUBKEY_SECONDARY_PEM=$(cat "{{ secondary_pubkey }}")" \
        --build-arg SOURCE_COMMIT="$(git rev-parse HEAD)" \
        agent
    just agent-verify-secureboot {{ target }}

agent-verify-secureboot target="esp32":
    python3 agent/tools/verify_bundle.py --allow-secure-boot-v2 "agent/dist/{{ target }}.ab-4m-sb2-v1"
    docker run --rm -v "$PWD/agent/dist/{{ target }}.ab-4m-sb2-v1:/d:ro" --entrypoint bash {{ idf_image }} -c \
        '. $IDF_PATH/export.sh >/dev/null 2>&1 && python $IDF_PATH/components/partition_table/gen_esp32part.py /d/partition-table.bin'
    @echo "SB2 BUNDLE OK: {{ target }}"

# Sign bootloader.bin + app.bin externally with espsecure.py v2 (keyfile outside repo).
agent-sign-secureboot *args:
    python3 agent/tools/sign_secureboot.py {{ args }}

# Every bundle in `agent_targets` must exist and must have been built from a commit
# that already contains the newest change to the agent sources (S0-infra-2). v0.3.0
# shipped three bundles predating the S0-fw-1 stage reporter and nothing said so.
# Provenance, not mtime, and not hashes — a rebuild of the same commit is not
# byte-identical (docs/runbooks/agent-build.md -> Reproducibility).
#
# Since S0-infra-6 the gate that matters runs inside `agent-publish`, on the one
# bundle being uploaded — publishing, not image-building, is what reaches a board.
# This recipe stays as the sweep over every target you intend to ship.
agent-check-fresh:
    #!/usr/bin/env bash
    set -euo pipefail
    dirs=(); for t in {{ agent_targets }}; do dirs+=("agent/dist/$t"); done
    python3 agent/tools/check_bundles_fresh.py "${dirs[@]}"

# ── Publishing bundles to the object store (S0-infra-6) ──────────────────────
#
# How a built bundle reaches a flasher. Nothing is baked into the app image, so
# THIS is the deploy step for firmware: parts go in content-addressed and
# immutable, the manifest goes in verbatim, and `agent/index.json` — the single
# mutable object — is re-pointed last. The API picks it up within
# AGENT_CATALOG_TTL_S (60s) with NOTHING restarted and no image rebuilt.
#
#     just agent-publish esp32          # dev stack's MinIO, from .env
#     just agent-list                   # what is current, and what can be rolled back to
#     just agent-rollback esp32 <digest>
#
# The freshness gate runs first, on this bundle: a stale bundle published is a
# stale bundle flashed, and unlike a bad image there is no rebuild in the way.
#
# TO PUBLISH TO PRODUCTION'S GCS FROM THIS BOX, set the GCS_* variables AND point
# CLOUDSDK_CONFIG at an EMPTY directory: the gcloud ADC *file* here is a user principal
# with no tokenCreator binding on fleetforge-artifacts, while an empty config dir makes
# google-auth fall through to the metadata server, which answers with
# `devserver@btvaroska` — the identity that IS granted it (DECISIONS.md 2026-09-15):
#
#     mkdir -p /tmp/no-gcloud-adc
#     CLOUDSDK_CONFIG=/tmp/no-gcloud-adc OBJECT_STORE_BACKEND=gcs GCS_BUCKET=btvaroska \
#       GCS_PREFIX=fleetforge/ \
#       GCS_IMPERSONATE_SERVICE_ACCOUNT=fleetforge-artifacts@btvaroska.iam.gserviceaccount.com \
#       just agent-publish esp32
#
# NEVER run `just agent-build*` against prod — bundles are built here and published
# there; prod has no toolchain and no checkout.
agent-publish target="esp32":
    python3 agent/tools/check_bundles_fresh.py agent/dist/{{ target }}
    PYTHONPATH=src uv run python -m fleetforge.firmware publish agent/dist/{{ target }}

# Every target in `agent_targets`, in one index write per bundle. Not atomic across
# targets: a failure part-way leaves the earlier targets published, which is the
# correct outcome — each (target, layout) is independent.
agent-publish-all:
    #!/usr/bin/env bash
    set -euo pipefail
    dirs=(); for t in {{ agent_targets }}; do dirs+=("agent/dist/$t"); done
    python3 agent/tools/check_bundles_fresh.py "${dirs[@]}"
    PYTHONPATH=src uv run python -m fleetforge.firmware publish "${dirs[@]}"

# What the flasher would serve right now, straight from the index — the answer to
# "is prod actually running the bundle I think it is?".
agent-list:
    PYTHONPATH=src uv run python -m fleetforge.firmware list

# Does the store serve the agent this checkout builds? Compares every target in
# `agent_targets` against agent/version.txt (S0-infra-10: prod served 0.3.2/0.2.0 for
# eleven days while the repo moved to 0.4.5, and nothing said so). Read-only.
agent-check-published *args:
    PYTHONPATH=src uv run python -m fleetforge.firmware check-version --expect "$(tr -d '[:space:]' < agent/version.txt)" {{ args }} {{ agent_targets }}

# The same check against PRODUCTION's GCS index, from this box. Read-only: it never
# writes, so the prod env is baked in here. There is deliberately NO agent-publish-prod
# recipe; publishing to prod stays a typed command (artifact-storage.md).
agent-check-prod *args:
    mkdir -p /tmp/no-gcloud-adc
    CLOUDSDK_CONFIG=/tmp/no-gcloud-adc OBJECT_STORE_BACKEND=gcs GCS_BUCKET=btvaroska \
      GCS_PREFIX=fleetforge/ \
      GCS_IMPERSONATE_SERVICE_ACCOUNT=fleetforge-artifacts@btvaroska.iam.gserviceaccount.com \
      just agent-check-published {{ args }}

# Re-point one target at a bundle that was published before. Nothing is uploaded and
# nothing is deleted: rollback is an index write, so it is as fast as it needs to be
# at 2am. Digests come from `just agent-list`.
agent-rollback target digest:
    PYTHONPATH=src uv run python -m fleetforge.firmware rollback {{ target }} --manifest {{ digest }}

# The pushable artifact: a FROM-scratch OCI image whose entire payload is the
# bundle. Kilobytes in the registry, and a digest to pin in provenance.
agent-image target="esp32":
    DOCKER_BUILDKIT=1 docker build \
        --target export \
        -t {{ registry }}/fleetforge-agent-{{ target }}:{{ latest_tag }} \
        -t {{ registry }}/fleetforge-agent-{{ target }}:latest \
        --build-arg IDF_IMAGE={{ idf_image }} \
        --build-arg IDF_TARGET={{ target }} \
        --build-arg SOURCE_COMMIT=$(git rev-parse HEAD) \
        agent

# NOT a compose service: never add fleetforge-agent-* to PULL_SERVICES or
# deploy.sh in `services` — `docker compose pull` fails as a unit
# (DECISIONS.md 2026-09-09, R0-infra-5).
agent-push target="esp32": (agent-image target)
    docker push {{ registry }}/fleetforge-agent-{{ target }}:{{ latest_tag }}
    docker push {{ registry }}/fleetforge-agent-{{ target }}:latest

# ─────────────────────────────────────────────────────────────────────────────
# Agent firmware in QEMU — a board with no board (R0-fw-1)
# ─────────────────────────────────────────────────────────────────────────────
#
#     just agent-qemu-smoke            # is the harness alive? no token, no stack, no board
#     just agent-cfg --api-base http://10.0.2.2:8080 --mqtt-uri mqtt://10.0.2.2:8883 \
#         --link ethernet --hb 10 --token "$FFE"
#     just agent-qemu esp32            # boot it; Ctrl-A x to quit
#     just agent-qemu esp32 --fresh    # rebuild the image = wipe NVS = forget the credential
#     just agent-qemu-clean            # delete .qemu/ — it holds a live credential
#
# `agent-qemu` works with or without a terminal. It used to pass `docker run -it`
# unconditionally, which meant it died with "cannot attach stdin to a TTY-enabled
# container" in every agent session, script and CI shell — i.e. it could not be run by
# the things that most need to run it, and they worked around it by hand-rolling an
# emulator invocation. S0-infra-1 is what that cost.
#
# Everything lands in `.qemu/` (0700, gitignored): the ff_cfg blob with a live
# single-use enrollment token, and a 4 MB flash image whose NVS holds the broker
# password the emulated board was issued. docs/runbooks/agent-qemu.md.

# Write .qemu/ff_cfg.bin — the 4 KB blob the flasher would write per board.
# Runs in the IDF image so it needs no host Python: the tool is stdlib-only and
# `.qemu` is bind-mounted, so the file lands here owned by the invoking user.
#
# `@` on the docker line is NOT cosmetic: `{{ args }}` carries `--token ffe_…`, and
# an echoed recipe line puts a live single-use token in the terminal scrollback (and
# in whatever CI captured it). The tool itself never prints the token back.
agent-cfg *args:
    @mkdir -p .qemu && chmod 700 .qemu
    @docker run --rm -u $(id -u):$(id -g) \
        -v "$PWD/.qemu:/q" -v "$PWD/agent/tools:/t:ro" \
        --entrypoint python3 {{ idf_image }} /t/ff_cfg.py --out /q/ff_cfg.bin {{ args }}

# The in-container program BOTH QEMU recipes run, defined exactly once.
#
# One definition is the point: if `agent-qemu-smoke` booted a machine assembled
# differently from `agent-qemu`, a green smoke run would prove nothing about the recipe
# it exists to guard. Everything that varies arrives as an environment variable
# ($TARGET, $FLASH, $QEMU_SHA256, $IDF_IMAGE_REF), so the argv itself cannot drift.
#
# It hashes the emulator before using it — see `qemu_sha256` above for why a digest pin
# is not sufficient — and prints the QEMU version, so every transcript carries the
# provenance of the thing that produced it.
#
# No single quotes anywhere below: this whole string is spliced into a `bash -c '…'`.
qemu_program := '''
    set -e
    . $IDF_PATH/export.sh >/dev/null 2>&1
    bin=$(command -v qemu-system-xtensa)
    got=$(sha256sum "$bin" | cut -d" " -f1)
    if [ "$got" != "$QEMU_SHA256" ]; then
        echo "the emulator is not the one this repo pins." >&2
        echo "  expected  $QEMU_SHA256" >&2
        echo "  got       $got" >&2
        echo "  binary    $bin" >&2
        echo "Docker verifies an image digest on PULL, not on RUN, so a damaged or" >&2
        echo "replaced local layer is used in silence. Re-pull the pinned image:" >&2
        echo "  docker rmi $IDF_IMAGE_REF && docker pull $IDF_IMAGE_REF" >&2
        exit 3
    fi
    qemu-system-xtensa --version | head -1
    test -f /q/efuse.bin || python3 /t/qemu_image.py efuse --target "$TARGET" --out /q/efuse.bin
    test -f "$FLASH" || python3 /t/qemu_image.py flash \
        --bundle /d --config "$FFCFG" --out "$FLASH"
    exec qemu-system-xtensa -M esp32 -m 4M \
        -drive file=$FLASH,if=mtd,format=raw \
        -drive file=/q/efuse.bin,if=none,format=raw,id=efuse \
        -global driver=nvram.esp32.efuse,property=drive,value=efuse \
        -global driver=timer.esp32.timg,property=wdt_disable,value=true \
        -nic user,model=open_eth -nographic -serial mon:stdio
'''

# Boot agent/dist/<target> in QEMU with that config.
#
# `--network host` is load-bearing: it is what makes slirp's 10.0.2.2 this dev box,
# so `--api-base http://10.0.2.2:8080` reaches `just up`. The flash image is created
# once and then WRITTEN BACK by QEMU — NVS, and therefore the enrolled credential,
# lives inside it between runs. Pass `--fresh` to rebuild it, which is the same thing
# as handing the board an eraser.
#
# `-it` is passed ONLY when stdin is a terminal. Unconditional `-it` is what made this
# recipe unrunnable from every non-interactive shell (see the section header).
#
# `--name ff-qemu-<target>` is not cosmetic, and neither is the refusal below it. Every
# emulated board has the same all-zero eFuse MAC, so a second one is not a second device
# — it is the SAME device_id enrolling, heartbeating and reporting stages over the top of
# the first (see the runbook's *Every emulated board is `000000000000`*). Two of them make
# every observation on the server ambiguous, and the fleet cannot tell you it is happening.
#
# The obvious cleanup — `docker ps --filter ancestor=espressif/idf:v5.5.5` — does NOT
# match these containers, because `idf_image` is digest-pinned and the ancestor filter
# compares the reference you typed. It exits 0 having killed nothing, so a stray board
# survives every attempt to stop it. A name is the thing that can actually be found.
# S0-fw-1 lost a set of results to exactly this.
agent-qemu target="esp32" fresh="":
    #!/usr/bin/env bash
    set -euo pipefail
    test -f "agent/dist/{{ target }}/manifest.json" || {
        echo "no bundle for {{ target }} — run: just agent-build {{ target }}"; exit 1; }
    test -f .qemu/ff_cfg.bin || {
        echo "no .qemu/ff_cfg.bin — run: just agent-cfg --api-base … --mqtt-uri … --token …"
        exit 1; }
    if [ -n "$(docker ps -q --filter name='^ff-qemu-{{ target }}$')" ]; then
        echo "a {{ target }} board is ALREADY RUNNING as container ff-qemu-{{ target }}."
        echo "Every emulated board claims device_id 000000000000, so a second one would"
        echo "report stages and heartbeats as the same device and make both runs unreadable."
        echo "Stop it first:  just agent-qemu-stop {{ target }}"
        exit 1
    fi
    case "{{ fresh }}" in
        "") ;;
        --fresh) rm -f ".qemu/flash-{{ target }}.bin" ;;
        *) echo "unknown argument '{{ fresh }}' (the only one is --fresh)"; exit 2 ;;
    esac
    tty_flag=()
    if [ -t 0 ]; then
        tty_flag=(-it)
        echo "QEMU: Ctrl-A x quits. NVS persists in .qemu/flash-{{ target }}.bin (--fresh wipes it)."
    else
        echo "QEMU: no terminal, so no Ctrl-A x — stop it with 'just agent-qemu-stop {{ target }}'."
    fi
    docker run --rm "${tty_flag[@]}" --name "ff-qemu-{{ target }}" \
        --network host -u $(id -u):$(id -g) \
        -e TARGET={{ target }} -e FLASH=/q/flash-{{ target }}.bin -e FFCFG=/q/ff_cfg.bin \
        -e QEMU_SHA256={{ qemu_sha256 }} -e IDF_IMAGE_REF={{ idf_image }} \
        -v "$PWD/.qemu:/q" -v "$PWD/agent/dist/{{ target }}:/d:ro" -v "$PWD/agent/tools:/t:ro" \
        --entrypoint bash {{ idf_image }} -c '{{ qemu_program }}'

# Unplug the emulated board. Killing the `just` process does NOT stop it — `docker run`
# without `-it` leaves the container running with the emulator inside, which is the other
# half of how S0-fw-1 ended up with six boards all claiming 000000000000.
#
# It is an ungraceful stop on purpose: that is what makes the broker publish the board's
# LWT, so `/v1/devices` flips `online: false` the way pulling power would.
agent-qemu-stop target="esp32":
    @docker kill "ff-qemu-{{ target }}" >/dev/null 2>&1 && echo "stopped ff-qemu-{{ target }}" \
        || echo "no ff-qemu-{{ target }} running"

# Write .qemu/ff_cfg.bin into an EXISTING flash image, leaving NVS alone — the emulator's
# equivalent of re-flashing a board's config in the field (S0-fw-4). `--fresh` is the
# opposite: it throws the board's memory away, credential and cached RF calibration alike,
# so it cannot be used to test the thing that matters here — that a board holding a live
# credential discards it when, and only when, the enrollment token in ff_cfg changes.
#
# The offset comes from the bundle manifest, never from a constant (agent/tools/qemu_image.py
# states the rule), and the alignment it needs is asserted rather than assumed: `dd` seeks in
# whole blocks, so an ff_cfg partition that did not start on a multiple of its own size would
# be written to the wrong address. 0x12000 / 0x1000 holds under `ab-4m-v1`.
agent-qemu-recfg target="esp32":
    #!/usr/bin/env bash
    set -euo pipefail
    img=".qemu/flash-{{ target }}.bin"
    test -f "$img" || {
        echo "no $img — boot it once with: just agent-qemu {{ target }}"; exit 1; }
    test -f .qemu/ff_cfg.bin || {
        echo "no .qemu/ff_cfg.bin — run: just agent-cfg --api-base … --mqtt-uri … --token …"
        exit 1; }
    if [ -n "$(docker ps -q --filter name='^ff-qemu-{{ target }}$')" ]; then
        echo "a {{ target }} board is RUNNING and QEMU writes this image back on exit,"
        echo "so anything written now would be overwritten. Stop it first:"
        echo "  just agent-qemu-stop {{ target }}"
        exit 1
    fi
    read -r off size < <(python3 -c "import json;m=json.load(open('agent/dist/{{ target }}/manifest.json'))['config_partition'];print(m['offset'], m['size'])")
    if [ $((off % size)) -ne 0 ]; then
        echo "ff_cfg is at $(printf 0x%x "$off"), not a multiple of its $size-byte size —"
        echo "dd cannot seek to it in whole blocks. Widen this recipe before using it."
        exit 1
    fi
    dd if=.qemu/ff_cfg.bin of="$img" bs="$size" seek=$((off / size)) count=1 \
        conv=notrunc status=none
    echo "wrote ff_cfg at $(printf 0x%x "$off") — NVS untouched"

# Decode the board's otadata, or tear one sector the way a power cut would (R2-test-1, F4).
#
#     just agent-qemu-otadata esp32                                   # decode (default)
#     just agent-qemu-otadata esp32 tear --sector newest --mode erased
#
# Exists because QEMU completes every SPI flash command atomically: a SIGKILL never leaves
# an otadata write half done, so the one cut that matters most cannot be produced live.
# A torn sector is a state power loss produces; forging any other state is not a test
# (docs/runbooks/rollback-test.md -> "Why it needs a special build"). Offsets come from the
# bundle manifest (agent/tools/otadata.py). Same refusal as agent-qemu-recfg, for the same
# reason: QEMU owns the image while it runs and writes it back on exit.
agent-qemu-otadata target="esp32" *args="decode":
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -n "$(docker ps -q --filter name='^ff-qemu-{{ target }}$')" ]; then
        echo "a {{ target }} board is RUNNING and QEMU owns its flash image — stop it first:"
        echo "  just agent-qemu-stop {{ target }}"
        exit 1
    fi
    python3 agent/tools/otadata.py --bundle agent/dist/{{ target }} \
        --image .qemu/flash-{{ target }}.bin {{ args }}

# Put a flaky link between the emulated board and the dev stack, on a schedule (R2-test-2).
#
#     just agent-qemu-flaky                                    # all-pass, all three ports
#     just agent-qemu-flaky "0=throttle:8192" 19000:127.0.0.1:9000
#     just agent-qemu-flaky "0=pass,5=blackhole" --repeat 30   # 5 s up, 25 s down, looping
#
# Arguments after the schedule shaped LPORT:HOST:RPORT are listens and replace the default
# three; everything else (e.g. `--repeat 30`) passes through to the tool.
#
# Proxies 18088 -> Traefik web (8088 here; FF_HTTP_PORT, 8080 on a default box), 18883 ->
# Traefik mqtt (8883) and 19000 -> MinIO (9000). ff_cfg and the api's FF_PUBLIC_BASE_URL /
# FF_S3_PUBLIC_ENDPOINT_URL must point at the 1xxxx ports (docs/runbooks/agent-qemu.md ->
# "Driving a flaky link"). Modes: pass, throttle:N, blackhole, reset (agent/tools/flaky_link.py).
# Slirp is the guest's TCP peer and ACKs whatever happens here, so an outage always looks
# like "the far end is alive but silent" to the board. Proven in QEMU.
# Flaky link proxy for QEMU runs (R2-test-2)
agent-qemu-flaky schedule="0=pass" *args="":
    #!/usr/bin/env bash
    set -euo pipefail
    listens=(); extra=()
    for a in {{ args }}; do
        case "$a" in
            *:*:*) listens+=(--listen "$a") ;;
            *) extra+=("$a") ;;
        esac
    done
    if [ ${#listens[@]} -eq 0 ]; then
        for l in 18088:127.0.0.1:8088 18883:127.0.0.1:8883 19000:127.0.0.1:9000; do
            listens+=(--listen "$l")
        done
    fi
    exec python3 -u agent/tools/flaky_link.py --schedule "{{ schedule }}" \
        "${listens[@]}" ${extra[@]+"${extra[@]}"}

# Is the harness alive? One command, no enrollment token, no running stack, no board.
#
# This exists because S0-infra-1 — "the emulator boot-loops" — cost a decoded backtrace
# and a blocked firmware task to investigate, and the answer was reachable in a minute.
# It boots the same machine `agent-qemu` does (see `qemu_program`) and asserts four
# things about the FIRST seconds, which is all a harness check can honestly claim.
# They are checked most-specific first, so the failure you read is a diagnosis:
#
#   1. it did not panic              — no `Guru Meditation` / `LoadProhibited` / `abort()`
#   2. it did not boot-loop          — exactly one ROM `rst:0x` banner
#   3. the app runs at all           — the `ff-agent` banner appears
#   4. it reads its config partition — `ff_cfg v1 loaded`
#
# It does NOT prove enrolment or MQTT: those need a token and `just up`, and belong to
# `agent-qemu` and the runbook transcript. A throwaway config pointing at a dead port
# and its own `flash-<target>-smoke.bin` keep it away from your real board state — it
# spends no token and never touches the NVS `agent-qemu` is accumulating.
agent-qemu-smoke target="esp32" deadline="120":
    #!/usr/bin/env bash
    set -euo pipefail
    test -f "agent/dist/{{ target }}/manifest.json" || {
        echo "no bundle for {{ target }} — run: just agent-build {{ target }}"; exit 1; }
    mkdir -p .qemu && chmod 700 .qemu
    # Tokenless and pointed at a closed port on purpose: the board must get as far as
    # reading its config, and no further for this check to mean what it says.
    test -f .qemu/ff_cfg-smoke.bin || docker run --rm -u $(id -u):$(id -g) \
        -v "$PWD/.qemu:/q" -v "$PWD/agent/tools:/t:ro" \
        --entrypoint python3 {{ idf_image }} /t/ff_cfg.py --out /q/ff_cfg-smoke.bin \
        --api-base http://127.0.0.1:1 --mqtt-uri mqtt://127.0.0.1:1 --link ethernet
    rm -f ".qemu/flash-{{ target }}-smoke.bin"
    log=$(mktemp)
    name="ff-qemu-smoke-$$"
    trap 'docker rm -f "$name" >/dev/null 2>&1 || true; rm -f "$log"' EXIT
    echo "smoke: booting {{ target }} (up to {{ deadline }}s)…"
    docker run --rm --name "$name" --network host -u $(id -u):$(id -g) \
        -e TARGET={{ target }} -e FLASH=/q/flash-{{ target }}-smoke.bin -e FFCFG=/q/ff_cfg-smoke.bin \
        -e QEMU_SHA256={{ qemu_sha256 }} -e IDF_IMAGE_REF={{ idf_image }} \
        -v "$PWD/.qemu:/q" -v "$PWD/agent/dist/{{ target }}:/d:ro" -v "$PWD/agent/tools:/t:ro" \
        --entrypoint bash {{ idf_image }} -c '{{ qemu_program }}' > "$log" 2>&1 &
    runner=$!
    # Stop as soon as the answer is knowable rather than burning the whole deadline:
    # wait for the config line, then hold LOOP_WINDOW seconds — long enough for a
    # panicking board to come round again and print a second ROM banner.
    LOOP_WINDOW=10
    for _ in $(seq 1 {{ deadline }}); do
        grep -q "ff-cfg: ff_cfg v1 loaded" "$log" 2>/dev/null && { sleep "$LOOP_WINDOW"; break; }
        kill -0 "$runner" 2>/dev/null || break   # the emulator died on its own
        sleep 1
    done
    docker rm -f "$name" >/dev/null 2>&1 || true
    wait "$runner" 2>/dev/null || true
    fail() { echo; echo "SMOKE FAILED: $1"; echo "--- last 40 lines ---"; tail -40 "$log"; exit 1; }
    # Ordered most-specific first: "it reset 6 times" is a diagnosis, "no banner" is
    # only a symptom, and a looping board satisfies both.
    grep -Eqi "Guru Meditation|LoadProhibited|StoreProhibited|abort\(\) was called" "$log" \
        && fail "the app panicked during boot" || true
    boots=$(grep -c "rst:0x" "$log" || true)
    [ "$boots" -le 1 ] \
        || fail "the board reset $boots times — this is the boot loop S0-infra-1 described"
    grep -q "ff-agent: fleetforge agent" "$log" \
        || fail "the app never reached app_main — no ff-agent banner in {{ deadline }}s"
    grep -q "ff-cfg: ff_cfg v1 loaded" "$log" \
        || fail "the app booted but never read its ff_cfg partition"
    grep -m1 "QEMU emulator version" "$log"
    grep -m1 "ff-agent: fleetforge agent" "$log"
    grep -m1 "ff-cfg: ff_cfg v1 loaded" "$log"
    echo "HARNESS OK: {{ target }} boots, reads its config, and does not loop."

# Delete the QEMU working directory. It holds a LIVE enrollment token (ff_cfg.bin)
# and, inside the flash image's NVS, the broker password that board was issued —
# so this is a credential deletion, not a cache clean.
agent-qemu-clean:
    rm -rf .qemu

# ─────────────────────────────────────────────────────────────────────────────
# The Arduino library (R3-fw-3) — the same component, built by PlatformIO
# ─────────────────────────────────────────────────────────────────────────────
#
#     just lib-build esp32             # compile the Basic example (also: esp32s3)
#     just lib-bundle esp32-qemu       # the QEMU build of it, as a bundle qemu_image.py takes
#     just lib-qemu                    # boot that bundle; same .qemu/ff_cfg.bin as agent-qemu
#     just lib-qemu --fresh            # new flash image = wipe NVS = forget the credential
#     just agent-qemu-stop esp32       # stops it too: it is the same ff-qemu-esp32 board
#     just lib-quickstart              # play the worked example's README quickstart (R3-fw-4)
#     just lib-arduino-package         # the Arduino IDE package: dist/arduino/ (R3-fw-8)
#     just lib-arduino-check           # prove it: zip install + compile on core 3.3.12
#
# Toolchain: pioarduino 55.03.312-1 (Arduino core 3.3.12 on ESP-IDF v5.5.5), pinned in
# both platformio.ini files; it needs PlatformIO Core >= 6.2.0. docs/runbooks/agent-qemu.md
# -> *The library example in QEMU*.

# Compile agent/components/fleetforge/examples/Basic — exactly the folder a maker copies.
lib-build env="esp32":
    pio run -d agent/components/fleetforge/examples/Basic -e {{ env }}

# The QEMU build (lib-qemu/: env:esp32 plus the OpenCores NIC driver), bundled into
# lib-qemu/.pio/bundle/<env>/ — never agent/dist/, which holds agent bundles only.
#
# Its own PLATFORMIO_CORE_DIR, on purpose: the NIC delta makes pioarduino rebuild the
# Arduino libraries INTO the package directory, and a shared one would then be deleted and
# re-downloaded every time `lib-build` and this recipe take turns. The first run here
# downloads the platform and rebuilds the libraries (~10 min); later runs take seconds.
lib-bundle env="esp32-qemu":
    #!/usr/bin/env bash
    set -euo pipefail
    [ "{{ env }}" = "esp32-qemu" ] || {
        echo "lib-qemu/ has one env, esp32-qemu (QEMU emulates only the esp32)"; exit 2; }
    export PLATFORMIO_CORE_DIR="${FF_LIB_QEMU_PIO_CORE:-$HOME/.platformio-fleetforge-qemu}"
    pio run -d lib-qemu -e {{ env }}
    # Twice, on purpose (R3-fw-4, found by `just lib-quickstart` on a clean tree). In a fresh
    # lib-qemu/ (no sdkconfig.defaults yet) the first run reinstalls the framework and does
    # the hybrid compile, and that changes the build's checksum under it: the NEXT pio
    # invocation wipes .pio/build/<env> and keeps only what it builds itself. If that next
    # one were `-t idedata`, the build dir would hold idedata.json and no bootloader.bin.
    # The second run is that rebuild (~30 s); on every later run it is an up-to-date no-op.
    pio run -d lib-qemu -e {{ env }}
    pio run -d lib-qemu -e {{ env }} -t idedata > /dev/null
    python3 agent/tools/lib_bundle.py --build-dir lib-qemu/.pio/build/{{ env }} \
        --out lib-qemu/.pio/bundle/{{ env }}

# Boot the library bundle in QEMU: `agent-qemu esp32` with three differences — `/d` is the
# library bundle, the flash image is `.qemu/flash-lib-esp32.bin` (an agent image's NVS and
# offsets belong to ab-4m-v1 and must never be mixed with ab-4m-arduino-v1), and nothing
# else. Same `qemu_program`, same `.qemu/ff_cfg.bin` (the blob is layout-independent; the
# offset comes from this bundle's manifest), same `-it`-only-on-a-tty rule. And the SAME
# container name, `ff-qemu-esp32`, with the same refusal: every emulated board is
# 000000000000, so an agent board and a library board at once are one device twice.
lib-qemu fresh="":
    #!/usr/bin/env bash
    set -euo pipefail
    bundle=lib-qemu/.pio/bundle/esp32-qemu
    test -f "$bundle/manifest.json" || {
        echo "no library bundle — run: just lib-bundle esp32-qemu"; exit 1; }
    test -f .qemu/ff_cfg.bin || {
        echo "no .qemu/ff_cfg.bin — run: just agent-cfg --api-base … --mqtt-uri … --token …"
        exit 1; }
    if [ -n "$(docker ps -q --filter name='^ff-qemu-esp32$')" ]; then
        echo "an esp32 board is ALREADY RUNNING as container ff-qemu-esp32 (agent or library)."
        echo "Every emulated board claims device_id 000000000000, so a second one would"
        echo "report stages and heartbeats as the same device and make both runs unreadable."
        echo "Stop it first:  just agent-qemu-stop esp32"
        exit 1
    fi
    case "{{ fresh }}" in
        "") ;;
        --fresh) rm -f .qemu/flash-lib-esp32.bin ;;
        *) echo "unknown argument '{{ fresh }}' (the only one is --fresh)"; exit 2 ;;
    esac
    tty_flag=()
    if [ -t 0 ]; then
        tty_flag=(-it)
        echo "QEMU: Ctrl-A x quits. NVS persists in .qemu/flash-lib-esp32.bin (--fresh wipes it)."
    else
        echo "QEMU: no terminal, so no Ctrl-A x — stop it with 'just agent-qemu-stop esp32'."
    fi
    docker run --rm "${tty_flag[@]}" --name ff-qemu-esp32 \
        --network host -u $(id -u):$(id -g) \
        -e TARGET=esp32 -e FLASH=/q/flash-lib-esp32.bin -e FFCFG=/q/ff_cfg.bin \
        -e QEMU_SHA256={{ qemu_sha256 }} -e IDF_IMAGE_REF={{ idf_image }} \
        -v "$PWD/.qemu:/q" -v "$PWD/$bundle:/d:ro" -v "$PWD/agent/tools:/t:ro" \
        --entrypoint bash {{ idf_image }} -c '{{ qemu_program }}'

# Play the worked example's README quickstart (R3-fw-4): the `# quickstart:` blocks of
# agent/components/fleetforge/examples/{Basic,basic_idf}/README.md, verbatim, in a clean temp
# copy of the tree. Arduino esp32/esp32s3 + build B, ESP-IDF esp32/esp32s3 in the pinned
# image; then (unless --build-only) the board steps in QEMU against `just up`: enroll,
# heartbeat, deploy build B, confirm, report the version, then a `-rbtest` build that must
# roll back (R3-test-1), the self-test fail/timeout builds (2d/2e, R5-fw-2) and phase 2f: the
# real `apply` verb into an unsafe window must wait for it (R5-test-1; --only-safe-window, dev
# only, runs 2a, 2b, 2f). About 55 minutes for the board half. The api must hand out 10.0.2.2
# origins for that half; the script says how if it does not. Plain python3, no venv: the
# script is stdlib-only. docs/runbooks/agent-qemu.md -> *The worked example, end to end*.
#
#     just lib-quickstart --build-only    # the compile half: no stack, no QEMU
#     just lib-quickstart --build-only --fresh-pio-core   # README blocks on an empty PlatformIO core
#     just lib-quickstart                 # everything (--keep leaves the temp tree)
lib-quickstart *args:
    python3 -u scripts/lib_quickstart.py {{ args }}

# The Arduino IDE package (R3-fw-8): dist/arduino/Fleetforge/ + Fleetforge-<v>.zip, generated
# from the component (flat src/, library.properties from library.json, examples/Basic with its
# partitions.csv). A build artifact, never checked in.
lib-arduino-package:
    python3 scripts/arduino_package.py --out dist/arduino

# Prove it: arduino-cli 1.5.1 + core esp32:esp32@3.3.12 in a scratch dir (/tmp/ff-arduino-ide),
# zip install, compile Basic for esp32 and esp32s3. ~8 GB download; deleted afterwards unless
# --keep-toolchain. --negative-control strips the LOG_LOCAL_LEVEL prelude and must FAIL.
lib-arduino-check *args:
    python3 -u scripts/arduino_ide_check.py {{ args }}

# Bundles only. The ESP-IDF image is deliberately kept — re-pulling is 2.4 GB.
agent-clean:
    find agent/dist -mindepth 1 -not -name .gitkeep -delete
    docker builder prune -f
