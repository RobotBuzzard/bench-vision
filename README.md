# bench-vision

A small Python service for the bench-side Jetson Xavier NX with an IMX477 camera. Replaces the previous `camserver.py` with a properly-built foundation: GStreamer pipeline running entirely in NVMM memory, hardware-accelerated JPEG via `nvjpegenc`, async MQTT integration, structured logging, Prometheus metrics.

## What it serves

| Endpoint | Purpose |
|---|---|
| `GET /` | Index page with embedded MJPEG stream + live healthz refresh |
| `GET /snapshot.jpg` | Single most-recent JPEG. `?q=` ignored — quality fixed at pipeline level via `CAM_JPEG_QUALITY` |
| `GET /stream.mjpg` | Multipart MJPEG stream, framerate-capped |
| `GET /healthz` | JSON: `{frames, uptime_s, last_frame_age_s, ok}` |
| `GET /metrics` | Prometheus exposition |

## What it publishes to MQTT

Under `MQTT_TOPIC_ROOT` (default `vision`), all retained:

| Topic | Cadence | Meaning |
|---|---|---|
| `vision/online` | on connect / LWT on disconnect | `true` while connected, `false` (broker-published via Last-Will) when this process drops off |
| `vision/ip` | on connect | The local IP the server sees itself as |
| `vision/uptime_s` | every 5 s | Seconds since process start |
| `vision/fps` | every 5 s | Measured framerate over the last sampling window |
| `vision/last_frame_age_s` | every 5 s | Age of the most-recent frame at publish time |
| `vision/ok` | every 5 s | `true` if the most-recent frame is younger than `CAM_STALL_TIMEOUT_S` |

Same shape as the KegWasher firmware's heartbeat surface — a Node-RED dashboard can subscribe to both `kegwasher/#` and `vision/#` and treat them uniformly.

## Why not Docker

We considered it and decided against. This Jetson runs exactly one workload (be the bench camera). Containerization would add complexity (mount the Argus socket, mount `/dev/nvhost-*`, `--runtime=nvidia`, deal with cross-arch image builds) without solving any actual problem — the previous setup's issues were missing apt packages, Flask-dev-mode, and CPU-bound JPEG encoding, none of which Docker fixes. A native install with a versioned venv and a proper systemd unit gives reproducibility and isolation at much lower operational cost.

## Architecture

```
┌────────────────────────────────────────────────────────────┐
│                      uvicorn (asyncio)                     │
│ ┌─────────────────────────────┐ ┌────────────────────────┐ │
│ │     FastAPI (http.py)       │ │  MqttPublisher         │ │
│ │   /, snapshot, stream,      │ │  (mqtt.py, aiomqtt)    │ │
│ │   healthz, metrics          │ │  online + LWT, retained│ │
│ └─────────────┬───────────────┘ │  uptime/fps/age every  │ │
│               │                 │  5s                    │ │
│               │                 └───────────┬────────────┘ │
│               │ pipeline.latest()           │              │
│               │                             │              │
│ ┌─────────────▼─────────────────────────────▼────────────┐ │
│ │        Pipeline (pipeline.py, gst-python)              │ │
│ │  ┌──────────────────────────────────────────────────┐  │ │
│ │  │ nvarguscamerasrc → NVMM(NV12) → nvjpegenc        │  │ │
│ │  │ → image/jpeg → appsink (max-buffers=1, drop)     │  │ │
│ │  └──────────────────────────────────────────────────┘  │ │
│ │  GLib MainLoop on a daemon thread; appsink callback    │ │
│ │  fires on every encoded JPEG and updates the latest-   │ │
│ │  frame slot under a lock.                              │ │
│ └────────────────────────────────────────────────────────┘ │
└────────────────────────────────────────────────────────────┘
```

The encoded JPEG is what lands in the appsink — Python does no per-frame work beyond storing bytes in the latest-frame slot.

## Layout

```
bench-vision/
├── bench_vision/         # the package
│   ├── __init__.py
│   ├── config.py         # env → typed Config
│   ├── pipeline.py       # GStreamer pipeline manager
│   ├── http.py           # FastAPI handlers
│   ├── mqtt.py           # async MQTT publisher
│   └── main.py           # entry point
├── etc/
│   └── bench-vision.env.example   # template — copy to /etc/ on Jetson
├── systemd/
│   └── bench-vision.service       # systemd unit
├── Makefile              # deploy workflow (rsync + venv + restart)
├── requirements.txt      # pip dependencies
└── README.md
```

## Deploy

First-time setup on the Jetson:

```bash
# From your dev machine (this repo's root):
make apt-deps      # python3-gi, python3-gst-1.0, gstreamer plugins
make rsync         # push source to /opt/bench-vision
make venv          # create venv with --system-site-packages
make install       # systemd unit + daemon-reload + enable

# On the Jetson (one-time, sets the broker creds):
sudo cp /opt/bench-vision/etc/bench-vision.env.example /etc/bench-vision.env
sudo chmod 0600 /etc/bench-vision.env
sudo $EDITOR /etc/bench-vision.env       # set MQTT_PASS, etc.

# Back on dev machine:
make restart
make logs          # tail journal
```

Everyday flow after a code change:

```bash
make deploy        # rsync + venv refresh + restart
```

Override the host with `JETSON_HOST=...` on the make command line if needed.

## Development

The pipeline only runs on a Jetson with `nvarguscamerasrc` available — it can't be exercised on a regular dev machine. Use `make logs` and the `/healthz` + `/metrics` endpoints for visibility.

For a non-Jetson dev environment to exercise the HTTP handlers in isolation, swap `pipeline.py` for a stub that returns a static JPEG (not currently included; add when needed).


## Camera tuning (CAM_ARGUS_PROPS)

Raw nvarguscamerasrc properties appended to the source element via
`CAM_ARGUS_PROPS` in /etc/bench-vision.env (added 2026-06-10).

Current setting pins exposure so the KegWasher LCD renders color-accurately
and identically regardless of screen content or room light (auto-exposure
metered the dark bench and blew out the panel):

    CAM_ARGUS_PROPS='exposuretimerange="12000000 12000000" gainrange="1 1" ispdigitalgainrange="1 1"'

Measured: 12 ms / gain 1 -> 0.5% screen-pixel clipping (16 ms -> 5%, washes
the greens; 8 ms -> 0.1% but surroundings near-black). White balance left on
auto. Remove the var to return to full auto-exposure.

## Image rotation (CAM_ROTATE)

`CAM_ROTATE` in /etc/bench-vision.env (0, 90, 180 or 270, degrees clockwise;
default 0 = off). Implemented as an `nvvidconv flip-method=` stage on the GPU
before `nvjpegenc`, so `/snapshot.jpg`, `/stream.mjpg` and the index page all
carry the rotated image. 90 and 270 give 1080x1920 output. To undo: set
`CAM_ROTATE=0` (or remove the line) and `sudo systemctl restart bench-vision`.
