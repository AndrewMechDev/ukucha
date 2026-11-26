"""Local webcam entry point for person, PPE and possible incident observations."""

import argparse
import queue
import threading
import time
from pathlib import Path

import cv2
import requests

from detectors.fall_detector import FallDetector
from detectors.epp_detector import EppDetector, CONF_VICTIM_DEFAULT, CONF_EPP_DEFAULT
from detectors.rescue_detector import RescueDetector, CONF_ENV_DEFAULT
from detectors.vision_overlay import PersonOverlay, RescueObservations, empty_ppe

COL_BLOCKED = (0, 0, 180)
COL_POSSIBLE_ENTRAPMENT = (180, 60, 160)


class ServerNotifier:
    """
    Envia eventos de deteccion a server.py (POST /api/deteccion) sin
    bloquear el loop de video. Corre en un hilo daemon aparte con una cola
    acotada (maxsize=20): si el server esta caido, lento, o no esta
    corriendo, los eventos simplemente se descartan — NUNCA se traba ni
    se propaga una excepcion hacia el loop principal de captura/deteccion.
    Deshabilitado por defecto (opt-in via --server-url).
    """

    def __init__(self, base_url, timeout=1.5):
        self.enabled = bool(base_url)
        self.timeout = timeout
        self._warned = False
        if self.enabled:
            self.url = f"{base_url.rstrip('/')}/api/deteccion"
            self._q = queue.Queue(maxsize=20)
            self._thread = threading.Thread(target=self._worker, daemon=True)
            self._thread.start()

    def send(self, event: dict):
        if not self.enabled:
            return
        try:
            self._q.put_nowait(event)
        except queue.Full:
            pass  # server lento: se descarta el evento, no se acumula lag

    def _worker(self):
        while True:
            event = self._q.get()
            try:
                requests.post(self.url, json=event, timeout=self.timeout)
            except requests.exceptions.RequestException as e:
                if not self._warned:
                    print(f"[server] No se pudo enviar evento a {self.url}: {e}")
                    print("[server] (¿server.py no esta corriendo? se silencian avisos futuros)")
                    self._warned = True


class WebcamStream:
    """Captura en hilo aparte para eliminar el lag."""

    def __init__(self, src=0):
        self.cap = cv2.VideoCapture(src)
        if not self.cap.isOpened():
            print(f"Error: No se pudo acceder a la camara con indice: {src}")
            self.running = False
            return
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        self.ret, self.frame = self.cap.read()
        self._lock = threading.Lock()
        self._frame_id = 0
        self._last_read_id = None
        self.running = True
        self.thread = threading.Thread(target=self.update, args=())
        self.thread.daemon = True
        self.thread.start()

    def update(self):
        while self.running:
            ret, frame = self.cap.read()
            if ret:
                with self._lock:
                    self.ret = ret
                    self.frame = frame
                    self._frame_id += 1
            time.sleep(0.005)

    def read(self):
        with self._lock:
            if self.frame is None or self._frame_id == self._last_read_id:
                return False, None
            self._last_read_id = self._frame_id
            return self.ret, self.frame.copy()

    def stop(self):
        self.running = False
        self.cap.release()


def pick_device():
    try:
        import torch
        return 0 if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


def draw_blocked_access(frame, blocked):
    """Draw X over blocked entry points."""
    for name, box, conf in blocked:
        x1, y1, x2, y2 = map(int, box)
        cv2.rectangle(frame, (x1, y1), (x2, y2), COL_BLOCKED, 2)
        cv2.line(frame, (x1, y1), (x2, y2), COL_BLOCKED, 2)
        cv2.line(frame, (x2, y1), (x1, y2), COL_BLOCKED, 2)
        nice = name.replace("_", " ")
        cv2.putText(frame, f"BLOQUEADO: {nice}", (x1, y1 - 8),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, COL_BLOCKED, 1)


