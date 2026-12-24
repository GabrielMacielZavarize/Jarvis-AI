"""Mouse e teclado (MOU-20): a entrada no Windows. SendInput, cursor, janela sob o mouse, campo em foco, digitação Unicode e o aviso de quando você assume o mouse."""

from __future__ import annotations

import ctypes
import logging
import math
import threading
import time
from dataclasses import dataclass

import psutil

from jarvis.pc import win_desktop
from jarvis.pc.computer_rules import (
    EXTENDED_VKS,
    GLIDE_SECONDS,
    GLIDE_STEPS,
    IS_WINDOWS,
    KEY_GAP_SECONDS,
    TAKEOVER_TOLERANCE_PX,
    TYPE_DELAY_SECONDS,
    VK_CODES,
    ComputerUseError,
    UserTookOver,
    WindowInfo,
)

logger = logging.getLogger("jarvis-mouse")

# ───────────────────────── Win32: SendInput, cursor, janelas ─────────────────────────

INPUT_MOUSE = 0

INPUT_KEYBOARD = 1

MOUSEEVENTF_LEFTDOWN = 0x0002

MOUSEEVENTF_LEFTUP = 0x0004

MOUSEEVENTF_RIGHTDOWN = 0x0008

MOUSEEVENTF_RIGHTUP = 0x0010

MOUSEEVENTF_MIDDLEDOWN = 0x0020

MOUSEEVENTF_MIDDLEUP = 0x0040

MOUSEEVENTF_WHEEL = 0x0800

MOUSEEVENTF_HWHEEL = 0x1000

KEYEVENTF_EXTENDEDKEY = 0x0001

KEYEVENTF_KEYUP = 0x0002

KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120

VK_ESCAPE = 0x1B

BUTTON_FLAGS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}

GA_ROOT = 2

GWL_STYLE = -16

ES_PASSWORD = 0x0020


@dataclass(frozen=True)
class KeyEvent:
    vk: int = 0
    scan: int = 0
    flags: int = 0


@dataclass(frozen=True)
class MouseEvent:
    flags: int
    data: int = 0


if IS_WINDOWS:
    from ctypes import wintypes

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    class _GUITHREADINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hwndActive", wintypes.HWND),
            ("hwndFocus", wintypes.HWND),
            ("hwndCapture", wintypes.HWND),
            ("hwndMenuOwner", wintypes.HWND),
            ("hwndMoveSize", wintypes.HWND),
            ("hwndCaret", wintypes.HWND),
            ("rcCaret", wintypes.RECT),
        ]


def _send_input(events: list[KeyEvent | MouseEvent]) -> None:
    """The only place that injects input into Windows (tests replace it)."""
    if not events:
        return
    array = (_INPUT * len(events))()
    for slot, event in zip(array, events):
        if isinstance(event, MouseEvent):
            slot.type = INPUT_MOUSE
            slot.mi = _MOUSEINPUT(0, 0, event.data & 0xFFFFFFFF, event.flags, 0, 0)
        else:
            slot.type = INPUT_KEYBOARD
            slot.ki = _KEYBDINPUT(event.vk, event.scan, event.flags, 0, 0)
    sent = ctypes.windll.user32.SendInput(len(events), array, ctypes.sizeof(_INPUT))
    if sent != len(events):
        raise ComputerUseError("O Windows bloqueou o mouse/teclado sintético (talvez uma janela de administrador esteja na frente).")


def _get_cursor() -> tuple[int, int]:
    point = wintypes.POINT()
    with win_desktop.physical_pixels():
        ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
    return (point.x, point.y)


def _set_cursor(x: int, y: int) -> None:
    # Coordenadas físicas: funciona com monitores de escalas diferentes e x/y negativos.
    with win_desktop.physical_pixels():
        ctypes.windll.user32.SetCursorPos(int(x), int(y))


def _escape_down() -> bool:
    return bool(ctypes.windll.user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)


def _process_name(pid: int) -> str:
    try:
        return psutil.Process(pid).name().lower()
    except psutil.Error:
        return ""


