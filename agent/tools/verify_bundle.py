"""Check that a built agent bundle is what its manifest says it is.

The host-side half of `just agent-verify <target>`: re-hashes every part, re-checks
every size, recomputes the S0-infra-3 build identity (`config_sha256`, `build_digest`)
rather than trusting it, and greps the **resolved** sdkconfig for the posture. The other
half — decoding `partition-table.bin` with ESP-IDF's own `gen_esp32part.py` — needs the
builder image and lives in the justfile recipe.

Why re-verify something this script's sibling just wrote: `agent/dist/` is a working
directory on a developer's box, and its contents get flashed onto boards. A truncated
copy, a half-finished `--output type=local`, or an edited byte is otherwise invisible
until the board does not boot. The API's loader (`src/fleetforge/firmware/`) applies the
same rule at startup for the same reason.

Standard library only, so it also runs inside the builder image.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

# Its sibling in this directory, and the writer of the digest this script re-checks.
# `sys.path[0]` is `agent/tools/` whether the script is run from the repo root on the host
# or from `/project/tools` inside the builder, and both files are stdlib-only. Importing
# rather than reimplementing is the point: a second copy of the canonical serialisation
# would eventually disagree with the first, and the disagreement would look like a
# corrupt bundle.
from make_manifest import BuildError, build_identity

# design/architecture.md → Flash-time immutables, item 2. A BOOTLOADER option: absent
# here means R2 auto-rollback is impossible on every board flashed with this bundle.
REQUIRED_RESOLVED = [
    "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y",
    # R0-fw-1: both outbound channels are TLS in production and both validate against
    # the compiled-in Mozilla bundle. Without it the agent links but every handshake
    # fails inside mbedTLS, which is the least readable place for it to happen.
    "CONFIG_MBEDTLS_CERTIFICATE_BUNDLE=y",
    # R0-fw-1: without it mbedTLS ignores notBefore/notAfter, so an expired certificate
    # validates and the protocol's SNTP-before-TLS rule enforces nothing. IDF's default
    # is off, which is why this is checked in the BUILT config and not just the defaults.
    "CONFIG_MBEDTLS_HAVE_TIME_DATE=y",
]

# Item 3 — one-way eFuse burns, all off in v1. Only `=y` is a failure.
#
# EXACT names, never a prefix: a resolved sdkconfig is full of SoC *capability* symbols
# that are always `=y` on capable silicon — `CONFIG_SECURE_BOOT_V1_SUPPORTED=y` says the
# chip could do secure boot, not that this build burns anything. A prefix match here
# fails every esp32 build and teaches whoever hits it to delete the check.
FORBIDDEN_RESOLVED_OPTIONS = [
    "CONFIG_BOOTLOADER_APP_ANTI_ROLLBACK",
    "CONFIG_APP_ANTI_ROLLBACK",
    "CONFIG_SECURE_BOOT",
    "CONFIG_SECURE_BOOT_V1_ENABLED",
    "CONFIG_SECURE_BOOT_V2_ENABLED",
    "CONFIG_SECURE_FLASH_ENC_ENABLED",
    "CONFIG_FLASH_ENCRYPTION_ENABLED",
]
FORBIDDEN_RESOLVED = re.compile(
    r"^(" + "|".join(FORBIDDEN_RESOLVED_OPTIONS) + r")=y$", re.MULTILINE
)
SB2_ALLOWED_OPTIONS = {"CONFIG_SECURE_BOOT", "CONFIG_SECURE_BOOT_V2_ENABLED"}
SB2_FORBIDDEN_OPTIONS = [
    opt for opt in FORBIDDEN_RESOLVED_OPTIONS if opt not in SB2_ALLOWED_OPTIONS
] + ["CONFIG_SECURE_BOOT_INSECURE", "CONFIG_SECURE_BOOT_V2_FORCE_ENABLE_ECDSA"]
SB2_FORBIDDEN_RESOLVED = re.compile(r"^(" + "|".join(SB2_FORBIDDEN_OPTIONS) + r")=y$", re.MULTILINE)
SB2_REQUIRED_RESOLVED = (
    "CONFIG_SECURE_BOOT=y",
    "CONFIG_SECURE_BOOT_V2_ENABLED=y",
    "CONFIG_PARTITION_TABLE_OFFSET=0x10000",
    "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y",
)

# Default development public key fragments from ff_ota.c (R6-SEC-1 / R6-SEC-2). Production
# bundles verified with `--production` must replace BOTH slots of the default dev key ring
# with real release keys (`D-1 / A-8`).
DEFAULT_DEV_SIGNING_PUBKEY_MARKERS: tuple[bytes, bytes] = (
    b"MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEbHg1tVC28a9y8SbZY0jis7OKKWxr",
    b"MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEwJct9NbOiOIbnB/ToYTvq02EBrzs",
)
DEFAULT_DEV_SIGNING_PUBKEY_MARKER = DEFAULT_DEV_SIGNING_PUBKEY_MARKERS[0]


class BundleError(RuntimeError):
    """The bundle does not match its manifest, or carries the wrong posture."""


def _verify_parts(bundle_dir: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    for part in manifest["parts"]:
        if "/" in part["path"] or part["path"].startswith("."):
            raise BundleError(f"{part['name']}: manifest path {part['path']!r} is not a filename")
        blob = (bundle_dir / part["path"]).read_bytes()
        if len(blob) != part["size"]:
            raise BundleError(
                f"{part['name']}: {len(blob)} bytes on disk, manifest says {part['size']}"
            )
        digest = hashlib.sha256(blob).hexdigest()
        if digest != part["sha256"]:
            raise BundleError(f"{part['name']}: sha256 mismatch (disk {digest[:12]}…)")
        print(f"  0x{part['offset']:06x}  {part['path']:<22} {part['size']:>8} B  ok")

    app: dict[str, Any] = next(part for part in manifest["parts"] if part["name"] == "app")
    if app["size"] > manifest["ota_slot_size"]:
        raise BundleError(
            f"app.bin is {app['size']} B but an OTA slot is {manifest['ota_slot_size']} B; "
            "this image could never be updated over the air"
        )
    config = manifest.get("config_partition")
    if not isinstance(config, dict) or "offset" not in config:
        raise BundleError(
            "the manifest has no config_partition; a board flashed with this bundle "
            "would have nowhere to put its ff_cfg blob"
        )
    print(
        f"  0x{int(config['offset']):06x}  {config['label']!s:<22} "
        f"{int(config['size']):>8} B  config partition (written per board)"
    )
    return app


def _verify_build_identity(manifest: dict[str, Any], resolved_bytes: bytes) -> None:
    claimed_config = manifest.get("config_sha256")
    if claimed_config is None:
        print("  build identity: absent (bundle predates S0-infra-3)")
        return
    actual_config = hashlib.sha256(resolved_bytes).hexdigest()
    if actual_config != claimed_config:
        raise BundleError(
            f"config_sha256 mismatch: sdkconfig.resolved hashes to {actual_config[:12]}…, "
            f"the manifest claims {str(claimed_config)[:12]}…"
        )
    actual_digest = build_identity(manifest)
    if actual_digest != manifest.get("build_digest"):
        raise BundleError(
            f"build_digest mismatch: recomputed {actual_digest[:12]}…, "
            f"the manifest claims {str(manifest.get('build_digest'))[:12]}…"
        )
    print(f"  config_sha256 {actual_config}")
    print(f"  build_digest  {actual_digest}  (recomputed, matches)")


SB2_SECTOR_BYTES = 4096
SB2_PARTITION_TABLE_OFFSET = 0x10000


def sb2_signed_size(unsigned_size: int) -> int:
    """Return the padded size after `espsecure.py sign_data --version 2` appends a 4 KB sector."""
    padded = ((unsigned_size + SB2_SECTOR_BYTES - 1) // SB2_SECTOR_BYTES) * SB2_SECTOR_BYTES
    return padded + SB2_SECTOR_BYTES


def _verify_secure_boot_manifest(manifest: dict[str, Any], *, allow_secure_boot_v2: bool) -> None:
    is_sb2 = manifest.get("secure_boot_v2") is True
    if not allow_secure_boot_v2:
        if is_sb2:
            raise BundleError("manifest enables secure_boot_v2 without --allow-secure-boot-v2")
        return
    if not is_sb2:
        raise BundleError("Secure Boot v2 bundle must declare secure_boot_v2: true in manifest")
    if manifest.get("partition_layout") == "ab-4m-v1":
        raise BundleError("Secure Boot v2 bundle must not masquerade as partition_layout ab-4m-v1")
    bootloader = next((p for p in manifest["parts"] if p["name"] == "bootloader"), None)
    if bootloader is None:
        raise BundleError("Secure Boot v2 bundle is missing a bootloader part")
    signed_bl_end = int(bootloader["offset"]) + sb2_signed_size(int(bootloader["size"]))
    if signed_bl_end > SB2_PARTITION_TABLE_OFFSET:
        raise BundleError(
            f"Secure Boot v2 signed bootloader ends at 0x{signed_bl_end:x}, overlapping "
            f"partition table offset 0x{SB2_PARTITION_TABLE_OFFSET:x}"
        )
    app = next((p for p in manifest["parts"] if p["name"] == "app"), None)
    if app is not None and sb2_signed_size(int(app["size"])) > int(manifest["ota_slot_size"]):
        raise BundleError(
            f"Secure Boot v2 signed app.bin ({sb2_signed_size(int(app['size']))} B) exceeds "
            f"OTA slot size {manifest['ota_slot_size']} B"
        )
    config = manifest.get("config_partition")
    if manifest.get("partition_layout") == "ab-4m-sb2-v1" and isinstance(config, dict):
        if int(config.get("offset", -1)) != 0x1A000:
            raise BundleError(
                f"ab-4m-sb2-v1 config_partition offset must be 0x1a000, got {config.get('offset')!r}"
            )


def _verify_sdkconfig(
    resolved: str, *, allow_secure_boot_v2: bool = False, target: str = ""
) -> None:
    resolved_lines = resolved.splitlines()
    for option in REQUIRED_RESOLVED:
        if option not in resolved_lines:
            raise BundleError(f"the BUILT config does not carry {option}")
    if not allow_secure_boot_v2:
        burned = FORBIDDEN_RESOLVED.findall(resolved)
        if burned:
            raise BundleError(f"the BUILT config enables an irreversible eFuse option: {burned}")
        return
    burned = SB2_FORBIDDEN_RESOLVED.findall(resolved)
    if burned:
        raise BundleError(f"the BUILT config enables a forbidden eFuse option: {burned}")
    for option in SB2_REQUIRED_RESOLVED:
        if option not in resolved_lines:
            raise BundleError(f"Secure Boot v2 bundle is missing {option} in sdkconfig.resolved")
    if target == "esp32" and "CONFIG_ESP32_REV_MIN_3=y" not in resolved_lines:
        raise BundleError(
            "classic esp32 Secure Boot v2 bundle requires CONFIG_ESP32_REV_MIN_3=y (ECO3)"
        )
    if "CONFIG_SECURE_BOOT_BUILD_SIGNED_BINARIES=y" in resolved_lines:
        raise BundleError(
            "Secure Boot v2 bundle must disable CONFIG_SECURE_BOOT_BUILD_SIGNED_BINARIES "
            "(external signing only)"
        )


def _verify_signing_keys(
    app_bytes: bytes, resolved_bytes: bytes, resolved: str, *, production: bool
) -> None:
    found_dev_slots = [
        idx
        for idx, marker in enumerate(DEFAULT_DEV_SIGNING_PUBKEY_MARKERS)
        if marker in app_bytes or marker in resolved_bytes
    ]
    if found_dev_slots:
        if production:
            raise BundleError(
                f"app.bin embeds default development OTA signing public key(s) in slot(s) "
                f"{found_dev_slots}; build production bundles with FF_OTA_PRODUCTION_BUILD=1 and "
                "custom FF_OTA_SIGNING_PUBKEY_PRIMARY_PEM and FF_OTA_SIGNING_PUBKEY_SECONDARY_PEM"
            )
        print("  signing key:  default dev P-256 ring (pass --production to require release keys)")
        return
    if not production:
        return
    if "CONFIG_FF_OTA_REQUIRE_SIGNATURE=y" not in resolved.splitlines():
        raise BundleError(
            "production bundle must enable CONFIG_FF_OTA_REQUIRE_SIGNATURE=y in sdkconfig.resolved"
        )
    pem_blocks = set(
        re.findall(
            rb"-----BEGIN PUBLIC KEY-----\r?\n[A-Za-z0-9+/=\r\n]{40,}-----END PUBLIC KEY-----",
            app_bytes,
        )
    )
    if len(pem_blocks) < 2:
        raise BundleError(
            f"production bundle app.bin embeds {len(pem_blocks)} distinct public key PEM "
            "block(s); expected at least 2 (primary + secondary rotation ring)"
        )
    print(f"  signing key:  {len(pem_blocks)} distinct release P-256 PEM keys verified")


def verify(
    bundle_dir: Path,
    *,
    production: bool = False,
    allow_secure_boot_v2: bool = False,
) -> dict[str, Any]:
    manifest_path = bundle_dir / "manifest.json"
    if not manifest_path.is_file():
        raise BundleError(f"no manifest in {bundle_dir} — run: just agent-build <target>")
    manifest: dict[str, Any] = json.loads(manifest_path.read_text())

    _verify_secure_boot_manifest(manifest, allow_secure_boot_v2=allow_secure_boot_v2)
    app = _verify_parts(bundle_dir, manifest)
    resolved_bytes = (bundle_dir / "sdkconfig.resolved").read_bytes()
    _verify_build_identity(manifest, resolved_bytes)
    resolved = resolved_bytes.decode()
    _verify_sdkconfig(
        resolved,
        allow_secure_boot_v2=allow_secure_boot_v2,
        target=str(manifest.get("target") or ""),
    )
    app_bytes = (bundle_dir / app["path"]).read_bytes()
    _verify_signing_keys(
        app_bytes,
        resolved_bytes,
        resolved,
        production=production or allow_secure_boot_v2,
    )

    posture = "Secure Boot v2 opt-in" if allow_secure_boot_v2 else "no eFuse burns"
    print(
        f"  {manifest['target']} / {manifest['chip_family']}"
        f" · agent {manifest['agent_version']} · idf {manifest['idf_version']}"
        f" · {manifest['partition_layout']} · slot {manifest['ota_slot_size']} B"
        f" · rollback enabled, {posture}"
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle_dir", type=Path)
    parser.add_argument(
        "--production",
        action="store_true",
        help="Reject bundles that embed the default development OTA signing key.",
    )
    parser.add_argument(
        "--allow-secure-boot-v2",
        action="store_true",
        help="Verify an opt-in Secure Boot v2 bundle (ab-4m-sb2-v1) with production keys.",
    )
    args = parser.parse_args(argv)
    try:
        verify(
            args.bundle_dir,
            production=args.production,
            allow_secure_boot_v2=args.allow_secure_boot_v2,
        )
    except (BundleError, BuildError, KeyError, OSError, ValueError) as exc:
        print(f"verify_bundle: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
