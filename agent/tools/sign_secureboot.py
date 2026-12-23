"""External Hardware Secure Boot v2 signing helper (std-lib only).

Builds, validates, and optionally runs `espsecure.py` v2 commands without ever storing
signing keys inside the repository or invoking eFuse burn tools.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]
SUPPORTED_TARGETS = (
    "esp32",
    "esp32s2",
    "esp32s3",
    "esp32c2",
    "esp32c3",
    "esp32c6",
    "esp32h2",
    "esp32p4",
)
SUPPORTED_SCHEMES = ("rsa3072", "ecdsa256")
# Verified against ESP-IDF v5.5.5 components/soc/*/include/soc/soc_caps.h (SOC_SECURE_BOOT_V2_*)
# and components/bootloader/Kconfig.projbuild (SECURE_BOOT_V2_ECDSA_INSECURE, IDF-15721, which
# flags ECDSA SBv2 on esp32h2 and esp32p4 as requiring CONFIG_SECURE_BOOT_INSECURE).
# First scheme per target is the default when --scheme is omitted.
TARGET_SCHEMES: dict[str, tuple[str, ...]] = {
    "esp32": ("rsa3072",),
    "esp32s2": ("rsa3072",),
    "esp32s3": ("rsa3072",),
    "esp32c2": ("ecdsa256",),
    "esp32c3": ("rsa3072",),
    "esp32c6": ("rsa3072", "ecdsa256"),
    "esp32h2": ("rsa3072",),
    "esp32p4": ("rsa3072",),
}


class SecureBootToolError(RuntimeError):
    """Invalid Secure Boot v2 signing invocation or unsafe key path."""


def validate_keyfile_outside_repo(keyfile: Path, *, repo_root: Path = DEFAULT_REPO_ROOT) -> Path:
    """Refuse private signing keys located inside the repository tree."""
    resolved_key = keyfile.expanduser().resolve()
    resolved_repo = repo_root.resolve()
    if resolved_key == resolved_repo or resolved_key.is_relative_to(resolved_repo):
        raise SecureBootToolError(
            f"refusing keyfile inside repository ({resolved_key}); store Secure Boot v2 keys outside {resolved_repo}"
        )
    return resolved_key


def resolve_scheme(target: str, scheme: str | None) -> str:
    """Select and validate the Secure Boot v2 signing scheme for `target`."""
    allowed = TARGET_SCHEMES.get(target)
    if allowed is None:
        raise SecureBootToolError(f"unsupported target {target!r}")
    chosen = scheme or allowed[0]
    if chosen not in SUPPORTED_SCHEMES:
        raise SecureBootToolError(f"unsupported scheme {chosen!r}; choose from {SUPPORTED_SCHEMES}")
    if chosen not in allowed:
        allowed_text = ", ".join(allowed)
        raise SecureBootToolError(
            f"{target} Secure Boot v2 supports {allowed_text} only (got {chosen!r})"
        )
    return chosen


def espsecure_executable(explicit: str | None = None) -> str:
    """Locate `espsecure.py` / `espsecure` or fall back to `"espsecure.py"`."""
    if explicit:
        return explicit
    return shutil.which("espsecure.py") or shutil.which("espsecure") or "espsecure.py"


def build_keygen_command(
    *,
    keyfile: Path,
    target: str,
    scheme: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    repo_root: Path = DEFAULT_REPO_ROOT,
    espsecure_bin: str | None = None,
) -> list[str]:
    resolved_key = validate_keyfile_outside_repo(keyfile, repo_root=repo_root)
    if resolved_key.exists() and not force:
        raise SecureBootToolError(
            f"keyfile {resolved_key} already exists; pass --force to overwrite"
        )
    chosen = resolve_scheme(target, scheme)
    if not dry_run:
        resolved_key.parent.mkdir(parents=True, exist_ok=True)
    return [
        espsecure_executable(espsecure_bin),
        "generate_signing_key",
        "--version",
        "2",
        "--scheme",
        chosen,
        str(resolved_key),
    ]


def build_sign_commands(
    *,
    keyfile: Path,
    bootloader: Path,
    app: Path,
    out_dir: Path | None = None,
    repo_root: Path = DEFAULT_REPO_ROOT,
    espsecure_bin: str | None = None,
) -> list[list[str]]:
    resolved_key = validate_keyfile_outside_repo(keyfile, repo_root=repo_root)
    if not resolved_key.is_file():
        raise SecureBootToolError(f"signing keyfile does not exist: {resolved_key}")
    exe = espsecure_executable(espsecure_bin)
    commands: list[list[str]] = []
    for binary in (bootloader, app):
        if not binary.is_file():
            raise SecureBootToolError(f"input binary does not exist: {binary}")
        output = (
            (out_dir / binary.name) if out_dir is not None else binary.with_suffix(".signed.bin")
        )
        commands.append(
            [
                exe,
                "sign_data",
                "--version",
                "2",
                "--keyfile",
                str(resolved_key),
                "--output",
                str(output),
                str(binary),
            ]
        )
    return commands


def build_verify_command(
    *,
    keyfile: Path,
    binary: Path,
    espsecure_bin: str | None = None,
) -> list[str]:
    resolved_key = keyfile.expanduser().resolve()
    if not resolved_key.is_file():
        raise SecureBootToolError(f"verification keyfile does not exist: {resolved_key}")
    if not binary.is_file():
        raise SecureBootToolError(f"binary does not exist: {binary}")
    return [
        espsecure_executable(espsecure_bin),
        "verify_signature",
        "--version",
        "2",
        "--keyfile",
        str(resolved_key),
        str(binary),
    ]


def build_digest_command(
    *,
    keyfile: Path,
    output: Path | None = None,
    espsecure_bin: str | None = None,
) -> list[str]:
    resolved_key = keyfile.expanduser().resolve()
    if not resolved_key.is_file():
        raise SecureBootToolError(f"keyfile does not exist: {resolved_key}")
    cmd = [
        espsecure_executable(espsecure_bin),
        "digest_sbv2_public_key",
        "--keyfile",
        str(resolved_key),
    ]
    if output is not None:
        cmd.extend(["--output", str(output.expanduser().resolve())])
    return cmd


def _run_commands(commands: list[list[str]], *, dry_run: bool) -> int:
    for argv in commands:
        print(shlex.join(argv))
    if dry_run:
        return 0
    for argv in commands:
        proc = subprocess.run(argv, shell=False, check=False)
        if proc.returncode != 0:
            return proc.returncode
    return 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print commands without executing.")
    parser.add_argument("--espsecure-bin", default=None, help="Explicit path to espsecure.py.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_keygen = sub.add_parser("keygen", help="Generate an external Secure Boot v2 signing key.")
    p_keygen.add_argument("--keyfile", type=Path, required=True)
    p_keygen.add_argument("--target", default="esp32", choices=SUPPORTED_TARGETS)
    p_keygen.add_argument("--scheme", default=None, choices=SUPPORTED_SCHEMES)
    p_keygen.add_argument("--force", action="store_true")

    p_sign = sub.add_parser("sign", help="Sign bootloader.bin and app.bin with SBv2.")
    p_sign.add_argument("--keyfile", type=Path, required=True)
    p_sign.add_argument("--bundle-dir", type=Path, default=None)
    p_sign.add_argument("--bootloader", type=Path, default=None)
    p_sign.add_argument("--app", type=Path, default=None)
    p_sign.add_argument("--out-dir", type=Path, default=None)

    p_verify = sub.add_parser("verify", help="Verify an SBv2 signed binary.")
    p_verify.add_argument("--keyfile", type=Path, required=True)
    p_verify.add_argument("binary", type=Path)

    p_digest = sub.add_parser(
        "digest", help="Compute SBv2 public key digest for manual inspection."
    )
    p_digest.add_argument("--keyfile", type=Path, required=True)
    p_digest.add_argument("--output", type=Path, default=None)

    return parser.parse_args(argv)


def _execute(args: argparse.Namespace) -> int:
    if args.command == "keygen":
        cmd = build_keygen_command(
            keyfile=args.keyfile,
            target=args.target,
            scheme=args.scheme,
            force=args.force,
            dry_run=args.dry_run,
            espsecure_bin=args.espsecure_bin,
        )
        old_umask = os.umask(0o077)
        try:
            rc = _run_commands([cmd], dry_run=args.dry_run)
        finally:
            os.umask(old_umask)
        if rc == 0 and not args.dry_run:
            resolved = validate_keyfile_outside_repo(args.keyfile)
            if resolved.exists():
                os.chmod(resolved, 0o600)
        return rc

    if args.command == "sign":
        bootloader = args.bootloader or (
            args.bundle_dir / "bootloader.bin" if args.bundle_dir else None
        )
        app = args.app or (args.bundle_dir / "app.bin" if args.bundle_dir else None)
        if bootloader is None or app is None:
            raise SecureBootToolError("pass --bundle-dir or both --bootloader and --app")
        if args.out_dir is not None and not args.dry_run:
            args.out_dir.mkdir(parents=True, exist_ok=True)
        cmds = build_sign_commands(
            keyfile=args.keyfile,
            bootloader=bootloader,
            app=app,
            out_dir=args.out_dir,
            espsecure_bin=args.espsecure_bin,
        )
        return _run_commands(cmds, dry_run=args.dry_run)

    if args.command == "verify":
        cmd = build_verify_command(
            keyfile=args.keyfile,
            binary=args.binary,
            espsecure_bin=args.espsecure_bin,
        )
        return _run_commands([cmd], dry_run=args.dry_run)

    cmd = build_digest_command(
        keyfile=args.keyfile,
        output=args.output,
        espsecure_bin=args.espsecure_bin,
    )
    return _run_commands([cmd], dry_run=args.dry_run)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return _execute(args)
    except (SecureBootToolError, OSError, ValueError) as exc:
        print(f"sign_secureboot: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
