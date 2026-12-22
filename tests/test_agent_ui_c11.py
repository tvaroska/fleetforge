"""Host-`gcc` ASan/UBSan test suite for standalone opt-in C11 `agent/components/fleetforge_ui/` (`UI-4`).

Verifies:
1. Standalone component isolation (`agent/CMakeLists.txt` excludes `fleetforge_ui`; zero dynamic
   allocation imports in compiled `-Os` objects).
2. Bounded zero-alloc RFC 8259 JSON parsing over exact ASan-guarded slices without trailing NUL.
3. Rejection of every `\u0000`-`\u001f` escape sequence and raw control byte.
4. Decimal and scientific `spark[]` parsing + `int32_t` range overflow fail-closed.
5. UUID / identifier / ETag truncation fail-closed (`MS_PARSE_ERR_TRUNCATED_ID`).
6. Field-by-field `ms_surface_visual_equal()` ignoring poisoned compiler padding, `gen`, `etag`,
   and `refresh_s`.
7. `If-None-Match` (`304`) and idempotent `POST` retry preservation of `idem_key`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from fleetforge.surfaces import (
    compute_visual_etag,
    surface_document_to_wire_dict,
    validate_surface_document,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
UI_COMP_DIR = REPO_ROOT / "agent" / "components" / "fleetforge_ui"
UI_INCLUDE = UI_COMP_DIR / "include"
UI_SRC = UI_COMP_DIR / "src"

_HARNESS_C = r"""
#include "ff_micro_surface.h"
#include "ff_micro_surface_http.h"

#include <assert.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Allocate an exact-length non-NUL-terminated buffer so ASan traps any 1-byte OOB read. */
static ms_parse_status_t parse_exact_slice(const char *src, ms_surface_t *out)
{
    size_t len = strlen(src);
    char *exact = (char *)malloc(len);
    assert(exact != NULL);
    memcpy(exact, src, len);
    ms_parse_status_t st = ms_parse_surface_json(exact, len, out);
    free(exact);
    return st;
}

static void test_server_wire_parity(const char *wire_json)
{
    static ms_surface_t surf;
    ms_parse_status_t st = parse_exact_slice(wire_json, &surf);
    assert(st == MS_PARSE_OK);
    assert(surf.v == 1);
    assert(surf.gen == 3);
    assert(strlen(surf.etag) == 64u);
    assert(strcmp(surf.title, "Kitchen TODO") == 0);
    assert(strcmp(surf.subtitle, "Mon Dec 8") == 0);
    assert(surf.refresh_s == 900);
    assert(surf.ui_readonly == false);
    assert(surf.block_count == 3u);

    assert(surf.blocks[0].kind == MS_BLOCK_ROW);
    assert(strcmp(surf.blocks[0].id, "550e8400-e29b-41d4-a716-446655440000") == 0);
    assert(strcmp(surf.blocks[0].label, "Buy milk") == 0);
    assert(strcmp(surf.blocks[0].meta, "12-09") == 0);
    assert(surf.blocks[0].checked == false);
    assert(surf.blocks[0].verbs_mask == (MS_VERB_DONE | MS_VERB_SNOOZE));

    assert(surf.blocks[1].kind == MS_BLOCK_METRIC);
    assert(surf.blocks[1].spark_len == 4u);
    assert(surf.blocks[1].spark[0] == 20);
    assert(surf.blocks[1].spark[3] == 42);

    assert(surf.blocks[2].kind == MS_BLOCK_CARD);
    assert(surf.blocks[2].verbs_mask == MS_VERB_ACK);
}

