"""configs/settings.yaml 로드."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@lru_cache
def load_settings(path: Path | None = None) -> dict:
    path = path or PROJECT_ROOT / "configs" / "settings.yaml"
    settings = yaml.safe_load(path.read_text(encoding="utf-8"))
    if host := os.getenv("OLLAMA_HOST"):
        settings["llm"]["host"] = host
    return settings
