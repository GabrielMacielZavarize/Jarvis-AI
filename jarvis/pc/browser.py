"""Controle do PC: navegador padrão, janelas novas do navegador, URLs, mídia, volume, pastas e captura de tela."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import webbrowser
from dataclasses import replace
from pathlib import Path
from typing import Any

from jarvis.pc import win_desktop
from jarvis.pc.pc_base import (
    BROWSER_PROCESSES,
    DEFAULT_BROWSER_KEYS,
    EDGE_APP_PATH,
    IS_WINDOWS,
    KNOWN_FOLDERS,
    NO_WINDOW,
    PLACEHOLDER_TITLES,
    SITE_WINDOW_SECONDS,
    PCControlError,
    _clean_title,
    _desktop_windows,
    _poll,
    _remember_opened,
    _require_windows,
    host_of,
    normalize,
    normalize_url,
)
from jarvis.pc.windows import _move_window, _screen_ref, _to_screen, find_window, pick_monitor

def command_executable(command: str) -> str:
    """Executable of a registry 'open' command such as '"C:\\...\\msedge.exe" --single-argument %1'."""
    command = command.strip()
    if command.startswith('"'):
        return command[1:].split('"', 1)[0]
    return command.split(" ", 1)[0]


def default_browser() -> Path | None:
    """The default web browser's executable (only well-known browsers), falling back to Edge."""
    if not IS_WINDOWS:
        return None
    import winreg

    candidates: list[str] = []
    for key_path in DEFAULT_BROWSER_KEYS:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                prog_id = winreg.QueryValueEx(key, "ProgId")[0]
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"{prog_id}\shell\open\command") as key:
                candidates.append(command_executable(winreg.QueryValueEx(key, "")[0]))
            break
        except OSError:
            continue
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, EDGE_APP_PATH) as key:
            candidates.append(winreg.QueryValueEx(key, "")[0])
    except OSError:
        pass
    for candidate in candidates:
        path = Path(candidate)
        if path.name.lower() in BROWSER_PROCESSES and path.is_file():
            return path
    return None


def new_window_command(browser: Path, url: str) -> list[str]:
    """Fixed command line that opens one validated http(s) URL in a new browser window."""
    target = normalize_url(url)  # só http(s) chega à linha de comando, nunca uma opção do navegador
    flag = "-new-window" if browser.name.lower() == "firefox.exe" else "--new-window"
    return [str(browser), flag, target]


def _is_placeholder(title: str) -> bool:
    value = normalize(_clean_title(title))
    return not value or value.startswith(PLACEHOLDER_TITLES)


def _wait_for_browser_window(process: str, before: set[int]) -> win_desktop.Window | None:
    """New window of `process` once its title stops being 'Nova guia'/loading (or time runs out)."""
    window: win_desktop.Window | None = None
    last_title: str | None = None
    for _ in _poll(SITE_WINDOW_SECONDS):
        if window is None:
            window = next((w for w in _desktop_windows() if w.process == process and w.hwnd not in before), None)
            if window is None:
                continue
        title = _clean_title(win_desktop.window_title(window.hwnd))
        if title == last_title and not _is_placeholder(title):
            break
        last_title = title
    if window is None:
        return None
    return replace(window, title=last_title or window.title)


def open_in_new_window(label: str, url: str, monitor: int | str) -> str:
    """Open a site in its own browser window and move it to `monitor`.

    A tab would land in an existing window — often the one holding the HUD — and moving
    that window would drag the HUD along, so a dedicated window is opened instead.
    """
    _require_windows("Abrir sites em outra tela")
    screen = pick_monitor(monitor)
    browser = default_browser()
    if browser is None:
        webbrowser.open(url, 2)
        return (
            f"Abri {label} numa aba do navegador, mas não consegui abrir uma janela separada; "
            f"não movi {_to_screen(screen)} para não levar o HUD junto."
        )
    command = new_window_command(browser, url)
    before = {window.hwnd for window in _desktop_windows()}
    subprocess.Popen(command, creationflags=NO_WINDOW, close_fds=True)  # noqa: S603 — executável e URL validados
    window = _wait_for_browser_window(browser.name.lower(), before)
    if window is None:
        return (
            f"Pedi ao navegador para abrir {label} numa janela nova, mas ela não apareceu em "
            f"{int(SITE_WINDOW_SECONDS)} s, então não a movi {_to_screen(screen)}."
        )
    _remember_opened(window.hwnd, label, host_of(command[-1]))
    return f"Abri {label} numa janela nova do navegador. {_move_window(window, screen)}"


