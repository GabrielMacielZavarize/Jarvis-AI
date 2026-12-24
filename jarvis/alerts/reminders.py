"""Avisos proativos (PRO-28): datas faladas, lembretes, silêncio, horário de silêncio e a fila dos avisos segurados no foco (estado no jarvis.db) e o aviso (Notice)."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Literal

from jarvis.core import store
from jarvis.core.confirmation import strip_accents
from jarvis.core.data_dir import data_file
from jarvis.core.settings import parse_clock_range

REMINDERS_FILE = data_file("lembretes.json")

API_PREFIX = "/api/proactive"

Priority = Literal["low", "normal", "high", "critical"]

PRIORITY_ORDER: dict[str, int] = {"low": 0, "normal": 1, "high": 2, "critical": 3}

Topic = Literal["reminders", "battery", "performance", "downloads", "disk", "watch", "tasks", "focus", "certs", "network", "jobs", "weekly"]

TOPIC_LABELS: dict[str, str] = {
    "reminders": "Lembretes",
    "battery": "Bateria",
    "performance": "Desempenho",
    "downloads": "Downloads",
    "disk": "Disco",
    "watch": "Erros na tela",
    "tasks": "Tarefas",
    "focus": "Foco",
    "certs": "Certificados",
    "network": "Rede",
    "jobs": "Segundo plano",
    "weekly": "Resumo da semana",
}

Route = Literal["speak", "wake", "hud"]

MAX_REMINDERS = 100

MAX_REMINDER_CHARS = 200

MAX_AHEAD_DAYS = 366

# Lembrete atrasado (PC desligado na hora): avisa mesmo assim, dizendo o horário original.
LATE_AFTER_S = 120

STALE_AFTER_S = 24 * 3600

# O agente pergunta a cada AGENT_POLL_S; sem perguntar por LINK_STALE_S, o link está fechado.
AGENT_POLL_S = 2.0

LINK_STALE_S = 6.0

# Aviso que abriu o link espera o agente entrar por este tempo.
AGENT_QUEUE_TTL_S = 600.0

TICK_S = 5.0

# O agente espera o usuário (ou ele mesmo) terminar de falar antes de dar o aviso.
IDLE_WAIT_S = 20.0

BATTERY_LOW = 20

BATTERY_CRITICAL = 10

BATTERY_REARM = 25

CPU_HIGH = 90.0

RAM_HIGH = 90.0

LOAD_SUSTAINED_S = 300.0

LOAD_COOLDOWN_S = 1800.0

DISK_LOW_PCT = 10.0

DISK_CRITICAL_PCT = 3.0

DISK_REARM_PCT = 15.0

DISK_COOLDOWN_S = 12 * 3600.0

# Arquivos de download ainda em andamento (Chrome/Edge, Firefox, Opera, Safari...).
PARTIAL_SUFFIXES = (".crdownload", ".part", ".partial", ".download", ".opdownload", ".tmp", ".!ut", ".aria2")

IGNORED_FILES = {"desktop.ini", "thumbs.db", ".ds_store"}

DOWNLOADS_PER_NOTICE = 3

# Aviso das tarefas (TAR-43): uma vez por dia, no primeiro momento útil entre estas horas.
TASKS_MORNING_START_H = 5

TASKS_MORNING_END_H = 12

TASKS_LISTED = 3

# Vigia de certificados (ODD-42): avisa quando o certificado de um domínio seu vence em menos de CERT_WARN_DAYS.
CERT_WARN_DAYS = 14

CERT_RETRY_S = 600.0

# Avisos que esperam o fim do bloco de foco (FOC-47): passando disso, os mais antigos caem.
MAX_HELD = 30

# Aparelho novo na rede (ODD-42): a tabela ARP é lida de tempos em tempos.
NETWORK_CHECK_S = 300.0

NETWORK_LISTED = 3

# ───────────────────────── quando ─────────────────────────

WEEKDAYS = {"segunda": 0, "terca": 1, "quarta": 2, "quinta": 3, "sexta": 4, "sabado": 5, "domingo": 6}

WEEKDAY_NAMES = ("segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo")

NUMBER_VALUES = {
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6, "sete": 7,
    "oito": 8, "nove": 9, "dez": 10, "onze": 11, "doze": 12, "treze": 13, "catorze": 14, "quatorze": 14,
    "quinze": 15, "dezesseis": 16, "dezessete": 17, "dezoito": 18, "dezenove": 19, "vinte": 20,
    "trinta": 30, "quarenta": 40, "cinquenta": 50,
}

UNIT_SECONDS = {
    "segundo": 1, "segundos": 1, "seg": 1,
    "minuto": 60, "minutos": 60, "min": 60, "mins": 60, "minutinhos": 60, "minutinho": 60,
    "hora": 3600, "horas": 3600, "h": 3600, "horinha": 3600, "horinhas": 3600,
    "dia": 86400, "dias": 86400, "semana": 604800, "semanas": 604800,
}

RELATIVE_MARKER = re.compile(r"\b(daqui a|daqui|dentro de|em|apos|depois de|mais)\b")

NUMBER_WORD = "|".join(sorted(NUMBER_VALUES, key=len, reverse=True))

TIME_DIGITS = re.compile(r"\b(\d{1,2})\s*(?::|h\b|h(?=\d)|horas?\b)\s*(\d{2})?")

TIME_AFTER_AS = re.compile(r"\bas\s+(\d{1,2})(?:\s+e\s+(\d{1,2}))?\b")

TIME_WORDS = re.compile(rf"\bas\s+({NUMBER_WORD})\b(?:\s+e\s+(meia|{NUMBER_WORD}))?")

DATE_DM = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")

DAY_OF_MONTH = re.compile(r"\bdia\s+(\d{1,2})\b")

WEEKDAY = re.compile(r"\b(segunda|terca|quarta|quinta|sexta|sabado|domingo)\b")

PERIOD_DEFAULT_HOUR = {"manha": 9, "tarde": 15, "noite": 20, "madrugada": 3}

PERIOD = re.compile(r"\b(?:de|da|a|na|pela|hoje a|essa|esta)\s+(manha|tarde|noite|madrugada)\b")


def _normalized(text: str) -> str:
    plain = strip_accents(text).lower().replace("-feira", "").replace("meio-dia", "meio dia")
    plain = plain.replace("meia-noite", "meia noite")
    return " ".join(re.sub(r"[^a-z0-9:/ ]", " ", plain).split())


def _duration_seconds(words: list[str]) -> int | None:
    """"2 horas", "uma hora e meia", "meia hora", "1 h 30", "vinte e cinco minutos" -> seconds."""
    total = 0
    pending: int | None = None
    last_unit = 0
    found = False
    skip = False
    for index, word in enumerate(words):
        if skip:
            skip = False
            continue
        following = words[index + 1] if index + 1 < len(words) else ""
        if word.isdigit():
            pending = int(word)
        elif word in NUMBER_VALUES:
            value = NUMBER_VALUES[word]
            pending = pending + value if pending and pending % 10 == 0 and value < 10 else value
        elif word == "meia":
            if following in {"hora", "horinha"}:
                total += 1800
                last_unit, found, skip = 3600, True, True
            elif last_unit == 3600:
                total += 1800
        elif word in UNIT_SECONDS:
            total += (1 if pending is None else pending) * UNIT_SECONDS[word]
            last_unit, found, pending = UNIT_SECONDS[word], True, None
        elif word != "e":
            break
    if pending is not None and last_unit == 3600:
        total += pending * 60  # "1 h 30"
    return total if found and total > 0 else None


def _clock_time(plain: str) -> tuple[int, int, bool] | None:
    """(hour, minute, explicit period) from "às 10h", "10:30", "às três da tarde", "meio-dia"."""
    clock24 = False
    if re.search(r"\bmeio dia\b", plain):
        hour, minute = 12, 0
    elif re.search(r"\bmeia noite\b", plain):
        hour, minute = 0, 0
    elif match := TIME_DIGITS.search(plain):
        # "10h" e "10:30" são do relógio de 24 horas: "10h" é de manhã.
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        clock24 = True
    elif match := TIME_AFTER_AS.search(plain):
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
    elif match := TIME_WORDS.search(plain):
        hour = NUMBER_VALUES[match.group(1)]
        extra = match.group(2)
        minute = 30 if extra == "meia" else NUMBER_VALUES.get(extra or "", 0)
    else:
        period = PERIOD.search(plain)
        if period is None:
            return None
        return PERIOD_DEFAULT_HOUR[period.group(1)], 0, True
    period = PERIOD.search(plain)
    explicit = clock24 or period is not None or hour == 0 or hour > 12 or "meio dia" in plain
    if period and period.group(1) in {"tarde", "noite"} and hour < 12:
        hour += 12
    if hour > 23 or minute > 59:
        return None
    return hour, minute, explicit


def _next_month_day(today: dt.date, day: int) -> dt.date | None:
    year, month = today.year, today.month
    for _ in range(13):
        with contextlib.suppress(ValueError):
            candidate = dt.date(year, month, day)
            if candidate >= today:
                return candidate
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return None


def parse_when(text: str, now: dt.datetime) -> dt.datetime | None:
    """When a reminder is due, from ISO ("2026-10-20T10:00") or Portuguese ("amanhã às 10h",
    "daqui a 2 horas", "segunda às 9", "às 15h30", "dia 25 às 8", "hoje à noite").
    ``now`` must be timezone-aware; the result is in the same timezone. None if not understood."""
    raw = (text or "").strip()
    if not raw:
        return None
    with contextlib.suppress(ValueError):
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=now.tzinfo) if parsed.tzinfo is None else parsed.astimezone(now.tzinfo)

    plain = _normalized(raw)
    # "daqui a 2 horas", "em 20 minutos", "uma hora e meia" (sem "às": não é um horário).
    without_day = plain.replace("depois de amanha", "")
    marker = RELATIVE_MARKER.search(without_day)
    if marker or not (re.search(r"\bas\b", plain) or TIME_DIGITS.search(plain)):
        tail = without_day[marker.end() :] if marker else without_day
        tail = re.sub(r"([a-z])(\d)", r"\1 \2", re.sub(r"(\d)([a-z])", r"\1 \2", tail))
        seconds = _duration_seconds(tail.split())
        if seconds is not None:
            return now + dt.timedelta(seconds=seconds)

    today = now.date()
    day: dt.date | None = None
    if "depois de amanha" in plain:
        day = today + dt.timedelta(days=2)
    elif re.search(r"\bamanha\b", plain):
        day = today + dt.timedelta(days=1)
    elif re.search(r"\bhoje\b", plain):
        day = today
    elif match := DATE_DM.search(plain):
        day_n, month_n, year_s = int(match.group(1)), int(match.group(2)), match.group(3)
        year = int(year_s) + (2000 if year_s and len(year_s) == 2 else 0) if year_s else today.year
        try:
            day = dt.date(year, month_n, day_n)
        except ValueError:
            return None
        if day < today and not year_s:
            day = day.replace(year=year + 1)
    elif match := DAY_OF_MONTH.search(plain):
        day = _next_month_day(today, int(match.group(1)))
        if day is None:
            return None

    weekday = WEEKDAY.search(plain) if day is None else None
    clock = _clock_time(plain)
    if day is None and weekday is None and clock is None:
        return None
    hour, minute, explicit = clock if clock else (9, 0, True)

    if weekday is not None:
        ahead = (WEEKDAYS[weekday.group(1)] - today.weekday()) % 7
        day = today + dt.timedelta(days=ahead)
        if ahead == 0 and dt.datetime.combine(day, dt.time(hour, minute), now.tzinfo) <= now:
            day += dt.timedelta(days=7)
    if day is None:
        due = dt.datetime.combine(today, dt.time(hour, minute), now.tzinfo)
        # "Às 3" dito às 14h quer dizer 15h; dito às 20h, 3h da manhã de amanhã.
        if due <= now and not explicit and hour < 12:
            evening = due + dt.timedelta(hours=12)
            if evening > now:
                return evening
        return due if due > now else due + dt.timedelta(days=1)
    return dt.datetime.combine(day, dt.time(hour, minute), now.tzinfo)


def describe_when(due: dt.datetime, now: dt.datetime) -> str:
    """"hoje às 15:30", "amanhã às 10:00", "segunda-feira (26/10) às 09:00", "em 20/11/2027 às 08:00"."""
    clock = due.strftime("%H:%M")
    days = (due.date() - now.date()).days
    if days == 0:
        return f"hoje às {clock}"
    if days == 1:
        return f"amanhã às {clock}"
    if 1 < days <= 7:
        return f"{WEEKDAY_NAMES[due.weekday()]} ({due:%d/%m}) às {clock}"
    if due.year == now.year:
        return f"em {due:%d/%m} às {clock}"
    return f"em {due:%d/%m/%Y} às {clock}"


def in_quiet_hours(now: dt.datetime, window: tuple[int, int] | None) -> bool:
    if window is None:
        return False
    start, end = window
    minute = now.hour * 60 + now.minute
    return start <= minute < end if start < end else minute >= start or minute < end


def format_window(window: tuple[int, int] | None) -> str:
    if window is None:
        return "desligado"
    start, end = window
    return f"{start // 60:02d}:{start % 60:02d} às {end // 60:02d}:{end % 60:02d}"


# ───────────────────────── arquivo ─────────────────────────

def _path(path: Path | None) -> Path:
    return path or REMINDERS_FILE


def _empty_state() -> dict[str, Any]:
    return {"version": 1, "reminders": [], "muted": {}, "quiet_hours": None, "tasks_notice_day": None, "certs_check_day": None, "held": []}


def _valid_reminder(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    text = " ".join(str(item.get("text") or "").split())[:MAX_REMINDER_CHARS]
    try:
        due = dt.datetime.fromisoformat(str(item.get("due_at") or ""))
    except ValueError:
        return None
    if not text:
        return None
    if due.tzinfo is None:
        due = due.astimezone()
    return {
        "id": str(item.get("id") or secrets.token_hex(3))[:32],
        "text": text,
        "due_at": due.isoformat(timespec="seconds"),
        "created_at": str(item.get("created_at") or ""),
        "urgent": bool(item.get("urgent")),
    }


def _valid_held(item: Any) -> dict[str, Any] | None:
    """Um aviso que espera o fim do bloco de foco, como fica no arquivo."""
    if not isinstance(item, dict):
        return None
    notice = item.get("notice")
    if not isinstance(notice, dict) or notice.get("priority") not in PRIORITY_ORDER or notice.get("topic") not in TOPIC_LABELS:
        return None
    title, message, notice_id = str(notice.get("title") or "")[:120], str(notice.get("message") or "")[:1000], str(notice.get("id") or "")[:40]
    if not (title or message) or not notice_id:
        return None
    arrived = str(item.get("arrived_at") or "")
    with contextlib.suppress(ValueError):
        arrived = dt.datetime.fromisoformat(arrived).isoformat(timespec="seconds")
        return {
            "arrived_at": arrived,
            "notice": {"id": notice_id, "topic": notice["topic"], "priority": notice["priority"], "title": title, "message": message},
        }
    return None


def _parse(raw: Any) -> dict[str, Any] | None:
    """The state from its JSON shape (the old ``lembretes.json``), keeping only valid items."""
    state = _empty_state()
    if not isinstance(raw, dict):
        return None
    reminders = raw.get("reminders")
    if isinstance(reminders, list):
        state["reminders"] = [item for item in (_valid_reminder(r) for r in reminders) if item]
    muted = raw.get("muted")
    if isinstance(muted, dict):
        state["muted"] = {str(k): (str(v) if v else None) for k, v in muted.items() if k in TOPIC_LABELS}
    quiet = raw.get("quiet_hours")
    if quiet == "off" or (isinstance(quiet, str) and parse_clock_range(quiet)):
        state["quiet_hours"] = quiet
    notice_day = raw.get("tasks_notice_day")
    if isinstance(notice_day, str):
        with contextlib.suppress(ValueError):
            state["tasks_notice_day"] = dt.date.fromisoformat(notice_day).isoformat()
    certs_day = raw.get("certs_check_day")
    if isinstance(certs_day, str):
        with contextlib.suppress(ValueError):
            state["certs_check_day"] = dt.date.fromisoformat(certs_day).isoformat()
    held = raw.get("held")
    if isinstance(held, list):
        state["held"] = [item for item in (_valid_held(entry) for entry in held) if item][-MAX_HELD:]
    return state


# O agente (ferramentas de voz) e o servidor do HUD (monitores) gravam ao mesmo tempo: cada edição é
# uma transação de escrita no jarvis.db, então um nunca apaga o que o outro acabou de gravar.
SETTINGS_KEYS = ("muted", "quiet_hours", "tasks_notice_day", "certs_check_day")


def _read(conn: sqlite3.Connection) -> dict[str, Any]:
    raw: dict[str, Any] = {key: store.get_value(conn, f"proactive.{key}") for key in SETTINGS_KEYS}
    raw["reminders"] = [dict(row) for row in conn.execute("SELECT id, text, due_at, created_at, urgent FROM reminders ORDER BY due_at")]
    held = []
    for row in conn.execute("SELECT arrived_at, notice FROM held_notices ORDER BY seq"):
        with contextlib.suppress(ValueError):
            held.append({"arrived_at": row["arrived_at"], "notice": json.loads(row["notice"])})
    raw["held"] = held
    return _parse(raw) or _empty_state()


def _write(conn: sqlite3.Connection, state: dict[str, Any]) -> None:
    state["reminders"].sort(key=lambda item: item["due_at"])
    conn.execute("DELETE FROM reminders")
    conn.executemany(
        "INSERT INTO reminders (id, text, due_at, created_at, urgent) VALUES (?, ?, ?, ?, ?)",
        [(item["id"], item["text"], item["due_at"], item["created_at"], int(item["urgent"])) for item in state["reminders"]],
    )
    conn.execute("DELETE FROM held_notices")
    conn.executemany(
        "INSERT OR REPLACE INTO held_notices (notice_id, arrived_at, notice) VALUES (?, ?, ?)",
        [(entry["notice"]["id"], entry["arrived_at"], json.dumps(entry["notice"], ensure_ascii=False)) for entry in state["held"]],
    )
    for key in SETTINGS_KEYS:
        store.set_value(conn, f"proactive.{key}", state[key] or None)


def _import_json(conn: sqlite3.Connection, raw: Any) -> bool:
    """The old ``lembretes.json``: its reminders and queue join what is in the database, its choices win."""
    imported = _parse(raw)
    if imported is None:
        return False
    state = _read(conn)
    known = {item["id"] for item in state["reminders"]}
    state["reminders"] += [item for item in imported["reminders"] if item["id"] not in known]
    queued = {entry["notice"]["id"] for entry in state["held"]}
    state["held"] = [*state["held"], *(entry for entry in imported["held"] if entry["notice"]["id"] not in queued)][-MAX_HELD:]
    state["muted"] = {**state["muted"], **imported["muted"]}
    for key in ("quiet_hours", "tasks_notice_day", "certs_check_day"):
        if imported[key] is not None:
            state[key] = imported[key]
    _write(conn, state)
    return True


def _session(path: Path | None = None, *, write: bool = False) -> Any:
    return store.legacy_session(_path(path), _import_json, write=write)


@contextlib.contextmanager
def _editing(path: Path | None) -> Iterator[dict[str, Any]]:
    with _session(path, write=True) as conn:
        state = _read(conn)
        before = json.dumps(state, sort_keys=True)
        yield state
        if json.dumps(state, sort_keys=True) != before:
            _write(conn, state)


def load_state(path: Path | None = None) -> dict[str, Any]:
    with _session(path) as conn:
        return _read(conn)


def due_time(reminder: dict[str, Any]) -> dt.datetime:
    return dt.datetime.fromisoformat(reminder["due_at"])


class ReminderRefused(ValueError):
    """A reminder that cannot be stored (empty, in the past, list full...)."""


def add_reminder(
    text: str,
    due: dt.datetime,
    *,
    now: dt.datetime,
    urgent: bool = False,
    path: Path | None = None,
) -> dict[str, Any]:
    clean = " ".join(str(text).split()).strip(" .")
    if not clean:
        raise ReminderRefused("O lembrete está sem texto.")
    if len(clean) > MAX_REMINDER_CHARS:
        raise ReminderRefused(f"O lembrete é longo demais (máximo de {MAX_REMINDER_CHARS} caracteres): resuma.")
    if due <= now:
        raise ReminderRefused(f"esse horário ({due:%d/%m %H:%M}) já passou.")
    if due - now > dt.timedelta(days=MAX_AHEAD_DAYS):
        raise ReminderRefused("só marco lembretes para até um ano.")
    with _editing(path) as state:
        if len(state["reminders"]) >= MAX_REMINDERS:
            raise ReminderRefused(f"já há {MAX_REMINDERS} lembretes marcados. Cancele algum antes.")
        existing = {item["id"] for item in state["reminders"]}
        reminder_id = secrets.token_hex(3)
        while reminder_id in existing:
            reminder_id = secrets.token_hex(3)
        reminder = {
            "id": reminder_id,
            "text": clean,
            "due_at": due.isoformat(timespec="seconds"),
            "created_at": now.isoformat(timespec="seconds"),
            "urgent": urgent,
        }
        state["reminders"].append(reminder)
    return reminder


def remove_reminders(ids: list[str], path: Path | None = None) -> list[dict[str, Any]]:
    wanted = {str(item) for item in ids if item}
    with _editing(path) as state:
        removed = [item for item in state["reminders"] if item["id"] in wanted]
        state["reminders"] = [item for item in state["reminders"] if item["id"] not in wanted]
    return removed


def pop_due_reminders(now: dt.datetime, path: Path | None = None) -> list[dict[str, Any]]:
    """Reminders whose time has come; they leave the file (each one is announced once)."""
    with _editing(path) as state:
        due = [item for item in state["reminders"] if due_time(item) <= now]
        if due:
            state["reminders"] = [item for item in state["reminders"] if due_time(item) > now]
    return due


def set_muted(topics: list[str], until: dt.datetime | None, path: Path | None = None) -> None:
    with _editing(path) as state:
        for topic in topics:
            state["muted"][topic] = until.isoformat(timespec="seconds") if until else None


def unmute(topics: list[str], path: Path | None = None) -> list[str]:
    with _editing(path) as state:
        freed = [topic for topic in topics if topic in state["muted"]]
        for topic in freed:
            del state["muted"][topic]
    return freed


def muted_topics(state: dict[str, Any], now: dt.datetime) -> dict[str, dt.datetime | None]:
    """Topics muted right now -> until when (None = until the user lifts it)."""
    active: dict[str, dt.datetime | None] = {}
    for topic, until in state.get("muted", {}).items():
        if until is None:
            active[topic] = None
            continue
        with contextlib.suppress(ValueError):
            moment = dt.datetime.fromisoformat(until)
            if moment > now:
                active[topic] = moment
    return active


def set_quiet_hours(window: tuple[int, int] | None, path: Path | None = None) -> None:
    with _editing(path) as state:
        state["quiet_hours"] = "off" if window is None else format_window(window).replace(" às ", "-")


def quiet_window(state: dict[str, Any], default: tuple[int, int] | None) -> tuple[int, int] | None:
    """The user's spoken choice (stored in the file) beats JARVIS_QUIET_HOURS."""
    stored = state.get("quiet_hours")
    if stored == "off":
        return None
    if isinstance(stored, str):
        return parse_clock_range(stored) or default
    return default


