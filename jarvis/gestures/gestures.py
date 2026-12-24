"""Controle de janelas por gestos das mãos (webcam + MediaPipe Hands).

Uso:
    python gestures.py --preview             # abre a webcam e mostra os pontos da mão e o gesto
    python gestures.py --preview --dry-run   # idem, sem mexer em nenhuma janela
    python gestures.py                       # só o overlay, sem janela de preview
    python gestures.py --calibrate           # mede a sua mão em cada pose e grava gestos_calibracao.json

O motor (GestureEngine) consome um iterador de quadros BGR e não abre a câmera sozinho: o
runner deste arquivo abre a webcam direto para desenvolver, e o Jarvis liga/desliga tudo pela
ferramenta de voz gesture_control (JARVIS_ENABLE_GESTURES=true).

Privacidade: os quadros são processados na memória, neste computador, e descartados. Nada é
gravado nem enviado; só os eventos (ex.: "janela → monitor de cima") vão para o HUD local.

Gestos personalizáveis (OK, pinça, rock, joinha, tapar a câmera, duas mãos): o que cada um faz
está no gestos.json (gesture_mapping) e muda por voz com a ferramenta gesture_shortcuts.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal

import numpy as np
from livekit.agents import RunContext, function_tool, get_job_context

from jarvis.gestures import gesture_mapping
from jarvis.gestures.gesture_actions import DesktopActions, DryRunActions
from jarvis.gestures.gesture_camera import (
    AUTOSTART_ENV,
    MIC,
    PANEL_CAMERA_WIDTH,
    CameraError,
    HandTracker,
    MicSwitch,
    _prepare,
    camera_covered,
    default_frames,
    hand_from_result,
    hud_camera,
    hud_frames,
    mjpeg_parts,
    open_webcam,
    webcam_frames,
)
from jarvis.gestures.gesture_engine import State, Tuning
from jarvis.gestures.gesture_loop import GestureEngine, _ascii, confidence_line, draw_hand
from jarvis.gestures.gesture_mapping import MappingError
from jarvis.gestures.gesture_overlay import Overlay
from jarvis.gestures.gesture_panel import GesturePanel
from jarvis.vision.camera import CameraError as HubCameraError

logger = logging.getLogger("jarvis-gestures")


# ───────────────────────── serviço (voz e Jarvis) ─────────────────────────


class GestureService:
    """One gesture engine per process, on a background thread, turned on/off by voice."""

    def __init__(
        self,
        frames_factory: Callable[[], tuple[Iterator[np.ndarray], str]] = default_frames,
        actions_factory: Callable[[], Any] = DesktopActions,
        overlay_factory: Callable[[], Overlay | None] = Overlay,
        tracker_factory: Callable[[], Any] = HandTracker,
        panel_factory: Callable[[], Any | None] = GesturePanel,
    ) -> None:
        self.frames_factory = frames_factory
        self.actions_factory = actions_factory
        self.overlay_factory = overlay_factory
        self.tracker_factory = tracker_factory
        self.panel_factory = panel_factory
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._engine: GestureEngine | None = None
        self._error: str | None = None
        self._source = ""
        self._listeners: dict[str, Callable[[dict[str, Any]], None]] = {}
        # O painel Câmera do HUD está aberto: o motor manda a mão para ele (vale para o próximo motor também).
        self.streaming = False

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def set_listener(self, name: str, listener: Callable[[dict[str, Any]], None] | None) -> None:
        if listener is None:
            self._listeners.pop(name, None)
        else:
            self._listeners[name] = listener

    def _emit(self, event: dict[str, Any]) -> None:
        for listener in list(self._listeners.values()):
            try:
                listener(event)
            except Exception:
                logger.debug("Falha num ouvinte de gestos.", exc_info=True)

    def start(self, mouse: bool = False, wait: float = 15.0, panel: bool = False) -> str:
        with self._lock:
            if self.running and self._engine is not None:
                if panel:
                    self._engine.request("panel_on")
                    return "Os gestos já estavam ligados; abri o painel de gestos."
                if mouse:
                    self._engine.request("mouse_on")
                    return "Os gestos já estavam ligados; liguei o mouse no ar."
                self._engine.request("arm")
                return "Os gestos já estavam ligados (armados agora)."
            self._error = None
            self._stop = threading.Event()
            self._ready = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(mouse, panel), name="gestures", daemon=True)
            self._thread.start()
        self._ready.wait(wait)
        if self._error:
            return f"Não consegui ligar os gestos: {self._error}"
        if not self.running:
            return "Os gestos não ficaram ligados (a câmera fechou logo depois de abrir)."
        if self._engine is None or not self._ready.is_set():
            return "Estou ligando a câmera dos gestos; pode levar alguns segundos."
        mode = " com o mouse no ar" if mouse else ""
        if panel:
            return (
                f"Gestos ligados (câmera: {self._source}) com o painel de gestos no canto: ele mostra a "
                "câmera e o mapa das telas. Ponha a mão sobre uma janela do mapa, feche a mão para pegá-la, "
                "leve até outra tela e abra a mão para soltar. Dois dedos parados por um segundo fecham o painel."
            )
        return (
            f"Gestos ligados{mode} (câmera: {self._source}) e já armados. Punho pega a janela em foco; "
            "mova e abra a mão para jogá-la no monitor daquele lado. Sem uso, desarmam sozinhos; "
            "para rearmar, mão aberta parada por um segundo."
        )

    def _run(self, mouse: bool, panel: bool = False) -> None:
        try:
            tracker = self.tracker_factory()
            frames, self._source = self.frames_factory()
            engine = GestureEngine(
                frames,
                self.actions_factory(),
                tracker=tracker,
                overlay=self.overlay_factory(),
                emit=self._emit,
                armed=True,
                mouse=mouse,
                on_ready=self._ready.set,
                panel=self.panel_factory(),
                show_panel=panel,
                stream_hands=lambda: self.streaming,
            )
            self._engine = engine
            try:
                engine.run(self._stop)
            finally:
                close = getattr(tracker, "close", None)
                if callable(close):
                    close()
        except (CameraError, HubCameraError) as exc:
            self._error = str(exc)
        except Exception as exc:
            logger.exception("O controle por gestos parou com erro.")
            self._error = f"{type(exc).__name__}: {exc}"
        finally:
            self._engine = None
            self._ready.set()

    def stop(self, wait: float = 5.0) -> str:
        with self._lock:
            if not self.running:
                return "Os gestos já estavam desligados."
            self._stop.set()
            thread = self._thread
        if thread:
            thread.join(wait)
        return "Gestos desligados; a webcam foi liberada." if not self.running else "Pedi para desligar os gestos."

    def set_mouse(self, on: bool) -> str:
        if not self.running or self._engine is None:
            return self.start(mouse=True) if on else "Os gestos estão desligados, então o mouse no ar também."
        self._engine.request("mouse_on" if on else "mouse_off")
        return "Mouse no ar ligado: o indicador move o cursor e a pinça clica." if on else "Mouse no ar desligado."

    def set_panel(self, on: bool) -> str:
        """Show/hide the corner panel (webcam + map of the screens); showing it starts the gestures."""
        if not self.running or self._engine is None:
            return self.start(panel=True) if on else "Os gestos estão desligados, então o painel também."
        if self._engine.panel is None:
            return "O painel de gestos não está disponível nesta sessão."
        self._engine.request("panel_on" if on else "panel_off")
        if on:
            return "Painel de gestos aberto no canto, com a câmera e o mapa das telas."
        return "Painel de gestos fechado; os gestos continuam ligados."

    def set_stream(self, on: bool) -> str:
        """The HUD's Câmera panel opened or closed: send it the hands the engine sees, or stop."""
        self.streaming = on
        if not on:
            return "O HUD não recebe mais a mão."
        return "O HUD recebe a mão que os gestos veem." if self.running else "Os gestos estão desligados: ligue para ver a mão no HUD."

    def snapshot(self) -> dict[str, Any]:
        """What the HUD's Gestos panel shows: on/off, the state of the hand machine and the panel."""
        engine = self._engine
        if not self.running or engine is None:
            return {"running": False, "state": "off", "panel": False, "hand": False, "fps": 0, "source": "", "error": self._error}
        status = engine.status
        states = {State.IDLE: "idle", State.ARMED: "armed", State.GRAB: "grab", State.CLOSE: "close", State.MOUSE: "mouse"}
        return {
            "running": True,
            "state": states[status.state],
            "panel": engine.panel_visible,
            "hand": bool(status.hand),
            "fps": round(engine.fps),
            "source": self._source,
            "error": None,
        }

    def set_talking(self, talking: bool) -> None:
        """The user is speaking to Jarvis (from the voice session): pointing means "aqui"."""
        engine = self._engine
        if self.running and engine is not None:
            engine.request("talk_on" if talking else "talk_off")

    def pointed_screen_point(self, max_age: float) -> tuple[int, int] | None:
        """Physical pixel the user pointed at in the last ``max_age`` s; None with gestures off."""
        engine = self._engine
        if not self.running or engine is None:
            return None
        return engine.pointed_screen_point(max_age)

    def mark_point(self, point: tuple[int, int], seconds: float, title: str) -> bool:
        """Show the crosshair on a spot Jarvis is about to click; False with gestures off."""
        engine = self._engine
        if not self.running or engine is None:
            return False
        engine.mark_point(point, seconds, title)
        return True

    def arm(self) -> str:
        if not self.running or self._engine is None:
            return self.start()
        self._engine.request("arm")
        return "Gestos armados."

    def describe(self) -> str:
        engine = self._engine
        if not self.running or engine is None:
            reason = f" Último erro: {self._error}" if self._error else ""
            return f"Os gestos estão desligados.{reason}"
        status = engine.status
        states = {
            State.IDLE: "ligados, mas desarmados (mão aberta parada por um segundo arma)",
            State.ARMED: "ligados e armados",
            State.GRAB: "segurando uma janela",
            State.CLOSE: "contando para fechar uma janela",
            State.MOUSE: "no modo mouse no ar",
        }
        hand = "vendo sua mão" if status.hand else "sem mão no quadro"
        panel = ", painel aberto" if engine.panel_visible else ""
        return f"Gestos {states[status.state]}; câmera: {self._source}, {hand}, {engine.fps:.0f} quadros/s{panel}."