def open_url(label: str, url: str, monitor: int | str | None) -> str:
    """New tab in the current browser window, or a window of its own on `monitor`."""
    if _screen_ref(monitor) is not None:
        return open_in_new_window(label, url, monitor)
    webbrowser.open(url, 2)
    return f"Abri {label} no navegador."


def capture_screen(monitor: int | str | None, window: str | None = None) -> tuple[Any, str]:
    _require_windows("Ler a tela")
    if window:
        target = find_window(window)
        win_desktop.bring_to_front(target.hwnd)
        time.sleep(0.35)  # deixa a janela terminar de redesenhar antes do print
        return win_desktop.grab_region(win_desktop.window_rect(target.hwnd)), f"janela '{target.title}'"
    screen = pick_monitor(monitor) if _screen_ref(monitor) is not None else None
    image = win_desktop.grab_monitor(screen)
    return image, screen.label if screen else "todas as telas"


def press_media_key(action: str) -> None:
    import pyautogui

    keys = {"play_pause": "playpause", "next": "nexttrack", "previous": "prevtrack", "stop": "stop"}
    if action not in keys:
        raise PCControlError(f"Ação de mídia desconhecida: {action}.")
    pyautogui.press(keys[action])


def change_volume(action: str, level: int | None) -> int:
    _require_windows("Controlar o volume")
    import comtypes
    from pycaw.pycaw import AudioUtilities

    comtypes.CoInitialize()
    try:
        endpoint = AudioUtilities.GetSpeakers().EndpointVolume
        current = round(endpoint.GetMasterVolumeLevelScalar() * 100)
        if action == "mute":
            endpoint.SetMute(1, None)
            return current
        if action == "unmute":
            endpoint.SetMute(0, None)
            return current
        if action == "set":
            if level is None:
                raise PCControlError("Diga o nível do volume, de 0 a 100.")
            target = level
        elif action == "up":
            target = current + (level or 10)
        elif action == "down":
            target = current - (level or 10)
        else:
            raise PCControlError(f"Ação de volume desconhecida: {action}.")
        target = max(0, min(100, int(target)))
        endpoint.SetMute(0, None)
        endpoint.SetMasterVolumeLevelScalar(target / 100, None)
        return target
    finally:
        comtypes.CoUninitialize()


def resolve_folder(folder: str) -> Path:
    key = normalize(folder)
    if key not in KNOWN_FOLDERS:
        options = "Downloads, Documentos, Área de trabalho, Imagens, Músicas ou Vídeos"
        raise PCControlError(f"Só abro pastas conhecidas: {options}.")
    guid, fallback = KNOWN_FOLDERS[key]
    if IS_WINDOWS:
        import ctypes

        from comtypes import GUID

        path_ptr = ctypes.c_wchar_p()
        folder_id = GUID(guid)
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(path_ptr)) == 0:
            path = Path(path_ptr.value or "")
            ctypes.windll.ole32.CoTaskMemFree(path_ptr)
            if path.exists():
                return path
    return Path.home() / fallback


def open_path(path: Path) -> None:
    if IS_WINDOWS:
        os.startfile(str(path))  # type: ignore[attr-defined]  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.run(["open", str(path)], check=False)
    else:
        subprocess.run(["xdg-open", str(path)], check=False)
