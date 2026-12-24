"""Controle do PC: constantes, memória das janelas, nomes de apps e sites e as utilidades comuns."""

from __future__ import annotations

import difflib
import json
import re
import subprocess
import sys
import time
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Iterator
from urllib.parse import urlparse

import psutil

from jarvis.core.data_dir import data_file
from jarvis.pc import win_desktop

IS_WINDOWS = sys.platform == "win32"

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

HUD_TITLE = "J.A.R.V.I.S."

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0 Safari/537.36"
)

# Atalhos do Menu Iniciar que nunca devem ser abertos (desinstalar/instalar/reparar).
BLOCKED_APP_WORDS = (
    "uninstall",
    "uninst",
    "desinstal",
    "remover",
    "remove",
    "setup",
    "instalador",
    "installer",
    "repair",
    "reparar",
)

BUILTIN_APPS = {
    "calculadora": "calc",
    "calculator": "calc",
    "bloco de notas": "notepad",
    "notepad": "notepad",
    "explorador de arquivos": "explorer",
    "explorer": "explorer",
    "arquivos": "explorer",
    "configuracoes": "ms-settings:",
    "configuracao": "ms-settings:",
    "settings": "ms-settings:",
    "gerenciador de tarefas": "taskmgr",
    "task manager": "taskmgr",
    "paint": "mspaint",
    "terminal": "wt",
}

# Apelidos falados -> nome no Menu Iniciar.
APP_NAME_ALIASES = {
    "vs code": "visual studio code",
    "vscode": "visual studio code",
    "zap": "whatsapp",
    "zapzap": "whatsapp",
    "navegador": "google chrome",
    "chrome": "google chrome",
    "edge": "microsoft edge",
    "loja": "microsoft store",
    "claudio": "claude",
    "cloud": "claude",
    "clode": "claude",
    "cloude": "claude",
    "php storm": "phpstorm",
    "configuracao": "configuracoes",
}

PROCESS_ALIASES = {
    "chrome": ["chrome.exe"],
    "google chrome": ["chrome.exe"],
    "edge": ["msedge.exe"],
    "microsoft edge": ["msedge.exe"],
    "firefox": ["firefox.exe"],
    "brave": ["brave.exe"],
    "opera": ["opera.exe"],
    "spotify": ["spotify.exe"],
    "discord": ["discord.exe"],
    "vscode": ["code.exe"],
    "vs code": ["code.exe"],
    "visual studio code": ["code.exe"],
    "word": ["winword.exe"],
    "excel": ["excel.exe"],
    "powerpoint": ["powerpnt.exe"],
    "outlook": ["outlook.exe", "olk.exe"],
    "teams": ["ms-teams.exe", "teams.exe"],
    "whatsapp": ["whatsapp.exe", "whatsapp.root.exe"],
    "telegram": ["telegram.exe"],
    "steam": ["steam.exe"],
    "bloco de notas": ["notepad.exe"],
    "notepad": ["notepad.exe"],
    "calculadora": ["calculatorapp.exe", "calculator.exe"],
    "paint": ["mspaint.exe"],
    "obs": ["obs64.exe"],
    "vlc": ["vlc.exe"],
    "zoom": ["zoom.exe"],
}

BROWSER_PROCESSES = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe"}

DEFAULT_BROWSER_KEYS = (
    r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoiceLatest\ProgId",
    r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
)

EDGE_APP_PATH = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"

# Esperas depois de abrir/fechar algo: o Windows leva um tempo para mostrar ou encerrar janelas.
POLL_SECONDS = 0.3

SITE_WINDOW_SECONDS = 6.0

APP_WINDOW_SECONDS = 8.0

APP_REUSE_AFTER_SECONDS = 2.0  # sem janela nova até aqui, vale a que já estava aberta

APP_RELAUNCH_AFTER_SECONDS = 4.0

CLOSE_WAIT_SECONDS = 5.0

FIND_WINDOW_SECONDS = 2.0

# Títulos provisórios de uma janela de navegador que ainda está carregando.
PLACEHOLDER_TITLES = ("nova guia", "new tab", "about:blank", "carregando", "loading", "sem titulo", "untitled")

