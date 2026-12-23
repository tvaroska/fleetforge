"""Unit tests for `fleetforge.deploy_urls` low-DRAM HTTP OTA fallback and config guards."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Literal, cast

import pytest

from fleetforge.config import Settings
from fleetforge.db.models import Device
from fleetforge.deploy_urls import (
    LOW_HEAP_HTTP_FALLBACK_BYTES,
    LOW_LARGEST_BLOCK_HTTP_FALLBACK_BYTES,
    ArtifactUrlNotConfiguredError,
    mint_deploy_artifact_url,
)

SHA256 = "a" * 63 + "b"
TEST_SIGNING_KEY = "unit-test-hmac-key"


def _settings(
    *,
    public_base_url: str = "https://ota.example.test",
    signing_key: str = TEST_SIGNING_KEY,
    mtls_artifact_mode: Literal["off", "optional", "required"] = "off",
) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url="postgresql+asyncpg://test:test@localhost:5432/test",
        public_base_url=public_base_url,
        artifact_url_secret=signing_key,
        mtls_artifact_mode=mtls_artifact_mode,
    )


def _device(
    *,
    free_heap: int | None = None,
    largest_free_block: int | None = None,
) -> Device:
    return cast(
        Device,
        SimpleNamespace(
            free_heap=free_heap,
            largest_free_block=largest_free_block,
        ),
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("free_heap", "largest_free_block", "expect_http"),
    [
        # PSRAM board: multi-MB total free_heap masks fragmented internal DRAM (escape_cause:
        # missing_unit_case). Must downgrade to HTTP so mbedTLS does not OOM internal DRAM.
        (5_277_803, 21_504, True),
        (5_277_803, 8_704, True),
        (8_494_083, 31_744, True),
        (8_494_083, LOW_LARGEST_BLOCK_HTTP_FALLBACK_BYTES - 1, True),
        # At or above threshold stays HTTPS.
        (8_494_083, LOW_LARGEST_BLOCK_HTTP_FALLBACK_BYTES, False),
        (5_277_803, 65_536, False),
        # Unreported or sentinel-0 largest_free_block does not trigger false HTTP downgrade.
        (5_277_803, None, False),
        (5_277_803, 0, False),
        # Legacy boards without largest_free_block still trigger on low total free_heap.
        (LOW_HEAP_HTTP_FALLBACK_BYTES - 1, None, True),
        (48_452, None, True),
        (LOW_HEAP_HTTP_FALLBACK_BYTES, None, False),
        (0, None, False),
        (None, None, False),
    ],
)
def test_mint_deploy_artifact_url_http_fallback_thresholds(
    free_heap: int | None,
    largest_free_block: int | None,
    expect_http: bool,
) -> None:
    url = mint_deploy_artifact_url(
        SHA256,
        _settings(),
        device=_device(free_heap=free_heap, largest_free_block=largest_free_block),
    )
    if expect_http:
        assert url.startswith(f"http://ota.example.test/v1/artifact/{SHA256}/bin?")
        assert url.endswith("&proto=http")
    else:
        assert url.startswith(f"https://ota.example.test/v1/artifact/{SHA256}/bin?")
        assert "proto=http" not in url


@pytest.mark.unit
@pytest.mark.parametrize("mtls_mode", ["optional", "required"])
def test_mint_deploy_artifact_url_never_downgrades_when_mtls_enabled(
    mtls_mode: Literal["optional", "required"],
) -> None:
    url = mint_deploy_artifact_url(
        SHA256,
        _settings(mtls_artifact_mode=mtls_mode),
        device=_device(free_heap=32_000, largest_free_block=8_704),
    )
    assert url.startswith("https://ota.example.test/")
    assert "proto=http" not in url


@pytest.mark.unit
def test_mint_deploy_artifact_url_preserves_http_relay_and_requires_config() -> None:
    relay_url = mint_deploy_artifact_url(
        SHA256,
        _settings(),
        device=_device(free_heap=5_277_803, largest_free_block=8_704),
        relay_base_url="http://192.168.1.5:8080/",
    )
    assert relay_url.startswith(f"http://192.168.1.5:8080/v1/artifact/{SHA256}/bin?")
    assert "proto=http" not in relay_url

    with pytest.raises(ArtifactUrlNotConfiguredError):
        mint_deploy_artifact_url(SHA256, _settings(signing_key=""))

    with pytest.raises(ArtifactUrlNotConfiguredError):
        mint_deploy_artifact_url(SHA256, _settings(public_base_url=""))