SERVICE = GestureService()


def voice_action(action: str, service: GestureService | None = None) -> str:
    service = service or SERVICE
    if action == "on":
        return service.start()
    if action == "arm":
        return service.arm()
    if action == "off":
        return service.stop()
    if action == "mouse_on":
        return service.set_mouse(True)
    if action == "mouse_off":
        return service.set_mouse(False)
    if action == "panel_on":
        return service.set_panel(True)
    if action == "panel_off":
        return service.set_panel(False)
    return service.describe()


_HUD_TASKS: set[Any] = set()


def attach_hud(loop: asyncio.AbstractEventLoop, service: GestureService | None = None) -> None:
    """Forward gesture events to the HUD (data channel) from the engine thread."""
    from jarvis.core.hud import publish_hud_event, publish_hud_frame

    service = service or SERVICE
    context = contextvars.copy_context()  # get_job_context() precisa do contexto do job

    def publish(event: dict[str, Any]) -> None:
        def schedule() -> None:
            if event.get("event") == "hands":  # ~12 por segundo: sem fila nem reenvio
                frame = asyncio.ensure_future(publish_hud_frame("gesture", **event))
                _HUD_TASKS.add(frame)
                frame.add_done_callback(_HUD_TASKS.discard)
                return
            task = asyncio.ensure_future(publish_hud_event("gesture", **event))
            _HUD_TASKS.add(task)
            task.add_done_callback(_HUD_TASKS.discard)
            if event.get("event") == "action":
                status = "done" if event.get("ok") else "error"
                log = asyncio.ensure_future(publish_hud_event("tool", name="gesture", status=status, detail=event.get("message")))
                _HUD_TASKS.add(log)
                log.add_done_callback(_HUD_TASKS.discard)

        if not loop.is_closed():
            loop.call_soon_threadsafe(schedule, context=context)

    service.set_listener("hud", publish)


