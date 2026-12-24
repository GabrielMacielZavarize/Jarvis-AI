"""Voz do dono (VID-51): confere se quem fala a frase de confirmação é o dono do PC.

Uso:
    python voiceprint.py --enroll   # cadastra a sua voz pelo microfone do PC (ou: python jarvis.py --cadastrar-voz)
    python voiceprint.py --test     # grava uma frase e mostra a semelhança com a voz cadastrada
    python voiceprint.py --forget   # apaga o cadastro da voz

O código de confirmação (``confirmation.py``) é falado em voz alta, então quem estiver no cômodo
ouve e pode repetir "confirmar 482913". Com ``JARVIS_VOICE_ID=true`` o agente guarda as últimas
falas que ouviu (``SpeechBuffer``, alimentado por um ``AudioInput`` encadeado na sessão) e, quando a
frase de confirmação chega, recorta a última fala, calcula a impressão da voz (um vetor de 512
números do modelo CAM++ da WeSpeaker, via sherpa-onnx) e compara com a voz cadastrada. Abaixo do
limiar (``JARVIS_VOICE_ID_THRESHOLD``) a confirmação é recusada e o código continua valendo para
uma nova tentativa, até 3 vezes ou por 2 minutos.

Sem voz cadastrada, sem o sherpa-onnx ou sem o modelo, as confirmações funcionam como antes.

Privacidade: o áudio fica só na memória do agente, num buffer de 30 s. O cadastro guarda só a
impressão média da voz em ``voz_dono.json`` (fora do git), nunca o áudio. É um dado biométrico:
não compartilhe o arquivo. Nada sai do PC; o modelo roda na CPU.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import importlib.util
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np
from livekit.agents import RunContext, function_tool

from jarvis.core import secure_file
from jarvis.core.confirmation import last_user_message, speech_tokens
from jarvis.core.data_dir import data_file
from jarvis.paths import REPO_DIR

logger = logging.getLogger("jarvis-voiceprint")

ROOT = REPO_DIR
PROFILE_PATH = data_file("voz_dono.json")
MODELS = ROOT / ".cache" / "models"
SPEAKER_MODEL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
    "wespeaker_en_voxceleb_CAM%2B%2B.onnx",
    "00eddc01af58afef93d870df1138e41711619b4b7c1c505b48106ee003daa833",
    MODELS / "wespeaker_en_voxceleb_CAM++.onnx",
)
MODEL_ID = "wespeaker-voxceleb-campp"
MODEL_RATE = 16_000
DEPENDENCY = "sherpa-onnx"
INSTALL_HINT = "pip install -r requirements-opcional.txt (ou só: pip install sherpa-onnx)"

DEFAULT_THRESHOLD = 0.5  # cosseno entre a fala e a voz cadastrada; mesma pessoa costuma passar de 0.6
BUFFER_SECONDS = 30.0
PAD_BEFORE_S = 0.4  # o VAD avisa o começo da fala um pouco depois de ela começar
MIN_UTTERANCE_S = 0.7  # falas mais curtas (tosse, "hã") não contam como a frase de confirmação
MAX_UTTERANCE_S = 12.0
SETTLE_WAIT_S = 1.5  # a fala ainda em andamento quando a confirmação chega: espera ela acabar
MAX_FAILURES = 3
RETRY_WINDOW_S = 120.0
ENROLL_MIN_CLIPS = 4
ENROLL_MIN_SECONDS = 8.0
ENROLL_CLIP_MIN_S = 1.2
ENROLL_MAX_CLIPS = 12
ENROLL_CONSISTENCY = 0.4  # cosseno de cada frase com a média das outras: abaixo disso, é outra voz
ENROLL_PHRASES = (
    "O rato roeu a roupa do rei de Roma.",
    "Hoje o céu está limpo e a previsão é de sol a tarde toda.",
    "Jarvis, confirmar quatro oito dois nove um três.",
    "Três pratos de trigo para três tigres tristes.",
    "Meu computador só obedece à minha voz.",
)
CLI_RECORD_S = 5.0

VerdictStatus = Literal["verified", "rejected", "blocked", "unheard", "off"]


class VoiceprintUnavailable(RuntimeError):
    """Falta o sherpa-onnx ou o modelo: a voz não é conferida (as confirmações seguem como antes)."""


def dependency_missing() -> bool:
    return importlib.util.find_spec("sherpa_onnx") is None


def _unit(vector: np.ndarray) -> np.ndarray:
    vector = np.asarray(vector, dtype=np.float32).ravel()
    norm = float(np.linalg.norm(vector))
    if norm <= 1e-9:
        raise ValueError("Impressão de voz vazia.")
    return vector / norm


def to_float(samples: np.ndarray) -> np.ndarray:
    samples = np.asarray(samples)
    if samples.dtype == np.int16:
        return samples.astype(np.float32) / 32768.0
    return samples.astype(np.float32)


def resample(samples: np.ndarray, rate: int, target: int = MODEL_RATE) -> np.ndarray:
    """Reamostragem pela FFT (limitada em banda), boa para trechos curtos de fala."""
    if rate == target or samples.size == 0:
        return samples.astype(np.float32)
    size = max(1, int(round(samples.size * target / rate)))
    spectrum = np.fft.rfft(samples)
    bins = size // 2 + 1
    if spectrum.size >= bins:
        spectrum = spectrum[:bins]
    else:
        spectrum = np.concatenate([spectrum, np.zeros(bins - spectrum.size, dtype=spectrum.dtype)])
    return (np.fft.irfft(spectrum, size) * (size / samples.size)).astype(np.float32)


# ───────────────────────── impressão da voz ─────────────────────────


class Embedder(Protocol):
    model_id: str

    def embed(self, samples: np.ndarray, sample_rate: int) -> np.ndarray: ...


class SherpaEmbedder:
    """CAM++ (WeSpeaker, VoxCeleb) em ONNX pelo sherpa-onnx: CPU, sem torch, ~30 MB baixados uma vez."""

    model_id = MODEL_ID

    def __init__(self, model_path: Path | None = None) -> None:
        try:
            import sherpa_onnx
        except ImportError as exc:
            raise VoiceprintUnavailable(f"Falta o {DEPENDENCY}: {INSTALL_HINT}") from exc
        try:
            from jarvis.vision.presence import ensure_model

            path = model_path or ensure_model(SPEAKER_MODEL)
        except Exception as exc:
            raise VoiceprintUnavailable(f"Não consegui baixar o modelo de voz ({exc}).") from exc
        config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(path), num_threads=1, provider="cpu")
        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
        self._lock = threading.Lock()

    def embed(self, samples: np.ndarray, sample_rate: int) -> np.ndarray:
        audio = resample(to_float(samples), sample_rate)
        with self._lock:
            stream = self._extractor.create_stream()
            stream.accept_waveform(MODEL_RATE, audio)
            stream.input_finished()
            if not self._extractor.is_ready(stream):
                raise ValueError("Fala curta demais para reconhecer a voz.")
            return np.asarray(self._extractor.compute(stream), dtype=np.float32)


EmbedderFactory = Callable[[], Embedder]
default_embedder: EmbedderFactory = SherpaEmbedder


@dataclass(frozen=True, slots=True)
class VoiceProfile:
    """Impressão média da voz do dono (sem áudio). Dado biométrico: fica só neste PC."""

    embedding: np.ndarray  # norma 1
    model: str = MODEL_ID
    samples: int = 0

    def similarity(self, embedding: np.ndarray) -> float:
        return float(self.embedding @ _unit(embedding))

    @classmethod
    def from_embeddings(cls, embeddings: list[np.ndarray], model: str = MODEL_ID) -> VoiceProfile:
        if len(embeddings) < 3:
            raise ValueError("Poucas frases para cadastrar a voz.")
        vectors = np.stack([_unit(vector) for vector in embeddings])
        total = vectors.sum(axis=0)
        # Cada frase comparada com a média das outras: a de outra voz (ou só ruído) sai do cadastro.
        alike = np.array([float(vector @ _unit(total - vector)) for vector in vectors]) >= ENROLL_CONSISTENCY
        if alike.sum() < max(3, (len(vectors) + 1) // 2):
            raise ValueError("As frases não parecem da mesma pessoa (havia mais alguém falando?).")
        kept = vectors[alike]
        return cls(embedding=_unit(kept.mean(axis=0)), model=model, samples=len(kept))

    def save(self, path: Path | None = None) -> None:
        path = path or PROFILE_PATH
        data = {
            "version": 1,
            "model": self.model,
            "created": dt.datetime.now().isoformat(timespec="seconds"),
            "samples": self.samples,
            "embedding": np.round(self.embedding, 6).tolist(),
        }
        # Biometria: criptografada com o DPAPI no Windows; fora dele, cofre do sistema ou arquivo 0600.
        secure_file.write_json(path, data)

    @classmethod
    def load(cls, path: Path | None = None, model: str | None = None) -> VoiceProfile | None:
        path = path or PROFILE_PATH
        try:
            data = secure_file.read_json(path)
            embedding = _unit(np.asarray(data["embedding"], dtype=np.float32))
        except FileNotFoundError:
            return None
        except secure_file.SecretError as exc:
            logger.warning("Cadastro da voz não abre aqui (%s); refaça com python jarvis.py --cadastrar-voz.", exc)
            return None
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("Cadastro da voz ilegível em %s; refaça com python jarvis.py --cadastrar-voz.", path.name)
            return None
        if data.get("model") != (model or MODEL_ID):
            logger.warning("Cadastro da voz de outro modelo; refaça com python jarvis.py --cadastrar-voz.")
            return None
        return cls(embedding=embedding, model=data["model"], samples=int(data.get("samples", 0)))


def forget_profile(path: Path | None = None) -> bool:
    path = path or PROFILE_PATH
    if not path.exists():
        return False
    secure_file.delete(path)
    return True


# ───────────────────────── últimas falas ─────────────────────────


class SpeechBuffer:
    """Os últimos ``seconds`` de áudio do usuário com as marcas de começo e fim de cada fala (VAD)."""

    def __init__(self, seconds: float = BUFFER_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self.seconds = seconds
        self.clock = clock
        self.sample_rate: int | None = None
        self._chunks: deque[tuple[float, np.ndarray]] = deque()  # (fim, amostras int16 mono)
        self._speech: deque[list[float | None]] = deque(maxlen=64)  # [começo, fim ou None]
        self._lock = threading.Lock()
        self.on_utterance: Callable[[np.ndarray], None] | None = None

    def add(self, samples: np.ndarray, sample_rate: int, at: float | None = None) -> None:
        at = self.clock() if at is None else at
        with self._lock:
            if sample_rate != self.sample_rate:
                self._chunks.clear()
                self.sample_rate = sample_rate
            self._chunks.append((at, np.asarray(samples, dtype=np.int16).ravel()))
            while self._chunks and self._chunks[0][0] < at - self.seconds:
                self._chunks.popleft()

    def add_frame(self, frame: Any) -> None:
        """Um ``rtc.AudioFrame`` (int16 intercalado)."""
        channels = max(1, int(frame.num_channels))
        samples = np.frombuffer(frame.data, dtype=np.int16)
        if channels > 1:
            samples = samples.reshape(-1, channels).mean(axis=1).astype(np.int16)
        self.add(samples, int(frame.sample_rate))

    def speech_started(self, at: float | None = None) -> None:
        at = self.clock() if at is None else at
        with self._lock:
            if self._speech and self._speech[-1][1] is None:
                return
            self._speech.append([at - PAD_BEFORE_S, None])

    def speech_ended(self, at: float | None = None) -> None:
        at = self.clock() if at is None else at
        with self._lock:
            if not self._speech or self._speech[-1][1] is not None:
                return
            self._speech[-1][1] = at
            start = self._speech[-1][0]
        callback = self.on_utterance
        if callback is not None:
            clip = self.clip(max(start, at - MAX_UTTERANCE_S), at)
            if clip is not None:
                callback(clip)

    @property
    def speaking(self) -> bool:
        with self._lock:
            return bool(self._speech) and self._speech[-1][1] is None

    def clip(self, start: float, end: float) -> np.ndarray | None:
        with self._lock:
            rate = self.sample_rate
            if rate is None:
                return None
            parts = []
            for chunk_end, samples in self._chunks:
                chunk_start = chunk_end - samples.size / rate
                if chunk_end <= start or chunk_start >= end:
                    continue
                first = max(0, int(round((start - chunk_start) * rate)))
                last = min(samples.size, int(round((end - chunk_start) * rate)))
                if last > first:
                    parts.append(samples[first:last])
        if not parts:
            return None
        return np.concatenate(parts)

    def last_utterance(self, min_seconds: float = MIN_UTTERANCE_S) -> np.ndarray | None:
        """A última fala terminada com pelo menos ``min_seconds`` (a frase de confirmação)."""
        with self._lock:
            segments = [(start, end) for start, end in self._speech if end is not None]
        for start, end in reversed(segments):
            if end - start - PAD_BEFORE_S < min_seconds:
                continue
            clip = self.clip(max(start, end - MAX_UTTERANCE_S), end)
            if clip is not None and self.sample_rate and clip.size / self.sample_rate >= min_seconds:
                return clip
            return None
        return None


# ───────────────────────── verificação ─────────────────────────


@dataclass(frozen=True, slots=True)
class Verdict:
    status: VerdictStatus
    similarity: float | None = None
    message: str = ""

    @property
    def accepted(self) -> bool:
        return self.status in {"verified", "off"}


@dataclass(slots=True)
class _Attempts:
    first: float
    failures: int = 0


class VoiceGuard:
    """Confere a voz das confirmações de uma sessão do agente."""

    def __init__(
        self,
        threshold: float = DEFAULT_THRESHOLD,
        *,
        embedder: EmbedderFactory | None = None,
        profile_path: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.threshold = threshold
        self.clock = clock
        self.buffer = SpeechBuffer(clock=clock)
        self.buffer.on_utterance = self._on_utterance
        self._factory = embedder
        self._profile_path = profile_path
        self._embedder: Embedder | None = None
        self._embedder_error: str | None = None
        self._embedder_lock = threading.Lock()
        self._attempts: dict[str, _Attempts] = {}
        self._enroll_clips: list[np.ndarray] | None = None
        self._warned_off = False

    # Cadastro e modelo

    @property
    def profile_path(self) -> Path:
        return self._profile_path or PROFILE_PATH

    def profile(self) -> VoiceProfile | None:
        return VoiceProfile.load(self.profile_path)

    def embedder(self) -> Embedder:
        with self._embedder_lock:
            if self._embedder is not None:
                return self._embedder
            if self._embedder_error is not None:
                raise VoiceprintUnavailable(self._embedder_error)
            try:
                self._embedder = (self._factory or default_embedder)()
            except VoiceprintUnavailable as exc:
                self._embedder_error = str(exc)
                raise
            except Exception as exc:
                self._embedder_error = f"O modelo de voz não carregou ({exc})."
                raise VoiceprintUnavailable(self._embedder_error) from exc
            return self._embedder

    def warm_up(self) -> None:
        """Carrega o modelo em segundo plano (com voz cadastrada), para a 1ª confirmação não esperar."""
        if self.profile() is None:
            return

        def load() -> None:
            try:
                self.embedder()
            except VoiceprintUnavailable as exc:
                logger.warning("Voz do dono: %s As confirmações seguem sem conferir a voz.", exc)

        threading.Thread(target=load, name="voiceprint-warmup", daemon=True).start()

    def _sample_rate(self) -> int:
        return self.buffer.sample_rate or MODEL_RATE

    async def _embed(self, clip: np.ndarray) -> np.ndarray:
        embedder = await asyncio.to_thread(self.embedder)
        return await asyncio.to_thread(embedder.embed, clip, self._sample_rate())

    async def _settle(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_WAIT_S
        while self.buffer.speaking and loop.time() < deadline:
            await asyncio.sleep(0.05)

    async def match_last(self) -> Verdict:
        """A última fala é do dono? Para a confirmação e para trocar ou apagar o cadastro."""
        profile = self.profile()
        if profile is None:
            return Verdict("off", message="Nenhuma voz cadastrada.")
        try:
            await asyncio.to_thread(self.embedder)
        except VoiceprintUnavailable as exc:
            if not self._warned_off:
                logger.warning("Voz do dono: %s As confirmações seguem sem conferir a voz.", exc)
                self._warned_off = True
            return Verdict("off", message=str(exc))
        await self._settle()
        clip = self.buffer.last_utterance()
        if clip is None:
            return Verdict("unheard", message="Não consegui ouvir a sua voz direito nessa frase. Repita, por favor.")
        try:
            similarity = profile.similarity(await self._embed(clip))
        except (ValueError, VoiceprintUnavailable) as exc:
            logger.warning("Voz do dono: não deu para calcular a impressão da fala (%s).", exc)
            return Verdict("unheard", message="Não consegui ouvir a sua voz direito nessa frase. Repita, por favor.")
        if similarity >= self.threshold:
            return Verdict("verified", similarity)
        return Verdict("rejected", similarity)

    async def check(self, code: str) -> Verdict:
        now = self.clock()
        attempts = self._attempts.get(code)
        if attempts is not None and attempts.failures >= MAX_FAILURES:
            return _blocked()
        if attempts is not None and now - attempts.first > RETRY_WINDOW_S:
            return Verdict(
                "blocked",
                message=(
                    "Não reconheci a sua voz e o tempo para tentar de novo acabou (2 minutos). Nada foi feito: "
                    "cancele e peça a ação de novo para gerar outro código."
                ),
            )
        verdict = await self.match_last()
        if verdict.status == "verified":
            self._attempts.pop(code, None)
            logger.info("Voz do dono conferida (semelhança %.2f, mínimo %.2f).", verdict.similarity, self.threshold)
        elif verdict.status == "rejected":
            attempts = self._attempts.setdefault(code, _Attempts(first=now))
            attempts.failures += 1
            logger.warning(
                "Confirmação recusada: voz não reconhecida (semelhança %.2f, mínimo %.2f, tentativa %d de %d).",
                verdict.similarity,
                self.threshold,
                attempts.failures,
                MAX_FAILURES,
            )
            if attempts.failures >= MAX_FAILURES:
                return Verdict("blocked", verdict.similarity, _blocked().message)
            left = MAX_FAILURES - attempts.failures
            verdict = Verdict(
                "rejected",
                verdict.similarity,
                "Não reconheci a sua voz: só o dono do PC confirma esta ação. Nada foi feito. O código "
                f"continua valendo por até 2 minutos para uma nova tentativa ({left} restante{'s' if left > 1 else ''}): "
                "peça para o dono repetir a frase de confirmação.",
            )
        return verdict

    # Cadastro por voz

    @property
    def enrolling(self) -> bool:
        return self._enroll_clips is not None

    def start_enrollment(self) -> None:
        self._enroll_clips = []

    def cancel_enrollment(self) -> None:
        self._enroll_clips = None

    def enrollment_progress(self) -> tuple[int, float]:
        clips = self._enroll_clips or []
        rate = self._sample_rate()
        return len(clips), sum(clip.size for clip in clips) / rate

    def _on_utterance(self, clip: np.ndarray) -> None:
        clips = self._enroll_clips
        if clips is None or clip.size / self._sample_rate() < ENROLL_CLIP_MIN_S:
            return
        clips.append(clip)
        del clips[:-ENROLL_MAX_CLIPS]

    async def finish_enrollment(self) -> VoiceProfile:
        count, seconds = self.enrollment_progress()
        if count < ENROLL_MIN_CLIPS or seconds < ENROLL_MIN_SECONDS:
            raise ValueError(
                f"Ouvi {count} frase{'s' if count != 1 else ''} ({seconds:.0f} s); preciso de pelo menos "
                f"{ENROLL_MIN_CLIPS} frases e {ENROLL_MIN_SECONDS:.0f} s de fala."
            )
        clips = list(self._enroll_clips or [])
        embedder = await asyncio.to_thread(self.embedder)
        embeddings = [await asyncio.to_thread(embedder.embed, clip, self._sample_rate()) for clip in clips]
        profile = VoiceProfile.from_embeddings(embeddings, embedder.model_id)
        profile.save(self.profile_path)
        self._enroll_clips = None
        self._attempts.clear()
        return profile


def _blocked() -> Verdict:
    return Verdict(
        "blocked",
        message=(
            f"Código bloqueado: {MAX_FAILURES} tentativas sem reconhecer a voz do dono. Nada foi feito: "
            "cancele e peça a ação de novo para gerar outro código."
        ),
    )


# ───────────────────────── ligação com a sessão do agente ─────────────────────────

_GUARD: VoiceGuard | None = None


def active_guard() -> VoiceGuard | None:
    return _GUARD


def set_guard(guard: VoiceGuard | None) -> None:
    global _GUARD
    _GUARD = guard


def _tap_class() -> type:
    from livekit.agents.voice.io import AudioInput

    class VoiceTap(AudioInput):
        """Repassa o áudio do usuário para a sessão e guarda uma cópia no ``SpeechBuffer``."""

        def __init__(self, source: Any, buffer: SpeechBuffer) -> None:
            super().__init__(label="voz-do-dono", source=source)
            self._buffer = buffer

        async def __anext__(self) -> Any:
            frame = await self.source.__anext__()
            try:
                self._buffer.add_frame(frame)
            except Exception:
                logger.debug("Quadro de áudio ignorado pela voz do dono.", exc_info=True)
            return frame

    return VoiceTap


def attach(session: Any, threshold: float = DEFAULT_THRESHOLD, guard: VoiceGuard | None = None) -> VoiceGuard | None:
    """Liga a voz do dono numa sessão já iniciada (depois do ``session.start``)."""
    source = session.input.audio
    if source is None:
        logger.warning("Voz do dono: a sessão não tem entrada de áudio; as confirmações seguem sem conferir a voz.")
        return None
    guard = guard or VoiceGuard(threshold)
    session.input.audio = _tap_class()(source, guard.buffer)

    @session.on("user_state_changed")
    def _on_user_state(event: Any) -> None:
        if event.new_state == "speaking":
            guard.buffer.speech_started()
        elif event.old_state == "speaking":
            guard.buffer.speech_ended()

    @session.on("close")
    def _on_close(_event: Any) -> None:
        if active_guard() is guard:
            set_guard(None)

    set_guard(guard)
    if guard.profile() is None:
        logger.info("Voz do dono ligada, mas sem voz cadastrada: diga 'Jarvis, aprende a minha voz'.")
    guard.warm_up()
    return guard


async def _publish(code: str | None, verdict: Verdict) -> None:
    from jarvis.core.hud import publish_hud_event

    similarity = None if verdict.similarity is None else round(verdict.similarity, 2)
    await publish_hud_event("voiceprint", code=code, status=verdict.status, similarity=similarity)


async def check_confirmation(code: str) -> Verdict | None:
    """Chamado por ``confirmation.wait_for_user_confirmation`` com a frase certa; None = desligado."""
    guard = active_guard()
    if guard is None:
        return None
    verdict = await guard.check(code)
    try:
        await _publish(code, verdict)
    except Exception:
        logger.debug("HUD fora do ar para o resultado da voz.", exc_info=True)
    return verdict


# ───────────────────────── ferramenta ─────────────────────────


def _asked_about_voice(context: RunContext, *words: str) -> bool:
    tokens = set(speech_tokens(last_user_message(context) or ""))
    return "voz" in tokens and (not words or bool(tokens & set(words)))


def _phrases() -> str:
    return " | ".join(f"{index}. {phrase}" for index, phrase in enumerate(ENROLL_PHRASES, start=1))


@function_tool()
async def owner_voice(
    context: RunContext,
    action: Literal["start", "finish", "cancel", "status", "forget"],
) -> str:
    """Owner voice ID (VID-51) for the spoken confirmation codes: only the owner's voice confirms.

    "Jarvis, aprende a minha voz" = start (then the user reads the phrases you get back, one at a
    time) and finish once he read them all. "Cancela o cadastro da voz" = cancel. "Minha voz está
    cadastrada?" = status. "Esquece a minha voz" = forget. Only on the user's own request.

    Args:
        action: start, finish, cancel, status or forget.
    """
    guard = active_guard()
    if guard is None:
        return "A voz do dono está desligada: defina JARVIS_VOICE_ID=true no .env e reinicie o Jarvis."
    profile = guard.profile()

    if action == "status":
        state = "cadastrada" if profile else "não cadastrada"
        extra = " Falta o sherpa-onnx: " + INSTALL_HINT + "." if dependency_missing() else ""
        enrolling = " Cadastro em andamento: %d frases ouvidas." % guard.enrollment_progress()[0] if guard.enrolling else ""
        return f"Voz do dono {state}; limiar {guard.threshold:.2f}.{enrolling}{extra}"

    if action == "cancel":
        guard.cancel_enrollment()
        return "Cadastro da voz cancelado; nada mudou."

    if action in {"start", "forget"} and not _asked_about_voice(
        context, *(() if action == "start" else ("esquece", "esqueca", "apaga", "apague", "remove"))
    ):
        return "Só mexo no cadastro da voz quando o próprio usuário pede, falando em 'voz'. Nada mudou."

    if action in {"start", "forget"} and profile is not None:
        verdict = await guard.match_last()
        if verdict.status not in {"verified", "off"}:
            return (
                "Já existe uma voz cadastrada e não reconheci esta como a do dono. Nada mudou. Para trocar "
                "a voz sem ela, use no PC: python jarvis.py --cadastrar-voz."
            )

    if action == "forget":
        guard.cancel_enrollment()
        if not forget_profile(guard.profile_path):
            return "Não havia voz cadastrada."
        return "Voz apagada. As confirmações voltam a aceitar o código falado por qualquer voz."

    if action == "start":
        if dependency_missing():
            return f"Para cadastrar a voz falta instalar o sherpa-onnx no PC: {INSTALL_HINT}."
        guard.start_enrollment()
        return (
            "Cadastro da voz iniciado. Peça ao usuário para ler em voz alta, uma de cada vez, estas frases "
            f"(mostre também no painel): {_phrases()}. Ele deve estar sozinho no cômodo. Entre uma e outra, "
            "responda só 'próxima'. Depois da última, chame owner_voice com action finish."
        )

    if not guard.enrolling:
        return "Não há cadastro de voz em andamento. Para começar: 'Jarvis, aprende a minha voz'."
    try:
        saved = await guard.finish_enrollment()
    except VoiceprintUnavailable as exc:
        guard.cancel_enrollment()
        return f"Não deu para cadastrar a voz: {exc}"
    except ValueError as exc:
        return f"Ainda não dá para salvar: {exc} Peça mais frases e chame finish de novo."
    logger.info("Voz do dono cadastrada (%d frases).", saved.samples)
    return (
        f"Voz cadastrada ({saved.samples} frases, só a impressão da voz, nenhum áudio). A partir de agora "
        "os códigos de confirmação só valem na voz do dono."
    )


def build_voiceprint_tools() -> list[Any]:
    return [owner_voice]


# ───────────────────────── linha de comando ─────────────────────────


def _record(seconds: float, device: str | None) -> np.ndarray:
    import sounddevice as sd

    audio = sd.rec(int(seconds * MODEL_RATE), samplerate=MODEL_RATE, channels=1, dtype="int16", device=device)
    sd.wait()
    return np.asarray(audio).ravel()


def enroll_cli(
    embedder: Embedder,
    record: Callable[[float], np.ndarray],
    *,
    ask: Callable[[str], Any] = input,
    path: Path | None = None,
) -> VoiceProfile:
    embeddings = []
    for index, phrase in enumerate(ENROLL_PHRASES, start=1):
        ask(f"\n[{index}/{len(ENROLL_PHRASES)}] Aperte Enter e leia em voz alta:\n    {phrase}")
        clip = record(CLI_RECORD_S)
        embeddings.append(embedder.embed(clip, MODEL_RATE))
    profile = VoiceProfile.from_embeddings(embeddings, embedder.model_id)
    profile.save(path)
    return profile


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Voz do dono (VID-51): cadastro e teste da voz das confirmações.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--enroll", action="store_true", help="Cadastra a sua voz (só a impressão, sem áudio).")
    group.add_argument("--test", action="store_true", help="Grava uma frase e mostra a semelhança com a voz cadastrada.")
    group.add_argument("--forget", action="store_true", help="Apaga o cadastro da voz.")
    parser.add_argument("--mic", default=None, help="Nome ou índice do microfone (padrão: o do Windows).")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    if args.forget:
        if forget_profile():
            print(f"Voz apagada ({PROFILE_PATH.name}). As confirmações voltam a aceitar qualquer voz.")
        else:
            print("Não havia voz cadastrada.")
        return 0

    try:
        embedder = default_embedder()
    except VoiceprintUnavailable as exc:
        print(f"Voz do dono indisponível: {exc}")
        return 1
    device = int(args.mic) if args.mic and args.mic.isdigit() else args.mic
    record = lambda seconds: _record(seconds, device)  # noqa: E731
    try:
        if args.enroll:
            print("Cadastro da voz: fique sozinho no cômodo, perto do microfone que você usa com o Jarvis.")
            print(f"Cada frase grava por {CLI_RECORD_S:.0f} s. Nenhum áudio é salvo, só a impressão da voz.")
            profile = enroll_cli(embedder, record)
            print(f"\nPronto: voz cadastrada em {PROFILE_PATH.name} ({profile.samples} frases). Confira com: python voiceprint.py --test")
            print("Ligue no .env: JARVIS_VOICE_ID=true")
            return 0
        profile = VoiceProfile.load()
        if profile is None:
            print("Nenhuma voz cadastrada: python jarvis.py --cadastrar-voz")
            return 1
        from jarvis.core.settings import load_settings

        threshold = load_settings().voiceprint_threshold
        input(f"Aperte Enter e fale qualquer frase por {CLI_RECORD_S:.0f} s...")
        similarity = profile.similarity(embedder.embed(record(CLI_RECORD_S), MODEL_RATE))
        verdict = "é você" if similarity >= threshold else "não reconheci"
        print(f"Semelhança {similarity:.2f} (mínimo {threshold:.2f}): {verdict}.")
        return 0
    except ValueError as exc:
        print(f"Não deu: {exc} Tente de novo num lugar mais silencioso.")
        return 1
    except KeyboardInterrupt:
        print()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
