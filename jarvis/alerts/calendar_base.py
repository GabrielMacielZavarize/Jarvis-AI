"""Google Agenda (AGD-27): constantes, datas e horas faladas em português e o evento (Evento) lido da API."""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from jarvis.core.data_dir import config_file, data_file
from jarvis.paths import REPO_DIR

ROOT = REPO_DIR

# Baixado do Google Cloud (ID do cliente OAuth do tipo "App para computador").
CREDENTIALS_FILE = config_file("google_credentials.json")

# Criado pelo --login; renova sozinho. Apague (ou --logout) para desconectar.
TOKEN_FILE = data_file("google_token.json")

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]

CALENDAR_ID = "primary"

TZ_NAME = "America/Sao_Paulo"

TZ = ZoneInfo(TZ_NAME)

PENDING_CALENDAR_KEY = "pending_calendar"

DEFAULT_DURATION_MIN = 60

MAX_DURATION_MIN = 24 * 60

MAX_LIST_DAYS = 14

# Sem dia citado, "desmarca a reunião das 10" procura de hoje até uma semana à frente.
SEARCH_DAYS = 8

MAX_TITLE = 120

DEFAULT_REMINDER_MIN = 10

LOGIN_HINT = "Rode uma vez no computador: python calendar_tools.py --login"

WEEKDAY_NAMES = ("segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo")

MONTH_NAMES = (
    "janeiro",
    "fevereiro",
    "março",
    "abril",
    "maio",
    "junho",
    "julho",
    "agosto",
    "setembro",
    "outubro",
    "novembro",
    "dezembro",
)

WEEKDAYS = {"segunda": 0, "terca": 1, "quarta": 2, "quinta": 3, "sexta": 4, "sabado": 5, "domingo": 6}

MONTHS = {_plain_name: index for index, _plain_name in enumerate(
    ("janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro", "novembro", "dezembro"),
    start=1,
)}

# Números falados que aparecem em horários ("às nove e meia", "vinte e uma horas").
NUMBER_WORDS = {
    "vinte e tres": 23,
    "vinte e duas": 22,
    "vinte e dois": 22,
    "vinte e uma": 21,
    "vinte e um": 21,
    "quarenta e cinco": 45,
    "cinquenta": 50,
    "quarenta": 40,
    "trinta": 30,
    "vinte": 20,
    "dezenove": 19,
    "dezoito": 18,
    "dezessete": 17,
    "dezesseis": 16,
    "quinze": 15,
    "quatorze": 14,
    "catorze": 14,
    "treze": 13,
    "doze": 12,
    "onze": 11,
    "dez": 10,
    "nove": 9,
    "oito": 8,
    "sete": 7,
    "seis": 6,
    "cinco": 5,
    "quatro": 4,
    "tres": 3,
    "duas": 2,
    "dois": 2,
    "uma": 1,
    "um": 1,
}

_NUMBER_WORDS_RE = re.compile(r"\b(" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + r")\b")

# Palavras que não ajudam a achar um evento pelo título ("a reunião das 10 de amanhã").
MATCH_STOPWORDS = {
    "a", "o", "as", "os", "de", "da", "do", "das", "dos", "e", "em", "no", "na", "nos", "nas", "um", "uma",
    "com", "pra", "para", "meu", "minha", "meus", "minhas", "hoje", "amanha", "depois", "evento", "compromisso",
    "horas", "hora", "h", "manha", "tarde", "noite", "dia", "que", "vem", "proxima", "proximo", "essa", "esse",
}


class CalendarError(RuntimeError):
    """Falha que o Jarvis explica ao usuário como está."""


class CalendarNotConnected(CalendarError):
    pass


# ───────────────────────── datas em português ─────────────────────────


def agora() -> dt.datetime:
    return dt.datetime.now(TZ)


