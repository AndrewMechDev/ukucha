"""WebcamFeed: captures frames from a local camera via OpenCV and emits JPEG bytes.

Matches the MockCameraFeed / MjpegClient interface (`start()`, `stop()`, and
`on_frame(frame_id, jpeg_bytes, timestamp_ms)`).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional, Union

import cv2

logger = logging.getLogger(__name__)

FrameCallback = Callable[[int, bytes, int], None]

_RECONNECT_INITIAL_S = 1.0
_RECONNECT_MAX_S = 5.0


def _normalize_source(source: Union[int, str]) -> Union[int, str]:
    if isinstance(source, str) and source.strip().isdigit():
        return int(source.strip())
    return source


class WebcamFeed:
    """Reads frames from a local webcam/capture device on a background thread."""

    def __init__(
        self,
        on_frame: FrameCallback,
        source: Union[int, str] = 0,
        fps: float = 12.0,
        width: int = 1280,
        height: int = 720,
        jpeg_quality: int = 85,
    ) -> None:
        self._on_frame = on_frame
        self._source = _normalize_source(source)
        self._frame_interval_s = 1.0 / max(1.0, fps)
        self._width = max(160, width)
        self._height = max(120, height)
        self._jpeg_quality = max(10, min(100, jpeg_quality))
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._frame_id = 0

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True, name="WebcamFeed")
        self._thread.start()
        logger.info("WebcamFeed started (source=%r)", self._source)

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        logger.info("WebcamFeed stopped")

    def _run(self) -> None:
        backoff = _RECONNECT_INITIAL_S
        while self._running:
            had_frame = False
            try:
                had_frame = self._stream_once()
            except Exception as exc:
                if not self._running:
                    break
                logger.error("WebcamFeed error (source=%r): %s", self._source, exc)

            if not self._running:
                break
            backoff = _RECONNECT_INITIAL_S if had_frame else min(backoff * 2, _RECONNECT_MAX_S)
            time.sleep(backoff)

    def _stream_once(self) -> bool:
        cap = cv2.VideoCapture(self._source)
        if not cap.isOpened():
            cap.release()
            logger.warning("WebcamFeed could not open camera source=%r", self._source)
            return False

        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self._width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._height)
        had_frame = False
        encode_params = [cv2.IMWRITE_JPEG_QUALITY, self._jpeg_quality]

        try:
            while self._running:
                t0 = time.monotonic()
                ret, frame = cap.read()
                if not ret or frame is None:
                    logger.warning("WebcamFeed failed to read frame from source=%r", self._source)
                    break
                had_frame = True

                h, w = frame.shape[:2]
                if w > self._width:
                    scale = self._width / float(w)
                    frame = cv2.resize(
                        frame,
                        (self._width, max(1, int(round(h * scale)))),
                        interpolation=cv2.INTER_AREA,
                    )

                ok, buf = cv2.imencode(".jpg", frame, encode_params)
                if ok:
                    self._frame_id += 1
                    try:
                        self._on_frame(self._frame_id, buf.tobytes(), int(time.time() * 1000))
                    except Exception:
                        logger.exception("on_frame failed for webcam frame_id=%d", self._frame_id)

                elapsed = time.monotonic() - t0
                sleep_s = self._frame_interval_s - elapsed
                if sleep_s > 0:
                    time.sleep(sleep_s)
        finally:
            cap.release()

        return had_frame
