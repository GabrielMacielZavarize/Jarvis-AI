"""Reconhecimento de gestos das mãos: poses, suavização e máquina de estados.

Lógica pura, sem câmera, Win32 nem MediaPipe: recebe os 21 pontos de uma mão por quadro
(no formato do MediaPipe Hands, já espelhados como num espelho) e devolve comandos como
"pegar a janela", "jogar para cima" ou "fechar". Por isso tudo aqui é testável com mãos
sintéticas, sem webcam.

Coordenadas: x e y vão de 0 a 1 no quadro espelhado (x cresce para a direita da pessoa,
y para baixo). Distâncias e velocidades são medidas em "alturas de quadro", com x
multiplicado pela proporção do quadro, para que um movimento valha o mesmo nos dois eixos.

Proteções contra acidentes: nada acontece antes de "armar" (mão aberta parada ~1 s); cada
pose só vale depois de estável por alguns quadros e sai com menos (histerese); quadros ruins
(confiança baixa, mão saindo do quadro, salto de tamanho) são descartados; direções têm
histerese; depois de uma ação há um intervalo (cooldown); e repetir exige soltar a pose antes.
Armado sem uso por alguns segundos, ou sem a mão no quadro, ele desarma sozinho.

Precisão: os 21 pontos passam por um filtro One Euro antes da pose (tira o tremor sem atrasar
gestos rápidos) e as distâncias usam o tamanho da palma, para valer perto e longe da câmera. Os
limiares das poses ficam no Tuning; `python gestures.py --calibrate` mede os seus e os grava em
gestos_calibracao.json, que o Tuning.load() usa quando existe.

Gestos personalizáveis (OK, pinça subindo/descendo, rock, joinha, tapar a câmera, duas mãos)
saem como Command("gesture", name=...): o que cada um faz vem do gestos.json (gesture_mapping).
A única exceção ao "armar antes" é tapar a câmera, que não acontece sem querer.

Apontar: armado, com o indicador esticado, a máquina guarda para onde a mão aponta (o mesmo
mapeamento do mouse no ar) sem mexer no cursor. É o "aqui" do "Jarvis, explica isso aqui"
(pointed_at). Enquanto o usuário fala, apontar não liga o mouse no ar.
"""

from __future__ import annotations

import json
import math
from collections import deque
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

import numpy as np

from jarvis.gestures.gesture_poses import (
    CALIBRATED_FIELDS,
    CALIBRATION_FILE,
    CALIBRATION_VERSION,
    FINGER_COUNT,
    HOLD_GESTURES,
    PALM_POINTS,
    POINT_TRAIL_S,
    SPEED_WINDOW_S,
    Command,
    CustomTuning,
    Filter2D,
    Hand,
    LandmarkFilter,
    OneEuroFilter,
    Pose,
    Quality,
    Shape,
    State,
    Status,
    Tuning,
    anchors,
    classify,
    dominant_direction,
    hand_quality,
    is_ok_sign,
    palm_size,
    refine,
)

