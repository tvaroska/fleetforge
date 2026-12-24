# FleetForge Agent Instructions (`AGENTS.md`)

## 1. Purpose & Overview

**FleetForge** is a self-hosted OTA firmware management and pre-flight simulation platform for embedded fleets (ESP32 first, scaling to Raspberry Pi, Thread 802.15.4 meshes, and FPGAs). Its core guarantee is **safe remote firmware updates**: pre-flight gates catch bad builds before they reach the fleet, and any board that receives a bad update automatically rolls itself back.

## 2. Architecture & Release Ladder (`R0–R11`)

FleetForge is built around **two thin waists** (MQTT control plane + HTTPS artifact plane):
1. **Device-Facing Waist (`stage → apply → confirm → rollback`):** Opaque versioned binary artifact contract where the server orchestrates waves and the device owns reboot timing (`awaiting_safe_window`), custom self-test confirmation (`ff_set_selftest`), and bootloader A/B rollback (`ab-4m-v1`).
2. **User-Facing Waist (`src/fleetforge/` + `frontend/`):** Headless FastAPI/PostgreSQL/MinIO/Mosquitto core (`api` + `ingestor` entrypoints) with multi-project RBAC, scoped `ffa_...` tokens, ECDSA P-256 firmware signing (`ecdsa-p256-sha256`), rotating encrypted device secrets, and OTLP telemetry export.

### Release Ladder
- **V1 (`R0–R6`, Complete):** Web Serial enrollment (`R0`), OTA deploy (`R1`), A/B auto-rollback (`R2`), embeddable ESP-IDF/PlatformIO/Arduino OTA library (`R3`), live health/faults/RTC crash log ring (`R4`), custom self-test & safe-window gating (`R5`), and ECDSA P-256 signing + resumable HTTP `Range` downloads (`R6`).
- **V2 (`R7–R11`, Source-to-Artifact & Simulation):** Artifact provenance API (`R7`), Git CI/CD push ingestion (`R8`), advisory QEMU/simulation gate (`R9`), server-side container build pipeline (`R10`), and staged cohort rollout policy (`R11`).
- **V3 (Robotic Swarm):** UGV edge-relay gateway + drone fleet hierarchy, airtime-aware scheduling, and delta OTA updates.

## 3. Key Documentation & Protected Paths

- **Overview & Dev Runbook:** [`README.md`](README.md) · [`docs/runbooks/dev-stack.md`](docs/runbooks/dev-stack.md)
- **Protected Paths & Flash-Time Immutables:** [`CRITICAL.md`](CRITICAL.md) (`spec/device-protocol.md`, `ab-4m-v1` partition tables, confirm-timer rollback posture, Mosquitto ACL/dynsec split, auth/RBAC, ECDSA signing)
- **Architecture & Wire Specs:** [`design/architecture.md`](design/architecture.md) · [`design/production.md`](design/production.md) · [`spec/prd.md`](spec/prd.md) · [`spec/device-protocol.md`](spec/device-protocol.md) · [`spec/flows.md`](spec/flows.md)
- **Roadmap & Decision Log:** [`docs/roadmap.md`](docs/roadmap.md) · [`docs/releases.md`](docs/releases.md) · [`DECISIONS.md`](DECISIONS.md)
- **Embeddable Firmware Component:** [`agent/components/fleetforge/README.md`](agent/components/fleetforge/README.md)
- **CI/CD & Public Starter Templates (`cloudbuild.yaml` vs `templates/esp-idf/`):**
  - The `fleetforge` repository is public (`github.com/tvaroska/fleetforge`) and keeps its root [`cloudbuild.yaml`](cloudbuild.yaml) (with zero root `.github/workflows/`) for its own container CI/CD pipeline.
  - [`templates/esp-idf/`](templates/esp-idf/AGENTS.md.tmpl) scaffolds standalone board firmware repositories via `fleetforge new` (`AGENTS.md.tmpl` strips `.tmpl` on render so the raw template never triggers host rule discovery): keep starter templates portable with local builds (`just build-idf`, `just build-docker`) and `.github/workflows/fleetforge.yml` (no `cloudbuild.yaml` inside `templates/`), and keep `templates/esp-idf/partitions.csv` and `templates/esp-idf/main/fleetforge_start.{c,h}` byte-identical to `agent/partitions.csv` and `agent/components/fleetforge/examples/basic_idf/main/fleetforge_start.{c,h}` (enforced by `tests/test_ci_cd.py`).

