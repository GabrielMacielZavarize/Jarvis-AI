"""Controle do PC: apps do menu Iniciar, abrir e fechar apps e os processos protegidos."""

from __future__ import annotations

import json
import os
import subprocess
import time
import webbrowser
from typing import Any

import psutil

from jarvis.pc import win_desktop
from jarvis.pc.browser import open_in_new_window
from jarvis.pc.pc_base import (
    APP_NAME_ALIASES,
    APP_RELAUNCH_AFTER_SECONDS,
    APP_REUSE_AFTER_SECONDS,
    APP_WINDOW_SECONDS,
    BUILTIN_APPS,
    CLOSE_WAIT_SECONDS,
    HUD_TITLE,
    IS_WINDOWS,
    NO_WINDOW,
    POLL_SECONDS,
    PROTECTED_PROCESSES,
    PCControlError,
    _clean_title,
    _desktop_windows,
    _jarvis_ancestor_names,
    _matching_exes,
    _poll,
    _remember_opened,
    _require_windows,
    best_match,
    is_blocked_app,
    normalize,
    resolve_site,
)
from jarvis.pc.windows import _move_window, _on_screen, _screen_ref, pick_monitor

_APPS_CACHE: tuple[float, list[dict[str, str]]] | None = None

APPS_CACHE_SECONDS = 600


# ───────────────────────── apps ─────────────────────────


def list_start_apps() -> list[dict[str, str]]:
    global _APPS_CACHE
    if not IS_WINDOWS:
        return []
    if _APPS_CACHE and time.time() - _APPS_CACHE[0] < APPS_CACHE_SECONDS:
        return _APPS_CACHE[1]

    command = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        timeout=25,
        creationflags=NO_WINDOW,
        check=False,
    )
    try:
        data = json.loads(result.stdout.decode("utf-8", "replace") or "[]")
    except json.JSONDecodeError:
        data = []
    if isinstance(data, dict):
        data = [data]
    apps = [
        {"name": item["Name"], "app_id": item["AppID"]}
        for item in data
        if item.get("Name") and item.get("AppID") and not is_blocked_app(item["Name"])
    ]
    _APPS_CACHE = (time.time(), apps)
    return apps


def resolve_app(name: str) -> tuple[str, str, bool]:
    """(label, target, is_site): what os.startfile opens, or the site URL when no app is installed."""
    builtin = BUILTIN_APPS.get(normalize(name))
    if builtin:
        return name.strip().capitalize(), builtin, False
    if is_blocked_app(name):
        raise PCControlError("Por segurança, não abro instaladores nem desinstaladores.")
    apps = list_start_apps()
    names = [app["name"] for app in apps]
    match = best_match(APP_NAME_ALIASES.get(normalize(name), name), names) or best_match(name, names)
    if match is None:
        try:
            label, url = resolve_site(name)
        except PCControlError:
            raise PCControlError(f"Não encontrei nenhum app ou site conhecido chamado '{name}'.") from None
        return label, url, True
    app_id = next(app["app_id"] for app in apps if app["name"] == match)
    return match, f"shell:AppsFolder\\{app_id}", False


def _is_app_window(window: win_desktop.Window, names: tuple[str, ...]) -> tuple[bool, bool]:
    """(matches, by_process) for a window of the app known by any of `names`."""
    if HUD_TITLE in window.title:
        return False, False
    queries = {normalize(APP_NAME_ALIASES.get(normalize(n), n)) for n in names} - {""}
    if window.process in _matching_exes_for(queries, {window.process}):
        return True, True
    title = normalize(window.title)
    return any(query in title for query in queries), False


def _matching_exes_for(queries: set[str], exes: set[str]) -> set[str]:
    return {exe for query in queries for exe in _matching_exes(query, exes, fuzzy=False)}


def _wait_for_app_window(
    names: tuple[str, ...], before: set[int], relaunch: Any = None
) -> tuple[win_desktop.Window | None, bool]:
    """(window, already_open): a new window of the app, or after a grace period one that already existed.

    Windows of the app's own process beat windows that only mention it in the title
    (e.g. a browser tab called "Claude" vs. the Claude app).
    """
    reuse_step = int(APP_REUSE_AFTER_SECONDS / POLL_SECONDS)
    relaunch_step = int(APP_RELAUNCH_AFTER_SECONDS / POLL_SECONDS)
    for step in _poll(APP_WINDOW_SECONDS):
        ranked = []
        for window in _desktop_windows():
            matches, by_process = _is_app_window(window, names)
            if matches:
                ranked.append((window.hwnd in before, not by_process, window))
        ranked.sort(key=lambda item: item[:2])
        new = [item for item in ranked if not item[0]]
        if new:
            return new[0][2], False
        if ranked and step >= reuse_step:
            return ranked[0][2], True
        if relaunch is not None and step == relaunch_step:
            # Apps escondidos na bandeja (Discord, Steam...) às vezes só reaparecem no segundo pedido.
            relaunch()
    return None, False


