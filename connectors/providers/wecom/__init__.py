"""WeCom (Enterprise WeChat) connector provider package."""

from __future__ import annotations

import re

from connectors.base import ConnectorSpec
from connectors.providers.wecom.connector import (
    WeComConnector,
    build_respond_stream_frame,
    build_send_msg_frame,
    build_subscribe_frame,
    clean_wecom_text,
    infer_chat_type,
    parse_inbound_callback,
)

SPEC = ConnectorSpec(
    name="wecom",
    title="WeCom (企业微信)",
    description="Official AI Bot WebSocket long connection & webhook notifications (no public IP required)",
    required_module="websockets",
    install_pkg="websockets",
    log_tags=("[wecom]",),
    secret_fields=[
        {
            "key": "bot_id",
            "label": "Bot ID",
            "placeholder": "WeCom AI Bot ID",
            "secret": False,
            "required": True,
            "env_var": "WECOM_BOT_ID",
        },
        {
            "key": "secret",
            "label": "Bot Secret",
            "placeholder": "WeCom AI Bot Secret",
            "secret": True,
            "required": True,
            "env_var": "WECOM_BOT_SECRET",
        },
        {
            "key": "allowed_users",
            "label": "Allowed User IDs (optional)",
            "placeholder": "zhangsan, lisi (leave blank to allow any reachable user)",
            "secret": False,
            "required": False,
            "env_var": "WECOM_ALLOWED_USERS",
        },
        {
            "key": "allowed_chats",
            "label": "Allowed Chat IDs (optional)",
            "placeholder": "wrxxx (optional group chat whitelist)",
            "secret": False,
            "required": False,
            "env_var": "WECOM_ALLOWED_CHATS",
        },
        {
            "key": "webhook_url",
            "label": "Group Robot Webhook URL (optional)",
            "placeholder": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...",
            "secret": True,
            "required": False,
            "env_var": "WECOM_WEBHOOK_URL",
        },
    ],
)


def _split_csv(raw: str) -> set[str]:
    if not raw or not raw.strip():
        return set()
    return {tok.strip() for tok in re.split(r"[\s,]+", raw.strip()) if tok.strip()}


def create(
    cfg: dict[str, str],
    *,
    session_name: str = "lai",
    remote_dir: str = "/content/lai",
    think: bool = True,
) -> WeComConnector:
    return WeComConnector(
        bot_id=cfg.get("bot_id", ""),
        secret=cfg.get("secret", ""),
        webhook_url=cfg.get("webhook_url", ""),
        session_name=session_name,
        remote_dir=remote_dir,
        think=think,
        allowed_users=_split_csv(cfg.get("allowed_users", "")),
        allowed_chats=_split_csv(cfg.get("allowed_chats", "")),
    )


__all__ = [
    "SPEC",
    "WeComConnector",
    "build_respond_stream_frame",
    "build_send_msg_frame",
    "build_subscribe_frame",
    "clean_wecom_text",
    "create",
    "infer_chat_type",
    "parse_inbound_callback",
]
