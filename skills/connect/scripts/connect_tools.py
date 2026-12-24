"""Platform-agnostic outbound chat messaging tools delegating to `connectors.manager` (`BaseConnector`)."""

from __future__ import annotations

from typing import Any

from connectors import manager as conn_mgr


def chat_list_connectors() -> dict[str, Any]:
    """List all registered chat connectors and whether their credentials are configured."""
    items = [conn_mgr.get_connector_status(spec.name) for spec in conn_mgr.list_connectors()]
    return {
        "connectors": [
            {
                "platform": it["platform"],
                "title": it["title"],
                "configured": it["configured"],
                "running": it["running"],
            }
            for it in items
        ]
    }


def chat_send_message(platform: str, text: str, target: str = "") -> dict[str, Any]:
    """Send a Markdown/text message via any configured connector implementing `BaseConnector`."""
    return conn_mgr.send_message(platform=platform, text=text, target=target)


def chat_send_file(platform: str, file_path: str, target: str = "") -> dict[str, Any]:
    """Send a local file via any configured connector implementing `BaseConnector`."""
    return conn_mgr.send_file(platform=platform, file_path=file_path, target=target)


TOOLS: list[dict[str, Any]] = [
    {
        "name": "chat_list_connectors",
        "label": "查看已连接平台",
        "description": "查看本地已注册与已配置凭证的聊天平台连接器（如 feishu）。",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
        "handler": chat_list_connectors,
    },
    {
        "name": "chat_send_message",
        "label": "发送聊天消息",
        "label_arg": "platform",
        "description": "通过已配置的聊天连接器（如 feishu）发送 Markdown/文本消息。target 留空默认发送给白名单中的用户本人。",
        "parameters": {
            "type": "object",
            "properties": {
                "platform": {
                    "type": "string",
                    "description": "目标聊天平台名（例如：feishu）",
                },
                "text": {
                    "type": "string",
                    "description": "要发送的消息正文（支持 Markdown）",
                },
                "target": {
                    "type": "string",
                    "description": "可选接收目标 ID（如飞书 open_id `ou_...` 或群聊 `oc_...`）；留空默认发给自己",
                },
            },
            "required": ["platform", "text"],
        },
        "handler": chat_send_message,
    },
    {
        "name": "chat_send_file",
        "label": "发送聊天文件",
        "label_arg": "file_path",
        "description": "通过已配置的聊天连接器（如 feishu）上传并发送本地文件（如 Excel、PDF、Markdown）。",
        "parameters": {
            "type": "object",
            "properties": {
                "platform": {
                    "type": "string",
                    "description": "目标聊天平台名（例如：feishu）",
                },
                "file_path": {
                    "type": "string",
                    "description": "要发送的本地文件路径",
                },
                "target": {
                    "type": "string",
                    "description": "可选接收目标 ID；留空默认发给自己",
                },
            },
            "required": ["platform", "file_path"],
        },
        "handler": chat_send_file,
    },
]
