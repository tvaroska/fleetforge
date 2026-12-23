"""Host-`gcc` ASan/UBSan and profile tests for Fleetforge UI adapters (`UI-5`, `UI-6`, `UI-9`)."""

from __future__ import annotations

import itertools
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from fleetforge.firmware.manifest import BUILTIN_LAYOUTS
from fleetforge.partition_profiles import MAX_PROFILE_SLOT_SIZE
from fleetforge.surfaces import (
    compute_visual_etag,
    surface_document_to_wire_dict,
    validate_surface_document,
)
from tests.agent_test_helpers import _csv_fingerprint, _rows

REPO_ROOT = Path(__file__).resolve().parents[1]
UI_DIR = REPO_ROOT / "agent" / "components" / "fleetforge_ui"
UI_INC = UI_DIR / "include"
UI_SRC = UI_DIR / "src"
PROFILES_DIR = UI_DIR / "profiles"
SURFACE_NODE_DIR = UI_DIR / "examples" / "surface_node"

_EXPECTED_8M_SHA256 = "7f3af463ed71d59c2aa35cf0fc8d52befb100c1750d83681f5f8ed1e68227fcd"

_LVGL_STUB_H = r"""
#ifndef LVGL_H
#define LVGL_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdarg.h>
#include <string.h>

typedef struct { int id; } lv_font_t;
typedef struct { uint32_t rgb; } lv_color_t;
typedef struct _lv_obj_t lv_obj_t;
typedef struct _lv_group_t lv_group_t;
typedef struct _lv_indev_t lv_indev_t;
typedef struct _lv_chart_series_t lv_chart_series_t;

typedef enum { LV_FLEX_FLOW_ROW = 0, LV_FLEX_FLOW_COLUMN = 1 } lv_flex_flow_t;
typedef enum { LV_OPA_COVER = 255 } lv_opa_t;
typedef enum { LV_OBJ_FLAG_CLICKABLE = 1 } lv_obj_flag_t;
typedef enum { LV_CHART_TYPE_LINE = 1 } lv_chart_type_t;
typedef enum { LV_CHART_AXIS_PRIMARY_Y = 0 } lv_chart_axis_t;
typedef enum { LV_PALETTE_BLUE = 0 } lv_palette_t;

#define LV_FONT_DEFAULT (&g_stub_default_font)

extern const lv_font_t g_stub_default_font;
extern const lv_font_t lv_font_montserrat_20;

typedef struct {
    int obj_count;
    int label_count;
    int group_create_count;
    int group_delete_count;
    int group_add_count;
    int indev_bind_count;
    int focus_next_count;
    int focus_prev_count;
    int chart_create_count;
    int chart_point_count;
    int32_t chart_min;
    int32_t chart_max;
    int32_t chart_points[32];
    size_t chart_points_pushed;
    char texts[128][160];
    size_t text_count;
} stub_lvgl_metrics_t;

extern stub_lvgl_metrics_t g_lv_metrics;

void stub_lvgl_reset(void);
lv_indev_t *stub_lvgl_indev_create(void);
lv_obj_t *lv_obj_create(lv_obj_t *parent);
void lv_obj_set_size(lv_obj_t *obj, int32_t w, int32_t h);
void lv_obj_set_flex_flow(lv_obj_t *obj, lv_flex_flow_t flow);
void lv_obj_set_style_pad_all(lv_obj_t *obj, int32_t value, int selector);
void lv_obj_set_style_bg_color(lv_obj_t *obj, lv_color_t c, int selector);
void lv_obj_set_style_bg_opa(lv_obj_t *obj, lv_opa_t opa, int selector);
void lv_obj_set_style_border_width(lv_obj_t *obj, int32_t w, int selector);
void lv_obj_set_style_border_color(lv_obj_t *obj, lv_color_t c, int selector);
void lv_obj_set_style_text_color(lv_obj_t *obj, lv_color_t c, int selector);
void lv_obj_set_style_text_font(lv_obj_t *obj, const lv_font_t *font, int selector);
void lv_obj_add_flag(lv_obj_t *obj, lv_obj_flag_t flag);
lv_obj_t *lv_label_create(lv_obj_t *parent);
void lv_label_set_text(lv_obj_t *obj, const char *txt);
void lv_label_set_text_fmt(lv_obj_t *obj, const char *fmt, ...);
lv_color_t lv_color_white(void);
lv_color_t lv_color_black(void);
lv_color_t lv_palette_main(lv_palette_t p);
lv_group_t *lv_group_create(void);
void lv_group_delete(lv_group_t *group);
void lv_group_add_obj(lv_group_t *group, lv_obj_t *obj);
void lv_group_focus_next(lv_group_t *group);
void lv_group_focus_prev(lv_group_t *group);
lv_obj_t *lv_group_get_focused(lv_group_t *group);
void lv_indev_set_group(lv_indev_t *indev, lv_group_t *group);
lv_obj_t *lv_chart_create(lv_obj_t *parent);
void lv_chart_set_type(lv_obj_t *chart, lv_chart_type_t type);
void lv_chart_set_point_count(lv_obj_t *chart, uint32_t cnt);
void lv_chart_set_axis_range(lv_obj_t *chart, lv_chart_axis_t axis, int32_t min, int32_t max);
lv_chart_series_t *lv_chart_add_series(lv_obj_t *chart, lv_color_t color, lv_chart_axis_t axis);
void lv_chart_set_next_value(lv_obj_t *chart, lv_chart_series_t *ser, int32_t value);

#endif
"""

