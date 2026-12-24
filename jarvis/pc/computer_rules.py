"""Mouse e teclado (MOU-20): as travas. Pedidos de ação, risco, texto sensível, janelas bloqueadas, atalhos permitidos e a conta das caixas (box_2d)."""

from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass
from typing import Any

from jarvis.core.confirmation import is_question, strip_accents
from jarvis.pc import win_desktop

IS_WINDOWS = sys.platform == "win32"

PROTOCOL = "MOU-20"

HUD_TITLE = "J.A.R.V.I.S."

STATE_KEY = "computer_use"

PENDING_KEY = "pending_screen_action"

DICTATION_KEY = "dictation"  # controlador do modo ditado (dictation.py) em session.userdata

# Modelo de visão (API normal do Gemini). O gemini-3.8-flash está no plano gratuito, é o
# usado na documentação de detecção (box_2d 0-1000) e o recomendado para computer use.
DEFAULT_VISION_MODEL = "gemini-3.8-flash"

MAX_ACTIONS_PER_REQUEST = 10

MAX_LOOP_STEPS = 8

MAX_TYPE_CHARS = 500

MAX_KEY_REPEAT = 10

MAX_SCROLL_NOTCHES = 15

MAX_TARGET_CHARS = 160

PENDING_TTL_SECONDS = 120.0

# Quanto esperar a transcrição da fala chegar ao histórico (o Gemini Live às vezes chama a
# ferramenta antes do texto final da fala).
REQUEST_WAIT_SECONDS = 2.5

REQUEST_POLL_SECONDS = 0.2

GLIDE_SECONDS = 0.45

GLIDE_STEPS = 28

TAKEOVER_TOLERANCE_PX = 12

TYPE_DELAY_SECONDS = 0.02

KEY_GAP_SECONDS = 0.004

STEP_SETTLE_SECONDS = 0.8

LOG_LIMIT = 8

HUD_CROP = (1200, 750)

Region = tuple[int, int, int, int]

Box = tuple[int, int, int, int]  # [ymin, xmin, ymax, xmax] normalizado 0-1000


class ComputerUseError(Exception):
    """Ação recusada ou que falhou; a mensagem é repassada ao usuário."""


class UserTookOver(ComputerUseError):
    """O usuário mexeu no mouse, apertou ESC ou pediu para parar."""


# ───────────────────────── texto: pedidos, riscos e dados sensíveis ─────────────────────────


def norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", strip_accents(text or "").lower()).strip()


