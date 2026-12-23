"""Standalone Linux / Raspberry Pi A/B OTA agent adapter for Fleetforge."""

from linux_agent.agent import LinuxOtaAgent, enroll_device
from linux_agent.config import (
    DEFAULT_OTA_SLOT_SIZE,
    LinuxAgentConfig,
    compute_partition_table_sha256,
    load_config,
    read_mac_device_id,
)
from linux_agent.crypto import (
    SIG_PREFIX,
    SIG_SCHEME,
    is_valid_sig_format,
    load_public_key,
    parse_public_key_ring,
    sha256_file,
    verify_digest,
)
from linux_agent.downloader import (
    DownloadError,
    NonRetryableDownloadError,
    download_with_range_resume,
)
from linux_agent.mqtt_transport import AiomqttTransport, MqttMessage, MqttTransport
from linux_agent.slots import DirectorySlotBackend, RpiTrybootSlotBackend, SlotBackend
from linux_agent.state import (
    AgentCredentials,
    AgentPersistentState,
    CrashTracker,
    OtaTransaction,
    StateStore,
)

__version__ = "0.1.0"

__all__ = [
    "DEFAULT_OTA_SLOT_SIZE",
    "SIG_PREFIX",
    "SIG_SCHEME",
    "AgentCredentials",
    "AgentPersistentState",
    "AiomqttTransport",
    "CrashTracker",
    "DirectorySlotBackend",
    "DownloadError",
    "LinuxAgentConfig",
    "LinuxOtaAgent",
    "MqttMessage",
    "MqttTransport",
    "NonRetryableDownloadError",
    "OtaTransaction",
    "RpiTrybootSlotBackend",
    "SlotBackend",
    "StateStore",
    "__version__",
    "compute_partition_table_sha256",
    "download_with_range_resume",
    "enroll_device",
    "is_valid_sig_format",
    "load_config",
    "load_public_key",
    "parse_public_key_ring",
    "read_mac_device_id",
    "sha256_file",
    "verify_digest",
]
