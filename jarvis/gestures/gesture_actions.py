"""O que os gestos fazem no Windows: janelas entre monitores, abas do navegador e mouse no ar.

Reaproveita o pc_control (memória de posições para desfazer, processos protegidos, HUD) e o
win_desktop (monitores e janelas em pixels físicos). O monitor de destino de um arremesso sai
da geometria real dos monitores, nunca de números fixos: "para cima" é o monitor que está
fisicamente acima daquele onde a janela está agora.

Continua sendo um conjunto fechado de ações visíveis: mover, estender, minimizar, desfazer,
fechar (com as mesmas proteções da voz), trocar de aba e mover/clicar o mouse. Os gestos
personalizáveis (gestos.json) somam mídia, volume, layouts, abrir app/site e atalhos de
teclado, sempre pelas mesmas funções do pc_control que a voz usa.
"""

from __future__ import annotations

import ctypes
import logging
import math
import os
import sys
import time
from dataclasses import dataclass
from typing import Any

from jarvis.pc import win_desktop
from jarvis.gestures.gesture_map import relative_rect, uv_to_real
from jarvis.gestures.gesture_map import virtual_bounds as _virtual_bounds

logger = logging.getLogger("jarvis-gestures")

IS_WINDOWS = sys.platform == "win32"

DIRECTION_VECTORS = {"left": (-1, 0), "right": (1, 0), "up": (0, -1), "down": (0, 1)}
DIRECTION_LABELS = {"up": "de cima", "down": "de baixo", "left": "da esquerda", "right": "da direita"}
# Um monitor sem sobreposição com o atual só conta se estiver até este ângulo da direção pedida;
# não havendo nenhum, aceita uma diagonal mais aberta (o notebook fica "embaixo" do vertical,
# embora mais à direita).
MAX_DIAGONAL_DEGREES = 50.0
LOOSE_DIAGONAL_DEGREES = 72.0

VK_TAB = 0x09
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_W = 0x57
MEDIA_KEYS = {"play_pause": (0xB3, "Tocar/pausar."), "next": (0xB0, "Próxima faixa."), "previous": (0xB1, "Faixa anterior.")}
VOLUME_STEP = 5  # por degrau da pinça subindo/descendo
BOUNDS_CACHE_SECONDS = 5.0


class GestureActionError(Exception):
    """A gesture that could not be carried out (message is shown on the overlay)."""


@dataclass(frozen=True)
class Target:
    window: win_desktop.Window
    monitor: win_desktop.Monitor | None
    browser: bool

    @property
    def title(self) -> str:
        return self.window.title.replace("​", "").strip()


# ───────────────────────── geometria ─────────────────────────


def _center(rect: tuple[int, int, int, int]) -> tuple[float, float]:
    left, top, right, bottom = rect
    return (left + right) / 2, (top + bottom) / 2


def _bounds(monitor: win_desktop.Monitor) -> tuple[int, int, int, int]:
    return monitor.left, monitor.top, monitor.right, monitor.bottom


def same_monitor(a: win_desktop.Monitor | None, b: win_desktop.Monitor | None) -> bool:
    return a is not None and b is not None and _bounds(a) == _bounds(b)


def _distance_to_rect(x: float, y: float, rect: tuple[int, int, int, int]) -> float:
    left, top, right, bottom = rect
    dx = max(left - x, 0.0, x - (right - 1))
    dy = max(top - y, 0.0, y - (bottom - 1))
    return math.hypot(dx, dy)


