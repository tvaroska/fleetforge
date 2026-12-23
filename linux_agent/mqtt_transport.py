"""MQTT transport Port and `aiomqtt` adapter with LWT and optional mTLS."""

from __future__ import annotations

import json
import ssl
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import aiomqtt


@dataclass(frozen=True, slots=True)
class MqttMessage:
    """Inbound MQTT message delivered by a transport adapter."""

    topic: str
    payload: bytes


class MqttTransport(Protocol):
    """Port abstracting MQTT pub/sub and session lifecycle."""

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def publish(
        self,
        topic: str,
        payload: bytes,
        *,
        qos: int = 1,
        retain: bool = False,
    ) -> None: ...

    async def subscribe(self, topic: str, *, qos: int = 1) -> None: ...

    def messages(self) -> AsyncIterator[MqttMessage]: ...


class AiomqttTransport:
    """`aiomqtt.Client` adapter configured with persistent session, LWT, and TLS/mTLS."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        device_id: str,
        username: str,
        password: str,
        tls: bool = True,
        ca_cert_path: Path | None = None,
        client_cert_path: Path | None = None,
        client_key_path: Path | None = None,
        keepalive_s: int = 30,
    ) -> None:
        self._host = host
        self._port = port
        self._device_id = device_id
        self._username = username
        self._password = password
        self._tls = tls
        self._ca_cert_path = ca_cert_path
        self._client_cert_path = client_cert_path
        self._client_key_path = client_key_path
        self._keepalive_s = keepalive_s
        self._client: aiomqtt.Client | None = None

    def build_will(self) -> aiomqtt.Will:
        """Retained offline presence LWT matching `spec/device-protocol.md`."""
        return aiomqtt.Will(
            topic=f"ff/v1/d/{self._device_id}/up/presence",
            payload=json.dumps({"proto": 1, "online": False}, separators=(",", ":")).encode(
                "utf-8"
            ),
            qos=1,
            retain=True,
        )

    def _build_tls_params(self) -> aiomqtt.TLSParameters | None:
        if not self._tls:
            return None
        return aiomqtt.TLSParameters(
            ca_certs=str(self._ca_cert_path) if self._ca_cert_path else None,
            certfile=str(self._client_cert_path) if self._client_cert_path else None,
            keyfile=str(self._client_key_path) if self._client_key_path else None,
            tls_version=ssl.PROTOCOL_TLS_CLIENT,
        )

    async def connect(self) -> None:
        if self._client is not None:
            return
        client = aiomqtt.Client(
            hostname=self._host,
            port=self._port,
            identifier=self._device_id,
            username=self._username,
            password=self._password,
            will=self.build_will(),
            clean_session=False,
            keepalive=self._keepalive_s,
            tls_params=self._build_tls_params(),
        )
        await client.__aenter__()
        self._client = client

    async def disconnect(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.__aexit__(None, None, None)

    async def publish(
        self,
        topic: str,
        payload: bytes,
        *,
        qos: int = 1,
        retain: bool = False,
    ) -> None:
        if self._client is None:
            raise RuntimeError("MQTT transport is not connected")
        await self._client.publish(topic, payload, qos=qos, retain=retain)

    async def subscribe(self, topic: str, *, qos: int = 1) -> None:
        if self._client is None:
            raise RuntimeError("MQTT transport is not connected")
        await self._client.subscribe(topic, qos=qos)

    async def messages(self) -> AsyncIterator[MqttMessage]:
        if self._client is None:
            raise RuntimeError("MQTT transport is not connected")
        async for msg in self._client.messages:
            raw = msg.payload if isinstance(msg.payload, bytes | bytearray) else b""
            yield MqttMessage(topic=str(msg.topic), payload=bytes(raw))
