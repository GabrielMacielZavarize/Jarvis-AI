"""Mouse e teclado (MOU-20): o "aqui" apontado. Onde o mouse está, o elemento sob ele (UI Automation) e a marca na tela."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from jarvis.pc import win_desktop
from jarvis.pc.computer_input import window_at
from jarvis.pc.computer_rules import ComputerUseError, WindowInfo, is_hud, norm, region_of
from jarvis.pc.computer_vision import Shot

logger = logging.getLogger("jarvis-mouse")

# ───────────────────────── "clica aqui" com o dedo apontando ─────────────────────────
# Com os gestos ligados, "aqui" é o ponto para onde o indicador apontou (gestures.SERVICE), e o
# clique vai nele sem o modelo de visão procurar o alvo. As travas são as mesmas do clique
# descrito; o nome do elemento embaixo do ponto (UI Automation) faz o papel do rótulo.

POINT_MAX_AGE_S = 2.5  # a fala termina e a ferramenta chega depois do gesto

POINT_PREVIEW_S = 0.6  # mira parada no ponto antes de o cursor sair para lá

POINT_MARK_S = 2.5

POINT_PENDING_MARK_S = 8.0

POINT_FOCUS_REUSE_S = 8.0  # "clica aqui" e logo "digita": não clica no campo de novo

HERE_WORDS = re.compile(r"\b(aqui|ali|ai|here|there|nesse ponto|neste ponto|onde (eu )?(to |estou )?apont\w*)\b")

HERE_TARGETS = {
    "aqui", "isso aqui", "ali", "ai", "isso", "esse", "este", "here", "this", "there", "nesse ponto",
    "neste ponto", "onde eu apontei", "onde estou apontando", "onde o usuario apontou", "ponto apontado",
}

POINTED_LABEL = "onde o senhor apontou"

UIA_COMBOBOX = 50003

UIA_EDIT = 50004

UIA_DOCUMENT = 50030

BROWSER_PROCESSES = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe"}

# Fonte do ponto apontado e da mira (gestures.SERVICE), ligadas pelo build_tools.
POINTER: Any = None

MARKER: Any = None


def set_pointer(source: Any, marker: Any = None) -> None:
    global POINTER, MARKER
    POINTER, MARKER = source, marker


def pointed_point() -> tuple[int, int] | None:
    """Where the index finger pointed in the last POINT_MAX_AGE_S seconds (physical pixels)."""
    if POINTER is None:
        return None
    try:
        return POINTER(POINT_MAX_AGE_S)
    except Exception:
        logger.debug("Falha ao ler o ponto apontado.", exc_info=True)
        return None


def refers_here(heard: str | None, target: str = "") -> bool:
    """The user said "aqui"/"ali" (or the model passed that as the target)."""
    return HERE_WORDS.search(norm(heard)) is not None or norm(target) in HERE_TARGETS


def _mark(point: tuple[int, int], seconds: float, title: str) -> None:
    if MARKER is None:
        return
    try:
        MARKER(point, seconds, title)
    except Exception:
        logger.debug("Falha ao mostrar a mira no ponto.", exc_info=True)


@dataclass(frozen=True)
class PointedElement:
    name: str = ""
    kind: int = 0  # ControlTypeId da UI Automation
    is_password: bool = False


def _uia_element_at(point: tuple[int, int]) -> PointedElement:
    import comtypes
    import comtypes.client

    comtypes.CoInitialize()
    try:

        def read() -> PointedElement:
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as uia  # type: ignore[import-not-found]

            automation = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
            with win_desktop.physical_pixels():
                element = automation.ElementFromPoint(uia.tagPOINT(int(point[0]), int(point[1])))
            return PointedElement(
                name=str(element.CurrentName or ""),
                kind=int(element.CurrentControlType or 0),
                is_password=bool(element.CurrentIsPassword),
            )

        return read()
    finally:
        comtypes.CoUninitialize()


def element_at(point: tuple[int, int]) -> PointedElement | None:
    """Element under the pointed spot; None when UI Automation can't tell."""
    try:
        return _uia_element_at(point)
    except Exception:
        logger.debug("UI Automation indisponível para ler o ponto apontado.", exc_info=True)
        return None


def is_text_field(element: PointedElement | None, window: WindowInfo | None) -> bool:
    if element is None:
        return False
    if element.kind in (UIA_EDIT, UIA_COMBOBOX):
        return True
    # No navegador a página inteira é um Document: digitar ali aciona os atalhos do site.
    return element.kind == UIA_DOCUMENT and (window is None or window.process not in BROWSER_PROCESSES)


def _shot_at(point: tuple[int, int]) -> Shot:
    for screen in win_desktop.monitors():
        if screen.left <= point[0] < screen.right and screen.top <= point[1] < screen.bottom:
            return Shot(win_desktop.grab_monitor(screen), region_of(screen), f"tela {screen.number}")
    raise ComputerUseError("O ponto apontado ficou fora das telas; aponte de novo e peça outra vez.")


def _inspect_point(point: tuple[int, int]) -> tuple[WindowInfo | None, PointedElement | None]:
    window = window_at(*point)
    if is_hud(window):
        raise ComputerUseError("Recusado: o senhor apontou para o HUD do Jarvis; aponte para a janela onde quer que eu mexa.")
    return window, element_at(point)
