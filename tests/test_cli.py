"""Tests for `fleetforge tls init` (`S-4`), `tls_ca` primitives (`S-3`/`S-4`), and local-CA
HTTPS + `ff_cfg.c` trust-anchor round-trip (including host-`gcc` verification).
"""

from __future__ import annotations

import base64
import datetime as dt
import http.server
import importlib.util
import json
import shutil
import ssl
import subprocess
import threading
import urllib.error
import urllib.parse
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from scripts.selftest_window_e2e import _parse_cli_args
from scripts.selftest_window_helpers import Api, Board, SetupError, start_board

from fleetforge import cli
from fleetforge.tls_ca import (
    MAX_FF_CFG_CA_PEM_BYTES,
    ClientCertError,
    CsrValidationError,
    TlsConfigError,
    build_crl_pem,
    decode_pem_or_b64,
    generate_device_csr,
    generate_root_ca,
    generate_server_leaf,
    load_ca_bundle,
    parse_and_verify_client_cert,
    sign_device_csr,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FF_CFG_PY = REPO_ROOT / "agent" / "tools" / "ff_cfg.py"
FF_CFG_C = REPO_ROOT / "agent" / "components" / "fleetforge" / "src" / "ff_cfg.c"
COMP_INC = REPO_ROOT / "agent" / "components" / "fleetforge" / "include"
COMP_SRC = REPO_ROOT / "agent" / "components" / "fleetforge" / "src"


def _load_ff_cfg() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ff_cfg_cli_test", FF_CFG_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.unit
def test_cli_tls_init_generates_bundle_permissions_and_reuse_ca(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir = tmp_path / "tls"
    rc = cli.main(
        [
            "tls",
            "init",
            "--out-dir",
            str(out_dir),
            "--host",
            "fleetforge.local",
            "--ip",
            "192.168.1.50",
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "PRIVATE KEY" not in captured.out
    assert "PRIVATE KEY" not in captured.err
    meta = json.loads(captured.out)
    assert meta["reused_ca"] is False
    assert meta["ca_pem_bytes"] <= MAX_FF_CFG_CA_PEM_BYTES
    assert meta["dns_sans"] == ["fleetforge.local", "localhost"]
    assert meta["ip_sans"] == ["192.168.1.50", "127.0.0.1"]

    assert (out_dir.stat().st_mode & 0o777) == 0o700
    assert ((out_dir / "crl").stat().st_mode & 0o777) == 0o755
    for key_name in ("ca.key", "server.key"):
        assert ((out_dir / key_name).stat().st_mode & 0o777) == 0o600
    for pub_name in ("ca.pem", "server.pem", "fullchain.pem", "crl/crl.pem"):
        assert ((out_dir / pub_name).stat().st_mode & 0o777) == 0o644

    ca_pem = (out_dir / "ca.pem").read_text(encoding="ascii")
    ca_cert = x509.load_pem_x509_certificate(ca_pem.encode("ascii"))
    server_cert = x509.load_pem_x509_certificate((out_dir / "server.pem").read_bytes())
    server_cert.verify_directly_issued_by(ca_cert)
    san = server_cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["fleetforge.local", "localhost"]
    assert [str(a) for a in san.get_values_for_type(x509.IPAddress)] == [
        "192.168.1.50",
        "127.0.0.1",
    ]
    crl = x509.load_pem_x509_crl((out_dir / "crl" / "crl.pem").read_bytes())
    assert crl.is_signature_valid(ca_cert.public_key())  # type: ignore[arg-type]
    assert crl.extensions.get_extension_for_class(x509.CRLNumber).value.crl_number >= 1
    assert list(crl) == []

    # Refuses overwrite without --force.
    assert cli.main(["tls", "init", "--out-dir", str(out_dir)]) == 1
    assert "refusing to overwrite" in capsys.readouterr().err

    # Refuses --reuse-ca without --force when leaf exists.
    assert cli.main(["tls", "init", "--out-dir", str(out_dir), "--reuse-ca"]) == 1
    assert "refusing to overwrite" in capsys.readouterr().err

    # --reuse-ca --force keeps CA and rotates leaf; human output includes ff_cfg hint, no keys.
    rc2 = cli.main(
        [
            "tls",
            "init",
            "--out-dir",
            str(out_dir),
            "--ip",
            "10.0.2.2",
            "--no-default-sans",
            "--reuse-ca",
            "--force",
        ]
    )
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "CA reused" in out2
    assert "ff_cfg.py --ca" in out2
    assert "PRIVATE KEY" not in out2
    assert (out_dir / "ca.pem").read_text(encoding="ascii") == ca_pem
    new_server = x509.load_pem_x509_certificate((out_dir / "server.pem").read_bytes())
    assert new_server.serial_number != server_cert.serial_number
    new_server.verify_directly_issued_by(ca_cert)
    new_san = new_server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert new_san.get_values_for_type(x509.DNSName) == []
    assert [str(a) for a in new_san.get_values_for_type(x509.IPAddress)] == ["10.0.2.2"]

    # Invalid IP / DNS / empty SANs / missing --reuse-ca rejected cleanly.
    bad_dir = tmp_path / "bad"
    assert cli.main(["tls", "init", "--out-dir", str(bad_dir), "--ip", "not-an-ip"]) == 1
    assert cli.main(["tls", "init", "--out-dir", str(bad_dir), "--host", "bad host!"]) == 1
    assert cli.main(["tls", "init", "--out-dir", str(bad_dir), "--no-default-sans"]) == 1
    assert cli.main(["tls", "init", "--out-dir", str(bad_dir), "--reuse-ca"]) == 1
    assert not bad_dir.exists()


@pytest.mark.unit
def test_local_ca_loopback_https_with_selftest_window_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "tls"
    assert cli.main(["tls", "init", "--out-dir", str(out_dir), "--json"]) == 0

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"status": "ok", "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    srv_ctx.load_cert_chain(
        certfile=str(out_dir / "fullchain.pem"),
        keyfile=str(out_dir / "server.key"),
    )
    server.socket = srv_ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"https://127.0.0.1:{port}"
        trusted = Api(base=base, ca_cert=str(out_dir / "ca.pem"))
        status, body, _ = trusted.http("GET", "/v1/healthz")
        assert status == 200
        assert body == {"status": "ok", "path": "/v1/healthz"}

        untrusted = Api(base=base)
        with pytest.raises(urllib.error.URLError):
            untrusted.http("GET", "/v1/healthz")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    # _parse_cli_args accepts --ca-cert and FF_CA_CERT and rejects missing files.
    monkeypatch.delenv("FF_CA_CERT", raising=False)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    parsed_base, parsed_out, parsed_ca = _parse_cli_args(
        ["https://127.0.0.1:8443", str(tmp_path / "out"), "--ca-cert", str(out_dir / "ca.pem")]
    )
    assert parsed_base == "https://127.0.0.1:8443"
    assert parsed_out == tmp_path / "out"
    assert parsed_ca == str(out_dir / "ca.pem")
    with pytest.raises(SetupError, match="not found"):
        _parse_cli_args(["--ca-cert", str(tmp_path / "missing.pem")])

    # start_board propagates SSL_CERT_FILE and FF_CA_CERT to the simulator subprocess.
    seen_env: dict[str, str] = {}

    class _DummyProc:
        pass

    def _fake_popen(argv: Any, **kwargs: Any) -> _DummyProc:
        del argv
        seen_env.update(kwargs["env"])
        return _DummyProc()

    monkeypatch.setattr("scripts.selftest_window_helpers.subprocess.Popen", _fake_popen)
    board = Board("V", "swv", [], tmp_path / "sim.log")
    start_board(board, "https://127.0.0.1:8443", "1.0.0", "pw", ca_cert=str(out_dir / "ca.pem"))
    assert seen_env["SSL_CERT_FILE"] == str(out_dir / "ca.pem")
    assert seen_env["FF_CA_CERT"] == str(out_dir / "ca.pem")


@pytest.mark.unit
def test_tls_ca_csr_signing_strips_spoofed_claims_and_rejects_weak_keys() -> None:
    ca_pem, ca_key = generate_root_ca(common_name="Unit CA")
    # Base64-encoded PEM round-trips for single-line .env storage.
    b64_cert = base64.b64encode(ca_pem.encode("ascii")).decode("ascii")
    b64_key = base64.b64encode(ca_key.encode("ascii")).decode("ascii")
    assert b"BEGIN CERTIFICATE" in decode_pem_or_b64(b64_cert)
    ca = load_ca_bundle(b64_cert, b64_key)
    assert ca.can_sign

    # Mismatched key and non-CA cert rejected.
    _, other_key = generate_root_ca(common_name="Other CA")
    with pytest.raises(TlsConfigError, match="does not match"):
        load_ca_bundle(ca_pem, other_key)
    leaf_pem, leaf_key = generate_server_leaf(
        ca_cert_pem=ca_pem, ca_key_pem=ca_key, hosts=["localhost"]
    )
    with pytest.raises(TlsConfigError, match="CA=TRUE"):
        load_ca_bundle(leaf_pem, leaf_key)

    # Spoofed CSR requesting another CN, CA=TRUE, serverAuth, and SAN is stripped.
    dev_key = ec.generate_private_key(ec.SECP256R1())
    spoof_csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(
            x509.Name(
                [
                    x509.NameAttribute(NameOID.COMMON_NAME, "ffffffffffff"),
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Evil"),
                ]
            )
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("evil.test")]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(dev_key, hashes.SHA256())
    )
    spoof_pem = spoof_csr.public_bytes(serialization.Encoding.PEM).decode("ascii")
    issued = sign_device_csr(ca=ca, csr_pem=spoof_pem, device_id="a4cf12b3de01", ttl_days=30)
    assert issued.subject_cn == "a4cf12b3de01"
    cert = x509.load_pem_x509_certificate(issued.cert_pem.encode("ascii"))
    assert [a.value for a in cert.subject] == ["a4cf12b3de01"]
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    assert list(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [
        ExtendedKeyUsageOID.CLIENT_AUTH
    ]
    with pytest.raises(x509.ExtensionNotFound):
        cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)

    # Verify both raw and nginx URL-escaped client cert headers.
    verified = parse_and_verify_client_cert(
        raw_cert_header=urllib.parse.quote(issued.cert_pem), ca_cert=ca.cert
    )
    assert verified.device_id == "a4cf12b3de01"
    assert verified.serial_hex == issued.serial_hex
    assert verified.fingerprint_sha256 == issued.fingerprint_sha256

    # Reject CA cert, serverAuth cert, and expired cert.
    with pytest.raises(ClientCertError, match="CA certificates"):
        parse_and_verify_client_cert(raw_cert_header=ca_pem, ca_cert=ca.cert)
    with pytest.raises(ClientCertError, match="clientAuth"):
        parse_and_verify_client_cert(raw_cert_header=leaf_pem, ca_cert=ca.cert)
    with pytest.raises(ClientCertError, match="validity"):
        parse_and_verify_client_cert(
            raw_cert_header=issued.cert_pem,
            ca_cert=ca.cert,
            now=issued.not_after + dt.timedelta(seconds=1),
        )

    # Reject weak RSA-1024, unsupported curve, Ed25519, and invalid CSR signature.
    weak_rsa = rsa.generate_private_key(public_exponent=65537, key_size=1024)  # noqa: S505
    weak_csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "a4cf12b3de01")]))
        .sign(weak_rsa, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
        .decode("ascii")
    )
    with pytest.raises(CsrValidationError, match="2048"):
        sign_device_csr(ca=ca, csr_pem=weak_csr, device_id="a4cf12b3de01")

    ed_key = ed25519.Ed25519PrivateKey.generate()
    ed_csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "a4cf12b3de01")]))
        .sign(ed_key, None)
        .public_bytes(serialization.Encoding.PEM)
        .decode("ascii")
    )
    with pytest.raises(CsrValidationError, match="ECDSA"):
        sign_device_csr(ca=ca, csr_pem=ed_csr, device_id="a4cf12b3de01")

    p224_key = ec.generate_private_key(ec.SECP224R1())
    p224_csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "a4cf12b3de01")]))
        .sign(p224_key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
        .decode("ascii")
    )
    with pytest.raises(CsrValidationError, match="P-256 or P-384"):
        sign_device_csr(ca=ca, csr_pem=p224_csr, device_id="a4cf12b3de01")

    good_csr, _ = generate_device_csr("a4cf12b3de01")
    der = bytearray(
        x509.load_pem_x509_csr(good_csr.encode()).public_bytes(serialization.Encoding.DER)
    )
    der[-1] ^= 0x01
    tampered_pem = (
        "-----BEGIN CERTIFICATE REQUEST-----\n"
        + base64.encodebytes(bytes(der)).decode("ascii")
        + "-----END CERTIFICATE REQUEST-----\n"
    )
    with pytest.raises(CsrValidationError, match="signature"):
        sign_device_csr(ca=ca, csr_pem=tampered_pem, device_id="a4cf12b3de01")

    # CRL contains revoked serial, CRLNumber extension, and verifies against CA.
    now = dt.datetime.now(dt.UTC)
    crl_pem = build_crl_pem(ca=ca, revoked=[(issued.serial_hex, now)], ttl_hours=24, now=now)
    crl = x509.load_pem_x509_crl(crl_pem.encode("ascii"))
    assert crl.get_revoked_certificate_by_serial_number(int(issued.serial_hex, 16)) is not None
    assert crl.extensions.get_extension_for_class(x509.CRLNumber).value.crl_number >= 1

    # Expired CA is rejected even if a leaf certificate's own window is still open.
    past = now - dt.timedelta(days=10)
    exp_ca_pem, exp_ca_key_pem = generate_root_ca(common_name="Expired CA", valid_days=1, now=past)
    exp_ca = load_ca_bundle(exp_ca_pem, exp_ca_key_pem)
    assert exp_ca.key is not None
    still_open_leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "a4cf12b3de01")]))
        .issuer_name(exp_ca.cert.subject)
        .public_key(dev_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(past)
        .not_valid_after(now + dt.timedelta(days=10))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .sign(private_key=exp_ca.key, algorithm=hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
        .decode("ascii")
    )
    with pytest.raises(ClientCertError, match="configured CA certificate"):
        parse_and_verify_client_cert(raw_cert_header=still_open_leaf, ca_cert=exp_ca.cert, now=now)


@pytest.mark.unit
def test_ff_cfg_c_host_gcc_decodes_local_ca_and_same_origin(tmp_path: Path) -> None:
    gcc = shutil.which("gcc")
    assert gcc is not None, "gcc is required for host firmware unit tests"

    tls_dir = tmp_path / "tls"
    assert cli.main(["tls", "init", "--out-dir", str(tls_dir), "--json"]) == 0
    ca_pem = (tls_dir / "ca.pem").read_text(encoding="ascii")

    ff_cfg = _load_ff_cfg()
    good_blob = tmp_path / "good.bin"
    assert (
        ff_cfg.main(
            [
                "--out",
                str(good_blob),
                "--api-base",
                "https://192.168.1.50:8443",
                "--mqtt-uri",
                "mqtts://192.168.1.50:8884",
                "--link",
                "ethernet",
                "--ca",
                str(tls_dir / "ca.pem"),
            ]
        )
        == 0
    )
    plain_blob = tmp_path / "plain.bin"
    plain_blob.write_bytes(
        ff_cfg.encode(
            {"api_base": "https://a.test", "mqtt_uri": "mqtts://a.test:8883", "link": "ethernet"}
        )
    )
    priv_blob = tmp_path / "priv.bin"
    priv_blob.write_bytes(
        ff_cfg.encode(
            {
                "api_base": "https://a.test",
                "mqtt_uri": "mqtts://a.test:8883",
                "link": "ethernet",
                "ca": "-----BEGIN PRIVATE KEY-----\nAA==\n-----END PRIVATE KEY-----\n",
            }
        )
    )
    big_blob = tmp_path / "big.bin"
    big_blob.write_bytes(
        ff_cfg.encode(
            {
                "api_base": "https://a.test",
                "mqtt_uri": "mqtts://a.test:8883",
                "link": "ethernet",
                "ca": "-----BEGIN CERTIFICATE-----\n"
                + "A" * 1024
                + "\n-----END CERTIFICATE-----\n",
            }
        )
    )

    inc = tmp_path / "inc"
    inc.mkdir()
    (inc / "esp_err.h").write_text(
        "#pragma once\n"
        "typedef int esp_err_t;\n"
        "#define ESP_OK 0\n"
        "#define ESP_ERR_NO_MEM 0x101\n"
        "#define ESP_ERR_INVALID_ARG 0x102\n"
        "#define ESP_ERR_INVALID_SIZE 0x104\n"
        "#define ESP_ERR_NOT_FOUND 0x105\n"
        "#define ESP_ERR_NOT_SUPPORTED 0x106\n"
        "#define ESP_ERR_INVALID_CRC 0x109\n"
        "#define ESP_ERR_INVALID_VERSION 0x10A\n"
        'static inline const char *esp_err_to_name(esp_err_t e) { (void)e; return "err"; }\n',
        encoding="utf-8",
    )
    (inc / "esp_log.h").write_text(
        "#pragma once\n"
        "#define ESP_LOGE(t, ...) ((void)(t))\n"
        "#define ESP_LOGW(t, ...) ((void)(t))\n"
        "#define ESP_LOGI(t, ...) ((void)(t))\n",
        encoding="utf-8",
    )
    (inc / "esp_crc.h").write_text(
        "#pragma once\n#include <stdint.h>\n"
        "uint32_t esp_crc32_le(uint32_t crc, const uint8_t *buf, uint32_t len);\n",
        encoding="utf-8",
    )
    (inc / "esp_partition.h").write_text(
        '#pragma once\n#include <stddef.h>\n#include <stdint.h>\n#include "esp_err.h"\n'
        "typedef int esp_partition_type_t;\n"
        "typedef int esp_partition_subtype_t;\n"
        "#define ESP_PARTITION_TYPE_DATA 1\n"
        "typedef struct { uint32_t address; uint32_t size; } esp_partition_t;\n"
        "const esp_partition_t *esp_partition_find_first(esp_partition_type_t, "
        "esp_partition_subtype_t, const char *);\n"
        "esp_err_t esp_partition_read(const esp_partition_t *, size_t, void *, size_t);\n",
        encoding="utf-8",
    )
    (inc / "cJSON.h").write_text(
        "#pragma once\n#include <stddef.h>\n"
        "typedef struct cJSON { struct cJSON *next; struct cJSON *child; int type; "
        "char *string; char *valuestring; int valueint; } cJSON;\n"
        "#define cJSON_NULL 1\n#define cJSON_Number 2\n#define cJSON_String 3\n"
        "#define cJSON_Array 4\n#define cJSON_Object 5\n"
        "cJSON *cJSON_ParseWithLength(const char *value, size_t len);\n"
        "void cJSON_Delete(cJSON *item);\n"
        "cJSON *cJSON_GetObjectItemCaseSensitive(const cJSON *obj, const char *key);\n"
        "static inline int cJSON_IsNull(const cJSON *i) { return i && i->type == cJSON_NULL; }\n"
        "static inline int cJSON_IsString(const cJSON *i) { return i && i->type == cJSON_String; }\n"
        "static inline int cJSON_IsNumber(const cJSON *i) { return i && i->type == cJSON_Number; }\n"
        "static inline int cJSON_IsArray(const cJSON *i) { return i && i->type == cJSON_Array; }\n"
        "static inline int cJSON_IsObject(const cJSON *i) { return i && i->type == cJSON_Object; }\n"
        "#define cJSON_ArrayForEach(el, arr) "
        "for ((el) = ((arr) ? (arr)->child : NULL); (el) != NULL; (el) = (el)->next)\n",
        encoding="utf-8",
    )

    harness = tmp_path / "harness.c"
    harness.write_text(
        """
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "cJSON.h"
#include "esp_crc.h"
#include "esp_partition.h"
#include "ff_cfg.h"
#include "ff_cfg_internal.h"

static uint8_t g_flash[4096];
static const esp_partition_t g_part = { .address = 0x12000, .size = 4096 };
static ff_cfg_t g_cfg;

const esp_partition_t *esp_partition_find_first(esp_partition_type_t t,
                                                esp_partition_subtype_t s, const char *l) {
    return (t == ESP_PARTITION_TYPE_DATA && s == 0x40 && strcmp(l, "ff_cfg") == 0) ? &g_part : NULL;
}
esp_err_t esp_partition_read(const esp_partition_t *p, size_t off, void *dst, size_t sz) {
    if (p != &g_part || off + sz > sizeof(g_flash)) return ESP_ERR_INVALID_SIZE;
    memcpy(dst, g_flash + off, sz);
    return ESP_OK;
}
uint32_t esp_crc32_le(uint32_t crc, const uint8_t *buf, uint32_t len) {
    uint32_t c = ~crc;
    for (uint32_t i = 0; i < len; i++) {
        c ^= buf[i];
        for (int k = 0; k < 8; k++) c = (c & 1U) ? (0xEDB88320U ^ (c >> 1)) : (c >> 1);
    }
    return ~c;
}
static char *parse_str(const char **p, const char *end) {
    if (*p >= end || **p != '"') return NULL;
    (*p)++;
    char *out = calloc(1, (size_t)(end - *p) + 1);
    size_t w = 0;
    while (*p < end && **p != '"') {
        char ch = *(*p)++;
        if (ch == '\\\\' && *p < end) {
            char esc = *(*p)++;
            if (esc == 'n') ch = '\\n';
            else if (esc == 'r') ch = '\\r';
            else if (esc == 't') ch = '\\t';
            else ch = esc;
        }
        out[w++] = ch;
    }
    if (*p >= end || **p != '"') { free(out); return NULL; }
    (*p)++;
    out[w] = '\\0';
    return out;
}
cJSON *cJSON_ParseWithLength(const char *val, size_t len) {
    const char *p = val, *end = val + len;
    if (p >= end || *p++ != '{') return NULL;
    cJSON *root = calloc(1, sizeof(cJSON));
    root->type = cJSON_Object;
    cJSON **tail = &root->child;
    while (p < end && *p != '}') {
        if (*p == ',') p++;
        char *k = parse_str(&p, end);
        if (!k || p >= end || *p++ != ':') { free(k); cJSON_Delete(root); return NULL; }
        char *v = parse_str(&p, end);
        if (!v) { free(k); cJSON_Delete(root); return NULL; }
        cJSON *node = calloc(1, sizeof(cJSON));
        node->type = cJSON_String; node->string = k; node->valuestring = v;
        *tail = node; tail = &node->next;
    }
    return root;
}
void cJSON_Delete(cJSON *item) {
    while (item) {
        cJSON *next = item->next;
        cJSON_Delete(item->child);
        free(item->string); free(item->valuestring); free(item);
        item = next;
    }
}
cJSON *cJSON_GetObjectItemCaseSensitive(const cJSON *obj, const char *key) {
    for (cJSON *c = obj ? obj->child : NULL; c; c = c->next)
        if (c->string && strcmp(c->string, key) == 0) return c;
    return NULL;
}
static void load_file(const char *path) {
    FILE *f = fopen(path, "rb");
    assert(f != NULL);
    assert(fread(g_flash, 1, sizeof(g_flash), f) == sizeof(g_flash));
    fclose(f);
}
int main(int argc, char **argv) {
    assert(argc == 6);
    assert(sizeof(ff_cfg_t) < 1024);
    load_file(argv[1]);
    assert(ff_cfg_load(&g_cfg) == ESP_OK);
    assert(ff_cfg_ca_pem() != NULL);
    assert(strcmp(ff_cfg_ca_pem(), argv[5]) == 0);
    assert(ff_cfg_ca_pem_len() == strlen(argv[5]));

    load_file(argv[2]);
    assert(ff_cfg_load(&g_cfg) == ESP_OK);
    assert(ff_cfg_ca_pem() == NULL && ff_cfg_ca_pem_len() == 0);

    load_file(argv[1]);
    assert(ff_cfg_load(&g_cfg) == ESP_OK);
    load_file(argv[3]);
    assert(ff_cfg_load(&g_cfg) == ESP_ERR_INVALID_ARG);
    assert(ff_cfg_ca_pem() == NULL);

    load_file(argv[4]);
    assert(ff_cfg_load(&g_cfg) == ESP_ERR_INVALID_SIZE);
    assert(ff_cfg_ca_pem() == NULL);

    assert(ff_cfg_same_origin("https://Host.Local:8443/v1/a", "HTTPS://host.local:8443/b?x=1"));
    assert(!ff_cfg_same_origin("https://host.local:8443/v1/a", "https://storage.googleapis.com/b"));
    assert(!ff_cfg_same_origin("https://host.local:8443/v1/a", "http://host.local:8443/b"));
    assert(!ff_cfg_same_origin("https://host.local:8443/v1/a", "https://host.local:9000/b"));
    assert(!ff_cfg_same_origin("https://", "https://"));
    assert(!ff_cfg_same_origin(NULL, "https://a.test"));
    return 0;
}
""",
        encoding="utf-8",
    )
    binary = tmp_path / "ff_cfg_test"
    comp = subprocess.run(  # noqa: S603
        [
            gcc,
            "-std=c11",
            "-D_POSIX_C_SOURCE=200809L",
            "-Os",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wframe-larger-than=1024",
            f"-I{inc}",
            f"-I{COMP_INC}",
            f"-I{COMP_SRC}",
            str(FF_CFG_C),
            str(harness),
            "-o",
            str(binary),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert comp.returncode == 0, comp.stderr
    run = subprocess.run(  # noqa: S603
        [str(binary), str(good_blob), str(plain_blob), str(priv_blob), str(big_blob), ca_pem],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
