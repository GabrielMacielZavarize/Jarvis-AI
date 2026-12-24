"""Controle do PC: layouts salvos (layouts.json): salvar, aplicar, listar e apagar."""

from __future__ import annotations

import datetime as dt
import difflib
import json
import re
from typing import Any

from jarvis.pc import win_desktop
from jarvis.pc.apps import launch_app, resolve_app
from jarvis.pc.pc_base import (
    LAYOUTS_FILE,
    MEMORY,
    PROCESS_ALIASES,
    Batch,
    PCControlError,
    SavedPosition,
    _clean_title,
    _desktop_windows,
    _require_windows,
    best_match,
    normalize,
)
from jarvis.pc.screens import (
    FRAME_HOST_MIN_SIMILARITY,
    FRAME_HOSTS,
    LAUNCH_NAMES,
    LAYOUT_FILLER,
    NO_RELAUNCH,
    UNDO_HINT,
    _count,
    _names,
    _placed_windows,
    _short_title,
)
from jarvis.pc.windows import _on_screen, _remember_position

def _layout_label(name: str) -> str:
    words = name.strip().strip("'\".").split()
    while words and normalize(words[0]) in LAYOUT_FILLER:
        words.pop(0)
    return " ".join(words)


def _layout_key(name: str) -> str:
    return normalize(_layout_label(name))


def load_layouts() -> dict[str, dict[str, Any]]:
    """layouts.json: {nome: {"salvo_em": ..., "janelas": [{app, processo, titulo, tela, posicao...}]}}."""
    try:
        data = json.loads(LAYOUTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("janelas"), list)}


def _write_layouts(layouts: dict[str, dict[str, Any]]) -> None:
    LAYOUTS_FILE.write_text(json.dumps(layouts, ensure_ascii=False, indent=2), encoding="utf-8")


def _find_layout(name: str | None, layouts: dict[str, dict[str, Any]], fuzzy: bool = True) -> str:
    key = _layout_key(name or "")
    if not key:
        raise PCControlError("Diga o nome do layout.")
    by_key = {_layout_key(stored): stored for stored in layouts}
    if key in by_key:
        return by_key[key]
    match = best_match(key, list(by_key)) if fuzzy else None
    if match:
        return by_key[match]
    saved = ", ".join(f"'{stored}'" for stored in layouts) or "nenhum"
    raise PCControlError(f"Não tenho um layout chamado '{name}'. Salvos: {saved}.")


def _launch_name(window: win_desktop.Window) -> str:
    """Name launch_app understands for the window's app ('' when it can't be reopened by name)."""
    if window.process in NO_RELAUNCH:
        return ""
    if window.process in FRAME_HOSTS:
        return _clean_title(window.title)
    if window.process in LAUNCH_NAMES:
        return LAUNCH_NAMES[window.process]
    alias = next((name for name, exes in PROCESS_ALIASES.items() if window.process in exes), None)
    return alias or re.sub(r"\d+$", "", window.process.removesuffix(".exe"))


def _layout_entry(window: win_desktop.Window, placement: win_desktop.Placement, screen: win_desktop.Monitor,
                  offset: tuple[int, int]) -> dict[str, Any]:  # fmt: skip
    ox, oy = offset
    left, top, right, bottom = placement.normal
    wx, wy = screen.work[0], screen.work[1]
    return {
        "app": _launch_name(window),
        "processo": window.process,
        "titulo": _clean_title(window.title),
        "tela": screen.number,
        "tela_id": screen.hardware_id,
        "tela_nome": screen.name,
        "maximizada": placement.maximized,
        # Relativa à área de trabalho da tela: continua certa se os monitores mudarem de lugar.
        "posicao": [left + ox - wx, top + oy - wy, right + ox - wx, bottom + oy - wy],
    }


def _layout_screen(entry: dict[str, Any], screens: list[win_desktop.Monitor]) -> win_desktop.Monitor:
    """Same physical monitor if connected, else the one with the same name or number, else the primary."""
    for wanted, field_name in ((entry.get("tela_id"), "hardware_id"), (entry.get("tela_nome"), "name")):
        match = next((m for m in screens if wanted and getattr(m, field_name) == wanted), None)
        if match is not None:
            return match
    by_number = next((m for m in screens if m.number == entry.get("tela")), None)
    return by_number or next((m for m in screens if m.primary), screens[0])


