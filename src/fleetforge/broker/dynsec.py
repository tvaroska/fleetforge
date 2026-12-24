"""Mosquitto dynamic-security over MQTT — the real `BrokerProvisioner`. **CRITICAL.**

Dynsec is **authentication only**: it decides who exists and what their password is.
What a device may *do* is `mosquitto/acl`'s two `%u` pattern rules, because the plugin
has no `%u` substitution (DECISIONS.md 2026-09-08, R0-sec-1). Both backends are
consulted by the broker and allow wins.

Pure command building and response parsing are split from the I/O, the same way
`ingestor/protocol.py` is split from `ingestor/main.py`: it is what lets
`tests/test_broker_dynsec.py` cover the wire encoding with **no broker running**.

Five properties of the dynsec protocol that are easy to get wrong, all of which are
encoded below (verified against Mosquitto 2.0.x):

1. Commands are published to `$CONTROL/dynamic-security/v1` as
   `{"commands": [ … ]}` and the reply arrives on
   `$CONTROL/dynamic-security/v1/response` — **only to the client that issued the
   command**. Subscribe *before* publishing, or the reply is already gone.
2. **An error is a key in a 200-shaped body**, never a transport error:
   `{"responses":[{"command":"createClient","error":"Client already exists"}]}`.
   `parse_response` therefore returns the error rather than raising on it — the
   caller decides, because "already exists" is a branch, not a failure.
3. `correlationData` is echoed back and **must be matched**. Without the check, a
   stale reply from a previously timed-out command is read as this one's success —
   i.e. a device gets a password the broker never stored.
4. `createClient` on an existing username errors, so the idempotent shape is
   *create → on already-exists → `setClientPassword` + `enableClient`*.
5. The dynsec control client id carries a **random suffix**. Two API workers (or two
   concurrent enrollments) sharing one client id kick each other off the broker
   mid-command, and the symptom is an intermittent 503.

`clientid` is deliberately **not** bound to the created client: `spec/device-protocol.md`
does not say what MQTT client id the agent uses and `R0-fw-1` is unwritten, so guessing
would strand boards that enroll and then cannot connect. Proposed as a spec addition
instead (R0-be-4 hand-off).
"""

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Protocol

import aiomqtt

from fleetforge.broker.provisioner import BrokerProvisioningError, generate_broker_password
from fleetforge.config import Settings
from fleetforge.identity import is_valid_device_id

logger = logging.getLogger(__name__)

DYNSEC_CONTROL_TOPIC = "$CONTROL/dynamic-security/v1"
DYNSEC_RESPONSE_TOPIC = "$CONTROL/dynamic-security/v1/response"

CREATE_CLIENT = "createClient"
SET_CLIENT_PASSWORD = "setClientPassword"  # noqa: S105 - a dynsec command name
ENABLE_CLIENT = "enableClient"
DELETE_CLIENT = "deleteClient"
CREATE_ROLE = "createRole"
DELETE_ROLE = "deleteRole"
ADD_ROLE_ACL = "addRoleACL"
REMOVE_ROLE_ACL = "removeRoleACL"
GET_CLIENT = "getClient"
ADD_CLIENT_ROLE = "addClientRole"
REMOVE_CLIENT_ROLE = "removeClientRole"

# Retained uplink channels a device publishes (`spec/device-protocol.md` → *Topic
# namespace* and `db/models.py` → `decommissioned_at`). Cleared with a zero-byte
# retained payload when decommissioning a board so a future ingestor reconnect does not
# replay stale retained messages.
RETAINED_UP_CHANNELS = ("announce", "presence", "status", "hb")

# Mosquitto's wording for "that username is taken". Version-fragile on purpose: if an
# upgrade changes the phrasing, `ensure_client` raises `BrokerProvisioningError` and
# the enrollment answers 503 — loud, rather than silently leaving a client with the
# wrong password. That is the right direction to fail in.
ALREADY_EXISTS_MARKER = "already exists"
NOT_FOUND_MARKER = "not found"


@dataclass(frozen=True, slots=True)
class DynsecResponse:
    """One entry of the broker's `responses` array. `error` present means it refused."""

    command: str
    error: str | None
    data: dict[str, Any] | None = None


