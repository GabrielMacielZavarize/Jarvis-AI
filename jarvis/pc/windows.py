"""Controle do PC: janelas: achar, mover para outra tela, voltar e fechar."""

from __future__ import annotations

from jarvis.pc import win_desktop
from jarvis.pc.pc_base import (
    APP_NAME_ALIASES,
    FIND_WINDOW_SECONDS,
    HUD_TITLE,
    MAX_REMEMBERED_WINDOWS,
    MAX_SAVED_POSITIONS,
    MEMORY,
    PROTECTED_PROCESSES,
    PCControlError,
    SavedPosition,
    _clean_title,
    _desktop_windows,
    _jarvis_ancestor_names,
    _matching_exes,
    _poll,
    _require_windows,
    best_match,
    normalize,
)

# ───────────────────────── windows & monitors ─────────────────────────


def _matching_windows(target: str) -> list[win_desktop.Window]:
    """Windows for `target`, best first: opened by Jarvis under that name, title, app, fuzzy title."""
    windows = [window for window in _desktop_windows() if HUD_TITLE not in window.title]
    query = normalize(APP_NAME_ALIASES.get(normalize(target), target))
    if not query:
        return []
    opened = [window for window in windows if query in MEMORY.labels.get(window.hwnd, ())]
    by_title = [window for window in windows if query in normalize(window.title)]
    processes = set(_matching_exes(query, {window.process for window in windows}))
    by_process = [window for window in windows if window.process in processes]
    close = best_match(query, [window.title for window in windows])
    fuzzy = [window for window in windows if close and window.title == close]
    return list({window.hwnd: window for window in opened + by_title + by_process + fuzzy}.values())


def find_window(target: str, wait: float = 0.0) -> win_desktop.Window:
    """Most likely window for `target`, waiting up to `wait` seconds for one that is still opening."""
    for _ in _poll(wait):
        matches = _matching_windows(target)
        if matches:
            return matches[0]
    raise PCControlError(f"Não encontrei nenhuma janela aberta de '{target}'.")


def _screen_ref(monitor: int | str | None) -> int | str | None:
    """None when no screen was asked for (models sometimes send an empty string)."""
    if monitor is None or (isinstance(monitor, str) and not monitor.strip()):
        return None
    return monitor


def pick_monitor(monitor: int | str | None) -> win_desktop.Monitor:
    """The screen the user named: number as in the Windows Settings ("1", "tela 3"), name or nickname."""
    screens = win_desktop.monitors()
    if not screens:
        raise PCControlError("Não consegui ler os monitores.")
    if _screen_ref(monitor) is None:
        return next((m for m in screens if m.primary), screens[0])
    try:
        return win_desktop.find_monitor(monitor, screens)  # type: ignore[arg-type]
    except ValueError as exc:
        raise PCControlError(str(exc)) from None


def _on_screen(screen: win_desktop.Monitor) -> str:
    """'no monitor de cima (tela 3)', 'no notebook (tela 1)' or 'na tela 2'."""
    return f"{'no' if screen.name else 'na'} {screen.label}"


def _to_screen(screen: win_desktop.Monitor) -> str:
    """'para o notebook (tela 1)' or 'para a tela 2'."""
    return f"para {'o' if screen.name else 'a'} {screen.label}"


def _screen_numbered(number: int | None) -> win_desktop.Monitor | None:
    return next((m for m in win_desktop.monitors() if m.number == number), None) if number is not None else None


def _remember_position(hwnd: int) -> SavedPosition | None:
    """Save where the window is before Jarvis moves it, so 'back' can undo the move."""
    placement = win_desktop.get_placement(hwnd)
    if placement is None:
        return None
    screen = win_desktop.window_monitor(hwnd) or win_desktop.monitor_for_rect(placement.normal, win_desktop.monitors())
    saved = SavedPosition(placement, screen.number if screen else None)
    stack = MEMORY.positions.pop(hwnd, [])  # reinserir deixa a janela movida por último no fim
    MEMORY.positions[hwnd] = [*stack, saved][-MAX_SAVED_POSITIONS:]
    while len(MEMORY.positions) > MAX_REMEMBERED_WINDOWS:
        MEMORY.positions.pop(next(iter(MEMORY.positions)))
    return saved


def _hud_note(hwnd: int) -> str:
    if hwnd in MEMORY.hud_windows:
        return " O HUD do Jarvis está numa aba dessa mesma janela e foi junto."
    return ""


