"""Ferramentas do Jarvis: constantes e utilidades comuns (estado da sessão, última fala, datas em português e endereços de email ditados)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from livekit.agents import RunContext

from jarvis.core.confirmation import last_user_message, session_state, strip_accents

PENDING_EMAIL_KEY = "pending_email"

TIMERS_KEY = "timers"

EMAIL_PATTERN = re.compile(r"^[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}$", re.IGNORECASE)

# Palavras que o usuário fala ao ditar um endereço de email.
SPOKEN_EMAIL_SYMBOLS = {
    "@": "@",
    "arroba": "@",
    ".": ".",
    "ponto": ".",
    "dot": ".",
    "underline": "_",
    "underscore": "_",
    "sublinhado": "_",
    "hifen": "-",
    "traco": "-",
    "tracinho": "-",
    "menos": "-",
}

# "arroba gmail" sem "ponto com" -> domínio completo do provedor.
EMAIL_PROVIDER_DOMAINS = {
    "gmail": "gmail.com",
    "hotmail": "hotmail.com",
    "outlook": "outlook.com",
    "live": "live.com",
    "yahoo": "yahoo.com",
    "icloud": "icloud.com",
    "uol": "uol.com.br",
    "bol": "bol.com.br",
    "terra": "terra.com.br",
}

SPELLED_EMAIL_SYMBOLS = {"@": " arroba ", ".": " ponto ", "_": " underline ", "-": " hífen "}

MAX_TIMER_MINUTES = 24 * 60

WEEKDAYS_PT = (
    "segunda-feira",
    "terça-feira",
    "quarta-feira",
    "quinta-feira",
    "sexta-feira",
    "sábado",
    "domingo",
)

MONTHS_PT = (
    "janeiro",
    "fevereiro",
    "março",
    "abril",
    "maio",
    "junho",
    "julho",
    "agosto",
    "setembro",
    "outubro",
    "novembro",
    "dezembro",
)

# Mantém referência aos timers ativos para que não sejam coletados pelo GC.
_TIMER_TASKS: set[asyncio.Task[None]] = set()

_SESSION_TASKS: set[asyncio.Task[None]] = set()


class CityNotFoundError(LookupError):
    """Raised when the geocoding API finds no match for a city."""


def _truncate(value: str, limit: int = 180) -> str:
    if len(value) <= limit:
        return value
    return f"{value[: limit - 3].rstrip()}..."


def assemble_email_address(spoken: str) -> str | None:
    """Build an address from dictation: "gabriel m zavarise arroba gmail ponto com".

    Typed addresses pass through. Periods glued to words before the @ ("M.") are the
    transcriber's abbreviation marks, so only the spoken "ponto" becomes a dot there.
    """
    text = re.sub(r"\s+", " ", strip_accents(spoken).lower()).strip()
    compact = text.strip(" .,;:!?")
    if EMAIL_PATTERN.match(compact):
        return compact

    pieces: list[str] = []
    in_domain = False
    for raw in text.split(" "):
        word = raw.strip(",;:!?\"'()<>")
        if word in SPOKEN_EMAIL_SYMBOLS:
            symbol = SPOKEN_EMAIL_SYMBOLS[word]
            in_domain = in_domain or symbol == "@"
            pieces.append(symbol)
            continue
        if "@" in word:
            in_domain = True
        elif not in_domain:
            word = word.strip(".")
        pieces.append(re.sub(r"[^a-z0-9._%+@-]", "", word))

    address = "".join(pieces).strip(".")
    local, _, domain = address.partition("@")
    if domain in EMAIL_PROVIDER_DOMAINS:
        address = f"{local}@{EMAIL_PROVIDER_DOMAINS[domain]}"
    return address if EMAIL_PATTERN.match(address) else None


def spell_email_address(address: str) -> str:
    """"joao.silva@gmail.com" -> "joao ponto silva arroba gmail ponto com" (para ler em voz alta)."""
    spelled = "".join(SPELLED_EMAIL_SYMBOLS.get(ch, ch) for ch in address)
    return re.sub(r"\s+", " ", spelled).strip()


def _validate_email_address(email: str, field_name: str) -> str:
    normalized = email.strip().lower()
    if not normalized:
        raise ValueError(f"{field_name} não pode ser vazio.")
    normalized = assemble_email_address(normalized) or normalized
    if not EMAIL_PATTERN.match(normalized):
        raise ValueError(f"{field_name} precisa ser um email válido.")
    return normalized


def _get_session_state(context: RunContext) -> dict[str, Any]:
    return session_state(context)


def _get_last_user_message(context: RunContext) -> str | None:
    return last_user_message(context)
