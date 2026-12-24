/*
 * ff_cfg, the component-private half — optional local-CA PEM trust anchor (`S-4`) and
 * URL origin comparison for mTLS client-certificate scoping (`S-3`).
 *
 * Kept out of include/ff_cfg.h so ff_cfg_t does not grow by 1 KB on caller stacks and
 * the public component header surface stays unchanged.
 */

#pragma once

#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Returns the NUL-terminated custom CA certificate PEM loaded from ff_cfg's optional
 * `ca` key, or NULL when absent (in which case callers use esp_crt_bundle_attach). */
const char *ff_cfg_ca_pem(void);

/* Returns the NUL-terminated OpenThread active operational dataset TLV hex string loaded
 * from ff_cfg's optional `thread_dataset` key (`V3-2`), or NULL when absent. */
const char *ff_cfg_thread_dataset(void);

/* Byte length of ff_cfg_ca_pem() excluding the trailing NUL, or 0 when absent. */
size_t ff_cfg_ca_pem_len(void);

/* Returns the NUL-terminated `api_base` loaded by the last successful ff_cfg_load(),
 * or NULL before load. Used to scope mTLS client certificates to the Fleetforge API origin. */
const char *ff_cfg_api_base(void);

/* True when url_a and url_b share the exact same `scheme://authority` (case-insensitive).
 * Used so an mTLS device client certificate is never offered across a redirect to a
 * third-party object store. */
bool ff_cfg_same_origin(const char *url_a, const char *url_b);

#ifdef __cplusplus
}
#endif
