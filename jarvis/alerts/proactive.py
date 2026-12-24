"""Avisos proativos do Jarvis (PRO-28): ele fala sozinho, na hora certa.

- Lembretes com hora ("me lembra amanhã às 10h de ligar pro contador", "daqui a 2 horas me
  lembra de tirar a roupa da máquina"), guardados em ``lembretes.json`` (fora do git) e
  sobrevivendo a reinícios.
- Monitores em segundo plano no servidor do HUD: bateria baixa ou carregador desconectado,
  CPU/RAM alta por muito tempo (citando o processo culpado), download concluído na pasta
  Downloads, disco quase cheio e, uma vez por manhã, as tarefas atrasadas e as de hoje (TAR-43).

Quem vigia é o servidor do HUD (``server.py``), que fica de pé o tempo todo; o worker do agente só
existe enquanto o link está aberto. Cada aviso tem uma prioridade e vai por um caminho (``route``):

- link aberto → o agente pergunta ao servidor a cada poucos segundos (``/api/proactive/next``) e
  fala o aviso;
- link fechado e prioridade alta → o servidor abre o link pela mesma via da palavra de ativação
  (``wake_hub``) e o aviso é falado assim que o agente entra;
- o resto → só um aviso no HUD (cartão + registro de atividade).

No horário de silêncio (``JARVIS_QUIET_HOURS``, padrão 23:00-07:00) só o crítico fala, e
"para de me avisar sobre bateria" silencia um assunto (ele ainda aparece no HUD, sem voz).

Durante um bloco de foco (FOC-47, ``focus.py``) os avisos que não são críticos esperam o fim do
bloco: ficam na memória do motor e saem juntos, pelo caminho de sempre, quando o bloco acaba. A troca
de bloco do próprio foco (assunto ``focus``) passa por aqui como qualquer aviso.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Literal

import requests
from fastapi import APIRouter, HTTPException, Request
from livekit.agents import RunContext, function_tool

from jarvis.alerts.monitors import (
    Battery,
    BatteryMonitor,
    CertsMonitor,
    DiskMonitor,
    DiskUsage,
    DownloadsMonitor,
    FileInfo,
    LoadMonitor,
    Monitor,
    NetworkMonitor,
    PsutilProbe,
    ReminderMonitor,
    TasksMonitor,
    WakeTarget,
    _local_now,
    announcement_instruction,
    certificate_problem,
    default_downloads_dir,
    route,
)
from jarvis.alerts.reminders import (
    AGENT_POLL_S,
    AGENT_QUEUE_TTL_S,
    API_PREFIX,
    CERT_RETRY_S,
    IDLE_WAIT_S,
    LINK_STALE_S,
    MAX_REMINDERS,
    PARTIAL_SUFFIXES,
    REMINDERS_FILE,
    TICK_S,
    TOPIC_LABELS,
    Notice,
    ReminderRefused,
    Route,
    _normalized,
    add_reminder,
    describe_when,
    due_time,
    format_window,
    held_label,
    hold_notice,
    in_quiet_hours,
    load_state,
    muted_topics,
    parse_when,
    pop_due_reminders,
    quiet_window,
    remove_reminders,
    set_muted,
    set_quiet_hours,
    take_held,
    unmute,
)
from jarvis.core.confirmation import strip_accents
from jarvis.core.hud import show_card, tool_status
from jarvis.core.settings import Settings, parse_clock_range

logger = logging.getLogger("jarvis-proactive")


class ProactiveEngine:
    """Runs the monitors, decides how each notice reaches the user and hands it over."""

    def __init__(
        self,
        hub: WakeTarget,
        monitors: list[Monitor],
        *,
        quiet_hours: tuple[int, int] | None,
        path: Path | None = None,
        open_browser: Callable[[str], Any] = lambda _url: None,
        hud_url: str = "http://127.0.0.1:8000",
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], dt.datetime] = _local_now,
        hold: Callable[[], bool] = lambda: False,
    ) -> None:
        self.hub = hub
        self.monitors = monitors
        self.default_quiet = quiet_hours
        self.path = path
        self.open_browser = open_browser
        self.hud_url = hud_url
        self._clock = clock
        self._now = now
        self.hold = hold
        for monitor in monitors:
            if isinstance(monitor, ReminderMonitor):
                monitor.holding = self._holding
        self.agent_seen_at: float | None = None
        self.agent_queue: list[tuple[float, Notice]] = []
        self.recent: deque[dict[str, Any]] = deque(maxlen=20)
        self._next_run: dict[int, float] = {}
        self._task: asyncio.Task[None] | None = None
        # Quem mais quer saber de cada aviso entregue (o celular, CEL-48; o resumo da semana, SEM-50).
        self.listeners: list[Callable[[list[tuple[Notice, Route]]], None]] = []

    @classmethod
    def for_settings(cls, settings: Settings, hub: WakeTarget, **kwargs: Any) -> ProactiveEngine:
        probe = PsutilProbe()
        folder = default_downloads_dir(settings.downloads_dir)
        present = kwargs.pop("present", None)
        tasks_path = kwargs.pop("tasks_path", None)
        devices_path = kwargs.pop("devices_path", None)
        monitors: list[Monitor] = [
            ReminderMonitor(kwargs.get("path")),
            BatteryMonitor(probe),
            LoadMonitor(probe),
            DownloadsMonitor(probe, folder),
            DiskMonitor(probe),
        ]
        if settings.day_enabled:  # TAR-43: as tarefas fazem parte do Dia a dia
            monitors.append(
                TasksMonitor(
                    path=kwargs.get("path"),
                    tasks_path=tasks_path,
                    quiet_hours=settings.quiet_hours,
                    present=present or (lambda: None),
                )
            )
        if settings.osint_enabled and settings.osint_watch_domains:  # ODD-42: vigia de certificados
            monitors.append(
                CertsMonitor(
                    settings.osint_watch_domains,
                    path=kwargs.get("path"),
                    quiet_hours=settings.quiet_hours,
                    present=present or (lambda: None),
                )
            )
        if settings.network_watch_enabled:  # ODD-42: aparelho novo no Wi-Fi
            monitors.append(NetworkMonitor(path=devices_path))
        logger.info("Avisos proativos ligados (Downloads em %s).", folder)
        return cls(hub, monitors, quiet_hours=settings.quiet_hours, hud_url=settings.hud_url, **kwargs)

    # --- link com o agente ----------------------------------------------------------------------

    def link_open(self) -> bool:
        return self.agent_seen_at is not None and self._clock() - self.agent_seen_at < LINK_STALE_S

    def agent_poll(self) -> list[dict[str, Any]]:
        """The agent of an open link asks what to say; each notice is handed over once."""
        now = self._clock()
        self.agent_seen_at = now
        ready = [notice.to_dict() for expires, notice in self.agent_queue if expires > now]
        self.agent_queue = []
        return ready

    # --- ciclo ---------------------------------------------------------------------------------

    def collect(self) -> list[Notice]:
        """Run the monitors that are due (blocking: psutil and the file)."""
        clock = self._clock()
        now = self._now()
        notices: list[Notice] = []
        for index, monitor in enumerate(self.monitors):
            if clock < self._next_run.get(index, 0.0):
                continue
            self._next_run[index] = clock + monitor.interval
            try:
                notices.extend(monitor.check(now, clock))
            except Exception:
                logger.exception("Monitor de %s falhou.", monitor.topic)
        return notices

    def _holding(self) -> bool:
        try:
            return bool(self.hold())
        except Exception:
            logger.exception("Não consegui saber se há um bloco de foco em andamento.")
            return False

    @property
    def held(self) -> list[tuple[str, Notice]]:
        """Os avisos que esperam o fim do foco, do arquivo: (hora em que chegaram, aviso)."""
        now = self._now()
        try:
            entries = load_state(self.path)["held"]
        except Exception:
            logger.exception("Não consegui ler a fila de avisos do foco.")
            return []
        return [(held_label(entry["arrived_at"], now), Notice(**entry["notice"])) for entry in entries]

    def _hold(self, notice: Notice, now: dt.datetime) -> bool:
        """Guarda o aviso no arquivo. Se não der, o aviso não espera: sai agora, em vez de se perder."""
        try:
            hold_notice(notice, now, self.path)
        except (OSError, TimeoutError):
            logger.exception("Não consegui guardar o aviso para o fim do foco; ele sai agora.")
            return False
        logger.info("Aviso proativo (%s) espera o fim do bloco de foco: %s", notice.topic, notice.title)
        return True

    def release_held(self) -> list[Notice]:
        """Os avisos que esperaram o foco, quando o bloco de foco acabou (ou a sessão foi encerrada).

        Também é o que entrega, depois de um reinício do Jarvis, o que ficou esperando: a fila vem do
        arquivo. Ela é esvaziada na mesma gravação em que é lida, então cada aviso sai uma vez só.
        """
        if self._holding():
            return []
        now = self._now()
        try:
            if not load_state(self.path)["held"]:
                return []
            entries = take_held(self.path)
        except (OSError, TimeoutError):
            logger.exception("Não consegui ler a fila de avisos do foco; tento de novo no próximo ciclo.")
            return []
        released = []
        for entry in entries:
            label = held_label(entry["arrived_at"], now)
            when = f"em {label}" if " às " in label else f"às {label}"  # "14:02" ou "12/11 às 14:02"
            notice = Notice(**entry["notice"])
            released.append(replace(notice, message=f"{notice.message} (chegou {when}, durante o foco)"))
        return released

    def dispatch(self, notices: list[Notice]) -> list[tuple[Notice, Route]]:
        if not notices:
            return []
        now = self._now()
        # Só o crítico (e a própria troca de bloco do foco) fura o bloco de foco.
        if self._holding():
            ready = []
            for notice in notices:
                if notice.topic == "focus" or notice.priority == "critical" or not self._hold(notice, now):
                    ready.append(notice)
            notices = ready
            if not notices:
                return []
        state = load_state(self.path)
        quiet = in_quiet_hours(now, quiet_window(state, self.default_quiet))
        muted = muted_topics(state, now)
        routed = []
        for notice in notices:
            way = route(notice, link_open=self.link_open(), quiet=quiet, muted=notice.topic in muted)
            routed.append((notice, way))
            event = {"type": "notice", **notice.to_dict(), "route": way, "ts": time.time()}
            self.recent.append(event)
            self.hub.notify(event)
            logger.info("Aviso proativo (%s, %s): %s", notice.topic, way, notice.title)
            if way == "hud":
                continue
            self.agent_queue.append((self._clock() + AGENT_QUEUE_TTL_S, notice))
            if way == "wake":
                result = self.hub.trigger(1.0, reason="notice")
                if result.get("opened_browser"):
                    self.open_browser(self.hud_url)
        for listener in self.listeners:
            try:
                listener(routed)
            except Exception:
                logger.exception("Um ouvinte dos avisos proativos falhou.")
        return routed

    async def tick(self) -> list[tuple[Notice, Route]]:
        notices = await asyncio.to_thread(self.collect)
        return self.dispatch([*self.release_held(), *notices])

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("Falha no ciclo dos avisos proativos.")
            await asyncio.sleep(TICK_S)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _require_local(request: Request) -> None:
    host = (request.url.hostname or "").strip("[]").lower()
    site = request.headers.get("sec-fetch-site")
    if host not in LOCAL_HOSTS or site not in (None, "same-origin", "none"):
        raise HTTPException(status_code=403, detail="Os avisos só atendem este computador.")


def build_proactive_router(engine: Callable[[], ProactiveEngine | None]) -> APIRouter:
    router = APIRouter(prefix=API_PREFIX)

    @router.get("/next")
    async def next_notices(request: Request) -> dict[str, Any]:
        _require_local(request)
        current = engine()
        return {"enabled": current is not None, "notices": current.agent_poll() if current else []}

    @router.get("/recent")
    async def recent(request: Request) -> dict[str, Any]:
        _require_local(request)
        current = engine()
        return {"notices": list(current.recent) if current else []}

    return router


# ───────────────────────── agente (worker do link) ─────────────────────────


def fetch_notices(hud_url: str, *, http: Any = requests, timeout: float = 2.0) -> list[dict[str, Any]] | None:
    """Notices waiting for this link; None when the HUD server does not answer."""
    try:
        response = http.get(f"{hud_url.rstrip('/')}{API_PREFIX}/next", timeout=timeout)
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, ValueError):
        return None
    notices = body.get("notices") if isinstance(body, dict) else None
    return [item for item in notices if isinstance(item, dict)] if isinstance(notices, list) else []


def _busy(session: Any) -> bool:
    return str(getattr(session, "agent_state", "")) in {"speaking", "thinking"} or str(
        getattr(session, "user_state", "")
    ) == "speaking"


async def announce(session: Any, notices: list[dict[str, Any]], *, idle_wait: float = IDLE_WAIT_S) -> None:
    """Say the notices as soon as nobody is talking (at most ``idle_wait`` seconds later)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + idle_wait
    while _busy(session) and loop.time() < deadline:
        await asyncio.sleep(0.5)
    try:
        session.generate_reply(instructions=announcement_instruction(notices))
    except Exception:
        logger.warning("Não foi possível falar o aviso proativo.", exc_info=True)


