"""Rotinas (ROT-24): ações e passos, dias e horários, as rotinas de fábrica, o rotinas.json e o registro de uma execução."""

from __future__ import annotations

import datetime as dt
import difflib
import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from jarvis.core.confirmation import strip_accents
from jarvis.core.data_dir import data_file
from jarvis.core.settings import Settings

logger = logging.getLogger("jarvis-routines")

ROUTINES_FILE = data_file("rotinas.json")

FILE_VERSION = 1

MAX_ROUTINES = 30

MAX_STEPS = 12

MAX_NAME_CHARS = 40

MAX_ARG_CHARS = 120

MAX_ALIASES = 6

# Um passo travado (rede, app que não abre) não segura a rotina inteira.
STEP_TIMEOUT_S = 60.0

# Quanto do resultado de cada passo vai para o relatório que o Jarvis fala.
REPORT_STEP_CHARS = 600

# Passos perigosos esperando o "sim" do usuário.
PENDING_KEY = "routine_pending"

PENDING_CONFIRM_S = 180.0

# Agendamento: atraso aceito (PC saindo da suspensão às 8h05 ainda roda o "bom dia" das 8h).
CATCH_UP = dt.timedelta(minutes=10)

SCHEDULER_TICK_S = 20.0

# Tempo para o link abrir e o agente pegar a rotina pendente (navegador recém-aberto incluso).
PENDING_ROUTINE_S = 180.0

# Durante uma conversa aberta, o agente confere a cada tanto se uma rotina agendada venceu.
AGENT_POLL_S = 15.0

CLAIM_PATH = "/api/routines/claim"

StepStatus = Literal["pending", "running", "ok", "error", "skipped", "confirm", "cancelled"]


class RoutineError(ValueError):
    """A routine or step that cannot be saved or found (the message is spoken to the user)."""


# ───────────────────────── ações ─────────────────────────


@dataclass(frozen=True, slots=True)
class Action:
    label: str
    # base: ferramentas de sempre; pc: JARVIS_ENABLE_PC_CONTROL; memory: JARVIS_ENABLE_MEMORY.
    needs: Literal["base", "pc", "memory"] = "base"
    needs_arg: bool = False
    dangerous: bool = False
    example: str = ""


ACTIONS: dict[str, Action] = {
    "greet": Action("Cumprimento", example="greet"),
    "weather": Action("Clima", example="weather (cidade padrão) ou weather: Lisboa"),
    "briefing": Action("Briefing do dia", example="briefing"),
    "news": Action("Notícias", example="news: tecnologia"),
    "reminders": Action("Lembretes", needs="memory", example="reminders"),
    "time": Action("Horário", example="time"),
    "timer": Action("Timer", needs_arg=True, example="timer: 25 Pomodoro"),
    "note": Action("Nota no HUD", needs_arg=True, example="note: Foco | Sem redes sociais"),
    "layout": Action("Layout", needs="pc", needs_arg=True, example="layout: trabalho"),
    "save_layout": Action("Salvar layout", needs="pc", needs_arg=True, example="save_layout: noite"),
    "youtube": Action("YouTube", needs="pc", needs_arg=True, example="youtube: lo-fi para estudar"),
    "spotify": Action("Spotify", needs="pc", needs_arg=True, example="spotify: Daft Punk"),
    "stream": Action("Streaming", needs="pc", needs_arg=True, example="stream: Netflix"),
    "site": Action("Site", needs="pc", needs_arg=True, example="site: notion.so"),
    "app": Action("Abrir app", needs="pc", needs_arg=True, example="app: Notion"),
    "folder": Action("Pasta", needs="pc", needs_arg=True, example="folder: Downloads"),
    "volume": Action("Volume", needs="pc", needs_arg=True, example="volume: 20 (ou mute/unmute)"),
    "media": Action("Mídia", needs="pc", needs_arg=True, example="media: stop (play_pause/next/previous)"),
    "minimize": Action("Minimizar janelas", needs="pc", example="minimize"),
    "close": Action("Fechar app", needs="pc", needs_arg=True, dangerous=True, example="close: Discord"),
    "lock": Action("Bloquear o PC", needs="pc", dangerous=True, example="lock"),
}

