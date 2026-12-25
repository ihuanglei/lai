"""Local credential store (`chmod 600` `.secrets.json`, zero UI dependencies).

Security boundary:
- Only `cred_list` (redacted aliases) and `cred_request_add` (delegated to UIAdapter) are exposed to the LLM.
- `save_secret` / `delete_secret` / `get_secret_url` are strictly for local frontend and tool internals.
"""

from __future__ import annotations

import json
import os
import urllib.parse
from pathlib import Path
from typing import Any

from core.events import InfoEvent, PanelEvent, WarningEvent
from core.i18n import t
from core.secrets import SECRETS_FILE as CORE_SECRETS_FILE, get_secrets_path, read_secrets, update_secrets
from core.skills import get_active_ui

SECRETS_FILE = CORE_SECRETS_FILE
_NON_CRED_KEYS = frozenset({"models"})


def _mask_secret_value(raw: str) -> str:
    val = (raw or "").strip()
    if len(val) <= 8:
        return "***" if val else ""
    return f"{val[:5]}...{val[-4:]}"


def _secrets_path() -> Path:
    if SECRETS_FILE != CORE_SECRETS_FILE:
        return SECRETS_FILE
    return get_secrets_path()


def _is_user_credential(alias: str, item: Any) -> bool:
    if alias in _NON_CRED_KEYS or not isinstance(item, dict):
        return False
    ctype = str(item.get("type", "")).strip().lower()
    if ctype.startswith("connector:"):
        return False
    return bool(item.get("url") or ctype)


def _load_raw() -> dict[str, Any]:
    return read_secrets(path=_secrets_path())


def _mask_entry(alias: str, item: dict[str, Any]) -> dict[str, Any]:
    url = str(item.get("url", ""))
    parsed = urllib.parse.urlparse(url) if url else None
    ctype = str(item.get("type", parsed.scheme if parsed else "unknown"))
    info: dict[str, Any] = {
        "alias": alias,
        "type": ctype,
        "note": str(item.get("note", "")),
    }
    if ctype.startswith("connector:"):
        cfg = item.get("config") if isinstance(item.get("config"), dict) else {}
        app_id = str(cfg.get("app_id") or cfg.get("bot_id") or cfg.get("client_id") or "").strip()
        if app_id:
            info["target"] = _mask_secret_value(app_id)
        else:
            info["target"] = f"{len(cfg)} fields"
        return info

    if parsed and url:
        if parsed.scheme in ("sqlite", "sqlite3"):
            info["target"] = urllib.parse.unquote(parsed.path or "")
        else:
            if parsed.hostname:
                info["host"] = parsed.hostname
            if parsed.port:
                info["port"] = parsed.port
            db_name = urllib.parse.unquote((parsed.path or "").lstrip("/"))
            if db_name:
                info["database"] = db_name
    return info


def save_secret(alias: str, conn_type: str, url: str, note: str = "") -> dict[str, Any]:
    clean_alias = alias.strip()
    if not clean_alias:
        raise ValueError("别名不能为空")

    def _mutate(data: dict[str, Any]) -> dict[str, Any]:
        entry = {
            "type": conn_type.strip().lower(),
            "url": url.strip(),
            "note": note.strip(),
        }
        data[clean_alias] = entry
        return _mask_entry(clean_alias, entry)

    masked, _ = update_secrets(_mutate, path=_secrets_path())
    return masked


def delete_secret(alias: str) -> bool:
    def _mutate(data: dict[str, Any]) -> bool:
        if alias not in data or not _is_user_credential(alias, data.get(alias)):
            return False
        del data[alias]
        return True

    deleted, _ = update_secrets(_mutate, path=_secrets_path())
    return deleted


def get_secret_url(alias: str) -> str | None:
    item = _load_raw().get(alias.strip())
    if not isinstance(item, dict):
        return None
    return str(item.get("url", "")).strip() or None


def list_db_aliases() -> list[str]:
    data = _load_raw()
    return sorted(
        k
        for k, v in data.items()
        if _is_user_credential(k, v)
        and str(v.get("type", "")).lower() in ("sqlite", "sqlite3", "mysql", "postgres", "postgresql")
    )