static void test_control_escapes_rejected(void)
{
    static ms_surface_t surf;
    for (unsigned cp = 0u; cp <= 0x1Fu; cp++) {
        char buf[256];
        int n = snprintf(
            buf,
            sizeof(buf),
            "{\"v\":1,\"gen\":1,\"etag\":\"0123456789abcdef\",\"title\":\"hi\\u%04x\",\"blocks\":[]}",
            cp
        );
        assert(n > 0 && (size_t)n < sizeof(buf));
        assert(parse_exact_slice(buf, &surf) == MS_PARSE_ERR_CONTROL_ESCAPE);
    }
    /* Control escape inside skipped unknown field must also fail closed. */
    const char *in_unknown =
        "{\"v\":1,\"gen\":1,\"etag\":\"0123456789abcdef\",\"title\":\"ok\","
        "\"extra\":\"bad\\u0000\",\"blocks\":[]}";
    assert(parse_exact_slice(in_unknown, &surf) == MS_PARSE_ERR_CONTROL_ESCAPE);

    /* DEL \u007f rejected as well. */
    const char *del_esc =
        "{\"v\":1,\"gen\":1,\"etag\":\"0123456789abcdef\",\"title\":\"ok\\u007f\",\"blocks\":[]}";
    assert(parse_exact_slice(del_esc, &surf) == MS_PARSE_ERR_CONTROL_ESCAPE);

    /* FE-7: JSON short control escapes (\b, \f, \n, \r, \t) rejected identically to \u00xx. */
    const char *short_ctrls[5] = {
        "{\"v\":1,\"gen\":1,\"etag\":\"0123456789abcdef\",\"title\":\"a\\bb\",\"blocks\":[]}",
        "{\"v\":1,\"gen\":1,\"etag\":\"0123456789abcdef\",\"title\":\"a\\fb\",\"blocks\":[]}",
        "{\"v\":1,\"gen\":1,\"etag\":\"0123456789abcdef\",\"title\":\"a\\nb\",\"blocks\":[]}",
        "{\"v\":1,\"gen\":1,\"etag\":\"0123456789abcdef\",\"title\":\"a\\rb\",\"blocks\":[]}",
        "{\"v\":1,\"gen\":1,\"etag\":\"0123456789abcdef\",\"title\":\"a\\tb\",\"blocks\":[]}",
    };
    for (size_t i = 0u; i < 5u; i++) {
        assert(parse_exact_slice(short_ctrls[i], &surf) == MS_PARSE_ERR_CONTROL_ESCAPE);
    }

    /* Raw unescaped control byte rejected. */
    char raw_ctrl[] =
        "{\"v\":1,\"gen\":1,\"etag\":\"0123456789abcdef\",\"title\":\"a\x01b\",\"blocks\":[]}";
    assert(parse_exact_slice(raw_ctrl, &surf) == MS_PARSE_ERR_CONTROL_ESCAPE);
}

static void test_decimal_and_scientific_spark(void)
{
    static ms_surface_t surf;
    const char *json =
        "{\"v\":1,\"gen\":1,\"etag\":\"abcdef0123456789\",\"title\":\"Metrics\","
        "\"blocks\":[{\"kind\":\"metric\",\"id\":\"m1\",\"label\":\"Temp\",\"value\":\"22C\","
        "\"spark\":[42,-7,12.6,-12.6,12.5,13.5,1.25e2,1500e-2,-3.5E+1,1e-9,0.0001e4,2147483647,-2147483648]}]}";
    assert(parse_exact_slice(json, &surf) == MS_PARSE_OK);
    assert(surf.block_count == 1u);
    assert(surf.blocks[0].spark_len == 13u);
    const int32_t expected[13] = {
        42, -7, 13, -13, 12, 14, 125, 15, -35, 0, 1, INT32_MAX, INT32_MIN
    };
    for (size_t i = 0u; i < 13u; i++) {
        assert(surf.blocks[0].spark[i] == expected[i]);
    }

    const char *overflow_pos =
        "{\"v\":1,\"gen\":1,\"etag\":\"abcdef0123456789\",\"title\":\"Metrics\","
        "\"blocks\":[{\"kind\":\"metric\",\"id\":\"m1\",\"label\":\"T\",\"spark\":[2147483648]}]}";
    assert(parse_exact_slice(overflow_pos, &surf) == MS_PARSE_ERR_NUMBER_RANGE);

    const char *overflow_sci =
        "{\"v\":1,\"gen\":1,\"etag\":\"abcdef0123456789\",\"title\":\"Metrics\","
        "\"blocks\":[{\"kind\":\"metric\",\"id\":\"m1\",\"label\":\"T\",\"spark\":[1e12]}]}";
    assert(parse_exact_slice(overflow_sci, &surf) == MS_PARSE_ERR_NUMBER_RANGE);
}

