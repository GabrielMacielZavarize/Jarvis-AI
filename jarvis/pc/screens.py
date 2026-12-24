"""Controle do PC: telas (apelidos e números), juntar e espalhar janelas, mostrar a área de trabalho e desfazer."""

from __future__ import annotations

import re
from typing import Any

from jarvis.pc import win_desktop
from jarvis.pc.pc_base import (
    HUD_TITLE,
    MEMORY,
    Batch,
    PCControlError,
    SavedPosition,
    _clean_title,
    _desktop_windows,
    _require_windows,
    normalize,
)
from jarvis.pc.windows import _on_screen, _remember_position, _screen_ref, _to_screen, pick_monitor

# ───────────────────────── screens & layouts ─────────────────────────

MAX_NICKNAME_CHARS = 40

MAX_LISTED = 5

FRAME_HOSTS = {"applicationframehost.exe"}  # apps da Microsoft Store: o app é o título, não o processo

NO_RELAUNCH = {"explorer.exe"}  # pastas abertas não voltam pelo nome do processo

LAUNCH_NAMES = {"windowsterminal.exe": "terminal"}

FRAME_HOST_MIN_SIMILARITY = 0.6

LAYOUT_FILLER = {"o", "a", "meu", "minha", "modo", "layout", "perfil", "organizacao", "de", "do", "da"}

UNDO_HINT = "Se o usuário pedir para desfazer, use arrange_windows(action='undo')."


