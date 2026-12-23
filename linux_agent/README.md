# Fleetforge Linux & Raspberry Pi A/B OTA Agent (`linux_agent`)

Standalone Python 3.12 adapter implementing Fleetforge Device Protocol `v1` (`proto: 1`) for Linux SBCs and Raspberry Pi (`tryboot` A/B slots) with zero server core changes.

## Features

- **Zero server dependencies**: imports only Python stdlib, `cryptography`, and `aiomqtt` (never imports `fleetforge.*`).
- **A/B Slot Backends**:
  - `directory`: atomic slot image files (`slot_a.img`, `slot_b.img`), `boot_state.json`, and atomic `current` symlink swap.
  - `rpi_tryboot`: manages `/boot/firmware/autoboot.txt` (`tryboot_a_b=1`, `[all]` / `[tryboot]`) and triggers `reboot "0 tryboot"` / `systemctl reboot`.
- **ECDSA P-256 Signature Verification**: validates `ecdsa-p256-sha256:<base64_der>` against a multi-key PEM rotation ring before downloading and re-verifies disk readback SHA-256.
- **Resumable HTTP Downloads**: plain `GET` with `Range: bytes=<offset>-` resume (zero `HEAD` requests), strict `Content-Range` checks, streaming overflow abort, and TLS >= 1.2 + optional mTLS.
- **Self-Test & Auto-Rollback**: `ff_set_selftest` and `ff_set_safe_window_cb` gate `pending_verify` confirmation; failed self-tests, timeouts, or crash-before-confirm bootloops automatically roll back to the previous slot.

## Quickstart

1. Create `/etc/fleetforge/agent.json`:

```json
{
  "mac_iface": "eth0",
  "platform_type": "rpi5",
  "fw_version": "1.0.0",
  "api_base": "https://fleet.example.com",
  "mqtt_host": "mqtt.example.com",
  "mqtt_port": 8883,
  "mqtt_tls": true,
  "slot_backend": "rpi_tryboot",
  "boot_dir": "/boot/firmware",
  "ota_slot_size": 4194304,
  "state_dir": "/var/lib/fleetforge",
  "signing_pubkey_paths": [
    "/etc/fleetforge/signing-primary.pem",
    "/etc/fleetforge/signing-secondary.pem"
  ]
}
```

2. Enroll with a single-use `ffe_...` token:

```bash
python3 -m linux_agent enroll --config /etc/fleetforge/agent.json --token ffe_...
```

3. Adopt the detected partition profile on the Fleetforge server (`POST /v1/partition-profiles` or `PATCH /v1/partition-profiles/{partition_table_sha256}`) using the `partition_table_sha256` printed by:

```bash
python3 -m linux_agent status --config /etc/fleetforge/agent.json
```

4. Install and start the systemd unit (`linux_agent/systemd/fleetforge-linux-agent.service`):

```bash
sudo cp linux_agent/systemd/fleetforge-linux-agent.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fleetforge-linux-agent
```
