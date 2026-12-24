"""Servidor do HUD: constantes (listas de ferramentas por área), modelos das requisições e as funções auxiliares das rotas (clima e agenda do modo ambiente, câmera, estado da agenda e do MCP)."""

from __future__ import annotations

import datetime as dt
import logging
import mimetypes
import os
import re
import time
from collections.abc import AsyncIterator
from typing import Any, Callable, Literal

import anyio
import requests
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from jarvis.core.settings import Settings
from jarvis.paths import REPO_DIR
from jarvis.server.lan_access import device_of
from jarvis.vision.camera import CameraError, CameraHub

APP_VERSION = "2.0.0"

DEFAULT_AGENT_NAME = "jarvis"

TOKEN_TTL_MINUTES = 30

# Safety net for requests still running when Ctrl+C arrives.
GRACEFUL_SHUTDOWN_S = 2

ROOT = REPO_DIR

ENV_FILE = ROOT / ".env"

WEB_DIST = ROOT / "web" / "dist"

# O manifest do PWA precisa do tipo certo (o Windows nem sempre o conhece).
mimetypes.add_type("application/manifest+json", ".webmanifest")

SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\- ]{1,64}$")

TOOL_NAMES = [
    "get_weather",
    "search_web",
    "search_news",
    "get_current_time",
    "run_diagnostics",
    "set_timer",
    "get_timers",
    "show_on_hud",
    "manage_hud_panels",
    "set_hud_appearance",
    "check_microphone",
    "end_session",
    "change_voice",
]

PC_TOOL_NAMES = [
    "open_website",
    "play_youtube",
    "open_streaming",
    "open_app",
    "close_app",
    "browser_tab",
    "media_control",
    "set_volume",
    "open_folder",
    "lock_computer",
    "take_screenshot",
    "manage_window",
    "manage_screens",
    "manage_layouts",
    "arrange_windows",
    "look_at_screen",
    "save_shortcut",
    "explain_screen",
    "copy_fix",
]

MEMORY_TOOL_NAMES = ["remember", "recall", "forget"]

DIARY_TOOL_NAMES = ["diary_lookup", "forget_diary"]

OSINT_TOOL_NAMES = ["osint_lookup"]

DAY_TOOL_NAMES = [
    "add_task",
    "add_note",
    "list_tasks",
    "complete_task",
    "remove_task",
    "daily_briefing",
    "focus_session",
    "get_quotes",
    "convert_value",
    "network_speed",
]

ROUTINE_TOOL_NAMES = [
    "list_routines",
    "run_routine",
    "confirm_routine_step",
    "save_routine",
    "delete_routine",
    "schedule_routine",
    "set_routine_trigger",
]

PRESENCE_TOOL_NAMES = ["presence_control"]

EMAIL_TOOL_NAMES = ["check_email_address", "draft_email", "confirm_email_send", "cancel_pending_email"]

GESTURE_TOOL_NAMES = ["gesture_control", "gesture_shortcuts"]

INSTALL_TOOL_NAMES = ["search_apps", "prepare_app_install", "confirm_app_install", "cancel_app_install"]

CAMERA_TOOL_NAMES = ["look_at_camera", "camera_view"]

CALENDAR_TOOL_NAMES = [
    "get_agenda",
    "next_meeting",
    "prepare_calendar_event",
    "prepare_calendar_update",
    "prepare_calendar_delete",
    "confirm_calendar_change",
    "cancel_calendar_change",
]

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

NO_STORE = {"Cache-Control": "no-store"}

MJPEG_BOUNDARY = "frame"

PROACTIVE_TOOL_NAMES = ["set_reminder", "list_reminders", "cancel_reminder", "configure_alerts"]

WATCH_TOOL_NAMES = ["watch_screen"]

MCP_TOOL_NAMES = ["mcp_status", "confirm_mcp_action", "cancel_mcp_action"]

PUSH_TOOL_NAMES = ["phone_alerts"]

JOBS_TOOL_NAMES = ["start_background_job", "manage_background_jobs"]

WEEKLY_TOOL_NAMES = ["weekly_summary"]

COMPUTER_USE_TOOL_NAMES = [
    "click_on_screen",
    "move_mouse",
    "type_text",
    "press_keys",
    "scroll",
    "do_on_screen",
    "confirm_screen_action",
    "cancel_screen_action",
    "start_dictation",  # modo ditado (dictation.py), junto com o mouse e teclado
    "write_here",
]


logger = logging.getLogger("jarvis-server")


class PresenceAction(BaseModel):
    action: Literal["on", "off", "status", "lock_on", "lock_off"]


class PresenceNote(BaseModel):
    text: str = Field(min_length=1, max_length=300)
    at: float | None = None


class AgentDispatchRequest(BaseModel):
    agent_name: str | None = None
    metadata: str | None = None


class RoomConfigRequest(BaseModel):
    agents: list[AgentDispatchRequest] | None = None


class GestureBindingRequest(BaseModel):
    kind: Literal["action", "layout", "app", "site", "keys", "none"]
    value: str | None = Field(default=None, max_length=120)


class PersonaRequest(BaseModel):
    persona: str = Field(min_length=1, max_length=20)


class TokenRequest(BaseModel):
    room_name: str | None = None
    participant_identity: str | None = None
    participant_name: str | None = None
    room_config: RoomConfigRequest | None = None


def _safe(value: str | None, fallback: str) -> str:
    if value and SAFE_NAME.match(value):
        return value
    return fallback


def _active_model(settings: Settings) -> str:
    if settings.backend == "gemini-realtime":
        return settings.google_model
    if settings.backend == "openai-realtime":
        return settings.openai_realtime_model
    return settings.openai_llm_model


