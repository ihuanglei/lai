"""Platform-agnostic chat connector registry, `.secrets.json` credential store, and daemon lifecycle."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import pkgutil
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import config  # noqa: F401 - triggers `.env` loading
from connectors.base import BaseConnector, ConnectorSpec
from core.pipe_daemon import daemon_rpc, is_pid_alive
from core.workspace import PROJECT_ROOT, get_workspace_dir

SECRETS_FILE = PROJECT_ROOT / ".secrets.json"

_PROVIDER_MODULES: dict[str, Any] = {}
_CONNECTORS: dict[str, ConnectorSpec] = {}
_DISCOVERED = False


def _discover_providers() -> None:
    """Dynamically discover all provider packages under `connectors/providers/`."""
    global _DISCOVERED
    if _DISCOVERED:
        return
    _DISCOVERED = True
    import connectors.providers as providers_pkg

    for mod_info in pkgutil.iter_modules(providers_pkg.__path__):
        if mod_info.name.startswith("_"):
            continue
        mod = importlib.import_module(f"connectors.providers.{mod_info.name}")
        spec = getattr(mod, "SPEC", None)
        if isinstance(spec, ConnectorSpec):
            _CONNECTORS[spec.name] = spec
            _PROVIDER_MODULES[spec.name] = mod


def list_connectors() -> list[ConnectorSpec]:
    _discover_providers()
    return list(_CONNECTORS.values())


def get_connector_spec(platform: str) -> ConnectorSpec | None:
    _discover_providers()
    return _CONNECTORS.get((platform or "").strip().lower())


def _secrets_path() -> Path:
    return SECRETS_FILE


def _load_secrets_raw() -> dict[str, dict[str, Any]]:
    path = _secrets_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_secrets_raw(data: dict[str, dict[str, Any]]) -> None:
    path = _secrets_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
        finally:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass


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
    raw = _load_secrets_raw()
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
    _save_secrets_raw(raw)
    return _secrets_path()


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


def _pid_file(platform: str) -> Path:
    d = get_workspace_dir() / "connectors"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{platform}.pid"


def log_file_for(platform: str) -> Path:
    d = get_workspace_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"connector_{platform}.log"


def get_running_pid(platform: str) -> int | None:
    pfile = _pid_file(platform)
    if not pfile.is_file():
        return None
    try:
        pid = int(pfile.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return None
    if is_pid_alive(pid):
        return pid
    try:
        pfile.unlink()
    except OSError:
        pass
    return None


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

    # Legacy standalone PID fallback (if user still has an older process running)
    if not running:
        legacy_pid = get_running_pid(spec.name)
        if legacy_pid is not None:
            running = True
            pid = legacy_pid

    return {
        "platform": spec.name,
        "title": spec.title,
        "running": running,
        "pid": pid,
        "configured": is_connector_configured(spec.name),
        "log_file": str(get_workspace_dir() / "logs" / f"pipe_{sess}.log"),
    }


def tail_connector_logs(platform: str, lines: int = 30, *, session_name: str | None = None) -> str:
    sess = session_name or _default_session()
    collected: list[str] = []

    resp = daemon_rpc(
        sess,
        {"cmd": "svc_logs", "name": f"connector:{platform}", "lines": lines},
        auto_start=False,
        timeout=1.5,
    )
    if resp and resp.get("type") == "svc_logs" and resp.get("text"):
        collected.extend(str(resp["text"]).splitlines())

    daemon_log = get_workspace_dir() / "logs" / f"pipe_{sess}.log"
    if daemon_log.is_file():
        tag_prefixes = (f"[{platform}]", "[Lark]") if platform == "feishu" else (f"[{platform}]",)
        for ln in daemon_log.read_text(encoding="utf-8", errors="replace").splitlines():
            if any(p in ln for p in tag_prefixes):
                collected.append(ln)

    legacy_log = log_file_for(platform)
    if not collected and legacy_log.is_file():
        collected.extend(legacy_log.read_text(encoding="utf-8", errors="replace").splitlines())

    return "\n".join(collected[-max(1, lines) :])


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

    # Clean up any legacy standalone connector PID first so we never run duplicates
    legacy_pid = get_running_pid(spec.name)
    if legacy_pid is not None:
        _stop_legacy_pid(spec.name, legacy_pid)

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


def _stop_legacy_pid(platform: str, pid: int) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=5)
        else:
            try:
                os.killpg(pid, signal.SIGTERM)
            except Exception:
                os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and is_pid_alive(pid):
        time.sleep(0.1)
    try:
        _pid_file(platform).unlink()
    except OSError:
        pass


def stop_connector_daemon(platform: str, *, session_name: str | None = None) -> dict[str, Any]:
    """Stop `platform` inside the unified `lai-daemon` (without affecting pipe or scheduler)."""
    spec = get_connector_spec(platform)
    if spec is None:
        return {"status": "unknown", "error": f"Unknown connector: {platform}"}

    sess = session_name or _default_session()
    stopped_any = False
    stopped_pid: int | None = None

    resp = daemon_rpc(
        sess,
        {"cmd": "svc_stop", "name": f"connector:{spec.name}"},
        auto_start=False,
        timeout=5.0,
    )
    if resp and resp.get("status") == "stopped":
        stopped_any = True
        stopped_pid = resp.get("pid")

    legacy_pid = get_running_pid(spec.name)
    if legacy_pid is not None:
        _stop_legacy_pid(spec.name, legacy_pid)
        stopped_any = True
        stopped_pid = legacy_pid

    if stopped_any:
        return {"status": "stopped", "pid": stopped_pid}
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
    path = Path(file_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"找不到本地文件: {path}")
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
