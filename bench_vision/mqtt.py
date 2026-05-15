"""Async MQTT publisher.

Publishes liveness + stats to the brewery Mosquitto broker using
aiomqtt (which wraps paho-mqtt with asyncio semantics). Two coroutines:

  - _connect_loop drives a connect-and-publish-forever loop with
    automatic reconnect on transient broker outages.
  - _publish_loop runs while connected and emits the periodic
    retained stats every config.publish_interval_s.

LWT is configured at connect-time so the broker auto-publishes
vision/online=false the moment our connection drops for any reason.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import time

import aiomqtt

from .config import MqttConfig
from .pipeline import Pipeline

log = logging.getLogger(__name__)


class MqttPublisher:
    def __init__(self, config: MqttConfig, pipeline: Pipeline) -> None:
        self.config = config
        self.pipeline = pipeline
        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None

    async def start(self) -> None:
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(
            self._connect_loop(), name="mqtt-publisher"
        )

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            await asyncio.wait([self._task], timeout=5.0)

    async def _connect_loop(self) -> None:
        # Reconnect with exponential-ish backoff up to 30s.
        backoff_s = 1.0
        while not self._stop_event.is_set():
            try:
                await self._session()
                # Clean disconnect — reset backoff and retry quickly.
                backoff_s = 1.0
            except aiomqtt.MqttError as e:
                log.warning("mqtt session ended: %s — reconnecting in %.1fs",
                            e, backoff_s)
            except Exception:
                log.exception("mqtt session crashed — reconnecting in %.1fs",
                              backoff_s)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=backoff_s
                )
                return  # stop signalled during backoff
            except asyncio.TimeoutError:
                pass
            backoff_s = min(backoff_s * 2.0, 30.0)

    async def _session(self) -> None:
        cfg = self.config
        topic_online = f"{cfg.topic_root}/online"
        topic_ip = f"{cfg.topic_root}/ip"

        async with aiomqtt.Client(
            hostname=cfg.host,
            port=cfg.port,
            username=cfg.user,
            password=cfg.password,
            identifier=cfg.client_id,
            keepalive=20,
            will=aiomqtt.Will(
                topic=topic_online,
                payload="false",
                qos=0,
                retain=True,
            ),
        ) as client:
            log.info("mqtt connected: %s:%d as %s",
                     cfg.host, cfg.port, cfg.user)

            # Announce.
            await client.publish(topic_online, "true", retain=True)
            try:
                ip = self._local_ip_for(cfg.host, cfg.port)
                await client.publish(topic_ip, ip, retain=True)
            except OSError as e:
                log.warning("mqtt: failed to publish ip: %s", e)

            await self._publish_loop(client)

    async def _publish_loop(self, client: aiomqtt.Client) -> None:
        cfg = self.config
        last_count = 0
        last_time = time.monotonic()

        while not self._stop_event.is_set():
            await asyncio.sleep(cfg.publish_interval_s)

            stats = self.pipeline.stats()
            fps, last_count, last_time = self.pipeline.fps_since(
                last_count, last_time
            )

            await client.publish(
                f"{cfg.topic_root}/uptime_s",
                str(int(stats["uptime_s"])),
                retain=True,
            )
            await client.publish(
                f"{cfg.topic_root}/fps",
                f"{fps:.1f}",
                retain=True,
            )
            age = stats["last_frame_age_s"]
            if age is not None:
                await client.publish(
                    f"{cfg.topic_root}/last_frame_age_s",
                    f"{age:.2f}",
                    retain=True,
                )
            await client.publish(
                f"{cfg.topic_root}/ok",
                "true" if stats["ok"] else "false",
                retain=True,
            )

    @staticmethod
    def _local_ip_for(host: str, port: int) -> str:
        # Open a UDP socket to the broker (no actual packet sent for
        # AF_INET DGRAM connect) and ask the OS which interface it
        # would have used. Most reliable way to get "the IP this host
        # appears as on the LAN" without parsing ifconfig.
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((host, port))
            return s.getsockname()[0]
        finally:
            s.close()
