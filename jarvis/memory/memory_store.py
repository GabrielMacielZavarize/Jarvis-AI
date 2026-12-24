"""Memória (MEM-23): constantes, o filtro de segredos e documentos, o que fica guardado no jarvis.db (gravar, apagar, listar, e a tabela dos vetores) e a busca pelas palavras."""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from jarvis.core import store
from jarvis.core.confirmation import CONFIRMATION_WAIT_SECONDS, NUMBER_WORDS, speech_tokens, strip_accents
from jarvis.core.data_dir import data_file

MEMORY_FILE = data_file("memoria.json")

VECTORS_FILE = data_file("memoria_vetores.json")

MEMORY_RPC_METHOD = "jarvis.memory"

MAX_FACT_CHARS = 280

MAX_MEMORIES = 200

# O pedido do usuário precisa ser recente: evita reaproveitar um "lembra que..." antigo.
INTENT_MAX_AGE_S = 30.0

# A transcrição da fala às vezes chega ao histórico depois da chamada da ferramenta.
INTENT_WAIT_SECONDS = CONFIRMATION_WAIT_SECONDS

# Resumo injetado nas instruções e itens enviados ao painel (payload de RPC tem limite de 15 KiB).
PROMPT_MAX_CHARS = 1500

PROMPT_MAX_ITEMS = 40

CARD_MAX_ITEMS = 30

RECALL_MAX_LINES = 25

Category = Literal["perfil", "preferencia", "agenda", "trabalho", "pessoas", "outro"]

CATEGORY_LABELS: dict[str, str] = {
    "perfil": "Perfil",
    "preferencia": "Preferências",
    "pessoas": "Pessoas",
    "trabalho": "Trabalho",
    "agenda": "Agenda",
    "outro": "Outros",
}

CATEGORY_ALIASES = {
    "pessoal": "perfil",
    "sobre mim": "perfil",
    "preferencias": "preferencia",
    "gosto": "preferencia",
    "gostos": "preferencia",
    "compromisso": "agenda",
    "compromissos": "agenda",
    "evento": "agenda",
    "pessoa": "pessoas",
    "familia": "pessoas",
    "contatos": "pessoas",
    "estudo": "trabalho",
    "estudos": "trabalho",
    "faculdade": "trabalho",
}

# Palpite de categoria quando o modelo não informa nenhuma.
CATEGORY_HINTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("agenda", re.compile(r"\b(reuniao|consulta|dentista|medico|prova|compromisso|evento|aniversario de|segunda|terca|quarta|quinta|sexta|sabado|domingo|amanha|as \d)")),
    ("preferencia", re.compile(r"\b(prefiro|prefere|gosto|gosta|adoro|adora|odeio|odeia|favorit|nao curto)")),
    ("pessoas", re.compile(r"\b(mae|pai|esposa|marido|namorad|irma|irmao|filh|amig|chefe|avo|tia|tio|prima|primo)")),
    ("perfil", re.compile(r"\b(meu nome|me chamo|chamo|moro|mora em|nasci|aniversario|idade|anos de idade)")),
    ("trabalho", re.compile(r"\b(trabalho|empresa|projeto|cliente|faculdade|curso|satc|reuniao de equipe)")),
)

# ───────────────────────── segredos ─────────────────────────

# Basta citar para recusar: senhas, chaves, tokens, PINs, códigos de verificação.
SECRET_PATTERN = re.compile(
    r"\b("
    r"senhas?|password|passwd|passcode|pin|tokens?|credenciais?|cvv|cvc|2fa|otp|mfa|"
    r"api ?key|secret|private key|seed phrase|"
    r"chaves? (de |da |do )?(api|acesso|seguranca|ssh|pix|privada|secreta|recuperacao|ativacao|produto|licenca|wifi)|"
    r"codigos? (de )?(verificacao|seguranca|autenticacao|recuperacao|acesso|confirmacao)|"
    r"(codigo|combinacao|segredo) (de |da |do )?(portao|alarme|cofre|cadeado|porta|predio|condominio|garagem|fechadura)|"
    r"frase (secreta|semente|de recuperacao)|palavras de recuperacao"
    r")\b"
)