_LVGL_STUB_C = r"""
#include "lvgl.h"
#include <stdlib.h>

const lv_font_t g_stub_default_font = { .id = 1 };
const lv_font_t lv_font_montserrat_20 = { .id = 20 };

struct _lv_obj_t { int id; };
struct _lv_group_t {
    lv_obj_t *items[32];
    size_t count;
    size_t focused_idx;
};
struct _lv_indev_t { lv_group_t *bound; };
struct _lv_chart_series_t { int dummy; };

stub_lvgl_metrics_t g_lv_metrics;
static struct _lv_obj_t s_objs[256];
static struct _lv_group_t s_groups[8];
static struct _lv_indev_t s_indevs[4];
static struct _lv_chart_series_t s_series[8];
static size_t s_obj_idx;
static size_t s_grp_idx;
static size_t s_indev_idx;
static size_t s_ser_idx;

void stub_lvgl_reset(void)
{
    memset(&g_lv_metrics, 0, sizeof(g_lv_metrics));
    memset(s_objs, 0, sizeof(s_objs));
    memset(s_groups, 0, sizeof(s_groups));
    memset(s_indevs, 0, sizeof(s_indevs));
    memset(s_series, 0, sizeof(s_series));
    s_obj_idx = 0u;
    s_grp_idx = 0u;
    s_indev_idx = 0u;
    s_ser_idx = 0u;
}

lv_indev_t *stub_lvgl_indev_create(void)
{
    return &s_indevs[s_indev_idx++];
}

lv_obj_t *lv_obj_create(lv_obj_t *parent)
{
    (void)parent;
    g_lv_metrics.obj_count++;
    s_objs[s_obj_idx].id = (int)(s_obj_idx + 1u);
    return &s_objs[s_obj_idx++];
}

void lv_obj_set_size(lv_obj_t *obj, int32_t w, int32_t h) { (void)obj; (void)w; (void)h; }
void lv_obj_set_flex_flow(lv_obj_t *obj, lv_flex_flow_t flow) { (void)obj; (void)flow; }
void lv_obj_set_style_pad_all(lv_obj_t *obj, int32_t value, int selector) { (void)obj; (void)value; (void)selector; }
void lv_obj_set_style_bg_color(lv_obj_t *obj, lv_color_t c, int selector) { (void)obj; (void)c; (void)selector; }
void lv_obj_set_style_bg_opa(lv_obj_t *obj, lv_opa_t opa, int selector) { (void)obj; (void)opa; (void)selector; }
void lv_obj_set_style_border_width(lv_obj_t *obj, int32_t w, int selector) { (void)obj; (void)w; (void)selector; }
void lv_obj_set_style_border_color(lv_obj_t *obj, lv_color_t c, int selector) { (void)obj; (void)c; (void)selector; }
void lv_obj_set_style_text_color(lv_obj_t *obj, lv_color_t c, int selector) { (void)obj; (void)c; (void)selector; }
void lv_obj_set_style_text_font(lv_obj_t *obj, const lv_font_t *font, int selector) { (void)obj; (void)font; (void)selector; }
void lv_obj_add_flag(lv_obj_t *obj, lv_obj_flag_t flag) { (void)obj; (void)flag; }

lv_obj_t *lv_label_create(lv_obj_t *parent)
{
    (void)parent;
    g_lv_metrics.label_count++;
    s_objs[s_obj_idx].id = (int)(s_obj_idx + 1u);
    return &s_objs[s_obj_idx++];
}

void lv_label_set_text(lv_obj_t *obj, const char *txt)
{
    (void)obj;
    if (txt != NULL && g_lv_metrics.text_count < 128u) {
        snprintf(g_lv_metrics.texts[g_lv_metrics.text_count++], 160u, "%s", txt);
    }
}

void lv_label_set_text_fmt(lv_obj_t *obj, const char *fmt, ...)
{
    (void)obj;
    if (fmt != NULL && g_lv_metrics.text_count < 128u) {
        va_list ap;
        va_start(ap, fmt);
        vsnprintf(g_lv_metrics.texts[g_lv_metrics.text_count++], 160u, fmt, ap);
        va_end(ap);
    }
}

lv_color_t lv_color_white(void) { lv_color_t c = { 0xFFFFFFu }; return c; }
lv_color_t lv_color_black(void) { lv_color_t c = { 0x000000u }; return c; }
lv_color_t lv_palette_main(lv_palette_t p) { (void)p; lv_color_t c = { 0x0000FFu }; return c; }

lv_group_t *lv_group_create(void)
{
    g_lv_metrics.group_create_count++;
    return &s_groups[s_grp_idx++];
}

void lv_group_delete(lv_group_t *group)
{
    (void)group;
    g_lv_metrics.group_delete_count++;
}

void lv_group_add_obj(lv_group_t *group, lv_obj_t *obj)
{
    g_lv_metrics.group_add_count++;
    if (group != NULL && group->count < 32u) {
        group->items[group->count++] = obj;
    }
}

void lv_group_focus_next(lv_group_t *group)
{
    g_lv_metrics.focus_next_count++;
    if (group != NULL && group->count > 0u) {
        group->focused_idx = (group->focused_idx + 1u) % group->count;
    }
}

void lv_group_focus_prev(lv_group_t *group)
{
    g_lv_metrics.focus_prev_count++;
    if (group != NULL && group->count > 0u) {
        group->focused_idx = (group->focused_idx + group->count - 1u) % group->count;
    }
}

lv_obj_t *lv_group_get_focused(lv_group_t *group)
{
    if (group == NULL || group->count == 0u) return NULL;
    return group->items[group->focused_idx];
}

void lv_indev_set_group(lv_indev_t *indev, lv_group_t *group)
{
    g_lv_metrics.indev_bind_count++;
    if (indev != NULL) indev->bound = group;
}

lv_obj_t *lv_chart_create(lv_obj_t *parent)
{
    (void)parent;
    g_lv_metrics.chart_create_count++;
    return &s_objs[s_obj_idx++];
}

void lv_chart_set_type(lv_obj_t *chart, lv_chart_type_t type) { (void)chart; (void)type; }
void lv_chart_set_point_count(lv_obj_t *chart, uint32_t cnt) { (void)chart; g_lv_metrics.chart_point_count = (int)cnt; }
void lv_chart_set_axis_range(lv_obj_t *chart, lv_chart_axis_t axis, int32_t min, int32_t max)
{
    (void)chart;
    (void)axis;
    g_lv_metrics.chart_min = min;
    g_lv_metrics.chart_max = max;
}
lv_chart_series_t *lv_chart_add_series(lv_obj_t *chart, lv_color_t color, lv_chart_axis_t axis)
{
    (void)chart; (void)color; (void)axis;
    return &s_series[s_ser_idx++];
}
void lv_chart_set_next_value(lv_obj_t *chart, lv_chart_series_t *ser, int32_t value)
{
    (void)chart; (void)ser;
    if (g_lv_metrics.chart_points_pushed < 32u) {
        g_lv_metrics.chart_points[g_lv_metrics.chart_points_pushed++] = value;
    }
}
"""

