"""Verify local WebcamFeed and browser /ws/camera ingest without hardware."""
import base64
import os
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from fastapi.testclient import TestClient

from backend.adapters.webcam_feed import WebcamFeed


def _boundary_stubs():
    forbidden = Mock(side_effect=AssertionError("unexpected ML/hardware load"))
    return {
        "ultralytics": SimpleNamespace(YOLO=forbidden),
        "detectors.epp_detector": SimpleNamespace(
            CONF_EPP_DEFAULT=0.30, CONF_VICTIM_DEFAULT=0.50, EppDetector=forbidden,
        ),
        "detectors.fall_detector": SimpleNamespace(FallDetector=forbidden, MODELO_YOLO="default.pt"),
        "detectors.rescue_detector": SimpleNamespace(
            HAZARD_CLASSES={"rubble"}, CONF_ENV_DEFAULT=0.25, RescueDetector=forbidden,
        ),
        "detectors.vision_overlay": SimpleNamespace(
            PersonOverlay=lambda: SimpleNamespace(
                people=lambda *_a: [],
                draw=lambda *_a: None,
            ),
            RescueObservations=lambda: SimpleNamespace(update=lambda *_a: []),
            empty_environment=lambda: {
                "hazards": [], "civilians": [], "blocked": [], "rescue_teams": [], "accesses": [], "n_env": 0,
            },
            empty_ppe=lambda: {"equipment": [], "n_epp": 0},
        ),
        "ukucha_detector": SimpleNamespace(
            draw_blocked_access=lambda *_a: None,
            pick_device=lambda: "cpu",
        ),
    }


class _FakeCapture:
    def __init__(self, frame):
        self._frame = frame
        self.released = False
        self.props = {}

    def isOpened(self):
        return True

    def set(self, prop, value):
        self.props[prop] = value
        return True

    def read(self):
        return True, self._frame.copy()

    def release(self):
        self.released = True


