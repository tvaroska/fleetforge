/*
 * ff_cfg — read the flash-time configuration blob. See ff_cfg.h for the format and
 * agent/tools/ff_cfg.py for the encoder this mirrors.
 *
 * Two naming rules that look arbitrary and are not:
 *
 *  - The Wi-Fi keys are `ssid` and `psk`, NEVER `wifi_ssid` / `wifi_password`.
 *    tests/test_agent_partitions.py::test_agent_holds_no_credential greps every file under
 *    agent/ for those spellings next to a quoted value, because that is exactly what a
 *    credential baked into firmware looks like. The tripwire is deliberately blunt (its
 *    character class spans newlines), so a JSON key name in a C string is enough to trip
 *    it. Renaming the keys to match it is free; relaxing the tripwire is not.
 *  - Unknown keys are IGNORED, never rejected. That is what makes the format additive in
 *    the same way spec/device-protocol.md -> Evolution rules makes the wire format
 *    additive: a newer flasher may write a key this agent has never heard of, and the
 *    board must still boot. It is the one property that cannot be added later, because
 *    the fielded agent is the one doing the ignoring.
 *
 * `nets` (R2b-fw-1) is the second additive key, after `wake_s`: the known-networks list,
 * spec/device-protocol.md -> Known networks. The top-level `ssid`/`psk` stay network 1, so
 * an old blob is a list of one and reads exactly as before. Its two failure modes are
 * deliberately asymmetric. A MALFORMED `nets` (not an array, an entry that is not an
 * object, a missing/empty/non-string `ssid`, a non-string `psk`, an over-length value) is
 * a bad config and the board idles, like any other bad key. A TOO-LONG `nets` is not: the
 * first FF_CFG_MAX_NETS are kept, the rest are counted and logged, and the board boots —
 * a future flasher that raises the cap must not brick this agent.
 */

#include "ff_cfg.h"
#include "ff_cfg_internal.h"

#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#include "cJSON.h"
#include "esp_crc.h"
#include "esp_log.h"
#include "esp_partition.h"

static const char *TAG = "ff-cfg";

/* Optional local-CA PEM trust anchor (`ca`, S-4). Static rather than embedded in ff_cfg_t
 * so stack-allocated ff_cfg_t instances stay under -Wframe-larger-than=1024. */
static char s_ca_pem[FF_CFG_MAX_CA_PEM];
static char s_thread_dataset[FF_CFG_MAX_THREAD_DATASET];
static char s_api_base[FF_CFG_MAX_URI];

static esp_err_t copy_string(const cJSON *root, const char *key, char *dest, size_t cap,
                             bool required);

static esp_err_t parse_thread_dataset(const cJSON *root)
{
    s_thread_dataset[0] = '\0';
    esp_err_t err =
        copy_string(root, "thread_dataset", s_thread_dataset, sizeof(s_thread_dataset), false);
    if (err != ESP_OK) {
        s_thread_dataset[0] = '\0';
        return err;
    }
    if (s_thread_dataset[0] == '\0') {
        return ESP_OK;
    }
    size_t len = strlen(s_thread_dataset);
    if (len > 508U || (len % 2U) != 0U) {
        ESP_LOGE(TAG, "config key 'thread_dataset' must be even-length hex <= 508 chars");
        s_thread_dataset[0] = '\0';
        return ESP_ERR_INVALID_ARG;
    }
    for (size_t i = 0; i < len; i++) {
        char c = s_thread_dataset[i];
        bool ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
        if (!ok) {
            ESP_LOGE(TAG, "config key 'thread_dataset' must contain hex characters only");
            s_thread_dataset[0] = '\0';
            return ESP_ERR_INVALID_ARG;
        }
    }
    return ESP_OK;
}

