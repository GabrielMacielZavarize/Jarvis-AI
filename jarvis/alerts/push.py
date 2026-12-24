"""Avisos no celular (protocolo CEL-48): ntfy e Telegram quando o usuário não está no PC.

O motor de avisos (PRO-28, ``proactive.py``) chama ``PushNotifier.offer`` a cada aviso entregue (pela
lista ``listeners`` do motor); o aviso de reunião da agenda (AGD-27), que não passa pelo motor, chega
pelo mesmo caminho. Vai para o celular só o que importa e só quando você saiu:

- prioridade alta ou crítica, ou um dos assuntos de ``PUSH_TOPICS`` (lembrete, reunião, certificado,
  aparelho novo no Wi-Fi, erro na janela vigiada, fim de tarefa em segundo plano);
- com você longe do PC: a presença diz que saiu, a tela está bloqueada ou o teclado e o mouse estão
  parados há ``JARVIS_PUSH_IDLE_MINUTES``. Com o link aberto o Jarvis já está falando: nada vai;
- fora do horário de silêncio (lá, só o crítico) e sem o assunto silenciado. O foco já segura os avisos
  no motor, então o que espera o fim do bloco também espera para ir ao celular.

Sem spam: no máximo um envio por ``MIN_GAP_S`` (o que chegar nesse meio tempo vai junto, num envio só)
e ``MAX_PER_HOUR`` por hora. O crítico não espera.

Nada sensível por padrão: vai o título do aviso (e o texto do lembrete, curto e sem segredos). O texto
inteiro só com ``JARVIS_PUSH_DETAILS=true``. O tópico do ntfy funciona como senha (quem souber o nome
lê os avisos): sem ``JARVIS_PUSH_NTFY_TOPIC`` o Jarvis gera um aleatório e guarda em ``PUSH_FILE``.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import requests
from fastapi import APIRouter, HTTPException, Request
from livekit.agents import RunContext, function_tool
from pydantic import BaseModel

from jarvis.core.data_dir import data_file
from jarvis.core.hud import tool_status

logger = logging.getLogger("jarvis-push")

PROTOCOL = "CEL-48"
PUSH_FILE = data_file("avisos_celular.json")
API_PATH = "/api/push"
TELEGRAM_API = "https://api.telegram.org"
TOPIC_PREFIX = "jarvis-"

# Os assuntos que vão ao celular mesmo com prioridade normal.
PUSH_TOPICS = frozenset({"reminders", "calendar", "certs", "network", "watch", "jobs"})
PRIORITY_ORDER = {"low": 0, "normal": 1, "high": 2, "critical": 3}
NTFY_PRIORITY = {"low": 2, "normal": 3, "high": 4, "critical": 5}

MIN_GAP_S = 60.0
MAX_PER_HOUR = 12
TEST_GAP_S = 15.0
TICK_S = 5.0
HTTP_TIMEOUT_S = 8.0
MAX_PENDING = 30
BATCH_LISTED = 4
RECENT_MAX = 15
MAX_TITLE = 80
MAX_BODY = 400
SAFE_REMINDER_CHARS = 60
GENERIC_BODY = "Abra o Jarvis para ver."
TEST_TITLE = "Teste do Jarvis"
TEST_BODY = "Se você está lendo isto, os avisos no celular funcionam."


class PushError(RuntimeError):
    """Mensagem curta, sem o token (a URL do Telegram leva o token: nunca vai para o log)."""


def _clip(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ───────────────────────── arquivo (tópico e pausa por voz) ─────────────────────────

_LOCK = threading.Lock()


def _path(path: Path | None) -> Path:
    return path or PUSH_FILE


def load_state(path: Path | None = None) -> dict[str, Any]:
    """``{"topic": str | None, "paused": bool}``. Arquivo ausente ou ilegível: o padrão."""
    try:
        raw = json.loads(_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    topic = raw.get("topic") if isinstance(raw, dict) else None
    valid = isinstance(topic, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,64}", topic)
    return {"topic": topic if valid else None, "paused": bool(raw.get("paused")) if isinstance(raw, dict) else False}


def _save(state: dict[str, Any], path: Path | None = None) -> None:
    target = _path(path)
    temp = target.with_name(f"{target.name}.tmp")
    temp.write_text(json.dumps({"version": 1, **state}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, target)


def new_topic() -> str:
    """Tópico aleatório do ntfy (~140 bits): só quem souber o nome lê os avisos."""
    return TOPIC_PREFIX + secrets.token_urlsafe(18)


def ensure_topic(path: Path | None = None) -> str:
    with _LOCK:
        state = load_state(path)
        if state["topic"]:
            return state["topic"]
        state["topic"] = new_topic()
        try:
            _save(state, path)
        except OSError:
            logger.exception("Não consegui gravar %s: o tópico do ntfy muda no próximo reinício.", _path(path).name)
        return state["topic"]


def set_paused(paused: bool, path: Path | None = None) -> None:
    with _LOCK:
        state = load_state(path)
        state["paused"] = paused
        _save(state, path)


# ───────────────────────── o que vai e quando ─────────────────────────


def wants_phone(notice: dict[str, Any]) -> bool:
    """Prioridade alta ou crítica, ou um assunto que importa mesmo fora do PC."""
    level = PRIORITY_ORDER.get(str(notice.get("priority")), 1)
    return level >= PRIORITY_ORDER["high"] or notice.get("topic") in PUSH_TOPICS


def user_away(presence: str | None, locked: bool, idle_s: float | None, idle_limit_s: float) -> bool:
    """Saiu do PC? Tela bloqueada ou a presença dizendo que saiu bastam. Sem câmera, vale o teclado e o mouse
    parados há ``idle_limit_s``; com a presença vendo você na frente do PC, não."""
    if locked or presence == "away":
        return True
    if presence == "present":
        return False
    return idle_s is not None and idle_s >= idle_limit_s


def _without_secrets(text: str) -> str:
    try:
        from jarvis.memory.memory import sensitive_reason
    except Exception:  # noqa: BLE001 - sem o filtro, não manda o texto
        return ""
    return "" if sensitive_reason(text) else text


def phone_text(notice: dict[str, Any], details: bool) -> tuple[str, str]:
    """Título e corpo do que vai ao celular. Sem ``details``: o título e, de um lembrete, o texto curto."""
    title = _clip(notice.get("title") or "Aviso do Jarvis", MAX_TITLE)
    message = _clip(notice.get("message"), MAX_BODY)
    if details and message:
        return title, message
    if notice.get("topic") == "reminders" and message:
        short = re.sub(r"\s*\((era para|chegou) .*$", "", message)
        short = _without_secrets(_clip(short, SAFE_REMINDER_CHARS))
        if short:
            return title, short
    return title, GENERIC_BODY


@dataclass(slots=True)
class Pending:
    topic: str
    priority: str
    title: str
    body: str


def batch_text(items: list[Pending]) -> tuple[str, str, str]:
    """Vários avisos num envio só: (título, corpo, prioridade mais alta)."""
    top = max(items, key=lambda item: PRIORITY_ORDER.get(item.priority, 1)).priority
    if len(items) == 1:
        return items[0].title, items[0].body, top
    lines = [f"• {item.title}" + (f": {item.body}" if item.body != GENERIC_BODY else "") for item in items[:BATCH_LISTED]]
    if len(items) > BATCH_LISTED:
        lines.append(f"e mais {len(items) - BATCH_LISTED}.")
    return f"{len(items)} avisos do Jarvis", "\n".join(lines)[:1000], top


# ───────────────────────── envio ─────────────────────────


def send_ntfy(server: str, topic: str, title: str, body: str, priority: str, *, token: str | None = None, http: Any = requests) -> None:
    """Publica pelo JSON do ntfy (título e texto em UTF-8 sem codificar cabeçalho)."""
    payload = {"topic": topic, "title": title, "message": body, "priority": NTFY_PRIORITY.get(priority, 3), "tags": ["robot"]}
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = http.post(f"{server.rstrip('/')}/", json=payload, headers=headers, timeout=HTTP_TIMEOUT_S)
    except requests.RequestException as exc:
        raise PushError(f"o ntfy não respondeu ({type(exc).__name__})") from None
    if response.status_code >= 400:
        raise PushError(f"o ntfy respondeu {response.status_code}")


def send_telegram(token: str, chat_id: str, title: str, body: str, priority: str, *, http: Any = requests) -> None:
    text = f"{title}\n{body}" if body else title
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True, "disable_notification": priority == "low"}
    try:
        response = http.post(f"{TELEGRAM_API}/bot{token}/sendMessage", json=payload, timeout=HTTP_TIMEOUT_S)
    except requests.RequestException as exc:
        raise PushError(f"o Telegram não respondeu ({type(exc).__name__})") from None
    if response.status_code >= 400:
        raise PushError(f"o Telegram respondeu {response.status_code}")


class AwayProbe:
    """Presença (PRS-25), tela bloqueada e teclado e mouse parados, pelas mesmas APIs da presença."""

    def __init__(self, presence: Callable[[], str | None], idle_limit_s: Callable[[], float], system: Any = None) -> None:
        self.presence = presence
        self.idle_limit_s = idle_limit_s
        self._system = system

    def system(self) -> Any:
        if self._system is None:
            from jarvis.vision.presence import default_system

            self._system = default_system()
        return self._system

    def __call__(self) -> bool:
        try:
            reading = self.presence()
        except Exception:  # noqa: BLE001
            reading = None
        system = self.system()
        try:
            locked = bool(system.locked())
        except Exception:  # noqa: BLE001
            locked = False
        try:
            idle = system.idle_seconds()
        except Exception:  # noqa: BLE001
            idle = None
        return user_away(reading, locked, idle, self.idle_limit_s())


Gate = Callable[[dict[str, Any]], str | None]


def proactive_gate(default_quiet: tuple[int, int] | None) -> Gate:
    """Horário de silêncio e assuntos silenciados, do mesmo ``lembretes.json`` do motor de avisos."""

    def gate(notice: dict[str, Any]) -> str | None:
        from jarvis.alerts.proactive import in_quiet_hours, load_state as proactive_state, muted_topics, quiet_window

        try:
            state = proactive_state()
        except Exception:  # noqa: BLE001 - sem o arquivo, vale o padrão
            state = {"muted": {}, "quiet_hours": None}
        now = dt.datetime.now().astimezone()
        if notice.get("topic") in muted_topics(state, now):
            return "assunto silenciado"
        if notice.get("priority") != "critical" and in_quiet_hours(now, quiet_window(state, default_quiet)):
            return "horário de silêncio"
        return None

    return gate


class PushNotifier:
    """Recebe os avisos, decide o que vai e manda em lotes, fora do event loop (``run``)."""

    def __init__(
        self,
        settings: Any,
        *,
        away: Callable[[], bool] = lambda: False,
        gate: Gate | None = None,
        path: Path | None = None,
        http: Any = requests,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.away = away
        self.gate = gate or proactive_gate(getattr(settings, "quiet_hours", None))
        self.path = path
        self.http = http
        self._clock = clock
        self.pending: list[Pending] = []
        self.dropped = 0
        self.sent_at: deque[float] = deque(maxlen=MAX_PER_HOUR)
        self.last_test = 0.0
        self.recent: deque[dict[str, Any]] = deque(maxlen=RECENT_MAX)
        self.last_error: str | None = None
        self._lock = threading.Lock()
        self._task: asyncio.Task[None] | None = None

    # --- configuração -------------------------------------------------------------------------

    def topic(self) -> str:
        return self.settings.push_ntfy_topic or ensure_topic(self.path)

    def channels(self) -> list[dict[str, Any]]:
        out = []
        for name in self.settings.push_via:
            if name == "ntfy":
                out.append({"name": "ntfy", "ready": True, "detail": f"{self.settings.push_ntfy_server}/{self.topic()}"})
            elif name == "telegram":
                missing = [label for label, value in (("JARVIS_TELEGRAM_BOT_TOKEN", self.settings.telegram_bot_token), ("JARVIS_TELEGRAM_CHAT_ID", self.settings.telegram_chat_id)) if not value]
                out.append({"name": "telegram", "ready": not missing, "detail": f"falta {' e '.join(missing)}" if missing else "bot configurado"})
        return out

    def paused(self) -> bool:
        return load_state(self.path)["paused"]

    def active(self) -> bool:
        return bool(self.settings.push_enabled) and not self.paused() and any(channel["ready"] for channel in self.channels())

    # --- entrada --------------------------------------------------------------------------------

    def offer(self, notice: dict[str, Any], *, route: str | None = None) -> str:
        """Decide na hora se o aviso vai para o celular. Devolve "fila" ou o motivo de não ir."""
        if not self.active():
            return "desligado"
        if not wants_phone(notice):
            return "não é importante"
        if route == "speak":
            return "o Jarvis já está falando"
        reason = self.gate(notice)
        if reason:
            return reason
        if not self.settings.push_always:
            try:
                away = bool(self.away())
            except Exception:  # noqa: BLE001
                logger.exception("Não consegui saber se o usuário saiu do PC.")
                away = False
            if not away:
                return "você está no PC"
        title, body = phone_text(notice, self.settings.push_details)
        with self._lock:
            self.pending.append(Pending(str(notice.get("topic") or ""), str(notice.get("priority") or "normal"), title, body))
            if len(self.pending) > MAX_PENDING:
                self.dropped += len(self.pending) - MAX_PENDING
                self.pending = self.pending[-MAX_PENDING:]
        return "fila"

    def listen(self, routed: list[tuple[Any, str]]) -> None:
        """Ouvinte do motor de avisos (``ProactiveEngine.listeners``)."""
        for notice, way in routed:
            self.offer(notice.to_dict(), route=way)

    # --- saída ----------------------------------------------------------------------------------

    def _send(self, title: str, body: str, priority: str) -> list[dict[str, Any]]:
        results = []
        for channel in self.channels():
            if not channel["ready"]:
                continue
            try:
                if channel["name"] == "ntfy":
                    send_ntfy(self.settings.push_ntfy_server, self.topic(), title, body, priority, token=self.settings.push_ntfy_token, http=self.http)
                else:
                    send_telegram(self.settings.telegram_bot_token, self.settings.telegram_chat_id, title, body, priority, http=self.http)
                results.append({"channel": channel["name"], "ok": True})
            except PushError as exc:
                logger.warning("Aviso no celular pelo %s falhou: %s.", channel["name"], exc)
                results.append({"channel": channel["name"], "ok": False, "error": str(exc)})
        errors = [f"{item['channel']}: {item['error']}" for item in results if not item["ok"]]
        self.last_error = "; ".join(errors) or None
        self.recent.appendleft({"at": self._clock(), "title": title, "results": results})
        return results

    def _allowed(self, now: float, urgent: bool) -> bool:
        if urgent:
            return True
        hour = [moment for moment in self.sent_at if now - moment < 3600]
        if len(hour) >= MAX_PER_HOUR:
            return False
        return not self.sent_at or now - self.sent_at[-1] >= MIN_GAP_S

    def flush(self) -> list[dict[str, Any]] | None:
        """Manda o que está na fila, num envio só, se o limite deixar. Bloqueia (HTTP): rode fora do loop."""
        now = self._clock()
        with self._lock:
            if not self.pending:
                return None
            urgent = any(item.priority == "critical" for item in self.pending)
            if not self._allowed(now, urgent):
                return None
            items, self.pending = self.pending, []
            dropped, self.dropped = self.dropped, 0
            self.sent_at.append(now)
        title, body, priority = batch_text(items)
        if dropped:
            body = f"{body}\n({dropped} avisos mais antigos ficaram de fora.)"
        logger.info("Aviso no celular: %s.", title)
        return self._send(title, body, priority)

    def test(self) -> dict[str, Any]:
        """O teste por voz ou pelo HUD: vai na hora, mesmo com você no PC."""
        if not self.settings.push_enabled:
            return {"ok": False, "message": "Os avisos no celular estão desligados no .env (JARVIS_PUSH=true liga)."}
        if not any(channel["ready"] for channel in self.channels()):
            return {"ok": False, "message": "Nenhum canal pronto: " + "; ".join(channel["detail"] for channel in self.channels())}
        now = self._clock()
        if now - self.last_test < TEST_GAP_S:
            return {"ok": False, "message": "Acabei de mandar um teste. Espere uns segundos antes de outro."}
        self.last_test = now
        results = self._send(TEST_TITLE, TEST_BODY, "normal")
        sent = [item["channel"] for item in results if item["ok"]]
        failed = [f"{item['channel']} ({item['error']})" for item in results if not item["ok"]]
        message = (f"Teste enviado pelo {' e pelo '.join(sent)}." if sent else "O teste não saiu.") + (f" Falhou: {'; '.join(failed)}." if failed else "")
        return {"ok": bool(sent), "message": message, "results": results}

    def status(self) -> dict[str, Any]:
        settings = self.settings
        try:
            away = bool(self.away())
        except Exception:  # noqa: BLE001
            away = None
        return {
            "enabled": bool(settings.push_enabled),
            "paused": self.paused(),
            "active": self.active(),
            "channels": self.channels(),
            "ntfy_url": f"{settings.push_ntfy_server}/{self.topic()}" if "ntfy" in settings.push_via else None,
            "details": bool(settings.push_details),
            "always": bool(settings.push_always),
            "idle_minutes": settings.push_idle_minutes,
            "away": away,
            "pending": len(self.pending),
            "recent": list(self.recent),
            "last_error": self.last_error,
        }

    async def run(self) -> None:
        while True:
            try:
                if self.pending:
                    await asyncio.to_thread(self.flush)
            except Exception:
                logger.exception("Falha ao mandar avisos para o celular.")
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


def meeting_notice(reminder: dict[str, Any]) -> dict[str, Any]:
    """O aviso de reunião da agenda (AGD-27) no formato de um aviso do motor."""
    start = str(reminder.get("start") or "")
    clock = start[11:16] if len(start) >= 16 else ""
    return {
        "id": f"m-{reminder.get('id')}",
        "topic": "calendar",
        "priority": "high",
        "title": f"Reunião às {clock}" if clock else "Reunião chegando",
        "message": _clip(reminder.get("title"), 120) + (f" ({_clip(reminder.get('location'), 60)})" if reminder.get("location") else ""),
    }


# ───────────────────────── rotas ─────────────────────────


class PushAction(BaseModel):
    action: Literal["test", "on", "off", "status"]


def build_push_router(notifier: Callable[[], PushNotifier | None], require_local: Callable[..., None]) -> APIRouter:
    router = APIRouter(prefix=API_PATH)

    def current(request: Request, *, devices: bool) -> PushNotifier | None:
        require_local(request, "Os avisos no celular", devices=devices)
        return notifier()

    @router.get("")
    def read(request: Request) -> dict[str, Any]:
        found = current(request, devices=True)
        return found.status() if found else {"enabled": False}

    @router.post("")
    async def act(body: PushAction, request: Request) -> dict[str, Any]:
        found = current(request, devices=False)
        if found is None:
            return {"enabled": False, "ok": False, "message": "Os avisos no celular estão desligados no .env (JARVIS_PUSH=true liga)."}
        if body.action == "test":
            result = await asyncio.to_thread(found.test)
        elif body.action in ("on", "off"):
            try:
                await asyncio.to_thread(set_paused, body.action == "off", found.path)
            except OSError as exc:
                raise HTTPException(status_code=500, detail="Não consegui gravar a escolha.") from exc
            result = {"ok": True, "message": "Avisos no celular ligados." if body.action == "on" else "Avisos no celular pausados. O HUD e a voz continuam."}
        else:
            result = {"ok": True, "message": describe(found.status())}
        return {**found.status(), **result}

    return router


def describe(status: dict[str, Any]) -> str:
    if not status.get("enabled"):
        return "Os avisos no celular estão desligados no .env."
    channels = ", ".join(f"{item['name']} ({'pronto' if item['ready'] else item['detail']})" for item in status.get("channels", []))
    state = "pausados por voz" if status.get("paused") else "ligados"
    where = {True: "Você está longe do PC agora.", False: "Você está no PC agora: nada vai ao celular.", None: ""}[status.get("away")]
    return f"Avisos no celular {state}, por {channels}. {where}".strip()


# ───────────────────────── ferramenta de voz ─────────────────────────


def push_request(hud_url: str, action: str, *, http: Any = requests, timeout: float = 15.0) -> dict[str, Any] | None:
    try:
        response = http.post(f"{hud_url.rstrip('/')}{API_PATH}", json={"action": action}, timeout=timeout)
        body = response.json() if response.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None
    return body if isinstance(body, dict) else None


def build_push_tools(hud_url: str) -> list[Any]:
    @function_tool()
    async def phone_alerts(context: RunContext, action: Literal["test", "on", "off", "status"] = "status") -> str:
        """Avisos no celular (ntfy ou Telegram) quando o usuário não está no PC: lembretes, reunião chegando,
        fim de tarefa em segundo plano e outros avisos importantes.

        - "manda um teste pro meu celular" → test (vai na hora).
        - "para de mandar avisos pro celular" → off; "pode voltar a mandar no celular" → on.
        - "os avisos do celular estão ligados?" → status.

        Args:
            action: test, on, off or status.
        """
        await tool_status("phone_alerts", "running", action)
        body = await asyncio.to_thread(push_request, hud_url, action)
        if body is None:
            await tool_status("phone_alerts", "error", "servidor")
            return "O servidor do HUD não respondeu. Os avisos no celular moram nele: confira se o Jarvis está rodando."
        await tool_status("phone_alerts", "done" if body.get("ok", True) else "error", action)
        return str(body.get("message") or describe(body))

    return [phone_alerts]
