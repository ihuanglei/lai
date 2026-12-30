"""Skill tools for cross-session long-term memory storage and hybrid retrieval."""

from __future__ import annotations

from typing import Any

from core.memory import VALID_CATEGORIES, default_memory_store


def memory_search(
    query: str,
    scope: str = "all",
    limit: int = 6,
) -> dict[str, Any]:
    """Search across structured long-term memories, MEMORY.md, daily logs, and saved sessions."""
    q = str(query or "").strip()
    if not q:
        return {"error": "query 不能为空"}
    sc = str(scope or "all").strip().lower()
    if sc not in ("all", "memories", "logs", "sessions"):
        return {"error": f"不支持的 scope: {scope}（可选: all / memories / logs / sessions）"}
    top_k = max(1, min(20, int(limit or 6)))
    hits = default_memory_store.search(q, scope=sc, limit=top_k)
    return {
        "query": q,
        "scope": sc,
        "count": len(hits),
        "hits": [h.to_dict() for h in hits],
    }


def memory_list(
    category: str = "",
    pinned_only: bool = False,
    limit: int = 20,
) -> dict[str, Any]:
    """List saved structured long-term memory items."""
    cat = str(category or "").strip().lower()
    if cat and cat not in VALID_CATEGORIES:
        return {"error": f"不支持的 category: {category}（可选: {', '.join(VALID_CATEGORIES)}）"}
    top_k = max(1, min(100, int(limit or 20)))
    items = default_memory_store.list_items(
        category=cat,
        pinned_only=bool(pinned_only),
        limit=top_k,
    )
    return {
        "total": default_memory_store.count(),
        "returned": len(items),
        "items": [it.to_dict() for it in items],
    }


def memory_save(
    content: str,
    category: str = "fact",
    tags: list[str] | str | None = None,
    pinned: bool = False,
) -> dict[str, Any]:
    """Save a durable long-term memory entry (with automatic near-duplicate merge)."""
    try:
        item, created = default_memory_store.add(
            content,
            category=category,
            tags=tags,
            pinned=bool(pinned),
            source="agent",
        )
    except ValueError as exc:
        return {"error": str(exc)}
    return {
        "status": "created" if created else "merged_existing",
        "item": item.to_dict(),
    }


def memory_update(
    memory_id: str,
    content: str | None = None,
    category: str | None = None,
    tags: list[str] | str | None = None,
    pinned: bool | None = None,
) -> dict[str, Any]:
    """Update an existing long-term memory item by ID."""
    try:
        item = default_memory_store.update(
            memory_id,
            content=content,
            category=category,
            tags=tags,
            pinned=pinned,
        )
    except ValueError as exc:
        return {"error": str(exc)}
    if item is None:
        return {"error": f"未找到记忆 ID: {memory_id}"}
    return {"status": "updated", "item": item.to_dict()}


def memory_delete(memory_id: str) -> dict[str, Any]:
    """Delete a long-term memory item by ID."""
    deleted = default_memory_store.delete(memory_id)
    if not deleted:
        return {"error": f"未找到记忆 ID: {memory_id}"}
    return {"status": "deleted", "id": memory_id}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory_search",
        "label": "检索长期记忆",
        "label_arg": "query",
        "requires_confirm": False,
        "description": "按关键词检索跨会话长期记忆库、MEMORY.md、历史每日日志及历史会话。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要检索的中文/英文关键词或自然语言问题",
                },
                "scope": {
                    "type": "string",
                    "enum": ["all", "memories", "logs", "sessions"],
                    "description": "检索范围，默认 all（全部来源）",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回条数上限（1-20，默认 6）",
                },
            },
            "required": ["query"],
        },
        "handler": memory_search,
    },
    {
        "name": "memory_list",
        "label": "查看长期记忆列表",
        "label_arg": "category",
        "requires_confirm": False,
        "description": "列出已沉淀的结构化长期记忆条目（可按分类或置顶过滤）。",
        "parameters": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": ["", *VALID_CATEGORIES],
                    "description": "按分类筛选（留空表示全部）",
                },
                "pinned_only": {
                    "type": "boolean",
                    "description": "是否仅显示置顶记忆",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回条数上限（默认 20）",
                },
            },
        },
        "handler": memory_list,
    },
    {
        "name": "memory_save",
        "label": "保存长期记忆",
        "label_arg": "category",
        "requires_confirm": False,
        "description": "将长期有效的业务口径、事实、决策或个人偏好保存到本地长期记忆库（自动去重，禁止保存密钥/密码）。",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "简洁、自包含的记忆正文（禁止包含密码/API Key/连接串）",
                },
                "category": {
                    "type": "string",
                    "enum": list(VALID_CATEGORIES),
                    "description": "记忆分类：fact / preference / decision / domain / project",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "便于检索的关键词标签列表（如 ['his', '到院人数']）",
                },
                "pinned": {
                    "type": "boolean",
                    "description": "是否置顶常驻 System Prompt（仅高频核心规则设为 true，默认 false）",
                },
            },
            "required": ["content"],
        },
        "handler": memory_save,
    },
    {
        "name": "memory_update",
        "label": "更新长期记忆",
        "label_arg": "memory_id",
        "requires_confirm": True,
        "description": "按 ID 修改已有长期记忆的正文、分类、标签或置顶状态。",
        "parameters": {
            "type": "object",
            "properties": {
                "memory_id": {
                    "type": "string",
                    "description": "要修改的记忆 ID（如 mem_1a2b3c）",
                },
                "content": {"type": "string", "description": "新的正文（可选）"},
                "category": {
                    "type": "string",
                    "enum": list(VALID_CATEGORIES),
                    "description": "新的分类（可选）",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "新的标签列表（可选）",
                },
                "pinned": {"type": "boolean", "description": "是否置顶（可选）"},
            },
            "required": ["memory_id"],
        },
        "handler": memory_update,
    },
    {
        "name": "memory_delete",
        "label": "删除长期记忆",
        "label_arg": "memory_id",
        "requires_confirm": True,
        "description": "按 ID 删除过时或错误的长期记忆。",
        "parameters": {
            "type": "object",
            "properties": {
                "memory_id": {
                    "type": "string",
                    "description": "要删除的记忆 ID（如 mem_1a2b3c）",
                },
            },
            "required": ["memory_id"],
        },
        "handler": memory_delete,
    },
]
