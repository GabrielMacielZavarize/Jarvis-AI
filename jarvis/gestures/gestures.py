"""Controle de janelas por gestos das mãos (webcam + MediaPipe Hands).

Uso:
    python gestures.py --preview             # abre a webcam e mostra os pontos da mão e o gesto
    python gestures.py --preview --dry-run   # idem, sem mexer em nenhuma janela
    python gestures.py                       # só o overlay, sem janela de preview
    python gestures.py --calibrate           # mede a sua mão em cada pose e grava gestos_calibracao.json

O motor (GestureEngine) consome um iterador de quadros BGR e não abre a câmera sozinho: o
runner deste arquivo abre a webcam direto para desenvolver, e o Jarvis liga/desliga tudo pela
ferramenta de voz gesture_control (JARVIS_ENABLE_GESTURES=true).

Privacidade: os quadros são processados na memória, neste computador, e descartados. Nada é
gravado nem enviado; só os eventos (ex.: "janela → monitor de cima") vão para o HUD local.

Gestos personalizáveis (OK, pinça, rock, joinha, tapar a câmera, duas mãos): o que cada um faz
está no gestos.json (gesture_mapping) e muda por voz com a ferramenta gesture_shortcuts.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import dataclasses
import hashlib
import json
import logging
import os
import queue
import re
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

import numpy as np
from livekit.agents import RunContext, function_tool, get_job_context

from jarvis.gestures import gesture_actions
from jarvis.gestures import gesture_mapping
from jarvis.pc import win_desktop
from jarvis.vision.camera import CameraError as HubCameraError
from jarvis.gestures.gesture_actions import DesktopActions, DryRunActions, GestureActionError, Target, describe_direction, monitor_label
from jarvis.gestures.gesture_engine import Command, Filter2D, GestureMachine, Hand, Pose, State, Status, Tuning, classify, hand_row
from jarvis.gestures.gesture_map import MapDrag, MapWindow, PanelFrame, uv_to_real, virtual_bounds, window_at
from jarvis.gestures.gesture_mapping import Binding, MappingError
from jarvis.gestures.gesture_overlay import Overlay, OverlayView
from jarvis.gestures.gesture_panel import GesturePanel
from jarvis.paths import REPO_DIR

logger = logging.getLogger("jarvis-gestures")

ROOT = REPO_DIR
MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task"
)
MODEL_SHA256 = "fbc2a30080c3c557093b5ddfc334698132eb341044ccee322ccf8bcf3607cde1"
MODEL_PATH = ROOT / ".cache" / "models" / "hand_landmarker.task"
DETECT_WIDTH = 640  # a detecção roda numa cópia reduzida do quadro
CAMERA_SIZE = (1280, 720)
AUTOSTART_ENV = "JARVIS_GESTURES_AUTOSTART"
FOCUS_CACHE_SECONDS = 1.0
FLASH_SECONDS = 2.2

ACTION_LABELS = {
    "throw": "Movendo a janela",
    "maximize": "Estendendo",
    "minimize": "Minimizando",
    "undo": "Desfazendo",
    "close": "Fechando",
    "tab": "Trocando de aba",
    "screen": "Mandando para a tela",
    "drop": "Movendo a janela",
}
# Câmera tapada pela palma: imagem escura ou quase lisa (desvio-padrão do cinza baixo).
COVER_FLAT_STD = 9.0
COVER_DARK_MEAN = 35.0
COVER_DARK_STD = 18.0
HINT_ARMED = "punho: pegar janela · polegar ↓: fechar · 2 dedos: abas · indicador parado: mouse"
HINT_GRAB = "mova e abra a mão: outro monitor · abra parado: estender · 1, 2 ou 3 dedos: tela"
HINT_MOUSE = "pinça ou fechar a mão: clique · segurar: arrastar · palma parada: sair"
HINT_MAP = "mão sobre uma janela do mapa e punho: pegar · leve a outra tela e abra a mão"
HINT_MAP_GRAB = "leve até outra tela no mapa e abra a mão para soltar"
HINT_POINT = "diga o que quer saber desse ponto · ex.: explica isso aqui"
# A mira some esse tempo depois de o indicador sair da tela (mão baixada ou outra pose).
AIM_LINGER_S = 1.0
PANEL_CAMERA_WIDTH = 220  # a câmera do painel é pequena: o motor entrega uma cópia reduzida
# Feed da webcam do servidor do HUD (processo do agente): a mesma qualidade do feed do HUD
# reaproveita o JPEG que o hub já codificou; o primeiro quadro inclui abrir a câmera (8 s).
HUD_STREAM_QUALITY = 70
HUD_FRAME_TIMEOUT_S = 10.0
# A mão vista pelo motor vai ao painel Câmera do HUD só com ele aberto (data channel sem garantia
# de entrega: um quadro perdido é substituído pelo próximo).
HANDS_STREAM_HZ = 12.0


class CameraError(RuntimeError):
    """The webcam could not be opened or stopped sending frames (message is user-facing)."""


# ───────────────────────── modelo e detector ─────────────────────────


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_model(path: Path = MODEL_PATH) -> Path:
    """Download MediaPipe's hand model once (to .cache/, ignored by git) and check its hash."""
    if path.exists() and _sha256(path) == MODEL_SHA256:
        return path
    import requests

    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    logger.info("Baixando o modelo de mãos do MediaPipe (≈8 MB)...")
    with requests.get(MODEL_URL, stream=True, timeout=30) as response:
        response.raise_for_status()
        with partial.open("wb") as handle:
            for chunk in response.iter_content(1 << 16):
                handle.write(chunk)
    if _sha256(partial) != MODEL_SHA256:
        partial.unlink(missing_ok=True)
        raise RuntimeError("O modelo de mãos baixado não confere com o hash esperado; nada foi usado.")
    partial.replace(path)
    return path


class HandTracker:
    """MediaPipe HandLandmarker (Tasks API) in video mode: the main hand, plus a second one for two-hand gestures."""

    def __init__(self, model_path: Path | None = None) -> None:
        import mediapipe as mp
        from mediapipe.tasks.python import BaseOptions, vision

        self._mp = mp
        options = vision.HandLandmarkerOptions(
            base_options=BaseOptions(model_asset_path=str(model_path or ensure_model())),
            running_mode=vision.RunningMode.VIDEO,
            num_hands=2,
            min_hand_detection_confidence=0.6,
            min_hand_presence_confidence=0.6,
            min_tracking_confidence=0.5,
        )
        self._landmarker = vision.HandLandmarker.create_from_options(options)
        self._last_ms = -1
        self._others: list[Hand] = []

    def other_hands(self) -> list[Hand]:
        """Hands besides the one detect() returned, from the same frame."""
        return list(self._others)

    def detect(self, frame: np.ndarray, t: float) -> Hand | None:
        """Hand in a mirrored BGR frame, or None."""
        import cv2

        height, width = frame.shape[:2]
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        image = self._mp.Image(image_format=self._mp.ImageFormat.SRGB, data=rgb)
        stamp = max(self._last_ms + 1, int(t * 1000))
        self._last_ms = stamp
        result = self._landmarker.detect_for_video(image, stamp)
        hands = [hand for index in range(len(result.hand_landmarks)) if (hand := hand_from_result(result, width / height, index))]
        self._others = hands[1:]
        return hands[0] if hands else None

    def close(self) -> None:
        self._landmarker.close()


def hand_from_result(result: Any, aspect: float, index: int = 0) -> Hand | None:
    """One hand (the first by default) of a HandLandmarkerResult, with the detector's confidence as Hand.score.

    The Tasks API only reports a score for the handedness (left/right); it drops when the hand
    is blurred, edge-on or half out of the frame, so the engine uses it to discard bad frames.
    """
    if len(result.hand_landmarks) <= index:
        return None
    points = np.array([[p.x, p.y, p.z] for p in result.hand_landmarks[index]], dtype=float)
    if points.shape != (21, 3) or not np.all(np.isfinite(points)):
        return None
    world = None
    if len(result.hand_world_landmarks) > index:
        world = np.array([[p.x, p.y, p.z] for p in result.hand_world_landmarks[index]], dtype=float)
        if world.shape != (21, 3) or not np.all(np.isfinite(world)):
            world = None
    handedness = result.handedness[index] if len(result.handedness) > index else None
    category = handedness[0] if handedness else None
    return Hand(
        points=points,
        world=world,
        aspect=aspect,
        handedness=category.category_name if category else "",
        score=float(category.score) if category else 1.0,
    )