async def announce_loop(
    session: Any,
    hud_url: str,
    *,
    fetch: Callable[[str], list[dict[str, Any]] | None] = fetch_notices,
    poll_s: float = AGENT_POLL_S,
) -> None:
    """While the link is open: ask the HUD server for notices and say them."""
    while True:
        notices = await asyncio.to_thread(fetch, hud_url)
        if notices:
            await announce(session, notices)
        await asyncio.sleep(poll_s)


# ───────────────────────── ferramentas ─────────────────────────

TOPIC_ALIASES = {
    "bateria": "battery", "carregador": "battery", "energia": "battery",
    "cpu": "performance", "ram": "performance", "memoria": "performance", "desempenho": "performance",
    "processador": "performance", "download": "downloads", "downloads": "downloads", "disco": "disk",
    "armazenamento": "disk", "espaco": "disk", "lembrete": "reminders", "lembretes": "reminders",
    "erro": "watch", "erros": "watch", "vigia": "watch", "terminal": "watch",
    "tarefa": "tasks", "tarefas": "tasks", "pendencia": "tasks", "pendencias": "tasks",
    "foco": "focus", "pomodoro": "focus",
    "certificado": "certs", "certificados": "certs", "https": "certs", "ssl": "certs",
    "rede": "network", "wifi": "network", "wi-fi": "network", "aparelho": "network", "aparelhos": "network",
    "dispositivo": "network", "dispositivos": "network", "roteador": "network",
    "segundo plano": "jobs", "pesquisa": "jobs", "pesquisas": "jobs", "semana": "weekly", "semanal": "weekly",
}

