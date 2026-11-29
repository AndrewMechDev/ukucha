"""Local webcam and clip replay for person, PPE and possible incident observations."""

import argparse
import hashlib
import json
import os
import platform
import queue
import re
import threading
import time
from collections import Counter, deque
from importlib.metadata import PackageNotFoundError, version
from math import ceil, isfinite
from pathlib import Path, PureWindowsPath

import cv2
import requests

from detectors.fall_detector import FallDetector
from detectors.epp_detector import EppDetector, CONF_VICTIM_DEFAULT, CONF_EPP_DEFAULT
from detectors.rescue_detector import RescueDetector, CONF_ENV_DEFAULT
from detectors.vision_overlay import PersonOverlay, RescueObservations, empty_ppe, retry_helmet

COL_BLOCKED = (0, 0, 180)
COL_POSSIBLE_ENTRAPMENT = (180, 60, 160)
HELMET_RETRY_EVERY = 3


class WebcamProfile:
    """Keep the latest 600 processed frames after warm-up; never retain images or IDs."""

    WARMUP_FRAMES = 10
    WINDOW_FRAMES = 600
    STAGE_KEYS = ("person_pose", "full_frame_ppe", "helmet_retry", "rescue", "fusion_draw", "total")
    STAGES = ("Persona+pose", "EPP cuadro", "Reintento casco (solo intentos)",
              "Rescate", "Fusion+dibujo", "Procesamiento total")

    def __init__(self):
        self._frames = deque(maxlen=self.WINDOW_FRAMES)
        self._processed = 0

    def record(self, milliseconds, full_helmets, final_helmets, matches, people, retry, equipment_names=()):
        self._processed += 1
        if self._processed <= self.WARMUP_FRAMES:
            return
        self._frames.append((milliseconds, full_helmets, final_helmets, matches, people, retry,
                             Counter(equipment_names)))

    def summary(self):
        stages = {}
        for index, key in enumerate(self.STAGE_KEYS):
            samples = sorted(row[0][index] for row in self._frames if row[0][index] is not None)
            count = len(samples)
            stages[key] = {"count": count,
                           "p50_ms": samples[ceil(0.50 * count) - 1] if count else None,
                           "p95_ms": samples[ceil(0.95 * count) - 1] if count else None}
        warmup = min(self.WARMUP_FRAMES, self._processed)
        ppe_rows = [row for row in self._frames if row[1] is not None]
        rows = [row for row in ppe_rows if row[4] > 0]
        totals = Counter()
        for row in ppe_rows:
            totals.update(row[6])
        return {
            "processed_frames": self._processed,
            "sampled_frames": len(self._frames),
            "warmup_frames_skipped": warmup,
            "window_limit_frames": self.WINDOW_FRAMES,
            "window_truncated": self._processed - warmup > len(self._frames),
            "stages": stages,
            "ppe": {
                "frames_with_people": len(rows),
                "no_full_frame_helmet": sum(not row[1] for row in rows),
                "no_accepted_helmet": sum(not row[2] for row in rows),
                "unassociated_helmet": sum(row[2] > 0 and row[3] == 0 for row in rows),
                "associated_helmet": sum(row[3] > 0 for row in rows),
                "retry_attempts": sum(row[5] is not None for row in ppe_rows),
                "retried_helmets": sum(row[5] is True for row in ppe_rows),
                "helmet_and_glasses_frames": sum('helmet' in row[6] and 'glasses' in row[6] for row in ppe_rows),
                "accepted_boxes_by_class": dict(sorted(totals.items())),
            } if ppe_rows else None,
        }

    def print_summary(self):
        summary = self.summary()
        print(f"\nPerfil local: {summary['sampled_frames']} cuadros (sin los primeros {self.WARMUP_FRAMES}).")
        if not summary["sampled_frames"]:
            return
        print("Latencia de procesamiento; no incluye espera de captura ni despliegue de pantalla.")
        for key, name in zip(self.STAGE_KEYS, self.STAGES):
            stats = summary["stages"][key]
            if stats["count"]:
                print(f"  {name}: p50={stats['p50_ms']:.1f} ms p95={stats['p95_ms']:.1f} ms (n={stats['count']})")
        ppe = summary["ppe"]
        if ppe is None:
            return
        print(f"Cuadros con personas: {ppe['frames_with_people']} (observaciones, no exactitud):")
        print(f"  Sin caja de casco en cuadro completo: {ppe['no_full_frame_helmet']}")
        print(f"  Sin caja aceptada al final: {ppe['no_accepted_helmet']}")
        print(f"  Con caja, sin asociar a alguien: {ppe['unassociated_helmet']}")
        print(f"  Con casco asociado: {ppe['associated_helmet']}")
        print(f"Reintentos: {ppe['retry_attempts']}; cascos recuperados: {ppe['retried_helmets']}")
        print(f"Cuadros con casco y lentes simultaneos: {ppe['helmet_and_glasses_frames']}")
        print("Cajas aceptadas por clase (no objetos unicos): "
              + (", ".join(f"{name}={count}" for name, count in ppe["accepted_boxes_by_class"].items()) or "ninguna"))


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


