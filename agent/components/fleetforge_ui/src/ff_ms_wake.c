#include "ff_ms_wake.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

typedef struct {
    ms_http_transport_fn inner;
    void *inner_ctx;
    size_t last_body_len;
} wake_transport_capture_t;

static int wake_transport_wrap(void *ctx, const ms_http_request_t *req, ms_http_response_t *resp)
{
    wake_transport_capture_t *cap = (wake_transport_capture_t *)ctx;
    int rc = cap->inner(cap->inner_ctx, req, resp);
    if (rc == 0 && !resp->body_truncated) {
        cap->last_body_len = resp->body_len;
    } else {
        cap->last_body_len = 0u;
    }
    return rc;
}

static uint32_t rtc_compute_crc(const ms_rtc_state_t *rtc)
{
    uint8_t buf[MS_ETAG_MAX + 24u];
    size_t pos = 0u;
    memcpy(buf + pos, &rtc->magic, sizeof(rtc->magic));
    pos += sizeof(rtc->magic);
    memcpy(buf + pos, rtc->etag, sizeof(rtc->etag));
    pos += sizeof(rtc->etag);
    memcpy(buf + pos, &rtc->last_gen, sizeof(rtc->last_gen));
    pos += sizeof(rtc->last_gen);
    uint8_t stale_b = rtc->was_stale ? 1u : 0u;
    buf[pos++] = stale_b;
    memcpy(buf + pos, &rtc->wake_count, sizeof(rtc->wake_count));
    pos += sizeof(rtc->wake_count);
    memcpy(buf + pos, &rtc->consecutive_failures, sizeof(rtc->consecutive_failures));
    pos += sizeof(rtc->consecutive_failures);
    return ms_crc32(buf, pos);
}

bool ms_rtc_state_load(ms_rtc_state_t *rtc)
{
    if (rtc == NULL) return false;
    if (rtc->magic == MS_RTC_MAGIC && memchr(rtc->etag, '\0', sizeof(rtc->etag)) != NULL &&
        rtc->crc32 == rtc_compute_crc(rtc)) {
        return true;
    }
    memset(rtc, 0, sizeof(*rtc));
    rtc->magic = MS_RTC_MAGIC;
    rtc->crc32 = rtc_compute_crc(rtc);
    return false;
}

void ms_rtc_state_commit(ms_rtc_state_t *rtc)
{
    if (rtc == NULL) return;
    rtc->magic = MS_RTC_MAGIC;
    rtc->crc32 = rtc_compute_crc(rtc);
}

static ms_wake_outcome_t drive_panel_render(const ms_panel_port_t *panel,
                                            const ms_surface_t *surface,
                                            bool stale,
                                            ms_wake_result_t *res)
{
    if (panel->init(panel->ctx) != 0) {
        return MS_WAKE_OUTCOME_PANEL_INIT_FAULT;
    }
    res->panel_initialized = true;
    int rrc = panel->render(panel->ctx, surface, stale);
    panel->power_down(panel->ctx);
    if (rrc != 0) {
        return MS_WAKE_OUTCOME_RENDER_FAULT;
    }
    res->rendered = true;
    return stale ? MS_WAKE_OUTCOME_STALE_HOLD : MS_WAKE_OUTCOME_RENDERED;
}

