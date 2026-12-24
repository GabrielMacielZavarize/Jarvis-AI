"""Memória (MEM-23): a busca pelo sentido. Embeddings do Gemini, os vetores guardados no jarvis.db e a busca híbrida (palavras e sentido)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jarvis.core import store
from jarvis.core.settings import (
    DEFAULT_MEMORY_EMBEDDING_MODEL,
    DEFAULT_MEMORY_MIN_SIMILARITY,
    DEFAULT_MEMORY_TOP_K,
)
from jarvis.memory.memory_store import (
    _plain,
    _read,
    _score,
    _vector_session,
    _words,
    load_memories,
    sensitive_reason,
)

logger = logging.getLogger("jarvis-memory")

# ───────────────────────── busca pelo sentido ─────────────────────────

EMBEDDING_DIMENSIONS = 768

EMBED_BATCH = 100

# O recall não espera mais que isso pelos embeddings; depois vale a busca por palavras.
RECALL_EMBED_TIMEOUT_S = 5.0

# A nota de palavras (0 a 1) soma até isso à similaridade: fato com a palavra exata sobe na lista.
WORD_WEIGHT = 0.25


@dataclass(slots=True)
class EmbeddingConfig:
    enabled: bool = False
    api_key: str | None = None
    model: str = DEFAULT_MEMORY_EMBEDDING_MODEL
    min_similarity: float = DEFAULT_MEMORY_MIN_SIMILARITY
    top_k: int = DEFAULT_MEMORY_TOP_K


EMBEDDINGS = EmbeddingConfig()

_CLIENT: Any = None

_BACKGROUND: set[asyncio.Task[Any]] = set()


class EmbeddingError(RuntimeError):
    """The embeddings API failed or answered something unexpected."""


def configure_embeddings(settings: Any) -> None:
    global _CLIENT
    EMBEDDINGS.enabled = bool(settings.memory_embeddings)
    EMBEDDINGS.api_key = settings.google_api_key
    EMBEDDINGS.model = settings.memory_embedding_model
    EMBEDDINGS.min_similarity = settings.memory_min_similarity
    EMBEDDINGS.top_k = settings.memory_top_k
    _CLIENT = None


def embeddings_ready() -> bool:
    return EMBEDDINGS.enabled and bool(EMBEDDINGS.api_key)


def _client() -> Any:
    global _CLIENT
    if _CLIENT is None:
        from google import genai

        _CLIENT = genai.Client(api_key=EMBEDDINGS.api_key)
    return _CLIENT


def embed_texts(texts: list[str], task: str) -> list[list[float]]:
    """One Gemini embedding per text; ``task`` is RETRIEVAL_DOCUMENT (facts) or RETRIEVAL_QUERY."""
    from google.genai import types

    vectors: list[list[float]] = []
    for start in range(0, len(texts), EMBED_BATCH):
        chunk = texts[start : start + EMBED_BATCH]
        response = _client().models.embed_content(
            model=EMBEDDINGS.model,
            contents=chunk,
            config=types.EmbedContentConfig(task_type=task, output_dimensionality=EMBEDDING_DIMENSIONS),
        )
        values = [list(item.values or []) for item in response.embeddings or []]
        if len(values) != len(chunk) or not all(values):
            raise EmbeddingError("a API de embeddings devolveu menos vetores que o esperado.")
        vectors.extend(values)
    return vectors


def _fact_key(fact: str) -> str:
    """Changes when the fact is edited by hand, so its vector is computed again."""
    return hashlib.sha1(_plain(fact).encode("utf-8")).hexdigest()[:12]


def _read_vectors(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """{id: {"model", "key", "vector"}} of every stored vector."""
    return {
        row["id"]: {"model": row["model"], "key": row["key"], "vector": store.unpack_vector(row["vector"])}
        for row in conn.execute("SELECT id, model, key, vector FROM memory_vectors")
    }


def load_vectors(memories: list[dict[str, str]], path: Path | None = None) -> dict[str, list[float]]:
    """Vectors still valid for these memories (same model, same text), by memory id."""
    with _vector_session(path) as conn:
        stored = _read_vectors(conn)
    return {
        memory["id"]: stored[memory["id"]]["vector"]
        for memory in memories
        if memory["id"] in stored
        and stored[memory["id"]]["model"] == EMBEDDINGS.model
        and stored[memory["id"]]["key"] == _fact_key(memory["fact"])
    }


def _store_vectors(new: dict[str, dict[str, Any]], path: Path | None = None) -> None:
    with _vector_session(path, write=True) as conn:
        # Lido na mesma transação: uma memória esquecida enquanto a API respondia não ganha vetor.
        alive = {memory["id"]: _fact_key(memory["fact"]) for memory in _read(conn)}
        conn.execute("DELETE FROM memory_vectors WHERE model != ?", (EMBEDDINGS.model,))
        conn.executemany(
            "INSERT INTO memory_vectors (id, model, key, vector) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET model = excluded.model, key = excluded.key, vector = excluded.vector",
            [
                (memory_id, EMBEDDINGS.model, item["key"], store.pack_vector(item["vector"]))
                for memory_id, item in new.items()
                if alive.get(memory_id) == item.get("key")
            ],
        )
        stale = [row["id"] for row in conn.execute("SELECT id, key FROM memory_vectors") if alive.get(row["id"]) != row["key"]]
        conn.executemany("DELETE FROM memory_vectors WHERE id = ?", [(memory_id,) for memory_id in stale])


def index_memories(
    memories: list[dict[str, str]] | None = None, *, force: bool = False, path: Path | None = None
) -> int:
    """Compute the missing vectors (all of them with ``force``); returns how many were computed.

    A fact that looks sensitive (edited by hand into the file) never becomes a vector.
    """
    if not embeddings_ready():
        return 0
    items = load_memories() if memories is None else memories
    eligible = [memory for memory in items if not sensitive_reason(memory["fact"])]
    known = {} if force else load_vectors(eligible, path)
    missing = [memory for memory in eligible if memory["id"] not in known]
    if not missing:
        return 0
    vectors = embed_texts([memory["fact"] for memory in missing], "RETRIEVAL_DOCUMENT")
    _store_vectors(
        {
            memory["id"]: {"key": _fact_key(memory["fact"]), "vector": [round(value, 5) for value in vector]}
            for memory, vector in zip(missing, vectors)
        },
        path,
    )
    return len(missing)


def _index_quietly() -> int:
    try:
        return index_memories()
    except Exception as exc:
        logger.warning("Não calculei os vetores da memória (%s); a busca por palavras continua.", type(exc).__name__)
        return 0


def index_in_background() -> None:
    """Vectors of new (or never indexed) memories, without holding the reply."""
    if not embeddings_ready():
        return
    task = asyncio.create_task(asyncio.to_thread(_index_quietly))
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


@dataclass(slots=True)
class Hit:
    memory: dict[str, str]
    score: float
    similarity: float | None = None
    by_meaning: bool = False


def _cosine(a: list[float], b: list[float]) -> float:
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / norm if norm else 0.0


def hybrid_search(
    query: str,
    memories: list[dict[str, str]],
    vectors: dict[str, list[float]],
    query_vector: list[float],
    *,
    min_similarity: float,
    top_k: int,
) -> list[Hit]:
    """Memories close in meaning to the query plus those sharing its words, best first.

    A word match always comes back, as in the plain search. A match only by meaning needs
    ``min_similarity``, and those fill the list up to ``top_k``.
    """
    words = _words(query)
    by_words: list[Hit] = []
    by_meaning: list[Hit] = []
    for memory in reversed(memories):
        word_score = _score(words, memory) if words else 0.0
        vector = vectors.get(memory["id"])
        similarity = _cosine(query_vector, vector) if vector else None
        score = (similarity or 0.0) + WORD_WEIGHT * word_score
        if word_score >= 0.5:
            by_words.append(Hit(memory, score, similarity))
        elif similarity is not None and similarity >= min_similarity:
            by_meaning.append(Hit(memory, score, similarity, by_meaning=True))
    by_meaning.sort(key=lambda hit: hit.score, reverse=True)
    hits = by_words + by_meaning[: max(0, top_k - len(by_words))]
    hits.sort(key=lambda hit: hit.score, reverse=True)
    return hits


def semantic_search(query: str, memories: list[dict[str, str]]) -> list[Hit] | None:
    """Hybrid search with embeddings; None when it is off or failed (the caller uses the words)."""
    if not embeddings_ready() or not memories or not _words(query) or sensitive_reason(query):
        return None
    try:
        index_memories(memories)
        vectors = load_vectors(memories)
        if not vectors:
            return None
        query_vector = embed_texts([query], "RETRIEVAL_QUERY")[0]
    except Exception as exc:
        logger.warning("Busca pelo sentido indisponível (%s); usando as palavras.", type(exc).__name__)
        return None
    return hybrid_search(
        query, memories, vectors, query_vector, min_similarity=EMBEDDINGS.min_similarity, top_k=EMBEDDINGS.top_k
    )
