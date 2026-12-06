/*
 * ff_identity — the eFuse MAC, and the payloads built from it.
 *
 * Three things worth knowing before editing this file:
 *
 * 1. **The id is never normalised, only formatted once.** `src/fleetforge/identity.py`'s
 *    rule is "never normalise, always reject": the server refuses anything that is not 12
 *    lowercase hex digits rather than lowercasing it, because `mqtt_username == device_id`
 *    and the ACL binds to the exact string. The agent's job is therefore to emit the
 *    canonical form at exactly one place — the `%02x` below — and nowhere else.
 * 2. **There is no device_id override in ff_cfg, on purpose.** `device_id` IS the eFuse MAC
 *    by contract. An override would be a footgun that eventually reaches real hardware and
 *    lets two boards claim one identity; to give an emulated board a distinct id, patch the
 *    eFuse image (agent/tools/qemu_image.py --efuse), not the firmware.
 * 3. **The enroll body is the announce payload with a token added.** Not a copy of it —
 *    the same cJSON object, extended. spec/device-protocol.md step 2 requires the flat
 *    shape `{token, …announce}`; api/schemas.py::EnrollRequest is the server reading the
 *    same sentence. A nested `{"token":…, "identity":{…}}` would be a fleet recall.
 */

#include "ff_identity_internal.h"

#include <inttypes.h>
#include <stdio.h>
#include <string.h>

#include "cJSON.h"
#include "esp_app_desc.h"
#include "esp_flash.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "ff_marker.h"
#include "ff_net_internal.h"
#include "ff_ota.h"
#include "ff_safe_mode_internal.h"
#include "ff_sec_internal.h"
#include "ff_sleep_internal.h"
#include "ff_store_internal.h"
#include "mbedtls/sha256.h"

static const char *TAG = "ff-id";

static char s_device_id[FF_DEVICE_ID_SIZE];
static bool s_mac_is_blank;

/* R2b-fw-2: the three board measurements of spec/device-protocol.md -> up/announce. The
 * first two are flash-time immutables, taken once in ff_identity_init() and cached. */
static uint32_t s_flash_chip_size;
static bool s_have_flash_chip_size;
static char s_partition_sha256[65];
static bool s_have_partition_sha256;
/* Loaded in ff_identity_init(), set by ff_identity_note_rollback_capable() from
 * ff_mqtt.c::classify_txn() — main task, before esp_mqtt_client_start(). The announce is
 * built in the mqtt task after that start, so the client start orders the write before
 * every read and no lock is needed. */
static bool s_rollback_capable;
/* R5-fw-2. Set by ff_identity_note_selftest() from ff_mqtt_run() — main task, before
 * esp_mqtt_client_start(); same threading argument as s_rollback_capable. */
static bool s_selftest_registered;
/* R5-fw-5. Set by ff_identity_note_safe_window() from ff_mqtt_run(); same threading argument. */
static bool s_safe_window_registered;

/* H5 / R7-cargo-1: registered companion cargo types (`capabilities`) and their current
 * versions (`sub_versions` in `up/announce`). */
#define FF_MAX_CARGO_TYPES 8
typedef struct {
    char type[32];
    char version[65];
} ff_cargo_slot_t;
static ff_cargo_slot_t s_cargo_slots[FF_MAX_CARGO_TYPES];
static size_t s_cargo_count;

/* S0-fw-6, spec/device-protocol.md -> up/announce `reset_reason`: why the chip last reset,
 * read once in ff_identity_init() (every boot path calls it: agent_main.c,
 * fleetforge_start.c, Fleetforge.cpp) and never again, so a reconnect inside one boot
 * repeats it. Same threading argument as s_rollback_capable. A string literal, never NULL. */
static const char *s_reset_reason = "unknown";

/* `esp_reset_reason_t` lowercased without the `ESP_RST_` prefix (IDF 5.5). Every name is
 * spelled out: a value this build does not know becomes `unknown`, never a number. */
static const char *reset_reason_name(esp_reset_reason_t reason)
{
    switch (reason) {
    case ESP_RST_POWERON:
        return "poweron";
    case ESP_RST_EXT:
        return "ext";
    case ESP_RST_SW:
        return "sw";
    case ESP_RST_PANIC:
        return "panic";
    case ESP_RST_INT_WDT:
        return "int_wdt";
    case ESP_RST_TASK_WDT:
        return "task_wdt";
    case ESP_RST_WDT:
        return "wdt";
    case ESP_RST_DEEPSLEEP:
        return "deepsleep";
    case ESP_RST_BROWNOUT:
        return "brownout";
    case ESP_RST_SDIO:
        return "sdio";
    case ESP_RST_USB:
        return "usb";
    case ESP_RST_JTAG:
        return "jtag";
    case ESP_RST_EFUSE:
        return "efuse";
    case ESP_RST_PWR_GLITCH:
        return "pwr_glitch";
    case ESP_RST_CPU_LOCKUP:
        return "cpu_lockup";
    case ESP_RST_UNKNOWN:
    default:
        return "unknown";
    }
}