def _truncate(text: str, limit: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# Verbos de quem pede uma ação na tela. A trava é larga de propósito: o que ela barra é a
# ação disparada por um pedido de LEITURA ("o que tem na tela?", "lê esse email"), onde o
# texto na tela poderia estar tentando dar ordens.
ACTION_STEMS = (
    r"clic", r"cliq", r"click", r"apert", r"pression", r"digit", r"escrev", r"rola", r"role\b",
    r"rolar", r"scroll", r"desce\b", r"descer", r"desca\b", r"sobe\b", r"subir", r"suba\b",
    r"move", r"mova", r"mover", r"mexe", r"mexa", r"passa\b", r"passe\b", r"passar",
    r"selecion", r"marca", r"marque", r"desmarc", r"abre", r"abra", r"abrir", r"fecha",
    r"feche", r"entra", r"entre\b", r"ativa", r"ative", r"desativ", r"liga\b", r"ligue",
    r"desliga", r"pausa", r"pause", r"play", r"toca\b", r"toque", r"tocar", r"pula", r"pule",
    r"copia", r"copie\b", r"cola\b", r"cole\b", r"colar", r"salva", r"salve", r"enter",
    r"esc\b", r"escape", r"tab\b", r"preench", r"pesquis", r"busca", r"busque", r"procura",
    r"procure", r"faz\b", r"faca\b", r"faco\b", r"fazer", r"usa\b", r"use\b", r"usar",
    r"mouse", r"teclad", r"cursor", r"vai\b", r"va\b", r"volta", r"volte", r"avanca",
    r"avance", r"confirm", r"cancel", r"aceit", r"envia", r"envie", r"enviar", r"manda",
    r"mande", r"mandar", r"atalho", r"ctrl", r"control", r"alt\b", r"seta", r"page",
    r"maximiz", r"minimiz", r"zoom", r"amplia", r"aumenta", r"diminui", r"troca", r"troque",
    r"muda", r"mude", r"coloca", r"coloque", r"botao", r"apaga", r"apague", r"desfaz",
    r"refaz", r"recarreg", r"atualiz", r"arrasta", r"escolh", r"posta", r"poste", r"postar", r"publi",
    r"compartilh", r"respond", r"comenta", r"curt",
)

ACTION_REQUEST = re.compile(r"\b(?:" + "|".join(ACTION_STEMS) + r")")

STOP_WORDS = {"para", "pare", "parar", "stop", "chega", "cancela", "cancelar", "espera", "aguarda", "solta"}

LEADING_WORDS = {"jarvis", "ok", "ei", "hey"}


def is_action_request(utterance: str | None) -> bool:
    """Some clause of the utterance asks for an action; a question ("o que esse código faz?") never does."""
    clauses = re.split(r"[,.;:!?\n]+", norm(utterance))
    return any(ACTION_REQUEST.search(clause) and not is_question(clause) for clause in clauses)


def wants_stop(utterance: str | None) -> bool:
    """'Jarvis, para', 'para!', 'chega', 'cancela' — the user wants Jarvis to let go."""
    tokens = re.findall(r"[a-z0-9]+", norm(utterance))
    while tokens and tokens[0] in LEADING_WORDS:
        tokens.pop(0)
    return bool(tokens) and tokens[0] in STOP_WORDS and len(tokens) <= 4


RISK_LABELS = {
    "send": "enviar",
    "buy": "comprar",
    "pay": "pagar",
    "publish": "publicar",
    "delete": "apagar",
    "confirm": "confirmar",
    "unknown": "disparar",  # clique no ponto apontado sem saber o que tem ali
}

RISK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("send", re.compile(r"\b(envi(ar|a|e|o)|send|submit|submeter|mandar|responder|reply|encaminhar|forward)\b")),
    (
        "buy",
        re.compile(
            r"\b(compr(ar|a|e|o)|buy|checkout|finalizar (pedido|compra)|place order|fazer pedido|"
            r"assinar|subscribe|contratar)\b"
        ),
    ),
    ("pay", re.compile(r"\b(pag(ar|ue|a|amento)|pay|payment|pix|transfer\w*|doar|donate)\b")),
    (
        "publish",
        re.compile(r"\b(public(ar|a|ue)|publish|postar|poste|post|tweet|tuitar|compartilhar|share|transmitir|go live)\b"),
    ),
    (
        "delete",
        re.compile(
            r"\b(apag(ar|a|ue)|exclu(ir|a|i)|delet\w*|remov(er|a|e)|lixeira|trash|esvaziar|descartar|discard|"
            r"formatar disco|desinstal\w*|uninstall|redefinir|reset\w*|erase|wipe|cancelar assinatura|encerrar conta)\b"
        ),
    ),
    (
        "confirm",
        re.compile(r"\b(confirm\w*|aceitar|aceito|accept|concordo|agree|permitir|allow|autorizar|authorize|instalar|install)\b"),
    ),
)


def risk_of(*texts: str | None) -> str | None:
    """Category ('send', 'buy', 'pay', 'publish', 'delete', 'confirm') of a click, if risky."""
    for text in texts:
        cleaned = norm(text)
        if not cleaned:
            continue
        for category, pattern in RISK_PATTERNS:
            if pattern.search(cleaned):
                return category
    return None