ALL_WORDS = {"tudo", "todos", "todas", "all"}


def _topics(topic: str | None) -> list[str]:
    key = strip_accents((topic or "").strip().lower())
    if not key or key in ALL_WORDS:
        return [name for name in TOPIC_LABELS if name != "reminders"]
    key = TOPIC_ALIASES.get(key, key)
    return [key] if key in TOPIC_LABELS else []


def _words(text: str) -> list[str]:
    stop = {"o", "a", "de", "da", "do", "pra", "para", "pro", "lembrete", "lembrar", "me", "que", "e", "um", "uma"}
    return [word for word in _normalized(text).split() if word not in stop]


def match_reminders(item: str, reminders: list[dict[str, Any]], now: dt.datetime) -> list[dict[str, Any]]:
    """By id, "proximo"/"ultimo", or the words of the text (ties are all returned)."""
    text = item.strip()
    by_id = [reminder for reminder in reminders if reminder["id"] == text]
    if by_id:
        return by_id
    plain = _normalized(text)
    if plain in {"proximo", "next", "o proximo"}:
        return reminders[:1]
    if plain in {"ultimo", "last", "o ultimo", "esse", "isso"}:
        newest = max(reminders, key=lambda r: r["created_at"], default=None)
        return [newest] if newest else []
    words = _words(text)
    if not words:
        return []
    scored = []
    for reminder in reminders:
        hay = _words(reminder["text"]) + _words(describe_when(due_time(reminder), now))
        hits = sum(1 for word in words if any(word == other or (len(word) >= 4 and other.startswith(word[:4])) for other in hay))
        scored.append((hits / len(words), reminder))
    best = max((score for score, _ in scored), default=0.0)
    return [reminder for score, reminder in scored if score == best] if best >= 0.5 else []


