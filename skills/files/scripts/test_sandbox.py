#!/usr/bin/env python3
"""Verify `files` skill read/write, backups, path guards, and macOS `sandbox-exec` kernel denies."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from skills.files.scripts.file_tools import (  # noqa: E402
    _build_seatbelt_profile,
    _get_allowed_roots,
    file_append,
    file_list,
    file_read,
    file_search,
    file_write,
)


def main() -> None:
    print("=== 1. 白名单 .lai 内正常读写 + 追加 + 覆写自动备份 ===")
    print("写入:", file_write("hello.md", "# 测试成功\n"))
    print("追加:", file_append("hello.md", "第一条测试记录"))
    print("读取:", file_read("hello.md"))
    print("按行读取 (1-2):", file_read("hello.md", start_line=1, end_line=2))
    print("搜索 (auto):", file_search("测试记录"))
    print("覆写(触发备份):", file_write("hello.md", "# 新版本\n"))
    print("列表:", file_list())

    print("\n=== 2. 代码层越权与敏感文件拦截 ===")
    print("越权读 ../config.py:", file_read("../config.py"))
    print("越权搜 ..:", file_search("OLLAMA", path=".."))
    print("敏感写 .env:", file_write(".env", "SECRET=1"))

    print("\n=== 3. macOS sandbox-exec 内核级硬拦截 ===")
    profile = _build_seatbelt_profile(_get_allowed_roots())

    r1 = subprocess.run(
        [
            "/usr/bin/sandbox-exec",
            "-p",
            profile,
            sys.executable,
            "-c",
            "import os; print(os.listdir(os.path.expanduser('~/.ssh')))",
        ],
        capture_output=True,
        text=True,
    )
    tail1 = (r1.stderr or r1.stdout).strip().splitlines()[-1] if (r1.stderr or r1.stdout).strip() else ""
    print(f"内核拦 ~/.ssh -> code={r1.returncode} | {tail1}")

    r2 = subprocess.run(
        [
            "/usr/bin/sandbox-exec",
            "-p",
            profile,
            sys.executable,
            "-c",
            "open('/tmp/sandbox_escape_test.txt', 'w').write('x')",
        ],
        capture_output=True,
        text=True,
    )
    tail2 = (r2.stderr or r2.stdout).strip().splitlines()[-1] if (r2.stderr or r2.stdout).strip() else ""
    print(f"内核拦写 /tmp -> code={r2.returncode} | {tail2}")


if __name__ == "__main__":
    main()
