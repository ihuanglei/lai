"""Scheduled reminder & recurring task tools backed by `~/.lai/schedules.json` and `lai-daemon`."""

from __future__ import annotations

import os
from typing import Any

from core.pipe_daemon import daemon_rpc
from core.scheduler import add_schedule, get_schedules_file, list_schedules, remove_schedule


def schedule_list() -> dict[str, Any]:
    """List all saved scheduled reminders and recurring tasks."""
    items = list_schedules(include_disabled=True)
    return {
        "file": str(get_schedules_file()),
        "active_count": sum(1 for it in items if it.get("enabled", True)),
        "items": items,
    }


def schedule_add(
    kind: str = "once",
    when: str = "",
    message: str = "",
    action: str = "notify",
    platform: str = "feishu",
    target: str = "",
    label: str = "",
    delay_minutes: int | None = None,
) -> dict[str, Any]:
    """Create a one-shot or recurring scheduled task and ensure the daemon scheduler is running."""
    entry = add_schedule(
        kind=kind,
        when=when,
        message=message,
        action=action,
        platform=platform,
        target=target,
        label=label,
        delay_minutes=delay_minutes,
    )
    # Best-effort ensure the unified daemon scheduler service is running
    sess = os.getenv("LAI_SESSION", "lai").strip() or "lai"
    daemon_running = False
    try:
        resp = daemon_rpc(
            sess,
            {"cmd": "svc_start", "name": "scheduler"},
            auto_start=True,
            timeout=3.0,
        )
        daemon_running = bool(resp and resp.get("status") in ("started", "already_running"))
    except Exception:
        pass
    return {
        "status": "added",
        "scheduler_running": daemon_running,
        "task": entry,
    }


def schedule_remove(task_id: int) -> dict[str, Any]:
    """Remove a scheduled task by ID."""
    removed = remove_schedule(int(task_id))
    if removed is None:
        raise LookupError(f"未找到编号为 #{task_id} 的定时任务。")
    return {
        "status": "removed",
        "removed_id": int(task_id),
        "removed_label": removed.get("label", ""),
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "schedule_list",
        "label": "查看定时任务",
        "description": "列出全局 ~/.lai/schedules.json 中所有一次性提醒和周期定时任务。",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
        "handler": schedule_list,
    },
    {
        "name": "schedule_add",
        "label": "新增定时任务",
        "label_arg": ("when", "delay_minutes"),
        "description": (
            "新增定时提醒或周期任务，到点推送到飞书等聊天通道。"
            "相对时间（如“1分钟后”“30分钟后”）直接传 delay_minutes（整数分钟，自动按本地当前时间计算）；"
            "固定时间传 kind='once'+when='YYYY-MM-DD HH:MM' 或 kind='daily'|'weekdays'+when='HH:MM'。"
            "若需要到点查天气/查待办再发（如“1分钟后把上海天气发给我”），传 action='agent'！"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["once", "daily", "weekdays"],
                    "description": "调度类型：once（一次性，默认）、daily（每天）、weekdays（周一至周五）",
                },
                "when": {
                    "type": "string",
                    "description": "固定触发时间：once 用 'YYYY-MM-DD HH:MM'；daily/weekdays 用 'HH:MM'（传了 delay_minutes 时可留空）",
                },
                "delay_minutes": {
                    "type": "integer",
                    "description": "相对延迟分钟数（如 1 表示 1 分钟后，30 表示半小时后）；适合“N分钟后提醒/发给我”",
                },
                "message": {
                    "type": "string",
                    "description": "action='notify' 时为提醒文本；action='agent' 时为到点要执行的完整提示词（如“查询上海天气并简明汇报”）",
                },
                "action": {
                    "type": "string",
                    "enum": ["notify", "agent"],
                    "description": "notify（纯文字直推，默认）或 agent（到点调用工具查天气/待办/数据后再推送）",
                },
                "platform": {
                    "type": "string",
                    "description": "推送目标聊天平台（默认 feishu）",
                },
                "target": {
                    "type": "string",
                    "description": "可选接收目标 ID；留空默认发给该平台白名单/最近交互用户本人",
                },
                "label": {
                    "type": "string",
                    "description": "可选简短标题",
                },
            },
            "required": ["message"],
        },
        "handler": schedule_add,
    },
    {
        "name": "schedule_remove",
        "label": "删除定时任务",
        "label_arg": "task_id",
        "description": "按编号删除一条定时提醒或周期任务。",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "integer",
                    "description": "定时任务编号（如 1、2）",
                },
            },
            "required": ["task_id"],
        },
        "handler": schedule_remove,
    },
]
