---
name: memory
title: 跨会话长期记忆
description: 检索、沉淀、更新和清理跨会话长期记忆，以及回溯历史每日日志与历史会话中的过往结论和业务口径
entry: scripts/memory_tools.py
enabled: true
confirm: false
---

# 跨会话长期记忆与历史检索（memory）

当用户提到**“之前说过/上次查过/历史口径/记住这个/忘掉那条/我以前偏好什么”**，或你需要回溯跨会话的业务定义、历史结论与用户习惯时，使用本技能：

1. **先查后答**：需要回忆过往对话、历史日志或已沉淀的业务规则时，先调用 `memory_search(query=..., scope="all")`（默认跨长期记忆库、`MEMORY.md`、近 14 天每日日志、近 20 次历史会话检索，免确认）。
2. **结构化沉淀**：当用户要求长期记住某个事实、业务口径、决策或个人偏好时，调用 `memory_save(content=..., category=..., tags=..., pinned=...)`。
   - `category` 可选：`fact`（事实）、`preference`（偏好）、`decision`（决策）、`domain`（业务口径/表字段含义）、`project`（项目背景）。
   - 仅将**高频且几乎每轮都用得上**的核心偏好/口径设为 `pinned=True`（置顶记忆会常驻 System Prompt）；其余保持 `pinned=False`，系统会按相关性自动召回。
3. **更新与去重**：修改或置顶/取消置顶已有记忆时先用 `memory_list` 或 `memory_search` 获取 `memory_id`，再调用 `memory_update` 或 `memory_delete`。
4. **严禁存储敏感信息**：绝不将密码、API Key、Token 或数据库连接串写入长期记忆（系统会自动拦截）。
