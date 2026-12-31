"""Thin lazy attachment layer (images, UTF-8 text, and path-only media/binary files)."""

from __future__ import annotations

import base64
import datetime
import mimetypes
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, replace
from pathlib import Path

from core.workspace import get_workspace_dir

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".tif",
    ".tiff",
    ".heic",
}
VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".mkv",
    ".avi",
    ".webm",
    ".m4v",
    ".flv",
    ".wmv",
    ".ts",
}
AUDIO_EXTENSIONS = {
    ".mp3",
    ".wav",
    ".m4a",
    ".flac",
    ".aac",
    ".ogg",
    ".opus",
}
MAX_IMAGE_EDGE = int(os.getenv("LAI_MAX_IMAGE_EDGE", "1024"))
MAX_RAW_IMAGE_BYTES = 600_000
MAX_TEXT_ATTACHMENT_CHARS = 30_000


@dataclass
class Attachment:
    """A pending attachment queued by path and materialized lazily at send time."""

    kind: str  # "image" | "file" | "path"
    name: str
    path: Path
    size_bytes: int
    mime: str
    image_b64: str = ""
    text_content: str = ""

    @property
    def icon(self) -> str:
        if self.kind == "image":
            return "🖼"
        ext = self.path.suffix.lower()
        if ext in VIDEO_EXTENSIONS:
            return "🎬"
        if ext in AUDIO_EXTENSIONS:
            return "🎵"
        if self.kind == "path":
            return "📎"
        return "📄"

    @property
    def size_label(self) -> str:
        if self.size_bytes < 1024:
            return f"{self.size_bytes} B"
        if self.size_bytes < 1024 * 1024:
            return f"{self.size_bytes / 1024:.0f} KB"
        return f"{self.size_bytes / (1024 * 1024):.1f} MB"

    @property
    def badge(self) -> str:
        return f"{self.icon} {self.name} ({self.size_label})"

    @property
    def short_tag(self) -> str:
        return f"[{self.icon} {self.name}]"


def get_uploads_dir() -> Path:
    d = get_workspace_dir() / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def prune_old_uploads(max_age_days: int = 7) -> int:
    """Remove expired clipboard captures under `.lai/uploads/` older than `max_age_days`."""
    uploads = get_uploads_dir()
    cutoff = time.time() - max(1, max_age_days) * 86400
    removed = 0
    for item in uploads.iterdir():
        if not item.is_file() or not item.name.startswith("clipboard_"):
            continue
        try:
            if item.stat().st_mtime < cutoff:
                item.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
    return removed


