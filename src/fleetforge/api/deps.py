"""Shared FastAPI dependencies — and the one admin-credential verification path.

`design/architecture.md` → *v1 admin auth — one credential type, two transports*:
the dashboard's cookie holds **the same `ffa_` token** a CLI would send in
`Authorization: Bearer`, and both converge on `require_admin` below. One path means
one place where revocation, expiry and hashing are enforced.

Every protected route added later (`R0-be-2`, `R0-be-5`, `R0-fe-*`'s backends) hangs
off `AdminDep` and copies nothing.
"""

import datetime as dt
import ipaddress
import logging
import threading
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import APIKeyCookie, HTTPBearer
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from fleetforge.api.eventstream import EventHub
from fleetforge.auth.cache import VerifiedSecretCache
from fleetforge.auth.firebase import FirebaseAuthClient, LiveFirebaseAuthClient
from fleetforge.auth.hashing import averify_secret, dummy_verify
from fleetforge.auth.ratelimit import FixedWindowLimiter
from fleetforge.auth.tokens import ADMIN_TOKEN_PREFIX, parse_token
from fleetforge.broker import (
    BrokerProvisioner,
    CommandPublisher,
    NullCommandPublisher,
    NullProvisioner,
)
from fleetforge.builds import (
    BuildRunner,
    GitShallowSourceFetcher,
    SourceFetcher,
    create_build_runner,
)
from fleetforge.clock import now_utc
from fleetforge.config import Settings, get_settings
from fleetforge.db.base import get_sessionmaker
from fleetforge.db.models import (
    DEFAULT_PROJECT_SLUG,
    AdminToken,
    Project,
    ProjectMember,
    ProjectRole,
    User,
)
from fleetforge.simulation import SimRunner, create_sim_runner
from fleetforge.storage import ObjectStore, ObjectStoreConfigError

logger = logging.getLogger(__name__)

COOKIE_NAME = "ff_session"

# Every rejection looks like this one. Nothing in the response says whether the
# token was unknown, malformed, expired or revoked — the distinction goes to the log
# with the token *id* only, never the secret.
UNAUTHORIZED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="invalid credentials",
    headers={"WWW-Authenticate": "Bearer"},
)

FORBIDDEN = HTTPException(
    status_code=status.HTTP_403_FORBIDDEN,
    detail="insufficient permissions",
)

# The scopes that can read a project. `admin` is a superset and is checked separately.
READ_SCOPES: frozenset[str] = frozenset({"read", "write:artifacts", "deploy", "enroll"})

ROLE_RANK: dict[str, int] = {
    ProjectRole.VIEWER.value: 1,
    ProjectRole.OPERATOR.value: 2,
    ProjectRole.OWNER.value: 3,
}

SettingsDep = Annotated[Settings, Depends(get_settings)]
SessionMakerDep = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)]

# Declared only so `/v1/docs` renders an Authorize button for both transports; every
# protected router lists them in `dependencies=[...]`. They live here rather than in
# a router because there is one credential and there must be one declaration of it.
# `auto_error=False` on both is essential: with the default, FastAPI would 403 before
# `require_admin` ever runs, and the actual extraction must stay in one place.
bearer_scheme = HTTPBearer(auto_error=False, description="Admin token, `ffa_…`")
cookie_scheme = APIKeyCookie(name=COOKIE_NAME, auto_error=False, description="Login cookie")

# One conditional UPDATE, no read-then-write: `last_used_at` is telemetry, and
# writing it on every request would turn every authenticated read into a write.
TOUCH_LAST_USED_SQL = text(
    "UPDATE admin_tokens SET last_used_at = now() "
    "WHERE id = :token_id "
    "AND (last_used_at IS NULL OR last_used_at < now() - make_interval(secs => :throttle))"
)


@dataclass(frozen=True, slots=True)
class AuthContext:
    """Who the caller is."""

    token_id: uuid.UUID
    subject: str
    scopes: tuple[str, ...]
    expires_at: dt.datetime | None
    user_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    is_superadmin: bool = False


