"""Lightweight stdlib-only i18n helper shared across core/ and all UI frontends.

Default locale is ``zh``. Override via the ``LAI_LANG`` environment variable
(``en`` or ``zh``) or switch dynamically at runtime via :func:`set_lang`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from core.workspace import get_workspace_dir

DEFAULT_LANG = "zh"
SUPPORTED_LANGS = ("en", "zh")
LOCALES_DIR = Path(__file__).resolve().parents[1] / "locales"

_CATALOGS: dict[str, dict[str, str]] = {}


def _settings_path() -> Path:
    return get_workspace_dir() / "settings.json"


def _load_saved_lang() -> str:
    path = _settings_path()
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("lang") or "").strip()
    except Exception:
        pass
    return ""


def _save_lang(lang: str) -> None:
    try:
        path = _settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                pass
        data["lang"] = lang
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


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


_CURRENT_LANG: str = normalize_lang(os.getenv("LAI_LANG") or _load_saved_lang())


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


def set_lang(lang: str, *, persist: bool = False) -> str:
    """Switch the active UI locale at runtime (optionally persisting to `.lai/settings.json`)."""
    global _CURRENT_LANG
    cleaned = lang.strip().lower().split(".")[0].replace("_", "-")
    if cleaned.startswith("zh"):
        resolved = "zh"
    elif cleaned.startswith("en"):
        resolved = "en"
    else:
        raise ValueError(f"Unsupported language: {lang!r}. Supported: {', '.join(SUPPORTED_LANGS)}")
    _CURRENT_LANG = resolved
    if persist:
        _save_lang(resolved)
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
