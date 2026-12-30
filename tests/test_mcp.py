"""Unit tests for core.mcp (Streamable HTTP + stdio), SkillRegistry MCP bridge, and /mcp command."""

from __future__ import annotations

import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from core.commands import commands
from core.events import InfoEvent, PanelEvent
from core.mcp import (
    MCPServerConfig,
    default_mcp_manager,
    get_mcp_config_file,
    get_mcp_secrets,
    get_mcp_server,
    list_mcp_servers,
    remove_mcp_server,
    save_mcp_server,
)
from core.protocols import UIAdapter
from core.secrets import is_user_credential, read_secrets
from core.session import ChatSession
from core.skills import SkillRegistry

_MINI_STDIO_MCP_SERVER = r"""
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if rid is None:
        continue
    if method == "initialize":
        res = {"protocolVersion": "2025-03-26", "serverInfo": {"name": "mini-stdio", "version": "1.0"}, "capabilities": {"tools": {}}}
    elif method == "tools/list":
        res = {
            "tools": [
                {
                    "name": "echo_sum",
                    "description": "Add two integers",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                        "required": ["a", "b"],
                    },
                }
            ]
        }
    elif method == "tools/call":
        args = msg.get("params", {}).get("arguments", {})
        total = int(args.get("a", 0)) + int(args.get("b", 0))
        res = {"content": [{"type": "text", "text": f"sum={total}"}]}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\n")
    sys.stdout.flush()
"""


class _CaptureUI(UIAdapter):
    def __init__(self, form_response: dict[str, str] | None = None) -> None:
        self.events: list[Any] = []
        self._form_response = form_response

    def on_event(self, event: Any) -> None:
        self.events.append(event)

    def run_with_progress(self, label: str, fn):
        return fn()

    def render_stream(self, events, *, expand_think=False, raw_mode=False, assistant_name="LAI"):
        return "", "", [], True

    def confirm_tool(self, name: str, arguments: dict[str, Any], label: str = "") -> str:
        return "allow"

    def ask_user(self, question: str, options=None, allow_custom=True) -> dict[str, Any]:
        return {"cancelled": True}

    def prompt_form(self, title: str, fields: list[dict[str, Any]], submit_label: str = ""):
        return self._form_response


class _MockMCPHTTPHandler(http.server.BaseHTTPRequestHandler):
    expected_token = "secret-tok-123"
    use_sse = False
    seen_session_ids: list[str] = []

    def log_message(self, format: str, *args: Any) -> None:
        return None

    def do_POST(self) -> None:
        auth = self.headers.get("Authorization", "")
        if auth != f"Bearer {self.expected_token}":
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"unauthorized")
            return
        sid = self.headers.get("Mcp-Session-Id", "")
        if sid:
            self.seen_session_ids.append(sid)

        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        method = body.get("method")
        rid = body.get("id")
        if rid is None:
            self.send_response(202)
            self.end_headers()
            return

        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-03-26",
                "serverInfo": {"name": "mock-wecom-mcp", "version": "0.1"},
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "send_notice",
                        "description": "Send a notice to a WeCom channel",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"],
                        },
                    }
                ]
            }
        elif method == "tools/call":
            text = body.get("params", {}).get("arguments", {}).get("text", "")
            result = {"content": [{"type": "text", "text": f"sent:{text}"}]}
        else:
            result = {}

        rpc_resp = json.dumps({"jsonrpc": "2.0", "id": rid, "result": result})
        self.send_response(200)
        self.send_header("Mcp-Session-Id", "sess-xyz-999")
        if self.use_sse:
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(f"event: message\ndata: {rpc_resp}\n\n".encode("utf-8"))
        else:
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(rpc_resp.encode("utf-8"))


class MCPTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_root = os.environ.get("LAI_FILES_ROOT")
        self._old_secrets = os.environ.get("LAI_SECRETS_FILE")
        os.environ["LAI_FILES_ROOT"] = self._tmp.name
        self.tmp_path = Path(self._tmp.name)
        os.environ["LAI_SECRETS_FILE"] = str(self.tmp_path / ".secrets.json")
        default_mcp_manager.close_all()

    def tearDown(self) -> None:
        default_mcp_manager.close_all()
        if self._old_root is None:
            os.environ.pop("LAI_FILES_ROOT", None)
        else:
            os.environ["LAI_FILES_ROOT"] = self._old_root
        if self._old_secrets is None:
            os.environ.pop("LAI_SECRETS_FILE", None)
        else:
            os.environ["LAI_SECRETS_FILE"] = self._old_secrets
        self._tmp.cleanup()

    def test_config_and_secret_isolation(self) -> None:
        saved = save_mcp_server(
            MCPServerConfig(
                name="wecom",
                transport="http",
                url="https://example.com/mcp",
                description="WeCom business tools",
            ),
            token="tok_super_secret",
        )
        self.assertEqual(saved.name, "wecom")
        self.assertEqual(len(list_mcp_servers()), 1)

        # Token must be in .secrets.json, NEVER in .lai/mcp.json
        raw_cfg = get_mcp_config_file().read_text(encoding="utf-8")
        self.assertNotIn("tok_super_secret", raw_cfg)
        self.assertEqual(get_mcp_secrets("wecom").get("token"), "tok_super_secret")
        self.assertFalse(is_user_credential("mcp", read_secrets().get("mcp")))

        self.assertTrue(remove_mcp_server("wecom"))
        self.assertIsNone(get_mcp_server("wecom"))
        self.assertEqual(get_mcp_secrets("wecom"), {})

    def test_stdio_mcp_and_skill_registry_lazy_activation(self) -> None:
        save_mcp_server(
            MCPServerConfig(
                name="calc",
                transport="stdio",
                command=sys.executable,
                args=["-c", _MINI_STDIO_MCP_SERVER],
                description="Local stdio math MCP",
            )
        )
        reg = SkillRegistry()
        self.assertIn("mcp:calc", reg._skill_map)
        self.assertFalse(reg._skill_map["mcp:calc"].activated)

        res = reg.activate("mcp:calc")
        self.assertEqual(res["status"], "activated")
        self.assertIn("mcp_calc_echo_sum", res["unlocked_tools"])

        out = json.loads(reg.execute("mcp_calc_echo_sum", {"a": 19, "b": 23}))
        self.assertEqual(out["text"], "sum=42")

    def test_streamable_http_json_and_sse_and_mcp_command(self) -> None:
        _MockMCPHTTPHandler.seen_session_ids = []
        _MockMCPHTTPHandler.use_sse = True
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockMCPHTTPHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            ui = _CaptureUI(
                form_response={
                    "name": "wecom",
                    "transport": "http",
                    "target": f"http://127.0.0.1:{port}/mcp",
                    "token": "secret-tok-123",
                    "description": "WeCom MCP",
                }
            )
            sess = ChatSession(session="test", remote_dir="/tmp", registry=SkillRegistry())

            # /mcp add via form
            commands.dispatch(sess, ui, "/mcp add")
            self.assertTrue(any(isinstance(e, InfoEvent) for e in ui.events))
            self.assertIn("mcp:wecom", sess.registry._skill_map)

            # /mcp completion works for both subcommands and configured server names
            sub_comp = [c for c, _ in commands.complete("/mcp a", sess.registry)]
            self.assertEqual(sub_comp, ["/mcp add"])
            srv_comp = [c for c, _ in commands.complete("/mcp test w", sess.registry)]
            self.assertEqual(srv_comp, ["/mcp test wecom"])

            # Unterminated quote in `/mcp add` emits WarningEvent instead of crashing
            from core.events import WarningEvent
            ui.events.clear()
            commands.dispatch(sess, ui, '/mcp add bad "https://example.com')
            self.assertTrue(any(isinstance(e, WarningEvent) for e in ui.events))

            # /mcp test over SSE + Mcp-Session-Id
            ui.events.clear()
            commands.dispatch(sess, ui, "/mcp test wecom")
            self.assertTrue(any(isinstance(e, PanelEvent) and "send_notice" in e.body for e in ui.events))
            self.assertIn("sess-xyz-999", _MockMCPHTTPHandler.seen_session_ids)

            # Activate virtual skill and call remote tool
            sess.registry.activate("mcp:wecom")
            out = json.loads(sess.registry.execute("mcp_wecom_send_notice", {"text": "hello"}))
            self.assertEqual(out["text"], "sent:hello")

            # Disable removes virtual skill; enable restores it; rm cleans up
            commands.dispatch(sess, ui, "/mcp disable wecom")
            self.assertNotIn("mcp:wecom", sess.registry._skill_map)
            commands.dispatch(sess, ui, "/mcp enable wecom")
            self.assertIn("mcp:wecom", sess.registry._skill_map)
            commands.dispatch(sess, ui, "/mcp rm wecom")
            self.assertNotIn("mcp:wecom", sess.registry._skill_map)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
