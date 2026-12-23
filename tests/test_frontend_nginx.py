"""The production nginx must let a firmware image through to `POST /v1/artifact`.

nginx's default `client_max_body_size` is 1m and `frontend/nginx.conf` once did not set
it, so any image over 1 MiB got nginx's own HTML 413 and never reached the API. The old
upload runbook only worked because the esp32s3 agent (998,672 B) happens to fit; the c6
agent (1,106,384 B) and any user build near the 1,966,080 B OTA slot did not. The dev
stack hides this completely (the Vite proxy has no limit), so nothing but this file
notices a tidy-up that drops the override. Read as text: there is no nginx in the suite.
"""

import re
from pathlib import Path

from fleetforge.firmware.manifest import BUILTIN_LAYOUTS
from fleetforge.partition_profiles import MAX_PROFILE_SLOT_SIZE

CONF = (Path(__file__).resolve().parent.parent / "frontend" / "nginx.conf").read_text()

_UNITS = {"": 1, "k": 1024, "m": 1024 * 1024}


def _block(opening: str) -> str:
    """The body of the `location` whose header is exactly `opening`, braces matched."""
    start = CONF.index(opening)
    depth = 0
    for i in range(CONF.index("{", start), len(CONF)):
        if CONF[i] == "{":
            depth += 1
        elif CONF[i] == "}":
            depth -= 1
            if depth == 0:
                return CONF[start : i + 1]
    raise AssertionError(f"unterminated block: {opening}")


def _body_limit(block: str) -> int | None:
    match = re.search(r"^\s*client_max_body_size\s+(\d+)([kKmM]?)\s*;", block, re.MULTILINE)
    if match is None:
        return None
    return int(match.group(1)) * _UNITS[match.group(2).lower()]


def test_the_upload_route_takes_at_least_one_ota_slot() -> None:
    block = _block("location = /v1/artifact")
    limit = _body_limit(block)
    assert limit is not None, "no client_max_body_size: nginx falls back to 1m"
    assert limit >= max(p.ota_slot_size for p in BUILTIN_LAYOUTS.values())
    # R3-be-2 D8: an operator profile's slot may be up to MAX_PROFILE_SLOT_SIZE, and an upload
    # that size must reach the API rather than nginx's own HTML 413.
    assert limit >= MAX_PROFILE_SLOT_SIZE
    assert "proxy_pass http://api:8000" in block


def test_the_general_api_block_caps_body_size_below_artifact_uploads() -> None:
    """D-11: `/v1/` sets an explicit bounded `client_max_body_size` <= 2 MiB."""
    limit = _body_limit(_block("location /v1/ {"))
    assert limit is not None, "/v1/ should set an explicit client_max_body_size"
    assert 1024 * 1024 <= limit <= 2 * 1024 * 1024


def test_security_headers_cover_server_assets_and_shell_and_artifact_logs_omit_query() -> None:
    """D-11: HSTS + security headers at server scope (and repeated alongside Cache-Control),
    and `/v1/artifact/` access logging strips signed query strings via `$uri`."""
    required = (
        'add_header Strict-Transport-Security "max-age=63072000; includeSubDomains" always;',
        'add_header X-Content-Type-Options "nosniff" always;',
        'add_header X-Frame-Options "DENY" always;',
        'add_header Referrer-Policy "strict-origin-when-cross-origin" always;',
        "add_header Content-Security-Policy ",
    )
    server_header_region = CONF[CONF.index("server {") : CONF.index("location = /nginx-health")]
    for block_name, block in (
        ("server", server_header_region),
        ("location /assets/", _block("location /assets/ {")),
        ("location /", _block("location / {")),
    ):
        for header in required:
            assert header in block, f"missing {header!r} in {block_name}"

    assert "log_format json_combined_no_query" in CONF
    assert "$request_method $uri $server_protocol" in CONF
    art_dl = _block("location ^~ /v1/artifact/ {")
    assert "json_combined_no_query" in art_dl
    assert "proxy_pass http://api:8000" in art_dl