def window_info(hwnd: int) -> WindowInfo | None:
    if not hwnd:
        return None
    user32 = ctypes.windll.user32
    class_name = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, class_name, 256)
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return WindowInfo(
        hwnd=int(hwnd),
        title=win_desktop.window_title(hwnd),
        class_name=class_name.value,
        process=_process_name(pid.value),
    )


def window_at(x: int, y: int) -> WindowInfo | None:
    """Top-level window under a physical desktop point."""
    user32 = ctypes.windll.user32
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.restype = wintypes.HWND
    with win_desktop.physical_pixels():
        hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    root = user32.GetAncestor(hwnd, GA_ROOT) if hwnd else None
    return window_info(root or hwnd or 0)


def foreground_window() -> WindowInfo | None:
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    return window_info(user32.GetForegroundWindow() or 0)


@dataclass(frozen=True)
class FocusedField:
    name: str = ""
    is_password: bool = False


def _uia_focused_field() -> FocusedField | None:
    """Focused element via UI Automation: knows password inputs in browsers and modern apps."""
    import comtypes
    import comtypes.client

    comtypes.CoInitialize()
    try:

        def read() -> FocusedField:
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as uia  # type: ignore[import-not-found]

            automation = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
            element = automation.GetFocusedElement()
            return FocusedField(name=str(element.CurrentName or ""), is_password=bool(element.CurrentIsPassword))

        return read()  # as referências COM somem antes do CoUninitialize
    finally:
        comtypes.CoUninitialize()


def _win32_password_focus() -> bool:
    """Classic Win32 edit box with the ES_PASSWORD style."""
    user32 = ctypes.windll.user32
    info = _GUITHREADINFO()
    info.cbSize = ctypes.sizeof(info)
    if not user32.GetGUIThreadInfo(0, ctypes.byref(info)) or not info.hwndFocus:
        return False
    return bool(user32.GetWindowLongW(info.hwndFocus, GWL_STYLE) & ES_PASSWORD) and "edit" in (
        window_info(info.hwndFocus) or WindowInfo(0, "", "", "")
    ).class_name.lower()


def focused_field() -> FocusedField:
    try:
        uia = _uia_focused_field()
    except Exception:
        logger.debug("UI Automation indisponível para conferir o campo focado.", exc_info=True)
        uia = None
    field_now = uia or FocusedField()
    if not field_now.is_password and _win32_password_focus():
        field_now = FocusedField(name=field_now.name, is_password=True)
    return field_now


# ───────────────────────── movimentos visíveis ─────────────────────────


