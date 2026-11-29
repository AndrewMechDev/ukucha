import io
import sys
import unittest
from contextlib import redirect_stdout
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


# Import with inert dependencies so no weights, GPU or webcam are accessed.
with patch.dict(sys.modules, {
    "cv2": ModuleType("cv2"),
    "numpy": ModuleType("numpy"),
    "requests": ModuleType("requests"),
    "ultralytics": SimpleNamespace(YOLO=Mock(side_effect=AssertionError("real model load"))),
    "detectors.fall_detector": SimpleNamespace(FallDetector=Mock()),
    "detectors.rescue_detector": SimpleNamespace(HAZARD_CLASSES=set(), CONF_ENV_DEFAULT=0.25,
                                                 RescueDetector=Mock()),
}):
    import detectors.vision_overlay as overlay_module
    from detectors.epp_detector import EppDetector
    from detectors.vision_overlay import EquipmentTracker, PersonOverlay, helmet_associations, retry_helmet
    from ukucha_detector import WebcamProfile, use_legacy_ppe_tracker


class FakeFrame:
    shape = (480, 640, 3)

    def __getitem__(self, crop):
        self.crop = crop
        return object()


class SimultaneousEquipmentTests(unittest.TestCase):
    def test_only_person_and_rescue_consumers_request_the_legacy_tracker(self):
        self.assertFalse(use_legacy_ppe_tracker(fall_enabled=True, rescue_enabled=False))
        self.assertTrue(use_legacy_ppe_tracker(fall_enabled=False, rescue_enabled=False))
        self.assertTrue(use_legacy_ppe_tracker(fall_enabled=True, rescue_enabled=True))
        self.assertTrue(use_legacy_ppe_tracker(fall_enabled=True, rescue_enabled=False, force=True))

    def test_current_boxes_are_not_gated_on_tracking_ids(self):
        detector = EppDetector.__new__(EppDetector)
        detector.device = "cpu"
        detector.model = Mock(names={1: "helmet", 2: "glasses"})
        detector.model.predict.return_value = [SimpleNamespace(boxes=[
            SimpleNamespace(cls=[1], conf=[0.60], xyxy=[[5, 2, 25, 21]]),
            SimpleNamespace(cls=[2], conf=[0.90], xyxy=[[9, 15, 20, 22]]),
            SimpleNamespace(cls=[1], conf=[0.72], xyxy=[[30, 4, 50, 25]]),
        ])]
        ppe = detector.process(object(), show_all_epp=True, track=False, draw=False)
        self.assertEqual(ppe["n_epp"], 3)
        detector.model.predict.assert_called_once()
        detector.model.track.assert_not_called()
        overlay = PersonOverlay(track_epp=True)
        with patch.object(overlay_module, "_label_box") as draw_box:
            overlay.draw(object(), [], ppe, now=1.0)
            labels = [call.args[3] for call in draw_box.call_args_list]
            draw_box.reset_mock()
            overlay.draw(object(), [], {**ppe, "equipment": []}, now=1.1)
            draw_box.assert_not_called()
        self.assertTrue(labels[0].startswith("Casco E1"))
        self.assertTrue(labels[1].startswith("Lentes E2"))
        self.assertTrue(labels[2].startswith("Casco E3"))

    def test_tracks_are_class_aware_one_to_one_and_expire(self):
        tracker = EquipmentTracker()
        first = ("helmet", (0, 0, 20, 20), 0.8)
        second = ("helmet", (5, 0, 25, 20), 0.8)
        lens = ("glasses", (0, 0, 20, 20), 0.9)
        self.assertEqual(tracker.update([first, second, lens], 1.0), [1, 2, 3])
        self.assertEqual(tracker.update([], 1.1), [])
        self.assertEqual(tracker.update([second, lens, first], 1.2), [2, 3, 1])
        self.assertEqual(tracker.update([first], 2.0), [4])