## 4. Verification Gate

Run `scripts/gate.sh` (or workspace runner `gate test fleetforge`; `scripts/ci_gate.sh` delegates directly to `scripts/gate.sh`) for the unified verification gate: offline `uv.lock` check, single Alembic head check, `ruff` over `src/ tests/ alembic/ agent/tools/ scripts/ linux_agent/ edge_relay/ examples/agent_ui/`, `mypy` over `src/ tests/ alembic/ agent/tools/ scripts/ linux_agent/ edge_relay/` plus a separate `MYPYPATH=src` `--explicit-package-bases` pass over `examples/agent_ui/` (always include `src/` or `MYPYPATH=src` and never share `/tmp/fleetforge-mypy-cache` with a partial `mypy` run lacking `src/`, which fails `import-untyped` without `py.typed` and poisons the cache), full `pytest -q -rs` with strict skip-allowlist enforcement, and frontend `tsc` + Vitest. Point `TEST_DATABASE_URL` at the shared `btvaroska` k3s CloudNativePG PostgreSQL 17 test environment (with a `createdb`-capable role) so database-backed tests run with **0 DB skips** — do not install local Postgres workarounds on hosts without Docker (`just db-up` on `localhost:5433` is only an optional Docker dev-box fallback). Without PostgreSQL, `pytest` fails fast once (`pytest.exit`); `FF_ALLOW_DB_SKIP=1` is a local-only escape hatch and is refused whenever `CI` is set.

### Test Marker Taxonomy (`pyproject.toml`)
- `smoke`: fast startup, health, and critical invariant sanity checks.
- `unit`: pure in-process unit tests with no external services.
- `port`: parameterized Port conformance suites (`tests/contracts/`) shared by test fakes (`MemoryObjectStore`, `FakeCommandPublisher`, `FakeDynsecSession`, `InMemoryRadioAdapter`) and real adapters (`S3ObjectStore`, `GcsObjectStore`, `MqttCommandPublisher`, `MqttDynsecSession`, `BleGattRadioAdapter`, `ZigbeeRadioAdapter`, `LoraRadioAdapter`).
- `integration`: tests requiring live infrastructure (PostgreSQL 17, MinIO, Mosquitto, Docker, QEMU).
- `e2e`: full-stack simulated OTA (`scripts/selftest_window_e2e.py`) and real-Chromium Playwright dashboard suites (`frontend/scripts/*-e2e.mjs`), executed automatically in `cloudbuild.yaml`.

## 5. E2E / Staging / Production -> Unit Escape Analysis

Every defect first caught by an E2E suite, k3s staging run, or live production check — after passing the offline gate — must complete this checklist before the fix is closed (recording the classification and regression test path in the commit message and the corresponding `docs/roadmap.md` finding note):
1. **Classify the root escape cause:** record exactly one primary cause — `missing_unit_case`, `fake_drift`, `env_parity`, or `migration_data`.
2. **Add a failing-first offline regression test:** write a unit test or `@pytest.mark.port` conformance test in `tests/` (or `tests/contracts/`) that fails against the unpatched code and passes with the fix, so the bug can never escape the offline gate again.
3. **Reconcile fakes with real Adapters:** when the escape involved `fake_drift`, update the test double (`MemoryObjectStore`, `FakeCommandPublisher`, `FakeDynsecSession`, or `fleetforge.simulator`) to enforce the same preconditions, error types, and side effects as the real adapter — never add `isinstance` branches in production code to work around a forgiving fake.
4. **Eliminate environment-parity blind spots:** when the escape involved `env_parity` (nginx limits, cookie flags, Mosquitto ACLs, non-root UID, or container image drift), align `cloudbuild.yaml` / `docker/Dockerfile.e2e` / `docker-compose.yml` with production and add a static or CI contract guard in `tests/test_ci_cd.py` or `tests/test_frontend_nginx.py`.
5. **Verify migration safety on populated data:** any schema or data bug (`migration_data`) must add a populated-rows upgrade/downgrade case in `tests/test_schema.py` against PostgreSQL 17.