# O que o modelo (ou o usuário editando o arquivo) escreve em português.
ACTION_ALIASES = {
    "cumprimento": "greet",
    "cumprimentar": "greet",
    "saudacao": "greet",
    "clima": "weather",
    "tempo": "weather",
    "previsao": "weather",
    "noticias": "news",
    "manchetes": "news",
    "resumo": "briefing",
    "resumo_do_dia": "briefing",
    "lembretes": "reminders",
    "memoria": "reminders",
    "hora": "time",
    "horario": "time",
    "pomodoro": "timer",
    "temporizador": "timer",
    "nota": "note",
    "painel": "note",
    "aplicar_layout": "layout",
    "salvar_layout": "save_layout",
    "musica": "youtube",
    "playlist": "youtube",
    "video": "youtube",
    "streaming": "stream",
    "abrir_site": "site",
    "abrir": "app",
    "abrir_app": "app",
    "pasta": "folder",
    "som": "volume",
    "midia": "media",
    "minimizar": "minimize",
    "area_de_trabalho": "minimize",
    "fechar": "close",
    "fechar_app": "close",
    "bloquear": "lock",
    "bloquear_pc": "lock",
}

MEDIA_ACTIONS = {
    "stop": "stop",
    "parar": "stop",
    "pausar": "stop",
    "pause": "stop",
    "pausa": "stop",
    "play_pause": "play_pause",
    "play": "play_pause",
    "tocar": "play_pause",
    "retomar": "play_pause",
    "next": "next",
    "proxima": "next",
    "previous": "previous",
    "anterior": "previous",
}

VOLUME_WORDS = {"mute": "mute", "mudo": "mute", "silenciar": "mute", "unmute": "unmute", "desmutar": "unmute",
                "up": "up", "aumentar": "up", "down": "down", "baixar": "down", "diminuir": "down"}

DEFAULT_NEWS_TOPIC = "principais notícias do Brasil hoje"

# Uma resposta de ferramenta que começa assim é uma falha (as ferramentas devolvem texto, não exceções).
FAILURE_START = re.compile(
    r"^(?:nao (?!ha janelas)|nada |ocorreu |erro|falha|algo deu errado|diga |so abro|isso nao |por seguranca|"
    r"o windows nao|a duracao|cidade .* nao encontrada|o servico de clima|acao .*desconhecida|"
    r"nenhum|o hud nao esta)"
)

FAILURE_ANYWHERE = re.compile(r"so esta disponivel no windows|precisa estar ligado")


@dataclass(frozen=True, slots=True)
class Step:
    action: str
    arg: str = ""

    @property
    def raw(self) -> str:
        return f"{self.action}: {self.arg}" if self.arg else self.action

    @property
    def dangerous(self) -> bool:
        return ACTIONS[self.action].dangerous

    def label(self, settings: Settings | None = None) -> str:
        base = ACTIONS[self.action].label
        if self.action == "weather":
            city = self.arg or (settings.home_city if settings else None)
            return f"{base} em {city}" if city else base
        if self.action == "timer":
            minutes, label = parse_timer(self.arg)
            return f"Timer {minutes:g} min · {label}" if label else f"Timer {minutes:g} min"
        if self.action == "note":
            return f"{base} · {self.arg.split('|', 1)[0].strip()}"
        if self.action == "volume":
            return f"Volume {self.arg}%" if self.arg.isdigit() else f"Volume · {self.arg}"
        if self.action in {"news", "layout", "save_layout", "youtube", "spotify", "stream", "site", "app", "folder", "close"}:
            return f"{base} · {self.arg or DEFAULT_NEWS_TOPIC}"
        if self.action == "media":
            return {"stop": "Pausar a mídia", "play_pause": "Tocar/pausar a mídia"}.get(self.arg, f"Mídia · {self.arg}")
        return base


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", strip_accents(text).lower()).strip()


def parse_step(raw: str) -> Step:
    """ "app: Notion" -> Step("app", "Notion"). Aceita os nomes em português ("abrir: Notion")."""
    text = re.sub(r"\s+", " ", str(raw)).strip()
    if not text:
        raise RoutineError("Um dos passos está vazio.")
    head, sep, arg = text.partition(":")
    if not sep:
        head, _, arg = text.partition(" ")
    key = re.sub(r"[\s-]+", "_", _plain(head))
    action = key if key in ACTIONS else ACTION_ALIASES.get(key)
    if action is None:
        options = ", ".join(ACTIONS)
        raise RoutineError(f"Não sei fazer o passo '{text}' numa rotina. Ações possíveis: {options}.")
    arg = arg.strip()[:MAX_ARG_CHARS]
    if action == "media":
        arg = MEDIA_ACTIONS.get(_plain(arg) or "stop", "")
        if not arg:
            raise RoutineError("No passo de mídia use stop (pausar), play_pause, next ou previous.")
    if action == "volume":
        arg = _volume_arg(arg)
    if action == "briefing":
        arg = ""  # "resumo do dia" chega como "resumo: do dia"; o briefing não recebe argumento
    if action == "timer":
        parse_timer(arg)
    if ACTIONS[action].needs_arg and not arg:
        raise RoutineError(f"O passo '{action}' precisa de um argumento, por exemplo '{ACTIONS[action].example}'.")
    return Step(action, arg)


