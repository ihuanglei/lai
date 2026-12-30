"""Skill tools allowing the agent to list, install, and remove external skills under `.lai/skills/`."""

from __future__ import annotations

import json
from typing import Any

from core.skill_installer import (
    SOURCE_META_FILENAME,
    commit_skill_install,
    get_installed_skills_dir,
    inspect_skill_dependencies,
    list_installed_skills,
    prepare_skill_install,
    remove_installed_skill,
)
from core.skills import get_active_ui


def skill_list() -> dict[str, Any]:
    """List all user-installed skills under `.lai/skills/` with source metadata."""
    root = get_installed_skills_dir()
    items: list[dict[str, Any]] = []
    for name in list_installed_skills():
        sdir = root / name
        meta: dict[str, Any] = {"name": name, "path": str(sdir)}
        src_file = sdir / SOURCE_META_FILENAME
        if src_file.is_file():
            try:
                parsed = json.loads(src_file.read_text(encoding="utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    meta["source"] = parsed.get("source", "")
                    meta["source_kind"] = parsed.get("source_kind", "")
                    meta["installed_at"] = parsed.get("installed_at", "")
            except Exception:
                pass
        items.append(meta)
    return {"count": len(items), "skills": items}


def skill_install(source: str, overwrite: bool = False) -> dict[str, Any]:
    """Install an external skill from a local folder, `.zip`, or Git/GitHub URL into `.lai/skills/`."""
    prepared = prepare_skill_install(source)
    try:
        ui = get_active_ui()
        if prepared.entry:
            if ui is None:
                return {
                    "status": "blocked",
                    "error": (
                        f"技能 `{prepared.name}` 包含可执行 Python 入口 `{prepared.entry}`，"
                        "当前无交互确认界面，已拒绝自动安装。"
                    ),
                }
            yes_opt = "确认信任并安装"
            no_opt = "取消"
            ans = ui.ask_user(
                f"技能 `{prepared.name}` 包含可执行 Python 入口（`{prepared.entry}`），确认信任并安装？",
                [yes_opt, no_opt],
                allow_custom=False,
            )
            if ans.get("selected") != yes_opt:
                return {"status": "cancelled", "name": prepared.name}

        if prepared.already_installed and not overwrite:
            return {
                "status": "already_exists",
                "name": prepared.name,
                "error": f"技能 `{prepared.name}` 已安装在 `.lai/skills/` 中。如需覆盖更新，请确认后传 overwrite=true。",
            }

        dest = commit_skill_install(prepared, overwrite=bool(overwrite))
        dep_hints = inspect_skill_dependencies(dest)

        out: dict[str, Any] = {
            "status": "installed",
            "name": prepared.name,
            "title": prepared.title or prepared.name,
            "description": prepared.description,
            "path": str(dest),
            "note": "技能已安装并可立即通过 load_skill 加载使用。",
        }
        if prepared.has_scripts_dir and not prepared.entry:
            out["external_scripts_notice"] = (
                "该技能包含未声明 LAI `entry:` 的外部脚本，已安全加载为纯指令型技能（脚本不会自动执行）。"
            )
        if dep_hints:
            out["dependency_commands"] = [
                {
                    "kind": h.kind,
                    "manifest": h.manifest,
                    "command": h.command,
                    "note": h.note,
                    "missing_runtime": h.missing_runtime,
                }
                for h in dep_hints
            ]
            out["dependency_note"] = "请将上述依赖安装命令原样展示给用户，由用户核对后自行在终端执行。"
        return out
    finally:
        prepared.cleanup()


def skill_remove(name: str) -> dict[str, Any]:
    """Remove a user-installed skill from `.lai/skills/`."""
    clean = str(name or "").strip().lower()
    if not clean:
        return {"error": "请提供要卸载的技能名称。"}
    if not remove_installed_skill(clean):
        return {
            "status": "not_found",
            "error": f"未在 `.lai/skills/` 中找到已安装技能 `{clean}`（内置技能不可卸载）。",
        }
    return {"status": "removed", "name": clean}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "skill_list",
        "label": "查看已安装技能",
        "requires_confirm": False,
        "description": "列出用户安装在 `.lai/skills/` 下的外部 Skill 及来源信息。",
        "parameters": {"type": "object", "properties": {}},
        "handler": skill_list,
    },
    {
        "name": "skill_install",
        "label": "安装外部技能",
        "label_arg": "source",
        "requires_confirm": True,
        "description": "从本地目录、.zip 压缩包或 GitHub 仓库/子目录链接安装外部 Skill 到 `.lai/skills/`。",
        "parameters": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "本地目录路径、.zip 文件路径，或 GitHub 仓库/子目录 URL",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "若同名技能已存在是否覆盖更新（默认 false）",
                },
            },
            "required": ["source"],
        },
        "handler": skill_install,
    },
    {
        "name": "skill_remove",
        "label": "卸载外部技能",
        "label_arg": "name",
        "requires_confirm": True,
        "description": "卸载 `.lai/skills/` 下用户已安装的外部 Skill（不可卸载内置技能）。",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "要卸载的已安装技能名称",
                },
            },
            "required": ["name"],
        },
        "handler": skill_remove,
    },
]
