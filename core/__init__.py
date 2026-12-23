"""Core package for LAI: exposes the single-source-of-truth `__version__`."""

from __future__ import annotations

from pathlib import Path

_VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"


def get_version() -> str:
    """Read the semantic version string from the repository root `VERSION` file."""
    try:
        ver = _VERSION_FILE.read_text(encoding="utf-8").strip()
        if ver:
            return ver
    except OSError:
        pass
    return "0.0.0"


__version__ = get_version()
