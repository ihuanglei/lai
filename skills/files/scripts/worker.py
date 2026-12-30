#!/usr/bin/env python3
"""Isolated file worker executed by file_tools.py inside macOS `sandbox-exec`.

Reads a JSON request from stdin, performs the file operation, and prints a JSON result to stdout.
"""

from __future__ import annotations

import datetime
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

FORBIDDEN_NAMES = {
    ".env",
    ".secrets.json",
    ".git",
    ".ssh",
    ".backups",
    "id_rsa",
    "id_ed25519",
}
FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
MAX_SEARCH_FILE_BYTES = 5 * 1024 * 1024
MAX_LINE_PREVIEW = 300


def _parse_roots(raw_roots: list[str]) -> list[Path]:
    roots: list[Path] = []
    for r in raw_roots:
        p = Path(r).expanduser().resolve()
        if p not in roots:
            roots.append(p)
    return roots


def _check_sensitive(path: Path) -> None:
    for part in path.parts:
        low = part.lower()
        if low in FORBIDDEN_NAMES or low.startswith(".env."):
            raise PermissionError(f"安全拦截：禁止访问敏感路径 `{part}`")
    if path.suffix.lower() in FORBIDDEN_SUFFIXES:
        raise PermissionError(f"安全拦截：禁止访问密钥类文件 `{path.name}`")


def _is_hidden_rel(rel: Path) -> bool:
    return any(part.startswith(".") for part in rel.parts)


def _matches_glob(rel: Path, glob_pattern: str) -> bool:
    if not glob_pattern:
        return True
    rel_posix = rel.as_posix()
    if "/" in glob_pattern:
        return fnmatch.fnmatch(rel_posix, glob_pattern)
    return fnmatch.fnmatch(rel.name, glob_pattern) or fnmatch.fnmatch(rel_posix, glob_pattern)


def _resolve_in_roots(raw_path: str, roots: list[Path]) -> tuple[Path, Path]:
    """Resolve a target path inside whitelisted roots, preventing `..` and symlink escape."""
    if not roots:
        raise PermissionError("未配置任何允许访问的白名单目录（LAI_FILES_ROOT）。")

    raw = (raw_path or ".").strip()
    candidate = Path(raw).expanduser()

    if not candidate.is_absolute():
        # Strip redundant leading root folder name (e.g. `.lai/notes.md` when root is `.../.lai`)
        parts = candidate.parts
        if parts and parts[0] == roots[0].name and not (roots[0] / candidate).exists():
            candidate = Path(*parts[1:]) if len(parts) > 1 else Path(".")
        # Relative paths default to the primary whitelisted root
        candidate = roots[0] / candidate

    resolved = candidate.resolve(strict=False)
    _check_sensitive(resolved)

    for root in roots:
        try:
            resolved.relative_to(root)
            return resolved, root
        except ValueError:
            continue

    allowed_str = ", ".join(str(r) for r in roots)
    raise PermissionError(
        f"越权拦截：目标路径 `{resolved}` 不在允许的白名单目录内（允许: {allowed_str}）。"
    )


def _backup_if_exists(target: Path, root: Path) -> str | None:
    if not target.is_file():
        return None
    rel = target.relative_to(root)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = root / ".backups" / rel.parent
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"{target.name}.{ts}.bak"
    shutil.copy2(target, backup_path)
    return str(backup_path)


