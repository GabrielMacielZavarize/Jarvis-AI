"""Ferramentas do Jarvis: timers, painéis e aparência do HUD, o microfone e o fim da conversa."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import re
import secrets
import time
from typing import Any, Literal

from livekit.agents import RunContext, function_tool

from jarvis.core.confirmation import strip_accents
from jarvis.core.hud import hud_request, show_card, tool_status
from jarvis.tools.common import (
    _SESSION_TASKS,
    _TIMER_TASKS,
    MAX_TIMER_MINUTES,
    TIMERS_KEY,
    _get_session_state,
    _truncate,
)

logger = logging.getLogger("jarvis-tools")

def _session_timers(context: RunContext) -> dict[str, dict[str, Any]]:
    state = _get_session_state(context)
    timers = state.get(TIMERS_KEY)
    if not isinstance(timers, dict):
        timers = {}
        state[TIMERS_KEY] = timers
    return timers


def _human_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if hours:
        parts.append(f"{hours} h")
    if minutes:
        parts.append(f"{minutes} min")
    if secs and not hours:
        parts.append(f"{secs} s")
    return " e ".join(parts) or "0 s"


async def _finish_timer(context: RunContext, timer_id: str, label: str, seconds: float) -> None:
    await asyncio.sleep(seconds)
    timer = _session_timers(context).get(timer_id)
    if timer is not None:
        timer["status"] = "done"
    await show_card("timer", {"id": timer_id, "label": label, "status": "done"})
    try:
        context.session.generate_reply(
            instructions=(
                f"Avise o usuário, em uma frase curta, que o timer '{label}' terminou."
            )
        )
    except Exception:
        logger.warning("Não foi possível anunciar o fim do timer '%s'.", label)


@function_tool()
async def set_timer(
    context: RunContext,
    minutes: float,
    label: str = "Timer",
) -> str:
    """Start a countdown timer. Jarvis announces out loud when it finishes.

    Args:
        minutes: Duration in minutes. Fractions are allowed (0.5 = 30 seconds).
        label: Short name for the timer, e.g. "macarrão".
    """
    if minutes <= 0 or minutes > MAX_TIMER_MINUTES:
        return "A duração do timer precisa estar entre alguns segundos e 24 horas."

    clean_label = _truncate(label.strip() or "Timer", limit=40)
    seconds = round(minutes * 60, 1)
    timer_id = secrets.token_hex(4)
    ends_at = time.time() + seconds
    ends_at_ms = int(ends_at * 1000)
    _session_timers(context)[timer_id] = {
        "label": clean_label,
        "ends_at": ends_at,
        "duration_s": seconds,
        "status": "running",
    }

    task = asyncio.create_task(_finish_timer(context, timer_id, clean_label, seconds))
    _TIMER_TASKS.add(task)
    task.add_done_callback(_TIMER_TASKS.discard)

    await show_card(
        "timer",
        {
            "id": timer_id,
            "label": clean_label,
            "duration_s": seconds,
            "ends_at": ends_at_ms,
            "status": "running",
        },
    )
    logger.info("Timer '%s' iniciado (%ss).", clean_label, seconds)
    from jarvis.vision.presence import note_soon

    # O fim vai para o resumo de "bem-vindo de volta" (PRS-25), mesmo se esta conversa acabar antes.
    ends = dt.datetime.fromtimestamp(ends_at).strftime("%H:%M")
    await note_soon(f"o timer '{clean_label}' terminou às {ends}", ends_at)

    if seconds < 60:
        human = f"{int(seconds)} segundos"
    else:
        human = f"{round(minutes, 1):g} minutos"
    return f"Timer '{clean_label}' iniciado para {human}."


@function_tool()
async def get_timers(context: RunContext) -> str:
    """Tell how much time is left on each timer of this conversation (label and remaining time).

    Use it whenever the user asks about a timer ("quanto tempo falta?", "o timer já acabou?")
    instead of guessing.
    """
    timers = _session_timers(context)
    if not timers:
        return "Nenhum timer foi criado nesta conversa."

    now = time.time()
    running = []
    finished = []
    for timer in sorted(timers.values(), key=lambda item: item["ends_at"]):
        remaining = timer["ends_at"] - now
        if timer["status"] == "running" and remaining > 0:
            ends = dt.datetime.fromtimestamp(timer["ends_at"]).strftime("%H:%M")
            running.append(f"'{timer['label']}': faltam {_human_duration(remaining)} (termina às {ends})")
        else:
            finished.append(f"'{timer['label']}' terminou há {_human_duration(-remaining)}")

    parts = ["Timers ativos: " + "; ".join(running) + "." if running else "Nenhum timer ativo agora."]
    if finished:
        parts.append("Já terminaram: " + "; ".join(finished[-3:]) + ".")
    return " ".join(parts)


@function_tool()
async def show_on_hud(
    context: RunContext,
    title: str,
    content: str,
) -> str:
    """Display a text panel on the user's holographic HUD.

    Use it for lists, step-by-step instructions, summaries, code or anything that
    reads better than it sounds.

    Args:
        title: Short title for the panel.
        content: The text to display. Use one item per line for lists.
    """
    shown = await show_card(
        "note",
        {"title": _truncate(title.strip() or "Nota", limit=60), "content": content[:4000]},
    )
    if not shown:
        return "O HUD não está conectado; descreva o conteúdo em voz."
    return "Painel exibido no HUD."


# Título exibido em cada tipo de painel do HUD (web/src/lib/panels.ts → PANEL_META).
HUD_PANEL_KINDS = {
    "weather": "Meteorologia",
    "search": "Pesquisa",
    "news": "Notícias",
    "time": "Cronometria",
    "diagnostics": "Diagnóstico",
    "timer": "Timer",
    "note": "Nota",
    "email": "Email",
    "media": "Reprodução",
    "screen": "Leitura de tela",
    "install": "Instalação de app",
    "camera": "Câmera",
    "pointer": "Mouse e teclado",
    "memory": "Memória",
    "explain": "Assistente de tela",
    "routine": "Rotina",
    "calendar": "Agenda",
    "diary": "Diário",
    "osint": "Olho de Deus",
    "tasks": "Tarefas",
    "briefing": "Briefing",
    "quotes": "Cotações",
    "speed": "Rede",
    "jobs": "Segundo plano",
    "weekly": "Semana",
}

LAST_PANEL = "last"

MAX_PANEL_TARGETS = 6

_PANEL_VERBS = {"close": "fechado", "close_all": "fechado", "expand": "ampliado", "collapse": "reduzido"}


def _panel_label(panel: Any) -> str:
    """'Leitura de tela (tela 2) [screen]' from the HUD reply; older HUD builds sent bare kinds."""
    if isinstance(panel, str):
        return f"{HUD_PANEL_KINDS.get(panel, panel)} [{panel}]"
    if not isinstance(panel, dict):
        return str(panel)
    kind = str(panel.get("kind") or "")
    title = str(panel.get("title") or HUD_PANEL_KINDS.get(kind, kind))
    extras = [str(panel["detail"])] if panel.get("detail") else []
    if panel.get("expanded"):
        extras.append("ampliado")
    label = f"{title} ({', '.join(extras)})" if extras else title
    return f"{label} [{kind}]" if kind else label


def _panel_list(panels: Any) -> str:
    if not isinstance(panels, list) or not panels:
        return "nenhum"
    return "; ".join(_panel_label(panel) for panel in panels)


@function_tool()
async def manage_hud_panels(
    context: RunContext,
    action: Literal["list", "close", "close_all", "expand", "collapse"],
    panels: list[str] | None = None,
) -> str:
    """List, close, expand (enlarge) or collapse the panels of the user's holographic HUD.

    The user calls these panels "abas", "abinhas", "painéis", "janelas" or "telas"; they sit
    in the left column of the HUD. They are NOT browser tabs, and closing one never means
    pausing media.

    Args:
        action: list (what is open, newest first, with the title shown on each panel), close,
            close_all, expand (enlarge one panel in the center of the HUD) or collapse.
        panels: Which panels. Each item is a kind (weather, search, news, time, diagnostics,
            timer, note, email, media, screen, install, camera, pointer, memory, explain), words of the title/subject shown on the panel
            ("Leitura de tela", "Reprodução", "lista de compras estrogonofe") or "last" for the
            most recent panel. Without panels, close and expand act on the most recent panel.
    """
    targets = [str(item).strip()[:80] for item in (panels or []) if str(item).strip()][:MAX_PANEL_TARGETS]
    if action in {"close", "expand"} and not targets:
        targets = [LAST_PANEL]

    # "kinds" mantém compatível um HUD compilado antes dos títulos (python jarvis.py --rebuild).
    response = await hud_request(
        action, {"targets": targets, "kinds": [target for target in targets if target in HUD_PANEL_KINDS]}
    )
    if response is None:
        if action == "list":
            return "Não sei quais painéis estão abertos: o HUD não está conectado."
        return f"NADA foi {_PANEL_VERBS[action]}: o HUD não está conectado. Não diga que conseguiu."

    open_panels = response.get("open") or []
    open_now = _panel_list(open_panels)
    changed = response.get("changed") or []
    if action == "list":
        if not open_panels:
            return "Nenhum painel aberto no HUD."
        return f"Painéis abertos no HUD, do mais recente ao mais antigo: {open_now}."

    if not changed:
        verb = _PANEL_VERBS[action]
        if action == "collapse":
            reason = "nenhum painel estava ampliado"
        elif not open_panels:
            reason = "não há nenhum painel aberto no HUD"
        else:
            wanted = ", ".join(f"'{target}'" for target in targets)
            reason = f"nenhum painel aberto corresponde a {wanted}"
        return f"NADA foi {verb}: {reason}. Painéis abertos agora: {open_now}. Não diga ao usuário que foi {verb}."

    if action == "close_all":
        return f"Fechados {len(changed)} painel(is): {_panel_list(changed)}. O HUD está limpo."
    if action == "collapse":
        return f"Voltou ao tamanho normal: {_panel_list(changed)}."
    if action == "expand":
        return f"Ampliado no centro do HUD: {_panel_list(changed)}."

    result = f"Fechado no HUD: {_panel_list(changed)}. Continuam abertos: {open_now}."
    unmatched = [str(item) for item in response.get("unmatched") or []]
    if unmatched:
        result += f" Não encontrei painel para: {', '.join(unmatched)}."
    return result


# Personas do HUD (web/src/lib/themes.ts, personas.py) e como o usuário costuma chamá-las
# (inclusive como o reconhecimento de voz escreve "Friday" e "Mark").
HUD_THEMES = {
    "jarvis": ("jarvis", "padrao", "normal", "original", "azul", "ciano", "classico"),
    "mark3": (
        "mark3", "mark 3", "mark iii", "marc 3", "marca 3", "homem de ferro", "iron man", "armadura",
        "tatico", "vermelho", "dourado", "ouro",
    ),
    "friday": ("friday", "fraide", "fraidei", "fraidey", "sexta-feira", "sexta feira", "roxo", "violeta", "lilas", "rosa"),
    "stealth": ("stealth", "stelf", "furtivo", "discreto", "silencioso", "prata", "branco", "cinza", "neutro"),
}

HUD_THEME_NAMES = {"jarvis": "J.A.R.V.I.S.", "mark3": "Mark III", "friday": "F.R.I.D.A.Y.", "stealth": "Stealth"}


def match_hud_theme(text: str) -> str | None:
    # "F.R.I.D.A.Y." / "J.A.R.V.I.S." como o HUD escreve.
    folded = re.sub(r"[^a-z0-9 -]", "", strip_accents(text).lower()).strip()
    for theme, names in HUD_THEMES.items():
        if folded == theme or any(name in folded for name in names):
            return theme
    return None


@function_tool()
async def set_hud_appearance(
    context: RunContext,
    theme: str | None = None,
    cinema: bool | None = None,
) -> str:
    """Change the HUD persona (theme) and/or the cinema mode.

    Each theme is a whole persona: the HUD look (core, rings, panels, sounds) AND the assistant's
    persona and voice, which switch right after your confirmation. "Chama a Friday" = friday,
    "modo Mark III"/"modo armadura" = mark3, "modo discreto" = stealth, "volta o Jarvis" = jarvis.

    Args:
        theme: Persona by name or colour: "jarvis" (cyan, the British butler, the default),
            "mark3" (gold and red, Jarvis inside the Iron Man armour, terse mission reports),
            "friday" (violet, F.R.I.D.A.Y.: female voice, direct and warm, calls the user "chefe")
            or "stealth" (silver, whispered minimal answers). Omit to keep it.
        cinema: true hides every panel and leaves only the core and the live caption ("modo
            cinema", "esconde os painéis"; "modo foco" only when there is no routine or focus session
            with that name); false brings the full HUD back.
    """
    wanted = None
    if theme:
        wanted = match_hud_theme(theme)
        if wanted is None:
            options = ", ".join(HUD_THEME_NAMES.values())
            return f"NADA mudou: não conheço o tema '{theme}'. Temas do HUD: {options}."
    if wanted is None and cinema is None:
        return "Diga o tema (J.A.R.V.I.S., Mark III, F.R.I.D.A.Y. ou Stealth) ou se é para ligar o modo cinema."

    response = await hud_request("appearance", {"theme": wanted, "cinema": cinema})
    if response is None:
        return "NADA mudou: o HUD não está conectado. Não diga que conseguiu."
    if response.get("error"):
        return "NADA mudou: este HUD é de uma versão anterior. Peça para rodar python jarvis.py --rebuild."
    parts = []
    if wanted:
        name = HUD_THEME_NAMES.get(str(response.get("theme")), response.get("theme"))
        parts.append(
            f"Persona do HUD agora: {name}. O jeito e a voz de {name} assumem logo depois desta "
            "resposta (ela se apresenta sozinha): confirme em UMA frase curta, ainda com o seu jeito atual"
        )
    if cinema is not None:
        parts.append("modo cinema ligado (só o núcleo e a legenda)" if response.get("cinema") else "modo cinema desligado")
    return ". ".join(parts) + "."


# ───────────────────────── microphone ─────────────────────────


def _windows_default_audio() -> dict[str, str]:
    """Names of the Windows default input/output devices (pycaw); {} when unavailable."""
    if os.name != "nt":
        return {}
    try:
        import warnings

        import comtypes
        from pycaw.pycaw import AudioUtilities
    except ImportError:
        return {}

    devices: dict[str, str] = {}
    comtypes.CoInitialize()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for role, getter in (("entrada", AudioUtilities.GetMicrophone), ("saída", AudioUtilities.GetSpeakers)):
                try:
                    device = getter()
                    if not hasattr(device, "FriendlyName"):
                        device = AudioUtilities.CreateDevice(device)
                    if device is not None and device.FriendlyName:
                        devices[role] = str(device.FriendlyName)
                except Exception:
                    logger.debug("Não foi possível ler o dispositivo de %s padrão.", role, exc_info=True)
    finally:
        comtypes.CoUninitialize()
    return devices


def _seconds_ago(seconds: Any) -> str | None:
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
        return None
    return "agora há pouco" if seconds < 2 else f"há {_human_duration(seconds)}"


def _describe_microphone(mic: dict[str, Any]) -> str:
    label = str(mic.get("label") or "").strip()
    text = "Microfone selecionado no HUD: " + (f"'{label}'" if label else "sem nome (o navegador não informou)")
    if mic.get("is_default"):
        text += ", o padrão do sistema"
    text += "."
    if not mic.get("enabled"):
        text += " Ele está MUDO no HUD (botão de microfone desligado)."
    else:
        signal = _seconds_ago(mic.get("signal_s"))
        heard = _seconds_ago(mic.get("heard_s"))
        text += f" O navegador recebeu som dele {signal}." if signal else " O navegador ainda não recebeu som dele."
        if heard:
            text += f" Eu ouvi sua voz pela última vez {heard}."
    others = [str(name) for name in mic.get("available") or [] if name and str(name) != label]
    if others:
        text += f" Outros microfones disponíveis: {', '.join(others[:5])}."
    return text


@function_tool()
async def check_microphone(context: RunContext) -> str:
    """Tell which microphone the user is talking through and whether it is picking up sound.

    Reads the microphone selected in the HUD's "Sistema" panel (the one this conversation
    uses), whether it is muted and when sound last came from it, plus the Windows default
    input and output devices (names only).
    """
    await tool_status("check_microphone", "running")
    reply = await hud_request("mic")
    try:
        windows = await asyncio.to_thread(_windows_default_audio)
    except Exception:
        logger.debug("Falha ao consultar os dispositivos de áudio do Windows.", exc_info=True)
        windows = {}

    mic = reply.get("mic") if reply else None
    if reply is None:
        parts = ["Não consegui consultar o HUD, então não sei qual microfone está selecionado nele."]
    elif not isinstance(mic, dict):
        parts = ["O HUD não informou o microfone (talvez esteja desatualizado: python jarvis.py --rebuild)."]
    else:
        parts = [_describe_microphone(mic)]
    if windows:
        defaults = ", ".join(f"{role} '{name}'" for role, name in windows.items())
        parts.append(f"Padrões do Windows: {defaults}.")

    await tool_status("check_microphone", "done" if mic or windows else "error")
    return " ".join(parts)


# ───────────────────────── end of session ─────────────────────────

FAREWELL_START_TIMEOUT_S = 6.0

FAREWELL_PLAYOUT_TIMEOUT_S = 30.0

# O fim da despedida ainda está chegando ao navegador quando o agente termina de falar.
FAREWELL_AUDIO_TAIL_S = 0.8


def _spawn(coro: Any) -> asyncio.Task[None]:
    task = asyncio.create_task(coro)
    _SESSION_TASKS.add(task)
    task.add_done_callback(_SESSION_TASKS.discard)
    return task


def _tool_reply_is_new_speech(session: Any) -> bool:
    """Realtime models (Gemini Live) answer a tool result in a new speech; pipelines reuse the tool's."""
    try:
        return bool(session.current_agent.realtime_llm_session.capabilities.auto_tool_reply_generation)
    except Exception:
        return False


