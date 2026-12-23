---
name: profile
title: 助手档案与记忆
description: 管理当前助手名称、人设风格（LAI.md）、跨会话通用工作守则（AGENTS.md）与长期业务记忆（MEMORY.md）
entry: scripts/profile_tools.py
enabled: true
confirm: true
---

# 助手档案、规则与长期记忆管理（profile）

当用户要求**改助手名字、调整说话风格/人设、新增或修改通用工作规则、记住长期偏好或业务口径**时，直接使用本技能（无需加载 `files`）：

1. **改名直达**：用户要求修改助手名称（如「以后叫你小磊」「改名叫 Jarvis」）时，直接调用 `profile_set_name(name=...)`，仅原子更新 `LAI.md` 的 YAML frontmatter 中的 `name:`，无需先读取全文。
2. **更新人设/风格**：用户要求调整语气、性格或职责定位时，调用 `profile_update_persona(content=..., mode="append" | "replace")`。默认用 `append` 补充；若要改写或删除旧风格，先调用 `profile_get(target="lai")` 查看现有正文后再 `replace`（工具会自动保留 `name:` frontmatter）。
3. **维护工作守则**：用户要求新增、修改或删除跨会话通用的工作/协作规则时，调用 `profile_update_rules(content=..., mode="append" | "replace")`。新增规则直接用 `append`；需修订或删除旧规则时先 `profile_get(target="agents")` 再 `replace`。
4. **沉淀长期记忆**：用户要求记住长期业务背景、表字段含义或个人偏好时，调用 `profile_add_memory(content=...)` 写入 `MEMORY.md`。
5. **严禁写入敏感信息**：绝不将密码、API Key、Token 或数据库连接串写入 `LAI.md`、`AGENTS.md` 或 `MEMORY.md`。
6. **即时生效**：每次写入完成后本地会自动备份原文件（覆盖前存至 `.backups/`）并立刻热重载，你在本轮接下来的回复中即可按新名称与新规则继续对话。