def _prepare_image_bytes(path: Path) -> tuple[bytes, str]:
    """Read an image file, resizing/converting via macOS `sips` when oversized or non-standard."""
    raw = path.read_bytes()
    ext = path.suffix.lower()
    mime = mimetypes.guess_type(path.name)[0] or "image/png"

    sips_bin = shutil.which("sips")
    if not sips_bin:
        return raw, mime

    needs_convert = ext in {".heic", ".tif", ".tiff", ".bmp"}
    needs_resize = len(raw) > MAX_RAW_IMAGE_BYTES

    if not needs_convert and not needs_resize:
        try:
            probe = subprocess.run(
                [sips_bin, "-g", "pixelWidth", "-g", "pixelHeight", str(path)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            dims = [
                int(line.split(":", 1)[1].strip())
                for line in (probe.stdout or "").splitlines()
                if "pixelWidth:" in line or "pixelHeight:" in line
            ]
            if dims and max(dims) > MAX_IMAGE_EDGE:
                needs_resize = True
        except Exception:
            pass

    if not needs_convert and not needs_resize:
        return raw, mime

    out_fmt = "jpeg" if (needs_resize or ext in {".jpg", ".jpeg", ".heic"}) else "png"
    out_ext = ".jpg" if out_fmt == "jpeg" else ".png"
    out_mime = "image/jpeg" if out_fmt == "jpeg" else "image/png"

    try:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / f"resized{out_ext}"
            cmd = [sips_bin, "-s", "format", out_fmt]
            if out_fmt == "jpeg":
                cmd.extend(["-s", "formatOptions", "85"])
            if needs_resize:
                cmd.extend(["-Z", str(MAX_IMAGE_EDGE)])
            cmd.extend([str(path), "--out", str(out_file)])
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
            if proc.returncode == 0 and out_file.is_file() and out_file.stat().st_size > 0:
                converted = out_file.read_bytes()
                if needs_convert or len(converted) < len(raw):
                    return converted, out_mime
    except Exception:
        pass

    return raw, mime


def load_attachment(path: Path) -> Attachment:
    """Queue a local file by path and metadata only; heavy conversion happens lazily on send."""
    target = path.expanduser().resolve()
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(str(path))

    ext = target.suffix.lower()
    file_size = target.stat().st_size
    if ext in IMAGE_EXTENSIONS:
        mime = mimetypes.guess_type(target.name)[0] or "image/png"
        return Attachment(
            kind="image",
            name=target.name,
            path=target,
            size_bytes=file_size,
            mime=mime,
        )

    if ext in VIDEO_EXTENSIONS or ext in AUDIO_EXTENSIONS:
        default_mime = "video/mp4" if ext in VIDEO_EXTENSIONS else "audio/mpeg"
        mime = mimetypes.guess_type(target.name)[0] or default_mime
        return Attachment(
            kind="path",
            name=target.name,
            path=target,
            size_bytes=file_size,
            mime=mime,
        )

    mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return Attachment(
        kind="file",
        name=target.name,
        path=target,
        size_bytes=file_size,
        mime=mime,
    )


def materialize_attachment(att: Attachment) -> Attachment:
    """Materialize a queued attachment at send time (resize image, read text, or keep path-only)."""
    target = att.path
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(str(target))

    if att.kind == "path":
        return att

    if att.kind == "image":
        if att.image_b64:
            return att
        img_bytes, mime = _prepare_image_bytes(target)
        return replace(
            att,
            size_bytes=len(img_bytes),
            mime=mime,
            image_b64=base64.b64encode(img_bytes).decode("ascii"),
        )

    if att.text_content:
        return att

    file_size = target.stat().st_size
    max_read_bytes = MAX_TEXT_ATTACHMENT_CHARS * 4 + 4096
    with open(target, "rb") as fh:
        head = fh.read(8192)
        if b"\x00" in head:
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            return replace(att, kind="path", size_bytes=file_size, mime=mime, text_content="")
        rest = fh.read(max(0, max_read_bytes - len(head)))
        truncated_bytes = bool(fh.read(1))
    raw_bytes = head + rest

    text = raw_bytes.decode("utf-8", errors="replace")
    if len(text) > MAX_TEXT_ATTACHMENT_CHARS or truncated_bytes:
        total_desc = f"{file_size:,} bytes" if truncated_bytes else f"{len(text):,} chars"
        text = text[:MAX_TEXT_ATTACHMENT_CHARS] + f"\n\n... [truncated, total {total_desc}]"
    mime = mimetypes.guess_type(target.name)[0] or "text/plain"
    return replace(att, kind="file", size_bytes=file_size, mime=mime, text_content=text)


def extract_local_paths_from_paste(raw_text: str) -> list[Path]:
    """Detect when pasted text consists solely of existing local file/image path(s) (e.g. Finder drag-and-drop)."""
    cleaned = (raw_text or "").strip()
    if not cleaned or len(cleaned) > 4096:
        return []

    def _to_file_path(token: str) -> Path | None:
        tok = token.strip()
        if not tok:
            return None
        if tok.startswith("file://"):
            tok = urllib.parse.unquote(tok[7:])
            if os.name == "nt" and len(tok) >= 3 and tok[0] == "/" and tok[2] == ":":
                tok = tok[1:]
        is_windows_path = (
            os.name == "nt"
            and (
                (len(tok) >= 3 and tok[0].isalpha() and tok[1] == ":" and tok[2] in ("\\", "/"))
                or tok.startswith("\\\\")
                or tok.startswith(".\\")
            )
        )
        if not (tok.startswith("/") or tok.startswith("~/") or tok.startswith("./") or is_windows_path):
            return None
        try:
            p = Path(tok).expanduser()
            if p.exists() and p.is_file():
                return p.resolve()
        except OSError:
            return None
        return None

    direct = _to_file_path(cleaned)
    if direct is not None:
        return [direct]

    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(lines) > 1:
        line_paths: list[Path] = []
        for ln in lines:
            p = _to_file_path(ln.strip("'\""))
            if p is None:
                return []
            line_paths.append(p)
        return line_paths

    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        return []
    if not tokens:
        return []

    resolved: list[Path] = []
    for tok in tokens:
        p = _to_file_path(tok)
        if p is None:
            return []
        resolved.append(p)
    return resolved


def read_clipboard_text() -> str:
    """Read plain text from the macOS clipboard via `pbpaste`."""
    if sys.platform != "darwin":
        return ""
    pbpaste = shutil.which("pbpaste")
    if not pbpaste:
        return ""
    try:
        res = subprocess.run([pbpaste], capture_output=True, text=True, timeout=3, check=False)
        return res.stdout if res.returncode == 0 else ""
    except Exception:
        return ""


def grab_clipboard_attachment() -> tuple[Attachment | None, str]:
    """Capture an image or Finder-copied file from the macOS clipboard.

    Returns:
        (Attachment, "ok") when captured successfully;
        (None, "text") when clipboard only contains plain text;
        (None, "empty") when clipboard has no image/file/text;
        (None, "unsupported") on non-macOS systems;
        (None, "<error>") on load error.
    """
    if sys.platform != "darwin":
        return None, "unsupported"

    osascript = shutil.which("osascript")
    if not osascript:
        return None, "unsupported"

    uploads_dir = get_uploads_dir()
    prune_old_uploads()
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    png_dest = uploads_dir / f"clipboard_{ts}.png"
    tiff_dest = uploads_dir / f"clipboard_{ts}.tiff"

    script = r"""
on run argv
    set pngPath to item 1 of argv
    set tiffPath to item 2 of argv
    try
        set imgData to the clipboard as «class PNGf»
        set fp to open for access POSIX file pngPath with write permission
        set eof fp to 0
        write imgData to fp
        close access fp
        return "PNG:" & pngPath
    end try
    try
        set imgData to the clipboard as TIFF picture
        set fp to open for access POSIX file tiffPath with write permission
        set eof fp to 0
        write imgData to fp
        close access fp
        return "TIFF:" & tiffPath
    end try
    try
        set fileRef to the clipboard as «class furl»
        return "FILE:" & (POSIX path of fileRef)
    end try
    try
        set txt to the clipboard as string
        if length of txt > 0 then
            return "TEXT"
        end if
    end try
    return "EMPTY"
end run
"""
    try:
        res = subprocess.run(
            [osascript, "-", str(png_dest), str(tiff_dest)],
            input=script,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        out = (res.stdout or "").strip()
    except Exception as exc:
        return None, str(exc)

    if out.startswith("PNG:"):
        saved = Path(out[4:].strip())
        if saved.is_file():
            try:
                return load_attachment(saved), "ok"
            except Exception as exc:
                return None, str(exc)

    if out.startswith("TIFF:"):
        saved_tiff = Path(out[5:].strip())
        if saved_tiff.is_file():
            sips_bin = shutil.which("sips")
            target = saved_tiff
            if sips_bin:
                proc = subprocess.run(
                    [sips_bin, "-s", "format", "png", str(saved_tiff), "--out", str(png_dest)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if proc.returncode == 0 and png_dest.is_file():
                    saved_tiff.unlink(missing_ok=True)
                    target = png_dest
            try:
                return load_attachment(target), "ok"
            except Exception as exc:
                return None, str(exc)

    if out.startswith("FILE:"):
        fpath = Path(out[5:].strip())
        if fpath.is_file():
            try:
                return load_attachment(fpath), "ok"
            except Exception as exc:
                return None, str(exc)

    if out == "TEXT":
        clip_txt = read_clipboard_text()
        paths = extract_local_paths_from_paste(clip_txt)
        if paths:
            try:
                return load_attachment(paths[0]), "ok"
            except Exception as exc:
                return None, str(exc)
        return None, "text"

    return None, "empty"
