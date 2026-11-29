"""Configuration loaded from environment variables.

The systemd unit pulls /etc/bench-vision.env via EnvironmentFile, which
populates os.environ. This module reads those vars into a single
typed Config dataclass that the rest of the app accepts as input.
"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str, default: str | None = None, *, required: bool = False) -> str:
    val = os.environ.get(name, default)
    if required and (val is None or val == ""):
        raise RuntimeError(f"required env var {name} is unset")
    return val if val is not None else ""


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


@dataclass(frozen=True)
class HttpConfig:
    host: str
    port: int


@dataclass(frozen=True)
class CamConfig:
    sensor_id: int
    width: int
    height: int
    framerate: int
    jpeg_quality: int
    stall_timeout_s: float
    # Raw nvarguscamerasrc properties appended to the source element, e.g.
    # "exposurecompensation=-2 wbmode=1". Lets exposure/WB be tuned from
    # the env without code changes (the LCD on the bench clips under pure
    # auto-exposure — the scene around it is much darker).
    argus_props: str
    # Rotation of the served image, degrees clockwise: 0, 90, 180 or 270.
    # Done on the GPU by nvvidconv before the JPEG encode, so snapshot,
    # stream and everything else agree. 0 = no nvvidconv element at all.
    rotate: int


@dataclass(frozen=True)
class MqttConfig:
    host: str
    port: int
    user: str
    password: str
    client_id: str
    topic_root: str
    publish_interval_s: float

    @property
    def enabled(self) -> bool:
        return bool(self.host)


@dataclass(frozen=True)
class LogConfig:
    format: str
    level: str


@dataclass(frozen=True)
class Config:
    http: HttpConfig
    cam: CamConfig
    mqtt: MqttConfig
    log: LogConfig

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            http=HttpConfig(
                host=_env("HTTP_HOST", "0.0.0.0"),
                port=_env_int("HTTP_PORT", 8080),
            ),
            cam=CamConfig(
                sensor_id=_env_int("CAM_SENSOR_ID", 0),
                width=_env_int("CAM_WIDTH", 1920),
                height=_env_int("CAM_HEIGHT", 1080),
                framerate=_env_int("CAM_FRAMERATE", 30),
                jpeg_quality=_env_int("CAM_JPEG_QUALITY", 80),
                stall_timeout_s=_env_float("CAM_STALL_TIMEOUT_S", 3.0),
                argus_props=_env("CAM_ARGUS_PROPS", ""),
                rotate=_env_int("CAM_ROTATE", 0),
            ),
            mqtt=MqttConfig(
                host=_env("MQTT_HOST", ""),
                port=_env_int("MQTT_PORT", 1883),
                user=_env("MQTT_USER", ""),
                password=_env("MQTT_PASS", ""),
                client_id=_env("MQTT_CLIENT_ID", "bench-vision"),
                topic_root=_env("MQTT_TOPIC_ROOT", "vision"),
                publish_interval_s=_env_float("MQTT_PUBLISH_INTERVAL_S", 5.0),
            ),
            log=LogConfig(
                format=_env("LOG_FORMAT", "text"),
                level=_env("LOG_LEVEL", "INFO"),
            ),
        )
