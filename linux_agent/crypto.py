"""ECDSA P-256 artifact signature verification and streaming SHA-256 helpers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Sequence
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

SIG_SCHEME = "ecdsa-p256-sha256"
SIG_PREFIX = f"{SIG_SCHEME}:"
MAX_SIG_LEN = 159

_SIG_RE = re.compile(r"\Aecdsa-p256-sha256:[A-Za-z0-9+/]{80,120}={0,2}\Z")
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_PEM_BEGIN = "-----BEGIN PUBLIC KEY-----"
_PEM_END = "-----END PUBLIC KEY-----"


def _normalize_strict_pem(raw: str) -> bytes:
    if not isinstance(raw, str) or not raw.isascii():
        raise ValueError("public key PEM must be ASCII text")
    text = raw.strip()
    if "\\n" in text and "\n" not in text:
        text = text.replace("\\n", "\n")
    if not text.startswith(_PEM_BEGIN) or not text.endswith(_PEM_END):
        raise ValueError("public key PEM must contain a single SubjectPublicKeyInfo block")
    if text.count(_PEM_BEGIN) != 1 or text.count(_PEM_END) != 1:
        raise ValueError("public key PEM must not contain multiple blocks or trailing data")
    return (text + "\n").encode("ascii")


def load_public_key(raw_pem: str) -> ec.EllipticCurvePublicKey:
    """Parse and validate an ECDSA P-256 (`SECP256R1`) SubjectPublicKeyInfo PEM."""
    pem_bytes = _normalize_strict_pem(raw_pem)
    key = serialization.load_pem_public_key(pem_bytes)
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("public key must be an ECDSA P-256 (SECP256R1) key")
    return key


def parse_public_key_ring(keys_pem: Sequence[str]) -> tuple[ec.EllipticCurvePublicKey, ...]:
    """Validate every public key in the rotation ring and return parsed P-256 keys."""
    if not keys_pem:
        raise ValueError("public key ring must contain at least one P-256 public key")
    return tuple(load_public_key(item) for item in keys_pem)


def is_valid_sig_format(sig: object) -> bool:
    """Return True when `sig` is `ecdsa-p256-sha256:<base64_der>` with a valid DER header."""
    if not isinstance(sig, str) or not sig.isascii() or len(sig) > MAX_SIG_LEN:
        return False
    if not _SIG_RE.fullmatch(sig):
        return False
    b64_part = sig.removeprefix(SIG_PREFIX)
    try:
        der = base64.b64decode(b64_part, validate=True)
    except binascii.Error:
        return False
    # ASN.1 DER SEQUENCE header (0x30) + 1-byte length covering exact payload size.
    if not (8 <= len(der) <= 80) or der[0] != 0x30:
        return False
    return der[1] + 2 == len(der)


def verify_digest(
    sha256_hex: str,
    sig: str | None,
    public_keys_pem: Sequence[str],
    *,
    require_signature: bool = True,
) -> tuple[bool, str | None]:
    """Verify `ecdsa-p256-sha256` signature over the 32-byte digest via `Prehashed(SHA256)`."""
    if not isinstance(sha256_hex, str) or not _SHA256_RE.fullmatch(sha256_hex):
        return False, "artifact sha256 malformed"
    if sig is None:
        if require_signature:
            return False, "signature missing"
        return True, None
    if not is_valid_sig_format(sig):
        return False, "artifact sig malformed"
    if not public_keys_pem:
        return False, "no trusted public keys configured"

    try:
        ring = parse_public_key_ring(public_keys_pem)
    except ValueError:
        return False, "trusted public key malformed"

    der_sig = base64.b64decode(sig.removeprefix(SIG_PREFIX))
    digest_bytes = bytes.fromhex(sha256_hex)
    for pub in ring:
        try:
            pub.verify(der_sig, digest_bytes, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
            return True, None
        except InvalidSignature:
            continue
    return False, "signature invalid"


def sha256_file(path: Path, *, chunk_size: int = 65536) -> str:
    """Stream `path` from disk and return its lowercase hex SHA-256 digest."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()