def _volume_arg(arg: str) -> str:
    plain = _plain(arg).rstrip("%").strip()
    if plain in VOLUME_WORDS:
        return VOLUME_WORDS[plain]
    match = re.search(r"\d{1,3}", plain)
    if match is None or int(match.group()) > 100:
        raise RoutineError("No passo de volume use um nível de 0 a 100, mute ou unmute.")
    return match.group()


def parse_timer(arg: str) -> tuple[float, str]:
    """ "25 Pomodoro" -> (25.0, "Pomodoro"); "1.5" -> (1.5, "")."""
    match = re.match(r"\s*(\d+(?:[.,]\d+)?)\s*(?:min(?:utos?)?\b)?\s*(.*)$", arg or "")
    if match is None:
        raise RoutineError("No passo de timer diga os minutos, por exemplo 'timer: 25 Pomodoro'.")
    minutes = float(match.group(1).replace(",", "."))
    if not 0 < minutes <= 24 * 60:
        raise RoutineError("O timer de uma rotina precisa ter entre alguns segundos e 24 horas.")
    return minutes, match.group(2).strip()[:40]


# ───────────────────────── agenda ─────────────────────────

WEEKDAY_KEYS = ("seg", "ter", "qua", "qui", "sex", "sab", "dom")

WEEKDAY_NAMES = ("segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo")

WEEKDAY_WORDS = {
    "segunda": 0, "seg": 0, "terca": 1, "ter": 1, "quarta": 2, "qua": 2, "quinta": 3, "qui": 3,
    "sexta": 4, "sex": 4, "sabado": 5, "sab": 5, "domingo": 6, "dom": 6,
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
}

WEEKDAYS = (0, 1, 2, 3, 4)

WEEKEND = (5, 6)

EVERY_DAY = (0, 1, 2, 3, 4, 5, 6)


def parse_days(text: str | None) -> tuple[int, ...]:
    """ "dias úteis" -> seg..sex; "todo dia" -> todos; "segunda, quarta e sexta" -> (0, 2, 4)."""
    plain = _plain(text or "todo dia")
    if re.search(r"\b(?:uteis|util|semana de trabalho|weekdays?)\b", plain) or plain in {"semana", "durante a semana"}:
        return WEEKDAYS
    if re.search(r"\b(?:fim de semana|fins de semana|final de semana|finais de semana|weekend)\b", plain):
        return WEEKEND
    if re.search(r"\b(?:todo dia|todos os dias|diariamente|todo santo dia|sempre|daily|every day)\b", plain):
        return EVERY_DAY
    days: set[int] = set()
    for word in re.findall(r"[a-z]+", plain):
        if word in WEEKDAY_WORDS:
            days.add(WEEKDAY_WORDS[word])
        elif word.rstrip("s") in WEEKDAY_WORDS:  # "segundas", "sextas"
            days.add(WEEKDAY_WORDS[word.rstrip("s")])
    range_match = re.search(r"\b(segunda|terca|quarta|quinta|sexta|sabado|domingo)\b a \b(segunda|terca|quarta|quinta|sexta|sabado|domingo)\b", plain)
    if range_match:
        start, end = WEEKDAY_WORDS[range_match.group(1)], WEEKDAY_WORDS[range_match.group(2)]
        days.update(range(start, end + 1) if start <= end else [*range(start, 7), *range(0, end + 1)])
    if not days:
        raise RoutineError(f"Não entendi os dias '{text}'. Diga 'todo dia', 'dias úteis', 'fim de semana' ou os dias da semana.")
    return tuple(sorted(days))


def parse_time(text: str | None) -> str:
    """ "8h" / "08:00" / "8h30" / "20 horas" / "8 e meia" -> "HH:MM"."""
    plain = _plain(text or "")
    match = re.search(r"(\d{1,2})\s*(?:h|:|horas?)?\s*(\d{2})?", plain)
    if match is None:
        raise RoutineError(f"Não entendi o horário '{text}'. Diga, por exemplo, '8h' ou '07:30'.")
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    if match.group(2) is None and re.search(r"\be meia\b", plain):
        minute = 30
    if re.search(r"\b(?:da tarde|da noite|pm)\b", plain) and hour < 12:
        hour += 12
    if hour > 23 or minute > 59:
        raise RoutineError(f"O horário '{text}' não existe.")
    return f"{hour:02d}:{minute:02d}"