static ms_wake_outcome_t handle_304(const ms_panel_port_t *panel,
                                    const ms_cache_port_t *cache,
                                    ms_rtc_state_t *rtc,
                                    ms_wake_reason_t reason,
                                    bool force_full_refresh,
                                    char *rx_buf, size_t rx_cap,
                                    ms_surface_t *work_surface,
                                    ms_wake_result_t *res,
                                    bool *out_need_refetch)
{
    *out_need_refetch = false;
    if (reason == MS_WAKE_EXT1_BUTTON && force_full_refresh) {
        if (cache != NULL && cache->load != NULL) {
            char snap_etag[MS_ETAG_MAX] = {0};
            size_t json_len = 0u;
            if (cache->load(cache->ctx, snap_etag, sizeof(snap_etag), rx_buf, rx_cap, &json_len) &&
                ms_parse_surface_json(rx_buf, json_len, work_surface) == MS_PARSE_OK) {
                res->gen = work_surface->gen;
                ms_wake_outcome_t out = drive_panel_render(panel, work_surface, false, res);
                if (out == MS_WAKE_OUTCOME_RENDERED) {
                    rtc->was_stale = false;
                    rtc->consecutive_failures = 0u;
                } else {
                    rtc->consecutive_failures++;
                }
                ms_rtc_state_commit(rtc);
                return out;
            }
        }
        *out_need_refetch = true;
        return MS_WAKE_OUTCOME_NOOP_304;
    }
    rtc->consecutive_failures = 0u;
    ms_rtc_state_commit(rtc);
    return MS_WAKE_OUTCOME_NOOP_304;
}

static ms_wake_outcome_t handle_offline_fallback(const ms_panel_port_t *panel,
                                                 const ms_cache_port_t *cache,
                                                 ms_rtc_state_t *rtc,
                                                 bool force_full_refresh,
                                                 char *rx_buf, size_t rx_cap,
                                                 ms_surface_t *work_surface,
                                                 ms_wake_result_t *res)
{
    rtc->consecutive_failures++;
    res->stale = true;
    bool loaded = false;
    if (cache != NULL && cache->load != NULL) {
        char snap_etag[MS_ETAG_MAX] = {0};
        size_t json_len = 0u;
        if (cache->load(cache->ctx, snap_etag, sizeof(snap_etag), rx_buf, rx_cap, &json_len) &&
            ms_parse_surface_json(rx_buf, json_len, work_surface) == MS_PARSE_OK) {
            loaded = true;
            res->gen = work_surface->gen;
        }
    }
    if (loaded && (!rtc->was_stale || force_full_refresh)) {
        ms_wake_outcome_t out = drive_panel_render(panel, work_surface, true, res);
        if (out != MS_WAKE_OUTCOME_STALE_HOLD) {
            ms_rtc_state_commit(rtc);
            return out;
        }
    }
    rtc->was_stale = true;
    ms_rtc_state_commit(rtc);
    return MS_WAKE_OUTCOME_STALE_HOLD;
}

