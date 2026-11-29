import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


with patch.dict(sys.modules, {
    "cv2": ModuleType("cv2"),
    "numpy": ModuleType("numpy"),
    "requests": ModuleType("requests"),
    "ultralytics": SimpleNamespace(YOLO=Mock(side_effect=AssertionError("real model load"))),
    "detectors.fall_detector": SimpleNamespace(FallDetector=Mock()),
    "detectors.rescue_detector": SimpleNamespace(HAZARD_CLASSES=set(), CONF_ENV_DEFAULT=0.25,
                                                 RescueDetector=Mock()),
}):
    import ukucha_detector as runner


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.ultralytics_checks = SimpleNamespace(AUTOINSTALL=True)
        dependency = patch.dict(sys.modules, {
            "ultralytics.utils": SimpleNamespace(checks=self.ultralytics_checks),
        })
        dependency.start()
        self.addCleanup(dependency.stop)

    def test_sequential_eof_and_source_clock_fallback(self):
        frames = [object() for _ in range(4)]
        cap = Mock()
        cap.read.side_effect = [(True, frame) for frame in frames] + [(False, None)]
        positions = iter((0.0, 45.0, 45.0, 170.0))
        cap.get.side_effect = lambda prop: 25.0 if prop == "fps" else next(positions)
        fake_cv = SimpleNamespace(VideoCapture=Mock(return_value=cap), CAP_PROP_FPS="fps",
                                  CAP_PROP_POS_MSEC="pts", CAP_FFMPEG="ffmpeg")
        with patch.object(runner, "cv2", fake_cv):
            stream = runner.VideoReplay(Path("fixture.mp4"))
            try:
                for frame, timestamp in zip(frames, (0.0, 0.045, 0.085, 0.170)):
                    self.assertEqual(stream.read(), (True, frame))
                    self.assertAlmostEqual(stream.timestamp, timestamp)
                self.assertEqual(stream.read(), (False, None))
            finally:
                stream.stop()
        cap.release.assert_called_once()

    def test_open_failure_releases_capture(self):
        cap = Mock()
        cap.isOpened.return_value = False
        def open_local_file(path, backend):
            self.assertEqual(backend, "ffmpeg")
            self.assertEqual(os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"], "protocol_whitelist;file")
            return cap

        fake_cv = SimpleNamespace(VideoCapture=open_local_file, CAP_FFMPEG="ffmpeg")
        key = "OPENCV_FFMPEG_CAPTURE_OPTIONS"
        with patch.object(runner, "cv2", fake_cv), patch.dict(os.environ, {key: "original"}):
            with self.assertRaises(ValueError):
                runner.VideoReplay(Path("unreadable.mp4"))
            self.assertEqual(os.environ[key], "original")
        cap.release.assert_called_once()

    def test_invalid_timeline_does_not_use_processing_time(self):
        cap = Mock()
        cap.get.return_value = 0.0  # Neither a usable FPS nor increasing timestamps.
        cap.read.return_value = (True, object())
        fake_cv = SimpleNamespace(VideoCapture=Mock(return_value=cap), CAP_PROP_FPS="fps",
                                  CAP_PROP_POS_MSEC="pts", CAP_FFMPEG="ffmpeg")
        with patch.object(runner, "cv2", fake_cv):
            stream = runner.VideoReplay(Path("fixture.mp4"))
            try:
                self.assertTrue(stream.read()[0])
                with self.assertRaises(runner.ReplayError):
                    stream.read()
            finally:
                stream.stop()

    def test_headless_reads_all_frames_and_never_creates_notifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "private-input.mp4"
            video.touch()
            report = Path(tmp) / "summary.json"
            frame = Mock(shape=(10, 10, 3))
            cap = Mock()
            cap.read.side_effect = [(True, frame)] * 12 + [(False, None)]
            cap.get.side_effect = lambda prop: 25.0 if prop == "fps" else 0.0
            # Intentionally omit GUI operations from the fake module.
            fake_cv = SimpleNamespace(VideoCapture=Mock(return_value=cap), CAP_PROP_FPS="fps",
                                      CAP_PROP_POS_MSEC="pts", CAP_FFMPEG="ffmpeg", putText=Mock(),
                                      getTextSize=Mock(return_value=((1, 1), 0)), rectangle=Mock(),
                                      FONT_HERSHEY_SIMPLEX=0)
            with patch.object(runner, "cv2", fake_cv), patch.object(runner, "pick_device", return_value="cpu"), \
                    patch.object(runner, "WebcamStream", side_effect=AssertionError("webcam")), \
                    patch.object(runner, "ServerNotifier", side_effect=AssertionError("notifier")), \
                    redirect_stdout(io.StringIO()):
                runner.main(["--video", str(video), "--headless", "--profile-json", str(report),
                             "--no-fall", "--no-epp", "--no-rescue"])
            self.assertEqual(cap.read.call_count, 13)
            cap.release.assert_called_once()
            body = report.read_text(encoding="utf-8")
            payload = json.loads(body)
            self.assertEqual(payload["status"], "eof")
            self.assertEqual(payload["processed_frames"], 12)
            self.assertEqual(payload["sampled_frames"], 2)
            self.assertEqual(payload["stages"]["total"]["count"], 2)
            self.assertEqual(payload["models"], {})
            self.assertNotIn("private-input", body)

    def test_rejects_urls_unc_camera_mix_and_live_notifier_before_startup(self):
        for argv in (["--video", "https://example.test/a.mp4"],
                     ["--video", "\\\\example.test\\share\\a.mp4"],
                     ["--video", "a.mp4", "--cam", "0"],
                     ["--video", "a.mp4", "--server-url", "http://127.0.0.1:8000"],
                     ["--headless"], ["--profile-json", "summary.json"]):
            with self.subTest(argv=argv), patch.object(runner, "pick_device") as device, redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    runner.main(argv)
                self.assertEqual(error.exception.code, 2)
                device.assert_not_called()

    def test_rejects_unsafe_or_existing_report_before_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "input.mp4"
            video.touch()
            report = Path(tmp) / "existing.json"
            report.write_text("keep", encoding="utf-8")
            for output in (str(report), "//server/share/out.json", "NUL.json"):
                with self.subTest(output=output), patch.object(runner, "pick_device") as device, redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        runner.main(["--video", str(video), "--profile-json", output])
                    self.assertEqual(error.exception.code, 2)
                    device.assert_not_called()
            self.assertEqual(report.read_text(encoding="utf-8"), "keep")

    def test_selects_only_an_explicit_local_pt_with_fall_detection_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / "candidate.pt"
            checkpoint.touch()
            other_format = checkpoint.with_suffix(".onnx")
            other_format.touch()
            self.assertIsNone(runner.parse_args([]).person_model)
            self.assertEqual(runner.parse_args(["--person-model", str(checkpoint)]).person_model,
                             checkpoint.resolve())
            for invalid_args in ([str(other_format)], [str(checkpoint.with_suffix(".pt.missing"))],
                                 ["yolo26n-missing.pt"], ["https://example.test/candidate.pt"],
                                 [str(checkpoint), "--no-fall"]):
                with self.subTest(invalid_args=invalid_args), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        runner.parse_args(["--person-model", *invalid_args])
                    self.assertEqual(error.exception.code, 2)

    def test_replay_reports_selected_checkpoint_identity_without_private_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            checkpoint = directory / "candidate.pt"
            contents = b"inert checkpoint fixture"
            checkpoint.write_bytes(contents)
            video = directory / "private-replay.mp4"
            video.touch()
            report = directory / "result.json"
            frame = Mock(shape=(10, 10, 3))
            cap = Mock()
            cap.read.side_effect = [(True, frame)] * 11 + [(False, None)]
            cap.get.side_effect = lambda prop: 25.0 if prop == "fps" else 0.0
            fake_cv = SimpleNamespace(VideoCapture=Mock(return_value=cap), CAP_PROP_FPS="fps",
                                      CAP_PROP_POS_MSEC="pts", CAP_FFMPEG="ffmpeg", putText=Mock(),
                                      getTextSize=Mock(return_value=((1, 1), 0)), rectangle=Mock(),
                                      FONT_HERSHEY_SIMPLEX=0)
            detector = Mock(model=SimpleNamespace(task="detect", names={0: "person"}))
            detector.process.return_value = {"hay_alerta": False, "hay_critica": False, "personas": []}
            with patch.object(runner, "FallDetector", return_value=detector) as fall, \
                    patch.object(runner, "cv2", fake_cv), \
                    patch.object(runner, "pick_device", return_value="cpu"), redirect_stdout(io.StringIO()):
                runner.main(["--video", str(video), "--headless", "--profile-json", str(report),
                             "--person-model", str(checkpoint), "--no-epp", "--no-rescue"])
            fall.assert_called_once_with(model_path=str(checkpoint.resolve()), device="cpu")
            detector.close.assert_called_once()
            raw = report.read_text(encoding="utf-8")
            payload = json.loads(raw)
            self.assertEqual(payload["models"], {
                "person": {"name": "candidate.pt", "sha256": hashlib.sha256(contents).hexdigest()},
            })
            self.assertIn("ultralytics", payload["runtime"])
            self.assertNotIn(directory.name, raw)
            self.assertNotIn("private-replay", raw)

    def test_incompatible_experimental_model_stops_before_opening_camera(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / "candidate.pt"
            checkpoint.touch()
            detector = Mock(model=SimpleNamespace(task="detect", names={0: "vehicle", 1: "person"}))
            with patch.object(runner, "FallDetector", return_value=detector), \
                    patch.object(runner, "WebcamStream") as camera, \
                    patch.object(runner, "pick_device", return_value="cpu"), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(SystemExit, "clase 0.*person"):
                    runner.main(["--person-model", str(checkpoint), "--no-epp", "--no-rescue"])
            detector.close.assert_called_once()
            camera.assert_not_called()

    def test_experimental_load_failure_never_enables_ultralytics_auto_install(self):
        def incompatible_checkpoint(**kwargs):
            self.assertFalse(self.ultralytics_checks.AUTOINSTALL)
            raise ModuleNotFoundError("checkpoint module")

        with patch.object(runner, "FallDetector", side_effect=incompatible_checkpoint):
            with self.assertRaisesRegex(SystemExit, "entorno actual.*ModuleNotFoundError"):
                runner.make_person_detector(Path("candidate.pt"), "cpu", experimental=True)
        self.assertTrue(self.ultralytics_checks.AUTOINSTALL)

    def test_default_webcam_still_uses_yolov8n_without_hashing(self):
        detector = Mock()
        with patch.object(runner.Path, "is_file", return_value=True), \
                patch.object(runner, "FallDetector", return_value=detector) as fall, \
                patch.object(runner, "WebcamStream", return_value=Mock(running=False)), \
                patch.object(runner, "ServerNotifier", return_value=Mock(enabled=False)), \
                patch.object(runner, "model_provenance") as model_provenance, \
                patch.object(runner, "pick_device", return_value="cpu"), redirect_stdout(io.StringIO()):
            runner.main(["--no-epp", "--no-rescue"])
        path = Path(fall.call_args.kwargs["model_path"])
        self.assertEqual(path.parts[-2:], ("models", "yolov8n.pt"))
        model_provenance.assert_not_called()
        detector.close.assert_called_once()