def _short_title(title: str, limit: int = 40) -> str:
    text = _clean_title(title)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _count(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _names(items: list[str]) -> str:
    shown = ", ".join(f"'{item}'" for item in items[:MAX_LISTED])
    return shown + (f" e mais {len(items) - MAX_LISTED}" if len(items) > MAX_LISTED else "")


def _screen_title(screen: win_desktop.Monitor) -> str:
    """'notebook', 'monitor vertical' or, without a name, the model/size."""
    if screen.name:
        return screen.label.removesuffix(f" (tela {screen.number})")
    return screen.model or f"{screen.width}x{screen.height}"


def _numbering(screens: list[win_desktop.Monitor]) -> str:
    return ", ".join(f"tela {m.number} = {_screen_title(m)}" for m in screens)


def screens_overview() -> str:
    screens = win_desktop.monitors()
    if not screens:
        raise PCControlError("Não consegui ler os monitores.")
    if all(m.confirmed for m in screens):
        status = "Numeração confirmada pelo usuário."
    else:
        status = (
            "Numeração estimada para bater com o 'Identificar' das Configurações do Windows (Sistema > Tela); "
            "se algum número estiver diferente, o usuário diz qual tela é qual (ex.: 'a tela 1 é o notebook')."
        )
    return f"{win_desktop.describe_monitors(screens)}. {status}"


def _screen_entry(config: dict[str, dict[str, Any]], screen: win_desktop.Monitor) -> dict[str, Any]:
    if not screen.hardware_id:
        raise PCControlError("Não consegui identificar o hardware dessa tela para guardar a configuração.")
    entry = config.setdefault(screen.hardware_id, {})
    kind = screen.model or ("tela do notebook" if screen.internal else "monitor")
    entry["monitor"] = f"{kind} {screen.width}x{screen.height}"
    return entry


def nickname_screen(reference: int | str | None, nickname: str | None) -> str:
    label = re.sub(r"\s+", " ", (nickname or "").strip()).strip("'\" .")
    if not label or len(label) > MAX_NICKNAME_CHARS:
        raise PCControlError("Diga um apelido curto para a tela.")
    if re.fullmatch(r"(?:tela|monitor)?\s*\d+", normalize(label)):
        raise PCControlError("Use um nome como apelido, não um número: os números são os das Configurações.")
    if _screen_ref(reference) is None:
        raise PCControlError("Diga qual tela vai ganhar o apelido (número ou nome).")
    screen = pick_monitor(reference)
    try:
        other = win_desktop.find_monitor(label, win_desktop.monitors())
    except ValueError:
        other = None
    if other is not None and other.hardware_id != screen.hardware_id:
        raise PCControlError(f"'{label}' já indica o {other.label}. Escolha outro apelido.")
    config = win_desktop.load_screen_config()
    entry = _screen_entry(config, screen)
    names = [name for name in entry.get("apelidos", []) if normalize(str(name)) != normalize(label)]
    entry["apelidos"] = [*names, label]
    win_desktop.save_screen_config(config)
    return f"Pronto: o {screen.label} agora também atende por '{label}'."


def forget_screen_nickname(nickname: str | None) -> str:
    wanted = normalize(nickname or "")
    if not wanted:
        raise PCControlError("Diga qual apelido devo esquecer.")
    config = win_desktop.load_screen_config()
    found = False
    for entry in config.values():
        names = entry.get("apelidos", [])
        keep = [name for name in names if normalize(str(name)) != wanted]
        if len(keep) != len(names):
            entry["apelidos"] = keep
            found = True
    if not found:
        raise PCControlError(f"Nenhuma tela tem o apelido '{nickname}'.")
    win_desktop.save_screen_config(config)
    return f"Esqueci o apelido '{nickname}'."


def _save_numbers(screens: list[win_desktop.Monitor], numbers: dict[str, int]) -> None:
    config = win_desktop.load_screen_config()
    for screen in screens:
        _screen_entry(config, screen)["numero"] = numbers[screen.hardware_id]
    win_desktop.save_screen_config(config)


def renumber_screen(reference: int | str | None, number: int | None) -> str:
    """The user says which number the Settings app shows on a screen; the screen that had it swaps."""
    screens = win_desktop.monitors()
    if _screen_ref(reference) is None or number is None:
        raise PCControlError("Diga qual tela e qual número o 'Identificar' das Configurações mostra nela.")
    screen = pick_monitor(reference)
    if not 1 <= number <= len(screens):
        raise PCControlError(f"Só existem {len(screens)} telas: o número vai de 1 a {len(screens)}.")
    if any(not m.hardware_id for m in screens):
        raise PCControlError("Não consegui identificar o hardware das telas para guardar a numeração.")
    numbers = {m.hardware_id: m.number for m in screens}
    other = next(m for m in screens if m.number == number)
    numbers[other.hardware_id], numbers[screen.hardware_id] = screen.number, number
    _save_numbers(screens, numbers)
    return f"Anotado, como no 'Identificar' das Configurações: {_numbering(win_desktop.monitors())}."


def confirm_screens() -> str:
    screens = win_desktop.monitors()
    if not screens:
        raise PCControlError("Não consegui ler os monitores.")
    if any(not m.hardware_id for m in screens):
        raise PCControlError("Não consegui identificar o hardware das telas para guardar a numeração.")
    _save_numbers(screens, {m.hardware_id: m.number for m in screens})
    return f"Numeração confirmada e guardada: {_numbering(screens)}."


def screens_action(
    action: str, screen: int | str | None = None, name: str | None = None, number: int | None = None
) -> str:
    if action == "list":
        return screens_overview()
    if action == "nickname":
        return nickname_screen(screen, name)
    if action == "forget_nickname":
        return forget_screen_nickname(name)
    if action == "renumber":
        return renumber_screen(screen, number)
    if action == "confirm":
        return confirm_screens()
    raise PCControlError(f"Ação de telas desconhecida: {action}.")


PlacedWindow = tuple[win_desktop.Window, win_desktop.Placement, win_desktop.Monitor]


def _is_hud_window(window: win_desktop.Window) -> bool:
    return HUD_TITLE in window.title or window.hwnd in MEMORY.hud_windows


def _placed_windows() -> list[PlacedWindow]:
    """Visible, non-minimized windows with their placement and monitor, in Z order (top first)."""
    screens = win_desktop.monitors()
    found = []
    for window in _desktop_windows():
        placement = win_desktop.get_placement(window.hwnd)
        if placement is None or placement.show_cmd == win_desktop.SW_SHOWMINIMIZED:
            continue
        screen = win_desktop.window_monitor(window.hwnd) or win_desktop.monitor_for_rect(placement.normal, screens)
        if screen is not None:
            found.append((window, placement, screen))
    return found


def _move_all(items: list[PlacedWindow], target: win_desktop.Monitor, label: str) -> str:
    hud = [window for window, _, screen in items if _is_hud_window(window) and screen.number != target.number]
    moves: list[tuple[int, SavedPosition]] = []
    moved: list[str] = []
    stuck: list[str] = []
    for window, _placement, screen in items:
        if screen.number == target.number or _is_hud_window(window):
            continue
        saved = _remember_position(window.hwnd)
        win_desktop.move_to_monitor(window.hwnd, target, focus=False)
        if saved is not None:
            moves.append((window.hwnd, saved))
        landed = win_desktop.window_monitor(window.hwnd)
        ok = landed is not None and landed.number == target.number
        (moved if ok else stuck).append(_short_title(window.title))
    if moves:
        MEMORY.batch = Batch(label, moves)
    parts = []
    if moved:
        parts.append(f"Levei {_count(len(moved), 'janela')} {_to_screen(target)}: {_names(moved)}.")
    if stuck:
        parts.append(f"{_names(stuck)} não {'saiu' if len(stuck) == 1 else 'saíram'} do lugar.")
    if not moved and not stuck:
        parts.append(f"Nenhuma janela para levar: as que estão abertas já estavam {_on_screen(target)}.")
    if hud:
        parts.append("A janela do HUD ficou onde estava.")
    if moves:
        parts.append(UNDO_HINT)
    return " ".join(parts)


def gather_windows(monitor: int | str | None) -> str:
    if _screen_ref(monitor) is None:
        raise PCControlError("Diga para qual tela devo levar todas as janelas.")
    target = pick_monitor(monitor)
    return _move_all(_placed_windows(), target, f"juntar tudo {_on_screen(target)}")


def move_screen_windows(from_monitor: int | str | None, monitor: int | str | None) -> str:
    if _screen_ref(from_monitor) is None or _screen_ref(monitor) is None:
        raise PCControlError("Diga de qual tela e para qual tela devo levar as janelas.")
    source, target = pick_monitor(from_monitor), pick_monitor(monitor)
    if source.number == target.number:
        raise PCControlError(f"A origem e o destino são a mesma tela ({source.label}).")
    items = [item for item in _placed_windows() if item[2].number == source.number]
    if not items:
        return f"Não há janelas abertas {_on_screen(source)}."
    return _move_all(items, target, f"levar tudo do {source.label} {_to_screen(target)}")


def show_desktop() -> str:
    items = _placed_windows()
    hud = any(_is_hud_window(window) for window, _, _ in items)
    targets = [window for window, _, _ in items if not _is_hud_window(window)]
    if not targets:
        return "Não há janelas abertas para minimizar: a área de trabalho já está à mostra."
    moves: list[tuple[int, SavedPosition]] = []
    for window in targets:
        saved = _remember_position(window.hwnd)
        win_desktop.show_window(window.hwnd, win_desktop.SW_MINIMIZE)
        if saved is not None:
            moves.append((window.hwnd, saved))
    MEMORY.batch = Batch("mostrar a área de trabalho", moves)
    still = []
    for window in targets:
        placement = win_desktop.get_placement(window.hwnd)
        if placement is not None and placement.show_cmd != win_desktop.SW_SHOWMINIMIZED:
            still.append(_short_title(window.title))
    done = len(targets) - len(still)
    message = f"Minimizei {_count(done, 'janela')}; a área de trabalho está à mostra."
    if still:
        message = f"Minimizei {_count(done, 'janela')}, mas {_names(still)} continua{'m' if len(still) > 1 else ''} aberta{'s' if len(still) > 1 else ''}."
    if hud:
        message += " A janela do HUD ficou aberta."
    return f"{message} Para trazer tudo de volta, use arrange_windows(action='undo')."


def undo_batch() -> str:
    batch = MEMORY.batch
    if batch is None:
        raise PCControlError(
            "Não tenho nenhuma ação em lote para desfazer. Para uma janela só, use manage_window com action 'back'."
        )
    present = {window.hwnd: window for window in _desktop_windows()}
    first = next((hwnd for hwnd, _ in batch.moves if hwnd in present), None)  # estava no topo: fica em foco
    back: list[str] = []
    stuck: list[str] = []
    gone = 0
    for hwnd, saved in reversed(batch.moves):  # de baixo para cima, para a ordem das janelas voltar igual
        window = present.get(hwnd)
        if window is None:
            gone += 1
            continue
        if not any(entry is saved for entry in MEMORY.positions.get(hwnd, [])):
            continue  # já voltou sozinha (manage_window 'back')
        stack = [entry for entry in MEMORY.positions.get(hwnd, []) if entry is not saved]
        if stack:
            MEMORY.positions[hwnd] = stack
        else:
            MEMORY.positions.pop(hwnd, None)
        win_desktop.restore_placement(hwnd, saved.placement, focus=hwnd == first)
        landed = win_desktop.window_monitor(hwnd)
        ok = saved.monitor is None or (landed is not None and landed.number == saved.monitor)
        (back if ok else stuck).append(_short_title(window.title))
    MEMORY.batch = None
    parts = [f"Desfiz '{batch.label}': {_count(len(back), 'janela')} de volta onde estava{'m' if len(back) != 1 else ''}."]
    if stuck:
        parts.append(f"{_names(stuck)} não voltou para a tela de antes.")
    if gone:
        parts.append(f"{_count(gone, 'janela')} já tinha{'m' if gone > 1 else ''} sido fechada{'s' if gone > 1 else ''}.")
    return " ".join(parts)


def arrange_action(action: str, monitor: int | str | None = None, from_monitor: int | str | None = None) -> str:
    _require_windows("Organizar janelas")
    if action == "gather":
        return gather_windows(monitor)
    if action == "move_all":
        return move_screen_windows(from_monitor, monitor)
    if action == "show_desktop":
        return show_desktop()
    if action == "undo":
        return undo_batch()
    raise PCControlError(f"Ação de organização desconhecida: {action}.")
