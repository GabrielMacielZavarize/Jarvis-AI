"""Ferramentas do Jarvis: o build_tools, que junta as ferramentas de cada área conforme o .env.

As ferramentas gerais moram em common, info (clima, pesquisa, hora, diagnóstico), session (timers, HUD,
microfone, fim da conversa) e mail (email).
"""

from __future__ import annotations

import logging
from typing import Any

from jarvis.core.settings import Settings
from jarvis.tools.common import (
    _SESSION_TASKS,
    _TIMER_TASKS,
    MONTHS_PT,
    PENDING_EMAIL_KEY,
    TIMERS_KEY,
    WEEKDAYS_PT,
    CityNotFoundError,
    assemble_email_address,
    spell_email_address,
)
from jarvis.tools.info import (
    HOURLY_POINTS,
    _collect_diagnostics,
    _fetch_weather,
    _format_utc_offset,
    _geocode,
    get_current_time,
    get_weather,
    run_diagnostics,
    search_news,
    search_web,
)
from jarvis.tools.mail import build_email_tools
from jarvis.tools.session import (
    FAREWELL_AUDIO_TAIL_S,
    FAREWELL_START_TIMEOUT_S,
    HUD_PANEL_KINDS,
    HUD_THEME_NAMES,
    _hang_up,
    _spawn,
    _tool_reply_is_new_speech,
    _wait_for_farewell,
    _windows_default_audio,
    check_microphone,
    end_session,
    get_timers,
    manage_hud_panels,
    match_hud_theme,
    set_hud_appearance,
    set_timer,
    show_on_hud,
)

logger = logging.getLogger("jarvis-tools")


def build_tools(settings: Settings) -> list[Any]:
    tools = [
        get_weather,
        search_web,
        search_news,
        get_current_time,
        run_diagnostics,
        set_timer,
        get_timers,
        show_on_hud,
        manage_hud_panels,
        set_hud_appearance,
        check_microphone,
        end_session,
    ]
    from jarvis.voice.voices import build_voice_tools

    tools.extend(build_voice_tools(settings))
    if settings.memory_enabled:
        from jarvis.memory.memory import build_memory_tools, configure_embeddings

        configure_embeddings(settings)
        tools.extend(build_memory_tools())
    if settings.diary_enabled:
        from jarvis.memory import diary

        diary.configure(settings)
        tools.extend(diary.build_diary_tools())
    if settings.osint_enabled:
        from jarvis.osint.osint import build_osint_tools

        tools.extend(build_osint_tools(settings.osint_network_enabled, settings.urlhaus_key))
    if settings.day_enabled:
        from jarvis.day.briefing import build_day_tools
        from jarvis.day.netcheck import build_net_tools
        from jarvis.day.quotes import build_quote_tools
        from jarvis.day.tasks import build_task_tools

        tools.extend(build_task_tools())
        tools.extend(build_day_tools(settings.hud_url))
        tools.extend(build_quote_tools())
        tools.extend(build_net_tools())
    if settings.routines_enabled:
        from jarvis.alerts.routines import build_routine_tools

        tools.extend(build_routine_tools())
    if settings.pc_control_enabled:
        from jarvis.pc.pc_control import build_pc_tools

        tools.extend(build_pc_tools())
        from jarvis.pc import screen_assist

        screen_assist.configure(settings.google_api_key, settings.computer_use_model)
        tools.extend(screen_assist.build_screen_assist_tools())
    if settings.gestures_enabled:
        from jarvis.gestures.gestures import SERVICE, build_gesture_tools

        tools.extend(build_gesture_tools())
        if settings.pc_control_enabled:
            # "Explica isso aqui" com o dedo apontando: o assistente de tela usa o ponto apontado.
            screen_assist.set_pointer(SERVICE.pointed_screen_point)
        if settings.computer_use_enabled:
            from jarvis.pc import computer_use

            # "Clica aqui" com o dedo apontando: o MOU-20 clica no ponto apontado, com a mira antes.
            computer_use.set_pointer(SERVICE.pointed_screen_point, SERVICE.mark_point)
    if settings.mcp_enabled:
        from jarvis.integrations.mcp_client import build_mcp_tools

        tools.extend(build_mcp_tools(settings))
    if settings.email_tool_enabled:
        tools.extend(build_email_tools(settings))
    if settings.calendar_enabled:
        from jarvis.alerts.calendar_tools import build_calendar_tools

        tools.extend(build_calendar_tools())
    if settings.app_install_enabled:
        from jarvis.pc.installer import build_install_tools

        tools.extend(build_install_tools())
    if settings.camera_enabled:
        from jarvis.vision.vision import build_camera_tools

        tools.extend(build_camera_tools())
    if settings.presence_enabled:
        from jarvis.vision.presence import build_presence_tools

        tools.extend(build_presence_tools())
    if settings.voiceprint_enabled:
        from jarvis.voice.voiceprint import build_voiceprint_tools

        tools.extend(build_voiceprint_tools())
    if settings.computer_use_enabled:
        from jarvis.pc.computer_use import build_computer_use_tools

        tools.extend(build_computer_use_tools(settings.google_api_key, settings.computer_use_model))
        from jarvis.pc.dictation import build_dictation_tools

        tools.extend(build_dictation_tools())

    if settings.proactive_enabled:
        from jarvis.alerts.proactive import build_proactive_tools

        tools.extend(build_proactive_tools())
        if settings.pc_control_enabled:
            # OLH-35: "fica de olho no terminal" junta o TEL-31 com os avisos.
            from jarvis.pc.screen_watch import build_watch_tools

            tools.extend(build_watch_tools(settings))
    if settings.push_enabled:  # CEL-48
        from jarvis.alerts.push import build_push_tools

        tools.extend(build_push_tools(settings.hud_url))
    if settings.background_jobs_enabled:  # SEG-49
        from jarvis.alerts.background_jobs import build_jobs_tools

        tools.extend(build_jobs_tools(settings.hud_url))
    if settings.weekly_enabled:  # SEM-50
        from jarvis.day.weekly import build_weekly_tools

        tools.extend(build_weekly_tools(settings.hud_url))
    return tools
