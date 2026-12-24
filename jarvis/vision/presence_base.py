"""Presença (PRS-25): constantes, a máquina de estados (chegou, saiu), o diário das notas e o texto das boas-vindas."""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Literal

from jarvis.core.data_dir import data_file
from jarvis.paths import REPO_DIR

ROOT = REPO_DIR

PROFILE_PATH = data_file("presenca_rosto.json")

MODELS = ROOT / ".cache" / "models"

DETECTOR_MODEL = (
    "https://storage.googleapis.com/mediapipe-models/face_detector/blaze_face_short_range/float16/1/"
    "blaze_face_short_range.tflite",
    "b4578f35940bf5a1a655214a1cce5cab13eba73c1297cd78e1a04c2380b0152f",
    MODELS / "blaze_face_short_range.tflite",
)

LANDMARKER_MODEL = (
    "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task",
    "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff",
    MODELS / "face_landmarker.task",
)

SFACE_MODEL = (
    "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_recognition_sface/"
    "face_recognition_sface_2021dec.onnx",
    "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
    MODELS / "face_recognition_sface_2021dec.onnx",
)

SAMPLE_INTERVAL_S = 0.5  # ~2 detecções por segundo: pouca CPU e chegada percebida em ~2 s

DETECT_WIDTH = 480  # a detecção roda numa cópia reduzida do quadro

RETRY_S = 15.0  # câmera ocupada ou falhando: tenta de novo depois disso

INPUT_GRACE_S = 20.0  # teclado/mouse usados há menos que isso = tem alguém no PC

WELCOME_TTL_S = 120.0  # boas-vindas entregues e não usadas por uma conversa nesse tempo caducam

WELCOME_WAIT_S = 15 * 60.0  # chegou com o PC bloqueado: espera o desbloqueio até isso

STRANGER_NOTE_S = 5 * 60.0  # no máximo uma anotação de "alguém desconhecido" a cada 5 min

JOURNAL_MAX = 60

JOURNAL_KEEP_S = 24 * 3600.0

MAX_NOTE = 200

CAMERA_OFF = "A câmera foi desligada; diga 'liga a presença' para voltar a observar."

NEEDS_CAMERA = "A presença usa a webcam: defina JARVIS_ENABLE_CAMERA=true no .env."


# ───────────────────────── máquina de estados ─────────────────────────


class Presence(str, Enum):
    UNKNOWN = "unknown"
    PRESENT = "present"
    AWAY = "away"


@dataclass(frozen=True, slots=True)
class Tuning:
    arrive_s: float = 1.5  # rosto visto esse tempo seguido = chegou (um vulto passando não conta)
    gap_s: float = 1.2  # falhas curtas do detector não zeram a contagem da chegada
    leave_s: float = 20.0  # sem rosto e sem teclado/mouse esse tempo = saiu (olhar o monitor do lado não conta)
    away_s: float = 300.0  # fora esse tempo = pausa a mídia e (se ligado) bloqueia
    welcome_s: float = 120.0  # só dá boas-vindas depois de pelo menos esse tempo fora


@dataclass(frozen=True, slots=True)
class PresenceEvent:
    kind: Literal["arrived", "left", "away_long"]
    at: float
    # arrived: quanto tempo ficou fora (None na primeira vez que o Jarvis o vê); away_long: idem até agora.
    away_s: float | None = None


