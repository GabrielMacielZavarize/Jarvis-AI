"""Raiz do repositório: ``.env``, ``web/dist``, ``logs/``, ``.cache/`` e os arquivos antigos a migrar."""

from __future__ import annotations

from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
