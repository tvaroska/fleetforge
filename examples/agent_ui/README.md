# Fleetforge Agent UI Reference Adapters (`UI-7`, `UI-8`)

Standalone outbound-only connectors for publishing MicroSurface v1 and A2UI `v0.8` JSONL payloads
to Fleetforge devices and draining device actions.

## Security Posture

- **Zero inbound cluster ingress:** adapters never bind sockets, start HTTP servers, or listen for webhooks.
- **Zero WebSocket (`wss://`) backchannels:** all communication uses outbound `HTTPS PUT` / `GET` / `POST`.
- **Strict TLS by default:** `https://` is enforced; `http://` is rejected unless `--allow-insecure-loopback` is passed for `localhost` / `127.0.0.1` / `::1`.
- **Least-privilege tokens:**
  - `ops_collector.py` uses a `read`-scoped `ffa_...` token to poll `/v1/devices`, `/v1/devices/kpis`, and `/v1/devices/{id}/telemetry` (`0` LLM tokens on steady polls), and a project-pinned `ui:write` `ffa_...` token to publish `ui_readonly=true` Ops boards.
  - `hermes_publisher.py` and `openclaw_publisher.py` use a project-pinned `ui:write` `ffa_...` token for `/surface`, `/surface/inbox`, and `/surface/inbox/ack`.
- **Inbox deduplication scope:** `drain_inbox` tracks seen `action_id` values in memory per process (bounded), so callers must keep downstream action handlers idempotent across adapter restarts before `/surface/inbox/ack` completes.

## Minting a Project-Pinned `ui:write` Token

Userless `ui:write` tokens must be pinned to a project (`POST /v1/auth/tokens`):

```bash
curl -fsS -X POST https://fleet.example.com/v1/auth/tokens \
  -H "Authorization: Bearer $FLEETFORGE_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"agent-ui-publisher","project":"default","scopes":["ui:write"]}'
```

## Server Prerequisites (`FF_SURFACES_ENABLED=true`)

- Enable the surface plane in the API service (`FF_SURFACES_ENABLED=true`).
- Size the API container memory budget strictly above `256 MiB` (`>= 384 MiB` recommended); see [surfaces.py](../../src/fleetforge/surfaces.py) and [architecture.md](../../design/architecture.md).

## Running the Adapters

### 1. Read-Only Ops Collector + Optional ADK Incident Bridge (`UI-7`)

```bash
export FLEETFORGE_READ_TOKEN="ffa_..."
export FLEETFORGE_WRITE_TOKEN="ffa_..."
uv run python -m examples.agent_ui.ops_collector \
  --base-url https://fleet.example.com \
  --device-id a4cf12b3de11 \
  --project default \
  --once
```

Pass `--adk-model <model-id>` (optional; requires `google-adk`) to generate plain-English incident cards strictly when an alert transitions into `OPENED`.

### 2. Hermes `v0.8` Publisher & Inbox Drain (`UI-8`)

```bash
export FLEETFORGE_UI_TOKEN="ffa_..."
uv run python -m examples.agent_ui.hermes_publisher \
  --base-url https://fleet.example.com \
  --device-id a4cf12b3de11 \
  --envelope-file briefing.json \
  --drain
```

### 3. OpenClaw `v0.8` JSONL Coalescing Adapter (`UI-8`)

```bash
export FLEETFORGE_UI_TOKEN="ffa_..."
uv run python -m examples.agent_ui.openclaw_publisher \
  --base-url https://fleet.example.com \
  --device-id a4cf12b3de11 \
  --jsonl-file stream.jsonl \
  --drain
```