class PresenceMachine:
    """Chegou/saiu com histerese. Pura: recebe o que foi visto e o horário, devolve eventos.

    - Chegar exige o rosto por ``arrive_s`` seguidos (com tolerância ``gap_s`` a falhas).
    - Ficar exige rosto OU teclado/mouse: com alguém digitando, um rosto de perfil não "sai".
    - Sair exige ``leave_s`` sem nada; o horário da saída é o da última vez que foi visto.
    - Teclado/mouse sozinhos não fazem chegar (com o reconhecimento ligado, um estranho
      digitando não ganha "bem-vindo de volta"), exceto no início, quando ainda não se sabe nada.
    """

    def __init__(self, tuning: Tuning, now: float) -> None:
        self.tuning = tuning
        self.state = Presence.UNKNOWN
        self.since = now  # PRESENT: horário da chegada; AWAY: horário da saída
        self._streak_start: float | None = None
        self._last_face: float | None = None
        self._last_presence = now
        self._away_fired = False

    def observe(self, face: bool, active: bool, now: float) -> list[PresenceEvent]:
        tuning = self.tuning
        events: list[PresenceEvent] = []
        if face:
            if self._streak_start is None or self._last_face is None or now - self._last_face > tuning.gap_s:
                self._streak_start = now
            self._last_face = now
        elif self._last_face is not None and now - self._last_face > tuning.gap_s:
            self._streak_start = None
        if face or (active and self.state is not Presence.AWAY):
            self._last_presence = now

        arrived = face and self._streak_start is not None and now - self._streak_start >= tuning.arrive_s
        if self.state is Presence.UNKNOWN and (arrived or active):
            self.state, self.since = Presence.PRESENT, self._streak_start if arrived else now
            events.append(PresenceEvent("arrived", self.since))
        elif self.state is Presence.AWAY and arrived:
            start = self._streak_start if self._streak_start is not None else now
            away = max(0.0, start - self.since)
            self.state, self.since = Presence.PRESENT, start
            events.append(PresenceEvent("arrived", start, away))
        elif self.state is not Presence.AWAY and now - self._last_presence >= tuning.leave_s:
            self.state, self.since = Presence.AWAY, self._last_presence
            self._away_fired = False
            events.append(PresenceEvent("left", self.since))

        if self.state is Presence.AWAY and not self._away_fired and now - self.since >= tuning.away_s:
            self._away_fired = True
            events.append(PresenceEvent("away_long", now, now - self.since))
        return events


# ───────────────────────── diário do tempo fora ─────────────────────────


@dataclass(frozen=True, slots=True)
class Note:
    at: float
    text: str


class Journal:
    """O que aconteceu, com horário: o resumo das boas-vindas pega o que caiu no tempo fora.

    Notas podem ter horário no futuro: o fim de um timer é anotado quando ele é criado, assim
    entra no resumo mesmo se a conversa (e o processo do agente) já tiver acabado.
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._notes: list[Note] = []

    def add(self, text: str, at: float | None = None) -> Note:
        note = Note(self._clock() if at is None else float(at), " ".join(text.split())[:MAX_NOTE])
        with self._lock:
            now = self._clock()
            self._notes = [item for item in self._notes if item.at > now - JOURNAL_KEEP_S]
            self._notes.append(note)
            self._notes.sort(key=lambda item: item.at)
            del self._notes[:-JOURNAL_MAX]
        return note

    def between(self, start: float, end: float) -> list[Note]:
        with self._lock:
            return [note for note in self._notes if start <= note.at <= end]


def _clock_text(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch).strftime("%H:%M")


def human_minutes(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    if minutes < 1:
        return "menos de um minuto"
    if minutes < 60:
        return "1 minuto" if minutes == 1 else f"{minutes} minutos"
    hours, rest = divmod(minutes, 60)
    text = "1 hora" if hours == 1 else f"{hours} horas"
    return f"{text} e {rest} min" if rest else text


def build_welcome_instruction(away_s: float, notes: Iterable[str]) -> str:
    """Instrução da primeira fala da conversa aberta pela presença."""
    items = [item for item in notes if item]
    if items:
        happened = "Enquanto ele estava fora: " + "; ".join(items) + "."
        summary = "Depois resuma isso em no máximo duas frases curtas, sem inventar nada além da lista."
    else:
        happened = "Nada foi registrado enquanto ele estava fora."
        summary = "Não invente novidades: só a saudação e pergunte, em poucas palavras, se precisa de algo."
    return (
        "O usuário acabou de voltar para a frente do computador (a webcam o viu chegar) depois de "
        f"{human_minutes(away_s)} fora. Comece dizendo exatamente 'Bem-vindo de volta, senhor.' "
        f"{happened} {summary} Fale em português do Brasil."
    )