const char *ff_identity_reset_reason_name(esp_reset_reason_t reason)
{
    return reset_reason_name(reason);
}

/* R3-fw-5: every partition layout this firmware knows, by its geometry fingerprint. All of
 * them, not just this build's own: a board says what map it carries. spec/device-protocol.md
 * -> Partition layouts, retyped; pinned equal to BUILTIN_LAYOUTS by
 * tests/test_layout_detection.py. A new layout is a new row here AND a spec row. */
typedef struct {
    const char *id;
    const char *sha256;
} ff_known_layout_t;

static const ff_known_layout_t FF_KNOWN_LAYOUTS[] = {
    {"ab-4m-v1", "1fa67e6bbd034e434d04e9d6f4f52bbe899361602cd498573eb3bde97d1559ed"},
    {"ab-4m-arduino-v1", "05528998ae17fb6a7a5741443f9a7a4720c766f370fefc30814cbc3e391c1fc4"},
};

/* The `partition_layout` this board announces (R3-fw-5): the known id whose fingerprint was
 * measured, FF_PARTITION_LAYOUT_UNKNOWN when none matches, and this build's own
 * FF_PARTITION_LAYOUT when the table could not be measured (fail-open, D3). Same threading
 * argument as s_rollback_capable: written once in ff_identity_init() on the main task before
 * esp_mqtt_client_start(), read by the announce in the mqtt task after it. */
static const char *s_partition_layout = FF_PARTITION_LAYOUT;
/* Set when the table has more than FF_PT_MAX_ENTRIES entries. No fingerprint is announced,
 * but that alone is proof the table is not a supported one (they have six rows), so it is
 * announced as unknown rather than as this build's id. */
static bool s_pt_too_many;

/* Where the partitions.csv for this build's layout lives, for the D4 error. */
#if defined(ARDUINO)
#define FF_LAYOUT_SOURCE "the library's examples/Basic/partitions.csv, beside the sketch"
#else
#define FF_LAYOUT_SOURCE "the library's examples/basic_idf/partitions.csv, in the ESP-IDF project"
#endif

/* 32 entries is twice what any table we know of carries (ab-4m-v1 has six). Static, so a
 * 384-byte array never lands on the main task's stack. */
#define FF_PT_MAX_ENTRIES 32

typedef struct {
    uint8_t type;
    uint8_t subtype;
    uint32_t address;
    uint32_t size;
} ff_pt_entry_t;

static ff_pt_entry_t s_pt_entries[FF_PT_MAX_ENTRIES];

/* `partition_table_sha256`, spec/device-protocol.md -> up/announce: sha256 over one line
 * per partition on the default flash chip, `type:subtype:offset:size\n` in DECIMAL, sorted
 * by offset. Geometry only — never the label, never the flags — so two tables that put the
 * same partitions in the same places hash alike whatever they are called. The worked value
 * for ab-4m-v1 is in the spec's *Partition layouts* table and is re-derived from
 * agent/partitions.csv by tests/test_agent_board_measurements.py. */