SENSITIVE_WORDS = re.compile(
    r"\b(senha|senhas|password|passwd|passcode|pin|cvv|cvc|codigo de seguranca|security code|cartao de credito|"
    r"cartao de debito|numero do cartao|card number|credit card|cpf|cnpj|rg|passaporte|passport|token|api key|"
    r"chave de api|chave secreta|secret key|2fa|codigo de verificacao|verification code|otp|seed phrase|"
    r"frase de recuperacao)\b"
)

NOT_A_FIELD = re.compile(r"\b(esqueci|forgot|recuperar|redefinir|reset|mostrar|show|lembrar)\b")

SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}"),
)

LONG_TOKEN = re.compile(r"\S{24,}")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _cpf_ok(digits: str) -> bool:
    if len(digits) != 11 or len(set(digits)) == 1:
        return False
    for size in (9, 10):
        total = sum(int(digits[i]) * (size + 1 - i) for i in range(size))
        if (total * 10 % 11) % 10 != int(digits[size]):
            return False
    return True


def _cnpj_ok(digits: str) -> bool:
    if len(digits) != 14 or len(set(digits)) == 1:
        return False
    for size, weights in ((12, (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)), (13, (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2))):
        total = sum(int(digits[i]) * weights[i] for i in range(size))
        check = 11 - total % 11
        if (0 if check >= 10 else check) != int(digits[size]):
            return False
    return True


def _looks_like_token(word: str) -> bool:
    has = [any(c.islower() for c in word), any(c.isupper() for c in word), any(c.isdigit() for c in word)]
    return sum(has) >= 3 and not word.lower().startswith(("http://", "https://", "www."))


def sensitive_text_reason(text: str) -> str | None:
    """Why `text` must not be typed (password, card, document, key), or None."""
    cleaned = norm(text)
    if SENSITIVE_WORDS.search(cleaned):
        return "fala de senha, cartão, documento ou chave"
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            return "parece uma chave ou token secreto"
    for run in re.findall(r"(?:\d[ .\-/]?){11,19}", text):
        digits = re.sub(r"\D", "", run)
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            return "parece um número de cartão"
        if _cpf_ok(digits) or _cnpj_ok(digits):
            return "parece um CPF ou CNPJ"
    if any(_looks_like_token(word) for word in LONG_TOKEN.findall(text)):
        return "parece uma senha ou chave"
    return None


def is_sensitive_target(text: str | None) -> bool:
    cleaned = norm(text)
    return bool(SENSITIVE_WORDS.search(cleaned)) and not NOT_A_FIELD.search(cleaned)


SHELL_WORDS = {
    "cmd", "powershell", "pwsh", "wt", "bash", "wsl", "sh", "regedit", "msconfig", "mmc", "gpedit", "gpedit.msc",
    "taskmgr", "rundll32", "mshta", "wscript", "cscript", "certutil", "bitsadmin", "reg", "schtasks", "diskpart",
    "shutdown", "netsh", "bcdedit", "vssadmin", "wmic", "msiexec", "iwr", "iex", "invoke-expression",
    "invoke-webrequest", "start-process", "curl", "wget", "control", "services.msc", "secpol.msc",
}

COMMAND_PREFIXES = ("ms-settings:", "shell:", "javascript:", "vbscript:", "file:", "\\\\", "%comspec%", "%systemroot%")

COMMAND_FRAGMENTS = ("&&", "||", "| iex", "|iex", "-encodedcommand", "invoke-expression", "downloadstring", "frombase64string", "start-process", "/c ", " -command")

EXECUTABLE_PATH = re.compile(r"^[a-z]:\\.*\.(exe|bat|cmd|ps1|vbs|msi|lnk|com|scr|hta)\b")


