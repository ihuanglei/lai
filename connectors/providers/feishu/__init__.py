"""Feishu (Lark) connector provider package."""

from __future__ import annotations

import re
from typing import Any

from connectors.base import ConnectorSpec
from connectors.providers.feishu.connector import (
    FeishuConnector,
    build_markdown_card,
    clean_feishu_text,
    infer_receive_id_type,
)

SPEC = ConnectorSpec(
    name="feishu",
    title="Feishu (飞书)",
    description="Official WebSocket long-connection bot (no public IP required)",
    required_module="lark_oapi",
    install_pkg="lark-oapi",
    log_tags=("[feishu]", "[Lark]"),
    secret_fields=[
        {
            "key": "app_id",
            "label": "App ID",
            "placeholder": "cli_xxxxxxxxxxxx",
            "secret": False,
            "required": True,
            "env_var": "FEISHU_APP_ID",
        },
        {
            "key": "app_secret",
            "label": "App Secret",
            "placeholder": "Feishu App Secret",
            "secret": True,
            "required": True,
            "env_var": "FEISHU_APP_SECRET",
        },
        {
            "key": "allowed_users",
            "label": "Allowed User open_ids (optional)",
            "placeholder": "ou_xxx, ou_yyy (leave blank to allow any reachable user)",
            "secret": False,
            "required": False,
            "env_var": "FEISHU_ALLOWED_USERS",
        },
        {
            "key": "allowed_chats",
            "label": "Allowed Chat IDs (optional)",
            "placeholder": "oc_xxx (optional whitelist)",
            "secret": False,
            "required": False,
            "env_var": "FEISHU_ALLOWED_CHATS",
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
) -> FeishuConnector:
    return FeishuConnector(
        app_id=cfg.get("app_id", ""),
        app_secret=cfg.get("app_secret", ""),
        session_name=session_name,
        remote_dir=remote_dir,
        think=think,
        allowed_users=_split_csv(cfg.get("allowed_users", "")),
        allowed_chats=_split_csv(cfg.get("allowed_chats", "")),
    )


__all__ = [
    "SPEC",
    "FeishuConnector",
    "build_markdown_card",
    "clean_feishu_text",
    "create",
    "infer_receive_id_type",
]
