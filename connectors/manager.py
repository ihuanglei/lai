"""Platform-agnostic chat connector registry, `.secrets.json` credential store, and daemon lifecycle."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import pkgutil
import re
import threading
from pathlib import Path
from typing import Any

import config  # noqa: F401 - triggers `.env` loading
from connectors.base import BaseConnector, ConnectorSpec
from core.pipe_daemon import daemon_rpc, register_connector_plugin, remove_desired_service
from core.secrets import SECRETS_FILE as CORE_SECRETS_FILE, get_secrets_path, read_secrets, update_secrets
from core.workspace import get_allowed_roots, get_workspace_dir

SECRETS_FILE = CORE_SECRETS_FILE

_PROVIDER_MODULES: dict[str, Any] = {}
_CONNECTORS: dict[str, ConnectorSpec] = {}
_DISCOVERED = False
_DISCOVER_LOCK = threading.Lock()

_FORBIDDEN_SEND_NAMES = frozenset(
    {
        ".env",
        ".secrets.json",
        ".secrets.lock",
        ".netrc",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "known_hosts",
        "authorized_keys",
    }
)
_FORBIDDEN_SEND_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx"})


def _validate_sendable_file(raw_path: str | Path) -> Path:
    """Enforce workspace root confinement and sensitive-file denylist before uploading a local file."""
    candidate = Path(raw_path).expanduser()
    resolved = candidate.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"找不到本地文件: {resolved}")

    parts_lower = {p.lower() for p in resolved.parts}
    name_lower = resolved.name.lower()
    if (
        name_lower in _FORBIDDEN_SEND_NAMES
        or name_lower.startswith(".env.")
        or resolved.suffix.lower() in _FORBIDDEN_SEND_SUFFIXES
        or ".ssh" in parts_lower
        or ".gnupg" in parts_lower
    ):
        raise PermissionError(f"出于安全策略，禁止外发敏感文件: {resolved.name}")

    allowed = [r.resolve() for r in get_allowed_roots()]
    if not any(resolved == root or root in resolved.parents for root in allowed):
        roots_desc = ", ".join(str(r) for r in allowed)
        raise PermissionError(
            f"出于安全策略，仅允许外发允许工作区目录内的文件（允许目录: {roots_desc}）。"
        )
    return resolved


def _discover_providers() -> None:
    """Dynamically discover all provider packages under `connectors/providers/`."""
    global _DISCOVERED
    if _DISCOVERED:
        return
    with _DISCOVER_LOCK:
        if _DISCOVERED:
            return
        import connectors.providers as providers_pkg

        for mod_info in pkgutil.iter_modules(providers_pkg.__path__):
            if mod_info.name.startswith("_"):
                continue
            try:
                mod = importlib.import_module(f"connectors.providers.{mod_info.name}")
                spec = getattr(mod, "SPEC", None)
                if isinstance(spec, ConnectorSpec):
                    _CONNECTORS[spec.name] = spec
                    _PROVIDER_MODULES[spec.name] = mod
            except Exception:
                continue
        _DISCOVERED = True


def list_connectors() -> list[ConnectorSpec]:
    _discover_providers()
    return list(_CONNECTORS.values())


def get_connector_spec(platform: str) -> ConnectorSpec | None:
    _discover_providers()
    return _CONNECTORS.get((platform or "").strip().lower())


def _secrets_path() -> Path:
    if SECRETS_FILE != CORE_SECRETS_FILE:
        return SECRETS_FILE
    return get_secrets_path()


def _load_secrets_raw() -> dict[str, Any]:
    return read_secrets(path=_secrets_path())


def load_connector_config(platform: str) -> dict[str, str]:
    """Load connector config from `.secrets.json` with environment variable overrides."""
    spec = get_connector_spec(platform)
    if spec is None:
        return {}
    raw = _load_secrets_raw()
    entry = raw.get(spec.name) or {}
    saved_cfg = entry.get("config") if isinstance(entry.get("config"), dict) else {}

    out: dict[str, str] = {}
    for f in spec.secret_fields:
        key = str(f["key"])
        env_var = str(f.get("env_var", ""))
        env_val = os.getenv(env_var, "").strip() if env_var else ""
        saved_val = str(saved_cfg.get(key, "")).strip()
        out[key] = env_val or saved_val
    return out


def save_connector_config(platform: str, values: dict[str, str]) -> Path:
    """Persist connector credentials into `.secrets.json` (`chmod 600`), compatible with `/cred`."""
    spec = get_connector_spec(platform)
    if spec is None:
        raise ValueError(f"Unknown connector platform: {platform}")

    def _mutate(raw: dict[str, Any]) -> None:
        existing = raw.get(spec.name) or {}
        existing_cfg = existing.get("config") if isinstance(existing.get("config"), dict) else {}

        merged: dict[str, str] = {}
        for f in spec.secret_fields:
            key = str(f["key"])
            if key in values:
                val = str(values[key]).strip()
                # Keep previous secret if user submitted an empty masked field during re-config
                if not val and f.get("secret") and existing_cfg.get(key):
                    val = str(existing_cfg[key])
                merged[key] = val
            elif key in existing_cfg:
                merged[key] = str(existing_cfg[key])

        raw[spec.name] = {
            "type": f"connector:{spec.name}",
            "note": spec.title,
            "config": merged,
        }

    _, saved_path = update_secrets(_mutate, path=_secrets_path())
    return saved_path


def is_connector_configured(platform: str) -> bool:
    spec = get_connector_spec(platform)
    if spec is None:
        return False
    cfg = load_connector_config(platform)
    return all(bool(cfg.get(str(f["key"]))) for f in spec.secret_fields if f.get("required"))


def build_form_fields(platform: str) -> list[dict[str, Any]]:
    """Build `UIAdapter.prompt_form` field descriptors pre-filled with non-secret values."""
    spec = get_connector_spec(platform)
    if spec is None:
        return []
    cur = load_connector_config(platform)
    fields: list[dict[str, Any]] = []
    for idx, f in enumerate(spec.secret_fields):
        key = str(f["key"])
        is_secret = bool(f.get("secret"))
        has_existing = bool(cur.get(key))
        fields.append(
            {
                "key": key,
                "label": str(f["label"]),
                "default": "" if is_secret else cur.get(key, ""),
                "placeholder": "(saved; leave blank to keep)" if (is_secret and has_existing) else str(f.get("placeholder", "")),
                "secret": is_secret,
                "required": bool(f.get("required")) and not (is_secret and has_existing),
                "focus": idx == 0,
            }
        )
    return fields


def split_csv_values(raw: str) -> set[str]:
    if not raw or not raw.strip():
        return set()
    return {tok.strip() for tok in re.split(r"[\s,]+", raw.strip()) if tok.strip()}


def _default_session() -> str:
    return os.getenv("LAI_SESSION", "lai").strip() or "lai"


def get_connector_status(platform: str, *, session_name: str | None = None) -> dict[str, Any]:
    spec = get_connector_spec(platform)
    if spec is None:
        raise ValueError(f"Unknown connector: {platform}")
    sess = session_name or _default_session()

    running = False
    pid: int | None = None
    resp = daemon_rpc(sess, {"cmd": "svc_list"}, auto_start=False, timeout=1.5)
    if resp and resp.get("type") == "services":
        svc_key = f"connector:{spec.name}"
        for item in resp.get("services") or []:
            if item.get("name") == svc_key and item.get("running"):
                running = True
                pid = int(resp.get("pid") or 0) or None
                break

    return {
        "platform": spec.name,
        "title": spec.title,
        "running": running,
        "pid": pid,
        "configured": is_connector_configured(spec.name),
        "log_file": str(get_workspace_dir() / "logs" / f"pipe_{sess}.log"),
    }


def tail_connector_logs(platform: str, lines: int = 30, *, session_name: str | None = None) -> str:
    spec = get_connector_spec(platform)
    sess = session_name or _default_session()
    limit = max(1, lines)
    svc_lines: list[str] = []
    file_lines: list[str] = []

    resp = daemon_rpc(
        sess,
        {"cmd": "svc_logs", "name": f"connector:{platform}", "lines": limit},
        auto_start=False,
        timeout=1.5,
    )
    if resp and resp.get("type") == "svc_logs" and resp.get("text"):
        svc_lines.extend(str(resp["text"]).splitlines())

    daemon_log = get_workspace_dir() / "logs" / f"pipe_{sess}.log"
    if daemon_log.is_file():
        tag_prefixes = spec.log_tags if (spec and spec.log_tags) else (f"[{platform}]",)
        max_bytes = 256 * 1024
        try:
            with open(daemon_log, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if size > max_bytes:
                    fh.seek(size - max_bytes)
                raw_tail = fh.read().decode("utf-8", errors="replace")
            for ln in raw_tail.splitlines():
                if any(p in ln for p in tag_prefixes):
                    file_lines.append(ln)
        except OSError:
            pass

    combined = file_lines[-limit:]
    if svc_lines:
        combined = svc_lines[-limit:] + (["---"] if combined else []) + combined
    return "\n".join(combined[-max(limit, len(svc_lines)) :])


def start_connector_daemon(
    platform: str,
    *,
    session_name: str = "lai",
    remote_dir: str = "/content/lai",
    lang: str = "zh",
    think: bool = True,
) -> dict[str, Any]:
    """Start `platform` as an isolated managed service inside the single unified `lai-daemon`."""
    spec = get_connector_spec(platform)
    if spec is None:
        return {"status": "unknown", "error": f"Unknown connector: {platform}"}

    if spec.required_module and importlib.util.find_spec(spec.required_module) is None:
        return {
            "status": "missing_dependency",
            "package": spec.install_pkg or spec.required_module,
            "error": (
                f"Missing required package `{spec.install_pkg or spec.required_module}`. "
                f"Install it first:\n  .venv/bin/pip install {spec.install_pkg or spec.required_module}"
            ),
        }

    if not is_connector_configured(spec.name):
        return {"status": "not_configured", "error": f"Connector `{spec.name}` is not configured yet."}

    resp = daemon_rpc(
        session_name,
        {
            "cmd": "svc_start",
            "name": f"connector:{spec.name}",
            "options": {
                "session_name": session_name,
                "remote_dir": remote_dir,
                "lang": lang,
                "think": think,
            },
        },
        remote_dir=remote_dir,
        auto_start=True,
        timeout=8.0,
    )
    if not resp:
        return {"status": "failed", "error": "Failed to reach unified lai-daemon."}
    st = str(resp.get("status", "failed"))
    return {
        "status": st,
        "pid": resp.get("pid"),
        "error": resp.get("error", ""),
        "log_file": str(get_workspace_dir() / "logs" / f"pipe_{session_name}.log"),
    }


def stop_connector_daemon(platform: str, *, session_name: str | None = None) -> dict[str, Any]:
    """Stop `platform` inside the unified `lai-daemon` (without affecting pipe or scheduler)."""
    spec = get_connector_spec(platform)
    if spec is None:
        return {"status": "unknown", "error": f"Unknown connector: {platform}"}

    sess = session_name or _default_session()
    svc_key = f"connector:{spec.name}"
    resp = daemon_rpc(
        sess,
        {"cmd": "svc_stop", "name": svc_key},
        auto_start=False,
        timeout=5.0,
    )
    if resp and resp.get("status") == "stopped":
        return {"status": "stopped", "pid": resp.get("pid")}
    # Even when lai-daemon is not running, remove any persisted auto-start entry.
    remove_desired_service(sess, svc_key)
    return {"status": "not_running"}


def create_connector(
    platform: str,
    *,
    session_name: str = "lai",
    remote_dir: str = "/content/lai",
    think: bool = True,
) -> BaseConnector:
    """Instantiate a configured `BaseConnector` implementation for `platform`."""
    spec = get_connector_spec(platform)
    if spec is None:
        raise ValueError(f"Unknown connector platform: {platform}")
    mod = _PROVIDER_MODULES.get(spec.name)
    factory = getattr(mod, "create", None) if mod is not None else None
    if not callable(factory):
        raise ValueError(f"Connector provider `{spec.name}` does not define `create()`")
    cfg = load_connector_config(spec.name)
    return factory(
        cfg,
        session_name=session_name,
        remote_dir=remote_dir,
        think=think,
    )


def send_message(platform: str, text: str, target: str = "") -> dict[str, Any]:
    """Send a Markdown/text message through any registered connector implementing `BaseConnector`."""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("消息内容不能为空。")
    conn = create_connector(platform)
    resolved_target = (target or "").strip() or conn.default_target()
    if not resolved_target:
        raise ValueError(
            f"未指定接收目标，且 `{platform}` 尚未配置默认白名单用户。"
            f"请传入 target，或运行 `/connect {platform} config` 配置你的用户 ID。"
        )
    msg_id = conn.send_message(resolved_target, clean_text)
    return {
        "status": "sent",
        "platform": platform,
        "target": resolved_target,
        "message_id": msg_id,
    }


def send_file(platform: str, file_path: str | Path, target: str = "", caption: str = "") -> dict[str, Any]:
    """Send a local file through any registered connector implementing `BaseConnector`."""
    path = _validate_sendable_file(file_path)
    conn = create_connector(platform)
    resolved_target = (target or "").strip() or conn.default_target()
    if not resolved_target:
        raise ValueError(
            f"未指定接收目标，且 `{platform}` 尚未配置默认白名单用户。"
            f"请传入 target，或运行 `/connect {platform} config` 配置你的用户 ID。"
        )
    conn.send_file(resolved_target, path, caption=caption)
    return {
        "status": "sent",
        "platform": platform,
        "target": resolved_target,
        "filename": path.name,
    }


class _ConnectorDaemonPlugin:
    """Adapter exposing the connectors plugin layer to `core.pipe_daemon` without reverse imports."""

    def list_platforms(self) -> list[str]:
        return [spec.name for spec in list_connectors()]

    def create(
        self,
        platform: str,
        *,
        session_name: str,
        remote_dir: str,
        think: bool = True,
    ) -> BaseConnector:
        return create_connector(
            platform,
            session_name=session_name,
            remote_dir=remote_dir,
            think=think,
        )

    def send_message(self, platform: str, text: str, target: str = "") -> dict[str, Any]:
        return send_message(platform=platform, text=text, target=target)


register_connector_plugin(_ConnectorDaemonPlugin())

# Ensure `/connect` slash command is registered whenever the connectors layer is loaded
import connectors.commands as _connector_commands  # noqa: E402, F401