def looks_like_command(text: str) -> bool:
    """True for text that would run something if typed in a launcher, terminal or address bar."""
    cleaned = norm(text).strip("\"' ")
    if not cleaned:
        return False
    first = cleaned.split()[0].removesuffix(".exe")
    return (
        first in SHELL_WORDS
        or cleaned.startswith(COMMAND_PREFIXES)
        or any(fragment in cleaned for fragment in COMMAND_FRAGMENTS)
        or EXECUTABLE_PATH.match(cleaned) is not None
    )


# ───────────────────────── janelas proibidas ─────────────────────────

_TERMINAL = "um terminal"

_UAC = "a janela de permissão do Windows (UAC)"

_SECURITY = "a Segurança do Windows"

_SETTINGS = "as configurações do sistema"

_VAULT = "um gerenciador de senhas"

BLOCKED_PROCESSES = {
    "consent.exe": _UAC,
    "credentialuibroker.exe": "uma janela de credenciais do Windows",
    "lockapp.exe": "a tela de bloqueio",
    "logonui.exe": "a tela de login",
    "securityhealthsystray.exe": _SECURITY,
    "securityhealthhost.exe": _SECURITY,
    "sechealthui.exe": _SECURITY,
    "smartscreen.exe": _SECURITY,
    "msmpeng.exe": _SECURITY,
    "systemsettings.exe": _SETTINGS,
    "systemsettingsadminflows.exe": _SETTINGS,
    "useraccountcontrolsettings.exe": _UAC,
    "control.exe": _SETTINGS,
    "mmc.exe": _SETTINGS,
    "msconfig.exe": _SETTINGS,
    "regedit.exe": "o Editor do Registro",
    "taskmgr.exe": "o Gerenciador de Tarefas",
    "cmd.exe": _TERMINAL,
    "powershell.exe": _TERMINAL,
    "powershell_ise.exe": _TERMINAL,
    "pwsh.exe": _TERMINAL,
    "windowsterminal.exe": _TERMINAL,
    "openconsole.exe": _TERMINAL,
    "conhost.exe": _TERMINAL,
    "wt.exe": _TERMINAL,
    "wsl.exe": _TERMINAL,
    "wslhost.exe": _TERMINAL,
    "bash.exe": _TERMINAL,
    "mintty.exe": _TERMINAL,
    "keepass.exe": _VAULT,
    "keepassxc.exe": _VAULT,
    "1password.exe": _VAULT,
    "bitwarden.exe": _VAULT,
    "dashlane.exe": _VAULT,
    "nordpass.exe": _VAULT,
    "enpass.exe": _VAULT,
    "roboform.exe": _VAULT,
}

BLOCKED_CLASSES = {
    "ConsoleWindowClass": _TERMINAL,
    "CASCADIA_HOSTING_WINDOW_CLASS": _TERMINAL,
    "Credential Dialog Xaml Host": "uma janela de credenciais do Windows",
    "$$$Secure UAP Dummy Window Class For Interim Dialog": _UAC,
}

BLOCKED_TITLE_WORDS = {
    "controle de conta de usuario": _UAC,
    "user account control": _UAC,
    "seguranca do windows": _SECURITY,
    "windows security": _SECURITY,
    "windows defender": _SECURITY,
    "microsoft defender": _SECURITY,
    "firewall": _SECURITY,
    "bitlocker": _SECURITY,
    "editor do registro": "o Editor do Registro",
    "registry editor": "o Editor do Registro",
    "gerenciador de tarefas": "o Gerenciador de Tarefas",
    "task manager": "o Gerenciador de Tarefas",
    "painel de controle": _SETTINGS,
    "control panel": _SETTINGS,
    "gerenciador de credenciais": "o Gerenciador de Credenciais",
    "credential manager": "o Gerenciador de Credenciais",
    "politica de grupo": _SETTINGS,
    "group policy": _SETTINGS,
    "prompt de comando": _TERMINAL,
    "command prompt": _TERMINAL,
    "windows powershell": _TERMINAL,
}

RUN_DIALOG_TITLES = {"executar", "run"}