static bool partition_fingerprint(char out[65])
{
    size_t count = 0;
    esp_partition_iterator_t it =
        esp_partition_find(ESP_PARTITION_TYPE_ANY, ESP_PARTITION_SUBTYPE_ANY, NULL);
    while (it != NULL) {
        const esp_partition_t *p = esp_partition_get(it);
        /* External flash (esp_partition_register_external) is not part of the table the
         * bootloader reads. */
        if (p != NULL && p->flash_chip == esp_flash_default_chip) {
            if (count == FF_PT_MAX_ENTRIES) {
                esp_partition_iterator_release(it);
                s_pt_too_many = true;
                ESP_LOGW(TAG, "the partition table has more than %d entries; "
                              "partition_table_sha256 is announced as null",
                         FF_PT_MAX_ENTRIES);
                return false;
            }
            s_pt_entries[count].type = (uint8_t)p->type;
            s_pt_entries[count].subtype = (uint8_t)p->subtype;
            s_pt_entries[count].address = p->address;
            s_pt_entries[count].size = p->size;
            count++;
        }
        /* Frees the iterator when it returns NULL; only the early exit above releases. */
        it = esp_partition_next(it);
    }
    if (count == 0) {
        ESP_LOGW(TAG, "no partition found on the flash chip; partition_table_sha256 is "
                      "announced as null");
        return false;
    }

    /* The iterator yields table order; the spec hashes offset order. */
    for (size_t i = 1; i < count; i++) {
        ff_pt_entry_t key = s_pt_entries[i];
        size_t j = i;
        while (j > 0 && s_pt_entries[j - 1].address > key.address) {
            s_pt_entries[j] = s_pt_entries[j - 1];
            j--;
        }
        s_pt_entries[j] = key;
    }

    mbedtls_sha256_context ctx;
    mbedtls_sha256_init(&ctx);
    int rc = mbedtls_sha256_starts(&ctx, 0);
    for (size_t i = 0; rc == 0 && i < count; i++) {
        char line[40]; /* the longest possible line is 30 characters */
        int len = snprintf(line, sizeof line, "%u:%u:%" PRIu32 ":%" PRIu32 "\n",
                           (unsigned)s_pt_entries[i].type, (unsigned)s_pt_entries[i].subtype,
                           s_pt_entries[i].address, s_pt_entries[i].size);
        if (len < 0 || (size_t)len >= sizeof line) {
            rc = -1;
            break;
        }
        rc = mbedtls_sha256_update(&ctx, (const unsigned char *)line, (size_t)len);
    }
    uint8_t digest[32];
    if (rc == 0) {
        rc = mbedtls_sha256_finish(&ctx, digest);
    }
    mbedtls_sha256_free(&ctx);
    if (rc != 0) {
        ESP_LOGW(TAG, "cannot hash the partition table (%d); partition_table_sha256 is "
                      "announced as null",
                 rc);
        return false;
    }

    /* By hand, lowercase, as ff_store.c::token_fingerprint does: nothing to truncate. */
    static const char HEX[] = "0123456789abcdef";
    for (size_t i = 0; i < sizeof digest; i++) {
        out[i * 2] = HEX[digest[i] >> 4];
        out[i * 2 + 1] = HEX[digest[i] & 0x0f];
    }
    out[64] = '\0';
    return true;
}

/* R3-fw-5. The announced `partition_layout`, from the measured fingerprint (D1-D3). A table
 * that matches no known layout is `unknown`, never this build's id: that id with a wrong
 * fingerprint is exactly the silent case (library 0.4.7) this replaces. A table that could
 * not be measured keeps this build's id, and its fingerprint goes out as null so the server
 * fails open, unless it was too big to be any supported layout. */
static const char *detect_layout(void)
{
    if (s_pt_too_many) {
        return FF_PARTITION_LAYOUT_UNKNOWN;
    }
    if (!s_have_partition_sha256) {
        return FF_PARTITION_LAYOUT;
    }
    for (size_t i = 0; i < sizeof FF_KNOWN_LAYOUTS / sizeof FF_KNOWN_LAYOUTS[0]; i++) {
        if (strcmp(s_partition_sha256, FF_KNOWN_LAYOUTS[i].sha256) == 0) {
            return FF_KNOWN_LAYOUTS[i].id;
        }
    }
    return FF_PARTITION_LAYOUT_UNKNOWN;
}

/* One loud line, said once at boot, for the person at the serial console: what the board
 * carries, what this build expects, what the server will do, and the fix. No 12-character
 * hex run in it: frontend/src/diagnostics.ts reads the device id out of the last ff-id line
 * that way, and the full fingerprint is already in the `board:` line. */
static void log_unknown_layout(void)
{
    char slot[16];
    const esp_partition_t *running = esp_ota_get_running_partition();
    if (running != NULL) {
        snprintf(slot, sizeof(slot), "%" PRIu32, running->size);
    } else {
        strlcpy(slot, "unknown", sizeof(slot));
    }
    ESP_LOGE(TAG,
             "this board's partition table is not a layout this firmware knows: its OTA slot "
             "is %s bytes, and this build expects %s, whose two OTA slots are %d bytes each. "
             "It announces partition_layout \"unknown\" and the server refuses every update. "
             "Fix: build with the partitions.csv for %s (%s) and flash it once over USB; a "
             "partition table never changes over the air.",
             slot, FF_PARTITION_LAYOUT, FF_OTA_SLOT_SIZE, FF_PARTITION_LAYOUT, FF_LAYOUT_SOURCE);
}

/* The two flash-time measurements. Neither may come from the image header or the build
 * config: those are claims made by whoever built THIS image, and the point of the fields
 * is what the board itself is. So no fallback to esp_flash_get_size() (the header's
 * flash size) when the physical read fails: the field is left out instead. */
static void measure_board(void)
{
    uint32_t size = 0;
    esp_err_t err = esp_flash_get_physical_size(esp_flash_default_chip, &size);
    if (err == ESP_OK && size > 0) {
        s_flash_chip_size = size;
        s_have_flash_chip_size = true;
    } else {
        ESP_LOGW(TAG, "cannot read the physical flash size (%s); flash_chip_size is left out "
                      "of the announce",
                 err != ESP_OK ? esp_err_to_name(err) : "the chip reported 0 bytes");
    }

    s_have_partition_sha256 = partition_fingerprint(s_partition_sha256);
    s_partition_layout = detect_layout();
    if (strcmp(s_partition_layout, FF_PARTITION_LAYOUT_UNKNOWN) == 0) {
        log_unknown_layout();
    }
}

