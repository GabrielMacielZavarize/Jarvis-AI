"""Controle do computador por um conjunto fechado de ações seguras.

O Jarvis lê conteúdo da internet (pesquisas, notícias), e um texto malicioso pode
tentar dar ordens a ele. Por isso este módulo NÃO executa comandos arbitrários:
só existem ações visíveis e reversíveis — abrir/fechar apps e sites, mídia, volume,
abas do navegador, pastas, captura de tela e bloqueio de tela. Desinstaladores são
ignorados, processos do sistema e o próprio Jarvis são protegidos, e nenhum arquivo
ou credencial é lido. Cada ação fica registrada no log e no HUD.

O único programa lançado com argumentos é o navegador padrão (um executável de navegador
conhecido), com --new-window e uma URL http(s) já validada. Depois de abrir, fechar ou mover
algo, o resultado relata o que o Windows mostra de fato (janela visível, processo encerrado,
tela onde a janela ficou), nunca só o que foi pedido.
"""

from __future__ import annotations

import asyncio
import json
import logging
import webbrowser
from typing import Any, Literal
from urllib.parse import quote, quote_plus

from livekit.agents import RunContext, function_tool

from jarvis.core.hud import net_activity, send_screenshot, show_card, tool_status
from jarvis.pc import win_desktop
from jarvis.pc.apps import close_app_processes, launch_app
from jarvis.pc.browser import (
    capture_screen,
    change_volume,
    command_executable,
    new_window_command,
    open_in_new_window,
    open_path,
    open_url,
    press_media_key,
    resolve_folder,
)
from jarvis.pc.layouts import apply_layout, layouts_action, load_layouts, save_layout
from jarvis.pc.pc_base import (
    BROWSER_PROCESSES,
    HUD_TITLE,
    IS_WINDOWS,
    MEMORY,
    PROTECTED_PROCESSES,
    STREAMING_SERVICES,
    PCControlError,
    SavedPosition,
    WindowMemory,
    _active_title,
    _jarvis_ancestor_names,
    _require_windows,
    best_match,
    host_of,
    is_blocked_app,
    normalize_url,
    resolve_site,
    save_shortcut_entry,
)
from jarvis.pc.screens import arrange_action, screens_action, show_desktop
from jarvis.pc.streaming import (
    describe_spotify,
    describe_twitch,
    describe_youtube,
    find_youtube_video,
    live_subject,
    lookup_twitch_channel,
    open_twitch,
    parse_spotify_result,
    parse_twitch_channel,
    parse_youtube_results,
    pick_spotify_item,
    play_spotify,
    screenshot_to_pictures,
    spotify_now_playing,
    streaming_url,
    twitch_login,
    twitch_summary,
    wants_live,
)
from jarvis.pc.tabs import _forget_media_tab, browser_tab_action, media_tab_targets, remember_media
from jarvis.pc.windows import (
    _move_window,
    _remember_position,
    _screen_numbered,
    _screen_ref,
    find_window,
    pick_monitor,
    window_action,
)
from jarvis.vision.vision import push_image_to_model

logger = logging.getLogger("jarvis-pc")


# ───────────────────────── tools ─────────────────────────


async def _run(name: str, detail: str | None, func: Any, *args: Any) -> Any:
    await tool_status(name, "running", detail)
    try:
        result = await asyncio.to_thread(func, *args)
    except PCControlError:
        await tool_status(name, "error", detail)
        raise
    except Exception as exc:
        logger.exception("Falha na ação '%s'.", name)
        await tool_status(name, "error", detail)
        raise PCControlError("Algo deu errado ao executar essa ação no computador.") from exc
    await tool_status(name, "done", detail)
    return result


@function_tool()
async def open_website(context: RunContext, url: str, monitor: str | None = None) -> str:
    """Open a website in the user's default browser (new tab, or its own window on a monitor).

    Args:
        url: A full URL, a domain ("github.com"), a well-known service name ("Google Maps",
            "Gmail", "Claude", "ChatGPT") or one of the user's saved shortcuts.
            Never invent URLs: if unsure, search_web first and pass the official result URL.
        monitor: Only when the user says where to open it ("abre o YouTube no monitor 1",
            "no notebook"). Screen as the user says it: its number in the Windows Settings ("1", "3") or its
            name ("notebook", "vertical", "de cima", "da esquerda" or a nickname like "tela de código").
            The site then opens in a new browser window moved there, so the HUD's window stays
            put. Don't call manage_window afterwards.
    """
    try:
        label, target = resolve_site(url)
        await net_activity([host_of(target)], "request")
        result = await _run("open_website", label, open_url, label, target, monitor)
        logger.info("Site aberto: %s %s", target, f"(tela: {monitor})" if monitor else "")
        return result
    except PCControlError as exc:
        return str(exc)


