"""Local Markdown-backed TODO manager stored at `.lai/TODO.md` (stdlib-only)."""

from __future__ import annotations

import datetime
import os
import re
from pathlib import Path
from typing import Any

from core.workspace import get_workspace_dir

TODO_HEADER = "# Local TODOs\n"
_VALID_PRIORITIES = ("P1", "P2", "P3")

# Example line:
# - [ ] #1 [P1] [due: 2026-12-26] Submit annual summary #work #urgent
# - [x] #2 [P2] Buy coffee beans (done: 2026-12-24)
_TODO_LINE_RE = re.compile(
    r"^\s*-\s+\[(?P<mark>[ xX])\]\s+"
    r"(?:#(?P<id>\d+)\s+)?"
    r"(?:\[(?P<prio>P[123])\]\s+)?"
    r"(?:\[due:\s*(?P<due>\d{4}-\d{2}-\d{2})\]\s+)?"
    r"(?P<rest>.+?)\s*$"
)
_DONE_DATE_RE = re.compile(r"\s*\(done:\s*(\d{4}-\d{2}-\d{2})\)\s*$")
_TAG_RE = re.compile(r"(?:^|\s)#([^\W\d_][\w\u4e00-\u9fff-]*)")


class TodoItem:
    def __init__(
        self,
        id: int,
        title: str,
        done: bool = False,
        priority: str = "P2",
        due: str = "",
        done_date: str = "",
        tags: list[str] | None = None,
    ) -> None:
        self.id = id
        self.title = title
        self.done = done
        self.priority = priority
        self.due = due
        self.done_date = done_date
        self.tags = list(tags) if tags else []


def get_todo_file() -> Path:
    return get_workspace_dir() / "TODO.md"


def _normalize_priority(raw: str) -> str:
    p = (raw or "P2").strip().upper()
    if p in ("HIGH", "高", "1", "P1"):
        return "P1"
    if p in ("LOW", "低", "3", "P3"):
        return "P3"
    return p if p in _VALID_PRIORITIES else "P2"


def _normalize_due(raw: str) -> str:
    clean = (raw or "").strip()
    if not clean:
        return ""
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.datetime.strptime(clean, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"截止日期格式无效: `{raw}`，请使用 YYYY-MM-DD。")