esp_err_t ff_identity_init(void)
{
    uint8_t mac[6] = {0};
    esp_err_t err = esp_read_mac(mac, ESP_MAC_EFUSE_FACTORY);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "cannot read the eFuse MAC: %s", esp_err_to_name(err));
        return err;
    }

    snprintf(s_device_id, sizeof(s_device_id), "%02x%02x%02x%02x%02x%02x", mac[0], mac[1], mac[2],
             mac[3], mac[4], mac[5]);

    /* QEMU's default eFuse image is almost all zero bytes, so an emulated board reads
     * 00:00:00:00:00:00 — a legal DEVICE_ID_RE value that enrolls perfectly well. Say so
     * out loud: on real silicon this can only mean blank eFuses, i.e. an unprogrammed or
     * counterfeit part, and every such board would collide on one identity. */
    s_mac_is_blank = (mac[0] | mac[1] | mac[2] | mac[3] | mac[4] | mac[5]) == 0;
    if (s_mac_is_blank) {
        ESP_LOGW(TAG, "eFuse MAC is all zeros — this is an emulator, never a board. Every "
                      "such device claims device_id %s and they would collide in the fleet.",
                 s_device_id);
    }

    /* R3-fw-6: which library this image was built with, from the library marker. It passes
     * lib_version as a string, so the marker's address escapes (see ff_marker.c), and it
     * goes BEFORE the device_id line: frontend/src/diagnostics.ts reads the device id out
     * of the last ff-id line, and this one has no 12-character hex run. */
    ESP_LOGI(TAG, "image: fleetforge library %s, lib_marker %u", ff_lib_marker.lib_version,
             (unsigned)ff_lib_marker.format);
    /* S0-fw-6: before the device_id line too, for the same reason (no hex run). */
    s_reset_reason = reset_reason_name(esp_reset_reason());
    ESP_LOGI(TAG, "reset_reason %s (announced)", s_reset_reason);
    /* R5-fw-6: only when held, and before the device_id line for the same reason (no hex run).
     * Every boot path runs ff_safe_mode_check() first, right after the confirm timer. */
    if (ff_safe_mode_active()) {
        ESP_LOGI(TAG, "safe_mode true (announced)");
    }
    ESP_LOGI(TAG, "device_id %s", s_device_id);

    /* R2b-fw-2. After the MAC, and never fatal: an unknown measurement is announced as
     * unknown, while a failed init parks the board. */
    measure_board();
    s_rollback_capable = ff_store_load_rollback_capable();

    char chip[16];
    if (s_have_flash_chip_size) {
        snprintf(chip, sizeof(chip), "%" PRIu32, s_flash_chip_size);
    } else {
        strlcpy(chip, "unknown", sizeof(chip));
    }
    ESP_LOGI(TAG, "board: flash chip %s bytes (physical), partition table sha256 %s, "
                  "layout %s, rollback_capable %s",
             chip, s_have_partition_sha256 ? s_partition_sha256 : "unknown", s_partition_layout,
             s_rollback_capable ? "true" : "unknown");
    return ESP_OK;
}

void ff_identity_note_rollback_capable(void)
{
    if (s_rollback_capable) {
        return; /* already measured and stored: no NVS write on every OTA boot */
    }
    /* True for this boot whatever the save does: the observation is real. A failed save is
     * logged by ff_store and retried at the next PENDING_VERIFY boot. */
    s_rollback_capable = true;
    const bool stored = ff_store_save_rollback_capable() == ESP_OK;
    ESP_LOGW(TAG, "rollback_capable: true — this OTA-written image booted in pending_verify, "
                  "so this board's bootloader rolls back (%s)",
             stored ? "stored" : "NOT stored; announced for this boot only");
}

void ff_identity_note_selftest(bool registered)
{
    s_selftest_registered = registered;
}

void ff_identity_note_safe_window(bool registered)
{
    s_safe_window_registered = registered;
}

esp_err_t ff_identity_note_cargo_type(const char *type)
{
    if (type == NULL || type[0] == '\0' || strlen(type) >= sizeof(s_cargo_slots[0].type)) {
        return ESP_ERR_INVALID_ARG;
    }
    for (size_t i = 0; i < s_cargo_count; i++) {
        if (strcmp(s_cargo_slots[i].type, type) == 0) {
            return ESP_OK;
        }
    }
    if (s_cargo_count >= FF_MAX_CARGO_TYPES) {
        return ESP_ERR_NO_MEM;
    }
    strlcpy(s_cargo_slots[s_cargo_count].type, type, sizeof(s_cargo_slots[0].type));
    s_cargo_slots[s_cargo_count].version[0] = '\0';
    s_cargo_count++;
    return ESP_OK;
}

