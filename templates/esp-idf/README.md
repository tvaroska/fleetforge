# {{APP_NAME}}

ESP-IDF 5.5 firmware for `{{TARGET}}` managed over the air by [Fleetforge](https://github.com/tvaroska/fleetforge) (project `{{PROJECT_SLUG}}`, partition layout `ab-4m-v1`).

## Quickstart

1. **Authenticate with Fleetforge (once per workstation):**
   ```sh
   just login -u <username-or-email>
   just whoami
   ```
   *(Optional: for headless CI or per-repo overrides, copy `.env.example` to `.env` and set `FLEETFORGE_TOKEN=ffa_...`.)*

2. **Build firmware locally (`build/{{APP_NAME}}.bin`):**
   ```sh
   just build          # auto-detects host idf.py or falls back to local Docker (espressif/idf:v5.5.5)
   just build-idf      # host idf.py explicitly
   just build-docker   # Docker container explicitly
   ```

3. **Upload & deploy over the air (local or GitHub Actions):**
   ```sh
   just push --deploy dev
   ```
   Or push to `main` / tag `v*` on GitHub (with repository secret `FLEETFORGE_TOKEN` set) to run [`.github/workflows/fleetforge.yml`](.github/workflows/fleetforge.yml).

4. **Check fleet status, tail logs, and manage rotating secrets:**
   ```sh
   just status
   just logs
   just secrets list
   just secrets set api_url https://example.com/api
   ```

## Opt-in Hardware Secure Boot v2 (`ab-4m-sb2-v1`, new boards only)

> **Warning:** Hardware Secure Boot v2 burns a **one-way, irreversible eFuse** on first boot. It applies **only to newly flashed boards** and can **never** be OTA-upgraded onto existing `ab-4m-v1` boards.

1. Keep your Secure Boot v2 signing key **outside** this repository (`espsecure.py generate_signing_key --version 2 ...`).
2. Build unsigned SBv2 artifacts with `just build-docker-secureboot` (uses `sdkconfig.secureboot` and `partitions.secureboot.csv` at `0x10000`) and sign externally with `just sign-secureboot /path/to/sb2-key.pem`.
3. Adopt the `ab-4m-sb2-v1` partition table fingerprint in Fleetforge via `/v1/partition-profiles` (PATCH `/v1/partition-profiles/{sha256}`) before pushing `ab-4m-sb2-v1` OTA artifacts.

## Thread 802.15.4 IPv6 Mesh (`esp32c6` / `esp32h2`)

For battery-powered Thread mesh deployments behind an OpenThread Border Router:

1. Scaffold with `--target esp32c6` or `--target esp32h2` and build with `just build-docker-thread` (uses `sdkconfig.thread` + `sdkconfig.thread.{{target}}`).
2. Flash `ff_cfg` with `--link thread --thread-dataset <active_dataset_tlv_hex> --power sleepy --wake 1800` pointing at your Border Router's IPv6 / NAT64 MQTTS and `edge_relay` HTTPS cache endpoints.
3. Precompute `ffdelta-v1` patches (`POST /v1/artifact/{to_sha256}/deltas`) so 100+ sleepy nodes stay within the `2`-concurrent Thread airtime cap.

See `AGENTS.md` for the complete Fleetforge C API reference, rollback safety rules, and hardware DRAM budget.
