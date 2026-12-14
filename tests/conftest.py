"""Nenhum teste grava no saude.db real nem manda eventos de saúde ao servidor do PC, nenhum
depende da persona que o dono escolheu no HUD (persona.json) e nenhum lê ou escreve as tarefas e
o histórico de rede, a sessão de foco (foco.json), os lembretes (lembretes.json) nem os aparelhos da
rede (rede_aparelhos.json) de verdade."""

from __future__ import annotations

import pytest

import background_jobs
import focus
import health
import netcheck
import netwatch
import personas
import proactive
import push
import quotes
import tasks
import weekly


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
    monkeypatch.setattr(proactive, "REMINDERS_FILE", tmp_path / "lembretes.json")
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