def _css_block(css: str, header: str) -> str:
    start = css.index(header)
    depth = 0
    for i in range(css.index("{", start), len(css)):
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[start : i + 1]
    raise AssertionError(f"unterminated CSS block: {header}")


def test_workbench_fleet_table_scroll_containment_and_sticky_header_clearance() -> None:
    """`R-095` (`missing_unit_case`): prevent Fleet table overflow under `.device-inspector`
    or sticky `.status-strip` pointer interception in Chromium Playwright viewports."""
    repo_root = Path(__file__).resolve().parent.parent
    css = (repo_root / "frontend" / "src" / "index.css").read_text(encoding="utf-8")
    fleet_tsx = (repo_root / "frontend" / "src" / "FleetView.tsx").read_text(encoding="utf-8")

    root_block = _css_block(css, ":root {")
    assert "scroll-padding-top:" in root_block

    assert '<div className="fleet-table-scroll">' in fleet_tsx
    scroll_block = _css_block(css, ".fleet-table-scroll {")
    assert "overflow-x: auto;" in scroll_block

    card_block = _css_block(css, ".workbench-master .console-card {")
    assert "min-width: 0;" in card_block
    assert "overflow-x: visible;" in card_block

    assert "min-width: 0;" in _css_block(css, ".workbench-master,\n.workbench-inspector-col {")
    assert "max-width:" in _css_block(css, "[data-testid='deploy-cell'] select {")
    assert "@media (min-width: 1100px)" not in css
    wide_split = _css_block(css, "@media (min-width: 1520px) {")
    assert ".workbench-split" in wide_split
    assert "position: sticky;" in wide_split


