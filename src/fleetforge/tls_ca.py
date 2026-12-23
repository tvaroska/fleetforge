"""X.509 local-CA TLS (`S-4`) and optional per-device mTLS (`S-3`) primitives.

Pure `cryptography` module with zero HTTP-layer or database imports. Uses ECDSA P-256
by default so a self-signed root CA PEM stays well under `MAX_FF_CFG_CA_PEM_BYTES`
(1023 bytes, matching `FF_CFG_MAX_CA_PEM = 1024` including NUL in `ff_cfg.h`).
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import ipaddress
import os
import re
import tempfile
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from fleetforge.identity import is_valid_device_id

MAX_FF_CFG_CA_PEM_BYTES = 1023
MAX_CSR_PEM_BYTES = 8192
MAX_CLIENT_CERT_HEADER_CHARS = 16_384
MIN_RSA_BITS = 2048
MAX_RSA_BITS = 4096
_CLOCK_SKEW = dt.timedelta(minutes=5)
_CRL_SKEW = dt.timedelta(minutes=1)
_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_ALLOWED_EC_CURVES = (ec.SECP256R1, ec.SECP384R1)

CaPrivateKey = ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey


class TlsError(ValueError):
    """Base error for invalid TLS/X.509 inputs."""


class TlsConfigError(TlsError):
    """Server-side CA configuration is missing, malformed, or mismatched."""


class CsrValidationError(TlsError):
    """A submitted device CSR failed parsing, signature, or key-strength validation."""


class ClientCertError(TlsError):
    """A presented device client certificate failed verification."""


@dataclass(frozen=True, slots=True)
class CaBundle:
    """Loaded CA certificate and optional matching signing private key."""

    cert: x509.Certificate
    cert_pem: str
    key: CaPrivateKey | None = None

    @property
    def can_sign(self) -> bool:
        return self.key is not None


@dataclass(frozen=True, slots=True)
class IssuedDeviceCert:
    """Signed per-device X.509 client certificate and metadata."""

    serial_hex: str
    fingerprint_sha256: str
    subject_cn: str
    cert_pem: str
    ca_cert_pem: str
    not_before: dt.datetime
    not_after: dt.datetime


@dataclass(frozen=True, slots=True)
class VerifiedClientCert:
    """Verified identity extracted from a proxy-forwarded client certificate."""

    device_id: str
    serial_hex: str
    fingerprint_sha256: str
    not_before: dt.datetime
    not_after: dt.datetime


@dataclass(frozen=True, slots=True)
class LocalTlsBundle:
    """Paths and metadata produced by `init_local_tls_dir` (`fleetforge tls init`)."""

    out_dir: Path
    ca_cert_path: Path
    ca_key_path: Path
    server_cert_path: Path
    server_key_path: Path
    fullchain_path: Path
    crl_path: Path
    ca_pem_bytes: int
    ca_fingerprint_sha256: str
    server_fingerprint_sha256: str
    dns_sans: tuple[str, ...]
    ip_sans: tuple[str, ...]
    reused_ca: bool


def _utc_now(now: dt.datetime | None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(dt.UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.UTC)
    return now.astimezone(dt.UTC)


def _cert_fingerprint_sha256(cert: x509.Certificate) -> str:
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def _serial_to_hex(serial_number: int) -> str:
    if serial_number <= 0:
        raise TlsError("certificate serial number must be positive")
    return f"{serial_number:x}"


def _encode_cert_pem(cert: x509.Certificate) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _encode_private_key_pem(key: CaPrivateKey) -> str:
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


def _public_key_der(pub: object) -> bytes:
    if isinstance(pub, ec.EllipticCurvePublicKey | rsa.RSAPublicKey):
        return pub.public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    raise TlsConfigError("unsupported CA public key type")


def _issuer_aki(ca_cert: x509.Certificate) -> x509.AuthorityKeyIdentifier:
    try:
        ski = ca_cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
        return x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski)
    except x509.ExtensionNotFound:
        pass
    pub = ca_cert.public_key()
    if isinstance(pub, ec.EllipticCurvePublicKey | rsa.RSAPublicKey):
        return x509.AuthorityKeyIdentifier.from_issuer_public_key(pub)
    raise TlsConfigError("unsupported CA public key type")


def _load_ca_private_key(ca_key_pem: str, ca_cert: x509.Certificate) -> CaPrivateKey:
    try:
        key_bytes = decode_pem_or_b64(ca_key_pem)
        loaded_key = serialization.load_pem_private_key(key_bytes, password=None)
    except (TlsConfigError, UnsupportedAlgorithm, ValueError, TypeError, UnicodeEncodeError) as exc:
        raise TlsConfigError("invalid CA private key PEM") from exc
    if isinstance(loaded_key, ec.EllipticCurvePrivateKey):
        if not isinstance(loaded_key.curve, _ALLOWED_EC_CURVES):
            raise TlsConfigError("CA EC key must use P-256 or P-384")
        key: CaPrivateKey = loaded_key
    elif isinstance(loaded_key, rsa.RSAPrivateKey):
        if loaded_key.key_size < MIN_RSA_BITS:
            raise TlsConfigError(f"CA RSA key must be at least {MIN_RSA_BITS} bits")
        key = loaded_key
    else:
        raise TlsConfigError("CA private key must be ECDSA (P-256/P-384) or RSA >= 2048")
    if _public_key_der(key.public_key()) != _public_key_der(ca_cert.public_key()):
        raise TlsConfigError("CA private key does not match CA certificate public key")
    return key


def decode_pem_or_b64(raw: str) -> bytes:
    """Decode raw PEM text or a base64-encoded PEM blob into ASCII bytes."""
    stripped = raw.strip()
    if not stripped:
        raise TlsConfigError("PEM value is empty")
    if "-----BEGIN " in stripped:
        return (stripped + "\n").encode("ascii")
    try:
        decoded = base64.b64decode(stripped, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TlsConfigError("value is neither PEM nor valid base64-encoded PEM") from exc
    if b"-----BEGIN " not in decoded:
        raise TlsConfigError("base64 payload does not contain a PEM block")
    return decoded


def load_ca_bundle(ca_cert_pem: str, ca_key_pem: str | None = None) -> CaBundle:
    """Load and validate a CA certificate and optional matching signing key."""
    try:
        cert_bytes = decode_pem_or_b64(ca_cert_pem)
        cert = x509.load_pem_x509_certificate(cert_bytes)
    except (TlsConfigError, UnsupportedAlgorithm, ValueError, UnicodeEncodeError) as exc:
        raise TlsConfigError("invalid CA certificate PEM") from exc

    try:
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    except x509.ExtensionNotFound as exc:
        raise TlsConfigError("CA certificate is missing BasicConstraints") from exc
    if not bc.ca:
        raise TlsConfigError("CA certificate does not have BasicConstraints CA=TRUE")

    key: CaPrivateKey | None = None
    if ca_key_pem is not None and ca_key_pem.strip():
        key = _load_ca_private_key(ca_key_pem, cert)

    return CaBundle(cert=cert, cert_pem=_encode_cert_pem(cert), key=key)


def _validate_common_name(common_name: str) -> str:
    cleaned = common_name.strip()
    if not cleaned or len(cleaned) > 64 or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise TlsError("common name must be 1..64 printable characters")
    return cleaned


def _validate_dns_name(raw: str) -> str:
    name = raw.strip().lower().rstrip(".")
    if not name or len(name) > 253:
        raise TlsError(f"invalid DNS SAN: {raw!r}")
    labels = name.split(".")
    for idx, label in enumerate(labels):
        if idx == 0 and label == "*" and len(labels) >= 3:
            continue
        if not _DNS_LABEL_RE.fullmatch(label):
            raise TlsError(f"invalid DNS SAN: {raw!r}")
    return name


def _normalize_sans(
    hosts: Sequence[str],
    ips: Sequence[str],
) -> tuple[list[str], list[ipaddress.IPv4Address | ipaddress.IPv6Address]]:
    dns_list: list[str] = []
    seen_dns: set[str] = set()
    for raw in hosts:
        if not raw.strip():
            continue
        name = _validate_dns_name(raw)
        if name not in seen_dns:
            seen_dns.add(name)
            dns_list.append(name)

    ip_list: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen_ip: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    for raw in ips:
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            addr = ipaddress.ip_address(stripped)
        except ValueError as exc:
            raise TlsError(f"invalid IP SAN: {raw!r}") from exc
        if addr not in seen_ip:
            seen_ip.add(addr)
            ip_list.append(addr)

    if not dns_list and not ip_list:
        raise TlsError("at least one DNS or IP Subject Alternative Name is required")
    return dns_list, ip_list


def generate_root_ca(
    *,
    common_name: str = "Fleetforge Local CA",
    valid_days: int = 3650,
    now: dt.datetime | None = None,
) -> tuple[str, str]:
    """Generate a compact ECDSA P-256 self-signed root CA `(cert_pem, key_pem)`."""
    if not 1 <= valid_days <= 7300:
        raise TlsError("CA validity must be between 1 and 7300 days")
    cn = _validate_common_name(common_name)
    ts = _utc_now(now)
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(ts - _CLOCK_SKEW)
        .not_valid_after(ts + dt.timedelta(days=valid_days))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(ski, critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), False)
        .sign(private_key=key, algorithm=hashes.SHA256())
    )
    cert_pem = _encode_cert_pem(cert)
    return cert_pem, _encode_private_key_pem(key)


def generate_server_leaf(
    *,
    ca_cert_pem: str,
    ca_key_pem: str,
    hosts: Sequence[str] = (),
    ips: Sequence[str] = (),
    common_name: str | None = None,
    valid_days: int = 397,
    now: dt.datetime | None = None,
) -> tuple[str, str]:
    """Generate an ECDSA P-256 server leaf `(cert_pem, key_pem)` with DNS/IP SANs."""
    if not 1 <= valid_days <= 3650:
        raise TlsError("leaf validity must be between 1 and 3650 days")
    ca = load_ca_bundle(ca_cert_pem, ca_key_pem)
    if ca.key is None:
        raise TlsConfigError("CA private key is required to sign a server leaf")
    dns_list, ip_list = _normalize_sans(hosts, ips)
    default_cn = dns_list[0] if dns_list else str(ip_list[0])
    if common_name is None and len(default_cn) > 64:
        default_cn = "fleetforge-server"
    cn = _validate_common_name(common_name or default_cn)
    ts = _utc_now(now)
    if ts < ca.cert.not_valid_before_utc:
        raise TlsConfigError("CA certificate is not yet valid")
    not_after = min(ts + dt.timedelta(days=valid_days), ca.cert.not_valid_after_utc)
    if not_after <= ts:
        raise TlsConfigError("CA certificate is expired or expires immediately")

    key = ec.generate_private_key(ec.SECP256R1())
    san_entries: list[x509.GeneralName] = [x509.DNSName(name) for name in dns_list]
    san_entries.extend(x509.IPAddress(addr) for addr in ip_list)

    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
        .issuer_name(ca.cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(ts - _CLOCK_SKEW)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=True,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(_issuer_aki(ca.cert), critical=False)
        .sign(private_key=ca.key, algorithm=hashes.SHA256())
    )
    return _encode_cert_pem(cert), _encode_private_key_pem(key)


def generate_device_csr(device_id: str) -> tuple[str, str]:
    """Generate an ECDSA P-256 device CSR `(csr_pem, private_key_pem)` for `device_id`."""
    if not is_valid_device_id(device_id):
        raise CsrValidationError("device_id must be 12 lowercase hex digits")
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, device_id)]))
        .sign(key, hashes.SHA256())
    )
    csr_pem = csr.public_bytes(serialization.Encoding.PEM).decode("ascii")
    return csr_pem, _encode_private_key_pem(key)


def _validate_csr_public_key(
    pub: object,
) -> ec.EllipticCurvePublicKey | rsa.RSAPublicKey:
    if isinstance(pub, ec.EllipticCurvePublicKey):
        if not isinstance(pub.curve, _ALLOWED_EC_CURVES):
            raise CsrValidationError("CSR EC public key must use P-256 or P-384")
        return pub
    if isinstance(pub, rsa.RSAPublicKey):
        if pub.key_size < MIN_RSA_BITS or pub.key_size > MAX_RSA_BITS:
            raise CsrValidationError(
                f"CSR RSA public key must be between {MIN_RSA_BITS} and {MAX_RSA_BITS} bits"
            )
        return pub
    raise CsrValidationError("CSR public key must be ECDSA (P-256/P-384) or RSA 2048..4096")


def validate_device_csr(csr_pem: str) -> ec.EllipticCurvePublicKey | rsa.RSAPublicKey:
    """Parse and validate a PEM PKCS#10 CSR and return its approved public key."""
    raw = csr_pem.encode("utf-8")
    if len(raw) > MAX_CSR_PEM_BYTES:
        raise CsrValidationError(f"CSR exceeds {MAX_CSR_PEM_BYTES} bytes")
    try:
        csr = x509.load_pem_x509_csr(raw)
        pub = _validate_csr_public_key(csr.public_key())
        sig_valid = csr.is_signature_valid
    except CsrValidationError:
        raise
    except (UnsupportedAlgorithm, ValueError, TypeError) as exc:
        raise CsrValidationError("CSR is not valid PEM PKCS#10") from exc
    if not sig_valid:
        raise CsrValidationError("CSR signature is invalid")
    return pub


