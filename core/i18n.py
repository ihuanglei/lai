"""Lightweight stdlib-only i18n helper shared across core/ and all UI frontends.

Default locale is ``zh``. Override via the ``LAI_LANG`` environment variable
(``en`` or ``zh``) or switch dynamically at runtime via :func:`set_lang`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_LANG = "zh"
SUPPORTED_LANGS = ("en", "zh")
LOCALES_DIR = Path(__file__).resolve().parents[1] / "locales"

_CATALOGS: dict[str, dict[str, str]] = {}


def normalize_lang(raw: str | None) -> str:
    """Normalize a locale string (e.g. 'zh-CN', 'en_US') to a supported code."""
    if not raw:
        return DEFAULT_LANG
    code = raw.strip().lower().split(".")[0].replace("_", "-")
    if code.startswith("zh"):
        return "zh"
    if code.startswith("en"):
        return "en"
    return DEFAULT_LANG


_CURRENT_LANG: str = normalize_lang(os.getenv("LAI_LANG"))


def _load_catalog(lang: str) -> dict[str, str]:
    if lang in _CATALOGS:
        return _CATALOGS[lang]
    path = LOCALES_DIR / f"{lang}.json"
    if not path.is_file():
        _CATALOGS[lang] = {}
        return _CATALOGS[lang]
    data = json.loads(path.read_text(encoding="utf-8"))
    _CATALOGS[lang] = {str(k): str(v) for k, v in data.items()}
    return _CATALOGS[lang]


def get_lang() -> str:
    """Return the currently active UI locale code ('en' or 'zh')."""
    return _CURRENT_LANG


def set_lang(lang: str) -> str:
    """Switch the active UI locale at runtime. Raises ValueError if unsupported."""
    global _CURRENT_LANG
    cleaned = lang.strip().lower().split(".")[0].replace("_", "-")
    if cleaned.startswith("zh"):
        resolved = "zh"
    elif cleaned.startswith("en"):
        resolved = "en"
    else:
        raise ValueError(f"Unsupported language: {lang!r}. Supported: {', '.join(SUPPORTED_LANGS)}")
    _CURRENT_LANG = resolved
    return _CURRENT_LANG


def t(key: str, **kwargs: Any) -> str:
    """Look up a localized UI string by key, falling back to English then the key itself."""
    catalog = _load_catalog(_CURRENT_LANG)
    template = catalog.get(key)
    if template is None and _CURRENT_LANG != DEFAULT_LANG:
        template = _load_catalog(DEFAULT_LANG).get(key)
    if template is None:
        template = key
    if kwargs:
        try:
            return template.format(**kwargs)
        except (KeyError, ValueError):
            return template
    return template