# Digitar na busca/Menu Iniciar lança programas: para abrir apps existe o open_app.
LAUNCHER_PROCESSES = {
    "searchhost.exe",
    "searchapp.exe",
    "searchui.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
}

BLOCKED_TARGET_WORDS = re.compile(
    r"\b(terminal|powershell|prompt de comando|command prompt|cmd|executar|editor do registro|regedit|"
    r"gerenciador de tarefas|task manager|seguranca do windows|windows security|defender|firewall|"
    r"controle de conta|user account control|painel de controle|control panel)\b"
)

MESSAGING_PROCESSES = {
    "whatsapp.exe", "whatsapp.root.exe", "telegram.exe", "discord.exe", "slack.exe", "teams.exe", "ms-teams.exe",
    "olk.exe", "outlook.exe", "thunderbird.exe", "signal.exe", "messenger.exe",
}

MESSAGING_TITLE = re.compile(
    r"\b(whatsapp|telegram|discord|slack|teams|gmail|outlook|messenger|instagram|facebook|linkedin|twitter|signal|"
    r"caixa de entrada|inbox)\b"
)

SEND_REQUEST = re.compile(r"\b(envi\w*|mand(a|e|ar)\b|send|enter|publi\w*|post\w*|respond\w*)")


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    class_name: str
    process: str


def blocked_reason(window: WindowInfo | None, typing: bool = False) -> str | None:
    """Where Jarvis must never click or type, described for the refusal message."""
    if window is None:
        return None
    if window.process in BLOCKED_PROCESSES:
        return BLOCKED_PROCESSES[window.process]
    if window.class_name in BLOCKED_CLASSES:
        return BLOCKED_CLASSES[window.class_name]
    title = norm(window.title)
    if window.class_name == "#32770" and title in RUN_DIALOG_TITLES:
        return "a caixa Executar do Windows"
    for words, description in BLOCKED_TITLE_WORDS.items():
        if words in title:
            return description
    if typing and window.process in LAUNCHER_PROCESSES:
        return "a busca do Menu Iniciar (para abrir apps eu uso o open_app)"
    return None


def is_messaging(window: WindowInfo | None) -> bool:
    if window is None:
        return False
    return window.process in MESSAGING_PROCESSES or MESSAGING_TITLE.search(norm(window.title)) is not None


def is_hud(window: WindowInfo | None) -> bool:
    return window is not None and HUD_TITLE.lower() in window.title.lower()


# ───────────────────────── teclas e allowlist de atalhos ─────────────────────────

MODIFIERS = ("ctrl", "shift", "alt", "win")

KEY_ALIASES = {
    "control": "ctrl", "controle": "ctrl", "ctl": "ctrl", "strg": "ctrl",
    "escape": "esc", "return": "enter", "retorno": "enter",
    "windows": "win", "super": "win", "meta": "win", "tecla windows": "win",
    "page up": "pageup", "pgup": "pageup", "pagina acima": "pageup", "pagina para cima": "pageup",
    "page down": "pagedown", "pgdn": "pagedown", "pagina abaixo": "pagedown", "pagina para baixo": "pagedown",
    "seta para cima": "up", "seta pra cima": "up", "seta cima": "up", "cima": "up", "arrowup": "up",
    "seta para baixo": "down", "seta pra baixo": "down", "seta baixo": "down", "baixo": "down", "arrowdown": "down",
    "seta para esquerda": "left", "seta pra esquerda": "left", "seta esquerda": "left", "esquerda": "left", "arrowleft": "left",
    "seta para direita": "right", "seta pra direita": "right", "seta direita": "right", "direita": "right", "arrowright": "right",
    "espaco": "space", "barra de espaco": "space", "spacebar": "space",
    "apagar": "backspace", "back": "backspace", "retroceder": "backspace",
    "del": "delete", "deletar": "delete", "excluir": "delete",
    "inicio": "home", "fim": "end", "tabulacao": "tab",
    "+": "plus", "mais": "plus", "=": "plus", "-": "minus", "menos": "minus",
}