static esp_err_t parse_ca(const cJSON *root)
{
    static const char k_begin[] = "-----BEGIN CERTIFICATE-----";
    static const char k_end[] = "-----END CERTIFICATE-----";
    s_ca_pem[0] = '\0';
    esp_err_t err = copy_string(root, "ca", s_ca_pem, sizeof(s_ca_pem), false);
    if (err != ESP_OK) {
        s_ca_pem[0] = '\0';
        return err;
    }
    if (s_ca_pem[0] == '\0') {
        return ESP_OK;
    }
    for (size_t i = 0; s_ca_pem[i] != '\0'; i++) {
        unsigned char ch = (unsigned char)s_ca_pem[i];
        if (ch > 0x7eU || (ch < 0x20U && ch != '\n' && ch != '\r')) {
            ESP_LOGE(TAG, "config key 'ca' must be printable ASCII PEM");
            s_ca_pem[0] = '\0';
            return ESP_ERR_INVALID_ARG;
        }
    }
    const char *p = s_ca_pem;
    while (*p == ' ' || *p == '\r' || *p == '\n') {
        p++;
    }
    const char *begin = strstr(p, k_begin);
    const char *end = strstr(p, k_end);
    bool valid = strstr(s_ca_pem, "PRIVATE KEY") == NULL && begin == p && end != NULL &&
                 end > begin && strstr(begin + sizeof(k_begin) - 1U, k_begin) == NULL;
    if (valid) {
        const char *tail = end + sizeof(k_end) - 1U;
        while (*tail == ' ' || *tail == '\r' || *tail == '\n') {
            tail++;
        }
        valid = (*tail == '\0');
    }
    if (!valid) {
        ESP_LOGE(TAG, "config key 'ca' must be a single PEM certificate (never a private key)");
        s_ca_pem[0] = '\0';
        return ESP_ERR_INVALID_ARG;
    }
    return ESP_OK;
}

/* Little-endian, packed, byte-for-byte the header agent/tools/ff_cfg.py writes. The
 * static assert is the third leg of the contract (python struct / this struct / the
 * FF_CFG_HEADER_SIZE constant the tests retype). */
typedef struct __attribute__((packed)) {
    char magic[4];
    uint16_t version;
    uint16_t reserved;
    uint32_t payload_len;
    uint32_t crc32;
} ff_cfg_header_t;

_Static_assert(sizeof(ff_cfg_header_t) == FF_CFG_HEADER_SIZE, "ff_cfg header must be 16 bytes");
_Static_assert(FF_CFG_MAX_PAYLOAD == FF_CFG_PARTITION_SIZE - FF_CFG_HEADER_SIZE,
               "ff_cfg payload capacity must be the partition minus the header");

/* Copy a JSON string field into a fixed buffer, or fail. A truncated URL is worse than a
 * missing one: it produces a connection attempt to somewhere that is not the server. */
static esp_err_t copy_string(const cJSON *root, const char *key, char *dest, size_t cap,
                             bool required)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(root, key);
    if (item == NULL || cJSON_IsNull(item)) {
        if (required) {
            ESP_LOGE(TAG, "config has no '%s' — the agent has no compiled-in default for it", key);
            return ESP_ERR_INVALID_ARG;
        }
        dest[0] = '\0';
        return ESP_OK;
    }
    if (!cJSON_IsString(item)) {
        ESP_LOGE(TAG, "config key '%s' is not a string", key);
        return ESP_ERR_INVALID_ARG;
    }
    const char *value = item->valuestring;
    size_t length = strlen(value);
    if (length >= cap) {
        ESP_LOGE(TAG, "config key '%s' is %u bytes, over the %u-byte field", key,
                 (unsigned)length, (unsigned)(cap - 1));
        return ESP_ERR_INVALID_SIZE;
    }
    memcpy(dest, value, length + 1);
    return ESP_OK;
}

/* An integer field, or `fallback` when it is absent. A present-but-wrong type is an error
 * rather than a silent fallback, so a flasher bug surfaces on the first board. */
static esp_err_t copy_int(const cJSON *root, const char *key, int *dest, int fallback)
{
    const cJSON *item = cJSON_GetObjectItemCaseSensitive(root, key);
    if (item == NULL || cJSON_IsNull(item)) {
        *dest = fallback;
        return ESP_OK;
    }
    if (!cJSON_IsNumber(item)) {
        ESP_LOGE(TAG, "config key '%s' is not a number", key);
        return ESP_ERR_INVALID_ARG;
    }
    *dest = item->valueint;
    return ESP_OK;
}