class GestureMachine:
    """Turns one hand per frame into commands. Call step() for every frame (hand=None when absent)."""

    def __init__(self, tuning: Tuning | None = None, custom: CustomTuning | None = None) -> None:
        self.tuning = tuning or Tuning()
        self.custom = custom or CustomTuning()
        self.state = State.IDLE
        self.pose = Pose.NONE
        self._pose_since = 0.0
        self._candidate = Pose.NONE
        self._candidate_since = 0.0
        self._candidate_frames = 0
        self._off_frames = 0  # quadros seguidos em que a pose bruta não é a estável
        tuning = self.tuning
        self._landmark_filter = LandmarkFilter(tuning.landmark_min_cutoff, tuning.landmark_beta)
        self._center_filter = Filter2D(tuning.center_min_cutoff, tuning.center_beta)
        self._pointer_filter = Filter2D(tuning.pointer_min_cutoff, tuning.pointer_beta)
        self._scale = 1.0  # tamanho da palma / reference_palm (perto da câmera > 1)
        self._last_palm: float | None = None
        self.quality: Quality | None = None  # do último quadro com mão (preview e trace)
        self._history: deque[tuple[float, float, float]] = deque()
        self._still_since = 0.0
        self._last_seen: float | None = None
        self._last_activity = 0.0
        self._cooldown_until = 0.0
        self._need_release = False
        self._rearm_blocked = False  # depois de desarmar, só rearma se a mão mudar de pose ou sair
        self._origin = (0.0, 0.0)
        self._grab_t = 0.0
        self._direction: str | None = None
        self._vector = (0.0, 0.0)
        self._grab_palm = 0.0
        self._close_t = 0.0
        self._pending_swipe: float | None = None
        self._tab_until = 0.0
        self._blocked: tuple[str, float] | None = None
        self._pinching = False
        self._pinch_t = 0.0
        self._dragging = False
        self._freeze_until = 0.0
        self._last_point: tuple[float, float] | None = None
        self._charging: tuple[str, float] | None = None
        self._shape: Shape | None = None
        self._charging_name: str | None = None
        self._fired_pose_since: float | None = None  # gesto de segurar já disparado nesta pose
        self._dial: tuple[float, float, bool, int, float] | None = None  # (pose desde, origem y, mexeu, último sentido, extremo)
        self._paired = False
        self._pair: deque[tuple[float, float]] = deque()
        self._lit_at: float | None = None
        self._cover: tuple[float, bool, bool] | None = None  # (desde, vale, disparou)
        self._panel_latched = False  # o painel já alternou com estes dois dedos: precisa soltar
        # Apontar sem mover o cursor: (quando, ponto 0..1 no desktop). _aimed segue a mão; _pointed
        # só muda com o dedo parado, então baixar a mão não arrasta o ponto escolhido.
        self._aimed: tuple[float, tuple[float, float]] | None = None
        self._pointed: tuple[float, tuple[float, float]] | None = None
        self._trail: deque[tuple[float, tuple[float, float]]] = deque()
        self._talking = False
        self._talk_end = -math.inf
        self._point_latched = False  # apontou falando: este indicador não vira mouse no ar

    @property
    def shape(self) -> Shape | None:
        """Shape of the last accepted frame (smoothed landmarks), for the preview and the trace."""
        return self._shape

    # ── controle externo (voz, teclado do preview) ──

    def arm(self, t: float) -> list[Command]:
        if self.state != State.IDLE:
            return []
        self._rearm_blocked = False
        self._enter(State.ARMED, t)
        return [Command("armed")]

    def disarm(self, t: float) -> list[Command]:
        if self.state == State.IDLE:
            return []
        out = self._release_mouse()
        if self.state in (State.GRAB, State.CLOSE):
            out.append(Command("cancel"))
        self._enter(State.IDLE, t)
        self._rearm_blocked = True
        out.append(Command("disarmed"))
        return out

    def set_mouse(self, t: float, on: bool) -> list[Command]:
        if on and self.state != State.MOUSE:
            out = self.arm(t) if self.state == State.IDLE else []
            if self.state in (State.GRAB, State.CLOSE):
                out.append(Command("cancel"))
            self._enter(State.MOUSE, t)
            return [*out, Command("mouse_on")]
        if not on and self.state == State.MOUSE:
            out = self._release_mouse()
            self._enter(State.ARMED, t)
            return [*out, Command("mouse_off")]
        return []

    def set_talking(self, t: float, talking: bool) -> None:
        """The user started/stopped speaking to Jarvis: pointing then means "aqui", not the air mouse."""
        if self._talking and not talking:
            self._talk_end = t
        self._talking = talking

    def pointed_at(self, t: float, max_age: float) -> tuple[float, float] | None:
        """Where the index finger pointed (0..1 across every screen), if within ``max_age`` seconds."""
        pointed = self._pointed
        if pointed is None or t - pointed[0] > max_age:
            return None
        return pointed[1]

    def aim(self, t: float, linger: float) -> tuple[float, float] | None:
        """Where the finger points right now (or up to ``linger`` s ago), for the crosshair."""
        aimed = self._aimed
        if self.state != State.ARMED or aimed is None or t - aimed[0] > linger:
            return None
        return aimed[1]

    @property
    def pointing(self) -> bool:
        """Pointing while talking: the finger marks the spot and the air mouse waits."""
        return self.state == State.ARMED and self.pose == Pose.POINT and self._point_latched

    def abort(self, t: float) -> None:
        """Give up the current grab/close (e.g. there was no window to act on)."""
        if self.state in (State.GRAB, State.CLOSE):
            self._need_release = True
            self._enter(State.ARMED, t)
            self._cooldown_until = t + self.tuning.cooldown_s

    def status(self, t: float) -> Status:
        charging = self._charging
        progress = None
        if self.state == State.CLOSE:
            charging = ("close", min(1.0, (t - self._close_t) / self.tuning.close_hold_s))
        gesture = self._charging_name if charging and charging[0] == "gesture" else None
        if charging is None and self._cover is not None and self._cover[1] and not self._cover[2]:
            held = t - self._cover[0]
            if held > 0.3:
                charging = ("gesture", min(1.0, held / self.custom.cover_hold_s))
                gesture = "tapar_camera"
        if charging:
            progress = charging[1]
        screen = None
        if charging and charging[0] == "screen":
            screen = FINGER_COUNT.get(self.pose)
        return Status(
            state=self.state,
            pose=self.pose,
            hand=self._last_seen is not None and t - self._last_seen <= self.tuning.lost_grace_s,
            charging=charging[0] if charging else None,
            progress=progress,
            direction=self._direction if self.state == State.GRAB else None,
            dragging=self._dragging,
            gesture=gesture,
            screen=screen,
        )

    # ── quadro a quadro ──

    def step(self, t: float, hand: Hand | None) -> list[Command]:
        out: list[Command] = []
        self._charging = None
        tuning = self.tuning
        fresh = self._last_seen is None or t - self._last_seen > tuning.lost_grace_s
        if hand is not None:
            # Quadro ruim (confiança baixa, mão saindo pela borda, palma que "pula" de tamanho)
            # vale como quadro sem mão: a tolerância lost_grace_s segura os curtos.
            self.quality = hand_quality(hand, tuning, None if fresh else self._last_palm)
            if not self.quality.ok:
                hand = None
        if hand is None:
            self._lost(t, out)
            return out

        if fresh or self._paired:
            self._paired = False
            self._landmark_filter.reset()
            self._center_filter.reset()
            self._pointer_filter.reset()
            self._history.clear()
            self._candidate = self.pose = Pose.NONE
            self._candidate_since = self._pose_since = self._still_since = t
            self._candidate_frames = self._off_frames = 0
        self._last_seen = t
        self._last_palm = palm_size(hand)

        # A pose sai dos pontos suavizados; centro e ponteiro saem dos brutos, que já têm o
        # próprio filtro (assim o mouse e os arremessos não somam o atraso de dois filtros).
        center, pointer = anchors(hand)
        shape = refine(replace(classify(self._landmark_filter(t, hand), tuning), center=center, pointer=pointer))
        self._shape = shape
        self._scale = min(1.6, max(0.6, shape.palm / tuning.reference_palm))
        if self._debounce(t, shape.pose):
            self._history.clear()
            self._still_since = t
            self._pending_swipe = None
            self._touch(t)
        cx, cy = self._center_filter(t, shape.center, self._scale)
        self._history.append((t, cx, cy))
        while self._history and t - self._history[0][0] > max(tuning.wipe_window_s, tuning.swipe_max_s) + 0.2:
            self._history.popleft()
        if self._speed(t) > tuning.still_speed * self._scale:
            self._still_since = t

        handler = {
            State.IDLE: self._idle,
            State.ARMED: self._armed,
            State.GRAB: self._grab,
            State.CLOSE: self._close,
            State.MOUSE: self._mouse,
        }[self.state]
        handler(t, shape, (cx, cy), out)
        if out:
            self._touch(t)
        return out

    # ── estados ──

    def _idle(self, t: float, shape: Shape, center: tuple[float, float], out: list[Command]) -> None:
        if self._rearm_blocked:
            if self.pose not in (Pose.OPEN, Pose.NONE):
                self._rearm_blocked = False
            return
        held = self._still_for(t)
        if self.pose == Pose.OPEN and held > 0.2:
            self._charging = ("arm", min(1.0, held / self.tuning.arm_hold_s))
            if held >= self.tuning.arm_hold_s:
                out.extend(self.arm(t))

    def _armed(self, t: float, shape: Shape, center: tuple[float, float], out: list[Command]) -> None:
        tuning = self.tuning
        if t - self._last_activity > tuning.idle_disarm_s:
            out.extend(self.disarm(t))
            return
        if self._need_release and self.pose not in (Pose.FIST, Pose.THUMB_DOWN, Pose.NONE):
            self._need_release = False
        if self.pose != Pose.TWO:
            self._panel_latched = False
        if self.pose != Pose.POINT:
            self._point_latched = False
        if self._pending_swipe is not None:
            if t - self._pending_swipe > tuning.swipe_settle_s:
                self._pending_swipe = None
            elif self._speed(t) < tuning.still_speed:
                self._pending_swipe = None
                self._after_action(t)
                out.append(Command("minimize", direction="down"))
            return
        if t < self._cooldown_until:
            return
        if self.pose in (Pose.FIST, Pose.THUMB_DOWN) and self._pose_since < self._cooldown_until:
            self._need_release = True  # fechou durante o intervalo: é a mão relaxando, não um gesto
        if self._custom_armed(t, shape, center, out):
            return

        if self.pose == Pose.FIST and not self._need_release and t - self._pose_since >= tuning.grab_confirm_s:
            self._enter(State.GRAB, t)
            self._origin = center
            self._grab_t = t
            self._grab_palm = shape.palm
            out.append(Command("grab"))
        elif self.pose == Pose.THUMB_DOWN and not self._need_release:
            self._enter(State.CLOSE, t)
            self._close_t = t
            out.append(Command("grab"))
        elif self.pose == Pose.OPEN:
            if self._wipe(t):
                self._history.clear()
                self._after_action(t)
                out.append(Command("undo"))
                return
            swipe = self._swipe(t)
            if swipe and swipe[0] == "down":
                self._pending_swipe = t
                self._history.clear()
        elif self.pose == Pose.TWO and t >= self._tab_until:
            swipe = self._swipe(t)
            if swipe and swipe[0] in ("left", "right"):
                direction = swipe[0]
                if self._blocked and self._blocked[0] == direction and t < self._blocked[1]:
                    return
                self._history.clear()
                self._tab_until = t + tuning.tab_cooldown_s
                opposite = "left" if direction == "right" else "right"
                self._blocked = (opposite, t + tuning.return_block_s)
                out.append(Command("tab", direction=direction, step=1 if direction == "right" else -1))
                self._panel_latched = True  # trocou de aba: estes dois dedos não abrem o painel
            elif not self._panel_latched:
                held = self._still_for(t)
                if held > 0.25:
                    self._charging = ("panel", min(1.0, held / tuning.panel_hold_s))
                    if held >= tuning.panel_hold_s:
                        self._panel_latched = True
                        self._touch(t)
                        out.append(Command("panel"))
        elif self.pose == Pose.POINT:
            self._track_point(t, shape)
            if self._point_latched or self._talking or t - self._talk_end < tuning.point_voice_tail_s:
                self._point_latched = True
                return
            held = self._still_for(t)
            if held > 0.25:
                self._charging = ("mouse_on", min(1.0, held / tuning.mouse_enter_s))
                if held >= tuning.mouse_enter_s:
                    self._enter(State.MOUSE, t)
                    out.append(Command("mouse_on"))

    def _grab(self, t: float, shape: Shape, center: tuple[float, float], out: list[Command]) -> None:
        tuning = self.tuning
        dx, dy = center[0] - self._origin[0], center[1] - self._origin[1]
        distance = math.hypot(dx, dy)
        self._vector = (dx, dy)

        if self.pose == Pose.THUMB_DOWN and self._direction is None:
            self._enter(State.CLOSE, t)
            self._close_t = t
            return

        # Distâncias proporcionais à mão: perto da câmera ela atravessa o quadro com pouco movimento.
        throw = max(tuning.throw_distance, tuning.throw_palms * self._grab_palm)
        if distance >= throw:
            direction: str | None = dominant_direction(dx, dy, self._direction)
        elif distance < throw * 0.7:
            direction = None
        else:
            direction = self._direction
        if direction != self._direction:
            self._direction = direction
            out.append(Command("aim", direction=direction, vector=(dx, dy)))

        # Janela pega + 1, 2 ou 3 dedos parados: manda para a tela com esse número.
        fingers = FINGER_COUNT.get(self.pose)
        if fingers and self._direction is None:
            held = self._still_for(t)
            self._charging = ("screen", min(1.0, held / self.custom.screen_pick_s))
            if held >= self.custom.screen_pick_s:
                out.append(Command("screen", step=fingers))
                self._after_action(t, cooldown=tuning.window_cooldown_s)
            return

        # Ao abrir a mão o polegar desencosta do indicador por último (fase de "pinça"): já é soltar.
        released = self.pose in (Pose.OPEN, Pose.TWO, Pose.POINT, Pose.THREE, Pose.THUMB_UP, Pose.PINCH, Pose.ROCK) or (
            self.pose == Pose.NONE and t - self._pose_since >= tuning.release_none_s
        )
        if released:
            if self._direction:
                out.append(Command("throw", direction=self._direction, vector=(dx, dy)))
            elif distance <= max(tuning.maximize_max_move, tuning.maximize_palms * self._grab_palm):
                out.append(Command("maximize"))
            else:
                out.append(Command("cancel"))
            self._after_action(t, cooldown=tuning.window_cooldown_s)
            return

        stuck = t - self._grab_t >= tuning.grab_cancel_s and self._still_for(t) >= 1.0
        if self.pose == Pose.FIST and self._direction is None and stuck:
            out.append(Command("cancel"))
            self._need_release = True
            self._after_action(t, cooldown=tuning.window_cooldown_s)

    def _close(self, t: float, shape: Shape, center: tuple[float, float], out: list[Command]) -> None:
        if self.pose != Pose.THUMB_DOWN:
            out.append(Command("cancel"))
            self._need_release = True
            self._enter(State.ARMED, t)
            return
        if t - self._close_t >= self.tuning.close_hold_s:
            out.append(Command("close"))
            self._need_release = True
            self._after_action(t, cooldown=self.tuning.cooldown_s * 1.5)

    def _desktop_point(self, t: float, shape: Shape) -> tuple[float, float]:
        """Base of the index finger → point 0..1 across every screen (mouse_box, like a trackpad)."""
        px, py = self._pointer_filter(t, shape.pointer, self._scale)
        x0, y0, x1, y1 = self.tuning.mouse_box
        return min(1.0, max(0.0, (px - x0) / (x1 - x0))), min(1.0, max(0.0, (py - y0) / (y1 - y0)))

    def _track_point(self, t: float, shape: Shape) -> None:
        point = self._desktop_point(t, shape)
        self._aimed = (t, point)
        self._trail.append((t, point))
        while t - self._trail[0][0] > POINT_TRAIL_S:
            self._trail.popleft()
        if self._still_for(t) < self.tuning.point_still_s:
            return
        # Os primeiros quadros de um movimento ainda parecem parados (a velocidade olha 0,15 s
        # para trás): o ponto apontado é o de antes disso, de quando o dedo estava mesmo parado.
        settled = [entry for entry in self._trail if self._still_since <= entry[0] <= t - SPEED_WINDOW_S]
        if settled:
            self._pointed = (t, settled[-1][1])

    def _mouse(self, t: float, shape: Shape, center: tuple[float, float], out: list[Command]) -> None:
        tuning = self.tuning
        point = self._desktop_point(t, shape)

        # Clique: pinça ou fechar a mão (no teste real o Gabriel clicou fechando a mão).
        pressing = shape.pinch < tuning.pinch_on or self.pose == Pose.FIST
        closing = shape.pose == Pose.FIST or shape.pinch < tuning.closing_pinch
        if not self._pinching and pressing:
            self._pinching = True
            self._pinch_t = t
            self._freeze_until = t + tuning.click_freeze_s
        frozen = t < self._freeze_until or (closing and not self._pinching)
        if not frozen and (
            self._last_point is None
            or abs(point[0] - self._last_point[0]) + abs(point[1] - self._last_point[1]) > tuning.mouse_epsilon
        ):
            self._last_point = point
            out.append(Command("mouse_move", point=point))
        released = shape.pinch > tuning.pinch_off and self.pose != Pose.FIST and shape.pose != Pose.FIST
        if self._pinching and released:
            self._pinching = False
            out.append(Command("mouse_up" if self._dragging else "click"))
            self._dragging = False
        elif self._pinching and not self._dragging and t - self._pinch_t >= tuning.drag_after_s:
            self._dragging = True
            out.append(Command("mouse_down"))

        if self.pose == Pose.OPEN and not self._pinching:
            held = self._still_for(t)
            if held > 0.25:
                self._charging = ("mouse_off", min(1.0, held / tuning.mouse_exit_s))
                if held >= tuning.mouse_exit_s:
                    out.extend(self._release_mouse())
                    self._enter(State.ARMED, t)
                    self._need_release = False
                    self._cooldown_until = t + tuning.cooldown_s
                    out.append(Command("mouse_off"))

    def _lost(self, t: float, out: list[Command]) -> None:
        tuning = self.tuning
        self._pending_swipe = None
        if self._last_seen is None:
            return
        lost_for = t - self._last_seen
        if lost_for <= tuning.lost_grace_s:
            return
        self._rearm_blocked = False
        if self.state in (State.GRAB, State.CLOSE):
            out.append(Command("cancel"))
            self._need_release = False
            self._enter(State.ARMED, t)
            self._touch(t)
        elif self.state == State.MOUSE:
            out.extend(self._release_mouse())
            if lost_for > tuning.mouse_lost_s:
                self._enter(State.IDLE, t)
                out.extend([Command("mouse_off"), Command("disarmed")])
        elif self.state == State.ARMED and lost_for > tuning.lost_disarm_s:
            out.extend(self.disarm(t))

    # ── gestos personalizáveis ──

    def _custom_armed(self, t: float, shape: Shape, center: tuple[float, float], out: list[Command]) -> bool:
        """OK, pinça subindo/descendo, rock e joinha (armado). True quando a pose é deles."""
        if self.pose == Pose.PINCH:
            self._pinch_dial(t, shape, center, out)
            return True
        name = HOLD_GESTURES.get(self.pose)
        if name is None:
            return False
        if self._fired_pose_since != self._pose_since:
            held = self._still_for(t)
            if held > 0.2:
                self._charge(name, held / self.custom.hold_s)
            if held >= self.custom.hold_s:
                self._fire(t, name, out)
        return True

    def _pinch_dial(self, t: float, shape: Shape, center: tuple[float, float], out: list[Command]) -> None:
        """Pinça: subir/descer muda o volume degrau a degrau; o 👌 parado dispara 'ok'."""
        custom = self.custom
        if self._dial is None or self._dial[0] != self._pose_since or t - self._pose_since < custom.dial_arm_s:
            self._dial = (self._pose_since, center[1], False, 0, center[1])  # origem fresca até a pinça firmar
            return
        if self._fired_pose_since == self._pose_since:
            return  # já disparou o OK: só vale de novo depois de soltar
        since, origin, moved, last, extreme = self._dial
        step = max(custom.volume_step, custom.volume_step_palms * shape.palm)
        y = center[1]
        extreme = min(extreme, y) if last > 0 else max(extreme, y) if last < 0 else y
        rise = origin - y  # y cresce para baixo
        if last and rise * last < 0:
            rise = extreme - y  # inverteu o sentido: conta do ponto mais longe a que a mão chegou
        moved = moved or abs(rise) >= step * 0.5
        if abs(rise) >= step:
            origin = extreme = y
            last = 1 if rise > 0 else -1
            out.append(Command("gesture", name="pinca_sobe" if rise > 0 else "pinca_desce"))
        self._dial = (since, origin, moved, last, extreme)
        if not moved and is_ok_sign(shape):
            held = self._still_for(t)
            if held > 0.3:
                self._charge("ok", held / custom.ok_hold_s)
            if held >= custom.ok_hold_s:
                self._fire(t, "ok", out)

    def _charge(self, name: str, progress: float) -> None:
        self._charging = ("gesture", min(1.0, progress))
        self._charging_name = name

    def _fire(self, t: float, name: str, out: list[Command]) -> None:
        self._fired_pose_since = self._pose_since
        out.append(Command("gesture", name=name))
        self._cooldown_until = t + self.tuning.cooldown_s

    def step_pair(self, t: float, first: Hand, second: Hand) -> list[Command]:
        """Two hands in the frame: open palms moving apart or together (armed only)."""
        if self.state != State.ARMED or t < self._cooldown_until:
            self._pair.clear()
            return self.step(t, first)
        self._charging = None
        self._last_seen = t
        self._paired = True  # a mão única recomeça do zero depois (sem swipe falso)
        a, b = classify(first, self.tuning), classify(second, self.tuning)
        if a.pose != Pose.OPEN or b.pose != Pose.OPEN:
            self._pair.clear()
            return []
        custom = self.custom
        distance = math.hypot(a.center[0] - b.center[0], a.center[1] - b.center[1])
        self._pair.append((t, distance))
        while self._pair and t - self._pair[0][0] > custom.pair_window_s:
            self._pair.popleft()
        low = min(sample[1] for sample in self._pair)
        high = max(sample[1] for sample in self._pair)
        name = None
        if distance - low >= custom.pair_change and distance >= low * custom.pair_ratio:
            name = "maos_afastam"
        elif high - distance >= custom.pair_change and high >= distance * custom.pair_ratio:
            name = "maos_aproximam"
        if name is None:
            return []
        self._pair.clear()
        self._after_action(t)
        return [Command("gesture", name=name)]

    def cover(self, t: float, covered: bool) -> list[Command]:
        """Camera covered by the palm (dark, flat frame with no hand) for a moment: 'tapar_camera'.

        Only counts when the camera was showing a normal image and the hand appeared just before,
        so turning the lights off or starting with the lens shut does nothing. Works disarmed too.
        """
        if not covered:
            self._lit_at = t
            self._cover = None
            return []
        if self._cover is None:
            recent = self.custom.cover_recent_s
            valid = (
                self._lit_at is not None
                and t - self._lit_at <= 0.5
                and self._last_seen is not None
                and t - self._last_seen <= recent
            )
            self._cover = (t, valid, False)
        since, valid, fired = self._cover
        if valid and not fired and t - since >= self.custom.cover_hold_s:
            self._cover = (since, valid, True)
            return [Command("gesture", name="tapar_camera")]
        return []

    # ── auxiliares ──

    def _enter(self, state: State, t: float) -> None:
        self.state = state
        self._direction = None
        self._vector = (0.0, 0.0)
        self._pending_swipe = None
        self._touch(t)
        if state != State.MOUSE:
            self._pinching = False
            self._dragging = False
            self._last_point = None

    def _after_action(self, t: float, cooldown: float | None = None) -> None:
        if self.state != State.ARMED:
            self._enter(State.ARMED, t)
        self._cooldown_until = t + (self.tuning.cooldown_s if cooldown is None else cooldown)
        self._touch(t)

    def _release_mouse(self) -> list[Command]:
        out = [Command("mouse_up")] if self._dragging else []
        self._dragging = False
        self._pinching = False
        return out

    def _touch(self, t: float) -> None:
        self._last_activity = t

    def _debounce(self, t: float, pose: Pose) -> bool:
        """Update the stable pose with hysteresis; True when it changed.

        A new pose needs pose_enter_frames frames in a row (and stable_pose_s); the current one
        is let go after pose_exit_frames frames of something else, so letting go is quicker than
        taking a pose and a one-frame flicker changes nothing.
        """
        tuning = self.tuning
        if pose != self._candidate:
            self._candidate = pose
            self._candidate_since = t
            self._candidate_frames = 0
        self._candidate_frames += 1
        self._off_frames = 0 if pose == self.pose else self._off_frames + 1
        if (
            self._candidate != self.pose
            and self._candidate_frames >= tuning.pose_enter_frames
            and t - self._candidate_since >= tuning.stable_pose_s
        ):
            self.pose = self._candidate
            self._pose_since = self._candidate_since
            self._off_frames = 0
            return True
        if self.pose != Pose.NONE and self._off_frames >= tuning.pose_exit_frames:
            self.pose = Pose.NONE
            self._pose_since = t
            return True
        return False

    def _still_for(self, t: float) -> float:
        return t - max(self._still_since, self._pose_since)

    def _speed(self, t: float, window: float = SPEED_WINDOW_S) -> float:
        if len(self._history) < 2:
            return 0.0
        newest = self._history[-1]
        oldest = newest
        for sample in reversed(self._history):
            oldest = sample
            if newest[0] - sample[0] >= window:
                break
        dt = newest[0] - oldest[0]
        if dt <= 0:
            return 0.0
        return math.hypot(newest[1] - oldest[1], newest[2] - oldest[2]) / dt

    def _swipe(self, t: float) -> tuple[str, tuple[float, float]] | None:
        tuning = self.tuning
        recent = [sample for sample in self._history if t - sample[0] <= tuning.swipe_max_s]
        if len(recent) < 3:
            return None
        _, x1, y1 = recent[-1]
        start = max(recent[:-1], key=lambda sample: math.hypot(x1 - sample[1], y1 - sample[2]))
        dx, dy = x1 - start[1], y1 - start[2]
        distance = math.hypot(dx, dy)
        elapsed = max(t - start[0], 1e-3)
        scale = self._scale  # perto da câmera o mesmo gesto atravessa mais o quadro
        if distance < tuning.swipe_distance * scale or distance / elapsed < tuning.swipe_min_speed * scale:
            return None
        if abs(dx) >= 2 * abs(dy):
            return ("right" if dx > 0 else "left"), (dx, dy)
        if abs(dy) >= 2 * abs(dx):
            return ("down" if dy > 0 else "up"), (dx, dy)
        return None

    def _wipe(self, t: float) -> bool:
        """Side-to-side 'erase' motion (open palm): at least N strokes of a minimum size."""
        tuning = self.tuning
        xs = [sample[1] for sample in self._history if t - sample[0] <= tuning.wipe_window_s]
        if len(xs) < 4:
            return False
        amplitude = tuning.wipe_amplitude * self._scale
        pivot = extreme = xs[0]
        heading = 0
        strokes = 0
        for x in xs[1:]:
            if heading == 0:
                if abs(x - pivot) >= amplitude:
                    heading = 1 if x > pivot else -1
                    extreme = x
                    strokes = 1
            elif heading > 0:
                if x > extreme:
                    extreme = x
                elif extreme - x >= amplitude:
                    heading, pivot, extreme = -1, extreme, x
                    strokes += 1
            else:
                if x < extreme:
                    extreme = x
                elif x - extreme >= amplitude:
                    heading, pivot, extreme = 1, extreme, x
                    strokes += 1
        return strokes >= tuning.wipe_segments