_HOME_CACHE: dict[str, dict[str, Any]] = {}


def _geocode_home(city: str) -> dict[str, Any] | None:
    """Locate JARVIS_HOME_CITY once, so the 3D globe can draw connections from it."""
    if city in _HOME_CACHE:
        return _HOME_CACHE[city]
    try:
        response = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 1, "language": "pt"},
            timeout=8,
        )
        response.raise_for_status()
        results = response.json().get("results") or []
    except (requests.RequestException, ValueError):
        return None
    if not results:
        return None
    place = results[0]
    home = {"name": place.get("name", city), "latitude": place["latitude"], "longitude": place["longitude"]}
    _HOME_CACHE[city] = home
    return home


# Modo ambiente do HUD: o clima muda devagar e a agenda é consultada no Google, então os dois
# ficam guardados um tempo em vez de ir à rede a cada minuto de tela ociosa.
AMBIENT_WEATHER_TTL = 10 * 60

AMBIENT_AGENDA_TTL = 5 * 60

_AMBIENT_CACHE: dict[str, tuple[float, Any]] = {}


def _cached(key: str, ttl: float, fetch: Callable[[], Any]) -> Any:
    hit = _AMBIENT_CACHE.get(key)
    now = time.monotonic()
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    try:
        value = fetch()
    except Exception:
        logger.debug("Modo ambiente: falha ao buscar %s.", key, exc_info=True)
        value = None
    _AMBIENT_CACHE[key] = (now, value)
    return value


def _next_event() -> dict[str, Any] | None:
    """The next meeting with a time in the coming 24 h (all-day events are not meetings)."""
    from jarvis.alerts.calendar_tools import TZ, is_connected, list_events

    if not is_connected():
        return None
    now = dt.datetime.now(TZ)
    for event in list_events(now, now + dt.timedelta(hours=24)):
        if not event.all_day and event.end > now:
            return {
                "title": event.title,
                "start": event.start.isoformat(),
                "end": event.end.isoformat(),
                "location": event.location,
                "call": bool(event.meeting_link),
            }
    return None


def _require_local(request: Request, name: str = "A câmera", *, devices: bool = True) -> None:
    """A webcam (e o resto do que é do PC) só atende este computador ou um celular pareado
    (LAN-26): recusa Host estranho (DNS rebinding) e páginas de outros sites abertas no navegador
    (Sec-Fetch-Site), que poderiam ligá-la com um <img>. ``devices=False`` fecha a rota também
    para os celulares pareados (ex.: a fila de avisos da agenda, que é só do agente)."""
    host = (request.url.hostname or "").strip("[]").lower()
    if host not in LOCAL_HOSTS and not (devices and device_of(request) is not None):
        raise HTTPException(status_code=403, detail=f"{name} só pode ser acessada pelo próprio computador.")
    if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        raise HTTPException(status_code=403, detail=f"Pedido de outro site bloqueado: {name.lower()} só atende o HUD do Jarvis.")


async def _mjpeg(hub: CameraHub, ticket: int, first: bytes, seq: int, quality: int) -> AsyncIterator[bytes]:
    """Feed MJPEG do HUD. Termina quando a câmera é desligada; o ticket volta ao hub quando o
    navegador fecha a conexão (o painel foi fechado)."""
    try:
        data: bytes | None = first
        while data is not None:
            header = f"--{MJPEG_BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(data)}\r\n\r\n"
            yield header.encode() + data + b"\r\n"
            got = await anyio.to_thread.run_sync(hub.next_jpeg, ticket, seq, quality)
            data, seq = got if got is not None else (None, seq)
    except CameraError:
        pass  # o HUD mostra o motivo lendo /api/camera/state
    finally:
        hub.stop(ticket)


def _calendar_status(settings: Settings) -> dict[str, Any] | None:
    if not settings.calendar_enabled:
        return None
    from jarvis.alerts.calendar_tools import is_connected

    return {
        "connected": is_connected(),
        "reminder_minutes": settings.calendar_reminder_minutes,
        "reminders": settings.calendar_reminder_minutes > 0,
    }


def _mcp_status(settings: Settings) -> dict[str, Any] | None:
    """MCP-32 as configured in mcp.json (the agent is who connects; here nothing connects)."""
    if not settings.mcp_enabled:
        return None
    from jarvis.integrations.mcp_client import MCPConfigError, load_servers, server_problems

    try:
        servers = load_servers()
    except MCPConfigError as exc:
        return {"servers": [], "error": str(exc)}
    return {
        "servers": [
            {
                "name": server.name,
                "label": server.label,
                "tools": list(server.allowed),
                "problems": server_problems(server, os.environ),
            }
            for server in servers
        ],
        "error": None,
    }


def _requested_agent_name(body: TokenRequest) -> str:
    agents = body.room_config.agents if body.room_config else None
    if agents and agents[0].agent_name:
        return _safe(agents[0].agent_name, DEFAULT_AGENT_NAME)
    return DEFAULT_AGENT_NAME


def _active_voice(settings: Settings) -> str | None:
    """Voice the next Gemini session starts with (VOZ-30), for the Sistema panel."""
    if settings.backend != "gemini-realtime":
        return None
    from jarvis.core.personas import load_persona
    from jarvis.voice.voices import effective_voice

    return effective_voice(settings.google_voice, persona=load_persona().id)


def _layout_names() -> list[str]:
    """Saved window layouts (layouts.json), for the gesture that applies one."""
    try:
        from jarvis.pc.pc_control import load_layouts

        return sorted(load_layouts())
    except Exception:
        return []
