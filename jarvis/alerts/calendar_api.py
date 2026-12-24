"""Google Agenda (AGD-27): login e token, chamadas à API (listar, criar, alterar, apagar), busca de eventos pelo nome e o painel da agenda."""

from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any

from jarvis.alerts.calendar_base import (
    CALENDAR_ID,
    LOGIN_HINT,
    MATCH_STOPWORDS,
    MAX_LIST_DAYS,
    SCOPES,
    SEARCH_DAYS,
    TOKEN_FILE,
    TZ,
    TZ_NAME,
    CalendarError,
    CalendarNotConnected,
    Evento,
    _parse_time,
    _plain,
    _spoken_numbers,
    agora,
    day_label,
    event_from_api,
    parse_when,
)
from jarvis.core import secure_file

logger = logging.getLogger("jarvis-calendar")

# ───────────────────────── Google Calendar API ─────────────────────────

_SERVICE: Any | None = None


def is_connected() -> bool:
    """O login já foi feito (existe token salvo)."""
    return TOKEN_FILE.exists()


def _save_token(credentials: Any) -> None:
    """Criptografado com o DPAPI no Windows; fora dele, cofre do sistema ou arquivo 0600 (secure_file.py)."""
    secure_file.write_bytes(TOKEN_FILE, credentials.to_json().encode("utf-8"))


def _load_credentials() -> Any:
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not TOKEN_FILE.exists():
        raise CalendarNotConnected(f"O Google Agenda ainda não foi conectado. {LOGIN_HINT}")
    try:
        # Um token antigo, em texto puro, é lido e regravado criptografado.
        credentials = Credentials.from_authorized_user_info(secure_file.read_json(TOKEN_FILE), SCOPES)
    except (ValueError, OSError, secure_file.SecretError) as exc:
        raise CalendarNotConnected(f"O token do Google Agenda está inválido. {LOGIN_HINT}") from exc
    if credentials.valid:
        return credentials
    if credentials.expired and credentials.refresh_token:
        try:
            credentials.refresh(Request())
        except RefreshError as exc:
            raise CalendarNotConnected(f"O acesso ao Google Agenda expirou ou foi revogado. {LOGIN_HINT}") from exc
        _save_token(credentials)
        return credentials
    raise CalendarNotConnected(f"O acesso ao Google Agenda expirou. {LOGIN_HINT}")


def get_service() -> Any:
    """Cliente da API (criado uma vez). Os testes trocam esta função por um falso."""
    global _SERVICE
    if _SERVICE is None:
        from googleapiclient.discovery import build

        _SERVICE = build("calendar", "v3", credentials=_load_credentials(), cache_discovery=False)
    return _SERVICE


def _call(request: Any) -> Any:
    """Run one API request, translating Google errors into CalendarError."""
    global _SERVICE
    try:
        return request.execute()
    except CalendarError:
        raise
    except Exception as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        if status in (401, 403):
            _SERVICE = None
            raise CalendarNotConnected(f"O Google recusou o acesso à agenda ({status}). {LOGIN_HINT}") from exc
        if status == 404:
            raise CalendarError("Esse evento não existe mais na agenda.") from exc
        if exc.__class__.__name__ == "RefreshError":
            _SERVICE = None
            raise CalendarNotConnected(f"O acesso ao Google Agenda expirou ou foi revogado. {LOGIN_HINT}") from exc
        logger.warning("Falha na API do Google Agenda.", exc_info=True)
        raise CalendarError("Não consegui falar com o Google Agenda agora (sem internet?).") from exc


def list_events(start: dt.datetime, end: dt.datetime) -> list[Evento]:
    """Eventos que acontecem entre start e end, em ordem de início."""
    response = _call(
        get_service()
        .events()
        .list(
            calendarId=CALENDAR_ID,
            timeMin=start.astimezone(TZ).isoformat(),
            timeMax=end.astimezone(TZ).isoformat(),
            singleEvents=True,
            orderBy="startTime",
            maxResults=100,
            timeZone=TZ_NAME,
        )
    )
    events = [event for event in map(event_from_api, response.get("items") or []) if event is not None]
    return sorted(events, key=lambda event: (not event.all_day, event.start))


def _day_bounds(date: dt.date, days: int = 1) -> tuple[dt.datetime, dt.datetime]:
    start = dt.datetime.combine(date, dt.time(), tzinfo=TZ)
    return start, dt.datetime.combine(date + dt.timedelta(days=days), dt.time(), tzinfo=TZ)