def new_correlation() -> str:
    """A fresh `correlationData` value for one command."""
    return uuid.uuid4().hex


def create_client_command(
    username: str, password: str, role: str, correlation: str
) -> dict[str, Any]:
    """`createClient` for `username` with `password` and exactly one role.

    `username` is the device id, unnormalised: the `%u` pattern ACLs in `mosquitto/acl`
    bind to it (`broker/provisioner.py`). `role` is deliberately empty — it exists only
    because this command requires a role name. No `clientid` key — see the module
    docstring.
    """
    return {
        "command": CREATE_CLIENT,
        "username": username,
        "password": password,
        "roles": [{"rolename": role}],
        "correlationData": correlation,
    }


def set_client_password_command(username: str, password: str, correlation: str) -> dict[str, Any]:
    """`setClientPassword` — the idempotent half, for a username that already exists."""
    return {
        "command": SET_CLIENT_PASSWORD,
        "username": username,
        "password": password,
        "correlationData": correlation,
    }


def enable_client_command(username: str, correlation: str) -> dict[str, Any]:
    """`enableClient` — a previously disabled client must not stay disabled."""
    return {
        "command": ENABLE_CLIENT,
        "username": username,
        "correlationData": correlation,
    }


def delete_client_command(username: str, correlation: str) -> dict[str, Any]:
    """`deleteClient` — remove a device's broker credential on decommission."""
    return {
        "command": DELETE_CLIENT,
        "username": username,
        "correlationData": correlation,
    }


def gateway_relay_role(gateway_id: str) -> str:
    """Canonical per-gateway dynsec role name (`gw-<gateway_id>`) holding per-child ACLs."""
    if not is_valid_device_id(gateway_id):
        raise ValueError(f"invalid gateway_id for dynsec role: {gateway_id!r}")
    return f"gw-{gateway_id}"


def child_relay_acls(child_id: str) -> tuple[tuple[str, str], ...]:
    """Exact per-child MQTT ACL triples a parent gateway needs (`V3-1`).

    Narrow by design: lets the gateway republish `child_id`'s `up/#` and subscribe/receive
    `child_id`'s `dn/#`, without ever granting `dn/#` publish or wildcard `+` access.
    """
    if not is_valid_device_id(child_id):
        raise ValueError(f"invalid child_id for dynsec ACL: {child_id!r}")
    return (
        ("publishClientSend", f"ff/v1/d/{child_id}/up/#"),
        ("subscribePattern", f"ff/v1/d/{child_id}/dn/#"),
        ("publishClientReceive", f"ff/v1/d/{child_id}/dn/#"),
    )


def create_role_command(rolename: str, correlation: str) -> dict[str, Any]:
    """`createRole` — create a named dynsec role."""
    return {"command": CREATE_ROLE, "rolename": rolename, "correlationData": correlation}


def delete_role_command(rolename: str, correlation: str) -> dict[str, Any]:
    """`deleteRole` — delete a named dynsec role."""
    return {"command": DELETE_ROLE, "rolename": rolename, "correlationData": correlation}


def add_role_acl_command(
    rolename: str, acltype: str, topic: str, *, allow: bool, correlation: str
) -> dict[str, Any]:
    """`addRoleACL` — add one literal/pattern topic rule to `rolename`."""
    return {
        "command": ADD_ROLE_ACL,
        "rolename": rolename,
        "acltype": acltype,
        "topic": topic,
        "allow": allow,
        "priority": -1,
        "correlationData": correlation,
    }


def remove_role_acl_command(
    rolename: str, acltype: str, topic: str, correlation: str
) -> dict[str, Any]:
    """`removeRoleACL` — remove one topic rule from `rolename`."""
    return {
        "command": REMOVE_ROLE_ACL,
        "rolename": rolename,
        "acltype": acltype,
        "topic": topic,
        "correlationData": correlation,
    }


def get_client_command(username: str, correlation: str) -> dict[str, Any]:
    """`getClient` — inspect a client's current role list before `addClientRole`."""
    return {"command": GET_CLIENT, "username": username, "correlationData": correlation}