def cred_list() -> dict[str, Any]:
    data = _load_raw()
    items: list[dict[str, Any]] = []
    for k, v in sorted(data.items()):
        if not isinstance(v, dict):
            continue
        if k == "models":
            keys = v.get("keys") if isinstance(v.get("keys"), dict) else {}
            active = str(v.get("active") or "").strip().lower()
            for provider, api_key in sorted(keys.items()):
                masked = _mask_secret_value(str(api_key or ""))
                if not masked:
                    continue
                is_active = active == provider or active.startswith(f"{provider}/")
                items.append(
                    {
                        "alias": f"model:{provider}",
                        "type": "model",
                        "target": masked,
                        "note": active if is_active else "",
                    }
                )
            continue
        ctype = str(v.get("type", "")).strip().lower()
        if ctype.startswith("connector:") or _is_user_credential(k, v):
            items.append(_mask_entry(k, v))

    return {
        "count": len(items),
        "connections": items,
        "hint": "如需新增连接，可调用 cred_request_add 由本地界面安全录入（密码绝不经过模型）。",
    }


def _prompt_and_save_credential(
    ui: Any,
    alias: str = "",
    conn_type: str = "mysql",
    note: str = "",
) -> dict[str, Any]:
    """Use the generic `ui.prompt_form` primitive to collect and save a local credential safely."""
    clean_alias = alias.strip()
    clean_type = (conn_type or "mysql").strip().lower()
    default_port = "3306" if clean_type == "mysql" else "5432"

    fields: list[dict[str, Any]] = [
        {
            "key": "alias",
            "label": "连接别名（如 his_prod）",
            "default": clean_alias,
            "required": True,
            "focus": not bool(clean_alias),
        },
        {
            "key": "type",
            "label": "类型（mysql / postgresql / sqlite / custom）",
            "default": clean_type,
        },
        {"key": "host", "label": "主机地址", "default": "127.0.0.1"},
        {"key": "port", "label": "端口", "default": default_port},
        {"key": "database", "label": "数据库名", "focus": bool(clean_alias)},
        {"key": "user", "label": "只读账号"},
        {"key": "password", "label": "密码（本地隐藏输入，绝不上云）", "secret": True},
        {"key": "sqlite_path", "label": "SQLite 文件路径（type=sqlite 时填写）", "placeholder": "./demo.db"},
        {"key": "raw_secret", "label": "凭证/连接串（type=custom 时填写）", "secret": True},
        {"key": "note", "label": "用途备注（可选，会展示给模型）", "default": note.strip()},
    ]

    values = ui.prompt_form(
        title="🔐 本地安全录入凭证（绝不发给模型）",
        fields=fields,
    )
    if not values:
        return {"status": "cancelled", "reason": "用户取消输入"}

    final_alias = values.get("alias", "").strip()
    if not final_alias:
        return {"status": "cancelled", "reason": "用户未输入别名"}

    chosen_type = values.get("type", "").strip().lower() or "mysql"
    final_note = values.get("note", "").strip()

    if chosen_type in ("sqlite", "sqlite3"):
        db_path = values.get("sqlite_path", "").strip()
        if not db_path:
            return {"status": "cancelled", "reason": "未填写 SQLite 文件路径"}
        abs_p = str(Path(db_path).expanduser().resolve())
        url = f"sqlite:////{abs_p.lstrip('/')}"
    elif chosen_type in ("mysql", "postgres", "postgresql"):
        port_fallback = "3306" if chosen_type == "mysql" else "5432"
        host = values.get("host", "").strip() or "127.0.0.1"
        port = values.get("port", "").strip() or port_fallback
        database = values.get("database", "").strip()
        user = values.get("user", "").strip()
        pwd = values.get("password", "")
        scheme = "mysql" if chosen_type == "mysql" else "postgresql"
        url = (
            f"{scheme}://{urllib.parse.quote(user, safe='')}:"
            f"{urllib.parse.quote(pwd, safe='')}@{host}:{port}/"
            f"{urllib.parse.quote(database, safe='')}"
        )
    else:
        url = values.get("raw_secret", "").strip()
        if not url:
            return {"status": "cancelled", "reason": "未填写凭证/连接串"}

    saved = save_secret(final_alias, chosen_type, url, final_note)
    ui.on_event(InfoEvent(f"✓ 已安全保存到本地 `.secrets.json` (0600): {saved['alias']}"))
    return {"status": "saved", "connection": saved}


