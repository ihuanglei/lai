---
name: todo
title: 本地待办
description: 在全局 ~/.lai/TODO.md 中管理个人待办事项与截止日期（支持新增、查看、勾选完成与删除，纯本地隐私存储）
entry: scripts/todo_tools.py
enabled: true
confirm: false
eager: true
---

# 本地待办与备忘技能（todo）

当用户要求**记一条待办/提醒、查看未完成任务、按优先级或标签筛选待办、将某项任务标记为完成、重新打开或删除待办**时，使用本技能：

1. **查看待办**：调用 `todo_list(status="open" | "done" | "all", tag=...)`，展示清晰的任务编号 `#ID`、优先级、截止日期（标出已逾期/今日到期）与标题。
2. **新增待办**：调用 `todo_add(title=..., due="YYYY-MM-DD", priority="P1"|"P2"|"P3", tags=...)`。如果用户说了“明天/周五/下周一”等相对日期，请结合系统提示中的当前本地日期换算成 `YYYY-MM-DD` 填入 `due`。
3. **标记完成 / 重开**：调用 `todo_complete(task_id=..., done=True|False)`。如果用户只说了任务内容没说编号，先调用 `todo_list()` 找到对应 `#ID` 再更新。
4. **删除待办**：调用 `todo_remove(task_id=...)` 移除误建或不再需要的待办。
5. **隐私保护**：待办数据以纯 Markdown 保存在全局 `~/.lai/TODO.md`，绝不将密码、Token 或私钥写入待办内容。
