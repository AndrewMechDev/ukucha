"""Shared presentation and conservative incident signals for webcam and JPEG input."""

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


class PersonOverlay:
    """Use one detector's IDs per mode, smoothing only the rendered rectangle."""

    def __init__(self):
        self._visual_boxes = {}

    @staticmethod
    def people(fall_persons, ppe):
        if fall_persons is not None:
            return fall_persons
        return [
            {"pid": tid, "bbox": box, "estado": "POSTURA INDETERMINADA", "head": None,
             "modo": "insuficiente", "fall_alert": False}
            for tid, box in ppe["persons"]
        ]

    def draw(self, canvas, people, ppe):
        heads = [box for _, name, box in ppe["bodyparts"] if name in {"head", "face"}]
        associated_helmets = set()
        for name, box, _ in ppe["equipment"]:
            if name != "helmet":
                continue
            hx, hy = _center(box)
            width, height = box[2] - box[0], box[3] - box[1]
            matches = []
            for index, person in enumerate(people):
                x1, y1, x2, y2 = person["bbox"]
                top = (x1, y1, x2, y1 + 0.35 * (y2 - y1))
                anchors = [person["head"]] if person["head"] is not None else [
                    _center(head) for head in heads if _inside(_center(head), top)
                ]
                if any(abs(x - hx) <= 0.55 * width and -0.25 * height <= y - hy <= 1.2 * height
                       for x, y in anchors):
                    matches.append(index)
            if len(matches) == 1:
                associated_helmets.add(matches[0])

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

        for name, box, confidence in ppe["equipment"]:
            label = "Casco" if name == "helmet" else f"EPP: {name}"
            _label_box(canvas, box, COL_EQUIP, f"{label} {confidence:.0%}")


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
        canvas[marked] = (0.72 * canvas[marked] + 0.28 * (180, 60, 160)).astype(np.uint8)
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
