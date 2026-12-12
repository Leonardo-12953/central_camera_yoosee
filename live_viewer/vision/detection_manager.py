"""Detecção de pessoas, recortes laterais e eventos para o Live Viewer.

Ideia aproveitada do ClearCam (apenas a parte de visão computacional):

    HLS local -> frames BGR -> YOLOv9 -> OC-SORT -> filtro por track_id
              -> caixas de pessoas no player + evento com snapshot anotada
              -> YuNet/rosto à esquerda + heurística/placa à direita

Não há segunda conexão RTSP: um FFmpeg auxiliar lê a playlist HLS que o
próprio viewer já produz. O modelo é compartilhado entre câmeras; cada câmera
tem seu próprio rastreador e estado.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from camera_manager import DetectionConfig, NotificationConfig, CameraSpec
from vision.coco import label as class_label
from vision.crops import FaceCropper, crop_with_padding, resize_keep_aspect
from vision.notifier import Notifier
from vision.yolov9_onnx import YOLOv9Detector

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TRACK_ID_RE = re.compile(r"_(\d+)$")
PERSON_CLASS_ID = 0
# Classes de veículo não são usadas no player (recorte de placa removido).
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"

# Portão de movimento: miniaturas em tons de cinza são comparadas a cada
# frame. Valores conservadores: qualquer mudança relevante religa a IA, e
# ruído leve não mantém a inferência ligada à toa.
_MOTION_THUMB = (256, 144)
_MOTION_PIXEL_DELTA = 18
_MOTION_MIN_CHANGED = 40
_MOTION_WARMUP_FRAMES = 3
_MOTION_FORCE_SECONDS = 3.0


def _cv_thread_limit() -> int:
    """Quantas threads o OpenCV pode usar (o padrão gasta CPU demais).

    Medido com o YOLOv9-t: 8 threads consumiam ~429 ms de CPU por inferência;
    4 threads faziam o mesmo em ~62 ms de parede e ~234 ms de CPU. O limite
    pode ser ajustado por ``LYSEC_CV_THREADS``.
    """
    raw = os.environ.get("LYSEC_CV_THREADS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return max(1, min(4, os.cpu_count() or 1))


class _MotionGate:
    """Pula a inferência quando a cena está parada e sem pessoas.

    A comparação é feita em miniaturas (256x144), o que custa menos de 1 ms.
    Quando há qualquer mudança de pixels, a análise volta imediatamente; como
    rede de segurança, uma análise completa roda a cada poucos segundos mesmo
    sem movimento. Desligar ``motion_gate`` mantém o comportamento antigo.
    """

    def __init__(self) -> None:
        self._previous = None
        self._last_analysis = 0.0
        self._frames = 0

    @staticmethod
    def _gray(frame):
        import cv2

        small = cv2.resize(frame, _MOTION_THUMB, interpolation=cv2.INTER_AREA)
        return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)

    def should_analyze(self, frame, now: float, people_present: bool,
                       enabled: bool = True) -> bool:
        if not enabled:
            return True
        try:
            gray = self._gray(frame)
        except Exception:  # noqa: BLE001 - em dúvida, analisa
            return True
        previous, self._previous = self._previous, gray
        self._frames += 1

        # Quem já está sendo rastreado precisa de atualização contínua.
        if people_present:
            self._last_analysis = now
            return True
        if previous is None or self._frames <= _MOTION_WARMUP_FRAMES:
            self._last_analysis = now
            return True
        if now - self._last_analysis >= _MOTION_FORCE_SECONDS:
            self._last_analysis = now
            return True

        import cv2

        diff = cv2.absdiff(gray, previous)
        changed = cv2.countNonZero(
            cv2.threshold(diff, _MOTION_PIXEL_DELTA, 255, cv2.THRESH_BINARY)[1]
        )
        if changed >= _MOTION_MIN_CHANGED:
            self._last_analysis = now
            return True
        return False



@dataclass
class CameraDetectionState:
    camera_id: str
    enabled: bool = True
    status: str = "idle"
    message: str = "Aguardando stream"
    frame_width: int = 0
    frame_height: int = 0
    detections: list[dict] = field(default_factory=list)
    faces: list[dict] = field(default_factory=list)
    updated_at: float | None = None
    events: int = 0

    def as_dict(self) -> dict:
        return {
            "camera_id": self.camera_id,
            "enabled": self.enabled,
            "status": self.status,
            "message": self.message,
            "frame_width": self.frame_width,
            "frame_height": self.frame_height,
            "detections": list(self.detections),
            "detection_count": len(self.detections),
            "faces": list(self.faces),
            "events": self.events,
            "updated_at": _iso(self.updated_at),
        }


def _iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


def _track_id_from_name(name: str) -> int | None:
    match = TRACK_ID_RE.search(Path(name).stem)
    return int(match.group(1)) if match else None


class _FrameReader:
    """Lê a playlist HLS e entrega frames BGR em pipe, no FPS configurado."""

    def __init__(self, playlist: Path, fps: float, width: int, height: int,
                 cam_id: str, logger: logging.Logger):
        self.playlist = playlist
        self.width = width
        self.height = height
        self.frame_size = width * height * 3
        self.logger = logger
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self.cmd = [
            FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-re", "-live_start_index", "-1",
            "-i", str(playlist),
            "-vf", f"fps={fps:.3f},scale={width}:{height}",
            "-an", "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
        ]
        self.logger.info("[%s][visão] iniciando leitor HLS: %sx%s @ %sfps",
                         cam_id, width, height, fps)

    def start(self) -> None:
        popen_kwargs = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "close_fds": os.name != "nt",
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        else:
            popen_kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(self.cmd, **popen_kwargs)

    def poll(self) -> int | None:
        return self.proc.poll() if self.proc else None

    def read(self):
        """Devolve um frame numpy ou None quando o pipe fecha."""
        import numpy as np

        if self.proc is None or self.proc.stdout is None:
            return None
        # readinto() evita as duas cópias que o código antigo fazia
        # (bytes + .copy()) para cada frame.
        buffer = bytearray(self.frame_size)
        view = memoryview(buffer)
        filled = 0
        while filled < self.frame_size:
            try:
                count = self.proc.stdout.readinto(view[filled:])
            except (OSError, ValueError):  # pipe fechado por stop()
                return None
            if not count:
                return None
            filled += count
        return np.frombuffer(buffer, dtype=np.uint8).reshape(
            (self.height, self.width, 3)
        )

    def stop(self) -> None:
        # stop() pode ser chamado pelo worker e por remove_camera()/stop() ao
        # mesmo tempo: retira o processo daqui sob lock e trabalha na cópia.
        with self._lock:
            proc = self.proc
            self.proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(os.getpgid(proc.pid), 15)
                else:
                    proc.terminate()
            except (ProcessLookupError, OSError, AttributeError):
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    if os.name == "posix":
                        os.killpg(os.getpgid(proc.pid), 9)
                    else:
                        proc.kill()
                except (ProcessLookupError, OSError, AttributeError):
                    try:
                        proc.kill()
                    except OSError:
                        pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass


def _probe_resolution(playlist: Path, spec: CameraSpec) -> tuple[int, int]:
    """Descobre a resolução do stream sem abrir outra conexão RTSP."""
    if shutil.which("ffprobe") and playlist.exists():
        try:
            result = subprocess.run(
                [FFPROBE, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height", "-of", "csv=p=0",
                 str(playlist)],
                capture_output=True, text=True, timeout=8, check=False,
            )
            for line in result.stdout.splitlines():
                parts = line.strip().split(",")
                if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                    width, height = int(parts[0]), int(parts[1])
                    if width >= 160 and height >= 90:
                        return width, height
        except (OSError, subprocess.SubprocessError):
            pass
    width = max(160, int(spec.output_width))
    height = int(spec.output_height) or max(90, int(width * 9 / 16))
    return width, height


class DetectionManager:
    def __init__(self, config: DetectionConfig, cameras: list[CameraSpec],
                 base_dir: Path, logger: logging.Logger, base_path: str = "",
                 notifications: NotificationConfig | None = None):
        self.config = config
        self.cameras = {spec.id: spec for spec in cameras}
        self.base_dir = Path(base_dir)
        self.events_dir = self.base_dir / "events"
        self.models_dir = self.base_dir / "models"
        self.logger = logger
        self.base_path = (base_path or "").rstrip("/")
        self._notifier = Notifier(
            notifications or NotificationConfig(), logger
        )
        self.stop_event = threading.Event()
        self._detector: YOLOv9Detector | None = None
        self._detector_lock = threading.RLock()
        self._detector_error = ""
        self._state_lock = threading.RLock()
        # Serializa ligar/desligar a detecção de cada câmera: o worker antigo
        # precisa terminar antes de outro começar com um novo stop event.
        self._lifecycle_lock = threading.RLock()
        self._states: dict[str, CameraDetectionState] = {}
        self._events_lock = threading.RLock()
        self._memory_events: dict[str, deque] = defaultdict(lambda: deque(maxlen=200))
        self._seen_tracks: dict[str, set[int]] = defaultdict(set)
        self._last_event: dict[str, float] = defaultdict(float)
        self._threads: dict[str, threading.Thread] = {}
        self._readers: dict[str, _FrameReader] = {}
        self._readers_lock = threading.RLock()

        queue_size = max(1, int(self.config.crop_queue_size))
        self._faces: dict[str, deque] = defaultdict(lambda: deque(maxlen=queue_size))
        # Último timestamp de captura por track_id (permite recapturar depois).
        self._face_last_capture: dict[str, dict[int, float]] = defaultdict(dict)
        self._face_attempts: dict[str, dict[int, int]] = defaultdict(dict)
        # Espaça as tentativas: no FPS de análise várias aconteciam no mesmo
        # segundo e o limite de tentativas acabava antes de a pessoa virar.
        self._face_last_attempt: dict[str, dict[int, float]] = defaultdict(dict)
        self._crop_lock = threading.RLock()
        self._face_cropper: FaceCropper | None = None
        self._face_cropper_error = ""
        self._prune_thread: threading.Thread | None = None
        # Um event por câmera permite remover apenas uma sem parar as demais.
        self._camera_stop: dict[str, threading.Event] = {
            spec.id: threading.Event() for spec in cameras
        }
        for spec in cameras:
            enabled = self._enabled_for(spec)
            self._states[spec.id] = CameraDetectionState(
                camera_id=spec.id,
                enabled=enabled,
                status="idle" if enabled else "disabled",
                message="Aguardando stream" if enabled else "Detecção desativada",
            )
            self._load_recent_events(spec.id)
            if enabled:
                self._load_recent_crops(spec.id)
            with self._events_lock:
                self._states[spec.id].events = len(self._memory_events.get(spec.id, ()))
                self._states[spec.id].faces = list(self._faces.get(spec.id, ()))

    # ------------------------------------------------------------------ API
    def add_camera(self, spec: CameraSpec) -> None:
        """Registra/atualiza uma câmera e ajusta a detecção na hora.

        Além de criar câmeras novas, esta rotina é chamada quando a ficha da
        câmera muda (nome, stream, `detection_enabled`). Ligar/desligar a IA
        precisa encerrar o worker antigo de verdade: só marcar o estado como
        desativado deixaria a inferência e os snapshots rodando em segundo
        plano.
        """
        enabled = self._enabled_for(spec)
        with self._lifecycle_lock:
            with self._state_lock:
                stop = self._camera_stop.get(spec.id)
                if stop is None:
                    stop = threading.Event()
                    self._camera_stop[spec.id] = stop
                known = spec.id in self._states
            if not known:
                self._load_recent_events(spec.id)
                if enabled:
                    self._load_recent_crops(spec.id)
            with self._events_lock:
                count = len(self._memory_events.get(spec.id, ()))
                faces = list(self._faces.get(spec.id, ()))
            with self._state_lock:
                self.cameras[spec.id] = spec
                state = self._states.get(spec.id)
                was_enabled = bool(state.enabled) if state is not None else False
                if state is None:
                    state = CameraDetectionState(
                        camera_id=spec.id,
                        enabled=enabled,
                        status="idle" if enabled else "disabled",
                        message="Aguardando stream" if enabled else "Detecção desativada",
                    )
                    self._states[spec.id] = state
                state.enabled = enabled
                state.events = count
                state.faces = faces
                if not enabled:
                    state.status = "disabled"
                    state.message = "Detecção desativada"
                    state.detections = []
                    state.faces = []
                elif self._detector_error:
                    state.status = "error"
                    state.message = "Modelo de visão indisponível"
                elif not was_enabled and state.status in {"disabled", "stopped"}:
                    state.status = "idle"
                    state.message = "Aguardando stream"

            if enabled:
                if stop.is_set():
                    # O event antigo foi usado para encerrar o worker anterior;
                    # um novo worker precisa de um event limpo.
                    stop = threading.Event()
                    with self._state_lock:
                        self._camera_stop[spec.id] = stop
                self._start_camera_worker(spec, stop)
            else:
                self._stop_camera_worker(spec.id, stop)

    def _start_camera_worker(self, spec: CameraSpec,
                             stop: threading.Event) -> None:
        thread = self._threads.get(spec.id)
        if thread is not None and thread.is_alive():
            return
        with self._detector_lock:
            if self._detector is None:
                return
        thread = threading.Thread(
            target=self._worker, args=(spec, stop),
            name=f"vision-{spec.id}", daemon=True,
        )
        self._threads[spec.id] = thread
        thread.start()

    def _stop_camera_worker(self, camera_id: str,
                            stop: threading.Event) -> None:
        """Encerra somente o worker da câmera e limpa o estado ao vivo dela."""
        stop.set()
        with self._readers_lock:
            reader = self._readers.get(camera_id)
        if reader is not None:
            # Desbloqueia o read() em andamento para o worker sair logo.
            reader.stop()
        thread = self._threads.pop(camera_id, None)
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=8)
        # O histórico de eventos/snapshots permanece; só a fila de rostos e
        # as caixas daquela câmera são limpas para não parecer detecção ativa.
        with self._events_lock:
            self._faces.pop(camera_id, None)
            self._seen_tracks.pop(camera_id, None)
            self._last_event.pop(camera_id, None)
            self._face_last_capture.pop(camera_id, None)
            self._face_attempts.pop(camera_id, None)
            self._face_last_attempt.pop(camera_id, None)
        with self._state_lock:
            state = self._states.get(camera_id)
            if state is not None:
                state.enabled = False
                state.status = "disabled"
                state.message = "Detecção desativada"
                state.detections = []
                state.faces = []
                state.updated_at = time.time()
        self.logger.info("[visão] detecção desativada em %s", camera_id)

    def rename_camera(self, camera_id: str, spec: CameraSpec) -> None:
        """Atualiza o nome usado nos eventos após uma renomeação pela UI."""
        with self._state_lock:
            if camera_id in self.cameras:
                self.cameras[camera_id] = spec

    def remove_camera(self, camera_id: str) -> bool:
        """Encerra o worker de uma câmera e apaga seus estados e eventos."""
        with self._state_lock:
            known = camera_id in self._states or camera_id in self.cameras
            self.cameras.pop(camera_id, None)
            self._states.pop(camera_id, None)
            stop = self._camera_stop.pop(camera_id, None)
        if stop is not None:
            stop.set()
        with self._readers_lock:
            reader = self._readers.pop(camera_id, None)
        if reader is not None:
            # Desbloqueia o read() em andamento para o worker encerrar logo.
            reader.stop()
        thread = self._threads.pop(camera_id, None)
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=8)
        with self._events_lock:
            self._memory_events.pop(camera_id, None)
            self._seen_tracks.pop(camera_id, None)
            self._last_event.pop(camera_id, None)
            self._faces.pop(camera_id, None)
            self._face_last_capture.pop(camera_id, None)
            self._face_attempts.pop(camera_id, None)
            self._face_last_attempt.pop(camera_id, None)
        shutil.rmtree(self.events_dir / camera_id, ignore_errors=True)
        if known:
            self.logger.info("[visão] câmera %s removida da detecção", camera_id)
        return known

    def _stopped(self, stop: threading.Event) -> bool:
        return self.stop_event.is_set() or stop.is_set()

    def _pause(self, stop: threading.Event, seconds: float) -> bool:
        """Espera até `seconds`, acordando se a câmera ou o viewer parar."""
        deadline = time.monotonic() + seconds
        while not self._stopped(stop) and time.monotonic() < deadline:
            self.stop_event.wait(min(0.2, max(0.0, deadline - time.monotonic())))
        return self._stopped(stop)

    def _enabled_for(self, spec: CameraSpec) -> bool:
        if not self.config.enabled:
            return False
        if spec.detection_enabled is not None:
            return bool(spec.detection_enabled)
        return True

    def start(self) -> None:
        self._start_pruner()
        self._notifier.start()
        if self._notifier.enabled():
            self.logger.info("[notificações] alertas de detecção ativos")
        if not self.config.enabled:
            self.logger.info("[visão] detecção desativada na configuração")
            return
        # Sem este limite o OpenCV usa todos os núcleos em cada inferência,
        # o que consome muito mais CPU sem ganho prático de latência.
        try:
            import cv2

            threads = _cv_thread_limit()
            cv2.setNumThreads(threads)
            self.logger.info(
                "[visão] OpenCV limitado a %d thread(s) para reduzir CPU", threads
            )
        except Exception:  # noqa: BLE001 - sem cv2 a detecção já falha adiante
            pass
        try:
            with self._detector_lock:
                name = Path(self.config.model).name or "yolov9t.onnx"
                model_path = (
                    Path(self.config.model).expanduser()
                    if os.path.isabs(self.config.model)
                    else self.models_dir / name
                )
                self._detector = YOLOv9Detector(
                    model_path,
                    input_size=self.config.input_size,
                    confidence=self.config.confidence,
                    iou=self.config.iou,
                    # Pessoas aparecem no player.
                    classes=set(self.config.classes) | {PERSON_CLASS_ID},
                    prefer_cuda=self.config.prefer_cuda,
                    model_url=self.config.model_url,
                    logger=self.logger,
                )
        except Exception as exc:  # noqa: BLE001 - o viewer precisa continuar sem IA
            self._detector_error = str(exc)
            self.logger.warning(
                "[visão] detecção indisponível (%s); o viewer continuará sem IA", exc
            )
            with self._state_lock:
                for state in self._states.values():
                    if state.enabled:
                        state.status = "error"
                        state.message = "Modelo de visão indisponível"
            return

        face_name = Path(self.config.face_model).name or "face_detection_yunet_2023mar.onnx"
        face_path = (
            Path(self.config.face_model).expanduser()
            if os.path.isabs(self.config.face_model)
            else self.models_dir / face_name
        )
        with self._crop_lock:
            self._face_cropper = FaceCropper(
                face_path,
                self.config.face_model_url,
                self.config.face_confidence,
                self.logger,
            )
            self._face_cropper_error = self._face_cropper.error
        if self._face_cropper_error:
            self.logger.warning(
                "[visão] recorte de rosto desativado (%s); placas continuam ativas",
                self._face_cropper_error,
            )

        for spec in self.cameras.values():
            if not self._enabled_for(spec):
                continue
            stop = self._camera_stop.setdefault(spec.id, threading.Event())
            thread = threading.Thread(
                target=self._worker, args=(spec, stop),
                name=f"vision-{spec.id}", daemon=True,
            )
            self._threads[spec.id] = thread
            thread.start()
        self.logger.info("[visão] detecção ativa em %d câmera(s)", len(self._threads))

    def stop(self) -> None:
        self.stop_event.set()
        for event in self._camera_stop.values():
            event.set()
        with self._readers_lock:
            readers = list(self._readers.values())
            self._readers.clear()
        for reader in readers:
            reader.stop()
        for thread in self._threads.values():
            thread.join(timeout=6)
        if self._prune_thread is not None and self._prune_thread.is_alive():
            self._prune_thread.join(timeout=6)
        self._notifier.stop()
        self.logger.info("[visão] workers encerrados")

    # ------------------------------------------------------------ retenção
    def _start_pruner(self) -> None:
        if int(self.config.event_retention_days) <= 0:
            self.logger.info("[visão] retenção de eventos desativada (0 dias)")
            return
        if self._prune_thread is not None and self._prune_thread.is_alive():
            return
        self._prune_thread = threading.Thread(
            target=self._prune_loop,
            name="vision-prune",
            daemon=True,
        )
        self._prune_thread.start()

    def _prune_loop(self) -> None:
        # Limpa ao iniciar e depois a cada 6 horas.
        while not self.stop_event.is_set():
            try:
                self.prune_events()
            except Exception:  # noqa: BLE001 - manutenção não pode derrubar o viewer
                self.logger.exception("[visão] falha ao limpar eventos antigos")
            if self.stop_event.wait(6 * 3600):
                break

    @staticmethod
    def _event_timestamp(value: str) -> float | None:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()

    def prune_events(self) -> int:
        """Remove eventos/snapshots mais antigos que a retenção configurada."""
        days = int(self.config.event_retention_days)
        if days <= 0 or not self.events_dir.is_dir():
            return 0

        cutoff = time.time() - days * 86400
        removed = 0
        for cam_dir in list(self.events_dir.iterdir()):
            if not cam_dir.is_dir():
                continue

            journal = cam_dir / "events.jsonl"
            if journal.is_file():
                kept: list[str] = []
                try:
                    original = journal.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines()
                    for raw_line in original:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        stamp = self._event_timestamp(record.get("timestamp", ""))
                        if stamp is not None and stamp < cutoff:
                            removed += 1
                            continue
                        kept.append(line)
                    if len(kept) != len(original):
                        temp = journal.with_name("events.jsonl.tmp")
                        temp.write_text(
                            "\n".join(kept) + ("\n" if kept else ""),
                            encoding="utf-8",
                        )
                        os.replace(temp, journal)
                except OSError as exc:
                    self.logger.warning(
                        "[visão] falha ao limpar %s: %s", journal, exc
                    )

            for image in cam_dir.glob("*.jpg"):
                try:
                    if image.stat().st_mtime < cutoff:
                        image.unlink()
                        removed += 1
                except OSError:
                    continue

            # Não remove a pasta de eventos.jsonl vazia aqui: o worker pode
            # estar escrevendo nela.
            with self._events_lock:
                queue = self._memory_events.get(cam_dir.name)
                if queue is not None:
                    fresh = [
                        event for event in queue
                        if (self._event_timestamp(event.get("timestamp", "")) or 0) >= cutoff
                    ]
                    queue.clear()
                    queue.extend(fresh)

        if removed:
            self.logger.info(
                "[visão] limpeza de eventos: %d item(ns) com mais de %d dias removido(s)",
                removed,
                days,
            )
        return removed

    def _clear_faces(self) -> None:
        """Esvazia a fila e o estado dos recortes (privacidade/LGPD)."""
        with self._events_lock:
            self._faces.clear()
        with self._state_lock:
            for state in self._states.values():
                state.faces = []

    def update_config(self, config: DetectionConfig) -> None:
        old = self.config
        self.config = config
        # Desligar os recortes precisa esconder também o que já estava na fila
        # e na API; não basta parar de capturar fotos novas.
        if getattr(old, "crop_faces", True) and not getattr(config, "crop_faces", True):
            self._clear_faces()
        # Recria filas se o tamanho mudou (preserva os itens mais recentes).
        if int(config.crop_queue_size) != int(old.crop_queue_size):
            new_size = max(1, int(config.crop_queue_size))
            with self._events_lock:
                for cam_id, queue in list(self._faces.items()):
                    items = list(queue)[-new_size:]
                    self._faces[cam_id] = deque(items, maxlen=new_size)
            with self._state_lock:
                for cam_id, state in self._states.items():
                    state.faces = list(self._faces.get(cam_id, ()))

    def update_notifications(self, config: NotificationConfig) -> None:
        """Aplica novos canais de alerta sem reiniciar a detecção."""
        self._notifier.update_config(config)

    @property
    def notifications(self) -> NotificationConfig:
        return self._notifier.config

    def status(self) -> dict:
        with self._state_lock:
            cameras = [state.as_dict() for state in self._states.values()]
            total_events = sum(state.events for state in self._states.values())
        return {
            "enabled": bool(self.config.enabled),
            "model": Path(self.config.model).name,
            "model_error": self._detector_error or None,
            "face_model_error": self._face_cropper_error or None,
            "classes": list(self.config.classes),
            "crop_queue_size": int(self.config.crop_queue_size),
            "crop_refresh_seconds": int(getattr(self.config, "crop_refresh_seconds", 20)),
            "crop_faces": bool(getattr(self.config, "crop_faces", True)),
            "motion_gate": bool(getattr(self.config, "motion_gate", True)),
            "max_width": int(self.config.max_width),
            "face_confidence": float(self.config.face_confidence),
            "fps": self.config.fps,
            "events": total_events,
            "cameras": cameras,
        }

    def camera_state(self, camera_id: str) -> dict | None:
        with self._state_lock:
            state = self._states.get(camera_id)
            return state.as_dict() if state else None

    def events(self, camera_id: str | None = None, limit: int = 50) -> list[dict]:
        limit = max(1, min(500, int(limit)))
        if camera_id is not None and camera_id not in self.cameras:
            return []
        ids = [camera_id] if camera_id else list(self.cameras)
        result: list[dict] = []
        with self._events_lock:
            for cam_id in ids:
                result.extend(reversed(list(self._memory_events.get(cam_id, ()))))
        result.sort(key=lambda event: event.get("timestamp", ""), reverse=True)
        return result[:limit]

    def snapshot_path(self, camera_id: str, filename: str) -> Path | None:
        """Resolve um snapshot validando o nome (usado pelo servidor HTTP)."""
        if not ID_RE.fullmatch(camera_id) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}\.jpg", filename):
            return None
        if ".." in filename:
            return None
        path = (self.events_dir / camera_id / filename).resolve()
        root = (self.events_dir / camera_id).resolve()
        if path.parent != root or not path.is_file():
            return None
        return path

    # -------------------------------------------------------------- internos
    def _load_recent_events(self, camera_id: str) -> None:
        path = self.events_dir / camera_id / "events.jsonl"
        if not path.is_file():
            return
        try:
            for line in path.read_text(encoding="utf-8").splitlines()[-200:]:
                event = json.loads(line)
                if not isinstance(event, dict):
                    continue
                label = str(event.get("label", "")).lower()
                try:
                    is_person = int(event.get("class_id", -1)) == PERSON_CLASS_ID
                except (TypeError, ValueError):
                    is_person = label in ("person", "pessoa")
                # Eventos antigos de veículo ficam fora da API; o overlay nunca
                # mais mostra carro/moto/percentual.
                if is_person or label in ("person", "pessoa"):
                    event.pop("confidence", None)
                    event["label"] = "pessoa"
                    self._memory_events[camera_id].append(event)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            pass

    def _load_recent_crops(self, camera_id: str) -> None:
        """Restaura a fila de rostos depois de um restart."""
        event_dir = self.events_dir / camera_id
        if not event_dir.is_dir():
            return
        size = max(1, int(self.config.crop_queue_size))
        try:
            queue = self._faces[camera_id]
            files = sorted(
                event_dir.glob("face_*.jpg"),
                key=lambda path: path.stat().st_mtime,
            )[-size:]
            for path in files:
                queue.append({
                    "id": path.stem,
                    "file": path.name,
                    "track_id": _track_id_from_name(path.name),
                    "timestamp": _iso(path.stat().st_mtime),
                })
        except OSError:
            pass

    def _push_crop(self, cam_id: str, image, track_id: int, now: float) -> bool:
        """Salva o recorte de rosto e mantém a fila com tamanho máximo."""
        import cv2

        event_dir = self.events_dir / cam_id
        try:
            event_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.fromtimestamp(now).strftime("%Y%m%d_%H%M%S_%f")[:-3]
            filename = f"face_{stamp}_{int(track_id)}.jpg"
            saved = cv2.imwrite(
                str(event_dir / filename), image, [cv2.IMWRITE_JPEG_QUALITY, 94]
            )
            if not saved:
                raise RuntimeError("cv2.imwrite retornou falso")
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("[%s][visão] falha ao salvar recorte: %s", cam_id, exc)
            return False

        entry = {
            "id": Path(filename).stem,
            "file": filename,
            "track_id": int(track_id),
            "timestamp": _iso(now),
        }
        with self._events_lock:
            queue = self._faces[cam_id]
            # Se o mesmo track já está na fila, substitui para não duplicar.
            existing = [item for item in list(queue) if int(item.get("track_id", -1)) != int(track_id)]
            queue.clear()
            queue.extend(existing)
            while len(queue) >= queue.maxlen:
                old = queue.popleft()
                try:
                    (event_dir / str(old.get("file", ""))).unlink()
                except OSError:
                    pass
            queue.append(entry)
            with self._state_lock:
                state = self._states.get(cam_id)
                if state is not None:
                    state.faces = list(queue)
        return True

    def _set_state(self, cam_id: str, **changes) -> None:
        with self._state_lock:
            state = self._states.get(cam_id)
            if state is None:
                return
            for key, value in changes.items():
                setattr(state, key, value)
            state.updated_at = time.time()

    def _wait_playlist(self, playlist: Path, stop: threading.Event) -> bool:
        while not self._stopped(stop):
            try:
                if playlist.is_file() and time.time() - playlist.stat().st_mtime < 10:
                    return True
            except OSError:
                pass
            if self._pause(stop, 1.0):
                break
        return False

    def _worker(self, spec: CameraSpec, stop: threading.Event) -> None:
        cam_id = spec.id
        playlist = self.base_dir / "streams" / cam_id / "stream.m3u8"
        from vision.tracker.ocsort import OCSort

        while not self._stopped(stop):
            if not self._wait_playlist(playlist, stop):
                break
            source_w, source_h = _probe_resolution(playlist, spec)
            max_width = max(320, int(self.config.max_width))
            scale = min(1.0, max_width / source_w)
            width = max(160, int(source_w * scale) // 2 * 2)
            height = max(90, int(source_h * scale) // 2 * 2)
            reader = _FrameReader(playlist, self.config.fps, width, height,
                                  cam_id, self.logger)
            with self._readers_lock:
                self._readers[cam_id] = reader
            tracker = OCSort(
                det_thresh=self.config.confidence,
                max_age=max(1, int(self.config.max_age)),
                min_hits=1,
                iou_threshold=0.3,
            )
            self._set_state(
                cam_id, status="running", message="Analisando frames",
                frame_width=width, frame_height=height,
            )
            gate = _MotionGate()
            people_active = False
            try:
                reader.start()
                while not self._stopped(stop):
                    frame = reader.read()
                    if frame is None:
                        if reader.poll() is not None or self._stopped(stop):
                            break
                        continue
                    # Cena parada e sem ninguém: pula a inferência (economia
                    # de CPU). Movimento ou pessoas reativam na hora.
                    if not gate.should_analyze(
                        frame, time.monotonic(), people_active,
                        bool(getattr(self.config, "motion_gate", True)),
                    ):
                        continue
                    people_active = self._process_frame(
                        spec, frame, tracker, width, height, stop
                    )
            except Exception as exc:  # noqa: BLE001 - não derruba o viewer
                self.logger.exception("[%s][visão] falha no worker: %s", cam_id, exc)
                self._set_state(cam_id, status="error", message=str(exc)[:300])
            finally:
                reader.stop()
                with self._readers_lock:
                    if self._readers.get(cam_id) is reader:
                        self._readers.pop(cam_id, None)
            if not self._stopped(stop):
                self._set_state(cam_id, status="reconnecting",
                                message="Aguardando próximo segmento HLS")
                self._pause(stop, 2.0)

        # Só atualiza o estado se este ainda for o worker atual. Se a câmera
        # foi religada (novo stop event), o worker antigo não pode sobrescrever
        # o estado do novo.
        with self._state_lock:
            current_stop = self._camera_stop.get(cam_id)
        if current_stop is stop and not self.stop_event.is_set():
            spec_now = self.cameras.get(cam_id, spec)
            if not self._enabled_for(spec_now):
                self._set_state(
                    cam_id, status="disabled", message="Detecção desativada",
                    detections=[], faces=[],
                )
            else:
                self._set_state(
                    cam_id, status="stopped", message="Detecção encerrada"
                )

    def _track_items(self, tracks, width: int, height: int) -> list[dict]:
        """Converte tracks em caixas normals; `confidence` fica só internamente."""
        items: list[dict] = []
        for track in tracks:
            try:
                class_id = int(track.class_id)
                confidence = float(track.score)
                track_id = int(track.track_id)
                age = int(getattr(track, "tracklet_len", 0) or 0)
            except (TypeError, ValueError):
                continue
            if age < self.config.min_track_len or confidence < self.config.confidence:
                continue
            x, y, w, h = (float(value) for value in track.tlwh)
            if w <= 1 or h <= 1:
                continue
            x1, y1 = max(0.0, x), max(0.0, y)
            x2, y2 = min(float(width), x + w), min(float(height), y + h)
            items.append({
                "x": round(x1, 1), "y": round(y1, 1),
                "w": round(x2 - x1, 1), "h": round(y2 - y1, 1),
                "nx": round(x1 / width, 5), "ny": round(y1 / height, 5),
                "nw": round((x2 - x1) / width, 5),
                "nh": round((y2 - y1) / height, 5),
                "label": class_label(class_id),
                "class_id": class_id,
                "confidence": round(confidence, 3),
                "track_id": track_id,
            })
        items.sort(key=lambda item: item["confidence"], reverse=True)
        return items

    @staticmethod
    def _face_in_box(faces, box):
        """Escolhe o rosto com maior score cujo centro caia na caixa da pessoa."""
        x, y, w, h = (float(value) for value in box[:4])
        best = None
        for face in faces:
            fx, fy, fw, fh, score = face[:5]
            cx, cy = fx + fw / 2.0, fy + fh / 2.0
            if x <= cx <= x + w and y <= cy <= y + h:
                if best is None or score > best[4]:
                    best = face
        return best

    def _capture_crops(self, spec: CameraSpec, frame, people: list[dict],
                       now: float, stop: threading.Event | None = None) -> None:
        """Captura rostos para a fila lateral sem mexer no overlay do player."""
        cam_id = spec.id
        max_attempts = max(1, int(self.config.crop_attempts))
        refresh_seconds = max(5, int(getattr(self.config, "crop_refresh_seconds", 20)))

        if not bool(getattr(self.config, "crop_faces", True)):
            return
        if not people:
            return

        with self._crop_lock:
            cropper = self._face_cropper
        if cropper is None:
            return

        attempts = self._face_attempts[cam_id]
        last_capture = self._face_last_capture[cam_id]
        last_attempt = self._face_last_attempt[cam_id]
        # Tenta no máximo 1x por segundo por track: com a análise a 2 fps o
        # limite de tentativas se esgotava em poucos segundos, antes de a
        # pessoa olhar para a câmera.
        attempt_interval = 1.0
        for item in people:
            if stop is not None and self._stopped(stop):
                break
            track_id = int(item["track_id"])
            last = float(last_capture.get(track_id, 0.0))
            if now - last < refresh_seconds:
                continue
            if attempts.get(track_id, 0) >= max_attempts and last <= 0:
                continue
            if now - float(last_attempt.get(track_id, 0.0)) < attempt_interval:
                continue
            last_attempt[track_id] = now
            attempts[track_id] = attempts.get(track_id, 0) + 1
            box = (item["x"], item["y"], item["w"], item["h"])
            # Procura o rosto dentro da pessoa (recortando/ampliando a caixa),
            # que é bem mais preciso que procurar no frame inteiro.
            face = cropper.detect_in_box(frame, box)
            if face is None:
                continue
            # Menos margem: o rosto ocupa mais espaço na miniatura da faixa.
            crop = crop_with_padding(frame, face, 0.30, 0.40)
            crop = resize_keep_aspect(crop, (320, 400))
            if crop is None:
                continue
            if self._push_crop(cam_id, crop, track_id, now):
                last_capture[track_id] = now
                attempts.pop(track_id, None)
                last_attempt.pop(track_id, None)

        # Limpa IDs antigos para não crescer sem limite.
        stale_before = now - max(refresh_seconds * 10, 300)
        for tid, ts in list(last_capture.items()):
            if ts < stale_before:
                last_capture.pop(tid, None)
                attempts.pop(tid, None)
                last_attempt.pop(tid, None)
        for tid, ts in list(last_attempt.items()):
            if ts < stale_before:
                last_attempt.pop(tid, None)
                attempts.pop(tid, None)
        if len(attempts) > 1000:
            attempts.clear()
            last_attempt.clear()
        if len(last_capture) > 1000:
            last_capture.clear()

    def _process_frame(self, spec: CameraSpec, frame, tracker, width: int,
                       height: int, stop: threading.Event) -> bool:
        cam_id = spec.id
        if self._detector is None or self._stopped(stop):
            return False
        with self._detector_lock:
            preds = self._detector.detect(frame)
        if self._stopped(stop):
            # A IA pode levar alguns segundos; se a câmera foi desligada nesse
            # intervalo, nada de rostos/snapshots podem ser salvos depois.
            return False
        tracks = tracker.update(preds, self.config.confidence)
        items = self._track_items(tracks, width, height)

        # O player mostra só pessoas.
        people = [item for item in items if item["class_id"] == PERSON_CLASS_ID]
        public = [
            {key: value for key, value in item.items() if key != "confidence"}
            for item in people[:50]
        ]
        now = time.time()
        self._set_state(
            cam_id, detections=public, updated_at=now,
            status="running", message="Analisando frames",
        )
        self._capture_crops(spec, frame, people, now, stop)
        found_people = bool(people)

        if not self.config.snapshot or self._stopped(stop):
            return found_people
        if now - self._last_event[cam_id] < self.config.event_cooldown_seconds:
            return found_people
        seen = self._seen_tracks[cam_id]
        fresh = [item for item in public if item["track_id"] not in seen]
        if not fresh:
            return found_people
        # Dedup por track_id, como no ClearCam: a mesma pessoa não gera
        # centenas de eventos enquanto permanece na imagem.
        for item in fresh:
            seen.add(item["track_id"])
        if len(seen) > 1000:
            seen.clear()
        event = fresh[0]
        self._last_event[cam_id] = now
        self._save_event(spec, frame, event, public, now, stop)
        return found_people

    def _save_event(self, spec: CameraSpec, frame, event: dict,
                    detections: list[dict], now: float,
                    stop: threading.Event | None = None) -> None:
        if stop is not None and self._stopped(stop):
            return
        import cv2

        cam_id = spec.id
        event_dir = self.events_dir / cam_id
        event_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{stamp}_{event['track_id']}_{event['class_id']}.jpg"
        annotated = frame.copy()
        for item in detections:
            x1 = int(item["x"])
            y1 = int(item["y"])
            x2 = int(x1 + item["w"])
            y2 = int(y1 + item["h"])
            cv2.rectangle(annotated, (x1, y1), (x2, y2), (57, 208, 163), 2)
        try:
            cv2.imwrite(str(event_dir / filename), annotated, [cv2.IMWRITE_JPEG_QUALITY, 85])
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("[%s][visão] falha ao salvar snapshot: %s", cam_id, exc)
            return

        record = {
            "id": f"{stamp}-{cam_id}-{event['track_id']}",
            "camera_id": cam_id,
            "camera_name": spec.name,
            "timestamp": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
            "label": "pessoa",
            "class_id": event["class_id"],
            "track_id": event["track_id"],
            "bbox": {
                "x": event["x"], "y": event["y"],
                "w": event["w"], "h": event["h"],
                "nx": event["nx"], "ny": event["ny"],
                "nw": event["nw"], "nh": event["nh"],
            },
            "snapshot": filename,
            "people": len(detections),
        }
        with self._events_lock:
            self._memory_events[cam_id].append(record)
            try:
                with (event_dir / "events.jsonl").open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError as exc:
                self.logger.warning("[%s][visão] falha ao registrar evento: %s", cam_id, exc)
            with self._state_lock:
                state = self._states.get(cam_id)
                if state is not None:
                    state.events += 1
        self.logger.info("[%s][visão] evento: pessoa #%s", cam_id, record["track_id"])
        # Fila própria: webhook/ntfy/Telegram jamais seguram este worker.
        self._notifier.enqueue(record, event_dir / filename)
