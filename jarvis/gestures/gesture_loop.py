"""Gestos: o motor (GestureEngine), que junta câmera, detector, máquina de estados, ações, aviso flutuante, painel e HUD, e o desenho da janela de preview."""

from __future__ import annotations

import dataclasses
import logging
import queue
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal

import numpy as np

from jarvis.gestures import gesture_actions
from jarvis.gestures import gesture_mapping
from jarvis.gestures.gesture_actions import GestureActionError, Target, describe_direction, monitor_label
from jarvis.gestures.gesture_camera import (
    ACTION_LABELS,
    AIM_LINGER_S,
    FLASH_SECONDS,
    FOCUS_CACHE_SECONDS,
    HANDS_STREAM_HZ,
    HINT_ARMED,
    HINT_GRAB,
    HINT_MAP,
    HINT_MAP_GRAB,
    HINT_MOUSE,
    HINT_POINT,
    MIC,
    PANEL_CAMERA_WIDTH,
    HandTracker,
    _prepare,
    camera_covered,
)
from jarvis.gestures.gesture_engine import (
    Command,
    Filter2D,
    GestureMachine,
    Hand,
    Pose,
    State,
    Status,
    Tuning,
    classify,
    hand_row,
)
from jarvis.gestures.gesture_map import MapDrag, MapWindow, PanelFrame, uv_to_real, virtual_bounds, window_at
from jarvis.gestures.gesture_mapping import Binding
from jarvis.gestures.gesture_overlay import Overlay, OverlayView
from jarvis.pc import win_desktop

logger = logging.getLogger("jarvis-gestures")