@function_tool()
async def save_shortcut(context: RunContext, name: str, url: str) -> str:
    """Save a personal website shortcut so it can be opened by name later.

    Args:
        name: How the user calls it, e.g. "portal SATC".
        url: The exact http(s) URL.
    """
    try:
        label, target = await asyncio.to_thread(save_shortcut_entry, name, url)
    except PCControlError as exc:
        return str(exc)
    logger.info("Atalho salvo: %s -> %s", label, target)
    return f"Atalho '{label}' salvo para {host_of(target)}."


@function_tool()
async def manage_window(
    context: RunContext,
    target: str,
    action: Literal["move", "back", "maximize", "minimize", "restore", "focus", "snap_left", "snap_right", "close"],
    monitor: str | None = None,
) -> str:
    """Move, maximize, minimize, focus, snap or close an application window, across monitors.

    The result says the monitor the window really ended up on: report that one.

    Args:
        target: App name or text from the window title, e.g. "Configurações", "Edge", "WhatsApp".
        action: move (to another monitor; needs `monitor`), back (undo the last move/maximize/snap
            and put the window where it was before — "volta pra antiga", "desfaz"), maximize,
            minimize, restore, focus, snap_left, snap_right or close (polite close of that single window).
        monitor: For move/maximize. Screen as the user says it: its number in the Windows Settings ("1", "3") or its
            name ("notebook", "vertical", "de cima", "da esquerda" or a nickname like "tela de código").
            Never guess it for "back".
    """
    try:
        result = await _run("manage_window", target, window_action, target, action, monitor)
        logger.info("Janela: %s %s %s", action, target, monitor or "")
        return result
    except PCControlError as exc:
        return str(exc)


@function_tool()
async def look_at_screen(context: RunContext, monitor: str | None = None, window: str | None = None) -> str:
    """Look at what is on the user's screen. Only when the user explicitly asks to see/read the screen.

    Takes a screenshot, shows it on the HUD and sends it to you as an image so you can
    read and describe it. Prefer `window` when the user names an app (sharper image).

    Args:
        monitor: Screen as the user says it: its number in the Windows Settings ("1", "3") or its
            name ("notebook", "vertical", "de cima", "da esquerda" or a nickname like "tela de código").
            Omit both arguments to capture every monitor.
        window: App or window title to capture alone, e.g. "PhpStorm", "Edge", "WhatsApp".
    """
    detail = window or (f"tela {monitor}" if str(monitor or "").strip().isdigit() else monitor) or "todas as telas"
    try:
        image, label = await _run("look_at_screen", detail, capture_screen, monitor, window)
    except PCControlError as exc:
        return str(exc)

    sent_to_model = push_image_to_model(context, image)
    await send_screenshot(image, label)
    logger.info("Captura (%s) enviada para análise.", label)
    if not sent_to_model:
        return "Tirei o print e mostrei no HUD, mas este modelo não recebe imagens; não consigo lê-lo."
    return (
        f"Print ({label}) capturado, exibido no HUD e enviado a você como imagem. "
        "Descreva o que vê respondendo ao pedido do usuário. Nunca leia senhas, chaves ou tokens em voz alta."
    )


def play_video(query: str, monitor: int | str | None, live: bool = False) -> tuple[dict[str, str] | None, str]:
    """Open the best YouTube match, optionally in its own window on `monitor`.

    Returns (None, "") when nothing matches, so play_youtube decides between the live
    fallback (Twitch) and opening the search page.
    """
    monitor = _screen_ref(monitor)
    if monitor is not None:
        pick_monitor(monitor)  # tela inexistente falha antes de abrir qualquer coisa
    video = find_youtube_video(query, live)
    if video is None:
        return None, ""
    channel = f" do canal {video['channel']}" if video["channel"] else ""
    if monitor is None:
        webbrowser.open(video["url"], 2)
        return video, f"Abri no YouTube: '{video['title']}'{channel}."
    return video, open_in_new_window(f"'{video['title']}'{channel} no YouTube", video["url"], monitor)