esp_err_t ff_identity_set_sub_version(const char *type, const char *version)
{
    if (type == NULL || type[0] == '\0' || version == NULL || version[0] == '\0') {
        return ESP_ERR_INVALID_ARG;
    }
    if (strlen(type) >= sizeof(s_cargo_slots[0].type) ||
        strlen(version) >= sizeof(s_cargo_slots[0].version)) {
        return ESP_ERR_INVALID_ARG;
    }
    esp_err_t err = ff_identity_note_cargo_type(type);
    if (err != ESP_OK) {
        return err;
    }
    for (size_t i = 0; i < s_cargo_count; i++) {
        if (strcmp(s_cargo_slots[i].type, type) == 0) {
            strlcpy(s_cargo_slots[i].version, version, sizeof(s_cargo_slots[0].version));
            return ESP_OK;
        }
    }
    return ESP_ERR_NOT_FOUND;
}

const char *ff_device_id(void)
{
    return s_device_id;
}

bool ff_identity_mac_is_blank(void)
{
    return s_mac_is_blank;
}

/* The running slot's real size, which is what an OTA actually has to fit into. Reported
 * instead of the compiled-in FF_OTA_SLOT_SIZE so the number the server performs its
 * capability check against comes from the flashed partition table, not from a constant
 * that could disagree with it. They are asserted equal here rather than assumed. */
static uint32_t running_slot_size(void)
{
    const esp_partition_t *running = esp_ota_get_running_partition();
    if (running == NULL) {
        return FF_OTA_SLOT_SIZE;
    }
    if (running->size != FF_OTA_SLOT_SIZE) {
        ESP_LOGW(TAG, "the running slot is %" PRIu32 " bytes but this build's layout %s has "
                      "%d-byte slots",
                 running->size, FF_PARTITION_LAYOUT, FF_OTA_SLOT_SIZE);
    }
    return running->size;
}

/* Reported in up/hb as `boot_ok`: "the confirm path has run, or there was none to run".
 * True unless the running slot's otadata state is ESP_OTA_IMG_PENDING_VERIFY, i.e. the
 * bootloader is still waiting for this image to confirm itself (ff_mqtt.c).
 *   - Serially flashed (UNDEFINED / VALID): true; no confirm window exists.
 *   - OTA boot before the announce PUBACK: false. After confirm_this_image() marked it
 *     valid: true. Confirm timer fired and the board is rolling back: still false.
 *   - An image the bootloader never armed (ESP_OTA_IMG_NEW, TXN_BOOTED_NEW): true. Nothing
 *     can roll it back, so there is nothing to wait on; reporting false would be a
 *     permanent false alarm on a working board OTA'd onto a rollback-less bootloader.
 * Read fresh on EVERY heartbeat, never cached like reset_reason: a cached value would say
 * false for the whole life of an OTA boot that confirmed. Timing (R4-fw-1): the heartbeat
 * task starts in on_connected() and first publishes hb_s after that connect, so a healthy
 * OTA boot has normally confirmed by its first hb and reads true; an image stuck in its
 * confirm window reads false until it rolls back. */
static bool boot_ok(void)
{
    const esp_partition_t *running = esp_ota_get_running_partition();
    esp_ota_img_states_t state = ESP_OTA_IMG_UNDEFINED;
    if (running == NULL || esp_ota_get_state_partition(running, &state) != ESP_OK) {
        return true;
    }
    return state != ESP_OTA_IMG_PENDING_VERIFY;
}

#if defined(ARDUINO)
/* R3-fw-3: see ff_identity_set_app_versions() in ff_identity_internal.h. Written once in
 * begin() before the fleetforge task exists, read only from that task and the tasks it
 * starts, so task creation orders the write before every read and no lock is needed. */
#define FF_APP_VERSION_SIZE 32
static char s_fw_version[FF_APP_VERSION_SIZE];
static char s_agent_version[FF_APP_VERSION_SIZE];

static bool app_version_valid(const char *version)
{
    if (version == NULL) {
        return false;
    }
    size_t len = 0;
    for (; version[len] != '\0'; len++) {
        if (len == FF_APP_VERSION_SIZE - 1 || version[len] < 0x20 || version[len] > 0x7e) {
            return false;
        }
    }
    return len > 0;
}

esp_err_t ff_identity_set_app_versions(const char *fw_version, const char *agent_version)
{
    if (!app_version_valid(fw_version) || !app_version_valid(agent_version)) {
        return ESP_ERR_INVALID_ARG;
    }
    strlcpy(s_fw_version, fw_version, sizeof(s_fw_version));
    strlcpy(s_agent_version, agent_version, sizeof(s_agent_version));
    return ESP_OK;
}
#endif