# ───────────────────────── traces (python gestures.py --trace) ─────────────────────────


def hand_row(hand: Hand) -> dict[str, Any]:
    """The numbers of one detection as a trace stores them (never images)."""
    row: dict[str, Any] = {
        "points": np.round(np.asarray(hand.points, dtype=float), 4).tolist(),
        "aspect": round(float(hand.aspect), 4),
        "score": round(float(hand.score), 3),
    }
    if hand.world is not None:
        row["world"] = np.round(np.asarray(hand.world, dtype=float), 4).tolist()
    return row


def load_trace(lines: Iterable[str]) -> list[tuple[float, Hand | None]]:
    """Frames of a --trace file (JSON lines) back as (t, hand), to replay them in a GestureMachine.

    Rows without "points" are frames without a hand; rows without "t" (e.g. a {"expect": [...]}
    header) are skipped. Traces older than the "aspect"/"score" fields assume 16:9 and score 1.
    """
    frames: list[tuple[float, Hand | None]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if "t" not in row:
            continue
        hand = None
        if row.get("points") is not None:
            world = row.get("world")
            hand = Hand(
                points=np.asarray(row["points"], dtype=float),
                world=None if world is None else np.asarray(world, dtype=float),
                aspect=float(row.get("aspect", 16 / 9)),
                score=float(row.get("score", 1.0)),
            )
        frames.append((float(row["t"]), hand))
    return frames