ms_wake_outcome_t ms_wake_cycle(const ms_http_client_t *client,
                                const ms_panel_port_t *panel,
                                const ms_cache_port_t *cache,
                                ms_rtc_state_t *rtc,
                                ms_wake_reason_t reason,
                                bool force_full_refresh,
                                char *rx_buf, size_t rx_cap,
                                const ms_surface_t *prev_surface,
                                ms_surface_t *work_surface,
                                ms_wake_result_t *out_result)
{
    ms_wake_result_t local_res;
    memset(&local_res, 0, sizeof(local_res));
    if (client == NULL || client->transport == NULL || panel == NULL ||
        panel->init == NULL || panel->render == NULL || panel->power_down == NULL ||
        rtc == NULL || rx_buf == NULL || rx_cap == 0u || work_surface == NULL) {
        local_res.outcome = MS_WAKE_OUTCOME_PAYLOAD_ERROR;
        local_res.http_status = MS_HTTP_ERR_ARG;
        if (out_result != NULL) *out_result = local_res;
        return local_res.outcome;
    }

    (void)ms_rtc_state_load(rtc);
    rtc->wake_count++;

    char req_etag[MS_ETAG_MAX];
    memcpy(req_etag, rtc->etag, sizeof(req_etag));
    if (reason == MS_WAKE_EXT1_BUTTON && cache == NULL && force_full_refresh) {
        req_etag[0] = '\0';
    }

    wake_transport_capture_t cap = {
        .inner = client->transport,
        .inner_ctx = client->transport_ctx,
        .last_body_len = 0u,
    };
    ms_http_client_t wrapped = *client;
    wrapped.transport = wake_transport_wrap;
    wrapped.transport_ctx = &cap;

    bool visual_changed = false;
    ms_parse_status_t pst = MS_PARSE_OK;
    ms_http_status_t hst = ms_client_fetch(&wrapped, req_etag, sizeof(req_etag),
                                           rx_buf, rx_cap, prev_surface, work_surface,
                                           &visual_changed, &pst);
    local_res.http_status = hst;
    local_res.parse_status = pst;

    bool handled_304 = false;
    if (hst == MS_HTTP_NOT_MODIFIED) {
        bool need_refetch = false;
        local_res.outcome = handle_304(panel, cache, rtc, reason, force_full_refresh,
                                       rx_buf, rx_cap, work_surface, &local_res, &need_refetch);
        if (need_refetch) {
            req_etag[0] = '\0';
            cap.last_body_len = 0u;
            visual_changed = false;
            pst = MS_PARSE_OK;
            hst = ms_client_fetch(&wrapped, req_etag, sizeof(req_etag),
                                  rx_buf, rx_cap, prev_surface, work_surface,
                                  &visual_changed, &pst);
            local_res.http_status = hst;
            local_res.parse_status = pst;
            if (hst == MS_HTTP_NOT_MODIFIED) {
                rtc->consecutive_failures = 0u;
                ms_rtc_state_commit(rtc);
                local_res.outcome = MS_WAKE_OUTCOME_NOOP_304;
                handled_304 = true;
            }
        } else {
            handled_304 = true;
        }
    }
    if (handled_304) {
        /* Outcome and RTC state already finalized in handle_304. */
    } else if (hst == MS_HTTP_OK) {
        local_res.gen = work_surface->gen;
        bool need_render = visual_changed || force_full_refresh || (reason == MS_WAKE_EXT1_BUTTON);
        if (!need_render && reason == MS_WAKE_TIMER) {
            if (cache != NULL && cache->save != NULL && cap.last_body_len > 0u) {
                (void)cache->save(cache->ctx, req_etag, rx_buf, cap.last_body_len);
            }
            memcpy(rtc->etag, req_etag, sizeof(rtc->etag));
            rtc->last_gen = work_surface->gen;
            rtc->was_stale = false;
            rtc->consecutive_failures = 0u;
            ms_rtc_state_commit(rtc);
            local_res.outcome = MS_WAKE_OUTCOME_NOOP_VISUAL;
        } else {
            local_res.outcome = drive_panel_render(panel, work_surface, false, &local_res);
            if (local_res.outcome == MS_WAKE_OUTCOME_RENDERED) {
                if (cache != NULL && cache->save != NULL && cap.last_body_len > 0u) {
                    (void)cache->save(cache->ctx, req_etag, rx_buf, cap.last_body_len);
                }
                memcpy(rtc->etag, req_etag, sizeof(rtc->etag));
                rtc->last_gen = work_surface->gen;
                rtc->was_stale = false;
                rtc->consecutive_failures = 0u;
            } else {
                rtc->consecutive_failures++;
            }
            ms_rtc_state_commit(rtc);
        }
    } else if (hst == MS_HTTP_ERR_PARSE || hst == MS_HTTP_ERR_TOO_LARGE) {
        rtc->consecutive_failures++;
        ms_rtc_state_commit(rtc);
        local_res.outcome = MS_WAKE_OUTCOME_PAYLOAD_ERROR;
    } else {
        local_res.outcome = handle_offline_fallback(panel, cache, rtc, force_full_refresh,
                                                    rx_buf, rx_cap, work_surface, &local_res);
    }

    if (out_result != NULL) *out_result = local_res;
    return local_res.outcome;
}