static void test_uuid_and_etag_truncation_fail_closed(void)
{
    static ms_surface_t surf;
    /* Exact 36-char UUID passes. */
    const char *ok_uuid =
        "{\"v\":1,\"gen\":1,\"etag\":\"abcdef0123456789\",\"title\":\"T\","
        "\"blocks\":[{\"kind\":\"row\",\"id\":\"550e8400-e29b-41d4-a716-446655440000\",\"label\":\"ok\"}]}";
    assert(parse_exact_slice(ok_uuid, &surf) == MS_PARSE_OK);

    /* 37-char ID fails closed instead of silently truncating UUID. */
    const char *too_long_uuid =
        "{\"v\":1,\"gen\":1,\"etag\":\"abcdef0123456789\",\"title\":\"T\","
        "\"blocks\":[{\"kind\":\"row\",\"id\":\"550e8400-e29b-41d4-a716-446655440000X\",\"label\":\"ok\"}]}";
    assert(parse_exact_slice(too_long_uuid, &surf) == MS_PARSE_ERR_TRUNCATED_ID);

    /* 80-char ETag (exceeds MS_ETAG_MAX - 1 = 79) fails closed. */
    char long_etag[256];
    char e80[81];
    memset(e80, 'a', 80u);
    e80[80] = '\0';
    snprintf(long_etag, sizeof(long_etag),
             "{\"v\":1,\"gen\":1,\"etag\":\"%s\",\"title\":\"T\",\"blocks\":[]}", e80);
    assert(parse_exact_slice(long_etag, &surf) == MS_PARSE_ERR_TRUNCATED_ID);

    /* Deep nesting exceeds MS_JSON_MAX_DEPTH and fails cleanly without stack blowup. */
    const char *deep =
        "{\"v\":1,\"gen\":1,\"etag\":\"abc\",\"title\":\"T\",\"x\":"
        "[[[[[[[[[[[[[[[[[[[1]]]]]]]]]]]]]]]]]]],\"blocks\":[]}";
    assert(parse_exact_slice(deep, &surf) == MS_PARSE_ERR_DEPTH);

    /* Unterminated idem_key in ms_action_req_t fails closed. */
    ms_action_req_t bad_req;
    memset(&bad_req, 0, sizeof(bad_req));
    memset(bad_req.idem_key, 'k', sizeof(bad_req.idem_key));
    bad_req.gen = 1;
    bad_req.verb = MS_VERB_REFRESH;
    char out_json[256];
    assert(!ms_build_action_json(&bad_req, out_json, sizeof(out_json), NULL));
}

static void test_visual_equal_ignores_padding_gen_etag_refresh(void)
{
    static ms_surface_t a;
    static ms_surface_t b;
    /* Poison both structs with distinct patterns so compiler padding bytes differ! */
    memset(&a, 0xAA, sizeof(a));
    memset(&b, 0x55, sizeof(b));

    a.v = 1;
    a.gen = 1;
    strcpy(a.etag, "etag-one");
    strcpy(a.title, "Desk");
    strcpy(a.subtitle, "Today");
    a.refresh_s = 60;
    a.ui_readonly = false;
    a.block_count = 1u;
    a.blocks[0].kind = MS_BLOCK_METRIC;
    strcpy(a.blocks[0].id, "m1");
    strcpy(a.blocks[0].label, "CPU");
    strcpy(a.blocks[0].value, "42%");
    strcpy(a.blocks[0].meta, "ok");
    a.blocks[0].checked = false;
    a.blocks[0].verbs_mask = MS_VERB_REFRESH;
    a.blocks[0].spark_len = 2u;
    a.blocks[0].spark[0] = 10;
    a.blocks[0].spark[1] = 42;

    b.v = 1;
    b.gen = 99;
    strcpy(b.etag, "etag-ninety-nine");
    strcpy(b.title, "Desk");
    strcpy(b.subtitle, "Today");
    b.refresh_s = 3600;
    b.ui_readonly = false;
    b.block_count = 1u;
    b.blocks[0].kind = MS_BLOCK_METRIC;
    strcpy(b.blocks[0].id, "m1");
    strcpy(b.blocks[0].label, "CPU");
    strcpy(b.blocks[0].value, "42%");
    strcpy(b.blocks[0].meta, "ok");
    b.blocks[0].checked = false;
    b.blocks[0].verbs_mask = MS_VERB_REFRESH;
    b.blocks[0].spark_len = 2u;
    b.blocks[0].spark[0] = 10;
    b.blocks[0].spark[1] = 42;

    assert(ms_surface_visual_equal(&a, &b) == true);

    b.blocks[0].spark[1] = 43;
    assert(ms_surface_visual_equal(&a, &b) == false);
    b.blocks[0].spark[1] = 42;

    b.ui_readonly = true;
    assert(ms_surface_visual_equal(&a, &b) == false);
}

