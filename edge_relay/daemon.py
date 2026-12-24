"""Top-level runnable daemon coordinating HTTP cache, MQTT relay bridge, and radio proxies."""

from __future__ import annotations

import asyncio
import contextlib
import logging

import aiomqtt

from edge_relay.cache import DiskArtifactCache
from edge_relay.config import EdgeRelayConfig
from edge_relay.http_server import EdgeArtifactHttpServer
from edge_relay.mqtt_bridge import AiomqttSessionAdapter, MqttMessage, MqttRelayBridge
from edge_relay.spool import OfflineSpool

logger = logging.getLogger(__name__)


class EdgeRelayDaemon:
    """Runs the UGV HTTP artifact cache server and bidirectional MQTT relay loops."""

    def __init__(self, config: EdgeRelayConfig) -> None:
        self.config = config
        self.cache = DiskArtifactCache(
            config.cache_dir,
            max_bytes=config.cache_max_bytes,
            max_artifact_bytes=config.max_artifact_bytes,
            upstream_base_url=config.upstream_api_base,
            ssl_context=config.build_ssl_context(),
            timeout_s=config.http_timeout_s,
        )
        self.spool = OfflineSpool(config.spool_dir)
        self.http_server = EdgeArtifactHttpServer(
            self.cache,
            bind_host=config.http_bind_host,
            bind_port=config.http_bind_port,
        )
        self.bridge = MqttRelayBridge(config, self.cache, self.spool)

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Start HTTP cache and bridge local + upstream MQTT until `stop_event` is set."""
        stop = stop_event or asyncio.Event()
        origin = self.http_server.start()
        logger.info(
            "edge_relay %s serving artifact cache at %s (children=%d)",
            self.config.gateway_id,
            origin,
            len(self.bridge.allowed_children),
        )
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(self._local_loop(stop))
                tg.create_task(self._upstream_loop(stop))
                tg.create_task(self._sync_loop(stop))
        finally:
            self.http_server.close()

    async def _local_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                async with aiomqtt.Client(
                    hostname=self.config.local_mqtt_host,
                    port=self.config.local_mqtt_port,
                    identifier=f"ff-relay-local-{self.config.gateway_id}",
                    username=self.config.local_mqtt_username,
                    password=self.config.local_mqtt_password,
                ) as client:
                    adapter = AiomqttSessionAdapter(client)
                    self.bridge.attach_sessions(local=adapter)
                    for child_id in sorted(self.bridge.allowed_children):
                        await adapter.subscribe(f"ff/v1/d/{child_id}/up/#", qos=1)
                    async for raw_msg in client.messages:
                        if stop.is_set():
                            break
                        payload = (
                            bytes(raw_msg.payload)
                            if isinstance(raw_msg.payload, bytes | bytearray)
                            else b""
                        )
                        await self.bridge.handle_local_up(
                            MqttMessage(
                                topic=str(raw_msg.topic),
                                payload=payload,
                                qos=int(raw_msg.qos),
                                retain=bool(raw_msg.retain),
                            )
                        )
            except (aiomqtt.MqttError, OSError) as exc:
                logger.warning("local broker disconnected (%s); retrying in 2s", type(exc).__name__)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=2.0)

    async def _upstream_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            tls_ctx = self.config.build_ssl_context() if self.config.upstream_mqtt_tls else None
            try:
                async with aiomqtt.Client(
                    hostname=self.config.upstream_mqtt_host,
                    port=self.config.upstream_mqtt_port,
                    identifier=self.config.gateway_id,
                    username=self.config.gateway_id,
                    password=self.config.gateway_mqtt_password,
                    tls_context=tls_ctx,
                    clean_session=False,
                ) as client:
                    adapter = AiomqttSessionAdapter(client)
                    self.bridge.attach_sessions(upstream=adapter)
                    for child_id in sorted(self.bridge.allowed_children):
                        await adapter.subscribe(f"ff/v1/d/{child_id}/dn/#", qos=1)
                    async for raw_msg in client.messages:
                        if stop.is_set():
                            break
                        payload = (
                            bytes(raw_msg.payload)
                            if isinstance(raw_msg.payload, bytes | bytearray)
                            else b""
                        )
                        await self.bridge.handle_upstream_dn(
                            MqttMessage(
                                topic=str(raw_msg.topic),
                                payload=payload,
                                qos=int(raw_msg.qos),
                                retain=bool(raw_msg.retain),
                            )
                        )
            except (aiomqtt.MqttError, OSError) as exc:
                self.bridge.attach_sessions(upstream=None)
                logger.warning(
                    "upstream broker disconnected (%s); retrying in 3s", type(exc).__name__
                )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=3.0)

    async def _sync_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if self.cache.upstream_online:
                try:
                    await self.bridge.register_relay_and_prefetch()
                    await self.bridge.flush_spool()
                except OSError as exc:
                    logger.warning("upstream relay sync deferred: %s", exc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.config.sync_interval_s)
