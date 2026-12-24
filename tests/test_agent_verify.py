"""Verify before the boot switch (R2-fw-1, D-4, T-3) — parser-level call-site guards & host-compiled C tests."""

from __future__ import annotations

import base64
import ctypes
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from fleetforge.signing import DEFAULT_PRIMARY_PUBLIC_KEY_PEM
from tests.agent_src import (
    COMPONENT_SRC,
    c_call_sites,
    c_call_sites_in_family,
    extract_c_function,
    find_c_function,
    read_c_family,
)
from tests.agent_test_helpers import FF_MQTT_C, FF_OTA_C, _code, _function_body

PARENTHESISED_GUARDED_RE = re.compile(
    r"\(\s*(?:esp_ota_set_boot_partition|ff_txn_save|ff_selftest_run"
    r"|ff_selftest_freeze|restore_boot_partition)\s*\)\s*\("
)


def _ota_task() -> str:
    return _function_body(_code(read_c_family("ff_ota")), "ota_task")


def test_the_digest_is_checked_before_the_boot_pointer_moves() -> None:
    task = _ota_task()
    assert task.count("partition_digest(") == 1, "one read-back, not one per side of finish()"
    assert task.index("partition_digest(") < task.index("esp_https_ota_finish(")


def test_a_mismatch_aborts_and_never_touches_the_boot_partition() -> None:
    task = _ota_task()
    start = task.index("if (strcmp(digest, cmd->sha256) != 0)")
    branch = task[start : task.index("goto done", start)]
    assert "esp_https_ota_abort(handle)" in branch
    assert "restore_boot_partition" not in branch
    assert "esp_https_ota_finish" not in branch
    assert "strcasecmp(digest" not in _code(read_c_family("ff_ota"))


def test_the_boot_partition_is_set_only_by_the_undo() -> None:
    assert c_call_sites_in_family("ff_ota", "esp_ota_set_boot_partition") == [
        "ff_ota_dock_stage",
        "restore_boot_partition",
        "try_delta_ota",
    ]


def test_no_parenthesised_call_bypasses_a_guard() -> None:
    """D-4: zero parenthesised `(fn)(...)` calls in component C, and `c_call_sites` catches them."""
    for path in sorted(COMPONENT_SRC.glob("*.c")):
        text = path.read_text(encoding="utf-8")
        assert PARENTHESISED_GUARDED_RE.search(text) is None, (
            f"parenthesised guarded call in {path.name}"
        )

    synthetic = """
    static void sneaky(void) {
        (esp_ota_set_boot_partition)(target);
        ((ff_selftest_run))(cb);
    }
    """
    assert c_call_sites(synthetic, "esp_ota_set_boot_partition") == ["sneaky"]
    assert c_call_sites(synthetic, "ff_selftest_run") == ["sneaky"]

    aliased = """
    static void via_ptr(void) {
        void *fn = esp_ota_set_boot_partition;
        (void)fn;
    }
    """
    with pytest.raises(AssertionError, match="function-pointer alias"):
        c_call_sites(aliased, "esp_ota_set_boot_partition")


def test_flash_encryption_is_a_compile_error() -> None:
    assert re.search(
        r"#if CONFIG_SECURE_FLASH_ENC_ENABLED\s*\n\s*#error ", _code(read_c_family("ff_ota"))
    )


def test_the_slot_size_is_checked_before_anything_is_fetched() -> None:
    task = _ota_task()
    guard = task.index("cmd->size > target->size")
    assert guard < task.index("resolve_artifact_url(") < task.index("esp_https_ota_begin(")


def test_a_malformed_digest_is_refused_at_the_seam() -> None:
    mqtt = _code(read_c_family("ff_mqtt"))
    stage = _function_body(mqtt, "on_stage")
    assert stage.index("is_lowercase_sha256(") < stage.index("ff_ota_start(")
    assert '"artifact sha256 malformed"' in stage
    validator = _function_body(mqtt, "is_lowercase_sha256")
    for forbidden in ("tolower", "toupper", "isxdigit"):
        assert forbidden not in validator, forbidden


def _compile_verify_harness(tmp_path: Path, *, prod_build: bool = False) -> ctypes.CDLL:
    gcc = shutil.which("gcc")
    assert gcc is not None, "gcc must be available to compile host C verification tests"

    ota_code = _code(read_c_family("ff_ota"))
    assert "if (strcmp(digest, cmd->sha256) != 0)" in _function_body(ota_code, "ota_task")
    assert "if (!verify_artifact_signature(digest_raw, cmd->sig, &sig_detail))" in _function_body(
        ota_code, "ota_task"
    )
    assert "if (strcmp(digest, cmd->sha256) != 0)" in _function_body(ota_code, "ff_ota_dock_stage")
    assert "if (!verify_artifact_signature(digest_raw, cmd->sig, &sig_detail))" in _function_body(
        ota_code, "ff_ota_dock_stage"
    )

    _, fn_sha256 = find_c_function("is_lowercase_sha256")
    fn_pending = extract_c_function(FF_MQTT_C.read_text(encoding="utf-8"), "pending_verify")
    fn_ota_state = extract_c_function(FF_OTA_C.read_text(encoding="utf-8"), "ota_state_name")
    _, fn_choose_slot = find_c_function("choose_target_slot")
    fn_verify_sig = extract_c_function(
        (COMPONENT_SRC / "ff_ota_verify.c").read_text(encoding="utf-8"),
        "verify_artifact_signature",
    )

    prod_define = "#define FF_OTA_PRODUCTION_BUILD 1\n" if prod_build else ""
    dev_pem_escaped = DEFAULT_PRIMARY_PUBLIC_KEY_PEM.replace("\n", "\\n")

    harness_c = f"""
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

{prod_define}
#define FF_OTA_REQUIRE_SIGNATURE 1

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_NOT_FOUND 0x105

typedef enum {{
    ESP_OTA_IMG_NEW = 0,
    ESP_OTA_IMG_PENDING_VERIFY = 1,
    ESP_OTA_IMG_VALID = 2,
    ESP_OTA_IMG_INVALID = 3,
    ESP_OTA_IMG_ABORTED = 4,
    ESP_OTA_IMG_UNDEFINED = 5,
}} esp_ota_img_states_t;

#define ESP_PARTITION_TYPE_APP 0x00
#define ESP_PARTITION_SUBTYPE_APP_OTA_MIN 0x10
#define ESP_PARTITION_SUBTYPE_APP_OTA_MAX 0x20

typedef struct {{
    int type;
    int subtype;
    uint32_t address;
    uint32_t size;
    char label[17];
}} esp_partition_t;

typedef struct {{
    char cmd_id[64];
    char sha256[65];
    char sig[160];
}} ff_ota_cmd_t;

static const char *TAG = "ff-test";
#define ESP_LOGI(tag, fmt, ...) ((void)(tag))
#define ESP_LOGW(tag, fmt, ...) ((void)(tag))
#define ESP_LOGE(tag, fmt, ...) ((void)(tag))
static const char *esp_err_to_name(esp_err_t e) {{ (void)e; return "err"; }}

static esp_partition_t g_slots[2] = {{
    {{ ESP_PARTITION_TYPE_APP, 0x10, 0x20000, 1966080, "ota_0" }},
    {{ ESP_PARTITION_TYPE_APP, 0x11, 0x200000, 1966080, "ota_1" }},
}};
static const esp_partition_t *g_running = &g_slots[0];
static const esp_partition_t *g_boot = &g_slots[0];
static const esp_partition_t *g_next = &g_slots[1];
static esp_err_t g_state_err = ESP_OK;
static esp_ota_img_states_t g_running_state = ESP_OTA_IMG_VALID;
static char g_last_fail[128];

static const esp_partition_t *esp_ota_get_running_partition(void) {{ return g_running; }}
static const esp_partition_t *esp_ota_get_boot_partition(void) {{ return g_boot; }}
static const esp_partition_t *esp_ota_get_next_update_partition(const esp_partition_t *p) {{
    (void)p;
    return g_next;
}}
static esp_err_t esp_ota_get_state_partition(const esp_partition_t *p, esp_ota_img_states_t *st) {{
    (void)p;
    if (g_state_err != ESP_OK) return g_state_err;
    *st = g_running_state;
    return ESP_OK;
}}
static void fail(const ff_ota_cmd_t *cmd, const char *detail) {{
    (void)cmd;
    snprintf(g_last_fail, sizeof(g_last_fail), "%s", detail ? detail : "");
}}

/* Minimal mbedTLS stubs controlled by deterministic test vectors */
typedef struct {{ int slot_ok; }} mbedtls_pk_context;
#define MBEDTLS_MD_SHA256 1
static bool g_dev_key_in_ring = false;
static int g_pk_verify_rc = 0;
static uint8_t g_expected_digest[32];
static const char *s_signing_pubkey_ring[2] = {{ "{dev_pem_escaped}", "{dev_pem_escaped}" }};
static const char *signing_pubkey_slot(size_t i) {{ return s_signing_pubkey_ring[i]; }}
static bool ff_ota_uses_dev_signing_key(void) {{ return g_dev_key_in_ring; }}
static void mbedtls_pk_init(mbedtls_pk_context *ctx) {{ ctx->slot_ok = 0; }}
static void mbedtls_pk_free(mbedtls_pk_context *ctx) {{ ctx->slot_ok = 0; }}
static int mbedtls_pk_parse_public_key(mbedtls_pk_context *ctx, const unsigned char *key, size_t len) {{
    (void)key; (void)len;
    ctx->slot_ok = 1;
    return 0;
}}
static int mbedtls_pk_verify(mbedtls_pk_context *ctx, int md, const uint8_t *hash, size_t hlen,
                             const uint8_t *sig, size_t slen) {{
    (void)ctx; (void)md; (void)sig; (void)slen;
    if (hlen != 32 || memcmp(hash, g_expected_digest, 32) != 0) {{
        return -1;
    }}
    return g_pk_verify_rc;
}}

static int b64_val(unsigned char c) {{
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+') return 62;
    if (c == '/') return 63;
    return -1;
}}
static int mbedtls_base64_decode(unsigned char *dst, size_t dlen, size_t *olen,
                                 const unsigned char *src, size_t slen) {{
    if (slen == 0 || (slen % 4) != 0) return -1;
    size_t out = 0;
    for (size_t i = 0; i < slen; i += 4) {{
        int a = b64_val(src[i]);
        int b = b64_val(src[i + 1]);
        int c = src[i + 2] == '=' ? 0 : b64_val(src[i + 2]);
        int d = src[i + 3] == '=' ? 0 : b64_val(src[i + 3]);
        if (a < 0 || b < 0 || c < 0 || d < 0) return -1;
        uint32_t v = ((uint32_t)a << 18) | ((uint32_t)b << 12) | ((uint32_t)c << 6) | (uint32_t)d;
        if (out >= dlen) return -1;
        dst[out++] = (unsigned char)((v >> 16) & 0xFF);
        if (src[i + 2] != '=') {{
            if (out >= dlen) return -1;
            dst[out++] = (unsigned char)((v >> 8) & 0xFF);
        }}
        if (src[i + 3] != '=') {{
            if (out >= dlen) return -1;
            dst[out++] = (unsigned char)(v & 0xFF);
        }}
    }}
    *olen = out;
    return 0;
}}

{fn_sha256}
{fn_pending}
{fn_ota_state}
{fn_choose_slot}
{fn_verify_sig}

bool exported_is_lowercase_sha256(const char *s) {{ return is_lowercase_sha256(s); }}

bool exported_pending_verify(int state, int err) {{
    g_running = &g_slots[0];
    g_running_state = (esp_ota_img_states_t)state;
    g_state_err = err;
    return pending_verify();
}}

int exported_choose_slot(int running_state, int boot_idx, int next_idx, char *fail_out, size_t cap) {{
    g_last_fail[0] = '\\0';
    g_running = &g_slots[0];
    g_running_state = (esp_ota_img_states_t)running_state;
    g_state_err = ESP_OK;
    g_boot = boot_idx >= 0 ? &g_slots[boot_idx] : NULL;
    g_next = next_idx >= 0 ? &g_slots[next_idx] : NULL;
    ff_ota_cmd_t cmd = {{0}};
    snprintf(cmd.cmd_id, sizeof(cmd.cmd_id), "cmd-1");
    const esp_partition_t *res = choose_target_slot(&cmd);
    snprintf(fail_out, cap, "%s", g_last_fail);
    if (res == NULL) return -1;
    return res == &g_slots[1] ? 1 : 0;
}}

bool exported_verify_sig(const uint8_t digest[32], const uint8_t expected[32], const char *sig,
                         int pk_rc, bool dev_key, char *detail_out, size_t cap) {{
    memcpy(g_expected_digest, expected, 32);
    g_pk_verify_rc = pk_rc;
    g_dev_key_in_ring = dev_key;
    const char *detail = "";
    bool ok = verify_artifact_signature(digest, sig, &detail);
    snprintf(detail_out, cap, "%s", detail ? detail : "");
    return ok;
}}
"""
    so_path = tmp_path / ("libff_verify_prod.so" if prod_build else "libff_verify.so")
    proc = subprocess.run(  # noqa: S603
        [
            gcc,
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wno-unused-variable",
            "-Wno-unused-function",
            "-shared",
            "-fPIC",
            "-x",
            "c",
            "-",
            "-o",
            str(so_path),
        ],
        input=harness_c.encode("utf-8"),
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    lib = ctypes.CDLL(str(so_path))
    lib.exported_is_lowercase_sha256.argtypes = [ctypes.c_char_p]
    lib.exported_is_lowercase_sha256.restype = ctypes.c_bool
    lib.exported_pending_verify.argtypes = [ctypes.c_int, ctypes.c_int]
    lib.exported_pending_verify.restype = ctypes.c_bool
    lib.exported_choose_slot.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_size_t,
    ]
    lib.exported_choose_slot.restype = ctypes.c_int
    lib.exported_verify_sig.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_bool,
        ctypes.c_char_p,
        ctypes.c_size_t,
    ]
    lib.exported_verify_sig.restype = ctypes.c_bool
    return lib