typedef struct {
    int call_count;
    int next_rc[5];
    int next_status[5];
    const char *next_body[5];
    char last_url[MS_HTTP_URL_MAX];
    char last_auth[MS_HTTP_AUTH_MAX];
    char last_inm[MS_ETAG_MAX + 4];
    char seen_bodies[5][MS_HTTP_ACTION_JSON_MAX];
} fake_transport_t;

static int fake_transport(void *ctx, const ms_http_request_t *req, ms_http_response_t *resp)
{
    fake_transport_t *ft = (fake_transport_t *)ctx;
    int idx = ft->call_count++;
    assert(idx < 5);

    snprintf(ft->last_url, sizeof(ft->last_url), "%s", req->url);
    snprintf(ft->last_auth, sizeof(ft->last_auth), "%s", req->auth_header);
    if (req->if_none_match != NULL) {
        snprintf(ft->last_inm, sizeof(ft->last_inm), "%s", req->if_none_match);
    } else {
        ft->last_inm[0] = '\0';
    }
    if (req->body != NULL && req->body_len > 0u) {
        assert(req->body_len < sizeof(ft->seen_bodies[idx]));
        memcpy(ft->seen_bodies[idx], req->body, req->body_len);
        ft->seen_bodies[idx][req->body_len] = '\0';
    }

    if (ft->next_rc[idx] != 0) return ft->next_rc[idx];
    resp->status_code = ft->next_status[idx];
    if (ft->next_body[idx] != NULL) {
        size_t blen = strlen(ft->next_body[idx]);
        if (blen > resp->body_cap) {
            resp->body_truncated = true;
            resp->body_len = resp->body_cap;
        } else {
            memcpy(resp->body_buf, ft->next_body[idx], blen);
            resp->body_len = blen;
        }
    }
    return 0;
}

