"""Local managed helper binaries under `.lai/bin/` (e.g. ripgrep `rg` auto-provisioning)."""

from __future__ import annotations

import os
import platform
import shutil
import stat
import tarfile
import tempfile
import threading
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import IO

from core.fs import atomic_write_text, file_lock
from core.workspace import get_workspace_dir

RG_VERSION = "16.0.0"
_MAX_ARCHIVE_BYTES = 30 * 1024 * 1024
_MAX_BINARY_BYTES = 50 * 1024 * 1024
_RG_DOWNLOAD_STARTED = False
_RG_START_LOCK = threading.Lock()

_RG_TARGETS: dict[tuple[str, str], tuple[str, str]] = {
    ("darwin", "arm64"): ("aarch64-apple-darwin", "tar.gz"),
    ("darwin", "aarch64"): ("aarch64-apple-darwin", "tar.gz"),
    ("darwin", "x86_64"): ("x86_64-apple-darwin", "tar.gz"),
    ("darwin", "amd64"): ("x86_64-apple-darwin", "tar.gz"),
    ("linux", "x86_64"): ("x86_64-unknown-linux-musl", "tar.gz"),
    ("linux", "amd64"): ("x86_64-unknown-linux-musl", "tar.gz"),
    ("linux", "aarch64"): ("aarch64-unknown-linux-musl", "tar.gz"),
    ("linux", "arm64"): ("aarch64-unknown-linux-musl", "tar.gz"),
    ("windows", "amd64"): ("x86_64-pc-windows-msvc", "zip"),
    ("windows", "x86_64"): ("x86_64-pc-windows-msvc", "zip"),
    ("windows", "arm64"): ("aarch64-pc-windows-msvc", "zip"),
    ("windows", "aarch64"): ("aarch64-pc-windows-msvc", "zip"),
}


def get_bin_dir() -> Path:
    """Return `.lai/bin/` for locally cached helper binaries."""
    d = get_workspace_dir() / "bin"
    d.mkdir(parents=True, exist_ok=True)
    return d


def rg_executable_name() -> str:
    return "rg.exe" if os.name == "nt" else "rg"


def get_local_rg_path() -> Path:
    return get_bin_dir() / rg_executable_name()


def get_rg_version() -> str:
    return os.getenv("LAI_RG_VERSION", "").strip() or RG_VERSION


def resolve_rg_target(
    system: str | None = None,
    machine: str | None = None,
) -> tuple[str, str] | None:
    """Return `(target_triple, archive_ext)` for the current or specified OS/arch."""
    sys_name = (system or platform.system()).strip().lower()
    arch_name = (machine or platform.machine()).strip().lower()
    return _RG_TARGETS.get((sys_name, arch_name))


def build_rg_download_url(
    *,
    version: str | None = None,
    system: str | None = None,
    machine: str | None = None,
) -> str | None:
    """Build the download URL for ripgrep, honoring `LAI_RG_URL` and `LAI_RG_MIRROR`."""
    explicit = os.getenv("LAI_RG_URL", "").strip()
    if explicit:
        return explicit
    target_info = resolve_rg_target(system=system, machine=machine)
    if target_info is None:
        return None
    target, ext = target_info
    ver = (version or get_rg_version()).strip()
    raw_url = f"https://github.com/BurntSushi/ripgrep/releases/download/{ver}/ripgrep-{ver}-{target}.{ext}"
    mirror = os.getenv("LAI_RG_MIRROR", "").strip()
    if mirror:
        return f"{mirror.rstrip('/')}/{raw_url}"
    return raw_url


def _is_valid_rg_binary(path: Path) -> bool:
    try:
        return (
            path.is_file()
            and path.stat().st_size > 0
            and (os.name == "nt" or os.access(path, os.X_OK))
        )
    except OSError:
        return False


def find_rg_binary() -> str | None:
    """Locate `rg` on PATH first, then in `.lai/bin/`."""
    sys_rg = shutil.which("rg")
    if sys_rg:
        return sys_rg
    local_rg = get_local_rg_path()
    if _is_valid_rg_binary(local_rg):
        return str(local_rg)
    return None