MAX_SAVED_POSITIONS = 10

MAX_REMEMBERED_WINDOWS = 60

# Processos do sistema que fechar derrubaria o Windows, a segurança ou o próprio Jarvis.
PROTECTED_PROCESSES = {
    "system",
    "registry",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "winlogon.exe",
    "services.exe",
    "lsass.exe",
    "svchost.exe",
    "dwm.exe",
    "explorer.exe",
    "fontdrvhost.exe",
    "sihost.exe",
    "taskhostw.exe",
    "ctfmon.exe",
    "runtimebroker.exe",
    "audiodg.exe",
    "spoolsv.exe",
    "lockapp.exe",
    "msmpeng.exe",
    "securityhealthservice.exe",
    "securityhealthsystray.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "searchhost.exe",
    "textinputhost.exe",
    "conhost.exe",
    "python.exe",
    "pythonw.exe",
    "py.exe",
}

STREAMING_SERVICES: dict[str, tuple[str, str, str | None]] = {
    # chave: (nome, página inicial, modelo de busca com {q})
    "youtube": ("YouTube", "https://www.youtube.com", "https://www.youtube.com/results?search_query={q}"),
    "netflix": ("Netflix", "https://www.netflix.com/browse", "https://www.netflix.com/search?q={q}"),
    "prime video": (
        "Prime Video",
        "https://www.primevideo.com",
        "https://www.primevideo.com/search/ref=atv_nb_sug?ie=UTF8&phrase={q}",
    ),
    "spotify": ("Spotify", "https://open.spotify.com", "https://open.spotify.com/search/{path}"),
    "twitch": ("Twitch", "https://www.twitch.tv", "https://www.twitch.tv/search?term={q}"),
    "globoplay": ("Globoplay", "https://globoplay.globo.com", "https://globoplay.globo.com/busca/?q={q}"),
    "disney+": ("Disney+", "https://www.disneyplus.com", None),
    "max": ("Max", "https://play.max.com", None),
    "crunchyroll": ("Crunchyroll", "https://www.crunchyroll.com", "https://www.crunchyroll.com/search?q={q}"),
    "deezer": ("Deezer", "https://www.deezer.com", "https://www.deezer.com/search/{path}"),
}

STREAMING_ALIASES = {
    "prime": "prime video",
    "amazon prime": "prime video",
    "amazon": "prime video",
    "disney": "disney+",
    "disney plus": "disney+",
    "hbo": "max",
    "hbo max": "max",
    "globo play": "globoplay",
}

# Serviços que muita gente usa pelo navegador: abrem direto, sem precisar de app.
WEB_SERVICES = {
    "google maps": "https://www.google.com/maps",
    "maps": "https://www.google.com/maps",
    "gmail": "https://mail.google.com",
    "google drive": "https://drive.google.com",
    "drive": "https://drive.google.com",
    "google agenda": "https://calendar.google.com",
    "google calendar": "https://calendar.google.com",
    "google docs": "https://docs.google.com",
    "google planilhas": "https://sheets.google.com",
    "google tradutor": "https://translate.google.com",
    "google fotos": "https://photos.google.com",
    "google": "https://www.google.com",
    "youtube": "https://www.youtube.com",
    "youtube music": "https://music.youtube.com",
    "claude": "https://claude.ai",
    "chatgpt": "https://chatgpt.com",
    "gemini": "https://gemini.google.com",
    "perplexity": "https://www.perplexity.ai",
    "github": "https://github.com",
    "linkedin": "https://www.linkedin.com",
    "instagram": "https://www.instagram.com",
    "facebook": "https://www.facebook.com",
    "x": "https://x.com",
    "twitter": "https://x.com",
    "whatsapp web": "https://web.whatsapp.com",
    "outlook web": "https://outlook.live.com",
    "notion": "https://www.notion.so",
    "canva": "https://www.canva.com",
    "figma": "https://www.figma.com",
    "wikipedia": "https://pt.wikipedia.org",
    "mercado livre": "https://www.mercadolivre.com.br",
}