def _layout_placement(entry: dict[str, Any], screen: win_desktop.Monitor, offset: tuple[int, int]) -> win_desktop.Placement:
    rel = entry.get("posicao") or [0, 0, 1200, 800]
    work_left, work_top, work_right, work_bottom = screen.work
    width = min(max(int(rel[2]) - int(rel[0]), 200), work_right - work_left)
    height = min(max(int(rel[3]) - int(rel[1]), 150), work_bottom - work_top)
    left = min(max(work_left + int(rel[0]), work_left), work_right - width)
    top = min(max(work_top + int(rel[1]), work_top), work_bottom - height)
    ox, oy = offset
    normal = (left - ox, top - oy, left + width - ox, top + height - oy)
    show = win_desktop.SW_MAXIMIZE if entry.get("maximizada") else win_desktop.SW_SHOWNORMAL
    return win_desktop.Placement(0, show, (-1, -1), (-1, -1), normal)


def _match_layout(entries: dict[int, dict[str, Any]], windows: list[win_desktop.Window], taken: set[int]
                  ) -> dict[int, win_desktop.Window]:  # fmt: skip
    """Pair saved entries with open windows of the same app, most similar titles first."""
    scored = []
    for index, entry in entries.items():
        for window in windows:
            if window.process != entry.get("processo") or window.hwnd in taken:
                continue
            score = difflib.SequenceMatcher(None, normalize(str(entry.get("titulo", ""))), normalize(window.title)).ratio()
            if window.process in FRAME_HOSTS and score < FRAME_HOST_MIN_SIMILARITY:
                continue
            scored.append((score, index, window))
    scored.sort(key=lambda item: item[0], reverse=True)
    matched: dict[int, win_desktop.Window] = {}
    for _score, index, window in scored:
        if index not in matched and window.hwnd not in taken:
            matched[index] = window
            taken.add(window.hwnd)
    return matched


def save_layout(name: str) -> str:
    _require_windows("Salvar layouts")
    label = _layout_label(name)
    if not label or len(label) > 40:
        raise PCControlError("Diga um nome curto para o layout, por exemplo 'trabalho'.")
    screens = win_desktop.monitors()
    items = _placed_windows()
    if not items:
        raise PCControlError("Não há janelas visíveis para salvar.")
    offset = win_desktop.workspace_offset(screens)
    layouts = load_layouts()
    replaced = next((stored for stored in layouts if _layout_key(stored) == normalize(label)), None)
    if replaced is not None:
        del layouts[replaced]
    layouts[label] = {
        "salvo_em": dt.datetime.now().isoformat(timespec="seconds"),
        "janelas": [_layout_entry(window, placement, screen, offset) for window, placement, screen in items],
    }
    _write_layouts(layouts)
    per_screen: dict[int, int] = {}
    for _, _, screen in items:
        per_screen[screen.number] = per_screen.get(screen.number, 0) + 1
    labels = {m.number: m for m in screens}
    spread = ", ".join(
        f"{count} {_on_screen(labels[number]) if number in labels else f'na tela {number}'}"
        for number, count in sorted(per_screen.items())
    )
    again = " (substituí o anterior com esse nome)" if replaced else ""
    return f"Layout '{label}' salvo{again}: {_count(len(items), 'janela')} — {spread}."