/* `nets`: networks 2..N, in priority order (spec/device-protocol.md -> Known networks).
 * Called after the top-level ssid/psk have filled nets[0]. Never logs a value: copy_string
 * names only the key and a length, and the extra line names only the index. */
static esp_err_t parse_nets(const cJSON *root, ff_cfg_t *out)
{
    const cJSON *nets = cJSON_GetObjectItemCaseSensitive(root, "nets");
    if (nets == NULL || cJSON_IsNull(nets)) {
        return ESP_OK;
    }
    if (!cJSON_IsArray(nets)) {
        ESP_LOGE(TAG, "config key 'nets' is not an array");
        return ESP_ERR_INVALID_ARG;
    }

    int index = 0;
    const cJSON *entry = NULL;
    cJSON_ArrayForEach(entry, nets)
    {
        if (out->net_count >= FF_CFG_MAX_NETS) {
            /* Counted, not validated: past capacity this agent will never use the entry,
             * and a newer flasher's longer list must still boot. */
            out->nets_dropped++;
            index++;
            continue;
        }
        ff_cfg_net_t *net = &out->nets[out->net_count];
        esp_err_t err = ESP_OK;
        if (!cJSON_IsObject(entry)) {
            ESP_LOGE(TAG, "config nets[%d] is not an object", index);
            err = ESP_ERR_INVALID_ARG;
        } else if ((err = copy_string(entry, "ssid", net->ssid, sizeof(net->ssid), true)) !=
                   ESP_OK) {
            /* copy_string has said which way the ssid is wrong. */
        } else if (net->ssid[0] == '\0') {
            ESP_LOGE(TAG, "config nets[%d] has an empty 'ssid'", index);
            err = ESP_ERR_INVALID_ARG;
        } else {
            /* Absent, null or "" all mean an open network. */
            err = copy_string(entry, "psk", net->psk, sizeof(net->psk), false);
        }
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "config nets[%d] is malformed — the board idles until it is re-flashed",
                     index);
            return err;
        }
        out->net_count++;
        index++;
    }

    if (out->nets_dropped > 0) {
        ESP_LOGW(TAG, "config lists %d networks; this agent keeps the first %d and ignores the "
                      "rest",
                 out->net_count + out->nets_dropped, FF_CFG_MAX_NETS);
    }
    if (out->nets[0].ssid[0] == '\0' && out->net_count > 0) {
        /* Not malformed by the spec's list, so not an idle: the list is built from `nets`
         * alone. Writers refuse this shape (agent/tools/ff_cfg.py::validate). */
        ESP_LOGW(TAG, "config has 'nets' but no top-level 'ssid': agents older than 0.4.6 "
                      "cannot join any network with this config");
    }
    return ESP_OK;
}