class GestureEngine:
    """Frames → hand → commands → desktop actions, with overlay and events.

    Host-agnostic: give it any iterator of BGR frames (webcam, camera hub, a test list) and an
    actions object. run(stop_event) blocks until the frames end or stop_event is set.
    """

    def __init__(
        self,
        frames: Iterable[np.ndarray],
        actions: Any,
        *,
        tracker: Any | None = None,
        overlay: Overlay | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
        tuning: Tuning | None = None,
        clock: Callable[[], float] = time.monotonic,
        preview: bool = False,
        armed: bool = False,
        mouse: bool = False,
        on_ready: Callable[[], None] | None = None,
        trace: Any | None = None,
        bindings: Callable[[str], Binding | None] = gesture_mapping.binding_for,
        mic: Callable[[], str] | None = None,
        panel: Any | None = None,
        show_panel: bool = False,
        stream_hands: Callable[[], bool] | None = None,
    ) -> None:
        self.frames = frames
        self.actions = actions
        self.tracker = tracker
        self.overlay = overlay
        self.emit = emit or (lambda _event: None)
        self.machine = GestureMachine(tuning or Tuning.load())  # gestos_calibracao.json, se existir
        self.clock = clock
        self.preview = preview
        self.on_ready = on_ready
        self.trace = trace  # arquivo para números de calibração (nunca imagens)
        self.calibrated = self.machine.tuning != Tuning()  # limiares pessoais em uso
        self.bindings = bindings
        self.mic = mic or MIC.toggle
        self.fps = 0.0
        self.hand: Hand | None = None
        self._requests: queue.Queue[str] = queue.Queue()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gesture-action")
        self._target: Target | None = None
        self._aim: tuple[str | None, str | None] = (None, None)  # (direção, monitor de destino)
        self._flash: tuple[str, str, float] | None = None
        self._focus: tuple[Any, float] | None = None
        self._last_t: float | None = None
        self._stopping = False
        # Painel de gestos (câmera + mapa das telas): cursor da mão no mapa e janela arrastada.
        self.panel = panel
        self._map_filter = Filter2D(min_cutoff=0.8, beta=4.0)
        self._map_cursor: tuple[float, float] | None = None
        self._hover: MapWindow | None = None
        self._drag: MapDrag | None = None
        self._mouse_uv: tuple[float, float] | None = None
        self._hand_release = False  # o quadro atual soltou a janela com a mão à vista (não perdeu a mão)
        self._marked: tuple[tuple[int, int], float] | None = None  # (ponto físico, até quando)
        # Painel Câmera do HUD aberto: a mão e o que o motor diz dela vão para lá.
        self.stream_hands = stream_hands or (lambda: False)
        self._hands_at: float | None = None
        self._hands_shown = False
        if armed:
            self.request("arm")
        if mouse:
            self.request("mouse_on")
        if show_panel:
            self.request("panel_on")

    def request(
        self,
        action: Literal[
            "arm", "disarm", "mouse_on", "mouse_off", "panel_on", "panel_off", "panel_toggle", "talk_on", "talk_off", "quit"
        ],
    ) -> None:
        """Thread-safe control (voice tool, preview keys); applied on the next frame."""
        self._requests.put(action)

    @property
    def status(self) -> Status:
        return self.machine.status(self.clock())

    @property
    def panel_visible(self) -> bool:
        return bool(self.panel is not None and self.panel.visible)

    def run(self, stop_event: threading.Event) -> None:
        owns_tracker = self.tracker is None
        self.tracker = self.tracker or HandTracker()
        if self.overlay:
            self.overlay.start()
        if self.panel is not None:
            self.panel.start()
        first = True
        try:
            for frame in self.frames:
                if stop_event.is_set() or self._stopping:
                    break
                if frame is None:
                    continue
                image = self.process(frame)
                if first:
                    first = False
                    if self.on_ready:
                        self.on_ready()
                if self.preview and not self._show_preview(image):
                    break
        finally:
            for command in self.machine.disarm(self.clock()):  # nunca deixa o botão do mouse preso
                if command.kind == "mouse_up":
                    self._dispatch(command, self.clock())
            self._emit("state", state="off")
            close = getattr(self.frames, "close", None)
            if callable(close):
                close()
            if owns_tracker and self.tracker is not None:
                self.tracker.close()
            if self.overlay:
                self.overlay.close()
            if self.panel is not None:
                self.panel.set_visible(False)
                self.panel.close()
            self._executor.shutdown(wait=True)
            if self.preview:
                import cv2

                cv2.destroyAllWindows()

    def process(self, frame: np.ndarray) -> np.ndarray:
        t = self.clock()
        if self._last_t is not None and t > self._last_t:
            self.fps = 0.9 * self.fps + 0.1 * (1.0 / (t - self._last_t)) if self.fps else 1.0 / (t - self._last_t)
        self._last_t = t
        self._apply_requests(t)
        image = _prepare(frame)
        self.hand = self.tracker.detect(image, t)
        holding = self.machine.state == State.GRAB
        others = self.tracker.other_hands() if self.hand is not None and hasattr(self.tracker, "other_hands") else []
        if others:
            commands = self.machine.step_pair(t, self.hand, others[0])
        else:
            commands = self.machine.step(t, self.hand)
        commands += self.machine.cover(t, self.hand is None and camera_covered(image))
        self._hand_release = holding and self.hand is not None and all(c.kind != "disarmed" for c in commands)
        self._update_map(t)
        for command in commands:
            self._dispatch(command, t)
        self._hand_release = False
        self._refresh_overlay(t)
        self._refresh_panel(image)
        self._stream_hands(t, others)
        if self.trace is not None:
            self._write_trace(t, commands)
        return image

    def _write_trace(self, t: float, commands: list[Command]) -> None:
        import json

        status = self.machine.status(t)
        row: dict[str, Any] = {"t": round(t, 3), "state": status.state.value, "pose": status.pose.value}
        if self.hand is not None:
            # "raw" é a pose do quadro (pontos suavizados); "pose" é a estável, depois da histerese.
            shape = self.machine.shape or classify(self.hand, self.machine.tuning)
            quality = self.machine.quality
            row["raw"] = shape.pose.value
            row["center"] = [round(value, 3) for value in shape.center]
            row.update({key: round(value, 3) for key, value in shape.metrics.items()})
            if quality is not None:
                row["quality"] = round(quality.value, 3)
                if quality.reason:
                    row["rejected"] = quality.reason
            row.update(hand_row(self.hand))  # pontos brutos: é o que o replay dos testes consome
        if commands:
            row["commands"] = [command.kind for command in commands if command.kind != "mouse_move"]
        print(json.dumps(row), file=self.trace, flush=True)

    # ── comandos ──

    def _apply_requests(self, t: float) -> None:
        while True:
            try:
                action = self._requests.get_nowait()
            except queue.Empty:
                return
            if action == "quit":
                self._stopping = True
                continue
            if action.startswith("panel_"):
                self._set_panel({"panel_on": True, "panel_off": False}.get(action, not self.panel_visible), t)
                continue
            if action.startswith("talk_"):
                self.machine.set_talking(t, action == "talk_on")
                continue
            commands = {
                "arm": lambda: self.machine.arm(t),
                "disarm": lambda: self.machine.disarm(t),
                "mouse_on": lambda: self.machine.set_mouse(t, True),
                "mouse_off": lambda: self.machine.set_mouse(t, False),
            }[action]()
            for command in commands:
                self._dispatch(command, t)

    def _dispatch(self, command: Command, t: float) -> None:
        kind = command.kind
        try:
            if kind == "mouse_move" and command.point:
                self._mouse_uv = command.point
                self.actions.mouse_move(*command.point)
            elif kind in ("mouse_down", "mouse_up", "click"):
                getattr(self.actions, kind)()
            elif kind == "grab":
                self._grab(t)
            elif kind == "panel":
                self._set_panel(not self.panel_visible, t)
            elif kind == "aim" and self._drag is not None:
                return  # no mapa o destino é a tela sob a mão, não a direção do movimento
            elif kind == "aim":
                label = None
                if command.direction and self._target is not None:
                    label = self.actions.aim(self._target, command.direction, command.vector)
                self._aim = (command.direction, label)
                self._emit("aim", direction=command.direction, target=label)
            elif kind in ("throw", "maximize", "cancel") and self._drag is not None:
                if kind != "cancel" or self._hand_release:
                    self._drop(t)
                else:
                    self._drag = None
                    self._dispatch(command, t)
            elif kind == "cancel":
                self._target = None
                self._aim = (None, None)
                self._flash = ("Cancelado", "info", t + 1.2)
                self._emit("cancel")
            elif kind in ("throw", "maximize", "close"):
                self._drag = None
                target, self._target = self._target, None
                self._aim = (None, None)
                if target is None:
                    return
                args = (target, command.direction, command.vector) if kind == "throw" else (target,)
                self._submit(kind, getattr(self.actions, kind), *args, title=target.title)
            elif kind in ("minimize", "undo"):
                self._submit(kind, getattr(self.actions, kind))
            elif kind == "tab":
                self._submit(kind, self.actions.tab, command.step)
            elif kind == "screen":
                target, self._target = self._target, None
                self._aim = (None, None)
                if target is not None:
                    self._submit(kind, self.actions.to_screen, target, command.step, title=target.title)
            elif kind == "gesture" and command.name:
                self._gesture(command.name)
            elif kind in ("armed", "disarmed", "mouse_on", "mouse_off"):
                state = {"armed": "armed", "disarmed": "idle", "mouse_on": "mouse", "mouse_off": "armed"}[kind]
                if kind == "disarmed":
                    self._target = None
                    self._drag = None
                logger.info("Gestos: %s", kind)
                self._emit("state", state=state)
        except Exception:
            logger.exception("Falha ao tratar o gesto '%s'.", kind)

    def _grab(self, t: float) -> None:
        hover = self._hover if self.panel_visible else None
        if hover is not None and self._map_cursor is not None:
            # Modo mapa: o punho pega a janela que está sob a mão no mapa, não a que está em foco.
            screens = self.panel.desktop().monitors
            source = win_desktop.monitor_for_rect(hover.rect, list(screens))
            self._drag = MapDrag(item=hover, source=source, grab_point=self._map_cursor)
            self._drag.update(self._map_cursor, screens)
            browser = hover.process in gesture_actions._pc().BROWSER_PROCESSES
            self._target = Target(window=hover.window, monitor=source, browser=browser)
            self._aim = (None, None)
            self._emit("grab", title=self._target.title, browser=browser, map=True)
            return
        target = self.actions.grab()
        if target is None:
            self.machine.abort(t)
            self._flash = ("Nenhuma janela em foco", "warn", t + FLASH_SECONDS)
            return
        self._target = target
        self._aim = (None, None)
        self._emit("grab", title=target.title, browser=target.browser)

    def _binding(self, gesture: str) -> Binding | None:
        try:
            return self.bindings(gesture)
        except Exception:
            logger.exception("Falha ao ler o gestos.json.")
            return None

    def _gesture(self, gesture: str) -> None:
        """A customizable gesture: run what gestos.json binds it to (nothing when unbound)."""
        binding = self._binding(gesture)
        if binding is None:
            logger.info("Gesto %s sem ação.", gesture)
            return
        actions = self.actions
        value = binding.value
        if binding.kind == "layout":
            call: tuple[Callable[..., str], tuple[Any, ...]] = (actions.layout, (value,))
        elif binding.kind == "app":
            call = (actions.launch, (value,))
        elif binding.kind == "site":
            call = (actions.site, (value,))
        elif binding.kind == "atalho":
            call = (actions.shortcut, (binding.keys, value))
        elif value in ("play_pause", "next", "previous"):
            call = (actions.media, (value,))
        elif value in ("volume_up", "volume_down", "mute", "unmute"):
            call = (actions.volume, ({"volume_up": "up", "volume_down": "down"}.get(value, value),))
        elif value in ("maximize", "restore", "minimize"):
            call = (actions.focus_window, (value,))
        elif value in ("next_tab", "previous_tab"):
            call = (actions.tab, (1 if value == "next_tab" else -1,))
        elif value == "mic_toggle":
            call = (self.mic, ())
        else:  # undo, show_desktop
            call = (getattr(actions, value), ())
        label = binding.label
        self._submit(gesture, call[0], *call[1], label=label[0].upper() + label[1:])

    def _drop(self, t: float) -> None:
        drag, self._drag = self._drag, None
        target, self._target = self._target, None
        self._aim = (None, None)
        if drag is None or target is None:
            return
        if not drag.moves or drag.dest is None:
            self._flash = ("Ficou no mesmo monitor", "info", t + 1.2)
            self._emit("cancel")
            return
        self._submit("drop", self.actions.drop, target, drag.dest, title=target.title)

    # ── apontar ──

    def _bounds(self) -> tuple[int, int, int, int]:
        bounds = getattr(self.actions, "virtual_bounds", None)
        return bounds() if callable(bounds) else virtual_bounds(win_desktop.monitors())

    def pointed_screen_point(self, max_age: float) -> tuple[int, int] | None:
        """Where the user pointed with the index finger in the last ``max_age`` s, in physical pixels."""
        point = self.machine.pointed_at(self.clock(), max_age)
        return uv_to_real(*point, self._bounds()) if point is not None else None

    def mark_point(self, point: tuple[int, int], seconds: float, title: str) -> None:
        """Hold the crosshair on ``point`` (physical pixels) for ``seconds``, e.g. before a click."""
        until = self.clock() + seconds
        self._marked = ((int(point[0]), int(point[1])), until)
        self._flash = (title, "armed", until)

    def _aim_point(self, t: float) -> tuple[int, int] | None:
        marked = self._marked
        if marked is not None and t < marked[1]:
            return marked[0]
        point = self.machine.aim(t, AIM_LINGER_S)
        return uv_to_real(*point, self._bounds()) if point is not None else None

    # ── painel de gestos (câmera + mapa das telas) ──

    def _set_panel(self, on: bool, t: float) -> None:
        if self.panel is None:
            self._flash = ("Painel de gestos indisponível", "warn", t + FLASH_SECONDS)
            return
        if on == self.panel.visible:
            return
        self.panel.set_visible(on)
        if not on:
            self._hover = None
            self._map_cursor = None
            if self._drag is not None:  # esconder o painel no meio do arrasto cancela
                self._drag = None
                self._target = None
                self.machine.abort(t)
        self._flash = ("Painel de gestos " + ("aberto" if on else "fechado"), "info", t + 1.2)
        logger.info("Painel de gestos %s.", "aberto" if on else "fechado")
        self._emit("panel", visible=on)

    def _update_map(self, t: float) -> None:
        """Move the hand cursor on the map (only with the panel open and outside the air mouse)."""
        state = self.machine.state
        shape = self.machine.shape
        if not self.panel_visible or state not in (State.ARMED, State.GRAB, State.CLOSE):
            self._map_cursor = None
            self._hover = None
            self._map_filter.reset()
            return
        if self.hand is None or shape is None:
            self._hover = None if self._drag is None else self._hover
            return
        px, py = self._map_filter(t, shape.pointer)
        x0, y0, x1, y1 = self.machine.tuning.mouse_box
        u = min(1.0, max(0.0, (px - x0) / (x1 - x0)))
        v = min(1.0, max(0.0, (py - y0) / (y1 - y0)))
        desktop = self.panel.desktop()
        self._map_cursor = point = uv_to_real(u, v, virtual_bounds(desktop.monitors))
        if self._drag is not None:
            self._drag.update(point, desktop.monitors)
        elif state == State.ARMED:
            self._hover = window_at(point, desktop.windows)

    def _refresh_panel(self, image: np.ndarray) -> None:
        if not self.panel_visible:
            return
        t = self.clock()
        status = self.machine.status(t)
        step = max(1, image.shape[1] // PANEL_CAMERA_WIDTH)
        camera = np.ascontiguousarray(image[::step, ::step, ::-1])  # BGR → RGB, cópia pequena
        mouse = None
        if status.state == State.MOUSE and self._mouse_uv is not None:
            mouse = uv_to_real(*self._mouse_uv, virtual_bounds(self.panel.desktop().monitors))
        hint = HINT_MOUSE if status.state == State.MOUSE else HINT_MAP
        self.panel.show(
            PanelFrame(
                view=self.view(t),
                state=status.state.value,
                camera=camera,
                hand=None if self.hand is None else np.array(self.hand.points[:, :2]),
                cursor=self._map_cursor,
                closed=status.state == State.GRAB,
                mouse=mouse,
                hover=self._hover.hwnd if self._hover is not None else None,
                drag=dataclasses.replace(self._drag) if self._drag is not None else None,
                fps=self.fps,
                hint=hint,
            )
        )

    def _stream_hands(self, t: float, others: list[Hand]) -> None:
        """The hands in the frame and what the engine makes of them, for the HUD's Câmera panel.

        Points are normalized to the mirrored frame (selfie view), flattened as x0, y0, x1, y1...
        A frame without hands goes once, so the HUD clears the drawing, and then nothing until a
        hand comes back.
        """
        if not self.stream_hands():
            self._hands_shown = False
            return
        visible = self.hand is not None
        if not visible and not self._hands_shown:
            return
        if self._hands_at is not None and visible and t - self._hands_at < 1.0 / HANDS_STREAM_HZ:
            return
        self._hands_at, self._hands_shown = t, visible
        status = self.machine.status(t)
        hands = [self.hand, *others] if self.hand is not None else []
        view = self.view(t)
        self._emit(
            "hands",
            hands=[[round(float(value), 3) for value in hand.points[:, :2].ravel()] for hand in hands],
            pose=status.pose.value,
            state=status.state.value,
            title=view.title if view else None,
            detail=view.detail if view else None,
            progress=round(view.progress, 2) if view and view.progress is not None else None,
            tone=view.tone if view else None,
            fps=round(self.fps),
        )

    def _submit(
        self, name: str, func: Callable[..., str], *args: Any, title: str | None = None, label: str | None = None
    ) -> None:
        self._flash = (f"{label or ACTION_LABELS[name]}…", "info", self.clock() + 5.0)

        def job() -> None:
            try:
                message, ok = func(*args), True
            except GestureActionError as exc:
                message, ok = str(exc), False
            except Exception:
                logger.exception("Falha na ação de gesto '%s'.", name)
                message, ok = "Algo deu errado nessa ação.", False
            self._flash = (message, "ok" if ok else "error", self.clock() + FLASH_SECONDS)
            logger.info("Gesto %s: %s", name, message)
            self._emit("action", action=name, ok=ok, message=message, title=title)

        self._executor.submit(job)

    def _emit(self, event: str, **data: Any) -> None:
        try:
            self.emit({"event": event, **data})
        except Exception:
            logger.debug("Falha ao emitir o evento de gesto '%s'.", event, exc_info=True)

    # ── overlay ──

    def view(self, t: float) -> OverlayView | None:
        """What the overlay should say right now (None hides it)."""
        status = self.machine.status(t)
        target = self._target
        if status.state == State.CLOSE and target is not None:
            what = "ABA" if target.browser else "JANELA"
            return OverlayView(f"FECHAR {what}? {target.title}", "segure o polegar para baixo · solte para cancelar", status.progress, "danger")
        if status.state == State.GRAB and target is not None and status.charging == "screen" and status.screen:
            return OverlayView(f"→ TELA {status.screen}", f"segure os dedos parados · {target.title}", status.progress, "armed")
        if status.state == State.GRAB and target is not None and self._drag is not None:
            drag = self._drag
            if drag.moves and drag.dest is not None:
                screens = list(self.panel.desktop().monitors) if self.panel is not None else []
                label = monitor_label(drag.dest, screens)
                return OverlayView(f"→ {label.upper()}", f"abra a mão para soltar · {target.title}", None, "armed")
            return OverlayView(f"SEGURANDO · {target.title}", HINT_MAP_GRAB, None, "info")
        if status.state == State.GRAB and target is not None:
            direction, label = self._aim
            if direction and label:
                return OverlayView(f"→ {label.upper()}", f"abra a mão para soltar · {target.title}", None, "armed")
            if direction:
                return OverlayView(f"Não há {describe_direction(direction)}", target.title, None, "warn")
            return OverlayView(f"SEGURANDO · {target.title}", HINT_GRAB, None, "info")
        if status.charging == "gesture" and status.gesture and (status.progress or 0) > 0.15:
            binding = self._binding(status.gesture)
            if binding is not None:
                info = gesture_mapping.GESTURES[status.gesture]
                return OverlayView(binding.label.upper(), f"{info.name} · segure para confirmar", status.progress, "armed")
        flash = self._flash
        if flash and t < flash[2]:
            return OverlayView(flash[0], "", None, flash[1])
        if status.state == State.MOUSE:
            if status.charging == "mouse_off":
                return OverlayView("SAINDO DO MOUSE…", "mantenha a palma parada", status.progress, "info")
            return OverlayView("MOUSE NO AR" + (" · ARRASTANDO" if status.dragging else ""), HINT_MOUSE, None, "info")
        if status.state == State.ARMED:
            if self.machine.pointing:
                return OverlayView("APONTANDO", HINT_POINT, None, "info")
            if status.charging == "mouse_on":
                return OverlayView("MOUSE NO AR…", "continue apontando", status.progress, "info")
            if status.charging == "panel":
                what = "FECHANDO" if self.panel_visible else "ABRINDO"
                return OverlayView(f"{what} O PAINEL…", "mantenha os dois dedos parados", status.progress, "info")
            if self._hover is not None:
                return OverlayView("GESTOS ATIVOS", f"punho: pegar '{self._hover.title}'", None, "armed")
            return OverlayView("GESTOS ATIVOS", HINT_ARMED, None, "armed")
        if status.charging == "arm" and (status.progress or 0) > 0.15:
            return OverlayView("ARMANDO GESTOS…", "mantenha a mão aberta parada", status.progress, "info")
        return None

    def _area(self, t: float) -> tuple[int, int, int, int] | None:
        monitor = None
        status = self.machine.status(t)
        if status.state in (State.GRAB, State.CLOSE) and self._target is not None:
            monitor = self._target.monitor
        else:
            if self._focus is None or t - self._focus[1] > FOCUS_CACHE_SECONDS:
                try:
                    probe = self.actions.cursor_monitor if status.state == State.MOUSE else self.actions.focus_monitor
                    self._focus = (probe(), t)
                except Exception:
                    self._focus = (None, t)
            monitor = self._focus[0]
        return tuple(monitor.work) if monitor is not None else None

    def _refresh_overlay(self, t: float) -> None:
        if self.overlay is None:
            return
        view = self.view(t)
        if view is not None and view.progress is not None:
            view = OverlayView(view.title, view.detail, round(view.progress * 50) / 50, view.tone)
        self.overlay.show(view, self._area(t) if view is not None else None)
        try:
            self.overlay.aim(self._aim_point(t))
        except Exception:
            logger.debug("Falha ao posicionar a mira.", exc_info=True)

    # ── preview ──

    def _show_preview(self, image: np.ndarray) -> bool:
        import cv2

        canvas = image.copy()
        draw_hand(canvas, self.hand)
        status = self.machine.status(self.clock())
        view = self.view(self.clock())
        lines = [
            f"estado: {status.state.value}   pose: {status.pose.value}   {self.fps:4.1f} fps",
            view.title if view else "mostre a mão aberta parada para armar",
        ]
        if self.hand is not None:
            shape = self.machine.shape or classify(self.hand, self.machine.tuning)
            fingers = " ".join(f"{name[:3]}:{'E' if shape.extended[name] else ('d' if shape.folded[name] else '-')}" for name in shape.extended)
            lines.append(f"{fingers}  pinça:{shape.pinch:.2f}")
            lines.append(confidence_line(self.machine.quality, shape.pose, status.pose))
        lines.append("calibração: pessoal" if self.calibrated else "calibração: padrão (python gestures.py --calibrate)")
        for row, text in enumerate(lines):
            y = 24 + row * 22
            cv2.putText(canvas, _ascii(text), (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 0), 3, cv2.LINE_AA)
            cv2.putText(canvas, _ascii(text), (10, y), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 230, 120), 1, cv2.LINE_AA)
        if status.progress is not None:
            width = canvas.shape[1] - 20
            cv2.rectangle(canvas, (10, canvas.shape[0] - 18), (10 + int(width * status.progress), canvas.shape[0] - 10), (0, 210, 255), -1)
        if self.hand is not None and self.machine.quality is not None:
            draw_confidence(canvas, self.machine.quality.value)
        cv2.imshow(PREVIEW_TITLE, cv2.resize(canvas, None, fx=1.5, fy=1.5))
        key = cv2.waitKey(1) & 0xFF
        if key in (ord("q"), 27) or cv2.getWindowProperty(PREVIEW_TITLE, cv2.WND_PROP_VISIBLE) < 1:
            return False
        if key == ord("a"):
            self.request("arm")
        elif key == ord("d"):
            self.request("disarm")
        elif key == ord("m"):
            self.request("mouse_off" if status.state == State.MOUSE else "mouse_on")
        elif key == ord("p"):
            self.request("panel_toggle")
        return True