/* R1-fw-2. The one place a version becomes a thing this board says about itself. The
 * descriptor belongs to the image that is EXECUTING: after an OTA it is the new slot's,
 * after a bootloader rollback it is the old slot's again. See ff_identity.h for why no
 * other source is allowed. */
const char *ff_identity_fw_version(void)
{
#if defined(ARDUINO)
    if (s_fw_version[0] != '\0') {
        return s_fw_version;
    }
#endif
    return esp_app_get_description()->version;
}

/* One announce object, keys in the order spec/device-protocol.md prints them. There is no
 * `ts` field, here or anywhere: "the server timestamps by its own receipt time". */
static cJSON *announce_object(const ff_cfg_t *cfg)
{
    const esp_app_desc_t *app = esp_app_get_description();
    cJSON *root = cJSON_CreateObject();
    if (root == NULL) {
        return NULL;
    }

    cJSON_AddNumberToObject(root, "proto", FF_PROTO_VERSION);
    cJSON_AddStringToObject(root, "device_id", s_device_id);
    /* CONFIG_IDF_TARGET is the same spelling the bundle manifest and the flasher use. */
    cJSON_AddStringToObject(root, "platform_type", CONFIG_IDF_TARGET);
    /* At R0 the agent IS the application, so the two versions are the same string. They
     * are separate fields because from R1 the agent is a component inside a user firmware
     * and only `fw_version` moves. */
    cJSON_AddStringToObject(root, "fw_version", ff_identity_fw_version());
#if defined(ARDUINO)
    /* R3-fw-3: in a library build `agent_version` is the library's version, handed in by
     * begin() (DECISIONS R3-spec-3's version note); the descriptor's is the core's. */
    cJSON_AddStringToObject(root, "agent_version",
                            s_agent_version[0] != '\0' ? s_agent_version : app->version);
#else
    (void)app;
    cJSON_AddStringToObject(root, "agent_version", ff_lib_marker.lib_version);
#endif
    cJSON_AddStringToObject(root, "link_type", ff_cfg_link_name(cfg->link));
    /* spec/device-protocol.md -> up/announce: which network this broker session runs over,
     * and how many the board will try. Both null on ethernet. Never a passphrase, never
     * the other networks' SSIDs. The SSID comes through the seam (ff_net.h), never from
     * the adapter: this file must not see a link-specific symbol. */
    const char *ssid = cfg->link == FF_LINK_WIFI ? ff_net_ssid() : NULL;
    if (ssid != NULL) {
        cJSON_AddStringToObject(root, "ssid", ssid);
    } else {
        cJSON_AddNullToObject(root, "ssid");
    }
    if (cfg->link == FF_LINK_WIFI) {
        cJSON_AddNumberToObject(root, "known_networks", ff_net_known_networks(cfg->net_count));
    } else {
        cJSON_AddNullToObject(root, "known_networks");
    }
    /* R5-fw-7: a power class the firmware declared (ff_sleep.h) replaces ff_cfg's, which no
     * update ever rewrites. Only once the session froze the declaration: the enroll body,
     * built by the same function before ff_mqtt_run(), keeps ff_cfg's, and the first announce
     * corrects it. */
    const char *power = cfg->power;
    int wake_s = cfg->wake_s;
    (void)ff_sleep_power_override(&power, &wake_s);
    cJSON_AddStringToObject(root, "power_class", power);
    if (wake_s > 0) {
        cJSON_AddNumberToObject(root, "expected_wake_interval_s", wake_s);
    } else {
        cJSON_AddNullToObject(root, "expected_wake_interval_s");
    }
    /* Reserved for V3's gateway hierarchy; a v1 board is always its own root. */
    cJSON_AddNullToObject(root, "parent_device_id");
    /* R3-fw-5: detected by fingerprint in ff_identity_init(), not this build's own id. */
    cJSON_AddStringToObject(root, "partition_layout", s_partition_layout);
    cJSON_AddNumberToObject(root, "ota_slot_size", running_slot_size());
    /* R2b-fw-2: the three board measurements, in spec order, measured on this board and
     * never taken from the build. `flash_chip_size` is OMITTED when unreadable ("a device
     * that cannot read it omits the field"); the other two go out as explicit null, as
     * `ssid` does. cJSON prints 4194304 as an integer, which the server requires. */
    if (s_have_flash_chip_size) {
        cJSON_AddNumberToObject(root, "flash_chip_size", s_flash_chip_size);
    }
    if (s_have_partition_sha256) {
        cJSON_AddStringToObject(root, "partition_table_sha256", s_partition_sha256);
    } else {
        cJSON_AddNullToObject(root, "partition_table_sha256");
    }
    /* `true` or null, never `false`, until R2b-test-5 (DECISIONS 2026-10-04 A3). */
    if (s_rollback_capable) {
        cJSON_AddTrueToObject(root, "rollback_capable");
    } else {
        cJSON_AddNullToObject(root, "rollback_capable");
    }
    /* `["ota"]` since R1-fw-1: this agent downloads through the signed URL, writes the
     * inactive slot, verifies the digest and reboots into it (ff_ota.c). The list is a
     * claim about what the board can be asked to DO, so it stays as short as the truth —
     * it was empty at R0 for exactly the same reason. R5-fw-4 (R5-spec-1 D9): `apply`,
     * `cancel`, `rollback` and `reboot` are now true of every image of this agent (ff_mqtt.c
     * carries them out and answers on up/ack), so they are unconditional. `selftest` and
     * `safe_window` follow, each only when this image registered one (R5-fw-2, R5-fw-5).
     *
     * It is also load-bearing server-side: `POST /v1/devices/{id}/deploy` answers 409 to a
     * device whose `capabilities` does not contain `ota`, so an agent that performs OTA
     * but does not announce it is a fleet that cannot be deployed to, with no error
     * anywhere near the cause. */
    cJSON *capabilities = cJSON_CreateArray();
    cJSON_AddItemToArray(capabilities, cJSON_CreateString("ota"));
    cJSON_AddItemToArray(capabilities, cJSON_CreateString("apply"));
    cJSON_AddItemToArray(capabilities, cJSON_CreateString("cancel"));
    cJSON_AddItemToArray(capabilities, cJSON_CreateString("rollback"));
    cJSON_AddItemToArray(capabilities, cJSON_CreateString("reboot"));
    /* R5-fw-2 (R5-spec-1 D9): `selftest` only when this image registered one. Same rule as
     * `ota`, a claim about what the board does: a server reads it as "an update of this
     * firmware confirms only after its self-test passes", which ff_mqtt.c's hold makes true.
     * The stock agent registers none and announces no `selftest`. */
    if (s_selftest_registered) {
        cJSON_AddItemToArray(capabilities, cJSON_CreateString("selftest"));
    }
    /* R5-fw-5 (R5-spec-1 D9): `safe_window` only when this image registered a rule. A server
     * reads it as "this board's reboots wait for its own safe moment, and may be answered
     * `deferred`", which ff_mqtt.c and ff_ota.c make true. The stock agent has none. */
    if (s_safe_window_registered) {
        cJSON_AddItemToArray(capabilities, cJSON_CreateString("safe_window"));
    }
    if (ff_ota_requires_signature()) {
        cJSON_AddItemToArray(capabilities, cJSON_CreateString("sig"));
    }
    for (size_t i = 0; i < s_cargo_count; i++) {
        cJSON_AddItemToArray(capabilities, cJSON_CreateString(s_cargo_slots[i].type));
    }
    cJSON_AddItemToObject(root, "capabilities", capabilities);
    /* S0-fw-6: after `capabilities`, before `lib_marker`, as the spec prints it. */
    cJSON_AddStringToObject(root, "reset_reason", s_reset_reason);
    /* R5-fw-6, R5-spec-1 D13: `safe_mode` true while held after three crash resets within 60 s;
     * absent otherwise, never false (the server treats absent and false alike). Not in the
     * spec's example, so after `reset_reason` and before `lib_marker`, which stays last. */
    if (ff_safe_mode_active()) {
        cJSON_AddTrueToObject(root, "safe_mode");
    }
    const uint32_t sec_rev = ff_sec_rev();
    if (sec_rev > 0) {
        cJSON_AddNumberToObject(root, "secrets_rev", sec_rev);
    }
    cJSON *sub_versions = NULL;
    for (size_t i = 0; i < s_cargo_count; i++) {
        if (s_cargo_slots[i].version[0] != '\0') {
            if (sub_versions == NULL) {
                sub_versions = cJSON_CreateObject();
            }
            if (sub_versions != NULL) {
                cJSON_AddStringToObject(sub_versions, s_cargo_slots[i].type,
                                        s_cargo_slots[i].version);
            }
        }
    }
    if (sub_versions != NULL) {
        cJSON_AddItemToObject(root, "sub_versions", sub_versions);
    }
    /* R3-fw-6, spec/device-protocol.md -> up/announce `lib_marker`: the `format` of the
     * library marker in the RUNNING image, the last key. This read from another TU is what
     * keeps the marker linked (ff_marker.c): nothing force-keeps it. */
    cJSON_AddNumberToObject(root, "lib_marker", ff_lib_marker.format);
    return root;
}