# Documentos e cartões: recusa quando vêm acompanhados de um número ("meu CPF é ...").
DOCUMENT_PATTERN = re.compile(
    r"\b("
    r"cpf|rg|cnh|cnpj|passaporte|renavam|pis|pasep|nis|ssn|ctps|iban|"
    r"titulo de eleitor|carteira de (identidade|motorista|trabalho)|identidade|documento|"
    r"cart(ao|oes)|conta (bancaria|corrente|poupanca|salario)|numero da conta|agencia"
    r")\b"
)

DIGIT_RUN = re.compile(r"\d(?:[ .\-]?\d){4,}")

CARD_RUN = re.compile(r"\d(?:[ \-]?\d){12,18}")

CPF_PATTERN = re.compile(r"(?<!\d)\d{3}\.?\d{3}\.?\d{3}-?\d{2}(?!\d)")

TOKEN_PREFIXES = re.compile(
    r"(\b(sk|pk|rk)[-_][A-Za-z0-9_\-]{8,}|\bgh[pousr]_[A-Za-z0-9]{10,}|\bgithub_pat_|\bxox[abprs]-|"
    r"\bAIza[0-9A-Za-z_\-]{10,}|\bAKIA[0-9A-Z]{8,}|\beyJ[A-Za-z0-9_\-]{8,}\.|-----BEGIN)"
)

TOKEN_LIKE = re.compile(r"^[A-Za-z0-9_\-+/=.]{20,}$")


def _plain(text: str) -> str:
    """Lowercase, no accents, words separated by single spaces: "Meu CPF: 123" -> "meu cpf 123"."""
    return " ".join(re.findall(r"[a-z0-9]+", strip_accents(text).lower()))


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _cpf_ok(digits: str) -> bool:
    if len(digits) != 11 or digits == digits[0] * 11:
        return False
    for size in (9, 10):
        total = sum(int(digits[i]) * (size + 1 - i) for i in range(size))
        if (total * 10) % 11 % 10 != int(digits[size]):
            return False
    return True


def _spoken_number_run(text: str) -> int:
    """Longest run of number words ("zero quatro um um ...") in the text."""
    longest = current = 0
    for token in speech_tokens(text):
        if token in NUMBER_WORDS and token != "e":
            current += 1
            longest = max(longest, current)
        elif token != "e":
            current = 0
    return longest


def _looks_like_token(word: str) -> bool:
    word = word.strip("\"'()[]{}<>,;:!?")
    if "://" in word or "@" in word or word.lower().startswith("www.") or not TOKEN_LIKE.match(word):
        return False
    return sum(ch.isdigit() for ch in word) >= 2 and sum(ch.isalpha() for ch in word) >= 2


def sensitive_reason(text: str) -> str | None:
    """Why a fact must never be stored ("uma senha ou credencial"...), or None when it is fine."""
    plain = _plain(text)
    if SECRET_PATTERN.search(plain):
        return "uma senha, chave, token ou código de acesso"
    if TOKEN_PREFIXES.search(text) or any(_looks_like_token(word) for word in text.split()):
        return "algo com cara de chave ou token"
    for match in CARD_RUN.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            return "um número de cartão"
    if any(_cpf_ok(re.sub(r"\D", "", match.group())) for match in CPF_PATTERN.finditer(text)):
        return "um número de documento (CPF)"
    if DOCUMENT_PATTERN.search(plain) and (DIGIT_RUN.search(text) or _spoken_number_run(text) >= 5):
        return "um número de documento, cartão ou conta"
    return None


# ───────────────────────── arquivo ─────────────────────────

def _path(path: Path | None) -> Path:
    return path or MEMORY_FILE


def _clean_fact(fact: str) -> str:
    text = " ".join(str(fact).split()).strip(" -•*#`")
    return text.replace("`", "'")


def normalize_category(category: str | None, fact: str = "") -> str:
    key = _plain(category or "")
    if key in CATEGORY_LABELS:
        return key
    if key in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[key]
    plain_fact = _plain(fact)
    for name, pattern in CATEGORY_HINTS:
        if pattern.search(plain_fact):
            return name
    return "outro"


