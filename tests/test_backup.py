"""Backup e restauração da pasta de dados (backup.py), o --backup/--restore do jarvis.py e a checagem do doctor."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import sqlite3
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from jarvis.core import backup
from jarvis.core import data_dir
from jarvis.core import doctor
from jarvis import launcher as jarvis
from jarvis.core import store
from jarvis.day import tasks
from jarvis.core.settings import load_settings

NOW = dt.datetime(2026, 12, 14, 9, 30, tzinfo=dt.timezone(dt.timedelta(hours=-3)))


@pytest.fixture()
def folder(tmp_path, monkeypatch) -> Path:
    """Uma pasta de dados com um banco, um JSON de configuração e uma subpasta."""
    path = tmp_path / "dados"
    monkeypatch.setenv("JARVIS_DATA_DIR", str(path))
    tasks.add_item("Fechar o relatório", path=path / "tarefas.json")
    (path / "gestos.json").write_text('{"pinch": "click"}', encoding="utf-8")
    (path / ".jarvis-tls").mkdir()
    (path / ".jarvis-tls" / "ca.pem").write_text("CA", encoding="utf-8")
    (path / "lixo.tmp").write_text("temporário", encoding="utf-8")
    return path


def task_texts(path: Path) -> list[str]:
    with contextlib.closing(sqlite3.connect(path / store.DB_NAME)) as conn:
        return [row[0] for row in conn.execute("SELECT text FROM tasks ORDER BY seq")]


def test_backup_has_the_folder_a_manifest_and_a_consistent_database(folder, tmp_path):
    with store.transaction(folder / store.DB_NAME, write=True):
        # O Jarvis está gravando agora: a cópia sai com o que já foi gravado, inteira.
        created = backup.create_backup(tmp_path / "meu-backup.zip", now=NOW)
    assert created == (tmp_path / "meu-backup.zip").resolve()
    with zipfile.ZipFile(created) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read(backup.MANIFEST))
        archive.extract(store.DB_NAME, tmp_path / "aberto")
    assert names == {backup.MANIFEST, store.DB_NAME, "gestos.json", ".jarvis-tls/ca.pem"}
    assert (manifest["format"], manifest["schema"], manifest["created_at"]) == ("jarvis-backup", store.SCHEMA_VERSION, NOW.isoformat())
    assert sorted(manifest["files"]) == sorted(names - {backup.MANIFEST})
    assert task_texts(tmp_path / "aberto") == ["Fechar o relatório"]
    assert store.integrity(tmp_path / "aberto" / store.DB_NAME)[0]


def test_default_backup_goes_to_the_backups_folder_and_is_not_copied_again(folder):
    first = backup.create_backup(now=NOW)
    assert first.parent == folder.resolve() / "backups"
    second = backup.create_backup(now=NOW + dt.timedelta(seconds=1))
    with zipfile.ZipFile(second) as archive:
        assert not any(name.startswith("backups/") for name in archive.namelist())


def test_restore_puts_everything_back_and_keeps_the_state_before(folder, tmp_path):
    saved = backup.create_backup(tmp_path / "ontem.zip", now=NOW)
    tasks.add_item("Tarefa depois do backup", path=folder / "tarefas.json")
    (folder / "gestos.json").write_text('{"pinch": "nada"}', encoding="utf-8")
    (folder / "novo.json").write_text("{}", encoding="utf-8")
    asked: list[str] = []

    before = backup.restore_backup(saved, confirm=lambda question: asked.append(question) or True, now=NOW + dt.timedelta(hours=1))

    assert "2026-12-14T09:30:00-03:00" in asked[0]
    assert task_texts(folder) == ["Fechar o relatório"]
    assert (folder / "gestos.json").read_text(encoding="utf-8") == '{"pinch": "click"}'
    assert (folder / ".jarvis-tls" / "ca.pem").read_text(encoding="utf-8") == "CA"
    assert not (folder / "novo.json").exists()
    assert before.name.startswith(backup.BEFORE_RESTORE_PREFIX)
    with zipfile.ZipFile(before) as archive:
        assert "novo.json" in archive.namelist()
    assert not [path for path in folder.iterdir() if path.name.startswith(backup.WORK_PREFIXES)]
    # O banco restaurado abre e aceita gravação normalmente.
    tasks.add_item("Depois de restaurar", path=folder / "tarefas.json")
    assert task_texts(folder) == ["Fechar o relatório", "Depois de restaurar"]


def test_restore_without_confirmation_changes_nothing(folder, tmp_path):
    saved = backup.create_backup(tmp_path / "ontem.zip", now=NOW)
    tasks.add_item("Fica", path=folder / "tarefas.json")
    with pytest.raises(backup.BackupError, match="cancelada"):
        backup.restore_backup(saved, confirm=lambda question: False)
    assert task_texts(folder) == ["Fechar o relatório", "Fica"]
    assert not backup.backups_dir(folder).exists()


def test_a_file_in_use_aborts_the_restore_without_half_states(folder, tmp_path):
    saved = backup.create_backup(tmp_path / "ontem.zip", now=NOW)
    tasks.add_item("Fica", path=folder / "tarefas.json")
    real_replace = backup.os.replace

    def busy(source, target):
        if Path(source).name == "gestos.json":
            raise PermissionError("em uso por outro processo")
        return real_replace(source, target)

    with patch("jarvis.core.backup.os.replace", side_effect=busy), pytest.raises(backup.BackupError, match="em uso"):
        backup.restore_backup(saved, confirm=lambda question: True)
    assert task_texts(folder) == ["Fechar o relatório", "Fica"]
    assert (folder / "gestos.json").exists() and (folder / ".jarvis-tls" / "ca.pem").exists()
    assert not [path for path in folder.iterdir() if path.name.startswith(backup.WORK_PREFIXES)]


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ({"gestos.json": "{}"}, "não é um backup"),
        ({backup.MANIFEST: '{"format": "outro"}'}, "não é um backup"),
        ({backup.MANIFEST: '{"format": "jarvis-backup", "version": 99}'}, "mais novo"),
        ({backup.MANIFEST: '{"format": "jarvis-backup", "version": 1}', "../fora.txt": "x"}, "caminho"),
        ({backup.MANIFEST: '{"format": "jarvis-backup", "version": 1}', "backups/velho.zip": "x"}, "caminho"),
        ({backup.MANIFEST: '{"format": "jarvis-backup", "version": 1}', store.DB_NAME: "não é banco"}, "checagem"),
    ],
)
def test_suspicious_or_broken_archives_are_refused(folder, tmp_path, entries, message):
    archive_path = tmp_path / "suspeito.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    with pytest.raises(backup.BackupError, match=message):
        backup.restore_backup(archive_path, confirm=lambda question: True)
    assert task_texts(folder) == ["Fechar o relatório"]
    assert not (tmp_path / "fora.txt").exists()


def test_not_a_zip_is_refused(tmp_path):
    fake = tmp_path / "x.zip"
    fake.write_text("nada", encoding="utf-8")
    with pytest.raises(backup.BackupError, match="estragado"):
        backup.read_manifest(fake)
    with pytest.raises(backup.BackupError, match="não existe"):
        backup.read_manifest(tmp_path / "sumiu.zip")


def test_daily_backup_once_a_day_and_keeps_the_last_ones(folder):
    for day in range(10):
        moment = NOW + dt.timedelta(days=day)
        assert backup.daily_backup(keep=3, now=moment) is not None
        assert backup.daily_backup(keep=3, now=moment + dt.timedelta(hours=2)) is None
    manual = backup.create_backup(now=NOW)
    autos = sorted(path.name for path in backup.backups_dir(folder).glob(f"{backup.AUTO_PREFIX}*.zip"))
    assert autos == [f"{backup.AUTO_PREFIX}202612{day}-093000.zip" for day in (21, 22, 23)]
    assert manual.exists()


def test_the_server_loop_only_backs_up_when_switched_on(folder):
    calls: list[int] = []

    async def scenario() -> None:
        task = asyncio.create_task(backup.run_daily(lambda: (False, 7), interval=0.01))
        await asyncio.sleep(0.05)
        task.cancel()
        assert calls == []
        task = asyncio.create_task(backup.run_daily(lambda: (True, 5), interval=0.01))
        await asyncio.sleep(0.05)
        task.cancel()

    with patch("jarvis.core.backup.daily_backup", side_effect=lambda keep: calls.append(keep)):
        asyncio.run(scenario())
    assert calls and set(calls) == {5}


def test_settings_switch_the_daily_backup():
    settings = load_settings({})
    assert (settings.backup_daily, settings.backup_keep) == (False, 7)
    settings = load_settings({"JARVIS_BACKUP_DAILY": "true", "JARVIS_BACKUP_KEEP": "14"})
    assert (settings.backup_daily, settings.backup_keep) == (True, 14)
    example = (Path(__file__).resolve().parent.parent / ".env.example").read_text(encoding="utf-8")
    for line in ("JARVIS_DATA_DIR=", "JARVIS_BACKUP_DAILY=false", "JARVIS_BACKUP_KEEP=7"):
        assert line in example


def run_jarvis(*args: str) -> int:
    with patch.object(sys, "argv", ["jarvis.py", *args]):
        return jarvis.main()


def test_command_line_backup_and_restore(folder, tmp_path, capsys, monkeypatch):
    assert run_jarvis("--backup", str(tmp_path / "cli.zip")) == 0
    assert "guardada em" in capsys.readouterr().out
    tasks.add_item("Depois", path=folder / "tarefas.json")

    monkeypatch.setattr("builtins.input", lambda prompt: "não")
    with patch("jarvis.launcher._port_is_free", return_value=True):
        assert run_jarvis("--restore", str(tmp_path / "cli.zip")) == 1
    assert "cancelada" in capsys.readouterr().out
    assert task_texts(folder) == ["Fechar o relatório", "Depois"]

    monkeypatch.setattr("builtins.input", lambda prompt: "sim")
    with patch("jarvis.launcher._port_is_free", return_value=True):
        assert run_jarvis("--restore", str(tmp_path / "cli.zip")) == 0
    assert task_texts(folder) == ["Fechar o relatório"]

    with patch("jarvis.launcher._port_is_free", return_value=False):
        assert run_jarvis("--restore", str(tmp_path / "cli.zip"), "--yes") == 1
    assert "Feche-o" in capsys.readouterr().out


def test_doctor_checks_the_folder_and_the_database(folder, tmp_path, monkeypatch):
    lines, problems = doctor.check_data()
    assert problems == []
    assert any("íntegro" in line for line in lines)
    assert any("1 tarefas e notas" in line for line in lines)
    assert any("Nenhum backup" in line for line in lines)

    legacy = tmp_path / "projeto"
    legacy.mkdir()
    (legacy / "diario.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(data_dir, "LEGACY_DIR", legacy)
    backup.create_backup(now=NOW)
    lines, _ = doctor.check_data()
    assert any("diario.json" in line for line in lines)
    assert any("Último backup" in line for line in lines)

    (folder / store.DB_NAME).write_bytes(b"estragado" * 200)
    for leftover in folder.glob(f"{store.DB_NAME}-*"):
        leftover.unlink()
    _, problems = doctor.check_data()
    assert problems and "--restore" in problems[0]

    lines, problems = doctor.check_data(tmp_path / "nao-existe")
    assert problems == [] and any("Ainda não criada" in line for line in lines)