def _atomic_write(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp_", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _validate_match_path(candidate: Path, root: Path, glob_pattern: str) -> Path | None:
    """Ensure a search hit stays strictly inside root, is non-hidden, non-sensitive, and matches glob."""
    try:
        resolved = candidate.resolve(strict=True)
        _check_sensitive(resolved)
        rel = resolved.relative_to(root)
    except Exception:
        return None
    if _is_hidden_rel(rel):
        return None
    if not _matches_glob(rel, glob_pattern):
        return None
    return rel


def _search_with_rg(
    rg_bin: str,
    target: Path,
    root: Path,
    query: str,
    regex: bool,
    case_sensitive: bool,
    glob_pattern: str,
    max_results: int,
) -> tuple[list[dict[str, Any]], bool]:
    cmd = [
        rg_bin,
        "--json",
        "--no-config",
        "--no-ignore",
        "--color=never",
        "--max-filesize",
        "5M",
        "--glob",
        "!.backups/**",
        "--glob",
        "!.git/**",
        "--glob",
        "!.ssh/**",
        "--glob",
        "!.env*",
        "--glob",
        "!.secrets.json",
    ]
    if not regex:
        cmd.append("-F")
    if not case_sensitive:
        cmd.append("-i")
    if glob_pattern:
        cmd.extend(["--glob", glob_pattern])
    cmd.extend(["-e", query, "--", str(target)])

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    matches: list[dict[str, Any]] = []
    truncated = False
    assert proc.stdout is not None
    err_chunks: list[str] = []

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        try:
            data = proc.stderr.read(8192)
            if data:
                err_chunks.append(data)
            while proc.stderr.read(8192):
                pass
        except Exception:
            pass

    import threading

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()
    err_text = ""
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") != "match":
                continue
            data = ev.get("data", {})
            path_text = data.get("path", {}).get("text", "")
            if not path_text:
                continue
            rel = _validate_match_path(Path(path_text), root, glob_pattern)
            if rel is None:
                continue
            if len(matches) >= max_results:
                truncated = True
                proc.terminate()
                break
            line_text = data.get("lines", {}).get("text", "").rstrip("\r\n")
            if len(line_text) > MAX_LINE_PREVIEW:
                line_text = line_text[:MAX_LINE_PREVIEW] + "…"
            matches.append(
                {
                    "path": rel.as_posix(),
                    "line": int(data.get("line_number", 0)),
                    "text": line_text,
                }
            )
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        err_thread.join(timeout=2.0)
        if not truncated:
            err_text = "".join(err_chunks).strip()
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)

    if not truncated and proc.returncode not in (0, 1):
        raise RuntimeError(err_text or f"rg failed with exit code {proc.returncode}")
    return matches, truncated


def _search_with_grep(
    grep_bin: str,
    target: Path,
    root: Path,
    query: str,
    regex: bool,
    case_sensitive: bool,
    glob_pattern: str,
    max_results: int,
) -> tuple[list[dict[str, Any]], bool]:
    cmd = [grep_bin, "-n", "-H", "-I", "-m", str(max_results + 1)]
    if target.is_dir():
        cmd.extend(
            [
                "-r",
                "--exclude-dir=.backups",
                "--exclude-dir=.git",
                "--exclude-dir=.ssh",
                "--exclude=.*",
                "--exclude=*.pem",
                "--exclude=*.key",
                "--exclude=*.p12",
                "--exclude=*.pfx",
            ]
        )
        if glob_pattern and "/" not in glob_pattern:
            cmd.append(f"--include={glob_pattern}")
    cmd.append("-E" if regex else "-F")
    if not case_sensitive:
        cmd.append("-i")
    cmd.extend(["-e", query, "--", str(target)])

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    matches: list[dict[str, Any]] = []
    truncated = False
    assert proc.stdout is not None
    grep_line_re = re.compile(r"^(.+?):(\d+):(.*)$")
    err_chunks: list[str] = []

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        try:
            data = proc.stderr.read(8192)
            if data:
                err_chunks.append(data)
            while proc.stderr.read(8192):
                pass
        except Exception:
            pass

    import threading

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()
    err_text = ""
    try:
        for raw_line in proc.stdout:
            raw_line = raw_line.rstrip("\r\n")
            m = grep_line_re.match(raw_line)
            if not m:
                continue
            file_str, lineno_str, text = m.group(1), m.group(2), m.group(3)
            rel = _validate_match_path(Path(file_str), root, glob_pattern)
            if rel is None:
                continue
            if len(matches) >= max_results:
                truncated = True
                proc.terminate()
                break
            if len(text) > MAX_LINE_PREVIEW:
                text = text[:MAX_LINE_PREVIEW] + "…"
            matches.append(
                {
                    "path": rel.as_posix(),
                    "line": int(lineno_str),
                    "text": text,
                }
            )
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        err_thread.join(timeout=2.0)
        if not truncated:
            err_text = "".join(err_chunks).strip()
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)

    if not truncated and proc.returncode not in (0, 1):
        raise RuntimeError(err_text or f"grep failed with exit code {proc.returncode}")
    return matches, truncated