def reminders_card(reminders: list[dict[str, Any]], now: dt.datetime, *, title: str = "Lembretes") -> dict[str, str]:
    if not reminders:
        return {"title": title, "content": "Nenhum lembrete marcado."}
    lines = [f"• {describe_when(due_time(r), now)} — {r['text']}" + (" (urgente)" if r["urgent"] else "") for r in reminders[:15]]
    if len(reminders) > 15:
        lines.append(f"(+{len(reminders) - 15})")
    return {"title": title, "content": "\n".join(lines)}


def _describe(reminder: dict[str, Any], now: dt.datetime) -> str:
    return f"[{reminder['id']}] {describe_when(due_time(reminder), now)}: {reminder['text']}"


@function_tool()
async def set_reminder(context: RunContext, text: str, when: str, urgent: bool = False) -> str:
    """Schedule a reminder that Jarvis says out loud at that time, even in a later conversation
    or with the link closed (it opens the link by itself). Survives restarts.

    Use for "me lembra amanhã às 10h de ligar pro contador", "daqui a 2 horas me lembra de tirar
    a roupa da máquina". For a countdown in the current conversation ("timer de 5 minutos"),
    use set_timer instead.

    Args:
        text: What to remind, short, e.g. "Ligar pro contador", "Tirar a roupa da máquina".
        when: The user's own words for the time ("amanhã às 10h", "daqui a 2 horas", "segunda às 9",
            "hoje às 15h30", "dia 25 às 8") or an ISO date-time ("2026-10-20T10:00").
        urgent: True only when the user says it is important/urgent: it also speaks during the
            quiet hours.
    """
    await tool_status("set_reminder", "running", text[:40])
    now = _local_now()
    due = parse_when(when, now)
    if due is None:
        await tool_status("set_reminder", "error", "horário não entendido")
        return (
            f"NÃO marquei: não entendi o horário '{when}'. Pergunte de novo ao usuário (ex.: 'amanhã "
            "às 10h' ou 'daqui a 2 horas') ou passe a data e hora em ISO."
        )
    try:
        reminder = await asyncio.to_thread(add_reminder, text, due, now=now, urgent=urgent)
    except ReminderRefused as exc:
        await tool_status("set_reminder", "error")
        return f"NÃO marquei: {exc}"
    except (OSError, TimeoutError):
        logger.exception("Falha ao gravar lembretes.json.")
        await tool_status("set_reminder", "error")
        return "NÃO marquei: não consegui gravar o arquivo de lembretes."

    state = await asyncio.to_thread(load_state)
    await show_card("note", reminders_card(state["reminders"], now))
    await tool_status("set_reminder", "done", describe_when(due, now))
    parts = [f"Lembrete marcado para {describe_when(due, now)}: {reminder['text']}."]
    settings_window = _settings_quiet_hours()
    window = quiet_window(state, settings_window)
    if in_quiet_hours(due, window) and not urgent:
        parts.append(
            f"Esse horário cai no horário de silêncio ({format_window(window)}): ele só aparece no HUD, "
            "sem voz. Avise o usuário e pergunte se é urgente (aí ele fala)."
        )
    return " ".join(parts)


