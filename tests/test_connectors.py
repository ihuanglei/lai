"""Unit tests for chat platform connectors (`connectors/base.py` and `connectors/feishu.py`)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from connectors.base import ChannelBridge, ChannelCallbacks, IncomingMessage, strip_rich_markup
from connectors.manager import split_csv_values
from connectors.providers.feishu import build_markdown_card, clean_feishu_text
from core.events import ExportReadyEvent


class _FakePipe:
    def __init__(self, reply_text: str = "Hello from Colab") -> None:
        self.reply_text = reply_text
        self.calls: list[dict] = []

    def connect(self, progress_runner=None) -> None:
        pass

    def stream_chat(self, payload: dict, progress_runner=None):
        self.calls.append(payload)
        yield {"type": "content", "text": self.reply_text}
        yield {"type": "done"}

    def close(self) -> None:
        pass


class ConnectorsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_root = os.environ.get("LAI_FILES_ROOT")
        os.environ["LAI_FILES_ROOT"] = self._tmp.name
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self) -> None:
        if self._old_root is None:
            os.environ.pop("LAI_FILES_ROOT", None)
        else:
            os.environ["LAI_FILES_ROOT"] = self._old_root
        self._tmp.cleanup()

    def test_bridge_session_isolation_whitelist_dedup_and_commands(self) -> None:
        sent: list[tuple[str, str]] = []
        updated: list[tuple[str, str]] = []
        seq = [0]

        def fake_send(chat_id: str, text: str, reply_to: str = "") -> str:
            seq[0] += 1
            sent.append((chat_id, text))
            return f"msg_{seq[0]}"

        def fake_update(msg_id: str, text: str) -> None:
            updated.append((msg_id, text))

        pipe = _FakePipe("Mocked reply")
        bridge = ChannelBridge(
            callbacks=ChannelCallbacks(send_text=fake_send, update_text=fake_update),
            allowed_users={"ou_alice"},
            pipe_factory=lambda s, r: pipe,
        )

        # Unauthorized user is blocked
        bridge.handle_message(
            IncomingMessage(platform="feishu", chat_id="oc_1", user_id="ou_bob", text="hi", message_id="m0")
        )
        self.assertEqual(len(pipe.calls), 0)
        self.assertIn("白名单", sent[-1][1])

        # Authorized user gets placeholder + patched reply
        ans = bridge.handle_message(
            IncomingMessage(platform="feishu", chat_id="oc_1", user_id="ou_alice", text="hello", message_id="m1")
        )
        self.assertEqual(ans, "Mocked reply")
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0][1], "Mocked reply")

        # Duplicate message_id is ignored
        dup = bridge.handle_message(
            IncomingMessage(platform="feishu", chat_id="oc_1", user_id="ou_alice", text="hello", message_id="m1")
        )
        self.assertEqual(dup, "")
        self.assertEqual(len(pipe.calls), 1)

        # Different chat_id gets an isolated ChatSession sharing the same pipe (and persist=False)
        bridge.handle_message(
            IncomingMessage(platform="feishu", chat_id="oc_2", user_id="ou_alice", text="second chat", message_id="m2")
        )
        self.assertIsNot(bridge.get_session("oc_1"), bridge.get_session("oc_2"))
        self.assertIs(bridge.get_session("oc_1").remote_pipe, bridge.get_session("oc_2").remote_pipe)
        self.assertFalse(bridge.get_session("oc_1").persist)
        from core.session import list_saved_sessions

        self.assertEqual(list_saved_sessions(), [])

        # Slash command works directly over the bridge
        help_reply = bridge.handle_message(
            IncomingMessage(platform="feishu", chat_id="oc_1", user_id="ou_alice", text="/help", message_id="m3")
        )
        self.assertTrue(help_reply)

    def test_bridge_interactive_tool_confirm_and_file_export(self) -> None:
        sent_texts: list[str] = []
        sent_files: list[tuple[str, Path, str]] = []

        callbacks = ChannelCallbacks(
            send_text=lambda cid, txt, r="": (sent_texts.append(txt) or "m_id"),
            send_file=lambda cid, path, cap="": sent_files.append((cid, path, cap)),
        )
        bridge = ChannelBridge(
            callbacks=callbacks,
            interaction_timeout=3.0,
            pipe_factory=lambda s, r: _FakePipe(),
        )

        # Test blocking confirm_tool & ask_user woken up by user replies
        result_box: dict[str, object] = {}

        def run_confirm() -> None:
            from connectors.base import ChannelUIAdapter

            ui = ChannelUIAdapter(
                chat_id="oc_confirm",
                user_id="ou_alice",
                callbacks=callbacks,
                wait_for_reply=bridge._wait_for_reply,
                interaction_timeout=3.0,
            )
            result_box["choice"] = ui.confirm_tool("demo_tool", {"k": "v"}, label="Demo")
            result_box["ask"] = ui.ask_user("Proceed?", ["Yes", "No"], allow_custom=False)

            # Also verify ExportReadyEvent forwards file via send_file callback
            from core.workspace import get_workspace_dir

            f = get_workspace_dir() / "report.xlsx"
            f.write_bytes(b"xlsx")
            ui.on_event(ExportReadyEvent(file_path=f, filename="report.xlsx", row_count=12))

        t = threading.Thread(target=run_confirm)
        t.start()
        for _ in range(50):
            if "oc_confirm" in bridge._pending:
                break
            time.sleep(0.02)
        first_waiter = bridge._pending.get("oc_confirm")
        bridge.handle_message(
            IncomingMessage(platform="feishu", chat_id="oc_confirm", user_id="ou_alice", text="y", message_id="m_y")
        )
        for _ in range(50):
            cur_waiter = bridge._pending.get("oc_confirm")
            if cur_waiter is not None and cur_waiter is not first_waiter:
                break
            time.sleep(0.02)
        bridge.handle_message(
            IncomingMessage(platform="feishu", chat_id="oc_confirm", user_id="ou_alice", text="1", message_id="m_1")
        )
        t.join(timeout=3.0)

        self.assertEqual(result_box.get("choice"), "allow")
        ask_res = result_box.get("ask")
        self.assertIsInstance(ask_res, dict)
        assert isinstance(ask_res, dict)
        self.assertEqual(ask_res.get("selected"), "Yes")
        self.assertEqual(ask_res.get("mode"), "option")
        self.assertEqual(len(sent_files), 1)
        self.assertEqual(sent_files[0][1].name, "report.xlsx")
        self.assertIn("12 rows", sent_files[0][2])

    def test_feishu_helpers(self) -> None:
        self.assertEqual(clean_feishu_text('{"text": "@_user_1  今天北京天气怎么样 "}'), "今天北京天气怎么样")
        card = json.loads(build_markdown_card("**Hello**"))
        self.assertEqual(card["elements"][0]["tag"], "markdown")
        self.assertEqual(card["elements"][0]["content"], "**Hello**")
        self.assertEqual(strip_rich_markup("[bold cyan]Title[/bold cyan]"), "Title")
        self.assertEqual(split_csv_values("ou_1, ou_2  ou_3"), {"ou_1", "ou_2", "ou_3"})

    def test_connector_manager_secrets_and_connect_command(self) -> None:
        from unittest.mock import patch

        import connectors.commands  # noqa: F401
        from connectors import manager as conn_mgr
        from core.commands import commands
        from core.protocols import HeadlessUIAdapter
        from core.session import ChatSession

        secrets_file = self.tmp_path / ".secrets.json"
        with patch.object(conn_mgr, "SECRETS_FILE", secrets_file):
            self.assertFalse(conn_mgr.is_connector_configured("feishu"))
            conn_mgr.save_connector_config(
                "feishu",
                {"app_id": "cli_123", "app_secret": "sec_abc", "allowed_users": "ou_1"},
            )
            self.assertTrue(conn_mgr.is_connector_configured("feishu"))
            cfg = conn_mgr.load_connector_config("feishu")
            self.assertEqual(cfg["app_id"], "cli_123")
            self.assertEqual(cfg["app_secret"], "sec_abc")

            # Re-saving with blank secret preserves previous secret
            conn_mgr.save_connector_config(
                "feishu",
                {"app_id": "cli_123", "app_secret": "", "allowed_users": "ou_1,ou_2"},
            )
            cfg2 = conn_mgr.load_connector_config("feishu")
            self.assertEqual(cfg2["app_secret"], "sec_abc")
            self.assertEqual(cfg2["allowed_users"], "ou_1,ou_2")

            # /connect status command works cleanly via core.commands
            session = ChatSession(session="t", remote_dir="/tmp")
            ui = HeadlessUIAdapter()
            handled, _ = commands.dispatch(session, ui, "/connect status")
            self.assertTrue(handled)
            self.assertTrue(len(ui.events) >= 1)

            # 1st, 2nd, and 3rd-level Tab completions for /connect
            lvl2 = [c for c, _ in commands.complete("/connect ")]
            self.assertIn("/connect feishu ", lvl2)
            self.assertIn("/connect status", lvl2)
            lvl3 = [c for c, _ in commands.complete("/connect feishu s")]
            self.assertIn("/connect feishu start", lvl3)
            self.assertIn("/connect feishu status", lvl3)
            self.assertIn("/connect feishu send ", lvl3)
            self.assertIn("/connect feishu stop", lvl3)
            self.assertEqual(commands.complete("/connect feishu send hello"), [])

    def test_base_connector_protocol_and_outbound_skill(self) -> None:
        from unittest.mock import patch

        from connectors import manager as conn_mgr
        from connectors.base import BaseConnector
        from connectors.providers.feishu import infer_receive_id_type
        from core.skills import SkillRegistry

        self.assertEqual(infer_receive_id_type("ou_abc"), "open_id")
        self.assertEqual(infer_receive_id_type("oc_xyz"), "chat_id")
        self.assertEqual(infer_receive_id_type("on_123"), "union_id")

        sent_msgs: list[tuple[str, str]] = []
        sent_files: list[tuple[str, Path, str]] = []

        class FakeConnector(BaseConnector):
            def send_message(self, target: str, text: str) -> str:
                sent_msgs.append((target, text))
                return "om_123"

            def send_file(self, target: str, file_path: Path, caption: str = "") -> None:
                sent_files.append((target, file_path, caption))

            def default_target(self) -> str:
                return "ou_self"

            def run_forever(self) -> None:
                pass

        reg = SkillRegistry()
        # `connect` is declared eager: true, so its tools are pre-activated immediately
        self.assertIsNotNone(reg.get_tool("chat_send_message"))
        self.assertTrue(reg.get_tool("chat_send_message").requires_confirm)

        from core.workspace import get_workspace_dir

        f = get_workspace_dir() / "summary.md"
        f.write_text("# hi\n", encoding="utf-8")

        outside = self.tmp_path / "outside.txt"
        outside.write_text("secret\n", encoding="utf-8")
        secret_file = get_workspace_dir() / ".secrets.json"
        secret_file.write_text("{}\n", encoding="utf-8")

        with patch.object(conn_mgr, "create_connector", return_value=FakeConnector()):
            res_msg = json.loads(
                reg.execute("chat_send_message", {"platform": "feishu", "text": "Hello from TUI"})
            )
            self.assertEqual(res_msg["status"], "sent")
            self.assertEqual(res_msg["target"], "ou_self")
            self.assertEqual(sent_msgs, [("ou_self", "Hello from TUI")])

            res_file = json.loads(
                reg.execute("chat_send_file", {"platform": "feishu", "file_path": str(f)})
            )
            self.assertEqual(res_file["status"], "sent")
            self.assertEqual(res_file["filename"], "summary.md")
            self.assertEqual(len(sent_files), 1)

            # Out-of-workspace and sensitive files must be rejected by the send_file sandbox guard
            res_out = json.loads(
                reg.execute("chat_send_file", {"platform": "feishu", "file_path": str(outside)})
            )
            self.assertIn("error", res_out)
            res_sec = json.loads(
                reg.execute("chat_send_file", {"platform": "feishu", "file_path": str(secret_file)})
            )
            self.assertIn("error", res_sec)
            self.assertEqual(len(sent_files), 1)

            # Daemon state JSON inside `.lai/` must also be blocked from outbound upload
            daemon_state = get_workspace_dir() / "pipe_lai.json"
            daemon_state.write_text('{"token":"secret"}\n', encoding="utf-8")
            res_daemon = json.loads(
                reg.execute("chat_send_file", {"platform": "feishu", "file_path": str(daemon_state)})
            )
            self.assertIn("error", res_daemon)

    def test_export_ready_event_enforces_sandbox_and_pending_pop_is_atomic(self) -> None:
        from connectors.base import (
            ChannelBridge,
            ChannelCallbacks,
            ChannelUIAdapter,
            IncomingMessage,
            _PendingInteraction,
        )
        from core.events import ExportReadyEvent
        from core.workspace import get_workspace_dir

        uploaded: list[Path] = []
        cb = ChannelCallbacks(
            send_text=lambda cid, txt, rto: "",
            send_file=lambda cid, fp, cap: uploaded.append(fp),
        )
        ui = ChannelUIAdapter(
            chat_id="oc_1",
            user_id="ou_owner",
            callbacks=cb,
            wait_for_reply=lambda *a: None,
        )

        outside = self.tmp_path / "escape.xlsx"
        outside.write_text("x", encoding="utf-8")
        ui.on_event(ExportReadyEvent(file_path=outside, filename="escape.xlsx"))
        self.assertEqual(uploaded, [])
        self.assertEqual(len(ui.notices), 1)

        inside = get_workspace_dir() / "report.xlsx"
        inside.write_text("ok", encoding="utf-8")
        ui.on_event(ExportReadyEvent(file_path=inside, filename="report.xlsx"))
        self.assertEqual(len(uploaded), 1)

        # try_resolve_pending must atomically pop and reject empty user_id when bound to a user
        bridge = ChannelBridge(callbacks=cb, session_name="test")
        waiter = _PendingInteraction(user_id="ou_owner")
        bridge._pending["oc_1"] = waiter

        self.assertFalse(bridge.try_resolve_pending(IncomingMessage("feishu", "oc_1", "", "y")))
        self.assertTrue(bridge.try_resolve_pending(IncomingMessage("feishu", "oc_1", "ou_owner", "y")))
        # Second immediate message must NOT overwrite the already-resolved waiter
        self.assertFalse(bridge.try_resolve_pending(IncomingMessage("feishu", "oc_1", "ou_owner", "follow-up")))
        self.assertEqual(waiter.reply, "y")
        bridge.close()

    def test_wecom_provider_discovery_frames_webhook_and_sandbox(self) -> None:
        from unittest.mock import patch

        from connectors import manager as conn_mgr
        from connectors.providers.wecom import (
            WeComConnector,
            build_respond_stream_frame,
            build_send_msg_frame,
            build_subscribe_frame,
            clean_wecom_text,
            infer_chat_type,
            parse_inbound_callback,
        )
        from core.workspace import get_workspace_dir

        # Auto-discovered alongside feishu
        spec = conn_mgr.get_connector_spec("wecom")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec.name, "wecom")
        self.assertEqual(spec.required_module, "websockets")

        # Frame builders & inbound parser
        self.assertEqual(clean_wecom_text("@LAI机器人  查询今天日程 "), "查询今天日程")
        self.assertEqual(infer_chat_type("wr_group_1"), 2)
        self.assertEqual(infer_chat_type("zhangsan"), 1)
        sub = build_subscribe_frame("bot_1", "sec_1", req_id="r1")
        self.assertEqual(sub["cmd"], "aibot_subscribe")
        self.assertEqual(sub["body"]["bot_id"], "bot_1")

        stream_f = build_respond_stream_frame("r1", "wr_1", "s1", "hello", finish=True)
        self.assertEqual(stream_f["cmd"], "aibot_respond_msg")
        self.assertTrue(stream_f["body"]["stream"]["finish"])

        send_f = build_send_msg_frame("wr_1", "**hi**", req_id="r2")
        self.assertEqual(send_f["cmd"], "aibot_send_msg")
        self.assertEqual(send_f["body"]["chat_type"], 2)

        parsed = parse_inbound_callback(
            {
                "cmd": "aibot_msg_callback",
                "headers": {"req_id": "req_99"},
                "body": {
                    "msgid": "m_99",
                    "chattype": "group",
                    "chatid": "wr_room",
                    "from": {"userid": "zhangsan"},
                    "msgtype": "text",
                    "text": {"content": "@LAI 查一下考勤"},
                },
            }
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        incoming, req_id, chat_type = parsed
        self.assertEqual(incoming.platform, "wecom")
        self.assertEqual(incoming.chat_id, "wr_room")
        self.assertEqual(incoming.user_id, "zhangsan")
        self.assertEqual(incoming.text, "查一下考勤")
        self.assertEqual(req_id, "req_99")
        self.assertEqual(chat_type, 2)

        # Webhook outbound delivery + file sandbox guard
        conn = WeComConnector(
            bot_id="bot_1",
            secret="sec_1",
            webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo",
        )
        self.assertEqual(conn.default_target(), "webhook")

        sent_bodies: list[dict] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return b'{"errcode": 0, "errmsg": "ok"}'

        def _fake_urlopen(req, timeout=15):
            sent_bodies.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            msg_id = conn.send_message("webhook", "### Hello WeCom")
            self.assertTrue(msg_id.startswith("webhook_"))
            self.assertEqual(sent_bodies[-1]["markdown"]["content"], "### Hello WeCom")

            # Inside workspace file succeeds; outside workspace is blocked by sandbox
            ok_file = get_workspace_dir() / "report.md"
            ok_file.write_text("# ok", encoding="utf-8")
            conn.send_file("webhook", ok_file, caption="Daily report")
            self.assertIn("report.md", sent_bodies[-1]["markdown"]["content"])

            outside = self.tmp_path / "secret.txt"
            outside.write_text("no", encoding="utf-8")
            with self.assertRaises(PermissionError):
                conn.send_file("webhook", outside)
        conn.bridge.close()


if __name__ == "__main__":
    unittest.main()
