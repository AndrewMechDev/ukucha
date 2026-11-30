"""Shared presentation and conservative incident signals for webcam and JPEG input."""

from math import ceil, floor

import cv2
import numpy as np

from detectors.epp_detector import COL_EQUIP, COL_PERSON, _label_box
from detectors.rescue_detector import HAZARD_CLASSES


def _center(box):
    x1, y1, x2, y2 = box
    return (x1 + x2) / 2, (y1 + y2) / 2


def _inside(point, box):
    x, y = point
    x1, y1, x2, y2 = box
    return x1 <= x <= x2 and y1 <= y <= y2


def _iou(a, b):
    w = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    h = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    overlap = w * h
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - overlap
    return overlap / union if union > 0 else 0.0


def empty_ppe():
    return {"enabled": False, "persons": [], "bodyparts": [], "equipment": [], "n_epp": 0}


def empty_environment():
    return {"hazards": [], "civilians": [], "rescue_teams": [], "blocked": [], "accesses": [], "n_env": 0}


def _head_anchors(person, bodyparts):
    if person["head"] is not None:
        return [person["head"]]
    x1, y1, x2, y2 = person["bbox"]
    top = (x1, y1, x2, y1 + 0.35 * (y2 - y1))
    return [_center(box) for _, name, box in bodyparts
            if name in {"head", "face"} and _inside(_center(box), top)]


def _helmet_near_head(box, anchors):
    hx, hy = _center(box)
    width, height = box[2] - box[0], box[3] - box[1]
    return width > 0 and height > 0 and any(
        abs(x - hx) <= 0.55 * width and -0.25 * height <= y - hy <= 1.2 * height
        for x, y in anchors
    )


def helmet_associations(people, ppe):
    """Map accepted helmet observation indices to unambiguous person indices."""
    anchors = [_head_anchors(person, ppe["bodyparts"]) for person in people]
    associations = {}
    for index, (name, box, _) in enumerate(ppe["equipment"]):
        if name == "helmet":
            matches = [i for i, points in enumerate(anchors) if _helmet_near_head(box, points)]
            if len(matches) == 1:
                associations[index] = matches[0]
    return associations


def retry_helmet(frame, people, ppe, detector, confidence):
    """Return None if skipped, or whether one current-frame retry recovered a helmet."""
    if len(people) != 1 or len(ppe["persons"]) > 1 or any(
        name == "helmet" for name, _, _ in ppe["equipment"]
    ):
        return None
    person = people[0]
    parts = ppe["bodyparts"]
    anchors = _head_anchors(person, parts)
    if len(anchors) > 1:
        anchors = _head_anchors(person, [part for part in parts if part[1] == "head"])
    if len(anchors) != 1:
        return None

    h, w = frame.shape[:2]
    hx, hy = anchors[0]
    if not (0 <= hx < w and 0 <= hy < h and _inside((hx, hy), person["bbox"])):
        return None
    x1, y1, x2, y2 = person["bbox"]
    width, height = x2 - x1, y2 - y1
    half_width = min(max(32, 0.40 * width), 0.35 * w)
    above = min(max(32, 0.42 * height), 0.45 * h)
    below = min(max(16, 0.15 * height), 0.20 * h)
    left, right = max(0, floor(hx - half_width)), min(w, ceil(hx + half_width))
    top, bottom = max(0, floor(hy - above)), min(h, ceil(hy + below))
    if right - left < 32 or bottom - top < 32:
        return None

    candidates = []
    for name, (cx1, cy1, cx2, cy2), score in detector.predict_helmets(
        frame[top:bottom, left:right], confidence,
    ):
        box = (max(left, cx1 + left), max(top, cy1 + top),
               min(right, cx2 + left), min(bottom, cy2 + top))
        if name == "helmet" and score >= confidence and _helmet_near_head(box, anchors):
            candidates.append((name, box, score))
    if not candidates:
        return False
    ppe["equipment"].append(max(candidates, key=lambda candidate: candidate[2]))
    ppe["n_epp"] = len(ppe["equipment"])
    return True


class EquipmentTracker:
    """Assign display IDs by same-class overlap without suppressing observations."""

    MAX_AGE = 0.45
    MIN_IOU = 0.30

    def __init__(self):
        self._tracks = {}
        self._next_id = 1

    def update(self, equipment, now):
        self._tracks = {tid: obs for tid, obs in self._tracks.items()
                        if 0 <= now - obs[2] <= self.MAX_AGE}
        candidates = []
        for index, (name, box, _) in enumerate(equipment):
            for tid, (old_name, old_box, _) in self._tracks.items():
                if name == old_name:
                    overlap = _iou(box, old_box)
                    if overlap >= self.MIN_IOU:
                        candidates.append((-overlap, index, tid))

        matched = {}
        used = set()
        for _, index, tid in sorted(candidates):
            if index not in matched and tid not in used:
                matched[index] = tid
                used.add(tid)

        ids = []
        for index, (name, box, _) in enumerate(equipment):
            tid = matched.get(index)
            if tid is None:
                tid = self._next_id
                self._next_id += 1
            self._tracks[tid] = (name, tuple(box), now)
            ids.append(tid)
        return ids


