"""Nenhum teste grava no saude.db real nem manda eventos de saúde ao servidor do PC, nenhum
depende da persona que o dono escolheu no HUD (persona.json) e nenhum lê ou escreve as tarefas e
o histórico de rede, a sessão de foco (foco.json), os lembretes (lembretes.json) nem os aparelhos da
rede (rede_aparelhos.json) de verdade.

A pasta de dados (``JARVIS_DATA_DIR``) aponta para uma pasta temporária antes de qualquer módulo do
Jarvis ser importado, e a migração da pasta do projeto fica desligada: nenhum teste grava na pasta real
do usuário nem renomeia os arquivos de quem roda os testes na própria máquina."""

from __future__ import annotations

import os
import tempfile

_SESSION_DATA = tempfile.mkdtemp(prefix="jarvis-dados-testes-")
os.environ["JARVIS_DATA_DIR"] = _SESSION_DATA

from jarvis.core import data_dir  # noqa: E402

data_dir.LEGACY_DIR = None

import pytest  # noqa: E402

from jarvis.alerts import background_jobs  # noqa: E402
from jarvis.memory import diary  # noqa: E402
from jarvis.day import focus  # noqa: E402
from jarvis.core import health  # noqa: E402
from jarvis.memory import memory  # noqa: E402
from jarvis.memory import memory_store
from jarvis.day import netcheck  # noqa: E402
from jarvis.osint import netwatch  # noqa: E402
from jarvis.core import personas  # noqa: E402
from jarvis.alerts import reminders  # noqa: E402
from jarvis.alerts import push  # noqa: E402
from jarvis.day import quotes  # noqa: E402
from jarvis.day import tasks  # noqa: E402
from jarvis.day import weekly  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    """Quem resolve a pasta na hora (backup, doctor, banco) cai numa pasta só deste teste."""
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path / "dados"))
    monkeypatch.setattr(data_dir, "LEGACY_DIR", None)
    monkeypatch.setattr(memory_store, "MEMORY_FILE", tmp_path / "memoria.json")
    monkeypatch.setattr(memory, "VECTORS_FILE", tmp_path / "memoria_vetores.json")
    monkeypatch.setattr(memory_store, "VECTORS_FILE", tmp_path / "memoria_vetores.json")
    monkeypatch.setattr(diary, "DIARY_FILE", tmp_path / "diario.json")


@pytest.fixture(autouse=True)
def _isolated_health(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "DB_FILE", tmp_path / "saude.db")
    monkeypatch.setattr(health, "_post", lambda url, body: None)


@pytest.fixture(autouse=True)
def _isolated_persona(tmp_path, monkeypatch):
    # Com "stealth" salvo no persona.json de verdade, os testes de voz esperavam a voz errada.
    monkeypatch.setattr(personas, "PERSONA_FILE", tmp_path / "persona.json")


@pytest.fixture(autouse=True)
def _isolated_day(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "TASKS_FILE", tmp_path / "tarefas.json")
    monkeypatch.setattr(netcheck, "HISTORY_FILE", tmp_path / "rede.json")
    monkeypatch.setattr(focus, "FOCUS_FILE", tmp_path / "foco.json")
    # A fila dos avisos segurados no foco mora no lembretes.json: um teste não pode deixar avisos para o seguinte.
    monkeypatch.setattr(reminders, "REMINDERS_FILE", tmp_path / "lembretes.json")
    monkeypatch.setattr(netwatch, "DEVICES_FILE", tmp_path / "rede_aparelhos.json")
    monkeypatch.setattr(netcheck, "_last_run", 0.0)
    # As cotações ficam um minuto em memória: um teste não pode herdar a do anterior.
    quotes._cache.clear()


@pytest.fixture(autouse=True)
def _isolated_later(tmp_path, monkeypatch):
    # CEL-48, SEG-49 e SEM-50: o tópico do ntfy, as tarefas em segundo plano e as anotações da semana.
    monkeypatch.setattr(push, "PUSH_FILE", tmp_path / "avisos_celular.json")
    monkeypatch.setattr(background_jobs, "JOBS_FILE", tmp_path / "segundo_plano.json")
    monkeypatch.setattr(weekly, "WEEKLY_FILE", tmp_path / "semana.json")