def client_key(request: Request) -> str:
    """A rate-limiting key for the caller.

    The API never sees the client directly: the only path in is Traefik → nginx →
    `api:8000`, and nginx sets `X-Forwarded-For $proxy_add_x_forwarded_for`, so the
    **leftmost** entry is the client IP as Traefik saw it. Traefik *appends* rather
    than replaces, which makes that entry client-spoofable — hence the global
    backstop bucket in `auth/ratelimit.py`. The value is validated as an IP address
    before use: an unvalidated header is unbounded key cardinality, i.e. a memory
    leak in the limiter.
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    candidate = forwarded.split(",")[0].strip()
    if candidate:
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            logger.debug("ignoring unparseable X-Forwarded-For entry")
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


def bearer_token(authorization: str | None) -> str | None:
    """Extract the credential from an `Authorization: Bearer <token>` header."""
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None


def token_cache(request: Request) -> VerifiedSecretCache:
    """The per-app verification cache, created in `create_app()`."""
    cache: VerifiedSecretCache = request.app.state.token_cache
    return cache


def login_limiter(request: Request) -> FixedWindowLimiter:
    """The per-app login rate limiter, created in `create_app()`."""
    limiter: FixedWindowLimiter = request.app.state.login_limiter
    return limiter


def enroll_limiter(request: Request) -> FixedWindowLimiter:
    """The per-app `/v1/enroll` rate limiter, created in `create_app()`.

    A **second, distinct** instance rather than a shared one: `/v1/enroll` is
    unauthenticated and public and does one argon2 verification per request, and a
    fleet of boards behind one NAT rebooting together must not be able to lock the
    operator out of `/v1/auth/login` (or the reverse).
    """
    limiter: FixedWindowLimiter = request.app.state.enroll_limiter
    return limiter


def progress_limiter(request: Request) -> FixedWindowLimiter:
    """The per-app `POST /v1/device-progress` rate limiter, created in `create_app()`.

    A **third** distinct instance, for the reason `enroll_limiter` is a second one and
    then some: progress is the chattiest unauthenticated endpoint (five-plus reports
    per boot, and a whole fleet may reboot at once), and it must not be able to spend
    the enroll budget — a board that cannot enrol because it was busy *reporting* that
    it was enrolling would be a self-inflicted outage.
    """
    limiter: FixedWindowLimiter = request.app.state.progress_limiter
    return limiter


def progress_cache(request: Request) -> VerifiedSecretCache:
    """The per-app progress verification cache, created in `create_app()`.

    Separate from `token_cache` because it holds a different credential type: this one
    memoizes `ffe_` enrollment secrets, that one `ffa_` admin secrets. Sharing would
    let a token id collision across the two tables (astronomically unlikely, but the
    cache is keyed on the id alone) verify the wrong credential.

    What it buys: one boot is five-plus reports on the same token, and without it each
    would pay ~40 ms of CPU and 19 MiB (`auth/hashing.py`) on a 256 M container.
    """
    cache: VerifiedSecretCache = request.app.state.progress_cache
    return cache


def event_hub(request: Request) -> EventHub:
    """The per-app SSE fan-out hub, created in `create_app()`.

    Per app rather than module-level for the same reason as the caches and limiters
    above, and because the `LISTEN` connection that feeds it is owned by the app
    lifespan (`api/main.py`).
    """
    hub: EventHub = request.app.state.event_hub
    return hub


def dynsec_configured(settings: Settings) -> bool:
    """Is a Mosquitto dynamic-security control credential configured?

    Empty strings count as unset: compose interpolation of an unset variable yields
    `""`, not absence, so `if settings.mqtt_dynsec_username` is the check and
    `is not None` is the bug.
    """
    return bool(settings.mqtt_dynsec_username) and bool(settings.mqtt_dynsec_password)


def get_broker_provisioner(settings: SettingsDep) -> BrokerProvisioner:
    """`DynsecProvisioner` when a control credential is configured, `NullProvisioner` otherwise.

    A dependency rather than a module singleton, so tests override it with
    `app.dependency_overrides[get_broker_provisioner]` exactly as they override
    `get_sessionmaker`. `create_app()` logs one WARNING at startup when the Null path
    is selected — the same shape as the `ADMIN_PASSWORD_HASH` warning.

    `broker.dynsec` is imported here rather than at module scope so the (common) Null
    path does not pay for `aiomqtt`.
    """
    if not dynsec_configured(settings):
        return NullProvisioner()

    from fleetforge.broker.dynsec import DynsecProvisioner, mqtt_dynsec_session

    return DynsecProvisioner(
        lambda: mqtt_dynsec_session(settings),
        role=settings.mqtt_dynsec_role,
        timeout_s=settings.broker_command_timeout_s,
    )


BrokerDep = Annotated[BrokerProvisioner, Depends(get_broker_provisioner)]


def mqtt_command_configured(settings: Settings) -> bool:
    """Is the `commander` broker credential configured?

    Empty strings count as unset, for the reason `dynsec_configured` spells out.
    """
    return bool(settings.mqtt_command_username) and bool(settings.mqtt_command_password)


def deploy_config_gaps(settings: Settings) -> list[str]:
    """The environment names a deploy needs and this process does not have. **No I/O.**

    S0-infra-9: each of these used to be a startup WARNING and nothing else, so a stack
    with no way to deploy reported healthy (ops-log F-2026-09-23-001). `/v1/readyz`
    answers 503 while this is non-empty. Names only, never values — the probe is public.
    Configuration is checked, reachability is not: that is `just deploy-check`'s job,
    and a probe that dials GCS every 30 s would be an outage amplifier.
    """
    from fleetforge.storage.factory import object_store_configured
    from fleetforge.surfaces import surface_memory_budget_gap

    gaps: list[str] = []
    if not object_store_configured(settings):
        gaps.append("S3_* or GCS_*")
    if not settings.artifact_url_secret:
        gaps.append("ARTIFACT_URL_SECRET")
    if not settings.public_base_url:
        gaps.append("PUBLIC_BASE_URL")
    if not mqtt_command_configured(settings):
        gaps.append("MQTT_COMMAND_USERNAME/_PASSWORD")
    if settings.mtls_artifact_mode != "off":
        if not (settings.mtls_proxy_secret or "").strip():
            gaps.append("MTLS_PROXY_SECRET")
        if not (settings.mtls_ca_cert_pem or "").strip():
            gaps.append("MTLS_CA_CERT_PEM")
    mem_gap = surface_memory_budget_gap(settings)
    if mem_gap is not None:
        gaps.append(mem_gap)
    return gaps


def get_command_publisher(settings: SettingsDep) -> CommandPublisher:
    """`MqttCommandPublisher` when the commander credential is configured, Null otherwise.

    The Null one **raises** rather than succeeding quietly (`broker/commands.py`), so an
    unconfigured API answers 503 on a deploy instead of recording an intent no board can
    ever receive. `create_app()` logs one WARNING at startup when this path is selected.

    `broker.publisher` is imported here rather than at module scope, so the Null path
    does not pay for `aiomqtt` — the same shape as `get_broker_provisioner`.
    """
    if not mqtt_command_configured(settings):
        return NullCommandPublisher()

    from fleetforge.broker.publisher import MqttCommandPublisher, mqtt_command_client

    return MqttCommandPublisher(
        lambda: mqtt_command_client(settings),
        timeout_s=settings.broker_command_timeout_s,
    )


CommandPublisherDep = Annotated[CommandPublisher, Depends(get_command_publisher)]


# The settings the store is built from. Anything `storage.factory` reads belongs here: a
# value missing from this list is a setting that changes and silently keeps the old store.
_STORE_SETTINGS = (
    "object_store_backend",
    "object_get_max_bytes",
    "object_store_timeout_s",
    "signed_url_ttl_s",
    "s3_endpoint_url",
    "s3_public_endpoint_url",
    "s3_bucket",
    "s3_prefix",
    "s3_region",
    "s3_access_key",
    "s3_secret_key",
    "gcs_bucket",
    "gcs_prefix",
    "gcs_credentials_file",
    "gcs_impersonate_service_account",
)
_store_lock = threading.Lock()
_store_cache: tuple[tuple[object, ...], ObjectStore] | None = None


def get_object_store(settings: SettingsDep) -> ObjectStore:
    """The configured artifact store, or a 503 that does not say what the credential is.

    Still a plain dependency, so `dependency_overrides[get_object_store]` works exactly as
    it does for `get_broker_provisioner`. The store itself is built once per process and
    kept (S0-bug-4): `create_object_store` builds a boto3 session and client, or a GCS
    client that resolves ADC and mints an impersonation token, and doing that per request
    cost ~4.4 MiB of RSS per request, never fully returned, and a new TLS connection and
    token call every time. The module-level cache is keyed on the settings the store reads;
    a failed build is never cached, so a fixed configuration is picked up on the next call.

    `storage.factory` is imported lazily so `create_app()` does not pull boto3 and
    google-cloud-storage into a 256 M container that may never serve an artifact.
    """
    global _store_cache
    key = tuple(getattr(settings, name) for name in _STORE_SETTINGS)
    with _store_lock:
        if _store_cache is not None and _store_cache[0] == key:
            return _store_cache[1]
        from fleetforge.storage.factory import create_object_store

        try:
            store = create_object_store(settings)
        except ObjectStoreConfigError as exc:
            # The reason names buckets and settings, so it goes to the log, not the body.
            logger.error("object store unavailable: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="object store not configured",
            ) from exc
        _store_cache = (key, store)
        return store


ObjectStoreDep = Annotated[ObjectStore, Depends(get_object_store)]


async def _touch_last_used(
    sessionmaker: async_sessionmaker[AsyncSession], token_id: uuid.UUID, throttle_s: int
) -> None:
    """Best-effort, throttled `last_used_at` update. Never fails the request."""
    try:
        async with sessionmaker() as session:
            await session.execute(
                TOUCH_LAST_USED_SQL, {"token_id": token_id, "throttle": throttle_s}
            )
            await session.commit()
    except (SQLAlchemyError, OSError) as exc:  # pragma: no cover - telemetry, not authorization
        logger.warning("could not update last_used_at for token %s: %s", token_id, exc)


async def require_admin(
    request: Request,
    sessionmaker: SessionMakerDep,
    settings: SettingsDep,
) -> AuthContext:
    """Authenticate an admin credential from the header or the session cookie.

    The order of checks is load-bearing:
    parse → row → `revoked_at`/`expires_at` → secret verify. Revocation is checked
    **before** the argon2 verification, so a revoked token is both instantly dead and
    unable to burn CPU. The verification cache short-circuits only the hash
    comparison — the row is read, and its state re-checked, on every request.
    """
    raw = bearer_token(request.headers.get("authorization")) or request.cookies.get(COOKIE_NAME)
    parts = parse_token(raw, ADMIN_TOKEN_PREFIX)
    if parts is None:
        logger.info("auth rejected: no usable admin credential presented")
        raise UNAUTHORIZED

    async with sessionmaker() as session:
        row = await session.get(AdminToken, parts.token_id)

        if row is None:
            # Burn a verification so an unknown id costs about what a wrong secret does.
            await dummy_verify()
            logger.info("auth rejected: unknown token id %s", parts.token_id)
            raise UNAUTHORIZED

        if row.revoked_at is not None:
            logger.info("auth rejected: token %s is revoked", row.id)
            raise UNAUTHORIZED

        if row.expires_at is not None and row.expires_at <= now_utc():
            logger.info("auth rejected: token %s is expired", row.id)
            raise UNAUTHORIZED

        is_superadmin = "admin" in row.scopes and row.project_id is None
        if row.user_id is not None:
            user = await session.get(User, row.user_id)
            if user is None or user.disabled_at is not None:
                logger.info(
                    "auth rejected: user %s for token %s is missing or disabled",
                    row.user_id,
                    row.id,
                )
                raise UNAUTHORIZED
            is_superadmin = user.is_superadmin and "admin" in row.scopes and row.project_id is None

        context = AuthContext(
            token_id=row.id,
            subject=row.subject,
            scopes=tuple(row.scopes),
            expires_at=row.expires_at,
            user_id=row.user_id,
            project_id=row.project_id,
            is_superadmin=is_superadmin,
        )
        secret_hash = row.secret_hash

    cache = token_cache(request)
    if not cache.check(parts.token_id, parts.secret):
        if not await averify_secret(parts.secret, secret_hash):
            logger.info("auth rejected: bad secret for token %s", parts.token_id)
            raise UNAUTHORIZED
        cache.remember(parts.token_id, parts.secret, ttl=settings.verify_cache_ttl_s)

    await _touch_last_used(sessionmaker, parts.token_id, settings.last_used_throttle_s)
    return context


AdminDep = Annotated[AuthContext, Depends(require_admin)]


def require_unpinned_admin(admin: AdminDep) -> AuthContext:
    """Require `admin` scope on an unpinned credential (rejects project-pinned tokens)."""
    if "admin" not in admin.scopes or admin.project_id is not None:
        raise FORBIDDEN
    return admin


UnpinnedAdminDep = Annotated[AuthContext, Depends(require_unpinned_admin)]


def _enforce_scope(
    admin: AuthContext,
    *,
    min_role: ProjectRole,
    required_scope: str | Collection[str] | None,
) -> None:
    if "admin" in admin.scopes:
        return
    if required_scope is not None:
        if isinstance(required_scope, str):
            allowed = READ_SCOPES if required_scope == "read" else {required_scope}
        else:
            allowed = set(required_scope)
        if not (allowed & set(admin.scopes)):
            raise FORBIDDEN
    elif min_role != ProjectRole.VIEWER:
        raise FORBIDDEN
    elif not (READ_SCOPES & set(admin.scopes)):
        raise FORBIDDEN


async def check_project_access(
    session: AsyncSession,
    admin: AuthContext,
    target_project_id: uuid.UUID,
    *,
    min_role: ProjectRole = ProjectRole.VIEWER,
    required_scope: str | Collection[str] | None = None,
    not_found: HTTPException | None = None,
) -> None:
    """Verify `admin` may perform an action on `target_project_id`.

    Three checks, in this order: **visibility** (the token's pin, then project
    membership), **scope**, **role**. A project the caller cannot see raises
    `not_found` when one is given, so a route that resolved an id (a device, an
    enrollment token) into another project answers exactly as it does for an unknown
    id: ids from other projects are indistinguishable from ids that never existed
    (S0-sec-2). A visible project with too little scope or role is always `FORBIDDEN`.

    With `not_found=None` every denial is `FORBIDDEN`, and the allow/deny outcome is
    the conjunction of the same conditions as before the split; only their order moved.
    """
    hidden = not_found if not_found is not None else FORBIDDEN

    # Visibility: the pin, then membership.
    if admin.project_id is not None and admin.project_id != target_project_id:
        raise hidden

    member: ProjectMember | None = None
    user_is_superadmin = admin.is_superadmin
    if not user_is_superadmin and admin.user_id is not None:
        user = await session.get(User, admin.user_id)
        user_is_superadmin = user is not None and user.is_superadmin
        if not user_is_superadmin:
            member = await session.get(ProjectMember, (target_project_id, admin.user_id))
            if member is None:
                raise hidden

    # Scope.
    _enforce_scope(admin, min_role=min_role, required_scope=required_scope)

    # Role.
    if member is not None and ROLE_RANK.get(member.role, 0) < ROLE_RANK[min_role.value]:
        raise FORBIDDEN


async def visible_projects_with_roles(
    session: AsyncSession, admin: AuthContext
) -> list[tuple[Project, str]]:
    """Single source of truth for projects visible to `admin` and their effective role (A-12)."""
    if admin.project_id is not None:
        if admin.user_id is not None:
            user = await session.get(User, admin.user_id)
            if user is None or user.disabled_at is not None:
                return []
            if not user.is_superadmin:
                member = await session.get(ProjectMember, (admin.project_id, admin.user_id))
                if member is None:
                    return []
        proj = await session.get(Project, admin.project_id)
        return [(proj, "token")] if proj is not None else []

    if admin.is_superadmin:
        rows = (await session.scalars(select(Project).order_by(Project.slug))).all()
        return [(p, ProjectRole.OWNER.value) for p in rows]

    if admin.user_id is not None:
        stmt = (
            select(Project, ProjectMember.role)
            .join(ProjectMember, ProjectMember.project_id == Project.id)
            .where(ProjectMember.user_id == admin.user_id)
            .order_by(Project.slug)
        )
        member_rows = (await session.execute(stmt)).all()
        return [(proj, role) for proj, role in member_rows]

    rows = (await session.scalars(select(Project).order_by(Project.slug))).all()
    return [(p, "token") for p in rows]


async def visible_project_ids(
    session: AsyncSession, admin: AuthContext
) -> frozenset[uuid.UUID] | None:
    """The projects `admin` can see; `None` means every project.

    Mirrors the visibility half of `check_project_access` (pin first, then a superadmin
    user, then memberships), not `visible_projects_for`, which differs for a superadmin
    user holding a non-`admin` unpinned token. Used where a route returns rows from
    many projects at once and must filter instead of refusing.
    """
    if admin.project_id is not None:
        if admin.user_id is not None:
            user = await session.get(User, admin.user_id)
            if user is None or user.disabled_at is not None:
                return frozenset()
            if not user.is_superadmin:
                member = await session.get(ProjectMember, (admin.project_id, admin.user_id))
                if member is None:
                    return frozenset()
        return frozenset({admin.project_id})
    if admin.is_superadmin:
        return None
    if admin.user_id is not None:
        user = await session.get(User, admin.user_id)
        if user is not None and user.is_superadmin:
            return None
        ids = await session.scalars(
            select(ProjectMember.project_id).where(ProjectMember.user_id == admin.user_id)
        )
        return frozenset(ids)
    # Unpinned, userless, not superadmin: a scoped machine token a superadmin minted
    # (CLI `issue-token` without --project). `check_project_access` lets it into every
    # project, and `visible_projects_for` lists all of them.
    return None


async def resolve_project_for_request(
    session: AsyncSession,
    admin: AuthContext,
    project_slug: str | None = None,
    *,
    min_role: ProjectRole = ProjectRole.VIEWER,
    required_scope: str | Collection[str] | None = None,
) -> Project:
    """Resolve `project_slug` (or token's pinned project / `'default'`) and enforce RBAC."""
    if project_slug is not None:
        project = await session.scalar(select(Project).where(Project.slug == project_slug))
        if project is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"project {project_slug!r} not found",
            )
    elif admin.project_id is not None:
        project = await session.get(Project, admin.project_id)
        if project is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="project not found",
            )
    else:
        project = await session.scalar(select(Project).where(Project.slug == DEFAULT_PROJECT_SLUG))
        if project is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="default project not found",
            )

    await check_project_access(
        session,
        admin,
        project.id,
        min_role=min_role,
        required_scope=required_scope,
    )
    return project


