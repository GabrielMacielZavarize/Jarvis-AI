"""Gestos: modelo e detector do MediaPipe (HandTracker), webcam e câmera do HUD, câmera tampada e o microfone de vez."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import numpy as np

from jarvis.gestures.gesture_actions import GestureActionError
from jarvis.gestures.gesture_engine import Hand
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