# ───────────────────────── quadros ─────────────────────────


def _is_color(frame: np.ndarray) -> bool:
    """False for the IR camera (gray frames where B, G and R are the same)."""
    sample = frame[::8, ::8].astype(np.int16)
    return float(np.abs(sample[..., 0] - sample[..., 1]).mean() + np.abs(sample[..., 1] - sample[..., 2]).mean()) > 2.0


def open_webcam(index: int | None = None) -> Any:
    """Open the color webcam (the ASUS FHD one, never the IR camera) with DirectShow."""
    import cv2

    configured = os.environ.get("JARVIS_CAMERA_INDEX", "").strip()
    if index is None and configured.isdigit():
        index = int(configured)
    for candidate in [index] if index is not None else range(4):
        capture = cv2.VideoCapture(candidate, cv2.CAP_DSHOW)
        if not capture.isOpened():
            capture.release()
            continue
        capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, CAMERA_SIZE[0])
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, CAMERA_SIZE[1])
        capture.set(cv2.CAP_PROP_FPS, 30)
        for _ in range(15):
            ok, frame = capture.read()
            if ok and frame is not None:
                if _is_color(frame):
                    logger.info("Webcam %s aberta (%sx%s).", candidate, frame.shape[1], frame.shape[0])
                    return capture
                break
        capture.release()
    raise CameraError("Não consegui abrir a webcam: ela pode estar em uso por outro app (Teams, Zoom, câmera do Windows).")


def webcam_frames(index: int | None = None) -> Iterator[np.ndarray]:
    """Newest frame straight from the webcam (development runner; the Jarvis will use the camera hub).

    A reader thread keeps only the latest frame, so detecting a hand never makes the next read
    wait for another exposure (reading and detecting in series halves the frame rate).
    """
    capture = open_webcam(index)
    latest: dict[str, Any] = {"frame": None, "seq": 0, "error": None}
    changed = threading.Condition()
    stop = threading.Event()

    def reader() -> None:
        failures = 0
        while not stop.is_set():
            ok, frame = capture.read()
            if not ok or frame is None:
                failures += 1
                if failures > 60:
                    latest["error"] = CameraError("A webcam parou de enviar imagens.")
                    break
                time.sleep(0.02)
                continue
            failures = 0
            with changed:
                latest["frame"] = frame
                latest["seq"] += 1
                changed.notify_all()
        with changed:
            changed.notify_all()

    thread = threading.Thread(target=reader, name="gesture-webcam", daemon=True)
    thread.start()
    seen = 0
    try:
        while True:
            with changed:
                changed.wait_for(lambda: latest["seq"] != seen or not thread.is_alive(), timeout=2.0)
                if latest["error"] is not None:
                    raise latest["error"]
                if latest["seq"] == seen:
                    if not thread.is_alive():
                        raise CameraError("A webcam parou de enviar imagens.")
                    continue
                seen, frame = latest["seq"], latest["frame"]
            yield frame
    finally:
        stop.set()
        thread.join(timeout=2)
        capture.release()


def default_frames() -> tuple[Iterator[np.ndarray], str]:
    """Where the gesture engine gets its frames in the HUD server's process (jarvis.py).

    get_hub().frames() is the newest BGR frame, unmirrored (the engine mirrors it), shared with
    presence and the HUD feed. The voice agent is another process and uses ``hud_camera``.
    """
    try:
        from jarvis.vision.camera import get_hub  # type: ignore[import-not-found]
    except ImportError:
        return webcam_frames(), "webcam"
    return iter(get_hub().frames()), "hub da câmera"


def hud_camera() -> tuple[Iterator[np.ndarray], str]:
    """frames_factory of the voice agent's process (agent.py): the webcam belongs to the HUD server."""
    return hud_frames(), "webcam do HUD"


_CONTENT_LENGTH = re.compile(rb"content-length:\s*(\d+)", re.IGNORECASE)


