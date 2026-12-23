"""`SEP-2322` Multi Round-Trip Request (`MRTR`) confirmation tokens."""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import hmac
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from fleetforge.clock import now_utc
from fleetforge.config import Settings

_MRTR_DOMAIN_KEY = b"fleetforge-mcp-mrtr-v1"
_MAX_CLOCK_SKEW_S = 5


class MrtrNotConfiguredError(RuntimeError):
    """Raised when neither `MCP_MRTR_SECRET` nor `ARTIFACT_URL_SECRET` is configured."""


class MrtrVerificationError(ValueError):
    """Raised when an MRTR `requestState` or `inputResponses` confirmation fails verification."""

    def __init__(self, message: str, *, reason: str = "invalid") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class VerifiedRequestState:
    """Verified claims extracted from a signed MRTR `requestState`."""

    jti: str
    expires_at: dt.datetime


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    if not encoded or "=" in encoded:
        raise ValueError("invalid base64url segment")
    padded = encoded + ("=" * ((4 - len(encoded) % 4) % 4))
    return base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)


def canonical_args_sha256(args: Mapping[str, Any]) -> str:
    """Return the canonical lowercase SHA-256 hex digest of normalized tool arguments."""
    encoded = json.dumps(
        args,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def resolve_mrtr_secret(settings: Settings | None) -> bytes:
    """Derive the domain-separated HMAC key or fail closed via `MrtrNotConfiguredError`."""
    if settings is not None:
        for candidate in (settings.mcp_mrtr_secret, settings.artifact_url_secret):
            if candidate is not None and candidate.strip():
                return hmac.new(
                    candidate.strip().encode("utf-8"), _MRTR_DOMAIN_KEY, "sha256"
                ).digest()
    raise MrtrNotConfiguredError(
        "MCP MRTR confirmation secret is not configured: set MCP_MRTR_SECRET or ARTIFACT_URL_SECRET"
    )


def mint_request_state(
    *,
    key: bytes,
    token_id: uuid.UUID,
    project_id: uuid.UUID,
    tool_name: str,
    args_sha256: str,
    ttl_s: int,
    flow: Literal["direct", "task"] = "direct",
    task_id: uuid.UUID | None = None,
    now: dt.datetime | None = None,
    jti: str | None = None,
) -> tuple[str, str, dt.datetime]:
    """Mint a signed opaque `requestState` bound to caller token, project, tool, args, and flow."""
    current = now if now is not None else now_utc()
    iat = int(current.timestamp())
    exp = iat + int(ttl_s)
    nonce = jti or uuid.uuid4().hex
    payload = {
        "v": 1,
        "jti": nonce,
        "token_id": str(token_id),
        "project_id": str(project_id),
        "tool": tool_name,
        "args_sha256": args_sha256,
        "flow": flow,
        "task_id": str(task_id) if task_id is not None else None,
        "iat": iat,
        "exp": exp,
    }
    encoded_payload = _b64url_encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
            "utf-8"
        )
    )
    sig = hmac.new(key, encoded_payload.encode("ascii"), "sha256").digest()
    token = f"{encoded_payload}.{_b64url_encode(sig)}"
    return token, nonce, dt.datetime.fromtimestamp(exp, tz=dt.UTC)