static void test_http_etag_and_idempotent_retries(const char *wire_json)
{
    static ms_surface_t prev_surf;
    static ms_surface_t next_surf;
    static char rx_buf[4096];
    char cached_etag[MS_ETAG_MAX] = {0};

    fake_transport_t ft;
    memset(&ft, 0, sizeof(ft));
    ft.next_status[0] = 200;
    ft.next_body[0] = wire_json;
    ft.next_status[1] = 304;
    ft.next_body[1] = NULL;

    ms_http_client_t client = {
        .base_url = "https://bingo.tvaroska.sk/",
        .device_id = "a4cf12b3de11",
        .mqtt_password = "pw1",
        .transport = fake_transport,
        .transport_ctx = &ft,
        .max_attempts = 3u,
    };

    bool changed = false;
    ms_parse_status_t pst = MS_PARSE_OK;
    assert(ms_client_fetch(&client, cached_etag, sizeof(cached_etag), rx_buf, sizeof(rx_buf),
                           NULL, &prev_surf, &changed, &pst) == MS_HTTP_OK);
    assert(changed == true && pst == MS_PARSE_OK);
    assert(strcmp(ft.last_url, "https://bingo.tvaroska.sk/v1/devices/a4cf12b3de11/surface") == 0);
    assert(strncmp(ft.last_auth, "Basic ", 6u) == 0);
    assert(ft.last_inm[0] == '\0');
    assert(strlen(cached_etag) == 64u);

    /* Second fetch sends If-None-Match and returns 304 without changing visual state. */
    assert(ms_client_fetch(&client, cached_etag, sizeof(cached_etag), rx_buf, sizeof(rx_buf),
                           &prev_surf, &next_surf, &changed, &pst) == MS_HTTP_NOT_MODIFIED);
    assert(changed == false);
    assert(ft.last_inm[0] == '"' && strncmp(ft.last_inm + 1, cached_etag, 64u) == 0);

    /* Idempotent POST retry: transport fail -> 503 -> 200 preserves exact idem_key body! */
    memset(&ft, 0, sizeof(ft));
    ft.next_rc[0] = -1;
    ft.next_status[1] = 503;
    ft.next_status[2] = 200;
    ft.next_body[2] = "{\"deduplicated\":true}";

    ms_action_req_t act;
    memset(&act, 0, sizeof(act));
    strcpy(act.idem_key, "550e8400-e29b-41d4-a716-446655440123");
    act.gen = 3;
    act.verb = MS_VERB_DONE;
    strcpy(act.target, "550e8400-e29b-41d4-a716-446655440000");
    act.has_param_bool = true;
    act.param_bool = true;
    act.param_key = "done";

    uint8_t attempts = 0u;
    int http_st = 0;
    assert(ms_client_post_action(&client, &act, rx_buf, sizeof(rx_buf), &attempts, &http_st)
           == MS_HTTP_OK);
    assert(attempts == 3u && http_st == 200);
    assert(strcmp(ft.seen_bodies[0], ft.seen_bodies[1]) == 0);
    assert(strcmp(ft.seen_bodies[1], ft.seen_bodies[2]) == 0);
    assert(strstr(ft.seen_bodies[0], "550e8400-e29b-41d4-a716-446655440123") != NULL);

    /* 409 stale gen and 403 readonly stop immediately on attempt 1 (zero retries). */
    memset(&ft, 0, sizeof(ft));
    ft.next_status[0] = 409;
    assert(ms_client_post_action(&client, &act, rx_buf, sizeof(rx_buf), &attempts, &http_st)
           == MS_HTTP_ERR_CONFLICT_STALE_GEN);
    assert(attempts == 1u && http_st == 409);

    memset(&ft, 0, sizeof(ft));
    ft.next_status[0] = 403;
    assert(ms_client_post_action(&client, &act, rx_buf, sizeof(rx_buf), &attempts, &http_st)
           == MS_HTTP_ERR_FORBIDDEN_READONLY);
    assert(attempts == 1u && http_st == 403);

    /* Stale http_status reset on retry transport failure + CRLF/URL injection defenses. */
    memset(&ft, 0, sizeof(ft));
    ft.next_status[0] = 503;
    ft.next_rc[1] = -1;
    ft.next_rc[2] = -1;
    assert(ms_client_post_action(&client, &act, rx_buf, sizeof(rx_buf), &attempts, &http_st)
           == MS_HTTP_ERR_TRANSPORT);
    assert(attempts == 3u && http_st == 0);

    char bad_etag[MS_ETAG_MAX] = "deadbeef\r\nX-Injected: 1";
    assert(ms_client_fetch(&client, bad_etag, sizeof(bad_etag), rx_buf, sizeof(rx_buf),
                           NULL, &next_surf, &changed, &pst) == MS_HTTP_ERR_ARG);
    char half_quote[MS_ETAG_MAX] = "\"unterminated";
    assert(ms_client_fetch(&client, half_quote, sizeof(half_quote), rx_buf, sizeof(rx_buf),
                           NULL, &next_surf, &changed, &pst) == MS_HTTP_ERR_ARG);

    ms_http_client_t bad_url_client = client;
    bad_url_client.base_url = "https://bingo.tvaroska.sk\r\nX-Evil: 1";
    assert(ms_client_fetch(&bad_url_client, NULL, 0u, rx_buf, sizeof(rx_buf),
                           NULL, &next_surf, &changed, &pst) == MS_HTTP_ERR_ARG);
    bad_url_client.base_url = "https://";
    assert(ms_client_fetch(&bad_url_client, NULL, 0u, rx_buf, sizeof(rx_buf),
                           NULL, &next_surf, &changed, &pst) == MS_HTTP_ERR_ARG);

    /* Too-small cached_etag_cap fails closed and zeroes out_surface. */
    memset(&ft, 0, sizeof(ft));
    ft.next_status[0] = 200;
    ft.next_body[0] = wire_json;
    char tiny_etag[8] = "";
    assert(ms_client_fetch(&client, tiny_etag, sizeof(tiny_etag), rx_buf, sizeof(rx_buf),
                           NULL, &next_surf, &changed, &pst) == MS_HTTP_ERR_PARSE);
    assert(pst == MS_PARSE_ERR_TRUNCATED_ID && next_surf.title[0] == '\0' && next_surf.gen == 0);

    /* FE-7: maximum 127-byte password (FF_CRED_MAX_PASS - 1, raw_len == 140) fits MS_HTTP_AUTH_MAX (200). */
    char max_pw[128];
    memset(max_pw, 'p', 127u);
    max_pw[127] = '\0';
    ms_http_client_t long_pw_client = client;
    long_pw_client.mqtt_password = max_pw;
    memset(&ft, 0, sizeof(ft));
    ft.next_status[0] = 200;
    ft.next_body[0] = wire_json;
    assert(ms_client_fetch(&long_pw_client, NULL, 0u, rx_buf, sizeof(rx_buf),
                           NULL, &next_surf, &changed, &pst) == MS_HTTP_OK);
    assert(strncmp(ft.last_auth, "Basic ", 6u) == 0 && strlen(ft.last_auth) == 194u);
}