def add_client_role_command(username: str, rolename: str, correlation: str) -> dict[str, Any]:
    """`addClientRole` — attach `rolename` to `username`."""
    return {
        "command": ADD_CLIENT_ROLE,
        "username": username,
        "rolename": rolename,
        "correlationData": correlation,
    }


def remove_client_role_command(username: str, rolename: str, correlation: str) -> dict[str, Any]:
    """`removeClientRole` — detach `rolename` from `username`."""
    return {
        "command": REMOVE_CLIENT_ROLE,
        "username": username,
        "rolename": rolename,
        "correlationData": correlation,
    }


def retained_up_topics(device_id: str) -> tuple[str, ...]:
    """The retained uplink topics (`RETAINED_UP_CHANNELS`) a decommissioned board's cleanup must clear."""
    return tuple(f"ff/v1/d/{device_id}/up/{ch}" for ch in RETAINED_UP_CHANNELS)


def encode_command(command: dict[str, Any]) -> bytes:
    """Wrap one command in dynsec's `{"commands": [...]}` envelope."""
    return json.dumps({"commands": [command]}).encode("utf-8")


def parse_response(raw: bytes, *, expect: str, correlation: str) -> DynsecResponse:
    """Read one dynsec reply, or raise `BrokerProvisioningError`.

    Raises on anything that means "this is not the answer to my command": undecodable
    JSON, a missing or empty `responses` array, a different `command`, or a
    `correlationData` that is not `correlation`. It does **not** raise on a present
    `error` — the caller branches on it.
    """
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BrokerProvisioningError(f"undecodable dynsec response: {type(exc).__name__}") from exc

    if not isinstance(body, dict):
        raise BrokerProvisioningError("dynsec response is not an object")

    responses = body.get("responses")
    if not isinstance(responses, list) or not responses:
        raise BrokerProvisioningError("dynsec response carries no responses array")

    entry = responses[0]
    if not isinstance(entry, dict):
        raise BrokerProvisioningError("dynsec response entry is not an object")

    command = entry.get("command")
    if command != expect:
        raise BrokerProvisioningError(f"dynsec response is for {command!r}, expected {expect!r}")

    echoed = entry.get("correlationData")
    if echoed != correlation:
        # A stale reply from a timed-out command. Reading it as this command's
        # success would hand a device a password the broker never stored.
        raise BrokerProvisioningError(f"dynsec response for {expect} has a stale correlationData")

    error = entry.get("error")
    raw_data = entry.get("data")
    data = raw_data if isinstance(raw_data, dict) else None
    return DynsecResponse(
        command=command,
        error=str(error) if error is not None else None,
        data=data,
    )


def is_already_exists(error: str) -> bool:
    """Does `error` mean "that username is taken"? Version-fragile — see the marker."""
    return ALREADY_EXISTS_MARKER in error.lower()


def is_not_found(error: str) -> bool:
    """Does `error` mean "that username does not exist"? Used for idempotent delete."""
    return NOT_FOUND_MARKER in error.lower()


class DynsecSession(Protocol):
    """One request/response round-trip against the dynsec control topic."""

    async def command(
        self, payload: dict[str, Any], *, expect: str, correlation: str
    ) -> DynsecResponse: ...

    async def clear_retained_up_topics(self, device_id: str, password: str) -> None: ...


