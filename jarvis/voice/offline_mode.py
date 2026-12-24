"""Modo sem internet (LOC-52): o servidor do HUD atende os comandos rápidos sozinho.

Com ``JARVIS_OFFLINE=auto`` o servidor confere de tempos em tempos se alcança o LiveKit e o modelo
(uma conexão TCP, nada é enviado). Quando a internet cai, ele entra no modo local: a palavra de
ativação ("Jarvis") não abre mais o link; o próprio servidor grava a sua fala, transcreve neste PC
com o faster-whisper (dependência opcional), passa pelo reconhecedor do ``local_intents.py`` e
responde com a voz do Windows (SAPI). Quando a internet volta, tudo volta ao normal sozinho.
``JARVIS_OFFLINE=on`` força o modo local o tempo todo; ``off`` (o padrão) desliga.

Gravador, transcritor e voz são interfaces (``Recorder``, ``Transcriber``, ``Voice``): os testes
usam versões falsas, sem microfone nem modelo.

Uso:
    python offline_mode.py --baixar        # baixa o modelo do JARVIS_OFFLINE_STT_MODEL (com internet)
    python offline_mode.py --testar        # grava uma fala, transcreve e mostra o comando entendido
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import socket
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request

from jarvis.core.settings import Settings, SettingsError
from jarvis.paths import REPO_DIR

logger = logging.getLogger("jarvis-local")

SAMPLE_RATE = 16_000
MODELS_DIR = REPO_DIR / ".cache" / "models" / "whisper"
OPTIONAL_HINT = "pip install -r requirements-opcional.txt"
# Vocabulário que ajuda o whisper com os nomes que o reconhecedor espera.
WHISPER_PROMPT = "Jarvis, volume, Spotify, Discord, WhatsApp, Chrome, monitor, rotina, lembrete, foco, câmera, gestos."
GEMINI_HOST = "generativelanguage.googleapis.com"
OPENAI_HOST = "api.openai.com"
PROBE_TIMEOUT_S = 3.0
PROBE_ONLINE_S = 20.0
PROBE_OFFLINE_S = 8.0
IDLE_CHECK_S = 30.0
# Falhas seguidas antes de entrar no modo local: um soluço do Wi-Fi não troca de modo.
FAILURES_TO_DROP = 2
HISTORY = 8
FORCED_REPLY = "No modo local eu não consigo fazer isso."

State = Literal["idle", "listening", "transcribing", "running", "speaking"]


class LocalModeUnavailable(RuntimeError):
    """Falta a dependência opcional ou o modelo (a mensagem diz o que fazer)."""


# ───────────────────────── interfaces ─────────────────────────


class Recorder(Protocol):
    def record(self) -> Any | None:
        """Uma fala do microfone (int16, 16 kHz, mono), ou None quando ninguém falou."""


class Transcriber(Protocol):
    def transcribe(self, audio: Any) -> str: ...


class Voice(Protocol):
    name: str

    def speak(self, text: str) -> bool:
        """Fala ``text``; False quando esta máquina não tem voz (aí só o HUD mostra)."""


# ───────────────────────── gravação ─────────────────────────


@dataclass
class UtteranceSegmenter:
    """Decide onde a fala começa e termina pela energia de cada bloco de 80 ms (lógica pura).

    Os primeiros blocos medem o ruído da sala; fala é o que passa bem acima dele. A gravação termina
    depois de ``end_silence_s`` de silêncio, em ``max_s`` no total, ou sem fala nenhuma em ``start_timeout_s``.
    """

    frame_s: float = 0.08
    calibrate_frames: int = 3
    min_level: float = 350.0
    noise_ratio: float = 2.5
    start_timeout_s: float = 5.0
    end_silence_s: float = 0.9
    min_speech_s: float = 0.25
    max_s: float = 10.0
    preroll_frames: int = 4
    frames: list[Any] = field(default_factory=list)
    _noise: list[float] = field(default_factory=list)
    _speech_frames: int = 0
    _silent_frames: int = 0
    _seen: int = 0
    _start: int | None = None

    @property
    def threshold(self) -> float:
        noise = sorted(self._noise)[len(self._noise) // 2] if self._noise else 0.0
        return max(self.min_level, noise * self.noise_ratio)

    def feed(self, frame: Any) -> bool:
        """Mais um bloco; True quando a gravação acabou."""
        import numpy as np

        level = float(np.sqrt(np.mean(np.square(frame.astype(np.float32))))) if len(frame) else 0.0
        self._seen += 1
        self.frames.append(frame)
        if len(self._noise) < self.calibrate_frames and self._start is None:
            self._noise.append(level)
        loud = level >= self.threshold
        if self._start is None:
            if loud and len(self._noise) >= self.calibrate_frames:
                self._start = max(0, len(self.frames) - 1 - self.preroll_frames)
                self._speech_frames = 1
            return self._seen * self.frame_s >= self.start_timeout_s
        if loud:
            self._speech_frames += 1
            self._silent_frames = 0
        else:
            self._silent_frames += 1
        if self._seen * self.frame_s >= self.max_s:
            return True
        return self._silent_frames * self.frame_s >= self.end_silence_s

    def utterance(self) -> Any | None:
        import numpy as np

        if self._start is None or self._speech_frames * self.frame_s < self.min_speech_s:
            return None
        end = len(self.frames) - self._silent_frames + 2
        return np.concatenate(self.frames[self._start : max(end, self._start + 1)])


class MicRecorder:
    """Grava pelo mesmo caminho do detector da palavra de ativação (``wake_word.open_microphone``)."""

    def __init__(self, label: Callable[[], str | None] = lambda: None, *, open_mic: Callable[[str | None], Any] | None = None) -> None:
        self.label = label
        self.open_mic = open_mic

    def record(self) -> Any | None:
        if self.open_mic is None:
            from jarvis.voice.wake_word import open_microphone

            self.open_mic = open_microphone
        stream = self.open_mic(self.label())
        segmenter = UtteranceSegmenter()
        try:
            deadline = time.monotonic() + segmenter.max_s + 2
            while time.monotonic() < deadline:
                frame = stream.read(timeout=0.5)
                if frame is None:
                    continue
                if segmenter.feed(frame):
                    break
        finally:
            stream.close()
        return segmenter.utterance()


# ───────────────────────── transcrição ─────────────────────────


def whisper_installed() -> bool:
    import importlib.util

    return importlib.util.find_spec("faster_whisper") is not None


def model_dir(size: str, root: Path = MODELS_DIR) -> Path:
    return root / f"models--Systran--faster-whisper-{size}"


def model_downloaded(size: str, root: Path = MODELS_DIR) -> bool:
    return any(model_dir(size, root).glob("snapshots/*/model.bin"))


class WhisperTranscriber:
    """faster-whisper na CPU (int8). Importado e carregado só no primeiro uso."""

    def __init__(self, size: str = "small", *, root: Path = MODELS_DIR, factory: Callable[..., Any] | None = None) -> None:
        self.size = size
        self.root = root
        self.factory = factory
        self._model: Any = None
        self._lock = threading.Lock()

    def load(self, *, download: bool = True) -> Any:
        with self._lock:
            if self._model is not None:
                return self._model
            factory = self.factory
            if factory is None:
                try:
                    from faster_whisper import WhisperModel
                except ImportError:
                    raise LocalModeUnavailable(
                        f"o modo sem internet precisa do faster-whisper, que é opcional: {OPTIONAL_HINT}"
                    ) from None
                factory = WhisperModel
            if not download and not model_downloaded(self.size, self.root):
                raise LocalModeUnavailable(
                    f"o modelo '{self.size}' do whisper ainda não foi baixado; com internet rode: python offline_mode.py --baixar"
                )
            self.root.mkdir(parents=True, exist_ok=True)
            try:
                self._model = factory(self.size, device="cpu", compute_type="int8", download_root=str(self.root))
            except LocalModeUnavailable:
                raise
            except Exception as exc:
                raise LocalModeUnavailable(f"não consegui carregar o modelo '{self.size}' do whisper ({exc}).") from exc
            return self._model

    def transcribe(self, audio: Any) -> str:
        import numpy as np

        model = self.load(download=False)
        samples = audio.astype(np.float32) / 32768.0 if audio.dtype != np.float32 else audio
        segments, _info = model.transcribe(
            samples,
            language="pt",
            beam_size=1,
            vad_filter=False,
            condition_on_previous_text=False,
            without_timestamps=True,
            initial_prompt=WHISPER_PROMPT,
        )
        return " ".join(segment.text.strip() for segment in segments).strip()


# ───────────────────────── voz ─────────────────────────


class HudOnlyVoice:
    """Sem voz nesta máquina (Linux, macOS ou SAPI quebrado): a resposta só aparece no HUD."""

    name = "só o HUD"

    def speak(self, text: str) -> bool:
        return False


class SapiVoice:
    """Voz do próprio Windows (SAPI) por pywin32 ou comtypes; prefere uma voz em português."""

    name = "voz do Windows (SAPI)"

    def __init__(self, *, dispatch: Callable[[], Any] | None = None, com: Any = None) -> None:
        self._dispatch = dispatch
        self._com = com

    def _create(self) -> Any:
        if self._dispatch is not None:
            return self._dispatch()
        try:
            import win32com.client

            return win32com.client.Dispatch("SAPI.SpVoice")
        except ImportError:
            import comtypes.client

            return comtypes.client.CreateObject("SAPI.SpVoice")

    @staticmethod
    def _pick_portuguese(voice: Any) -> None:
        try:
            tokens = voice.GetVoices()
            for index in range(tokens.Count):
                token = tokens.Item(index)
                description = str(token.GetDescription()).lower()
                if "portug" in description or "brazil" in description or "maria" in description or "daniel" in description:
                    voice.Voice = token
                    return
        except Exception:
            logger.debug("Não consegui escolher a voz em português do SAPI.", exc_info=True)

    @staticmethod
    def _com_module() -> Any:
        """COM é por thread: cada fala inicializa e solta na thread que fala."""
        try:
            import pythoncom

            return pythoncom
        except ImportError:
            import comtypes

            return comtypes

    def speak(self, text: str) -> bool:
        com = self._com if self._com is not None or self._dispatch is not None else self._com_module()
        if com is not None:
            com.CoInitialize()
        try:
            voice = self._create()
            self._pick_portuguese(voice)
            voice.Speak(text)
            return True
        except Exception:
            logger.warning("A voz do Windows (SAPI) falhou; a resposta fica só no HUD.", exc_info=True)
            return False
        finally:
            if com is not None:
                com.CoUninitialize()


class Pyttsx3Voice:
    name = "pyttsx3"

    def speak(self, text: str) -> bool:
        try:
            import pyttsx3

            engine = pyttsx3.init()
            engine.say(text)
            engine.runAndWait()
            return True
        except Exception:
            logger.warning("O pyttsx3 falhou; a resposta fica só no HUD.", exc_info=True)
            return False


def pick_voice(platform: str | None = None) -> Voice:
    """SAPI no Windows (pywin32 ou comtypes já vêm com o Jarvis), senão pyttsx3, senão só o HUD."""
    import importlib.util
    import sys

    platform = platform or sys.platform
    if platform == "win32" and (importlib.util.find_spec("win32com") or importlib.util.find_spec("comtypes")):
        return SapiVoice()
    if importlib.util.find_spec("pyttsx3") is not None:
        return Pyttsx3Voice()
    return HudOnlyVoice()


# ───────────────────────── conexão ─────────────────────────


def _host(url: str) -> tuple[str, int] | None:
    parsed = urlparse(url)
    if not parsed.hostname:
        return None
    return parsed.hostname, parsed.port or (80 if parsed.scheme in ("http", "ws") else 443)


def probe_hosts(settings: Settings) -> list[tuple[str, int]]:
    """O LiveKit e o modelo do backend escolhido: se um deles não responde, o link não funciona."""
    hosts = [_host(settings.livekit_url)] if settings.livekit_url else []
    if settings.backend == "gemini-realtime":
        hosts.append((GEMINI_HOST, 443))
    elif settings.openai_base_url:
        hosts.append(_host(settings.openai_base_url))
    else:
        hosts.append((OPENAI_HOST, 443))
    return list(dict.fromkeys(host for host in hosts if host))


def tcp_reachable(host: str, port: int, timeout: float = PROBE_TIMEOUT_S) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class ConnectivityMonitor:
    """Online quando todos os hosts respondem; offline depois de ``FAILURES_TO_DROP`` falhas seguidas."""

    def __init__(self, *, reachable: Callable[[str, int], bool] = tcp_reachable, failures_to_drop: int = FAILURES_TO_DROP) -> None:
        self.reachable = reachable
        self.failures_to_drop = failures_to_drop
        self.online: bool | None = None
        self.failures = 0
        self.checked_at: float | None = None
        self.down: list[str] = []

    def probe(self, hosts: list[tuple[str, int]]) -> bool | None:
        """Confere os hosts agora e devolve o estado (None enquanto não há o que conferir)."""
        self.checked_at = time.time()
        if not hosts:
            self.online, self.down = None, []
            return None
        self.down = [f"{host}:{port}" for host, port in hosts if not self.reachable(host, port)]
        if not self.down:
            self.failures = 0
            self.online = True
        else:
            self.failures += 1
            if self.failures >= self.failures_to_drop or self.online is None:
                self.online = False
        return self.online


# ───────────────────────── a conversa local ─────────────────────────


@dataclass
class Exchange:
    id: int
    at: float
    heard: str
    reply: str
    action: str | None = None
    ok: bool = False
    spoken: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "at": int(self.at * 1000),
            "heard": self.heard,
            "action": self.action,
            "reply": self.reply,
            "ok": self.ok,
            "spoken": self.spoken,
        }


class LocalAssistant:
    """Uma fala por vez: grava, transcreve, reconhece, executa e responde."""

    def __init__(
        self,
        *,
        recorder: Recorder,
        transcriber: Transcriber,
        voice: Voice,
        set_busy: Callable[[bool], None] = lambda busy: None,
    ) -> None:
        self.recorder = recorder
        self.transcriber = transcriber
        self.voice = voice
        self.set_busy = set_busy
        self.state: State = "idle"
        self.history: deque[Exchange] = deque(maxlen=HISTORY)
        self._seq = 0
        self.busy = False

    async def turn(self, settings: Settings, *, forced: bool = False) -> Exchange | None:
        """Uma volta completa; None quando outra já está em andamento."""
        if self.busy:
            return None
        self.busy = True
        self.set_busy(True)
        try:
            return await self._turn(settings, forced=forced)
        finally:
            self.state = "idle"
            self.busy = False
            self.set_busy(False)

    async def _turn(self, settings: Settings, *, forced: bool) -> Exchange:
        from jarvis.voice.local_actions import OFFLINE_REPLY, LocalContext, execute, routine_names
        from jarvis.voice.local_intents import recognize

        self.state = "listening"
        try:
            audio = await asyncio.to_thread(self.recorder.record)
        except Exception as exc:
            logger.warning("Modo local: não consegui gravar (%s).", exc)
            return self._remember("", f"Não consegui abrir o microfone ({exc}).")
        if audio is None:
            return self._remember("", "Não ouvi nada.")
        self.state = "transcribing"
        try:
            heard = (await asyncio.to_thread(self.transcriber.transcribe, audio)).strip()
        except LocalModeUnavailable as exc:
            logger.warning("Modo local: %s", exc)
            return self._remember("", f"Não consigo transcrever: {exc}")
        except Exception:
            logger.exception("Modo local: a transcrição falhou.")
            return self._remember("", "A transcrição falhou.")
        if not heard:
            return self._remember("", "Não entendi o que você disse.")
        self.state = "running"
        intent = recognize(heard, routines=await asyncio.to_thread(routine_names, settings))
        if intent is None:
            reply, ok, action = (FORCED_REPLY if forced else OFFLINE_REPLY), False, None
        else:
            action = intent.describe()
            try:
                result = await execute(intent, settings, LocalContext(), online=False)
            except Exception:
                logger.exception("Modo local: o comando '%s' falhou.", action)
                result = None
            reply, ok = (result.reply, result.ok) if result else ("Algo deu errado ao fazer isso.", False)
        logger.info("Modo local: “%s” → %s → %s", heard, action or "nenhum comando", reply)
        self.state = "speaking"
        spoken = await asyncio.to_thread(self.voice.speak, reply)
        return self._remember(heard, reply, action=action, ok=ok, spoken=spoken)

    def _remember(self, heard: str, reply: str, *, action: str | None = None, ok: bool = False, spoken: bool = False) -> Exchange:
        self._seq += 1
        exchange = Exchange(self._seq, time.time(), heard, reply, action=action, ok=ok, spoken=spoken)
        self.history.append(exchange)
        return exchange


class OfflineMode:
    """O modo local no servidor: quando ele vale, a conversa e a palavra de ativação."""

    def __init__(
        self,
        settings: Callable[[], Settings],
        *,
        monitor: ConnectivityMonitor | None = None,
        assistant: LocalAssistant | None = None,
        set_busy: Callable[[bool], None] = lambda busy: None,
        mic_label: Callable[[], str | None] = lambda: None,
    ) -> None:
        self.settings = settings
        self.monitor = monitor or ConnectivityMonitor()
        self._assistant = assistant
        self._set_busy = set_busy
        self._mic_label = mic_label
        # Criado no loop que roda o run_forever (o servidor pode subir mais de uma vez no mesmo processo).
        self._recheck: asyncio.Event | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self.active_since: float | None = None

    def _current(self) -> Settings | None:
        try:
            return self.settings()
        except SettingsError:
            return None

    def mode(self) -> str:
        settings = self._current()
        return settings.offline_mode if settings else "off"

    def reason(self) -> str | None:
        mode = self.mode()
        if mode == "on":
            return "forced"
        if mode == "auto" and self.monitor.online is False:
            return "offline"
        return None

    def active(self) -> bool:
        return self.reason() is not None

    def assistant(self) -> LocalAssistant:
        if self._assistant is None:
            settings = self._current()
            self._assistant = LocalAssistant(
                recorder=MicRecorder(lambda: (settings.wake_mic if settings else None) or self._mic_label()),
                transcriber=WhisperTranscriber(settings.offline_stt_model if settings else "small"),
                voice=pick_voice(),
                set_busy=self._set_busy,
            )
        return self._assistant

    def recheck(self) -> None:
        """O HUD não conseguiu abrir o link: confere a conexão já, sem esperar a próxima rodada."""
        if self._recheck is not None:
            self._recheck.set()

    def start_turn(self) -> bool:
        """A palavra de ativação (ou o botão do HUD) no modo local: atende aqui. False fora dele."""
        settings = self._current()
        if settings is None or not self.active() or self.assistant().busy:
            return False
        self._set_busy(True)  # já: o detector solta o microfone antes de o gravador abrir
        task = asyncio.ensure_future(self.assistant().turn(settings, forced=self.reason() == "forced"))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def run_forever(self) -> None:
        self._recheck = recheck = asyncio.Event()
        while True:
            settings = self._current()
            wait = IDLE_CHECK_S
            if settings is not None and settings.offline_mode == "auto":
                await asyncio.to_thread(self.monitor.probe, probe_hosts(settings))
                wait = PROBE_ONLINE_S if self.monitor.online else PROBE_OFFLINE_S
            self._note_change()
            try:
                await asyncio.wait_for(recheck.wait(), wait)
            except asyncio.TimeoutError:
                pass
            recheck.clear()

    def _note_change(self) -> None:
        now_active = self.active()
        if now_active and self.active_since is None:
            self.active_since = time.time()
            down = ", ".join(self.monitor.down) or "forçado pelo .env"
            logger.warning("Modo local ligado (%s): só os comandos rápidos, transcritos neste PC.", down)
            threading.Thread(target=self._warm_up, daemon=True).start()
        elif not now_active and self.active_since is not None:
            self.active_since = None
            logger.info("Conexão de volta: o modo local desligou e a palavra de ativação abre o link de novo.")

    def _warm_up(self) -> None:
        """Carrega o whisper antes da primeira fala (sem baixar: sem internet não daria)."""
        transcriber = self.assistant().transcriber
        load = getattr(transcriber, "load", None)
        if load is None:
            return
        try:
            load(download=False)
        except LocalModeUnavailable as exc:
            logger.warning("Modo local: %s", exc)

    def snapshot(self) -> dict[str, Any]:
        from jarvis.voice.local_intents import HELP_LINES

        settings = self._current()
        assistant = self._assistant
        stt_model = settings.offline_stt_model if settings else "small"
        return {
            "mode": self.mode(),
            "active": self.active(),
            "reason": self.reason(),
            "since": int(self.active_since * 1000) if self.active_since else None,
            "online": self.monitor.online,
            "down": self.monitor.down,
            "checked_at": int(self.monitor.checked_at * 1000) if self.monitor.checked_at else None,
            "state": assistant.state if assistant else "idle",
            "stt": {"model": stt_model, "installed": whisper_installed(), "downloaded": model_downloaded(stt_model)},
            "voice": assistant.voice.name if assistant else pick_voice().name,
            "wake_word": bool(settings and settings.wake_word_enabled),
            "commands": list(HELP_LINES),
            "history": [exchange.as_dict() for exchange in (assistant.history if assistant else [])],
        }


def build_local_router(offline: Callable[[], OfflineMode], require_local: Callable[..., None]) -> APIRouter:
    """``GET /api/local``: estado do modo local para o HUD. ``POST /api/local/listen``: o botão Falar."""
    router = APIRouter(prefix="/api/local")

    @router.get("")
    def read(request: Request) -> dict[str, Any]:
        require_local(request, "O modo local")
        return offline().snapshot()

    @router.post("/listen")
    async def listen(request: Request) -> dict[str, Any]:
        require_local(request, "O microfone do modo local", devices=False)
        mode = offline()
        if not mode.active():
            raise HTTPException(status_code=409, detail="O modo local não está ativo: fale com o Jarvis pelo link.")
        return {"accepted": mode.start_turn(), **mode.snapshot()}

    return router


def doctor_lines(
    settings: Settings,
    *,
    installed: Callable[[], bool] = whisper_installed,
    downloaded: Callable[[str], bool] = model_downloaded,
    voice: Callable[[], Voice] = pick_voice,
) -> list[str]:
    """O que o ``python doctor.py`` mostra do LOC-52: o atalho no pipeline e o modo sem internet."""
    lines: list[str] = []
    if settings.local_intents_enabled:
        if settings.backend == "openai-compatible-pipeline":
            lines.append("Comandos rápidos (LOC-52): ligados, sem passar pelo LLM no pipeline compatível")
        else:
            lines.append(
                f"Comandos rápidos (LOC-52): JARVIS_LOCAL_INTENTS=true não vale com {settings.backend} "
                "(o áudio vai direto ao modelo); só funciona no openai-compatible-pipeline"
            )
    if settings.offline_mode == "off":
        lines.append("Modo sem internet (LOC-52): desligado (JARVIS_OFFLINE=off)")
        return lines
    how = "sempre ligado (JARVIS_OFFLINE=on)" if settings.offline_mode == "on" else "liga sozinho quando a internet cai"
    lines.append(f"Modo sem internet (LOC-52): {how}")
    if not installed():
        lines.append(f"Aviso: falta o faster-whisper, que transcreve sem internet. Instale o opcional: {OPTIONAL_HINT}")
    elif not downloaded(settings.offline_stt_model):
        lines.append(
            f"Aviso: o modelo '{settings.offline_stt_model}' do whisper ainda não foi baixado. "
            "Com internet, rode: python offline_mode.py --baixar"
        )
    else:
        lines.append(f"Transcrição local: faster-whisper com o modelo '{settings.offline_stt_model}', já baixado")
    lines.append(f"Resposta falada: {voice().name}")
    if not settings.wake_word_enabled:
        lines.append("Sem a palavra de ativação (JARVIS_WAKE_WORD), só o botão Falar do HUD chama o modo local")
    return lines


# ───────────────────────── linha de comando ─────────────────────────


def main(argv: list[str] | None = None) -> int:
    from jarvis.core.settings import load_settings

    parser = argparse.ArgumentParser(description="Modo sem internet do Jarvis (LOC-52).")
    parser.add_argument("--baixar", action="store_true", help="baixa o modelo do whisper (precisa de internet)")
    parser.add_argument("--testar", action="store_true", help="grava uma fala, transcreve e mostra o comando entendido")
    args = parser.parse_args(argv)
    settings = load_settings()
    transcriber = WhisperTranscriber(settings.offline_stt_model)
    try:
        if args.baixar or args.testar:
            print(f"Carregando o modelo '{settings.offline_stt_model}' do whisper (a primeira vez baixa uns centos de MB)...")
            transcriber.load(download=True)
            print(f"Modelo pronto em {MODELS_DIR}.")
        if args.testar:
            from jarvis.voice.local_actions import routine_names
            from jarvis.voice.local_intents import recognize

            print("Fale um comando (ex.: “volume trinta”)...")
            audio = MicRecorder(lambda: settings.wake_mic).record()
            if audio is None:
                print("Não ouvi nada.")
                return 1
            heard = transcriber.transcribe(audio)
            intent = recognize(heard, routines=routine_names(settings))
            print(f"Ouvi: {heard!r}")
            print(f"Comando: {intent.describe() if intent else 'nenhum (sem internet: “não consigo fazer isso”)'}")
    except LocalModeUnavailable as exc:
        print(f"ERRO: {exc}")
        return 1
    if not (args.baixar or args.testar):
        parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
