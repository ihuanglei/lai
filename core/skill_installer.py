"""External Skill installer supporting local directories, `.zip` archives, and Git/GitHub URLs.

Installed skills are placed exclusively under `.lai/skills/<name>/` so built-in
repository skills are never overwritten or polluted.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.fs import atomic_write_json
from core.skills import _parse_frontmatter
from core.workspace import get_workspace_dir

_SAFE_SKILL_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
_GITHUB_TREE_RE = re.compile(
    r"^https?://github\.com/([^/\s]+)/([^/\s]+)/tree/([^/\s]+)(?:/(.*))?$",
    re.IGNORECASE,
)
_GIT_URL_RE = re.compile(r"^(?:https?://|ssh://|git@)", re.IGNORECASE)
_MAX_ZIP_BYTES = 50 * 1024 * 1024
_MAX_ZIP_FILES = 1000
_IGNORED_NAMES = frozenset({".git", "__pycache__", ".DS_Store", "node_modules"})
SOURCE_META_FILENAME = ".lai_source.json"


def get_installed_skills_dir() -> Path:
    """Return `.lai/skills/`, creating it if needed."""
    d = get_workspace_dir() / "skills"
    d.mkdir(parents=True, exist_ok=True)
    return d


def is_installed_skill_path(skill_path: Path) -> bool:
    """Return True if `skill_path` resides under `.lai/skills/`."""
    try:
        return skill_path.resolve().is_relative_to(get_installed_skills_dir().resolve())
    except OSError:
        return False


def list_installed_skills() -> list[str]:
    """Return sorted names of user-installed skills under `.lai/skills/`."""
    root = get_installed_skills_dir()
    if not root.is_dir():
        return []
    names: list[str] = []
    for child in sorted(root.iterdir()):
        if child.is_dir() and not child.name.startswith((".", "_")) and (child / "SKILL.md").is_file():
            names.append(child.name)
    return names


def parse_git_source(source: str) -> tuple[str, str, str] | None:
    """Parse a Git or GitHub URL into `(clone_url, branch, subpath)`, or None if not a Git URL."""
    raw = source.strip()
    m = _GITHUB_TREE_RE.match(raw)
    if m:
        owner, repo, branch, subpath = m.group(1), m.group(2), m.group(3), (m.group(4) or "").strip("/")
        repo_clean = repo[:-4] if repo.endswith(".git") else repo
        return f"https://github.com/{owner}/{repo_clean}.git", branch, subpath
    if _GIT_URL_RE.match(raw):
        cleaned = raw.rstrip("/")
        return cleaned, "", ""
    return None


@dataclass
class PreparedSkill:
    """Staged external skill ready for user confirmation and final installation."""

    name: str
    title: str
    description: str
    source: str
    source_kind: str
    staged_dir: Path
    temp_root: Path | None
    entry: str = ""
    has_scripts_dir: bool = False
    dep_manifests: list[str] = field(default_factory=list)
    already_installed: bool = False

    def cleanup(self) -> None:
        if self.temp_root is not None:
            shutil.rmtree(self.temp_root, ignore_errors=True)
            self.temp_root = None


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """Extract a `.zip` archive into `dest_dir` while blocking Zip Slip, symlinks, and zip bombs."""
    dest_root = dest_dir.resolve()
    total_bytes = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > _MAX_ZIP_FILES:
            raise ValueError(f"Archive contains too many files ({len(infos)} > {_MAX_ZIP_FILES}).")
        for info in infos:
            # Reject symlinks stored in Unix zip attributes (0o120000)
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError(f"Archive contains disallowed symlink entry: {info.filename}")
            member_path = Path(info.filename)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"Archive contains unsafe path: {info.filename}")
            target = (dest_root / member_path).resolve()
            if not target.is_relative_to(dest_root):
                raise ValueError(f"Archive entry escapes target directory: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total_bytes += max(0, info.file_size)
            if total_bytes > _MAX_ZIP_BYTES:
                raise ValueError("Archive exceeds the 50 MB safety extraction limit.")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


def _locate_skill_root(root: Path) -> Path:
    """Locate the directory containing `SKILL.md` inside `root` (supports single-wrapper archives)."""
    if (root / "SKILL.md").is_file():
        return root
    candidates: list[Path] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith(".") or child.name == "__MACOSX":
            continue
        if (child / "SKILL.md").is_file():
            candidates.append(child)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        names = ", ".join(c.name for c in candidates[:6])
        raise ValueError(
            f"Multiple skills found ({names}). Pass a specific skill directory or GitHub /tree/... subpath."
        )
    raise ValueError(f"No SKILL.md found in `{root}`.")


def _validate_no_symlink_escape(skill_dir: Path) -> None:
    """Ensure no file or symlink inside `skill_dir` escapes outside `skill_dir`."""
    root = skill_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_NAMES]
        cur = Path(dirpath)
        for name in [*dirnames, *filenames]:
            p = cur / name
            if p.is_symlink():
                resolved = p.resolve()
                if not resolved.is_relative_to(root):
                    raise ValueError(f"Disallowed symlink escaping skill directory: {p.name}")


def _sanitize_skill_name(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(raw or "").strip()).strip("-_").lower()
    if not cleaned or not _SAFE_SKILL_NAME_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid skill name: `{raw}`.")
    return cleaned


def _inspect_staged_dir(
    skill_dir: Path,
    *,
    source: str,
    source_kind: str,
    temp_root: Path | None,
) -> PreparedSkill:
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        raise ValueError(f"Missing SKILL.md in `{skill_dir}`.")
    _validate_no_symlink_escape(skill_dir)

    meta, _ = _parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
    raw_name = str(meta.get("name") or skill_dir.name).strip()
    skill_name = _sanitize_skill_name(raw_name)
    title = str(meta.get("title") or meta.get("display_name") or "").strip()
    description = str(meta.get("description") or "").strip()
    entry = str(meta.get("entry") or "").strip()
    if entry:
        resolved_entry = (skill_dir.resolve() / entry).resolve()
        if not resolved_entry.is_relative_to(skill_dir.resolve()):
            raise ValueError(f"Skill entry path escapes skill directory: {entry}")

    has_scripts_dir = (skill_dir / "scripts").is_dir() and any(
        p.is_file() for p in (skill_dir / "scripts").rglob("*")
    )
    dep_manifests = [
        fname
        for fname in ("requirements.txt", "pyproject.toml", "package.json")
        if (skill_dir / fname).is_file()
    ]
    dest = get_installed_skills_dir() / skill_name
    return PreparedSkill(
        name=skill_name,
        title=title,
        description=description,
        source=source,
        source_kind=source_kind,
        staged_dir=skill_dir,
        temp_root=temp_root,
        entry=entry,
        has_scripts_dir=has_scripts_dir,
        dep_manifests=dep_manifests,
        already_installed=dest.exists(),
    )


def prepare_skill_install(source: str) -> PreparedSkill:
    """Stage and validate an external skill from a local folder, `.zip`, or Git/GitHub URL."""
    raw = str(source or "").strip()
    if not raw:
        raise ValueError("Skill source path or URL cannot be empty.")

    git_parsed = parse_git_source(raw)
    if git_parsed is not None:
        clone_url, branch, subpath = git_parsed
        if not shutil.which("git"):
            raise RuntimeError("`git` is required to install skills from a Git/GitHub URL.")
        temp_root = Path(tempfile.mkdtemp(prefix="lai_skill_git_"))
        try:
            clone_dir = temp_root / "repo"
            cmd = ["git", "clone", "--depth", "1"]
            if branch:
                cmd.extend(["--branch", branch])
            cmd.extend([clone_url, str(clone_dir)])
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=90, check=False)
            if res.returncode != 0:
                err = (res.stderr or res.stdout or "git clone failed").strip().splitlines()[-1]
                raise RuntimeError(f"Failed to clone `{clone_url}`: {err}")
            search_root = (clone_dir / subpath).resolve() if subpath else clone_dir.resolve()
            if not search_root.is_relative_to(clone_dir.resolve()) or not search_root.is_dir():
                raise ValueError(f"Subpath not found in repository: `{subpath}`.")
            skill_dir = _locate_skill_root(search_root)
            return _inspect_staged_dir(
                skill_dir,
                source=raw,
                source_kind="git",
                temp_root=temp_root,
            )
        except Exception:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise

    # Local path (strip optional file:// prefix)
    if raw.startswith("file://"):
        raw = urllib.parse.unquote(raw[7:])
    local_path = Path(raw).expanduser().resolve()
    if not local_path.exists():
        raise ValueError(f"Local skill path not found: `{raw}`.")

    if local_path.is_file():
        if local_path.suffix.lower() != ".zip":
            raise ValueError("Only `.zip` archives or directories are supported for local skill install.")
        temp_root = Path(tempfile.mkdtemp(prefix="lai_skill_zip_"))
        try:
            extract_dir = temp_root / "unzipped"
            extract_dir.mkdir(parents=True, exist_ok=True)
            _safe_extract_zip(local_path, extract_dir)
            skill_dir = _locate_skill_root(extract_dir)
            return _inspect_staged_dir(
                skill_dir,
                source=str(local_path),
                source_kind="zip",
                temp_root=temp_root,
            )
        except Exception:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise

    skill_dir = _locate_skill_root(local_path)
    return _inspect_staged_dir(
        skill_dir,
        source=str(skill_dir),
        source_kind="local",
        temp_root=None,
    )


def commit_skill_install(prepared: PreparedSkill, *, overwrite: bool = False) -> Path:
    """Copy a validated `PreparedSkill` into `.lai/skills/<name>/` atomically."""
    install_root = get_installed_skills_dir()
    dest = install_root / prepared.name
    if dest.exists() and not overwrite:
        raise FileExistsError(f"Skill `{prepared.name}` is already installed at `{dest}`.")

    staging = install_root / f".staging_{prepared.name}_{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)

    def _ignore(_dir: str, names: list[str]) -> set[str]:
        return {n for n in names if n in _IGNORED_NAMES}

    try:
        shutil.copytree(prepared.staged_dir, staging, ignore=_ignore, symlinks=False)
        atomic_write_json(
            staging / SOURCE_META_FILENAME,
            {
                "name": prepared.name,
                "source": prepared.source,
                "source_kind": prepared.source_kind,
                "installed_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                "dep_manifests": prepared.dep_manifests,
            },
        )
        if dest.exists():
            shutil.rmtree(dest)
        staging.rename(dest)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return dest


@dataclass
class DependencyHint:
    """Read-only dependency check result with copy-pasteable manual install command."""

    kind: str
    manifest: str
    command: str
    note: str = ""
    missing_runtime: str = ""


def _venv_pip_cmd() -> str:
    """Return a clean copy-pasteable pip invocation targeting the active Python environment."""
    py = Path(sys.executable)
    pip_bin = py.parent / ("pip.exe" if os.name == "nt" else "pip")
    if pip_bin.is_file():
        return str(pip_bin)
    return f"{sys.executable} -m pip"


def inspect_skill_dependencies(skill_dir: Path) -> list[DependencyHint]:
    """Inspect an installed skill directory and return manual install commands without executing anything."""
    hints: list[DependencyHint] = []
    resolved = skill_dir.resolve()
    pip_cmd = _venv_pip_cmd()

    req_file = resolved / "requirements.txt"
    if req_file.is_file():
        pkgs = [
            ln.strip()
            for ln in req_file.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        summary = ", ".join(pkgs[:6]) + (" ..." if len(pkgs) > 6 else "")
        hints.append(
            DependencyHint(
                kind="python",
                manifest="requirements.txt",
                command=f'{pip_cmd} install -r "{req_file}"',
                note=summary,
            )
        )
    elif (resolved / "pyproject.toml").is_file():
        hints.append(
            DependencyHint(
                kind="python",
                manifest="pyproject.toml",
                command=f'{pip_cmd} install -e "{resolved}"',
            )
        )

    pkg_json = resolved / "package.json"
    if pkg_json.is_file():
        missing_rt = "" if shutil.which("npm") else "node / npm"
        hints.append(
            DependencyHint(
                kind="node",
                manifest="package.json",
                command=f'cd "{resolved}" && npm install',
                missing_runtime=missing_rt,
            )
        )

    skill_md = resolved / "SKILL.md"
    if skill_md.is_file():
        meta, _ = _parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
        raw_bins = str(meta.get("bins") or meta.get("requires_bins") or "").strip()
        if raw_bins:
            bins = [b.strip() for b in re.split(r"[\s,，]+", raw_bins) if b.strip()]
            missing = [b for b in bins if not shutil.which(b)]
            if missing:
                hints.append(
                    DependencyHint(
                        kind="system",
                        manifest="SKILL.md (bins)",
                        command="",
                        missing_runtime=", ".join(missing),
                    )
                )

    return hints


def remove_installed_skill(name: str) -> bool:
    """Remove a user-installed skill from `.lai/skills/<name>/`. Returns True if removed."""
    clean = str(name or "").strip().lower()
    if not clean or not _SAFE_SKILL_NAME_RE.fullmatch(clean):
        return False
    install_root = get_installed_skills_dir().resolve()
    target = (install_root / clean).resolve()
    if not target.is_relative_to(install_root) or target == install_root or not target.is_dir():
        return False
    shutil.rmtree(target)
    return True
