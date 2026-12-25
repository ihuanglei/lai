---
name: scheduler
title: 定时提醒与任务调度
description: 在全局 ~/.lai/schedules.json 中创建与管理一次性提醒、每日或工作日定时任务，到点自动推送到飞书等聊天工具
entry: scripts/scheduler_tools.py
enabled: true
confirm: false
eager: true
---

# 定时提醒与任务调度技能（scheduler）

当用户要求**设定某个时间点的提醒（如“下午 2 点提醒我对接银行”）、设置每天/工作日定时推送（如“每天早上 9 点把上海天气和我的待办发到飞书”）、查看或取消定时任务**时，使用本技能：

1. **新增定时任务**：调用 `schedule_add(kind, when, message, action, platform="feishu", target="")`：
   - **一次性提醒**：`kind="once"`，`when="YYYY-MM-DD HH:MM"`（结合当前本地日期将“今天下午2点/明早9点”准确换算为 24 小时制）；
   - **周期任务**：`kind="daily"`（每天）或 `kind="weekdays"`（周一至周五），`when="HH:MM"`；
   - **选择动作**：
     - 纯文字提醒（如“对接银行”“开会”“喝水”）用 `action="notify"`（零算力消耗、准点直推飞书）；
     - 需要查询/汇总再推送（如“查上海天气和今日待办发给我”）用 `action="agent"`，把完整指令写在 `message` 里。
2. **查看定时任务**：调用 `schedule_list()` 列出编号 `#ID`、类型、时间、动作、状态与上次执行记录。
3. **删除/取消任务**：调用 `schedule_remove(task_id=...)`。若用户只说了内容没说编号，先 `schedule_list()` 找到对应 `#ID` 再删除。
4. **隐私保护**：绝不将密码、Token 或私钥写入定时任务内容。