def _event_body(title: str, start: dt.datetime | None, end: dt.datetime | None, all_day_date: dt.date | None, location: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {"summary": title}
    if location:
        body["location"] = location
    if all_day_date is not None:
        body["start"] = {"date": all_day_date.isoformat()}
        body["end"] = {"date": (all_day_date + dt.timedelta(days=1)).isoformat()}
    else:
        assert start is not None and end is not None
        body["start"] = {"dateTime": start.isoformat(), "timeZone": TZ_NAME}
        body["end"] = {"dateTime": end.isoformat(), "timeZone": TZ_NAME}
    return body


def insert_event(body: dict[str, Any]) -> Evento | None:
    created = _call(get_service().events().insert(calendarId=CALENDAR_ID, body=body))
    return event_from_api(created)


def patch_event(event_id: str, body: dict[str, Any]) -> Evento | None:
    updated = _call(get_service().events().patch(calendarId=CALENDAR_ID, eventId=event_id, body=body))
    return event_from_api(updated)


def delete_event(event_id: str) -> None:
    _call(get_service().events().delete(calendarId=CALENDAR_ID, eventId=event_id))


# ───────────────────────── API pública (rotinas, avisos) ─────────────────────────


def eventos_do_dia(dia: dt.date, *, dias: int = 1) -> list[Evento]:
    """Eventos de um dia (ou de ``dias`` dias a partir dele). Levanta CalendarError."""
    return list_events(*_day_bounds(dia, dias))


def eventos_de_hoje(now: dt.datetime | None = None) -> list[Evento]:
    """Eventos de hoje no fuso de São Paulo. Levanta CalendarError (ex.: login não feito)."""
    return eventos_do_dia((now or agora()).astimezone(TZ).date())


def proximo_evento(now: dt.datetime | None = None, *, dias: int = MAX_LIST_DAYS) -> Evento | None:
    """O próximo evento com horário que ainda não começou (ignora os de dia inteiro)."""
    now = (now or agora()).astimezone(TZ)
    for event in sorted(list_events(now, now + dt.timedelta(days=dias)), key=lambda event: event.start):
        if not event.all_day and event.start >= now:
            return event
    return None


def resumo_do_dia(dia: dt.date | None = None, now: dt.datetime | None = None) -> str:
    """Uma frase com a agenda do dia, pronta para o "bom dia" das rotinas. Nunca levanta erro."""
    now = (now or agora()).astimezone(TZ)
    dia = dia or now.date()
    try:
        events = eventos_do_dia(dia)
    except CalendarError as exc:
        return str(exc)
    return format_day(dia, events, now)


def format_day(date: dt.date, events: list[Evento], now: dt.datetime) -> str:
    label = day_label(date, now.date())
    if not events:
        return f"Agenda de {label}: nada marcado."
    count = len(events)
    lines = [f"Agenda de {label}: {count} {'compromisso' if count == 1 else 'compromissos'}."]
    lines.extend(f"- {event.describe(now.date())}" for event in events)
    return "\n".join(lines)


# ───────────────────────── achar um evento falado ─────────────────────────


def _words(text: str) -> list[str]:
    return [word for word in re.findall(r"[a-z0-9]+", _plain(text)) if word not in MATCH_STOPWORDS and not word.isdigit()]


def _same_word(a: str, b: str) -> bool:
    return a == b or (min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a)))


def match_events(query: str, events: list[Evento], now: dt.datetime) -> list[Evento]:
    """Events that "a reunião das 10", "dentista" or "daily de sexta" point to (best first).

    A time in the query must match the start; title words then pick among them. Without a time,
    at least one word of the title has to match.
    """
    plain = _spoken_numbers(_plain(query))
    time, rest = _parse_time(plain)
    if time is None:
        bare = re.search(r"\b(?:das|da|de)\s+(\d{1,2})\b", plain)
        if bare and int(bare.group(1)) <= 23:
            hour = int(bare.group(1))
            time = dt.time(hour + 12 if 1 <= hour <= 6 else hour, 0)
            rest = plain[: bare.start()] + plain[bare.end() :]
    words = _words(rest)

    def time_ok(event: Evento) -> bool:
        if time is None:
            return True
        if event.all_day:
            return False
        return (event.start.hour, event.start.minute) == (time.hour, time.minute)

    def score(event: Evento) -> int:
        title = _words(event.title)
        return sum(1 for word in words if any(_same_word(word, other) for other in title))

    candidates = [event for event in events if time_ok(event)]
    scored = [(score(event), event) for event in candidates]
    if time is None:
        scored = [(points, event) for points, event in scored if points > 0]
    if not scored:
        return []
    best = max(points for points, _ in scored)
    found = [event for points, event in scored if points == best]
    # Sem dia citado, fica o primeiro dia com algo que combina.
    first_day = min(event.start.date() for event in found)
    return sorted((event for event in found if event.start.date() == first_day), key=lambda event: event.start)


def find_events(query: str, day: str | None, now: dt.datetime) -> list[Evento]:
    when = parse_when(day, now) if day else None
    if when is None:
        in_query = parse_when(query, now)
        when = in_query if in_query is not None and in_query.explicit_date else None
    if when is not None:
        events = eventos_do_dia(when.date)
    else:
        start, _ = _day_bounds(now.date())
        events = [event for event in list_events(start, start + dt.timedelta(days=SEARCH_DAYS)) if event.end > now]
    return match_events(query, events, now)


# ───────────────────────── HUD ─────────────────────────


def agenda_card(
    status: str,
    date: dt.date,
    events: list[Evento],
    now: dt.datetime,
    *,
    days: int = 1,
    **extra: Any,
) -> dict[str, Any]:
    label = day_label(date, now.date())
    if days > 1:
        end = date + dt.timedelta(days=days - 1)
        label = f"{label} até {day_label(end, now.date())}"
    return {"status": status, "label": label, "date": date.isoformat(), "events": [e.to_card() for e in events], **extra}
