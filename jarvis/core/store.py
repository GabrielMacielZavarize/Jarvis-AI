"""Banco SQLite do Jarvis (``jarvis.db``, na pasta de dados): o que cresce e o que os dois processos gravam.

O agente (ferramentas de voz) e o servidor do HUD (monitores, painéis) gravam ao mesmo tempo nas
memórias, no diário, nas tarefas, nos lembretes, na fila dos avisos, no foco e na rede. Com o banco:

- WAL: quem lê não espera quem grava, e uma queda no meio da gravação não estraga nada;
- ``busy_timeout``: um processo espera o outro terminar em vez de falhar;
- ``transaction(..., write=True)`` abre com ``BEGIN IMMEDIATE``: ler, mudar e gravar acontece inteiro,
  sem que o outro processo grave no meio (o que os ``.lock`` de arquivo faziam antes);
- esquema versionado (``PRAGMA user_version``) com migrações em ordem (``MIGRATIONS``).

O banco fica ao lado do arquivo antigo de cada módulo (``db_for``): em produção todos moram na pasta
de dados, então é um banco só; nos testes, cada pasta temporária tem o seu.

Na primeira vez, o JSON antigo de cada módulo é importado (``import_legacy``) e renomeado para
``<nome>.importado``, que fica como cópia. Um JSON ilegível vira ``<nome>.corrompido-<hora>.json``,
como antes. As configurações que a pessoa edita à mão (gestos, voz, persona, rotinas...) continuam
em JSON.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import threading
import time
from array import array
from pathlib import Path
from typing import Any, Callable, Iterator

logger = logging.getLogger("jarvis-store")

DB_NAME = "jarvis.db"
BUSY_TIMEOUT_MS = 10_000
IMPORTED_SUFFIX = ".importado"

# Cada item leva o banco da versão i para a i+1. Nunca mude um item já publicado: acrescente outro.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        "CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "CREATE TABLE memories (id TEXT PRIMARY KEY, seq INTEGER NOT NULL, fact TEXT NOT NULL, "
        "category TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT '')",
        "CREATE INDEX memories_seq ON memories (seq)",
        "CREATE TABLE memory_vectors (id TEXT PRIMARY KEY, model TEXT NOT NULL, key TEXT NOT NULL, vector BLOB NOT NULL)",
        "CREATE TABLE diary_entries (id TEXT PRIMARY KEY, seq INTEGER NOT NULL, date TEXT NOT NULL, "
        "started_at TEXT NOT NULL DEFAULT '', ended_at TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, "
        "asked TEXT NOT NULL DEFAULT '[]', decided TEXT NOT NULL DEFAULT '[]', pending TEXT NOT NULL DEFAULT '[]', "
        "topics TEXT NOT NULL DEFAULT '[]')",
        "CREATE INDEX diary_entries_seq ON diary_entries (seq)",
        "CREATE INDEX diary_entries_date ON diary_entries (date)",
        "CREATE TABLE diary_vectors (id TEXT PRIMARY KEY, model TEXT NOT NULL, key TEXT NOT NULL, vector BLOB NOT NULL)",
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, seq INTEGER NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, "
        "done INTEGER NOT NULL DEFAULT 0, due TEXT, created_at TEXT NOT NULL DEFAULT '', done_at TEXT)",
        "CREATE TABLE reminders (id TEXT PRIMARY KEY, text TEXT NOT NULL, due_at TEXT NOT NULL, "
        "created_at TEXT NOT NULL DEFAULT '', urgent INTEGER NOT NULL DEFAULT 0)",
        "CREATE INDEX reminders_due ON reminders (due_at)",
        "CREATE TABLE held_notices (seq INTEGER PRIMARY KEY AUTOINCREMENT, notice_id TEXT NOT NULL UNIQUE, "
        "arrived_at TEXT NOT NULL, notice TEXT NOT NULL)",
        "CREATE TABLE network_runs (seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, ping_ms REAL, "
        "down_mbps REAL, up_mbps REAL)",
        "CREATE TABLE network_devices (mac TEXT PRIMARY KEY, ip TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '', "
        "known INTEGER NOT NULL DEFAULT 0, notified INTEGER NOT NULL DEFAULT 1, origin TEXT NOT NULL DEFAULT 'aprendido', "
        "first_seen TEXT NOT NULL DEFAULT '', last_seen TEXT NOT NULL DEFAULT '')",
    ),
)
SCHEMA_VERSION = len(MIGRATIONS)

# Tabelas que o backup e o doctor contam (nome → o que tem).
TABLES = {
    "memories": "memórias",
    "memory_vectors": "vetores das memórias",
    "diary_entries": "entradas do diário",
    "diary_vectors": "vetores do diário",
    "tasks": "tarefas e notas",
    "reminders": "lembretes",
    "held_notices": "avisos segurados no foco",
    "network_runs": "testes de velocidade",
    "network_devices": "aparelhos da rede",
    "kv": "preferências e estados",
}


class StoreError(RuntimeError):
    """O banco não abre (versão mais nova que este Jarvis, disco, permissão...)."""


class _Open:
    __slots__ = ("conn", "write", "undo")

    def __init__(self, conn: sqlite3.Connection, write: bool) -> None:
        self.conn = conn
        self.write = write
        self.undo: list[Callable[[], None]] = []


_local = threading.local()


def db_for(path: Path) -> Path:
    """O banco que guarda o que antes ficava em ``path`` (o JSON antigo de um módulo)."""
    return path.parent / DB_NAME


def default_db() -> Path:
    from jarvis.core import data_dir

    return data_dir.root() / DB_NAME


def _active() -> dict[str, _Open]:
    opened = getattr(_local, "opened", None)
    if opened is None:
        opened = _local.opened = {}
    return opened


def _migrate(conn: sqlite3.Connection, db: Path) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise StoreError(f"{db.name} é da versão {version} do esquema, mais nova que este Jarvis ({SCHEMA_VERSION}): atualize o Jarvis.")
    if version == SCHEMA_VERSION:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for step in range(version, SCHEMA_VERSION):
            for statement in MIGRATIONS[step]:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {step + 1}")
            logger.info("%s: esquema na versão %d.", db.name, step + 1)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _setup(conn: sqlite3.Connection, db: Path) -> None:
    """WAL e esquema em dia. Com dois processos criando o banco ao mesmo tempo, a troca para WAL
    responde "locked" na hora, sem esperar o ``busy_timeout``: tenta de novo até o mesmo prazo."""
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    pause = 0.02
    while True:
        try:
            if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            _migrate(conn, db)
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc) or time.monotonic() >= deadline:
                raise
        time.sleep(pause)
        pause = min(pause * 2, 0.25)


def connect(db: Path) -> sqlite3.Connection:
    """Uma conexão nova, com as regras do Jarvis e o esquema em dia (quem abre fecha)."""
    if not db.parent.is_dir():
        from jarvis.core import data_dir

        data_dir.ensure_dir(db.parent)
    try:
        conn = sqlite3.connect(db, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    except sqlite3.Error as exc:
        raise StoreError(f"não consegui abrir {db}: {exc}") from exc
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        _setup(conn, db)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                db.chmod(0o600)
    except BaseException:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def transaction(db: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    """Uma transação no banco. Aninhada (mesma thread, mesmo banco), reaproveita a de fora.

    ``write=True`` reserva a escrita logo no começo (``BEGIN IMMEDIATE``): o que foi lido continua
    valendo até o fim, mesmo com o outro processo querendo gravar.
    """
    key = str(db)
    opened = _active()
    outer = opened.get(key)
    if outer is not None:
        if write and not outer.write:
            raise RuntimeError("transação de escrita dentro de uma de leitura no mesmo banco")
        yield outer.conn
        return
    try:
        conn = connect(db)
    except sqlite3.Error as exc:
        raise StoreError(f"não consegui abrir {db}: {exc}") from exc
    state = _Open(conn, write)
    opened[key] = state
    try:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            for undo in reversed(state.undo):
                with contextlib.suppress(OSError):
                    undo()
            raise
        conn.execute("COMMIT")
    finally:
        del opened[key]
        conn.close()


def in_write(conn: sqlite3.Connection) -> bool:
    return any(state.conn is conn and state.write for state in _active().values())


def _on_rollback(conn: sqlite3.Connection, undo: Callable[[], None]) -> None:
    for state in _active().values():
        if state.conn is conn:
            state.undo.append(undo)


def _free_name(path: Path, suffix: str) -> Path:
    candidate = path.with_name(path.name + suffix)
    if candidate.exists():
        candidate = path.with_name(f"{path.name}{suffix}-{int(time.time())}")
    return candidate


def set_aside_corrupted(path: Path) -> Path | None:
    """Guarda um arquivo ilegível como ``<nome>.corrompido-<hora><ext>`` (nunca apaga)."""
    backup = path.with_name(f"{path.stem}.corrompido-{int(time.time())}{path.suffix}")
    try:
        os.replace(path, backup)
    except OSError:
        return None
    logger.warning("%s estava ilegível e foi guardado em %s.", path.name, backup.name)
    return backup


def import_legacy(conn: sqlite3.Connection, path: Path, load: Callable[[sqlite3.Connection, Any], bool]) -> bool:
    """Importa o JSON antigo ``path`` (se ainda existir) com ``load(conn, dados)`` e o renomeia para ``.importado``.

    ``load`` devolve False quando o conteúdo não tem o formato esperado: aí o arquivo é tratado
    como ilegível e guardado como ``.corrompido``. Só roda dentro de uma transação de escrita; se
    ela for desfeita, o arquivo volta ao nome original.
    """
    if not path.is_file() or not in_write(conn):
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        set_aside_corrupted(path)
        return False
    conn.execute("SAVEPOINT import_legacy")
    try:
        loaded = load(conn, raw)
    except BaseException:
        conn.execute("ROLLBACK TO import_legacy")
        conn.execute("RELEASE import_legacy")
        raise
    if not loaded:
        conn.execute("ROLLBACK TO import_legacy")
        conn.execute("RELEASE import_legacy")
        set_aside_corrupted(path)
        return False
    conn.execute("RELEASE import_legacy")
    copy = _free_name(path, IMPORTED_SUFFIX)
    os.replace(path, copy)
    _on_rollback(conn, lambda: os.replace(copy, path))
    logger.info("%s importado para %s; o arquivo antigo ficou como %s.", path.name, DB_NAME, copy.name)
    return True


@contextlib.contextmanager
def legacy_session(path: Path, load: Callable[[sqlite3.Connection, Any], bool], *, write: bool = False) -> Iterator[sqlite3.Connection]:
    """Transação no banco de ``path`` que antes importa o JSON antigo, se ele ainda estiver lá."""
    with transaction(db_for(path), write=write or path.is_file()) as conn:
        import_legacy(conn, path, load)
        yield conn


# ───────────────────────── valores e vetores ─────────────────────────


def get_value(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row[0])
    except ValueError:
        return default


def set_value(conn: sqlite3.Connection, key: str, value: Any) -> None:
    if value is None:
        conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        return
    conn.execute(
        "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )


def pack_vector(vector: list[float]) -> bytes:
    """float32 em bytes: metade do espaço, e a similaridade não muda na prática."""
    return array("f", vector).tobytes()


def unpack_vector(blob: bytes) -> list[float]:
    values = array("f")
    values.frombytes(blob)
    return values.tolist()


def next_seq(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COALESCE(MAX(seq), 0) + 1 FROM {table}").fetchone()[0])


# ───────────────────────── saúde e cópia ─────────────────────────


def integrity(db: Path) -> tuple[bool, str]:
    """``PRAGMA integrity_check`` (e a versão do esquema): (ok, resumo)."""
    if not db.exists():
        return True, "ainda não criado"
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    except sqlite3.Error as exc:
        return False, f"não abre: {exc}"
    try:
        result = [row[0] for row in conn.execute("PRAGMA integrity_check").fetchall()]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as exc:
        return False, f"não abre: {exc}"
    finally:
        conn.close()
    if result != ["ok"]:
        return False, "; ".join(result[:3])
    if version > SCHEMA_VERSION:
        return False, f"esquema {version}, mais novo que este Jarvis ({SCHEMA_VERSION})"
    return True, f"íntegro, esquema {version}"


def counts(db: Path) -> dict[str, int]:
    """Quantas linhas cada tabela tem (vazio se o banco ainda não existe)."""
    if not db.exists():
        return {}
    with transaction(db) as conn:
        return {table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in TABLES}


def backup_to(db: Path, target: Path) -> None:
    """Cópia consistente do banco com a API de backup do SQLite, mesmo com o Jarvis gravando."""
    source = connect(db)
    try:
        copy = sqlite3.connect(target)
        try:
            source.backup(copy)
        finally:
            copy.close()
    finally:
        source.close()
