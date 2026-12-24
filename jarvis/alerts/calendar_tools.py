"""Google Agenda do Jarvis (AGD-27): ler, criar, alterar e apagar eventos por voz.

- Ler ("o que eu tenho hoje?", "e amanhã?", "qual minha próxima reunião?") não pede confirmação.
- Criar, alterar e apagar seguem o padrão do email e da instalação: a ferramenta prepara a
  mudança, mostra um código de 6 dígitos no HUD e só grava quando a ÚLTIMA fala do usuário
  for "confirmar agenda <código>".
- Datas em português ("sexta às 15h", "depois de amanhã às 9", "dia 25 às 14h30") no fuso
  America/Sao_Paulo.
- Login OAuth de app desktop, uma vez só: ``python calendar_tools.py --login`` abre o navegador
  e salva o token em ``google_token.json`` (fora do git).

Outras partes do Jarvis (rotinas, avisos proativos) podem chamar ``eventos_de_hoje()``,
``eventos_do_dia()``, ``proximo_evento()`` e ``resumo_do_dia()`` sem passar pela voz, e usar
``ReminderWatcher`` para saber quando avisar de uma reunião.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import logging
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from livekit.agents import RunContext, function_tool

from jarvis.alerts.calendar_api import (
    _call,
    _event_body,
    _load_credentials,
    _save_token,
    agenda_card,
    delete_event,
    eventos_de_hoje,
    eventos_do_dia,
    find_events,
    format_day,
    get_service,
    insert_event,
    is_connected,
    list_events,
    match_events,
    patch_event,
    proximo_evento,
    resumo_do_dia,
)
from jarvis.alerts.calendar_base import (
    CREDENTIALS_FILE,
    DEFAULT_DURATION_MIN,
    DEFAULT_REMINDER_MIN,
    MAX_DURATION_MIN,
    MAX_LIST_DAYS,
    MAX_TITLE,
    PENDING_CALENDAR_KEY,
    ROOT,
    SCOPES,
    TOKEN_FILE,
    TZ,
    CalendarError,
    CalendarNotConnected,
    Evento,
    _hhmm,
    _until,
    agora,
    day_label,
    event_from_api,
    parse_when,
)
from jarvis.core import secure_file
from jarvis.core.confirmation import (
    confirmation_phrase,
    new_code,
    normalize_code,
    session_state,
    spoken_digits,
    voice_refusal,
    wait_for_user_confirmation,
)
from jarvis.core.hud import show_card, tool_status

logger = logging.getLogger("jarvis-calendar")


async def _show_day(status: str, date: dt.date, now: dt.datetime, **extra: Any) -> None:
    """Re-read the day and show it on the HUD (after a change). Errors only skip the panel."""
    try:
        events = await asyncio.to_thread(eventos_do_dia, date)
    except CalendarError:
        events = []
    await show_card("calendar", agenda_card(status, date, events, now, **extra))


# ───────────────────────── ferramentas de voz ─────────────────────────


def _clean_title(title: str) -> str:
    return re.sub(r"\s+", " ", title).strip()[:MAX_TITLE]


def _pending_text(pending: dict[str, Any]) -> str:
    action = {"create": "Criar", "update": "Alterar", "delete": "Apagar"}[pending["action"]]
    return f"{action}: {pending['summary']}"


def _confirmation_lines(code: str) -> list[str]:
    return [
        f"Código de confirmação: {code} (fale dígito por dígito: {spoken_digits(code)}). "
        "O código também aparece no painel Agenda do HUD.",
        f"Para gravar, o usuário precisa dizer: {confirmation_phrase('calendar', code)}. "
        "'Pode marcar', 'sim' ou 'confirma' sem o código não bastam: nesse caso repita o código e a frase.",
    ]


def _describe_slot(start: dt.datetime | None, end: dt.datetime | None, all_day_date: dt.date | None, today: dt.date) -> str:
    if all_day_date is not None:
        return f"{day_label(all_day_date, today)}, dia inteiro"
    assert start is not None and end is not None
    return f"{day_label(start.date(), today)}, {_hhmm(start)}–{_hhmm(end)}"


def _store_pending(context: RunContext, pending: dict[str, Any]) -> str:
    code = new_code()
    session_state(context)[PENDING_CALENDAR_KEY] = {**pending, "code": code}
    return code


def _ask_which(events: list[Evento], today: dt.date) -> str:
    lines = [f"- {event.describe(today, with_day=True)}" for event in events[:6]]
    return (
        "Mais de um evento combina; pergunte ao usuário qual (pelo horário ou título):\n"
        + "\n".join(lines)
        + "\nNada foi alterado."
    )


def _pick_event(query: str, day: str | None, now: dt.datetime) -> tuple[Evento | None, str | None]:
    events = find_events(query, day, now)
    if not events:
        where = f" em {day}" if day else " de hoje até a próxima semana"
        return None, f"Não achei nenhum evento que combine com '{query}'{where}. Nada foi alterado."
    if len(events) > 1:
        return None, _ask_which(events, now.date())
    return events[0], None


@function_tool()
async def get_agenda(context: RunContext, day: str = "hoje", days: int = 1) -> str:
    """Read the user's Google Calendar for a day: "o que eu tenho hoje?", "e amanhã?", "e sexta?".

    Shows the day on the HUD Agenda panel. Reading never needs confirmation.

    Args:
        day: The day as the user said it, in Portuguese: "hoje", "amanhã", "sexta",
            "depois de amanhã", "dia 25", "25/10" or an ISO date.
        days: How many days to list starting at `day` (1 = only that day; "essa semana" = 7).
    """
    now = agora()
    when = parse_when(day, now)
    if when is None:
        return f"Não entendi o dia '{day}'. Peça de novo (ex.: hoje, amanhã, sexta, dia 25)."
    days = max(1, min(int(days or 1), MAX_LIST_DAYS))
    await tool_status("get_agenda", "running", day)
    try:
        events = await asyncio.to_thread(eventos_do_dia, when.date, dias=days)
    except CalendarError as exc:
        await tool_status("get_agenda", "error", str(exc)[:60])
        return str(exc)
    await show_card("calendar", agenda_card("agenda", when.date, events, now, days=days))
    await tool_status("get_agenda", "done", day)
    if days == 1:
        text = format_day(when.date, events, now)
    else:
        label = f"{day_label(when.date, now.date())} e os {days - 1} dias seguintes"
        listed = [f"- {event.describe(now.date(), with_day=True)}" for event in events]
        text = f"Agenda de {label}: " + (f"{len(events)} compromissos.\n" + "\n".join(listed) if events else "nada marcado.")
    return text + "\nResuma em voz (horário e título); a lista completa está no painel Agenda."


@function_tool()
async def next_meeting(context: RunContext) -> str:
    """Tell the user's next event with a time ("qual minha próxima reunião?", "o que vem agora?")."""
    now = agora()
    await tool_status("next_meeting", "running")
    try:
        event = await asyncio.to_thread(proximo_evento, now)
    except CalendarError as exc:
        await tool_status("next_meeting", "error", str(exc)[:60])
        return str(exc)
    await tool_status("next_meeting", "done")
    if event is None:
        return f"Nenhum evento com horário nos próximos {MAX_LIST_DAYS} dias."
    await _show_day("agenda", event.start.date(), now, highlight=event.id)
    lines = [f"Próximo: {event.describe(now.date(), with_day=True)} — começa {_until(event.start, now)}."]
    if event.meeting_link:
        lines.append(f"Tem link de videochamada ({event.meeting_link}); ofereça abrir, sem ler a URL.")
    return "\n".join(lines)


