# Fleetforge Prometheus & Grafana Observability Bundle

This directory contains the reference Prometheus scrape configuration and Grafana dashboard for Fleetforge (`api` and `ingestor`). See [production.md](../../design/production.md) and [dev-stack.md](../../docs/runbooks/dev-stack.md) for deployment topology and environment setup.

## Endpoints & Auth

- **API (`api:8000`):** `GET /v1/metrics` and `GET /metrics` accept either:
  - `Authorization: Bearer <METRICS_BEARER_TOKEN>` for fleet-wide Prometheus scraping, or
  - An operator `ff_session` cookie / `ffa_...` token with `admin` or read scope (`read`, `write:artifacts`, `deploy`, `enroll`), strictly scoped to the caller's visible projects.
- **Ingestor (`ingestor:9108`):** Disabled by default (`INGESTOR_METRICS_PORT=0`). Set `INGESTOR_METRICS_PORT=9108` and `INGESTOR_METRICS_HOST=0.0.0.0` (on the internal backend network only) alongside a non-empty `METRICS_BEARER_TOKEN`. If `METRICS_BEARER_TOKEN` is unset, the ingestor server fails closed with `503 Service Unavailable`.

## Prometheus Setup

1. Create a secret file containing the exact token configured in `METRICS_BEARER_TOKEN` (no trailing newline required, though Prometheus trims whitespace in `credentials_file`) and mount it at `/etc/prometheus/secrets/metrics_token`.
2. Load [prometheus.yml](prometheus.yml) in your Prometheus server on the same backend network as `api` and `ingestor`.

## Grafana Dashboard

Import [grafana-dashboard-fleetforge.json](grafana-dashboard-fleetforge.json) into Grafana (`uid: fleetforge-ota`). The dashboard includes:

- `$project` multi-select variable backed by `fleetforge_devices_total`
- Fleet online, offline, safe-mode, and decommissioned counts
- Confirm vs. rollback counters and derived Fleet Safety %
- Wave latency quantiles (`p50`, `p95`, `p99`) via `fleetforge_wave_latency_seconds_bucket`
- Broker lag (`p95` and per-channel last) and per-project heartbeat age
- Ingest throughput, rate-limited/dropped counters, open rollouts, and `[a-z][a-z0-9_]{0,30}` device telemetry