# ───────────────────────── fila do foco (persistida) ─────────────────────────
# Os avisos que esperam o fim do bloco de foco ficam no ``lembretes.json`` (chave ``held``): um lembrete
# que venceu durante o foco já saiu da lista de lembretes, então se esta fila ficasse só na memória um
# reinício do Jarvis o perderia. Ela só esvazia quando os avisos são entregues.


def _held_entry(notice: "Notice", now: dt.datetime) -> dict[str, Any]:
    return {"arrived_at": now.isoformat(timespec="seconds"), "notice": notice.to_dict()}


def _push_held(state: dict[str, Any], notices: list["Notice"], now: dt.datetime) -> None:
    """Põe avisos no fim da fila (um aviso com o mesmo id não entra duas vezes; passando de MAX_HELD, os mais antigos caem)."""
    ids = {notice.id for notice in notices}
    kept = [entry for entry in state["held"] if entry["notice"]["id"] not in ids]
    state["held"] = [*kept, *(_held_entry(notice, now) for notice in notices)][-MAX_HELD:]


def hold_notice(notice: "Notice", now: dt.datetime, path: Path | None = None) -> None:
    with _editing(path) as state:
        _push_held(state, [notice], now)


def held_label(arrived_at: str, now: dt.datetime) -> str:
    """"14:02" se chegou hoje; "12/11 às 14:02" se foi antes (o Jarvis ficou desligado, por exemplo)."""
    try:
        arrived = dt.datetime.fromisoformat(arrived_at)
    except ValueError:
        return "?"
    if arrived.astimezone(now.tzinfo).date() == now.date():
        return arrived.astimezone(now.tzinfo).strftime("%H:%M")
    return arrived.astimezone(now.tzinfo).strftime("%d/%m às %H:%M")


def take_held(path: Path | None = None) -> list[dict[str, Any]]:
    """Tira a fila do arquivo e a devolve: o que sai daqui é entregue uma vez só."""
    with _editing(path) as state:
        items, state["held"] = state["held"], []
    return items


# ───────────────────────── avisos ─────────────────────────


@dataclass(slots=True)
class Notice:
    topic: str
    priority: Priority
    title: str
    message: str
    id: str = field(default_factory=lambda: secrets.token_hex(4))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "topic": self.topic,
            "priority": self.priority,
            "title": self.title,
            "message": self.message,
        }
