"""Externalized LLM prompt and meta-tool template loader (`locales/prompts.json`)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from core.workspace import PROJECT_ROOT

PROMPTS_FILE = PROJECT_ROOT / "locales" / "prompts.json"


@lru_cache(maxsize=1)
def load_prompts(path: Path = PROMPTS_FILE) -> dict[str, str]:
    """Load and cache prompt templates from `locales/prompts.json`."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise RuntimeError(f"Invalid prompts file format: {path}")
    return {str(k): str(v) for k, v in raw.items()}


def prompt(key: str, **kwargs: Any) -> str:
    """Resolve and format a prompt template by key."""
    template = load_prompts()[key]
    return template.format(**kwargs) if kwargs else template
