"""Sandboxed local file read/write tools (path whitelist + macOS `sandbox-exec` kernel isolation).

Local `.env` variables (never uploaded to Colab):
- LAI_FILES_ROOT: colon-separated base directories (each forcibly scoped to its `.lai/` subdir; default `./.lai`)
- LAI_FILES_SANDBOX: enable macOS `sandbox-exec` kernel sandbox (default `1`)
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from core.workspace import ensure_workspace_root as _ensure_lai_root, get_allowed_roots as _get_allowed_roots

SKILL_ROOT = Path(__file__).resolve().parents[1]
WORKER_SCRIPT = Path(__file__).resolve().parent / "worker.py"
BASE_SANDBOX_PROFILE = SKILL_ROOT / "assets" / "base.sb"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"


def _sb_escape(path_str: str) -> str:
    return path_str.replace("\\", "\\\\").replace('"', '\\"')


def _build_seatbelt_profile(roots: list[Path]) -> str:
    """Build a three-stage Seatbelt profile: static (deny default) base + dynamic whitelist + final hard denies."""
    home = str(Path.home().resolve())
    py_read_dirs: set[str] = {
        str(Path(sys.prefix).resolve()),
        str(Path(sys.base_prefix).resolve()),
        str(Path(sys.executable).resolve().parent.parent),
    }
    pyenv_root = Path.home() / ".pyenv"
    if pyenv_root.exists():
        py_read_dirs.add(str(pyenv_root.resolve()))

    base_rules = BASE_SANDBOX_PROFILE.read_text(encoding="utf-8").strip()

    dynamic_allow: list[str] = [
        "",
        ";; === Dynamic whitelist: Python runtime, worker.py, and allowed .lai roots ===",
        f'(allow file-read-data (literal "{_sb_escape(str(WORKER_SCRIPT))}"))',
    ]
    for d in sorted(py_read_dirs):
        dynamic_allow.append(f'(allow file-read-data (subpath "{_sb_escape(d)}"))')
    for root in roots:
        esc = _sb_escape(str(root))
        dynamic_allow.append(f'(allow file-read-data (subpath "{esc}"))')
        dynamic_allow.append(f'(allow file-write* (subpath "{esc}"))')

    # Seatbelt uses last-match-wins: placing hard denies at the end guarantees enforcement even if $HOME is misconfigured
    hard_denies = [
        "",
        ";; === Non-overridable sensitive path & network denies ===",
        "(deny network*)",
        f'(deny file-read* file-write* (subpath "{_sb_escape(home)}/.ssh"))',
        f'(deny file-read* file-write* (subpath "{_sb_escape(home)}/.gnupg"))',
        f'(deny file-read* file-write* (subpath "{_sb_escape(home)}/.aws"))',
        f'(deny file-read* file-write* (subpath "{_sb_escape(home)}/.kube"))',
        f'(deny file-read* file-write* (subpath "{_sb_escape(home)}/Library/Keychains"))',
        r'(deny file-read* file-write* (regex #"/\.env(\..+)?$"))',
        r'(deny file-read* file-write* (regex #"/\.secrets\.json$"))',
        r'(deny file-read* file-write* (regex #"/\.git(/.*)?$"))',
    ]

    return "\n".join([base_rules, *dynamic_allow, *hard_denies]) + "\n"


def _invoke_worker(action: str, args: dict[str, Any]) -> dict[str, Any]:
    roots = _get_allowed_roots()
    payload = {
        "action": action,
        "roots": [str(r) for r in roots],
        "args": args,
    }

    use_sandbox = (
        os.getenv("LAI_FILES_SANDBOX", "1").strip() not in ("0", "false", "False")
        and platform.system() == "Darwin"
        and Path(SANDBOX_EXEC).is_file()
        and shutil.which(SANDBOX_EXEC) is not None
    )

    if use_sandbox:
        profile = _build_seatbelt_profile(roots)
        cmd = [SANDBOX_EXEC, "-p", profile, sys.executable, str(WORKER_SCRIPT)]
    else:
        cmd = [sys.executable, str(WORKER_SCRIPT)]

    worker_env = {**os.environ, "PYTHONUTF8": "1"}
    try:
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=worker_env,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return {"error": "文件操作超时（30s）"}

    out = (proc.stdout or "").strip()
    if out:
        try:
            data = json.loads(out)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass

    err = (proc.stderr or out or f"worker 退出码 {proc.returncode}").strip()
    return {"error": err}


def file_list(path: str = ".") -> dict[str, Any]:
    """List files inside the whitelisted `.lai` directory."""
    return _invoke_worker("list", {"path": path})


def file_search(
    query: str,
    path: str = ".",
    regex: bool = False,
    case_sensitive: bool = False,
    glob: str = "",
    max_results: int = 50,
) -> dict[str, Any]:
    """Search file contents inside `.lai` using rg -> grep -> Python fallback."""
    return _invoke_worker(
        "search",
        {
            "query": query,
            "path": path,
            "regex": regex,
            "case_sensitive": case_sensitive,
            "glob": glob,
            "max_results": max_results,
        },
    )


def file_read(
    path: str,
    start_line: int | None = None,
    end_line: int | None = None,
    max_chars: int = 20000,
) -> dict[str, Any]:
    """Read a text or Markdown file inside `.lai` (supports optional 1-based line range)."""
    return _invoke_worker(
        "read",
        {
            "path": path,
            "start_line": start_line,
            "end_line": end_line,
            "max_chars": max_chars,
        },
    )


def file_write(path: str, content: str) -> dict[str, Any]:
    """Create or overwrite a file inside `.lai` (existing files are backed up to `.backups/`)."""
    return _invoke_worker("write", {"path": path, "content": content})


def file_append(path: str, content: str, add_timestamp: bool = True) -> dict[str, Any]:
    """Append an entry to a file inside `.lai` (optionally prefixed with a timestamp heading)."""
    return _invoke_worker(
        "append",
        {"path": path, "content": content, "add_timestamp": add_timestamp},
    )


TOOLS = [
    {
        "name": "file_list",
        "label": "列出目录文件",
        "label_arg": "path",
        "description": "列出本地白名单安全目录内的文档与笔记文件",
        "requires_confirm": False,
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "相对白名单根目录的子目录路径，默认 '.'",
                }
            },
        },
        "handler": file_list,
    },
    {
        "name": "file_search",
        "label": "搜索文件内容",
        "label_arg": "query",
        "description": "在本地白名单安全目录内高速全文搜索关键词或正则（优先调用 rg，其次 grep，最后 Python 兜底），返回命中文件路径与行号",
        "requires_confirm": False,
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要搜索的关键词或正则表达式",
                },
                "path": {
                    "type": "string",
                    "description": "相对白名单根目录的子目录或单文件路径，默认 '.'",
                },
                "regex": {
                    "type": "boolean",
                    "description": "是否按正则匹配，默认 false（按字面文本匹配）",
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "是否区分大小写，默认 false（忽略大小写）",
                },
                "glob": {
                    "type": "string",
                    "description": "可选文件名过滤模式，如 '*.md' 或 'logs/*.md'",
                },
                "max_results": {
                    "type": "integer",
                    "description": "最多返回的命中行数，默认 50（上限 200）",
                },
            },
            "required": ["query"],
        },
        "handler": file_search,
    },
    {
        "name": "file_read",
        "label": "读取文件",
        "label_arg": "path",
        "description": "读取本地白名单安全目录内的 Markdown 或文本文件内容（支持按 start_line / end_line 精准读取行区间）",
        "requires_confirm": False,
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径（相对于白名单根目录，或白名单目录内的绝对路径）",
                },
                "start_line": {
                    "type": "integer",
                    "description": "可选，起始行号（从 1 开始，含）",
                },
                "end_line": {
                    "type": "integer",
                    "description": "可选，结束行号（含）",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "最多读取的字符数，默认 20000",
                },
            },
            "required": ["path"],
        },
        "handler": file_read,
    },
    {
        "name": "file_write",
        "label": "写入文件",
        "label_arg": "path",
        "description": "在白名单目录内新建或整篇覆写文件（已有文件会自动备份到 .backups/）",
        "requires_confirm": True,
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "目标文件路径（如 '复盘/2026-12-21.md'）",
                },
                "content": {
                    "type": "string",
                    "description": "要写入的完整文本/Markdown 内容",
                },
            },
            "required": ["path", "content"],
        },
        "handler": file_write,
    },
    {
        "name": "file_append",
        "label": "追加记录",
        "label_arg": "path",
        "description": "向白名单目录内的笔记或日志文件末尾追加一条记录（推荐用于日常记录，不覆盖原有内容）",
        "requires_confirm": True,
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "目标文件路径（如 '工作记录.md'，不存在时会自动创建）",
                },
                "content": {
                    "type": "string",
                    "description": "要追加的记录内容",
                },
                "add_timestamp": {
                    "type": "boolean",
                    "description": "是否自动在追加内容前加上时间戳小标题，默认 true",
                },
            },
            "required": ["path", "content"],
        },
        "handler": file_append,
    },
]
