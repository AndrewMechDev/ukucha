"""Adapter de Transport que simula el ESP32-S3 de campo real sin hardware.

Genera lineas de telemetria en el formato pipe-delimited real (ver
backend/schemas/uplink.py y appflores/esp32s3_firmware.ino) a ~10Hz, y
loguea los comandos de bajada recibidos -- **sin simular ack**, porque el
firmware real tampoco lo emite (fidelidad intencional: si el mock
respondiera con un ack inexistente, un desarrollo hecho contra el mock se
rompería al pasar a hardware real).

El video ya no viaja por este Transport (el ESP32-CAM real sirve su propio
stream HTTP MJPEG en un canal separado, ver backend/services/mjpeg_client.py
y backend/adapters/mock_camera.py para su equivalente simulado).
"""
from __future__ import annotations

import logging
import math
import queue
import random
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

_TELEMETRY_INTERVAL_S = 0.1  # ~10Hz, igual que el firmware real


class MockTransport:
    """Implementa el Protocol Transport generando trafico sintetico en un hilo aparte."""

    def __init__(self, seed: Optional[int] = None):
        rng = random.Random(42 if seed is None else seed)
        self._phase = rng.uniform(0.0, math.tau)
        self._sample_index = 0
        self._queue: "queue.Queue[bytes]" = queue.Queue()
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def open(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._feed_loop, daemon=True, name="MockTransportFeed")
        self._thread.start()
        logger.info("MockTransport iniciado (simulando ESP32-S3 de campo por UDP)")

    def close(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        logger.info("MockTransport detenido")

    def readline(self) -> Optional[bytes]:
        try:
            return self._queue.get(timeout=0.2)
        except queue.Empty:
            return None

    def write(self, data: bytes) -> int:
        """El firmware real no confirma comandos -- el mock tampoco, a
        proposito (ver docstring del modulo)."""
        try:
            text = data.decode("ascii").strip()
        except UnicodeDecodeError:
            text = repr(data)
        logger.info("MockTransport recibio comando: %s", text)
        return len(data)

    @property
    def is_open(self) -> bool:
        return self._running

    # -- generacion de trafico sintetico --------------------------------

    def _emit_telemetry(self) -> None:
        elapsed = self._sample_index * _TELEMETRY_INTERVAL_S
        self._sample_index += 1

        # One motion window drives both the digital PIR and correlated audio.
        motion_time = (elapsed + self._phase) % 14
        motion = math.sin(math.pi * motion_time / 3) if motion_time < 3 else 0.0
        pir = int(motion > 0.0)
        vol_l = 8 + 2 * math.sin(elapsed * 1.25) + 17 * motion
        vol_r = 9 + 2 * math.sin(elapsed * 1.25 + 0.4) + 14 * motion

        # Raw illustrative ADC counts, not gas concentration or safety limits.
        drift = math.sin(elapsed * 0.15 + self._phase)
        mq7_cycle = (elapsed + self._phase) % 26.0
        mq7_spike = math.sin(math.pi * (mq7_cycle - 4.0) / 5.0) if 4.0 <= mq7_cycle <= 9.0 else 0.0
        mq136_cycle = (elapsed + self._phase) % 34.0
        mq136_spike = math.sin(math.pi * (mq136_cycle - 15.0) / 5.0) if 15.0 <= mq136_cycle <= 20.0 else 0.0
        mq7 = round(840 + 70 * drift + 480 * mq7_spike)
        mq136 = round(520 + 45 * math.sin(elapsed * 0.15 + self._phase + 0.6) + 280 * mq136_spike)
        heading = elapsed * 0.045 + self._phase
        lat = -16.4090 + 0.00018 * math.sin(heading)
        lon = -71.5375 + 0.00018 * math.cos(heading)
        warmth = math.sin(elapsed * 0.08 + self._phase)
        temp = 22 + 1.8 * warmth
        press = 785 + 1.3 * math.cos(elapsed * 0.045 + self._phase)
        hum = 48 - 6 * warmth
        line = (f"A:{vol_l:.1f},{vol_r:.1f}|M:{mq7},{mq136}|P:{pir}|"
                f"G:{lat:.6f},{lon:.6f}|C:{temp:.2f},{press:.2f},{hum:.2f}\n")
        self._queue.put(line.encode("utf-8"))

    def _feed_loop(self) -> None:
        next_telemetry = time.monotonic()
        while self._running:
            now = time.monotonic()
            if now >= next_telemetry:
                self._emit_telemetry()
                next_telemetry = now + _TELEMETRY_INTERVAL_S
            time.sleep(0.01)