def _search_with_python(
    target: Path,
    root: Path,
    query: str,
    regex: bool,
    case_sensitive: bool,
    glob_pattern: str,
    max_results: int,
) -> tuple[list[dict[str, Any]], bool]:
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(query if regex else re.escape(query), flags)
    except re.error as exc:
        raise ValueError(f"正则表达式语法错误: {exc}") from exc

    if target.is_file():
        candidates = [target]
    else:
        candidates = sorted(p for p in target.rglob("*") if p.is_file() and not p.is_symlink())

    matches: list[dict[str, Any]] = []
    truncated = False
    for entry in candidates:
        rel = _validate_match_path(entry, root, glob_pattern)
        if rel is None:
            continue
        try:
            if entry.stat().st_size > MAX_SEARCH_FILE_BYTES:
                continue
            with open(entry, "rb") as bf:
                head = bf.read(4096)
                if b"\x00" in head:
                    continue
            with open(entry, "r", encoding="utf-8", errors="replace") as f:
                for lineno, line in enumerate(f, 1):
                    if pattern.search(line):
                        if len(matches) >= max_results:
                            truncated = True
                            return matches, truncated
                        text = line.rstrip("\r\n")
                        if len(text) > MAX_LINE_PREVIEW:
                            text = text[:MAX_LINE_PREVIEW] + "…"
                        matches.append(
                            {
                                "path": rel.as_posix(),
                                "line": lineno,
                                "text": text,
                            }
                        )
        except OSError:
            continue
    return matches, truncated


def _run_search(
    target: Path,
    root: Path,
    roots: list[Path],
    query: str,
    regex: bool,
    case_sensitive: bool,
    glob_pattern: str,
    max_results: int,
) -> dict[str, Any]:
    """Run search with three-tier engine preference: rg -> grep -> Python re."""
    forced = os.getenv("LAI_SEARCH_ENGINE", "auto").strip().lower()

    # Pre-validate regex so invalid syntax reports cleanly instead of silently falling through
    if regex:
        try:
            re.compile(query)
        except re.error as exc:
            raise ValueError(f"正则表达式语法错误: {exc}") from exc

    if forced in ("auto", "rg"):
        rg_bin = shutil.which("rg")
        if not rg_bin:
            rg_name = "rg.exe" if os.name == "nt" else "rg"
            for r in roots:
                candidate = r / "bin" / rg_name
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    rg_bin = str(candidate)
                    break
        if rg_bin:
            try:
                matches, truncated = _search_with_rg(
                    rg_bin, target, root, query, regex, case_sensitive, glob_pattern, max_results
                )
                return {
                    "engine": "rg",
                    "root": str(root),
                    "query": query,
                    "count": len(matches),
                    "truncated": truncated,
                    "matches": matches,
                }
            except Exception:
                if forced == "rg":
                    raise

    if forced in ("auto", "grep"):
        grep_bin = shutil.which("grep")
        if grep_bin:
            try:
                matches, truncated = _search_with_grep(
                    grep_bin, target, root, query, regex, case_sensitive, glob_pattern, max_results
                )
                return {
                    "engine": "grep",
                    "root": str(root),
                    "query": query,
                    "count": len(matches),
                    "truncated": truncated,
                    "matches": matches,
                }
            except Exception:
                if forced == "grep":
                    raise

    matches, truncated = _search_with_python(
        target, root, query, regex, case_sensitive, glob_pattern, max_results
    )
    return {
        "engine": "python",
        "root": str(root),
        "query": query,
        "count": len(matches),
        "truncated": truncated,
        "matches": matches,
    }