class MqttDynsecSession:
    """A dynsec control session over one connected `aiomqtt.Client`.

    The client is already subscribed to `DYNSEC_RESPONSE_TOPIC` when this is
    constructed (`mqtt_dynsec_session` does it before yielding), because the reply
    goes only to the issuing client and a subscribe-after-publish loses it.
    """

    def __init__(
        self,
        client: aiomqtt.Client,
        messages: AsyncIterator[aiomqtt.Message],
        *,
        hostname: str = "localhost",
        port: int = 1883,
    ) -> None:
        self._client = client
        self._messages = messages
        self._hostname = hostname
        self._port = port

    async def command(
        self, payload: dict[str, Any], *, expect: str, correlation: str
    ) -> DynsecResponse:
        """Publish one command and return its parsed reply.

        Replies that do not match `correlation` are skipped rather than treated as the
        answer — a control topic can carry another worker's leftovers.
        """
        await self._client.publish(DYNSEC_CONTROL_TOPIC, encode_command(payload), qos=1)
        async for message in self._messages:
            raw = message.payload if isinstance(message.payload, bytes | bytearray) else b""
            body = bytes(raw)
            if correlation.encode("utf-8") not in body:
                logger.debug("skipping a dynsec reply that is not ours")
                continue
            return parse_response(body, expect=expect, correlation=correlation)
        raise BrokerProvisioningError(f"dynsec connection closed while awaiting {expect}")

    async def clear_retained_up_topics(self, device_id: str, password: str) -> None:
        """Clear `up/{announce,presence,status,hb}` retained messages as `device_id`.

        `mosquitto/acl` grants `pattern write ff/v1/d/%u/up/#` only to `%u == device_id`,
        so publishing zero-byte retained payloads under a one-time rotated password just
        before `deleteClient` clears the broker's retained store without widening any ACL.
        """
        async with aiomqtt.Client(
            hostname=self._hostname,
            port=self._port,
            identifier=f"fleetforge-decomm-{uuid.uuid4().hex[:8]}",
            username=device_id,
            password=password,
            clean_session=True,
        ) as device_client:
            for topic in retained_up_topics(device_id):
                await device_client.publish(topic, b"", qos=1, retain=True)


@contextlib.asynccontextmanager
async def mqtt_dynsec_session(settings: Settings) -> AsyncIterator[DynsecSession]:
    """One short-lived dynsec control connection.

    **One connection per call, deliberately not a long-lived client.** Enrollment
    happens ~25 times in v1's lifetime (`spec/prd.md` → *Capacity*); a persistent
    control client means one connection per uvicorn worker, reconnect logic, and
    another thing that can be silently disconnected while looking healthy. Please do
    not "optimise" this into a singleton.

    The identifier carries a random suffix: two workers sharing a client id kick each
    other off the broker mid-command, and the symptom is an intermittent 503.
    """
    async with aiomqtt.Client(
        hostname=settings.mqtt_host,
        port=settings.mqtt_port,
        identifier=f"fleetforge-api-dynsec-{uuid.uuid4().hex[:8]}",
        username=settings.mqtt_dynsec_username,
        password=settings.mqtt_dynsec_password,
    ) as client:
        # BEFORE any publish: the response is delivered only to the issuing client.
        await client.subscribe(DYNSEC_RESPONSE_TOPIC, qos=1)
        yield MqttDynsecSession(
            client,
            client.messages.__aiter__(),
            hostname=settings.mqtt_host,
            port=settings.mqtt_port,
        )


SessionFactory = Callable[[], AbstractAsyncContextManager[DynsecSession]]


