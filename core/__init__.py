"""Core package for LAI: resolves `__version__` from Git tags with `VERSION` fallback."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DESCRIBE_RE = re.compile(r"^v?(.+?)-(\d+)-g[0-9a-f]+$")


def _git_describe_version(repo_dir: Path, ref: str = "HEAD") -> str:
    """Resolve version from Git `v*` tags (e.g. `0.1.0` or `0.1.0+3`)."""
    if not (repo_dir / ".git").exists():
        return ""
    try:
        proc = subprocess.run(
            ["git", "describe", "--tags", "--long", "--match", "v*", ref],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        return ""
    if proc.returncode != 0:
        return ""
    raw = proc.stdout.strip()
    m = _DESCRIBE_RE.match(raw)
    if not m:
        return raw.lstrip("v")
    tag, distance = m.group(1), m.group(2)
    return tag if distance == "0" else f"{tag}+{distance}"


def get_version(repo_dir: Path | None = None, ref: str = "HEAD") -> str:
    """Return the version string from Git tags, falling back to the `VERSION` file."""
    target_dir = repo_dir if repo_dir is not None else _REPO_ROOT
    git_ver = _git_describe_version(target_dir, ref=ref)
    if git_ver:
        return git_ver

    if ref != "HEAD" and (target_dir / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "show", f"{ref}:VERSION"],
                cwd=str(target_dir),
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except Exception:
            pass

    try:
        ver = (target_dir / "VERSION").read_text(encoding="utf-8").strip()
        if ver:
            return ver
    except OSError:
        pass
    return "0.0.0"


__version__ = get_version()