GESTURE_RPC_METHOD = "jarvis.gestures"

PANEL_ACTIONS = ("status", "on", "off", "arm", "mouse_on", "mouse_off", "panel_on", "panel_off", "stream_on", "stream_off")


def handle_panel_request(payload: str, service: GestureService | None = None) -> dict[str, Any]:
    """One button of the HUD's Gestos panel (or "status" when it opens): the reply says what happened."""
    service = service or SERVICE
    try:
        request = json.loads(payload or "{}")
    except ValueError:
        request = {}
    action = request.get("action") if isinstance(request, dict) else None
    if action not in PANEL_ACTIONS:
        return {"ok": False, "message": "Ação desconhecida para os gestos.", **service.snapshot()}
    if action in ("stream_on", "stream_off"):  # o painel Câmera abriu ou fechou: nada no log
        return {"ok": True, "message": service.set_stream(action == "stream_on"), **service.snapshot()}
    message = service.describe() if action == "status" else voice_action(action, service)
    if action != "status":
        logger.info("Gestos pelo HUD: %s → %s", action, message)
    return {"ok": True, "message": message, **service.snapshot()}


def serve_gesture_panel(room: Any, service: GestureService | None = None) -> None:
    """Answer the HUD's Gestos panel buttons on this room (the camera may take seconds to open)."""

    async def _on_request(data: Any) -> str:
        reply = await asyncio.to_thread(handle_panel_request, str(getattr(data, "payload", "") or ""), service)
        return json.dumps(reply, ensure_ascii=False)

    room.local_participant.register_rpc_method(GESTURE_RPC_METHOD, _on_request)


