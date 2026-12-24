# Thread (`802.15.4`) IPv6 Mesh & Border Router Runbook (`V3-2`)

How to run 100+ sleepy `ESP32-C6` and `ESP32-H2` nodes over an OpenThread `802.15.4` IPv6 mesh with native IPv6 MQTTS and airtime-capped `ffdelta-v1` OTA.

## 1. Topology

```text
  [Fleetforge Server] <--- HTTPS + MQTTS (uplink) ---> [UGV / Site Border Router]
                                                        ├── otbr-agent + 802.15.4 RCP (ESP32-H2 / nRF52840)
                                                        ├── NAT64 / DNS64 (for IPv4-only origins)
                                                        ├── edge_relay HTTP cache (IPv6 listener)
                                                        └── local Mosquitto (optional disconnected mode)
                                                                     │
                                                          802.15.4 Thread IPv6 Mesh
                                                     ┌───────────────┴───────────────┐
                                          [ESP32-C6 Router/MTD]           [ESP32-H2 Sleepy End Devices]
                                          (link=thread, delta)            (link=thread, sleepy, delta)
```

Because Thread is native IPv6, nodes speak the **exact same `proto: 1` Device-Facing Waist** (`POST /v1/enroll`, `MQTTS`, `HTTPS` `ffdelta-v1` download) behind `ff_net_thread.c` — zero protocol translation is required on the Border Router.

## 2. Border Router Setup (`otbr-agent`)

1. **Hardware options:**
   - Raspberry Pi / Linux UGV running `otbr-agent` + an `ESP32-H2` (or `ESP32-C6`) USB Radio Co-Processor (`ot_rcp`), OR
   - Standalone `ESP32-S3` + `ESP32-H2` Espressif Thread Border Router board.
2. **Form the Thread network and capture the Active Operational Dataset TLV hex:**
   ```bash
   sudo ot-ctl dataset init new
   sudo ot-ctl dataset commit active
   sudo ot-ctl ifconfig up
   sudo ot-ctl thread start
   sudo ot-ctl dataset active -x   # copy the hex TLV string for ff_cfg --thread-dataset
   ```
3. **Enable NAT64/DNS64** (`OTBR_OPTIONS="-I wpan0 -B eth0 ..."` with `nat64 enable`) if your Fleetforge API or Mosquitto broker only has IPv4 A records, or point nodes directly at an IPv6 `edge_relay` origin (`http://[fd00::1]:8088` or `https://relay.lan:8443` with `--ca secrets/tls/ca.pem`).
4. **Local NTP (valley / off-grid deployments):** Advertise the Border Router's NTP server via `ff_cfg --ntp <router_ipv6_or_host>` so nodes set wall-clock time before the first TLS handshake.

## 3. Building & Flashing `ESP32-C6` / `ESP32-H2` Nodes

1. Scaffold a board repository:
   ```bash
   fleetforge new ./mesh-sensor --target esp32h2 --project field-mesh
   cd mesh-sensor
   just build-docker-thread
   ```
   (`sdkconfig.thread` enables `CONFIG_FF_NET_THREAD_ENABLED=y`, `CONFIG_FF_OTA_DELTA_ENABLED=y`, `CONFIG_OPENTHREAD_ENABLED=y`, `CONFIG_OPENTHREAD_MTD=y`, and `CONFIG_OPENTHREAD_DNS64_CLIENT=y`; `sdkconfig.thread.esp32h2` sets the 96 MHz H2 clock and compiles out Wi-Fi cleanly.)
2. Generate the per-board `ff_cfg` blob (`thread_dataset` is treated as a secret and never printed):
   ```bash
   python3 agent/tools/ff_cfg.py \
     --out .cfg/node01.bin \
     --api-base https://fleet.example.com \
     --mqtt-uri mqtts://mqtt.example.com:8883 \
     --token ffe_... \
     --link thread \
     --thread-dataset <active_dataset_tlv_hex> \
     --power sleepy \
     --wake 1800 \
     --ca secrets/tls/ca.pem
   ```
3. Flash `bootloader.bin`, `partition-table.bin` (`ab-4m-v1`), `ota-data-initial.bin`, `mesh_sensor.bin`, and `.cfg/node01.bin` at `0x12000`.

## 4. Scaling to 100+ Sleepy Nodes Without Saturating 802.15.4

- **Airtime cap (`LINK_AIRTIME_MAX_PARALLEL["thread"] = 2`):** Fleetforge's rollout scheduler caps concurrent in-flight downloads to **2 nodes at a time** across the Thread link, preventing 250 kbps `802.15.4` channel collapse.
- **Always precompute `ffdelta-v1` patches (`POST /v1/artifact/{to_sha256}/deltas`):** A full ~1.1 MB ESP32 image takes 15–30 minutes of radio airtime per Thread node. A `5–40 KB` `ffdelta-v1` patch cuts airtime by >95%, completing a 100-node canary + wave rollout in minutes instead of days while preserving read-back SHA-256 + ECDSA P-256 verification and automatic fallback to full `artifact.url` on any mismatch.
- **Pair with `edge_relay`:** Run `edge_relay` on the Border Router so upstream fetches occur once per build and child Thread nodes pull patches over single-hop IPv6 LAN/mesh latency.
- **Sleepy URL TTL:** `effective_url_ttl_s()` automatically extends signed download URL lifetimes to `max(SIGNED_URL_TTL_S, 2 * expected_wake_interval_s + SIGNED_URL_TTL_S)` so sleepy nodes waking every 30–60 minutes never hit expired download links.