static esp_err_t parse_payload(const char *payload, size_t length, ff_cfg_t *out)
{
    s_ca_pem[0] = '\0';
    s_thread_dataset[0] = '\0';
    cJSON *root = cJSON_ParseWithLength(payload, length);
    if (root == NULL) {
        ESP_LOGE(TAG, "config payload is not JSON");
        return ESP_ERR_INVALID_ARG;
    }
    esp_err_t err = ESP_OK;
    if (!cJSON_IsObject(root)) {
        ESP_LOGE(TAG, "config payload is JSON but not an object");
        err = ESP_ERR_INVALID_ARG;
        goto done;
    }

    memset(out, 0, sizeof(*out));

    /* api_base and mqtt_uri are the two the board cannot invent. */
    if ((err = copy_string(root, "api_base", out->api_base, sizeof(out->api_base), true)) != ESP_OK)
        goto done;
    if ((err = copy_string(root, "mqtt_uri", out->mqtt_uri, sizeof(out->mqtt_uri), true)) != ESP_OK)
        goto done;
    if ((err = copy_string(root, "token", out->token, sizeof(out->token), false)) != ESP_OK)
        goto done;
    /* Network 1 is the top level. Its passphrase is parsed (and length-checked) even with
     * no ssid, so an old blob is rejected or accepted exactly as before. */
    if ((err = copy_string(root, "ssid", out->nets[0].ssid, sizeof(out->nets[0].ssid), false)) !=
        ESP_OK)
        goto done;
    if ((err = copy_string(root, "psk", out->nets[0].psk, sizeof(out->nets[0].psk), false)) !=
        ESP_OK)
        goto done;
    out->net_count = out->nets[0].ssid[0] != '\0' ? 1 : 0;
    if ((err = parse_nets(root, out)) != ESP_OK)
        goto done;
    if ((err = copy_string(root, "power", out->power, sizeof(out->power), false)) != ESP_OK)
        goto done;

    /* `ntp` is the one field where "absent" and "empty" differ: absent means "use the
     * default pool", empty means "the operator turned SNTP off deliberately" — which is
     * the lever that proves spec/device-protocol.md -> Clock, SNTP before TLS. */
    const cJSON *ntp = cJSON_GetObjectItemCaseSensitive(root, "ntp");
    if (ntp == NULL || cJSON_IsNull(ntp)) {
        strncpy(out->ntp, FF_CFG_DEFAULT_NTP, sizeof(out->ntp) - 1);
    } else if ((err = copy_string(root, "ntp", out->ntp, sizeof(out->ntp), false)) != ESP_OK) {
        goto done;
    }

    if (out->power[0] == '\0') {
        strncpy(out->power, FF_CFG_DEFAULT_POWER, sizeof(out->power) - 1);
    }

    if ((err = copy_int(root, "hb_s", &out->hb_s, FF_CFG_DEFAULT_HB_S)) != ESP_OK)
        goto done;
    if ((err = copy_int(root, "wake_s", &out->wake_s, 0)) != ESP_OK)
        goto done;
    if (out->hb_s <= 0 || out->hb_s > 86400) {
        ESP_LOGE(TAG, "config hb_s must be in 1..86400, not %d", out->hb_s);
        err = ESP_ERR_INVALID_ARG;
        goto done;
    }

    /* Default wifi: the fleet this ships for is Wi-Fi, and `ethernet` only exists because
     * the QEMU harness has an OpenCores NIC (ff_net_openeth.c). */
    char link[16];
    if ((err = copy_string(root, "link", link, sizeof(link), false)) != ESP_OK)
        goto done;
    if (link[0] == '\0' || strcmp(link, "wifi") == 0) {
        out->link = FF_LINK_WIFI;
    } else if (strcmp(link, "ethernet") == 0) {
        out->link = FF_LINK_ETHERNET;
    } else if (strcmp(link, "thread") == 0) {
        out->link = FF_LINK_THREAD;
    } else {
        ESP_LOGE(TAG, "config link '%s' is not wifi, ethernet, or thread", link);
        err = ESP_ERR_INVALID_ARG;
        goto done;
    }

    if ((err = parse_ca(root)) != ESP_OK)
        goto done;
    if ((err = parse_thread_dataset(root)) != ESP_OK)
        goto done;
    out->ca_pem = s_ca_pem[0] != '\0' ? s_ca_pem : NULL;
    out->thread_dataset = s_thread_dataset[0] != '\0' ? s_thread_dataset : NULL;
    snprintf(s_api_base, sizeof(s_api_base), "%s", out->api_base);

done:
    if (err != ESP_OK) {
        s_ca_pem[0] = '\0';
        s_thread_dataset[0] = '\0';
        s_api_base[0] = '\0';
    }
    cJSON_Delete(root);
    return err;
}