VK_CODES = {
    "ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
    "enter": 0x0D, "esc": 0x1B, "tab": 0x09, "space": 0x20, "backspace": 0x08, "delete": 0x2E,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22, "plus": 0xBB, "minus": 0xBD,
    **{f"f{n}": 0x6F + n for n in range(1, 13)},
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
    **{str(d): 0x30 + d for d in range(10)},
}

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C}


def _key_names(text: str) -> list[str]:
    if text in KEY_ALIASES or text in VK_CODES:
        return [KEY_ALIASES.get(text, text)]
    parts = [part.strip() for part in re.split(r"\s*\+\s*|\s*-\s*(?=\S)", text) if part.strip()]
    if text.endswith("++"):
        parts.append("plus")
    names: list[str] = []
    for part in parts:
        name = KEY_ALIASES.get(part, part)
        if name not in VK_CODES and " " in part:  # "ctrl c", "alt tab"
            names.extend(KEY_ALIASES.get(word, word) for word in part.split())
        else:
            names.append(name)
    return names


def parse_combo(keys: str) -> str:
    """'Ctrl + Shift + T', 'controle+c', 'seta pra baixo' -> 'ctrl+shift+t', 'ctrl+c', 'down'.

    Modifiers always come out in the order ctrl, shift, alt, win, so the allowlist can be
    compared as plain strings.
    """
    names = _key_names(norm(keys).replace(" mais ", "+"))
    unknown = [name for name in names if name not in VK_CODES]
    if not names or unknown:
        raise ComputerUseError(f"Não reconheço a tecla '{_truncate(', '.join(unknown) or keys, 40)}'.")
    modifiers = [m for m in MODIFIERS if m in names]
    others = [name for name in names if name not in MODIFIERS]
    if len(others) > 1 or len(set(names)) != len(names):
        raise ComputerUseError(f"'{_truncate(keys, 40)}' não é um atalho válido: use uma tecla, com ou sem modificadores.")
    return "+".join(modifiers + others)


ALLOWED_COMBOS = frozenset(
    parse_combo(combo)
    for combo in (
        "enter", "esc", "tab", "shift+tab", "space", "backspace", "delete",
        "up", "down", "left", "right", "home", "end", "pageup", "pagedown", "f5", "f11",
        "shift+up", "shift+down", "shift+left", "shift+right", "shift+home", "shift+end",
        "ctrl+a", "ctrl+c", "ctrl+v", "ctrl+x", "ctrl+z", "ctrl+y", "ctrl+s", "ctrl+f", "ctrl+t", "ctrl+w",
        "ctrl+n", "ctrl+l", "ctrl+r", "ctrl+tab", "ctrl+shift+tab", "ctrl+shift+t", "ctrl+home", "ctrl+end",
        "ctrl+plus", "ctrl+minus", "ctrl+0", "ctrl+left", "ctrl+right", "ctrl+backspace",
        "ctrl+shift+left", "ctrl+shift+right",
        "alt+tab", "alt+shift+tab", "alt+left", "alt+right",
        "win+d", "win+e", "win+m", "win+tab", "win+up", "win+down", "win+left", "win+right",
        "win+shift+left", "win+shift+right",
    )
)

# Atalhos recusados com um motivo específico (o resto só "não está na lista").
FORBIDDEN_COMBOS = {
    parse_combo(combo): reason
    for combo, reason in {
        "win": "abre o Menu Iniciar, que executa programas",
        "win+r": "abre a caixa Executar",
        "win+x": "abre o menu com o terminal",
        "win+s": "abre a busca que executa programas",
        "win+i": "abre as Configurações do Windows",
        "win+l": "bloqueia a tela (para isso existe o lock_computer)",
        "ctrl+alt+delete": "abre a tela de segurança do Windows",
        "ctrl+shift+esc": "abre o Gerenciador de Tarefas",
        "alt+f4": "fecha janelas e, na área de trabalho, abre o desligamento",
        "ctrl+enter": "envia mensagens e formulários em muitos apps",
        "ctrl+shift+enter": "executa como administrador em vários lugares",
        "f12": "abre as ferramentas de desenvolvedor com console",
        "ctrl+shift+i": "abre as ferramentas de desenvolvedor com console",
        "ctrl+shift+j": "abre o console do navegador",
        "ctrl+p": "imprime",
    }.items()
}