def handle_request(req: dict[str, Any]) -> dict[str, Any]:
    action = req.get("action", "")
    roots = _parse_roots(req.get("roots", []))
    args = req.get("args", {}) or {}

    if action == "list":
        sub = str(args.get("path", ".") or ".")
        target_dir, root = _resolve_in_roots(sub, roots)
        if not target_dir.exists():
            return {"root": str(root), "path": str(target_dir), "files": [], "note": "目录尚不存在"}
        if not target_dir.is_dir():
            raise ValueError(f"目标不是目录: {target_dir}")

        items: list[dict[str, Any]] = []
        for entry in sorted(target_dir.rglob("*")):
            if entry.is_symlink():
                continue
            rel = _validate_match_path(entry, root, "")
            if rel is None:
                continue
            if entry.is_file():
                try:
                    size_bytes = entry.stat().st_size
                except OSError:
                    continue
                items.append(
                    {
                        "path": rel.as_posix(),
                        "size_bytes": size_bytes,
                    }
                )
            if len(items) >= 200:
                break
        return {"root": str(root), "count": len(items), "files": items}

    if action == "search":
        query = str(args.get("query", "") or "")
        if not query:
            raise ValueError("缺少参数 query")
        sub = str(args.get("path", ".") or ".")
        target, root = _resolve_in_roots(sub, roots)
        if not target.exists():
            return {"engine": "none", "root": str(root), "query": query, "count": 0, "truncated": False, "matches": []}
        regex = bool(args.get("regex", False))
        case_sensitive = bool(args.get("case_sensitive", False))
        glob_pattern = str(args.get("glob", "") or "").strip()
        max_results = max(1, min(int(args.get("max_results", 50) or 50), 200))
        return _run_search(target, root, roots, query, regex, case_sensitive, glob_pattern, max_results)

    if action == "read":
        raw_path = str(args.get("path", ""))
        if not raw_path:
            raise ValueError("缺少参数 path")
        max_chars = max(500, min(int(args.get("max_chars", 20000) or 20000), 50000))
        start_line = args.get("start_line")
        end_line = args.get("end_line")
        target, root = _resolve_in_roots(raw_path, roots)
        if not target.is_file():
            raise FileNotFoundError(f"文件不存在: {target.relative_to(root)}")
        text = target.read_text(encoding="utf-8", errors="replace")
        all_lines = text.splitlines()
        total_lines = len(all_lines)

        if start_line is not None or end_line is not None:
            s = max(1, int(start_line)) if start_line is not None else 1
            e = min(total_lines, int(end_line)) if end_line is not None else total_lines
            if e < s:
                sliced_lines: list[str] = []
            else:
                sliced_lines = all_lines[s - 1 : e]
            sliced_text = "\n".join(sliced_lines)
            truncated = len(sliced_text) > max_chars
            return {
                "path": str(target.relative_to(root)),
                "total_lines": total_lines,
                "start_line": s,
                "end_line": min(e, total_lines),
                "chars": len(sliced_text),
                "truncated": truncated,
                "content": sliced_text[:max_chars],
            }

        truncated = len(text) > max_chars
        return {
            "path": str(target.relative_to(root)),
            "total_lines": total_lines,
            "chars": len(text),
            "truncated": truncated,
            "content": text[:max_chars],
        }

    if action == "write":
        raw_path = str(args.get("path", ""))
        content = str(args.get("content", ""))
        if not raw_path:
            raise ValueError("缺少参数 path")
        target, root = _resolve_in_roots(raw_path, roots)
        backup = _backup_if_exists(target, root)
        _atomic_write(target, content)
        return {
            "status": "written",
            "path": str(target.relative_to(root)),
            "chars": len(content),
            "backup": backup,
        }

    if action == "append":
        raw_path = str(args.get("path", ""))
        content = str(args.get("content", ""))
        add_timestamp = bool(args.get("add_timestamp", True))
        if not raw_path:
            raise ValueError("缺少参数 path")
        target, root = _resolve_in_roots(raw_path, roots)

        from core.fs import file_lock

        with file_lock(target.with_suffix(".lock")):
            existing = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
            if add_timestamp:
                ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                block = f"\n\n### {ts}\n{content.strip()}\n"
            else:
                sep = "\n" if existing and not existing.endswith("\n") else ""
                block = f"{sep}{content.strip()}\n"

            new_text = (existing.rstrip("\n") + block).lstrip("\n")
            _atomic_write(target, new_text)
        return {
            "status": "appended",
            "path": str(target.relative_to(root)),
            "added_chars": len(block),
            "total_chars": len(new_text),
        }

    raise ValueError(f"未知操作: {action}")


def main() -> None:
    try:
        req = json.loads(sys.stdin.read())
        res = handle_request(req)
        print(json.dumps(res, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
