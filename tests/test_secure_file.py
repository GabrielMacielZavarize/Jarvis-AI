"""Segredos e biometria protegidos (secure_file.py): DPAPI falso, cofre falso, arquivo 0600 e o formato antigo."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from jarvis.alerts import calendar_tools
from jarvis.vision import presence
from jarvis.core import secure_file
from partes import CALENDAR, in_all


class FakeDpapi:
    """win32crypt de mentira: "criptografa" invertendo os bytes e só abre o que ele mesmo gravou."""

    def __init__(self) -> None:
        self.protected: list[bytes] = []

    def CryptProtectData(self, data, description, entropy, reserved, prompt, flags):  # noqa: N802
        self.protected.append(bytes(data))
        return b"DPAPI:" + bytes(data)[::-1]

    def CryptUnprotectData(self, blob, entropy, reserved, prompt, flags):  # noqa: N802
        if not blob.startswith(b"DPAPI:"):
            raise OSError("chave de outra conta")
        return secure_file.DESCRIPTION, blob[len(b"DPAPI:") :][::-1]


class FakeVault:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}

    def set_password(self, service, user, value):
        self.items[(service, user)] = value

    def get_password(self, service, user):
        return self.items.get((service, user))

    def delete_password(self, service, user):
        self.items.pop((service, user), None)


@pytest.fixture()
def dpapi():
    fake = FakeDpapi()
    with patch("jarvis.core.secure_file._win32crypt", return_value=fake), patch("jarvis.core.secure_file._keyring", return_value=None):
        yield fake


@pytest.fixture()
def vault():
    fake = FakeVault()
    with patch("jarvis.core.secure_file._win32crypt", return_value=None), patch("jarvis.core.secure_file._keyring", return_value=fake):
        yield fake


@pytest.fixture()
def plain():
    with patch("jarvis.core.secure_file._win32crypt", return_value=None), patch("jarvis.core.secure_file._keyring", return_value=None):
        yield


TOKEN = {"token": "ya29.segredo", "refresh_token": "1//refresh", "client_id": "id", "client_secret": "s"}


def test_dpapi_is_only_picked_on_windows_with_pywin32():
    fake = FakeDpapi()
    with patch.dict(sys.modules, {"win32crypt": fake}), patch.object(secure_file.sys, "platform", "win32"):
        assert secure_file._win32crypt() is fake
        assert secure_file._keyring() is None
    with patch.dict(sys.modules, {"win32crypt": fake}), patch.object(secure_file.sys, "platform", "linux"):
        assert secure_file._win32crypt() is None


def test_with_dpapi_the_file_never_has_the_secret_in_clear(dpapi, tmp_path):
    path = tmp_path / "google_token.json"
    assert secure_file.write_json(path, TOKEN) == "dpapi"
    raw = path.read_bytes()
    assert raw.startswith(secure_file.DPAPI_MAGIC)
    assert b"ya29" not in raw and b"refresh" not in raw
    assert secure_file.read_json(path) == TOKEN
    assert secure_file.protection() == "dpapi"


def test_an_old_plain_file_is_read_and_rewritten_encrypted(dpapi, tmp_path):
    path = tmp_path / "google_token.json"
    path.write_text(json.dumps(TOKEN), encoding="utf-8")
    assert secure_file.read_json(path) == TOKEN
    assert path.read_bytes().startswith(secure_file.DPAPI_MAGIC)
    assert secure_file.read_json(path) == TOKEN
    assert len(dpapi.protected) == 1


def test_a_dpapi_file_from_another_account_or_system_does_not_open(dpapi, tmp_path):
    path = tmp_path / "google_token.json"
    path.write_bytes(secure_file.DPAPI_MAGIC + b"lixo de outra conta")
    with pytest.raises(secure_file.SecretError, match="conta do Windows"):
        secure_file.read_json(path)
    secure_file.write_json(path, TOKEN)
    with patch("jarvis.core.secure_file._win32crypt", return_value=None), pytest.raises(secure_file.SecretError, match="DPAPI"):
        secure_file.read_json(path)


def test_keyring_keeps_the_secret_out_of_the_file(vault, tmp_path):
    path = tmp_path / "presenca_rosto.json"
    assert secure_file.write_json(path, {"embeddings": [[0.1]]}) == "keyring"
    raw = path.read_bytes()
    assert raw.startswith(secure_file.KEYRING_MAGIC) and b"embeddings" not in raw
    assert secure_file.read_json(path) == {"embeddings": [[0.1]]}
    secure_file.delete(path)
    assert not path.exists() and vault.items == {}
    path.write_bytes(secure_file.KEYRING_MAGIC + b"sumiu@abc")
    with pytest.raises(secure_file.SecretError, match="não está mais"):
        secure_file.read_json(path)


def test_a_vault_that_refuses_falls_back_to_a_private_file(vault, tmp_path):
    vault.set_password = lambda *args: (_ for _ in ()).throw(RuntimeError("trancado"))
    path = tmp_path / "google_token.json"
    assert secure_file.write_json(path, TOKEN) == "arquivo 0600"
    assert secure_file.read_json(path) == TOKEN


def test_keyring_is_ignored_when_missing_or_without_a_real_backend():
    with patch.object(secure_file.sys, "platform", "linux"), patch.dict(sys.modules, {"keyring": None}):
        assert secure_file._keyring() is None


@pytest.mark.skipif(os.name == "nt", reason="permissões POSIX")
def test_without_protection_the_file_is_private(plain, tmp_path):
    path = tmp_path / "google_token.json"
    path.write_text(json.dumps(TOKEN), encoding="utf-8")
    os.chmod(path, 0o644)
    assert secure_file.read_json(path) == TOKEN
    assert path.stat().st_mode & 0o777 == 0o600
    assert secure_file.write_json(path, TOKEN) == "arquivo 0600"
    assert json.loads(path.read_text(encoding="utf-8")) == TOKEN
    assert path.stat().st_mode & 0o777 == 0o600
    assert not list(tmp_path.glob("*.tmp"))


class FakeCredentials:
    def __init__(self, info: dict) -> None:
        self.info = info
        self.valid = True

    @classmethod
    def from_authorized_user_info(cls, info, scopes):
        return cls(info)

    def to_json(self) -> str:
        return json.dumps(self.info)


def test_the_google_token_is_saved_encrypted_and_old_tokens_still_work(dpapi, tmp_path):
    token_file = tmp_path / "google_token.json"
    google_credentials = SimpleNamespace(Credentials=FakeCredentials)
    with in_all(CALENDAR, "TOKEN_FILE", token_file), patch.dict(sys.modules, {"google.oauth2.credentials": google_credentials}):
        token_file.write_text(json.dumps(TOKEN), encoding="utf-8")
        assert calendar_tools._load_credentials().info == TOKEN
        assert token_file.read_bytes().startswith(secure_file.DPAPI_MAGIC)
        calendar_tools._save_token(FakeCredentials({**TOKEN, "token": "novo"}))
        assert b"novo" not in token_file.read_bytes()
        assert calendar_tools._load_credentials().info["token"] == "novo"
        token_file.write_bytes(secure_file.DPAPI_MAGIC + b"de outra conta")
        with pytest.raises(calendar_tools.CalendarNotConnected, match="inválido"):
            calendar_tools._load_credentials()
        assert calendar_tools.logout() == 0
        assert not token_file.exists()


def test_the_face_profile_is_saved_encrypted_and_old_profiles_still_load(dpapi, tmp_path):
    path = tmp_path / "presenca_rosto.json"
    rng = np.random.default_rng(7)
    base = rng.normal(size=128)
    profile = presence.OwnerProfile.from_samples([base + rng.normal(scale=0.05, size=128) for _ in range(8)])
    profile.save(path)
    assert path.read_bytes().startswith(secure_file.DPAPI_MAGIC)
    assert b"embeddings" not in path.read_bytes()
    loaded = presence.OwnerProfile.load(path)
    assert loaded is not None and np.allclose(loaded.embeddings, profile.embeddings, atol=1e-4)

    old = {"version": 2, "model": "sface-2021dec", "threshold": 0.4, "embeddings": profile.embeddings.round(5).tolist()}
    path.write_text(json.dumps(old), encoding="utf-8")
    assert presence.OwnerProfile.load(path) is not None
    assert path.read_bytes().startswith(secure_file.DPAPI_MAGIC)

    path.write_bytes(secure_file.DPAPI_MAGIC + b"de outra conta")
    assert presence.OwnerProfile.load(path) is None
    assert path.exists()


def test_nothing_secret_is_left_in_temporary_files(dpapi, tmp_path):
    path = tmp_path / "google_token.json"
    secure_file.write_json(path, TOKEN)
    assert sorted(item.name for item in tmp_path.iterdir()) == ["google_token.json"]
    assert Path(path).stat().st_size > len(secure_file.DPAPI_MAGIC)