def watch_voice(session: Any, service: GestureService | None = None) -> None:
    """Tell the gestures when the user is talking, so pointing while speaking marks "aqui"."""
    service = service or SERVICE

    @session.on("user_state_changed")
    def _on_user_state(event: Any) -> None:
        service.set_talking(event.new_state == "speaking")


def autostart_requested() -> bool:
    return os.environ.get(AUTOSTART_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


async def start_for_session(job_context: Any) -> str:
    """Start gestures with a voice session (python jarvis.py --gestures) and stop them with it."""
    attach_hud(asyncio.get_running_loop())
    result = await asyncio.to_thread(SERVICE.start)
    logger.info("Gestos com a sessão: %s", result)

    async def stop() -> None:
        await asyncio.to_thread(SERVICE.stop)

    job_context.add_shutdown_callback(stop)
    return result


def build_gesture_tools() -> list[Any]:
    from jarvis.core.hud import tool_status

    registered: list[bool] = []

    @function_tool()
    async def gesture_control(
        context: RunContext,
        action: Literal["on", "off", "status", "mouse_on", "mouse_off", "panel_on", "panel_off"],
    ) -> str:
        """Turn on/off the hand-gesture control of windows through the webcam, the air mouse or the gesture panel.

        Only when the user asks ("liga os gestos", "desliga o controle por gestos", "liga o mouse
        no ar", "mostra o painel de gestos", "esconde o painel de gestos", "os gestos estão
        ligados?"). The gestures themselves are made by the user's hand in front of the camera,
        never by you. Report exactly what the result says (e.g. that the webcam is busy).

        Args:
            action: on (start the camera and arm the gestures), off (stop and free the webcam),
                status, mouse_on (index finger moves the cursor, pinch clicks), mouse_off,
                panel_on (corner panel with the webcam and a map of the screens, where the hand
                drags windows between monitors; starts the gestures if needed) or panel_off.
        """
        attach_hud(asyncio.get_running_loop())
        job = get_job_context(required=False)
        if job is not None and not registered:
            registered.append(True)

            async def stop() -> None:
                await asyncio.to_thread(SERVICE.stop)

            job.add_shutdown_callback(stop)
        await tool_status("gesture_control", "running", action)
        result = await asyncio.to_thread(voice_action, action)
        await tool_status("gesture_control", "done", action)
        logger.info("Gestos por voz: %s → %s", action, result)
        return result

    @function_tool()
    async def gesture_shortcuts(
        context: RunContext,
        action: Literal["list", "explain", "set", "reset"],
        gesture: str | None = None,
        kind: Literal["action", "layout", "app", "site", "keys", "none"] | None = None,
        value: str | None = None,
    ) -> str:
        """List, explain or change what the customizable hand gestures do (saved in gestos.json).

        "lista meus gestos" = list. "o que faz o rock?" = explain(gesture="rock"). "quando eu
        fizer joinha, pausa a música" = set(gesture="joinha", kind="action", value="play_pause").
        "o rock abre o Spotify" = set(gesture="rock", kind="app", value="spotify"). "o OK aplica
        o modo estudo" = set(gesture="ok", kind="layout", value="estudo"). "o joinha não faz mais
        nada" = set(kind="none"). "volta o rock ao padrão" = reset(gesture="rock"); reset without
        gesture restores all. Customizable gestures: ok, joinha, rock, pinca_sobe, pinca_desce,
        tapar_camera, maos_afastam, maos_aproximam (the window gestures are fixed). Closing,
        deleting or typing are refused for gestures; report the refusal as given.

        Args:
            action: list, explain, set or reset.
            gesture: the gesture as the user said it ("joinha", "rock", "OK", "tapar a câmera").
            kind: for set: action (built-in), layout (saved window layout), app, site, keys
                (shortcut like "ctrl+shift+m") or none.
            value: for set: the built-in action (play_pause, next, previous, volume_up,
                volume_down, mute, unmute, mic_toggle, maximize, restore, minimize, undo,
                show_desktop, next_tab, previous_tab), the layout/app name, the site or the keys.
        """
        await tool_status("gesture_shortcuts", "running", action)
        try:
            result = await asyncio.to_thread(shortcuts_action, action, gesture, kind, value)
        except MappingError as exc:
            result = str(exc)
        await tool_status("gesture_shortcuts", "done", action)
        logger.info("Atalhos de gesto por voz: %s %s → %s", action, gesture, result)
        return result

    return [gesture_control, gesture_shortcuts]


def shortcuts_action(action: str, gesture: str | None = None, kind: str | None = None, value: str | None = None) -> str:
    if action == "list":
        return gesture_mapping.list_gestures()
    if action == "explain":
        return gesture_mapping.explain(gesture)
    if action == "reset":
        return gesture_mapping.reset_binding(gesture)
    if action == "set":
        if not kind:
            raise MappingError("Diga o que o gesto deve fazer: uma ação, um layout, um app, um site ou um atalho.")
        return gesture_mapping.set_binding(gesture or "", kind, value)
    raise MappingError(f"Ação desconhecida: {action}.")


# ───────────────────────── calibração guiada ─────────────────────────


CALIBRATION_TITLE = "Jarvis - calibracao dos gestos (q cancela)"


def run_calibration(camera: int | None = None, path: Path | None = None) -> int:
    """Ask for each pose in front of the webcam, measure it and save the personal thresholds."""
    import cv2

    from jarvis.gestures import gesture_calibration
    from jarvis.gestures import gesture_engine

    path = path or gesture_engine.CALIBRATION_FILE
    session = gesture_calibration.CalibrationSession()
    tracker = HandTracker()
    frames = webcam_frames(camera)
    print("Calibração: faça cada pose pedida na janela, com a mão na distância de uso. q cancela.")
    last_step = -1
    try:
        for frame in frames:
            t = time.monotonic()
            image = _prepare(frame)
            hand = tracker.detect(image, t)
            prompt = session.feed(t, hand)
            if prompt.done:
                break
            if prompt.step != last_step:
                last_step = prompt.step
                step = session.steps[prompt.step]
                print(f"  {prompt.step + 1}/{len(session.steps)} {step.title.lower()}: {step.detail}")
            canvas = image.copy()
            draw_hand(canvas, hand)
            color = (0, 210, 255) if prompt.phase == "record" else (255, 230, 120)
            for row, text in enumerate((prompt.title, prompt.detail)):
                y = 30 + row * 26
                cv2.putText(canvas, _ascii(text), (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 0, 0), 3, cv2.LINE_AA)
                cv2.putText(canvas, _ascii(text), (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.65, color, 1, cv2.LINE_AA)
            if prompt.progress is not None:
                width = canvas.shape[1] - 20
                cv2.rectangle(canvas, (10, canvas.shape[0] - 18), (10 + int(width * prompt.progress), canvas.shape[0] - 10), color, -1)
            cv2.imshow(CALIBRATION_TITLE, cv2.resize(canvas, None, fx=1.5, fy=1.5))
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27) or cv2.getWindowProperty(CALIBRATION_TITLE, cv2.WND_PROP_VISIBLE) < 1:
                print("Calibração cancelada; nada foi gravado.")
                return 1
    finally:
        close = getattr(frames, "close", None)
        if callable(close):
            close()
        tracker.close()
        cv2.destroyAllWindows()

    if not session.samples:
        print("Não vi a mão em nenhuma pose; nada foi gravado.")
        return 1
    tuning, report = gesture_calibration.calibrate(session.samples, Tuning())
    if session.skipped:
        report["warnings"].append("poses puladas (sem quadros bons): " + ", ".join(session.skipped))
    saved = gesture_calibration.save(tuning, report, path)
    print(f"Calibração gravada em {saved.name}:")
    for line in gesture_calibration.summary(report):
        print(line)
    print("Para voltar ao padrão, apague o arquivo.")
    return 0


# ───────────────────────── runner de desenvolvimento ─────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Controle de janelas por gestos (webcam + MediaPipe).")
    parser.add_argument("--preview", action="store_true", help="Mostra a webcam com os pontos da mão e o gesto.")
    parser.add_argument("--dry-run", action="store_true", help="Reconhece os gestos sem mexer em nenhuma janela.")
    parser.add_argument("--camera", type=int, default=None, help="Índice da webcam (padrão: a primeira colorida).")
    parser.add_argument("--mouse", action="store_true", help="Já começa no modo mouse no ar.")
    parser.add_argument("--no-overlay", action="store_true", help="Sem o aviso flutuante na tela.")
    parser.add_argument("--panel", action="store_true", help="Abre o painel de gestos (câmera + mapa das telas) no canto.")
    parser.add_argument("--trace", type=Path, help="Grava os números de cada quadro (sem imagens) para calibrar.")
    parser.add_argument("--calibrate", action="store_true", help="Calibração guiada: mede cada pose e grava gestos_calibracao.json.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if args.calibrate:
        try:
            return run_calibration(args.camera)
        except CameraError as exc:
            print(exc)
            return 1
        except KeyboardInterrupt:
            print("Calibração cancelada; nada foi gravado.")
            return 1
    trace = args.trace.open("a", encoding="utf-8") if args.trace else None
    try:
        tracker = HandTracker()
        frames = webcam_frames(args.camera)
        engine = GestureEngine(
            frames,
            DryRunActions() if args.dry_run else DesktopActions(),
            tracker=tracker,
            overlay=None if args.no_overlay else Overlay(),
            emit=lambda event: logger.info("evento: %s", event),
            preview=args.preview,
            mouse=args.mouse,
            trace=trace,
            panel=GesturePanel(),
            show_panel=args.panel,
        )
        print("Gestos rodando. Mão aberta parada por ~1 s arma; Ctrl+C (ou q no preview) encerra.")
        engine.run(threading.Event())
    except CameraError as exc:
        print(exc)
        return 1
    except KeyboardInterrupt:
        pass
    finally:
        if trace is not None:
            trace.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