def _valid(item: Any) -> dict[str, str] | None:
    if not isinstance(item, dict):
        return None
    fact = _clean_fact(item.get("fact") or "")
    if not fact:
        return None
    # Itens escritos à mão sem id ganham um id estável, derivado do texto.
    return {
        "id": str(item.get("id") or hashlib.sha1(fact.encode("utf-8")).hexdigest()[:6])[:32],
        "fact": fact[:MAX_FACT_CHARS],
        "category": normalize_category(str(item.get("category") or ""), fact),
        "created_at": str(item.get("created_at") or ""),
    }


def _import_json(conn: sqlite3.Connection, raw: Any) -> bool:
    """The old ``memoria.json`` goes into the database (ids already there are kept)."""
    items = raw.get("memories") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return False
    seq = store.next_seq(conn, "memories")
    for memory in (_valid(item) for item in items):
        if memory and _insert(conn, memory, seq):
            seq += 1
    return True


def _insert(conn: sqlite3.Connection, memory: dict[str, str], seq: int) -> bool:
    cursor = conn.execute(
        "INSERT OR IGNORE INTO memories (id, seq, fact, category, created_at) VALUES (?, ?, ?, ?, ?)",
        (memory["id"], seq, memory["fact"], memory["category"], memory["created_at"]),
    )
    return cursor.rowcount > 0


def _session(path: Path | None = None, *, write: bool = False) -> Any:
    return store.legacy_session(_path(path), _import_json, write=write)


def _read(conn: sqlite3.Connection) -> list[dict[str, str]]:
    rows = conn.execute("SELECT id, fact, category, created_at FROM memories ORDER BY seq").fetchall()
    return [{"id": row["id"], "fact": row["fact"], "category": row["category"], "created_at": row["created_at"]} for row in rows]


def load_memories(path: Path | None = None) -> list[dict[str, str]]:
    """Every memory, oldest first, as {id, fact, category, created_at}."""
    with _session(path) as conn:
        return _read(conn)


def _now_iso(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now()).astimezone().isoformat(timespec="seconds")


def format_date(created_at: str) -> str:
    """"2026-10-18T10:31:00-03:00" -> "18/10/2026"."""
    try:
        return dt.datetime.fromisoformat(created_at).strftime("%d/%m/%Y")
    except ValueError:
        return "data desconhecida"


class MemoryRefused(ValueError):
    """A memory that cannot be stored (empty, sensitive, memory full)."""


@dataclass(slots=True)
class SaveResult:
    memory: dict[str, str]
    duplicate: bool = False
    replaced: dict[str, str] | None = None
    replace_missed: str | None = None


def add_memory(
    fact: str,
    category: str | None = None,
    *,
    replaces: str | None = None,
    now: dt.datetime | None = None,
    path: Path | None = None,
) -> SaveResult:
    text = _clean_fact(fact)
    if not text:
        raise MemoryRefused("O fato está vazio.")
    if len(text) > MAX_FACT_CHARS:
        raise MemoryRefused(f"O fato é longo demais (máximo de {MAX_FACT_CHARS} caracteres): resuma.")
    reason = sensitive_reason(text)
    if reason:
        raise MemoryRefused(reason)

    with _session(path, write=True) as conn:
        memories = _read(conn)
        key = _plain(text)
        for memory in memories:
            if _plain(memory["fact"]) == key:
                return SaveResult(memory=memory, duplicate=True)

        replaced = None
        missed = None
        if replaces and replaces.strip():
            found = best_match(replaces, memories)
            if found is None:
                missed = replaces.strip()[:80]
            else:
                replaced = found
                memories = [memory for memory in memories if memory["id"] != found["id"]]
                conn.execute("DELETE FROM memories WHERE id = ?", (found["id"],))

        if len(memories) >= MAX_MEMORIES:
            raise MemoryRefused(
                f"A memória está cheia ({MAX_MEMORIES} itens). Peça para esquecer algo antes."
            )

        existing = {memory["id"] for memory in memories}
        memory_id = secrets.token_hex(3)
        while memory_id in existing:
            memory_id = secrets.token_hex(3)
        memory = {
            "id": memory_id,
            "fact": text,
            "category": normalize_category(category, text),
            "created_at": _now_iso(now),
        }
        _insert(conn, memory, store.next_seq(conn, "memories"))
    if replaced:
        drop_vectors([replaced["id"]])
    return SaveResult(memory=memory, replaced=replaced, replace_missed=missed)