_WAKE_CACHE_HARNESS_C = r"""
#include "ff_micro_surface.h"
#include "ff_micro_surface_http.h"
#include "ff_ms_cache.h"
#include "ff_ms_wake.h"

#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
    int rc;
    int status;
    const char *body;
    const char *etag;
    int status_on_empty_inm;
    const char *body_on_empty_inm;
    char first_inm[MS_ETAG_MAX + 4];
    char last_inm[MS_ETAG_MAX + 4];
    int calls;
} mock_http_t;

static int mock_http_fn(void *ctx, const ms_http_request_t *req, ms_http_response_t *resp)
{
    mock_http_t *m = (mock_http_t *)ctx;
    m->calls++;
    if (req->if_none_match != NULL) {
        snprintf(m->last_inm, sizeof(m->last_inm), "%s", req->if_none_match);
    } else {
        m->last_inm[0] = '\0';
    }
    if (m->calls == 1) {
        snprintf(m->first_inm, sizeof(m->first_inm), "%s", m->last_inm);
    }
    if (m->rc != 0) return m->rc;
    int status = m->status;
    const char *body = m->body;
    if (m->last_inm[0] == '\0' && m->status_on_empty_inm != 0) {
        status = m->status_on_empty_inm;
        body = m->body_on_empty_inm;
    }
    resp->status_code = status;
    if (m->etag != NULL) {
        snprintf(resp->etag, sizeof(resp->etag), "%s", m->etag);
    }
    if (body != NULL) {
        size_t n = strlen(body);
        assert(n <= resp->body_cap);
        memcpy(resp->body_buf, body, n);
        resp->body_len = n;
    }
    return 0;
}

typedef struct {
    int init_rc;
    int render_rc;
    int init_calls;
    int render_calls;
    int power_down_calls;
    bool last_stale;
    int64_t last_gen;
} mock_panel_t;

static int mock_panel_init(void *ctx)
{
    mock_panel_t *p = (mock_panel_t *)ctx;
    p->init_calls++;
    return p->init_rc;
}

static int mock_panel_render(void *ctx, const ms_surface_t *surface, bool stale)
{
    mock_panel_t *p = (mock_panel_t *)ctx;
    p->render_calls++;
    p->last_stale = stale;
    p->last_gen = surface->gen;
    return p->render_rc;
}

static void mock_panel_power_down(void *ctx)
{
    mock_panel_t *p = (mock_panel_t *)ctx;
    p->power_down_calls++;
}

static uint32_t g_locked_wake_s;
static int mock_lock_power(void *ctx, uint32_t wake_s)
{
    (void)ctx;
    g_locked_wake_s = wake_s;
    return 0;
}

int main(int argc, char **argv)
{
    assert(argc == 3);
    const char *wire_json = argv[1];
    const char *snap_path = argv[2];

    static char rx_buf[16384];
    static uint8_t cache_scratch[MS_CACHE_SCRATCH_BYTES];
    static ms_surface_t prev_surf;
    static ms_surface_t work_surf;

    ms_cache_fs_port_t fs_port;
    ms_cache_posix_fs_port(&fs_port);
    ms_cache_fs_ctx_t fs_ctx;
    ms_cache_port_t cache_port;
    assert(ms_cache_port_init(&fs_ctx, &fs_port, snap_path, cache_scratch, sizeof(cache_scratch),
                              &cache_port));

    /* Corrupted RTC state resets cleanly to empty ETag. */
    ms_rtc_state_t rtc;
    memset(&rtc, 0xA5, sizeof(rtc));
    assert(ms_rtc_state_load(&rtc) == false);
    assert(rtc.etag[0] == '\0' && rtc.wake_count == 0u);

    mock_http_t mh;
    memset(&mh, 0, sizeof(mh));
    mh.status = 200;
    mh.body = wire_json;

    mock_panel_t mp;
    memset(&mp, 0, sizeof(mp));

    ms_http_client_t client = {
        .base_url = "https://bingo.tvaroska.sk",
        .device_id = "a4cf12b3de11",
        .mqtt_password = "pw1",
        .transport = mock_http_fn,
        .transport_ctx = &mh,
        .max_attempts = 2u,
    };
    ms_panel_port_t panel = {
        .init = mock_panel_init,
        .render = mock_panel_render,
        .power_down = mock_panel_power_down,
        .ctx = &mp,
    };

    /* 1. Initial wake renders, caches snapshot, updates RTC ETag, powers down ALDO3. */
    ms_wake_result_t res;
    assert(ms_wake_cycle(&client, &panel, &cache_port, &rtc, MS_WAKE_COLD, false,
                         rx_buf, sizeof(rx_buf), NULL, &work_surf, &res) == MS_WAKE_OUTCOME_RENDERED);
    assert(mp.init_calls == 1 && mp.render_calls == 1 && mp.power_down_calls == 1);
    assert(strlen(rtc.etag) == 64u && rtc.last_gen == 3);
    prev_surf = work_surf;

    /* Verify no leftover .tmp file after atomic rename. */
    char tmp_check[512];
    snprintf(tmp_check, sizeof(tmp_check), "%s.tmp", snap_path);
    FILE *tf = fopen(tmp_check, "rb");
    assert(tf == NULL);

    /* 2. Timer wake with 304 MUST keep ALDO3 OFF (init==0, render==0). */
    memset(&mp, 0, sizeof(mp));
    mh.status = 304;
    mh.body = NULL;
    assert(ms_wake_cycle(&client, &panel, &cache_port, &rtc, MS_WAKE_TIMER, false,
                         rx_buf, sizeof(rx_buf), &prev_surf, &work_surf, &res) == MS_WAKE_OUTCOME_NOOP_304);
    assert(mp.init_calls == 0 && mp.render_calls == 0 && mp.power_down_calls == 0);
    assert(mh.last_inm[0] == '"');

    /* 3. Timer wake with 200 but visually identical surface skips epd_init(). */
    mh.status = 200;
    mh.body = wire_json;
    assert(ms_wake_cycle(&client, &panel, &cache_port, &rtc, MS_WAKE_TIMER, false,
                         rx_buf, sizeof(rx_buf), &prev_surf, &work_surf, &res) == MS_WAKE_OUTCOME_NOOP_VISUAL);
    assert(mp.init_calls == 0 && mp.render_calls == 0);

    /* 4. ext1 button wake refreshes even when surface unchanged. */
    assert(ms_wake_cycle(&client, &panel, NULL, &rtc, MS_WAKE_EXT1_BUTTON, true,
                         rx_buf, sizeof(rx_buf), &prev_surf, &work_surf, &res) == MS_WAKE_OUTCOME_RENDERED);
    assert(mp.init_calls == 1 && mp.render_calls == 1 && mp.power_down_calls == 1);
    assert(mh.last_inm[0] == '\0');

    /* 5. Malformed payload does NOT overwrite valid RTC ETag or cache. */
    char saved_etag[MS_ETAG_MAX];
    snprintf(saved_etag, sizeof(saved_etag), "%s", rtc.etag);
    memset(&mp, 0, sizeof(mp));
    mh.status = 200;
    mh.body = "{\"v\":1,\"gen\":99,\"etag\":\"bad\",\"title\":\"x\\u0000\"}";
    assert(ms_wake_cycle(&client, &panel, &cache_port, &rtc, MS_WAKE_TIMER, false,
                         rx_buf, sizeof(rx_buf), &prev_surf, &work_surf, &res) == MS_WAKE_OUTCOME_PAYLOAD_ERROR);
    assert(strcmp(rtc.etag, saved_etag) == 0);
    assert(mp.init_calls == 0);

    /* 6. Offline transport error loads cached snapshot and renders STALE badge. */
    memset(&mp, 0, sizeof(mp));
    mh.rc = -1;
    assert(ms_wake_cycle(&client, &panel, &cache_port, &rtc, MS_WAKE_TIMER, false,
                         rx_buf, sizeof(rx_buf), &prev_surf, &work_surf, &res) == MS_WAKE_OUTCOME_STALE_HOLD);
    assert(mp.init_calls == 1 && mp.render_calls == 1 && mp.power_down_calls == 1);
    assert(mp.last_stale == true && res.stale == true && rtc.was_stale == true);

    /* 6b. Forced ext1 304 render fault keeps was_stale==true and increments failures. */
    uint32_t fails_before_304 = rtc.consecutive_failures;
    memset(&mp, 0, sizeof(mp));
    mp.render_rc = -1;
    mh.rc = 0;
    mh.status = 304;
    mh.body = NULL;
    assert(ms_wake_cycle(&client, &panel, &cache_port, &rtc, MS_WAKE_EXT1_BUTTON, true,
                         rx_buf, sizeof(rx_buf), &prev_surf, &work_surf, &res) == MS_WAKE_OUTCOME_RENDER_FAULT);
    assert(mp.init_calls == 1 && mp.render_calls == 1 && mp.power_down_calls == 1);
    assert(rtc.was_stale == true && rtc.consecutive_failures == fails_before_304 + 1u);

    /* 6c. Forced ext1 304 with missing cache snapshot refetches once without If-None-Match. */
    assert(remove(snap_path) == 0);
    memset(&mp, 0, sizeof(mp));
    mh.calls = 0;
    mh.first_inm[0] = '\0';
    mh.last_inm[0] = '\0';
    mh.status = 304;
    mh.body = NULL;
    mh.status_on_empty_inm = 200;
    mh.body_on_empty_inm = wire_json;
    assert(ms_wake_cycle(&client, &panel, &cache_port, &rtc, MS_WAKE_EXT1_BUTTON, true,
                         rx_buf, sizeof(rx_buf), &prev_surf, &work_surf, &res) == MS_WAKE_OUTCOME_RENDERED);
    assert(mh.calls == 2 && mh.first_inm[0] == '"' && mh.last_inm[0] == '\0');
    assert(rtc.was_stale == false && rtc.consecutive_failures == 0u);
    FILE *refetched = fopen(snap_path, "rb");
    assert(refetched != NULL);
    fclose(refetched);
    mh.status_on_empty_inm = 0;
    mh.body_on_empty_inm = NULL;

    /* 7. Render fault ALWAYS calls power_down() and fails self-test with <=63B reason. */
    memset(&mp, 0, sizeof(mp));
    mh.rc = 0;
    mh.status = 200;
    mh.body = wire_json;
    mp.render_rc = -1;
    assert(ms_wake_cycle(&client, &panel, NULL, &rtc, MS_WAKE_EXT1_BUTTON, true,
                         rx_buf, sizeof(rx_buf), NULL, &work_surf, &res) == MS_WAKE_OUTCOME_RENDER_FAULT);
    assert(mp.init_calls == 1 && mp.render_calls == 1 && mp.power_down_calls == 1);

    bool st_ok = true;
    const char *st_reason = NULL;
    assert(ms_selftest_verdict_ex(&res, true, MS_SELFTEST_POLICY_ALLOW_DEGRADED, &st_ok, &st_reason) == MS_VERDICT_FAIL);
    assert(!st_ok && st_reason != NULL && strlen(st_reason) <= MS_SELFTEST_REASON_MAX);
    assert(ms_selftest_verdict(&res, true, &st_ok, &st_reason) == false);

    /* Panel init fault also fails self-test without calling render/power_down. */
    memset(&mp, 0, sizeof(mp));
    mp.init_rc = -1;
    assert(ms_wake_cycle(&client, &panel, NULL, &rtc, MS_WAKE_EXT1_BUTTON, true,
                         rx_buf, sizeof(rx_buf), NULL, &work_surf, &res) == MS_WAKE_OUTCOME_PANEL_INIT_FAULT);
    assert(mp.init_calls == 1 && mp.render_calls == 0 && mp.power_down_calls == 0);
    assert(ms_selftest_verdict(&res, true, &st_ok, &st_reason) == false);
    assert(strcmp(st_reason, "ui_panel_init_fault") == 0);

    /* UI-9: payload error & stale hold defer under REQUIRE_FRESH and pass under ALLOW_DEGRADED. */
    ms_wake_result_t stale_res = { .outcome = MS_WAKE_OUTCOME_STALE_HOLD };
    assert(ms_selftest_verdict_ex(&stale_res, true, MS_SELFTEST_POLICY_REQUIRE_FRESH, &st_ok, &st_reason) == MS_VERDICT_DEFER);
    assert(ms_selftest_verdict_ex(&stale_res, true, MS_SELFTEST_POLICY_ALLOW_DEGRADED, &st_ok, &st_reason) == MS_VERDICT_PASS);
    assert(st_ok == true);

    /* Guard & schedule helpers. */
    ms_ui_guard_t guard = { .busy = false };
    assert(ms_ui_guard_is_safe(&guard));
    ms_ui_guard_enter(&guard);
    assert(!ms_ui_guard_is_safe(&guard));
    ms_ui_guard_leave(&guard);
    assert(ms_ui_guard_is_safe(&guard));

    assert(ms_sleepy_schedule_s(14, 7200u, 14400u, 22, 6) == 7200u);
    assert(ms_sleepy_schedule_s(23, 7200u, 14400u, 22, 6) == 14400u);
    assert(ms_sleepy_schedule_s(2, 7200u, 14400u, 22, 6) == 14400u);
    assert(ms_boot_lock_power_class(mock_lock_power, NULL, 7200u) == 0 && g_locked_wake_s == 7200u);

    /* Cache negative tests: bad magic, bad version, truncated, CRC flip. */
    static uint8_t blob[MS_CACHE_SCRATCH_BYTES];
    size_t blob_len = 0u;
    assert(ms_cache_encode("etag123", wire_json, strlen(wire_json), blob, sizeof(blob), &blob_len) == MS_CACHE_OK);
    char et[MS_ETAG_MAX];
    size_t out_jlen = 0u;
    blob[0] = 'X';
    assert(ms_cache_decode(blob, blob_len, et, sizeof(et), rx_buf, sizeof(rx_buf), &out_jlen) == MS_CACHE_ERR_MAGIC);
    blob[0] = 'M';
    blob[4] = 9u;
    assert(ms_cache_decode(blob, blob_len, et, sizeof(et), rx_buf, sizeof(rx_buf), &out_jlen) == MS_CACHE_ERR_VERSION);
    blob[4] = 1u;
    assert(ms_cache_decode(blob, blob_len - 1u, et, sizeof(et), rx_buf, sizeof(rx_buf), &out_jlen) == MS_CACHE_ERR_LENGTH);
    blob[blob_len - 1u] ^= 0x01u;
    assert(ms_cache_decode(blob, blob_len, et, sizeof(et), rx_buf, sizeof(rx_buf), &out_jlen) == MS_CACHE_ERR_CRC);

    puts("WAKE_CACHE_PASS");
    return 0;
}
"""

