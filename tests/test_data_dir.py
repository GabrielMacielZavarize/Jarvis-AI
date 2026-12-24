"""Pasta de dados (data_dir.py): onde fica em cada sistema e a migração segura da pasta do projeto."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from jarvis.core import data_dir


def test_default_dir_per_system(tmp_path):
    home = tmp_path / "casa"
    assert data_dir.default_dir("win32", {"APPDATA": r"C:\Users\ana\AppData\Roaming"}, home) == Path(r"C:\Users\ana\AppData\Roaming") / "Jarvis"
    assert data_dir.default_dir("win32", {}, home) == home / "AppData" / "Roaming" / "Jarvis"
    assert data_dir.default_dir("darwin", {}, home) == home / "Library" / "Application Support" / "Jarvis"
    assert data_dir.default_dir("linux", {}, home) == home / ".local" / "share" / "jarvis"
    assert data_dir.default_dir("linux", {"XDG_DATA_HOME": str(tmp_path / "xdg")}, home) == tmp_path / "xdg" / "jarvis"


def test_env_var_wins(tmp_path):
    assert data_dir.resolve_dir({"JARVIS_DATA_DIR": str(tmp_path / "meus dados")}) == (tmp_path / "meus dados").resolve()
    assert data_dir.resolve_dir({"JARVIS_DATA_DIR": "  ", "XDG_DATA_HOME": str(tmp_path)}) == tmp_path / "jarvis"


def test_tests_never_touch_the_real_folder():
    real = data_dir.default_dir(env={k: v for k, v in os.environ.items() if k != "JARVIS_DATA_DIR"})
    assert data_dir.root() != real
    assert data_dir.LEGACY_DIR is None
    from jarvis.memory import memory
    from jarvis.day import tasks

    assert real not in memory.MEMORY_FILE.parents and real not in tasks.TASKS_FILE.parents


def test_migrates_copy_then_renames_original(tmp_path):
    legacy, folder = tmp_path / "projeto", tmp_path / "dados"
    legacy.mkdir()
    (legacy / "memoria.json").write_text('{"memories": [{"fact": "Mora em Criciúma"}]}', encoding="utf-8")
    where = data_dir.migrate("memoria.json", legacy_dir=legacy, folder=folder)
    assert where == folder / "memoria.json"
    assert (folder / "memoria.json").read_text(encoding="utf-8") == '{"memories": [{"fact": "Mora em Criciúma"}]}'
    assert not (legacy / "memoria.json").exists()
    assert (legacy / "memoria.json.migrado").read_text(encoding="utf-8").startswith('{"memories"')
    assert "memoria.json" in (folder / data_dir.MIGRATION_LOG).read_text(encoding="utf-8")
    assert not list(folder.glob("*.migrando"))


def test_never_overwrites_what_is_already_in_the_new_folder(tmp_path):
    legacy, folder = tmp_path / "projeto", tmp_path / "dados"
    legacy.mkdir()
    folder.mkdir()
    (legacy / "tarefas.json").write_text("velho", encoding="utf-8")
    (folder / "tarefas.json").write_text("novo", encoding="utf-8")
    assert data_dir.migrate("tarefas.json", legacy_dir=legacy, folder=folder) is None
    assert (folder / "tarefas.json").read_text(encoding="utf-8") == "novo"
    assert (legacy / "tarefas.json").read_text(encoding="utf-8") == "velho"


def test_failed_copy_keeps_the_original_and_reads_it(tmp_path):
    legacy, folder = tmp_path / "projeto", tmp_path / "dados"
    legacy.mkdir()
    (legacy / "diario.json").write_text("dados", encoding="utf-8")
    with patch("jarvis.core.data_dir.shutil.copy2", side_effect=OSError("disco cheio")):
        where = data_dir.migrate("diario.json", legacy_dir=legacy, folder=folder)
    assert where == legacy / "diario.json"
    assert (legacy / "diario.json").read_text(encoding="utf-8") == "dados"
    assert not (folder / "diario.json").exists()


def test_copy_that_does_not_match_is_not_used(tmp_path):
    legacy, folder = tmp_path / "projeto", tmp_path / "dados"
    legacy.mkdir()
    (legacy / "rede.json").write_text("original", encoding="utf-8")
    with patch("jarvis.core.data_dir._same", return_value=False):
        assert data_dir.migrate("rede.json", legacy_dir=legacy, folder=folder) == legacy / "rede.json"
    assert (legacy / "rede.json").exists() and not (folder / "rede.json").exists()


def test_rename_failure_still_leaves_both_copies(tmp_path):
    legacy, folder = tmp_path / "projeto", tmp_path / "dados"
    legacy.mkdir()
    (legacy / "voz.json").write_text("{}", encoding="utf-8")
    with patch.object(Path, "rename", side_effect=OSError("em uso")):
        assert data_dir.migrate("voz.json", legacy_dir=legacy, folder=folder) == folder / "voz.json"
    assert (legacy / "voz.json").exists() and (folder / "voz.json").exists()


def test_migrates_folders(tmp_path):
    legacy, folder = tmp_path / "projeto", tmp_path / "dados"
    (legacy / ".jarvis-tls" / "sub").mkdir(parents=True)
    (legacy / ".jarvis-tls" / "ca.pem").write_text("CA", encoding="utf-8")
    (legacy / ".jarvis-tls" / "sub" / "key.pem").write_text("KEY", encoding="utf-8")
    assert data_dir.migrate(".jarvis-tls", legacy_dir=legacy, folder=folder) == folder / ".jarvis-tls"
    assert (folder / ".jarvis-tls" / "sub" / "key.pem").read_text(encoding="utf-8") == "KEY"
    assert (legacy / ".jarvis-tls.migrado" / "ca.pem").exists()


def test_data_file_migrates_once_and_falls_back_on_failure(tmp_path, monkeypatch):
    legacy, folder = tmp_path / "projeto", tmp_path / "dados"
    legacy.mkdir()
    monkeypatch.setenv("JARVIS_DATA_DIR", str(folder))
    monkeypatch.setattr(data_dir, "LEGACY_DIR", legacy)
    monkeypatch.setattr(data_dir, "_checked", set())
    (legacy / "persona.json").write_text('{"persona": "friday"}', encoding="utf-8")
    (legacy / "gestos.json").write_text("{}", encoding="utf-8")
    with patch("jarvis.core.data_dir.shutil.copy2", side_effect=OSError("sem permissão")):
        assert data_dir.data_file("gestos.json") == legacy / "gestos.json"
    assert data_dir.data_file("persona.json") == folder.resolve() / "persona.json"
    assert (folder / "persona.json").exists()
    assert data_dir.data_file("gestos.json") == folder.resolve() / "gestos.json"
    assert data_dir.leftovers(legacy) == []


def test_migrate_all_and_leftovers(tmp_path, monkeypatch):
    legacy, folder = tmp_path / "projeto", tmp_path / "dados"
    legacy.mkdir()
    monkeypatch.setenv("JARVIS_DATA_DIR", str(folder))
    monkeypatch.setattr(data_dir, "LEGACY_DIR", legacy)
    monkeypatch.setattr(data_dir, "_checked", set())
    for name in ("lembretes.json", "rotinas.json", "saude.db"):
        (legacy / name).write_bytes(b"x")
    assert sorted(data_dir.leftovers(legacy)) == ["lembretes.json", "rotinas.json", "saude.db"]
    assert sorted(data_dir.migrate_all()) == ["lembretes.json", "rotinas.json", "saude.db"]
    assert data_dir.leftovers(legacy) == []


def test_project_config_is_read_from_the_project_when_not_personal(tmp_path, monkeypatch):
    repo, folder = tmp_path / "projeto", tmp_path / "dados"
    repo.mkdir()
    monkeypatch.setenv("JARVIS_DATA_DIR", str(folder))
    monkeypatch.setattr(data_dir, "REPO_DIR", repo)
    assert data_dir.config_file("mcp.json") == folder.resolve() / "mcp.json"
    (repo / "mcp.json").write_text("{}", encoding="utf-8")
    assert data_dir.config_file("mcp.json") == repo / "mcp.json"
    folder.mkdir()
    (folder / "mcp.json").write_text("{}", encoding="utf-8")
    assert data_dir.config_file("mcp.json") == folder.resolve() / "mcp.json"
    assert (repo / "mcp.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="permissões POSIX")
def test_folder_is_private(tmp_path):
    folder = data_dir.ensure_dir(tmp_path / "novo" / "dados")
    assert folder.is_dir() and (folder.stat().st_mode & 0o777) == 0o700


def test_data_file_creates_the_folder_for_modules_that_write_json(tmp_path, monkeypatch):
    folder = tmp_path / "nova" / "dados"
    monkeypatch.setenv("JARVIS_DATA_DIR", str(folder))
    monkeypatch.setattr(data_dir, "_checked", set())
    target = data_dir.data_file("voz.json")
    target.write_text("{}", encoding="utf-8")
    assert target.parent == folder.resolve() and target.exists()
