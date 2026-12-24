"""Presença (PRS-25): o Jarvis percebe quando o Gabriel chega e quando sai da frente do PC.

Uso:
    python presence.py --enroll   # cadastra o seu rosto (opcional) para o Jarvis saber que é você
    python presence.py --test     # mostra no terminal o que a presença está vendo (2 vezes por segundo)
    python presence.py --forget   # apaga o cadastro do rosto

Com ``JARVIS_PRESENCE=true`` o servidor do HUD (``server.py``) liga o ``PresenceService`` junto
com ele. O serviço pede quadros ao hub da webcam (``camera.py``, o único dono da câmera, que
os divide com o feed do HUD e os gestos), olha ~2 vezes por segundo se há um rosto e alimenta
a ``PresenceMachine``:

- chegou (rosto visto por ``arrive_s`` seguidos) depois de pelo menos ``welcome_s`` fora: o
  link abre pela mesma via da palavra de ativação (``wake_hub.py``) e o agente diz "Bem-vindo
  de volta, senhor", resumindo o que aconteceu enquanto ele estava fora (timers que acabaram,
  mídia pausada, alguém desconhecido na frente do PC...);
- saiu (nem rosto nem teclado/mouse por ``leave_s``): o painel Sistema mostra "Ausente há...";
- fora por mais de N minutos (``JARVIS_PRESENCE_AWAY_MINUTES``): pausa a mídia que estiver
  tocando e, com ``JARVIS_PRESENCE_LOCK=true`` (ou "pode bloquear quando eu sair"), bloqueia o PC.

Privacidade: os quadros ficam só na memória e são descartados logo depois da detecção; nada
de imagem é gravado nem enviado. O cadastro do rosto guarda só embeddings (vetores de 128
números do SFace, calculados neste PC), em ``presenca_rosto.json`` (fora do git).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np
from livekit.agents import RunContext, function_tool

from jarvis.core import secure_file
from jarvis.vision.camera import CameraError
from jarvis.vision.presence_base import (
    CAMERA_OFF,
    DETECTOR_MODEL,
    INPUT_GRACE_S,
    LANDMARKER_MODEL,
    NEEDS_CAMERA,
    PROFILE_PATH,
    RETRY_S,
    SAMPLE_INTERVAL_S,
    SFACE_MODEL,
    STRANGER_NOTE_S,
    WELCOME_TTL_S,
    WELCOME_WAIT_S,
    Journal,
    Presence,
    PresenceEvent,
    PresenceMachine,
    Tuning,
    _clock_text,
    build_welcome_instruction,
    human_minutes,
)
from jarvis.vision.presence_face import (
    ENROLL_SAMPLES,
    FaceSensor,
    OwnerProfile,
    Sensor,
    Sighting,
    _small,
    default_sensor,
    ensure_model,
)

logger = logging.getLogger("jarvis-presence")


# ───────────────────────── sistema (Windows) ─────────────────────────


class System(Protocol):
    def idle_seconds(self) -> float | None: ...

    def locked(self) -> bool: ...

    def pause_media(self) -> bool: ...

    def lock(self) -> None: ...


class NullSystem:
    """Fora do Windows (desenvolvimento): sem teclado/mouse, mídia ou bloqueio."""

    def idle_seconds(self) -> float | None:
        return None

    def locked(self) -> bool:
        return False

    def pause_media(self) -> bool:
        return False

    def lock(self) -> None:
        raise RuntimeError("Bloquear a tela só funciona no Windows.")


class WindowsSystem:
    """Teclado/mouse ociosos, tela bloqueada, mídia tocando e bloqueio, pelas APIs do Windows."""

    PEAK_FLOOR = 0.01  # nível de áudio que conta como "tocando"
    PEAK_SAMPLES = 6

    def idle_seconds(self) -> float | None:
        import ctypes
        from ctypes import wintypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0

    def locked(self) -> bool:
        """Com a tela bloqueada a área de trabalho de entrada é a do Winlogon: não dá para trocar para ela."""
        import ctypes

        user32 = ctypes.windll.user32
        user32.OpenInputDesktop.restype = ctypes.c_void_p
        desktop = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
        if not desktop:
            return True
        try:
            return not user32.SwitchDesktop(ctypes.c_void_p(desktop))
        finally:
            user32.CloseDesktop(ctypes.c_void_p(desktop))

    @staticmethod
    def _peak_once() -> float:
        """Maior nível de áudio entre os apps agora (os objetos COM são soltos ao sair daqui)."""
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

        peak = 0.0
        for session in AudioUtilities.GetAllSessions():
            if session.Process is not None and session.Process.pid == os.getpid():
                continue
            meter = session._ctl.QueryInterface(IAudioMeterInformation)
            peak = max(peak, float(meter.GetPeakValue()))
        return peak

    def _audio_peak(self) -> float:
        """Uma música tem pausas: olha algumas vezes em ~1 s."""
        import comtypes

        comtypes.CoInitialize()
        try:
            peak = 0.0
            for _ in range(self.PEAK_SAMPLES):
                peak = max(peak, self._peak_once())
                if peak >= self.PEAK_FLOOR:
                    break
                time.sleep(0.2)
            return peak
        finally:
            comtypes.CoUninitialize()

    def pause_media(self) -> bool:
        """Pausa só se algo estiver tocando: a tecla de mídia alterna, e sem som ela daria play."""
        if self._audio_peak() < self.PEAK_FLOOR:
            return False
        from jarvis.pc.pc_control import press_media_key

        press_media_key("play_pause")
        return True

    def lock(self) -> None:
        from jarvis.pc.pc_control import lock_workstation

        lock_workstation()


def default_system() -> System:
    return WindowsSystem() if sys.platform == "win32" else NullSystem()


def hub_frames() -> Iterator[np.ndarray]:
    from jarvis.vision.camera import get_hub

    return get_hub().frames()


# ───────────────────────── serviço ─────────────────────────


@dataclass(slots=True)
class Welcome:
    away_s: float
    notes: list[str]
    at: float
    delivered_at: float | None = None


@dataclass(slots=True)
class _Status:
    running: bool = False
    error: str | None = None
    camera_off: bool = False
    faces: int = 0
    owner: bool | None = None
    stranger_noted_at: float = float("-inf")
    rates: deque[float] = field(default_factory=lambda: deque(maxlen=8))


class PresenceService:
    """Uma thread por processo (a do servidor do HUD) que observa a webcam e age na chegada/saída."""

    def __init__(
        self,
        *,
        away_minutes: float = 5,
        lock: bool = False,
        frames_factory: Callable[[], Iterator[np.ndarray]] = hub_frames,
        sensor_factory: Callable[[], Sensor] = default_sensor,
        system: System | None = None,
        clock: Callable[[], float] = time.time,
        interval: float = SAMPLE_INTERVAL_S,
        retry_s: float = RETRY_S,
        tuning: Tuning | None = None,
    ) -> None:
        self.tuning = tuning or Tuning(away_s=away_minutes * 60)
        self.lock_on_leave = lock
        self.frames_factory = frames_factory
        self.sensor_factory = sensor_factory
        self.system = system or default_system()
        self.clock = clock
        self.interval = interval
        self.retry_s = retry_s
        self.journal = Journal(clock)
        # Chamado (na thread da presença) quando as boas-vindas devem abrir o link.
        self.on_welcome: Callable[[], None] | None = None
        self.machine = PresenceMachine(self.tuning, clock())
        self._welcome: Welcome | None = None
        self._status = _Status()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._recognizes = False

    # ── controle ──

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> str:
        with self._lock:
            if self.running:
                return "A presença já estava ligada."
            self._stop = threading.Event()
            self._status = _Status(running=True)
            self.machine = PresenceMachine(self.tuning, self.clock())
            self._thread = threading.Thread(target=self._run, args=(self._stop,), name="jarvis-presence", daemon=True)
            self._thread.start()
        return (
            "Presença ligada: observo a webcam duas vezes por segundo, só na memória. "
            f"Depois de {human_minutes(self.tuning.away_s)} fora eu pauso a mídia"
            + (" e bloqueio o computador." if self.lock_on_leave else "; o bloqueio está desligado.")
        )

    def stop(self, wait: float = 5.0) -> str:
        with self._lock:
            thread = self._thread
            self._stop.set()
            self._status.running = False
        if thread is None or not thread.is_alive():
            return "A presença já estava desligada."
        if thread is not threading.current_thread():
            thread.join(wait)
        return "Presença desligada; a webcam foi liberada por ela."

    def set_lock(self, on: bool) -> str:
        self.lock_on_leave = on
        minutes = human_minutes(self.tuning.away_s)
        if on:
            return f"Certo: quando você sair por mais de {minutes}, eu bloqueio o computador."
        return f"Certo: não vou bloquear o computador quando você sair (a mídia ainda pausa depois de {minutes})."

    def describe(self) -> str:
        state = self.state()
        if not state["running"]:
            return "A presença está desligada." + (f" {state['error']}" if state["error"] else "")
        if state["error"]:
            return f"A presença está ligada, mas a câmera não está disponível: {state['error']}"
        lock = "bloqueio ligado" if state["lock"] else "bloqueio desligado"
        who = ", reconhecendo o seu rosto" if state["recognition"] else ""
        if state["state"] == Presence.PRESENT.value:
            where = "você está presente"
        elif state["state"] == Presence.AWAY.value:
            where = f"você está ausente há {human_minutes(self.clock() - state['since'])}"
        else:
            where = "ainda estou verificando se tem alguém"
        return f"Presença ligada{who}: {where}; {lock}."

    def state(self) -> dict[str, Any]:
        with self._lock:
            status = self._status
            running = self.running and status.running
            return {
                "running": running,
                "state": self.machine.state.value if running and not status.error else "off",
                "since": self.machine.since,
                "lock": self.lock_on_leave,
                "away_minutes": round(self.tuning.away_s / 60, 1),
                "recognition": self._recognizes,
                "faces": status.faces,
                "owner": status.owner,
                "camera_off": status.camera_off,
                "error": status.error,
            }

    def consume_welcome(self) -> Welcome | None:
        """As boas-vindas pendentes, para a conversa que acabou de abrir (só uma vez)."""
        with self._lock:
            welcome = self._welcome
            now = self.clock()
            if welcome is None or welcome.delivered_at is None or now - welcome.delivered_at > WELCOME_TTL_S:
                return None
            self._welcome = None
            return welcome

    # ── observação ──

    def tick(self, sighting: Sighting, now: float | None = None) -> list[PresenceEvent]:
        """Processa uma detecção (a thread chama ~2x/s; os testes chamam direto)."""
        now = self.clock() if now is None else now
        idle = self._safe(self.system.idle_seconds, None)
        active = idle is not None and idle < INPUT_GRACE_S
        with self._lock:
            self._status.faces, self._status.owner = sighting.faces, sighting.owner
            events = self.machine.observe(sighting.present, active, now)
            away = self.machine.state is Presence.AWAY
            if away and sighting.faces and sighting.owner is False and now - self._status.stranger_noted_at >= STRANGER_NOTE_S:
                self._status.stranger_noted_at = now
                self.journal.add(f"às {_clock_text(now)} alguém que eu não reconheci apareceu na frente do computador", now)
        for event in events:
            self._handle(event)
        self._deliver_welcome(now)
        return events

    def _handle(self, event: PresenceEvent) -> None:
        logger.info("Presença: %s (%s).", event.kind, f"{event.away_s:.0f} s fora" if event.away_s else "-")
        if event.kind == "arrived":
            if event.away_s is not None and event.away_s >= self.tuning.welcome_s:
                notes = [note.text for note in self.journal.between(event.at - event.away_s, event.at)]
                with self._lock:
                    self._welcome = Welcome(away_s=event.away_s, notes=notes, at=event.at)
        elif event.kind == "away_long":
            if self._safe(self.system.pause_media, False):
                self.journal.add(f"pausei a mídia que estava tocando às {_clock_text(event.at)}", event.at)
            if self.lock_on_leave:
                try:
                    self.system.lock()
                    self.journal.add(f"bloqueei o computador às {_clock_text(event.at)}", event.at)
                except Exception as exc:
                    logger.warning("Presença: não consegui bloquear o computador: %s", exc)

    def _deliver_welcome(self, now: float) -> None:
        with self._lock:
            welcome = self._welcome
            if welcome is None or welcome.delivered_at is not None:
                if welcome is not None and now - (welcome.delivered_at or now) > WELCOME_TTL_S:
                    self._welcome = None
                return
            if now - welcome.at > WELCOME_WAIT_S:
                self._welcome = None
                return
            if self._safe(self.system.locked, False):
                return  # fala só depois que ele desbloquear a tela
            welcome.delivered_at = now
        callback = self.on_welcome
        if callback is not None:
            try:
                callback()
            except Exception:
                logger.exception("Presença: falha ao abrir o link de boas-vindas.")

    def _safe(self, func: Callable[[], Any], default: Any) -> Any:
        try:
            return func()
        except Exception:
            logger.debug("Presença: falha em %s.", getattr(func, "__name__", func), exc_info=True)
            return default

    def _run(self, stop: threading.Event) -> None:
        sensor: Sensor | None = None
        try:
            while not stop.is_set():
                try:
                    if sensor is None:
                        sensor = self.sensor_factory()
                        self._recognizes = bool(getattr(sensor, "recognizes", False))
                    if self._watch(sensor, stop):
                        return
                    with self._lock:  # o usuário desligou a câmera: não religa sozinha
                        self._status.camera_off = True
                        self._status.error = CAMERA_OFF
                        self._status.running = False
                    return
                except CameraError as exc:
                    logger.warning("Presença: %s", exc)
                    with self._lock:
                        self._status.error = str(exc)
                except Exception as exc:
                    logger.exception("Presença: falha observando a webcam.")
                    with self._lock:
                        self._status.error = f"{type(exc).__name__}: {exc}"
                stop.wait(self.retry_s)
        finally:
            if sensor is not None:
                sensor.close()

    def _watch(self, sensor: Sensor, stop: threading.Event) -> bool:
        """Observa até o fim dos quadros; True quando parou por stop()."""
        frames = self.frames_factory()
        try:
            for frame in frames:
                if stop.is_set():
                    return True
                sighting = sensor.look(frame)
                with self._lock:
                    self._status.error = None
                self.tick(sighting)
                if stop.wait(self.interval):  # ~2 fps: o hub entrega o quadro mais novo no próximo next()
                    return True
            return stop.is_set()
        finally:
            close = getattr(frames, "close", None)
            if callable(close):
                close()


_SERVICE: PresenceService | None = None

_SERVICE_LOCK = threading.Lock()


def get_service() -> PresenceService:
    """O serviço de presença deste processo (o do server.py), com as opções do .env."""
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            from jarvis.core.settings import load_settings

            settings = load_settings()
            _SERVICE = PresenceService(away_minutes=settings.presence_away_minutes, lock=settings.presence_lock)
        return _SERVICE


def voice_action(service: PresenceService, action: str) -> str:
    if action == "on":
        return service.start()
    if action == "off":
        return service.stop()
    if action == "lock_on":
        return service.set_lock(True)
    if action == "lock_off":
        return service.set_lock(False)
    return service.describe()


# ───────────────────────── agente (outro processo, via HTTP) ─────────────────────────

REQUEST_TIMEOUT = 4.0


class PresenceUnavailable(Exception):
    """Mensagem em PT-BR, pronta para o modelo repetir."""


def presence_request(method: str, path: str = "", body: dict[str, Any] | None = None, timeout: float = REQUEST_TIMEOUT) -> dict[str, Any]:
    import requests

    from jarvis.core.settings import load_settings

    base = load_settings().hud_url
    try:
        response = requests.request(method, f"{base}/api/presence{path}", json=body, timeout=timeout)
    except requests.ConnectionError as exc:
        raise PresenceUnavailable(
            f"o servidor do HUD não está rodando em {base}, e é ele que cuida da presença. Inicie com python jarvis.py."
        ) from exc
    except requests.Timeout as exc:
        raise PresenceUnavailable("o servidor do HUD não respondeu a tempo.") from exc
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise PresenceUnavailable(str(detail or f"o servidor respondeu {response.status_code}."))
    return response.json()


def _presence_on() -> bool:
    try:
        from jarvis.core.settings import load_settings

        return load_settings().presence_enabled
    except Exception:
        return False


async def welcome_instruction() -> str | None:
    """Instrução de boas-vindas quando esta conversa foi aberta pela chegada do usuário."""
    if not _presence_on():
        return None
    try:
        reply = await asyncio.to_thread(presence_request, "GET", "/welcome", None, 2.0)
    except PresenceUnavailable:
        return None
    welcome = reply.get("welcome")
    if not isinstance(welcome, dict):
        return None
    return build_welcome_instruction(float(welcome.get("away_s") or 0), [str(n) for n in welcome.get("notes") or []])


async def note_soon(text: str, at: float | None = None) -> None:
    """Anota no diário da presença (ex.: quando um timer vai acabar). Silencioso se não der."""
    if not _presence_on():
        return
    try:
        await asyncio.to_thread(presence_request, "POST", "/note", {"text": text, "at": at}, 1.5)
    except PresenceUnavailable:
        logger.debug("Presença: não consegui anotar '%s'.", text)


def build_presence_tools() -> list[Any]:
    from jarvis.core.hud import tool_status

    @function_tool()
    async def presence_control(
        context: RunContext,
        action: Literal["on", "off", "status", "lock_on", "lock_off"],
    ) -> str:
        """Turn on/off the presence detection (the webcam notices when the user arrives and leaves),
        or choose whether the computer gets locked when the user is away.

        Only when the user asks: "liga a presença", "desliga a presença", "pode bloquear quando eu
        sair", "não bloqueia quando eu sair", "a presença está ligada?". Report exactly what the
        result says.

        Args:
            action: on, off, status, lock_on (lock the PC after the user is away for a while) or
                lock_off (never lock; media still pauses).
        """
        await tool_status("presence_control", "running", action)
        try:
            reply = await asyncio.to_thread(presence_request, "POST", "", {"action": action})
        except PresenceUnavailable as exc:
            await tool_status("presence_control", "error", action)
            return f"NADA mudou na presença: {exc}"
        await tool_status("presence_control", "done", action)
        logger.info("Presença por voz: %s → %s", action, reply.get("message"))
        return str(reply.get("message") or "Feito.")

    return [presence_control]


# ───────────────────────── linha de comando ─────────────────────────


def _cli_frames(device: str | None) -> Iterator[np.ndarray]:
    """Um hub só deste comando, com a webcam aberta direto (o Jarvis precisa estar fechado)."""
    from jarvis.vision.camera import CameraHub, open_camera

    return CameraHub(lambda: open_camera(device), linger=0).frames()


def enroll(
    frames: Iterator[np.ndarray],
    sensor: FaceSensor,
    *,
    samples: int = ENROLL_SAMPLES,
    path: Path = PROFILE_PATH,
    pause: float = 0.25,
) -> OwnerProfile:
    """Coleta embeddings do rosto (só um rosto no quadro) e grava o cadastro. Nenhuma imagem é salva."""
    collected: list[np.ndarray] = []
    for frame in frames:
        found = sensor.embeddings(_small(frame, square=True)) or sensor.embeddings(_small(frame))
        if len(found) == 1:
            collected.append(found[0])
            print(f"\r  amostras: {len(collected)}/{samples}   ", end="", flush=True)
            if len(collected) >= samples:
                break
        elif len(found) > 1:
            print("\r  há mais de um rosto no quadro; fique sozinho na frente da câmera", end="", flush=True)
        time.sleep(pause)  # amostras espaçadas pegam ângulos diferentes
    print()
    profile = OwnerProfile.from_samples(collected)
    profile.save(path)
    return profile


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Presença do Jarvis (PRS-25): cadastro e teste do rosto.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--enroll", action="store_true", help="Cadastra o seu rosto (só embeddings, sem imagem).")
    group.add_argument("--test", action="store_true", help="Mostra no terminal o que a presença vê.")
    group.add_argument("--forget", action="store_true", help="Apaga o cadastro do rosto.")
    parser.add_argument("--camera", default=None, help="Índice ou parte do nome da webcam (padrão: JARVIS_CAMERA).")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    if args.forget:
        if PROFILE_PATH.exists():
            secure_file.delete(PROFILE_PATH)
            print(f"Cadastro apagado ({PROFILE_PATH.name}). A presença volta a aceitar qualquer rosto.")
        else:
            print("Não havia rosto cadastrado.")
        return 0

    from jarvis.core.settings import load_settings

    device = args.camera or load_settings().camera_device
    try:
        frames = _cli_frames(device)
        if args.enroll:
            print("Cadastro do rosto: feche o Jarvis (ele é o dono da câmera), fique sozinho na frente da")
            print("webcam, a uns 50-80 cm, e vire a cabeça devagar um pouco para os lados e para cima/baixo.")
            profile = enroll(frames, FaceSensor(None, embeddings=True))
            print(
                f"Pronto: rosto cadastrado em {PROFILE_PATH.name} ({len(profile.embeddings)} embeddings, "
                "nenhuma imagem). Confira com: python presence.py --test"
            )
            return 0
        sensor = default_sensor()
        print("Ctrl+C para sair. " + ("Comparando com o rosto cadastrado." if sensor.recognizes else "Sem cadastro: qualquer rosto vale."))
        machine = PresenceMachine(Tuning(), time.time())
        for frame in frames:
            sighting = sensor.look(frame)
            for event in machine.observe(sighting.present, False, time.time()):
                print(f"\n>>> {event.kind}" + (f" ({human_minutes(event.away_s)} fora)" if event.away_s else ""))
            score = ""
            if sighting.similarity is not None and sensor.profile is not None:
                score = f" · semelhança {sighting.similarity:.2f} (mínimo {sensor.profile.threshold:.2f})"
            owner = "" if sighting.owner is None else (" · é você" if sighting.owner else " · não reconheci")
            print(f"\r  rostos: {sighting.faces}{owner}{score} · estado: {machine.state.value}      ", end="", flush=True)
            time.sleep(SAMPLE_INTERVAL_S)
    except CameraError as exc:
        print(f"Câmera: {exc}")
        return 1
    except ValueError as exc:
        print(f"Não deu para cadastrar: {exc} Tente de novo com mais luz no rosto.")
        return 1
    except KeyboardInterrupt:
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
