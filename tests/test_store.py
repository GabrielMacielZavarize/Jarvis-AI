"""Banco do Jarvis (store.py): esquema versionado, transações, importação dos JSON antigos e dois processos."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

from jarvis.memory import diary
from jarvis.day import focus
from jarvis.memory import memory
from jarvis.osint import netwatch
from jarvis.core import store
from jarvis.day import tasks

ROOT = Path(__file__).resolve().parent.parent


def query(db: Path, sql: str, *params: object) -> list[tuple]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, params).fetchall()


def test_new_database_has_wal_the_current_schema_and_is_private(tmp_path):
    db = tmp_path / "dados" / store.DB_NAME
    with store.transaction(db) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == store.BUSY_TIMEOUT_MS
    assert query(db, "PRAGMA user_version") == [(store.SCHEMA_VERSION,)]
    tables = {row[0] for row in query(db, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert set(store.TABLES) <= tables
    if os.name != "nt":
        assert db.stat().st_mode & 0o777 == 0o600


def test_migrations_run_in_order_and_only_once(tmp_path):
    db = tmp_path / store.DB_NAME
    extra = ("CREATE TABLE extra (x INTEGER)", "INSERT INTO extra VALUES (1)")
    with store.transaction(db):
        pass
    with patch("jarvis.core.store.MIGRATIONS", (*store.MIGRATIONS, extra)), patch("jarvis.core.store.SCHEMA_VERSION", store.SCHEMA_VERSION + 1):
        for _ in range(2):
            with store.transaction(db):
                pass
    assert query(db, "SELECT x FROM extra") == [(1,)]
    assert query(db, "PRAGMA user_version") == [(store.SCHEMA_VERSION + 1,)]


def test_a_database_from_a_newer_jarvis_is_not_touched(tmp_path):
    db = tmp_path / store.DB_NAME
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute(f"PRAGMA user_version = {store.SCHEMA_VERSION + 5}")
    with pytest.raises(store.StoreError, match="mais nova"):
        with store.transaction(db):
            pass
    assert store.integrity(db)[0] is False


def test_nested_transactions_share_one_connection_and_roll_back_together(tmp_path):
    db = tmp_path / store.DB_NAME
    with pytest.raises(RuntimeError, match="desfaz"):
        with store.transaction(db, write=True) as outer:
            store.set_value(outer, "a", 1)
            with store.transaction(db) as inner:
                assert inner is outer
                assert store.get_value(inner, "a") == 1
            raise RuntimeError("desfaz")
    with store.transaction(db) as conn:
        assert store.get_value(conn, "a") is None
    with pytest.raises(RuntimeError, match="leitura"):
        with store.transaction(db), store.transaction(db, write=True):
            pass


def test_values_and_vectors_round_trip(tmp_path):
    db = tmp_path / store.DB_NAME
    with store.transaction(db, write=True) as conn:
        store.set_value(conn, "lista", {"ã": [1, 2]})
        store.set_value(conn, "apagar", True)
        store.set_value(conn, "apagar", None)
    with store.transaction(db) as conn:
        assert store.get_value(conn, "lista") == {"ã": [1, 2]}
        assert store.get_value(conn, "apagar", "nada") == "nada"
    vector = [1.0, -0.5, 0.25, 0.12345]
    assert store.unpack_vector(store.pack_vector(vector)) == pytest.approx(vector, abs=1e-6)
    assert len(store.pack_vector(vector)) == 16


def test_import_renames_the_old_file_and_a_rollback_puts_it_back(tmp_path):
    old = tmp_path / "tarefas.json"
    old.write_text(json.dumps({"items": [{"id": "t1", "text": "Comprar café"}]}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        with tasks._session(old, write=True):
            assert old.with_name("tarefas.json.importado").exists()
            raise RuntimeError("falhou no meio")
    assert old.exists() and not old.with_name("tarefas.json.importado").exists()
    assert [item["text"] for item in tasks.load_items(old)] == ["Comprar café"]
    assert old.with_name("tarefas.json.importado").exists() and not old.exists()
    # Um segundo arquivo antigo (cópia trazida de volta à mão) junta, sem repetir o que já estava.
    old.write_text(json.dumps({"items": [{"id": "t1", "text": "Comprar café"}, {"id": "t2", "text": "Ligar"}]}), encoding="utf-8")
    assert [item["text"] for item in tasks.load_items(old)] == ["Comprar café", "Ligar"]
    assert len(list(tmp_path.glob("tarefas.json.importado*"))) == 2


def test_an_old_file_with_the_wrong_shape_is_set_aside(tmp_path):
    old = tmp_path / "memoria.json"
    old.write_text('{"memories": "não é lista"}', encoding="utf-8")
    assert memory.load_memories(old) == []
    assert not old.exists()
    [backup] = tmp_path.glob("memoria.corrompido-*.json")
    assert backup.read_text(encoding="utf-8") == '{"memories": "não é lista"}'


def test_every_old_file_lands_in_one_database(tmp_path):
    (tmp_path / "memoria.json").write_text(json.dumps({"memories": [{"id": "m1", "fact": "Mora em Criciúma", "category": "perfil"}]}), encoding="utf-8")
    (tmp_path / "memoria_vetores.json").write_text(json.dumps({"model": "emb", "items": {"m1": {"key": "k", "vector": [0.5, 0.5]}}}), encoding="utf-8")
    (tmp_path / "diario.json").write_text(json.dumps({"entries": [{"id": "d1", "date": "2026-10-19", "title": "Bug do login", "asked": ["Ajuda"], "vector": [1.0, 0.0], "vector_model": "emb", "vector_key": "x"}]}), encoding="utf-8")
    (tmp_path / "foco.json").write_text(json.dumps({"config": {"work": 40, "rest": 8, "cycles": 2}}), encoding="utf-8")
    (tmp_path / "rede_aparelhos.json").write_text(json.dumps({"devices": {"00:1a:2b:3c:4d:5e": {"name": "TV", "known": True}}}), encoding="utf-8")

    assert [item["fact"] for item in memory.load_memories(tmp_path / "memoria.json")] == ["Mora em Criciúma"]
    with memory._vector_session(tmp_path / "memoria_vetores.json") as conn:
        assert memory._read_vectors(conn)["m1"]["vector"] == [0.5, 0.5]
    [entry] = diary.load_entries(tmp_path / "diario.json")
    assert (entry["title"], entry["asked"], entry["vector"], entry["vector_model"]) == ("Bug do login", ["Ajuda"], [1.0, 0.0], "emb")
    assert focus.FocusSession(tmp_path / "foco.json").config == {"work": 40, "rest": 8, "cycles": 2}
    assert netwatch.load(tmp_path / "rede_aparelhos.json")["devices"]["00:1a:2b:3c:4d:5e"]["name"] == "TV"

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "diario.json.importado", "foco.json.importado", "jarvis.db", "memoria.json.importado",
        "memoria_vetores.json.importado", "rede_aparelhos.json.importado",
    ]
    counts = store.counts(tmp_path / store.DB_NAME)
    assert (counts["memories"], counts["memory_vectors"], counts["diary_entries"], counts["diary_vectors"], counts["network_devices"]) == (1, 1, 1, 1, 1)


def test_another_process_writing_at_the_same_time_loses_nothing(tmp_path):
    """O agente e o servidor são dois processos: cada um anota 25 tarefas ao mesmo tempo."""
    path = tmp_path / "tarefas.json"
    script = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(ROOT)!r})
        from pathlib import Path
        from jarvis.day import tasks
        for index in range(25):
            tasks.add_item(f"{{sys.argv[1]}} {{index}}", path=Path({str(path)!r}))
        """
    )
    env = {**os.environ, "JARVIS_DATA_DIR": str(tmp_path / "dados")}
    workers = [subprocess.Popen([sys.executable, "-c", script, name], env=env, cwd=tmp_path, stderr=subprocess.PIPE) for name in ("agente", "servidor")]
    for worker in workers:
        _, err = worker.communicate(timeout=120)
        assert worker.returncode == 0, err.decode(errors="replace")
    texts = [item["text"] for item in tasks.load_items(path)]
    assert len(texts) == 50 and len(set(texts)) == 50


def test_integrity_counts_and_backup_copy(tmp_path):
    db = tmp_path / store.DB_NAME
    assert store.integrity(db) == (True, "ainda não criado")
    assert store.counts(db) == {}
    tasks.add_item("Fechar o relatório", path=tmp_path / "tarefas.json")
    ok, summary = store.integrity(db)
    assert ok and str(store.SCHEMA_VERSION) in summary
    assert store.counts(db)["tasks"] == 1
    copy = tmp_path / "copia.db"
    with store.transaction(db, write=True):
        # Mesmo com uma escrita em andamento, a cópia sai inteira e com o que já foi gravado.
        store.backup_to(db, copy)
    assert query(copy, "SELECT text FROM tasks") == [("Fechar o relatório",)]
    db.write_bytes(b"isto nao e um banco" * 100)
    assert store.integrity(db)[0] is False
