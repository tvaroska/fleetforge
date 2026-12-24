"""Gateway-mediated non-IP radio proxy Ports & Adapters (`V3-3`).

Translates `announce`, chunked `ffdelta-v1` `stage`, `status`, and `cmd`/`ack` over
BLE GATT, Zigbee (ZCL `0x0019`), and LoRa onto Fleetforge's flat MQTT/HTTPS Device-Facing Waist.
"""

from edge_relay.radios.ble_gatt import (
    BLE_CHAR_RX_UUID,
    BLE_CHAR_TX_UUID,
    BLE_SERVICE_UUID,
    BleGattBackend,
    BleGattRadioAdapter,
    SimulatedBleGattBackend,
)
from edge_relay.radios.bridge import RadioTransferResult, RadioWaistTranslator
from edge_relay.radios.fake import InMemoryRadioAdapter
from edge_relay.radios.lora import (
    LoraRadioAdapter,
    LoraTransceiverBackend,
    SimulatedLoraBackend,
)
from edge_relay.radios.port import (
    CHUNK_HEADER_BYTES,
    RadioCapabilities,
    RadioChunk,
    RadioEnvelope,
    RadioFrameKind,
    RadioLinkType,
    RadioProxyPort,
    RadioTransportError,
    chunk_payload,
    decode_chunk,
    encode_chunk,
    reassemble_chunks,
)
from edge_relay.radios.zigbee import (
    ZIGBEE_CMD_CLUSTER_ID,
    ZIGBEE_OTA_CLUSTER_ID,
    SimulatedZigbeeBackend,
    ZigbeeCoordinatorBackend,
    ZigbeeRadioAdapter,
)

__all__ = [
    "BLE_CHAR_RX_UUID",
    "BLE_CHAR_TX_UUID",
    "BLE_SERVICE_UUID",
    "CHUNK_HEADER_BYTES",
    "ZIGBEE_CMD_CLUSTER_ID",
    "ZIGBEE_OTA_CLUSTER_ID",
    "BleGattBackend",
    "BleGattRadioAdapter",
    "InMemoryRadioAdapter",
    "LoraRadioAdapter",
    "LoraTransceiverBackend",
    "RadioCapabilities",
    "RadioChunk",
    "RadioEnvelope",
    "RadioFrameKind",
    "RadioLinkType",
    "RadioProxyPort",
    "RadioTransferResult",
    "RadioTransportError",
    "RadioWaistTranslator",
    "SimulatedBleGattBackend",
    "SimulatedLoraBackend",
    "SimulatedZigbeeBackend",
    "ZigbeeCoordinatorBackend",
    "ZigbeeRadioAdapter",
    "chunk_payload",
    "decode_chunk",
    "encode_chunk",
    "reassemble_chunks",
]
