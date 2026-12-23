# Skills 官方目录规范（Progressive Disclosure）

遵循 Anthropic / Antigravity 官方 Agent Skill 目录结构，每个 Skill 放在 `skills/<skill_name>/` 下：

```text
skills/
└── <skill_name>/
    ├── SKILL.md          # 必需：YAML frontmatter + 完整操作指引
    ├── scripts/          # 可选：可执行脚本（由 SKILL.md 的 `entry` 字段声明入口）
    │   └── *.py
    ├── references/       # 可选：参考文档、表结构说明、接口文档等
    └── assets/           # 可选：模板或静态资源
```

## 渐进式动态加载原理

1. **启动阶段（零冗余 Token）**：`SkillRegistry` 只读取每个 `SKILL.md` 的 `name` 与 `description`，只向模型暴露一个轻量工具 `load_skill(skill_name)`；此时不会读取正文，也不会导入 `scripts/`。
2. **按需激活**：当你的提问匹配某项技能时，模型自动调用 `load_skill("<name>")`，本地引擎才动态读取完整 `SKILL.md` 正文并导入 `entry` 声明的工具函数，下一步模型即可直接调用这些工具。

## `SKILL.md` 模板

```markdown
---
name: my_skill
title: 我的业务技能
description: 一句话说明何时触发此技能（决定模型是否会调用 load_skill）
entry: scripts/my_tools.py
requires: db, excel
command: /mycmd
command_desc: 可选：注册到 `/` 命令菜单的简短说明
enabled: true
confirm: true
---

# 技能操作指引

在这里写清晰的操作步骤与安全规范。
```

- `name`：Skill 唯一机器标识（供模型在 `load_skill` 中调用，建议使用英文/下划线）。
- `title`（或 `display_name`）：可选，面向用户的友好展示名（任意语言）；加载技能过程、欢迎卡和 `/skills` 面板都会优先展示该名称，省略时自动回退到 `name`。
- `entry`：相对于当前 Skill 目录的 Python 入口路径（如 `scripts/db_tools.py`）；纯业务指令/组合技能可省略。
- `requires`：可选，逗号或空格分隔的依赖 Skill 名称（如 `db, credentials, excel`）；激活本 Skill 时会自动级联解锁所有依赖技能的工具与说明。
- `command` / `command_desc`：可选，若该 Skill 需要向 `/` 命令菜单贡献专属斜杠命令（并在入口模块导出 `COMMANDS = {"/mycmd": handler}`），在此声明即可懒加载。
- `enabled: false`：临时禁用该 Skill，无需删除目录。
- `confirm: true`：该 Skill 下的工具默认在本地执行前需要确认。

## `scripts/*.py` 工具模板

入口文件只需导出一个 `TOOLS` 列表（标准 OpenAI / Ollama Function Calling Schema）：

```python
def my_tool(keyword: str) -> dict:
    return {"keyword": keyword, "result": "..."}

TOOLS = [
    {
        "name": "my_tool",
        "label": "查询业务数据",          # 可选：折叠卡片展示的友好别名（展开后仍可见原始工具名和参数）
        "label_arg": "keyword",           # 可选：附加到别名括号里的关键参数名（支持 tuple 降级）
        "description": "工具用途说明",
        "requires_confirm": True,
        "interactive": False,             # 可选：若工具自身弹出交互框（如 ask_user / prompt_form），设为 True
        "parameters": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "查询关键词"},
            },
            "required": ["keyword"],
        },
        "handler": my_tool,
    }
]
```