def _distance(a: tuple[int, int], b: tuple[int, int]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _ease(t: float) -> float:
    return t * t * (3 - 2 * t)


def glide_to(x: int, y: int, duration: float = GLIDE_SECONDS, steps: int = GLIDE_STEPS) -> None:
    """Slide the cursor to (x, y) where the user can follow it.

    If the cursor moves by itself between steps (the user grabbed the mouse) or ESC is
    held, raises UserTookOver. Each step re-reads the real position, so crossing the gap
    between monitors (where Windows clamps the cursor) is not mistaken for the user.
    """
    start = _get_cursor()
    last = start
    for step in range(1, steps + 1):
        now = _get_cursor()
        if _distance(now, last) > TAKEOVER_TOLERANCE_PX:
            raise UserTookOver("O senhor mexeu no mouse, então parei e deixei o controle com o senhor.")
        if _escape_down():
            raise UserTookOver("ESC pressionado: parei e deixei o controle com o senhor.")
        progress = _ease(step / steps)
        _set_cursor(round(start[0] + (x - start[0]) * progress), round(start[1] + (y - start[1]) * progress))
        last = _get_cursor()
        time.sleep(duration / steps)
    if _distance(_get_cursor(), (x, y)) > 3:
        raise ComputerUseError("O cursor não conseguiu chegar ao alvo (talvez fora de qualquer monitor).")


def click_here(button: str = "left", double: bool = False) -> None:
    down, up = BUTTON_FLAGS[button]
    _send_input([MouseEvent(down), MouseEvent(up)])
    if double:
        time.sleep(0.06)
        _send_input([MouseEvent(down), MouseEvent(up)])


def wheel(direction: str, notches: int) -> None:
    flags = MOUSEEVENTF_HWHEEL if direction in ("left", "right") else MOUSEEVENTF_WHEEL
    delta = WHEEL_DELTA if direction in ("up", "right") else -WHEEL_DELTA
    for _ in range(notches):
        _send_input([MouseEvent(flags, delta)])
        time.sleep(0.03)


def _key(vk: int, up: bool = False) -> KeyEvent:
    flags = (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0) | (KEYEVENTF_KEYUP if up else 0)
    return KeyEvent(vk=vk, flags=flags)


def combo_events(combo: str) -> list[KeyEvent]:
    """Press modifiers, tap the key, release modifiers in reverse order."""
    vks = [VK_CODES[name] for name in combo.split("+")]
    return [_key(vk) for vk in vks] + [_key(vk, up=True) for vk in reversed(vks)]


@dataclass(frozen=True)
class KeyStroke:
    """How a character is typed on the active keyboard layout: virtual key, scan code, Shift."""

    vk: int
    scan: int
    shift: bool


def text_events(char: str, stroke: KeyStroke | None = None) -> list[KeyEvent]:
    """Events for one character: a real key press when the layout has one, else Unicode.

    Apps with text services (the Windows 11 Notepad, for one) garble fast streams of pure
    Unicode events, so plain letters, digits and punctuation go as the physical key would.
    """
    if char == "\n":
        return [_key(0x0D), _key(0x0D, up=True)]
    if char == "\t":
        return [_key(0x09), _key(0x09, up=True)]
    if stroke is not None:
        press = [KeyEvent(vk=stroke.vk, scan=stroke.scan), KeyEvent(vk=stroke.vk, scan=stroke.scan, flags=KEYEVENTF_KEYUP)]
        return [_key(0x10), *press, _key(0x10, up=True)] if stroke.shift else press
    raw = char.encode("utf-16-le")
    units = [int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)]
    return [KeyEvent(scan=unit, flags=KEYEVENTF_UNICODE) for unit in units] + [
        KeyEvent(scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP) for unit in units
    ]


VK_CAPITAL = 0x14

MAPVK_VK_TO_VSC = 0

MAPVK_VK_TO_CHAR = 2


def _foreground_layout() -> int:
    """Keyboard layout (HKL) of the window that will receive the keys."""
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetKeyboardLayout.restype = ctypes.c_void_p
    thread = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
    return user32.GetKeyboardLayout(thread) or 0


def _stroke_for(char: str, layout: int) -> KeyStroke | None:
    """Real key for `char` on `layout`, or None (needs AltGr, is a dead key or has no key)."""
    if len(char) != 1 or char in "\n\t":
        return None
    user32 = ctypes.windll.user32
    user32.VkKeyScanExW.restype = ctypes.c_short
    user32.VkKeyScanExW.argtypes = [ctypes.c_wchar, ctypes.c_void_p]
    user32.MapVirtualKeyExW.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p]
    result = user32.VkKeyScanExW(char, layout)
    if result == -1:
        return None
    vk, modifiers = result & 0xFF, (result >> 8) & 0xFF
    if modifiers & ~1:  # Ctrl/Alt (AltGr): Unicode é mais seguro
        return None
    if user32.MapVirtualKeyExW(vk, MAPVK_VK_TO_CHAR, layout) & 0x80000000:  # tecla morta (´ ~ ^)
        return None
    shift = bool(modifiers & 1)
    if 0x41 <= vk <= 0x5A and user32.GetKeyState(VK_CAPITAL) & 1:
        shift = not shift  # Caps Lock ligado inverte maiúsculas
    return KeyStroke(vk=vk, scan=user32.MapVirtualKeyExW(vk, MAPVK_VK_TO_VSC, layout), shift=shift)


def _typing_guard(index: int, start: tuple[int, int] | None) -> None:
    if _escape_down():
        raise UserTookOver(f"ESC pressionado: parei depois de {index} caracteres.")
    if start is not None and _distance(_get_cursor(), start) > TAKEOVER_TOLERANCE_PX:
        raise UserTookOver(f"O senhor mexeu no mouse: parei depois de {index} caracteres.")