char *ff_identity_announce_json(const ff_cfg_t *cfg)
{
    cJSON *root = announce_object(cfg);
    if (root == NULL) {
        return NULL;
    }
    char *json = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    return json;
}

char *ff_identity_enroll_body(const ff_cfg_t *cfg)
{
    cJSON *root = announce_object(cfg);
    if (root == NULL) {
        return NULL;
    }
    /* Prepended, so the body reads `{"token":…, "proto":1, …}` exactly as the spec prints
     * it. Order carries no meaning to a JSON parser; it carries a lot to a human diffing
     * a capture against the spec. */
    cJSON_AddItemToObject(root, "token", cJSON_CreateString(cfg->token));
    char *json = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    return json;
}

static bool append_raw(char *out, size_t cap, size_t *pos, const char *text)
{
    const size_t len = strlen(text);
    if (len >= cap - *pos) {
        return false;
    }
    memcpy(out + *pos, text, len + 1);
    *pos += len;
    return true;
}

static bool append_key(char *out, size_t cap, size_t *pos, bool first, const char *key)
{
    int n = snprintf(out + *pos, cap - *pos, "%s\"%s\":", first ? "{" : ",", key);
    if (n < 0 || (size_t)n >= cap - *pos) {
        return false;
    }
    *pos += (size_t)n;
    return true;
}