@function_tool()
async def prepare_calendar_event(
    context: RunContext,
    title: str,
    when: str,
    duration_minutes: int = DEFAULT_DURATION_MIN,
    all_day: bool = False,
    location: str | None = None,
) -> str:
    """Prepare a new Google Calendar event ("marca dentista sexta às 15h"). Does NOT save yet.

    It creates a 6-digit code. Tell the user the day, time and code digit by digit, and that to
    save they must say "confirmar agenda" + the code.

    Args:
        title: Event title, e.g. "Dentista".
        when: Day and time as the user said, in Portuguese: "sexta às 15h",
            "depois de amanhã às 9", "dia 25 às 14h30", or an ISO date-time.
        duration_minutes: Length in minutes (default 60).
        all_day: True for an all-day event (birthdays, trips); then `when` only needs the day.
        location: Optional place or meeting link.
    """
    now = agora()
    clean = _clean_title(title)
    if not clean:
        return "Falta o título do evento. Pergunte ao usuário o que marcar."
    parsed = parse_when(when, now)
    if parsed is None:
        return f"Não entendi a data '{when}'. Pergunte o dia e o horário (ex.: sexta às 15h)."
    start = end = None
    all_day_date = None
    if all_day:
        all_day_date = parsed.date
    else:
        start = parsed.start()
        if start is None:
            return (
                f"Entendi o dia ({day_label(parsed.date, now.date())}), mas não o horário. Pergunte que "
                "horas, ou se é o dia inteiro (all_day=true). Nada foi marcado."
            )
        if start < now and not parsed.explicit_date:
            start += dt.timedelta(days=1)  # "às 9" depois das 9 = amanhã
        if start < now - dt.timedelta(minutes=5):
            return f"{day_label(start.date(), now.date())} às {_hhmm(start)} já passou. Confirme a data com o usuário."
        minutes = max(5, min(int(duration_minutes or DEFAULT_DURATION_MIN), MAX_DURATION_MIN))
        end = start + dt.timedelta(minutes=minutes)

    slot = _describe_slot(start, end, all_day_date, now.date())
    place = (location or "").strip()[:200] or None
    try:
        conflicts = [] if all_day else await asyncio.to_thread(list_events, start, end)
    except CalendarError as exc:
        return str(exc)
    target = all_day_date or start.date()
    code = _store_pending(
        context,
        {
            "action": "create",
            "summary": f"{clean} — {slot}",
            "body": _event_body(clean, start, end, all_day_date, place),
            "date": target.isoformat(),
        },
    )
    conflicts = [event for event in conflicts if not event.all_day]
    await _show_day(
        "pending",
        target,
        now,
        action="create",
        code=code,
        pending={"title": clean, "when": slot, "location": place},
    )
    lines = [f"Evento preparado (ainda NÃO gravado): {clean} — {slot}" + (f", em {place}" if place else "") + "."]
    if conflicts:
        lines.append("Atenção, conflita com: " + "; ".join(event.describe(now.date()) for event in conflicts) + ".")
    lines.extend(_confirmation_lines(code))
    return "\n".join(lines)


