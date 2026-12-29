"""Cross-platform file locking and atomic file persistence helpers (stdlib-only)."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

_REGISTRY_LOCK = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


def _get_thread_lock(lock_path: Path) -> threading.Lock:
    key = str(lock_path.resolve())
    with _REGISTRY_LOCK:
        lk = _PATH_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _PATH_LOCKS[key] = lk
        return lk


@contextlib.contextmanager
def file_lock(
    lock_path: Path,
    *,
    thread_lock: threading.Lock | None = None,
) -> Generator[None, None, None]:
    """Acquire an exclusive in-process and cross-process lock on `lock_path`."""
    tlock = thread_lock if thread_lock is not None else _get_thread_lock(lock_path)
    with tlock:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import msvcrt

            with open(lock_path, "a+b") as fh:
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.02)
                try:
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() == 0:
                        fh.write(b"\0")
                        fh.flush()
                    yield
                finally:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            return

        import fcntl

        with open(lock_path, "a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def atomic_write_text(
    path: Path,
    content: str,
    *,
    mode: int | None = None,
) -> Path:
    """Atomically write UTF-8 text to `path` via a unique temp file and `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    fd_owned = True
    try:
        if os.name != "nt" and mode is not None:
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        fd_owned = False
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if os.name != "nt" and mode is not None:
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        if os.name == "nt":
            for attempt in range(10):
                try:
                    os.replace(tmp_path, path)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.02)
        else:
            os.replace(tmp_path, path)
        if os.name != "nt" and mode is not None:
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def atomic_write_json(
    path: Path,
    data: Any,
    *,
    mode: int | None = None,
) -> Path:
    """Atomically write pretty-printed UTF-8 JSON to `path`."""
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return atomic_write_text(path, serialized, mode=mode)
