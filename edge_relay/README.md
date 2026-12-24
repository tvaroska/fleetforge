# Fleetforge UGV Edge-Relay Daemon (`edge_relay`)

Standalone Python 3.12 field gateway daemon implementing the Fleetforge V3 swarm edge-relay plane (`V3-1`) and gateway-mediated non-IP radio proxies (`V3-3`) with zero imports from `fleetforge.*`.

## Capabilities

- **On-disk SHA-256 Artifact Cache (`edge_relay/cache.py`, `edge_relay/http_server.py`):** Pulls each staged firmware image or `ffdelta-v1` binary patch once over the uplink (single-flight per digest), verifies SHA-256 before atomic commit, serves N child downloads locally with RFC 9110 `Range` (`206 Partial Content`), and continues serving cached artifacts when disconnected from the internet.
- **Bidirectional Child MQTT Republisher (`edge_relay/mqtt_bridge.py`):** Connects to the local field broker and upstream Fleetforge broker as `gateway_id`, relying on per-child Mosquitto `dynsec` roles (`gw-<gateway_id>`) provisioned automatically when children enroll with `parent_device_id`. Pre-warms staged artifacts, rewrites download origins to `relay_public_base_url`, and drops unauthorized child IDs.
- **Crash-Safe Offline Spool (`edge_relay/spool.py`):** Persists child `up/{announce,status,telemetry,log}` envelopes to disk while uplink is down and flushes them in `<= 64`-entry batches via `POST /v1/devices/{gateway_id}/relay-sync` upon reconnect.
- **Non-IP Radio Proxies (`edge_relay/radios/`):** Translates `announce`, chunked `ffdelta-v1` `stage`, `status`, and `cmd` over BLE GATT, Zigbee (ZCL `0x0019`), and LoRa (duty-cycle-aware) onto the flat MQTT/HTTPS Device-Facing Waist.

## Quickstart

1. Create `/etc/fleetforge/edge-relay.json`:

```json
{
  "gateway_id": "a4cf12b30001",
  "upstream_api_base": "https://fleet.example.com",
  "gateway_mqtt_password": "<gateway-mqtt-password>",
  "relay_public_base_url": "http://192.168.4.1:8088",
  "upstream_mqtt_host": "mqtt.example.com",
  "upstream_mqtt_port": 8883,
  "upstream_mqtt_tls": true,
  "local_mqtt_host": "127.0.0.1",
  "local_mqtt_port": 1883,
  "http_bind_host": "0.0.0.0",
  "http_bind_port": 8088,
  "cache_dir": "/var/lib/fleetforge-relay/cache",
  "spool_dir": "/var/lib/fleetforge-relay/spool",
  "allowed_child_ids": ["a4cf12b30011", "a4cf12b30012"]
}
```

2. Inspect cache and spool state:

```bash
python3 -m edge_relay status --config /etc/fleetforge/edge-relay.json
```

3. Run a one-shot upstream sync or start the systemd service:

```bash
python3 -m edge_relay sync --config /etc/fleetforge/edge-relay.json
sudo cp edge_relay/systemd/fleetforge-edge-relay.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fleetforge-edge-relay
```