def check_combo(combo: str) -> None:
    if combo in FORBIDDEN_COMBOS:
        raise ComputerUseError(f"Recusado: '{combo}' {FORBIDDEN_COMBOS[combo]}. Esse atalho não está liberado.")
    if combo not in ALLOWED_COMBOS:
        raise ComputerUseError(
            f"Recusado: o atalho '{combo}' não está na lista liberada (copiar, colar, desfazer, salvar, "
            "buscar, abas, setas, Enter, Esc, Alt+Tab, Win+D...)."
        )


# ───────────────────────── geometria: caixa 0-1000 → pixel físico ─────────────────────────


def region_of(monitor: win_desktop.Monitor) -> Region:
    return (monitor.left, monitor.top, monitor.right, monitor.bottom)


def virtual_region(monitors: list[win_desktop.Monitor]) -> Region:
    """Bounding box of every monitor: what ImageGrab(all_screens=True) captures."""
    return (
        min(m.left for m in monitors),
        min(m.top for m in monitors),
        max(m.right for m in monitors),
        max(m.bottom for m in monitors),
    )


def parse_box(value: Any) -> Box | None:
    """[ymin, xmin, ymax, xmax] in 0-1000 (a 2-item [y, x] point becomes a tiny box)."""
    if not isinstance(value, (list, tuple)) or len(value) not in (2, 4):
        return None
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if any(math.isnan(n) for n in numbers):
        return None
    if len(numbers) == 2:
        y, x = numbers
        numbers = [y - 4, x - 4, y + 4, x + 4]
    ymin, xmin, ymax, xmax = (max(0, min(1000, round(n))) for n in numbers)
    ymin, ymax = sorted((ymin, ymax))
    xmin, xmax = sorted((xmin, xmax))
    if ymax == ymin or xmax == xmin:
        return None
    return (ymin, xmin, ymax, xmax)


def box_center(box: Box) -> tuple[float, float]:
    """(x, y) normalized 0-1000."""
    ymin, xmin, ymax, xmax = box
    return ((xmin + xmax) / 2, (ymin + ymax) / 2)


def normalized_to_desktop(x: float, y: float, region: Region) -> tuple[int, int]:
    """Normalized 0-1000 point on a screenshot -> physical virtual-desktop pixel.

    The region is the physical rectangle the screenshot covers (monitor offsets can be
    negative, e.g. a monitor left of the primary). It does not depend on the size of the
    image sent to the model, so a downscaled print still lands on the right pixel.
    """
    left, top, right, bottom = region
    px = left + round(x / 1000 * (right - left))
    py = top + round(y / 1000 * (bottom - top))
    return (min(max(px, left), right - 1), min(max(py, top), bottom - 1))


def box_to_image(box: Box, size: tuple[int, int]) -> tuple[int, int, int, int]:
    """Normalized box -> (left, top, right, bottom) pixels of an image of `size`."""
    width, height = size
    ymin, xmin, ymax, xmax = box
    return (round(xmin / 1000 * width), round(ymin / 1000 * height), round(xmax / 1000 * width), round(ymax / 1000 * height))


def desktop_to_image(point: tuple[int, int], region: Region, size: tuple[int, int]) -> tuple[int, int]:
    left, top, right, bottom = region
    return (
        round((point[0] - left) * size[0] / max(1, right - left)),
        round((point[1] - top) * size[1] / max(1, bottom - top)),
    )
