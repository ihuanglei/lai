"""Async Textual pilot tests for LaiTuiApp modals, paste/drop, attachment bar, and busy guard."""

from __future__ import annotations

import os
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from textual.events import Paste

from core.session import ChatSession
from core.skills import SkillRegistry
from ui.tui.app import LaiTuiApp
from ui.tui.modals import AskUserModal, FormModal


def _make_png() -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    raw = b"\x00\xff\x00\x00\x00\xff\x00\x00\x00\x00\xff\x00\x00\xff\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class TuiTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_root = os.environ.get("LAI_FILES_ROOT")
        self._old_secrets = os.environ.get("LAI_SECRETS_FILE")
        self._old_auto_rg = os.environ.get("LAI_AUTO_DOWNLOAD_RG")
        os.environ["LAI_FILES_ROOT"] = self._tmp.name
        self.tmp_path = Path(self._tmp.name)
        os.environ["LAI_SECRETS_FILE"] = str(self.tmp_path / ".secrets.json")
        os.environ["LAI_AUTO_DOWNLOAD_RG"] = "0"

    def tearDown(self) -> None:
        if self._old_root is None:
            os.environ.pop("LAI_FILES_ROOT", None)
        else:
            os.environ["LAI_FILES_ROOT"] = self._old_root
        if self._old_secrets is None:
            os.environ.pop("LAI_SECRETS_FILE", None)
        else:
            os.environ["LAI_SECRETS_FILE"] = self._old_secrets
        if self._old_auto_rg is None:
            os.environ.pop("LAI_AUTO_DOWNLOAD_RG", None)
        else:
            os.environ["LAI_AUTO_DOWNLOAD_RG"] = self._old_auto_rg
        self._tmp.cleanup()

    def _make_zero_skill_app(self, auto_connect: bool = False) -> LaiTuiApp:
        empty = self.tmp_path / "empty_skills"
        empty.mkdir(exist_ok=True)
        sess = ChatSession(session="test", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty))
        return LaiTuiApp(session=sess, auto_connect=auto_connect)

    async def test_paste_drag_drop_and_normal_text(self) -> None:
        img = self.tmp_path / "shot 1.png"
        img.write_bytes(_make_png())
        escaped = str(img).replace(" ", "\\ ")

        app = self._make_zero_skill_app()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            bar = app.query_one("#attachment-bar")
            inp = app.query_one("#chat-input")
            self.assertEqual(bar.styles.display, "none")

            app.screen.post_message(Paste(escaped))
            await pilot.pause(0.1)
            self.assertEqual(len(app.session.pending_attachments), 1)
            self.assertEqual(inp.text, "")
            self.assertEqual(bar.styles.display, "block")

            app.screen.post_message(Paste("hello world"))
            await pilot.pause(0.1)
            self.assertEqual(inp.text, "hello world")

            await pilot.press("ctrl+x")
            await pilot.pause(0.05)
            self.assertEqual(len(app.session.pending_attachments), 0)
            self.assertEqual(bar.styles.display, "none")

    async def test_ask_user_and_form_modals(self) -> None:
        app = self._make_zero_skill_app()
        async with app.run_test(size=(100, 32)) as pilot:
            await pilot.pause(0.05)

            # AskUserModal pure input: visible 1-row content, double-click does not dismiss
            res: dict = {}
            app.push_screen(AskUserModal("New name?"), lambda v: res.update({"v": v}))
            await pilot.pause(0.1)
            inp = app.screen.query_one("#ask-custom-input")
            self.assertEqual(inp.content_size.height, 1)
            await pilot.click("#ask-custom-input", times=2)
            await pilot.pause(0.05)
            self.assertEqual(len(app.screen_stack), 2)
            await pilot.press("L", "A", "I", "enter")
            await pilot.pause(0.05)
            self.assertEqual(res["v"]["user_input"], "LAI")

            # FormModal: secret masking + required field validation + submit
            form_out: dict = {}
            app.push_screen(
                FormModal(
                    "Connect",
                    [
                        {"key": "alias", "label": "Alias", "required": True},
                        {"key": "secret", "label": "Secret", "secret": True, "required": True},
                    ],
                ),
                lambda v: form_out.update({"v": v}),
            )
            await pilot.pause(0.1)
            f0 = app.screen.query_one("#form-field-0")
            f1 = app.screen.query_one("#form-field-1")
            self.assertEqual(f0.content_size.height, 1)
            self.assertTrue(f1.password)

            await pilot.click("#btn-submit")
            await pilot.pause(0.25)
            self.assertEqual(len(app.screen_stack), 2)

            f0.value = "demo"
            f1.value = "s3cr3t"
            await pilot.pause(0.05)
            await pilot.click("#btn-submit")
            await pilot.pause(0.1)
            self.assertEqual(len(app.screen_stack), 1)
            self.assertEqual(form_out["v"], {"alias": "demo", "secret": "s3cr3t"})

    async def test_submit_sets_busy_synchronously_to_block_double_enter(self) -> None:
        app = self._make_zero_skill_app()
        started: list[str] = []

        def fake_worker(user_input: str) -> None:
            started.append(user_input)

        app._handle_submission = fake_worker  # type: ignore[method-assign]
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            app._submit_text("first")
            app._submit_text("second")
            self.assertTrue(app._busy)
            self.assertEqual(started, ["first"])

    async def test_markup_special_chars_in_tool_output_and_messages_never_crash(self) -> None:
        app = self._make_zero_skill_app()
        tricky_output = '{"url": "https://example.com/a?x=1&questionId=2188", "raw": "\\\\[bold] [foo=bar&baz]"}'
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            app.append_user_message(r"\[red] &questionId=2188")
            app.append_tool_start("web_search", {"query": r"\[tag] &foo=1"}, label="联网搜索")
            app.append_tool_start("export_csv", {"name": "out.csv"}, label="导出文件")
            self.assertEqual(len(app._active_tools), 2)
            app.finish_tool_call("web_search", tricky_output, approved=True)
            exp = self.tmp_path / "out.csv"
            exp.write_text("a,b\n1,2\n", encoding="utf-8")
            app.append_export_card(exp, row_count=1, tool_name="export_csv")
            self.assertEqual(len(app._active_tools), 0)
            handle = await app.begin_assistant_stream(expand_think=False, raw_mode=True, assistant_name="LAI")
            app.update_stream_thinking(handle, "Thinking", r"\[tag] &questionId=2188", force_expand=True)
            app.update_stream_answer(handle, r"\[tag] &questionId=2188", raw_mode=True)
            app.append_divider_banner("Conversation compacted", "12 messages summarized · context 46.1k → ~5.2k (1.8k summary) · took 6.4s")
            await pilot.pause(0.05)
            self.assertFalse(handle["thinking_box"].collapsed)
            self.assertEqual(len(app.query(".divider-banner")), 1)

    async def test_unexpected_worker_exception_does_not_crash_and_logs_error(self) -> None:
        from core.session import get_daily_log_file, get_error_log_file

        app = self._make_zero_skill_app()

        def boom(user_input: str) -> str:
            raise RuntimeError("simulated UI crash")

        app.engine.run_turn = boom  # type: ignore[method-assign]
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            app._submit_text("trigger boom")
            await pilot.pause(0.25)
            self.assertFalse(app._busy)
            self.assertTrue(any("simulated UI crash" in str(w.render()) for w in app.query(".event-err")))
            self.assertIn("simulated UI crash", get_error_log_file().read_text(encoding="utf-8"))
            self.assertIn("simulated UI crash", get_daily_log_file().read_text(encoding="utf-8"))

    async def test_startup_probe_connected_and_offline(self) -> None:
        # 0) Unconfigured fresh start: does NOT implicitly probe Colab or show errors
        app_new = self._make_zero_skill_app(auto_connect=True)
        async with app_new.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.1)
            self.assertEqual(app_new._conn_state, "unconfigured")
            self.assertEqual(len(app_new.query(".event-err")), 0)
            self.assertEqual(len(app_new.query(".event-warn")), 0)
            self.assertGreaterEqual(len(app_new.query(".event-info")), 1)

        # 1) Connected case
        app_ok = self._make_zero_skill_app(auto_connect=True)
        app_ok.session.model_profile = "colab"
        pipe_ok = app_ok.session.get_pipe()
        pipe_ok.connect = lambda *a, **kw: None  # type: ignore[method-assign]
        pipe_ok.is_alive = lambda: True  # type: ignore[method-assign]
        async with app_ok.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.15)
            self.assertEqual(app_ok._conn_state, "connected")
            self.assertIn("Colab", str(app_ok.query_one("#status-bar").render()))
            self.assertEqual(len(app_ok.query(".event-err")), 0)

        # 2) Offline case
        app_fail = self._make_zero_skill_app(auto_connect=True)
        app_fail.session.model_profile = "colab"
        pipe_fail = app_fail.session.get_pipe()

        def fail_connect(*a, **kw) -> None:
            raise RuntimeError("session not found")

        pipe_fail.connect = fail_connect  # type: ignore[method-assign]
        async with app_fail.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.15)
            self.assertEqual(app_fail._conn_state, "offline")
            self.assertTrue(any("session not found" in str(w.render()) for w in app_fail.query(".event-warn")))

    async def test_transient_drawer_readonly_while_busy_and_engine_cancel(self) -> None:
        import threading

        app = self._make_zero_skill_app()
        started = threading.Event()
        released = threading.Event()

        from core.backends.base import InferenceBackend

        class SlowStreamPipe(InferenceBackend):
            def __init__(self) -> None:
                self.profile_name = "test"
                self.remote_model = "slow-model"
                self._closed_intentionally = False

            def connect(self, *a, **kw) -> None:
                pass

            def is_alive(self) -> bool:
                return not self._closed_intentionally

            def request_status(self, *a, **kw) -> str:
                return "ok"

            def close(self) -> None:
                self._closed_intentionally = True
                released.set()

            def stream_chat(self, payload, progress_runner=None):
                started.set()
                yield {"type": "content", "text": "part1 "}
                released.wait(timeout=3.0)
                if not self._closed_intentionally:
                    yield {"type": "content", "text": "part2"}
                    yield {"type": "done"}

        app.session.model_profile = "colab"
        app.session.remote_pipe = SlowStreamPipe()  # type: ignore[assignment]

        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            # Start a slow turn
            app._submit_text("long running question")
            await pilot.pause(0.1)
            self.assertTrue(started.is_set())
            self.assertTrue(app._busy)

            # While busy, read-only `/help` runs and renders in bottom transient drawer (not chat-scroll)
            app._submit_text("/help")
            await pilot.pause(0.15)
            drawer = app.query_one("#transient-drawer")
            dscroll = app.query_one("#drawer-scroll")
            composer = app.query_one("#chat-input")
            self.assertEqual(drawer.styles.display, "block")
            self.assertTrue(composer.disabled)
            self.assertTrue(dscroll.can_focus)
            self.assertTrue(dscroll.has_focus)
            self.assertEqual(len(app.query("#chat-scroll .panel-card")), 0)

            # First Esc closes the transient drawer, re-enables composer, without cancelling inference
            await pilot.press("escape")
            await pilot.pause(0.05)
            self.assertEqual(drawer.styles.display, "none")
            self.assertFalse(dscroll.can_focus)
            self.assertFalse(composer.disabled)
            self.assertTrue(app._busy)

            # Second Esc cancels the active inference cleanly without emitting ErrorEvent
            await pilot.press("escape")
            await pilot.pause(0.25)
            self.assertFalse(app._busy)
            self.assertEqual(len(app.query(".event-err")), 0)
            self.assertGreaterEqual(len(app.query(".event-warn")), 1)

    async def test_ui_thread_modal_guard_and_multiline_history(self) -> None:
        from ui.tui.modals import ConfirmExitModal
        from ui.tui.widgets import append_input_history, load_input_history

        app = self._make_zero_skill_app()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            # Calling _show_modal on the UI thread must fail fast instead of deadlocking
            with self.assertRaises(RuntimeError):
                app.ui_adapter._show_modal(ConfirmExitModal())

            # Busy submission must NOT erase the user's drafted composer text
            app._busy = True
            composer = app.query_one("#chat-input")
            composer.set_text("my draft message")
            app._on_input_submitted(composer.Submitted(composer, "my draft message"))
            self.assertEqual(composer.text, "my draft message")
            app._busy = False

        # Multiline input history including `#` lines round-trips cleanly
        hist_path, _ = load_input_history()
        append_input_history(hist_path, "line 1\n# heading\nline 3")
        _, loaded = load_input_history()
        self.assertEqual(loaded[-1], "line 1\n# heading\nline 3")

    async def test_markdown_table_wraps_full_cjk_text_without_truncation(self) -> None:
        md_table = (
            "| 阶段 | 表现 | 实际逻辑 |\n"
            "| --- | --- | --- |\n"
            "| 《生化危机1》 | 封死蜂巢、杀掉全部员工 | 执行隔离协议 |\n"
            "| 《启示录》 | 开始向爱丽丝传递情报、给她开绿灯 | 权限冲突转而合作 |\n"
        )
        app = self._make_zero_skill_app()
        async with app.run_test(size=(90, 24)) as pilot:
            await pilot.pause(0.05)
            handle = await app.begin_assistant_stream(expand_think=False, raw_mode=False, assistant_name="LAI")
            app.update_stream_answer(handle, md_table, raw_mode=False)
            await pilot.pause(0.1)

            rendered = "\n".join(
                "".join(seg.text for seg in strip)
                for strip in app.screen._compositor.render_strips(app.screen.size)
            )
            self.assertNotIn("…", rendered)
            for snippet in ("封死蜂巢", "全部员", "开始向爱丽丝", "给她开绿灯", "权限冲突转而合作"):
                self.assertIn(snippet, rendered)

    async def test_streaming_markdown_auto_scrolls_to_bottom(self) -> None:
        from textual.containers import VerticalScroll

        app = self._make_zero_skill_app()
        async with app.run_test(size=(80, 14)) as pilot:
            await pilot.pause(0.05)
            handle = await app.begin_assistant_stream(expand_think=False, raw_mode=False, assistant_name="LAI")
            acc = ""
            for i in range(8):
                acc += f"\n\n### Section {i}\n- line a\n- line b\n- line c\n- line d\n- line e"
                app.update_stream_answer(handle, acc, raw_mode=False)
                await pilot.pause(0.05)
            await pilot.pause(0.1)
            scroll = app.query_one("#chat-scroll", VerticalScroll)
            self.assertGreater(scroll.max_scroll_y, 20)
            self.assertGreaterEqual(scroll.scroll_y, scroll.max_scroll_y - 1)

            # Scrolling up manually pauses auto-follow so new chunks do not yank the viewport
            scroll.scroll_to(y=0, animate=False)
            await pilot.pause(0.05)
            acc += "\n\n### Section Extra\n- line 1\n- line 2\n- line 3\n- line 4"
            app.update_stream_answer(handle, acc, raw_mode=False)
            await pilot.pause(0.1)
            self.assertLess(scroll.scroll_y, 5)


if __name__ == "__main__":
    unittest.main()