SHORTCUTS_FILE = data_file("atalhos.json")

LAYOUTS_FILE = data_file("layouts.json")

KNOWN_FOLDERS = {
    # nome normalizado: (GUID do Known Folder do Windows, pasta padrão relativa ao home)
    "downloads": ("{374DE290-123F-4565-9164-39C4925E467B}", "Downloads"),
    "documentos": ("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}", "Documents"),
    "documents": ("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}", "Documents"),
    "area de trabalho": ("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}", "Desktop"),
    "desktop": ("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}", "Desktop"),
    "imagens": ("{33E28130-4E1E-4676-835A-98395C3BC3BB}", "Pictures"),
    "fotos": ("{33E28130-4E1E-4676-835A-98395C3BC3BB}", "Pictures"),
    "pictures": ("{33E28130-4E1E-4676-835A-98395C3BC3BB}", "Pictures"),
    "musicas": ("{4BD8D571-6D19-48D3-BE97-422220080E43}", "Music"),
    "music": ("{4BD8D571-6D19-48D3-BE97-422220080E43}", "Music"),
    "videos": ("{18989B1D-99B5-455B-841C-AB7C74E4DDFC}", "Videos"),
}


class PCControlError(Exception):
    """User-facing failure of a desktop action (message is safe to speak)."""


@dataclass(frozen=True)
class SavedPosition:
    placement: win_desktop.Placement
    monitor: int | None


@dataclass
class Batch:
    """Windows moved/minimized together (layout, 'organiza tudo', área de trabalho), to undo at once."""

    label: str
    moves: list[tuple[int, SavedPosition]]  # (hwnd, onde estava), na ordem Z de antes


@dataclass
class WindowMemory:
    """What Jarvis remembers about windows while it runs (keys are hwnds)."""

    positions: dict[int, list[SavedPosition]] = field(default_factory=dict)  # antes de cada move, para 'back'
    labels: dict[int, set[str]] = field(default_factory=dict)  # janelas que o Jarvis abriu → nomes pedidos
    hud_windows: set[int] = field(default_factory=set)  # janelas de navegador onde o HUD já apareceu
    batch: Batch | None = None  # a última ação em lote, para desfazer tudo de uma vez


MEMORY = WindowMemory()


# ───────────────────────── helpers ─────────────────────────


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped.replace("​", "")).strip().lower()


def is_blocked_app(name: str) -> bool:
    normalized = normalize(name)
    return any(word in normalized for word in BLOCKED_APP_WORDS)


def best_match(query: str, names: list[str]) -> str | None:
    """Pick the closest name: exact, then prefix/substring (shortest), then fuzzy."""
    target = normalize(query)
    if not target:
        return None
    normalized = {name: normalize(name) for name in names}
    for name, value in normalized.items():
        if value == target:
            return name
    contains = [name for name, value in normalized.items() if value.startswith(target) or f" {target}" in f" {value}"]
    if contains:
        return min(contains, key=len)
    loose = [name for name, value in normalized.items() if target in value]
    if loose:
        return min(loose, key=len)
    close = difflib.get_close_matches(target, list(normalized.values()), n=1, cutoff=0.72)
    if close:
        return next(name for name, value in normalized.items() if value == close[0])
    return None


def normalize_url(target: str) -> str:
    candidate = target.strip()
    if not re.match(r"^[a-z][a-z0-9+.-]*://", candidate, re.IGNORECASE):
        candidate = f"https://{candidate}"
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise PCControlError("Só abro endereços http ou https.")
    host = parsed.hostname or ""
    if not host or " " in parsed.netloc or ("." not in host and host != "localhost"):
        raise PCControlError("Isso não parece um endereço de site válido.")
    return candidate


def load_shortcuts() -> dict[str, str]:
    """Personal shortcuts (name → URL) saved by voice or edited in atalhos.json."""
    try:
        data = json.loads(SHORTCUTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}