def test_the_mismatch_branch_is_taken_on_inequality(tmp_path: Path) -> None:
    """T-3: Compile and execute firmware verification, SHA-256, pending_verify, and slot selection."""
    lib = _compile_verify_harness(tmp_path, prod_build=False)
    prod_lib = _compile_verify_harness(tmp_path, prod_build=True)

    # 1. `is_lowercase_sha256`: exact 64 lowercase hex passes; inequality/uppercase/short/long fail.
    assert lib.exported_is_lowercase_sha256(b"a" * 64) is True
    assert lib.exported_is_lowercase_sha256(b"0123456789abcdef" * 4) is True
    assert lib.exported_is_lowercase_sha256(b"A" * 64) is False
    assert lib.exported_is_lowercase_sha256(b"a" * 63) is False
    assert lib.exported_is_lowercase_sha256(b"a" * 65) is False
    assert lib.exported_is_lowercase_sha256(b"g" * 64) is False

    # 2. `pending_verify`: true ONLY on ESP_OTA_IMG_PENDING_VERIFY (1) with ESP_OK (0).
    assert lib.exported_pending_verify(1, 0) is True
    assert lib.exported_pending_verify(2, 0) is False  # VALID
    assert lib.exported_pending_verify(0, 0) is False  # NEW
    assert lib.exported_pending_verify(1, -1) is False  # read error

    # 3. `choose_target_slot`: chooses spare slot (1) when VALID & boot==running; refuses mismatches.
    detail_buf = ctypes.create_string_buffer(128)
    assert lib.exported_choose_slot(2, 0, 1, detail_buf, 128) == 1
    assert lib.exported_choose_slot(1, 0, 1, detail_buf, 128) == -1
    assert b"not confirmed yet" in detail_buf.value
    assert lib.exported_choose_slot(2, 1, 1, detail_buf, 128) == -1
    assert b"already staged" in detail_buf.value
    assert lib.exported_choose_slot(2, 0, 0, detail_buf, 128) == -1
    assert b"no spare ota slot" in detail_buf.value

    # 4. `verify_artifact_signature`: passes on matching digest + rc==0; fails on inequality or bad sig.
    der_sig = b"\x30\x44" + b"\x02\x20" + (b"\x11" * 32) + b"\x02\x20" + (b"\x22" * 32)
    valid_sig = b"ecdsa-p256-sha256:" + base64.b64encode(der_sig)
    digest_a = b"\xaa" * 32
    digest_b = b"\xbb" * 32

    assert lib.exported_verify_sig(digest_a, digest_a, valid_sig, 0, False, detail_buf, 128) is True
    # Digest inequality -> mismatch branch taken (`signature invalid`, returns False)
    assert (
        lib.exported_verify_sig(digest_a, digest_b, valid_sig, 0, False, detail_buf, 128) is False
    )
    assert detail_buf.value == b"signature invalid"
    # Non-zero mbedtls_pk_verify return -> returns False
    assert (
        lib.exported_verify_sig(digest_a, digest_a, valid_sig, -1, False, detail_buf, 128) is False
    )
    assert detail_buf.value == b"signature invalid"
    # Missing signature under FF_OTA_REQUIRE_SIGNATURE=1 -> returns False
    assert lib.exported_verify_sig(digest_a, digest_a, b"", 0, False, detail_buf, 128) is False
    assert detail_buf.value == b"signature missing"
    # Production build refuses dev key in ring (`D-1 / A-8`)
    assert (
        prod_lib.exported_verify_sig(digest_a, digest_a, valid_sig, 0, True, detail_buf, 128)
        is False
    )
    assert detail_buf.value == b"production ring carries dev key"


def _extract_ota_sig_ladder() -> str:
    """Extract the real signature preprocessor ladder and key-slot helpers from the `ff_ota` family."""
    raw = read_c_family("ff_ota")
    start = raw.index("#define FF_OTA_DEV_PRIMARY_PUBKEY_PEM")
    end = raw.index("/* The URL the artifact link redirects to.", start)
    return raw[start:end]


def _compile_sig_ladder_case(
    tmp_path: Path,
    name: str,
    prelude_c: str,
) -> subprocess.CompletedProcess[bytes]:
    gcc = shutil.which("gcc")
    assert gcc is not None, "gcc must be available to compile host C verification tests"
    ladder = _extract_ota_sig_ladder()
    src = f"""
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

{prelude_c}
{ladder}

bool exported_requires_sig(void) {{ return ff_ota_requires_signature(); }}
bool exported_uses_dev_key(void) {{ return ff_ota_uses_dev_signing_key(); }}
"""
    so_path = tmp_path / f"libff_ladder_{name}.so"
    return subprocess.run(  # noqa: S603
        [
            gcc,
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wno-unused-function",
            "-shared",
            "-fPIC",
            "-x",
            "c",
            "-",
            "-o",
            str(so_path),
        ],
        input=src.encode("utf-8"),
        capture_output=True,
    )


def test_the_signature_ladder_under_each_define_set(tmp_path: Path) -> None:
    """D-23 & D-24: Compile `ff_ota.c`'s un-overridden `#define` ladder & real `ff_ota_uses_dev_signing_key()`."""
    custom_a = (
        '"-----BEGIN PUBLIC KEY-----\\n'
        "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEAAAAAAAAAAAAAAAAAAAAAAAAAAAA\\n"
        "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA==\\n"
        '-----END PUBLIC KEY-----\\n"'
    )
    custom_b = (
        '"-----BEGIN PUBLIC KEY-----\\n'
        "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEBBBBBBBBBBBBBBBBBBBBBBBBBBBB\\n"
        "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB==\\n"
        '-----END PUBLIC KEY-----\\n"'
    )

    # 1. Default build (no defines): signature required by default, dev keys active (`M2a`, `M2b`).
    p_default = _compile_sig_ladder_case(tmp_path, "default", "")
    assert p_default.returncode == 0, p_default.stderr.decode("utf-8", errors="replace")
    lib_default = ctypes.CDLL(str(tmp_path / "libff_ladder_default.so"))
    lib_default.exported_requires_sig.restype = ctypes.c_bool
    lib_default.exported_uses_dev_key.restype = ctypes.c_bool
    assert lib_default.exported_requires_sig() is True
    assert lib_default.exported_uses_dev_key() is True

    # 2. Explicit dev opt-out `CONFIG_FF_OTA_REQUIRE_SIGNATURE=0` (non-prod): disables requirement.
    p_optout = _compile_sig_ladder_case(
        tmp_path, "optout", "#define CONFIG_FF_OTA_REQUIRE_SIGNATURE 0\n"
    )
    assert p_optout.returncode == 0, p_optout.stderr.decode("utf-8", errors="replace")
    lib_optout = ctypes.CDLL(str(tmp_path / "libff_ladder_optout.so"))
    lib_optout.exported_requires_sig.restype = ctypes.c_bool
    assert lib_optout.exported_requires_sig() is False

    # 3. D-23 regression: Kconfig `string` options default to `""`; under CONFIG_FF_OTA_PRODUCTION_BUILD=1
    #    the `#error` MUST fire instead of silently compiling with dev keys.
    p_kconfig_empty = _compile_sig_ladder_case(
        tmp_path,
        "kconfig_empty",
        "#define CONFIG_FF_OTA_PRODUCTION_BUILD 1\n"
        '#define CONFIG_FF_OTA_SIGNING_PUBKEY_PRIMARY_PEM ""\n'
        '#define CONFIG_FF_OTA_SIGNING_PUBKEY_SECONDARY_PEM ""\n',
    )
    assert p_kconfig_empty.returncode != 0
    assert b"FF_OTA_PRODUCTION_BUILD" in p_kconfig_empty.stderr

    # 4. Single-slot override under production build MUST fail compile.
    p_single = _compile_sig_ladder_case(
        tmp_path,
        "single_slot",
        f"#define FF_OTA_PRODUCTION_BUILD 1\n#define FF_OTA_SIGNING_PUBKEY_PRIMARY_PEM {custom_a}\n",
    )
    assert p_single.returncode != 0

    # 5. Empty-string macro overrides under production build MUST fail `_Static_assert`.
    p_empty_macros = _compile_sig_ladder_case(
        tmp_path,
        "empty_macros",
        "#define FF_OTA_PRODUCTION_BUILD 1\n"
        '#define FF_OTA_SIGNING_PUBKEY_PRIMARY_PEM ""\n'
        '#define FF_OTA_SIGNING_PUBKEY_SECONDARY_PEM ""\n',
    )
    assert p_empty_macros.returncode != 0

    # 6. Production build with both custom PEMs forces signature=1 even if CONFIG_FF_OTA_REQUIRE_SIGNATURE=0.
    p_prod_ok = _compile_sig_ladder_case(
        tmp_path,
        "prod_ok",
        f"#define CONFIG_FF_OTA_PRODUCTION_BUILD 1\n"
        f"#define CONFIG_FF_OTA_REQUIRE_SIGNATURE 0\n"
        f"#define FF_OTA_SIGNING_PUBKEY_PRIMARY_PEM {custom_a}\n"
        f"#define FF_OTA_SIGNING_PUBKEY_SECONDARY_PEM {custom_b}\n",
    )
    assert p_prod_ok.returncode == 0, p_prod_ok.stderr.decode("utf-8", errors="replace")
    lib_prod_ok = ctypes.CDLL(str(tmp_path / "libff_ladder_prod_ok.so"))
    lib_prod_ok.exported_requires_sig.restype = ctypes.c_bool
    lib_prod_ok.exported_uses_dev_key.restype = ctypes.c_bool
    assert lib_prod_ok.exported_requires_sig() is True
    assert lib_prod_ok.exported_uses_dev_key() is False

    # 7. EMBED_TXTFILES path (`FF_OTA_EMBEDDED_PUBKEYS=1`) with two custom PEM buffers compiles & clears dev check.
    p_embed = _compile_sig_ladder_case(
        tmp_path,
        "embed_ok",
        f"#define FF_OTA_PRODUCTION_BUILD 1\n"
        f"#define FF_OTA_EMBEDDED_PUBKEYS 1\n"
        f"const char _binary_ff_ota_pubkey_primary_pem_start[] = {custom_a};\n"
        f"const char _binary_ff_ota_pubkey_secondary_pem_start[] = {custom_b};\n",
    )
    assert p_embed.returncode == 0, p_embed.stderr.decode("utf-8", errors="replace")
    lib_embed = ctypes.CDLL(str(tmp_path / "libff_ladder_embed_ok.so"))
    lib_embed.exported_requires_sig.restype = ctypes.c_bool
    lib_embed.exported_uses_dev_key.restype = ctypes.c_bool
    assert lib_embed.exported_requires_sig() is True
    assert lib_embed.exported_uses_dev_key() is False