@function_tool()
async def prepare_calendar_update(
    context: RunContext,
    event: str,
    day: str | None = None,
    new_when: str | None = None,
    new_title: str | None = None,
    new_duration_minutes: int | None = None,
) -> str:
    """Prepare moving/renaming an existing event ("passa o dentista para as 16h"). Does NOT save yet.

    Args:
        event: How the user referred to it: title words and/or its time ("dentista",
            "a reunião das 10").
        day: The event's current day if the user said it ("amanhã", "sexta"); omit otherwise.
        new_when: New day and/or time in Portuguese ("16h", "sexta às 9"); a time alone keeps the day.
        new_title: New title, if renaming.
        new_duration_minutes: New length in minutes; omitted keeps the current length.
    """
    now = agora()
    if not (new_when or new_title or new_duration_minutes):
        return "Diga o que mudar: horário, dia, título ou duração. Nada foi alterado."
    try:
        found, problem = await asyncio.to_thread(_pick_event, event, day, now)
    except CalendarError as exc:
        return str(exc)
    if found is None:
        return problem or "Nada foi alterado."

    title = _clean_title(new_title) if new_title else found.title
    duration = found.end - found.start
    if new_duration_minutes:
        duration = dt.timedelta(minutes=max(5, min(int(new_duration_minutes), MAX_DURATION_MIN)))
    start, all_day_date = found.start, found.start.date() if found.all_day else None
    if new_when:
        parsed = parse_when(new_when, now)
        if parsed is None:
            return f"Não entendi '{new_when}'. Pergunte o novo dia/horário. Nada foi alterado."
        date = parsed.date if parsed.explicit_date else found.start.date()
        if parsed.time is not None:
            start, all_day_date = dt.datetime.combine(date, parsed.time, tzinfo=TZ), None
            if found.all_day and not new_duration_minutes:
                duration = dt.timedelta(minutes=DEFAULT_DURATION_MIN)
        elif found.all_day:
            all_day_date = date
        else:
            start = dt.datetime.combine(date, found.start.timetz())
    end = None if all_day_date else start + duration
    slot = _describe_slot(None if all_day_date else start, end, all_day_date, now.date())
    body = _event_body(title, None if all_day_date else start, end, all_day_date, None)
    if found.all_day != (all_day_date is not None):
        # Trocar entre dia inteiro e horário: o patch precisa apagar o campo antigo.
        for key in ("start", "end"):
            body[key].update({"dateTime": None, "timeZone": None} if all_day_date else {"date": None})
    before = found.describe(now.date(), with_day=True)
    code = _store_pending(
        context,
        {
            "action": "update",
            "event_id": found.id,
            "summary": f"{before} → {title} — {slot}",
            "body": body,
            "date": (all_day_date or start.date()).isoformat(),
        },
    )
    await _show_day(
        "pending",
        all_day_date or start.date(),
        now,
        action="update",
        code=code,
        highlight=found.id,
        pending={"title": title, "when": slot, "before": before},
    )
    return "\n".join(
        [f"Alteração preparada (ainda NÃO gravada): de {before} para {title} — {slot}."] + _confirmation_lines(code)
    )