PREVIEW_TITLE = "Jarvis - gestos (q sai, a arma, d desarma, m mouse, p painel)"

HAND_CONNECTIONS = (
    (0, 1), (1, 2), (2, 3), (3, 4), (0, 5), (5, 6), (6, 7), (7, 8), (5, 9), (9, 10), (10, 11), (11, 12),
    (9, 13), (13, 14), (14, 15), (15, 16), (13, 17), (0, 17), (17, 18), (18, 19), (19, 20),
)  # fmt: skip


def _ascii(text: str) -> str:
    """OpenCV's Hershey fonts only draw ASCII."""
    import unicodedata

    text = text.replace("→", "->").replace("↓", "v").replace("·", "|").replace("…", "...")
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def confidence_line(quality: Any, raw: Pose, stable: Pose) -> str:
    """Preview line: detector confidence, share of the hand in the frame, raw and stable pose."""
    if quality is None:
        return f"pose do quadro: {raw.value}   estável: {stable.value}"
    text = f"confiança {quality.score:.2f}  no quadro {quality.inside:.0%}  quadro: {raw.value}  estável: {stable.value}"
    if quality.reason:
        text += f"  DESCARTADO ({quality.reason})"
    return text


def draw_confidence(canvas: np.ndarray, value: float) -> None:
    """Vertical bar on the right edge: green when the frame is trusted, red when it is not."""
    import cv2

    height, width = canvas.shape[:2]
    top, bottom = 20, height - 30
    level = bottom - int((bottom - top) * max(0.0, min(1.0, value)))
    color = (80, 220, 80) if value >= 0.8 else ((0, 200, 255) if value >= 0.5 else (60, 60, 255))
    cv2.rectangle(canvas, (width - 18, top), (width - 8, bottom), (60, 60, 60), 1)
    cv2.rectangle(canvas, (width - 17, level), (width - 9, bottom - 1), color, -1)


def draw_hand(canvas: np.ndarray, hand: Hand | None) -> None:
    import cv2

    if hand is None:
        return
    height, width = canvas.shape[:2]
    points = [(int(x * width), int(y * height)) for x, y, _ in hand.points]
    for start, end in HAND_CONNECTIONS:
        cv2.line(canvas, points[start], points[end], (255, 200, 0), 2, cv2.LINE_AA)
    for index, point in enumerate(points):
        cv2.circle(canvas, point, 5 if index in (4, 8) else 3, (0, 255, 200), -1, cv2.LINE_AA)