@function_tool()
async def play_youtube(
    context: RunContext, query: str, live: bool = False, monitor: str | None = None
) -> str:
    """Search YouTube and open the best matching video or live stream in the browser.

    The result gives the real title and channel and says whether it is live right now.
    Opening a page is not confirmed playback: repeat what the result says.

    Args:
        query: What or who to watch, e.g. "lo-fi para estudar", "trailer Homem de Ferro" or "Gaules".
        live: True when the user asks for a live stream ("a live do…", "ao vivo"). Then only a
            stream that is live right now is opened; if there is none, nothing is opened and the
            result says what to offer instead (e.g. the Twitch channel).
        monitor: Only when the user says where to play it. Screen as the user says it: its number in the Windows Settings ("1", "3") or its
            name ("notebook", "vertical", "de cima", "da esquerda" or a nickname like "tela de código").
            The video opens in its own browser window moved there.
    """
    live = live or wants_live(query)
    await net_activity(["youtube.com"], "request")
    try:
        video, placement = await _run("play_youtube", query, play_video, query, monitor, live)
    except PCControlError as exc:
        return str(exc)

    if video is None and live:
        subject = live_subject(query)
        await net_activity(["twitch.tv"], "request")
        channel = await asyncio.to_thread(lookup_twitch_channel, subject)
        message = f"Não encontrei uma live de '{subject}' acontecendo agora no YouTube, então não abri nada."
        if channel:
            message += f" Conferi a Twitch: {twitch_summary(channel)}."
            if channel["live"] and not channel["rerun"]:
                message += f" Ofereça abrir com open_streaming('Twitch', '{channel['login']}')."
        else:
            message += f" Ofereça procurar na Twitch com open_streaming('Twitch', {json.dumps(subject, ensure_ascii=False)})."
        return message + " Não diga que está tocando."

    if video is None:
        url = STREAMING_SERVICES["youtube"][2].format(q=quote_plus(query), path=quote(query))  # type: ignore[union-attr]
        try:
            opened = await asyncio.to_thread(open_url, f"a busca do YouTube por '{query}'", url, monitor)
        except PCControlError as exc:
            return str(exc)
        remember_media("YouTube", "YouTube", url)
        return f"Não achei um vídeo exato. {opened} Só a busca está aberta: nada está tocando ainda."

    remember_media("YouTube", video["title"], video["url"])
    channel_label = video["channel"] + (" · AO VIVO" if video.get("status") == "live" else "")
    await show_card(
        "media",
        {
            "service": "YouTube",
            "title": video["title"],
            "url": video["url"],
            "channel": channel_label,
            "thumbnail": video["thumbnail"],
        },
    )
    logger.info("YouTube aberto (%s): %s", video.get("status"), video["url"])
    summary = describe_youtube(video)
    return summary if _screen_ref(monitor) is None else f"{summary} Janela: {placement}"


async def _open_spotify(query: str) -> str:
    await net_activity(["duckduckgo.com", "open.spotify.com"], "request")
    try:
        result = await _run("open_streaming", f"Spotify: {query}", play_spotify, query)
    except PCControlError as exc:
        return str(exc)
    item = result["item"]
    in_browser = result["state"] == "web"
    remember_media("Spotify", "Spotify", result["url"], where="browser" if in_browser else "app")
    status = {
        "playing": "Tocando no app do Spotify",
        "opened": "Aberto no app, sem reprodução confirmada",
        "unverified": "Aberto no app, sem reprodução confirmada",
        "search": "Só a busca foi aberta",
        "web": "Spotify Web: aperte play",
    }[result["state"]]
    title = result["now"] if result["state"] == "playing" else (item["name"] if item else query)
    await show_card("media", {"service": "Spotify", "title": title, "url": result["url"], "channel": status, "thumbnail": ""})
    logger.info("Spotify (%s): %s", result["state"], item["uri"] if item else query)
    return describe_spotify(result, query)