@function_tool()
async def prepare_calendar_delete(context: RunContext, event: str, day: str | None = None) -> str:
    """Prepare deleting/cancelling an event ("desmarca a reunião das 10"). Does NOT delete yet.

    Args:
        event: How the user referred to it: title words and/or its time ("dentista",
            "a reunião das 10").
        day: The event's day if the user said it ("amanhã", "sexta"); omit otherwise.
    """
    now = agora()
    try:
        found, problem = await asyncio.to_thread(_pick_event, event, day, now)
    except CalendarError as exc:
        return str(exc)
    if found is None:
        return problem or "Nada foi apagado."
    before = found.describe(now.date(), with_day=True)
    code = _store_pending(
        context,
        {"action": "delete", "event_id": found.id, "summary": before, "date": found.start.date().isoformat()},
    )
    await _show_day(
        "pending",
        found.start.date(),
        now,
        action="delete",
        code=code,
        highlight=found.id,
        pending={"title": found.title, "when": before},
    )
    return "\n".join([f"Exclusão preparada (ainda NÃO apagado): {before}."] + _confirmation_lines(code))


@function_tool()
async def confirm_calendar_change(context: RunContext, code: str) -> str:
    """Save the prepared calendar change, only after the user said "confirmar agenda <código>".

    Args:
        code: The 6-digit confirmation code the user said.
    """
    state = session_state(context)
    pending = state.get(PENDING_CALENDAR_KEY)
    if not pending:
        return "Não há nenhuma mudança de agenda pendente."
    expected = pending["code"]
    if normalize_code(code) != expected:
        logger.warning("Confirmação de agenda rejeitada por código inválido.")
        return "Código de confirmação inválido. Nada foi alterado na agenda."
    confirmed, _ = await wait_for_user_confirmation(context, "calendar", expected)
    if not confirmed:
        if refused := voice_refusal(context):
            return refused
        logger.warning("Confirmação de agenda rejeitada: a última fala não tinha a frase com o código.")
        return (
            "Bloqueado: a última fala do usuário não foi a confirmação com o código. "
            f"Repita o código ({spoken_digits(expected)}) e peça para ele dizer: "
            f"{confirmation_phrase('calendar', expected)}."
        )

    action = pending["action"]
    await tool_status("confirm_calendar_change", "running", pending["summary"][:60])
    try:
        if action == "create":
            saved = await asyncio.to_thread(insert_event, pending["body"])
        elif action == "update":
            saved = await asyncio.to_thread(patch_event, pending["event_id"], pending["body"])
        else:
            saved = None
            await asyncio.to_thread(delete_event, pending["event_id"])
    except CalendarError as exc:
        await tool_status("confirm_calendar_change", "error", str(exc)[:60])
        return f"Falhou, nada mudou na agenda: {exc}"
    state[PENDING_CALENDAR_KEY] = None
    status = {"create": "created", "update": "updated", "delete": "deleted"}[action]
    await _show_day(
        status,
        dt.date.fromisoformat(pending["date"]),
        agora(),
        action=action,
        highlight=saved.id if saved else None,
        message=_pending_text(pending),
    )
    await tool_status("confirm_calendar_change", "done", pending["summary"][:60])
    logger.info("Agenda: %s confirmado.", action)
    done = {"create": "Evento criado", "update": "Evento alterado", "delete": "Evento apagado"}[action]
    return f"{done} no Google Agenda: {pending['summary']}."


