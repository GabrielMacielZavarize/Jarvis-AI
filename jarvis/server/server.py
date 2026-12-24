"""Servidor do HUD do Jarvis.

Entrega a interface web (``web/dist``) e emite tokens do LiveKit para o navegador
no formato padrão de endpoint usado pelo ``TokenSource.endpoint`` do livekit-client.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import logging
import os
import secrets
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import webbrowser
from typing import Any, Callable

import anyio
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from jarvis.alerts.background_jobs import JobRunner, build_jobs_router
from jarvis.alerts.background_jobs import configure as configure_jobs_model
from jarvis.alerts.context_triggers import ContextWatcher
from jarvis.alerts.proactive import Notice, ProactiveEngine, build_proactive_router
from jarvis.alerts.push import AwayProbe, PushNotifier, build_push_router, meeting_notice
from jarvis.alerts.routines import RoutineScheduler
from jarvis.core import backup
from jarvis.core.health import HealthStore, build_health_router
from jarvis.core.personas import is_persona, save_persona, saved_persona
from jarvis.core.settings import Settings, SettingsError, load_settings
from jarvis.day import weekly
from jarvis.day.briefing import build_briefing_router
from jarvis.day.briefing import collect as collect_briefing
from jarvis.day.focus import ANNOUNCED as FOCUS_ANNOUNCED
from jarvis.day.focus import FocusEvent, FocusSession, build_focus_router
from jarvis.day.netcheck import build_net_router
from jarvis.day.tasks import build_tasks_router
from jarvis.gestures import gesture_mapping
from jarvis.gestures.gesture_engine import CALIBRATION_FILE as GESTURE_CALIBRATION_FILE
from jarvis.osint.osint import build_osint_router
from jarvis.pc.screen_watch import attach_screen_watch, build_watch_router
from jarvis.server.generate_playground_token import create_token
from jarvis.server.lan_access import (
    DeviceRegistry,
    LanGuard,
    TlsFiles,
    build_lan_router,
    ensure_certificates,
    lan_addresses,
    lan_url,
)
from jarvis.server.server_support import (
    _AMBIENT_CACHE,
    AMBIENT_AGENDA_TTL,
    AMBIENT_WEATHER_TTL,
    APP_VERSION,
    CALENDAR_TOOL_NAMES,
    CAMERA_TOOL_NAMES,
    COMPUTER_USE_TOOL_NAMES,
    DAY_TOOL_NAMES,
    DIARY_TOOL_NAMES,
    EMAIL_TOOL_NAMES,
    ENV_FILE,
    GESTURE_TOOL_NAMES,
    GRACEFUL_SHUTDOWN_S,
    INSTALL_TOOL_NAMES,
    JOBS_TOOL_NAMES,
    MCP_TOOL_NAMES,
    MEMORY_TOOL_NAMES,
    MJPEG_BOUNDARY,
    NO_STORE,
    OSINT_TOOL_NAMES,
    PC_TOOL_NAMES,
    PRESENCE_TOOL_NAMES,
    PROACTIVE_TOOL_NAMES,
    PUSH_TOOL_NAMES,
    ROUTINE_TOOL_NAMES,
    TOKEN_TTL_MINUTES,
    TOOL_NAMES,
    WATCH_TOOL_NAMES,
    WEB_DIST,
    WEEKLY_TOOL_NAMES,
    GestureBindingRequest,
    PersonaRequest,
    PresenceAction,
    PresenceNote,
    TokenRequest,
    _active_model,
    _active_voice,
    _cached,
    _calendar_status,
    _geocode_home,
    _layout_names,
    _mcp_status,
    _mjpeg,
    _next_event,
    _requested_agent_name,
    _require_local,
    _safe,
)
from jarvis.server.tray import SECRET_ENV as TRAY_SECRET_ENV
from jarvis.server.tray import TrayToasts, build_tray_router
from jarvis.vision import camera
from jarvis.vision.camera import CAMERA_DISABLED, OPEN_TIMEOUT_S, CameraError, CameraHub
from jarvis.vision.presence import NEEDS_CAMERA, PresenceService, get_service, voice_action
from jarvis.voice.offline_mode import OfflineMode, build_local_router
from jarvis.voice.wake_hub import SECRET_ENV as WAKE_SECRET_ENV
from jarvis.voice.wake_hub import WakeHub, build_wake_router

logger = logging.getLogger("jarvis-server")

def create_app(
    *,
    reload_env: bool = True,
    camera_hub: CameraHub | None = None,
    open_browser: Callable[[str], Any] = webbrowser.open,
    routine_scheduler: RoutineScheduler | None = None,
    calendar_reminders: bool = True,
    proactive: Callable[[WakeHub], ProactiveEngine | None] | None = None,
    presence_service: PresenceService | None = None,
    devices: DeviceRegistry | None = None,
    context_watcher: ContextWatcher | None = None,
    health_store: HealthStore | None = None,
    focus_session: FocusSession | None = None,
    push_notifier: PushNotifier | None = None,
    job_runner: JobRunner | None = None,
    offline_mode: OfflineMode | None = None,
) -> FastAPI:
    """Build the app. With ``reload_env`` the .env file is re-read on every request,
    so credentials added while the server is running are picked up without a restart.
    ``camera_hub`` replaces the real webcam (tests); ``open_browser`` opens the HUD when
    "Jarvis" is heard (or a meeting is about to start) and no tab is open. ``routine_scheduler``
    replaces the clock-driven scheduler of the routines (tests); ``calendar_reminders=False``
    turns off the meeting reminders loop (tests); ``proactive`` builds the PRO-28 notice engine
    (tests); by default it runs when JARVIS_PROACTIVE=true; ``presence_service`` replaces the
    webcam presence detector (PRS-25, tests); ``devices`` replaces ``aparelhos.json`` (tests);
    ``context_watcher`` replaces the watcher of the routines fired by context (tests);
    ``health_store`` replaces ``saude.db`` (SAU-40, tests); ``focus_session`` replaces the focus
    session and its ``foco.json`` (FOC-47, tests); ``push_notifier`` replaces the phone notices (CEL-48,
    tests); ``job_runner`` the background jobs and their file (SEG-49, tests); ``offline_mode`` the
    offline mode and its microphone, whisper and voice (LOC-52, tests)."""

    def default_engine(wake_hub: WakeHub) -> ProactiveEngine | None:
        try:
            settings = current_settings()
        except SettingsError:
            return None
        if not settings.proactive_enabled:
            return None
        # webbrowser.open pode demorar: fora do loop do servidor.
        opener = lambda url: threading.Thread(target=open_browser, args=(url,), daemon=True).start()  # noqa: E731

        def user_present() -> bool | None:
            # TAR-43: o aviso das tarefas espera o usuário chegar. None = não dá para saber
            # (presença desligada, sem câmera ou parada): aí o aviso não fica travado.
            reading = presence_reading()
            return None if reading is None else reading == "present"

        return ProactiveEngine.for_settings(settings, wake_hub, open_browser=opener, present=user_present)

    def presence_reading() -> str | None:
        """"present", "away" ou "unknown" com a presença ligada e a câmera viva; None sem ela."""
        try:
            if not current_settings().presence_enabled:
                return None
        except SettingsError:
            return None
        state = presence().state()
        if not state["running"] or state["state"] == "off":
            return None
        return str(state["state"])

    def focus_present() -> bool | None:
        # FOC-47: ausente pausa o foco; "unknown" (acabou de ligar) e sem presença não mexem em nada.
        return {"present": True, "away": False}.get(presence_reading() or "")

    def focus() -> FocusSession:
        if not focus_box:
            focus_box.append(FocusSession())
        return focus_box[0]

    def announce_focus(events: list[FocusEvent]) -> None:
        """A troca de bloco vira um aviso do motor (voz com o link aberto) e, quando só o HUD o recebe,
        uma notificação da bandeja. Vários blocos de uma vez (servidor parado): só a última troca."""
        if weekly_on():
            # SEM-50: cada bloco de foco que terminou entra nas horas de foco da semana.
            for event in events:
                if event.kind in ("rest", "done"):
                    weekly.record_focus(focus().config["work"])
        spoken = [event for event in events if event.kind in FOCUS_ANNOUNCED]
        if not spoken:
            return
        event = spoken[-1]
        notice = Notice("focus", "normal", event.title, event.message, id=f"f-{focus().seq}")
        engine = app.state.proactive
        routed = engine.dispatch([notice]) if engine is not None else []
        way = routed[0][1] if routed else "hud"
        if way == "hud" and os.environ.get(TRAY_SECRET_ENV):
            app.state.tray_toasts.push(event.title, event.message)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()

        async def welcome_back() -> None:
            # Mesma via da palavra de ativação: o HUD conecta o link e o agente dá as boas-vindas.
            result = app.state.wake_hub.trigger(1.0, reason="presence")
            logger.info("Presença: boas-vindas %s.", "entregues" if result["accepted"] else "recusadas (link já aberto)")
            if result["opened_browser"]:
                await asyncio.to_thread(open_browser, f"{current_settings().hud_url}/")

        service = presence()
        service.on_welcome = lambda: loop.call_soon_threadsafe(lambda: asyncio.ensure_future(welcome_back()))
        try:
            settings = current_settings()
        except SettingsError:
            settings = None
        if settings is not None and settings.presence_enabled:
            if settings.camera_enabled:
                logger.info("Presença: %s", service.start())
            else:
                logger.warning("Presença: %s", NEEDS_CAMERA)
        # ROT-24: as rotinas agendadas vencem aqui, no processo do servidor.
        scheduler_task = asyncio.create_task(app.state.routines.run_forever(routines_enabled))
        # Rotinas por contexto: app aberto, fone conectado, chegada ou saída, rede Wi-Fi.
        context_task = asyncio.create_task(app.state.context.run_forever(context_enabled))
        reminders = asyncio.create_task(_calendar_reminders()) if calendar_reminders else None
        # FOC-47: a sessão de foco conta aqui, com o HUD aberto ou não.
        focus_task = asyncio.create_task(focus().run(focus_present, announce_focus, day_enabled))
        # Backup diário da pasta de dados (JARVIS_BACKUP_DAILY, docs/dados.md).
        backup_task = asyncio.create_task(backup.run_daily(backup_wanted))
        engine = (proactive or default_engine)(app.state.wake_hub)
        app.state.proactive = engine
        if engine is not None:
            # FOC-47: durante um bloco de foco, os avisos que não são críticos esperam o fim do bloco.
            engine.hold = lambda: day_enabled() and focus().holding()
            engine.start()
        # OLH-35: o vigia de janela é mais um monitor do motor de avisos.
        app.state.screen_watch = attach_screen_watch(engine, settings)
        if settings is not None and (settings.background_jobs_enabled or settings.weekly_enabled):
            configure_jobs_model(settings)
        # CEL-48: os avisos importantes vão ao celular quando você não está no PC.
        notifier = push_notifier
        if notifier is None and settings is not None and settings.push_enabled:
            idle_limit = settings.push_idle_minutes * 60
            notifier = PushNotifier(settings, away=AwayProbe(presence_reading, lambda: idle_limit))
        app.state.push = notifier
        if notifier is not None:
            notifier.start()
        if engine is not None:
            if notifier is not None:
                engine.listeners.append(notifier.listen)
            if weekly_on():
                # SEM-50: os avisos marcantes entram no resumo; na sexta ele mesmo vira um aviso.
                engine.listeners.append(weekly.listen)
                if settings is not None and settings.weekly_auto:
                    engine.monitors.append(weekly.WeeklyMonitor(settings.weekly_time, weekly_build))
        # SEG-49: as tarefas em segundo plano voltam a rodar depois de um reinício.
        runner = job_runner
        if runner is None and settings is not None and settings.background_jobs_enabled:
            runner = JobRunner()
        app.state.jobs = runner
        if runner is not None:
            runner.notify = deliver_notice
            runner.start()
        # LOC-52: com JARVIS_OFFLINE, confere a conexão e atende os comandos rápidos sem ela.
        offline_task = asyncio.create_task(app.state.offline.run_forever())
        yield
        offline_task.cancel()
        if runner is not None:
            await runner.stop()
        if notifier is not None:
            await notifier.stop()
        scheduler_task.cancel()
        context_task.cancel()
        focus_task.cancel()
        backup_task.cancel()
        if reminders is not None:
            reminders.cancel()
        if engine is not None:
            await engine.stop()
        service.on_welcome = None
        service.stop()
        # Ao encerrar o servidor a webcam é solta na hora (a luz apaga).
        if camera_hub is not None:
            camera_hub.off()
        else:
            camera.shutdown()

    app = FastAPI(title="Jarvis HUD", version=APP_VERSION, lifespan=lifespan)
    # LAN-26: fora do próprio PC nada responde sem um aparelho pareado. serve() preenche os
    # endereços da rede local e o certificado quando o modo --lan está ligado.
    app.state.lan_urls = []
    app.state.tls = None
    registry_box: list[DeviceRegistry] = [devices] if devices is not None else []
    focus_box: list[FocusSession] = [focus_session] if focus_session is not None else []
    app.state.tray_toasts = TrayToasts()

    def registry() -> DeviceRegistry:
        if not registry_box:
            registry_box.append(DeviceRegistry())
        return registry_box[0]

    app.add_middleware(LanGuard, registry=registry, web_dist=WEB_DIST)
    app.include_router(
        build_lan_router(
            registry,
            lambda: app.state.lan_urls,
            lambda: app.state.tls.ca_cert if app.state.tls else None,
        )
    )

    def current_settings() -> Settings:
        if reload_env:
            load_dotenv(ENV_FILE, override=True)
        return load_settings()

    def hub() -> CameraHub:
        return camera_hub if camera_hub is not None else camera.get_hub()

    def routines_enabled() -> bool:
        try:
            return current_settings().routines_enabled
        except SettingsError:
            return False

    def context_enabled() -> bool:
        try:
            settings = current_settings()
        except SettingsError:
            return False
        return settings.routines_enabled and settings.context_triggers_enabled

    def context_cooldown() -> float:
        try:
            return current_settings().context_cooldown_minutes
        except SettingsError:
            return 30.0

    def presence() -> PresenceService:
        return presence_service if presence_service is not None else get_service()

    def camera_enabled() -> bool:
        try:
            return current_settings().camera_enabled
        except SettingsError:
            return False

    def enabled_hub(request: Request) -> CameraHub:
        _require_local(request)
        if not camera_enabled():
            raise HTTPException(status_code=403, detail=CAMERA_DISABLED)
        return hub()

    async def _calendar_reminders() -> None:
        """AGD-27: N minutos antes de uma reunião, acorda o HUD (como o "Jarvis") e deixa o aviso
        na fila para o agente falar."""
        from jarvis.alerts.calendar_tools import reminder_payload, run_reminder_loop

        async def on_due(events: list[Any]) -> None:
            if app.state.push is not None:
                # CEL-48: a reunião chegando também vai ao celular, se você saiu do PC.
                way = "speak" if app.state.wake_hub.link_open() else "wake"
                for event in events:
                    app.state.push.offer(meeting_notice(reminder_payload(event)), route=way)
            result = app.state.wake_hub.push_reminders([reminder_payload(event) for event in events])
            if result.get("opened_browser"):
                await asyncio.to_thread(open_browser, app.state.base_url or current_settings().hud_url + "/")

        await run_reminder_loop(current_settings, on_due)

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        try:
            settings = current_settings()
        except SettingsError as exc:
            return {
                "version": APP_VERSION,
                "ready": False,
                "livekit_configured": False,
                "errors": [str(exc)],
            }

        backend_errors = [*settings.backend_validation_errors(), *settings.email_validation_errors()]
        livekit_errors = settings.livekit_validation_errors()
        tools = (
            TOOL_NAMES
            + (MEMORY_TOOL_NAMES if settings.memory_enabled else [])
            + (DIARY_TOOL_NAMES if settings.diary_enabled else [])
            + (OSINT_TOOL_NAMES if settings.osint_enabled else [])
            + (DAY_TOOL_NAMES if settings.day_enabled else [])
            + (ROUTINE_TOOL_NAMES if settings.routines_enabled else [])
            + (PC_TOOL_NAMES if settings.pc_control_enabled else [])
            + (GESTURE_TOOL_NAMES if settings.gestures_enabled else [])
            + (EMAIL_TOOL_NAMES if settings.email_tool_enabled else [])
            + (INSTALL_TOOL_NAMES if settings.app_install_enabled else [])
            + (CAMERA_TOOL_NAMES if settings.camera_enabled else [])
            + (CALENDAR_TOOL_NAMES if settings.calendar_enabled else [])
            + (PRESENCE_TOOL_NAMES if settings.presence_enabled else [])
            + (COMPUTER_USE_TOOL_NAMES if settings.computer_use_enabled else [])
            + (PROACTIVE_TOOL_NAMES if settings.proactive_enabled else [])
            + (WATCH_TOOL_NAMES if settings.proactive_enabled and settings.pc_control_enabled else [])
            + (MCP_TOOL_NAMES if settings.mcp_enabled else [])
            + (PUSH_TOOL_NAMES if settings.push_enabled else [])
            + (JOBS_TOOL_NAMES if settings.background_jobs_enabled else [])
            + (WEEKLY_TOOL_NAMES if settings.weekly_enabled else [])
        )
        return {
            "version": APP_VERSION,
            "ready": not backend_errors and not livekit_errors,
            "backend": settings.backend,
            "model": _active_model(settings),
            "livekit_configured": not livekit_errors,
            "email_enabled": settings.email_tool_enabled,
            "tools": tools,
            "pc_control": settings.pc_control_enabled,
            "app_install": settings.app_install_enabled,
            "camera": settings.camera_enabled,
            "gestures": settings.gestures_enabled,
            "presence": settings.presence_enabled,
            "computer_use": settings.computer_use_enabled,
            "memory": settings.memory_enabled,
            "diary": settings.diary_enabled,
            "osint": {"enabled": settings.osint_enabled, "network": settings.osint_network_enabled, "network_watch": settings.network_watch_enabled},
            "day": settings.day_enabled,
            "voice": _active_voice(settings),
            "routines": {
                "enabled": settings.routines_enabled,
                "scheduled": app.state.routines.scheduled_count() if settings.routines_enabled else 0,
                "context_triggers": app.state.context.trigger_count()
                if settings.routines_enabled and settings.context_triggers_enabled
                else 0,
            },
            "calendar": _calendar_status(settings),
            "proactive": settings.proactive_enabled,
            "push": settings.push_enabled,
            "jobs": settings.background_jobs_enabled,
            "weekly": settings.weekly_enabled,
            "home": _geocode_home(settings.home_city) if settings.home_city else None,
            "wake_word": {"enabled": settings.wake_word_enabled, "silence_s": settings.wake_silence_seconds},
            "local_mode": {"mode": settings.offline_mode, "active": app.state.offline.active()},
            "lan": bool(app.state.lan_urls),
            "mcp": _mcp_status(settings),
            "tray": bool(os.environ.get(TRAY_SECRET_ENV)),
            # HUD persona chosen on any device (None: nobody chose yet, the browser keeps its own).
            "persona": saved_persona(),
            "errors": backend_errors + livekit_errors,
        }

    @app.get("/api/persona")
    def get_persona() -> dict[str, Any]:
        return {"persona": saved_persona()}

    @app.post("/api/persona")
    def set_persona(body: PersonaRequest, request: Request) -> dict[str, Any]:
        """The HUD persona (theme) changed: the agent picks up the persona and voice (personas.py)."""
        _require_local(request, "A troca de persona")
        if not is_persona(body.persona):
            raise HTTPException(status_code=400, detail=f"Persona desconhecida: {body.persona}")
        if saved_persona() != body.persona:
            save_persona(body.persona)
            logger.info("Persona do HUD: %s.", body.persona)
        return {"persona": body.persona}

    # ── Gestos (GST-18): o painel do HUD vê e muda o que cada gesto livre faz (gestos.json) ──

    def gesture_catalog() -> dict[str, Any]:
        settings = current_settings()
        return {
            **gesture_mapping.catalog(),
            "enabled": settings.gestures_enabled,
            "layouts": _layout_names(),
            "calibrated": GESTURE_CALIBRATION_FILE.exists(),
        }

    @app.get("/api/gestures")
    def gestures(request: Request) -> dict[str, Any]:
        _require_local(request, "A configuração dos gestos")
        return gesture_catalog()

    @app.put("/api/gestures/{gesture}")
    def set_gesture(gesture: str, body: GestureBindingRequest, request: Request) -> dict[str, Any]:
        """Same rules as the voice ("o rock abre o Spotify"): closing, deleting and typing are refused.
        The engine re-reads gestos.json by its date, so the change works on the next gesture."""
        _require_local(request, "A configuração dos gestos")
        try:
            message = gesture_mapping.set_binding(gesture, body.kind, body.value)
        except gesture_mapping.MappingError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        logger.info("Gesto pelo HUD: %s", message)
        return {"message": message, **gesture_catalog()}

    @app.delete("/api/gestures/{gesture}")
    def reset_gesture(gesture: str, request: Request) -> dict[str, Any]:
        _require_local(request, "A configuração dos gestos")
        try:
            message = gesture_mapping.reset_binding(gesture)
        except gesture_mapping.MappingError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"message": message, **gesture_catalog()}

    @app.delete("/api/gestures")
    def reset_gestures(request: Request) -> dict[str, Any]:
        _require_local(request, "A configuração dos gestos")
        return {"message": gesture_mapping.reset_binding(None), **gesture_catalog()}

    @app.post("/api/token")
    def issue_token(body: TokenRequest | None = None) -> dict[str, str]:
        body = body or TokenRequest()
        settings = current_settings()
        errors = settings.livekit_validation_errors()
        if errors:
            raise HTTPException(status_code=503, detail=" ".join(errors))

        token = create_token(
            room=_safe(body.room_name, f"jarvis-{secrets.token_hex(4)}"),
            identity=_safe(body.participant_identity, f"operador-{secrets.token_hex(3)}"),
            name=_safe(body.participant_name, "Operador"),
            agent_name=_requested_agent_name(body),
            ttl_minutes=TOKEN_TTL_MINUTES,
            api_key=settings.livekit_api_key,
            api_secret=settings.livekit_api_secret,
        )
        return {"server_url": settings.livekit_url or "", "participant_token": token}

    @app.get("/api/camera/state")
    def camera_state(request: Request) -> dict[str, Any]:
        _require_local(request)
        enabled = camera_enabled()
        webcam = hub()
        if not enabled and webcam.state()["active"]:
            webcam.off()  # a câmera foi desativada no .env com ela ligada
        return {"enabled": enabled, **webcam.state()}

    @app.get("/api/camera/snapshot")
    def camera_snapshot(request: Request, quality: int = Query(85, ge=30, le=95)) -> Response:
        webcam = enabled_hub(request)
        try:
            data = webcam.snapshot_jpeg(quality)
        except CameraError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return Response(data, media_type="image/jpeg", headers=NO_STORE)

    @app.get("/api/camera/stream")
    async def camera_stream(request: Request, quality: int = Query(70, ge=30, le=95)) -> StreamingResponse:
        webcam = enabled_hub(request)
        ticket = webcam.start()
        try:
            first = await anyio.to_thread.run_sync(webcam.next_jpeg, ticket, 0, quality, OPEN_TIMEOUT_S)
        except CameraError as exc:
            webcam.stop(ticket)
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if first is None:
            raise HTTPException(status_code=409, detail="A câmera foi desligada.")
        return StreamingResponse(
            _mjpeg(webcam, ticket, *first, quality),
            media_type=f"multipart/x-mixed-replace; boundary={MJPEG_BOUNDARY}",
            headers=NO_STORE,
        )

    @app.post("/api/camera/on")
    def camera_on(request: Request) -> dict[str, Any]:
        """Mantém a câmera ligada até /api/camera/off (o indicador CÂMERA ATIVA fica no HUD)."""
        webcam = enabled_hub(request)
        try:
            webcam.pin()
        except CameraError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"enabled": True, **webcam.state()}

    @app.post("/api/camera/off")
    def camera_off(request: Request) -> dict[str, Any]:
        """Desliga na hora para todos (feed do HUD, snapshots, gestos)."""
        _require_local(request)
        webcam = hub()
        webcam.off()
        return {"enabled": camera_enabled(), **webcam.state()}
    @app.post("/api/calendar/reminders/claim")
    def claim_calendar_reminders(request: Request) -> dict[str, Any]:
        """O agente busca os avisos de reunião que o servidor guardou (cada um sai uma vez só)."""
        _require_local(request, "A agenda", devices=False)
        return {"reminders": app.state.wake_hub.claim_reminders()}

    def presence_state() -> dict[str, Any]:
        try:
            settings = current_settings()
            enabled, camera_on = settings.presence_enabled, settings.camera_enabled
        except SettingsError:
            enabled = camera_on = False
        state = presence().state()
        if enabled and not camera_on:
            state["error"] = NEEDS_CAMERA
        return {"enabled": enabled, **state}

    @app.get("/api/presence")
    def presence_get(request: Request) -> dict[str, Any]:
        """Estado da presença (PRS-25) para o painel Sistema: presente, ausente desde quando..."""
        _require_local(request)
        return presence_state()

    @app.post("/api/presence")
    def presence_post(body: PresenceAction, request: Request) -> dict[str, Any]:
        """Ferramenta de voz presence_control: liga/desliga e escolhe se bloqueia o PC."""
        _require_local(request)
        state = presence_state()
        if not state["enabled"]:
            raise HTTPException(status_code=403, detail="A presença está desativada. Defina JARVIS_PRESENCE=true no .env.")
        if body.action == "on" and not camera_enabled():
            raise HTTPException(status_code=403, detail=NEEDS_CAMERA)
        message = voice_action(presence(), body.action)
        return {"message": message, **presence_state()}

    @app.post("/api/presence/note")
    def presence_note(body: PresenceNote, request: Request) -> dict[str, bool]:
        """Anota algo para o resumo das boas-vindas (ex.: o fim de um timer, enviado ao criá-lo)."""
        _require_local(request)
        presence().journal.add(body.text, body.at)
        return {"ok": True}

    @app.get("/api/presence/welcome")
    def presence_welcome(request: Request) -> dict[str, Any]:
        """Boas-vindas pendentes para a conversa que acabou de abrir (entregues uma vez só)."""
        _require_local(request)
        welcome = presence().consume_welcome()
        if welcome is None:
            return {"welcome": None}
        return {"welcome": {"away_s": round(welcome.away_s), "notes": welcome.notes}}

    app.state.wake_hub = WakeHub()

    def set_local_busy(busy: bool) -> None:
        app.state.wake_hub.local_busy = busy

    app.state.offline = offline_mode or OfflineMode(
        current_settings, set_busy=set_local_busy, mic_label=lambda: app.state.wake_hub.mic_label
    )
    app.include_router(build_local_router(lambda: app.state.offline, _require_local))
    # SAU-40: saude.db só é aberto no primeiro evento.
    health_box: list[HealthStore] = [health_store] if health_store is not None else []

    def health() -> HealthStore:
        if not health_box:
            health_box.append(HealthStore())
        return health_box[0]

    def record_wake(word: str | None, score: float) -> None:
        try:
            if current_settings().health_enabled:
                health().add("wake", word or "jarvis", score)
        except SettingsError:
            pass

    app.include_router(build_health_router(health, current_settings, _require_local))
    # ODD-42: o painel Olho de Deus do HUD consulta por aqui (o agente chama o osint.py direto).
    app.include_router(build_osint_router(current_settings, _require_local))
    app.state.base_url = None
    app.state.proactive = None
    app.include_router(build_proactive_router(lambda: app.state.proactive))
    app.state.screen_watch = None
    app.include_router(build_watch_router(lambda: app.state.screen_watch))
    app.include_router(
        build_wake_router(
            app.state.wake_hub,
            current_settings,
            secret=os.environ.get(WAKE_SECRET_ENV),
            open_browser=open_browser,
            on_wake=record_wake,
            local_wake=lambda: app.state.offline.start_turn(),
            on_failed=lambda: app.state.offline.recheck(),
        )
    )

    # BAN-41: o ícone da bandeja (tray.py) abre e fecha o link por aqui.
    app.include_router(
        build_tray_router(
            app.state.wake_hub, secret=os.environ.get(TRAY_SECRET_ENV), open_browser=open_browser, toasts=app.state.tray_toasts
        )
    )

    app.state.hud_url = "http://127.0.0.1:8000"
    app.state.routines = routine_scheduler or RoutineScheduler()

    def routine_due(key: str) -> None:
        """Open the link (the HUD tab, or the browser when none is open) for a scheduled routine."""
        reason = "context" if key in app.state.routines.reasons else "wake"
        if app.state.wake_hub.trigger_routine(key, reason)["opened_browser"]:
            threading.Thread(target=open_browser, args=(app.state.hud_url,), daemon=True).start()

    app.state.routines.on_due = routine_due
    app.state.context = context_watcher or ContextWatcher(
        presence=lambda: presence().state()["state"], cooldown_minutes=context_cooldown
    )
    app.state.context.fire = app.state.routines.fire

    def ambient_info(settings: Settings) -> dict[str, Any]:
        """Clima da JARVIS_HOME_CITY e a próxima reunião, com cache."""
        home = _geocode_home(settings.home_city) if settings.home_city else None
        weather = None
        if home is not None:
            from jarvis.day.weather import current_conditions

            weather = _cached(
                f"weather:{home['name']}",
                AMBIENT_WEATHER_TTL,
                lambda: {"city": home["name"], **current_conditions(home["latitude"], home["longitude"])},
            )
        event = _cached("agenda", AMBIENT_AGENDA_TTL, _next_event) if settings.calendar_enabled else None
        return {"weather": weather, "next_event": event}

    @app.get("/api/ambient")
    def ambient(request: Request) -> dict[str, Any]:
        """Modo ambiente do HUD: clima da JARVIS_HOME_CITY e a próxima reunião, com cache."""
        _require_local(request, "A tela ambiente")
        try:
            settings = current_settings()
        except SettingsError:
            return {"weather": None, "next_event": None}
        return ambient_info(settings)

    def day_enabled() -> bool:
        try:
            return current_settings().day_enabled
        except SettingsError:
            return False

    def backup_wanted() -> tuple[bool, int]:
        try:
            settings = current_settings()
        except SettingsError:
            return False, backup.DEFAULT_KEEP
        return settings.backup_daily, settings.backup_keep

    def briefing_data() -> dict[str, Any]:
        """BRF-46: o painel Briefing do HUD e a ferramenta de voz leem o mesmo resumo do dia."""
        now = dt.datetime.now().astimezone()
        try:
            settings = current_settings()
        except SettingsError:
            return collect_briefing(now=now, weather=None, next_event=None, day_enabled=False, reminders_enabled=False, news_topic=None, cached=_cached)
        return collect_briefing(
            now=now,
            **ambient_info(settings),
            day_enabled=settings.day_enabled,
            reminders_enabled=settings.proactive_enabled,
            news_topic=settings.briefing_news,
            cached=_cached,
        )

    app.include_router(build_briefing_router(briefing_data, _require_local))
    # TAR-43 e RED-45: o HUD marca tarefas e mede a rede sem passar pelo agente.
    app.include_router(build_tasks_router(day_enabled, _require_local))
    app.include_router(build_net_router(day_enabled, _require_local))
    # FOC-47: o painel de foco e a ferramenta de voz leem e mandam na mesma sessão.
    app.include_router(build_focus_router(focus, day_enabled, _require_local))

    def weekly_on() -> bool:
        try:
            return current_settings().weekly_enabled
        except SettingsError:
            return False

    def weekly_build(now: dt.datetime) -> dict[str, Any]:
        settings = current_settings()
        return weekly.build_week(now, calendar=settings.calendar_enabled, diary_enabled=settings.diary_enabled, day_enabled=settings.day_enabled)

    weekly_cache = weekly.WeeklyCache(weekly_build)

    def weekly_read(fresh: bool) -> dict[str, Any] | None:
        """SEM-50: o cartão do HUD e a ferramenta de voz leem o mesmo resumo da semana."""
        if not weekly_on():
            return None
        return weekly_cache.get(dt.datetime.now().astimezone(), fresh)

    app.include_router(weekly.build_weekly_router(weekly_read, _require_local))

    def deliver_notice(item: dict[str, Any]) -> None:
        """Um aviso que não nasceu num monitor (o fim de uma tarefa em segundo plano): pelo motor, se ligado;
        sem ele, só o HUD e o celular."""
        notice = Notice(item["topic"], item["priority"], item["title"], item["message"], id=item["id"])
        engine = app.state.proactive
        if engine is not None:
            engine.dispatch([notice])
            return
        app.state.wake_hub.notify({"type": "notice", **notice.to_dict(), "route": "hud", "ts": time.time()})
        if app.state.push is not None:
            app.state.push.offer(notice.to_dict(), route="hud")
        if weekly_on():
            weekly.record_notices([notice.to_dict()])

    app.state.push = None
    app.state.jobs = None
    app.include_router(build_push_router(lambda: app.state.push, _require_local))
    app.include_router(build_jobs_router(lambda: app.state.jobs, _require_local))

    @app.get("/api/system/live")
    def system_live(request: Request) -> dict[str, Any]:
        """CPU e memória agora, para o painel Diagnóstico ao vivo (desde a consulta anterior)."""
        _require_local(request, "A leitura do sistema")
        import psutil

        return {
            "cpu": psutil.cpu_percent(interval=None),
            "per_core": psutil.cpu_percent(interval=None, percpu=True),
            "memory": psutil.virtual_memory().percent,
        }

    @app.post("/api/routines/claim")
    def claim_routine(request: Request) -> dict[str, Any]:
        """The agent picks up the scheduled routine that came due (each one is handed out once)."""
        _require_local(request)
        key = app.state.routines.claim()
        context = app.state.routines.claim_reason(key)
        return {"routine": key, **({"context": context} if context else {})}

    if (WEB_DIST / "index.html").exists():
        app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="hud")
    else:

        @app.get("/", response_class=HTMLResponse)
        def missing_build() -> str:
            return (
                "<body style='background:#02060b;color:#5ff4ff;font-family:monospace;padding:40px'>"
                "<h1>J.A.R.V.I.S.</h1><p>A interface ainda não foi compilada.</p>"
                "<pre>cd web\nnpm install\nnpm run build</pre></body>"
            )

    return app


app = create_app()


def enable_lan(hud_app: FastAPI, port: int) -> list[str]:
    """LAN-26: descobre os IPs da rede de casa e prepara o certificado HTTPS para eles."""
    ips = lan_addresses()
    if not ips:
        raise RuntimeError("Nenhum IP de rede local encontrado. O PC está no Wi-Fi ou no cabo de casa?")
    hud_app.state.tls = ensure_certificates(ips)
    hud_app.state.lan_urls = [lan_url(ip, port) for ip in ips]
    return ips


def serve(hud_app: FastAPI, *, host: str, port: int, log_level: str, lan_ips: list[str] | None = None) -> None:
    """``uvicorn.run`` that first ends the SSE streams of open HUD tabs, which would otherwise
    keep Ctrl+C waiting until every tab is closed.

    With ``lan_ips`` (``--lan``) the same app also listens with HTTPS on each LAN address and the
    same port: the PC keeps http://127.0.0.1, the phone gets https://<ip> (the mic needs HTTPS)."""
    import asyncio
    import contextlib

    import uvicorn

    shown = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    hud_app.state.hud_url = f"http://{f'[{shown}]' if ':' in shown else shown}:{port}"
    extras: list[uvicorn.Server] = []

    class HudServer(uvicorn.Server):
        async def shutdown(self, sockets: Any = None) -> None:
            hud_app.state.wake_hub.close()
            for extra in extras:
                extra.should_exit = True
            await super().shutdown(sockets)

    hud_app.state.base_url = f"http://{'127.0.0.1' if host in {'0.0.0.0', '::'} else host}:{port}/"
    class LanServer(uvicorn.Server):
        # Ctrl+C chega ao servidor principal, que encerra este junto.
        def capture_signals(self) -> Any:
            return contextlib.nullcontext()

    config = uvicorn.Config(
        hud_app, host=host, port=port, log_level=log_level, timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S
    )
    main_server = HudServer(config)
    # O menu Sair/Reiniciar da bandeja encerra por aqui, como um Ctrl+C.
    hud_app.state.uvicorn = main_server
    tls: TlsFiles | None = hud_app.state.tls
    for ip in lan_ips or []:
        if tls is None:
            break
        lan_config = uvicorn.Config(
            hud_app,
            host=ip,
            port=port,
            log_level=log_level,
            lifespan="off",
            ssl_certfile=str(tls.cert),
            ssl_keyfile=str(tls.key),
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
        )
        extras.append(LanServer(lan_config))

    async def run_all() -> None:
        await asyncio.gather(main_server.serve(), *(extra.serve() for extra in extras))

    try:
        if extras:
            asyncio.run(run_all())
        else:
            main_server.run()
    except KeyboardInterrupt:
        pass


def _lan_from_env() -> bool:
    try:
        return load_settings().lan_enabled
    except SettingsError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Servidor do HUD do Jarvis.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--lan", action="store_true", help="Atende também o celular na rede de casa (HTTPS).")
    args = parser.parse_args()

    lan_ips = enable_lan(app, args.port) if args.lan or _lan_from_env() else None
    for url in app.state.lan_urls:
        print(f"[LAN] Celular: {url}")
    serve(app, host=args.host, port=args.port, log_level="info", lan_ips=lan_ips)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
