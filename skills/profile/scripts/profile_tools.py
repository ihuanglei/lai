"""Dedicated profile skill tools for managing `.lai/LAI.md`, `.lai/AGENTS.md`, and `.lai/MEMORY.md`."""

from __future__ import annotations

import datetime
import re
import shutil
from pathlib import Path
from typing import Any

from core.session import (
    append_local_memory,
    ensure_profile_files,
    load_agents_rules,
    load_lai_profile,
    load_memory_text,
    parse_frontmatter,
)

_FRONTMATTER_BLOCK_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)
_MAX_NAME_LEN = 40


def _backup_if_exists(path: Path) -> str | None:
    """Create a timestamped backup under `.lai/.backups/` before modifying an existing profile file."""
    if not path.is_file():
        return None
    backups_dir = path.parent / ".backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = backups_dir / f"{path.name}.{ts}.bak"
    seq = 1
    while dest.exists():
        dest = backups_dir / f"{path.name}.{ts}_{seq}.bak"
        seq += 1
    shutil.copy2(path, dest)
    return f".backups/{dest.name}"


def _read_lai_parts() -> tuple[Path, list[tuple[str, str]], str]:
    """Read `LAI.md` returning (path, ordered frontmatter pairs, markdown body)."""
    lai_path, _ = ensure_profile_files()
    raw = lai_path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
    m = _FRONTMATTER_BLOCK_RE.match(raw)
    if not m:
        return lai_path, [], raw.strip()

    pairs: list[tuple[str, str]] = []
    for line in m.group(1).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        pairs.append((k.strip(), v.strip().strip("'\"")))
    return lai_path, pairs, m.group(2).strip()


def _render_lai_md(pairs: list[tuple[str, str]], body: str) -> str:
    """Render `LAI.md` with clean YAML frontmatter and markdown body."""
    fm_lines = ["---"]
    for k, v in pairs:
        # Quote values containing YAML-significant characters
        if any(ch in v for ch in (":", "#", "{", "}", "[", "]", "\n")) or v != v.strip():
            safe_v = v.replace('"', '\\"')
            fm_lines.append(f'{k}: "{safe_v}"')
        else:
            fm_lines.append(f"{k}: {v}")
    fm_lines.append("---")
    fm_block = "\n".join(fm_lines)
    clean_body = body.strip()
    return f"{fm_block}\n\n{clean_body}\n" if clean_body else f"{fm_block}\n"


def _sanitize_name(raw_name: str) -> str:
    cleaned = re.sub(r"[\r\n]+", " ", str(raw_name or "")).strip().strip("'\"")
    if not cleaned:
        raise ValueError("助手名称不能为空。")
    if len(cleaned) > _MAX_NAME_LEN:
        raise ValueError(f"助手名称过长（最多 {_MAX_NAME_LEN} 个字符）。")
    return cleaned


def profile_get(target: str = "all") -> dict[str, Any]:
    """Read current assistant name, `LAI.md`, `AGENTS.md`, and/or `MEMORY.md`."""
    choice = str(target or "all").strip().lower()
    if choice not in ("all", "lai", "agents", "memory"):
        return {"error": f"不支持的 target: {target}（可选: all / lai / agents / memory）"}

    lai_path, assistant_name, lai_body = load_lai_profile()
    result: dict[str, Any] = {"assistant_name": assistant_name}

    if choice in ("all", "lai"):
        result["lai"] = {
            "file": lai_path.name,
            "chars": len(lai_body),
            "content": lai_body,
        }
    if choice in ("all", "agents"):
        agents_path, agents_text = load_agents_rules()
        result["agents"] = {
            "file": agents_path.name,
            "chars": len(agents_text),
            "content": agents_text,
        }
    if choice in ("all", "memory"):
        mem_path, mem_text = load_memory_text()
        result["memory"] = {
            "file": mem_path.name,
            "chars": len(mem_text),
            "content": mem_text,
        }
    return result


def profile_set_name(name: str) -> dict[str, Any]:
    """Atomically update `name:` in `.lai/LAI.md` YAML frontmatter without altering persona content."""
    new_name = _sanitize_name(name)
    lai_path, _ = ensure_profile_files()

    from core.fs import atomic_write_text, file_lock

    with file_lock(lai_path.with_suffix(".lock")):
        lai_path, pairs, body = _read_lai_parts()
        old_name = "LAI"
        updated_pairs: list[tuple[str, str]] = []
        found_name = False
        for k, v in pairs:
            if k.lower() == "name":
                old_name = v or "LAI"
                updated_pairs.append(("name", new_name))
                found_name = True
            else:
                updated_pairs.append((k, v))
        if not found_name:
            updated_pairs.insert(0, ("name", new_name))
        backup = _backup_if_exists(lai_path)
        atomic_write_text(lai_path, _render_lai_md(updated_pairs, body))
    return {
        "status": "updated",
        "file": lai_path.name,
        "old_name": old_name,
        "new_name": new_name,
        "backup": backup,
    }