@function_tool()
async def cancel_calendar_change(context: RunContext) -> str:
    """Cancel the prepared (not yet confirmed) calendar change."""
    state = session_state(context)
    pending = state.get(PENDING_CALENDAR_KEY)
    if not pending:
        return "Não há nenhuma mudança de agenda pendente para cancelar."
    state[PENDING_CALENDAR_KEY] = None
    await show_card(
        "calendar",
        {
            "status": "cancelled",
            "label": "mudança cancelada",
            "date": pending["date"],
            "events": [],
            "action": pending["action"],
            "message": _pending_text(pending),
        },
    )
    return "Mudança na agenda cancelada; nada foi gravado."


def build_calendar_tools() -> list[Any]:
    return [
        get_agenda,
        next_meeting,
        prepare_calendar_event,
        prepare_calendar_update,
        prepare_calendar_delete,
        confirm_calendar_change,
        cancel_calendar_change,
    ]


# ───────────────────────── aviso antes das reuniões ─────────────────────────


@dataclass
class ReminderWatcher:
    """Decide which events deserve a "sua reunião começa em 10 minutos" (each one only once).

    ``check()`` busca na agenda e devolve os eventos que entraram na janela de aviso; o servidor
    do HUD usa isso para acordar o Jarvis, e outros módulos (avisos proativos) podem usar igual.
    """

    lead_minutes: int = DEFAULT_REMINDER_MIN
    fetch: Callable[[dt.datetime, dt.datetime], list[Evento]] = list_events
    announced: dict[tuple[str, str], dt.datetime] = field(default_factory=dict)

    def due(self, events: list[Evento], now: dt.datetime) -> list[Evento]:
        lead = dt.timedelta(minutes=self.lead_minutes)
        due = []
        for event in events:
            key = (event.id, event.start.isoformat())
            if event.all_day or key in self.announced:
                continue
            if event.start - lead <= now < event.start:
                self.announced[key] = event.start
                due.append(event)
        stale = now - dt.timedelta(days=1)
        self.announced = {key: start for key, start in self.announced.items() if start > stale}
        return due

    def check(self, now: dt.datetime | None = None) -> list[Evento]:
        now = (now or agora()).astimezone(TZ)
        events = self.fetch(now, now + dt.timedelta(minutes=self.lead_minutes + 2))
        return self.due(events, now)


def reminder_payload(event: Evento) -> dict[str, Any]:
    return {
        "id": event.id,
        "title": event.title,
        "start": event.start.isoformat(),
        "location": event.location,
        "link": event.meeting_link,
    }


def reminder_instruction(reminders: list[dict[str, Any]], now: dt.datetime | None = None) -> str:
    """What Jarvis is told to say when the HUD server hands over due reminders."""
    now = (now or agora()).astimezone(TZ)
    parts = []
    for item in reminders:
        start = dt.datetime.fromisoformat(item["start"]).astimezone(TZ)
        text = f"'{item['title']}' às {_hhmm(start)} (começa {_until(start, now)})"
        if item.get("link"):
            text += " — tem link de videochamada; ofereça abrir (open_website), sem ler a URL"
        parts.append(text)
    return (
        "Aviso da agenda (não foi o usuário que pediu): avise agora, numa frase curta e elegante, "
        "sobre " + "; ".join(parts) + ". Não chame ferramentas para isso."
    )