def remove_memories(ids: list[str], path: Path | None = None) -> list[dict[str, str]]:
    """Delete these ids (and their vectors); returns what was really removed."""
    wanted = {str(memory_id) for memory_id in ids if memory_id}
    with _session(path, write=True) as conn:
        removed = [memory for memory in _read(conn) if memory["id"] in wanted]
        conn.executemany("DELETE FROM memories WHERE id = ?", [(memory["id"],) for memory in removed])
    if removed:
        drop_vectors([memory["id"] for memory in removed])
    return removed


# ───────────────────────── busca ─────────────────────────

STOPWORDS = set(
    (
        "a o as os de da do das dos e em no na nos nas um uma uns umas que pra para pro com por sobre "
        "meu minha meus minhas eu mim me voce vc tu teu tua seu sua isso essa esse este esta aquilo "
        "aquela aquele ai la aqui qual quais quando onde como quem e eh foi era sao tem tenho tinha "
        "sabe sabia lembra lembrar lembro lembre esquece esqueca esquecer apaga apague apagar remove "
        "tira memoria memorias jarvis falei disse contei te ja ainda mais coisa coisas tudo"
    ).split()
)

LAST_WORDS = {"last", "ultima", "ultimo", "recente"}


def _words(text: str) -> list[str]:
    return [word for word in _plain(text).split() if word not in STOPWORDS]


def _same_word(a: str, b: str) -> bool:
    if a == b:
        return True
    return min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a))


def _score(words: list[str], memory: dict[str, str]) -> float:
    hay = _plain(f"{memory['fact']} {memory['category']} {CATEGORY_LABELS.get(memory['category'], '')}").split()
    hits = sum(1 for word in words if any(_same_word(word, other) for other in hay))
    return hits / len(words)


def search_memories(query: str | None, memories: list[dict[str, str]]) -> list[dict[str, str]]:
    """Memories that match the query words, best first (all of them, newest first, without a query)."""
    newest = list(reversed(memories))
    words = _words(query or "")
    if not words:
        return newest
    scored = [(score, memory) for memory in newest if (score := _score(words, memory)) >= 0.5]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [memory for _, memory in scored]


def _matches(item: str, memories: list[dict[str, str]]) -> list[dict[str, str]]:
    """Exact id, "last" (newest) or the best-scoring memories (ties are all returned)."""
    text = item.strip()
    by_id = [memory for memory in memories if memory["id"] == text]
    if by_id:
        return by_id
    words = _words(text)
    if not words:
        return []
    if all(word in LAST_WORDS for word in words):
        return memories[-1:]
    best = 0.0
    winners: list[dict[str, str]] = []
    for memory in reversed(memories):
        score = _score(words, memory)
        if score > best:
            best, winners = score, [memory]
        elif score == best and score > 0:
            winners.append(memory)
    return winners if best >= 0.5 else []


def best_match(item: str, memories: list[dict[str, str]]) -> dict[str, str] | None:
    found = _matches(item, memories)
    return found[0] if len(found) == 1 else None


def _import_vector_json(conn: sqlite3.Connection, raw: Any) -> bool:
    """The old ``memoria_vetores.json``: a broken one is only set aside (vectors are computed again)."""
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), dict):
        return False
    model = str(raw.get("model") or "")
    conn.executemany(
        "INSERT OR IGNORE INTO memory_vectors (id, model, key, vector) VALUES (?, ?, ?, ?)",
        [
            (str(memory_id), model, str(item.get("key") or ""), store.pack_vector(item["vector"]))
            for memory_id, item in raw["items"].items()
            if isinstance(item, dict) and isinstance(item.get("vector"), list) and item["vector"]
        ],
    )
    return True


def _vector_session(path: Path | None = None, *, write: bool = False) -> Any:
    return store.legacy_session(path or VECTORS_FILE, _import_vector_json, write=write)


def drop_vectors(ids: list[str], path: Path | None = None) -> None:
    """Forgotten memories take their vectors with them, whatever model made them."""
    with _vector_session(path, write=True) as conn:
        conn.executemany("DELETE FROM memory_vectors WHERE id = ?", [(str(memory_id),) for memory_id in ids])