async def _wait_for_farewell(session: Any) -> None:
    """Wait for the agent's next speech (the goodbye) to finish playing."""
    created: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

    def _on_speech_created(event: Any) -> None:
        if not created.done():
            created.set_result(event.speech_handle)

    session.on("speech_created", _on_speech_created)
    try:
        handle = await asyncio.wait_for(created, FAREWELL_START_TIMEOUT_S)
        await asyncio.wait_for(handle.wait_for_playout(), FAREWELL_PLAYOUT_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("A despedida não terminou a tempo; encerrando a sessão assim mesmo.")
    finally:
        session.off("speech_created", _on_speech_created)


async def _hang_up(session: Any, wait_for_farewell: bool) -> None:
    """Close the link like the HUD's "Encerrar link" button, once Jarvis said goodbye."""
    if wait_for_farewell:
        await _wait_for_farewell(session)
    await asyncio.sleep(FAREWELL_AUDIO_TAIL_S)
    await tool_status("end_session", "done")
    reply = await hud_request("end_session")
    if reply and reply.get("ended"):
        logger.info("O HUD encerrou o link a pedido do usuário.")
        return
    logger.info("O HUD não encerrou o link; encerrando a sessão pelo agente.")
    session.shutdown()


@function_tool()
async def end_session(context: RunContext) -> str:
    """End this conversation: say goodbye and close the link with the HUD ("Encerrar link").

    Call it when the user says goodbye or tells Jarvis to switch itself off: "tchau, Jarvis",
    "até mais", "desligar", "pode desligar", "desliga, Jarvis", "encerrar", "encerra a sessão".
    It does NOT shut down, restart or lock the computer.
    """
    await tool_status("end_session", "running")
    session = context.session
    handle = getattr(context, "speech_handle", None)
    if handle is None:
        _spawn(_hang_up(session, wait_for_farewell=True))
    else:
        wait_for_farewell = _tool_reply_is_new_speech(session)
        handle.add_done_callback(lambda _: _spawn(_hang_up(session, wait_for_farewell)))
    logger.info("Encerramento da sessão pedido pelo usuário.")
    return (
        "O link com o HUD será encerrado assim que você terminar de falar. Despeça-se agora em UMA "
        "frase curta (ex.: 'Até logo, senhor.'), sem perguntas. O computador continua ligado."
    )