def sign_device_csr(
    *,
    ca: CaBundle,
    csr_pem: str,
    device_id: str,
    ttl_days: int = 90,
    now: dt.datetime | None = None,
) -> IssuedDeviceCert:
    """Validate a device CSR and sign a `CLIENT_AUTH` leaf with `CN=<device_id>`.

    Caller-supplied CSR subject attributes and requested extensions are intentionally
    discarded so a device can never mint a CA cert, SAN, or another board's `CN`
    (Mosquitto `use_identity_as_username true` binds `%u` directly to `CN`).
    """
    if ca.key is None:
        raise TlsConfigError("CA private key is not configured for signing device CSRs")
    if not is_valid_device_id(device_id):
        raise CsrValidationError("device_id must be 12 lowercase hex digits")
    if not 1 <= ttl_days <= 3650:
        raise CsrValidationError("certificate TTL must be between 1 and 3650 days")

    pub = validate_device_csr(csr_pem)
    ts = _utc_now(now)
    if ts < ca.cert.not_valid_before_utc:
        raise TlsConfigError("CA certificate is not yet valid; cannot issue device certificate")
    not_before = ts - _CLOCK_SKEW
    not_after = min(ts + dt.timedelta(days=ttl_days), ca.cert.not_valid_after_utc)
    if not_after <= ts:
        raise TlsConfigError("CA certificate is expired; cannot issue device certificate")

    serial = x509.random_serial_number()
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, device_id)]))
        .issuer_name(ca.cert.subject)
        .public_key(pub)
        .serial_number(serial)
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=isinstance(pub, rsa.RSAPublicKey),
                data_encipherment=False,
                key_agreement=isinstance(pub, ec.EllipticCurvePublicKey),
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), critical=False)
        .add_extension(_issuer_aki(ca.cert), critical=False)
        .sign(private_key=ca.key, algorithm=hashes.SHA256())
    )
    return IssuedDeviceCert(
        serial_hex=_serial_to_hex(serial),
        fingerprint_sha256=_cert_fingerprint_sha256(cert),
        subject_cn=device_id,
        cert_pem=_encode_cert_pem(cert),
        ca_cert_pem=ca.cert_pem,
        not_before=cert.not_valid_before_utc,
        not_after=cert.not_valid_after_utc,
    )