class WebcamFeedTests(unittest.TestCase):
    def test_webcam_feed_normalizes_index_resizes_and_releases(self):
        wide_frame = np.full((720, 1280, 3), (20, 180, 40), dtype=np.uint8)
        fake_cap = _FakeCapture(wide_frame)
        captured = []
        done = threading.Event()

        def on_frame(frame_id, jpeg_bytes, timestamp_ms):
            captured.append((frame_id, jpeg_bytes, timestamp_ms))
            done.set()

        with patch("backend.adapters.webcam_feed.cv2.VideoCapture", return_value=fake_cap) as vc:
            feed = WebcamFeed(on_frame=on_frame, source="0", fps=30.0, width=640, height=480)
            feed.start()
            self.assertTrue(done.wait(timeout=2.0))
            feed.stop()

        vc.assert_called_with(0)
        self.assertTrue(fake_cap.released)
        frame_id, jpeg_bytes, timestamp_ms = captured[0]
        self.assertEqual(frame_id, 1)
        self.assertGreater(timestamp_ms, 0)
        self.assertTrue(jpeg_bytes.startswith(b"\xff\xd8"))
        decoded = cv2.imdecode(np.frombuffer(jpeg_bytes, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(decoded.shape[:2], (360, 640))


class BrowserAndAppCameraTests(unittest.TestCase):
    def test_camera_source_resolution_supports_webcam_and_browser(self):
        with patch.dict(sys.modules, _boundary_stubs()), patch.dict(os.environ, {"UKUCHA_USE_MOCK": "1"}):
            sys.modules.pop("backend.app", None)
            sys.modules.pop("backend.services.detection_service", None)
            from backend.app import _build_camera_source

            webcam, label = _build_camera_source(True, lambda *_args: None)
            self.assertEqual(label, "mock")
            self.assertIsNotNone(webcam)

            with patch.dict(os.environ, {"UKUCHA_CAM_SOURCE": "webcam:1"}):
                webcam, label = _build_camera_source(True, lambda *_args: None)
                self.assertIsInstance(webcam, WebcamFeed)
                self.assertEqual(label, "webcam:1")

            with patch.dict(os.environ, {"UKUCHA_CAM_SOURCE": "invalid"}):
                with self.assertRaises(ValueError):
                    _build_camera_source(True, lambda *_args: None)

    def test_browser_camera_websocket_streams_frames_to_dashboard(self):
        green = np.full((120, 160, 3), (0, 220, 0), dtype=np.uint8)
        ok, buf = cv2.imencode(".jpg", green)
        self.assertTrue(ok)
        jpeg_bytes = buf.tobytes()

        with (
            patch.dict(sys.modules, _boundary_stubs()),
            patch.dict(os.environ, {"UKUCHA_USE_MOCK": "1", "UKUCHA_CAM_SOURCE": "browser"}),
        ):
            sys.modules.pop("backend.app", None)
            sys.modules.pop("backend.services.detection_service", None)
            from backend.app import create_app

            app = create_app()
            with (
                TestClient(app) as client,
                client.websocket_connect("/ws/stream") as stream_ws,
                client.websocket_connect("/ws/camera") as cam_ws,
            ):
                health = client.get("/health").json()
                self.assertEqual(health["camera_source"], "browser")
                self.assertTrue(health["browser_camera_connected"])

                cam_ws.send_bytes(b"not-a-jpeg")
                cam_ws.send_bytes(jpeg_bytes)
                msg = stream_ws.receive_json()

        self.assertEqual(msg["env"]["source"], "simulated")
        self.assertTrue(msg["image_b64"].startswith("data:image/jpeg;base64,"))
        raw = base64.b64decode(msg["image_b64"].split(",", 1)[1])
        decoded = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(decoded.shape[:2], (120, 160))
        self.assertGreater(int(decoded[60, 80, 1]), 180)
        self.assertLess(int(decoded[60, 80, 0]), 40)

    def test_rescue_observations_blends_rubble_mask_without_type_error(self):
        stubs = _boundary_stubs()
        stubs["detectors.epp_detector"] = SimpleNamespace(
            COL_EQUIP=(0, 200, 200),
            COL_PERSON=(200, 200, 0),
            _label_box=lambda *_a: None,
        )
        with patch.dict(sys.modules, stubs):
            sys.modules.pop("detectors.vision_overlay", None)
            from detectors.vision_overlay import RescueObservations

            canvas = np.zeros((100, 100, 3), dtype=np.uint8)
            box = SimpleNamespace(cls=[0], conf=[0.9])
            poly = np.array([[10, 10], [50, 10], [50, 50], [10, 50]], dtype=np.float32)
            fake_result = SimpleNamespace(
                boxes=[box],
                masks=SimpleNamespace(xy=[poly]),
                names={0: "rubble"},
            )
            obs = RescueObservations()
            ids = obs.update(
                canvas,
                now=1.0,
                people=[],
                ppe={"persons": [], "bodyparts": [], "equipment": [], "enabled": False},
                result=fake_result,
                fresh=True,
                confidence=0.25,
            )

        self.assertEqual(ids, [])
        self.assertTrue(np.array_equal(canvas[30, 30], np.array([50, 16, 44], dtype=np.uint8)))

    def test_show_all_epp_defaults_enabled_and_can_be_disabled(self):
        with patch.dict(sys.modules, _boundary_stubs()), patch.dict(os.environ, {"UKUCHA_USE_MOCK": "1"}):
            sys.modules.pop("backend.app", None)
            sys.modules.pop("backend.services.detection_service", None)
            from backend.app import create_app

            with patch("backend.app.DetectionService") as ds_cls:
                create_app()
                self.assertTrue(ds_cls.call_args.kwargs["show_all_epp"])

            with patch.dict(os.environ, {"UKUCHA_SHOW_ALL_EPP": "0"}):
                with patch("backend.app.DetectionService") as ds_cls:
                    create_app()
                    self.assertFalse(ds_cls.call_args.kwargs["show_all_epp"])

            with patch.dict(os.environ, {"UKUCHA_ENABLE_VISION": "1", "UKUCHA_ENABLE_RESCUE": "0"}):
                with patch("backend.app.DetectionService") as ds_cls, patch("backend.app._warmup"):
                    create_app()
                    self.assertTrue(ds_cls.call_args.kwargs["enable_fall"])
                    self.assertTrue(ds_cls.call_args.kwargs["enable_epp"])
                    self.assertFalse(ds_cls.call_args.kwargs["enable_rescue"])