class DynsecProvisioner:
    """`BrokerProvisioner` backed by Mosquitto's dynamic-security plugin.

    The session factory is injected so tests drive a fake session with no broker;
    `api/deps.get_broker_provisioner` supplies `mqtt_dynsec_session`.
    """

    def __init__(self, session_factory: SessionFactory, *, role: str, timeout_s: float) -> None:
        self._session_factory = session_factory
        self._role = role
        self._timeout_s = timeout_s

    async def ensure_client(self, device_id: str, password: str) -> bool:
        """Create-or-update `device_id`'s broker client. Idempotent, as the Protocol requires.

        Every exception the transport can produce (`TimeoutError`, `aiomqtt.MqttError`,
        `OSError`) becomes a `BrokerProvisioningError`: the router catches only that,
        and an `aiomqtt` exception escaping into a request handler is a 500 where a
        retriable 503 belongs.
        """
        try:
            async with asyncio.timeout(self._timeout_s), self._session_factory() as session:
                created = await self._create(session, device_id, password)
                if created:
                    return True
                # The username already exists — the grace-window retry, a re-flashed
                # board, or a reconcile. Make the stored credential match anyway.
                await self._run(
                    session,
                    set_client_password_command,
                    SET_CLIENT_PASSWORD,
                    device_id,
                    password,
                )
                await self._run(session, enable_client_command, ENABLE_CLIENT, device_id)
        except TimeoutError as exc:
            raise BrokerProvisioningError(
                f"dynsec timed out after {self._timeout_s}s provisioning {device_id}"
            ) from exc
        except (aiomqtt.MqttError, OSError) as exc:
            raise BrokerProvisioningError(
                f"dynsec transport failure provisioning {device_id}: {type(exc).__name__}"
            ) from exc
        return True

    async def remove_client(self, device_id: str) -> bool:
        """Delete `device_id`'s broker client and clear its retained `up/` topics.

        Idempotent: if `device_id` is already absent from dynsec, returns `True`.
        """
        try:
            async with asyncio.timeout(self._timeout_s), self._session_factory() as session:
                temp_password = generate_broker_password()
                correlation = new_correlation()
                pw_resp = await session.command(
                    set_client_password_command(device_id, temp_password, correlation),
                    expect=SET_CLIENT_PASSWORD,
                    correlation=correlation,
                )
                if pw_resp.error is None:
                    await self._run(session, enable_client_command, ENABLE_CLIENT, device_id)
                    await session.clear_retained_up_topics(device_id, temp_password)
                elif not is_not_found(pw_resp.error):
                    raise BrokerProvisioningError(
                        f"dynsec {SET_CLIENT_PASSWORD} refused: {pw_resp.error}"
                    )
                await self._delete(session, device_id)
        except TimeoutError as exc:
            raise BrokerProvisioningError(
                f"dynsec timed out after {self._timeout_s}s removing {device_id}"
            ) from exc
        except (aiomqtt.MqttError, OSError) as exc:
            raise BrokerProvisioningError(
                f"dynsec transport failure removing {device_id}: {type(exc).__name__}"
            ) from exc
        return True

    async def _delete(self, session: DynsecSession, device_id: str) -> None:
        """`deleteClient`; "not found" is idempotent success, anything else raises."""
        correlation = new_correlation()
        response = await session.command(
            delete_client_command(device_id, correlation),
            expect=DELETE_CLIENT,
            correlation=correlation,
        )
        if response.error is None or is_not_found(response.error):
            return
        raise BrokerProvisioningError(f"dynsec {DELETE_CLIENT} refused: {response.error}")

    async def _create(self, session: DynsecSession, device_id: str, password: str) -> bool:
        """`createClient`; `False` means "already exists", anything else raises."""
        correlation = new_correlation()
        response = await session.command(
            create_client_command(device_id, password, self._role, correlation),
            expect=CREATE_CLIENT,
            correlation=correlation,
        )
        if response.error is None:
            return True
        if is_already_exists(response.error):
            return False
        raise BrokerProvisioningError(f"dynsec {CREATE_CLIENT} refused: {response.error}")

    async def _run(
        self,
        session: DynsecSession,
        builder: Callable[..., dict[str, Any]],
        expect: str,
        *args: str,
    ) -> None:
        """Run one command that has no acceptable error."""
        correlation = new_correlation()
        response = await session.command(
            builder(*args, correlation), expect=expect, correlation=correlation
        )
        if response.error is not None:
            raise BrokerProvisioningError(f"dynsec {expect} refused: {response.error}")

    async def grant_gateway_child(self, gateway_id: str, child_id: str) -> bool:
        """Create/ensure `gw-<gateway_id>`, attach it to `gateway_id`, and grant `child_id` ACLs."""
        if not is_valid_device_id(gateway_id) or not is_valid_device_id(child_id):
            raise BrokerProvisioningError("invalid device_id for gateway child ACL grant")
        if gateway_id == child_id:
            raise BrokerProvisioningError("gateway_id and child_id must be distinct")

        role = gateway_relay_role(gateway_id)
        acls = child_relay_acls(child_id)
        try:
            async with asyncio.timeout(self._timeout_s), self._session_factory() as session:
                corr = new_correlation()
                resp = await session.command(
                    create_role_command(role, corr), expect=CREATE_ROLE, correlation=corr
                )
                if resp.error is not None and not is_already_exists(resp.error):
                    raise BrokerProvisioningError(f"dynsec {CREATE_ROLE} refused: {resp.error}")

                for acltype, topic in acls:
                    corr = new_correlation()
                    acl_resp = await session.command(
                        add_role_acl_command(role, acltype, topic, allow=True, correlation=corr),
                        expect=ADD_ROLE_ACL,
                        correlation=corr,
                    )
                    if acl_resp.error is not None and not is_already_exists(acl_resp.error):
                        raise BrokerProvisioningError(
                            f"dynsec {ADD_ROLE_ACL} refused: {acl_resp.error}"
                        )

                # Inspect current roles first: Mosquitto 2.0.22 answers duplicate `addClientRole`
                # with a generic "Internal error" instead of "already exists" (configure.sh).
                corr = new_correlation()
                client_resp = await session.command(
                    get_client_command(gateway_id, corr), expect=GET_CLIENT, correlation=corr
                )
                if client_resp.error is not None:
                    raise BrokerProvisioningError(
                        f"dynsec {GET_CLIENT} refused: {client_resp.error}"
                    )
                client_obj = (client_resp.data or {}).get("client")
                raw_roles = client_obj.get("roles") if isinstance(client_obj, dict) else []
                existing_roles = {
                    str(entry.get("rolename"))
                    for entry in (raw_roles if isinstance(raw_roles, list) else [])
                    if isinstance(entry, dict) and entry.get("rolename")
                }
                if role not in existing_roles:
                    await self._run(
                        session, add_client_role_command, ADD_CLIENT_ROLE, gateway_id, role
                    )
        except TimeoutError as exc:
            raise BrokerProvisioningError(
                f"dynsec timed out after {self._timeout_s}s granting {gateway_id} -> {child_id}"
            ) from exc
        except (aiomqtt.MqttError, OSError) as exc:
            raise BrokerProvisioningError(
                f"dynsec transport failure granting {gateway_id} -> {child_id}: {type(exc).__name__}"
            ) from exc
        return True

    async def revoke_gateway_child(self, gateway_id: str, child_id: str) -> bool:
        """Remove `child_id`'s relay ACL entries from `gw-<gateway_id>` idempotently."""
        if not is_valid_device_id(gateway_id) or not is_valid_device_id(child_id):
            raise BrokerProvisioningError("invalid device_id for gateway child ACL revoke")
        if gateway_id == child_id:
            return True

        role = gateway_relay_role(gateway_id)
        acls = child_relay_acls(child_id)
        try:
            async with asyncio.timeout(self._timeout_s), self._session_factory() as session:
                for acltype, topic in acls:
                    corr = new_correlation()
                    resp = await session.command(
                        remove_role_acl_command(role, acltype, topic, corr),
                        expect=REMOVE_ROLE_ACL,
                        correlation=corr,
                    )
                    if resp.error is not None and not is_not_found(resp.error):
                        raise BrokerProvisioningError(
                            f"dynsec {REMOVE_ROLE_ACL} refused: {resp.error}"
                        )
        except TimeoutError as exc:
            raise BrokerProvisioningError(
                f"dynsec timed out after {self._timeout_s}s revoking {gateway_id} -> {child_id}"
            ) from exc
        except (aiomqtt.MqttError, OSError) as exc:
            raise BrokerProvisioningError(
                f"dynsec transport failure revoking {gateway_id} -> {child_id}: {type(exc).__name__}"
            ) from exc
        return True

    async def delete_gateway_role(self, gateway_id: str) -> bool:
        """Delete `gw-<gateway_id>` idempotently so no stale child ACLs survive decommission/move."""
        if not is_valid_device_id(gateway_id):
            raise BrokerProvisioningError("invalid device_id for gateway role deletion")
        role = gateway_relay_role(gateway_id)
        try:
            async with asyncio.timeout(self._timeout_s), self._session_factory() as session:
                corr = new_correlation()
                resp = await session.command(
                    delete_role_command(role, corr), expect=DELETE_ROLE, correlation=corr
                )
                if resp.error is not None and not is_not_found(resp.error):
                    raise BrokerProvisioningError(f"dynsec {DELETE_ROLE} refused: {resp.error}")
        except TimeoutError as exc:
            raise BrokerProvisioningError(
                f"dynsec timed out after {self._timeout_s}s deleting role {role}"
            ) from exc
        except (aiomqtt.MqttError, OSError) as exc:
            raise BrokerProvisioningError(
                f"dynsec transport failure deleting role {role}: {type(exc).__name__}"
            ) from exc
        return True