def build_crl_pem(
    *,
    ca: CaBundle,
    revoked: Sequence[tuple[str, dt.datetime]],
    ttl_hours: int = 24,
    now: dt.datetime | None = None,
) -> str:
    """Build and sign a PEM-encoded X.509 CRL for all `(serial_hex, revoked_at)` pairs."""
    if ca.key is None:
        raise TlsConfigError("CA private key is required to sign a CRL")
    if not 1 <= ttl_hours <= 8760:
        raise TlsError("CRL TTL must be between 1 and 8760 hours")
    ts = _utc_now(now)
    crl_number = max(1, int(ts.timestamp() * 1_000_000))
    builder = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(ca.cert.subject)
        .last_update(ts - _CRL_SKEW)
        .next_update(ts + dt.timedelta(hours=ttl_hours))
        .add_extension(_issuer_aki(ca.cert), critical=False)
        .add_extension(x509.CRLNumber(crl_number), critical=False)
    )
    for serial_hex, revoked_at in revoked:
        serial_int = int(serial_hex, 16)
        rev_ts = _utc_now(revoked_at)
        entry = (
            x509.RevokedCertificateBuilder()
            .serial_number(serial_int)
            .revocation_date(rev_ts)
            .build()
        )
        builder = builder.add_revoked_certificate(entry)
    crl = builder.sign(private_key=ca.key, algorithm=hashes.SHA256())
    return crl.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _check_client_cert_profile(cert: x509.Certificate) -> str:
    try:
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    except x509.ExtensionNotFound:
        raise ClientCertError("client certificate lacks BasicConstraints") from None
    if bc.ca:
        raise ClientCertError("CA certificates are not valid device client certificates")

    try:
        eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except x509.ExtensionNotFound:
        raise ClientCertError("client certificate lacks ExtendedKeyUsage") from None
    if ExtendedKeyUsageOID.CLIENT_AUTH not in eku:
        raise ClientCertError("client certificate lacks clientAuth ExtendedKeyUsage")

    cn_attrs = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if len(cn_attrs) != 1 or not isinstance(cn_attrs[0].value, str):
        raise ClientCertError("client certificate must carry exactly one CN")
    device_id = cn_attrs[0].value
    if not is_valid_device_id(device_id):
        raise ClientCertError("client certificate CN is not a valid device_id")
    return device_id