static void test_audit_regressions(void)
{
    ms_surface_t s;
    /* CRLF in etag or control escape in blk->id rejected. */
    assert(parse_exact_slice("{\"v\":1,\"gen\":1,\"etag\":\"abc\\r\\nX:1\",\"title\":\"T\",\"blocks\":[]}",
                       &s) == MS_PARSE_ERR_CONTROL_ESCAPE);
    assert(parse_exact_slice("{\"v\":1,\"gen\":1,\"etag\":\"abc\",\"title\":\"T\",\"blocks\":[{\"kind\":\"row\",\"id\":\"bad\\nid\",\"label\":\"L\"}]}",
                       &s) == MS_PARSE_ERR_CONTROL_ESCAPE);

    /* Duplicate known keys (especially duplicate blocks) fail closed. */
    assert(parse_exact_slice("{\"v\":1,\"gen\":1,\"etag\":\"abc\",\"title\":\"T\",\"blocks\":[],\"blocks\":[]}",
                       &s) == MS_PARSE_ERR_SCHEMA);

    /* 19-digit int64_t values succeed; >= 2^63 overflows with MS_PARSE_ERR_NUMBER_RANGE. */
    assert(parse_exact_slice("{\"v\":1,\"gen\":1000000000000000000,\"etag\":\"abc\",\"title\":\"T\",\"blocks\":[]}",
                       &s) == MS_PARSE_OK);
    assert(s.gen == 1000000000000000000LL);
    assert(parse_exact_slice("{\"v\":1,\"gen\":9223372036854775808,\"etag\":\"abc\",\"title\":\"T\",\"blocks\":[]}",
                       &s) == MS_PARSE_ERR_NUMBER_RANGE);

    /* 25th block with whitespace after '{' skips cleanly without syntax error. */
    char big[4096];
    size_t pos = (size_t)snprintf(big, sizeof(big),
        "{\"v\":1,\"gen\":1,\"etag\":\"abc\",\"title\":\"T\",\"blocks\":[");
    for (int i = 0; i < 25; i++) {
        pos += (size_t)snprintf(big + pos, sizeof(big) - pos,
            "%s{ \"kind\":\"row\",\"id\":\"b%d\",\"label\":\"Row %d\"}",
            i == 0 ? "" : ",", i, i);
    }
    pos += (size_t)snprintf(big + pos, sizeof(big) - pos, "]}");
    assert(ms_parse_surface_json(big, pos, &s) == MS_PARSE_OK);
    assert(s.block_count == MS_MAX_BLOCKS);
}