def mjpeg_parts(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """The JPEGs of a multipart/x-mixed-replace feed (server.py's /api/camera/stream), in order,
    however the bytes were split into chunks."""
    buffer = bytearray()
    for chunk in chunks:
        buffer += chunk
        while True:
            head_end = buffer.find(b"\r\n\r\n")
            if head_end < 0:
                break
            start = head_end + 4
            match = _CONTENT_LENGTH.search(buffer, 0, head_end)
            if match is None:  # cabeçalho sem tamanho: não dá para achar o fim do JPEG
                del buffer[:start]
                continue
            end = start + int(match.group(1))
            if len(buffer) < end:
                break
            yield bytes(buffer[start:end])
            del buffer[:end]


def _hud_camera_error(base: str) -> str | None:
    """Why the HUD server's camera stopped (None when the user turned it off)."""
    import requests

    try:
        return requests.get(f"{base}/api/camera/state", timeout=2.0).json().get("error") or None
    except (requests.RequestException, ValueError):
        return None


def hud_frames(base: str | None = None, quality: int = HUD_STREAM_QUALITY) -> Iterator[np.ndarray]:
    """Newest webcam frame from the HUD server's camera hub, for the voice agent's process.

    The hub (camera.py) is the webcam's only owner, shared with presence, the HUD feed and the
    Jarvis' vision: opening the webcam again from another process fails while the server holds it.
    A reader thread keeps only the latest JPEG, so a slow detector skips frames instead of lagging.
    Ends normally when the user turns the camera off, like the hub's own frames().
    """
    import cv2
    import requests

    if base is None:
        from jarvis.core.settings import load_settings

        base = load_settings().hud_url
    try:
        response = requests.get(
            f"{base}/api/camera/stream", params={"quality": quality}, stream=True, timeout=(3.0, HUD_FRAME_TIMEOUT_S)
        )
    except requests.RequestException as exc:
        raise CameraError(f"O servidor do HUD não respondeu em {base}, e é ele que cuida da webcam.") from exc
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        response.close()
        raise CameraError(str(detail or f"O servidor do HUD respondeu {response.status_code} ao pedir a webcam."))

    latest: dict[str, Any] = {"jpeg": None, "seq": 0, "done": False, "lost": False}
    changed = threading.Condition()
    closing = threading.Event()

    def reader() -> None:
        try:
            for jpeg in mjpeg_parts(response.iter_content(chunk_size=65536)):
                with changed:
                    latest["jpeg"] = jpeg
                    latest["seq"] += 1
                    changed.notify_all()
        except Exception:
            if not closing.is_set():
                logger.debug("O feed da webcam do HUD caiu.", exc_info=True)
                latest["lost"] = True
        finally:
            with changed:
                latest["done"] = True
                changed.notify_all()

    thread = threading.Thread(target=reader, name="gesture-hud-camera", daemon=True)
    thread.start()
    seen = 0
    try:
        while True:
            with changed:
                if not changed.wait_for(lambda: latest["seq"] != seen or latest["done"], timeout=HUD_FRAME_TIMEOUT_S):
                    raise CameraError("A webcam parou de enviar imagens.")
                if latest["seq"] == seen:
                    break
                seen, jpeg = latest["seq"], latest["jpeg"]
            frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if frame is not None:
                yield frame
        if latest["lost"]:
            raise CameraError("Perdi a conexão com a webcam do servidor do HUD.")
        reason = _hud_camera_error(base)
        if reason:
            raise CameraError(reason)
    finally:
        closing.set()
        response.close()
        thread.join(timeout=2)


# ───────────────────────── motor ─────────────────────────


def _prepare(frame: np.ndarray) -> np.ndarray:
    """Reduced, mirrored copy of a frame (selfie view: your right is the image's right)."""
    height, width = frame.shape[:2]
    if width > DETECT_WIDTH:
        import cv2

        frame = cv2.resize(frame, (DETECT_WIDTH, round(height * DETECT_WIDTH / width)), interpolation=cv2.INTER_AREA)
    return np.ascontiguousarray(frame[:, ::-1])


def camera_covered(frame: np.ndarray) -> bool:
    """True when the palm covers the lens: a dark or almost flat image."""
    gray = frame[::8, ::8].astype(np.float32).mean(axis=2)
    spread = float(gray.std())
    return spread < COVER_FLAT_STD or (float(gray.mean()) < COVER_DARK_MEAN and spread < COVER_DARK_STD)


class MicSwitch:
    """Mutes/unmutes what the Jarvis hears in the voice session (tapar a câmera).

    Bound by agent.py to the AgentSession; the change runs on the session's event loop.
    """

    def __init__(self) -> None:
        self._session: Any | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind(self, session: Any, loop: asyncio.AbstractEventLoop) -> None:
        self._session, self._loop = session, loop

    def unbind(self) -> None:
        self._session = self._loop = None

    def toggle(self) -> str:
        session, loop = self._session, self._loop
        if session is None or loop is None or loop.is_closed():
            raise GestureActionError("O microfone do Jarvis só muda com uma conversa de voz ligada.")
        enabled = not session.input.audio_enabled
        loop.call_soon_threadsafe(session.input.set_audio_enabled, enabled)
        if enabled:
            return "Microfone do Jarvis ligado: estou ouvindo de novo."
        return "Microfone do Jarvis mudo. Tape a câmera de novo para eu voltar a ouvir."


MIC = MicSwitch()


class GestureEngine:
    """Frames → hand → commands → desktop actions, with overlay and events.

    Host-agnostic: give it any iterator of BGR frames (webcam, camera hub, a test list) and an
    actions object. run(stop_event) blocks until the frames end or stop_event is set.
    """

    def __init__(
        self,
        frames: Iterable[np.ndarray],
        actions: Any,
        *,
        tracker: Any | None = None,
        overlay: Overlay | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
        tuning: Tuning | None = None,
        clock: Callable[[], float] = time.monotonic,
        preview: bool = False,
        armed: bool = False,
        mouse: bool = False,
        on_ready: Callable[[], None] | None = None,
        trace: Any | None = None,
        bindings: Callable[[str], Binding | None] = gesture_mapping.binding_for,
        mic: Callable[[], str] | None = None,
        panel: Any | None = None,
        show_panel: bool = False,
        stream_hands: Callable[[], bool] | None = None,
    ) -> None:
        self.frames = frames
        self.actions = actions
        self.tracker = tracker
        self.overlay = overlay
        self.emit = emit or (lambda _event: None)
        self.machine = GestureMachine(tuning or Tuning.load())  # gestos_calibracao.json, se existir
        self.clock = clock
        self.preview = preview
        self.on_ready = on_ready
        self.trace = trace  # arquivo para números de calibração (nunca imagens)
        self.calibrated = self.machine.tuning != Tuning()  # limiares pessoais em uso
        self.bindings = bindings
        self.mic = mic or MIC.toggle
        self.fps = 0.0
        self.hand: Hand | None = None
        self._requests: queue.Queue[str] = queue.Queue()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gesture-action")
        self._target: Target | None = None
        self._aim: tuple[str | None, str | None] = (None, None)  # (direção, monitor de destino)
        self._flash: tuple[str, str, float] | None = None
        self._focus: tuple[Any, float] | None = None
        self._last_t: float | None = None
        self._stopping = False
        # Painel de gestos (câmera + mapa das telas): cursor da mão no mapa e janela arrastada.
        self.panel = panel
        self._map_filter = Filter2D(min_cutoff=0.8, beta=4.0)
        self._map_cursor: tuple[float, float] | None = None
        self._hover: MapWindow | None = None
        self._drag: MapDrag | None = None
        self._mouse_uv: tuple[float, float] | None = None
        self._hand_release = False  # o quadro atual soltou a janela com a mão à vista (não perdeu a mão)
        self._marked: tuple[tuple[int, int], float] | None = None  # (ponto físico, até quando)
        # Painel Câmera do HUD aberto: a mão e o que o motor diz dela vão para lá.
        self.stream_hands = stream_hands or (lambda: False)
        self._hands_at: float | None = None
        self._hands_shown = False
        if armed:
            self.request("arm")
        if mouse:
            self.request("mouse_on")
        if show_panel:
            self.request("panel_on")

    def request(
        self,
        action: Literal[
            "arm", "disarm", "mouse_on", "mouse_off", "panel_on", "panel_off", "panel_toggle", "talk_on", "talk_off", "quit"
        ],
    ) -> None:
        """Thread-safe control (voice tool, preview keys); applied on the next frame."""
        self._requests.put(action)

    @property
    def status(self) -> Status:
        return self.machine.status(self.clock())

    @property
    def panel_visible(self) -> bool:
        return bool(self.panel is not None and self.panel.visible)

    def run(self, stop_event: threading.Event) -> None:
        owns_tracker = self.tracker is None
        self.tracker = self.tracker or HandTracker()
        if self.overlay:
            self.overlay.start()
        if self.panel is not None:
            self.panel.start()
        first = True
        try:
            for frame in self.frames:
                if stop_event.is_set() or self._stopping:
                    break
                if frame is None:
                    continue
                image = self.process(frame)
                if first:
                    first = False
                    if self.on_ready:
                        self.on_ready()
                if self.preview and not self._show_preview(image):
                    break
        finally:
            for command in self.machine.disarm(self.clock()):  # nunca deixa o botão do mouse preso
                if command.kind == "mouse_up":
                    self._dispatch(command, self.clock())
            self._emit("state", state="off")
            close = getattr(self.frames, "close", None)
            if callable(close):
                close()
            if owns_tracker and self.tracker is not None:
                self.tracker.close()
            if self.overlay:
                self.overlay.close()
            if self.panel is not None:
                self.panel.set_visible(False)
                self.panel.close()
            self._executor.shutdown(wait=True)
            if self.preview:
                import cv2

                cv2.destroyAllWindows()

    def process(self, frame: np.ndarray) -> np.ndarray:
        t = self.clock()
        if self._last_t is not None and t > self._last_t:
            self.fps = 0.9 * self.fps + 0.1 * (1.0 / (t - self._last_t)) if self.fps else 1.0 / (t - self._last_t)
        self._last_t = t
        self._apply_requests(t)
        image = _prepare(frame)
        self.hand = self.tracker.detect(image, t)
        holding = self.machine.state == State.GRAB
        others = self.tracker.other_hands() if self.hand is not None and hasattr(self.tracker, "other_hands") else []
        if others:
            commands = self.machine.step_pair(t, self.hand, others[0])
        else:
            commands = self.machine.step(t, self.hand)
        commands += self.machine.cover(t, self.hand is None and camera_covered(image))
        self._hand_release = holding and self.hand is not None and all(c.kind != "disarmed" for c in commands)
        self._update_map(t)
        for command in commands:
            self._dispatch(command, t)
        self._hand_release = False
        self._refresh_overlay(t)
        self._refresh_panel(image)
        self._stream_hands(t, others)
        if self.trace is not None:
            self._write_trace(t, commands)
        return image

    def _write_trace(self, t: float, commands: list[Command]) -> None:
        import json

        status = self.machine.status(t)
        row: dict[str, Any] = {"t": round(t, 3), "state": status.state.value, "pose": status.pose.value}
        if self.hand is not None:
            # "raw" é a pose do quadro (pontos suavizados); "pose" é a estável, depois da histerese.
            shape = self.machine.shape or classify(self.hand, self.machine.tuning)
            quality = self.machine.quality
            row["raw"] = shape.pose.value
            row["center"] = [round(value, 3) for value in shape.center]
            row.update({key: round(value, 3) for key, value in shape.metrics.items()})
            if quality is not None:
                row["quality"] = round(quality.value, 3)
                if quality.reason:
                    row["rejected"] = quality.reason
            row.update(hand_row(self.hand))  # pontos brutos: é o que o replay dos testes consome
        if commands:
            row["commands"] = [command.kind for command in commands if command.kind != "mouse_move"]
        print(json.dumps(row), file=self.trace, flush=True)

    # ── comandos ──

    def _apply_requests(self, t: float) -> None:
        while True:
            try:
                action = self._requests.get_nowait()
            except queue.Empty:
                return
            if action == "quit":
                self._stopping = True
                continue
            if action.startswith("panel_"):
                self._set_panel({"panel_on": True, "panel_off": False}.get(action, not self.panel_visible), t)
                continue
            if action.startswith("talk_"):
                self.machine.set_talking(t, action == "talk_on")
                continue
            commands = {
                "arm": lambda: self.machine.arm(t),
                "disarm": lambda: self.machine.disarm(t),
                "mouse_on": lambda: self.machine.set_mouse(t, True),
                "mouse_off": lambda: self.machine.set_mouse(t, False),
            }[action]()
            for command in commands:
                self._dispatch(command, t)

    def _dispatch(self, command: Command, t: float) -> None:
        kind = command.kind
        try:
            if kind == "mouse_move" and command.point:
                self._mouse_uv = command.point
                self.actions.mouse_move(*command.point)
            elif kind in ("mouse_down", "mouse_up", "click"):
                getattr(self.actions, kind)()
            elif kind == "grab":
                self._grab(t)
            elif kind == "panel":
                self._set_panel(not self.panel_visible, t)
            elif kind == "aim" and self._drag is not None:
                return  # no mapa o destino é a tela sob a mão, não a direção do movimento
            elif kind == "aim":
                label = None
                if command.direction and self._target is not None:
                    label = self.actions.aim(self._target, command.direction, command.vector)
                self._aim = (command.direction, label)
                self._emit("aim", direction=command.direction, target=label)
            elif kind in ("throw", "maximize", "cancel") and self._drag is not None:
                if kind != "cancel" or self._hand_release:
                    self._drop(t)
                else:
                    self._drag = None
                    self._dispatch(command, t)
            elif kind == "cancel":
                self._target = None
                self._aim = (None, None)
                self._flash = ("Cancelado", "info", t + 1.2)
                self._emit("cancel")
            elif kind in ("throw", "maximize", "close"):
                self._drag = None
                target, self._target = self._target, None
                self._aim = (None, None)
                if target is None:
                    return
                args = (target, command.direction, command.vector) if kind == "throw" else (target,)
                self._submit(kind, getattr(self.actions, kind), *args, title=target.title)
            elif kind in ("minimize", "undo"):
                self._submit(kind, getattr(self.actions, kind))
            elif kind == "tab":
                self._submit(kind, self.actions.tab, command.step)
            elif kind == "screen":
                target, self._target = self._target, None
                self._aim = (None, None)
                if target is not None:
                    self._submit(kind, self.actions.to_screen, target, command.step, title=target.title)
            elif kind == "gesture" and command.name:
                self._gesture(command.name)
            elif kind in ("armed", "disarmed", "mouse_on", "mouse_off"):
                state = {"armed": "armed", "disarmed": "idle", "mouse_on": "mouse", "mouse_off": "armed"}[kind]
                if kind == "disarmed":
                    self._target = None
                    self._drag = None
                logger.info("Gestos: %s", kind)
                self._emit("state", state=state)
        except Exception:
            logger.exception("Falha ao tratar o gesto '%s'.", kind)

    def _grab(self, t: float) -> None:
        hover = self._hover if self.panel_visible else None
        if hover is not None and self._map_cursor is not None:
            # Modo mapa: o punho pega a janela que está sob a mão no mapa, não a que está em foco.
            screens = self.panel.desktop().monitors
            source = win_desktop.monitor_for_rect(hover.rect, list(screens))
            self._drag = MapDrag(item=hover, source=source, grab_point=self._map_cursor)
            self._drag.update(self._map_cursor, screens)
            browser = hover.process in gesture_actions._pc().BROWSER_PROCESSES
            self._target = Target(window=hover.window, monitor=source, browser=browser)
            self._aim = (None, None)
            self._emit("grab", title=self._target.title, browser=browser, map=True)
            return
        target = self.actions.grab()
        if target is None:
            self.machine.abort(t)
            self._flash = ("Nenhuma janela em foco", "warn", t + FLASH_SECONDS)
            return
        self._target = target
        self._aim = (None, None)
        self._emit("grab", title=target.title, browser=target.browser)

    def _binding(self, gesture: str) -> Binding | None:
        try:
            return self.bindings(gesture)
        except Exception:
            logger.exception("Falha ao ler o gestos.json.")
            return None

    def _gesture(self, gesture: str) -> None:
        """A customizable gesture: run what gestos.json binds it to (nothing when unbound)."""
        binding = self._binding(gesture)
        if binding is None:
            logger.info("Gesto %s sem ação.", gesture)
            return
        actions = self.actions
        value = binding.value
        if binding.kind == "layout":
            call: tuple[Callable[..., str], tuple[Any, ...]] = (actions.layout, (value,))
        elif binding.kind == "app":
            call = (actions.launch, (value,))
        elif binding.kind == "site":
            call = (actions.site, (value,))
        elif binding.kind == "atalho":
            call = (actions.shortcut, (binding.keys, value))
        elif value in ("play_pause", "next", "previous"):
            call = (actions.media, (value,))
        elif value in ("volume_up", "volume_down", "mute", "unmute"):
            call = (actions.volume, ({"volume_up": "up", "volume_down": "down"}.get(value, value),))
        elif value in ("maximize", "restore", "minimize"):
            call = (actions.focus_window, (value,))
        elif value in ("next_tab", "previous_tab"):
            call = (actions.tab, (1 if value == "next_tab" else -1,))
        elif value == "mic_toggle":
            call = (self.mic, ())
        else:  # undo, show_desktop
            call = (getattr(actions, value), ())
        label = binding.label
        self._submit(gesture, call[0], *call[1], label=label[0].upper() + label[1:])

    def _drop(self, t: float) -> None:
        drag, self._drag = self._drag, None
        target, self._target = self._target, None
        self._aim = (None, None)
        if drag is None or target is None:
            return
        if not drag.moves or drag.dest is None:
            self._flash = ("Ficou no mesmo monitor", "info", t + 1.2)
            self._emit("cancel")
            return
        self._submit("drop", self.actions.drop, target, drag.dest, title=target.title)

    # ── apontar ──

    def _bounds(self) -> tuple[int, int, int, int]:
        bounds = getattr(self.actions, "virtual_bounds", None)
        return bounds() if callable(bounds) else virtual_bounds(win_desktop.monitors())

    def pointed_screen_point(self, max_age: float) -> tuple[int, int] | None:
        """Where the user pointed with the index finger in the last ``max_age`` s, in physical pixels."""
        point = self.machine.pointed_at(self.clock(), max_age)
        return uv_to_real(*point, self._bounds()) if point is not None else None

    def mark_point(self, point: tuple[int, int], seconds: float, title: str) -> None:
        """Hold the crosshair on ``point`` (physical pixels) for ``seconds``, e.g. before a click."""
        until = self.clock() + seconds
        self._marked = ((int(point[0]), int(point[1])), until)
        self._flash = (title, "armed", until)

    def _aim_point(self, t: float) -> tuple[int, int] | None:
        marked = self._marked
        if marked is not None and t < marked[1]:
            return marked[0]
        point = self.machine.aim(t, AIM_LINGER_S)
        return uv_to_real(*point, self._bounds()) if point is not None else None

    # ── painel de gestos (câmera + mapa das telas) ──

    def _set_panel(self, on: bool, t: float) -> None:
        if self.panel is None:
            self._flash = ("Painel de gestos indisponível", "warn", t + FLASH_SECONDS)
            return
        if on == self.panel.visible:
            return
        self.panel.set_visible(on)
        if not on:
            self._hover = None
            self._map_cursor = None
            if self._drag is not None:  # esconder o painel no meio do arrasto cancela
                self._drag = None
                self._target = None
                self.machine.abort(t)
        self._flash = ("Painel de gestos " + ("aberto" if on else "fechado"), "info", t + 1.2)
        logger.info("Painel de gestos %s.", "aberto" if on else "fechado")
        self._emit("panel", visible=on)

    def _update_map(self, t: float) -> None:
        """Move the hand cursor on the map (only with the panel open and outside the air mouse)."""
        state = self.machine.state
        shape = self.machine.shape
        if not self.panel_visible or state not in (State.ARMED, State.GRAB, State.CLOSE):
            self._map_cursor = None
            self._hover = None
            self._map_filter.reset()
            return
        if self.hand is None or shape is None:
            self._hover = None if self._drag is None else self._hover
            return
        px, py = self._map_filter(t, shape.pointer)
        x0, y0, x1, y1 = self.machine.tuning.mouse_box
        u = min(1.0, max(0.0, (px - x0) / (x1 - x0)))
        v = min(1.0, max(0.0, (py - y0) / (y1 - y0)))
        desktop = self.panel.desktop()
        self._map_cursor = point = uv_to_real(u, v, virtual_bounds(desktop.monitors))
        if self._drag is not None:
            self._drag.update(point, desktop.monitors)
        elif state == State.ARMED:
            self._hover = window_at(point, desktop.windows)

    def _refresh_panel(self, image: np.ndarray) -> None:
        if not self.panel_visible:
            return
        t = self.clock()
        status = self.machine.status(t)
        step = max(1, image.shape[1] // PANEL_CAMERA_WIDTH)
        camera = np.ascontiguousarray(image[::step, ::step, ::-1])  # BGR → RGB, cópia pequena
        mouse = None
        if status.state == State.MOUSE and self._mouse_uv is not None:
            mouse = uv_to_real(*self._mouse_uv, virtual_bounds(self.panel.desktop().monitors))
        hint = HINT_MOUSE if status.state == State.MOUSE else HINT_MAP
        self.panel.show(
            PanelFrame(
                view=self.view(t),
                state=status.state.value,
                camera=camera,
                hand=None if self.hand is None else np.array(self.hand.points[:, :2]),
                cursor=self._map_cursor,
                closed=status.state == State.GRAB,
                mouse=mouse,
                hover=self._hover.hwnd if self._hover is not None else None,
                drag=dataclasses.replace(self._drag) if self._drag is not None else None,
                fps=self.fps,
                hint=hint,
            )
        )

    def _stream_hands(self, t: float, others: list[Hand]) -> None:
        """The hands in the frame and what the engine makes of them, for the HUD's Câmera panel.

        Points are normalized to the mirrored frame (selfie view), flattened as x0, y0, x1, y1...
        A frame without hands goes once, so the HUD clears the drawing, and then nothing until a
        hand comes back.
        """
        if not self.stream_hands():
            self._hands_shown = False
            return
        visible = self.hand is not None
        if not visible and not self._hands_shown:
            return
        if self._hands_at is not None and visible and t - self._hands_at < 1.0 / HANDS_STREAM_HZ:
            return
        self._hands_at, self._hands_shown = t, visible
        status = self.machine.status(t)
        hands = [self.hand, *others] if self.hand is not None else []
        view = self.view(t)
        self._emit(
            "hands",
            hands=[[round(float(value), 3) for value in hand.points[:, :2].ravel()] for hand in hands],
            pose=status.pose.value,
            state=status.state.value,
            title=view.title if view else None,
            detail=view.detail if view else None,
            progress=round(view.progress, 2) if view and view.progress is not None else None,
            tone=view.tone if view else None,
            fps=round(self.fps),
        )

    def _submit(
        self, name: str, func: Callable[..., str], *args: Any, title: str | None = None, label: str | None = None
    ) -> None:
        self._flash = (f"{label or ACTION_LABELS[name]}…", "info", self.clock() + 5.0)

        def job() -> None:
            try:
                message, ok = func(*args), True
            except GestureActionError as exc:
                message, ok = str(exc), False
            except Exception:
                logger.exception("Falha na ação de gesto '%s'.", name)
                message, ok = "Algo deu errado nessa ação.", False
            self._flash = (message, "ok" if ok else "error", self.clock() + FLASH_SECONDS)
            logger.info("Gesto %s: %s", name, message)
            self._emit("action", action=name, ok=ok, message=message, title=title)

        self._executor.submit(job)

    def _emit(self, event: str, **data: Any) -> None:
        try:
            self.emit({"event": event, **data})
        except Exception:
            logger.debug("Falha ao emitir o evento de gesto '%s'.", event, exc_info=True)

    # ── overlay ──

    def view(self, t: float) -> OverlayView | None:
        """What the overlay should say right now (None hides it)."""
        status = self.machine.status(t)
        target = self._target
        if status.state == State.CLOSE and target is not None:
            what = "ABA" if target.browser else "JANELA"
            return OverlayView(f"FECHAR {what}? {target.title}", "segure o polegar para baixo · solte para cancelar", status.progress, "danger")
        if status.state == State.GRAB and target is not None and status.charging == "screen" and status.screen:
            return OverlayView(f"→ TELA {status.screen}", f"segure os dedos parados · {target.title}", status.progress, "armed")
        if status.state == State.GRAB and target is not None and self._drag is not None:
            drag = self._drag
            if drag.moves and drag.dest is not None:
                screens = list(self.panel.desktop().monitors) if self.panel is not None else []
                label = monitor_label(drag.dest, screens)
                return OverlayView(f"→ {label.upper()}", f"abra a mão para soltar · {target.title}", None, "armed")
            return OverlayView(f"SEGURANDO · {target.title}", HINT_MAP_GRAB, None, "info")
        if status.state == State.GRAB and target is not None:
            direction, label = self._aim
            if direction and label:
                return OverlayView(f"→ {label.upper()}", f"abra a mão para soltar · {target.title}", None, "armed")
            if direction:
                return OverlayView(f"Não há {describe_direction(direction)}", target.title, None, "warn")
            return OverlayView(f"SEGURANDO · {target.title}", HINT_GRAB, None, "info")
        if status.charging == "gesture" and status.gesture and (status.progress or 0) > 0.15:
            binding = self._binding(status.gesture)
            if binding is not None:
                info = gesture_mapping.GESTURES[status.gesture]
                return OverlayView(binding.label.upper(), f"{info.name} · segure para confirmar", status.progress, "armed")
        flash = self._flash
        if flash and t < flash[2]:
            return OverlayView(flash[0], "", None, flash[1])
        if status.state == State.MOUSE:
            if status.charging == "mouse_off":
                return OverlayView("SAINDO DO MOUSE…", "mantenha a palma parada", status.progress, "info")
            return OverlayView("MOUSE NO AR" + (" · ARRASTANDO" if status.dragging else ""), HINT_MOUSE, None, "info")
        if status.state == State.ARMED:
            if self.machine.pointing:
                return OverlayView("APONTANDO", HINT_POINT, None, "info")
            if status.charging == "mouse_on":
                return OverlayView("MOUSE NO AR…", "continue apontando", status.progress, "info")
            if status.charging == "panel":
                what = "FECHANDO" if self.panel_visible else "ABRINDO"
                return OverlayView(f"{what} O PAINEL…", "mantenha os dois dedos parados", status.progress, "info")
            if self._hover is not None:
                return OverlayView("GESTOS ATIVOS", f"punho: pegar '{self._hover.title}'", None, "armed")
            return OverlayView("GESTOS ATIVOS", HINT_ARMED, None, "armed")
        if status.charging == "arm" and (status.progress or 0) > 0.15:
            return OverlayView("ARMANDO GESTOS…", "mantenha a mão aberta parada", status.progress, "info")
        return None

    def _area(self, t: float) -> tuple[int, int, int, int] | None:
        monitor = None
        status = self.machine.status(t)
        if status.state in (State.GRAB, State.CLOSE) and self._target is not None:
            monitor = self._target.monitor
        else:
            if self._focus is None or t - self._focus[1] > FOCUS_CACHE_SECONDS:
                try:
                    probe = self.actions.cursor_monitor if status.state == State.MOUSE else self.actions.focus_monitor
                    self._focus = (probe(), t)
                except Exception:
                    self._focus = (None, t)
            monitor = self._focus[0]
        return tuple(monitor.work) if monitor is not None else None

    def _refresh_overlay(self, t: float) -> None:
        if self.overlay is None:
            return
        view = self.view(t)
        if view is not None and view.progress is not None:
            view = OverlayView(view.title, view.detail, round(view.progress * 50) / 50, view.tone)
        self.overlay.show(view, self._area(t) if view is not None else None)
        try:
            self.overlay.aim(self._aim_point(t))
        except Exception:
            logger.debug("Falha ao posicionar a mira.", exc_info=True)

    # ── preview ──

    def _show_preview(self, image: np.ndarray) -> bool:
        import cv2

        canvas = image.copy()
        draw_hand(canvas, self.hand)
        status = self.machine.status(self.clock())
        view = self.view(self.clock())
        lines = [
            f"estado: {status.state.value}   pose: {status.pose.value}   {self.fps:4.1f} fps",
            view.title if view else "mostre a mão aberta parada para armar",
        ]
        if self.hand is not None:
            shape = self.machine.shape or classify(self.hand, self.machine.tuning)
            fingers = " ".join(f"{name[:3]}:{'E' if shape.extended[name] else ('d' if shape.folded[name] else '-')}" for name in shape.extended)
            lines.append(f"{fingers}  pinça:{shape.pinch:.2f}")
            lines.append(confidence_line(self.machine.quality, shape.pose, status.pose))
        lines.append("calibração: pessoal" if self.calibrated else "calibração: padrão (python gestures.py --calibrate)")
        for row, text in enumerate(lines):
            y = 24 + row * 22
            cv2.putText(canvas, _ascii(text), (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 0), 3, cv2.LINE_AA)
            cv2.putText(canvas, _ascii(text), (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 230, 120), 1, cv2.LINE_AA)
        if status.progress is not None:
            width = canvas.shape[1] - 20
            cv2.rectangle(canvas, (10, canvas.shape[0] - 18), (10 + int(width * status.progress), canvas.shape[0] - 10), (0, 210, 255), -1)
        if self.hand is not None and self.machine.quality is not None:
            draw_confidence(canvas, self.machine.quality.value)
        cv2.imshow(PREVIEW_TITLE, cv2.resize(canvas, None, fx=1.5, fy=1.5))
        key = cv2.waitKey(1) & 0xFF
        if key in (ord("q"), 27) or cv2.getWindowProperty(PREVIEW_TITLE, cv2.WND_PROP_VISIBLE) < 1:
            return False
        if key == ord("a"):
            self.request("arm")
        elif key == ord("d"):
            self.request("disarm")
        elif key == ord("m"):
            self.request("mouse_off" if status.state == State.MOUSE else "mouse_on")
        elif key == ord("p"):
            self.request("panel_toggle")
        return True


PREVIEW_TITLE = "Jarvis - gestos (q sai, a arma, d desarma, m mouse, p painel)"
HAND_CONNECTIONS = (
    (0, 1), (1, 2), (2, 3), (3, 4), (0, 5), (5, 6), (6, 7), (7, 8), (5, 9), (9, 10), (10, 11), (11, 12),
    (9, 13), (13, 14), (14, 15), (15, 16), (13, 17), (0, 17), (17, 18), (18, 19), (19, 20),
)  # fmt: skip


def _ascii(text: str) -> str:
    """OpenCV's Hershey fonts only draw ASCII."""
    import unicodedata

    text = text.replace("→", "->").replace("↓", "v").replace("·", "|").replace("…", "...")
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def confidence_line(quality: Any, raw: Pose, stable: Pose) -> str:
    """Preview line: detector confidence, share of the hand in the frame, raw and stable pose."""
    if quality is None:
        return f"pose do quadro: {raw.value}   estável: {stable.value}"
    text = f"confiança {quality.score:.2f}  no quadro {quality.inside:.0%}  quadro: {raw.value}  estável: {stable.value}"
    if quality.reason:
        text += f"  DESCARTADO ({quality.reason})"
    return text


def draw_confidence(canvas: np.ndarray, value: float) -> None:
    """Vertical bar on the right edge: green when the frame is trusted, red when it is not."""
    import cv2

    height, width = canvas.shape[:2]
    top, bottom = 20, height - 30
    level = bottom - int((bottom - top) * max(0.0, min(1.0, value)))
    color = (80, 220, 80) if value >= 0.8 else ((0, 200, 255) if value >= 0.5 else (60, 60, 255))
    cv2.rectangle(canvas, (width - 18, top), (width - 8, bottom), (60, 60, 60), 1)
    cv2.rectangle(canvas, (width - 17, level), (width - 9, bottom - 1), color, -1)


def draw_hand(canvas: np.ndarray, hand: Hand | None) -> None:
    import cv2

    if hand is None:
        return
    height, width = canvas.shape[:2]
    points = [(int(x * width), int(y * height)) for x, y, _ in hand.points]
    for start, end in HAND_CONNECTIONS:
        cv2.line(canvas, points[start], points[end], (255, 200, 0), 2, cv2.LINE_AA)
    for index, point in enumerate(points):
        cv2.circle(canvas, point, 5 if index in (4, 8) else 3, (0, 255, 200), -1, cv2.LINE_AA)


# ───────────────────────── serviço (voz e Jarvis) ─────────────────────────


class GestureService:
    """One gesture engine per process, on a background thread, turned on/off by voice."""

    def __init__(
        self,
        frames_factory: Callable[[], tuple[Iterator[np.ndarray], str]] = default_frames,
        actions_factory: Callable[[], Any] = DesktopActions,
        overlay_factory: Callable[[], Overlay | None] = Overlay,
        tracker_factory: Callable[[], Any] = HandTracker,
        panel_factory: Callable[[], Any | None] = GesturePanel,
    ) -> None:
        self.frames_factory = frames_factory
        self.actions_factory = actions_factory
        self.overlay_factory = overlay_factory
        self.tracker_factory = tracker_factory
        self.panel_factory = panel_factory
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._engine: GestureEngine | None = None
        self._error: str | None = None
        self._source = ""
        self._listeners: dict[str, Callable[[dict[str, Any]], None]] = {}
        # O painel Câmera do HUD está aberto: o motor manda a mão para ele (vale para o próximo motor também).
        self.streaming = False

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def set_listener(self, name: str, listener: Callable[[dict[str, Any]], None] | None) -> None:
        if listener is None:
            self._listeners.pop(name, None)
        else:
            self._listeners[name] = listener

    def _emit(self, event: dict[str, Any]) -> None:
        for listener in list(self._listeners.values()):
            try:
                listener(event)
            except Exception:
                logger.debug("Falha num ouvinte de gestos.", exc_info=True)

    def start(self, mouse: bool = False, wait: float = 15.0, panel: bool = False) -> str:
        with self._lock:
            if self.running and self._engine is not None:
                if panel:
                    self._engine.request("panel_on")
                    return "Os gestos já estavam ligados; abri o painel de gestos."
                if mouse:
                    self._engine.request("mouse_on")
                    return "Os gestos já estavam ligados; liguei o mouse no ar."
                self._engine.request("arm")
                return "Os gestos já estavam ligados (armados agora)."
            self._error = None
            self._stop = threading.Event()
            self._ready = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(mouse, panel), name="gestures", daemon=True)
            self._thread.start()
        self._ready.wait(wait)
        if self._error:
            return f"Não consegui ligar os gestos: {self._error}"
        if not self.running:
            return "Os gestos não ficaram ligados (a câmera fechou logo depois de abrir)."
        if self._engine is None or not self._ready.is_set():
            return "Estou ligando a câmera dos gestos; pode levar alguns segundos."
        mode = " com o mouse no ar" if mouse else ""
        if panel:
            return (
                f"Gestos ligados (câmera: {self._source}) com o painel de gestos no canto: ele mostra a "
                "câmera e o mapa das telas. Ponha a mão sobre uma janela do mapa, feche a mão para pegá-la, "
                "leve até outra tela e abra a mão para soltar. Dois dedos parados por um segundo fecham o painel."
            )
        return (
            f"Gestos ligados{mode} (câmera: {self._source}) e já armados. Punho pega a janela em foco; "
            "mova e abra a mão para jogá-la no monitor daquele lado. Sem uso, desarmam sozinhos; "
            "para rearmar, mão aberta parada por um segundo."
        )

    def _run(self, mouse: bool, panel: bool = False) -> None:
        try:
            tracker = self.tracker_factory()
            frames, self._source = self.frames_factory()
            engine = GestureEngine(
                frames,
                self.actions_factory(),
                tracker=tracker,
                overlay=self.overlay_factory(),
                emit=self._emit,
                armed=True,
                mouse=mouse,
                on_ready=self._ready.set,
                panel=self.panel_factory(),
                show_panel=panel,
                stream_hands=lambda: self.streaming,
            )
            self._engine = engine
            try:
                engine.run(self._stop)
            finally:
                close = getattr(tracker, "close", None)
                if callable(close):
                    close()
        except (CameraError, HubCameraError) as exc:
            self._error = str(exc)
        except Exception as exc:
            logger.exception("O controle por gestos parou com erro.")
            self._error = f"{type(exc).__name__}: {exc}"
        finally:
            self._engine = None
            self._ready.set()

    def stop(self, wait: float = 5.0) -> str:
        with self._lock:
            if not self.running:
                return "Os gestos já estavam desligados."
            self._stop.set()
            thread = self._thread
        if thread:
            thread.join(wait)
        return "Gestos desligados; a webcam foi liberada." if not self.running else "Pedi para desligar os gestos."

    def set_mouse(self, on: bool) -> str:
        if not self.running or self._engine is None:
            return self.start(mouse=True) if on else "Os gestos estão desligados, então o mouse no ar também."
        self._engine.request("mouse_on" if on else "mouse_off")
        return "Mouse no ar ligado: o indicador move o cursor e a pinça clica." if on else "Mouse no ar desligado."

    def set_panel(self, on: bool) -> str:
        """Show/hide the corner panel (webcam + map of the screens); showing it starts the gestures."""
        if not self.running or self._engine is None:
            return self.start(panel=True) if on else "Os gestos estão desligados, então o painel também."
        if self._engine.panel is None:
            return "O painel de gestos não está disponível nesta sessão."
        self._engine.request("panel_on" if on else "panel_off")
        if on:
            return "Painel de gestos aberto no canto, com a câmera e o mapa das telas."
        return "Painel de gestos fechado; os gestos continuam ligados."

    def set_stream(self, on: bool) -> str:
        """The HUD's Câmera panel opened or closed: send it the hands the engine sees, or stop."""
        self.streaming = on
        if not on:
            return "O HUD não recebe mais a mão."
        return "O HUD recebe a mão que os gestos veem." if self.running else "Os gestos estão desligados: ligue para ver a mão no HUD."

    def snapshot(self) -> dict[str, Any]:
        """What the HUD's Gestos panel shows: on/off, the state of the hand machine and the panel."""
        engine = self._engine
        if not self.running or engine is None:
            return {"running": False, "state": "off", "panel": False, "hand": False, "fps": 0, "source": "", "error": self._error}
        status = engine.status
        states = {State.IDLE: "idle", State.ARMED: "armed", State.GRAB: "grab", State.CLOSE: "close", State.MOUSE: "mouse"}
        return {
            "running": True,
            "state": states[status.state],
            "panel": engine.panel_visible,
            "hand": bool(status.hand),
            "fps": round(engine.fps),
            "source": self._source,
            "error": None,
        }

    def set_talking(self, talking: bool) -> None:
        """The user is speaking to Jarvis (from the voice session): pointing means "aqui"."""
        engine = self._engine
        if self.running and engine is not None:
            engine.request("talk_on" if talking else "talk_off")

    def pointed_screen_point(self, max_age: float) -> tuple[int, int] | None:
        """Physical pixel the user pointed at in the last ``max_age`` s; None with gestures off."""
        engine = self._engine
        if not self.running or engine is None:
            return None
        return engine.pointed_screen_point(max_age)

    def mark_point(self, point: tuple[int, int], seconds: float, title: str) -> bool:
        """Show the crosshair on a spot Jarvis is about to click; False with gestures off."""
        engine = self._engine
        if not self.running or engine is None:
            return False
        engine.mark_point(point, seconds, title)
        return True

    def arm(self) -> str:
        if not self.running or self._engine is None:
            return self.start()
        self._engine.request("arm")
        return "Gestos armados."

    def describe(self) -> str:
        engine = self._engine
        if not self.running or engine is None:
            reason = f" Último erro: {self._error}" if self._error else ""
            return f"Os gestos estão desligados.{reason}"
        status = engine.status
        states = {
            State.IDLE: "ligados, mas desarmados (mão aberta parada por um segundo arma)",
            State.ARMED: "ligados e armados",
            State.GRAB: "segurando uma janela",
            State.CLOSE: "contando para fechar uma janela",
            State.MOUSE: "no modo mouse no ar",
        }
        hand = "vendo sua mão" if status.hand else "sem mão no quadro"
        panel = ", painel aberto" if engine.panel_visible else ""
        return f"Gestos {states[status.state]}; câmera: {self._source}, {hand}, {engine.fps:.0f} quadros/s{panel}."


SERVICE = GestureService()


def voice_action(action: str, service: GestureService | None = None) -> str:
    service = service or SERVICE
    if action == "on":
        return service.start()
    if action == "arm":
        return service.arm()
    if action == "off":
        return service.stop()
    if action == "mouse_on":
        return service.set_mouse(True)
    if action == "mouse_off":
        return service.set_mouse(False)
    if action == "panel_on":
        return service.set_panel(True)
    if action == "panel_off":
        return service.set_panel(False)
    return service.describe()


_HUD_TASKS: set[Any] = set()


def attach_hud(loop: asyncio.AbstractEventLoop, service: GestureService | None = None) -> None:
    """Forward gesture events to the HUD (data channel) from the engine thread."""
    from jarvis.core.hud import publish_hud_event, publish_hud_frame

    service = service or SERVICE
    context = contextvars.copy_context()  # get_job_context() precisa do contexto do job

    def publish(event: dict[str, Any]) -> None:
        def schedule() -> None:
            if event.get("event") == "hands":  # ~12 por segundo: sem fila nem reenvio
                frame = asyncio.ensure_future(publish_hud_frame("gesture", **event))
                _HUD_TASKS.add(frame)
                frame.add_done_callback(_HUD_TASKS.discard)
                return
            task = asyncio.ensure_future(publish_hud_event("gesture", **event))
            _HUD_TASKS.add(task)
            task.add_done_callback(_HUD_TASKS.discard)
            if event.get("event") == "action":
                status = "done" if event.get("ok") else "error"
                log = asyncio.ensure_future(publish_hud_event("tool", name="gesture", status=status, detail=event.get("message")))
                _HUD_TASKS.add(log)
                log.add_done_callback(_HUD_TASKS.discard)

        if not loop.is_closed():
            loop.call_soon_threadsafe(schedule, context=context)

    service.set_listener("hud", publish)


GESTURE_RPC_METHOD = "jarvis.gestures"
PANEL_ACTIONS = ("status", "on", "off", "arm", "mouse_on", "mouse_off", "panel_on", "panel_off", "stream_on", "stream_off")


def handle_panel_request(payload: str, service: GestureService | None = None) -> dict[str, Any]:
    """One button of the HUD's Gestos panel (or "status" when it opens): the reply says what happened."""
    service = service or SERVICE
    try:
        request = json.loads(payload or "{}")
    except ValueError:
        request = {}
    action = request.get("action") if isinstance(request, dict) else None
    if action not in PANEL_ACTIONS:
        return {"ok": False, "message": "Ação desconhecida para os gestos.", **service.snapshot()}
    if action in ("stream_on", "stream_off"):  # o painel Câmera abriu ou fechou: nada no log
        return {"ok": True, "message": service.set_stream(action == "stream_on"), **service.snapshot()}
    message = service.describe() if action == "status" else voice_action(action, service)
    if action != "status":
        logger.info("Gestos pelo HUD: %s → %s", action, message)
    return {"ok": True, "message": message, **service.snapshot()}


def serve_gesture_panel(room: Any, service: GestureService | None = None) -> None:
    """Answer the HUD's Gestos panel buttons on this room (the camera may take seconds to open)."""

    async def _on_request(data: Any) -> str:
        reply = await asyncio.to_thread(handle_panel_request, str(getattr(data, "payload", "") or ""), service)
        return json.dumps(reply, ensure_ascii=False)

    room.local_participant.register_rpc_method(GESTURE_RPC_METHOD, _on_request)


def watch_voice(session: Any, service: GestureService | None = None) -> None:
    """Tell the gestures when the user is talking, so pointing while speaking marks "aqui"."""
    service = service or SERVICE

    @session.on("user_state_changed")
    def _on_user_state(event: Any) -> None:
        service.set_talking(event.new_state == "speaking")


def autostart_requested() -> bool:
    return os.environ.get(AUTOSTART_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


async def start_for_session(job_context: Any) -> str:
    """Start gestures with a voice session (python jarvis.py --gestures) and stop them with it."""
    attach_hud(asyncio.get_running_loop())
    result = await asyncio.to_thread(SERVICE.start)
    logger.info("Gestos com a sessão: %s", result)

    async def stop() -> None:
        await asyncio.to_thread(SERVICE.stop)

    job_context.add_shutdown_callback(stop)
    return result


def build_gesture_tools() -> list[Any]:
    from jarvis.core.hud import tool_status

    registered: list[bool] = []

    @function_tool()
    async def gesture_control(
        context: RunContext,
        action: Literal["on", "off", "status", "mouse_on", "mouse_off", "panel_on", "panel_off"],
    ) -> str:
        """Turn on/off the hand-gesture control of windows through the webcam, the air mouse or the gesture panel.

        Only when the user asks ("liga os gestos", "desliga o controle por gestos", "liga o mouse
        no ar", "mostra o painel de gestos", "esconde o painel de gestos", "os gestos estão
        ligados?"). The gestures themselves are made by the user's hand in front of the camera,
        never by you. Report exactly what the result says (e.g. that the webcam is busy).

        Args:
            action: on (start the camera and arm the gestures), off (stop and free the webcam),
                status, mouse_on (index finger moves the cursor, pinch clicks), mouse_off,
                panel_on (corner panel with the webcam and a map of the screens, where the hand
                drags windows between monitors; starts the gestures if needed) or panel_off.
        """
        attach_hud(asyncio.get_running_loop())
        job = get_job_context(required=False)
        if job is not None and not registered:
            registered.append(True)

            async def stop() -> None:
                await asyncio.to_thread(SERVICE.stop)

            job.add_shutdown_callback(stop)
        await tool_status("gesture_control", "running", action)
        result = await asyncio.to_thread(voice_action, action)
        await tool_status("gesture_control", "done", action)
        logger.info("Gestos por voz: %s → %s", action, result)
        return result

    @function_tool()
    async def gesture_shortcuts(
        context: RunContext,
        action: Literal["list", "explain", "set", "reset"],
        gesture: str | None = None,
        kind: Literal["action", "layout", "app", "site", "keys", "none"] | None = None,
        value: str | None = None,
    ) -> str:
        """List, explain or change what the customizable hand gestures do (saved in gestos.json).

        "lista meus gestos" = list. "o que faz o rock?" = explain(gesture="rock"). "quando eu
        fizer joinha, pausa a música" = set(gesture="joinha", kind="action", value="play_pause").
        "o rock abre o Spotify" = set(gesture="rock", kind="app", value="spotify"). "o OK aplica
        o modo estudo" = set(gesture="ok", kind="layout", value="estudo"). "o joinha não faz mais
        nada" = set(kind="none"). "volta o rock ao padrão" = reset(gesture="rock"); reset without
        gesture restores all. Customizable gestures: ok, joinha, rock, pinca_sobe, pinca_desce,
        tapar_camera, maos_afastam, maos_aproximam (the window gestures are fixed). Closing,
        deleting or typing are refused for gestures; report the refusal as given.

        Args:
            action: list, explain, set or reset.
            gesture: the gesture as the user said it ("joinha", "rock", "OK", "tapar a câmera").
            kind: for set: action (built-in), layout (saved window layout), app, site, keys
                (shortcut like "ctrl+shift+m") or none.
            value: for set: the built-in action (play_pause, next, previous, volume_up,
                volume_down, mute, unmute, mic_toggle, maximize, restore, minimize, undo,
                show_desktop, next_tab, previous_tab), the layout/app name, the site or the keys.
        """
        await tool_status("gesture_shortcuts", "running", action)
        try:
            result = await asyncio.to_thread(shortcuts_action, action, gesture, kind, value)
        except MappingError as exc:
            result = str(exc)
        await tool_status("gesture_shortcuts", "done", action)
        logger.info("Atalhos de gesto por voz: %s %s → %s", action, gesture, result)
        return result

    return [gesture_control, gesture_shortcuts]


def shortcuts_action(action: str, gesture: str | None = None, kind: str | None = None, value: str | None = None) -> str:
    if action == "list":
        return gesture_mapping.list_gestures()
    if action == "explain":
        return gesture_mapping.explain(gesture)
    if action == "reset":
        return gesture_mapping.reset_binding(gesture)
    if action == "set":
        if not kind:
            raise MappingError("Diga o que o gesto deve fazer: uma ação, um layout, um app, um site ou um atalho.")
        return gesture_mapping.set_binding(gesture or "", kind, value)
    raise MappingError(f"Ação desconhecida: {action}.")


# ───────────────────────── calibração guiada ─────────────────────────


CALIBRATION_TITLE = "Jarvis - calibracao dos gestos (q cancela)"


def run_calibration(camera: int | None = None, path: Path | None = None) -> int:
    """Ask for each pose in front of the webcam, measure it and save the personal thresholds."""
    import cv2

    from jarvis.gestures import gesture_calibration
    from jarvis.gestures import gesture_engine

    path = path or gesture_engine.CALIBRATION_FILE
    session = gesture_calibration.CalibrationSession()
    tracker = HandTracker()
    frames = webcam_frames(camera)
    print("Calibração: faça cada pose pedida na janela, com a mão na distância de uso. q cancela.")
    last_step = -1
    try:
        for frame in frames:
            t = time.monotonic()
            image = _prepare(frame)
            hand = tracker.detect(image, t)
            prompt = session.feed(t, hand)
            if prompt.done:
                break
            if prompt.step != last_step:
                last_step = prompt.step
                step = session.steps[prompt.step]
                print(f"  {prompt.step + 1}/{len(session.steps)} {step.title.lower()}: {step.detail}")
            canvas = image.copy()
            draw_hand(canvas, hand)
            color = (0, 210, 255) if prompt.phase == "record" else (255, 230, 120)
            for row, text in enumerate((prompt.title, prompt.detail)):
                y = 30 + row * 26
                cv2.putText(canvas, _ascii(text), (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 0, 0), 3, cv2.LINE_AA)
                cv2.putText(canvas, _ascii(text), (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.65, color, 1, cv2.LINE_AA)
            if prompt.progress is not None:
                width = canvas.shape[1] - 20
                cv2.rectangle(canvas, (10, canvas.shape[0] - 18), (10 + int(width * prompt.progress), canvas.shape[0] - 10), color, -1)
            cv2.imshow(CALIBRATION_TITLE, cv2.resize(canvas, None, fx=1.5, fy=1.5))
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27) or cv2.getWindowProperty(CALIBRATION_TITLE, cv2.WND_PROP_VISIBLE) < 1:
                print("Calibração cancelada; nada foi gravado.")
                return 1
    finally:
        close = getattr(frames, "close", None)
        if callable(close):
            close()
        tracker.close()
        cv2.destroyAllWindows()

    if not session.samples:
        print("Não vi a mão em nenhuma pose; nada foi gravado.")
        return 1
    tuning, report = gesture_calibration.calibrate(session.samples, Tuning())
    if session.skipped:
        report["warnings"].append("poses puladas (sem quadros bons): " + ", ".join(session.skipped))
    saved = gesture_calibration.save(tuning, report, path)
    print(f"Calibração gravada em {saved.name}:")
    for line in gesture_calibration.summary(report):
        print(line)
    print("Para voltar ao padrão, apague o arquivo.")
    return 0


# ───────────────────────── runner de desenvolvimento ─────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Controle de janelas por gestos (webcam + MediaPipe).")
    parser.add_argument("--preview", action="store_true", help="Mostra a webcam com os pontos da mão e o gesto.")
    parser.add_argument("--dry-run", action="store_true", help="Reconhece os gestos sem mexer em nenhuma janela.")
    parser.add_argument("--camera", type=int, default=None, help="Índice da webcam (padrão: a primeira colorida).")
    parser.add_argument("--mouse", action="store_true", help="Já começa no modo mouse no ar.")
    parser.add_argument("--no-overlay", action="store_true", help="Sem o aviso flutuante na tela.")
    parser.add_argument("--panel", action="store_true", help="Abre o painel de gestos (câmera + mapa das telas) no canto.")
    parser.add_argument("--trace", type=Path, help="Grava os números de cada quadro (sem imagens) para calibrar.")
    parser.add_argument("--calibrate", action="store_true", help="Calibração guiada: mede cada pose e grava gestos_calibracao.json.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if args.calibrate:
        try:
            return run_calibration(args.camera)
        except CameraError as exc:
            print(exc)
            return 1
        except KeyboardInterrupt:
            print("Calibração cancelada; nada foi gravado.")
            return 1
    trace = args.trace.open("a", encoding="utf-8") if args.trace else None
    try:
        tracker = HandTracker()
        frames = webcam_frames(args.camera)
        engine = GestureEngine(
            frames,
            DryRunActions() if args.dry_run else DesktopActions(),
            tracker=tracker,
            overlay=None if args.no_overlay else Overlay(),
            emit=lambda event: logger.info("evento: %s", event),
            preview=args.preview,
            mouse=args.mouse,
            trace=trace,
            panel=GesturePanel(),
            show_panel=args.panel,
        )
        print("Gestos rodando. Mão aberta parada por ~1 s arma; Ctrl+C (ou q no preview) encerra.")
        engine.run(threading.Event())
    except CameraError as exc:
        print(exc)
        return 1
    except KeyboardInterrupt:
        pass
    finally:
        if trace is not None:
            trace.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