static bool append_str_field(char *out, size_t cap, size_t *pos, bool first, const char *key,
                             const char *val)
{
    if (!append_key(out, cap, pos, first, key) || !append_raw(out, cap, pos, "\"")) {
        return false;
    }
    for (const unsigned char *p = (const unsigned char *)(val != NULL ? val : ""); *p != '\0';
         p++) {
        char esc[8];
        const char *rep = NULL;
        switch (*p) {
        case '"':
            rep = "\\\"";
            break;
        case '\\':
            rep = "\\\\";
            break;
        case '\b':
            rep = "\\b";
            break;
        case '\f':
            rep = "\\f";
            break;
        case '\n':
            rep = "\\n";
            break;
        case '\r':
            rep = "\\r";
            break;
        case '\t':
            rep = "\\t";
            break;
        default:
            if (*p < 0x20U) {
                snprintf(esc, sizeof(esc), "\\u%04x", (unsigned)*p);
                rep = esc;
            } else {
                esc[0] = (char)*p;
                esc[1] = '\0';
                rep = esc;
            }
            break;
        }
        if (!append_raw(out, cap, pos, rep)) {
            return false;
        }
    }
    return append_raw(out, cap, pos, "\"");
}

static bool append_u32_field(char *out, size_t cap, size_t *pos, const char *key, uint32_t val)
{
    if (!append_key(out, cap, pos, false, key)) {
        return false;
    }
    int n = snprintf(out + *pos, cap - *pos, "%" PRIu32, val);
    if (n < 0 || (size_t)n >= cap - *pos) {
        return false;
    }
    *pos += (size_t)n;
    return true;
}

static bool append_rssi_field(char *out, size_t cap, size_t *pos, const char *key)
{
    if (!append_key(out, cap, pos, false, key)) {
        return false;
    }
    int rssi = 0;
    int n = ff_net_rssi(&rssi) ? snprintf(out + *pos, cap - *pos, "%d", rssi)
                               : snprintf(out + *pos, cap - *pos, "null");
    if (n < 0 || (size_t)n >= cap - *pos) {
        return false;
    }
    *pos += (size_t)n;
    return true;
}

static bool append_bool_field(char *out, size_t cap, size_t *pos, const char *key, bool val)
{
    if (!append_key(out, cap, pos, false, key)) {
        return false;
    }
    return append_raw(out, cap, pos, val ? "true" : "false");
}

/* M2 F-2 & F-3: format `up/hb` directly into caller storage with zero cJSON/heap churn,
 * reporting `largest_free_block` (`MALLOC_CAP_INTERNAL`) beside `min_free_heap`. */
int ff_identity_heartbeat_json(uint32_t uptime_s, char *out, size_t cap)
{
    if (out == NULL || cap == 0) {
        return -1;
    }
    size_t pos = 0;
    out[0] = '\0';
    if (!append_str_field(out, cap, &pos, true, "fw_version", ff_identity_fw_version()) ||
        !append_u32_field(out, cap, &pos, "uptime_s", uptime_s) ||
        !append_rssi_field(out, cap, &pos, "rssi") ||
        !append_u32_field(out, cap, &pos, "free_heap", esp_get_free_heap_size()) ||
        !append_u32_field(out, cap, &pos, "min_free_heap", esp_get_minimum_free_heap_size()) ||
        !append_u32_field(out, cap, &pos, "largest_free_block", (uint32_t)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT)) ||
        !append_bool_field(out, cap, &pos, "boot_ok", boot_ok()) ||
        !append_raw(out, cap, &pos, "}")) {
        out[0] = '\0';
        return -1;
    }
    return (int)pos;
}