esp_err_t ff_cfg_load(ff_cfg_t *out)
{
    if (out == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    s_ca_pem[0] = '\0';
    s_thread_dataset[0] = '\0';
    s_api_base[0] = '\0';

    const esp_partition_t *part = esp_partition_find_first(
        ESP_PARTITION_TYPE_DATA, (esp_partition_subtype_t)FF_CFG_PARTITION_SUBTYPE,
        FF_CFG_PARTITION_LABEL);
    if (part == NULL) {
        ESP_LOGE(TAG, "no '%s' partition: this board carries a superseded partition layout "
                      "and cannot be configured (no OTA can add one)",
                 FF_CFG_PARTITION_LABEL);
        return ESP_ERR_NOT_FOUND;
    }
    if (part->size < FF_CFG_PARTITION_SIZE) {
        ESP_LOGE(TAG, "'%s' is %" PRIu32 " bytes, smaller than the %d-byte blob format",
                 FF_CFG_PARTITION_LABEL, part->size, FF_CFG_PARTITION_SIZE);
        return ESP_ERR_INVALID_SIZE;
    }

    ff_cfg_header_t header;
    esp_err_t err = esp_partition_read(part, 0, &header, sizeof(header));
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "cannot read '%s': %s", FF_CFG_PARTITION_LABEL, esp_err_to_name(err));
        return err;
    }

    if (memcmp(header.magic, FF_CFG_MAGIC, sizeof(header.magic)) != 0) {
        const uint8_t erased[4] = {0xFF, 0xFF, 0xFF, 0xFF};
        if (memcmp(header.magic, erased, sizeof(erased)) == 0) {
            ESP_LOGE(TAG, "%s is erased: this board has never been configured. Flash a config "
                          "blob at 0x%" PRIx32 " (agent/tools/ff_cfg.py, or the R0-fe-3 flasher).",
                     FF_CFG_PARTITION_LABEL, part->address);
            return ESP_ERR_NOT_SUPPORTED;
        }
        ESP_LOGE(TAG, "%s has no %s magic (got %02x %02x %02x %02x)", FF_CFG_PARTITION_LABEL,
                 FF_CFG_MAGIC, (uint8_t)header.magic[0], (uint8_t)header.magic[1],
                 (uint8_t)header.magic[2], (uint8_t)header.magic[3]);
        return ESP_ERR_INVALID_ARG;
    }
    if (header.version != FF_CFG_VERSION) {
        ESP_LOGE(TAG, "%s is version %u, this agent reads version %d — the flasher and the "
                      "firmware are from different releases",
                 FF_CFG_PARTITION_LABEL, header.version, FF_CFG_VERSION);
        return ESP_ERR_INVALID_VERSION;
    }
    if (header.reserved != 0) {
        ESP_LOGE(TAG, "%s reserved field is %u, not 0", FF_CFG_PARTITION_LABEL, header.reserved);
        return ESP_ERR_INVALID_ARG;
    }
    if (header.payload_len == 0 || header.payload_len > FF_CFG_MAX_PAYLOAD) {
        ESP_LOGE(TAG, "%s payload_len %" PRIu32 " is outside 1…%d", FF_CFG_PARTITION_LABEL,
                 header.payload_len, FF_CFG_MAX_PAYLOAD);
        return ESP_ERR_INVALID_SIZE;
    }

    /* One heap buffer, freed before the network comes up: the payload is ~200 bytes but
     * the format allows 4080, and 4 KB of stack in app_main is not free. */
    char *payload = malloc(header.payload_len + 1);
    if (payload == NULL) {
        return ESP_ERR_NO_MEM;
    }
    err = esp_partition_read(part, FF_CFG_HEADER_SIZE, payload, header.payload_len);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "cannot read the %s payload: %s", FF_CFG_PARTITION_LABEL,
                 esp_err_to_name(err));
        free(payload);
        return err;
    }
    payload[header.payload_len] = '\0';

    /* Byte-for-byte zlib.crc32 (the encoder's CRC): esp_rom_crc32_le already applies the
     * standard pre- and post-inversion internally, so a SEED OF ZERO — not ~0 — is what
     * matches `zlib.crc32(payload)`. Getting that backwards mismatches on every correctly
     * written blob and reads as "the flasher is broken". */
    uint32_t crc = esp_crc32_le(0, (const uint8_t *)payload, header.payload_len);
    if (crc != header.crc32) {
        ESP_LOGE(TAG, "%s: crc32 mismatch (header 0x%08" PRIx32 ", payload 0x%08" PRIx32 ") — "
                      "the blob was written partially or has been corrupted in flash",
                 FF_CFG_PARTITION_LABEL, header.crc32, crc);
        free(payload);
        return ESP_ERR_INVALID_CRC;
    }

    err = parse_payload(payload, header.payload_len, out);
    free(payload);
    if (err != ESP_OK) {
        return err;
    }

    ESP_LOGI(TAG, "ff_cfg v%d loaded (crc ok), %" PRIu32 " byte payload from 0x%" PRIx32,
             FF_CFG_VERSION, header.payload_len, part->address);
    return ESP_OK;
}