@function_tool()
async def list_reminders(context: RunContext) -> str:
    """List the scheduled reminders (also shown on the HUD), for "quais lembretes eu tenho?"."""
    await tool_status("list_reminders", "running")
    now = _local_now()
    reminders = (await asyncio.to_thread(load_state))["reminders"]
    await show_card("note", reminders_card(reminders, now))
    await tool_status("list_reminders", "done", str(len(reminders)))
    if not reminders:
        return "Nenhum lembrete marcado."
    lines = [_describe(reminder, now) for reminder in reminders[:15]]
    return f"{len(reminders)} lembrete(s):\n" + "\n".join(lines) + "\nResuma em voz alta; a lista está no HUD."


@function_tool()
async def cancel_reminder(context: RunContext, item: str) -> str:
    """Cancel a scheduled reminder ("cancela o lembrete do contador", "desmarca o próximo").

    Args:
        item: The id from list_reminders, words of the reminder ("contador"), "proximo" (the next one),
            "ultimo" (the last one created) or "tudo" only when the user asked to cancel all of them.
    """
    await tool_status("cancel_reminder", "running")
    now = _local_now()
    reminders = (await asyncio.to_thread(load_state))["reminders"]
    if not reminders:
        await tool_status("cancel_reminder", "done")
        return "Não há nenhum lembrete marcado."
    everything = _normalized(item) in ALL_WORDS | {"todos os lembretes", "tudo mesmo"}
    targets = reminders if everything else match_reminders(item, reminders, now)
    if not targets:
        await tool_status("cancel_reminder", "error", "não encontrado")
        return f"NADA foi cancelado: nenhum lembrete corresponde a '{item}'. Use list_reminders."
    if len(targets) > 1 and not everything:
        await tool_status("cancel_reminder", "done", "precisa escolher")
        options = "; ".join(_describe(reminder, now) for reminder in targets[:6])
        return f"NADA foi cancelado ainda: {len(targets)} lembretes combinam: {options}. Pergunte qual e passe o id."
    removed = await asyncio.to_thread(remove_reminders, [reminder["id"] for reminder in targets])
    left = (await asyncio.to_thread(load_state))["reminders"]
    await show_card("note", reminders_card(left, now))
    await tool_status("cancel_reminder", "done")
    if not removed:
        return "NADA foi cancelado: o lembrete já tinha sido avisado ou removido."
    if everything:
        return f"Cancelei todos os {len(removed)} lembretes."
    return f"Cancelado: {_describe(removed[0], now)}. Restam {len(left)} lembrete(s)."