def neighbor_monitor(
    source: win_desktop.Monitor,
    direction: str,
    screens: list[win_desktop.Monitor],
    anchor: tuple[float, float] | None = None,
    bias: float = 0.0,
) -> win_desktop.Monitor | None:
    """Monitor physically next to `source` in `direction`, or None when there is none.

    `anchor` is where the window is (its center): throwing right from a tall monitor lands on
    the screen beside that height. `bias` (-1..1) is the sideways part of the hand movement, so a
    diagonal throw picks the screen on that side when two share the edge.
    """
    dx, dy = DIRECTION_VECTORS[direction]
    sx, sy = _center(_bounds(source))
    ax, ay = anchor if anchor is not None else (sx, sy)
    ax = min(max(ax, source.left), source.right - 1)
    ay = min(max(ay, source.top), source.bottom - 1)
    bias = max(-1.0, min(1.0, bias))

    # Ponto logo depois da borda na direção pedida, deslocado para o lado do viés.
    if dx:
        px = source.right if dx > 0 else source.left - 1
        py = ay + bias * source.height / 2
    else:
        py = source.bottom if dy > 0 else source.top - 1
        px = ax + bias * source.width / 2

    candidates: list[tuple[float, float, win_desktop.Monitor]] = []
    loose: list[tuple[float, float, win_desktop.Monitor]] = []
    for screen in screens:
        if same_monitor(screen, source):
            continue
        # Precisa estar além do centro do monitor atual, na direção pedida.
        if (dx > 0 and screen.left < sx) or (dx < 0 and screen.right > sx):
            continue
        if (dy > 0 and screen.top < sy) or (dy < 0 and screen.bottom > sy):
            continue
        if dx:
            overlap = min(screen.bottom, source.bottom) - max(screen.top, source.top)
        else:
            overlap = min(screen.right, source.right) - max(screen.left, source.left)
        item = (_distance_to_rect(px, py, _bounds(screen)), -max(overlap, 0), screen)
        if overlap <= 0:
            cx, cy = _center(_bounds(screen))
            angle = math.degrees(math.atan2(abs((cy - sy) * dx - (cx - sx) * dy), (cx - sx) * dx + (cy - sy) * dy))
            if angle > MAX_DIAGONAL_DEGREES:
                if angle <= LOOSE_DIAGONAL_DEGREES:
                    loose.append(item)
                continue
        candidates.append(item)
    best = candidates or loose
    if not best:
        return None
    return min(best, key=lambda item: (item[0], item[1]))[2]


def monitor_label(screen: win_desktop.Monitor, screens: list[win_desktop.Monitor]) -> str:
    """Name of a monitor by where it physically is: 'monitor de cima', 'monitor vertical'..."""
    if screen.height > screen.width:
        return "monitor vertical"
    others = [other for other in screens if not same_monitor(other, screen) and other.width >= other.height]
    for other in others:
        overlap = min(other.right, screen.right) - max(other.left, screen.left)
        if overlap > 0 and other.top >= screen.bottom - 64:
            return "monitor de cima"
        if overlap > 0 and other.bottom <= screen.top + 64:
            return "monitor de baixo"
    for other in others:
        overlap = min(other.bottom, screen.bottom) - max(other.top, screen.top)
        if overlap > 0 and other.left >= screen.right - 64:
            return "monitor da esquerda"
        if overlap > 0 and other.right <= screen.left + 64:
            return "monitor da direita"
    return "monitor principal" if screen.primary else f"monitor {screen.number}"


def describe_direction(direction: str) -> str:
    return f"monitor {DIRECTION_LABELS[direction]}"


def throw_bias(direction: str, vector: tuple[float, float]) -> float:
    """Sideways share of the hand movement (positive = down for left/right, right for up/down)."""
    vx, vy = vector
    main, side = (vx, vy) if direction in ("left", "right") else (vy, vx)
    if abs(main) < 1e-6:
        return 0.0
    return max(-1.0, min(1.0, side / abs(main)))


# ───────────────────────── entrada (mouse e teclado) ─────────────────────────


if IS_WINDOWS:
    from ctypes import wintypes

    _ULONG_PTR = ctypes.c_size_t

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", _ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", _ULONG_PTR),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
KEYEVENTF_KEYUP = 0x0002