def cred_request_add(
    alias: str,
    conn_type: str = "mysql",
    note: str = "",
) -> dict[str, Any]:
    """Delegate local secret entry to the active UIAdapter via generic `prompt_form`."""
    ui = get_active_ui()
    if ui is None:
        return {"status": "cancelled", "reason": "当前运行模式未绑定交互界面，无法录入凭证"}
    return _prompt_and_save_credential(ui, alias=alias, conn_type=conn_type, note=note)


def cmd_cred(session: Any, ui: Any, arg: str) -> None:
    """Slash command `/cred [list | add <alias> | del <alias>]` contributed by the credentials skill."""
    parts = arg.split()
    sub = parts[0].lower() if parts else "list"

    if sub in ("list", "ls"):
        conns = cred_list().get("connections", [])
        if not conns:
            ui.on_event(InfoEvent(t("cmd.cred.empty")))
            return
        lines = []
        for item in conns:
            detail = item.get("target") or f"{item.get('host', '')}:{item.get('port', '')}/{item.get('database', '')}"
            note = f" — {item['note']}" if item.get("note") else ""
            lines.append(f"• {item['alias']}  [{item['type']}]  {detail}{note}")
        ui.on_event(PanelEvent(title=t("cmd.cred.panel_title"), body="\n".join(lines)))
        return

    if sub in ("del", "rm", "delete"):
        if len(parts) < 2:
            ui.on_event(WarningEvent(t("cmd.cred.del_usage")))
            return
        alias = parts[1].strip()
        if delete_secret(alias):
            ui.on_event(InfoEvent(t("cmd.cred.deleted", alias=alias)))
        else:
            ui.on_event(WarningEvent(t("cmd.cred.not_found", alias=alias)))
        return

    if sub == "add":
        alias = parts[1].strip() if len(parts) >= 2 else ""
        res = _prompt_and_save_credential(ui, alias=alias)
        if res.get("status") == "saved":
            saved = res["connection"]
            ui.on_event(InfoEvent(t("cmd.cred.saved_hint", alias=saved["alias"])))
        elif res.get("reason"):
            ui.on_event(InfoEvent(res["reason"]))
        return

    ui.on_event(WarningEvent(t("cmd.cred.usage")))


COMMANDS = {
    "/cred": cmd_cred,
}


TOOLS = [
    {
        "name": "cred_list",
        "label": "查看本地连接",
        "description": "查看用户本地已保存的数据库/服务连接别名清单（仅含别名、类型与备注，不含密码）",
        "requires_confirm": False,
        "parameters": {
            "type": "object",
            "properties": {},
        },
        "handler": cred_list,
    },
    {
        "name": "cred_request_add",
        "label": "录入连接凭证",
        "label_arg": "alias",
        "description": "当用户要新增一个数据库或服务凭证时调用：由本地前端接管让用户安全输入账号密码并测试保存，只返回脱敏后的别名信息",
        "requires_confirm": False,
        "interactive": True,
        "parameters": {
            "type": "object",
            "properties": {
                "alias": {
                    "type": "string",
                    "description": "连接别名（英文/下划线，如 his_prod、test_db）",
                },
                "conn_type": {
                    "type": "string",
                    "description": "连接类型：mysql / postgresql / sqlite / custom，默认 mysql",
                },
                "note": {
                    "type": "string",
                    "description": "简短用途备注（不含任何密码）",
                },
            },
            "required": ["alias"],
        },
        "handler": cred_request_add,
    },
]
