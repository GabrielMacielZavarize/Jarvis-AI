"""Pasta dos dados pessoais do Jarvis, fora da pasta do código.

Memórias, diário, tarefas, lembretes, rotinas, gestos, o token do Google, o cadastro do rosto e o
resto do que o Jarvis aprende com você ficam aqui, e não ao lado do código: um ``git clean -fdx``
ou um clone novo não apaga mais nada.

Onde fica (a primeira regra que valer):

1. ``JARVIS_DATA_DIR`` (no ambiente ou no ``.env``);
2. Windows: ``%APPDATA%\\Jarvis``;
3. macOS: ``~/Library/Application Support/Jarvis``;
4. Linux e outros: ``$XDG_DATA_HOME/jarvis`` ou ``~/.local/share/jarvis``.

Migração: na primeira vez que um módulo pede um arquivo (``data_file``), se ele ainda existe na
pasta do projeto e não na pasta nova, é copiado, a cópia é conferida byte a byte e só então o
original vira ``<nome>.migrado``. Qualquer falha deixa tudo como estava e o módulo continua lendo o
arquivo da pasta do projeto, então nada se perde. Cada arquivo migrado fica registrado no log e em
``migracao.log``, na pasta de dados.

Configuração do projeto (``mcp.json``, ``google_credentials.json``) não é dado pessoal: ``config_file``
procura primeiro na pasta de dados e, se não achar, na pasta do projeto, sem mover nada.
"""

from __future__ import annotations

import datetime as dt
import filecmp
import logging
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Mapping

logger = logging.getLogger("jarvis-data")

ENV_VAR = "JARVIS_DATA_DIR"
APP_NAME = "Jarvis"
REPO_DIR = Path(__file__).resolve().parent
MIGRATED_SUFFIX = ".migrado"
MIGRATION_LOG = "migracao.log"

# Arquivos e pastas pessoais que moravam na pasta do projeto. O resto (jarvis.db, backups...) nasce na pasta nova.
PERSONAL_FILES = (
    "memoria.json",
    "memoria_vetores.json",
    "diario.json",
    "tarefas.json",
    "lembretes.json",
    "foco.json",
    "rede.json",
    "rede_aparelhos.json",
    "presenca_rosto.json",
    "google_token.json",
    "rotinas.json",
    "gestos.json",
    "gestos_calibracao.json",
    "voz.json",
    "persona.json",
    "telas.json",
    "layouts.json",
    "atalhos.json",
    "modelos.json",
    "aparelhos.json",
    "voz_dono.json",
    "avisos_celular.json",
    "segundo_plano.json",
    "semana.json",
    "saude.db",
    ".jarvis-tls",
)
# Lidos da pasta de dados se estiverem lá; senão, da pasta do projeto (nunca movidos).
PROJECT_CONFIG_FILES = ("mcp.json", "google_credentials.json")

# None desliga a migração (o conftest dos testes faz isso: nenhum teste mexe nos arquivos do projeto).
LEGACY_DIR: Path | None = REPO_DIR

_lock = threading.Lock()
_checked: set[tuple[str, str]] = set()


def default_dir(platform: str | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """A pasta padrão do sistema, sem olhar ``JARVIS_DATA_DIR``."""
    platform = platform or sys.platform
    env = os.environ if env is None else env
    home = home or Path.home()
    if platform.startswith("win"):
        base = env.get("APPDATA")
        return Path(base) / APP_NAME if base else home / "AppData" / "Roaming" / APP_NAME
    if platform == "darwin":
        return home / "Library" / "Application Support" / APP_NAME
    xdg = env.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else home / ".local" / "share") / APP_NAME.lower()


def _from_dotenv() -> str | None:
    env_file = REPO_DIR / ".env"
    if not env_file.is_file():
        return None
    try:
        from dotenv import dotenv_values

        return dotenv_values(env_file).get(ENV_VAR) or None
    except Exception:
        return None


