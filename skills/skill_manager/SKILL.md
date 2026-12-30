---
name: skill_manager
title: 外部技能安装与管理
description: 安装、查看或卸载来自本地目录、.zip 压缩包或 GitHub 链接的外部 Skill（安装至 .lai/skills/）
entry: scripts/skill_manager_tools.py
enabled: true
confirm: true
---

# 外部技能安装与管理（skill_manager）

当用户要求**安装、查看或卸载外部 Skill**（例如提供本地目录路径、`.zip` 压缩包或 GitHub 仓库/子目录链接）时，使用本技能：

1. **查看已安装技能**：调用 `skill_list()`（只读免确认），查看 `.lai/skills/` 下已安装的外部技能及来源。
2. **安装外部技能**：调用 `skill_install(source=..., overwrite=...)`（需用户审批确认）。
   - `source` 支持本地目录、`.zip` 路径、GitHub 仓库或 `/tree/<branch>/<subpath>` 子目录链接。
   - 若返回结果包含 `dependency_commands`（依赖安装命令），**必须原样清晰地贴给用户自行在终端核对并执行**，不要假装已经安装了依赖。
   - 若返回结果提示含未声明 `entry:` 的外部脚本，告知用户该技能已作为纯指令型技能安全加载（脚本不会自动执行）。
3. **卸载外部技能**：调用 `skill_remove(name=...)`（仅可卸载 `.lai/skills/` 下的用户技能，内置技能不可卸载）。