def parse_and_verify_client_cert(
    *,
    raw_cert_header: str,
    ca_cert: x509.Certificate,
    now: dt.datetime | None = None,
) -> VerifiedClientCert:
    """Parse a raw or URL-escaped PEM client cert and verify it against `ca_cert`."""
    if not raw_cert_header or len(raw_cert_header) > MAX_CLIENT_CERT_HEADER_CHARS:
        raise ClientCertError("missing or oversized client certificate header")
    pem_text = urllib.parse.unquote(raw_cert_header) if "%" in raw_cert_header else raw_cert_header
    if len(pem_text) > MAX_CLIENT_CERT_HEADER_CHARS:
        raise ClientCertError("decoded client certificate exceeds size cap")
    try:
        cert = x509.load_pem_x509_certificate(pem_text.encode("ascii"))
    except (UnsupportedAlgorithm, ValueError, UnicodeEncodeError) as exc:
        raise ClientCertError("client certificate is not valid PEM X.509") from exc

    try:
        cert.verify_directly_issued_by(ca_cert)
    except (InvalidSignature, UnsupportedAlgorithm, ValueError, TypeError) as exc:
        raise ClientCertError("client certificate was not issued by the configured CA") from exc

    ts = _utc_now(now)
    if ts < ca_cert.not_valid_before_utc or ts > ca_cert.not_valid_after_utc:
        raise ClientCertError("configured CA certificate is outside its validity window")
    if ts < cert.not_valid_before_utc or ts > cert.not_valid_after_utc:
        raise ClientCertError("client certificate is outside its validity window")

    device_id = _check_client_cert_profile(cert)
    try:
        serial_hex = _serial_to_hex(cert.serial_number)
    except TlsError as exc:
        raise ClientCertError("client certificate has an invalid serial number") from exc

    return VerifiedClientCert(
        device_id=device_id,
        serial_hex=serial_hex,
        fingerprint_sha256=_cert_fingerprint_sha256(cert),
        not_before=cert.not_valid_before_utc,
        not_after=cert.not_valid_after_utc,
    )


