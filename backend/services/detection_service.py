"""Run shared vision observations on JPEG input, independent of its transport."""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from detectors.epp_detector import CONF_EPP_DEFAULT, CONF_VICTIM_DEFAULT, EppDetector
from detectors.fall_detector import FallDetector
from detectors.rescue_detector import CONF_ENV_DEFAULT, RescueDetector
from detectors.vision_overlay import PersonOverlay, RescueObservations, empty_environment, empty_ppe
from ukucha_detector import draw_blocked_access, pick_device

logger = logging.getLogger(__name__)

_JPEG_QUALITY = 85


class DetectionService:
    """Instancia los 3 detectores una sola vez y expone process_jpeg() para
    correr el pipeline completo sobre un frame JPEG reensamblado.

    No depende de FastAPI ni del enlace serial: recibe bytes JPEG crudos y
    devuelve un dict con los resultados de cada capa + el canvas anotado
    re-codificado. La adaptacion a un esquema de salida validado (Pydantic)
    para el WebSocket es responsabilidad de la capa API (Fase 4).
    """

    def __init__(
        self,
        device: Optional[object] = None,
        env_every: int = 5,
        conf_victim: float = CONF_VICTIM_DEFAULT,
        conf_epp: float = CONF_EPP_DEFAULT,
        conf_env: float = CONF_ENV_DEFAULT,
        route_frac: float = 0.35,  # Legacy argument; no automatic route inference.
        enable_fall: bool = True,
        enable_epp: bool = True,
        enable_rescue: bool = True,
        show_all_epp: bool = False,
    ):
        self.device = device if device is not None else pick_device()
        logger.info(
            "DetectionService: dispositivo=%s", "cuda:0" if self.device == 0 else self.device
        )

        self._check_models(enable_fall, enable_epp, enable_rescue)

        self.env_every = max(1, env_every)
        self.conf_victim = conf_victim
        self.conf_epp = conf_epp
        self.conf_env = conf_env
        self.show_all_epp = show_all_epp

        self.fall_detector = FallDetector(device=self.device) if enable_fall else None
        self.epp_detector = EppDetector(device=self.device) if enable_epp else None
        self.rescue_detector = RescueDetector(device=self.device) if enable_rescue else None

        self._frame_idx = 0
        self._overlay = PersonOverlay()
        self._rescue_observations = RescueObservations()
        logger.info("DetectionService listo (fall=%s epp=%s rescue=%s, env_every=%d)",
                    enable_fall, enable_epp, enable_rescue, self.env_every)

    @staticmethod
    def _check_models(enable_fall: bool, enable_epp: bool, enable_rescue: bool) -> None:
        models_dir = Path(__file__).resolve().parents[2] / "models"
        required = []
        if enable_fall:
            required.append(("yolov8n.pt", "fall detector"))
        if enable_epp:
            required.append(("epp_yolo8m.pt", "EPP detector"))
        if enable_rescue:
            required.append(("drespnet_best.pt", "rescue detector"))
        for fname, desc in required:
            path = models_dir / fname
            if not path.exists():
                raise FileNotFoundError(
                    f"No se encontro models/{fname} (requerido por {desc}). "
                    f"Colocar el archivo en: {path}"
                )

    def close(self) -> None:
        if self.fall_detector is not None:
            self.fall_detector.close()

    def process_jpeg(self, frame_id: int, jpeg_bytes: bytes, timestamp_ms: int) -> Optional[dict]:
        """Decodifica, corre el pipeline completo, y devuelve un dict con
        los resultados crudos de cada capa + el canvas anotado re-codificado
        a JPEG. None si el JPEG no se pudo decodificar."""
        frame = cv2.imdecode(np.frombuffer(jpeg_bytes, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            logger.warning("Frame %d: JPEG reensamblado no se pudo decodificar", frame_id)
            return None

        self._frame_idx += 1
        now = time.monotonic()

        # Copia limpia para inferencia; 'frame' es el canvas que acumula las
        # anotaciones de las 3 capas (mismo patron que ukucha_detector.py).
        infer_frame = frame.copy()

        fall_result = {"hay_alerta": False, "hay_critica": False, "personas": []}
        fall_persons = None
        if self.fall_detector is not None:
            fall_result = self.fall_detector.process(
                infer_frame, now, mostrar_landmarks=False, device=self.device,
                canvas=frame, draw_people=False,
            )
            fall_persons = fall_result["personas"]

        fresh = self.rescue_detector is not None and (self._frame_idx - 1) % self.env_every == 0
        env = empty_environment()
        result = None
        if fresh:
            result = self.rescue_detector.process(infer_frame, conf_env=self.conf_env)
            env.update(self.rescue_detector.extract_hazards(result, conf_env=self.conf_env))
            env["accesses"] = self.rescue_detector.extract_access(result, conf_env=self.conf_env)
            env["n_env"] = self.rescue_detector.count_detections(result)

        ppe = empty_ppe()
        if self.epp_detector is not None:
            ppe = self.epp_detector.process(
                infer_frame, conf_victim=self.conf_victim, conf_epp=self.conf_epp,
                show_all_epp=self.show_all_epp, draw=False,
            )

        people = self._overlay.people(fall_persons, ppe)
        entrapment_ids = self._rescue_observations.update(
            frame, now, people, ppe, result, fresh, self.conf_env,
        )
        self._overlay.draw(frame, people, ppe)
        if env["blocked"]:
            draw_blocked_access(frame, env["blocked"])

        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, _JPEG_QUALITY])
        if not ok:
            logger.warning(
                "Frame %d: no se pudo re-codificar el canvas anotado, se reenvia el original",
                frame_id,
            )
        annotated_jpeg = buf.tobytes() if ok else jpeg_bytes

        return {
            "frame_id": frame_id,
            "timestamp_ms": timestamp_ms,
            "annotated_jpeg": annotated_jpeg,
            "fall": fall_result,
            "people": people,
            "epp": ppe,
            "env": env,
            "fusion": {"possible_entrapment_ids": entrapment_ids},
        }


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    from backend.adapters.mock_camera import MockCameraFeed

    logger.info("Cargando DetectionService (puede tardar por la carga de los 3 modelos)...")
    t0 = time.monotonic()
    service = DetectionService(env_every=5)
    logger.info("DetectionService cargado en %.1fs", time.monotonic() - t0)

    stats = {"frames": 0, "recompute_env": 0, "total_latency_s": 0.0}

    def _on_frame_complete(frame_id: int, jpeg_bytes: bytes, timestamp_ms: int) -> None:
        t_start = time.monotonic()
        result = service.process_jpeg(frame_id, jpeg_bytes, timestamp_ms)
        latency = time.monotonic() - t_start
        if result is None:
            logger.error("Frame %d: process_jpeg devolvio None", frame_id)
            return
        stats["frames"] += 1
        stats["total_latency_s"] += latency
        img = cv2.imdecode(np.frombuffer(result["annotated_jpeg"], np.uint8), cv2.IMREAD_COLOR)
        ok_decode = img is not None
        logger.info(
            "Frame %d: %.0fms | personas=%d epp=%d | alerta_caida=%s critica=%s | "
            "env=%d possible_entrapments=%d | jpeg_anotado_valido=%s",
            frame_id, latency * 1000,
            len(result["people"]), result["epp"]["n_epp"],
            result["fall"]["hay_alerta"], result["fall"]["hay_critica"],
            result["env"]["n_env"], len(result["fusion"]["possible_entrapment_ids"]),
            ok_decode,
        )

    camera = MockCameraFeed(on_frame=_on_frame_complete, seed=3)
    camera.start()

    try:
        time.sleep(6.0)
    except KeyboardInterrupt:
        pass
    finally:
        camera.stop()
        service.close()
        avg_ms = (stats["total_latency_s"] / stats["frames"] * 1000) if stats["frames"] else 0.0
        logger.info(
            "Resumen: %d frames procesados, latencia promedio %.0fms/frame",
            stats["frames"], avg_ms,
        )
