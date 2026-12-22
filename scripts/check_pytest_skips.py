#!/usr/bin/env python3
"""Enforce the Fleetforge verification gate's pytest skip allowlist.

Fails the gate when:
* `FF_ALLOW_DB_SKIP=1` is set under `CI`;
* PostgreSQL was unreachable / skipped without an explicit local `FF_ALLOW_DB_SKIP=1`;
* any skipped test falls outside the narrow non-DB allowlist (absent prebuilt agent
  bundles, or opt-in MinIO suites when `FF_RUN_MINIO_TESTS != 1`);
* the `-rs` skipped line tally disagrees with pytest's final skipped summary count.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

SKIPPED_LINE_RE = re.compile(r"^SKIPPED\s+(?:\[(\d+)\]\s+)?(.+)$")
SUMMARY_SKIPPED_RE = re.compile(r"\b(\d+)\s+skipped\b")
FORBIDDEN_DB_SNIPPETS = (
    "Cannot reach PostgreSQL",
    "PostgreSQL unreachable",
)
MAX_BUNDLE_SKIPS = 2
MAX_MINIO_DOWNLOAD_SKIPS = 6
MAX_MINIO_STORE_SKIPS = 4
MAX_MINIO_CONTRACT_SKIPS = 5
MAX_MINIO_SKIPS = MAX_MINIO_DOWNLOAD_SKIPS + MAX_MINIO_STORE_SKIPS + MAX_MINIO_CONTRACT_SKIPS
MAX_OPTIN_DOCKER_SKIPS = 1
MAX_OPTIN_QEMU_SKIPS = 1


def is_ci_env(env: Mapping[str, str]) -> bool:
    """Return True when `CI` is set to a truthy value."""
    return env.get("CI", "").strip().lower() not in ("", "0", "false")


def _extract_summary_skipped(output: str) -> int:
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if not stripped or " in " not in stripped:
            continue
        if any(tok in stripped for tok in ("passed", "skipped", "failed", "error", "xfailed")):
            match = SUMMARY_SKIPPED_RE.search(stripped)
            return int(match.group(1)) if match else 0
    return 0


_SkipBudget = tuple[str, str, str, int, bool]


def _classify_skip_detail(
    detail: str,
    *,
    allow_db_skip: bool,
    run_minio: bool,
    run_real_docker: bool,
    run_real_qemu: bool,
) -> str | None:
    if allow_db_skip and any(snippet in detail for snippet in FORBIDDEN_DB_SNIPPETS):
        return "db"
    rules: tuple[tuple[bool, str, str, str], ...] = (
        (True, "tests/test_agent_power_and_size.py", "no bundle in agent/dist", "bundle"),
        (
            not run_minio,
            "tests/test_artifact_download_minio.py",
            "MinIO tests opt-in via FF_RUN_MINIO_TESTS=1",
            "minio_download",
        ),
        (
            not run_minio,
            "tests/test_object_store_minio.py",
            "MinIO tests opt-in via FF_RUN_MINIO_TESTS=1",
            "minio_store",
        ),
        (
            not run_minio,
            "tests/contracts/test_object_store_contract.py",
            "MinIO tests opt-in via FF_RUN_MINIO_TESTS=1",
            "minio_contract",
        ),
        (
            not run_real_docker,
            "tests/test_build_pipeline.py",
            "opt-in via FF_RUN_REAL_DOCKER_TESTS=1",
            "docker",
        ),
        (
            not run_real_qemu,
            "tests/test_simulation_gate.py",
            "opt-in via FF_RUN_REAL_QEMU_TESTS=1",
            "qemu",
        ),
    )
    for enabled, path_needle, reason_needle, bucket in rules:
        if enabled and path_needle in detail and reason_needle in detail:
            return bucket
    return None


def _check_skip_budgets(counts: dict[str, int]) -> list[str]:
    minio_total = counts["minio_download"] + counts["minio_store"] + counts["minio_contract"]
    limits: tuple[tuple[str, int, int], ...] = (
        ("bundle skips", counts["bundle"], MAX_BUNDLE_SKIPS),
        ("MinIO download skips", counts["minio_download"], MAX_MINIO_DOWNLOAD_SKIPS),
        ("MinIO store skips", counts["minio_store"], MAX_MINIO_STORE_SKIPS),
        ("MinIO contract skips", counts["minio_contract"], MAX_MINIO_CONTRACT_SKIPS),
        ("MinIO skips", minio_total, MAX_MINIO_SKIPS),
        ("opt-in Docker skips", counts["docker"], MAX_OPTIN_DOCKER_SKIPS),
        ("opt-in QEMU skips", counts["qemu"], MAX_OPTIN_QEMU_SKIPS),
    )
    return [
        f"{label} ({observed}) exceeded budget ({budget})"
        for label, observed, budget in limits
        if observed > budget
    ]


def validate_pytest_output(output: str, env: Mapping[str, str]) -> list[str]:
    """Return a list of violation messages (empty list means pass)."""
    allow_db_skip = env.get("FF_ALLOW_DB_SKIP") == "1"
    if allow_db_skip and is_ci_env(env):
        return ["FF_ALLOW_DB_SKIP=1 is forbidden when CI is set"]

    errors = [
        f"database-backed tests did not run ({snippet!r} observed in pytest output)"
        for snippet in (() if allow_db_skip else FORBIDDEN_DB_SNIPPETS)
        if snippet in output
    ]

    run_minio = env.get("FF_RUN_MINIO_TESTS") == "1"
    run_real_docker = env.get("FF_RUN_REAL_DOCKER_TESTS") == "1"
    run_real_qemu = env.get("FF_RUN_REAL_QEMU_TESTS") == "1"
    counts = {
        "bundle": 0,
        "minio_download": 0,
        "minio_store": 0,
        "minio_contract": 0,
        "docker": 0,
        "qemu": 0,
        "db": 0,
    }
    parsed_total = 0

    for line in output.splitlines():
        match = SKIPPED_LINE_RE.match(line.strip())
        if not match:
            continue
        count = int(match.group(1) or "1")
        parsed_total += count
        bucket = _classify_skip_detail(
            match.group(2),
            allow_db_skip=allow_db_skip,
            run_minio=run_minio,
            run_real_docker=run_real_docker,
            run_real_qemu=run_real_qemu,
        )
        if bucket is None:
            errors.append(f"unallowlisted pytest skip: {line.strip()}")
        else:
            counts[bucket] += count

    errors.extend(_check_skip_budgets(counts))

    summary_skipped = _extract_summary_skipped(output)
    if summary_skipped != parsed_total:
        errors.append(
            f"pytest reported {summary_skipped} skipped tests, "
            f"but -rs lines accounted for {parsed_total} (ensure pytest runs with -rs)"
        )
    max_non_db = (
        MAX_BUNDLE_SKIPS
        + (0 if run_minio else MAX_MINIO_SKIPS)
        + (0 if run_real_docker else MAX_OPTIN_DOCKER_SKIPS)
        + (0 if run_real_qemu else MAX_OPTIN_QEMU_SKIPS)
    )
    non_db_skipped = summary_skipped - (counts["db"] if allow_db_skip else 0)
    if non_db_skipped > max_non_db:
        errors.append(f"total skipped tests ({non_db_skipped}) exceeded budget ({max_non_db})")

    return errors


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: check_pytest_skips.py <pytest-output-file>", file=sys.stderr)
        return 2
    output = Path(args[0]).read_text(encoding="utf-8", errors="replace")
    errors = validate_pytest_output(output, os.environ)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    if os.environ.get("FF_ALLOW_DB_SKIP") == "1":
        print(
            "WARNING: FF_ALLOW_DB_SKIP=1 enabled locally — DB skip guard bypassed.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