class ReplayError(ValueError):
    """The file could not supply a usable clip or media timeline."""


class VideoReplay:
    """Decode a local clip synchronously, maintaining time in the source domain."""

    def __init__(self, path):
        # Keep the decoder on local files, even if a container is a playlist.
        ffmpeg_options = "OPENCV_FFMPEG_CAPTURE_OPTIONS"
        previous = os.environ.get(ffmpeg_options)
        os.environ[ffmpeg_options] = "protocol_whitelist;file"
        try:
            self.cap = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
        finally:
            if previous is None:
                os.environ.pop(ffmpeg_options, None)
            else:
                os.environ[ffmpeg_options] = previous
        try:
            if not self.cap.isOpened():
                raise ReplayError("No se pudo abrir el video local.")
            fps = self.cap.get(cv2.CAP_PROP_FPS)
            self.fps = fps if isfinite(fps) and 0.1 <= fps <= 1000 else None
        except Exception:
            self.stop()
            raise
        self.timestamp = None
        self.fallback_frames = 0

    def read(self):
        ret, frame = self.cap.read()
        if not ret or frame is None:
            return False, None
        position = self.cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0
        if isfinite(position) and position >= 0 and (self.timestamp is None or position > self.timestamp):
            self.timestamp = position
        elif self.timestamp is None:
            # The first frame can start at zero even if the decoder omits its timestamp.
            self.timestamp = 0.0
            self.fallback_frames += 1
        elif self.fps is not None:
            self.timestamp += 1 / self.fps
            self.fallback_frames += 1
        else:
            raise ReplayError("El video no informa tiempos crecientes ni FPS nominales validos.")
        return True, frame

    def stop(self):
        self.cap.release()


def local_file_path(raw, *, output=False):
    """Reject network paths, stream URLs, device names and alternate data streams."""
    windows = PureWindowsPath(raw)
    if (not raw or raw.replace("\\", "/").startswith("//")
            or ":" in re.sub(r"\A[A-Za-z]:[\\/]", "", raw, count=1)
            or any(PureWindowsPath(part.rstrip(" .")).is_reserved() for part in windows.parts)
            or any(char in raw for char in '\x00<>|?*"')):
        raise ValueError("Solo se permiten rutas de archivos locales.")
    candidate = Path(raw)
    if output and candidate.is_symlink():
        raise ValueError("--profile-json requiere una ruta de salida que no sea un enlace")
    path = candidate.resolve()
    if str(path).replace("\\", "/").startswith("//"):
        raise ValueError("Solo se permiten rutas de archivos locales.")
    return path


def pick_device():
    try:
        import torch
        return 0 if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


def model_provenance(model_paths):
    """Identify enabled checkpoint bytes without including GPU work or file locations."""
    models = {}
    try:
        for role, path in model_paths.items():
            with path.open("rb") as checkpoint:
                models[role] = {"name": path.name, "sha256": hashlib.file_digest(checkpoint, "sha256").hexdigest()}
    except OSError as exc:
        raise SystemExit(f"No se pudo leer el checkpoint para el perfil ({role}): {exc}") from exc
    return models


