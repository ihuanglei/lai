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
    with _THREAD_LOCK:
        if os.name == "nt":
            yield
            return
        import fcntl

        lock_path = path.with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_unlocked(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if os.name == "nt":
        tmp.write_text(serialized, encoding="utf-8")
    else:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
        finally:
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
    os.replace(tmp, path)
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


def read_secrets(*, path: Path | None = None) -> dict[str, Any]:
    """Read and parse `.secrets.json` safely."""
    target = get_secrets_path(path)
    return _read_unlocked(target)


def update_secrets(
    mutator: Callable[[dict[str, Any]], T],
    *,
    path: Path | None = None,
) -> tuple[T, Path]:
    """Atomically read, mutate, and persist `.secrets.json` under an exclusive lock."""
    target = get_secrets_path(path)
    with _secrets_lock(target):
        data = _read_unlocked(target)
        result = mutator(data)
        _write_unlocked(target, data)
    return result, target


_RESERVED_SECRET_KEYS = frozenset({"models"})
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
