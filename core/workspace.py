"""Core workspace directory resolution (`.lai/`) and cross-platform local file actions."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_SUBDIR = ".lai"


def ensure_workspace_root(base_dir: Path) -> Path:
    """Enforce scoping a configured root directory into its top-level `.lai` subdirectory."""
    resolved = base_dir.resolve()
    target = resolved if resolved.name == WORKSPACE_SUBDIR else (resolved / WORKSPACE_SUBDIR)
    target.mkdir(parents=True, exist_ok=True)
    return target.resolve()


def get_allowed_roots() -> list[Path]:
    """Return all configured `.lai/` workspace roots from `LAI_FILES_ROOT` (defaults to `./.lai`)."""
    raw = os.getenv("LAI_FILES_ROOT", "").strip()
    if not raw:
        return [ensure_workspace_root(PROJECT_ROOT)]

    roots: list[Path] = []
    for part in raw.split(os.pathsep):
        part = part.strip()
        if not part:
            continue
        p = Path(part).expanduser()
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        lai_dir = ensure_workspace_root(p)
        if lai_dir not in roots:
            roots.append(lai_dir)
    return roots


def get_workspace_dir() -> Path:
    """Return the primary `.lai/` workspace directory."""
    return get_allowed_roots()[0]


def get_global_dir() -> Path:
    """Return the user-level global `~/.lai/` directory for personal assets (TODOs, schedules).

    Respects `LAI_GLOBAL_DIR` override; when `LAI_FILES_ROOT` is explicitly set (e.g. in
    isolated tests), scopes under `get_workspace_dir()` so tests never touch the real home dir.
    """
    override = os.getenv("LAI_GLOBAL_DIR", "").strip()
    if override:
        return ensure_workspace_root(Path(override).expanduser())
    if os.getenv("LAI_FILES_ROOT", "").strip():
        return get_workspace_dir()
    return ensure_workspace_root(Path.home())


def open_local_file(path: Path) -> None:
    """Open a local file using the OS default application."""
    if sys.platform == "darwin":
        subprocess.run(["open", str(path)], check=False)
    elif os.name == "nt" and hasattr(os, "startfile"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform.startswith("linux") and shutil.which("xdg-open"):
        subprocess.run(["xdg-open", str(path)], check=False)


def reveal_local_file(path: Path) -> None:
    """Reveal a local file in the OS file manager (Finder / Explorer / xdg-open)."""
    if sys.platform == "darwin":
        subprocess.run(["open", "-R", str(path)], check=False)
    elif os.name == "nt":
        subprocess.run(["explorer", f"/select,{path}"], check=False)
    elif sys.platform.startswith("linux") and shutil.which("xdg-open"):
        subprocess.run(["xdg-open", str(path.parent)], check=False)


def copy_to_downloads(path: Path, downloads_dir: Path | None = None) -> Path:
    """Copy a file to ~/Downloads without silently overwriting existing files."""
    downloads = downloads_dir if downloads_dir is not None else (Path.home() / "Downloads")
    downloads.mkdir(parents=True, exist_ok=True)
    dest = downloads / path.name
    if dest.exists():
        stem = path.stem
        suffix = path.suffix
        idx = 1
        while True:
            candidate = downloads / f"{stem} ({idx}){suffix}"
            if not candidate.exists():
                dest = candidate
                break
            idx += 1
    shutil.copy2(path, dest)
    return dest