class Win32Input:
    """Cursor and keys through SetCursorPos/SendInput, in physical pixels.

    SetCursorPos with per-monitor DPI awareness takes real pixel coordinates, including the
    negative x of a monitor to the left of the main one (pyautogui gets those wrong).
    """

    def __init__(self) -> None:
        self._user32 = ctypes.WinDLL("user32", use_last_error=True) if IS_WINDOWS else None
        if self._user32 is not None:
            self._user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
            self._user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
            self._user32.SendInput.restype = wintypes.UINT

    def move(self, x: int, y: int) -> None:
        if self._user32 is None:
            return
        with win_desktop.physical_pixels():
            self._user32.SetCursorPos(int(x), int(y))

    def _send(self, *inputs: Any) -> None:
        if self._user32 is None or not inputs:
            return
        array = (_INPUT * len(inputs))(*inputs)
        self._user32.SendInput(len(inputs), ctypes.byref(array), ctypes.sizeof(_INPUT))

    def button(self, down: bool) -> None:
        if self._user32 is None:
            return
        flags = MOUSEEVENTF_LEFTDOWN if down else MOUSEEVENTF_LEFTUP
        self._send(_INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=_MOUSEINPUT(0, 0, 0, flags, 0, 0))))

    def keys(self, *codes: int) -> None:
        """Press a shortcut (e.g. Ctrl+W): keys down in order, then up in reverse."""
        if self._user32 is None:
            return
        down = [_INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=_KEYBDINPUT(code, 0, 0, 0, 0))) for code in codes]
        up = [
            _INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=_KEYBDINPUT(code, 0, KEYEVENTF_KEYUP, 0, 0)))
            for code in reversed(codes)
        ]
        self._send(*down, *up)


# ───────────────────────── janelas ─────────────────────────


def _foreground_hwnd() -> int:
    if not IS_WINDOWS:
        return 0
    return int(ctypes.windll.user32.GetForegroundWindow() or 0)


def _window_exists(hwnd: int) -> bool:
    return bool(IS_WINDOWS and ctypes.windll.user32.IsWindow(hwnd))


def _is_maximized(hwnd: int) -> bool:
    return bool(IS_WINDOWS and ctypes.windll.user32.IsZoomed(hwnd))


def _is_minimized(hwnd: int) -> bool:
    return bool(IS_WINDOWS and ctypes.windll.user32.IsIconic(hwnd))


def _pc() -> Any:
    """pc_control, imported lazily: it pulls the LiveKit agent framework."""
    from jarvis.pc import pc_control

    return pc_control