def _write_atomic(path: Path, data: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp avoids PID-1 collisions across replicas and uses O_CREAT|O_EXCL (no symlink follow).
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        encoded = data.encode("ascii")
        view = memoryview(encoded)
        written = 0
        while written < len(encoded):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


def write_crl_atomic(path: Path, crl_pem: str) -> None:
    """Atomically write a PEM CRL file readable by Mosquitto and nginx (`0644`)."""
    _write_atomic(path, crl_pem, 0o644)


def _resolve_ca_for_init(
    out_dir: Path,
    all_paths: Sequence[Path],
    leaf_paths: Sequence[Path],
    *,
    ca_cn: str,
    ca_days: int,
    force: bool,
    reuse_ca: bool,
    now: dt.datetime | None,
) -> tuple[CaBundle, str, str, bool]:
    ca_cert_path, ca_key_path = out_dir / "ca.pem", out_dir / "ca.key"
    if reuse_ca and ca_cert_path.is_file() and ca_key_path.is_file():
        if not force:
            leaf_existing = [p.name for p in leaf_paths if p.exists()]
            if leaf_existing:
                raise TlsError(
                    f"refusing to overwrite existing leaf files in {out_dir}: "
                    f"{', '.join(leaf_existing)} (pass --force with --reuse-ca)"
                )
        try:
            ca_cert_pem = ca_cert_path.read_text(encoding="ascii")
            ca_key_pem = ca_key_path.read_text(encoding="ascii")
        except UnicodeDecodeError as exc:
            raise TlsConfigError("existing ca.pem/ca.key must be ASCII PEM") from exc
        return load_ca_bundle(ca_cert_pem, ca_key_pem), ca_cert_pem, ca_key_pem, True

    if reuse_ca:
        raise TlsError("--reuse-ca requires both ca.pem and ca.key to exist")
    existing = [p.name for p in all_paths if p.exists()]
    if existing and not force:
        raise TlsError(
            f"refusing to overwrite existing TLS files in {out_dir}: "
            f"{', '.join(existing)} (pass --force or --reuse-ca)"
        )
    ca_cert_pem, ca_key_pem = generate_root_ca(common_name=ca_cn, valid_days=ca_days, now=now)
    return load_ca_bundle(ca_cert_pem, ca_key_pem), ca_cert_pem, ca_key_pem, False


def init_local_tls_dir(
    out_dir: Path,
    *,
    hosts: Sequence[str] = ("localhost",),
    ips: Sequence[str] = ("127.0.0.1",),
    ca_cn: str = "Fleetforge Local CA",
    ca_days: int = 3650,
    leaf_days: int = 397,
    force: bool = False,
    reuse_ca: bool = False,
    now: dt.datetime | None = None,
) -> LocalTlsBundle:
    """Generate a local root CA, SAN server leaf, fullchain, and initial empty CRL."""
    dns_list, ip_list = _normalize_sans(hosts, ips)
    ca_cert_path = out_dir / "ca.pem"
    ca_key_path = out_dir / "ca.key"
    server_cert_path = out_dir / "server.pem"
    server_key_path = out_dir / "server.key"
    fullchain_path = out_dir / "fullchain.pem"
    crl_dir = out_dir / "crl"
    crl_path = crl_dir / "crl.pem"

    ca_bundle, ca_cert_pem, ca_key_pem, reused_ca = _resolve_ca_for_init(
        out_dir,
        (ca_cert_path, ca_key_path, server_cert_path, server_key_path, fullchain_path, crl_path),
        (server_cert_path, server_key_path, fullchain_path),
        ca_cn=ca_cn,
        ca_days=ca_days,
        force=force,
        reuse_ca=reuse_ca,
        now=now,
    )

    ca_pem_bytes = len(ca_cert_pem.encode("utf-8"))
    if ca_pem_bytes > MAX_FF_CFG_CA_PEM_BYTES:
        raise TlsError(
            f"CA certificate PEM is {ca_pem_bytes} bytes, exceeding the "
            f"{MAX_FF_CFG_CA_PEM_BYTES}-byte ff_cfg trust-anchor cap; shorten --ca-cn"
        )

    server_cert_pem, server_key_pem = generate_server_leaf(
        ca_cert_pem=ca_cert_pem,
        ca_key_pem=ca_key_pem,
        hosts=dns_list,
        ips=[str(a) for a in ip_list],
        valid_days=leaf_days,
        now=now,
    )
    server_cert = x509.load_pem_x509_certificate(server_cert_pem.encode("ascii"))
    crl_pem = build_crl_pem(ca=ca_bundle, revoked=(), ttl_hours=24 * 30, now=now)

    created_dir = not out_dir.exists()
    out_dir.mkdir(parents=True, exist_ok=True)
    if created_dir:
        os.chmod(out_dir, 0o700)
    created_crl_dir = not crl_dir.exists()
    crl_dir.mkdir(parents=True, exist_ok=True)
    if created_crl_dir:
        os.chmod(crl_dir, 0o755)  # noqa: S103 - public CRL dir read by non-root mosquitto UID 1883

    if not reused_ca:
        _write_atomic(ca_key_path, ca_key_pem, 0o600)
        _write_atomic(ca_cert_path, ca_cert_pem, 0o644)
    _write_atomic(server_key_path, server_key_pem, 0o600)
    _write_atomic(server_cert_path, server_cert_pem, 0o644)
    _write_atomic(fullchain_path, server_cert_pem + ca_cert_pem, 0o644)
    if not reused_ca or not crl_path.exists():
        _write_atomic(crl_path, crl_pem, 0o644)

    return LocalTlsBundle(
        out_dir=out_dir,
        ca_cert_path=ca_cert_path,
        ca_key_path=ca_key_path,
        server_cert_path=server_cert_path,
        server_key_path=server_key_path,
        fullchain_path=fullchain_path,
        crl_path=crl_path,
        ca_pem_bytes=ca_pem_bytes,
        ca_fingerprint_sha256=_cert_fingerprint_sha256(ca_bundle.cert),
        server_fingerprint_sha256=_cert_fingerprint_sha256(server_cert),
        dns_sans=tuple(dns_list),
        ip_sans=tuple(str(a) for a in ip_list),
        reused_ca=reused_ca,
    )