def banner(frame, text, y, color=(255, 255, 255)):
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 2)
    cv2.rectangle(frame, (5, y - th - 6), (15 + tw, y + 4), (0, 0, 0), -1)
    cv2.putText(frame, text, (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cam", type=int, default=0)
    parser.add_argument("--conf-person", "--conf-victim", dest="conf_person", type=float,
                        default=CONF_VICTIM_DEFAULT, help="umbral para personas y partes corporales")
    parser.add_argument("--conf-epp", type=float, default=CONF_EPP_DEFAULT)
    parser.add_argument("--conf-env", type=float, default=CONF_ENV_DEFAULT)
    parser.add_argument("--env-every", type=int, default=5,
                        help="correr DRespNeT 1 de cada N frames (mas alto = mas FPS)")
    parser.add_argument("--route-frac", type=float, default=0.35,
                        help="opcion anterior sin efecto; no se infieren rutas de rescate")
    parser.add_argument("--show-all-epp", action="store_true")
    parser.add_argument("--no-fall", action="store_true", help="desactivar capa de caidas")
    parser.add_argument("--no-epp", action="store_true", help="desactivar capa de EPP")
    parser.add_argument("--no-rescue", action="store_true", help="desactivar capa de entorno/escombros")
    parser.add_argument("--server-url", type=str, default=None,
                        help="URL base de server.py (ej: http://localhost:8000) para enviar "
                             "eventos de deteccion. Si se omite, no se envia nada (default).")
    args = parser.parse_args()

    args.conf_person = max(0.0, min(1.0, args.conf_person))
    args.conf_epp = max(0.0, min(1.0, args.conf_epp))
    args.conf_env = max(0.0, min(1.0, args.conf_env))
    args.env_every = max(1, args.env_every)

    if args.no_fall and args.no_epp and args.no_rescue:
        print("ADVERTENCIA: todos los detectores estan desactivados "
              "(--no-fall --no-epp --no-rescue). Solo se mostrara la camara.")

    device = pick_device()
    print(f"Dispositivo: {'cuda:0' if device == 0 else device}")

    models_dir = Path(__file__).resolve().parent / "models"
    required_models = []
    if not args.no_fall:
        required_models.append(("yolov8n.pt", "fall detector"))
    if not args.no_epp:
        required_models.append(("epp_yolo8m.pt", "EPP detector"))
    if not args.no_rescue:
        required_models.append(("drespnet_best.pt", "rescue detector"))
    for fname, desc in required_models:
        if not (models_dir / fname).exists():
            print(f"ERROR: no se encontro models/{fname} (requerido por {desc}).")
            print(f"  Colocar el archivo en: {models_dir / fname}")
            return

    notifier = ServerNotifier(args.server_url)
    if notifier.enabled:
        print(f"Eventos de deteccion -> {notifier.url}")

    fall_detector = None if args.no_fall else FallDetector(device=device)
    epp_detector = None if args.no_epp else EppDetector(device=device)
    rescue_detector = None if args.no_rescue else RescueDetector(device=device)

    cam = WebcamStream(src=args.cam)
    if not cam.running:
        return

    window_name = "UKUCHA - Deteccion Integral (caidas + EPP + rescate)"
    cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(window_name, 1280, 720)

    prev_time = time.time()
    frame_idx = 0
    overlay = PersonOverlay()
    rescue_observations = RescueObservations()
    prev_alerta_caida = False
    prev_critica_caida = False
    prev_entrapment_ids = set()

    print("\nListo. Presiona 'q' para salir.")

    try:
        while True:
            ret, frame = cam.read()
            if not ret or frame is None:
                if cv2.waitKey(10) & 0xFF == ord('q'):
                    break
                continue
            frame_idx += 1
            h = frame.shape[0]
            now = time.monotonic()

            # Copia LIMPIA del frame de camara: se usa SOLO para inferencia en
            # los 3 modelos. 'frame' es el canvas que acumula las anotaciones
            # y es lo que finalmente se muestra. Si se infiere sobre un frame
            # ya dibujado (cajas/texto de un detector anterior), el modelo
            # siguiente interpreta esos pixeles como si fueran parte real de
            # la escena — degrada deteccion en cadena. Por eso cada detector
            # recibe infer_frame para inferir y frame (canvas) para dibujar.
            infer_frame = frame.copy()

            hay_alerta_caida = False
            hay_critica_caida = False
            fall_persons = None
            if fall_detector is not None:
                info_fall = fall_detector.process(
                    infer_frame, now, mostrar_landmarks=False, device=device,
                    canvas=frame, draw_people=False,
                )
                hay_alerta_caida = info_fall["hay_alerta"]
                hay_critica_caida = info_fall["hay_critica"]
                fall_persons = info_fall["personas"]

            fresh = rescue_detector is not None and (frame_idx - 1) % args.env_every == 0
            result = None
            blocked = []
            if fresh:
                result = rescue_detector.process(infer_frame, conf_env=args.conf_env)
                blocked = rescue_detector.extract_hazards(result, conf_env=args.conf_env)["blocked"]

            ppe = empty_ppe()
            if epp_detector is not None:
                ppe = epp_detector.process(
                    infer_frame, conf_victim=args.conf_person, conf_epp=args.conf_epp,
                    show_all_epp=args.show_all_epp, draw=False,
                )
            people = overlay.people(fall_persons, ppe)
            entrapment_ids = set(rescue_observations.update(
                frame, now, people, ppe, result, fresh, args.conf_env,
            ))
            overlay.draw(frame, people, ppe)
            if blocked:
                draw_blocked_access(frame, blocked)

            # Notificar al server SOLO en transiciones (borde de subida), no
            # cada frame — evita spam si el estado se mantiene por segundos
            if hay_critica_caida and not prev_critica_caida:
                notifier.send({"tipo": "caida_critica",
                               "detalle": "persona en el suelo por tiempo prolongado"})
            elif hay_alerta_caida and not prev_alerta_caida:
                notifier.send({"tipo": "caida_detectada"})
            prev_alerta_caida, prev_critica_caida = hay_alerta_caida, hay_critica_caida

            for incident_id in sorted(entrapment_ids - prev_entrapment_ids):
                notifier.send({"tipo": "posible_atrapamiento", "incident_id": incident_id,
                               "detalle": "Indicio visual compatible con atrapamiento"})
            prev_entrapment_ids = entrapment_ids

            now_wall = time.time()
            fps = 1.0 / max(now_wall - prev_time, 1e-6)
            prev_time = now_wall
            banner(frame, f"FPS: {fps:.1f}", 28, (0, 255, 0))
            banner(frame, f"PERSONAS: {len(people)}  EPP: {ppe['n_epp']}", 56)

            if hay_critica_caida:
                blink = int(now * 4) % 2 == 0
                if blink:
                    cv2.putText(frame, "!! EMERGENCIA !!", (30, h - 90),
                                cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 255), 3)
                    cv2.putText(frame, "PERSONA EN EL SUELO", (30, h - 55),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 255), 2)
            elif hay_alerta_caida:
                cv2.putText(frame, "POSIBLE CAIDA", (30, h - 60),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 3)

            if entrapment_ids:
                y_rb = h - 130 if hay_critica_caida else (h - 95 if hay_alerta_caida else h - 60)
                cv2.putText(frame, f"INDICIOS DE ATRAPAMIENTO: {len(entrapment_ids)}", (30, y_rb),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.8, COL_POSSIBLE_ENTRAPMENT, 2)

            cv2.putText(frame, "UKUCHA | 'q' salir", (10, h - 10),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (200, 200, 200), 1)

            cv2.imshow(window_name, frame)
            if cv2.waitKey(1) & 0xFF == ord('q'):
                break

    except KeyboardInterrupt:
        print("\nInterrumpido manualmente.")
    finally:
        print("Liberando recursos...")
        cam.stop()
        if fall_detector is not None:
            fall_detector.close()
        cv2.destroyAllWindows()
        print("Finalizado.")


if __name__ == "__main__":
    main()