def verify_request_state(
    *,
    key: bytes,
    request_state: Any,
    token_id: uuid.UUID,
    project_id: uuid.UUID,
    tool_name: str,
    args_sha256: str,
    flow: Literal["direct", "task"] = "direct",
    task_id: uuid.UUID | None = None,
    now: dt.datetime | None = None,
) -> VerifiedRequestState:
    """Verify HMAC signature, expiry, and exact binding of an MRTR `requestState`."""
    if not isinstance(request_state, str) or request_state.count(".") != 1:
        raise MrtrVerificationError("invalid requestState format", reason="invalid")
    encoded_payload, encoded_sig = request_state.split(".", 1)
    if not encoded_payload or not encoded_sig:
        raise MrtrVerificationError("invalid requestState format", reason="invalid")
    try:
        expected_sig = hmac.new(key, encoded_payload.encode("ascii"), "sha256").digest()
        provided_sig = _b64url_decode(encoded_sig)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise MrtrVerificationError("malformed requestState signature", reason="invalid") from None
    if not hmac.compare_digest(expected_sig, provided_sig):
        raise MrtrVerificationError("invalid requestState signature", reason="invalid")

    try:
        payload = json.loads(_b64url_decode(encoded_payload).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, binascii.Error, ValueError):
        raise MrtrVerificationError("corrupt requestState payload", reason="invalid") from None
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise MrtrVerificationError("unsupported requestState version", reason="invalid")

    jti = payload.get("jti")
    iat = payload.get("iat")
    exp = payload.get("exp")
    if not isinstance(jti, str) or not jti or type(iat) is not int or type(exp) is not int:
        raise MrtrVerificationError("invalid requestState claims", reason="invalid")

    now_ts = int((now if now is not None else now_utc()).timestamp())
    if iat > now_ts + _MAX_CLOCK_SKEW_S:
        raise MrtrVerificationError("requestState issued in the future", reason="invalid")
    if now_ts >= exp:
        raise MrtrVerificationError("requestState expired", reason="expired")

    expected_task_id = str(task_id) if task_id is not None else None
    if (
        payload.get("token_id") != str(token_id)
        or payload.get("project_id") != str(project_id)
        or payload.get("tool") != tool_name
        or payload.get("args_sha256") != args_sha256
        or payload.get("flow") != flow
        or payload.get("task_id") != expected_task_id
    ):
        raise MrtrVerificationError("requestState context mismatch", reason="mismatch")

    return VerifiedRequestState(jti=jti, expires_at=dt.datetime.fromtimestamp(exp, tz=dt.UTC))


def build_confirmation_input_requests(
    *,
    tool_name: str,
    project_slug: str,
    summary: str,
) -> dict[str, Any]:
    """Build the `SEP-2322` `inputRequests` form prompting explicit boolean confirmation."""
    return {
        "confirm": {
            "method": "elicitation/create",
            "params": {
                "mode": "form",
                "message": summary,
                "requestedSchema": {
                    "type": "object",
                    "properties": {
                        "confirmed": {
                            "type": "boolean",
                            "title": "Confirm production mutation",
                            "description": f"Approve {tool_name} on project {project_slug}",
                        }
                    },
                    "required": ["confirmed"],
                    "additionalProperties": False,
                },
            },
        }
    }


def parse_confirmation_response(input_responses: Any) -> Literal["accept", "decline", "cancel"]:
    """Validate `SEP-2322` `inputResponses.confirm` requiring strict boolean `confirmed=True`."""
    if not isinstance(input_responses, Mapping):
        raise MrtrVerificationError("inputResponses must be an object", reason="invalid")
    if set(input_responses.keys()) != {"confirm"}:
        raise MrtrVerificationError(
            "inputResponses must contain only the 'confirm' key", reason="invalid"
        )
    confirm = input_responses.get("confirm")
    if not isinstance(confirm, Mapping):
        raise MrtrVerificationError("inputResponses.confirm is required", reason="invalid")
    action = confirm.get("action")
    if action == "decline":
        return "decline"
    if action == "cancel":
        return "cancel"
    if action != "accept":
        raise MrtrVerificationError(
            "inputResponses.confirm.action must be 'accept', 'decline', or 'cancel'",
            reason="invalid",
        )
    content = confirm.get("content")
    if not isinstance(content, Mapping):
        raise MrtrVerificationError(
            "inputResponses.confirm.content must be an object", reason="invalid"
        )
    if set(content.keys()) != {"confirmed"}:
        raise MrtrVerificationError(
            "inputResponses.confirm.content must contain only 'confirmed'", reason="invalid"
        )
    confirmed = content.get("confirmed")
    if confirmed is True:
        return "accept"
    if confirmed is False:
        return "decline"
    raise MrtrVerificationError(
        "inputResponses.confirm.content.confirmed must be boolean true",
        reason="invalid",
    )