def _block_in(text: str, opening: str) -> str:
    start = text.index(opening)
    depth = 0
    for i in range(text.index("{", start), len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    raise AssertionError(f"unterminated block: {opening}")


_SPOOFABLE_MTLS_HEADERS = (
    "X-SSL-Client-Verify",
    "X-SSL-Client-Cert",
    "X-SSL-Client-Serial",
    "X-SSL-Client-Fingerprint",
    "X-SSL-Client-S-DN",
    "X-FF-MTLS-Proxy-Token",
)


def test_nginx_strips_spoofable_mtls_headers_and_includes_fleetforge_d() -> None:
    """S-3/S-4: plaintext :8080 strips all mTLS proxy headers and loads optional drop-ins."""
    repo_root = Path(__file__).resolve().parent.parent
    dockerfile = (repo_root / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    assert "/etc/nginx/fleetforge.d" in dockerfile
    assert "include /etc/nginx/fleetforge.d/*.conf;" in CONF
    assert "include /etc/nginx/conf.d/" not in CONF
    for opening in ("location = /v1/artifact {", "location ^~ /v1/artifact/ {", "location /v1/ {"):
        block = _block(opening)
        for header in _SPOOFABLE_MTLS_HEADERS:
            assert f'proxy_set_header {header} "";' in block, f"{opening} must strip {header}"


def test_docker_tls_and_mtls_nginx_dropins() -> None:
    """S-3/S-4: optional :8443 TLS and mTLS server blocks preserve headers, limits, and CRL."""
    repo_root = Path(__file__).resolve().parent.parent
    tls_conf = (repo_root / "docker" / "tls" / "nginx-tls.conf").read_text(encoding="utf-8")
    mtls_conf = (repo_root / "docker" / "tls" / "nginx-mtls.conf").read_text(encoding="utf-8")
    required_headers = (
        'add_header Strict-Transport-Security "max-age=63072000; includeSubDomains" always;',
        'add_header X-Content-Type-Options "nosniff" always;',
        'add_header X-Frame-Options "DENY" always;',
        'add_header Referrer-Policy "strict-origin-when-cross-origin" always;',
        "add_header Content-Security-Policy ",
    )
    for label, text in (("nginx-tls.conf", tls_conf), ("nginx-mtls.conf", mtls_conf)):
        assert "listen 8443 ssl;" in text, label
        assert "ssl_protocols TLSv1.2 TLSv1.3;" in text, label
        assert _body_limit(_block_in(text, "location = /v1/artifact {")) == 4 * 1024 * 1024
        assert _body_limit(_block_in(text, "location /v1/ {")) == 2 * 1024 * 1024
        assert "json_combined_no_query" in _block_in(text, "location ^~ /v1/artifact/ {")
        assert "proxy_buffering off;" in _block_in(text, "location /v1/ {")
        for header in required_headers:
            assert header in text, f"{label} missing {header}"
            assert header in _block_in(text, "location /assets/ {")
            assert header in _block_in(text, "location / {")
        for opening in ("location = /v1/artifact {", "location /v1/ {"):
            block = _block_in(text, opening)
            for hdr in _SPOOFABLE_MTLS_HEADERS:
                assert f'proxy_set_header {hdr} "";' in block, f"{label} {opening} {hdr}"

    assert "ssl_verify_client off;" in tls_conf
    tls_dl = _block_in(tls_conf, "location ^~ /v1/artifact/ {")
    for hdr in _SPOOFABLE_MTLS_HEADERS:
        assert f'proxy_set_header {hdr} "";' in tls_dl

    assert "ssl_client_certificate /etc/nginx/certs/ca.pem;" in mtls_conf
    assert not any(line.lstrip().startswith("ssl_crl") for line in mtls_conf.splitlines())
    assert "ssl_verify_client optional;" in mtls_conf
    empty_token_conf = (repo_root / "docker" / "tls" / "mtls-proxy-token.empty.conf").read_text(
        encoding="utf-8"
    )
    assert 'proxy_set_header X-FF-MTLS-Proxy-Token "";' in empty_token_conf
    mtls_dl = _block_in(mtls_conf, "location ^~ /v1/artifact/ {")
    assert "proxy_set_header X-SSL-Client-Verify $ssl_client_verify;" in mtls_dl
    assert "proxy_set_header X-SSL-Client-Cert $ssl_client_escaped_cert;" in mtls_dl
    assert "proxy_set_header X-SSL-Client-Serial $ssl_client_serial;" in mtls_dl
    assert 'proxy_set_header X-SSL-Client-Fingerprint "";' in mtls_dl
    assert 'proxy_set_header X-SSL-Client-S-DN "";' in mtls_dl
    assert "include /etc/nginx/certs/mtls-proxy-token.conf;" in mtls_dl
    assert "X-FF-MTLS-Proxy-Token" not in mtls_dl


def test_artifact_upload_keeps_buffering_and_suppresses_temp_file_warn() -> None:
    """F-2026-12-23-003: keep buffering on /v1/artifact and suppress only [warn] noise."""
    repo_root = Path(__file__).resolve().parent.parent
    assert "error_log /var/log/nginx/error.log warn;" in CONF
    configs = (
        ("frontend/nginx.conf", CONF),
        (
            "docker/tls/nginx-tls.conf",
            (repo_root / "docker" / "tls" / "nginx-tls.conf").read_text(encoding="utf-8"),
        ),
        (
            "docker/tls/nginx-mtls.conf",
            (repo_root / "docker" / "tls" / "nginx-mtls.conf").read_text(encoding="utf-8"),
        ),
    )
    for label, text in configs:
        block = _block_in(text, "location = /v1/artifact {")
        directives = "\n".join(
            line for line in block.splitlines() if not line.lstrip().startswith("#")
        )
        assert "proxy_http_version 1.1;" in directives, label
        assert "error_log /var/log/nginx/error.log error;" in directives, label
        assert "proxy_request_buffering off;" not in directives, label
        assert "client_body_buffer_size" not in directives, label