def type_unicode(text: str, *, soft_newlines: bool = False, watch_mouse: bool = False) -> None:
    """Type any text key by key, like a person would (ESC aborts).

    soft_newlines: line breaks go as Shift+Enter (a new line in chat apps, which send on Enter).
    watch_mouse: moving the mouse also aborts (the dictation mode types for a long time).
    """
    layout = _foreground_layout()
    start = _get_cursor() if watch_mouse else None
    for index, char in enumerate(text):
        if index % 8 == 0:
            _typing_guard(index, start)
        events = combo_events("shift+enter") if soft_newlines and char == "\n" else text_events(char, _stroke_for(char, layout))
        for event in events:
            _send_input([event])
            time.sleep(KEY_GAP_SECONDS)
        time.sleep(TYPE_DELAY_SECONDS)


def erase(count: int, *, watch_mouse: bool = False) -> None:
    """Press Backspace `count` times (ESC and, if asked, moving the mouse abort)."""
    start = _get_cursor() if watch_mouse else None
    for index in range(count):
        if index % 8 == 0:
            _typing_guard(index, start)
        _send_input(combo_events("backspace"))
        time.sleep(TYPE_DELAY_SECONDS)


def _uia_text_before_caret(length: int) -> str | None:
    """The last `length` characters before the caret in the focused field (None: unreadable)."""
    import comtypes
    import comtypes.client

    comtypes.CoInitialize()
    try:

        def read() -> str | None:
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as uia  # type: ignore[import-not-found]

            automation = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
            element = automation.GetFocusedElement()
            pattern = element.GetCurrentPattern(10014)  # TextPattern
            if pattern:
                selection = pattern.QueryInterface(uia.IUIAutomationTextPattern).GetSelection()
                if selection and selection.Length > 0:
                    caret = selection.GetElement(0).Clone()
                    caret.MoveEndpointByUnit(0, 0, -(length + 4))  # início volta N caracteres
                    return str(caret.GetText(length + 16))
            pattern = element.GetCurrentPattern(10002)  # ValuePattern (campos de uma linha)
            if pattern:
                return str(pattern.QueryInterface(uia.IUIAutomationValuePattern).CurrentValue)[-(length + 16):]
            return None

        return read()
    finally:
        comtypes.CoUninitialize()


def _squash(text: str) -> str:
    return " ".join(text.replace("\r", "\n").split())


def typed_text_landed(text: str) -> bool | None:
    """Did the focused field really receive `text`? None when the app does not tell."""
    try:
        field_text = _uia_text_before_caret(len(text))
    except Exception:
        logger.debug("Não consegui ler o campo para conferir a digitação.", exc_info=True)
        return None
    if field_text is None:
        return None
    return _squash(text) in _squash(field_text)


class TakeoverWatch:
    """Background check, between steps of do_on_screen, for ESC or the user moving the mouse."""

    def __init__(self, poll: float = 0.03) -> None:
        self.poll = poll
        self.reason: str | None = None
        self._expected: tuple[int, int] | None = None
        self._busy = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="jarvis-takeover", daemon=True)

    def start(self) -> TakeoverWatch:
        self._expected = _get_cursor()
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def busy(self, value: bool) -> None:
        with self._lock:
            self._busy = value
            if not value:
                self._expected = _get_cursor()

    def _run(self) -> None:
        while not self._stop.wait(self.poll):
            try:
                with self._lock:
                    # Durante uma ação o próprio Jarvis mexe no cursor e pode apertar ESC.
                    if self._busy or self._expected is None:
                        continue
                    if _escape_down():
                        self.reason = "ESC pressionado"
                        return
                    if _distance(_get_cursor(), self._expected) > TAKEOVER_TOLERANCE_PX:
                        self.reason = "o senhor mexeu no mouse"
                        return
            except Exception:
                logger.debug("Falha ao vigiar o mouse.", exc_info=True)
                return