class PersonOverlay:
    """Use one detector's IDs per mode, smoothing only the rendered rectangle."""

    def __init__(self, track_epp=False):
        self._visual_boxes = {}
        self._equipment_tracker = EquipmentTracker() if track_epp else None

    @staticmethod
    def people(fall_persons, ppe):
        if fall_persons is not None:
            return fall_persons
        return [
            {"pid": tid, "bbox": box, "estado": "POSTURA INDETERMINADA", "head": None,
             "modo": "insuficiente", "fall_alert": False}
            for tid, box in ppe["persons"]
        ]

    def draw(self, canvas, people, ppe, *, now=None):
        helmet_matches = helmet_associations(people, ppe)
        associated_helmets = set(helmet_matches.values())

        active_boxes = {}
        for index, person in enumerate(people):
            tid, box = person["pid"], person["bbox"]
            prior = self._visual_boxes.get(tid)
            if prior is not None and tid is not None and _iou(prior, box) >= 0.35:
                box = tuple(0.35 * old + 0.65 * new for old, new in zip(prior, box))
            if tid is not None:
                active_boxes[tid] = box
            label = f"Persona #{tid}" if tid is not None else "Persona"
            if person["fall_alert"]:
                label += " | Posible caida"
            else:
                label += f" | {person['estado']}"
            if index in associated_helmets:
                label += " | Casco detectado"
            elif ppe["enabled"]:
                label += " | Casco no verificable"
            _label_box(canvas, box, (0, 80, 240) if person["fall_alert"] else COL_PERSON, label)
        self._visual_boxes = active_boxes

        equipment = ppe["equipment"]
        ids = (self._equipment_tracker.update(equipment, now)
               if self._equipment_tracker is not None and now is not None else [None] * len(equipment))
        for (name, box, confidence), tid in zip(equipment, ids):
            label = {"helmet": "Casco", "glasses": "Lentes"}.get(name, f"EPP: {name}")
            if tid is not None:
                label += f" E{tid}"
            _label_box(canvas, box, COL_EQUIP, f"{label} {confidence:.0%}")
        return helmet_matches


def _rubble_mask(result, shape, confidence):
    mask = np.zeros(shape, dtype=np.uint8)
    if result is not None and result.boxes is not None and result.masks is not None:
        for box, polygon in zip(result.boxes, result.masks.xy):
            name = result.names[int(box.cls[0])]
            if name in HAZARD_CLASSES and float(box.conf[0]) >= confidence and len(polygon) >= 3:
                cv2.fillPoly(mask, [np.asarray(polygon, dtype=np.int32)], 1)
    return mask


def _coverage(mask, box):
    h, w = mask.shape
    x1, y1, x2, y2 = map(int, box)
    roi = mask[max(0, y1):min(h, max(0, y2)), max(0, x1):min(w, max(0, x2))]
    return float(roi.mean()) if roi.size else 0.0


class RescueObservations:
    """Require repeatable fresh human and rubble evidence, never PPE or box overlap alone."""

    _MAX_EVIDENCE_GAP = 2.0

    def __init__(self):
        self._previous_candidates = {}
        self._active = set()
        self._updated_at = None

    def update(self, canvas, now, people, ppe, result, fresh, confidence):
        if not fresh and self._updated_at is None:
            return []
        h, w = canvas.shape[:2]
        observations = {
            f"person:{p['pid']}": (p["bbox"], p)
            for p in people if p["pid"] is not None and p["modo"] == "parcial" and p["head"] is not None
        }
        human_boxes = [p["bbox"] for p in people] + [box for _, box in ppe["persons"]]
        for tid, name, box in ppe["bodyparts"]:
            x1, y1, x2, y2 = box
            if (tid is not None and name != "face" and 0 < x1 < x2 < w and 0 < y1 < y2 < h
                    and not any(_inside(_center(box), person_box) for person_box in human_boxes)):
                observations[f"part:{tid}:{name}"] = (box, None)

        if self._updated_at is None or now - self._updated_at > self._MAX_EVIDENCE_GAP:
            self._previous_candidates.clear()
            self._active.clear()
        if not fresh:
            # Skipped inference can only keep an existing ID while its human evidence persists.
            # Never draw or qualify an incident from cached mask coordinates.
            self._previous_candidates = {
                key: box for key, box in self._previous_candidates.items()
                if key in observations and _iou(box, observations[key][0]) >= 0.35
            }
            self._active.intersection_update(self._previous_candidates)
            return sorted(self._active)

        self._updated_at = now
        if result is None or result.masks is None:
            self._previous_candidates.clear()
            self._active.clear()
            return []
        mask = _rubble_mask(result, (h, w), confidence)
        marked = mask.astype(bool)
        if np.any(marked):
            tint = np.array((180, 60, 160), dtype=np.float32)
            canvas[marked] = (0.72 * canvas[marked] + 0.28 * tint).astype(np.uint8)
        candidates = {}
        for key, (box, person) in observations.items():
            if person is None:
                # A visible body part should straddle a debris boundary, not merely sit inside its box.
                has_evidence = 0.15 <= _coverage(mask, box) <= 0.70
            else:
                x1, y1, x2, y2 = box
                mid_y = (y1 + y2) / 2
                hx, hy = map(int, person["head"])
                has_evidence = (
                    0 < y1 < y2 < h and 0 < x1 < x2 < w
                    and 0 <= hx < w and 0 <= hy < h and not mask[hy, hx]
                    and _coverage(mask, (x1, y1, x2, mid_y)) < 0.15
                    and _coverage(mask, (x1, mid_y, x2, y2)) >= 0.35
                )
            if has_evidence:
                candidates[key] = box

        self._active = {
            key for key, box in candidates.items()
            if key in self._previous_candidates and _iou(box, self._previous_candidates[key]) >= 0.35
        }
        self._previous_candidates = candidates
        return sorted(self._active)