def resolve_dir(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    chosen = (env.get(ENV_VAR) or "").strip() or (_from_dotenv() if env is os.environ else None)
    if chosen:
        return Path(os.path.expandvars(chosen)).expanduser().resolve()
    return default_dir(env=env)


def root() -> Path:
    """A pasta de dados (lida de novo a cada chamada: os testes trocam ``JARVIS_DATA_DIR``)."""
    return resolve_dir()


def ensure_dir(path: Path | None = None) -> Path:
    """Cria a pasta (só para o dono, fora do Windows) e a devolve."""
    folder = path or root()
    if not folder.is_dir():
        folder.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                folder.chmod(0o700)
            except OSError:
                pass
    return folder


def _same(source: Path, copy: Path) -> bool:
    if source.is_dir():
        comparison = filecmp.dircmp(source, copy)
        if comparison.left_only or comparison.right_only or comparison.funny_files:
            return False
        _, mismatch, errors = filecmp.cmpfiles(source, copy, comparison.common_files, shallow=False)
        return not mismatch and not errors and all(_same(source / name, copy / name) for name in comparison.common_dirs)
    return copy.is_file() and filecmp.cmp(source, copy, shallow=False)


def _note(folder: Path, line: str) -> None:
    try:
        with (folder / MIGRATION_LOG).open("a", encoding="utf-8") as log:
            log.write(f"{dt.datetime.now().astimezone().isoformat(timespec='seconds')} {line}\n")
    except OSError:
        pass


def migrate(name: str, *, legacy_dir: Path | None = None, folder: Path | None = None) -> Path | None:
    """Copia ``name`` da pasta do projeto para a pasta de dados, se ainda não estiver lá.

    Devolve onde o arquivo deve ser lido: a pasta de dados, ou a pasta do projeto quando a cópia
    falhou (None quando não havia nada a migrar). O original só é renomeado depois de a cópia
    ser conferida; se o renomear falhar, ele fica onde está, intacto.
    """
    legacy = legacy_dir or LEGACY_DIR
    target_dir = folder or root()
    if legacy is None:
        return None
    source = legacy / name
    target = target_dir / name
    if source.resolve() == target.resolve() or not source.exists() or target.exists():
        return None
    staging = target.with_name(f"{target.name}.migrando")
    try:
        ensure_dir(target_dir)
        if staging.is_dir():
            shutil.rmtree(staging)
        elif staging.exists():
            staging.unlink()
        if source.is_dir():
            shutil.copytree(source, staging)
        else:
            shutil.copy2(source, staging)
        if not _same(source, staging):
            raise OSError("a cópia não bate com o original")
        os.replace(staging, target)
    except OSError as exc:
        logger.warning("Não consegui copiar %s para %s (%s); ele continua sendo lido da pasta do projeto.", name, target_dir, exc)
        return source
    try:
        source.rename(source.with_name(source.name + MIGRATED_SUFFIX))
        kept = f"o original virou {name}{MIGRATED_SUFFIX}"
    except OSError:
        kept = "o original ficou onde estava"
    logger.info("%s migrado de %s para %s (%s).", name, legacy, target_dir, kept)
    _note(target_dir, f"{name}: copiado de {legacy}; {kept}.")
    return target


def data_file(name: str) -> Path:
    """Caminho de um arquivo pessoal na pasta de dados (migrando da pasta do projeto na primeira vez)."""
    folder = root()
    key = (str(folder), name)
    with _lock:
        if key not in _checked:
            try:
                # Quem grava JSON direto (voz, persona, rotinas...) conta com a pasta já criada.
                ensure_dir(folder)
            except OSError as exc:
                logger.warning("Não consegui criar a pasta de dados %s (%s).", folder, exc)
            where = migrate(name, folder=folder)
            if where is not None and where.parent != folder:
                # A cópia falhou: segue lendo da pasta do projeto e tenta de novo na próxima execução.
                return where
            _checked.add(key)
    return folder / name


def config_file(name: str) -> Path:
    """Configuração do projeto: a da pasta de dados, se existir; senão, a da pasta do projeto."""
    personal = root() / name
    if personal.exists():
        return personal
    project = REPO_DIR / name
    return project if project.exists() else personal


def migrate_all() -> list[str]:
    """Migra de uma vez tudo o que ainda está na pasta do projeto (o ``jarvis.py`` chama ao subir)."""
    moved = []
    for name in PERSONAL_FILES:
        before = (root() / name).exists()
        data_file(name)
        if not before and (root() / name).exists():
            moved.append(name)
    return moved


def leftovers(legacy_dir: Path | None = None) -> list[str]:
    """Arquivos pessoais que ainda estão só na pasta do projeto (para o doctor)."""
    legacy = legacy_dir or LEGACY_DIR or REPO_DIR
    folder = root()
    return [name for name in PERSONAL_FILES if (legacy / name).exists() and not (folder / name).exists()]
