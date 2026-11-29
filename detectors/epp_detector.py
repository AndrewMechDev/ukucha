"""SH17 person, body-part and PPE observations; no incident or role inference."""
from pathlib import Path

import cv2
from ultralytics import YOLO

MODELO_EPP = str(Path(__file__).resolve().parents[1] / "models" / "epp_yolo8m.pt")

PERSON_CLASS = "person"
BODYPART = {"head", "face", "hands", "foot"}
PRIMARY_EQUIP = {"helmet", "safety-vest", "safety-suit", "medical-suit"}
EQUIP_OTHER = {"gloves", "face-mask", "face-guard", "glasses", "shoes", "ear-mufs"}

COL_PERSON = (230, 180, 40)
COL_EQUIP = (0, 165, 255)

CONF_VICTIM_DEFAULT = 0.25  # Legacy argument name; applies to people and body parts.
CONF_EPP_DEFAULT = 0.30


def _box_id(b):
    """Devuelve el track id de una box, o None si el tracker no lo asigno."""
    if getattr(b, "id", None) is None:
        return None
    try:
        return int(b.id[0])
    except Exception:
        return None


def _label_box(frame, box, color, text):
    x1, y1, x2, y2 = map(int, box)
    cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
    label_y = max(0, y1 - th - 6)
    cv2.rectangle(frame, (x1, label_y), (x1 + tw + 4, label_y + th + 6), color, -1)
    cv2.putText(frame, text, (x1 + 2, label_y + th + 2),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)


class EppDetector:
    """Run SH17 with optional ByteTrack; callers can render shared overlays."""

    def __init__(self, model_path=MODELO_EPP, device=None):
        self.model = YOLO(model_path)
        if device is not None:
            self.model.to(device)
        self.device = device

    def equipment_classes(self, show_all_epp=False):
        enabled = PRIMARY_EQUIP | EQUIP_OTHER if show_all_epp else PRIMARY_EQUIP
        return enabled.intersection(self.model.names.values())

    def predict_helmets(self, crop, confidence):
        """Use a dedicated, untracked instance for crop-relative detections."""
        names = self.model.names
        helmet_ids = [class_id for class_id, name in names.items() if name == "helmet"]
        if not helmet_ids:
            return []
        results = self.model.predict(crop, classes=helmet_ids, conf=confidence,
                                     device=self.device, verbose=False)
        if not results or results[0].boxes is None:
            return []
        return [
            ("helmet", tuple(map(float, box.xyxy[0])), float(box.conf[0]))
            for box in results[0].boxes
            if int(box.cls[0]) in helmet_ids and float(box.conf[0]) >= confidence
        ]

    def process(self, infer_frame, conf_victim=CONF_VICTIM_DEFAULT,
                conf_epp=CONF_EPP_DEFAULT, show_all_epp=False, track=True,
                canvas=None, draw=True):
        """
        infer_frame: frame LIMPIO usado unicamente para inferencia. No debe
            llegar con anotaciones de otros detectores dibujadas encima.
        canvas: frame donde se dibujan las cajas. Si es None, se usa
            infer_frame (uso standalone).
        """
        if canvas is None:
            canvas = infer_frame

        if track:
            results = self.model.track(
                infer_frame, persist=True, conf=min(conf_victim, conf_epp),
                device=self.device, verbose=False, tracker="bytetrack.yaml",
            )
        else:
            results = self.model.predict(
                infer_frame, conf=min(conf_victim, conf_epp),
                device=self.device, verbose=False,
            )

        result = results[0] if results else None
        names = self.model.names
        enabled_equipment = PRIMARY_EQUIP | EQUIP_OTHER if show_all_epp else PRIMARY_EQUIP

        persons, parts, equip = [], [], []
        if result is not None and result.boxes is not None:
            for b in result.boxes:
                conf = float(b.conf[0])
                name = names.get(int(b.cls[0]), str(int(b.cls[0])))
                xyxy = [float(v) for v in b.xyxy[0]]
                tid = _box_id(b)
                if name == PERSON_CLASS and conf >= conf_victim:
                    persons.append((tid, xyxy))
                elif name in BODYPART and conf >= conf_victim:
                    parts.append((tid, name, xyxy))
                elif conf >= conf_epp and name in enabled_equipment:
                    equip.append((name, xyxy, conf))

        if draw:
            for tid, box in persons:
                _label_box(canvas, box, COL_PERSON, f"Persona #{tid}" if tid is not None else "Persona")
            for name, box, conf in equip:
                _label_box(canvas, box, COL_EQUIP, f"EPP: {name} {conf:.0%}")

        return {"enabled": True, "persons": persons, "bodyparts": parts, "equipment": equip, "n_epp": len(equip)}


def _standalone_main():
    """Prueba independiente: solo capa EPP con webcam."""
    import time

    print("Cargando EppDetector (yolo8m.pt)...")
    detector = EppDetector()
    cap = cv2.VideoCapture(0)
    if not cap.isOpened():
        print("ERROR: no se pudo abrir la camara.")
        return

    print("Presiona 'q' para salir.")
    prev_time = time.time()
    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            info = detector.process(frame)
            now = time.time()
            fps = 1.0 / max(now - prev_time, 1e-6)
            prev_time = now
            cv2.putText(frame, f"FPS: {fps:.1f}  Personas: {len(info['persons'])}  EPP: {info['n_epp']}",
                        (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)
            cv2.imshow("EPP Detector (standalone)", frame)
            if cv2.waitKey(1) & 0xFF == ord('q'):
                break
    finally:
        cap.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    _standalone_main()
