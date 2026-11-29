"""GStreamer pipeline manager.

Wraps a single nvarguscamerasrc → nvjpegenc → appsink pipeline in a
class that exposes the most-recent encoded JPEG plus liveness stats.
The encode happens entirely in NVMM via nvjpegenc; the appsink hands
us already-encoded JPEG bytes, so Python does zero per-frame work.

Threading model: GStreamer drives a GLib MainLoop on a dedicated
daemon thread. The appsink "new-sample" callback runs on a GStreamer
worker thread and updates a shared latest-frame slot under a lock.
HTTP handlers and the MQTT publisher read that slot from any thread.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import gi
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

log = logging.getLogger(__name__)


# degrees clockwise -> nvvidconv flip-method (1 is counterclockwise 90, 3 clockwise 90)
_FLIP_METHOD = {0: 0, 90: 3, 180: 2, 270: 1}


@dataclass
class FrameInfo:
    jpeg: bytes
    captured_at: float  # time.monotonic() when the appsink received it


class Pipeline:
    def __init__(
        self,
        *,
        sensor_id: int,
        width: int,
        height: int,
        framerate: int,
        jpeg_quality: int,
        stall_timeout_s: float,
        argus_props: str = "",
        rotate: int = 0,
    ) -> None:
        self.sensor_id = sensor_id
        self.width = width
        self.height = height
        self.framerate = framerate
        self.jpeg_quality = jpeg_quality
        self.stall_timeout_s = stall_timeout_s
        self.argus_props = argus_props.strip()
        if rotate not in _FLIP_METHOD:
            raise ValueError(f"CAM_ROTATE must be 0, 90, 180 or 270, got {rotate}")
        self.rotate = rotate

        self._lock = threading.Lock()
        self._latest: FrameInfo | None = None
        self._frame_count = 0
        self._started_at = time.monotonic()

        self._pipeline: Gst.Element | None = None
        self._loop: GLib.MainLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._stopping = False

    # ----- lifecycle -----

    def start(self) -> None:
        Gst.init(None)
        self._build_pipeline()
        self._loop = GLib.MainLoop()
        self._loop_thread = threading.Thread(
            target=self._loop.run, name="gst-mainloop", daemon=True
        )
        self._loop_thread.start()

        ret = self._pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("pipeline failed to enter PLAYING state")

        self._watchdog_thread = threading.Thread(
            target=self._watchdog, name="gst-watchdog", daemon=True
        )
        self._watchdog_thread.start()
        log.info(
            "pipeline started",
            extra={
                "sensor_id": self.sensor_id,
                "width": self.width,
                "height": self.height,
                "framerate": self.framerate,
                "jpeg_quality": self.jpeg_quality,
                "rotate": self.rotate,
            },
        )

    def stop(self) -> None:
        self._stopping = True
        if self._pipeline is not None:
            self._pipeline.set_state(Gst.State.NULL)
        if self._loop is not None:
            self._loop.quit()

    # ----- public read API -----

    def latest(self) -> FrameInfo | None:
        with self._lock:
            return self._latest

    def stats(self) -> dict:
        with self._lock:
            latest = self._latest
            count = self._frame_count
        now = time.monotonic()
        age = (now - latest.captured_at) if latest is not None else None
        uptime = now - self._started_at
        return {
            "frames": count,
            "uptime_s": round(uptime, 2),
            "last_frame_age_s": (round(age, 2) if age is not None else None),
            "ok": age is not None and age <= self.stall_timeout_s,
        }

    def fps_since(self, last_count: int, last_time: float) -> tuple[float, int, float]:
        """Compute frames-per-second since the last sample.

        Returns (fps, current_frame_count, current_time) — the caller
        passes the previous (count, time) it stashed and re-stashes the
        new ones for the next call.
        """
        with self._lock:
            count = self._frame_count
        now = time.monotonic()
        dt = now - last_time
        delta = count - last_count
        fps = (delta / dt) if dt > 0 else 0.0
        return fps, count, now

    # ----- internal -----

    def _build_pipeline(self) -> None:
        # nvarguscamerasrc → in NVMM NV12 → nvjpegenc (NVMM-aware) →
        # appsink (encoded JPEG bytes land in system memory, no Python
        # work per frame). max-buffers=1 + drop=true + sync=false makes
        # the appsink always hand us the most recent frame even if a
        # consumer is slow.
        rotate_stage = (
            f"nvvidconv flip-method={_FLIP_METHOD[self.rotate]} ! "
            f"video/x-raw(memory:NVMM),format=NV12 ! "
            if self.rotate
            else ""
        )
        desc = (
            f"nvarguscamerasrc sensor-id={self.sensor_id}"
            f"{' ' + self.argus_props if self.argus_props else ''} ! "
            f"video/x-raw(memory:NVMM),"
            f"width={self.width},height={self.height},"
            f"format=NV12,framerate={self.framerate}/1 ! "
            f"{rotate_stage}"
            f"nvjpegenc quality={self.jpeg_quality} ! "
            f"image/jpeg ! "
            f"appsink name=jpegsink emit-signals=true "
            f"max-buffers=1 drop=true sync=false"
        )
        log.info("building pipeline: %s", desc)
        self._pipeline = Gst.parse_launch(desc)

        appsink = self._pipeline.get_by_name("jpegsink")
        appsink.connect("new-sample", self._on_new_sample)

        bus = self._pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus_message)

    def _on_new_sample(self, appsink) -> int:
        sample = appsink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.ERROR
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.ERROR
        try:
            jpeg = bytes(mapinfo.data)
        finally:
            buf.unmap(mapinfo)
        with self._lock:
            self._latest = FrameInfo(jpeg=jpeg, captured_at=time.monotonic())
            self._frame_count += 1
        return Gst.FlowReturn.OK

    def _on_bus_message(self, bus, message) -> None:
        t = message.type
        if t == Gst.MessageType.ERROR:
            err, dbg = message.parse_error()
            log.error("gst error: %s | %s", err, dbg)
            self._restart_pipeline()
        elif t == Gst.MessageType.WARNING:
            warn, dbg = message.parse_warning()
            log.warning("gst warning: %s | %s", warn, dbg)
        elif t == Gst.MessageType.EOS:
            log.warning("gst end-of-stream — restarting pipeline")
            self._restart_pipeline()

    def _restart_pipeline(self) -> None:
        if self._stopping:
            return
        log.warning("restarting pipeline")
        try:
            self._pipeline.set_state(Gst.State.NULL)
            time.sleep(1.0)
            self._pipeline.set_state(Gst.State.PLAYING)
        except Exception:
            log.exception("pipeline restart failed")

    def _watchdog(self) -> None:
        # Watch for stalled frames and bounce the pipeline if frames
        # stop arriving for stall_timeout_s. This is gentler than the
        # legacy "os._exit(2)" pattern — a single Argus hiccup doesn't
        # take down the whole process.
        while not self._stopping:
            time.sleep(0.5)
            with self._lock:
                latest = self._latest
            now = time.monotonic()
            if latest is None:
                # No first frame yet. If startup is taking longer than
                # stall_timeout_s the pipeline is stuck (Argus failed
                # to open the sensor) — bounce it rather than looping
                # forever. Use 2× timeout to allow for normal start lag.
                if now - self._started_at > self.stall_timeout_s * 2:
                    log.warning(
                        "watchdog: no first frame after %.1fs — restarting",
                        now - self._started_at,
                    )
                    self._restart_pipeline()
                    time.sleep(2.0)
                continue
            age = now - latest.captured_at
            if age > self.stall_timeout_s:
                log.warning("watchdog: no frame for %.1fs — restarting", age)
                self._restart_pipeline()
                # Small grace period so we don't restart in a tight loop.
                time.sleep(2.0)
