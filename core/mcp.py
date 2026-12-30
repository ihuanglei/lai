"""Stdlib-only Model Context Protocol (MCP) client supporting Streamable HTTP and stdio transports.

Non-secret server definitions live in `.lai/mcp.json`; sensitive tokens, headers, and
environment variables are stored exclusively in local `.secrets.json` (`chmod 600`).
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import re
import shlex
import subprocess
import threading
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from core import __version__
from core.fs import atomic_write_json, file_lock
from core.secrets import read_secrets, update_secrets
from core.workspace import get_workspace_dir

MCP_PROTOCOL_VERSION = "2025-03-26"
_CLIENT_INFO = {"name": "lai", "version": __version__}
_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}$")
_TOOL_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_VALID_TRANSPORTS = ("http", "stdio")
_MAX_HTTP_RESPONSE_BYTES = 4 * 1024 * 1024


def get_mcp_config_file() -> Path:
    d = get_workspace_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d / "mcp.json"


def _validate_server_name(name: str) -> str:
    clean = str(name or "").strip().lower()
    if not _SAFE_NAME_RE.fullmatch(clean):
        raise ValueError(
            "Invalid MCP server name (use 1-40 letters, digits, '-' or '_')."
        )
    return clean


def _sanitize_tool_name(server_name: str, remote_tool_name: str) -> str:
    srv = _TOOL_SLUG_RE.sub("_", server_name).strip("_") or "srv"
    tool = _TOOL_SLUG_RE.sub("_", remote_tool_name).strip("_") or "tool"
    full = f"mcp_{srv}_{tool}"
    return full[:64]


@dataclass
class MCPServerConfig:
    """Persisted non-secret MCP server configuration."""

    name: str
    transport: str = "http"
    url: str = ""
    command: str = ""
    args: list[str] = field(default_factory=list)
    description: str = ""
    enabled: bool = True
    confirm: bool = True
    timeout: float = 30.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MCPServerConfig | None:
        if not isinstance(data, dict):
            return None
        raw_name = str(data.get("name") or "").strip().lower()
        if not _SAFE_NAME_RE.fullmatch(raw_name):
            return None
        transport = str(data.get("transport") or "http").strip().lower()
        if transport not in _VALID_TRANSPORTS:
            transport = "http"
        raw_args = data.get("args")
        args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
        try:
            timeout = max(3.0, min(300.0, float(data.get("timeout") or 30.0)))
        except (TypeError, ValueError):
            timeout = 30.0
        return cls(
            name=raw_name,
            transport=transport,
            url=str(data.get("url") or "").strip(),
            command=str(data.get("command") or "").strip(),
            args=args,
            description=str(data.get("description") or "").strip(),
            enabled=bool(data.get("enabled", True)),
            confirm=bool(data.get("confirm", True)),
            timeout=timeout,
        )


def _read_config_map() -> dict[str, MCPServerConfig]:
    cfg_path = get_mcp_config_file()
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {}
    servers_raw = raw.get("servers") if isinstance(raw, dict) else raw
    result: dict[str, MCPServerConfig] = {}
    if isinstance(servers_raw, dict):
        for name, entry in servers_raw.items():
            if isinstance(entry, dict):
                merged = dict(entry)
                merged.setdefault("name", name)
                cfg = MCPServerConfig.from_dict(merged)
                if cfg is not None:
                    result[cfg.name] = cfg
    elif isinstance(servers_raw, list):
        for entry in servers_raw:
            cfg = MCPServerConfig.from_dict(entry)
            if cfg is not None:
                result[cfg.name] = cfg
    return result


def _write_config_map(servers: dict[str, MCPServerConfig]) -> Path:
    cfg_path = get_mcp_config_file()
    payload = {
        "version": 1,
        "servers": {name: servers[name].to_dict() for name in sorted(servers)},
    }
    return atomic_write_json(cfg_path, payload)


def list_mcp_servers(*, enabled_only: bool = False) -> list[MCPServerConfig]:
    """Return configured MCP servers sorted by name."""
    cfg_path = get_mcp_config_file()
    with file_lock(cfg_path.with_suffix(".lock")):
        servers = _read_config_map()
    items = [servers[k] for k in sorted(servers)]
    return [s for s in items if s.enabled] if enabled_only else items


def get_mcp_server(name: str) -> MCPServerConfig | None:
    clean = str(name or "").strip().lower()
    if not clean:
        return None
    cfg_path = get_mcp_config_file()
    with file_lock(cfg_path.with_suffix(".lock")):
        return _read_config_map().get(clean)


def get_mcp_secrets(name: str) -> dict[str, Any]:
    """Return secret auth/env metadata stored under `.secrets.json['mcp'][name]`."""
    clean = str(name or "").strip().lower()
    if not clean:
        return {}
    mcp_sec = read_secrets().get("mcp")
    if isinstance(mcp_sec, dict) and isinstance(mcp_sec.get(clean), dict):
        return dict(mcp_sec[clean])
    return {}


def save_mcp_server(
    config: MCPServerConfig,
    *,
    token: str | None = None,
    headers: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
) -> MCPServerConfig:
    """Persist an MCP server definition and optional secrets atomically."""
    clean_name = _validate_server_name(config.name)
    transport = str(config.transport or "http").strip().lower()
    if transport not in _VALID_TRANSPORTS:
        raise ValueError(f"Unsupported MCP transport: {transport} (expected http or stdio).")
    if transport == "http":
        if not config.url.startswith(("http://", "https://")):
            raise ValueError("HTTP MCP server requires an http:// or https:// URL.")
    else:
        if not config.command.strip():
            raise ValueError("Stdio MCP server requires a launch command.")

    normalized = MCPServerConfig(
        name=clean_name,
        transport=transport,
        url=config.url.strip(),
        command=config.command.strip(),
        args=[str(a) for a in config.args],
        description=config.description.strip(),
        enabled=bool(config.enabled),
        confirm=bool(config.confirm),
        timeout=max(3.0, min(300.0, float(config.timeout or 30.0))),
    )

    cfg_path = get_mcp_config_file()
    with file_lock(cfg_path.with_suffix(".lock")):
        servers = _read_config_map()
        servers[clean_name] = normalized
        _write_config_map(servers)

    if token is not None or headers is not None or env is not None:
        def _mutate(data: dict[str, Any]) -> None:
            mcp_sec = data.setdefault("mcp", {})
            if not isinstance(mcp_sec, dict):
                mcp_sec = {}
                data["mcp"] = mcp_sec
            entry = dict(mcp_sec.get(clean_name) or {})
            if token is not None:
                if token.strip():
                    entry["token"] = token.strip()
                else:
                    entry.pop("token", None)
            if headers is not None:
                clean_h = {str(k).strip(): str(v).strip() for k, v in headers.items() if str(k).strip()}
                if clean_h:
                    entry["headers"] = clean_h
                else:
                    entry.pop("headers", None)
            if env is not None:
                clean_e = {str(k).strip(): str(v) for k, v in env.items() if str(k).strip()}
                if clean_e:
                    entry["env"] = clean_e
                else:
                    entry.pop("env", None)
            if entry:
                mcp_sec[clean_name] = entry
            else:
                mcp_sec.pop(clean_name, None)

        update_secrets(_mutate)

    default_mcp_manager.close_server(clean_name)
    return normalized


def set_mcp_enabled(name: str, enabled: bool) -> MCPServerConfig | None:
    clean = str(name or "").strip().lower()
    cfg_path = get_mcp_config_file()
    with file_lock(cfg_path.with_suffix(".lock")):
        servers = _read_config_map()
        target = servers.get(clean)
        if target is None:
            return None
        target.enabled = bool(enabled)
        _write_config_map(servers)
    if not enabled:
        default_mcp_manager.close_server(clean)
    return target


def remove_mcp_server(name: str) -> bool:
    clean = str(name or "").strip().lower()
    if not clean:
        return False
    cfg_path = get_mcp_config_file()
    with file_lock(cfg_path.with_suffix(".lock")):
        servers = _read_config_map()
        if clean not in servers:
            return False
        del servers[clean]
        _write_config_map(servers)

    def _mutate(data: dict[str, Any]) -> None:
        mcp_sec = data.get("mcp")
        if isinstance(mcp_sec, dict):
            mcp_sec.pop(clean, None)

    try:
        update_secrets(_mutate)
    except Exception:
        pass
    default_mcp_manager.close_server(clean)
    return True


def _parse_sse_jsonrpc(raw_text: str, expected_id: int | None) -> dict[str, Any]:
    """Extract the matching JSON-RPC response object from an SSE (`text/event-stream`) payload."""
    last_obj: dict[str, Any] | None = None
    data_lines: list[str] = []

    def _flush() -> dict[str, Any] | None:
        nonlocal last_obj
        if not data_lines:
            return None
        payload = "\n".join(data_lines).strip()
        data_lines.clear()
        if not payload or payload == "[DONE]":
            return None
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            return None
        if isinstance(obj, dict):
            last_obj = obj
            if expected_id is not None and obj.get("id") == expected_id:
                return obj
        return None

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            matched = _flush()
            if matched is not None:
                return matched
            continue
        if stripped.startswith("data:"):
            data_lines.append(stripped[5:].lstrip())
    matched = _flush()
    if matched is not None:
        return matched
    if last_obj is not None:
        return last_obj
    raise RuntimeError("MCP server returned an empty or invalid SSE stream.")


class _BaseMCPClient:
    """Common JSON-RPC 2.0 protocol helpers shared by HTTP and stdio MCP clients."""

    def __init__(self, config: MCPServerConfig, secrets: dict[str, Any]) -> None:
        self.config = config
        self.secrets = secrets
        self._lock = threading.RLock()
        self._next_id = 0
        self._initialized = False
        self.server_info: dict[str, Any] = {}

    def _alloc_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _send_rpc(self, method: str, params: dict[str, Any] | None, *, notify: bool = False) -> Any:
        raise NotImplementedError

    def initialize(self) -> dict[str, Any]:
        with self._lock:
            if self._initialized:
                return self.server_info
            res = self._send_rpc(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": _CLIENT_INFO,
                },
            )
            self.server_info = res if isinstance(res, dict) else {}
            try:
                self._send_rpc("notifications/initialized", {}, notify=True)
            except Exception:
                pass
            self._initialized = True
            return self.server_info

    def list_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            self.initialize()
            tools: list[dict[str, Any]] = []
            cursor: str | None = None
            for _ in range(20):
                params: dict[str, Any] = {"cursor": cursor} if cursor else {}
                res = self._send_rpc("tools/list", params)
                if not isinstance(res, dict):
                    break
                batch = res.get("tools")
                if isinstance(batch, list):
                    tools.extend(t for t in batch if isinstance(t, dict) and t.get("name"))
                cursor = res.get("nextCursor") or None
                if not cursor:
                    break
            return tools

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.initialize()
            res = self._send_rpc(
                "tools/call",
                {"name": tool_name, "arguments": arguments or {}},
            )
            return _format_mcp_tool_result(res)

    def close(self) -> None:
        self._initialized = False


class StreamableHTTPMCPClient(_BaseMCPClient):
    """MCP client speaking JSON-RPC 2.0 over Streamable HTTP (JSON or SSE responses)."""

    def __init__(self, config: MCPServerConfig, secrets: dict[str, Any]) -> None:
        super().__init__(config, secrets)
        self._session_id: str = ""

    def _build_headers(self) -> dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": f"LAI-MCP-Client/{__version__}",
        }
        if self._session_id:
            hdrs["Mcp-Session-Id"] = self._session_id
        token = str(self.secrets.get("token") or "").strip()
        if token:
            hdrs["Authorization"] = token if token.lower().startswith("bearer ") else f"Bearer {token}"
        custom = self.secrets.get("headers")
        if isinstance(custom, dict):
            for k, v in custom.items():
                if str(k).strip():
                    hdrs[str(k).strip()] = str(v)
        return hdrs

    def _send_rpc(self, method: str, params: dict[str, Any] | None, *, notify: bool = False) -> Any:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        req_id: int | None = None
        if not notify:
            req_id = self._alloc_id()
            body["id"] = req_id
        if params is not None:
            body["params"] = params

        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.config.url,
            data=data,
            headers=self._build_headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self._session_id = sid.strip()
                if notify or resp.status == 202:
                    return None
                raw_bytes = resp.read(_MAX_HTTP_RESPONSE_BYTES + 1)
                if len(raw_bytes) > _MAX_HTTP_RESPONSE_BYTES:
                    raise RuntimeError("MCP HTTP response exceeded 4 MB safety limit.")
                content_type = (resp.headers.get("Content-Type") or "").lower()
                text = raw_bytes.decode("utf-8", errors="replace").strip()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read(512).decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            detail = f" ({err_body})" if err_body else ""
            raise RuntimeError(f"MCP HTTP {exc.code} {exc.reason}{detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"MCP connection failed: {exc.reason}") from exc

        if not text:
            return None
        if "text/event-stream" in content_type or text.startswith(("event:", "data:")):
            rpc_obj = _parse_sse_jsonrpc(text, req_id)
        else:
            try:
                rpc_obj = json.loads(text)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Invalid JSON from MCP server: {exc}") from exc

        if not isinstance(rpc_obj, dict):
            raise RuntimeError("Unexpected non-object JSON-RPC response from MCP server.")
        if "error" in rpc_obj and rpc_obj["error"]:
            err = rpc_obj["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"MCP error: {msg}")
        return rpc_obj.get("result")


class StdioMCPClient(_BaseMCPClient):
    """MCP client communicating with a local subprocess via newline-delimited JSON-RPC 2.0."""

    def __init__(self, config: MCPServerConfig, secrets: dict[str, Any]) -> None:
        super().__init__(config, secrets)
        self._proc: subprocess.Popen[str] | None = None
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._stderr_tail: list[str] = []

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self.close()
        cmd = [self.config.command, *self.config.args]
        if len(cmd) == 1 and " " in self.config.command and not Path(self.config.command).exists():
            cmd = shlex.split(self.config.command)
        env = os.environ.copy()
        extra_env = self.secrets.get("env")
        if isinstance(extra_env, dict):
            for k, v in extra_env.items():
                if str(k).strip():
                    env[str(k).strip()] = str(v)
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        threading.Thread(target=self._reader_loop, args=(self._proc,), daemon=True).start()
        threading.Thread(target=self._stderr_loop, args=(self._proc,), daemon=True).start()
        return self._proc

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                rid = obj.get("id")
                if isinstance(rid, int) and not isinstance(rid, bool):
                    with self._pending_lock:
                        q = self._pending.get(rid)
                    if q is not None:
                        q.put(obj)
        except (OSError, ValueError):
            pass
        finally:
            err_msg = "MCP stdio process exited unexpectedly."
            if self._stderr_tail:
                err_msg += f" stderr: {' | '.join(self._stderr_tail[-3:])}"
            with self._pending_lock:
                waiters = list(self._pending.values())
            for q in waiters:
                q.put({"error": {"message": err_msg}})

    def _stderr_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stderr is not None
        try:
            for line in proc.stderr:
                clean = line.strip()
                if clean:
                    self._stderr_tail.append(clean[:200])
                    if len(self._stderr_tail) > 20:
                        self._stderr_tail.pop(0)
        except Exception:
            pass

    def _send_rpc(self, method: str, params: dict[str, Any] | None, *, notify: bool = False) -> Any:
        proc = self._ensure_started()
        assert proc.stdin is not None
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        req_id: int | None = None
        resp_q: queue.Queue[dict[str, Any]] | None = None
        if not notify:
            req_id = self._alloc_id()
            body["id"] = req_id
            resp_q = queue.Queue(maxsize=1)
            with self._pending_lock:
                self._pending[req_id] = resp_q
        if params is not None:
            body["params"] = params

        try:
            proc.stdin.write(json.dumps(body, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            if notify or resp_q is None:
                return None
            try:
                rpc_obj = resp_q.get(timeout=self.config.timeout)
            except queue.Empty as exc:
                raise RuntimeError(
                    f"MCP stdio request `{method}` timed out after {self.config.timeout:.0f}s."
                ) from exc
        finally:
            if req_id is not None:
                with self._pending_lock:
                    self._pending.pop(req_id, None)

        if "error" in rpc_obj and rpc_obj["error"]:
            err = rpc_obj["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"MCP error: {msg}")
        return rpc_obj.get("result")

    def close(self) -> None:
        super().close()
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass


def _format_mcp_tool_result(res: Any) -> dict[str, Any]:
    """Convert an MCP `tools/call` response into a concise JSON-serializable dict."""
    if not isinstance(res, dict):
        return {"result": res}
    is_error = bool(res.get("isError", False))
    content = res.get("content")
    texts: list[str] = []
    other_items: list[dict[str, Any]] = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                texts.append(str(block))
                continue
            btype = block.get("type")
            if btype == "text":
                texts.append(str(block.get("text", "")))
            elif btype == "resource" and isinstance(block.get("resource"), dict):
                r = block["resource"]
                if r.get("text"):
                    texts.append(str(r["text"]))
                else:
                    other_items.append({"type": "resource", "uri": r.get("uri", "")})
            else:
                other_items.append({k: v for k, v in block.items() if k != "data"})

    out: dict[str, Any] = {}
    if is_error:
        out["error"] = "\n".join(texts).strip() or "MCP tool returned an error."
    else:
        if texts:
            out["text"] = "\n".join(texts).strip()
        if "structuredContent" in res:
            out["structured"] = res["structuredContent"]
        if other_items:
            out["attachments"] = other_items
        if not out:
            out["result"] = res
    return out


class MCPManager:
    """Lifecycle manager caching active MCP clients and bridging them to SkillRegistry."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._clients: dict[str, _BaseMCPClient] = {}

    def get_client(self, server_name: str) -> _BaseMCPClient:
        clean = str(server_name or "").strip().lower()
        with self._lock:
            existing = self._clients.get(clean)
            if existing is not None:
                return existing
            cfg = get_mcp_server(clean)
            if cfg is None:
                raise ValueError(f"MCP server `{clean}` is not configured.")
            sec = get_mcp_secrets(clean)
            client: _BaseMCPClient = (
                StdioMCPClient(cfg, sec)
                if cfg.transport == "stdio"
                else StreamableHTTPMCPClient(cfg, sec)
            )
            self._clients[clean] = client
            return client

    def test_server(self, server_name: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Connect fresh to an MCP server and return `(server_info, tools)`."""
        clean = str(server_name or "").strip().lower()
        self.close_server(clean)
        client = self.get_client(clean)
        info = client.initialize()
        tools = client.list_tools()
        return info, tools

    def close_server(self, server_name: str) -> None:
        clean = str(server_name or "").strip().lower()
        with self._lock:
            client = self._clients.pop(clean, None)
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            try:
                client.close()
            except Exception:
                pass

    def load_tools_for_skill(self, cfg: MCPServerConfig) -> tuple[str, list[dict[str, Any]]]:
        """Fetch tools from an MCP server and return `(instructions, tool_spec_dicts)`."""
        client = self.get_client(cfg.name)
        raw_tools = client.list_tools()
        specs: list[dict[str, Any]] = []
        used_names: set[str] = set()
        for raw in raw_tools:
            remote_name = str(raw.get("name") or "").strip()
            if not remote_name:
                continue
            base_name = _sanitize_tool_name(cfg.name, remote_name)
            local_name = base_name
            suffix = 2
            while local_name in used_names:
                local_name = f"{base_name[:60]}_{suffix}"
                suffix += 1
            used_names.add(local_name)

            schema = raw.get("inputSchema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            desc = str(raw.get("description") or "").strip() or f"MCP tool `{remote_name}` on server `{cfg.name}`."

            def _make_handler(srv_name: str, r_name: str):
                def _call(**kwargs: Any) -> dict[str, Any]:
                    return self.get_client(srv_name).call_tool(r_name, kwargs)

                return _call

            specs.append(
                {
                    "name": local_name,
                    "label": f"{cfg.name}:{remote_name}",
                    "description": f"[MCP:{cfg.name}] {desc}",
                    "parameters": schema,
                    "requires_confirm": cfg.confirm,
                    "handler": _make_handler(cfg.name, remote_name),
                }
            )

        summary_lines = [
            f"# External MCP Server: {cfg.name} ({cfg.transport})",
            cfg.description or f"Connected to external MCP server `{cfg.name}`.",
            "",
            f"Loaded {len(specs)} tool(s). Call these tools directly using their parameter schemas.",
        ]
        return "\n".join(summary_lines), specs


default_mcp_manager = MCPManager()
atexit.register(default_mcp_manager.close_all)


class MCPSkillProvider:
    """SkillProvider exposing enabled external MCP servers as lazy virtual skills (`mcp:<name>`)."""

    namespace = "mcp"

    def __init__(self, manager: MCPManager | None = None) -> None:
        self._manager = manager if manager is not None else default_mcp_manager

    def discover(self) -> list[Any]:
        from core.skills import SkillMeta, ToolSpec

        metas: list[SkillMeta] = []
        for srv in list_mcp_servers(enabled_only=True):
            skill_name = f"mcp:{srv.name}"
            desc = srv.description or f"External MCP server `{srv.name}` ({srv.transport})"

            def _make_loader(cfg: MCPServerConfig):
                def _load(sk: SkillMeta) -> tuple[str, list[ToolSpec]]:
                    instructions, raw_specs = self._manager.load_tools_for_skill(cfg)
                    tool_objs = [
                        ToolSpec(
                            name=str(item["name"]),
                            description=str(item.get("description", "")),
                            parameters=item.get("parameters", {"type": "object", "properties": {}}),
                            handler=item["handler"],
                            skill_name=sk.name,
                            requires_confirm=bool(item.get("requires_confirm", sk.default_confirm)),
                            interactive=False,
                            label=str(item.get("label", "")).strip(),
                        )
                        for item in raw_specs
                    ]
                    return instructions, tool_objs

                return _load

            metas.append(
                SkillMeta(
                    name=skill_name,
                    title=f"MCP: {srv.name}",
                    description=desc,
                    path=get_workspace_dir(),
                    skill_md_path=None,
                    entry=f"mcp://{srv.name}",
                    kind="mcp",
                    default_confirm=srv.confirm,
                    eager=False,
                    loader=_make_loader(srv),
                    provider_ns=self.namespace,
                )
            )
        return metas


def _register_mcp_skill_provider() -> None:
    from core.skills import register_default_skill_provider

    register_default_skill_provider(MCPSkillProvider(default_mcp_manager))


_register_mcp_skill_provider()