def runtime_provenance():
    versions = {"python": platform.python_version()}
    for package in ("ultralytics", "torch", "mediapipe"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            versions[package] = None
    return versions


def make_person_detector(model_path, device, *, experimental):
    if not experimental:
        return FallDetector(model_path=str(model_path), device=device)
    from ultralytics.utils import checks

    # The pinned loader can try to install modules referenced by a checkpoint.
    # Fail locally for mismatches instead of changing the benchmark environment.
    autoinstall = checks.AUTOINSTALL
    try:
        checks.AUTOINSTALL = False
        detector = FallDetector(model_path=str(model_path), device=device)
    except Exception as exc:
        raise SystemExit(
            f"No se pudo cargar el modelo de personas {model_path.name} "
            f"con el entorno actual ({type(exc).__name__}). "
            "Verifica que sea un checkpoint .pt compatible o vuelve a YOLOv8n sin --person-model."
        ) from exc
    finally:
        checks.AUTOINSTALL = autoinstall
    try:
        # FallDetector consumes detection boxes only and hardcodes class 0 as person.
        names = detector.model.names
        person_class = names.get(0) if isinstance(names, dict) else (names[0] if names else None)
        if detector.model.task != "detect" or person_class != "person":
            raise ValueError("el checkpoint debe ser de deteccion y tener clase 0 'person'")
    except Exception as exc:
        detector.close()
        raise SystemExit(f"Modelo de personas incompatible: {exc}") from exc
    return detector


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


def use_legacy_ppe_tracker(*, fall_enabled, rescue_enabled, force=False):
    """Keep ByteTrack where its person or body-part IDs are consumed."""
    return force or not fall_enabled or rescue_enabled


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--cam", type=int, default=0)
    source.add_argument("--video", metavar="PATH", help="reproducir un archivo local cuadro por cuadro")
    parser.add_argument("--headless", action="store_true", help="reproducir video sin abrir una ventana")
    parser.add_argument("--profile-json", metavar="PATH", help="guardar el perfil de video en un JSON local nuevo")
    parser.add_argument("--person-model", metavar="PATH",
                        help="checkpoint local .pt de confianza para personas (predeterminado: YOLOv8n)")
    parser.add_argument("--conf-person", "--conf-victim", dest="conf_person", type=float,
                        default=CONF_VICTIM_DEFAULT, help="umbral para personas y partes corporales")
    parser.add_argument("--conf-epp", type=float, default=CONF_EPP_DEFAULT)
    parser.add_argument("--conf-env", type=float, default=CONF_ENV_DEFAULT)
    parser.add_argument("--env-every", type=int, default=5,
                        help="correr DRespNeT 1 de cada N frames (mas alto = mas FPS)")
    parser.add_argument("--route-frac", type=float, default=0.35,
                        help="opcion anterior sin efecto; no se infieren rutas de rescate")
    parser.add_argument("--show-all-epp", action="store_true")
    parser.add_argument("--track-epp", action="store_true", help="mostrar IDs temporales para cajas de EPP")
    parser.add_argument("--legacy-ppe-track", action="store_true",
                        help="usar ByteTrack tambien para las detecciones de EPP; sirve para comparar")
    parser.add_argument("--profile", action="store_true", help="mostrar resumen local de latencia y EPP al salir")
    parser.add_argument("--helmet-roi", action="store_true",
                        help="reintento experimental de casco en la region de la cabeza")
    parser.add_argument("--no-fall", action="store_true", help="desactivar capa de caidas")
    parser.add_argument("--no-epp", action="store_true", help="desactivar capa de EPP")
    parser.add_argument("--no-rescue", action="store_true", help="desactivar capa de entorno/escombros")
    parser.add_argument("--server-url", type=str, default=None,
                        help="URL base de server.py (ej: http://localhost:8000) para enviar "
                             "eventos de deteccion. Si se omite, no se envia nada (default).")
    args = parser.parse_args(argv)
    if args.video is not None:
        if args.server_url is not None:
            parser.error("--video no permite enviar eventos con --server-url")
        try:
            args.video = local_file_path(args.video)
            if not args.video.is_file():
                raise ValueError("--video requiere un archivo local existente")
            if args.profile_json is not None:
                args.profile_json = local_file_path(args.profile_json, output=True)
                if args.profile_json.suffix.lower() != ".json" or not args.profile_json.parent.is_dir():
                    raise ValueError("--profile-json requiere un archivo .json en una carpeta existente")
                if args.profile_json.exists():
                    raise ValueError("--profile-json no sobrescribe archivos existentes")
        except (OSError, RuntimeError, ValueError) as exc:
            parser.error(str(exc))
    elif args.headless or args.profile_json is not None:
        parser.error("--headless y --profile-json requieren --video")
    if args.helmet_roi and args.no_epp:
        parser.error("--helmet-roi requiere EPP activo")
    if (args.track_epp or args.legacy_ppe_track) and args.no_epp:
        parser.error("el seguimiento de EPP requiere EPP activo")
    if args.person_model is not None:
        if args.no_fall:
            parser.error("--person-model requiere deteccion de caidas activa")
        try:
            args.person_model = local_file_path(args.person_model)
            if args.person_model.suffix != ".pt" or not args.person_model.is_file():
                raise ValueError("--person-model requiere un archivo local .pt existente")
        except (OSError, RuntimeError, ValueError) as exc:
            parser.error(str(exc))

    args.conf_person = max(0.0, min(1.0, args.conf_person))
    args.conf_epp = max(0.0, min(1.0, args.conf_epp))
    args.conf_env = max(0.0, min(1.0, args.conf_env))
    args.env_every = max(1, args.env_every)
    return args


def main(argv=None):
    args = parse_args(argv)

    if args.no_fall and args.no_epp and args.no_rescue:
        print("ADVERTENCIA: todos los detectores estan desactivados "
              "(--no-fall --no-epp --no-rescue). Solo se mostrara la camara.")

    device = pick_device()
    print(f"Dispositivo: {'cuda:0' if device == 0 else device}")

    models_dir = Path(__file__).resolve().parent / "models"
    model_paths = {}
    if not args.no_fall:
        model_paths["person"] = args.person_model or models_dir / "yolov8n.pt"
    if not args.no_epp:
        model_paths["ppe"] = models_dir / "epp_yolo8m.pt"
    if not args.no_rescue:
        model_paths["rescue"] = models_dir / "drespnet_best.pt"
    for role, path in model_paths.items():
        if not path.is_file():
            print(f"ERROR: no se encontro {path.name} (modelo {role}).")
            print(f"  Colocar el archivo en: {path}")
            if args.video is not None:
                raise SystemExit(1)
            return

    provenance = model_provenance(model_paths) if args.profile_json is not None else None
    fall_detector = None if args.no_fall else make_person_detector(
        model_paths["person"], device, experimental=args.person_model is not None,
    )
    notifier = None if args.video is not None else ServerNotifier(args.server_url)
    if notifier and notifier.enabled:
        print(f"Eventos de deteccion -> {notifier.url}")

    epp_detector = None if args.no_epp else EppDetector(device=device)
    # ByteTrack registers persistent predictor callbacks; keep crop predictions isolated.
    helmet_detector = EppDetector(device=device) if args.helmet_roi else None
    rescue_detector = None if args.no_rescue else RescueDetector(device=device)
    ppe_track = use_legacy_ppe_tracker(fall_enabled=fall_detector is not None,
                                      rescue_enabled=rescue_detector is not None,
                                      force=args.legacy_ppe_track)
    profile = WebcamProfile() if args.profile or args.profile_json else None
    if profile and epp_detector is not None:
        classes = epp_detector.equipment_classes(args.show_all_epp)
        print(f"Clases EPP habilitadas: {', '.join(sorted(classes)) or 'ninguna'}")
        print(f"Fuente EPP: {'ByteTrack' if ppe_track else 'deteccion directa'}")
    if helmet_detector is not None:
        print(f"Reintento de casco habilitado: hasta un recorte cada {HELMET_RETRY_EVERY} cuadros.")

    replay = args.video is not None
    try:
        cam = VideoReplay(args.video) if replay else WebcamStream(src=args.cam)
    except ReplayError as exc:
        if fall_detector is not None:
            fall_detector.close()
        raise SystemExit(str(exc)) from exc
    if not replay and not cam.running:
        cam.stop()
        if fall_detector is not None:
            fall_detector.close()
        return

    window_name = "UKUCHA - Deteccion Integral (caidas + EPP + rescate)"
    prev_time = time.time()
    frame_idx = 0
    overlay = PersonOverlay(track_epp=args.track_epp)
    rescue_observations = RescueObservations()
    prev_alerta_caida = False
    prev_critica_caida = False
    prev_entrapment_ids = set()

    status = "stopped"
    try:
        if args.headless:
            print("\nProcesando el video local sin ventana.")
        else:
            cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
            cv2.resizeWindow(window_name, 1280, 720)
            print("\nListo. Presiona 'q' para salir.")
        while True:
            ret, frame = cam.read()
            if not ret or frame is None:
                if replay:
                    if not frame_idx:
                        raise ReplayError("No se pudo decodificar ningun cuadro del video.")
                    status = "eof"
                    break
                if cv2.waitKey(10) & 0xFF == ord('q'):
                    break
                continue
            frame_idx += 1
            h = frame.shape[0]
            now = cam.timestamp if replay else time.monotonic()
            frame_start = time.perf_counter() if profile else 0.0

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
            fall_start = time.perf_counter() if profile else 0.0
            if fall_detector is not None:
                info_fall = fall_detector.process(
                    infer_frame, now, mostrar_landmarks=False, device=device,
                    canvas=frame, draw_people=False,
                )
                hay_alerta_caida = info_fall["hay_alerta"]
                hay_critica_caida = info_fall["hay_critica"]
                fall_persons = info_fall["personas"]

            rescue_start = time.perf_counter() if profile else 0.0
            fresh = rescue_detector is not None and (frame_idx - 1) % args.env_every == 0
            result = None
            blocked = []
            if fresh:
                result = rescue_detector.process(infer_frame, conf_env=args.conf_env)
                blocked = rescue_detector.extract_hazards(result, conf_env=args.conf_env)["blocked"]

            ppe = empty_ppe()
            epp_start = time.perf_counter() if profile else 0.0
            if epp_detector is not None:
                ppe = epp_detector.process(
                    infer_frame, conf_victim=args.conf_person, conf_epp=args.conf_epp,
                    show_all_epp=args.show_all_epp, track=ppe_track, draw=False,
                )
            epp_end = time.perf_counter() if profile else 0.0
            people = overlay.people(fall_persons, ppe)
            full_helmets = (sum(name == "helmet" for name, _, _ in ppe["equipment"])
                            if profile and epp_detector is not None else None)
            retry = None
            retry_elapsed = None
            if helmet_detector is not None and frame_idx % HELMET_RETRY_EVERY == 0:
                retry_start = time.perf_counter() if profile else 0.0
                retry = retry_helmet(infer_frame, people, ppe, helmet_detector, args.conf_epp)
                if profile and retry is not None:
                    retry_elapsed = (time.perf_counter() - retry_start) * 1000
            overlay_start = time.perf_counter() if profile else 0.0
            entrapment_ids = set(rescue_observations.update(
                frame, now, people, ppe, result, fresh, args.conf_env,
            ))
            matches = overlay.draw(frame, people, ppe, now=now)
            if blocked:
                draw_blocked_access(frame, blocked)

            # Notificar al server SOLO en transiciones (borde de subida), no
            # cada frame — evita spam si el estado se mantiene por segundos
            if notifier is not None:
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

            if profile:
                end = time.perf_counter()
                profile.record((
                    (rescue_start - fall_start) * 1000 if fall_detector is not None else None,
                    (epp_end - epp_start) * 1000 if epp_detector is not None else None,
                    retry_elapsed,
                    (epp_start - rescue_start) * 1000 if fresh else None,
                    (end - overlay_start) * 1000,
                    (end - frame_start) * 1000,
                ), full_helmets, sum(name == "helmet" for name, _, _ in ppe["equipment"]),
                    len(matches), len(people), retry, (name for name, _, _ in ppe["equipment"]))

            if not args.headless:
                cv2.imshow(window_name, frame)
                if cv2.waitKey(1) & 0xFF == ord('q'):
                    break

    except KeyboardInterrupt:
        print("\nInterrumpido manualmente.")
        status = "interrupted"
    except ReplayError as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        print("Liberando recursos...")
        cam.stop()
        if fall_detector is not None:
            fall_detector.close()
        if not args.headless:
            cv2.destroyAllWindows()
        print("Finalizado.")

    if profile:
        profile.print_summary()
    if args.profile_json is not None:
        report = {
            "schema_version": 1,
            "status": status,
            "source": "video",
            "timing": {"nominal_fps": cam.fps, "fallback_frames": cam.fallback_frames},
            "models": provenance,
            "runtime": runtime_provenance(),
            "config": {
                "device": "cuda:0" if device == 0 else device,
                "fall": not args.no_fall, "ppe": not args.no_epp, "rescue": not args.no_rescue,
                "ppe_source": ("bytetrack" if ppe_track else "direct") if not args.no_epp else None,
                "track_epp": args.track_epp, "show_all_epp": args.show_all_epp,
                "helmet_roi": args.helmet_roi, "conf_person": args.conf_person,
                "conf_epp": args.conf_epp, "conf_env": args.conf_env, "env_every": args.env_every,
            },
            **profile.summary(),
        }
        try:
            with args.profile_json.open("x", encoding="utf-8") as handle:
                json.dump(report, handle, indent=2, allow_nan=False)
                handle.write("\n")
        except OSError as exc:
            raise SystemExit(f"No se pudo guardar el perfil JSON: {exc}") from exc


if __name__ == "__main__":
    main()
