"""Unified thread-safe and process-safe local `.secrets.json` store (`chmod 600`).

All sensitive credentials (model API keys, chat connector credentials, database
connections) share a single atomic read/write implementation with file locking.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, TypeVar

from core.fs import atomic_write_json, file_lock
from core.workspace import PROJECT_ROOT

SECRETS_FILE = PROJECT_ROOT / ".secrets.json"
_THREAD_LOCK = threading.Lock()

T = TypeVar("T")


def get_secrets_path(override: Path | None = None) -> Path:
    """Resolve the active `.secrets.json` path (`LAI_SECRETS_FILE` env takes precedence unless overridden)."""
    if override is not None:
        return override.expanduser()
    env_override = os.getenv("LAI_SECRETS_FILE", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return SECRETS_FILE


@contextlib.contextmanager
def _secrets_lock(path: Path) -> Generator[None, None, None]:
    """Serialize secret file mutations across threads and local processes."""
    with file_lock(path.with_suffix(".lock"), thread_lock=_THREAD_LOCK):
        yield


def _read_unlocked(path: Path, *, strict: bool = False) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
        if not raw.strip():
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            if strict:
                raise RuntimeError(f"Invalid secrets file format (expected JSON object): {path}")
            return {}
        return data
    except Exception as exc:
        if strict:
            raise RuntimeError(f"Failed to read secrets file {path}: {exc}") from exc
        return {}


def _write_unlocked(path: Path, data: dict[str, Any]) -> Path:
    return atomic_write_json(path, data, mode=0o600)


def read_secrets(*, path: Path | None = None) -> dict[str, Any]:
    """Read and parse `.secrets.json` safely."""
    target = get_secrets_path(path)
    return _read_unlocked(target, strict=False)


def update_secrets(
    mutator: Callable[[dict[str, Any]], T],
    *,
    path: Path | None = None,
) -> tuple[T, Path]:
    """Atomically read, mutate, and persist `.secrets.json` under an exclusive lock."""
    target = get_secrets_path(path)
    with _secrets_lock(target):
        data = _read_unlocked(target, strict=True)
        result = mutator(data)
        _write_unlocked(target, data)
    return result, target


_RESERVED_SECRET_KEYS = frozenset({"models", "mcp"})
_DB_SECRET_TYPES = frozenset({"sqlite", "sqlite3", "mysql", "postgres", "postgresql"})


def is_user_credential(alias: str, item: Any) -> bool:
    """Return True if `(alias, item)` represents a user-managed connection credential (not models/connectors)."""
    if alias in _RESERVED_SECRET_KEYS or not isinstance(item, dict):
        return False
    ctype = str(item.get("type", "")).strip().lower()
    if ctype.startswith("connector:"):
        return False
    return bool(item.get("url") or ctype)


def get_secret_url(alias: str, *, path: Path | None = None) -> str | None:
    """Return the raw connection URL stored under `alias`, or None if absent."""
    item = read_secrets(path=path).get(alias.strip())
    if not isinstance(item, dict):
        return None
    return str(item.get("url", "")).strip() or None


def list_db_aliases(*, path: Path | None = None) -> list[str]:
    """Return sorted database credential aliases stored in `.secrets.json`."""
    data = read_secrets(path=path)
    return sorted(
        k
        for k, v in data.items()
        if is_user_credential(k, v)
        and str(v.get("type", "")).strip().lower() in _DB_SECRET_TYPES
    )