uint32_t ms_sleepy_schedule_s(int local_hour, uint32_t daytime_s, uint32_t quiet_s,
                              int quiet_start_hour, int quiet_end_hour)
{
    uint32_t day_clamped = daytime_s < 60u ? 60u : (daytime_s > 86400u ? 86400u : daytime_s);
    uint32_t quiet_clamped = quiet_s < 60u ? 60u : (quiet_s > 86400u ? 86400u : quiet_s);
    if (local_hour < 0 || local_hour > 23 || quiet_start_hour < 0 || quiet_start_hour > 23 ||
        quiet_end_hour < 0 || quiet_end_hour > 23) {
        return day_clamped;
    }
    bool in_quiet = false;
    if (quiet_start_hour == quiet_end_hour) {
        in_quiet = false;
    } else if (quiet_start_hour < quiet_end_hour) {
        in_quiet = (local_hour >= quiet_start_hour && local_hour < quiet_end_hour);
    } else {
        in_quiet = (local_hour >= quiet_start_hour || local_hour < quiet_end_hour);
    }
    return in_quiet ? quiet_clamped : day_clamped;
}

int ms_boot_lock_power_class(ms_power_lock_fn lock_fn, void *ctx, uint32_t wake_s)
{
    if (lock_fn == NULL || wake_s == 0u || wake_s > 86400u) return -1;
    return lock_fn(ctx, wake_s);
}

void ms_ui_guard_enter(ms_ui_guard_t *guard)
{
    if (guard != NULL) guard->busy = true;
}

void ms_ui_guard_leave(ms_ui_guard_t *guard)
{
    if (guard != NULL) guard->busy = false;
}

bool ms_ui_guard_is_safe(const ms_ui_guard_t *guard)
{
    return guard == NULL || !guard->busy;
}

ms_verdict_action_t ms_selftest_verdict_ex(const ms_wake_result_t *res,
                                           bool pending_verify,
                                           ms_selftest_policy_t policy,
                                           bool *out_ok,
                                           const char **out_reason)
{
    if (out_ok != NULL) *out_ok = false;
    if (out_reason != NULL) *out_reason = NULL;
    if (res == NULL) {
        if (out_reason != NULL) *out_reason = "ui_missing_result";
        return MS_VERDICT_FAIL;
    }

    switch (res->outcome) {
    case MS_WAKE_OUTCOME_PANEL_INIT_FAULT:
        if (out_reason != NULL) *out_reason = "ui_panel_init_fault";
        return MS_VERDICT_FAIL;
    case MS_WAKE_OUTCOME_RENDER_FAULT:
        if (out_reason != NULL) *out_reason = "ui_render_fault";
        return MS_VERDICT_FAIL;
    case MS_WAKE_OUTCOME_PAYLOAD_ERROR:
        if (pending_verify && policy == MS_SELFTEST_POLICY_REQUIRE_FRESH) {
            if (out_reason != NULL) *out_reason = "ui_payload_error";
            return MS_VERDICT_DEFER;
        }
        if (out_ok != NULL) *out_ok = true;
        return MS_VERDICT_PASS;
    case MS_WAKE_OUTCOME_STALE_HOLD:
        if (pending_verify && policy == MS_SELFTEST_POLICY_REQUIRE_FRESH) {
            if (out_reason != NULL) *out_reason = "ui_stale_hold";
            return MS_VERDICT_DEFER;
        }
        if (out_ok != NULL) *out_ok = true;
        return MS_VERDICT_PASS;
    case MS_WAKE_OUTCOME_NOOP_304:
    case MS_WAKE_OUTCOME_NOOP_VISUAL:
    case MS_WAKE_OUTCOME_RENDERED:
    default:
        if (out_ok != NULL) *out_ok = true;
        return MS_VERDICT_PASS;
    }
}

bool ms_selftest_verdict(const ms_wake_result_t *res,
                         bool pending_verify,
                         bool *out_ok,
                         const char **out_reason)
{
    (void)ms_selftest_verdict_ex(res, pending_verify, MS_SELFTEST_POLICY_ALLOW_DEGRADED,
                                 out_ok, out_reason);
    return out_ok != NULL ? *out_ok : false;
}
