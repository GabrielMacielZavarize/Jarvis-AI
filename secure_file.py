"""Arquivos com segredo ou biometria (token do Google, cadastro do rosto) gravados protegidos.

- Windows: criptografados com o DPAPI (``CryptProtectData``, do pywin32), presos à sua conta do
  Windows. Outra conta ou outro PC não abre; o arquivo começa com ``JARVIS-DPAPI1``.
- Fora do Windows: se o pacote ``keyring`` já estiver instalado e tiver um cofre de verdade (Chaveiro
  do macOS, Secret Service/KWallet no Linux), o conteúdo vai para o cofre e o arquivo guarda só a
  referência (``JARVIS-KEYRING1``). Sem ele, o arquivo fica em texto, com permissão 0600 (só o dono lê).

A leitura entende os três formatos e também o antigo, em texto puro: um arquivo antigo é lido
normalmente e regravado protegido (``read_json`` com ``upgrade=True``, o padrão).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("jarvis-secure")

DPAPI_MAGIC = b"JARVIS-DPAPI1\n"
KEYRING_MAGIC = b"JARVIS-KEYRING1\n"
KEYRING_SERVICE = "Jarvis"
DESCRIPTION = "Jarvis"


class SecretError(RuntimeError):
    """O arquivo protegido não abre aqui (outra conta do Windows, cofre trancado ou apagado...)."""


def _win32crypt() -> Any | None:
    if sys.platform != "win32":
        return None
    try:
        import win32crypt  # type: ignore[import-not-found]
    except ImportError:
        logger.warning("pywin32 não está instalado: os segredos ficam só com a permissão do arquivo.")
        return None
    return win32crypt


def _keyring() -> Any | None:
    """O keyring, só se já estiver instalado e com um cofre que funcione (nunca obrigatório)."""
    if sys.platform == "win32":
        return None
    try:
        import keyring  # type: ignore[import-not-found]
        from keyring.backends import fail
    except Exception:
        return None
    try:
        backend = keyring.get_keyring()
        if isinstance(backend, fail.Keyring) or getattr(backend, "priority", 0) < 1:
            return None
    except Exception:
        return None
    return keyring


def protection() -> str:
    """Como os segredos são guardados neste computador ("dpapi", "keyring" ou "arquivo 0600")."""
    if _win32crypt() is not None:
        return "dpapi"
    if _keyring() is not None:
        return "keyring"
    return "arquivo 0600"


def _keyring_user(path: Path) -> str:
    # Uma entrada por arquivo e por pasta de dados (dá para ter mais de uma pasta no mesmo usuário).
    folder = hashlib.sha256(str(path.resolve().parent).encode("utf-8")).hexdigest()[:10]
    return f"{path.name}@{folder}"


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    if os.name != "nt":
        os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def write_bytes(path: Path, data: bytes) -> str:
    """Grava ``data`` protegido; devolve como ("dpapi", "keyring" ou "arquivo 0600")."""
    crypt = _win32crypt()
    if crypt is not None:
        blob = crypt.CryptProtectData(data, DESCRIPTION, None, None, None, 0)
        _write_private(path, DPAPI_MAGIC + bytes(blob))
        return "dpapi"
    vault = _keyring()
    if vault is not None:
        user = _keyring_user(path)
        try:
            vault.set_password(KEYRING_SERVICE, user, data.decode("utf-8"))
        except Exception as exc:
            logger.warning("O cofre do sistema recusou %s (%s); fica no arquivo com permissão 0600.", path.name, type(exc).__name__)
        else:
            _write_private(path, KEYRING_MAGIC + user.encode("utf-8"))
            return "keyring"
    _write_private(path, data)
    return "arquivo 0600"


def read_bytes(path: Path) -> tuple[bytes, bool]:
    """(conteúdo, estava_em_texto_puro). FileNotFoundError se não existe; SecretError se não abre aqui."""
    raw = path.read_bytes()
    if raw.startswith(DPAPI_MAGIC):
        crypt = _win32crypt()
        if crypt is None:
            raise SecretError(f"{path.name} foi criptografado no Windows (DPAPI) e só abre na mesma conta do Windows.")
        try:
            _, data = crypt.CryptUnprotectData(raw[len(DPAPI_MAGIC) :], None, None, None, 0)
        except Exception as exc:
            raise SecretError(f"{path.name} não abre nesta conta do Windows ({exc}).") from exc
        return bytes(data), False
    if raw.startswith(KEYRING_MAGIC):
        vault = _keyring()
        user = raw[len(KEYRING_MAGIC) :].decode("utf-8", "replace").strip()
        if vault is None:
            raise SecretError(f"{path.name} está no cofre do sistema (keyring), que não está disponível agora.")
        try:
            value = vault.get_password(KEYRING_SERVICE, user)
        except Exception as exc:
            raise SecretError(f"O cofre do sistema não abriu {path.name} ({type(exc).__name__}).") from exc
        if value is None:
            raise SecretError(f"{path.name} não está mais no cofre do sistema.")
        return value.encode("utf-8"), False
    return raw, True


def read_json(path: Path, *, upgrade: bool = True) -> Any:
    """O JSON guardado em ``path``; um arquivo antigo em texto puro é regravado protegido."""
    data, plain = read_bytes(path)
    value = json.loads(data.decode("utf-8"))
    if plain and upgrade:
        try:
            how = write_bytes(path, data)
        except Exception as exc:
            logger.warning("Não consegui proteger %s (%s); ele segue como estava.", path.name, type(exc).__name__)
        else:
            if how != "arquivo 0600":
                logger.info("%s regravado protegido (%s).", path.name, how)
    return value


def write_json(path: Path, value: Any) -> str:
    return write_bytes(path, json.dumps(value, ensure_ascii=False).encode("utf-8"))


def delete(path: Path) -> None:
    """Apaga o arquivo e, se ele apontava para o cofre do sistema, a entrada do cofre."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return
    if raw.startswith(KEYRING_MAGIC):
        vault = _keyring()
        if vault is not None:
            try:
                vault.delete_password(KEYRING_SERVICE, raw[len(KEYRING_MAGIC) :].decode("utf-8", "replace").strip())
            except Exception:
                pass
    path.unlink(missing_ok=True)