def _settings_quiet_hours() -> tuple[int, int] | None:
    try:
        from jarvis.core.settings import load_settings

        return load_settings().quiet_hours
    except Exception:
        return None


@function_tool()
async def configure_alerts(
    context: RunContext,
    action: Literal["mute", "unmute", "quiet_hours", "status"],
    topic: Literal["battery", "performance", "downloads", "disk", "reminders", "watch", "tasks", "focus", "certs", "network", "jobs", "weekly", "all"] | None = None,
    hours: float | None = None,
    quiet_start: str | None = None,
    quiet_end: str | None = None,
) -> str:
    """Control Jarvis's spontaneous notices (battery, CPU/RAM, downloads, disk, reminders, tasks).

    - "para de me avisar sobre bateria" → mute, topic battery ("por hoje" → hours until midnight).
    - "para de me avisar sobre tarefas" → mute, topic tasks (the morning summary of overdue and due-today tasks).
    - "pode voltar a avisar da bateria" → unmute.
    - "horário de silêncio das 22h às 6h" → quiet_hours with quiet_start "22:00", quiet_end "06:00";
      "desliga o horário de silêncio" → quiet_hours with quiet_start "off".
    - "o que você está monitorando?" → status.
    Muted topics still show up on the HUD, without voice.

    Args:
        action: mute, unmute, quiet_hours or status.
        topic: battery, performance (CPU/RAM), downloads, disk, reminders, watch (errors in the
            window watched by watch_screen), tasks (morning summary of tasks), focus (the focus session's
            block changes), certs (the daily check of the HTTPS certificates of the user's own domains),
            network (new devices on the Wi-Fi, when JARVIS_NETWORK_WATCH is on), jobs (the end of a
            background job), weekly (the Friday summary of the week) or all.
        hours: Mute only for this many hours; omit to mute until the user lifts it.
        quiet_start: Start of the quiet hours ("23:00"), or "off" to turn them off.
        quiet_end: End of the quiet hours ("07:00").
    """
    await tool_status("configure_alerts", "running", action)
    now = _local_now()
    default_window = _settings_quiet_hours()
    if action in {"mute", "unmute"}:
        topics = _topics(topic)
        if not topics:
            await tool_status("configure_alerts", "error")
            return f"Assunto desconhecido: '{topic}'. Use battery, performance, downloads, disk, reminders, watch, tasks, focus, certs, network, jobs, weekly ou all."
        labels = ", ".join(TOPIC_LABELS[name].lower() for name in topics)
        if action == "mute":
            until = now + dt.timedelta(hours=hours) if hours and hours > 0 else None
            await asyncio.to_thread(set_muted, topics, until)
            await tool_status("configure_alerts", "done", labels)
            limit = f" até {describe_when(until, now)}" if until else " até o usuário pedir para voltar"
            return f"Avisos de {labels} silenciados{limit}. Eles ainda aparecem no HUD, sem voz."
        freed = await asyncio.to_thread(unmute, topics)
        await tool_status("configure_alerts", "done", labels)
        return f"Avisos de {labels} voltaram a falar." if freed else f"Os avisos de {labels} já não estavam silenciados."

    if action == "quiet_hours":
        if (quiet_start or "").strip().lower() in {"off", "desligado", "nenhum", "false"}:
            await asyncio.to_thread(set_quiet_hours, None)
            await tool_status("configure_alerts", "done", "silêncio desligado")
            return "Horário de silêncio desligado: os avisos falam a qualquer hora."
        window = parse_clock_range(f"{quiet_start or ''}-{quiet_end or ''}")
        if window is None:
            await tool_status("configure_alerts", "error")
            return "NÃO mudei: diga início e fim do horário de silêncio (ex.: quiet_start '23:00', quiet_end '07:00')."
        await asyncio.to_thread(set_quiet_hours, window)
        await tool_status("configure_alerts", "done", format_window(window))
        return f"Horário de silêncio: {format_window(window)}. Nesse período só o crítico fala; o resto aparece no HUD."

    state = await asyncio.to_thread(load_state)
    muted = muted_topics(state, now)
    window = quiet_window(state, default_window)
    muted_text = (
        ", ".join(
            f"{TOPIC_LABELS[name].lower()}" + (f" (até {describe_when(until, now)})" if until else "")
            for name, until in muted.items()
        )
        or "nenhum"
    )
    await show_card(
        "note",
        {
            "title": "Avisos proativos",
            "content": (
                "Vigiando: bateria, CPU/RAM, downloads, disco, lembretes, tarefas, o foco, certificados e aparelhos novos na rede (quando ligado).\n"
                f"Silenciados: {muted_text}\nHorário de silêncio: {format_window(window)}\n"
                f"Lembretes marcados: {len(state['reminders'])}"
            ),
        },
    )
    await tool_status("configure_alerts", "done")
    return (
        "Vigio bateria (baixa e carregador), CPU/RAM alta por mais de 5 minutos, downloads concluídos, "
        f"disco quase cheio, os lembretes e, de manhã, as tarefas atrasadas e as de hoje, e, uma vez por dia, o certificado HTTPS dos domínios que o usuário pediu para vigiar e, se ligado, aparelhos novos na rede. Silenciados: {muted_text}. Horário de silêncio: "
        f"{format_window(window)}{' (agora)' if in_quiet_hours(now, window) else ''}. "
        f"Lembretes marcados: {len(state['reminders'])}."
    )


def build_proactive_tools() -> list[Any]:
    return [set_reminder, list_reminders, cancel_reminder, configure_alerts]
