"""Production UGV / field edge-relay daemon for Fleetforge V3 swarms (`V3-1`, `V3-3`).

Standalone Python 3.12 package (zero imports from `fleetforge.*`) providing:
- Content-addressed on-disk SHA-256 artifact cache with HTTP `Range` (`206`) serving and
  single-flight upstream pulls (`edge_relay.cache`, `edge_relay.http_server`).
- Bidirectional child MQTT republishing between a local field broker and upstream Fleetforge
  broker using narrow per-child Mosquitto dynsec ACLs (`edge_relay.mqtt_bridge`).
- Persistent offline store-and-forward spool syncing buffered child `up/*` envelopes via
  `POST /v1/devices/{gateway_id}/relay-sync` when uplink returns (`edge_relay.spool`).
- Pluggable non-IP radio proxy Ports & Adapters (BLE GATT, Zigbee, LoRa) under
  `edge_relay.radios`.
"""

from edge_relay.cache import ArtifactCacheError, DiskArtifactCache
from edge_relay.config import EdgeRelayConfig, EdgeRelayConfigError, load_config
from edge_relay.http_server import EdgeArtifactHttpServer
from edge_relay.mqtt_bridge import MqttMessage, MqttRelayBridge, MqttSessionPort
from edge_relay.spool import OfflineSpool, SpoolEntry

__all__ = [
    "ArtifactCacheError",
    "DiskArtifactCache",
    "EdgeArtifactHttpServer",
    "EdgeRelayConfig",
    "EdgeRelayConfigError",
    "MqttMessage",
    "MqttRelayBridge",
    "MqttSessionPort",
    "OfflineSpool",
    "SpoolEntry",
    "load_config",
]