def _normalize_tags(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    tokens = re.split(r"[\s,，]+", raw.strip())
    out: list[str] = []
    for tok in tokens:
        t_clean = tok.lstrip("#").strip()
        if t_clean and t_clean not in out:
            out.append(t_clean)
    return out


def _load_todos(path: Path) -> list[TodoItem]:
    if not path.is_file():
        return []
    items: list[TodoItem] = []
    used_ids: set[int] = set()
    next_fallback_id = 1

    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = _TODO_LINE_RE.match(line)
        if not m:
            continue
        raw_id = m.group("id")
        if raw_id is not None:
            tid = int(raw_id)
        else:
            while next_fallback_id in used_ids:
                next_fallback_id += 1
            tid = next_fallback_id
        used_ids.add(tid)
        next_fallback_id = max(next_fallback_id, tid + 1)

        done = m.group("mark").lower() == "x"
        prio = m.group("prio") or "P2"
        due = m.group("due") or ""
        rest = m.group("rest").strip()

        done_date = ""
        dm = _DONE_DATE_RE.search(rest)
        if dm:
            done_date = dm.group(1)
            rest = rest[: dm.start()].strip()

        tags = _TAG_RE.findall(rest)
        title = _TAG_RE.sub("", rest).strip()

        items.append(
            TodoItem(
                id=tid,
                title=title or rest,
                done=done,
                priority=prio,
                due=due,
                done_date=done_date,
                tags=tags,
            )
        )
    return items


def _format_todo_line(item: TodoItem) -> str:
    mark = "x" if item.done else " "
    parts = [f"- [{mark}] #{item.id} [{item.priority}]"]
    if item.due:
        parts.append(f"[due: {item.due}]")
    parts.append(item.title)
    if item.tags:
        parts.append(" ".join(f"#{tag}" for tag in item.tags))
    if item.done and item.done_date:
        parts.append(f"(done: {item.done_date})")
    return " ".join(parts)


def _save_todos(path: Path, items: list[TodoItem]) -> None:
    from core.fs import atomic_write_text

    path.parent.mkdir(parents=True, exist_ok=True)
    preserved_extra: list[str] = []
    if path.is_file():
        header_lines = set(TODO_HEADER.splitlines())
        for raw_ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if _TODO_LINE_RE.match(raw_ln):
                continue
            if raw_ln in header_lines:
                continue
            if raw_ln.strip():
                preserved_extra.append(raw_ln)
    lines = [TODO_HEADER]
    if preserved_extra:
        lines.extend(preserved_extra)
        lines.append("")
    for item in items:
        lines.append(_format_todo_line(item))
    content = "\n".join(lines).rstrip() + "\n"
    atomic_write_text(path, content)


def _serialize_item(item: TodoItem, today: datetime.date) -> dict[str, Any]:
    due_status = ""
    if item.due and not item.done:
        try:
            due_dt = datetime.date.fromisoformat(item.due)
            diff = (due_dt - today).days
            if diff < 0:
                due_status = f"已逾期 {-diff} 天"
            elif diff == 0:
                due_status = "今日到期"
            else:
                due_status = f"剩余 {diff} 天"
        except ValueError:
            pass
    return {
        "id": item.id,
        "title": item.title,
        "done": item.done,
        "priority": item.priority,
        "due": item.due,
        "due_status": due_status,
        "tags": item.tags,
        "done_date": item.done_date,
    }


def todo_list(status: str = "open", tag: str = "") -> dict[str, Any]:
    """List local TODO items filtered by status (`open` | `done` | `all`) and optional tag."""
    path = get_todo_file()
    items = _load_todos(path)
    today = datetime.date.today()

    st = (status or "open").strip().lower()
    if st not in ("open", "done", "all"):
        st = "open"
    tag_filter = (tag or "").lstrip("#").strip().lower()

    filtered: list[TodoItem] = []
    for item in items:
        if st == "open" and item.done:
            continue
        if st == "done" and not item.done:
            continue
        if tag_filter and not any(t_item.lower() == tag_filter for t_item in item.tags):
            continue
        filtered.append(item)

    # Sort open tasks by priority (P1 -> P2 -> P3), then earliest due date, then id
    prio_rank = {"P1": 0, "P2": 1, "P3": 2}
    filtered.sort(
        key=lambda it: (
            1 if it.done else 0,
            prio_rank.get(it.priority, 1),
            it.due or "9999-99-99",
            it.id,
        )
    )

    return {
        "file": str(path),
        "status_filter": st,
        "tag_filter": tag_filter,
        "open_count": sum(1 for it in items if not it.done),
        "done_count": sum(1 for it in items if it.done),
        "items": [_serialize_item(it, today) for it in filtered],
    }


def todo_add(
    title: str,
    due: str = "",
    priority: str = "P2",
    tags: str = "",
) -> dict[str, Any]:
    """Add a new local TODO item to `.lai/TODO.md`."""
    clean_title = re.sub(r"[\r\n]+", " ", (title or "")).strip()
    if not clean_title:
        raise ValueError("待办内容不能为空。")

    from core.fs import file_lock

    path = get_todo_file()
    with file_lock(path.with_suffix(".lock")):
        items = _load_todos(path)
        next_id = max((it.id for it in items), default=0) + 1

        # Extract any inline #tags from the title and merge with explicit `tags`
        inline_tags = _TAG_RE.findall(clean_title)
        stripped_body = _TAG_RE.sub("", clean_title).strip()
        clean_body = stripped_body or clean_title
        merged_tags = _normalize_tags(tags)
        for itag in inline_tags:
            if itag not in merged_tags:
                merged_tags.append(itag)
        # Avoid duplicating tags that remain verbatim in clean_body (e.g., tag-only titles)
        if not stripped_body:
            merged_tags = [tg for tg in merged_tags if f"#{tg}" not in clean_body]

        item = TodoItem(
            id=next_id,
            title=clean_body,
            done=False,
            priority=_normalize_priority(priority),
            due=_normalize_due(due),
            tags=merged_tags,
        )
        items.append(item)
        _save_todos(path, items)
    return {
        "status": "added",
        "file": str(path),
        "item": _serialize_item(item, datetime.date.today()),
    }


def todo_complete(task_id: int, done: bool = True) -> dict[str, Any]:
    """Mark a TODO item as done (or reopen it if `done=False`)."""
    from core.fs import file_lock

    path = get_todo_file()
    with file_lock(path.with_suffix(".lock")):
        items = _load_todos(path)
        tid = int(task_id)
        target = next((it for it in items if it.id == tid), None)
        if target is None:
            raise LookupError(f"未找到编号为 #{tid} 的待办事项。")

        target.done = bool(done)
        target.done_date = datetime.date.today().isoformat() if target.done else ""
        _save_todos(path, items)
    return {
        "status": "completed" if target.done else "reopened",
        "file": str(path),
        "item": _serialize_item(target, datetime.date.today()),
    }


def todo_remove(task_id: int) -> dict[str, Any]:
    """Remove a TODO item by ID from `.lai/TODO.md`."""
    from core.fs import file_lock

    path = get_todo_file()
    with file_lock(path.with_suffix(".lock")):
        items = _load_todos(path)
        tid = int(task_id)
        target = next((it for it in items if it.id == tid), None)
        if target is None:
            raise LookupError(f"未找到编号为 #{tid} 的待办事项。")

        items = [it for it in items if it.id != tid]
        _save_todos(path, items)
    return {
        "status": "removed",
        "file": str(path),
        "removed_id": tid,
        "removed_title": target.title,
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "todo_list",
        "label": "查看待办",
        "description": "查看本地 .lai/TODO.md 中的待办事项列表，支持按状态（open/done/all）与标签筛选。",
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["open", "done", "all"],
                    "description": "筛选状态：open（未完成，默认）、done（已完成）、all（全部）",
                },
                "tag": {
                    "type": "string",
                    "description": "可选标签筛选（如 work、personal）",
                },
            },
            "required": [],
        },
        "handler": todo_list,
    },
    {
        "name": "todo_add",
        "label": "新增待办",
        "label_arg": "title",
        "description": "向本地 .lai/TODO.md 添加一条新的待办事项，支持截止日期、优先级（P1/P2/P3）和标签。",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "待办事项内容",
                },
                "due": {
                    "type": "string",
                    "description": "可选截止日期（YYYY-MM-DD）",
                },
                "priority": {
                    "type": "string",
                    "enum": ["P1", "P2", "P3"],
                    "description": "优先级：P1（高）、P2（中，默认）、P3（低）",
                },
                "tags": {
                    "type": "string",
                    "description": "可选标签，多个用逗号或空格分隔（如 work, report）",
                },
            },
            "required": ["title"],
        },
        "handler": todo_add,
    },
    {
        "name": "todo_complete",
        "label": "更新待办状态",
        "label_arg": "task_id",
        "description": "将指定编号的待办事项标记为已完成（或设 done=false 重新打开）。",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "integer",
                    "description": "待办事项编号（如 1、2）",
                },
                "done": {
                    "type": "boolean",
                    "description": "true 表示标为完成（默认），false 表示重新打开",
                },
            },
            "required": ["task_id"],
        },
        "handler": todo_complete,
    },
    {
        "name": "todo_remove",
        "label": "删除待办",
        "label_arg": "task_id",
        "description": "按编号从本地 .lai/TODO.md 删除一条待办事项。",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "integer",
                    "description": "要删除的待办事项编号",
                },
            },
            "required": ["task_id"],
        },
        "handler": todo_remove,
    },
]