const char *ff_cfg_link_name(ff_link_t link)
{
    /* The exact strings spec/device-protocol.md prints for `link_type` in up/announce. */
    if (link == FF_LINK_ETHERNET) {
        return "ethernet";
    }
    if (link == FF_LINK_THREAD) {
        return "thread";
    }
    return "wifi";
}

void ff_cfg_log(const ff_cfg_t *cfg)
{
    ESP_LOGI(TAG, "  api_base  %s", cfg->api_base);
    ESP_LOGI(TAG, "  mqtt_uri  %s", cfg->mqtt_uri);
    ESP_LOGI(TAG, "  link      %s%s%s", ff_cfg_link_name(cfg->link),
             cfg->link == FF_LINK_WIFI ? ", ssid " : "",
             cfg->link == FF_LINK_WIFI ? cfg->nets[0].ssid : "");
    /* Only when there is a list, so an old single-network blob logs exactly what it did.
     * SSIDs only: a passphrase, nested or not, is never printed. */
    if (cfg->net_count > 1 && cfg->link == FF_LINK_WIFI) {
        char names[FF_CFG_MAX_NETS * (FF_CFG_MAX_SSID + 2)];
        size_t used = 0;
        names[0] = '\0';
        for (int i = 0; i < cfg->net_count; i++) {
            int n = snprintf(names + used, sizeof(names) - used, "%s%s", i > 0 ? ", " : "",
                             cfg->nets[i].ssid);
            if (n < 0 || (size_t)n >= sizeof(names) - used) {
                break;
            }
            used += (size_t)n;
        }
        ESP_LOGI(TAG, "  networks  %d known: %s", cfg->net_count, names);
    } else if (cfg->net_count > 1) {
        /* The QEMU proof that the parser ran: openeth never uses the list. */
        ESP_LOGI(TAG, "  networks  %d in ff_cfg, unused (link is ethernet)", cfg->net_count);
    }
    ESP_LOGI(TAG, "  ntp       %s", cfg->ntp[0] ? cfg->ntp : "(disabled)");
    ESP_LOGI(TAG, "  hb_s      %d", cfg->hb_s);
    ESP_LOGI(TAG, "  power     %s (wake_s %d)", cfg->power, cfg->wake_s);
    if (s_ca_pem[0] != '\0') {
        ESP_LOGI(TAG, "  ca        custom (%u bytes)", (unsigned)strlen(s_ca_pem));
    }
    if (s_thread_dataset[0] != '\0') {
        ESP_LOGI(TAG, "  thread    dataset %u hex chars (never printed)",
                 (unsigned)strlen(s_thread_dataset));
    }
    /* Lengths only. A serial console is shoulder-surfable and often logged to a file. */
    ESP_LOGI(TAG, "  secrets   token %u chars, passphrase %u chars (never printed)",
             (unsigned)strlen(cfg->token), (unsigned)strlen(cfg->nets[0].psk));
}

const char *ff_cfg_ca_pem(void)
{
    return s_ca_pem[0] != '\0' ? s_ca_pem : NULL;
}

const char *ff_cfg_thread_dataset(void)
{
    return s_thread_dataset[0] != '\0' ? s_thread_dataset : NULL;
}

size_t ff_cfg_ca_pem_len(void)
{
    return s_ca_pem[0] != '\0' ? strlen(s_ca_pem) : 0U;
}

const char *ff_cfg_api_base(void)
{
    return s_api_base[0] != '\0' ? s_api_base : NULL;
}

static size_t origin_len(const char *url)
{
    if (url == NULL) {
        return 0U;
    }
    const char *sep = strstr(url, "://");
    if (sep == NULL || sep == url) {
        return 0U;
    }
    const char *auth = sep + 3;
    size_t auth_len = strcspn(auth, "/?#\\");
    if (auth_len == 0U) {
        return 0U;
    }
    return (size_t)(auth - url) + auth_len;
}

bool ff_cfg_same_origin(const char *url_a, const char *url_b)
{
    size_t len_a = origin_len(url_a);
    size_t len_b = origin_len(url_b);
    return len_a > 0U && len_a == len_b && strncasecmp(url_a, url_b, len_a) == 0;
}