def test_cargo_and_dock_paths_pin_their_digest_and_signature_checks(tmp_path: Path) -> None:
    """D-24: Compile & execute `run_cargo_ota`, `ff_ota_dock_stage`, `ff_mqtt_confirm_offline`, and `secrets_retry_timer_cb`."""
    gcc = shutil.which("gcc")
    assert gcc is not None, "gcc must be available to compile host C verification tests"

    sec_raw = (COMPONENT_SRC / "ff_sec.c").read_text(encoding="utf-8")

    # Pin download truncation / size mismatch checks in `ota_task` (`ff_ota.c:1092, 1107`).
    ota_task_code = _ota_task()
    assert "if (!esp_https_ota_is_complete_data_received(handle))" in ota_task_code
    assert 'fail(cmd, "truncated download");' in ota_task_code
    assert "if (cmd->size != 0 && got != cmd->size)" in ota_task_code
    assert 'fail(cmd, "size mismatch");' in ota_task_code

    _, fn_hex = find_c_function("hex_encode")
    _, fn_cargo = find_c_function("run_cargo_ota")
    _, fn_dock = find_c_function("ff_ota_dock_stage")
    _, fn_confirm_offline = find_c_function("ff_mqtt_confirm_offline")
    fn_sec_retry = extract_c_function(sec_raw, "secrets_retry_timer_cb")

    harness_c = f"""
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_ARG 0x102
#define ESP_ERR_INVALID_STATE 0x103
#define ESP_ERR_INVALID_SIZE 0x104
#define ESP_ERR_NOT_SUPPORTED 0x106
#define ESP_ERR_INVALID_CRC 0x109
#define OTA_RESOLVED_URL_MAX 128
#define OTA_READBACK_CHUNK 64
#define OTA_HTTP_TIMEOUT_MS 1000
#define OTA_STALL_MS 60000
#define OTA_HTTP_RX_BUFFER 64
#define OTA_HTTP_TX_BUFFER 64
#define OTA_MAX_RETRIES 1
#define OTA_RETRY_BASE_MS 1
#define HTTP_METHOD_GET 0
#define FF_STATUS_STAGING 1
#define FF_STATUS_DOWNLOADING 2
#define FF_STATUS_VERIFYING 3
#define FF_STATUS_STAGED 4
#define FF_STATUS_APPLYING 5
#define FF_STATUS_REBOOTING 6
#define FF_STATUS_AWAITING_SAFE_WINDOW 7
#define FF_STATUS_PCT_NONE -1
#define FF_DETAIL_APPLY_WAITS "waits"
#define WHY_REJECTED "rejected"
#define pdMS_TO_TICKS(ms) (ms)

typedef int portMUX_TYPE;
#define portENTER_CRITICAL(l) ((void)(l))
#define portEXIT_CRITICAL(l) ((void)(l))
#define SECRETS_MAX_RETRY_ROUNDS 5

typedef struct {{
    char cmd_id[64];
    char url[128];
    char sha256[65];
    char sig[160];
    char type[32];
    char version[32];
    uint32_t size;
    bool apply_now;
    uint32_t confirm_timeout_s;
}} ff_ota_cmd_t;

typedef struct {{ uint32_t address; uint32_t size; char label[17]; }} esp_partition_t;
typedef uint32_t esp_ota_handle_t;
typedef esp_err_t (*ff_cargo_write_fn_t)(size_t offset, const uint8_t *data, size_t len, void *ctx);
typedef esp_err_t (*ff_cargo_finish_fn_t)(size_t total, const char *sha256, const char *ver, void *ctx);
typedef struct {{
    char type[32];
    ff_cargo_write_fn_t write_cb;
    ff_cargo_finish_fn_t finish_cb;
    void *ctx;
}} ff_cargo_handler_t;

typedef struct {{
    const char *url; int method; const char *cert_pem; const char *client_cert_pem;
    const char *client_key_pem; void *crt_bundle_attach; int timeout_ms;
    bool keep_alive_enable; int buffer_size; int buffer_size_tx;
}} esp_http_client_config_t;
typedef struct {{ size_t pos; }} mock_http_t;
typedef mock_http_t *esp_http_client_handle_t;

static void *esp_crt_bundle_attach = NULL;
static const char *ff_cfg_ca_pem(void) {{ return NULL; }}
static const char *ff_cfg_api_base(void) {{ return NULL; }}
static bool ff_cfg_same_origin(const char *a, const char *b) {{ (void)a; (void)b; return false; }}
static bool ff_store_load_mtls(const char **c, const char **k) {{ *c = NULL; *k = NULL; return false; }}
static portMUX_TYPE s_cancel_lock = 0;
static volatile bool s_running = false;
static volatile bool s_dock_staging = false;
static char g_last_fail[64];
static int g_finish_calls = 0;
static int g_set_boot_calls = 0;
static bool g_sig_ok = true;
static uint8_t g_computed_digest[32];
static uint8_t g_http_body[16] = {{1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16}};
static mock_http_t g_http_client;
static esp_partition_t g_slot = {{ 0x200000, 1966080, "ota_1" }};

static bool cancel_requested(void) {{ return false; }}
static int64_t esp_timer_get_time(void) {{ return 1000000LL; }}
static void vTaskDelay(uint32_t t) {{ (void)t; }}
static void report_cancelled(const ff_ota_cmd_t *c) {{ (void)c; }}
static void fail(const ff_ota_cmd_t *c, const char *d) {{
    (void)c; snprintf(g_last_fail, sizeof(g_last_fail), "%s", d ? d : "");
}}
static void ff_mqtt_publish_status(const char *id, int st, int pct, const char *d) {{
    (void)id; (void)st; (void)pct; (void)d;
}}
static void ff_mqtt_complete_cargo(const char *id, const char *t, const char *v) {{
    (void)id; (void)t; (void)v;
}}
static esp_err_t resolve_artifact_url(const char *u, char *out) {{
    snprintf(out, OTA_RESOLVED_URL_MAX, "%s", u); return ESP_OK;
}}
static esp_http_client_handle_t esp_http_client_init(const esp_http_client_config_t *c) {{
    (void)c; g_http_client.pos = 0; return &g_http_client;
}}
static esp_err_t esp_http_client_open(esp_http_client_handle_t c, int l) {{ (void)c; (void)l; return ESP_OK; }}
static int64_t esp_http_client_fetch_headers(esp_http_client_handle_t c) {{ (void)c; return sizeof(g_http_body); }}
static int g_http_status = 200;
static int g_write_calls = 0;
static int esp_http_client_get_status_code(esp_http_client_handle_t c) {{ (void)c; return g_http_status; }}
static esp_err_t esp_http_client_set_header(esp_http_client_handle_t c, const char *k, const char *v) {{
    (void)c; (void)k; (void)v; return ESP_OK;
}}
static esp_err_t esp_http_client_close(esp_http_client_handle_t c) {{ (void)c; return ESP_OK; }}
static esp_err_t esp_http_client_cleanup(esp_http_client_handle_t c) {{ (void)c; return ESP_OK; }}
static bool esp_http_client_is_complete_data_received(esp_http_client_handle_t c) {{
    return c->pos >= sizeof(g_http_body);
}}
static int esp_http_client_read(esp_http_client_handle_t c, char *b, int len) {{
    size_t rem = sizeof(g_http_body) - c->pos;
    if (rem == 0) return 0;
    size_t n = rem < (size_t)len ? rem : (size_t)len;
    memcpy(b, g_http_body + c->pos, n);
    c->pos += n;
    return (int)n;
}}
typedef struct {{ int dummy; }} mbedtls_sha256_context;
static void mbedtls_sha256_init(mbedtls_sha256_context *c) {{ c->dummy = 0; }}
static int mbedtls_sha256_starts(mbedtls_sha256_context *c, int i) {{ (void)c; (void)i; return 0; }}
static int mbedtls_sha256_update(mbedtls_sha256_context *c, const uint8_t *d, size_t l) {{ (void)c; (void)d; (void)l; return 0; }}
static int mbedtls_sha256_finish(mbedtls_sha256_context *c, uint8_t out[32]) {{
    (void)c; memcpy(out, g_computed_digest, 32); return 0;
}}
static void mbedtls_sha256_free(mbedtls_sha256_context *c) {{ (void)c; }}
static bool verify_artifact_signature(const uint8_t d[32], const char *s, const char **out) {{
    (void)d; (void)s;
    if (!g_sig_ok) {{ *out = "signature invalid"; return false; }}
    return true;
}}
static esp_err_t dummy_write_cb(size_t o, const uint8_t *d, size_t l, void *ctx) {{
    (void)o; (void)d; (void)l; (void)ctx; g_write_calls++; return ESP_OK;
}}
static esp_err_t dummy_finish_cb(size_t t, const char *s, const char *v, void *ctx) {{
    (void)t; (void)s; (void)v; (void)ctx; g_finish_calls++; return ESP_OK;
}}
static ff_cargo_handler_t g_cargo = {{ "mcu_fw", dummy_write_cb, dummy_finish_cb, NULL }};
static const ff_cargo_handler_t *find_cargo_handler(const char *t) {{
    return strcmp(t, "mcu_fw") == 0 ? &g_cargo : NULL;
}}
static const esp_partition_t *choose_target_slot(const ff_ota_cmd_t *c) {{ (void)c; return &g_slot; }}
static esp_err_t esp_ota_begin(const esp_partition_t *p, size_t l, esp_ota_handle_t *h) {{ (void)p; (void)l; *h = 1; return ESP_OK; }}
static esp_err_t esp_ota_write(esp_ota_handle_t h, const void *d, size_t l) {{ (void)h; (void)d; (void)l; return ESP_OK; }}
static esp_err_t esp_ota_abort(esp_ota_handle_t h) {{ (void)h; return ESP_OK; }}
static esp_err_t esp_ota_end(esp_ota_handle_t h) {{ (void)h; return ESP_OK; }}
static esp_err_t esp_ota_set_boot_partition(const esp_partition_t *p) {{ (void)p; g_set_boot_calls++; return ESP_OK; }}
static bool restore_boot_partition(const char *w) {{ (void)w; return true; }}
static esp_err_t ff_txn_save(const char *id, uint32_t a, uint32_t t) {{ (void)id; (void)a; (void)t; return ESP_OK; }}
static esp_err_t ff_txn_clear_if(const char *id) {{ (void)id; return ESP_OK; }}
static bool ff_safe_window_is_safe(void) {{ return true; }}
static esp_err_t partition_digest(const esp_partition_t *p, size_t l, char out[65], uint8_t raw[32]) {{
    (void)p; (void)l;
    memcpy(raw, g_computed_digest, 32);
    static const char HEX[] = "0123456789abcdef";
    for (int i = 0; i < 32; i++) {{ out[i*2] = HEX[raw[i]>>4]; out[i*2+1] = HEX[raw[i]&0xf]; }}
    out[64] = '\\0';
    return ESP_OK;
}}

{fn_hex}
{fn_cargo}
{fn_dock}

/* Stubs for ff_mqtt_confirm_offline (`ff_mqtt.c:2365`) */
#define TXN_BOOTED_NEW 1
#define TXN_CONFIRMING 2
#define DETAIL_SELFTEST_TIMED_OUT "timeout"
typedef struct {{ int kind; char cmd_id[32]; }} txn_t;
static portMUX_TYPE s_decide_lock = 0;
static volatile bool s_boot_classified = true;
static bool claim_boot_classify(void) {{ return false; }}
static volatile bool s_rollback_decided = false;
static bool s_selftest_registered = true;
static txn_t s_txn = {{ TXN_BOOTED_NEW, "cmd-1" }};
static char s_reboot_cmd_id[32];
static bool ff_selftest_freeze(void) {{ return true; }}
static void ff_identity_note_selftest(bool v) {{ (void)v; }}
static bool ff_safe_window_freeze(void) {{ return true; }}
static void ff_identity_note_safe_window(bool v) {{ (void)v; }}
static void ff_txn_init(void) {{}}
static esp_err_t ff_txn_last_reboot_cmd(char *b, size_t l) {{ (void)b; (void)l; return ESP_OK; }}
static void classify_txn(void) {{}}
static bool pending_verify(void) {{ return true; }}
static esp_err_t ff_txn_set_detail(const char *id, const char *d) {{ (void)id; (void)d; return ESP_OK; }}
static void selftest_done(bool ok, const char *r) {{ (void)ok; (void)r; }}
static esp_err_t ff_selftest_run(void (*cb)(bool, const char *)) {{ (void)cb; return ESP_OK; }}

{fn_confirm_offline}

/* Stubs for secrets_retry_timer_cb (`ff_sec.c:117`) */
static portMUX_TYPE s_sec_lock = 0;
static volatile bool s_sync_in_flight = false;
static volatile uint32_t s_local_rev = 0;
static volatile uint32_t s_target_rev = 2;
static volatile uint32_t s_retry_rounds = 0;
static int g_start_sync_calls = 0;
static void start_sync_task(void) {{ g_start_sync_calls++; }}

{fn_sec_retry}

int test_cargo_case(bool bad_sha, bool bad_sig, int http_status, char *fail_out, size_t cap) {{
    memset(g_computed_digest, 0xaa, 32);
    g_sig_ok = !bad_sig;
    g_http_status = http_status;
    g_write_calls = 0;
    g_finish_calls = 0;
    g_last_fail[0] = '\\0';
    ff_ota_cmd_t cmd = {{0}};
    snprintf(cmd.cmd_id, sizeof(cmd.cmd_id), "c1");
    snprintf(cmd.url, sizeof(cmd.url), "https://e.test/x");
    snprintf(cmd.type, sizeof(cmd.type), "mcu_fw");
    snprintf(cmd.version, sizeof(cmd.version), "1.0");
    cmd.size = sizeof(g_http_body);
    memset(cmd.sha256, bad_sha ? 'b' : 'a', 64);
    cmd.sha256[64] = '\\0';
    run_cargo_ota(&cmd);
    snprintf(fail_out, cap, "%s", g_last_fail);
    return g_finish_calls;
}}

int test_dock_case(bool is_cargo, bool bad_sha, bool bad_sig, char *fail_out, size_t cap) {{
    memset(g_computed_digest, 0xaa, 32);
    g_sig_ok = !bad_sig;
    g_finish_calls = 0;
    g_set_boot_calls = 0;
    g_last_fail[0] = '\\0';
    ff_ota_cmd_t cmd = {{0}};
    snprintf(cmd.cmd_id, sizeof(cmd.cmd_id), "d1");
    snprintf(cmd.type, sizeof(cmd.type), "%s", is_cargo ? "mcu_fw" : "app");
    snprintf(cmd.version, sizeof(cmd.version), "1.0");
    cmd.size = sizeof(g_http_body);
    memset(cmd.sha256, bad_sha ? 'b' : 'a', 64);
    cmd.sha256[64] = '\\0';
    (void)ff_ota_dock_stage(&cmd, g_http_body, sizeof(g_http_body));
    snprintf(fail_out, cap, "%s", g_last_fail);
    return is_cargo ? g_finish_calls : g_set_boot_calls;
}}

int test_confirm_offline_rollback_guard(bool rollback_decided) {{
    s_boot_classified = true;
    s_selftest_registered = true;
    s_rollback_decided = rollback_decided;
    return ff_mqtt_confirm_offline();
}}

int test_sec_retry_cap(uint32_t initial_rounds) {{
    s_sync_in_flight = false;
    s_local_rev = 0;
    s_target_rev = 2;
    s_retry_rounds = initial_rounds;
    g_start_sync_calls = 0;
    secrets_retry_timer_cb(NULL);
    return g_start_sync_calls;
}}
"""
    so_path = tmp_path / "libff_cargo_dock_mutants.so"
    proc = subprocess.run(  # noqa: S603
        [
            gcc,
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wno-unused-function",
            "-shared",
            "-fPIC",
            "-x",
            "c",
            "-",
            "-o",
            str(so_path),
        ],
        input=harness_c.encode("utf-8"),
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")

    lib = ctypes.CDLL(str(so_path))
    lib.test_cargo_case.argtypes = [
        ctypes.c_bool,
        ctypes.c_bool,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_size_t,
    ]
    lib.test_cargo_case.restype = ctypes.c_int
    lib.test_dock_case.argtypes = [
        ctypes.c_bool,
        ctypes.c_bool,
        ctypes.c_bool,
        ctypes.c_char_p,
        ctypes.c_size_t,
    ]
    lib.test_dock_case.restype = ctypes.c_int
    lib.test_confirm_offline_rollback_guard.argtypes = [ctypes.c_bool]
    lib.test_confirm_offline_rollback_guard.restype = ctypes.c_int
    lib.test_sec_retry_cap.argtypes = [ctypes.c_uint32]
    lib.test_sec_retry_cap.restype = ctypes.c_int

    buf = ctypes.create_string_buffer(64)
    # Cargo OTA: non-200 initial GET, bad sha256, or bad sig MUST NOT invoke finish_cb; valid invokes once.
    assert lib.test_cargo_case(False, False, 403, buf, 64) == 0
    assert buf.value == b"cannot open the artifact"
    assert lib.test_cargo_case(True, False, 200, buf, 64) == 0
    assert buf.value == b"sha256 mismatch"
    assert lib.test_cargo_case(False, True, 200, buf, 64) == 0
    assert buf.value == b"signature invalid"
    assert lib.test_cargo_case(False, False, 200, buf, 64) == 1

    # Declaration order check: `s_decide_lock` must be declared before `claim_boot_classify` in `ff_mqtt.c`.
    mqtt_main_raw = FF_MQTT_C.read_text(encoding="utf-8")
    lock_pos = mqtt_main_raw.index("portMUX_TYPE s_decide_lock")
    claim_pos = mqtt_main_raw.index("static bool claim_boot_classify(void)")
    assert lock_pos < claim_pos, "s_decide_lock must be declared before claim_boot_classify()"

    # Dock cargo & dock app: bad sha256 or bad sig MUST NOT invoke finish_cb / set_boot_partition.
    for is_cargo in (True, False):
        assert lib.test_dock_case(is_cargo, True, False, buf, 64) == 0
        assert buf.value == b"sha256 mismatch"
        assert lib.test_dock_case(is_cargo, False, True, buf, 64) == 0
        assert buf.value == b"signature invalid"
        assert lib.test_dock_case(is_cargo, False, False, buf, 64) == 1

    # `ff_mqtt_confirm_offline` refuses when `s_rollback_decided` is true (`ff_mqtt.c:2365`).
    assert lib.test_confirm_offline_rollback_guard(True) != 0
    assert lib.test_confirm_offline_rollback_guard(False) == 0

    # `secrets_retry_timer_cb` stops at `SECRETS_MAX_RETRY_ROUNDS` (`ff_sec.c:117`).
    assert lib.test_sec_retry_cap(4) == 1
    assert lib.test_sec_retry_cap(5) == 0


def test_improv_ble_and_mqtt_parse_hardening(tmp_path: Path) -> None:
    """D-8 & D-15: Host-compiled Improv BLE auth gate + firmware MQTT/cfg parse bounds."""
    gcc = shutil.which("gcc")
    assert gcc is not None, "gcc must be available to compile host C verification tests"

    wifi_raw = read_c_family("ff_net_wifi")
    mqtt_raw = read_c_family("ff_mqtt")
    cfg_raw = (COMPONENT_SRC / "ff_cfg.c").read_text(encoding="utf-8")

    # D-8 static invariants: encrypted write flag + link check + window rate cap + flashed-first priority.
    assert "BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_ENC" in wifi_raw
    assert "desc.sec_state.encrypted" in wifi_raw
    assert "IMPROV_BLE_MAX_OPENS_PER_BOOT" in wifi_raw
    assert "IMPROV_BLE_COOLDOWN_US" in wifi_raw
    assert "static uint8_t s_improv_state = IMPROV_STATE_AUTH_REQUIRED;" in wifi_raw
    _, overlay_body = find_c_function("load_nvs_net_overlay")
    assert overlay_body.index("cfg->nets[i]") < overlay_body.index("nvs_open(")

    # D-15 static invariants: total_data_len guard, bounded size cast, hb_s cap, shared s_decide_lock.
    assert "event->total_data_len != event->data_len" in mqtt_raw
    assert "artifact size invalid" in mqtt_raw
    assert "out->hb_s > 86400" in cfg_raw
    assert "ctx->cfg->hb_s <= 86400" in mqtt_raw
    _, confirm_cb = find_c_function("confirm_timeout_cb")
    assert "session_confirmed = s_ctx.session_confirmed;" in confirm_cb
    assert confirm_cb.index("portENTER_CRITICAL(&s_decide_lock)") < confirm_cb.index(
        "s_ctx.session_confirmed"
    )
    assert "s_venue_offline" not in mqtt_raw

    # Compile real `improv_rpc_fail`, `improv_handle_rpc_command`, and `ff_net_wifi_improv_authorize` under host gcc.
    _, fn_rpc_fail = find_c_function("improv_rpc_fail")
    _, fn_rpc = find_c_function("improv_handle_rpc_command")
    _, fn_auth = find_c_function("ff_net_wifi_improv_authorize")
    harness_c = f"""
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

typedef int esp_err_t;
typedef int portMUX_TYPE;
#define portMUX_INITIALIZER_UNLOCKED 0
#define portENTER_CRITICAL(m) ((void)(m))
#define portEXIT_CRITICAL(m) ((void)(m))
#define ESP_OK 0
#define ESP_ERR_INVALID_ARG 0x102
#define ESP_ERR_INVALID_STATE 0x103
#define ESP_ERR_INVALID_CRC 0x109
#define ESP_ERR_NOT_SUPPORTED 0x106
#define IMPROV_STATE_AUTH_REQUIRED 0x01
#define IMPROV_STATE_AUTHORIZED 0x02
#define IMPROV_STATE_PROVISIONING 0x03
#define IMPROV_ERR_NONE 0x00
#define IMPROV_ERR_INVALID_RPC 0x01
#define IMPROV_ERR_UNKNOWN_RPC 0x02
#define IMPROV_ERR_NOT_AUTHORIZED 0x04
#define IMPROV_CMD_WIFI_SETTINGS 0x01
#define IMPROV_CMD_IDENTIFY 0x02
#define WIFI_EVENT 0
#define FF_WIFI_EVENT_IMPROV_CRED 1
#define ESP_LOGI(tag, ...) ((void)(tag))

static const char *TAG = "test";
static volatile bool s_improv_active = true;
static volatile bool s_venue_offline = false;
static volatile bool s_improv_ble_enabled = true;
static portMUX_TYPE s_improv_lock = portMUX_INITIALIZER_UNLOCKED;
static uint8_t s_improv_state = IMPROV_STATE_AUTH_REQUIRED;
static uint8_t s_improv_error = IMPROV_ERR_NONE;
static char s_improv_ssid[33];
static char s_improv_sec[65];
static int g_saved_calls = 0;

static void improv_ble_notify_status(void) {{}}
static esp_err_t ff_net_wifi_save_nvs(const char *s, const char *p) {{
    (void)s; (void)p; g_saved_calls++; return ESP_OK;
}}
static esp_err_t esp_event_post(int base, int id, const void *d, size_t l, int t) {{
    (void)base; (void)id; (void)d; (void)l; (void)t; return ESP_OK;
}}

{fn_rpc_fail}
{fn_rpc}
{fn_auth}

int run_rpc_test(bool active, bool offline, bool authorize_first, uint8_t cmd, int *out_saved, uint8_t *out_err) {{
    s_improv_active = active;
    s_venue_offline = offline;
    s_improv_ble_enabled = true;
    s_improv_state = IMPROV_STATE_AUTH_REQUIRED;
    s_improv_error = IMPROV_ERR_NONE;
    g_saved_calls = 0;
    if (authorize_first) {{
        ff_net_wifi_improv_authorize();
    }}
    uint8_t pkt[16];
    size_t len = 0;
    if (cmd == IMPROV_CMD_IDENTIFY) {{
        pkt[0] = IMPROV_CMD_IDENTIFY; pkt[1] = 0; pkt[2] = IMPROV_CMD_IDENTIFY; len = 3;
    }} else {{
        pkt[0] = IMPROV_CMD_WIFI_SETTINGS; pkt[1] = 6;
        pkt[2] = 2; pkt[3] = 'O'; pkt[4] = 'K';
        pkt[5] = 2; pkt[6] = 'p'; pkt[7] = 'w';
        uint8_t sum = 0;
        for (size_t i = 0; i < 8; i++) sum = (uint8_t)(sum + pkt[i]);
        pkt[8] = sum;
        len = 9;
    }}
    int rc = improv_handle_rpc_command(pkt, len);
    *out_saved = g_saved_calls;
    *out_err = s_improv_error;
    return rc;
}}
"""
    so_path = tmp_path / "libff_improv.so"
    proc = subprocess.run(  # noqa: S603
        [
            gcc,
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wno-unused-function",
            "-shared",
            "-fPIC",
            "-x",
            "c",
            "-",
            "-o",
            str(so_path),
        ],
        input=harness_c.encode("utf-8"),
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    lib = ctypes.CDLL(str(so_path))
    lib.run_rpc_test.argtypes = [
        ctypes.c_bool,
        ctypes.c_bool,
        ctypes.c_bool,
        ctypes.c_uint8,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_uint8),
    ]
    lib.run_rpc_test.restype = ctypes.c_int

    saved = ctypes.c_int(0)
    err = ctypes.c_uint8(0)
    # Without physical/serial authorization, WIFI_SETTINGS is refused with IMPROV_ERR_NOT_AUTHORIZED.
    assert (
        lib.run_rpc_test(True, False, False, 0x01, ctypes.byref(saved), ctypes.byref(err)) == 0x103
    )
    assert saved.value == 0
    assert err.value == 0x04
    # Identify remains allowed while awaiting authorization.
    assert lib.run_rpc_test(True, False, False, 0x02, ctypes.byref(saved), ctypes.byref(err)) == 0
    assert saved.value == 0
    # After explicit authorization, WIFI_SETTINGS succeeds and saves once.
    assert lib.run_rpc_test(True, False, True, 0x01, ctypes.byref(saved), ctypes.byref(err)) == 0
    assert saved.value == 1
    assert err.value == 0x00
    # Inactive (post-timeout) or venue-offline window refuses WIFI_SETTINGS even after authorize().
    assert (
        lib.run_rpc_test(False, False, True, 0x01, ctypes.byref(saved), ctypes.byref(err)) == 0x103
    )
    assert saved.value == 0
    assert lib.run_rpc_test(True, True, True, 0x01, ctypes.byref(saved), ctypes.byref(err)) == 0x103
    assert saved.value == 0


def test_wifi_nvs_save_deduplicates_and_erases_stale_tail_slots(tmp_path: Path) -> None:
    """FE-1 & FE-2: host-`gcc` ASan/UBSan executable verifying `ff_net_wifi_save_nvs` and venue-offline Wi-Fi posture."""
    gcc = shutil.which("gcc")
    assert gcc is not None, "gcc is required"
    wifi_raw = (COMPONENT_SRC / "ff_net_wifi.c").read_text(encoding="utf-8")
    extracted = "\n".join(
        extract_c_function(wifi_raw, name)
        for name in (
            "init_wifi_radio_posture",
            "on_retry_timeout",
            "retry_timer_arm",
            "retry_timer_disarm",
            "ff_net_wifi_save_nvs",
            "ff_net_wifi_set_offline_mode",
        )
    )

    harness_c = f"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef int esp_err_t;
typedef int nvs_handle_t;
typedef void *esp_timer_handle_t;
typedef void *esp_netif_t;
#define ESP_OK 0
#define ESP_ERR_INVALID_ARG 0x102
#define ESP_ERR_NVS_NOT_FOUND 0x1102
#define NVS_READWRITE 1
#define WIFI_PS_MAX_MODEM 2
#define WIFI_EVENT 1
#define FF_WIFI_EVENT_RETRY 99
#define FF_NET_NVS_NAMESPACE "ff_net"
#define FF_NET_NVS_MAX 4
#define FF_CFG_MAX_SSID 33
#define FF_CFG_MAX_PSK 65
#define ESP_LOGI(tag, fmt, ...) ((void)(tag))
#define ESP_LOGW(tag, fmt, ...) ((void)(tag))
#define ESP_ERROR_CHECK(x) assert((x) == ESP_OK)

typedef enum {{ RETRY_NONE = 0, RETRY_CONNECT_SINGLE, RETRY_BEGIN_CYCLE, RETRY_NEXT_CANDIDATE }} retry_action_t;
typedef struct {{ char ssid[FF_CFG_MAX_SSID]; char psk[FF_CFG_MAX_PSK]; }} ff_cfg_net_t;

static const char *TAG = "ff-wifi";
static ff_cfg_net_t s_nets[4];
static esp_netif_t s_netif = (void *)1;
static esp_timer_handle_t s_retry_timer = (void *)1;
static volatile retry_action_t s_retry_action = RETRY_NONE;
static volatile bool s_have_ip = false;
static volatile int s_joined = -1;
static bool s_scanning = false;
static volatile bool s_venue_offline = false;
static bool s_wifi_started = false;
static int8_t s_default_qdbm = 0;

static int g_timer_starts = 0;
static int g_event_posts = 0;
static int g_wifi_starts = 0;
static int g_wifi_stops = 0;
static int g_ps_calls = 0;
static int g_get_tx_calls = 0;
static int g_improv_stops = 0;

static void dhcp_watchdog_disarm(void) {{}}
static void improv_ble_window_stop(void) {{ g_improv_stops++; }}
static void ff_net_softap_window_stop(void) {{}}
static esp_err_t esp_timer_stop(esp_timer_handle_t h) {{ (void)h; return ESP_OK; }}
static esp_err_t esp_timer_start_once(esp_timer_handle_t h, uint64_t us) {{ (void)h; (void)us; g_timer_starts++; return ESP_OK; }}
static esp_err_t esp_event_post(int b, int32_t id, const void *d, size_t l, uint32_t t) {{
    (void)b; (void)id; (void)d; (void)l; (void)t; g_event_posts++; return ESP_OK;
}}
static esp_err_t esp_wifi_disconnect(void) {{ return ESP_OK; }}
static esp_err_t esp_wifi_stop(void) {{ g_wifi_stops++; return ESP_OK; }}
static esp_err_t esp_wifi_start(void) {{ g_wifi_starts++; return ESP_OK; }}
static esp_err_t esp_wifi_get_max_tx_power(int8_t *out) {{ g_get_tx_calls++; *out = 72; return ESP_OK; }}
static esp_err_t esp_wifi_set_ps(int ps) {{ assert(ps == WIFI_PS_MAX_MODEM); g_ps_calls++; return ESP_OK; }}

typedef struct {{ char key[20]; char val[80]; bool present; }} kv_t;
static kv_t g_kv[16];

static esp_err_t nvs_open(const char *ns, int mode, nvs_handle_t *h) {{ (void)ns; (void)mode; *h = 1; return ESP_OK; }}
static void nvs_close(nvs_handle_t h) {{ (void)h; }}
static esp_err_t nvs_commit(nvs_handle_t h) {{ (void)h; return ESP_OK; }}
static esp_err_t nvs_get_str(nvs_handle_t h, const char *k, char *out, size_t *len) {{
    (void)h;
    for (int i = 0; i < 16; i++) {{
        if (g_kv[i].present && strcmp(g_kv[i].key, k) == 0) {{
            strlcpy(out, g_kv[i].val, *len);
            return ESP_OK;
        }}
    }}
    return ESP_ERR_NVS_NOT_FOUND;
}}
static esp_err_t nvs_set_str(nvs_handle_t h, const char *k, const char *v) {{
    (void)h;
    int empty = -1;
    for (int i = 0; i < 16; i++) {{
        if (g_kv[i].present && strcmp(g_kv[i].key, k) == 0) {{
            strlcpy(g_kv[i].val, v, sizeof(g_kv[i].val));
            return ESP_OK;
        }}
        if (!g_kv[i].present && empty < 0) empty = i;
    }}
    if (empty >= 0) {{
        g_kv[empty].present = true;
        strlcpy(g_kv[empty].key, k, sizeof(g_kv[empty].key));
        strlcpy(g_kv[empty].val, v, sizeof(g_kv[empty].val));
    }}
    return ESP_OK;
}}
static esp_err_t nvs_erase_key(nvs_handle_t h, const char *k) {{
    (void)h;
    for (int i = 0; i < 16; i++) {{
        if (g_kv[i].present && strcmp(g_kv[i].key, k) == 0) g_kv[i].present = false;
    }}
    return ESP_OK;
}}

{extracted}

static void assert_slot(int idx, const char *exp_ssid, const char *exp_psk) {{
    char ks[20], kp[20], sb[64] = {{0}}, pb[80] = {{0}};
    snprintf(ks, sizeof(ks), "ssid_%d", idx);
    snprintf(kp, sizeof(kp), "psk_%d", idx);
    size_t sl = sizeof(sb), pl = sizeof(pb);
    if (exp_ssid == NULL) {{
        assert(nvs_get_str(1, ks, sb, &sl) == ESP_ERR_NVS_NOT_FOUND);
        return;
    }}
    assert(nvs_get_str(1, ks, sb, &sl) == ESP_OK);
    assert(nvs_get_str(1, kp, pb, &pl) == ESP_OK);
    assert(strcmp(sb, exp_ssid) == 0 && strcmp(pb, exp_psk) == 0);
}}

int main(void) {{
    /* FE-2: NVS save deduplicates and erases stale tail keys. */
    assert(ff_net_wifi_save_nvs("netA", "pwA1") == ESP_OK);
    assert(ff_net_wifi_save_nvs("netB", "pwB1") == ESP_OK);
    assert_slot(0, "netB", "pwB1");
    assert_slot(1, "netA", "pwA1");
    assert_slot(2, NULL, NULL);

    assert(ff_net_wifi_save_nvs("netA", "pwA2") == ESP_OK);
    assert_slot(0, "netA", "pwA2");
    assert_slot(1, "netB", "pwB1");
    assert_slot(2, NULL, NULL);

    assert(ff_net_wifi_save_nvs("netC", "pwC") == ESP_OK);
    assert(ff_net_wifi_save_nvs("netD", "pwD") == ESP_OK);
    assert(ff_net_wifi_save_nvs("netE", "pwE") == ESP_OK);
    assert_slot(0, "netE", "pwE");
    assert_slot(1, "netD", "pwD");
    assert_slot(2, "netC", "pwC");
    assert_slot(3, "netA", "pwA2");

    /* FE-1: venue offline blocks retry arming/timeouts, clears s_scanning, and re-enables TX/modem-sleep on exit. */
    s_scanning = true;
    s_wifi_started = true;
    assert(ff_net_wifi_set_offline_mode(true) == ESP_OK);
    assert(!s_scanning && !s_wifi_started && g_wifi_stops == 1 && g_improv_stops == 1);
    retry_timer_arm(RETRY_CONNECT_SINGLE, 1000);
    s_retry_action = RETRY_CONNECT_SINGLE;
    on_retry_timeout(NULL);
    assert(g_timer_starts == 0 && g_event_posts == 0);

    assert(ff_net_wifi_set_offline_mode(false) == ESP_OK);
    assert(s_wifi_started && g_wifi_starts == 1 && g_get_tx_calls == 1 && g_ps_calls == 1 && s_default_qdbm == 72);
    puts("WIFI_ASAN_PASS");
    return 0;
}}
"""
    bin_path = tmp_path / "test_wifi_asan"
    comp = subprocess.run(  # noqa: S603
        [
            gcc,
            "-O1",
            "-g",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wframe-larger-than=1024",
            "-fsanitize=address,undefined",
            "-fno-omit-frame-pointer",
            "-x",
            "c",
            "-",
            "-o",
            str(bin_path),
        ],
        input=harness_c.encode("utf-8"),
        capture_output=True,
    )
    assert comp.returncode == 0, comp.stderr.decode("utf-8", errors="replace")
    run = subprocess.run([str(bin_path)], capture_output=True, text=True, check=False)  # noqa: S603
    assert run.returncode == 0, run.stdout + run.stderr
    assert "WIFI_ASAN_PASS" in run.stdout


def test_firmware_m2_static_and_runtime_guards(tmp_path: Path) -> None:
    """FE-1, FE-3, FE-8, FE-9: venue-offline event guards, ASan/UBSan telemetry drain, e-ink selftest order, dock guard, sec resync."""
    wifi_code = _code(COMPONENT_SRC / "ff_net_wifi.c")
    assert "init_wifi_radio_posture()" in _function_body(wifi_code, "ff_net_wifi_start")
    assert "init_wifi_radio_posture()" in _function_body(wifi_code, "ff_net_wifi_set_offline_mode")
    assert "s_venue_offline" in _function_body(wifi_code, "retry_timer_arm")
    assert "s_venue_offline" in _function_body(wifi_code, "on_retry_timeout")
    assert "s_venue_offline" in _function_body(wifi_code, "on_disconnected_multi")
    assert _function_body(wifi_code, "on_wifi_event").count("s_venue_offline") >= 5
    assert "s_scanning = false;" in _function_body(wifi_code, "ff_net_wifi_set_offline_mode")

    telem_code = _code(COMPONENT_SRC / "ff_telemetry.c")
    drain_body = _function_body(telem_code, "ff_telemetry_drain_json")
    assert "s_payload" not in drain_body
    assert "build_payload(buf, cap," in drain_body

    ota_code = _code(COMPONENT_SRC / "ff_ota.c")
    assert "!dock_staging" in _function_body(ota_code, "ff_ota_txn_phase")
    assert "!s_dock_staging" in _function_body(ota_code, "ff_ota_cancel")

    sec_code = _code(COMPONENT_SRC / "ff_sec.c")
    sync_body = _function_body(sec_code, "run_secrets_sync")
    assert "s_local_rev < s_target_rev && s_failed_rev < s_target_rev" in sync_body
    assert "xTaskNotifyGive(s_sec_task)" in sync_body

    eink_main = _code(COMPONENT_SRC.parent / "examples" / "eink_lvgl" / "main" / "main.c")
    main_body = _function_body(eink_main, "app_main")
    assert main_body.index("render_and_show(&stage)") < main_body.index("ff_selftest_report(")

    # Host-gcc ASan/UBSan executable for `ff_telemetry_drain_json` direct-buffer formatting + undersized `-1` guard.
    gcc = shutil.which("gcc")
    assert gcc is not None
    telem_raw = (COMPONENT_SRC / "ff_telemetry.c").read_text(encoding="utf-8")
    extracted = "\n".join(
        extract_c_function(telem_raw, name)
        for name in (
            "valid_name_len",
            "ff_telemetry",
            "format_value",
            "build_payload",
            "ff_telemetry_drain_json",
        )
    )
    harness_c = f"""
#include <assert.h>
#include <inttypes.h>
#include <math.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef int esp_err_t;
typedef int portMUX_TYPE;
#define ESP_OK 0
#define ESP_ERR_INVALID_ARG 0x102
#define portENTER_CRITICAL(l) ((void)(l))
#define portEXIT_CRITICAL(l) ((void)(l))
#define FF_TELEMETRY_CAPACITY 64
#define FF_TELEMETRY_NAME_MAX 31
#define FF_TELEMETRY_PAYLOAD_MAX 900

typedef struct {{ uint32_t seq; int64_t t_us; double value; char name[FF_TELEMETRY_NAME_MAX + 1]; }} sample_t;
static sample_t s_ring[FF_TELEMETRY_CAPACITY];
static uint32_t s_head;
static uint32_t s_unsent;
static uint32_t s_dropped;
static portMUX_TYPE s_lock;
static int64_t esp_timer_get_time(void) {{ return 5000000LL; }}

{extracted}

int main(void) {{
    s_head = s_unsent = s_dropped = 0;
    assert(ff_telemetry("temp_c", 21.5) == ESP_OK);
    char tiny[36];
    assert(ff_telemetry_drain_json(tiny, sizeof(tiny)) == -1);
    assert(s_unsent == 0);
    char out[256];
    assert(ff_telemetry_drain_json(out, sizeof(out)) == 1);
    assert(strstr(out, "\\"name\\":\\"temp_c\\",\\"value\\":21.5") != NULL);
    assert(ff_telemetry_drain_json(out, sizeof(out)) == 0);
    puts("TELEM_ASAN_PASS");
    return 0;
}}
"""
    bin_path = tmp_path / "test_tel_drain_asan"
    comp = subprocess.run(  # noqa: S603
        [
            gcc,
            "-O1",
            "-g",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wframe-larger-than=1024",
            "-fsanitize=address,undefined",
            "-fno-omit-frame-pointer",
            "-x",
            "c",
            "-",
            "-o",
            str(bin_path),
            "-lm",
        ],
        input=harness_c.encode("utf-8"),
        capture_output=True,
    )
    assert comp.returncode == 0, comp.stderr.decode("utf-8", errors="replace")
    run = subprocess.run([str(bin_path)], capture_output=True, text=True, check=False)  # noqa: S603
    assert run.returncode == 0, run.stdout + run.stderr
    assert "TELEM_ASAN_PASS" in run.stdout


def test_softap_fallback_host_gcc_asan_ubsan(tmp_path: Path) -> None:
    """S-2: Compile and execute real `ff_net_softap.c` under ASan/UBSan + -Wframe-larger-than=1024."""
    gcc = shutil.which("gcc")
    assert gcc is not None, "gcc is required"

    wifi_raw = (COMPONENT_SRC / "ff_net_wifi.c").read_text(encoding="utf-8")
    fn_load_overlay = extract_c_function(wifi_raw, "load_nvs_net_overlay")
    fn_save_nvs = extract_c_function(wifi_raw, "ff_net_wifi_save_nvs")
    softap_c_path = COMPONENT_SRC / "ff_net_softap.c"
    assert softap_c_path.is_file()

    harness_c = f"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef int esp_err_t;
typedef int portMUX_TYPE;
typedef int nvs_handle_t;
typedef void *esp_timer_handle_t;
typedef void (*esp_timer_cb_t)(void *arg);
typedef struct {{ esp_timer_cb_t callback; const char *name; }} esp_timer_create_args_t;

#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_INVALID_ARG 0x102
#define ESP_ERR_INVALID_STATE 0x103
#define ESP_ERR_INVALID_SIZE 0x104
#define ESP_ERR_NOT_SUPPORTED 0x106
#define ESP_ERR_NVS_NOT_FOUND 0x1102
#define NVS_READONLY 0
#define NVS_READWRITE 1
#define WIFI_EVENT 1
#define FF_NET_NVS_NAMESPACE "ff_net"
#define FF_NET_NVS_MAX 4
#define FF_CFG_MAX_NETS 4
#define FF_CFG_MAX_SSID 33
#define FF_CFG_MAX_PSK 65
#define portMUX_INITIALIZER_UNLOCKED 0
#define portENTER_CRITICAL(l) ((void)(l))
#define portEXIT_CRITICAL(l) ((void)(l))
#define ESP_LOGI(tag, fmt, ...) ((void)(tag))
#define ESP_LOGW(tag, fmt, ...) ((void)(tag))

typedef struct {{ char ssid[FF_CFG_MAX_SSID]; char psk[FF_CFG_MAX_PSK]; }} ff_cfg_net_t;
typedef struct {{ ff_cfg_net_t nets[FF_CFG_MAX_NETS]; int net_count; }} ff_cfg_t;
typedef void *esp_netif_t;

static ff_cfg_net_t s_nets[FF_CFG_MAX_NETS];
static int s_net_count = 0;

static int64_t g_now_us = 0;
static int g_event_posts = 0;
static esp_timer_cb_t g_timer_cb = NULL;
static uint8_t g_rand_byte = 0x2a;

static int64_t esp_timer_get_time(void) {{ return g_now_us; }}
static void esp_fill_random(void *buf, size_t len) {{
    uint8_t *b = (uint8_t *)buf;
    for (size_t i = 0; i < len; i++) b[i] = (uint8_t)(g_rand_byte + (uint8_t)i);
    g_rand_byte++;
}}
static esp_err_t esp_timer_create(const esp_timer_create_args_t *args, esp_timer_handle_t *out) {{
    g_timer_cb = args->callback;
    *out = (void *)1;
    return ESP_OK;
}}
static esp_err_t esp_timer_stop(esp_timer_handle_t h) {{ (void)h; return ESP_OK; }}
static esp_err_t esp_timer_start_once(esp_timer_handle_t h, uint64_t us) {{ (void)h; (void)us; return ESP_OK; }}
static esp_err_t esp_event_post(int b, int32_t id, const void *d, size_t l, int t) {{
    (void)b; (void)id; (void)d; (void)l; (void)t; g_event_posts++; return ESP_OK;
}}

typedef struct {{ char key[20]; char val[80]; bool present; }} kv_t;
static kv_t g_kv[16];
static esp_err_t nvs_open(const char *ns, int mode, nvs_handle_t *h) {{ (void)ns; (void)mode; *h = 1; return ESP_OK; }}
static void nvs_close(nvs_handle_t h) {{ (void)h; }}
static esp_err_t nvs_commit(nvs_handle_t h) {{ (void)h; return ESP_OK; }}
static esp_err_t nvs_get_str(nvs_handle_t h, const char *k, char *out, size_t *len) {{
    (void)h;
    for (int i = 0; i < 16; i++) {{
        if (g_kv[i].present && strcmp(g_kv[i].key, k) == 0) {{
            size_t need = strlen(g_kv[i].val) + 1;
            if (*len < need) return ESP_FAIL;
            memcpy(out, g_kv[i].val, need);
            *len = need;
            return ESP_OK;
        }}
    }}
    return ESP_ERR_NVS_NOT_FOUND;
}}
static esp_err_t nvs_set_str(nvs_handle_t h, const char *k, const char *v) {{
    (void)h;
    int empty = -1;
    for (int i = 0; i < 16; i++) {{
        if (g_kv[i].present && strcmp(g_kv[i].key, k) == 0) {{
            snprintf(g_kv[i].val, sizeof(g_kv[i].val), "%s", v);
            return ESP_OK;
        }}
        if (!g_kv[i].present && empty < 0) empty = i;
    }}
    if (empty >= 0) {{
        g_kv[empty].present = true;
        snprintf(g_kv[empty].key, sizeof(g_kv[empty].key), "%s", k);
        snprintf(g_kv[empty].val, sizeof(g_kv[empty].val), "%s", v);
    }}
    return ESP_OK;
}}
static esp_err_t nvs_erase_key(nvs_handle_t h, const char *k) {{
    (void)h;
    for (int i = 0; i < 16; i++) {{
        if (g_kv[i].present && strcmp(g_kv[i].key, k) == 0) g_kv[i].present = false;
    }}
    return ESP_OK;
}}

#include "ff_net_softap.c"

volatile bool s_have_ip = false;
volatile bool s_venue_offline = false;

{fn_load_overlay}
{fn_save_nvs}

int main(void) {{
    /* 1. Start window #1: requires physical authorize before submit/JSON works. */
    assert(ff_net_softap_window_start() == ESP_OK);
    assert(ff_net_softap_is_active());
    assert(strlen(s_softap_ap_pass) == 16);
    assert(strlen(s_softap_pop) == 16);
    assert(ff_net_softap_submit_credentials(s_softap_pop, "lab", "password123") == ESP_ERR_INVALID_STATE);

    static char body[320];
    snprintf(body, sizeof(body), "{{\\"pop\\":\\"%s\\",\\"ssid\\":\\"lab\\",\\"psk\\":\\"password123\\"}}", s_softap_pop);
    assert(ff_net_softap_handle_json(body, strlen(body)) == ESP_ERR_INVALID_STATE);

    /* 2. Window info is hidden until physical authorize, then exposed, then cleared on close. */
    char info_ssid[33], info_pass[17], info_pop[17];
    assert(!ff_net_softap_get_window_info(info_ssid, sizeof(info_ssid), info_pass, sizeof(info_pass), info_pop, sizeof(info_pop)));
    assert(info_pass[0] == '\\0' && info_pop[0] == '\\0');
    ff_net_wifi_softap_authorize();
    assert(ff_net_softap_get_window_info(info_ssid, sizeof(info_ssid), info_pass, sizeof(info_pass), info_pop, sizeof(info_pop)));
    assert(strcmp(info_pass, s_softap_ap_pass) == 0 && strcmp(info_pop, s_softap_pop) == 0);
    for (int i = 0; i < 4; i++) {{
        assert(ff_net_softap_submit_credentials("wrongpop12345678", "lab", "password123") == ESP_ERR_INVALID_ARG);
        assert(ff_net_softap_is_active());
    }}
    assert(ff_net_softap_submit_credentials("wrongpop12345678", "lab", "password123") == ESP_ERR_INVALID_ARG);
    assert(!ff_net_softap_is_active());
    assert(!ff_net_softap_get_window_info(info_ssid, sizeof(info_ssid), info_pass, sizeof(info_pass), info_pop, sizeof(info_pop)));
    assert(ff_net_softap_submit_credentials("wrongpop12345678", "lab", "password123") == ESP_ERR_INVALID_STATE);

    /* 3. Cooldown (600 s) blocks immediate reopen; advancing >= 600 s permits open #2. */
    g_now_us += 599LL * 1000000LL;
    assert(ff_net_softap_window_start() == ESP_ERR_INVALID_STATE);
    g_now_us += 2LL * 1000000LL;
    assert(ff_net_softap_window_start() == ESP_OK);

    /* 4. JSON edge cases: oversize, control chars, invalid SSID/PSK lengths. */
    ff_net_wifi_softap_authorize();
    memset(body, 'a', 257);
    body[257] = '\\0';
    assert(ff_net_softap_handle_json(body, 257) == ESP_ERR_INVALID_SIZE);
    assert(ff_net_softap_handle_json("not-json", 8) == ESP_ERR_INVALID_ARG);
    snprintf(body, sizeof(body), "{{\\"pop\\":\\"%s\\",\\"ssid\\":\\"\\",\\"psk\\":\\"password123\\"}}", s_softap_pop);
    assert(ff_net_softap_handle_json(body, strlen(body)) == ESP_ERR_INVALID_ARG);
    snprintf(body, sizeof(body), "{{\\"pop\\":\\"%s\\",\\"ssid\\":\\"bad\\x01ssid\\",\\"psk\\":\\"password123\\"}}", s_softap_pop);
    assert(ff_net_softap_handle_json(body, strlen(body)) == ESP_ERR_INVALID_ARG);
    snprintf(body, sizeof(body), "{{\\"pop\\":\\"%s\\",\\"ssid\\":\\"ok-ssid\\",\\"psk\\":\\"short\\"}}", s_softap_pop);
    assert(ff_net_softap_handle_json(body, strlen(body)) == ESP_ERR_INVALID_ARG);
    snprintf(body, sizeof(body), "{{\\"pop\\":\\"%s\\",\\"ssid\\":\\"ok-ssid\\",\\"psk\\":\\"%s\\"}}",
             s_softap_pop, "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef");
    assert(ff_net_softap_handle_json(body, strlen(body)) == ESP_ERR_INVALID_ARG);

    /* 5. Valid JSON saves to NVS, closes SoftAP, clears auth, and preserves ff_cfg > NVS priority. */
    snprintf(body, sizeof(body), "{{\\"pop\\":\\"%s\\",\\"ssid\\":\\"guest-wifi\\",\\"psk\\":\\"guestpass123\\"}}", s_softap_pop);
    assert(ff_net_softap_handle_json(body, strlen(body)) == ESP_OK);
    assert(!ff_net_softap_is_active());
    assert(g_event_posts == 1);
    assert(ff_net_softap_handle_json(body, strlen(body)) == ESP_ERR_INVALID_STATE);

    static ff_cfg_t cfg;
    memset(&cfg, 0, sizeof(cfg));
    cfg.net_count = 1;
    snprintf(cfg.nets[0].ssid, sizeof(cfg.nets[0].ssid), "primary-ffcfg");
    snprintf(cfg.nets[0].psk, sizeof(cfg.nets[0].psk), "primary-secret");
    load_nvs_net_overlay(&cfg);
    assert(s_net_count == 2);
    assert(strcmp(s_nets[0].ssid, "primary-ffcfg") == 0);
    assert(strcmp(s_nets[1].ssid, "guest-wifi") == 0);

    /* 6. Timeout closes open #3; open #4 hits 3-opens/boot cap even after cooldown. */
    g_now_us += 601LL * 1000000LL;
    assert(ff_net_softap_window_start() == ESP_OK);
    ff_net_wifi_softap_authorize();
    g_timer_cb(NULL);
    assert(!ff_net_softap_is_active());
    assert(ff_net_softap_submit_credentials(s_softap_pop, "lab", "password123") == ESP_ERR_INVALID_STATE);
    g_now_us += 601LL * 1000000LL;
    assert(ff_net_softap_window_start() == ESP_ERR_INVALID_STATE);

    /* 7. Venue Offline Mode suppresses and stops active SoftAP. */
    s_softap_open_count = 0;
    s_softap_last_open_us = -SOFTAP_COOLDOWN_US;
    assert(ff_net_softap_window_start() == ESP_OK);
    s_venue_offline = true;
    ff_net_softap_window_stop();
    assert(!ff_net_softap_is_active());
    assert(ff_net_softap_window_start() == ESP_ERR_INVALID_STATE);

    puts("SOFTAP_ASAN_PASS");
    return 0;
}}
"""
    inc_dir = tmp_path / "idf_stubs"
    inc_dir.mkdir(parents=True)
    for hdr in ("esp_err.h", "esp_netif.h", "ff_cfg.h"):
        (inc_dir / hdr).write_text("", encoding="utf-8")

    bin_path = tmp_path / "test_softap_asan"
    comp = subprocess.run(  # noqa: S603
        [
            gcc,
            "-O1",
            "-g",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wno-format-truncation",
            "-Wframe-larger-than=1024",
            "-fsanitize=address,undefined",
            "-fno-omit-frame-pointer",
            "-DFF_NET_SOFTAP_HOST_TEST=1",
            "-I",
            str(inc_dir),
            "-I",
            str(COMPONENT_SRC),
            "-x",
            "c",
            "-",
            "-o",
            str(bin_path),
        ],
        input=harness_c.encode("utf-8"),
        capture_output=True,
    )
    assert comp.returncode == 0, comp.stderr.decode("utf-8", errors="replace")
    run = subprocess.run([str(bin_path)], capture_output=True, text=True, check=False)  # noqa: S603
    assert run.returncode == 0, run.stdout + run.stderr
    assert "SOFTAP_ASAN_PASS" in run.stdout


def test_softap_stubs_when_kconfig_disabled(tmp_path: Path) -> None:
    """When CONFIG_FF_NET_SOFTAP_ENABLED is unset, ff_net_softap.c compiles to tiny NOT_SUPPORTED stubs."""
    gcc = shutil.which("gcc")
    assert gcc is not None
    stub_harness = """
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
typedef int esp_err_t;
typedef void *esp_netif_t;
#define ESP_OK 0
#define ESP_ERR_NOT_SUPPORTED 0x106
#define FF_NET_WIFI_INTERNAL_IMPL
#include "ff_net_softap.c"
int main(void) {
    ff_net_wifi_set_softap_enabled(true);
    ff_net_wifi_softap_authorize();
    assert(ff_net_softap_window_start() == ESP_ERR_NOT_SUPPORTED);
    assert(!ff_net_softap_is_active());
    char s[33], p[17], t[17];
    assert(!ff_net_softap_get_window_info(s, sizeof(s), p, sizeof(p), t, sizeof(t)));
    assert(ff_net_softap_submit_credentials("x", "y", "z") == ESP_ERR_NOT_SUPPORTED);
    assert(ff_net_softap_handle_json("{}", 2) == ESP_ERR_NOT_SUPPORTED);
    ff_net_softap_window_stop();
    puts("SOFTAP_STUB_PASS");
    return 0;
}
"""
    # Strip the non-host ESP-IDF header block via -DFF_NET_SOFTAP_NO_IDF_HEADERS? No, provide fake empty headers in tmp_path.
    inc_dir = tmp_path / "idf_stubs"
    (inc_dir / "freertos").mkdir(parents=True)
    for hdr in (
        "esp_event.h",
        "esp_http_server.h",
        "esp_log.h",
        "esp_random.h",
        "esp_timer.h",
        "esp_wifi.h",
        "esp_err.h",
        "esp_netif.h",
        "sdkconfig.h",
        "freertos/FreeRTOS.h",
    ):
        (inc_dir / hdr).write_text("", encoding="utf-8")
    bin_path = tmp_path / "test_softap_stub"
    comp = subprocess.run(  # noqa: S603
        [
            gcc,
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wframe-larger-than=1024",
            "-I",
            str(inc_dir),
            "-I",
            str(COMPONENT_SRC.parent / "include"),
            "-I",
            str(COMPONENT_SRC),
            "-x",
            "c",
            "-",
            "-o",
            str(bin_path),
        ],
        input=stub_harness.encode("utf-8"),
        capture_output=True,
    )
    assert comp.returncode == 0, comp.stderr.decode("utf-8", errors="replace")
    run = subprocess.run([str(bin_path)], capture_output=True, text=True, check=False)  # noqa: S603
    assert run.returncode == 0, run.stdout + run.stderr
    assert "SOFTAP_STUB_PASS" in run.stdout


def test_secure_boot_v2_profiles_manifest_verify_and_sign_tool(tmp_path: Path) -> None:
    """S-1: Secure Boot v2 profiles, parity, manifest identity, verify_bundle, and sign_secureboot."""
    import hashlib
    import importlib.util
    import json
    import os
    import struct

    repo_root = Path(__file__).resolve().parents[1]
    agent_dir = repo_root / "agent"
    tpl_dir = repo_root / "templates" / "esp-idf"

    # 1. Byte-identical parity for partitions.secureboot.csv and sdkconfig.secureboot.
    assert (agent_dir / "partitions.secureboot.csv").read_bytes() == (
        tpl_dir / "partitions.secureboot.csv"
    ).read_bytes()
    assert (agent_dir / "sdkconfig.secureboot").read_bytes() == (
        tpl_dir / "sdkconfig.secureboot"
    ).read_bytes()
    assert (agent_dir / "sdkconfig.secureboot.esp32").read_bytes() == (
        tpl_dir / "sdkconfig.secureboot.esp32"
    ).read_bytes()
    sb_cfg = (agent_dir / "sdkconfig.secureboot").read_text(encoding="utf-8")
    for line in (
        "CONFIG_SECURE_BOOT=y",
        "CONFIG_SECURE_BOOT_V2_ENABLED=y",
        "CONFIG_SECURE_BOOT_BUILD_SIGNED_BINARIES=n",
        "CONFIG_PARTITION_TABLE_OFFSET=0x10000",
        "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y",
    ):
        assert line in sb_cfg
    assert "CONFIG_ESP32_REV_MIN_3=y" in (agent_dir / "sdkconfig.secureboot.esp32").read_text(
        encoding="utf-8"
    )
    assert "cloudbuild" not in (tpl_dir / "justfile").read_text(encoding="utf-8")
    assert "cloudbuild" not in (tpl_dir / "README.md").read_text(encoding="utf-8")

    # 2. Load tools by path (stdlib-only inside agent/tools).
    from types import ModuleType

    def _load(name: str, rel: str) -> ModuleType:
        spec = importlib.util.spec_from_file_location(name, agent_dir / "tools" / rel)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    import sys

    sys.path.insert(0, str(agent_dir / "tools"))
    try:
        make_manifest = _load("make_manifest_sb2", "make_manifest.py")
        verify_bundle = _load("verify_bundle_sb2", "verify_bundle.py")
        sign_sb2 = _load("sign_secureboot_sb2", "sign_secureboot.py")
    finally:
        sys.path.pop(0)

    # 3. Synthesize a valid SBv2 bundle and check make_manifest + verify_bundle.
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    boot_bytes = b"\xe9" + b"\x00" * 4095
    rel_pem_1 = (
        b"-----BEGIN PUBLIC KEY-----\n"
        b"MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE1111111111111111111111111111\n"
        b"1111111111111111111111111111111111111111111111111111111111111111\n"
        b"-----END PUBLIC KEY-----\n"
    )
    rel_pem_2 = (
        b"-----BEGIN PUBLIC KEY-----\n"
        b"MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE2222222222222222222222222222\n"
        b"2222222222222222222222222222222222222222222222222222222222222222\n"
        b"-----END PUBLIC KEY-----\n"
    )
    app_desc = struct.pack(
        "<II8x32s32s16s16s32s",
        0xABCD5432,
        0,
        b"0.11.1",
        b"fleetforge-agent",
        b"12:00:00",
        b"Dec 23 2026",
        b"v5.5.5",
    )
    app_bytes = b"\x00" * 0x20 + app_desc + rel_pem_1 + rel_pem_2
    pt_entry = struct.Struct("<2sBBLL16sL")
    pt_bytes = (
        pt_entry.pack(b"\xaa\x50", 0x01, 0x40, 0x1A000, 0x1000, b"ff_cfg", 0)
        + pt_entry.pack(b"\xaa\x50", 0x00, 0x10, 0x20000, 1966080, b"ota_0", 0)
        + pt_entry.pack(b"\xaa\x50", 0x00, 0x11, 0x200000, 1966080, b"ota_1", 0)
        + b"\xeb\xeb"
        + b"\x00" * (pt_entry.size - 2)
    )
    (build_dir / "bootloader.bin").write_bytes(boot_bytes)
    (build_dir / "partition-table.bin").write_bytes(pt_bytes)
    (build_dir / "ota-data-initial.bin").write_bytes(b"\xff" * 8192)
    (build_dir / "app.bin").write_bytes(app_bytes)
    (build_dir / "flasher_args.json").write_text(
        json.dumps(
            {
                "bootloader": {"offset": "0x1000", "file": "bootloader.bin"},
                "partition-table": {"offset": "0x10000", "file": "partition-table.bin"},
                "otadata": {"offset": "0x17000", "file": "ota-data-initial.bin"},
                "app": {"offset": "0x20000", "file": "app.bin"},
                "flash_settings": {"flash_size": "4MB"},
            }
        ),
        encoding="utf-8",
    )
    resolved_cfg = tmp_path / "sdkconfig.resolved"
    base_sb_resolved = (
        "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y\n"
        "CONFIG_MBEDTLS_CERTIFICATE_BUNDLE=y\n"
        "CONFIG_MBEDTLS_HAVE_TIME_DATE=y\n"
        "CONFIG_SECURE_BOOT=y\n"
        "CONFIG_SECURE_BOOT_V2_ENABLED=y\n"
        "CONFIG_PARTITION_TABLE_OFFSET=0x10000\n"
        "CONFIG_ESP32_REV_MIN_3=y\n"
        "CONFIG_FF_OTA_REQUIRE_SIGNATURE=y\n"
    )
    resolved_cfg.write_text(base_sb_resolved, encoding="utf-8")
    (build_dir / "project_description.json").write_text(
        json.dumps({"target": "esp32", "config_file": str(resolved_cfg)}),
        encoding="utf-8",
    )

    out_dir = tmp_path / "bundle_sb2"
    rc = make_manifest.main(
        [
            "--build-dir",
            str(build_dir),
            "--out",
            str(out_dir),
            "--partitions",
            str(agent_dir / "partitions.secureboot.csv"),
            "--secure-boot-v2",
        ]
    )
    assert rc == 0
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["secure_boot_v2"] is True
    assert manifest["partition_layout"] == "ab-4m-sb2-v1"
    assert manifest["config_partition"]["offset"] == 0x1A000
    assert make_manifest.build_identity(manifest) == manifest["build_digest"]

    # Default verify_bundle MUST reject SBv2 bundle; --allow-secure-boot-v2 passes.
    with pytest.raises(verify_bundle.BundleError, match="without --allow-secure-boot-v2"):
        verify_bundle.verify(out_dir)
    verified = verify_bundle.verify(out_dir, allow_secure_boot_v2=True)
    assert verified["secure_boot_v2"] is True

    # Manifest-only secure_boot_v2: true with clean non-SBv2 sdkconfig MUST still be rejected by default.
    clean_resolved = (
        "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y\n"
        "CONFIG_MBEDTLS_CERTIFICATE_BUNDLE=y\n"
        "CONFIG_MBEDTLS_HAVE_TIME_DATE=y\n"
        "CONFIG_FF_OTA_REQUIRE_SIGNATURE=y\n"
    )
    (out_dir / "sdkconfig.resolved").write_text(clean_resolved, encoding="utf-8")
    manifest["config_sha256"] = hashlib.sha256(clean_resolved.encode("utf-8")).hexdigest()
    manifest["build_digest"] = make_manifest.build_identity(manifest)
    (out_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(verify_bundle.BundleError, match="without --allow-secure-boot-v2"):
        verify_bundle.verify(out_dir)

    # Reject missing CONFIG_ESP32_REV_MIN_3=y on classic esp32 and missing CONFIG_FF_OTA_REQUIRE_SIGNATURE=y.
    no_eco3 = base_sb_resolved.replace("CONFIG_ESP32_REV_MIN_3=y\n", "")
    (out_dir / "sdkconfig.resolved").write_text(no_eco3, encoding="utf-8")
    manifest["config_sha256"] = hashlib.sha256(no_eco3.encode("utf-8")).hexdigest()
    manifest["build_digest"] = make_manifest.build_identity(manifest)
    (out_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(verify_bundle.BundleError, match="CONFIG_ESP32_REV_MIN_3"):
        verify_bundle.verify(out_dir, allow_secure_boot_v2=True)

    no_sig = base_sb_resolved.replace("CONFIG_FF_OTA_REQUIRE_SIGNATURE=y\n", "")
    (out_dir / "sdkconfig.resolved").write_text(no_sig, encoding="utf-8")
    manifest["config_sha256"] = hashlib.sha256(no_sig.encode("utf-8")).hexdigest()
    manifest["build_digest"] = make_manifest.build_identity(manifest)
    (out_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(verify_bundle.BundleError, match="CONFIG_FF_OTA_REQUIRE_SIGNATURE"):
        verify_bundle.verify(out_dir, allow_secure_boot_v2=True)

    # Reject unsigned bootloader that fits below 0x10000 only before 4 KB SBv2 signature padding.
    padded_overlap = json.loads(json.dumps(manifest))
    for part in padded_overlap["parts"]:
        if part["name"] == "bootloader":
            part["size"] = 0xE500
    (out_dir / "manifest.json").write_text(json.dumps(padded_overlap), encoding="utf-8")
    with pytest.raises(verify_bundle.BundleError, match="overlapping"):
        verify_bundle.verify(out_dir, allow_secure_boot_v2=True)

    # Reject in-build signing, V1/flash encryption, and bootloader overlap.
    (out_dir / "sdkconfig.resolved").write_text(
        base_sb_resolved + "CONFIG_SECURE_BOOT_BUILD_SIGNED_BINARIES=y\n",
        encoding="utf-8",
    )
    manifest["config_sha256"] = hashlib.sha256(
        (out_dir / "sdkconfig.resolved").read_bytes()
    ).hexdigest()
    manifest["build_digest"] = make_manifest.build_identity(manifest)
    (out_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(verify_bundle.BundleError, match="BUILD_SIGNED_BINARIES"):
        verify_bundle.verify(out_dir, allow_secure_boot_v2=True)

    (out_dir / "sdkconfig.resolved").write_text(
        base_sb_resolved + "CONFIG_SECURE_FLASH_ENC_ENABLED=y\n",
        encoding="utf-8",
    )
    manifest["config_sha256"] = hashlib.sha256(
        (out_dir / "sdkconfig.resolved").read_bytes()
    ).hexdigest()
    manifest["build_digest"] = make_manifest.build_identity(manifest)
    (out_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(verify_bundle.BundleError, match="forbidden eFuse"):
        verify_bundle.verify(out_dir, allow_secure_boot_v2=True)

    (out_dir / "sdkconfig.resolved").write_text(
        base_sb_resolved + "CONFIG_SECURE_BOOT_INSECURE=y\n",
        encoding="utf-8",
    )
    manifest["config_sha256"] = hashlib.sha256(
        (out_dir / "sdkconfig.resolved").read_bytes()
    ).hexdigest()
    manifest["build_digest"] = make_manifest.build_identity(manifest)
    (out_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(verify_bundle.BundleError, match="forbidden eFuse"):
        verify_bundle.verify(out_dir, allow_secure_boot_v2=True)

    # ESP-IDF v5.5.5 omits `bootloader` from flasher_args.json under CONFIG_SECURE_BOOT=y
    # and writes its offset/path to flash_bootloader_args instead (escape_cause: fake_drift).
    (build_dir / "bootloader").mkdir(exist_ok=True)
    (build_dir / "bootloader" / "bootloader.bin").write_bytes(
        (build_dir / "bootloader.bin").read_bytes()
    )
    (build_dir / "flasher_args.json").write_text(
        json.dumps(
            {
                "partition-table": {"offset": "0x10000", "file": "partition-table.bin"},
                "otadata": {"offset": "0x17000", "file": "ota-data-initial.bin"},
                "app": {"offset": "0x20000", "file": "app.bin"},
                "flash_settings": {"flash_size": "4MB"},
            }
        ),
        encoding="utf-8",
    )
    (build_dir / "flash_bootloader_args").write_text(
        "--flash_mode dio --flash_freq 80m --flash_size 4MB\n0x0 bootloader/bootloader.bin\n",
        encoding="utf-8",
    )
    (build_dir / "project_description.json").write_text(
        json.dumps({"target": "esp32s3", "config_file": str(resolved_cfg)}),
        encoding="utf-8",
    )
    # Non-SBv2 build must still refuse a missing flasher_args.json bootloader entry.
    assert (
        make_manifest.main(
            [
                "--build-dir",
                str(build_dir),
                "--out",
                str(tmp_path / "bundle_no_bl"),
                "--partitions",
                str(agent_dir / "partitions.secureboot.csv"),
            ]
        )
        == 1
    )
    out_sb2_s3 = tmp_path / "bundle_sb2_s3"
    assert (
        make_manifest.main(
            [
                "--build-dir",
                str(build_dir),
                "--out",
                str(out_sb2_s3),
                "--partitions",
                str(agent_dir / "partitions.secureboot.csv"),
                "--secure-boot-v2",
            ]
        )
        == 0
    )
    s3_manifest = verify_bundle.verify(out_sb2_s3, allow_secure_boot_v2=True)
    s3_bl = next(p for p in s3_manifest["parts"] if p["name"] == "bootloader")
    assert s3_bl["offset"] == 0x0

    # 4. sign_secureboot.py guards: refuses repo keyfile, refuses ecdsa256 on esp32, never burns eFuses.
    sign_src = (agent_dir / "tools" / "sign_secureboot.py").read_text(encoding="utf-8")
    assert "espefuse" not in sign_src
    assert "burn_" not in sign_src
    with pytest.raises(sign_sb2.SecureBootToolError, match="inside repository"):
        sign_sb2.build_keygen_command(keyfile=repo_root / "sb2.pem", target="esp32")
    for rsa_only in ("esp32", "esp32s2", "esp32s3", "esp32c3", "esp32h2", "esp32p4"):
        assert sign_sb2.resolve_scheme(rsa_only, None) == "rsa3072"
        with pytest.raises(sign_sb2.SecureBootToolError, match="rsa3072 only"):
            sign_sb2.build_keygen_command(
                keyfile=tmp_path / "ext.pem", target=rsa_only, scheme="ecdsa256"
            )
    assert sign_sb2.resolve_scheme("esp32c2", None) == "ecdsa256"
    with pytest.raises(sign_sb2.SecureBootToolError, match="ecdsa256 only"):
        sign_sb2.build_keygen_command(
            keyfile=tmp_path / "ext.pem", target="esp32c2", scheme="rsa3072"
        )
    assert sign_sb2.resolve_scheme("esp32c6", "rsa3072") == "rsa3072"
    assert sign_sb2.resolve_scheme("esp32c6", "ecdsa256") == "ecdsa256"

    fake_espsecure = tmp_path / "fake_espsecure.py"
    fake_espsecure.write_text(
        "#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
        "if sys.argv[1] == 'generate_signing_key':\n    Path(sys.argv[-1]).write_text('KEY')\n",
        encoding="utf-8",
    )
    os.chmod(fake_espsecure, 0o700)
    ext_key = tmp_path / "outside_key.pem"
    assert (
        sign_sb2.main(
            [
                "--dry-run",
                "--espsecure-bin",
                str(fake_espsecure),
                "keygen",
                "--target",
                "esp32",
                "--keyfile",
                str(ext_key),
            ]
        )
        == 0
    )
    assert not ext_key.exists()
    assert (
        sign_sb2.main(
            [
                "--espsecure-bin",
                str(fake_espsecure),
                "keygen",
                "--target",
                "esp32",
                "--keyfile",
                str(ext_key),
            ]
        )
        == 0
    )
    assert (ext_key.stat().st_mode & 0o777) == 0o600
    assert (
        sign_sb2.main(
            [
                "--espsecure-bin",
                str(fake_espsecure),
                "keygen",
                "--target",
                "esp32",
                "--keyfile",
                str(ext_key),
            ]
        )
        == 1
    )
    assert (
        sign_sb2.main(
            [
                "--dry-run",
                "--espsecure-bin",
                str(fake_espsecure),
                "sign",
                "--keyfile",
                str(ext_key),
                "--bundle-dir",
                str(out_dir),
                "--out-dir",
                str(tmp_path / "signed"),
            ]
        )
        == 0
    )


def test_delta_ota_verifies_before_boot_switch_and_falls_back_cleanly(tmp_path: Path) -> None:
    """V3-1 (closing D-21): `try_delta_ota` verifies SHA-256 + ECDSA before boot switch & falls back."""
    import hashlib

    from fleetforge.delta_ota import create_delta_patch

    delta_body = _function_body(_code(read_c_family("ff_ota")), "try_delta_ota")
    # Pin ordering: read-back SHA-256 -> ECDSA signature -> esp_ota_end -> esp_ota_set_boot_partition.
    assert (
        delta_body.index("partition_digest(target,")
        < delta_body.index("verify_artifact_signature(digest_raw,")
        < delta_body.index("esp_ota_end(ota_handle)")
        < delta_body.index("esp_ota_set_boot_partition(target)")
    )

    gcc = shutil.which("gcc")
    assert gcc is not None, "gcc is required for host C delta OTA tests"

    delta_src = COMPONENT_SRC / "ff_delta.c"
    _, fn_hex_enc = find_c_function("hex_encode")
    fn_hex_dec = extract_c_function(
        (COMPONENT_SRC / "ff_ota_delta.c").read_text(encoding="utf-8"), "hex_decode_sha256"
    )
    fn_try_delta = extract_c_function(
        (COMPONENT_SRC / "ff_ota_delta.c").read_text(encoding="utf-8"), "try_delta_ota"
    )

    harness_c = f"""
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "ff_delta.h"

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define OTA_RESOLVED_URL_MAX 256
#define OTA_READBACK_CHUNK 256
#define OTA_HTTP_TIMEOUT_MS 1000
#define OTA_STALL_MS 60000
#define OTA_HTTP_RX_BUFFER 256
#define OTA_HTTP_TX_BUFFER 256
#define OTA_MAX_RETRIES 2
#define OTA_RETRY_BASE_MS 1
#define OTA_WITH_SEQUENTIAL_WRITES 0
#define HTTP_METHOD_GET 0
#define FF_STATUS_DOWNLOADING 2
#define FF_STATUS_VERIFYING 3
#define FF_STATUS_PCT_NONE -1
#define WHY_REJECTED "rejected"
#define pdMS_TO_TICKS(ms) (ms)
#define TAG "ff-delta-test"
#define ESP_LOGI(tag, fmt, ...) ((void)(tag))
#define ESP_LOGW(tag, fmt, ...) ((void)(tag))
#define ESP_LOGE(tag, fmt, ...) ((void)(tag))
static const char *esp_err_to_name(esp_err_t e) {{ (void)e; return "err"; }}

typedef enum {{
    FF_DELTA_STAGE_OK = 0,
    FF_DELTA_STAGE_FALLBACK = 1,
    FF_DELTA_STAGE_CANCELLED = 2,
}} ff_ota_delta_rc_t;

typedef struct {{
    char url[256];
    char from_sha256[65];
    char patch_sha256[65];
    size_t size;
}} ff_ota_delta_t;

typedef struct {{
    char cmd_id[64];
    char url[256];
    char sha256[65];
    char sig[160];
    size_t size;
    char version[32];
    char type[32];
    bool apply_now;
    uint32_t confirm_timeout_s;
    const ff_ota_delta_t *delta;
}} ff_ota_cmd_t;

typedef struct {{ uint32_t address; uint32_t size; char label[17]; }} esp_partition_t;
typedef uint32_t esp_ota_handle_t;
typedef struct {{
    const char *url; int method; const char *cert_pem; const char *client_cert_pem;
    const char *client_key_pem; void *crt_bundle_attach; int timeout_ms;
    bool keep_alive_enable; int buffer_size; int buffer_size_tx;
}} esp_http_client_config_t;
typedef struct {{ size_t pos; int status; }} mock_http_t;
typedef mock_http_t *esp_http_client_handle_t;

static esp_partition_t g_running = {{ 0x20000, 65536, "ota_0" }};
static esp_partition_t g_target = {{ 0x200000, 65536, "ota_1" }};
static uint8_t g_base_slot[65536];
static size_t g_base_len = 0;
static uint8_t g_target_slot[65536];
static size_t g_target_written = 0;
static uint8_t g_patch_buf[65536];
static size_t g_patch_len = 0;
static int g_inject_drop_at = -1;
static bool g_dropped_once = false;
static bool g_cancel_now = false;
static bool g_sig_ok = true;
static uint8_t g_base_sha[32];
static uint8_t g_target_sha[32];
static uint8_t g_patch_sha[32];
static int g_ota_begin_calls = 0;
static int g_ota_end_calls = 0;
static int g_ota_abort_calls = 0;
static int g_set_boot_calls = 0;
static int g_seq_tick = 0;
static int g_verify_tick = 0;
static int g_end_tick = 0;
static int g_boot_tick = 0;
static mock_http_t g_http;

static void *esp_crt_bundle_attach = NULL;
static bool ff_ota_supports_delta(void) {{ return true; }}
static const esp_partition_t *esp_ota_get_running_partition(void) {{ return &g_running; }}
static bool running_image_length(const esp_partition_t *p, size_t *out) {{
    (void)p; *out = g_base_len; return g_base_len > 0;
}}
static const char *ff_cfg_ca_pem(void) {{ return NULL; }}
static const char *ff_cfg_api_base(void) {{ return NULL; }}
static bool ff_cfg_same_origin(const char *a, const char *b) {{ (void)a; (void)b; return false; }}
static bool ff_store_load_mtls(const char **c, const char **k) {{ *c = NULL; *k = NULL; return false; }}
static bool cancel_requested(void) {{ return g_cancel_now; }}
static int64_t esp_timer_get_time(void) {{ return 1000000LL; }}
static void vTaskDelay(uint32_t t) {{ (void)t; }}
static void ff_mqtt_publish_status(const char *id, int st, int pct, const char *d) {{
    (void)id; (void)st; (void)pct; (void)d;
}}
static esp_err_t resolve_artifact_url(const char *u, char *out) {{
    snprintf(out, OTA_RESOLVED_URL_MAX, "%s", u); return ESP_OK;
}}
static esp_err_t esp_partition_read(const esp_partition_t *p, size_t off, void *dst, size_t len) {{
    if (p != &g_running || off + len > g_base_len) return ESP_FAIL;
    memcpy(dst, g_base_slot + off, len);
    return ESP_OK;
}}
static esp_err_t esp_ota_begin(const esp_partition_t *p, size_t l, esp_ota_handle_t *h) {{
    (void)p; (void)l; g_ota_begin_calls++; g_target_written = 0; *h = 1; return ESP_OK;
}}
static esp_err_t esp_ota_write(esp_ota_handle_t h, const void *d, size_t l) {{
    (void)h;
    if (g_target_written + l > sizeof(g_target_slot)) return ESP_FAIL;
    memcpy(g_target_slot + g_target_written, d, l);
    g_target_written += l;
    return ESP_OK;
}}
static esp_err_t esp_ota_abort(esp_ota_handle_t h) {{ (void)h; g_ota_abort_calls++; return ESP_OK; }}
static esp_err_t esp_ota_end(esp_ota_handle_t h) {{
    (void)h; g_ota_end_calls++; g_end_tick = ++g_seq_tick; return ESP_OK;
}}
static esp_err_t esp_ota_set_boot_partition(const esp_partition_t *p) {{
    (void)p; g_set_boot_calls++; g_boot_tick = ++g_seq_tick; return ESP_OK;
}}
static bool restore_boot_partition(const char *w) {{ (void)w; return true; }}
static esp_http_client_handle_t esp_http_client_init(const esp_http_client_config_t *c) {{
    (void)c; g_http.pos = 0; g_http.status = 200; return &g_http;
}}
static esp_err_t esp_http_client_set_header(esp_http_client_handle_t c, const char *k, const char *v) {{
    if (strcmp(k, "Range") == 0 && strncmp(v, "bytes=", 6) == 0) {{
        c->pos = (size_t)strtoul(v + 6, NULL, 10);
        c->status = 206;
    }}
    return ESP_OK;
}}
static esp_err_t esp_http_client_open(esp_http_client_handle_t c, int l) {{ (void)c; (void)l; return ESP_OK; }}
static int64_t esp_http_client_fetch_headers(esp_http_client_handle_t c) {{ return (int64_t)(g_patch_len - c->pos); }}
static int esp_http_client_get_status_code(esp_http_client_handle_t c) {{ return c->status; }}
static esp_err_t esp_http_client_close(esp_http_client_handle_t c) {{ (void)c; return ESP_OK; }}
static esp_err_t esp_http_client_cleanup(esp_http_client_handle_t c) {{ (void)c; return ESP_OK; }}
static bool esp_http_client_is_complete_data_received(esp_http_client_handle_t c) {{ return c->pos >= g_patch_len; }}
static int esp_http_client_read(esp_http_client_handle_t c, char *b, int len) {{
    if (g_inject_drop_at >= 0 && !g_dropped_once && (int)c->pos >= g_inject_drop_at) {{
        g_dropped_once = true;
        return -1;
    }}
    size_t rem = g_patch_len - c->pos;
    if (rem == 0) return 0;
    size_t n = rem < (size_t)len ? rem : (size_t)len;
    if (n > 37) n = 37;
    memcpy(b, g_patch_buf + c->pos, n);
    c->pos += n;
    return (int)n;
}}

typedef struct {{ int dummy; }} mbedtls_sha256_context;
static void mbedtls_sha256_init(mbedtls_sha256_context *c) {{ c->dummy = 0; }}
static int mbedtls_sha256_starts(mbedtls_sha256_context *c, int i) {{ (void)c; (void)i; return 0; }}
static int mbedtls_sha256_update(mbedtls_sha256_context *c, const uint8_t *d, size_t l) {{ (void)c; (void)d; (void)l; return 0; }}
static int mbedtls_sha256_finish(mbedtls_sha256_context *c, uint8_t out[32]) {{
    (void)c; memcpy(out, g_patch_sha, 32); return 0;
}}
static void mbedtls_sha256_free(mbedtls_sha256_context *c) {{ (void)c; }}

{fn_hex_enc}
{fn_hex_dec}

static esp_err_t partition_digest(const esp_partition_t *p, size_t l, char out[65], uint8_t raw[32]) {{
    (void)l;
    const uint8_t *src = (p == &g_running) ? g_base_sha : g_target_sha;
    memcpy(raw, src, 32);
    hex_encode(raw, 32, out);
    return ESP_OK;
}}
static bool verify_artifact_signature(const uint8_t d[32], const char *s, const char **out) {{
    (void)d; (void)s;
    g_verify_tick = ++g_seq_tick;
    if (!g_sig_ok) {{ *out = "signature invalid"; return false; }}
    return true;
}}

typedef struct {{
    const esp_partition_t *running;
    esp_ota_handle_t ota_handle;
    size_t expected_offset;
}} delta_io_ctx_t;
static int delta_read_base(size_t off, uint8_t *dst, size_t len, void *ctx) {{
    delta_io_ctx_t *io = (delta_io_ctx_t *)ctx;
    return esp_partition_read(io->running, off, dst, len) == ESP_OK ? 0 : -1;
}}
static int delta_write_out(size_t off, const uint8_t *src, size_t len, void *ctx) {{
    delta_io_ctx_t *io = (delta_io_ctx_t *)ctx;
    if (off != io->expected_offset) return -1;
    if (esp_ota_write(io->ota_handle, src, len) != ESP_OK) return -1;
    io->expected_offset += len;
    return 0;
}}

{fn_try_delta}

int run_delta_case(const uint8_t *base, size_t base_len, const uint8_t base_sha[32],
                   const uint8_t *patch, size_t patch_len, const uint8_t patch_sha[32],
                   const uint8_t target_sha[32], size_t target_len,
                   const char *cmd_from_hex, const char *cmd_patch_hex, const char *cmd_to_hex,
                   bool sig_ok, bool cancel_now, int drop_at,
                   uint8_t *out_copy, size_t *out_len,
                   int *begin_c, int *end_c, int *abort_c, int *boot_c, int *order_ok) {{
    memcpy(g_base_slot, base, base_len);
    g_base_len = base_len;
    memcpy(g_patch_buf, patch, patch_len);
    g_patch_len = patch_len;
    memcpy(g_base_sha, base_sha, 32);
    memcpy(g_patch_sha, patch_sha, 32);
    memcpy(g_target_sha, target_sha, 32);
    g_sig_ok = sig_ok;
    g_cancel_now = cancel_now;
    g_inject_drop_at = drop_at;
    g_dropped_once = false;
    g_ota_begin_calls = g_ota_end_calls = g_ota_abort_calls = g_set_boot_calls = 0;
    g_seq_tick = g_verify_tick = g_end_tick = g_boot_tick = 0;
    g_target_written = 0;

    ff_ota_delta_t d = {{0}};
    snprintf(d.url, sizeof(d.url), "https://relay.test/v1/artifact/%s/bin", cmd_patch_hex);
    snprintf(d.from_sha256, sizeof(d.from_sha256), "%s", cmd_from_hex);
    snprintf(d.patch_sha256, sizeof(d.patch_sha256), "%s", cmd_patch_hex);
    d.size = patch_len;

    ff_ota_cmd_t cmd = {{0}};
    snprintf(cmd.cmd_id, sizeof(cmd.cmd_id), "delta-cmd-1");
    snprintf(cmd.url, sizeof(cmd.url), "https://relay.test/v1/artifact/%s/bin", cmd_to_hex);
    snprintf(cmd.sha256, sizeof(cmd.sha256), "%s", cmd_to_hex);
    snprintf(cmd.sig, sizeof(cmd.sig), "ecdsa-p256-sha256:AAAA");
    cmd.size = target_len;
    cmd.delta = &d;

    int rc = (int)try_delta_ota(&cmd, &g_target);
    if (out_copy != NULL && g_target_written > 0) {{
        memcpy(out_copy, g_target_slot, g_target_written);
    }}
    *out_len = g_target_written;
    *begin_c = g_ota_begin_calls;
    *end_c = g_ota_end_calls;
    *abort_c = g_ota_abort_calls;
    *boot_c = g_set_boot_calls;
    *order_ok = (g_verify_tick > 0 && g_verify_tick < g_end_tick && g_end_tick < g_boot_tick) ? 1 : 0;
    return rc;
}}
"""
    so_path = tmp_path / "libff_try_delta.so"
    harness_path = tmp_path / "try_delta_harness.c"
    harness_path.write_text(harness_c, encoding="utf-8")
    proc = subprocess.run(  # noqa: S603
        [
            gcc,
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wno-unused-function",
            "-shared",
            "-fPIC",
            f"-I{COMPONENT_SRC}",
            str(harness_path),
            str(delta_src),
            "-o",
            str(so_path),
        ],
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    lib = ctypes.CDLL(str(so_path))
    lib.run_delta_case.argtypes = [
        ctypes.c_char_p,
        ctypes.c_size_t,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_size_t,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_size_t,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_bool,
        ctypes.c_bool,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.run_delta_case.restype = ctypes.c_int

    base = b"ESP32-SHARED-SECTION-" * 200 + b"VER=1.0.0" + b"TAIL-DATA-" * 150
    target = b"ESP32-SHARED-SECTION-" * 200 + b"VER=1.1.0" + b"TAIL-DATA-" * 150
    patch = create_delta_patch(base, target)
    base_sha = hashlib.sha256(base).digest()
    target_sha = hashlib.sha256(target).digest()
    patch_sha = hashlib.sha256(patch).digest()

    out_buf = ctypes.create_string_buffer(len(target) + 64)
    out_len = ctypes.c_size_t(0)
    begin_c, end_c, abort_c, boot_c, order_ok = (
        ctypes.c_int(0),
        ctypes.c_int(0),
        ctypes.c_int(0),
        ctypes.c_int(0),
        ctypes.c_int(0),
    )

    # 1. Happy path with mid-stream Range 206 resume: exact reconstruction & strict verify->end->boot order.
    rc = lib.run_delta_case(
        base,
        len(base),
        base_sha,
        patch,
        len(patch),
        patch_sha,
        target_sha,
        len(target),
        base_sha.hex().encode(),
        patch_sha.hex().encode(),
        target_sha.hex().encode(),
        True,
        False,
        len(patch) // 2,
        out_buf,
        ctypes.byref(out_len),
        ctypes.byref(begin_c),
        ctypes.byref(end_c),
        ctypes.byref(abort_c),
        ctypes.byref(boot_c),
        ctypes.byref(order_ok),
    )
    assert rc == 0
    assert out_buf.raw[: out_len.value] == target
    assert (begin_c.value, end_c.value, abort_c.value, boot_c.value, order_ok.value) == (
        1,
        1,
        0,
        1,
        1,
    )

    # 2. Running slot digest disagrees with delta.from_sha256 -> immediate FALLBACK, zero slot touches.
    rc = lib.run_delta_case(
        base,
        len(base),
        base_sha,
        patch,
        len(patch),
        patch_sha,
        target_sha,
        len(target),
        b"0" * 64,
        patch_sha.hex().encode(),
        target_sha.hex().encode(),
        True,
        False,
        -1,
        out_buf,
        ctypes.byref(out_len),
        ctypes.byref(begin_c),
        ctypes.byref(end_c),
        ctypes.byref(abort_c),
        ctypes.byref(boot_c),
        ctypes.byref(order_ok),
    )
    assert rc == 1
    assert (begin_c.value, boot_c.value) == (0, 0)

    # 3. Bad ECDSA signature on reconstructed slot -> abort OTA, zero boot switch, FALLBACK to full URL.
    rc = lib.run_delta_case(
        base,
        len(base),
        base_sha,
        patch,
        len(patch),
        patch_sha,
        target_sha,
        len(target),
        base_sha.hex().encode(),
        patch_sha.hex().encode(),
        target_sha.hex().encode(),
        False,
        False,
        -1,
        out_buf,
        ctypes.byref(out_len),
        ctypes.byref(begin_c),
        ctypes.byref(end_c),
        ctypes.byref(abort_c),
        ctypes.byref(boot_c),
        ctypes.byref(order_ok),
    )
    assert rc == 1
    assert (begin_c.value, end_c.value, abort_c.value, boot_c.value) == (1, 0, 1, 0)

    # 4. Cancelled mid-flight -> FF_DELTA_STAGE_CANCELLED (2), zero boot switch.
    rc = lib.run_delta_case(
        base,
        len(base),
        base_sha,
        patch,
        len(patch),
        patch_sha,
        target_sha,
        len(target),
        base_sha.hex().encode(),
        patch_sha.hex().encode(),
        target_sha.hex().encode(),
        True,
        True,
        -1,
        out_buf,
        ctypes.byref(out_len),
        ctypes.byref(begin_c),
        ctypes.byref(end_c),
        ctypes.byref(abort_c),
        ctypes.byref(boot_c),
        ctypes.byref(order_ok),
    )
    assert rc == 2
    assert boot_c.value == 0
