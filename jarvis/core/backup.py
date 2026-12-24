"""Backup e restauração da pasta de dados do Jarvis (``python jarvis.py --backup`` / ``--restore``).

O backup é um ``.zip`` com tudo o que está na pasta de dados (docs/dados.md) e um ``manifesto.json``.
Os bancos SQLite (``jarvis.db``, ``saude.db``) são copiados com a API de backup do SQLite, então a cópia
sai inteira mesmo com o Jarvis aberto e gravando. As pastas ``backups/`` (os próprios backups) e os
temporários ficam de fora.

A restauração confere o arquivo (manifesto, caminhos, integridade dos bancos), pede confirmação, guarda
o estado atual num backup ``antes-de-restaurar-<hora>.zip`` e só então troca os arquivos. Feche o
Jarvis antes de restaurar: os dois processos têm o banco aberto.

Com ``JARVIS_BACKUP_DAILY=true``, o servidor faz um backup por dia em ``backups/`` e guarda os últimos
``JARVIS_BACKUP_KEEP`` (7 por padrão).
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from jarvis.core import data_dir
from jarvis.core import store

logger = logging.getLogger("jarvis-backup")

MANIFEST = "manifesto.json"
FORMAT = "jarvis-backup"
FORMAT_VERSION = 1
BACKUPS_DIR = "backups"
AUTO_PREFIX = "jarvis-auto-"
BEFORE_RESTORE_PREFIX = "antes-de-restaurar-"
DEFAULT_KEEP = 7
CHECK_EVERY_S = 3600
# Nunca entram no zip: os backups, temporários de gravação e o que o SQLite recria sozinho.
SKIP_SUFFIXES = (".tmp", ".migrando", "-wal", "-shm", "-journal")
SKIP_NAMES = {BACKUPS_DIR}
WORK_PREFIXES = (".restaurando-", ".substituido-")


class BackupError(RuntimeError):
    """O backup ou a restauração não pode seguir; a mensagem vai para a pessoa."""


def _stamp(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now()).strftime("%Y%m%d-%H%M%S")


def backups_dir(folder: Path | None = None) -> Path:
    return (folder or data_dir.root()) / BACKUPS_DIR


def _is_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _files(folder: Path) -> list[Path]:
    found = []
    for path in sorted(folder.rglob("*")):
        relative = path.relative_to(folder)
        top = relative.parts[0]
        if top in SKIP_NAMES or top.startswith(WORK_PREFIXES) or not path.is_file() or path.name.endswith(SKIP_SUFFIXES):
            continue
        found.append(path)
    return found


def _copy_sqlite(source: Path, target: Path) -> None:
    if source.name == store.DB_NAME:
        store.backup_to(source, target)
        return
    with contextlib.closing(sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True, timeout=10)) as conn:
        with contextlib.closing(sqlite3.connect(target)) as copy:
            conn.backup(copy)


def create_backup(target: Path | None = None, *, folder: Path | None = None, now: dt.datetime | None = None) -> Path:
    """Gera o zip (em ``target`` ou em ``backups/jarvis-backup-<hora>.zip``) e devolve o caminho."""
    source = folder or data_dir.root()
    if not source.is_dir():
        raise BackupError(f"A pasta de dados {source} não existe: não há nada para guardar.")
    moment = now or dt.datetime.now().astimezone()
    if target is None:
        target = backups_dir(source) / f"jarvis-backup-{_stamp(moment)}.zip"
    target = target.expanduser().resolve()
    if target.is_dir():
        target = target / f"jarvis-backup-{_stamp(moment)}.zip"
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".tmp")
    files: list[str] = []
    with tempfile.TemporaryDirectory(prefix="jarvis-backup-") as scratch:
        with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in _files(source):
                if path.resolve() in (target, partial):
                    continue
                name = path.relative_to(source).as_posix()
                if _is_sqlite(path):
                    copy = Path(scratch) / f"{len(files)}.db"
                    try:
                        _copy_sqlite(path, copy)
                    except (sqlite3.Error, store.StoreError) as exc:
                        raise BackupError(f"Não consegui copiar {name}: {exc}") from exc
                    archive.write(copy, name)
                else:
                    archive.write(path, name)
                files.append(name)
            archive.writestr(
                MANIFEST,
                json.dumps(
                    {
                        "format": FORMAT,
                        "version": FORMAT_VERSION,
                        "schema": store.SCHEMA_VERSION,
                        "created_at": moment.isoformat(timespec="seconds"),
                        "source": str(source),
                        "files": files,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
    os.replace(partial, target)
    if os.name != "nt":
        try:
            target.chmod(0o600)
        except OSError:
            pass
    logger.info("Backup com %d arquivo(s) em %s.", len(files), target)
    return target


def read_manifest(archive_path: Path) -> dict[str, Any]:
    """Confere o zip e devolve o manifesto; recusa o que não for um backup do Jarvis ou tiver caminhos estranhos."""
    if not archive_path.is_file():
        raise BackupError(f"{archive_path} não existe.")
    try:
        with zipfile.ZipFile(archive_path) as archive:
            names = archive.namelist()
            if MANIFEST not in names:
                raise BackupError(f"{archive_path.name} não é um backup do Jarvis (falta o {MANIFEST}).")
            manifest = json.loads(archive.read(MANIFEST).decode("utf-8"))
            bad = archive.testzip()
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        raise BackupError(f"{archive_path.name} está estragado: {exc}") from exc
    if bad is not None:
        raise BackupError(f"{archive_path.name} está estragado ({bad}).")
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise BackupError(f"{archive_path.name} não é um backup do Jarvis.")
    if int(manifest.get("version") or 0) > FORMAT_VERSION:
        raise BackupError(f"{archive_path.name} foi feito por um Jarvis mais novo: atualize antes de restaurar.")
    for name in names:
        parts = PurePosixPath(name).parts
        if name.startswith(("/", "\\")) or ".." in parts or ":" in name or "\\" in name or (parts and parts[0] in SKIP_NAMES):
            raise BackupError(f"{archive_path.name} tem um caminho que não pode ser restaurado: {name}")
    return manifest


def _check_databases(folder: Path) -> None:
    for path in folder.iterdir():
        if path.is_file() and (path.suffix == ".db" or _is_sqlite(path)):
            ok, summary = store.integrity(path)
            if not ok:
                raise BackupError(f"O {path.name} do backup não passou na checagem: {summary}")


def restore_backup(
    archive_path: Path,
    *,
    confirm: Callable[[str], bool],
    folder: Path | None = None,
    now: dt.datetime | None = None,
) -> Path | None:
    """Restaura o zip na pasta de dados; devolve o backup do estado anterior (None se nada havia).

    ``confirm`` recebe a pergunta e devolve True para seguir. Sem confirmação, nada muda.
    """
    target = folder or data_dir.root()
    archive_path = archive_path.expanduser().resolve()
    manifest = read_manifest(archive_path)
    question = (
        f"Restaurar o backup de {manifest.get('created_at', '?')} ({len(manifest.get('files') or [])} arquivo(s)) "
        f"em {target}? O que está lá hoje vira um backup em {backups_dir(target)} antes."
    )
    if not confirm(question):
        raise BackupError("Restauração cancelada: nada mudou.")
    data_dir.ensure_dir(target)
    staging = Path(tempfile.mkdtemp(prefix=".restaurando-", dir=target))
    try:
        with zipfile.ZipFile(archive_path) as archive:
            for member in archive.infolist():
                if member.filename == MANIFEST or member.is_dir():
                    continue
                destination = staging / PurePosixPath(member.filename)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, destination.open("wb") as copy:
                    shutil.copyfileobj(source, copy)
        _check_databases(staging)
        current = [path for path in target.iterdir() if path.name not in SKIP_NAMES and not path.name.startswith(WORK_PREFIXES)]
        before = None
        if current:
            before = create_backup(backups_dir(target) / f"{BEFORE_RESTORE_PREFIX}{_stamp(now)}.zip", folder=target, now=now)
        _swap(target, current, staging)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    logger.info("Backup %s restaurado em %s.", archive_path.name, target)
    return before


def _swap(target: Path, current: list[Path], staging: Path) -> None:
    """Tira o que está na pasta (tudo ou nada) e põe o conteúdo restaurado no lugar."""
    aside = Path(tempfile.mkdtemp(prefix=".substituido-", dir=target))
    moved: list[Path] = []
    try:
        for path in current:
            os.replace(path, aside / path.name)
            moved.append(path)
    except OSError as exc:
        for path in reversed(moved):
            os.replace(aside / path.name, path)
        aside.rmdir()
        raise BackupError(f"{path.name} está em uso. Feche o Jarvis (e a bandeja) e tente de novo: nada mudou.") from exc
    for path in staging.iterdir():
        os.replace(path, target / path.name)
    shutil.rmtree(aside, ignore_errors=True)


# ───────────────────────── backup diário ─────────────────────────


def rotate(folder: Path | None = None, keep: int = DEFAULT_KEEP) -> list[Path]:
    """Apaga os backups automáticos mais antigos, deixando os ``keep`` mais novos (os manuais ficam)."""
    autos = sorted(backups_dir(folder).glob(f"{AUTO_PREFIX}*.zip"))
    old = autos[:-keep] if keep > 0 else autos
    for path in old:
        try:
            path.unlink()
        except OSError:
            logger.warning("Não consegui apagar o backup antigo %s.", path.name)
    return old


def daily_backup(folder: Path | None = None, *, keep: int = DEFAULT_KEEP, now: dt.datetime | None = None) -> Path | None:
    """O backup automático de hoje, se ainda não houver; devolve o arquivo criado (None se já havia)."""
    source = folder or data_dir.root()
    moment = now or dt.datetime.now().astimezone()
    if any(backups_dir(source).glob(f"{AUTO_PREFIX}{moment:%Y%m%d}-*.zip")):
        return None
    if not source.is_dir():
        return None
    created = create_backup(backups_dir(source) / f"{AUTO_PREFIX}{_stamp(moment)}.zip", folder=source, now=moment)
    rotate(source, keep)
    return created


async def run_daily(enabled: Callable[[], tuple[bool, int]], *, interval: float = CHECK_EVERY_S) -> None:
    """Laço do servidor: confere uma vez por hora se o backup de hoje já foi feito."""
    while True:
        try:
            on, keep = enabled()
            if on:
                created = await asyncio.to_thread(daily_backup, keep=keep)
                if created is not None:
                    logger.info("Backup diário: %s.", created)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Backup diário falhou; tento de novo em uma hora.", exc_info=True)
        await asyncio.sleep(interval)


def ask_in_terminal(question: str) -> bool:
    try:
        answer = input(f"{question}\nDigite SIM para restaurar: ")
    except EOFError:
        return False
    return answer.strip().upper() == "SIM"
