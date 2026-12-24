"""Controle do PC: abas do navegador e a última mídia aberta (para fechar a aba certa)."""

from __future__ import annotations

import re
import time

from jarvis.pc import win_desktop
from jarvis.pc.pc_base import (
    HUD_TITLE,
    PCControlError,
    _active_title,
    _browser_windows,
    _require_windows,
    host_of,
    normalize,
)

# Último conteúdo que o Jarvis abriu ("where": browser ou app), para fechar a aba certa depois.
_LAST_MEDIA: dict[str, str] | None = None

# "Fecha a aba de reprodução / o vídeo / a live que você abriu" aponta para a última mídia aberta.
MEDIA_TAB_WORDS = re.compile(
    r"\b(?:reproducao|video|videos|midia|musica|player|live|transmissao|tocando|abriu|aberta|aberto|ultima|ultimo)\b"
)

TAB_FILLER = re.compile(r"\b(?:a|o|aba|guia|do|da|de|no|na)\b")


def remember_media(service: str, title: str, url: str = "", where: str = "browser") -> None:
    global _LAST_MEDIA
    _LAST_MEDIA = {"service": service, "title": title, "url": url, "host": host_of(url), "where": where}


def media_tab_targets(name: str) -> list[str]:
    """Texts to look for in tab titles, most specific first.

    A generic name ("aba de reprodução") or the service of the last media Jarvis opened
    ("YouTube") tries that media's exact title first, so the right one of several tabs closes.
    """
    text = normalize(name)
    media = _LAST_MEDIA
    if not media or media["where"] != "browser":
        return [text]
    title = normalize(media["title"])
    service = normalize(media["service"])
    core = re.sub(r"\s+", " ", TAB_FILLER.sub(" ", text)).strip()  # "aba do YouTube" -> "youtube"
    if MEDIA_TAB_WORDS.search(text):
        targets = [title, service]
    elif core in {service, normalize(media["host"])}:
        targets = [title, core]
    else:
        targets = [text]
    return [target for target in dict.fromkeys(targets) if target]


def _media_hint() -> str:
    media = _LAST_MEDIA
    if not media:
        return ""
    if media["where"] == "app":
        return (
            f" O que abri por último foi o app do {media['service']}, não uma aba: para fechá-lo use "
            f"close_app('{media['service']}')."
        )
    return f" A última mídia que abri foi '{media['title']}' ({media['service']})."


def _forget_media_tab(tab_title: str) -> None:
    global _LAST_MEDIA
    media = _LAST_MEDIA
    if media and media["where"] == "browser" and normalize(media["title"]) in normalize(tab_title):
        _LAST_MEDIA = None


def _find_tab(windows: list[win_desktop.Window], target: str, action: str) -> str | None:
    import pyautogui

    for window in windows:
        if not win_desktop.bring_to_front(window.hwnd):
            continue
        first = _active_title()
        title = first
        for _ in range(40):
            if target in normalize(title) and HUD_TITLE not in title:
                if action == "close":
                    pyautogui.hotkey("ctrl", "w")
                    _forget_media_tab(title)
                    return f"Fechei a aba '{title}'."
                return f"Aba '{title}' em primeiro plano."
            pyautogui.hotkey("ctrl", "tab")
            time.sleep(0.25)
            title = _active_title()
            if title == first:
                break
    return None


def browser_tab_action(action: str, name: str | None = None) -> str:
    _require_windows("Controlar abas")
    import pyautogui

    windows = _browser_windows()
    if not windows:
        raise PCControlError("Não encontrei nenhuma janela de navegador aberta." + _media_hint())

    if action in {"close", "switch"} and name:
        for target in media_tab_targets(name):
            result = _find_tab(windows, target, action)
            if result:
                return result
        raise PCControlError(f"Não encontrei nenhuma aba com '{name}' no título." + _media_hint())

    window = windows[0]
    if not win_desktop.bring_to_front(window.hwnd):
        raise PCControlError("O Windows não deixou focar a janela do navegador. Clique nela uma vez e peça de novo.")

    if action == "close":
        title = _active_title()
        if HUD_TITLE in title:
            raise PCControlError("A aba ativa é o próprio HUD. Diga o nome da aba que devo fechar." + _media_hint())
        pyautogui.hotkey("ctrl", "w")
        _forget_media_tab(title)
        return f"Fechei a aba '{title}'."

    hotkeys = {
        "new": ("ctrl", "t"),
        "next": ("ctrl", "tab"),
        "previous": ("ctrl", "shift", "tab"),
        "reopen": ("ctrl", "shift", "t"),
    }
    if action not in hotkeys:
        raise PCControlError(f"Ação de aba desconhecida: {action}.")
    pyautogui.hotkey(*hotkeys[action])
    time.sleep(0.25)
    return f"Feito. Aba atual: '{_active_title()}'."