def describe_days(days: tuple[int, ...] | list[int]) -> str:
    days = tuple(sorted(set(days)))
    if days == EVERY_DAY:
        return "todo dia"
    if days == WEEKDAYS:
        return "dias úteis"
    if days == WEEKEND:
        return "fim de semana"
    names = [WEEKDAY_NAMES[day] for day in days]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " e " + names[-1]


def describe_schedule(schedule: dict[str, Any] | None) -> str | None:
    if not schedule:
        return None
    hour, minute = schedule["time"].split(":")
    return f"{describe_days(schedule['days'])} às {int(hour)}h{minute if minute != '00' else ''}"


def _valid_schedule(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    try:
        days = raw.get("days")
        if isinstance(days, str):
            parsed_days = parse_days(days)
        else:
            parsed_days = tuple(sorted({WEEKDAY_KEYS.index(d) if isinstance(d, str) else int(d) for d in days or ()}))
        if not parsed_days or any(not 0 <= day <= 6 for day in parsed_days):
            return None
        return {"days": list(parsed_days), "time": parse_time(str(raw.get("time", ""))), "enabled": raw.get("enabled", True) is not False}
    except (RoutineError, ValueError, TypeError):
        return None


def occurrence(schedule: dict[str, Any], now: dt.datetime) -> dt.datetime | None:
    """When today's run of this schedule is/was due, or None if it doesn't run today."""
    if not schedule.get("enabled", True) or now.weekday() not in schedule["days"]:
        return None
    hour, minute = (int(part) for part in schedule["time"].split(":"))
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


# ───────────────────────── arquivo ─────────────────────────


def default_routines() -> dict[str, dict[str, Any]]:
    """As rotinas de fábrica; o usuário pode editar, agendar ou apagar qualquer uma.

    Só valem enquanto não existe ``rotinas.json``: a primeira edição grava todas no arquivo e dali
    em diante ele manda sozinho (``load_routines`` não mescla padrões com salvas). Por isso mudar
    um padrão aqui nunca reescreve a rotina de quem já salvou a sua.
    """
    return {
        "bom dia": {
            "name": "Bom dia",
            "aliases": ["bom dia jarvis", "rotina da manha", "manha"],
            "steps": [
                "greet",
                "briefing",
                "layout: trabalho",
                "youtube: playlist lo-fi para trabalhar",
            ],
            "schedule": None,
        },
        "modo foco": {
            "name": "Modo foco",
            "aliases": ["foco", "concentracao", "rotina foco"],
            "steps": [
                "minimize",
                "volume: 15",
                "timer: 25 Pomodoro",
                "note: Modo foco | 25 minutos de foco. Celular longe e uma tarefa por vez.",
            ],
            "schedule": None,
        },
        "modo jogo": {
            "name": "Modo jogo",
            "aliases": ["jogo", "hora do jogo", "gaming"],
            "steps": ["app: Steam", "app: Discord", "volume: 60"],
            "schedule": None,
        },
        "boa noite": {
            "name": "Boa noite",
            "aliases": ["boa noite jarvis", "dormir", "fim do dia"],
            "steps": ["greet", "save_layout: noite", "media: stop", "lock"],
            "schedule": None,
        },
    }


_FILE_LOCK = threading.Lock()


def routine_key(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", _plain(name)).strip()[:MAX_NAME_CHARS].strip()


def _valid_routine(key: str, raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not routine_key(key):
        return None
    steps: list[str] = []
    for item in raw.get("steps") or []:
        try:
            steps.append(parse_step(item).raw)
        except RoutineError:
            logger.warning("Passo ignorado na rotina '%s': %r", key, item)
    if not steps:
        return None
    aliases = [routine_key(alias) for alias in raw.get("aliases") or [] if isinstance(alias, str)]
    return {
        "name": str(raw.get("name") or key).strip()[:MAX_NAME_CHARS] or key,
        "aliases": [alias for alias in dict.fromkeys(aliases) if alias][:MAX_ALIASES],
        "steps": steps[:MAX_STEPS],
        "schedule": _valid_schedule(raw.get("schedule")),
        "triggers": _valid_triggers(raw.get("triggers")),
    }


def _valid_triggers(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    from jarvis.alerts.context_triggers import valid_triggers

    return valid_triggers(raw)


def load_routines(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Routines by key. Without a file (first run) the factory routines are used."""
    path = path or ROUTINES_FILE
    with _FILE_LOCK:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default_routines()
        except (OSError, ValueError):
            logger.warning("rotinas.json ilegível; usando as rotinas padrão (o arquivo não foi apagado).")
            return default_routines()
    raw = data.get("routines") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return default_routines()
    routines: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        valid = _valid_routine(str(key), value)
        if valid is not None:
            routines[routine_key(str(key))] = valid
    return routines


def save_routines(routines: dict[str, dict[str, Any]], path: Path | None = None) -> None:
    path = path or ROUTINES_FILE
    payload = {"version": FILE_VERSION, "routines": routines}
    with _FILE_LOCK:
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, path)


FILLER = {"rotina", "rotinas", "modo", "a", "o", "de", "do", "da", "jarvis", "ativa", "ativar", "roda", "rodar", "liga"}


def _core(text: str) -> str:
    return " ".join(word for word in routine_key(text).split() if word not in FILLER)


def find_routine(name: str, routines: dict[str, dict[str, Any]], *, fuzzy: bool = True) -> str:
    """Key of the routine the user means ("modo foco", "foco", "o bom dia", "rotina de estudo").

    ``fuzzy`` also accepts a transcription slip ("boa noitê"); saving never uses it, so a new
    routine "jogo 2" does not overwrite "modo jogo".
    """
    wanted = routine_key(name)
    if not wanted:
        raise RoutineError("Diga o nome da rotina.")
    if wanted in routines:
        return wanted
    for key, routine in routines.items():
        if wanted in routine["aliases"] or wanted == routine_key(routine["name"]):
            return key
    core = _core(wanted)
    candidates: dict[str, str] = {}
    for key, routine in routines.items():
        for label in (key, routine["name"], *routine["aliases"]):
            candidates.setdefault(_core(label), key)
    if core and core in candidates:
        return candidates[core]
    close = difflib.get_close_matches(core or wanted, list(candidates), n=1, cutoff=0.75) if fuzzy else []
    if close:
        return candidates[close[0]]
    names = ", ".join(routine["name"] for routine in routines.values()) or "nenhuma"
    raise RoutineError(f"Não tenho uma rotina chamada '{name}'. Rotinas salvas: {names}.")


def summary_for_prompt(routines: dict[str, dict[str, Any]] | None = None) -> str | None:
    """One line per routine for the agent's instructions: name, aliases and schedule."""
    try:
        routines = routines if routines is not None else load_routines()
    except Exception:
        return None
    lines = []
    for routine in routines.values():
        extra = [f"também: {', '.join(routine['aliases'][:3])}"] if routine["aliases"] else []
        when = describe_schedule(routine["schedule"])
        if when:
            extra.append(f"agendada {when}")
        if routine.get("triggers"):
            from jarvis.alerts.context_triggers import describe_triggers

            extra.append(f"roda sozinha {describe_triggers(routine)}")
        lines.append(f"- {routine['name']}" + (f" ({'; '.join(extra)})" if extra else ""))
    return "\n".join(lines) or None


# ───────────────────────── execução ─────────────────────────


class SessionContext:
    """What the tools need from a RunContext, for runs that no tool call started (agendadas)."""

    def __init__(self, session: Any) -> None:
        self.session = session

    @property
    def userdata(self) -> Any:
        return self.session.userdata


@dataclass(slots=True)
class StepResult:
    step: Step
    label: str
    status: StepStatus = "pending"
    detail: str = ""

    def card(self) -> dict[str, Any]:
        return {"label": self.label, "status": self.status, "detail": self.detail[:240]}


@dataclass(slots=True)
class RoutineRun:
    key: str
    name: str
    trigger: Literal["voz", "agenda", "contexto"]
    results: list[StepResult]
    run_id: str = field(default_factory=lambda: secrets.token_hex(4))
    started_at: float = field(default_factory=time.time)

    @property
    def status(self) -> str:
        statuses = {result.status for result in self.results}
        if statuses & {"pending", "running"}:
            return "running"
        if "confirm" in statuses:
            return "confirm"
        failed = sum(result.status == "error" for result in self.results)
        if failed == 0:
            return "done"
        return "failed" if failed == len(self.results) else "partial"

    def card(self) -> dict[str, Any]:
        return {
            "id": self.run_id,
            "name": self.name,
            "trigger": self.trigger,
            "status": self.status,
            "started_at": int(self.started_at * 1000),
            "steps": [result.card() for result in self.results],
        }