def launch_app(name: str, monitor: int | str | None = None) -> str:
    """Open an app, confirm a visible window appeared and bring it to the front (or to `monitor`)."""
    _require_windows("Abrir apps")
    screen = pick_monitor(monitor) if _screen_ref(monitor) is not None else None
    label, target, is_site = resolve_app(name)
    if is_site:
        if screen is not None:
            return open_in_new_window(label, target, screen.number)
        webbrowser.open(target, 2)
        return f"Abri {label} no navegador (é um site, não um app instalado)."

    names = (name, label, target) if target in BUILTIN_APPS.values() else (name, label)
    running_before = bool(_app_processes(name, label))
    before = {window.hwnd for window in _desktop_windows()}

    def start() -> None:
        os.startfile(target)  # type: ignore[attr-defined]  # noqa: S606

    start()
    window, already_open = _wait_for_app_window(names, before, relaunch=start if running_before else None)
    seconds = int(APP_WINDOW_SECONDS)
    if window is None:
        running = _app_processes(name, label)
        if running:
            return (
                f"Pedi para abrir {label}, mas nenhuma janela apareceu em {seconds} s. O processo "
                f"({', '.join(running)}) está rodando, então deve estar escondido na bandeja, perto do relógio. "
                "Não posso confirmar que a janela abriu."
            )
        return (
            f"Pedi ao Windows para abrir {label}, mas nenhuma janela apareceu em {seconds} s; "
            "pode ainda estar carregando. Não posso confirmar que abriu."
        )

    _remember_opened(window.hwnd, name, label)
    opening = f"{label} já estava aberto" if already_open else f"Abri {label}"
    if screen is not None:
        return f"{opening}. {_move_window(window, screen)}"
    landed = win_desktop.window_monitor(window.hwnd)
    where = f" {_on_screen(landed)}" if landed else ""
    if not win_desktop.bring_to_front(window.hwnd):
        return f"{opening}; a janela está{where}, mas o Windows não deixou trazê-la para frente."
    return f"{opening}; a janela '{_clean_title(window.title)}' está em primeiro plano{where}."


def _running_processes() -> set[str]:
    """Executable names (lowercase) of the current user's processes."""
    try:
        me = psutil.Process().username()
    except psutil.Error:
        me = None

    running: set[str] = set()
    for proc in psutil.process_iter(["name", "username"]):
        info = proc.info
        if not info.get("name") or (me and info.get("username") != me):
            continue
        running.add(info["name"].lower())
    return running


def find_processes(name: str) -> list[str]:
    """Executable names (lowercase) of the current user's processes matching `name`."""
    return _matching_exes(name, _running_processes())


def _app_processes(*names: str) -> list[str]:
    """Running processes of the app, trying each of its names in turn."""
    running = _running_processes()
    return next((found for found in (_matching_exes(name, running) for name in names) if found), [])


def hud_browser_processes() -> set[str]:
    """Browser executables whose active tab is the Jarvis HUD."""
    return {window.process for window in _desktop_windows() if HUD_TITLE in window.title}


def _confirm_closed(name: str, exes: list[str]) -> str:
    """Wait for the processes to really exit and say what actually happened."""
    still = set(exes)
    for _ in _poll(CLOSE_WAIT_SECONDS):
        still = set(exes) & _running_processes()
        if not still:
            return f"Fechei {name}; o processo ({', '.join(exes)}) encerrou."
    left = ", ".join(sorted(still))
    if any(window.process in still for window in _desktop_windows()):
        return (
            f"Pedi para fechar {name}, mas a janela continua aberta ({left} rodando); "
            "talvez esteja pedindo para salvar ou confirmar algo."
        )
    return (
        f"A janela de {name} fechou, mas o processo ({left}) continua rodando em segundo plano, "
        "provavelmente na bandeja perto do relógio."
    )


def close_app_processes(name: str) -> str:
    targets = find_processes(name)
    if not targets:
        raise PCControlError(f"Não encontrei '{name}' aberto.")

    protected = PROTECTED_PROCESSES | _jarvis_ancestor_names()
    blocked = [exe for exe in targets if exe in protected]
    if blocked:
        raise PCControlError(
            f"Não posso fechar {', '.join(blocked)}: é um processo do sistema ou do próprio Jarvis."
        )
    hud_hosts = hud_browser_processes() & set(targets)
    if hud_hosts:
        raise PCControlError(
            "O HUD do Jarvis está aberto nesse navegador. Feche as abas uma a uma em vez do navegador inteiro."
        )

    closed: list[str] = []
    for exe in targets:
        if IS_WINDOWS:
            # Sem /F: o app recebe um pedido normal de fechar e pode salvar o trabalho.
            result = subprocess.run(
                ["taskkill", "/IM", exe],
                capture_output=True,
                creationflags=NO_WINDOW,
                check=False,
            )
            if result.returncode == 0:
                closed.append(exe)
        else:
            for proc in psutil.process_iter(["name"]):
                if (proc.info.get("name") or "").lower() == exe:
                    proc.terminate()
            closed.append(exe)
    if not closed:
        raise PCControlError(f"'{name}' não aceitou fechar normalmente.")
    return _confirm_closed(name, closed)
