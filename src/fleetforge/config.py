"""Application settings.

Deliberately tiny. `alembic/env.py` reads `DATABASE_URL` straight from the
environment and never imports this module: `content` learned the hard way that
importing app config into Alembic forces every unrelated setting to validate
before `alembic upgrade head` can run, which turns a missing OAuth secret into a
failed migration.

`database_url` must stay required — a silently-defaulted database URL is how a
service ends up writing to the wrong database.

Environment names are the field names uppercased and unprefixed (`DATABASE_URL`,
`MQTT_HOST`, `ADMIN_PASSWORD_HASH`). The `FF_` prefix seen in `.env` belongs to
*compose* knobs (ports, domain) and is deliberately not used here.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration, read from the environment (or a local `.env`)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str

    # Broker coordinates. The defaults are the Compose service name, so the
    # containerised ingestor needs no configuration; on the host, export
    # MQTT_HOST=localhost only if you have published the broker port (the
    # standalone stack deliberately does not — see docs/runbooks/dev-stack.md).
    mqtt_host: str = "mosquitto"
    mqtt_port: int = 1883

    # This process's OWN broker credential — the ingestor's. The API's control
    # credential is `mqtt_dynsec_*` below: a different privilege that rotates
    # separately, so do not reuse one for the other. Both unset means anonymous,
    # which the broker refuses from R0-sec-1 on (`allow_anonymous false`) — the
    # ingestor then reconnect-loops with "Not authorized" and its healthcheck goes
    # stale after 120 s.
    mqtt_username: str | None = None
    mqtt_password: str | None = None

    # --- Admin auth (R0-be-1) ------------------------------------------------
    # The argon2id PHC string for the admin password — never the password itself.
    # Optional here but MANDATORY in docker-compose.yml (`${ADMIN_PASSWORD_HASH:?}`):
    # `create_app()` must stay constructible with no environment at all (the health
    # tests depend on it), while a deployed stack must refuse to start unconfigured.
    # When it is None, `/v1/auth/login` answers 503 and startup logs one WARNING.
    # `/v1/readyz` deliberately ignores it — compose already refuses to start without
    # it. Readiness does cover the deploy-mandatory settings since S0-infra-9
    # (`api/deps.py::deploy_config_gaps`).
    #
    # In `.env` this value MUST be single-quoted: a PHC string is full of `$` and
    # docker compose would otherwise interpolate `$argon2id`/`$v`/`$m` away.
    admin_password_hash: str | None = None

    # --- Firebase Authentication (Invite-Only Email + Password) ---------------
    # Optional Firebase project ID (e.g. `sites-470716`) and Web API key. When set,
    # `/v1/auth/login` can verify invited users' email + password via Firebase Identity
    # Toolkit (`accounts:signInWithPassword`), `/v1/auth/firebase` can exchange a
    # client-obtained Firebase ID token for an `ff_session` cookie, and `/v1/users` can
    # trigger a Firebase password-setup/reset email (`accounts:sendOobCode`).
    # Strictly invite-only: only emails already present in `users` (with `disabled_at IS NULL`)
    # or listed in `firebase_superadmin_emails` are accepted.
    firebase_project_id: str | None = None
    firebase_web_api_key: str | None = None
    firebase_superadmin_emails: str | None = None

    def firebase_superadmin_email_set(self) -> set[str]:
        """Normalized lowercase set of bootstrap superadmin emails."""
        if not self.firebase_superadmin_emails:
            return set()
        return {e.strip().lower() for e in self.firebase_superadmin_emails.split(",") if e.strip()}

    # How long a login cookie / session token lives. 7 days.
    session_ttl_hours: int = 168

    # Login rate limiting: failures per window, per client IP and globally. The
    # global bucket is the backstop, because the client key comes from a
    # client-spoofable `X-Forwarded-For` (see `api/deps.py::client_key`).
    login_rate_limit_per_ip: int = 5
    login_rate_limit_global: int = 30
    login_rate_limit_window_s: int = 60

    # `AdminToken` docstring: writing `last_used_at` on every authenticated request
    # turns every read into a write. At most one update per token per ~60 s.
    last_used_throttle_s: int = 60

    # How long a successful argon2 verification is memoized. This memoizes the hash
    # comparison ONLY — see `auth/cache.py`; the row is still read every request.
    verify_cache_ttl_s: int = 60

    # --- Enrollment tokens (R0-be-2) -----------------------------------------
    # How long an enrollment token stays usable. 24 h, from spec/prd.md → Security &
    # data posture (PROPOSED). Deliberately NOT a DB default: one number, one place
    # (see db/models.py::EnrollmentToken).
    enrollment_token_ttl_hours: int = 24

    # --- Ingestor / derived presence (R0-be-3) --------------------------------
    # A sleepy device is offline once `now - last_seen > tolerance *
    # expected_wake_interval_s`. 2.5 comes from spec/prd.md → Requirements &
    # targets → Timing ("Offline shows in dashboard — sleepy: 2.5x
    # expected_wake_interval_s since last_seen"). One number, one place: the API's
    # device list (R0-be-5/R0-fe-2) reads the same setting through
    # `fleetforge.presence.is_online`, never its own literal. `always_on` presence
    # needs no number — it is the retained LWT value.
    presence_tolerance: float = 2.5
    # Per-device MQTT ingest token-bucket rate budget (`A-15`, `0` disables throttling).
    # Critical lifecycle/OTA channels (`announce`, `status`, `ack`, `presence`) are exempt.
    ingest_device_rate_per_min: int = Field(default=120, ge=0)
    ingest_device_burst: int = Field(default=30, ge=0)

    # --- Device enrollment (R0-be-4) -----------------------------------------
    # How long after a burn the SAME device_id may re-present the SAME token and get
    # a freshly provisioned credential. Recovers a lost enrollment response (the
    # device writes NVS only after it reads the body); it can never enroll a second
    # board, because the lookup matches on `used_by_device_id`.
    # See DECISIONS.md 2026-09-08 -> "Enrollment: commit, then provision".
    enroll_retry_window_s: int = 600

    # `/v1/enroll` is unauthenticated, public, and does one argon2 verification per
    # request. Same two-bucket shape and the same reason as the login limiter
    # (auth/ratelimit.py); the per-IP bucket is generous because a fleet behind one
    # NAT may reboot together, and only FAILURES are counted. The window is shared
    # with login (`login_rate_limit_window_s`) — one window, one place.
    enroll_rate_limit_per_ip: int = 10
    enroll_rate_limit_global: int = 60

    # --- Boot/enrol progress reports (S0-fw-1) --------------------------------
    # How far back `GET /v1/devices` looks for a board that is *arriving*. 15 min is
    # comfortably longer than the worst plausible boot (link retries + SNTP + enroll)
    # and short enough that yesterday's failed board is not still on the dashboard.
    progress_window_s: int = 900
    # A board's arrival is shown as STALLED once its newest stage is this old. Derived
    # on read, never stored — the same discipline as `presence_tolerance` above. 60 s
    # is longer than every step the agent takes between two reports.
    progress_stall_s: int = 60
    # Rows kept per device; `fleetforge.progress` trims on insert. A board stuck in an
    # enroll retry loop reports forever, and this is debugging history, not KPI
    # history — 20 rows is more than enough to read the shape of a failure.
    progress_max_rows_per_device: int = 20
    # Progress is chattier than enrolment (five-plus reports per boot, and every board
    # in a fleet may reboot at once), so it gets its OWN two buckets rather than
    # sharing the enroll ones: a reporting fleet must never be able to lock a board
    # out of `/v1/enroll` or the operator out of `/v1/auth/login`. Unlike those two,
    # ALL requests count here, not just failures — the cost being bounded is the
    # request itself. Window shared with login (`login_rate_limit_window_s`).
    progress_rate_limit_per_ip: int = 60
    progress_rate_limit_global: int = 300

    # --- Device health (R4-be-1) ---------------------------------------------
    # The window `GET /v1/devices` counts fault resets over (`panic`, `task_wdt`,
    # `brownout`; `fleetforge.faults`). Derived on read, never stored — the same
    # discipline as `progress_stall_s`. A day: long enough that a board which panicked
    # overnight still shows it in the morning, short enough that one fixed by an OTA
    # stops being flagged tomorrow. `device_faults` keeps 30 days, so this can widen.
    fault_window_s: int = 86_400

    # --- Broker credential provisioning (R0-be-4 / R0-sec-1) ------------------
    # The Mosquitto dynamic-security ADMIN credential — broker-root, and a
    # different privilege from `mqtt_username`/`mqtt_password` above. BOTH unset
    # selects `broker.NullProvisioner`, which provisions nothing: that is the
    # tests' and a bare `create_app()`'s path, never the dev stack, where
    # docker-compose.yml makes both mandatory. Never a real value in a tracked
    # file, and never logged.
    mqtt_dynsec_username: str | None = None
    mqtt_dynsec_password: str | None = None
    # The dynsec role a device's client is created with. `mosquitto/configure.sh`
    # creates a role with THIS EXACT NAME; if the two disagree, `createClient`
    # fails and every enrollment answers 503. The role is deliberately EMPTY — the
    # two `%u` pattern ACLs live in `mosquitto/acl`, because Mosquitto 2.0's dynsec
    # plugin has no `%u` substitution (DECISIONS.md 2026-09-08, R0-sec-1).
    mqtt_dynsec_role: str = "device"
    # One dynsec round-trip must not hold an API worker forever.
    broker_command_timeout_s: float = 5.0

    # --- Deploy commands on dn/cmd (R1-be-2) ----------------------------------
    # The API's THIRD broker credential, and the only one that may publish into
    # `ff/v1/d/+/dn/#`. Distinct from `mqtt_dynsec_*` (broker-root over $CONTROL,
    # which grants nothing over ff/v1) and from `mqtt_username` (the ingestor's
    # read-only client): three privileges, rotated separately. `mosquitto/configure.sh`
    # creates the `commander` role and this client. BOTH unset selects
    # `broker.NullCommandPublisher`, which REFUSES to publish — unlike
    # `NullProvisioner`, because a deploy that publishes nothing and answers 202 is a
    # lie the dashboard would repeat. Empty strings count as unset
    # (`api/deps.py::mqtt_command_configured`). Reuses `broker_command_timeout_s`.
    mqtt_command_username: str | None = None
    mqtt_command_password: str | None = None
    # How long the device arms its own confirm timer for after an apply, carried in
    # the `stage` payload (`spec/device-protocol.md` → `dn/cmd`). 300 s is
    # `spec/prd.md` → *Requirements & targets* ("Confirm timeout, device-armed").
    # One number, one place: the payload builder never types a literal.
    confirm_timeout_s: int = 300

    # --- SSE event stream (R0-be-5) ------------------------------------------
    # A comment frame every 15 s. Idle proxies and load balancers close silent
    # connections, and a client with no traffic cannot tell "quiet fleet" from
    # "dead socket".
    sse_keepalive_s: float = 15.0
    # A stream is closed after 15 min and the client reconnects. Auth is checked
    # once, at connect (api/deps.py::require_admin), so this is the bound on how
    # long a REVOKED admin token can keep reading events — instant revocation is the
    # reason JWT was rejected (DECISIONS.md 2026-09-08, R0-be-1). Deliberately well
    # under nginx's `proxy_read_timeout 3600s` in frontend/nginx.conf.
    sse_max_stream_s: float = 900.0
    # Per-client buffer. A client that falls this far behind is disconnected rather
    # than buffered — see api/eventstream.py::EventHub.publish.
    sse_queue_size: int = 200
    # Concurrent SSE streams per API worker. spec/prd.md → Capacity sizes v1 at 25
    # devices and one operator; this is a memory guard on a 256 M container, not a
    # product limit.
    sse_max_clients: int = 20
    # How often the LISTEN connection proves it is still alive with `SELECT 1`. A
    # silently dead TCP socket fires no termination callback, and the symptom is an
    # SSE stream that is connected and permanently empty.
    events_listener_ping_s: float = 30.0

    # --- Object store (R0-be-6) ----------------------------------------------
    # None means "infer from what is configured" — see storage/factory.py. Set it
    # explicitly only to be unambiguous; BOTH groups configured is always an error.
    object_store_backend: Literal["s3", "gcs"] | None = None

    # S3 / MinIO. THESE FOUR NAMES ARE FIXED by the `api` service block in
    # docker-compose.yml, which R0-infra-1 pre-wired for this task. Renaming one
    # silently unconfigures the container.
    s3_endpoint_url: str | None = None
    s3_bucket: str | None = None
    s3_access_key: str | None = None
    s3_secret_key: str | None = None
    # The endpoint a DEVICE can reach. A presigned URL signs the Host header, so a URL
    # generated against the container-internal endpoint (`http://minio:9000`) cannot be
    # rewritten afterwards — the signature would no longer match. Defaults to
    # `s3_endpoint_url`, which is right only when the two are the same host.
    s3_public_endpoint_url: str | None = None
    # Mandatory for botocore's SigV4 even against MinIO, which accepts any value.
    s3_region: str = "us-east-1"
    # The dev MinIO bucket is dedicated to fleetforge; there is nothing to share it
    # with, so no prefix. GCS is the opposite case — see `gcs_prefix`.
    s3_prefix: str = ""

    # GCS. gs://btvaroska is SHARED (secrets/, podcasts/, audio/, backup/ …), so the
    # prefix is a containment boundary and defaults to the right thing.
    gcs_bucket: str | None = None
    gcs_prefix: str = "fleetforge/"
    # Path to the service-account JSON key. REQUIRED for the GCS backend and never
    # defaulted to ADC: ADC on a GCE VM cannot sign a V4 URL (no private key) and would
    # silently use the project-wide compute default SA. Never committed — `secrets/` is
    # gitignored; see docs/runbooks/artifact-storage.md.
    gcs_credentials_file: str | None = None
    # Keyless alternative to GCS_CREDENTIALS_FILE: impersonate this service account over
    # the runtime's ADC (the VM's attached identity in prod). Required in prod because
    # btvaroska inherits constraints/iam.disableServiceAccountKeyCreation, and required for
    # CONTAINMENT regardless: prod's attached identity is the estate's shared VM account
    # and can read gs://btvaroska/secrets/. MUTUALLY EXCLUSIVE with GCS_CREDENTIALS_FILE;
    # neither set is still an error, never a fall back to plain ADC.
    gcs_impersonate_service_account: str | None = None

    # --- Agent bundles in the object store (S0-infra-6) ------------------------
    # The bundles are artifacts now, not image contents: the app image ships no firmware
    # at all and the flasher reads parts out of the store above, through the same Port
    # R1's user artifacts use. So the S3_*/GCS_* settings are what onboarding depends on,
    # not just deploy. `AGENT_IMAGES_DIR` is gone; a stale one left in an env file is
    # harmless (`extra="ignore"`).
    #
    # The index object is the catalog: one small mutable JSON naming the current bundle
    # per (target, partition_layout), written by `just agent-publish`. STORE-RELATIVE —
    # it must NOT start with `fleetforge/`, which is `gcs_prefix`'s half and is joined on
    # by `resolve_key` (the same trap `storage/blobs.py` documents).
    agent_index_key: str = "agent/index.json"
    # How long a published bundle takes to appear in `/v1/agent/manifest` without any
    # restart, and the ceiling on how many index reads a flash costs (a flash pulls four
    # parts). `0` means read the index on every request — useful mid-incident.
    agent_catalog_ttl_s: float = 60.0

    # How long a signed artifact URL lives. 30 min = 2x spec/prd.md's degraded-link
    # deploy budget (15 min), so a range-resumed download cannot outlive its own URL.
    # PROPOSED for spec/prd.md -> Requirements & targets.
    signed_url_ttl_s: int = 1800
    # `get()` loads the whole object into a 256 M container and spec/prd.md caps an
    # artifact at 1.9 MB; this is the verification path, not a streaming path.
    object_get_max_bytes: int = 8 * 1024 * 1024
    object_store_timeout_s: float = 30.0

    # --- Artifact download (R1-be-3) ------------------------------------------
    # The HMAC key behind `GET /v1/artifact/{sha256}/bin?exp=…&sig=…`. The signature IS
    # the authorization on that endpoint (CRITICAL.md), so this is a real secret: 32
    # bytes of hex from `just artifact-secret`, never a value from a tracked file.
    # Unset means the download endpoint answers 503 AND every
    # `POST /v1/devices/{id}/deploy` answers 503 — a deploy that published a URL no board
    # could redeem would be the same lie `NullCommandPublisher` refuses to tell. Optional
    # here for the reason `admin_password_hash` is (`create_app()` must stay
    # constructible with no environment); mandatory in docker-compose.yml (`${VAR:?}`).
    # Rotating it invalidates every URL in flight — at most `signed_url_ttl_s` of staged
    # deploys, which simply re-deploy. Set `SECRETS_ENCRYPTION_KEY` independently so
    # rotating `ARTIFACT_URL_SECRET` does not re-key `project_secrets`, OTel, or webhook
    # ciphertexts (`MultiFernet` tries `secrets_encryption_key` first, then
    # `artifact_url_secret`). Production values live in services/prod/.env.
    artifact_url_secret: str | None = None
    # The origin a DEVICE reaches, e.g. https://bingo.tvaroska.sk — NOT the
    # container-internal one. It is what the `stage` command's URL is built on, so a
    # wrong value here is a fleet that cannot download and a symptom that only appears on
    # a real board. Unset has the same effect as an unset secret: 503 on deploy.
    public_base_url: str | None = None
    # How much of a signed upstream URL's life is reserved for the device's transfer.
    # `storage/urlcache.py` stops reusing a cached URL this long before it expires, so a
    # board is never handed a credential that dies mid-download. 300 s against the 1800 s
    # `signed_url_ttl_s` — one TTL for both layers, one number, one place.
    artifact_url_refresh_margin_s: int = 300
    # Periodic reconcile interval (seconds) for advancing staged cohort rollouts in case
    # a confirm notification arrived during an API restart (`A-3`). Set <= 0 to disable (`A-21`).
    rollout_reconcile_interval_s: float = 30.0
    # Maximum age (seconds) for an open rollout to remain eligible for background reconciliation.
    rollout_reconcile_max_age_s: int = 86_400

    # --- Rotating device secrets (SEC-be-1) -----------------------------------
    # Dedicated secret material for encrypting `project_secrets.ciphertext`, per-project
    # `otel_headers`, and `ci_webhook_header` at rest. When unset, derived from
    # `artifact_url_secret`; when both are unset, `secrets_crypto` fails closed.
    secrets_encryption_key: str | None = None

    # --- OpenTelemetry OTLP/HTTP export (OTEL-be-1) ---------------------------
    # Optional default OTLP/HTTP base URL (e.g. `http://otel-collector:4318`) and headers
    # when a project does not set its own `otel_endpoint` override.
    otel_exporter_otlp_endpoint: str | None = None
    otel_exporter_otlp_headers: str | None = None

    # --- Firmware artifact signing & key rotation ring (R6-SEC-1, R6-SEC-2) ---
    # Optional active ECDSA P-256 private key (PEM or base64-encoded PEM) used by
    # `POST /v1/artifact` to auto-sign uploaded firmware images when no detached `?sig=` is
    # passed, and optional `;`- or PEM-block-separated public key rotation ring (>=2 P-256
    # public keys; defaults to `signing.DEFAULT_PUBLIC_KEY_RING`).
    artifact_signing_key: str | None = None
    artifact_signing_public_keys: str | None = None
    # When True, `POST /v1/artifact` queues `app` uploads with `sim_status = 'pending'`
    # for the external `sim_worker` (`A-28`).
    auto_queue_simulation: bool = False

    # Opt-in HTTP MicroSurface v1 UI plane (`UI-1`, `UI-3`). Off by default so core OTA
    # deployments expose zero `/surface*` routes or schema queries.
    ff_surfaces_enabled: bool = False
    surface_put_max_bytes: int = Field(default=65_536, ge=1024, le=1_048_576)
    surface_action_max_bytes: int = Field(default=16_384, ge=512, le=262_144)
    # Optional explicit container memory limit override (MiB) used when checking the
    # `> 256 MiB` floor for `FF_SURFACES_ENABLED=true`; defaults to cgroup detection.
    api_memory_limit_mib: int | None = Field(default=None, ge=1)

    # Optional per-device X.509 mTLS (`S-3`). Off by default so password/HMAC-only
    # deployments never touch `device_certificates` on artifact downloads.
    mtls_enabled: bool = False
    mtls_ca_cert_pem: str | None = None
    mtls_ca_key_pem: str | None = None
    mtls_cert_ttl_days: int = Field(default=90, ge=1, le=3650)
    mtls_crl_ttl_hours: int = Field(default=24, ge=1, le=8760)
    mtls_crl_path: str | None = None
    mtls_artifact_mode: Literal["off", "optional", "required"] = "off"
    mtls_proxy_secret: str | None = None

    # Authenticated Prometheus `/metrics` exposition (`P-1`).
    metrics_bearer_token: str | None = None
    ingestor_metrics_host: str = "127.0.0.1"
    ingestor_metrics_port: int = Field(default=0, ge=0, le=65535)
    metrics_telemetry_max_series: int = Field(default=2000, ge=1, le=50_000)

    # Opt-in stateless MCP `2026-07-28` operator adapter (`P-2`).
    ff_mcp_enabled: bool = False
    mcp_mrtr_secret: str | None = None
    mcp_mrtr_ttl_s: int = Field(default=300, ge=30, le=900)
    mcp_task_ttl_s: int = Field(default=86_400, ge=60, le=604_800)
    mcp_max_body_bytes: int = Field(default=65_536, ge=1024, le=1_048_576)
    mcp_rate_limit_per_token: int = Field(default=120, ge=1, le=10_000)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, constructed on first use."""
    return Settings()  # type: ignore[call-arg]  # values come from the environment