def save_shortcut_entry(name: str, url: str) -> tuple[str, str]:
    label = name.strip()
    if not label or len(label) > 60:
        raise PCControlError("Diga um nome curto para o atalho.")
    target = normalize_url(url)
    shortcuts = load_shortcuts()
    shortcuts[label] = target
    SHORTCUTS_FILE.write_text(json.dumps(shortcuts, ensure_ascii=False, indent=2), encoding="utf-8")
    return label, target


def resolve_site(target: str) -> tuple[str, str]:
    """Turn a URL, a domain, a personal shortcut or a known service name into (label, url)."""
    text = target.strip()
    looks_like_url = "://" in text or ("." in text and " " not in text)
    if looks_like_url:
        url = normalize_url(text)
        return host_of(url), url

    shortcuts = load_shortcuts()
    match = best_match(text, list(shortcuts))
    if match:
        return match, normalize_url(shortcuts[match])
    key = APP_NAME_ALIASES.get(normalize(text), normalize(text))
    match = best_match(key, list(WEB_SERVICES))
    if match:
        return match.title(), WEB_SERVICES[match]
    raise PCControlError(
        f"Não sei o endereço de '{target}'. Pesquise com search_web e abra a URL oficial encontrada."
    )


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").removeprefix("www.")


def _require_windows(feature: str) -> None:
    if not IS_WINDOWS:
        raise PCControlError(f"{feature} só está disponível no Windows por enquanto.")


def _poll(seconds: float) -> Iterator[int]:
    """Yield the step number about every POLL_SECONDS for `seconds` (at least once, no initial wait)."""
    for step in range(max(1, int(seconds / POLL_SECONDS))):
        if step:
            time.sleep(POLL_SECONDS)
        yield step


def _desktop_windows() -> list[win_desktop.Window]:
    """Visible windows; also remembers which browser windows have shown the HUD tab."""
    found = win_desktop.windows()
    MEMORY.hud_windows.update(window.hwnd for window in found if HUD_TITLE in window.title)
    return found


def _remember_opened(hwnd: int, *names: str) -> None:
    """Tie a window Jarvis just opened to the names used for it, so it is found before its title loads."""
    labels = MEMORY.labels.pop(hwnd, set())
    for name in names:
        value = normalize(name)
        if not value:
            continue
        labels.add(value)
        host = value.removeprefix("www.")
        if "." in host and " " not in host:
            labels.update({host, host.split(".")[0]})
    MEMORY.labels[hwnd] = labels
    while len(MEMORY.labels) > MAX_REMEMBERED_WINDOWS:
        MEMORY.labels.pop(next(iter(MEMORY.labels)))


def _jarvis_ancestor_names() -> set[str]:
    """Names of the processes that host this agent (terminal, IDE, python...)."""
    names: set[str] = set()
    try:
        current = psutil.Process()
        names.add(current.name().lower())
        for parent in current.parents():
            names.add(parent.name().lower())
    except psutil.Error:
        pass
    return names


def _matching_exes(name: str, exes: set[str], fuzzy: bool = True) -> list[str]:
    """Which of `exes` belong to the app called `name` (alias, then substring, then fuzzy)."""
    wanted = PROCESS_ALIASES.get(normalize(name))
    if wanted:
        return sorted(exe for exe in wanted if exe in exes)

    target = normalize(name).replace(" ", "")
    matches = [exe for exe in exes if target and target in exe.removesuffix(".exe").replace(" ", "")]
    if not matches and fuzzy and target:
        close = difflib.get_close_matches(target, [exe.removesuffix(".exe") for exe in exes], n=1, cutoff=0.75)
        matches = [f"{close[0]}.exe"] if close else []
    return sorted(matches)


# ───────────────────────── browser & media ─────────────────────────


def _clean_title(title: str) -> str:
    return title.replace("\u200b", "").strip()


def _browser_windows() -> list[win_desktop.Window]:
    # Ordem Z: a primeira janela é a usada mais recentemente.
    return [window for window in _desktop_windows() if window.process in BROWSER_PROCESSES]


def _active_title() -> str:
    return _clean_title(win_desktop.foreground_title())