_LVGL_HARNESS_C = r"""
#include "ff_micro_surface.h"
#include "ff_ms_display.h"
#include "lvgl.h"

#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

static bool has_text(const char *needle)
{
    for (size_t i = 0u; i < g_lv_metrics.text_count; i++) {
        if (strstr(g_lv_metrics.texts[i], needle) != NULL) return true;
    }
    return false;
}

int main(int argc, char **argv)
{
    assert(argc == 2);
    const char *wire_json = argv[1];
    static ms_surface_t surf;
    assert(ms_parse_surface_json(wire_json, strlen(wire_json), &surf) == MS_PARSE_OK);

    const uint8_t raw_px[16] = { 0 };
    assert(ms_lvgl_i1_bitmap_ptr(raw_px) == raw_px + MS_I1_PALETTE_BYTES);
    assert(MS_I1_PALETTE_BYTES == 8u);

    lv_obj_t *parent = lv_obj_create(NULL);
    ms_display_cfg_t cfg = { .width = 800u, .height = 480u };
    ms_lvgl_ui_t ui;

    stub_lvgl_reset();
    assert(ms_lvgl_render_surface(parent, &surf, true, &cfg, &ui));
    assert(has_text("STALE"));
    assert(has_text("Kitchen TODO"));

#ifndef CONFIG_MS_TARGET_LCD
    assert(g_lv_metrics.group_create_count == 1);
    assert(g_lv_metrics.group_add_count == 2);
    assert(g_lv_metrics.chart_create_count == 0);
    assert(ui.actionable_count == 2u);

    lv_indev_t *fake_indev = stub_lvgl_indev_create();
    assert(ms_lvgl_bind_rotary_indev(&ui, fake_indev));
    assert(g_lv_metrics.indev_bind_count == 1);

    ms_action_req_t req;
    assert(ms_lvgl_rotary_activate(&ui, &surf, "idem-1", &req));
    assert(req.verb == MS_VERB_DONE && req.has_param_bool && req.param_bool == true);
    ms_lvgl_rotary_step(&ui, 1);
    assert(ms_lvgl_rotary_activate(&ui, &surf, "idem-2", &req));
    assert(req.verb == MS_VERB_ACK);
    ms_lvgl_ui_destroy(&ui);
    assert(g_lv_metrics.group_delete_count == 1);

    /* Read-only surface must block rotary bindings and actions. */
    surf.ui_readonly = true;
    stub_lvgl_reset();
    assert(ms_lvgl_render_surface(parent, &surf, false, &cfg, &ui));
    assert(has_text("RO"));
    assert(g_lv_metrics.group_add_count == 0 && ui.actionable_count == 0u);
    assert(!ms_lvgl_rotary_activate(&ui, &surf, "idem-3", &req));
    ms_lvgl_ui_destroy(&ui);
#else
    assert(g_lv_metrics.group_create_count == 0);
    assert(g_lv_metrics.chart_create_count == 1);
    assert(g_lv_metrics.chart_point_count == 4);
    assert(g_lv_metrics.chart_min == 20 && g_lv_metrics.chart_max == 42);
    assert(g_lv_metrics.chart_points_pushed == 4u);
    assert(g_lv_metrics.chart_points[0] == 20 && g_lv_metrics.chart_points[3] == 42);
    ms_lvgl_ui_destroy(&ui);
#endif

    ms_lvgl_set_body_font(&lv_font_montserrat_20);
    assert(ms_lvgl_default_body_font() == &lv_font_montserrat_20);
    ms_lvgl_set_body_font(NULL);

    puts("LVGL_ADAPTER_PASS");
    return 0;
}
"""