def _plain(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    cleaned = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
    return re.sub(r"\s+", " ", cleaned.replace("-", " ").replace(",", " ")).strip()


@dataclass(frozen=True, slots=True)
class When:
    """O que o usuário disse: um dia, talvez um horário, e se o dia foi dito ou suposto (hoje)."""

    date: dt.date
    time: dt.time | None = None
    explicit_date: bool = False

    def start(self) -> dt.datetime | None:
        if self.time is None:
            return None
        return dt.datetime.combine(self.date, self.time, tzinfo=TZ)


def _from_iso(text: str) -> When | None:
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        try:
            return When(dt.date.fromisoformat(text), None, True)
        except ValueError:
            return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(TZ)
    if "T" not in text and " " not in text:
        return When(moment.date(), None, True)
    return When(moment.date(), moment.time().replace(second=0, microsecond=0, tzinfo=None), True)


def _spoken_numbers(text: str) -> str:
    text = re.sub(r"\bmeio dia\b", "12h", text)
    text = re.sub(r"\bmeia noite\b", "0h", text)
    return _NUMBER_WORDS_RE.sub(lambda match: str(NUMBER_WORDS[match.group(1)]), text)


_TIME_PATTERNS = (
    # 15h, 15h30, 15:30, 15 horas, 15 horas e 30, 15h e meia
    re.compile(r"\b(\d{1,2})\s*(?:h|:|horas?)\s*(?:e\s+)?(\d{2}|meia)?\b(?!\s*(?:dias?|minutos?)\b)"),
    # às 9, às 9 e meia, às 9 e 15
    re.compile(r"\bas\s+(\d{1,2})(?:\s+e\s+(\d{2}|meia))?\b(?!\s*/)"),
    # 9 da manhã, 3 da tarde
    re.compile(r"\b(\d{1,2})(?:\s+e\s+(\d{2}|meia))?(?=\s+da\s+(?:manha|tarde|noite|madrugada)\b)"),
)


def _parse_time(text: str) -> tuple[dt.time | None, str]:
    """Hour said in the text and the text without it."""
    for pattern in _TIME_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        hour = int(match.group(1))
        raw_minute = match.group(2)
        minute = 30 if raw_minute == "meia" else int(raw_minute or 0)
        if hour > 23 or minute > 59:
            continue
        rest = text[: match.start()] + " " + text[match.end() :]
        if re.search(r"\b(tarde|noite)\b", text) and 1 <= hour < 12:
            hour += 12
        elif not re.search(r"\b(manha|madrugada)\b", text) and 1 <= hour <= 6 and ":" not in match.group(0):
            # "às 3" num compromisso é quase sempre 15h; "às 3 da manhã" e "03:00" ficam como estão.
            hour += 12
        return dt.time(hour, minute), rest
    return None, text


def _next_weekday(today: dt.date, weekday: int, *, strictly_after: bool) -> dt.date:
    ahead = (weekday - today.weekday()) % 7
    if ahead == 0 and strictly_after:
        ahead = 7
    return today + dt.timedelta(days=ahead)


def _month_day(today: dt.date, day: int, month: int | None, year: int | None) -> dt.date | None:
    if year is not None and year < 100:
        year += 2000
    candidates = []
    if month is not None:
        years = [year] if year is not None else [today.year, today.year + 1]
        candidates = [(y, month) for y in years]
    else:
        candidates = [(today.year, today.month)]
        next_month = today.replace(day=1) + dt.timedelta(days=32)
        candidates.append((next_month.year, next_month.month))
    for cand_year, cand_month in candidates:
        try:
            date = dt.date(cand_year, cand_month, day)
        except ValueError:
            continue
        if year is not None or date >= today:
            return date
    return None


def _parse_date(text: str, today: dt.date) -> dt.date | None:
    if re.search(r"\bdepois de amanha\b", text):
        return today + dt.timedelta(days=2)
    if re.search(r"\bamanha\b", text):
        return today + dt.timedelta(days=1)
    if re.search(r"\bhoje\b", text):
        return today
    if re.search(r"\banteontem\b", text):
        return today - dt.timedelta(days=2)
    if re.search(r"\bontem\b", text):
        return today - dt.timedelta(days=1)
    match = re.search(r"\bdaqui a (\d{1,2}) dias?\b", text)
    if match:
        return today + dt.timedelta(days=int(match.group(1)))
    match = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", text)
    if match:
        day, month = int(match.group(1)), int(match.group(2))
        year = int(match.group(3)) if match.group(3) else None
        if 1 <= month <= 12:
            return _month_day(today, day, month, year)
    match = re.search(r"\bdia\s+(\d{1,2}|primeiro)(?:\s+de\s+([a-z]+))?(?:\s+de\s+(\d{4}))?\b", text)
    if not match or (match.group(2) and match.group(2) not in MONTHS):
        match = re.search(r"\b(\d{1,2}|primeiro)\s+de\s+([a-z]+)(?:\s+de\s+(\d{4}))?\b", text)
        match = match if match and match.group(2) in MONTHS else None
    if match:
        day = 1 if match.group(1) == "primeiro" else int(match.group(1))
        month = MONTHS.get(match.group(2) or "")
        year = int(match.group(3)) if match.group(3) else None
        return _month_day(today, day, month, year)
    next_week = bool(re.search(r"\b(semana que vem|proxima semana|semana seguinte)\b", text))
    for name, weekday in WEEKDAYS.items():
        if re.search(rf"\b{name}\b", text):
            if next_week:
                monday = today - dt.timedelta(days=today.weekday()) + dt.timedelta(days=7)
                return monday + dt.timedelta(days=weekday)
            later = bool(re.search(r"\b(proxim[ao]|que vem|seguinte)\b", text))
            return _next_weekday(today, weekday, strictly_after=later)
    if next_week:
        return today + dt.timedelta(days=7)
    return None


def parse_when(text: str | None, now: dt.datetime | None = None) -> When | None:
    """Turn "sexta às 15h", "depois de amanhã às 9", "dia 25" or an ISO date into a When.

    Returns None when neither a day nor a time was understood.
    """
    if not text or not text.strip():
        return None
    now = (now or agora()).astimezone(TZ)
    iso = _from_iso(text.strip())
    if iso is not None:
        return iso

    plain = _spoken_numbers(_plain(text))
    match = re.search(r"\bdaqui a (\d{1,3}) (minutos?|horas?)\b", plain)
    if match:
        amount = int(match.group(1))
        delta = dt.timedelta(minutes=amount) if match.group(2).startswith("minuto") else dt.timedelta(hours=amount)
        moment = now + delta
        return When(moment.date(), moment.time().replace(second=0, microsecond=0, tzinfo=None), True)

    time, rest = _parse_time(plain)
    date = _parse_date(rest, now.date())
    if date is None and time is None:
        return None
    return When(date or now.date(), time, date is not None)


def day_label(date: dt.date, today: dt.date | None = None) -> str:
    """"hoje", "amanhã" ou "sexta, 23 de outubro"."""
    today = today or agora().date()
    full = f"{WEEKDAY_NAMES[date.weekday()]}, {date.day} de {MONTH_NAMES[date.month - 1]}"
    if date == today:
        return f"hoje ({full})"
    if date == today + dt.timedelta(days=1):
        return f"amanhã ({full})"
    if date == today - dt.timedelta(days=1):
        return f"ontem ({full})"
    return full


def _hhmm(moment: dt.datetime) -> str:
    return f"{moment:%H:%M}"


def _until(start: dt.datetime, now: dt.datetime) -> str:
    minutes = round((start - now).total_seconds() / 60)
    if minutes <= 0:
        return "agora"
    if minutes < 60:
        return f"em {minutes} {'minuto' if minutes == 1 else 'minutos'}"
    hours, rest = divmod(minutes, 60)
    if hours >= 24:
        days = round(hours / 24)
        return f"em {days} {'dia' if days == 1 else 'dias'}"
    text = f"em {hours} {'hora' if hours == 1 else 'horas'}"
    return f"{text} e {rest} min" if rest else text


# ───────────────────────── eventos ─────────────────────────


@dataclass(frozen=True, slots=True)
class Evento:
    id: str
    title: str
    start: dt.datetime
    end: dt.datetime
    all_day: bool = False
    location: str | None = None
    # Link da videochamada (Meet, Zoom no local...) ou None.
    meeting_link: str | None = None
    html_link: str | None = None

    def describe(self, today: dt.date | None = None, *, with_day: bool = False) -> str:
        prefix = f"{day_label(self.start.date(), today)}, " if with_day else ""
        if self.all_day:
            when = "dia inteiro"
        else:
            when = f"{_hhmm(self.start)}–{_hhmm(self.end)}"
        extra = f" ({self.location})" if self.location else ""
        return f"{prefix}{when} · {self.title}{extra}"

    def to_card(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "all_day": self.all_day,
            "location": self.location,
            "link": self.meeting_link,
        }


def _parse_moment(raw: dict[str, Any]) -> tuple[dt.datetime, bool]:
    if raw.get("dateTime"):
        return dt.datetime.fromisoformat(raw["dateTime"].replace("Z", "+00:00")).astimezone(TZ), False
    date = dt.date.fromisoformat(raw["date"])
    return dt.datetime.combine(date, dt.time(), tzinfo=TZ), True


def _meeting_link(item: dict[str, Any]) -> str | None:
    if item.get("hangoutLink"):
        return item["hangoutLink"]
    for entry in (item.get("conferenceData") or {}).get("entryPoints") or []:
        if entry.get("entryPointType") == "video" and entry.get("uri"):
            return entry["uri"]
    location = item.get("location") or ""
    match = re.search(r"https?://\S+", location)
    return match.group(0) if match else None


def event_from_api(item: dict[str, Any]) -> Evento | None:
    """Google Calendar event -> Evento. Cancelled events and invitations declined are dropped."""
    if item.get("status") == "cancelled" or "start" not in item:
        return None
    for attendee in item.get("attendees") or []:
        if attendee.get("self") and attendee.get("responseStatus") == "declined":
            return None
    start, all_day = _parse_moment(item["start"])
    end, _ = _parse_moment(item.get("end") or item["start"])
    return Evento(
        id=item.get("id", ""),
        title=(item.get("summary") or "(sem título)").strip(),
        start=start,
        end=end,
        all_day=all_day,
        location=(item.get("location") or "").strip() or None,
        meeting_link=_meeting_link(item),
        html_link=item.get("htmlLink"),
    )