class HelmetTests(unittest.TestCase):
    def setUp(self):
        self.people = [{"bbox": (40, 0, 200, 380), "head": (120, 40)}]
        self.ppe = {"enabled": True, "persons": [], "bodyparts": [], "equipment": [], "n_epp": 0}

    def test_crop_clips_and_maps_coordinates(self):
        frame = FakeFrame()
        lenses = ("glasses", (100, 34, 140, 50), 0.84)
        self.ppe["equipment"].append(lenses)
        self.ppe["n_epp"] = 1
        # The fake detector returns crop-relative coordinates for a helmet.
        detector = Mock()
        detector.predict_helmets.side_effect = lambda crop, confidence: [
            ("helmet", (95 - frame.crop[1].start, 10, 145 - frame.crop[1].start, 40), 0.63)
        ]
        self.assertTrue(retry_helmet(frame, self.people, self.ppe, detector, 0.30))
        self.assertEqual(frame.crop[0].start, 0)
        self.assertEqual(self.ppe["equipment"], [lenses, ("helmet", (95, 10, 145, 40), 0.63)])
        self.assertEqual(self.ppe["n_epp"], 2)
        detector.predict_helmets.assert_called_once()

    def test_no_retry_if_helmet_accepted_or_context_ambiguous(self):
        detector = Mock()
        self.ppe["equipment"] = [("helmet", (250, 10, 300, 40), 0.70)]
        self.assertIsNone(retry_helmet(FakeFrame(), self.people, self.ppe, detector, 0.30))
        self.ppe["equipment"] = []
        self.assertIsNone(retry_helmet(FakeFrame(), self.people * 2, self.ppe, detector, 0.30))
        self.people[0]["head"] = None
        self.assertIsNone(retry_helmet(FakeFrame(), self.people, self.ppe, detector, 0.30))
        detector.predict_helmets.assert_not_called()

    def test_helmet_detection_does_not_imply_association(self):
        self.ppe["equipment"] = [("helmet", (90, 10, 150, 40), 0.62),
                                 ("helmet", (250, 10, 300, 40), 0.56)]
        self.assertEqual(helmet_associations(self.people, self.ppe), {0: 0})
        self.assertEqual(helmet_associations(self.people * 2, self.ppe), {})

    def test_prediction_only_applies_class_and_same_confidence(self):
        def box(cls, conf):
            return SimpleNamespace(cls=[cls], conf=[conf], xyxy=[[1, 2, 3, 4]])

        detector = EppDetector.__new__(EppDetector)
        detector.device = "cpu"
        detector.model = Mock(names={4: "helmet", 7: "gloves"})
        detector.model.predict.return_value = [SimpleNamespace(boxes=[
            box(4, 0.29), box(4, 0.32), box(7, 0.90),
        ])]
        self.assertEqual(detector.predict_helmets(object(), 0.30), [("helmet", (1, 2, 3, 4), 0.32)])
        self.assertEqual(detector.model.predict.call_args.kwargs["classes"], [4])
        self.assertEqual(detector.model.predict.call_args.kwargs["conf"], 0.30)
        detector.model.track.assert_not_called()

    def test_out_of_region_or_low_confidence_crop_cannot_change_status(self):
        frame = FakeFrame()
        detector = Mock()
        detector.predict_helmets.return_value = [
            ("helmet", (1, 1, 20, 20), 0.90),
            ("helmet", (38, 10, 88, 40), 0.29),
        ]
        self.assertFalse(retry_helmet(frame, self.people, self.ppe, detector, 0.30))
        self.assertEqual(self.ppe["equipment"], [])
        self.assertEqual(self.ppe["n_epp"], 0)

    def test_profile_distinguishes_misses_and_unassociated_boxes(self):
        profile = WebcamProfile()
        stage_times = (5., 7., None, None, 1., 14.)
        for _ in range(10):
            profile.record(stage_times, 1, 1, 1, 1, None)
        profile.record(stage_times, 0, 0, 0, 1, None)
        profile.record(stage_times, 1, 1, 0, 1, None, ["helmet"])
        profile.record((5., 7., 3., None, 1., 17.), 0, 1, 1, 1, True,
                       ["helmet", "glasses", "glasses"])
        metrics = profile.summary()
        self.assertEqual(metrics["processed_frames"], 13)
        self.assertEqual(metrics["warmup_frames_skipped"], 10)
        self.assertEqual(metrics["stages"]["total"], {"count": 3, "p50_ms": 14., "p95_ms": 17.})
        self.assertEqual(metrics["ppe"]["helmet_and_glasses_frames"], 1)
        self.assertEqual(metrics["ppe"]["accepted_boxes_by_class"], {"helmet": 2, "glasses": 2})
        out = io.StringIO()
        with redirect_stdout(out):
            profile.print_summary()
        summary = out.getvalue()
        self.assertIn("3 cuadros", summary)
        self.assertIn("Sin caja de casco en cuadro completo: 2", summary)
        self.assertIn("Sin caja aceptada al final: 1", summary)
        self.assertIn("Con caja, sin asociar a alguien: 1", summary)
        self.assertIn("Con casco asociado: 1", summary)
        self.assertIn("Reintentos: 1; cascos recuperados: 1", summary)
        self.assertIn("Cuadros con casco y lentes simultaneos: 1", summary)
        self.assertIn("glasses=2", summary)