async def authorize_artifact_digests(
    session: AsyncSession,
    admin: AuthContext,
    digests: Sequence[str],
    *,
    project_slug: str | None = None,
    min_role: ProjectRole = ProjectRole.OPERATOR,
    required_scope: str | Collection[str] | None = None,
) -> None:
    """Enforce project role + scope over digest-addressed artifact mutation routes (`A-26`).

    When `project_slug` or `admin.project_id` is present, resolves that project via
    `resolve_project_for_request` and verifies every digest is linked to it. When neither is
    present, still enforces `required_scope` and requires `min_role` in a project that links
    every requested digest (returning 403 when visible only at a lower role, 404 when hidden).
    """
    unique_digests = list(dict.fromkeys(digests))
    if project_slug is not None or admin.project_id is not None:
        target_project = await resolve_project_for_request(
            session,
            admin,
            project_slug=project_slug,
            min_role=min_role,
            required_scope=required_scope,
        )
        for sha in unique_digests:
            linked = await session.scalar(
                text(
                    "SELECT 1 FROM artifact_versions "
                    "WHERE project_id = :pid AND sha256 = :sha LIMIT 1"
                ),
                {"pid": target_project.id, "sha": sha},
            )
            if linked is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"no such artifact: {sha}",
                )
        return

    _enforce_scope(admin, min_role=min_role, required_scope=required_scope)

    if admin.is_superadmin or admin.user_id is None:
        return

    user = await session.get(User, admin.user_id)
    if user is not None and user.is_superadmin:
        return

    memberships = list(
        (
            await session.scalars(
                select(ProjectMember).where(ProjectMember.user_id == admin.user_id)
            )
        ).all()
    )
    visible_pids = [m.project_id for m in memberships]
    if not visible_pids:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no such artifact: {unique_digests[0]}",
        )

    min_rank = ROLE_RANK[min_role.value]
    authorized_pids = [m.project_id for m in memberships if ROLE_RANK.get(m.role, 0) >= min_rank]
    if authorized_pids:
        matched_project = await session.scalar(
            text(
                "SELECT project_id FROM artifact_versions "
                "WHERE project_id = ANY(:pids) AND sha256 = ANY(:shas) "
                "GROUP BY project_id "
                "HAVING count(DISTINCT sha256) = :expected_n "
                "LIMIT 1"
            ),
            {
                "pids": authorized_pids,
                "shas": unique_digests,
                "expected_n": len(unique_digests),
            },
        )
        if matched_project is not None:
            return

    for sha in unique_digests:
        visible_link = await session.scalar(
            text(
                "SELECT 1 FROM artifact_versions "
                "WHERE project_id = ANY(:pids) AND sha256 = :sha LIMIT 1"
            ),
            {"pids": visible_pids, "sha": sha},
        )
        if visible_link is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"no such artifact: {sha}",
            )
    raise FORBIDDEN


_firebase_client: FirebaseAuthClient = LiveFirebaseAuthClient()


def get_firebase_auth() -> FirebaseAuthClient:
    """Return the Firebase Auth verifier/client (overridable in unit tests)."""
    return _firebase_client


FirebaseAuthDep = Annotated[FirebaseAuthClient, Depends(get_firebase_auth)]


def get_sim_runner() -> SimRunner:
    """Return the configured pre-flight `SimRunner` Port (`R9-1`, overridable in tests)."""
    return create_sim_runner()


SimRunnerDep = Annotated[SimRunner, Depends(get_sim_runner)]


def get_build_runner() -> BuildRunner:
    """Return the configured server-side `BuildRunner` Port (`R10-1`, overridable in tests)."""
    return create_build_runner()


BuildRunnerDep = Annotated[BuildRunner, Depends(get_build_runner)]


def get_source_fetcher() -> SourceFetcher:
    """Return the configured host-side `SourceFetcher` Port (`R10-1`, overridable in tests)."""
    return GitShallowSourceFetcher()


SourceFetcherDep = Annotated[SourceFetcher, Depends(get_source_fetcher)]