async def _open_twitch(query: str) -> str:
    await net_activity(["twitch.tv"], "request")
    try:
        result = await _run("open_streaming", f"Twitch: {query}", open_twitch, query)
    except PCControlError as exc:
        return str(exc)
    channel = result["channel"]
    remember_media("Twitch", channel["name"] if channel else "Twitch", result["url"])
    if channel:
        status = "AO VIVO" if channel["live"] and not channel["rerun"] else ("Reprise" if channel["live"] else "Offline")
        card = {"title": channel["title"] or channel["name"], "channel": f"{channel['name']} · {status}"}
    else:
        card = {"title": query, "channel": "Busca da Twitch"}
    await show_card("media", {"service": "Twitch", "url": result["url"], "thumbnail": "", **card})
    return describe_twitch(result, query)


@function_tool()
async def open_streaming(
    context: RunContext, service: str, query: str | None = None, monitor: str | None = None
) -> str:
    """Open a streaming/music service, optionally with something to find or play.

    - Spotify + query: tries to really play it in the Spotify desktop app and says whether
      playback was confirmed (otherwise it says it only opened the item or the search).
    - Twitch + query (a channel name): opens that channel and says if it is live, a rerun or offline.
    - Other services only open their search page: nothing starts playing by itself.

    Args:
        service: Netflix, Prime Video, Spotify, Twitch, Globoplay, Disney+, Max, Crunchyroll, Deezer or YouTube.
        query: Optional title, artist, song, show or channel.
        monitor: Only when the user says where to open it. Screen as the user says it: its number in the Windows Settings ("1", "3") or its
            name ("notebook", "vertical", "de cima", "da esquerda" or a nickname like "tela de código").
            The service opens in its own browser window moved there (not for the Spotify app).
    """
    try:
        label, url, searched = streaming_url(service, query)
    except PCControlError as exc:
        return str(exc)
    monitor = _screen_ref(monitor)  # type: ignore[assignment]
    not_moved = (
        f" (Não levei para a tela pedida ({monitor}): isso só vale para sites abertos numa janela nova.)"
        if monitor
        else ""
    )
    if label == "Spotify" and query:
        return await _open_spotify(query) + not_moved
    if label == "Twitch" and query:
        return await _open_twitch(query) + not_moved

    try:
        await net_activity([host_of(url)], "request")
        what = f"o {label}" + (f" buscando '{query}'" if query and searched else "")
        if monitor is None:
            await _run("open_streaming", label, webbrowser.open, url, 2)
            result = f"Abri {what}."
        else:
            result = await _run("open_streaming", label, open_in_new_window, what, url, monitor)
    except PCControlError as exc:
        return str(exc)
    remember_media(label, label, url)
    await show_card("media", {"service": label, "title": query or label, "url": url, "channel": "", "thumbnail": ""})
    if query and not searched:
        return f"{result} A busca direta não é suportada nele, então procure '{query}' por lá. Nada está tocando."
    if query:
        return f"{result} Só mostra os resultados da busca: nada está tocando até o usuário escolher."
    return result


@function_tool()
async def open_app(context: RunContext, name: str, monitor: str | None = None) -> str:
    """Open an installed application by name (any app in the Start Menu) and bring its window to the front.

    It checks that a visible window really appeared; report exactly what the result says
    (it may say the app is hidden in the tray or did not open). Never opens installers or uninstallers.

    Args:
        name: App name, e.g. "Spotify", "calculadora", "VS Code", "WhatsApp", "Steam".
        monitor: Only when the user says where to open it. Screen as the user says it: its number in the Windows Settings ("1", "3") or its
            name ("notebook", "vertical", "de cima", "da esquerda" or a nickname like "tela de código").
    """
    try:
        result = await _run("open_app", name, launch_app, name, monitor)
        logger.info("App aberto: %s → %s", name, result)
        return result
    except PCControlError as exc:
        return str(exc)


@function_tool()
async def close_app(context: RunContext, name: str) -> str:
    """Close an open application gracefully (like clicking the X).

    It waits for the process to really exit; if the result says it is still running
    (tray, unsaved work), tell the user that instead of saying it closed.
    System processes and Jarvis itself are protected.

    Args:
        name: App name, e.g. "Spotify", "Discord", "bloco de notas".
    """
    try:
        result = await _run("close_app", name, close_app_processes, name)
        logger.info("Fechar app %s → %s", name, result)
        return result
    except PCControlError as exc:
        return str(exc)