class DesktopActions:
    """Window, tab and mouse actions for the gesture engine (one instance per engine)."""

    def __init__(self, input_device: Win32Input | None = None) -> None:
        self.input = input_device or Win32Input()
        self.own_pids = {os.getpid()}
        self._bounds: tuple[int, int, int, int] | None = None
        self._bounds_at = 0.0

    # ── alvo ──

    def grab(self) -> Target | None:
        """The window in focus (or the topmost app window when focus is on the desktop or on us)."""
        pc = _pc()
        windows = [w for w in win_desktop.windows() if w.pid not in self.own_pids]
        if not windows:
            return None
        foreground = _foreground_hwnd()
        window = next((w for w in windows if w.hwnd == foreground), None)
        window = window or next((w for w in windows if not _is_minimized(w.hwnd)), None)
        if window is None:
            return None
        rect = win_desktop.window_rect(window.hwnd)
        monitor = win_desktop.monitor_for_rect(rect, win_desktop.monitors())
        return Target(window=window, monitor=monitor, browser=window.process in pc.BROWSER_PROCESSES)

    def focus_monitor(self) -> win_desktop.Monitor | None:
        """Monitor the user is most likely looking at (where the window in focus is)."""
        target = self.grab()
        return target.monitor if target else None

    def cursor_monitor(self) -> win_desktop.Monitor | None:
        if not IS_WINDOWS:
            return None
        point = wintypes.POINT()
        with win_desktop.physical_pixels():
            ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
        return win_desktop.monitor_for_rect((point.x, point.y, point.x + 1, point.y + 1), win_desktop.monitors())

    def destination(self, target: Target, direction: str, vector: tuple[float, float]) -> win_desktop.Monitor | None:
        screens = win_desktop.monitors()
        rect = win_desktop.window_rect(target.window.hwnd)
        source = win_desktop.monitor_for_rect(rect, screens) or target.monitor
        if source is None:
            return None
        return neighbor_monitor(source, direction, screens, anchor=_center(rect), bias=throw_bias(direction, vector))

    def aim(self, target: Target, direction: str, vector: tuple[float, float]) -> str | None:
        """Label of the monitor a release would send the window to (None when there is none)."""
        screen = self.destination(target, direction, vector)
        return monitor_label(screen, win_desktop.monitors()) if screen else None

    # ── ações ──

    def throw(self, target: Target, direction: str, vector: tuple[float, float]) -> str:
        if not _window_exists(target.window.hwnd):
            raise GestureActionError("A janela fechou antes de eu movê-la.")
        screen = self.destination(target, direction, vector)
        if screen is None:
            raise GestureActionError(f"Não há {describe_direction(direction)}.")
        _pc()._remember_position(target.window.hwnd)
        win_desktop.move_to_monitor(target.window.hwnd, screen)
        landed = win_desktop.window_monitor(target.window.hwnd)
        if not same_monitor(landed, screen):
            raise GestureActionError(f"Tentei levar '{target.title}', mas ela não saiu do lugar.")
        return f"'{target.title}' → {monitor_label(screen, win_desktop.monitors())}."

    def drop(self, target: Target, screen: win_desktop.Monitor) -> str:
        """Painel de gestos: solta a janela em `screen`, na mesma posição relativa que tinha."""
        hwnd = target.window.hwnd
        if not _window_exists(hwnd):
            raise GestureActionError("A janela fechou antes de eu movê-la.")
        screens = win_desktop.monitors()
        rect = win_desktop.window_rect(hwnd)
        source = win_desktop.monitor_for_rect(rect, screens) or target.monitor
        if same_monitor(source, screen):
            raise GestureActionError(f"'{target.title}' já está nesse monitor.")
        _pc()._remember_position(hwnd)
        maximized = _is_maximized(hwnd)
        if maximized or source is None:
            win_desktop.move_to_monitor(hwnd, screen, maximize=maximized or None)
        else:
            win_desktop.place_window(hwnd, relative_rect(rect, source.work, screen.work))
        landed = win_desktop.window_monitor(hwnd)
        if not same_monitor(landed, screen):
            raise GestureActionError(f"Tentei levar '{target.title}', mas ela não saiu do lugar.")
        return f"'{target.title}' → {monitor_label(screen, screens)}."

    def maximize(self, target: Target) -> str:
        """'Estender': maximize the window, or restore it when it already is maximized."""
        hwnd = target.window.hwnd
        if not _window_exists(hwnd):
            raise GestureActionError("A janela fechou.")
        if _is_maximized(hwnd):
            win_desktop.show_window(hwnd, win_desktop.SW_RESTORE)
            return f"'{target.title}' restaurada."
        _pc()._remember_position(hwnd)
        win_desktop.show_window(hwnd, win_desktop.SW_MAXIMIZE)
        win_desktop.bring_to_front(hwnd)
        return f"'{target.title}' estendida."

    def minimize(self) -> str:
        target = self.grab()
        if target is None:
            raise GestureActionError("Nenhuma janela em foco para minimizar.")
        _pc()._remember_position(target.window.hwnd)
        win_desktop.show_window(target.window.hwnd, win_desktop.SW_MINIMIZE)
        return f"'{target.title}' minimizada."

    def undo(self) -> str:
        """Put back the window moved last (by gesture or by voice), where it was before."""
        pc = _pc()
        for hwnd in reversed(list(pc.MEMORY.positions)):
            if not _window_exists(hwnd):
                pc.MEMORY.positions.pop(hwnd, None)
                continue
            stack = pc.MEMORY.positions[hwnd]
            saved = stack.pop()
            if not stack:
                del pc.MEMORY.positions[hwnd]
            win_desktop.restore_placement(hwnd, saved.placement)
            title = win_desktop.window_title(hwnd) or "janela"
            return f"'{title}' voltou para onde estava."
        raise GestureActionError("Nada para desfazer.")

    def close(self, target: Target) -> str:
        """Close the window in focus; in a browser only the active tab (never the HUD tab)."""
        pc = _pc()
        window = target.window
        if not _window_exists(window.hwnd):
            raise GestureActionError("A janela já fechou.")
        if target.browser:
            if not win_desktop.bring_to_front(window.hwnd):
                raise GestureActionError("O Windows não deixou focar o navegador.")
            title = pc._active_title()
            if pc.HUD_TITLE in title:
                raise GestureActionError("A aba ativa é o HUD do Jarvis: essa eu não fecho por gesto.")
            self.input.keys(VK_CONTROL, VK_W)
            pc._forget_media_tab(title)
            return f"Fechei a aba '{title}'."
        protected = pc.PROTECTED_PROCESSES | pc._jarvis_ancestor_names()
        if window.process in protected or window.pid in self.own_pids or pc.HUD_TITLE in window.title:
            raise GestureActionError("Essa janela é do sistema ou do próprio Jarvis: não fecho.")
        win_desktop.close_window(window.hwnd)
        return f"Pedi para fechar '{target.title}'."

    def tab(self, step: int) -> str:
        target = self.grab()
        if target is None or not target.browser:
            raise GestureActionError("A janela em foco não é um navegador.")
        if _foreground_hwnd() != target.window.hwnd and not win_desktop.bring_to_front(target.window.hwnd):
            raise GestureActionError("O Windows não deixou focar o navegador.")
        if step > 0:
            self.input.keys(VK_CONTROL, VK_TAB)
            return "Próxima aba."
        self.input.keys(VK_CONTROL, VK_SHIFT, VK_TAB)
        return "Aba anterior."

    def to_screen(self, target: Target, number: int) -> str:
        """Send the grabbed window to screen `number` (as in the Windows 'Identify')."""
        pc = _pc()
        if not _window_exists(target.window.hwnd):
            raise GestureActionError("A janela fechou antes de eu movê-la.")
        screen = pc._screen_numbered(number)
        if screen is None:
            raise GestureActionError(f"Não há tela {number}.")
        message = pc._move_window(target.window, screen)
        if "Tentei" in message:
            raise GestureActionError(message)
        return message

    # ── gestos personalizáveis ──

    def media(self, action: str) -> str:
        code, message = MEDIA_KEYS[action]
        self.input.keys(code)
        return message

    def volume(self, action: str) -> str:
        level = _pc_call(_pc().change_volume, action, VOLUME_STEP)
        if action == "mute":
            return "Som silenciado."
        if action == "unmute":
            return f"Som reativado em {level}%."
        return f"Volume em {level}%."

    def focus_window(self, action: str) -> str:
        """Maximize, restore or minimize the window in focus (two hands apart/together)."""
        target = self.grab()
        if target is None:
            raise GestureActionError("Nenhuma janela em foco.")
        hwnd = target.window.hwnd
        if action == "minimize":
            _pc()._remember_position(hwnd)
            win_desktop.show_window(hwnd, win_desktop.SW_MINIMIZE)
            return f"'{target.title}' minimizada."
        if action == "maximize":
            if _is_maximized(hwnd):
                return f"'{target.title}' já está estendida."
            return self.maximize(target)
        if not _is_maximized(hwnd):
            return f"'{target.title}' já está restaurada."
        win_desktop.show_window(hwnd, win_desktop.SW_RESTORE)
        return f"'{target.title}' restaurada."

    def show_desktop(self) -> str:
        return _pc_call(_pc().show_desktop)

    def layout(self, name: str) -> str:
        return _pc_call(_pc().apply_layout, name)

    def launch(self, name: str) -> str:
        return _pc_call(_pc().launch_app, name)

    def site(self, target: str) -> str:
        pc = _pc()
        label, url = _pc_call(pc.resolve_site, target)
        return _pc_call(pc.open_url, label, url, None)

    def shortcut(self, codes: tuple[int, ...], label: str) -> str:
        """Press a shortcut already checked by gesture_mapping (never one that closes or types)."""
        self.input.keys(*codes)
        return f"Apertei {label}."

    # ── mouse no ar ──

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        """Rectangle around every monitor (x is negative when a monitor sits left of the main one)."""
        now = time.monotonic()
        if self._bounds is None or now - self._bounds_at > BOUNDS_CACHE_SECONDS:
            screens = win_desktop.monitors()
            if screens:
                self._bounds = _virtual_bounds(screens)
                self._bounds_at = now
        return self._bounds or (0, 0, 1920, 1080)

    def mouse_move(self, u: float, v: float) -> None:
        self.input.move(*uv_to_real(u, v, self.virtual_bounds()))

    def mouse_down(self) -> None:
        self.input.button(True)

    def mouse_up(self) -> None:
        self.input.button(False)

    def click(self) -> None:
        self.input.button(True)
        self.input.button(False)