def _installed_rg_version() -> str:
    ver_file = get_bin_dir() / "rg.version"
    if not ver_file.is_file():
        return ""
    try:
        return ver_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _copy_limited(src: IO[bytes], dst: IO[bytes], max_bytes: int) -> None:
    written = 0
    while True:
        chunk = src.read(65536)
        if not chunk:
            break
        written += len(chunk)
        if written > max_bytes:
            raise RuntimeError("Extracted ripgrep binary exceeded safety size limit.")
        dst.write(chunk)


def _extract_rg_from_archive(archive_path: Path, dest_binary: Path) -> None:
    """Safely extract only the `rg` / `rg.exe` binary from a `.tar.gz` or `.zip` archive."""
    wanted = {rg_executable_name().lower()}
    name_low = archive_path.name.lower()

    if name_low.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if Path(info.filename).name.lower() in wanted:
                    with zf.open(info, "r") as src, open(dest_binary, "wb") as dst:
                        _copy_limited(src, dst, _MAX_BINARY_BYTES)
                    return
        raise RuntimeError("No `rg` executable found inside downloaded zip archive.")

    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            if Path(member.name).name.lower() in wanted:
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, open(dest_binary, "wb") as dst:
                    _copy_limited(src, dst, _MAX_BINARY_BYTES)
                return
    raise RuntimeError("No `rg` executable found inside downloaded tar archive.")


def download_rg_binary(
    *,
    version: str | None = None,
    url: str | None = None,
    timeout: float = 30.0,
) -> Path:
    """Download and atomically install `rg` into `.lai/bin/`."""
    ver = (version or get_rg_version()).strip()
    dl_url = url or build_rg_download_url(version=ver)
    if not dl_url:
        raise RuntimeError("Unsupported OS/architecture for automatic ripgrep download.")

    bin_dir = get_bin_dir()
    dest = bin_dir / rg_executable_name()
    ver_file = bin_dir / "rg.version"

    with file_lock(bin_dir / "rg.lock"):
        if _is_valid_rg_binary(dest) and _installed_rg_version() == ver:
            return dest

        tmp_root = Path(tempfile.mkdtemp(prefix="lai_rg_dl_"))
        try:
            url_path = urllib.parse.urlparse(dl_url).path.lower()
            suffix = ".zip" if url_path.endswith(".zip") else ".tar.gz"
            archive_path = tmp_root / f"ripgrep{suffix}"
            req = urllib.request.Request(dl_url, headers={"User-Agent": "LAI-ToolFetcher/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read(_MAX_ARCHIVE_BYTES + 1)
                if len(data) > _MAX_ARCHIVE_BYTES:
                    raise RuntimeError("Downloaded ripgrep archive exceeded 30 MB safety limit.")
            archive_path.write_bytes(data)

            staged_bin = bin_dir / f".rg.tmp.{os.getpid()}"
            try:
                _extract_rg_from_archive(archive_path, staged_bin)
                if os.name != "nt":
                    staged_bin.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
                os.replace(staged_bin, dest)
                atomic_write_text(ver_file, ver + "\n")
            except Exception:
                staged_bin.unlink(missing_ok=True)
                raise
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)
    return dest


def ensure_rg_in_background() -> None:
    """Silently provision `.lai/bin/rg` in a daemon thread when missing or outdated."""
    global _RG_DOWNLOAD_STARTED
    if os.getenv("LAI_AUTO_DOWNLOAD_RG", "1").strip().lower() in ("0", "false", "no", "off"):
        return
    if shutil.which("rg"):
        return
    target_ver = get_rg_version()
    local_rg = get_local_rg_path()
    if _is_valid_rg_binary(local_rg) and _installed_rg_version() == target_ver:
        return

    with _RG_START_LOCK:
        if _RG_DOWNLOAD_STARTED:
            return
        _RG_DOWNLOAD_STARTED = True

    def _worker() -> None:
        try:
            download_rg_binary(version=target_ver)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True, name="lai-rg-fetch").start()