def profile_update_persona(content: str, mode: str = "append") -> dict[str, Any]:
    """Append to or replace the persona body of `.lai/LAI.md` while preserving `name:` frontmatter."""
    text = str(content or "").strip()
    if not text:
        return {"error": "content 不能为空。"}
    mode_norm = str(mode or "append").strip().lower()
    if mode_norm not in ("append", "replace"):
        return {"error": f"不支持的 mode: {mode}（可选: append / replace）"}

    # Strip accidental frontmatter if the model passed a full LAI.md document
    in_meta, clean_text = parse_frontmatter(text)
    if not clean_text:
        return {"error": "人设正文不能为空。"}

    lai_path, _ = ensure_profile_files()
    from core.fs import atomic_write_text, file_lock

    with file_lock(lai_path.with_suffix(".lock")):
        lai_path, pairs, old_body = _read_lai_parts()
        current_name = next((v for k, v in pairs if k.lower() == "name" and v), "LAI")
        if not any(k.lower() == "name" for k, _ in pairs):
            pairs.insert(0, ("name", in_meta.get("name") or current_name))

        if mode_norm == "append":
            addition = clean_text
            if not addition.startswith(("#", "-", "*", "1.", "2.", "3.")):
                addition = f"- {addition}"
            new_body = f"{old_body}\n\n{addition}" if old_body else addition
        else:
            new_body = clean_text

        backup = _backup_if_exists(lai_path)
        atomic_write_text(lai_path, _render_lai_md(pairs, new_body))
    return {
        "status": "updated",
        "mode": mode_norm,
        "file": lai_path.name,
        "assistant_name": current_name,
        "chars": len(new_body),
        "backup": backup,
    }


def profile_update_rules(content: str, mode: str = "append") -> dict[str, Any]:
    """Append to or replace general working rules in `.lai/AGENTS.md`."""
    text = str(content or "").strip()
    if not text:
        return {"error": "content 不能为空。"}
    mode_norm = str(mode or "append").strip().lower()
    if mode_norm not in ("append", "replace"):
        return {"error": f"不支持的 mode: {mode}（可选: append / replace）"}

    _, agents_path = ensure_profile_files()
    from core.fs import atomic_write_text, file_lock

    with file_lock(agents_path.with_suffix(".lock")):
        old_text = agents_path.read_text(encoding="utf-8", errors="replace").strip()
        if mode_norm == "append":
            addition = text
            if not addition.startswith(("#", "-", "*", "1.", "2.", "3.")):
                addition = f"- {addition}"
            new_text = f"{old_text}\n{addition}\n" if old_text else f"# Agent Working Rules\n\n{addition}\n"
        else:
            new_text = text.rstrip() + "\n"
        backup = _backup_if_exists(agents_path)
        atomic_write_text(agents_path, new_text)
    return {
        "status": "updated",
        "mode": mode_norm,
        "file": agents_path.name,
        "chars": len(new_text.strip()),
        "backup": backup,
    }


def profile_add_memory(content: str) -> dict[str, Any]:
    """Append a long-term business fact or preference entry to `.lai/MEMORY.md`."""
    text = str(content or "").strip()
    if not text:
        return {"error": "content 不能为空。"}
    mem_path = append_local_memory(text)
    total_chars = len(mem_path.read_text(encoding="utf-8", errors="replace"))
    return {
        "status": "saved",
        "file": mem_path.name,
        "total_chars": total_chars,
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "profile_get",
        "label": "读取助手配置",
        "label_arg": "target",
        "description": "读取当前助手名称、人设（LAI.md）、通用工作守则（AGENTS.md）与长期记忆（MEMORY.md）。",
        "requires_confirm": False,
        "parameters": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["all", "lai", "agents", "memory"],
                    "description": "要读取的范围，默认 all",
                }
            },
        },
        "handler": profile_get,
    },
    {
        "name": "profile_set_name",
        "label": "修改助手名称",
        "label_arg": "name",
        "description": "原子修改当前助手的显示名称（仅更新 LAI.md 的 name 字段，不改动人设正文），改完立刻生效。",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "新的助手显示名称（如 小磊、Jarvis、LAI）",
                }
            },
            "required": ["name"],
        },
        "handler": profile_set_name,
    },
    {
        "name": "profile_update_persona",
        "label": "更新助手人设",
        "label_arg": "mode",
        "description": "补充或重写助手人设与说话风格（LAI.md 正文，自动保留 name 字段），改完立刻生效。",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "要补充的人设/风格描述（append 模式）或完整新正文（replace 模式）",
                },
                "mode": {
                    "type": "string",
                    "enum": ["append", "replace"],
                    "description": "append 为追加（默认），replace 为重写正文",
                },
            },
            "required": ["content"],
        },
        "handler": profile_update_persona,
    },
    {
        "name": "profile_update_rules",
        "label": "更新工作守则",
        "label_arg": "mode",
        "description": "向跨会话通用工作守则（AGENTS.md）追加或更新规则，改完立刻生效。",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "要追加的规则条目（append 模式）或完整新守则（replace 模式）",
                },
                "mode": {
                    "type": "string",
                    "enum": ["append", "replace"],
                    "description": "append 为追加（默认），replace 为整体替换",
                },
            },
            "required": ["content"],
        },
        "handler": profile_update_rules,
    },
    {
        "name": "profile_add_memory",
        "label": "写入长期记忆",
        "description": "将长期业务事实、口径或个人偏好追加保存到 MEMORY.md，改完立刻生效。",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "要长期记住的简洁事实或偏好说明（禁止包含密码/密钥）",
                }
            },
            "required": ["content"],
        },
        "handler": profile_add_memory,
    },
]
