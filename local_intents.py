"""Reconhecedor local de comandos rápidos (LOC-48), sem modelo e sem internet.

Recebe a transcrição de uma fala ("Jarvis, volume trinta", "pausa a música", "abre o Spotify") e
devolve a ação de um conjunto fechado, ou ``None``. É conservador de propósito: a frase inteira
precisa casar com um padrão conhecido; qualquer palavra a mais, negação, pergunta diferente ou
pedido composto ("pausa a música e abre o Spotify") fica para o modelo.

Lógica pura: nada aqui toca no computador. Quem executa é o ``local_actions.py``, pelas mesmas
ferramentas que o modelo usa. Os testes ficam em ``tests/test_local_intents.py``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

Kind = Literal["volume", "media", "app", "window", "time", "date", "focus", "reminder", "routine", "camera", "gestures"]

MAX_WORDS = 14
MAX_REMINDER_WORDS = 30
MAX_REMINDER_TEXT = 100

# Apps que o reconhecedor abre e fecha sozinho: fala (sem acento, minúscula) -> nome passado ao open_app.
# Ficam de fora as ferramentas do sistema (Configurações, Gerenciador de Tarefas, terminal): essas, só pelo modelo.
KNOWN_APPS: dict[str, str] = {
    "spotify": "Spotify",
    "spotifai": "Spotify",
    "espotifai": "Spotify",
    "spotfy": "Spotify",
    "spotify app": "Spotify",
    "discord": "Discord",
    "discorde": "Discord",
    "dis cord": "Discord",
    "whatsapp": "WhatsApp",
    "whats app": "WhatsApp",
    "whatsap": "WhatsApp",
    "zap": "WhatsApp",
    "zapzap": "WhatsApp",
    "zap zap": "WhatsApp",
    "telegram": "Telegram",
    "chrome": "Google Chrome",
    "crome": "Google Chrome",
    "google chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "microsoft edge": "Microsoft Edge",
    "firefox": "Firefox",
    "brave": "Brave",
    "steam": "Steam",
    "calculadora": "Calculadora",
    "bloco de notas": "Bloco de notas",
    "notepad": "Bloco de notas",
    "paint": "Paint",
    "explorador de arquivos": "Explorador de arquivos",
    "vs code": "VS Code",
    "vscode": "VS Code",
    "visual studio code": "VS Code",
    "word": "Word",
    "excel": "Excel",
    "powerpoint": "PowerPoint",
    "power point": "PowerPoint",
    "outlook": "Outlook",
    "teams": "Teams",
    "obs": "OBS",
    "obs studio": "OBS",
    "vlc": "VLC",
    "zoom": "Zoom",
    "notion": "Notion",
    "slack": "Slack",
    "phpstorm": "PhpStorm",
    "php storm": "PhpStorm",
}

NUMBER_WORDS = {
    "zero": 0, "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6,
    "sete": 7, "oito": 8, "nove": 9, "dez": 10, "onze": 11, "doze": 12, "treze": 13, "catorze": 14,
    "quatorze": 14, "quinze": 15, "dezesseis": 16, "dezasseis": 16, "dezessete": 17, "dezassete": 17,
    "dezoito": 18, "dezenove": 19, "dezanove": 19,
}
TENS_WORDS = {
    "vinte": 20, "trinta": 30, "quarenta": 40, "cinquenta": 50, "cincoenta": 50,
    "sessenta": 60, "setenta": 70, "oitenta": 80, "noventa": 90,
}
ORDINALS = {"primeiro": 1, "primeira": 1, "segundo": 2, "segunda": 2, "terceiro": 3, "terceira": 3, "quarto": 4, "quarta": 4}
MONITOR_NAMES = ("notebook", "principal", "de cima", "de baixo", "da esquerda", "da direita", "do meio", "vertical")

# Chamados no começo ou no fim da fala, com os erros comuns da transcrição.
WAKE_NAMES = r"(?:jarvis|jarbas|javis|jarvas|jarves|jarviz|djarvis|friday|fraidei|fraide)"
LEADING_FILLER = re.compile(
    rf"^(?:(?:ei|hey|ok|oi|ola|e ai|ah|entao)\s+)*(?:{WAKE_NAMES}\s+)?(?:(?:por favor|por gentileza)\s+)?"
    r"(?:(?:voce\s+)?(?:pode|poderia|consegue|podia)\s+|da\s+pra\s+|quero\s+que\s+voce\s+|preciso\s+que\s+voce\s+)?"
)
TRAILING_FILLER = re.compile(
    rf"(?:\s+(?:por favor|por gentileza|pra mim|para mim|ai|agora|rapidinho|obrigado|obrigada|{WAKE_NAMES}))+$"
)
NEGATION = re.compile(r"\b(?:nao|nunca|nem|jamais)\b")

NUM = r"(?P<num>\d{1,3}|[a-z]+(?: e [a-z]+)?)"
PERCENT = r"(?:\s*(?:%|por\s*cento|porcento))?"

VOLUME_NOUN = r"(?:o\s+)?(?:volume|som)"
UP_VERB = r"(?:aumenta|aumente|aumentar|sobe|suba|subir|levanta|levante)"
DOWN_VERB = r"(?:abaixa|abaixe|abaixar|baixa|baixe|baixar|diminui|diminua|diminuir|reduz|reduza|reduzir|desce|desca)"
SET_VERB = r"(?:coloca|coloque|colocar|bota|bote|botar|poe|ponha|por|deixa|deixe|deixar|muda|mude|mudar|ajusta|ajuste|ajustar|define|defina|definir|seta|setar)"
TO = r"(?:para|pra|pro|em|no|na|a|ao)"

VOLUME_SET = (
    re.compile(rf"^(?:{SET_VERB}\s+)?{VOLUME_NOUN}\s+(?:{TO}\s+)?{NUM}{PERCENT}$"),
    re.compile(rf"^(?:{UP_VERB}|{DOWN_VERB})\s+{VOLUME_NOUN}\s+(?:para|pra|pro|ate)\s+(?:o\s+)?{NUM}{PERCENT}$"),
)
VOLUME_UP = (
    re.compile(rf"^{UP_VERB}\s+(?:um\s+pouco\s+)?{VOLUME_NOUN}(?:\s+um\s+pouco)?(?:\s+(?:em\s+)?{NUM}{PERCENT})?$"),
    re.compile(r"^(?:o\s+)?(?:volume|som)\s+mais\s+alto$"),
    re.compile(rf"^mais\s+(?:volume|som)$"),
)
VOLUME_DOWN = (
    re.compile(rf"^{DOWN_VERB}\s+(?:um\s+pouco\s+)?{VOLUME_NOUN}(?:\s+um\s+pouco)?(?:\s+(?:em\s+)?{NUM}{PERCENT})?$"),
    re.compile(r"^(?:o\s+)?(?:volume|som)\s+mais\s+baixo$"),
    re.compile(r"^menos\s+(?:volume|som)$"),
)
VOLUME_MUTE = (
    re.compile(r"^(?:muta|mute|mutar|silencia|silencie|silenciar)(?:\s+(?:o\s+)?(?:som|volume|pc|computador|audio))?$"),
    re.compile(r"^(?:tira|tire|corta|corte)\s+o\s+(?:som|audio)$"),
    re.compile(r"^(?:(?:coloca|bota|poe|deixa)\s+(?:o\s+(?:som|volume|pc|computador)\s+)?)?(?:no|em)\s+mudo$"),
    re.compile(r"^mudo$"),
)
VOLUME_UNMUTE = (
    re.compile(r"^(?:desmuta|desmute|desmutar)(?:\s+(?:o\s+)?(?:som|volume|pc|computador|audio))?$"),
    re.compile(r"^(?:tira|tire)\s+(?:do|o)\s+mudo$"),
    re.compile(r"^(?:volta|liga|religa|ativa)\s+o\s+(?:som|audio)$"),
)

MEDIA_NOUN = r"(?:musica|video|som|midia|spotify|youtube|reproducao|playlist|podcast|faixa|cancao)"
MEDIA_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("stop", re.compile(rf"^(?:pausa|pause|pausar|pausa ai|para|pare|parar)\s+(?:a\s+|o\s+|essa\s+|esse\s+)?{MEDIA_NOUN}$")),
    ("stop", re.compile(r"^(?:pausa|pause|pausar)$")),
    ("stop", re.compile(rf"^(?:da|de|dar)\s+(?:um\s+|uma\s+)?(?:pause|pausa)(?:\s+(?:na|no)\s+{MEDIA_NOUN})?$")),
    ("play_pause", re.compile(rf"^(?:continua|continue|continuar|retoma|retome|retomar|despausa|despause|despausar)(?:\s+(?:a\s+|o\s+)?{MEDIA_NOUN})?$")),
    ("play_pause", re.compile(rf"^(?:(?:da|de|dar|aperta|aperte)\s+(?:o\s+|um\s+)?)?play(?:\s+(?:na|no)\s+{MEDIA_NOUN})?$")),
    ("play_pause", re.compile(r"^volta\s+a\s+tocar$")),
    ("next", re.compile(r"^(?:a\s+)?(?:proxima|proximo)(?:\s+(?:musica|faixa|video|cancao))?$")),
    ("next", re.compile(r"^(?:pula|pule|pular|passa|passe|passar|avanca|avance|avancar)\s+(?:essa\s+|esta\s+|a\s+|o\s+)?(?:musica|faixa|video|cancao)$")),
    ("next", re.compile(r"^(?:(?:vai|manda|bota|toca)\s+(?:pra|para)?\s*a\s+)?(?:proxima|proximo)(?:\s+(?:musica|faixa|video|cancao))?$")),
    ("next", re.compile(r"^(?:musica|faixa|video)\s+seguinte$")),
    ("previous", re.compile(r"^(?:a\s+)?(?:musica|faixa|video|cancao)\s+anterior$")),
    ("previous", re.compile(r"^(?:a\s+)?anterior$")),
    ("previous", re.compile(r"^(?:volta|volte|voltar)\s+(?:a|uma|pra|para\s+a)\s+(?:musica|faixa|cancao)(?:\s+anterior)?$")),
)

ARTICLE = r"(?:(?:o|a|os|as)\s+)?"
APP_WORD = r"(?:(?:app|aplicativo|programa)\s+(?:do\s+|da\s+)?)?"
OPEN_VERB = r"(?:abre|abra|abrir|abri|inicia|inicie|iniciar|executa|execute|executar)"
CLOSE_VERB = r"(?:fecha|feche|fechar|encerra|encerre|encerrar)"
APP_OPEN = re.compile(rf"^{OPEN_VERB}\s+{ARTICLE}{APP_WORD}(?P<app>.+)$")
APP_CLOSE = re.compile(rf"^(?:{CLOSE_VERB}\s+{ARTICLE}{APP_WORD}|(?:sai|sair)\s+(?:do|da)\s+)(?P<app>.+)$")

WINDOW_PREFIX = r"(?:(?:a\s+)?janela\s+(?:do|da|de)\s+|o\s+|a\s+)?"
WINDOW_MAX = re.compile(rf"^(?:maximiza|maximize|maximizar|amplia|amplie)\s+{WINDOW_PREFIX}(?P<app>.+)$")
WINDOW_MIN = re.compile(rf"^(?:minimiza|minimize|minimizar)\s+{WINDOW_PREFIX}(?P<app>.+)$")
WINDOW_MOVE = re.compile(
    rf"^(?:move|mova|mover|manda|mande|mandar|joga|jogue|jogar|leva|leve|levar|passa|passe|passar|coloca|coloque|bota|bote)"
    rf"\s+{WINDOW_PREFIX}(?P<app>.+?)\s+(?:para|pra|pro|no|na|ao)\s+(?:o\s+|a\s+)?(?P<where>.+)$"
)

TIME_PATTERNS = (
    re.compile(r"^(?:que|quais|qual)\s+(?:horas|hora)\s+(?:sao|e|que\s+sao)(?:\s+agora)?$"),
    re.compile(r"^(?:sao|e)\s+que\s+horas$"),
    re.compile(r"^(?:me\s+)?(?:diz|diga|fala|fale|da|de)\s+(?:as|a)\s+horas?$"),
    re.compile(r"^(?:quais\s+sao\s+as\s+horas|horas|que\s+horas)$"),
    re.compile(r"^(?:que|qual)\s+(?:horario|hora)\s+(?:e|sao)(?:\s+agora)?$"),
)
DATE_PATTERNS = (
    re.compile(r"^(?:que|qual)\s+(?:dia|data)\s+(?:e|eh)\s+hoje$"),
    re.compile(r"^hoje\s+(?:e|eh)\s+que\s+dia$"),
    re.compile(r"^(?:qual|que)\s+(?:e\s+)?a\s+data(?:\s+de\s+hoje)?$"),
    re.compile(r"^(?:em\s+)?que\s+dia\s+(?:estamos|nos\s+estamos|a\s+gente\s+ta)$"),
    re.compile(r"^(?:me\s+)?(?:diz|diga|fala|fale)\s+a\s+data(?:\s+de\s+hoje)?$"),
)

FOCUS_THING = r"(?:(?:a|o|uma|um)\s+)?(?:sessao\s+de\s+foco|foco|pomodoro)"
FOCUS_START = (
    re.compile(rf"^(?:inicia|inicie|iniciar|comeca|comece|comecar|bora|vamos)\s+{FOCUS_THING}(?:\s+de\s+{NUM}\s+minutos?)?$"),
    re.compile(rf"^(?:liga|ligue|ligar|ativa|ative|ativar)\s+(?:a\s+|uma\s+)?(?:sessao\s+de\s+foco|pomodoro)(?:\s+de\s+{NUM}\s+minutos?)?$"),
)
FOCUS_STOP = re.compile(
    rf"^(?:para|pare|parar|encerra|encerre|encerrar|termina|termine|terminar|finaliza|finalize|finalizar|cancela|cancele|cancelar|desliga|desligue)\s+{FOCUS_THING}$"
)

REMINDER_HEAD = re.compile(r"^(?:me\s+lembra|me\s+lembre|me\s+lembrar|lembre-me|lembre\s+me|lembra\s+me|cria\s+um\s+lembrete|crie\s+um\s+lembrete|lembrete)\s+(?P<rest>.+)$")
# Palavras que podem aparecer num horário falado ("daqui a vinte minutos", "amanhã às 10h30").
TIME_VOCAB = {
    "daqui", "a", "em", "dentro", "de", "do", "da", "as", "às", "ao", "e", "meia", "meio", "dia", "hoje", "amanha",
    "depois", "proxima", "proximo", "que", "vem", "manha", "tarde", "noite", "madrugada", "h", "hs", "hora", "horas",
    "min", "mins", "minuto", "minutos", "segundo", "segundos", "segunda", "terca", "quarta", "quinta", "sexta",
    "sabado", "domingo", "feira", "na", "no", "pela", "umas", "uns", "meu",
    *NUMBER_WORDS, *TENS_WORDS,
}
TIME_START = re.compile(
    r"^(?:daqui|em\s+(?:\d|[a-z]+\s+(?:minutos?|horas?|segundos?))|dentro|amanha|hoje|depois\s+de\s+amanha|as\s|a\s+\d|ao\s+meio|"
    r"(?:na|no)\s+(?:proxima\s+|proximo\s+)?(?:segunda|terca|quarta|quinta|sexta|sabado|domingo)|"
    r"(?:segunda|terca|quarta|quinta|sexta|sabado|domingo)|dia\s+\d)"
)
TEXT_LINK = r"(?:de|que|para|pra)"

ROUTINE_VERB = r"(?:roda|rode|rodar|executa|execute|executar|ativa|ative|ativar|liga|ligue|ligar|inicia|inicie|iniciar|comeca|comece|comecar|aciona|acione|acionar|faz|faca|fazer)"
ROUTINE_PREFIX = re.compile(
    rf"^(?:{ROUTINE_VERB}\s+)?(?P<prefix>(?:a\s+)?rotina\s+(?:de\s+|do\s+|da\s+)?|(?:o\s+)?modo\s+)?(?P<name>.+)$"
)
ROUTINE_VERB_ONLY = re.compile(rf"^{ROUTINE_VERB}\s+(?:o\s+|a\s+)?(?P<name>.+)$")

CAMERA_NOUN = r"(?:a\s+)?(?:camera|webcam)"
CAMERA_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("show", re.compile(rf"^(?:liga|ligue|ligar|ativa|ative|ativar|abre|abra|abrir|mostra|mostre|mostrar)\s+{CAMERA_NOUN}$")),
    ("off", re.compile(rf"^(?:desliga|desligue|desligar|desativa|desative|desativar)\s+{CAMERA_NOUN}$")),
    ("hide", re.compile(rf"^(?:fecha|feche|fechar|esconde|esconda|esconder)\s+{CAMERA_NOUN}$")),
)
GESTURE_NOUN = r"(?:(?:os|o)\s+)?(?:controle\s+(?:por|de|dos)\s+)?gestos?"
GESTURE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("on", re.compile(rf"^(?:liga|ligue|ligar|ativa|ative|ativar)\s+{GESTURE_NOUN}$")),
    ("off", re.compile(rf"^(?:desliga|desligue|desligar|desativa|desative|desativar)\s+{GESTURE_NOUN}$")),
)


@dataclass(frozen=True, slots=True)
class Intent:
    """Uma ação do conjunto fechado.

    ``action``: volume set/up/down/mute/unmute; media stop/play_pause/next/previous; app open/close;
    window maximize/minimize/move; focus start/stop; camera show/hide/off; gestures on/off;
    time, date, reminder e routine usam "now", "now", "set" e "run".
    """

    kind: Kind
    action: str
    value: int | None = None
    target: str = ""
    where: str = ""
    when: str = ""
    heard: str = ""

    def describe(self) -> str:
        """Rótulo curto em português para o HUD e o terminal."""
        if self.kind == "volume":
            labels = {"mute": "Volume · mudo", "unmute": "Volume · tirar do mudo"}
            if self.action in labels:
                return labels[self.action]
            if self.action == "set":
                return f"Volume em {self.value}%"
            step = f" {self.value}" if self.value else ""
            return f"Volume {'mais alto' if self.action == 'up' else 'mais baixo'}{step}"
        if self.kind == "media":
            return {"stop": "Pausar a mídia", "play_pause": "Tocar a mídia", "next": "Próxima faixa", "previous": "Faixa anterior"}[self.action]
        if self.kind == "app":
            return f"{'Abrir' if self.action == 'open' else 'Fechar'} {self.target}"
        if self.kind == "window":
            if self.action == "move":
                return f"Janela {self.target} → {self.where}"
            return f"{'Maximizar' if self.action == 'maximize' else 'Minimizar'} {self.target}"
        if self.kind == "time":
            return "Que horas são"
        if self.kind == "date":
            return "Data de hoje"
        if self.kind == "focus":
            return "Iniciar o foco" if self.action == "start" else "Parar o foco"
        if self.kind == "reminder":
            return f"Lembrete {self.when}: {self.target}"
        if self.kind == "routine":
            return f"Rotina {self.target}"
        if self.kind == "camera":
            return {"show": "Ligar a câmera", "hide": "Esconder a câmera", "off": "Desligar a câmera"}[self.action]
        return "Ligar os gestos" if self.action == "on" else "Desligar os gestos"


def strip_accents(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))


def normalize(text: str) -> str:
    """Minúsculas, sem acento, sem pontuação e sem o "Jarvis, por favor" das pontas."""
    plain = strip_accents(str(text or "")).lower()
    plain = plain.replace("%", " por cento ")
    plain = re.sub(r"(\d)\s*[.,:]\s*(\d)", r"\1h\2", plain)
    plain = re.sub(r"[^a-z0-9\s-]", " ", plain)
    plain = re.sub(r"(?<![a-z])-|-(?![a-z])", " ", plain)
    plain = re.sub(r"\s+", " ", plain).strip()
    for _ in range(2):
        plain = LEADING_FILLER.sub("", plain, count=1).strip()
        plain = TRAILING_FILLER.sub("", plain).strip()
    return plain


def parse_number(text: str) -> int | None:
    """ "30", "trinta", "trinta e cinco", "cem" -> 0 a 100; None para o resto."""
    words = text.strip().split()
    if not words:
        return None
    if len(words) == 1 and words[0].isdigit():
        value = int(words[0])
        return value if value <= 100 else None
    if words == ["cem"]:
        return 100
    if len(words) == 1:
        return NUMBER_WORDS.get(words[0], TENS_WORDS.get(words[0]))
    if len(words) == 3 and words[1] == "e" and words[0] in TENS_WORDS and words[2] in NUMBER_WORDS and 0 < NUMBER_WORDS[words[2]] < 10:
        return TENS_WORDS[words[0]] + NUMBER_WORDS[words[2]]
    return None


def app_name(spoken: str, apps: Mapping[str, str] = KNOWN_APPS) -> str | None:
    words = spoken.strip()
    words = re.sub(r"^(?:o|a|os|as)\s+", "", words)
    return apps.get(words)


def parse_monitor(spoken: str) -> str | None:
    """ "monitor 2", "tela dois", "segunda tela", "notebook", "monitor da esquerda" -> como o manage_window entende."""
    where = re.sub(r"^(?:o|a)\s+", "", spoken.strip())
    if where in {"notebook", "monitor do notebook", "tela do notebook"}:
        return "notebook"
    match = re.fullmatch(r"(?P<ord>[a-z]+)\s+(?:tela|monitor)", where)
    if match and match.group("ord") in ORDINALS:
        return str(ORDINALS[match.group("ord")])
    match = re.fullmatch(r"(?:monitor|tela)\s+(?P<ref>.+)", where)
    if match is None:
        return None
    ref = match.group("ref")
    if ref.isdigit() and 1 <= int(ref) <= 9:
        return ref
    number = NUMBER_WORDS.get(ref)
    if number and 1 <= number <= 9:
        return str(number)
    if ref in MONITOR_NAMES:
        return ref
    return None


def _volume(text: str) -> Intent | None:
    for pattern in VOLUME_SET:
        if match := pattern.match(text):
            value = parse_number(match.group("num"))
            return Intent("volume", "set", value=value, heard=text) if value is not None else None
    for action, patterns in (("up", VOLUME_UP), ("down", VOLUME_DOWN)):
        for pattern in patterns:
            if match := pattern.match(text):
                raw = match.groupdict().get("num")
                if raw is None:
                    return Intent("volume", action, heard=text)
                step = parse_number(raw)
                return Intent("volume", action, value=step, heard=text) if step else None
    if any(pattern.match(text) for pattern in VOLUME_MUTE):
        return Intent("volume", "mute", heard=text)
    if any(pattern.match(text) for pattern in VOLUME_UNMUTE):
        return Intent("volume", "unmute", heard=text)
    return None


def _media(text: str) -> Intent | None:
    for action, pattern in MEDIA_PATTERNS:
        if pattern.match(text):
            return Intent("media", action, heard=text)
    return None


def _app(text: str, apps: Mapping[str, str]) -> Intent | None:
    for action, pattern in (("open", APP_OPEN), ("close", APP_CLOSE)):
        if match := pattern.match(text):
            name = app_name(match.group("app"), apps)
            return Intent("app", action, target=name, heard=text) if name else None
    return None


def _window(text: str, apps: Mapping[str, str]) -> Intent | None:
    for action, pattern in (("maximize", WINDOW_MAX), ("minimize", WINDOW_MIN)):
        if match := pattern.match(text):
            name = app_name(match.group("app"), apps)
            return Intent("window", action, target=name, heard=text) if name else None
    if match := WINDOW_MOVE.match(text):
        name = app_name(match.group("app"), apps)
        where = parse_monitor(match.group("where"))
        if name and where:
            return Intent("window", "move", target=name, where=where, heard=text)
    return None


def _focus(text: str) -> Intent | None:
    for pattern in FOCUS_START:
        if match := pattern.match(text):
            raw = match.groupdict().get("num")
            minutes = parse_number(raw) if raw else None
            if raw and not minutes:
                return None
            return Intent("focus", "start", value=minutes, heard=text)
    if FOCUS_STOP.match(text):
        return Intent("focus", "stop", heard=text)
    return None


def _is_time_phrase(words: list[str]) -> bool:
    phrase = " ".join(words)
    if not words or not TIME_START.match(phrase + " "):
        return False
    return all(word in TIME_VOCAB or re.fullmatch(r"\d{1,2}(?:h\d{0,2}|hs|min|/\d{1,2}(?:/\d{2,4})?)?", word) for word in words)


def _reminder(text: str) -> Intent | None:
    match = REMINDER_HEAD.match(text)
    if match is None or len(text.split()) > MAX_REMINDER_WORDS:
        return None
    words = match.group("rest").split()
    # "me lembra daqui a 10 minutos de tirar a roupa": o horário primeiro, o mais longo que for horário.
    for cut in range(len(words) - 2, 0, -1):
        when, link, what = words[:cut], words[cut], words[cut + 1 :]
        if re.fullmatch(TEXT_LINK, link) and _is_time_phrase(when) and what:
            return _reminder_intent(" ".join(what), " ".join(when), text)
    # "me lembra de tirar a roupa daqui a 10 minutos": o texto primeiro, o horário no fim.
    if words and re.fullmatch(TEXT_LINK, words[0]):
        for cut in range(2, len(words)):
            what, when = words[1:cut], words[cut:]
            if _is_time_phrase(when):
                return _reminder_intent(" ".join(what), " ".join(when), text)
    return None


def _reminder_intent(what: str, when: str, heard: str) -> Intent | None:
    what = what.strip()
    if not what or len(what) > MAX_REMINDER_TEXT or REMINDER_HEAD.match(what) or TIME_START.match(what + " "):
        return None
    return Intent("reminder", "set", target=what, when=when, heard=heard)


def routine_label(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", strip_accents(str(text)).lower())).strip()


def _routine(text: str, routines: Mapping[str, Iterable[str]]) -> Intent | None:
    if not routines:
        return None
    labels: dict[str, str] = {}
    for key, names in routines.items():
        for name in (key, *names):
            label = routine_label(name)
            if label:
                labels.setdefault(label, key)
    # Dito sozinho, só um nome de duas palavras ou mais ("bom dia", "modo foco"): "jogo" ou "foco" soltos
    # são comuns demais para rodar uma rotina.
    if text in labels and len(text.split()) >= 2:
        return Intent("routine", "run", target=labels[text], heard=text)
    match = ROUTINE_PREFIX.match(text)
    verb_only = ROUTINE_VERB_ONLY.match(text)
    if match and (match.group("prefix") or verb_only):
        name = match.group("name") if match.group("prefix") or verb_only is None else verb_only.group("name")
        for candidate in (name, f"modo {name}"):
            if candidate in labels:
                return Intent("routine", "run", target=labels[candidate], heard=text)
    return None


def _toggle(text: str, kind: Kind, patterns: tuple[tuple[str, re.Pattern[str]], ...]) -> Intent | None:
    for action, pattern in patterns:
        if pattern.match(text):
            return Intent(kind, action, heard=text)
    return None


def recognize(
    transcript: str,
    *,
    routines: Mapping[str, Iterable[str]] | None = None,
    apps: Mapping[str, str] = KNOWN_APPS,
) -> Intent | None:
    """A ação da fala, ou None quando ela não é exatamente um comando rápido conhecido.

    ``routines``: chave da rotina -> nomes e apelidos (o ``rotinas.json``); sem ela, rotina nenhuma casa.
    """
    text = normalize(transcript)
    if not text or NEGATION.search(text):
        return None
    if len(text.split()) > MAX_WORDS:
        return _reminder(text)
    for recognizer in (
        _volume,
        _media,
        lambda value: _app(value, apps),
        lambda value: _window(value, apps),
        lambda value: Intent("time", "now", heard=value) if any(p.match(value) for p in TIME_PATTERNS) else None,
        lambda value: Intent("date", "now", heard=value) if any(p.match(value) for p in DATE_PATTERNS) else None,
        _focus,
        _reminder,
        lambda value: _toggle(value, "camera", CAMERA_PATTERNS),
        lambda value: _toggle(value, "gestures", GESTURE_PATTERNS),
        lambda value: _routine(value, routines or {}),
    ):
        intent = recognizer(text)
        if intent is not None:
            return intent
    return None


HELP_LINES = (
    "Volume: “volume 30”, “aumenta o volume”, “abaixa o som”, “muta”, “tira do mudo”",
    "Mídia: “pausa a música”, “continua”, “próxima”, “música anterior”",
    "Apps: “abre o Spotify”, “fecha o Discord” (apps conhecidos)",
    "Janelas: “maximiza o Chrome”, “minimiza o Discord”, “manda o Spotify para o monitor 2”",
    "Hora e data: “que horas são?”, “que dia é hoje?”",
    "Foco: “inicia o foco”, “para o foco”",
    "Lembrete: “me lembra de tirar a roupa daqui a 20 minutos”",
    "Rotinas: “modo foco”, “roda a rotina boa noite”",
    "Câmera e gestos: “desliga a câmera”, “liga os gestos”",
)
