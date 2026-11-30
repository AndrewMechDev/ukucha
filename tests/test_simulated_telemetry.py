"""Verify the local simulation without sensor hardware or vision weights."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
from fastapi.testclient import TestClient

from backend.adapters.mock_transport import MockTransport
from backend.schemas.output import EnvState
from backend.schemas.uplink import TelemetryPacket
from backend.services.telemetry_store import TelemetryStore


class SimulatedTelemetryTests(unittest.TestCase):
    @staticmethod
    def _samples(seed):
        transport = MockTransport(seed=seed)
        samples = []
        for _ in range(400):
            transport._emit_telemetry()
            samples.append(TelemetryPacket.from_line(transport.readline().decode().strip()))
        return samples

    def test_seeded_readings_evolve_smoothly_and_keep_wire_units(self):
        samples = self._samples(13)
        self.assertEqual(samples, self._samples(13))
        self.assertNotEqual(samples, self._samples(14))
        self.assertEqual({sample.pir_detected for sample in samples}, {True, False})
        self.assertGreater(len({sample.gas.mq1 for sample in samples}), 10)
        self.assertGreater(len({sample.gas.mq2 for sample in samples}), 10)
        self.assertGreater(len({(sample.gps.lat, sample.gps.lon) for sample in samples}), 10)
        for sample in samples:
            self.assertTrue(0 <= sample.audio.vol_l <= 100)
            self.assertTrue(0 <= sample.audio.vol_r <= 100)
            self.assertTrue(0 < sample.gas.mq1 <= 4095)
            self.assertTrue(0 < sample.gas.mq2 <= 4095)
            self.assertTrue(0 <= sample.climate.humidity_pct <= 100)
            self.assertTrue(700 <= sample.climate.pressure_hpa <= 900)
            self.assertTrue(-90 <= sample.gps.lat <= 90)
            self.assertTrue(-180 <= sample.gps.lon <= 180)
        for previous, current in zip(samples, samples[1:]):
            self.assertLess(abs(current.climate.temp_c - previous.climate.temp_c), 0.1)
            self.assertLess(abs(current.gps.lat - previous.gps.lat), 0.00001)
            self.assertLess(abs(current.gps.lon - previous.gps.lon), 0.00001)

    def test_source_survives_missing_stale_and_fresh_readings(self):
        store = TelemetryStore(source="simulated", stale_after_s=5)
        self.assertTrue(store.get_env()["stale"])
        self.assertIsNone(store.get_env()["pir_detected"])
        self.assertEqual(EnvState(**store.get_env()).source, "simulated")
        self.assertEqual(EnvState(stale=True).source, "unknown")
        with patch("backend.services.telemetry_store.time.monotonic", return_value=10):
            store.update(self._samples(0)[0])
            self.assertFalse(store.get_env()["stale"])
            self.assertIsNotNone(store.get_env()["dust_ugm3"])
        with patch("backend.services.telemetry_store.time.monotonic", return_value=16):
            self.assertTrue(store.get_env()["stale"])
            self.assertEqual(EnvState(**store.get_env()).source, "simulated")

        hw_store = TelemetryStore(source="hardware", stale_after_s=5)
        hw_store.update(self._samples(0)[0])
        self.assertIsNone(hw_store.get_env()["dust_ugm3"])

    def test_websocket_demo_uses_only_local_simulation(self):
        forbidden = Mock(side_effect=AssertionError("real device, weights or service opened"))
        boundary_modules = {
            "ultralytics": SimpleNamespace(YOLO=forbidden),
            "detectors.fall_detector": SimpleNamespace(FallDetector=forbidden, MODELO_YOLO="default.pt"),
            "detectors.rescue_detector": SimpleNamespace(
                HAZARD_CLASSES=set(), CONF_ENV_DEFAULT=0.25, RescueDetector=forbidden,
            ),
            "backend.adapters.udp_transport": SimpleNamespace(UdpTransport=forbidden),
            "backend.services.mjpeg_client": SimpleNamespace(MjpegClient=forbidden),
            "backend.adapters.supabase_adapter": SimpleNamespace(SupabaseAdapter=forbidden),
        }
        with (
            patch.dict("sys.modules", boundary_modules),
            patch.dict(os.environ, {"UKUCHA_USE_MOCK": "1", "SUPABASE_URL": "https://example.invalid",
                                   "SUPABASE_KEY": "test-not-a-credential"}),
            patch("dotenv.load_dotenv"),
            patch.object(cv2, "VideoCapture", side_effect=forbidden),
        ):
            from backend.app import app

            with TestClient(app) as client, client.websocket_connect("/ws/stream") as websocket:
                message = websocket.receive_json()
                for _ in range(9):
                    if not message["env"]["stale"]:
                        break
                    message = websocket.receive_json()
                self.assertEqual(client.get("/health").json()["telemetry_source"], "simulated")
                self.assertEqual(message["env"]["source"], "simulated")
                self.assertFalse(message["env"]["stale"])
                self.assertGreater(message["env"]["gas"]["mq1"], 0)
                self.assertIsInstance(message["env"]["pir_detected"], bool)
                self.assertTrue(message["image_b64"].startswith("data:image/jpeg;base64,"))
                self.assertEqual(message["detections"], [])
        forbidden.assert_not_called()
