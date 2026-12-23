/* Sleepy wake controller, RTC ETag state, and UI-9 self-test fault isolation (UI-5, UI-9). */
#ifndef FF_MS_WAKE_H
#define FF_MS_WAKE_H

#include "ff_micro_surface.h"
#include "ff_micro_surface_http.h"
#include "ff_ms_cache.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define MS_RTC_MAGIC 0x4D535231u
#define MS_DAYTIME_WAKE_S 7200u
#define MS_QUIET_WAKE_S 14400u
#define MS_SELFTEST_REASON_MAX 63u

typedef enum {
    MS_WAKE_COLD = 0,
    MS_WAKE_TIMER = 1,
    MS_WAKE_EXT1_BUTTON = 2,
} ms_wake_reason_t;

typedef enum {
    MS_WAKE_OUTCOME_NOOP_304 = 0,
    MS_WAKE_OUTCOME_NOOP_VISUAL = 1,
    MS_WAKE_OUTCOME_RENDERED = 2,
    MS_WAKE_OUTCOME_STALE_HOLD = 3,
    MS_WAKE_OUTCOME_PAYLOAD_ERROR = 4,
    MS_WAKE_OUTCOME_PANEL_INIT_FAULT = 5,
    MS_WAKE_OUTCOME_RENDER_FAULT = 6,
} ms_wake_outcome_t;

/* Designed to reside in RTC_DATA_ATTR on ESP-IDF; CRC32-protected across cold boots. */
typedef struct {
    uint32_t magic;
    uint32_t crc32;
    char etag[MS_ETAG_MAX];
    int64_t last_gen;
    bool was_stale;
    uint32_t wake_count;
    uint32_t consecutive_failures;
} ms_rtc_state_t;

/* Display hardware Port: init energizes rail/panel, power_down cuts rail safely. */
typedef struct {
    int (*init)(void *ctx);
    int (*render)(void *ctx, const ms_surface_t *surface, bool stale);
    void (*power_down)(void *ctx);
    void *ctx;
} ms_panel_port_t;

typedef struct {
    ms_wake_outcome_t outcome;
    ms_http_status_t http_status;
    ms_parse_status_t parse_status;
    bool panel_initialized;
    bool rendered;
    bool stale;
    int64_t gen;
} ms_wake_result_t;

typedef struct {
    volatile bool busy;
} ms_ui_guard_t;

typedef enum {
    MS_SELFTEST_POLICY_ALLOW_DEGRADED = 0,
    MS_SELFTEST_POLICY_REQUIRE_FRESH = 1,
} ms_selftest_policy_t;

typedef enum {
    MS_VERDICT_PASS = 0,
    MS_VERDICT_FAIL = 1,
    MS_VERDICT_DEFER = 2,
} ms_verdict_action_t;

typedef int (*ms_power_lock_fn)(void *ctx, uint32_t wake_s);

bool ms_rtc_state_load(ms_rtc_state_t *rtc);
void ms_rtc_state_commit(ms_rtc_state_t *rtc);

ms_wake_outcome_t ms_wake_cycle(const ms_http_client_t *client,
                                const ms_panel_port_t *panel,
                                const ms_cache_port_t *cache,
                                ms_rtc_state_t *rtc,
                                ms_wake_reason_t reason,
                                bool force_full_refresh,
                                char *rx_buf, size_t rx_cap,
                                const ms_surface_t *prev_surface,
                                ms_surface_t *work_surface,
                                ms_wake_result_t *out_result);

uint32_t ms_sleepy_schedule_s(int local_hour, uint32_t daytime_s, uint32_t quiet_s,
                              int quiet_start_hour, int quiet_end_hour);

int ms_boot_lock_power_class(ms_power_lock_fn lock_fn, void *ctx, uint32_t wake_s);

void ms_ui_guard_enter(ms_ui_guard_t *guard);
void ms_ui_guard_leave(ms_ui_guard_t *guard);
bool ms_ui_guard_is_safe(const ms_ui_guard_t *guard);

ms_verdict_action_t ms_selftest_verdict_ex(const ms_wake_result_t *res,
                                           bool pending_verify,
                                           ms_selftest_policy_t policy,
                                           bool *out_ok,
                                           const char **out_reason);

bool ms_selftest_verdict(const ms_wake_result_t *res,
                         bool pending_verify,
                         bool *out_ok,
                         const char **out_reason);

#ifdef __cplusplus
}
#endif

#endif /* FF_MS_WAKE_H */