async def run_reminder_loop(
    settings_fn: Callable[[], Any],
    on_due: Callable[[list[Evento]], Awaitable[None] | None],
    *,
    interval: float = 60.0,
    clock: Callable[[], dt.datetime] = agora,
    watcher: ReminderWatcher | None = None,
) -> None:
    """Every minute, hand events about to start to ``on_due``. Runs until cancelled.

    Re-reads the settings each round: JARVIS_ENABLE_CALENDAR=false, lead time 0 or no login
    just skip the round.
    """
    watcher = watcher or ReminderWatcher()
    while True:
        try:
            settings = settings_fn()
            enabled = settings.calendar_enabled and settings.calendar_reminder_minutes > 0 and is_connected()
            if enabled:
                watcher.lead_minutes = settings.calendar_reminder_minutes
                due = await asyncio.to_thread(watcher.check, clock())
                if due:
                    result = on_due(due)
                    if asyncio.iscoroutine(result):
                        await result
        except asyncio.CancelledError:
            raise
        except CalendarError as exc:
            logger.info("Aviso de reuniões pausado: %s", exc)
        except Exception:
            logger.warning("Falha ao checar a agenda para avisos.", exc_info=True)
        await asyncio.sleep(interval)


def start_reminder_relay(session: Any, hud_url: str, *, interval: float = 15.0) -> asyncio.Task[None]:
    """Agent side: pick up reminders the HUD server queued and have Jarvis speak them."""
    import requests

    def claim() -> list[dict[str, Any]]:
        response = requests.post(f"{hud_url}/api/calendar/reminders/claim", timeout=5)
        response.raise_for_status()
        return response.json().get("reminders") or []

    async def relay() -> None:
        while True:
            try:
                reminders = await asyncio.to_thread(claim)
                if reminders:
                    session.generate_reply(instructions=reminder_instruction(reminders))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Não consegui buscar avisos da agenda no servidor do HUD.", exc_info=True)
            await asyncio.sleep(interval)

    task = asyncio.create_task(relay())
    try:
        session.on("close", lambda *_: task.cancel())
    except Exception:
        pass
    return task


# ───────────────────────── login pela linha de comando ─────────────────────────

SETUP_STEPS = """\
Falta o arquivo google_credentials.json nesta pasta. Para criá-lo (uma vez só):
  1. https://console.cloud.google.com/ → crie um projeto (ex.: Jarvis).
  2. APIs e serviços → Biblioteca → "Google Calendar API" → Ativar.
  3. Tela de consentimento OAuth → Externo → preencha nome e email → em "Usuários de teste"
     adicione o seu Gmail.
  4. Credenciais → Criar credenciais → ID do cliente OAuth → tipo "App para computador".
  5. Baixe o JSON e salve como google_credentials.json ao lado do jarvis.py.
Depois rode de novo: python calendar_tools.py --login"""


def login() -> int:
    if not CREDENTIALS_FILE.exists():
        print(SETUP_STEPS)
        return 1
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
    print("Abrindo o navegador para você autorizar o Jarvis no Google Agenda...")
    credentials = flow.run_local_server(port=0, open_browser=True, prompt="consent")
    _save_token(credentials)
    print(f"Pronto! Token salvo em {TOKEN_FILE.name} (fica só neste computador, fora do git).")
    return print_today()


def logout() -> int:
    if TOKEN_FILE.exists():
        secure_file.delete(TOKEN_FILE)
        print("Token apagado: o Jarvis não acessa mais o Google Agenda deste computador.")
    else:
        print("Nenhum token salvo.")
    print("Para revogar no Google também: https://myaccount.google.com/permissions")
    return 0


def print_today() -> int:
    try:
        print(format_day(agora().date(), eventos_de_hoje(), agora()))
    except CalendarError as exc:
        print(f"Erro: {exc}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Google Agenda do Jarvis (AGD-27).")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--login", action="store_true", help="autoriza o Jarvis no navegador e salva o token")
    group.add_argument("--logout", action="store_true", help="apaga o token salvo")
    group.add_argument("--hoje", action="store_true", help="mostra a agenda de hoje (teste da conexão)")
    args = parser.parse_args(argv)
    if args.login:
        return login()
    if args.logout:
        return logout()
    return print_today()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    sys.exit(main())