def _wire_sample_json() -> str:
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
    return json.dumps(
        surface_document_to_wire_dict(doc, gen=3, etag=compute_visual_etag(doc)),
        separators=(",", ":"),
    )


@pytest.mark.unit
def test_wake_cache_and_lvgl_adapters_compile_zero_alloc_bounded_stack(tmp_path: Path) -> None:
    """UI-5/UI-6: compile all new C11 adapters under -Os/-O0 with -Wframe-larger-than=1024."""
    gcc = shutil.which("gcc")
    nm = shutil.which("nm")
    assert gcc is not None and nm is not None

    (tmp_path / "lvgl.h").write_text(_LVGL_STUB_H, encoding="utf-8")

    pure_c = ("ff_ms_wake.c", "ff_ms_cache.c")
    for opt in ("-Os", "-O0"):
        for c_name in pure_c:
            obj = tmp_path / f"{opt.lstrip('-')}_{c_name}.o"
            proc = subprocess.run(  # noqa: S603
                [
                    gcc,
                    "-std=c11",
                    opt,
                    "-Wall",
                    "-Wextra",
                    "-Wpedantic",
                    "-Wconversion",
                    "-Wshadow",
                    "-Wstrict-prototypes",
                    "-Werror",
                    "-Wframe-larger-than=1024",
                    f"-I{UI_INC}",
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
                assert f" {forbidden}\n" not in syms, f"{c_name} imports {forbidden}"

        for mode_tag, extra_defs in (
            ("eink", ["-DFF_MS_HOST_LVGL_STUB=1"]),
            ("lcd", ["-DFF_MS_HOST_LVGL_STUB=1", "-DCONFIG_MS_TARGET_LCD=1"]),
        ):
            for c_name in ("ff_ms_lvgl.c", "ff_ms_font_latin_ext.c"):
                obj = tmp_path / f"{opt.lstrip('-')}_{mode_tag}_{c_name}.o"
                proc = subprocess.run(  # noqa: S603
                    [
                        gcc,
                        "-std=c11",
                        opt,
                        "-Wall",
                        "-Wextra",
                        "-Wpedantic",
                        "-Wconversion",
                        "-Wshadow",
                        "-Wstrict-prototypes",
                        "-Werror",
                        "-Wframe-larger-than=1024",
                        *extra_defs,
                        f"-I{tmp_path}",
                        f"-I{UI_INC}",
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


@pytest.mark.unit
def test_wake_cache_and_selftest_fault_isolation_asan_ubsan(tmp_path: Path) -> None:
    """UI-5/UI-6/UI-9: run wake controller, atomic cache, and self-test isolation under ASan/UBSan."""
    gcc = shutil.which("gcc")
    assert gcc is not None

    harness = tmp_path / "wake_cache_harness.c"
    harness.write_text(_WAKE_CACHE_HARNESS_C, encoding="utf-8")
    exe = tmp_path / "wake_cache_test"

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
            f"-I{UI_INC}",
            f"-I{UI_SRC}",
            str(UI_SRC / "ff_micro_surface_json.c"),
            str(UI_SRC / "ff_micro_surface.c"),
            str(UI_SRC / "ff_micro_surface_http.c"),
            str(UI_SRC / "ff_ms_cache.c"),
            str(UI_SRC / "ff_ms_wake.c"),
            str(harness),
            "-o",
            str(exe),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert comp.returncode == 0, comp.stdout + comp.stderr

    snap_file = tmp_path / "surface.snap"
    run = subprocess.run(  # noqa: S603
        [str(exe), _wire_sample_json(), str(snap_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "WAKE_CACHE_PASS" in run.stdout


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["eink", "lcd"])
def test_lvgl_eink_and_lcd_adapters_asan_ubsan(tmp_path: Path, mode: str) -> None:
    """UI-5: verify LVGL 9 e-ink (I1 + rotary) and LCD (lv_chart) adapters under ASan/UBSan."""
    gcc = shutil.which("gcc")
    assert gcc is not None

    (tmp_path / "lvgl.h").write_text(_LVGL_STUB_H, encoding="utf-8")
    stub_c = tmp_path / "lvgl_stub.c"
    stub_c.write_text(_LVGL_STUB_C, encoding="utf-8")
    harness = tmp_path / f"lvgl_harness_{mode}.c"
    harness.write_text(_LVGL_HARNESS_C, encoding="utf-8")
    exe = tmp_path / f"lvgl_test_{mode}"

    defs = ["-DFF_MS_HOST_LVGL_STUB=1"]
    if mode == "lcd":
        defs.append("-DCONFIG_MS_TARGET_LCD=1")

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
            *defs,
            f"-I{tmp_path}",
            f"-I{UI_INC}",
            f"-I{UI_SRC}",
            str(UI_SRC / "ff_micro_surface_json.c"),
            str(UI_SRC / "ff_micro_surface.c"),
            str(UI_SRC / "ff_ms_lvgl.c"),
            str(UI_SRC / "ff_ms_font_latin_ext.c"),
            str(stub_c),
            str(harness),
            "-o",
            str(exe),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert comp.returncode == 0, comp.stdout + comp.stderr

    run = subprocess.run(  # noqa: S603
        [str(exe), _wire_sample_json()],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "LVGL_ADAPTER_PASS" in run.stdout


@pytest.mark.unit
def test_surface_node_sleepy_lock_and_fault_isolation_invariants() -> None:
    """UI-5/UI-9: verify surface_node locks sleepy class immediately and isolates UI faults."""
    main_c = (SURFACE_NODE_DIR / "main" / "main.c").read_text(encoding="utf-8")
    panel_c = (SURFACE_NODE_DIR / "main" / "panel_stub.c").read_text(encoding="utf-8")
    ws_c = (SURFACE_NODE_DIR / "main" / "panel_waveshare_397.c").read_text(encoding="utf-8")

    app_main = main_c[main_c.index("void app_main(void)") :]
    assert app_main.index("fleetforge_start();") < app_main.index(
        "ff_set_power_class(FF_POWER_SLEEPY, CONFIG_MS_FIXED_WAKE_S);"
    )
    assert app_main.index(
        "ff_set_power_class(FF_POWER_SLEEPY, CONFIG_MS_FIXED_WAKE_S);"
    ) < app_main.index("ff_is_connected()")

    assert "RTC_DATA_ATTR static ms_rtc_state_t s_rtc_state;" in main_c
    assert "ESP_ERR_INVALID_STATE" in main_c
    assert "ff_selftest_report(" in main_c
    assert "ms_ui_guard_enter(" in main_c and "ms_ui_guard_leave(" in main_c
    for forbidden in ("ESP_ERROR_CHECK", "abort("):
        assert forbidden not in main_c
        assert forbidden not in panel_c
        assert forbidden not in ws_c
    # Full-frame 800x480 I1 buffer (48,008 B) must be allocated lazily on epd_init and freed
    # on power_down so classic ESP32 dram0_0_seg does not overflow (escape_cause: env_parity).
    assert "s_lvgl_buf[" not in panel_c
    assert "heap_caps_aligned_calloc(" in panel_c
    assert "heap_caps_free(s_lvgl_buf)" in panel_c
    assert "s_lvgl_buf[" not in ws_c
    assert "heap_caps_aligned_calloc(" in ws_c
    assert "MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT" in ws_c
    assert "DMA_ATTR uint8_t s_spi_dma_buf[" in ws_c
    assert "heap_caps_free(s_lvgl_buf)" in ws_c
    assert "GPIO_PULLUP_DISABLE" in ws_c
    assert "esp_deep_sleep_start();" in ws_c
    assert "esp_sleep_enable_ext1_wakeup_io(" in ws_c
    assert "esp_sleep_enable_timer_wakeup(" in ws_c
    assert "0x10u" not in ws_c  # never write AXP2101 shutdown register 0x10

    assert (SURFACE_NODE_DIR / "partitions.csv").read_bytes() == (
        REPO_ROOT / "agent" / "partitions.csv"
    ).read_bytes()


@pytest.mark.unit
def test_8mb_profile_partition_geometry_and_sdkconfig_posture() -> None:
    """UI-6: verify 8 MB partition geometry, MAX_PROFILE_SLOT_SIZE bound, and zero eFuse burns."""
    part_csv = PROFILES_DIR / "partitions-8m-ui.csv"
    rows = _rows(part_csv)
    assert "ab-8m-ui-v1" not in BUILTIN_LAYOUTS

    by_name = {row[0]: row for row in rows}
    assert set(by_name) == {"nvs", "otadata", "phy_init", "ff_cfg", "ota_0", "ota_1", "storage"}
    assert by_name["ff_cfg"][1:5] == ("data", "0x40", 0x12000, 0x1000)
    assert by_name["storage"][1:3] == ("data", "littlefs")

    ota_0, ota_1 = by_name["ota_0"], by_name["ota_1"]
    assert ota_0[3] % 0x10000 == 0 and ota_1[3] % 0x10000 == 0
    assert ota_0[4] == ota_1[4] <= MAX_PROFILE_SLOT_SIZE
    assert ota_1[3] == ota_0[3] + ota_0[4]

    sorted_rows = sorted(rows, key=lambda r: r[3])
    for earlier, later in itertools.pairwise(sorted_rows):
        assert earlier[3] + earlier[4] <= later[3]
    last = sorted_rows[-1]
    assert last[3] + last[4] <= 8 * 1024 * 1024

    assert _csv_fingerprint(part_csv) == _EXPECTED_8M_SHA256

    required_common = {
        "CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y",
        "CONFIG_MBEDTLS_CERTIFICATE_BUNDLE=y",
        "CONFIG_MBEDTLS_HAVE_TIME_DATE=y",
        "CONFIG_MBEDTLS_DYNAMIC_BUFFER=y",
        "CONFIG_MBEDTLS_DYNAMIC_FREE_CONFIG_DATA=y",
        "CONFIG_MBEDTLS_DYNAMIC_FREE_CA_CERT=y",
        "CONFIG_LV_MEM_SIZE=65536",
    }
    forbidden_prefixes = (
        "CONFIG_BOOTLOADER_APP_ANTI_ROLLBACK",
        "CONFIG_SECURE_BOOT",
        "CONFIG_SECURE_FLASH_ENC_ENABLED",
    )
    for cfg_path in (
        PROFILES_DIR / "sdkconfig.eink-4m",
        PROFILES_DIR / "sdkconfig.eink-8m-offline",
        PROFILES_DIR / "sdkconfig.lcd-8m",
        PROFILES_DIR / "sdkconfig.waveshare-397-bench",
        SURFACE_NODE_DIR / "sdkconfig.defaults",
    ):
        lines = {
            line.strip()
            for line in cfg_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        assert required_common <= lines, f"{cfg_path.name} missing required options"
        for line in lines:
            if line.startswith(forbidden_prefixes):
                assert not line.endswith("=y"), f"{cfg_path.name} enables eFuse option {line}"
            assert not re.match(r"CONFIG_LV_MEM_SIZE_KILOBYTES=", line)

    ws_lines = {
        line.strip()
        for line in (PROFILES_DIR / "sdkconfig.waveshare-397-bench")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    # Escape analysis (env_parity): ESP32-S3R8 bench builds with CONFIG_LV_MEM_SIZE=65536
    # need Octal PSRAM enabled so the lazy 48,008 B I1 framebuffer does not OOM internal DRAM.
    assert {
        "CONFIG_SPIRAM=y",
        "CONFIG_SPIRAM_MODE_OCT=y",
        "CONFIG_SPIRAM_USE_MALLOC=y",
        "CONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL=16384",
        "CONFIG_SPIRAM_TRY_ALLOCATE_WIFI_LWIP=n",
    } <= ws_lines