def _pc_call(func: Any, *args: Any) -> Any:
    """pc_control errors become overlay messages."""
    try:
        return func(*args)
    except _pc().PCControlError as exc:
        raise GestureActionError(str(exc)) from None


class DryRunActions(DesktopActions):
    """Reads the real windows and monitors but changes nothing (for `gestures.py --dry-run`)."""

    def throw(self, target: Target, direction: str, vector: tuple[float, float]) -> str:
        screen = self.destination(target, direction, vector)
        if screen is None:
            raise GestureActionError(f"Não há {describe_direction(direction)}.")
        return f"(simulação) '{target.title}' → {monitor_label(screen, win_desktop.monitors())}."

    def drop(self, target: Target, screen: win_desktop.Monitor) -> str:
        if same_monitor(target.monitor, screen):
            raise GestureActionError(f"'{target.title}' já está nesse monitor.")
        return f"(simulação) '{target.title}' → {monitor_label(screen, win_desktop.monitors())}, na mesma posição relativa."

    def maximize(self, target: Target) -> str:
        return f"(simulação) estender '{target.title}'."

    def minimize(self) -> str:
        target = self.grab()
        return f"(simulação) minimizar '{target.title if target else '?'}'."

    def undo(self) -> str:
        return "(simulação) desfazer o último movimento."

    def close(self, target: Target) -> str:
        what = "a aba ativa de" if target.browser else "a janela"
        return f"(simulação) fechar {what} '{target.title}'."

    def tab(self, step: int) -> str:
        return "(simulação) próxima aba." if step > 0 else "(simulação) aba anterior."

    def to_screen(self, target: Target, number: int) -> str:
        return f"(simulação) '{target.title}' → tela {number}."

    def media(self, action: str) -> str:
        return f"(simulação) {MEDIA_KEYS[action][1].lower()}"

    def volume(self, action: str) -> str:
        return f"(simulação) volume: {action}."

    def focus_window(self, action: str) -> str:
        target = self.grab()
        return f"(simulação) {action} '{target.title if target else '?'}'."

    def show_desktop(self) -> str:
        return "(simulação) mostrar a área de trabalho."

    def layout(self, name: str) -> str:
        return f"(simulação) aplicar o layout '{name}'."

    def launch(self, name: str) -> str:
        return f"(simulação) abrir {name}."

    def site(self, target: str) -> str:
        return f"(simulação) abrir o site {target}."

    def shortcut(self, codes: tuple[int, ...], label: str) -> str:
        return f"(simulação) apertar {label}."

    def mouse_move(self, u: float, v: float) -> None:
        return None

    def mouse_down(self) -> None:
        return None

    def mouse_up(self) -> None:
        return None

    def click(self) -> None:
        return None