def _landed(hwnd: int, title: str, wanted: int | None, verb: str) -> tuple[win_desktop.Monitor | None, str]:
    """(monitor the window really is on, problem to report) — never trust the monitor we only asked for."""
    screen = win_desktop.window_monitor(hwnd)
    if screen is None:
        return None, f"Tentei {verb} '{title}', mas não consegui confirmar em que tela ela ficou."
    if wanted is not None and screen.number != wanted:
        target = _screen_numbered(wanted)
        to = _to_screen(target) if target else f"para a tela {wanted}"
        return screen, f"Tentei {verb} '{title}' {to}, mas ela ficou {_on_screen(screen)}."
    return screen, ""


def _move_window(window: win_desktop.Window, screen: win_desktop.Monitor, maximize: bool | None = None) -> str:
    _remember_position(window.hwnd)
    win_desktop.move_to_monitor(window.hwnd, screen, maximize=maximize)
    title = _clean_title(window.title)
    landed, problem = _landed(window.hwnd, title, screen.number, "levar")
    if problem or landed is None:
        return problem
    state = " e maximizada" if maximize else ""
    return f"'{title}' agora está {_on_screen(landed)}{state}.{_hud_note(window.hwnd)}"


def _move_back(target: str) -> str:
    candidates = _matching_windows(target)
    window = next((w for w in candidates if MEMORY.positions.get(w.hwnd)), None)
    if window is None:
        if not candidates:
            raise PCControlError(f"Não encontrei nenhuma janela aberta de '{target}'.")
        raise PCControlError(
            f"Não tenho registro de onde '{_clean_title(candidates[0].title)}' estava antes: só lembro das "
            "janelas que eu mesmo movi. Pergunte para qual tela devo levá-la."
        )
    stack = MEMORY.positions[window.hwnd]
    saved = stack.pop()
    if not stack:
        del MEMORY.positions[window.hwnd]
    win_desktop.restore_placement(window.hwnd, saved.placement)
    title = _clean_title(window.title)
    landed, problem = _landed(window.hwnd, title, saved.monitor, "devolver")
    if problem or landed is None:
        return problem
    state = ", maximizada" if saved.placement.maximized else ""
    return f"'{title}' voltou para onde estava: {landed.label}{state}.{_hud_note(window.hwnd)}"


def window_action(target: str, action: str, monitor: int | str | None) -> str:
    _require_windows("Controlar janelas")
    if action == "back":
        return _move_back(target)
    window = find_window(target, wait=FIND_WINDOW_SECONDS)
    protected = PROTECTED_PROCESSES | _jarvis_ancestor_names()

    monitor = _screen_ref(monitor)
    if action == "move":
        if monitor is None:
            raise PCControlError(
                "Diga para qual tela devo mover a janela. Para devolvê-la aonde estava, use a ação 'back'."
            )
        return _move_window(window, pick_monitor(monitor))
    if action == "maximize":
        if monitor is not None:
            return _move_window(window, pick_monitor(monitor), maximize=True)
        _remember_position(window.hwnd)
        win_desktop.show_window(window.hwnd, win_desktop.SW_MAXIMIZE)
        win_desktop.bring_to_front(window.hwnd)
        screen = win_desktop.window_monitor(window.hwnd)
        where = f" {_on_screen(screen)}" if screen else ""
        return f"'{window.title}' maximizada{where}."
    if action == "minimize":
        win_desktop.show_window(window.hwnd, win_desktop.SW_MINIMIZE)
        return f"'{window.title}' minimizada."
    if action in {"restore", "focus"}:
        win_desktop.show_window(window.hwnd, win_desktop.SW_RESTORE)
        if not win_desktop.bring_to_front(window.hwnd):
            raise PCControlError("O Windows não deixou trazer essa janela para frente.")
        return f"'{window.title}' em primeiro plano."
    if action in {"snap_left", "snap_right"}:
        import pyautogui

        if not win_desktop.bring_to_front(window.hwnd):
            raise PCControlError("O Windows não deixou focar essa janela.")
        _remember_position(window.hwnd)
        pyautogui.hotkey("win", "left" if action == "snap_left" else "right")
        return f"'{window.title}' encaixada à {'esquerda' if action == 'snap_left' else 'direita'}."
    if action == "close":
        if window.process in protected:
            raise PCControlError("Essa janela pertence ao sistema ou ao próprio Jarvis.")
        win_desktop.close_window(window.hwnd)
        return f"Pedi para fechar a janela '{window.title}'."
    raise PCControlError(f"Ação de janela desconhecida: {action}.")
