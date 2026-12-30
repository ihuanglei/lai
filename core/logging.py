"""Shared workspace log helpers (`.lai/logs/errors.log` and daily Markdown logs).

Kept as a low-level leaf module (zero session/engine/UI imports) so daemons,
schedulers, connectors, and UIs can write logs without pulling in `core.session`.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Iterator
from pathlib import Path

from core.fs import file_lock
from core.i18n import t
from core.workspace import get_workspace_dir


def get_logs_dir() -> Path:
    d = get_workspace_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_daily_log_file(date_str: str | None = None) -> Path:
    day = date_str or datetime.datetime.now().strftime("%Y-%m-%d")
    return get_logs_dir() / f"{day}.md"


def get_error_log_file() -> Path:
    return get_logs_dir() / "errors.log"


def append_error_log(context: str, error: str, tb: str = "") -> Path:
    """Append a timestamped error entry (with optional traceback) to `.lai/logs/errors.log`."""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    err_path = get_error_log_file()
    lines = [f"[{now_str}] ({context}) {error.strip()}"]
    if tb.strip():
        lines.append(tb.rstrip())
    lines.append("-" * 60)
    with file_lock(err_path.with_suffix(".lock")):
        with open(err_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return err_path


def append_daily_log(
    user_text: str,
    reply_text: str,
    elapsed: float,
    thought_text: str = "",
    tool_events: list[str] | None = None,
    assistant_name: str = "LAI",
    error_text: str = "",
) -> Path:
    """Append a completed or failed turn to the daily log file `.lai/logs/YYYY-MM-DD.md`."""
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    now_time = datetime.datetime.now().strftime("%H:%M:%S")
    log_path = get_daily_log_file(today)

    body_parts: list[str] = [
        f"\n## {now_time}\n",
        f"{t('log.user')}\n\n{user_text.strip()}\n",
    ]
    if tool_events:
        body_parts.append(f"\n{t('log.tools')}\n")
        for ev in tool_events:
            body_parts.append(f"- {ev}\n")

    if thought_text.strip():
        body_parts.append(
            f"\n<details>\n<summary>{t('log.thinking_summary', chars=len(thought_text.strip()))}</summary>\n\n"
            f"{thought_text.strip()}\n\n</details>\n"
        )

    if error_text.strip():
        body_parts.append(f"\n{t('log.error')}\n\n```\n{error_text.strip()}\n```\n")
    else:
        body_parts.append(
            f"\n{t('log.assistant', name=assistant_name, elapsed=elapsed)}\n\n{reply_text.strip()}\n"
        )
    body_parts.append("\n---\n")

    with file_lock(log_path.with_suffix(".lock")):
        is_new = not log_path.is_file() or log_path.stat().st_size == 0
        prefix = f"{t('log.title', date=today)}\n" if is_new else ""
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(prefix + "".join(body_parts))
    return log_path


def iter_daily_log_entries(*, max_files: int = 14) -> Iterator[tuple[str, str]]:
    """Yield `(date_stem, entry_block)` tuples from recent daily Markdown logs."""
    logs_dir = get_workspace_dir() / "logs"
    if not logs_dir.is_dir():
        return
    log_files = sorted(
        (p for p in logs_dir.glob("????-??-??.md") if p.is_file()),
        reverse=True,
    )[: max(1, max_files)]
    for fpath in log_files:
        try:
            raw = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        sections = re.split(r"(?=^##\s+)", raw, flags=re.MULTILINE)
        for sec in sections:
            block = sec.strip()
            if block and not block.startswith("# "):
                yield fpath.stem, block