int main(int argc, char **argv)
{
    assert(argc == 2);
    test_server_wire_parity(argv[1]);
    test_control_escapes_rejected();
    test_decimal_and_scientific_spark();
    test_uuid_and_etag_truncation_fail_closed();
    test_visual_equal_ignores_padding_gen_etag_refresh();
    test_http_etag_and_idempotent_retries(argv[1]);
    test_audit_regressions();
    puts("C11_UI_ALL_PASS");
    return 0;
}
"""


@pytest.mark.unit
def test_fleetforge_ui_component_is_opt_in_and_zero_alloc(tmp_path: Path) -> None:
    """UI-4: standalone sibling component excluded from stock agent builds and free of heap calls."""
    agent_cmake = (REPO_ROOT / "agent" / "CMakeLists.txt").read_text(encoding="utf-8")
    assert 'set(EXCLUDE_COMPONENTS "fleetforge_ui")' in agent_cmake

    ui_cmake = (UI_COMP_DIR / "CMakeLists.txt").read_text(encoding="utf-8")
    assert "ff_micro_surface.c" in ui_cmake and "ff_micro_surface_http.c" in ui_cmake
    assert "-Wframe-larger-than=1024" in ui_cmake

    ui_manifest = (UI_COMP_DIR / "idf_component.yml").read_text(encoding="utf-8")
    assert 'license: "MIT"' in ui_manifest

    gcc = shutil.which("gcc")
    nm = shutil.which("nm")
    assert gcc is not None and nm is not None, "gcc and nm are required for C11 verification"

    for opt_flag in ("-Os", "-O0"):
        for c_name in ("ff_micro_surface_json.c", "ff_micro_surface.c", "ff_micro_surface_http.c"):
            obj = tmp_path / f"{opt_flag.lstrip('-')}_{c_name}.o"
            proc = subprocess.run(  # noqa: S603
                [
                    gcc,
                    "-std=c11",
                    opt_flag,
                    "-Wall",
                    "-Wextra",
                    "-Wpedantic",
                    "-Wconversion",
                    "-Wshadow",
                    "-Wstrict-prototypes",
                    "-Werror",
                    "-Wframe-larger-than=1024",
                    f"-I{UI_INCLUDE}",
                    f"-I{UI_SRC}",
                    "-c",
                    str(UI_SRC / c_name),
                    "-o",
                    str(obj),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stdout + proc.stderr

            syms = subprocess.run(  # noqa: S603
                [nm, "-u", str(obj)],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            for forbidden in ("malloc", "calloc", "realloc", "free"):
                assert f" {forbidden}\n" not in syms, f"{c_name} unexpectedly imports {forbidden}"


@pytest.mark.unit
def test_fleetforge_ui_c11_asan_ubsan_suite(tmp_path: Path) -> None:
    """UI-4: execute C11 parser, visual comparator, and HTTP retry client under ASan + UBSan."""
    gcc = shutil.which("gcc")
    assert gcc is not None, "gcc is required to run ASan/UBSan C11 tests"

    doc = validate_surface_document(
        {
            "v": 1,
            "title": "Kitchen TODO",
            "subtitle": "Mon Dec 8",
            "refresh_s": 900,
            "ui_readonly": False,
            "blocks": [
                {
                    "kind": "row",
                    "id": "550e8400-e29b-41d4-a716-446655440000",
                    "label": "Buy milk",
                    "meta": "12-09",
                    "checked": False,
                    "verbs": ["done", "snooze"],
                },
                {
                    "kind": "metric",
                    "id": "m_cpu",
                    "label": "CPU",
                    "value": "42%",
                    "meta": "ok",
                    "spark": [20, 30, 38, 42],
                },
                {
                    "kind": "card",
                    "id": "c_alert",
                    "label": "Backup OK",
                    "value": "Last run 03:00 UTC",
                    "verbs": ["ack"],
                },
            ],
        }
    )
    wire_json = json.dumps(
        surface_document_to_wire_dict(doc, gen=3, etag=compute_visual_etag(doc)),
        separators=(",", ":"),
    )

    harness_path = tmp_path / "harness.c"
    harness_path.write_text(_HARNESS_C, encoding="utf-8")
    bin_path = tmp_path / "test_ui_c11"

    comp = subprocess.run(  # noqa: S603
        [
            gcc,
            "-std=c11",
            "-O1",
            "-g",
            "-Wall",
            "-Wextra",
            "-Wpedantic",
            "-Wconversion",
            "-Wshadow",
            "-Wstrict-prototypes",
            "-Werror",
            "-fsanitize=address,undefined",
            "-fno-omit-frame-pointer",
            f"-I{UI_INCLUDE}",
            f"-I{UI_SRC}",
            str(UI_SRC / "ff_micro_surface_json.c"),
            str(UI_SRC / "ff_micro_surface.c"),
            str(UI_SRC / "ff_micro_surface_http.c"),
            str(harness_path),
            "-o",
            str(bin_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert comp.returncode == 0, comp.stdout + comp.stderr

    run = subprocess.run(  # noqa: S603
        [str(bin_path), wire_json],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "C11_UI_ALL_PASS" in run.stdout