@function_tool()
async def browser_tab(
    context: RunContext,
    action: Literal["new", "close", "next", "previous", "reopen", "switch"],
    name: str | None = None,
) -> str:
    """Control tabs of the open web browser (Edge, Chrome...), only for websites.

    The panels of the Jarvis HUD ("abas"/"abinhas" on the screen, on the left, Reprodução,
    Leitura de tela, Timer...) are NOT browser tabs: use manage_hud_panels for them.

    To close a video, live or music Jarvis opened ("fecha a aba de reprodução", "fecha o vídeo"),
    use action="close" with the title the media tool reported, or just name="reprodução":
    the last opened media is found by its exact title. Closing is never pausing.

    Args:
        action: new (open a new tab), close, next, previous, reopen (last closed tab) or switch.
        name: Text from the tab title for close/switch, e.g. "YouTube" or "Tudo Gostoso".
            Required for close.
    """
    if action == "close" and not (name or "").strip():
        return (
            "NADA foi fechado: para fechar uma aba do navegador diga o site (ex.: 'YouTube'). "
            "Se o usuário falou de uma aba/painel do HUD, use manage_hud_panels."
        )
    try:
        result = await _run("browser_tab", name or action, browser_tab_action, action, name)
        logger.info("Aba do navegador: %s %s", action, name or "")
        return result
    except PCControlError as exc:
        return str(exc)


@function_tool()
async def media_control(
    context: RunContext,
    action: Literal["play_pause", "next", "previous", "stop"],
) -> str:
    """Pause/resume or skip whatever media is playing (YouTube, Spotify, Netflix…) with the media keys.

    This never closes anything. To close a video, live or music Jarvis opened, use
    browser_tab(action="close", name=<its title>); for an app (e.g. Spotify) use close_app.

    Never use it to close anything: closing the HUD's Reprodução panel is manage_hud_panels.

    Args:
        action: play_pause (toggles), next, previous or stop.
    """
    try:
        await _run("media_control", action, press_media_key, action)
        return (
            f"Tecla de mídia '{action}' enviada. Ela só pausa, retoma ou pula: não fecha nada, e não sei "
            "se a mídia ficou tocando ou pausada."
        )
    except PCControlError as exc:
        return str(exc)


@function_tool()
async def set_volume(
    context: RunContext,
    action: Literal["set", "up", "down", "mute", "unmute"],
    level: int | None = None,
) -> str:
    """Change the computer's master volume.

    Args:
        action: set (to an exact level), up, down, mute or unmute.
        level: 0-100 for "set"; optional step for up/down (default 10).
    """
    try:
        value = await _run("set_volume", action, change_volume, action, level)
    except PCControlError as exc:
        return str(exc)
    if action == "mute":
        return "Som silenciado."
    if action == "unmute":
        return f"Som reativado em {value}%."
    return f"Volume em {value}%."


@function_tool()
async def open_folder(context: RunContext, folder: str) -> str:
    """Open a personal folder in the file explorer.

    Args:
        folder: Downloads, Documentos, Área de trabalho, Imagens, Músicas or Vídeos.
    """
    try:
        path = await asyncio.to_thread(resolve_folder, folder)
        await _run("open_folder", path.name, open_path, path)
        return f"Abri a pasta {path.name}."
    except PCControlError as exc:
        return str(exc)


def lock_workstation() -> None:
    """Bloqueia a tela do Windows (também usado pela presença quando o usuário sai)."""
    _require_windows("Bloquear a tela")
    import ctypes

    ctypes.windll.user32.LockWorkStation()


@function_tool()
async def lock_computer(context: RunContext) -> str:
    """Lock the computer screen (the user will need their password to come back)."""
    if not IS_WINDOWS:
        return "Bloquear a tela só está disponível no Windows por enquanto."

    await tool_status("lock_computer", "running")
    lock_workstation()
    await tool_status("lock_computer", "done")
    logger.info("Tela bloqueada a pedido do usuário.")
    return "Tela bloqueada."


@function_tool()
async def take_screenshot(context: RunContext) -> str:
    """Take a screenshot and save it to the Pictures/Jarvis folder."""
    try:
        path = await _run("take_screenshot", None, screenshot_to_pictures)
        logger.info("Captura salva em %s", path)
        return f"Captura salva em Imagens/Jarvis como {path.name}."
    except PCControlError as exc:
        return str(exc)


