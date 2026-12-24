"""Execução dos comandos rápidos (LOC-52) pelas ferramentas que o modelo já usa.

O ``local_intents.py`` reconhece a fala; aqui cada ação vira a chamada da ferramenta de sempre
(``set_volume``, ``media_control``, ``open_app``, ``manage_window``, ``focus_session``,
``set_reminder``, as rotinas, ``camera_view``, ``gesture_control``), com as mesmas travas, o mesmo
registro no HUD e as mesmas variáveis do ``.env``: o que está desligado para o modelo também está
desligado aqui.

Dois usos:

- ``quick_command``: no pipeline compatível (STT -> LLM -> TTS), a transcrição passa por aqui antes
  do LLM (``JARVIS_LOCAL_INTENTS=true``). Comando conhecido: executa, responde pelo TTS e o LLM
  não é chamado. Nos modelos realtime o áudio vai direto ao modelo e isto não roda (docs/modo-local.md).
- ``execute(..., online=False)``: o modo sem internet do servidor (``offline_mode.py``).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from jarvis.voice.local_intents import Intent, recognize
from jarvis.core.settings import Settings, load_settings

logger = logging.getLogger("jarvis-local")

OFFLINE_REPLY = "Sem internet não consigo fazer isso."
DICTATION_KEY = "dictation"  # o mesmo computer_use.DICTATION_KEY, sem importar o módulo inteiro
# Passos de rotina que só fazem sentido com o modelo resumindo (clima, notícias...) ou que pedem um "sim".
CONTENT_STEPS = {"greet", "weather", "briefing", "news", "reminders", "time"}

REQUIREMENTS: dict[str, tuple[str, str]] = {
    "volume": ("pc_control_enabled", "JARVIS_ENABLE_PC_CONTROL"),
    "media": ("pc_control_enabled", "JARVIS_ENABLE_PC_CONTROL"),
    "app": ("pc_control_enabled", "JARVIS_ENABLE_PC_CONTROL"),
    "window": ("pc_control_enabled", "JARVIS_ENABLE_PC_CONTROL"),
    "focus": ("day_enabled", "JARVIS_ENABLE_DAY"),
    "reminder": ("proactive_enabled", "JARVIS_PROACTIVE"),
    "routine": ("routines_enabled", "JARVIS_ENABLE_ROUTINES"),
    "camera": ("camera_enabled", "JARVIS_ENABLE_CAMERA"),
    "gestures": ("gestures_enabled", "JARVIS_ENABLE_GESTURES"),
}


@dataclass(frozen=True, slots=True)
class LocalResult:
    reply: str
    ok: bool = True


class LocalContext:
    """O que as ferramentas leem de um RunContext, para chamadas fora de uma conversa (modo sem internet)."""

    def __init__(self) -> None:
        self.session = SimpleNamespace(userdata={}, history=None)

    @property
    def userdata(self) -> Any:
        return self.session.userdata


def missing_requirement(intent: Intent, settings: Settings) -> str | None:
    """A variável do .env que precisa estar ligada para esta ação (None: nada falta)."""
    requirement = REQUIREMENTS.get(intent.kind)
    if requirement is None or getattr(settings, requirement[0]):
        return None
    return requirement[1]


def needs_link(intent: Intent) -> bool:
    """O painel da câmera e os gestos vivem na conversa do LiveKit: sem o link não dá."""
    return (intent.kind == "camera" and intent.action != "off") or intent.kind == "gestures"


def routine_names(settings: Settings) -> dict[str, list[str]]:
    """Chave -> nome e apelidos das rotinas salvas, para o reconhecedor (vazio com as rotinas desligadas)."""
    if not settings.routines_enabled:
        return {}
    try:
        from jarvis.alerts.routines import load_routines

        return {key: [routine["name"], *routine["aliases"]] for key, routine in load_routines().items()}
    except Exception:
        logger.debug("Não consegui ler as rotinas para os comandos rápidos.", exc_info=True)
        return {}


def _tool_named(tools: list[Any], name: str) -> Any:
    from jarvis.core.tool_routing import tool_name

    for tool in tools:
        if tool_name(tool) == name:
            return tool
    raise LookupError(name)


_BUILT: dict[str, list[Any]] = {}


def _built_tools(key: str, build: Any) -> list[Any]:
    if key not in _BUILT:
        _BUILT[key] = build()
    return _BUILT[key]


def spoken_time(moment: dt.datetime) -> str:
    if moment.hour == 1:
        return f"É uma hora{f' e {moment.minute} minutos' if moment.minute else ''}."
    return f"São {moment:%H:%M}."


def spoken_date(moment: dt.datetime) -> str:
    from jarvis.tools import MONTHS_PT, WEEKDAYS_PT

    return f"Hoje é {WEEKDAYS_PT[moment.weekday()]}, {moment.day} de {MONTHS_PT[moment.month - 1]} de {moment.year}."


def _media_reply(action: str, result: str) -> LocalResult:
    if not result.startswith("Tecla de mídia"):
        return LocalResult(result, ok=False)
    return LocalResult({"stop": "Pausado.", "play_pause": "Play.", "next": "Próxima.", "previous": "Anterior."}[action])


def _reminder_reply(result: str) -> LocalResult:
    if result.startswith("Lembrete marcado"):
        first = result.split(". ", 1)[0].rstrip(".") + "."
        if "horário de silêncio" in result:
            first += " Ele cai no horário de silêncio: só aparece no HUD."
        return LocalResult(first)
    if "não entendi o horário" in result:
        return LocalResult("Não entendi o horário do lembrete.", ok=False)
    return LocalResult(result.split(". ", 1)[0].rstrip(".") + ".", ok=False)


async def _routine(intent: Intent, settings: Settings, context: Any, *, online: bool) -> LocalResult | None:
    from jarvis.alerts.routines import RoutineError, execute_routine, load_routines, parse_step

    routines = await asyncio.to_thread(load_routines)
    routine = routines.get(intent.target)
    if routine is None:
        return None
    try:
        steps = [parse_step(raw) for raw in routine["steps"]]
    except RoutineError:
        return None
    if online and any(step.dangerous or step.action in CONTENT_STEPS for step in steps):
        # O modelo resume o clima e as notícias e pergunta antes de bloquear o PC: fica com ele.
        return None
    try:
        run = await execute_routine(context, intent.target, routine, trigger="voz", settings=settings)
    except RoutineError as exc:
        return LocalResult(str(exc), ok=False)
    done = [result for result in run.results if result.status == "ok"]
    failed = [result for result in run.results if result.status == "error"]
    waiting = [result for result in run.results if result.status == "confirm"]
    parts: list[str] = []
    greeting = next((result.detail for result in done if result.step.action == "greet"), None)
    if greeting:
        parts.append(greeting)
    parts.append(f"Rotina {run.name}: {len(done)} de {len(run.results)} passos feitos.")
    if failed:
        parts.append("Falhou: " + ", ".join(result.label.lower() for result in failed) + ".")
    if waiting:
        parts.append("Ficou de fora, porque pede confirmação: " + ", ".join(result.label.lower() for result in waiting) + ".")
    return LocalResult(" ".join(parts), ok=not failed)


async def execute(intent: Intent, settings: Settings, context: Any, *, online: bool) -> LocalResult | None:
    """Faz a ação pelas ferramentas de sempre e devolve a frase curta para falar.

    ``None``: deixe com o modelo (só com ``online``): variável desligada, rotina que precisa dele...
    Sem internet (``online=False``) sempre há uma resposta, nem que seja "não consigo".
    """
    flag = missing_requirement(intent, settings)
    if flag is not None:
        return None if online else LocalResult(f"Isso está desligado: {flag} no .env.", ok=False)
    if not online and needs_link(intent):
        return LocalResult(OFFLINE_REPLY, ok=False)

    if intent.kind == "volume":
        from jarvis.pc.pc_control import set_volume

        if intent.action == "set":
            result = await set_volume(context, action="set", level=intent.value)
        else:
            result = await set_volume(context, action=intent.action, level=intent.value)
        return LocalResult(result, ok=result.startswith(("Volume", "Som")))
    if intent.kind == "media":
        from jarvis.pc.pc_control import media_control

        return _media_reply(intent.action, await media_control(context, action=intent.action))
    if intent.kind == "app":
        from jarvis.pc.pc_control import close_app, open_app

        tool = open_app if intent.action == "open" else close_app
        return LocalResult(await tool(context, name=intent.target))
    if intent.kind == "window":
        from jarvis.pc.pc_control import manage_window

        result = await manage_window(context, target=intent.target, action=intent.action, monitor=intent.where or None)
        return LocalResult(result)
    if intent.kind in ("time", "date"):
        from jarvis.tools import get_current_time

        await get_current_time(context)
        now = dt.datetime.now().astimezone()
        return LocalResult(spoken_time(now) if intent.kind == "time" else spoken_date(now))
    if intent.kind == "focus":
        from jarvis.day.briefing import build_day_tools

        tool = _tool_named(_built_tools(f"day:{settings.hud_url}", lambda: build_day_tools(settings.hud_url)), "focus_session")
        kwargs: dict[str, Any] = {"action": intent.action}
        if intent.value:
            kwargs["work_minutes"] = intent.value
        result = await tool(context, **kwargs)
        return LocalResult(result, ok=result.startswith(("Foco iniciado", "Sessão de foco encerrada")))
    if intent.kind == "reminder":
        from jarvis.alerts.proactive import set_reminder

        return _reminder_reply(await set_reminder(context, text=intent.target, when=intent.when))
    if intent.kind == "routine":
        return await _routine(intent, settings, context, online=online)
    if intent.kind == "camera":
        from jarvis.vision.vision import camera_view

        result = await camera_view(context, action=intent.action)
        return LocalResult(result, ok=not result.startswith(("NADA", "Pedi para")))
    if intent.kind == "gestures":
        from jarvis.gestures.gestures import build_gesture_tools

        tool = _tool_named(_built_tools("gestures", build_gesture_tools), "gesture_control")
        return LocalResult(await tool(context, action=intent.action))
    return None


async def quick_command(agent: Any, message: Any, *, settings: Settings | None = None) -> bool:
    """Pipeline compatível: um comando rápido conhecido roda aqui, sem o LLM. True quando respondeu.

    Quem chama (``JarvisAgent.on_user_turn_completed``) levanta ``StopResponse`` com True. A fala do
    usuário e a resposta entram no histórico como numa resposta normal.
    """
    text = getattr(message, "text_content", None) or ""
    # Modo ditado (DIT-29): a fala vira texto digitado, nunca comando.
    if getattr((getattr(agent.session, "userdata", None) or {}).get(DICTATION_KEY), "active", False):
        return False
    settings = settings or load_settings()
    intent = recognize(text, routines=routine_names(settings))
    if intent is None:
        return False
    from jarvis.alerts.routines import SessionContext

    try:
        result = await execute(intent, settings, SessionContext(agent.session), online=True)
    except Exception:
        logger.exception("Comando rápido '%s' falhou; segue para o modelo.", intent.describe())
        return False
    if result is None:
        return False
    logger.info("Comando rápido (sem o modelo): %s → %s", intent.describe(), result.reply)
    chat_ctx = agent.chat_ctx.copy()
    chat_ctx.items.append(message)
    await agent.update_chat_ctx(chat_ctx)
    added = getattr(agent.session, "_conversation_item_added", None)
    if callable(added):
        added(message)
    agent.session.say(result.reply)
    return True