def apply_layout(name: str) -> str:
    _require_windows("Aplicar layouts")
    layouts = load_layouts()
    stored = _find_layout(name, layouts)
    entries = {i: e for i, e in enumerate(layouts[stored]["janelas"]) if isinstance(e, dict) and e.get("processo")}
    if not entries:
        raise PCControlError(f"O layout '{stored}' não tem janelas.")
    before = _desktop_windows()
    z_order = {window.hwnd: position for position, window in enumerate(before)}
    taken: set[int] = set()
    matched = _match_layout(entries, before, taken)

    open_processes = {window.process for window in before}
    to_launch: dict[str, str] = {}
    for index, entry in entries.items():
        process, app = entry["processo"], str(entry.get("app") or "")
        if index in matched or process in open_processes or process in to_launch or not app:
            continue
        to_launch[process] = app
    not_opened: list[str] = []
    launched: dict[str, str] = {}
    for process, app in to_launch.items():
        try:
            _label, _target, is_site = resolve_app(app)
            if is_site:
                not_opened.append(f"{app} (não é um app instalado)")
                continue
            launch_app(app)
            launched[process] = app
        except PCControlError as exc:
            not_opened.append(f"{app} ({exc})")
    if launched:
        rest = {i: e for i, e in entries.items() if i not in matched}
        matched.update(_match_layout(rest, _desktop_windows(), taken))
    matched_processes = {entries[i]["processo"] for i in matched}
    opened = [app for process, app in launched.items() if process in matched_processes]
    not_opened += [
        f"{app} (pedi para abrir, mas a janela não apareceu)"
        for process, app in launched.items()
        if process not in matched_processes
    ]

    screens = win_desktop.monitors()
    offset = win_desktop.workspace_offset(screens)
    top_index = min(matched) if matched else None
    moves: list[tuple[int, SavedPosition]] = []
    placed: dict[int, int] = {}
    stuck: list[str] = []
    for index in sorted(matched, reverse=True):  # de baixo para cima: a ordem das janelas fica como foi salva
        entry, window = entries[index], matched[index]
        screen = _layout_screen(entry, screens)
        saved = _remember_position(window.hwnd)
        if saved is not None:
            moves.append((window.hwnd, saved))
        win_desktop.restore_placement(window.hwnd, _layout_placement(entry, screen, offset), focus=index == top_index)
        landed = win_desktop.window_monitor(window.hwnd)
        if landed is not None and landed.number == screen.number:
            placed[screen.number] = placed.get(screen.number, 0) + 1
        else:
            stuck.append(_short_title(window.title))
    moves.sort(key=lambda move: z_order.get(move[0], len(z_order)))
    if moves:
        MEMORY.batch = Batch(f"layout '{stored}'", moves)

    labels = {m.number: m for m in screens}
    total = sum(placed.values())
    spread = ", ".join(f"{count} {_on_screen(labels[number])}" for number, count in sorted(placed.items()))
    parts = [f"Layout '{stored}' aplicado: {_count(total, 'janela')} no lugar" + (f" ({spread})." if spread else ".")]
    if opened:
        parts.append(f"Abri {', '.join(opened)}.")
    if stuck:
        parts.append(f"{_names(stuck)} não {'foi' if len(stuck) == 1 else 'foram'} para o lugar salvo.")
    reported = set(to_launch) - matched_processes  # já aparecem em "Não abri"
    missing = [
        _short_title(str(entries[i].get("titulo") or entries[i]["processo"]))
        for i in entries
        if i not in matched and entries[i]["processo"] not in reported
    ]
    if missing:
        parts.append(
            f"Não encontrei aberta{'s' if len(missing) > 1 else ''}: {_names(missing)} "
            "(não reabro sites, pastas nem janelas extras de um app que já está aberto)."
        )
    if not_opened:
        parts.append(f"Não abri: {'; '.join(not_opened)}.")
    if moves:
        parts.append(UNDO_HINT)
    return " ".join(parts)


def list_layouts() -> str:
    layouts = load_layouts()
    if not layouts:
        return "Nenhum layout salvo ainda. Arrume as janelas e diga, por exemplo, 'salva esse layout como modo trabalho'."
    parts = []
    for stored, data in layouts.items():
        when = ""
        try:
            saved_at = dt.datetime.fromisoformat(str(data.get("salvo_em")))
            when = f", salvo em {saved_at:%d/%m às %H:%M}"
        except ValueError:
            pass
        parts.append(f"'{stored}' ({_count(len(data['janelas']), 'janela')}{when})")
    return "Layouts salvos: " + "; ".join(parts) + "."


def delete_layout(name: str) -> str:
    layouts = load_layouts()
    stored = _find_layout(name, layouts, fuzzy=False)  # apagar só com o nome certo
    del layouts[stored]
    _write_layouts(layouts)
    return f"Layout '{stored}' apagado."


def layouts_action(action: str, name: str | None = None) -> str:
    if action == "list":
        return list_layouts()
    if not (name or "").strip():
        raise PCControlError("Diga o nome do layout, por exemplo 'trabalho'.")
    if action == "save":
        return save_layout(name)  # type: ignore[arg-type]
    if action == "apply":
        return apply_layout(name)  # type: ignore[arg-type]
    if action == "delete":
        return delete_layout(name)  # type: ignore[arg-type]
    raise PCControlError(f"Ação de layout desconhecida: {action}.")