@function_tool()
async def manage_screens(
    context: RunContext,
    action: Literal["list", "nickname", "forget_nickname", "renumber", "confirm"],
    screen: str | None = None,
    name: str | None = None,
    number: int | None = None,
) -> str:
    """See, name and renumber the user's screens (telas/monitores).

    Screens are numbered like the "Identificar" button of the Windows Settings (Sistema > Tela)
    and also have names: "notebook" (built-in screen), "vertical", "de cima", "da esquerda"...
    plus nicknames the user gives. Every tool with `monitor` accepts any of these.

    Args:
        action: list (number, names and nicknames of each screen; also shown on the HUD);
            nickname ("salva a tela vertical como tela de código" → screen="vertical",
            name="tela de código"); forget_nickname (name); renumber when the user says a number
            is wrong ("a tela 1 é o notebook" → screen="notebook", number=1); confirm when the user
            says the numbers match the Windows Settings.
        screen: Which screen, by number or name ("2", "notebook", "de cima", a nickname).
        name: The nickname, for nickname/forget_nickname.
        number: The number the Windows Settings show on that screen, for renumber.
    """
    try:
        result = await _run("manage_screens", name or screen or action, screens_action, action, screen, name, number)
    except PCControlError as exc:
        return str(exc)
    if action == "list":
        screens = await asyncio.to_thread(win_desktop.monitors)
        lines = "\n".join(f"- {line}" for line in win_desktop.describe_monitors(screens).split("; "))
        await show_card("note", {"title": "Telas", "content": lines})
    logger.info("Telas: %s → %s", action, result)
    return result


@function_tool()
async def manage_layouts(
    context: RunContext,
    action: Literal["save", "apply", "list", "delete"],
    name: str | None = None,
) -> str:
    """Save and restore window layouts ("modo trabalho"): which app sits on which screen, and where.

    - save: captures every visible window (app, title, screen, position, maximized) under `name`.
    - apply: reopens the apps that are missing and puts each window back in place ("modo
      trabalho", "ativa o layout estudo"). Sites and folders are not reopened.
    - list / delete.
    After apply, "desfaz" = arrange_windows(action="undo").

    Args:
        action: save, apply, list or delete.
        name: Layout name, e.g. "trabalho" (for "modo trabalho"), "estudo", "jogo".
    """
    try:
        result = await _run("manage_layouts", name or action, layouts_action, action, name)
    except PCControlError as exc:
        return str(exc)
    logger.info("Layouts: %s %s → %s", action, name or "", result)
    return result


@function_tool()
async def arrange_windows(
    context: RunContext,
    action: Literal["gather", "move_all", "show_desktop", "undo"],
    monitor: str | None = None,
    from_monitor: str | None = None,
) -> str:
    """Move or hide many windows at once, and undo it.

    - gather: every window to one screen ("organiza tudo pro notebook" → monitor="notebook").
    - move_all: the windows of one screen to another ("manda tudo do notebook pro monitor de
      cima" → from_monitor="notebook", monitor="de cima").
    - show_desktop: minimize everything ("mostra a área de trabalho").
    - undo: put back every window of the last of these actions or of the last layout applied
      ("desfaz", "volta tudo", "traz as janelas de volta").
    The HUD's browser window is never moved or hidden by these actions.

    Args:
        action: gather, move_all, show_desktop or undo.
        monitor: Destination screen for gather/move_all: number in the Windows Settings or name.
        from_monitor: Source screen for move_all.
    """
    detail = " → ".join(str(item) for item in (from_monitor, monitor) if item) or action
    try:
        result = await _run("arrange_windows", detail, arrange_action, action, monitor, from_monitor)
    except PCControlError as exc:
        return str(exc)
    logger.info("Organizar janelas: %s → %s", action, result)
    return result


def build_pc_tools() -> list[Any]:
    return [
        open_website,
        play_youtube,
        open_streaming,
        open_app,
        close_app,
        browser_tab,
        media_control,
        set_volume,
        open_folder,
        lock_computer,
        take_screenshot,
        manage_window,
        manage_screens,
        manage_layouts,
        arrange_windows,
        look_at_screen,
        save_shortcut,
    ]
