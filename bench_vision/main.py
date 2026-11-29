"""Entry point — wires config, pipeline, MQTT, and HTTP together.

Run with: python -m bench_vision.main
The systemd unit invokes this via the venv interpreter.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sys

import uvicorn
from pythonjsonlogger import jsonlogger

from .config import Config
from .http import make_app
from .mqtt import MqttPublisher
from .pipeline import Pipeline


def _setup_logging(fmt: str, level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    if fmt == "json":
        handler.setFormatter(jsonlogger.JsonFormatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s"
        ))
    else:
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s"
        ))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    # Quiet down noisy libraries.
    logging.getLogger("uvicorn.access").setLevel("WARNING")


async def _amain() -> None:
    config = Config.from_env()
    _setup_logging(config.log.format, config.log.level)
    log = logging.getLogger("bench_vision")
    log.info("starting bench-vision", extra={"config": "loaded"})

    pipeline = Pipeline(
        sensor_id=config.cam.sensor_id,
        width=config.cam.width,
        height=config.cam.height,
        framerate=config.cam.framerate,
        jpeg_quality=config.cam.jpeg_quality,
        stall_timeout_s=config.cam.stall_timeout_s,
        argus_props=config.cam.argus_props,
        rotate=config.cam.rotate,
    )
    pipeline.start()

    mqtt = None
    if config.mqtt.enabled:
        mqtt = MqttPublisher(config.mqtt, pipeline)
        await mqtt.start()
    else:
        log.info("mqtt disabled (MQTT_HOST unset)")

    app = make_app(pipeline, config)

    # Hosted under uvicorn's asyncio loop; we run it as a task so we
    # can also handle clean shutdown via cancellation.
    server = uvicorn.Server(uvicorn.Config(
        app,
        host=config.http.host,
        port=config.http.port,
        log_level=config.log.level.lower(),
        access_log=False,
        loop="asyncio",
    ))

    serve_task = asyncio.create_task(server.serve(), name="uvicorn")
    try:
        await serve_task
    except asyncio.CancelledError:
        pass
    finally:
        log.info("shutting down")
        with contextlib.suppress(Exception):
            if mqtt is not None:
                await mqtt.stop()
        with contextlib.suppress(Exception):
            pipeline.stop()


def main() -> None:
    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
