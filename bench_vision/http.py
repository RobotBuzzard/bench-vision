"""HTTP surface — snapshot, MJPEG stream, healthz, metrics, index."""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    generate_latest,
)

from .config import Config
from .pipeline import Pipeline

log = logging.getLogger(__name__)

# Prometheus metrics — populated lazily as requests arrive / on stats
# refresh. Shared across all worker tasks because uvicorn runs us
# single-process by design (one camera, one pipeline).
SNAPSHOTS = Counter(
    "bench_vision_snapshots_total",
    "Total /snapshot.jpg responses served",
)
MJPEG_CONNECTED = Gauge(
    "bench_vision_mjpeg_connected",
    "Number of MJPEG stream consumers currently connected",
)
FRAME_AGE = Gauge(
    "bench_vision_last_frame_age_seconds",
    "Age of the most recent frame at last sample",
)
PIPELINE_OK = Gauge(
    "bench_vision_pipeline_ok",
    "1 if the pipeline is producing frames within the stall threshold",
)
FRAMES = Counter(
    "bench_vision_frames_total",
    "Total frames captured from the pipeline",
)


INDEX_HTML = """<!doctype html><meta charset=utf-8>
<title>bench-vision</title>
<style>
body{font-family:sans-serif;background:#111;color:#eee;margin:1em}
img{max-width:100%;border:1px solid #444}
.stat{font-size:.85em;color:#888;margin-top:.5em;font-family:monospace}
a{color:#9cf}
</style>
<h1>bench-vision</h1>
<p><a href="/snapshot.jpg">/snapshot.jpg</a> &middot;
<a href="/healthz">/healthz</a> &middot;
<a href="/metrics">/metrics</a></p>
<img id=cam src=/stream.mjpg>
<div class=stat id=stat>connecting&hellip;</div>
<script>
const img = document.getElementById("cam");
const stat = document.getElementById("stat");
function reload() {
  img.src = "/stream.mjpg?t=" + Date.now();
  stat.textContent = "(reloaded " + new Date().toLocaleTimeString() + ")";
}
img.addEventListener("error", () => setTimeout(reload, 1000));
document.addEventListener("visibilitychange",
  () => { if (!document.hidden) reload(); });
setInterval(reload, 60000);
setInterval(async () => {
  try {
    const r = await fetch("/healthz", {cache:"no-store"});
    const d = await r.json();
    stat.textContent =
      `frames=${d.frames}  age=${d.last_frame_age_s}s  ` +
      `uptime=${d.uptime_s}s  ok=${d.ok}`;
    if (!d.ok) reload();
  } catch (e) { stat.textContent = "healthz error: " + e.message; }
}, 2000);
</script>
"""


def make_app(pipeline: Pipeline, config: Config) -> FastAPI:
    app = FastAPI(title="bench-vision", version="0.1.0",
                  docs_url=None, redoc_url=None)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return INDEX_HTML

    @app.get("/snapshot.jpg")
    async def snapshot() -> Response:
        latest = pipeline.latest()
        if latest is None:
            return Response(status_code=503, content=b"no frame yet")
        age = time.monotonic() - latest.captured_at
        if age > config.cam.stall_timeout_s:
            return Response(status_code=503,
                            content=f"frame too old ({age:.1f}s)".encode())
        SNAPSHOTS.inc()
        return Response(
            content=latest.jpeg,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Age-S": f"{age:.2f}",
            },
        )

    @app.get("/stream.mjpg")
    async def stream(request: Request) -> StreamingResponse:
        boundary = b"--frame\r\n"
        # Cap output rate at the camera framerate; if a consumer is
        # slow the appsink already drops to the latest frame.
        delay = 1.0 / max(1, config.cam.framerate)

        async def gen():
            MJPEG_CONNECTED.inc()
            try:
                last_captured = 0.0
                while True:
                    if await request.is_disconnected():
                        return
                    latest = pipeline.latest()
                    if latest is None or latest.captured_at == last_captured:
                        await asyncio.sleep(delay)
                        continue
                    last_captured = latest.captured_at
                    yield (
                        boundary
                        + b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(latest.jpeg)}\r\n\r\n".encode()
                        + latest.jpeg
                        + b"\r\n"
                    )
                    await asyncio.sleep(delay)
            finally:
                MJPEG_CONNECTED.dec()

        return StreamingResponse(
            gen(),
            media_type="multipart/x-mixed-replace; boundary=frame",
        )

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        stats = pipeline.stats()
        # Keep Prometheus gauges in sync with the latest read.
        if stats["last_frame_age_s"] is not None:
            FRAME_AGE.set(stats["last_frame_age_s"])
        PIPELINE_OK.set(1 if stats["ok"] else 0)
        FRAMES._value.set(stats["frames"])  # type: ignore[attr-defined]
        return JSONResponse(stats)

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(content=generate_latest(),
                        media_type=CONTENT_TYPE_LATEST)

    return app
