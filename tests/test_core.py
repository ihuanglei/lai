"""Unit tests for core modules: pipe, engine, skills registry, workspace, and attachments."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path

from core.attachments import extract_local_paths_from_paste, load_attachment, materialize_attachment, prune_old_uploads
from core.commands import commands
from core.engine import AgentEngine
from core.events import AttachmentsChangedEvent, ExportReadyEvent
from core.pipe import PersistentColabPipe
from core.protocols import HeadlessUIAdapter
from core.session import ChatSession
from core.skills import SkillRegistry
from core.workspace import copy_to_downloads


def _make_png() -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    raw = b"\x00\xff\x00\x00\x00\xff\x00\x00\x00\x00\xff\x00\x00\xff\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class CoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_root = os.environ.get("LAI_FILES_ROOT")
        self._old_secrets = os.environ.get("LAI_SECRETS_FILE")
        os.environ["LAI_FILES_ROOT"] = self._tmp.name
        self.tmp_path = Path(self._tmp.name)
        os.environ["LAI_SECRETS_FILE"] = str(self.tmp_path / ".secrets.json")

    def tearDown(self) -> None:
        if self._old_root is None:
            os.environ.pop("LAI_FILES_ROOT", None)
        else:
            os.environ["LAI_FILES_ROOT"] = self._old_root
        if self._old_secrets is None:
            os.environ.pop("LAI_SECRETS_FILE", None)
        else:
            os.environ["LAI_SECRETS_FILE"] = self._old_secrets
        self._tmp.cleanup()

    def test_zero_skill_isolation(self) -> None:
        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        reg = SkillRegistry(skills_dir=empty)
        self.assertEqual(reg.skills, [])
        session = ChatSession(session="zero", remote_dir="/tmp", registry=reg)
        ui = HeadlessUIAdapter()
        self.assertNotIn("/cred", [c.strip() for c, _ in commands.completion_items(reg)])
        self.assertTrue(commands.dispatch(session, ui, "/skills")[0])
        self.assertTrue(commands.dispatch(session, ui, "/help")[0])

    def test_skill_registry_dedup_cache_and_path_escape(self) -> None:
        skills_dir = self.tmp_path / "custom_skills"
        sk_dir = skills_dir / "demo"
        (sk_dir / "scripts").mkdir(parents=True)
        (sk_dir / "SKILL.md").write_text(
            "---\nname: demo\ndescription: Demo skill\nentry: scripts/mod.py\ncommand: /demo\n---\n\nLong instructions body.",
            encoding="utf-8",
        )
        (sk_dir / "scripts/mod.py").write_text(
            "LOAD_COUNT = 1\n"
            "def _cmd(session, ui, arg): return 'ok'\n"
            "COMMANDS = {'/demo': _cmd}\n"
            "TOOLS = [{'name': 'demo_echo', 'description': 'echo', 'handler': lambda: {'ok': True}}]\n",
            encoding="utf-8",
        )
        # Sibling directory with matching prefix to verify is_relative_to blocks escape
        evil_dir = skills_dir / "demo_evil"
        evil_dir.mkdir(parents=True)
        (evil_dir / "pwn.py").write_text("TOOLS = []\n", encoding="utf-8")
        esc_dir = skills_dir / "escape"
        esc_dir.mkdir(parents=True)
        (esc_dir / "SKILL.md").write_text(
            "---\nname: escape\ndescription: bad\nentry: ../demo_evil/pwn.py\n---\nbody",
            encoding="utf-8",
        )

        reg = SkillRegistry(skills_dir=skills_dir)

        # Dispatching command before activation caches module; activate reuses same module instance
        handled, res = reg.dispatch_skill_command("/demo", None, None, "")
        self.assertTrue(handled)
        self.assertEqual(res, "ok")
        mod_before = reg._module_cache["demo"]

        first = reg.activate("demo")
        self.assertEqual(first["status"], "activated")
        self.assertIn("Long instructions body.", first["instructions"])
        self.assertIs(reg._module_cache["demo"], mod_before)

        # Second activate returns compact already_active without re-injecting instructions
        second = reg.activate("demo")
        self.assertEqual(second["status"], "already_active")
        self.assertNotIn("instructions", second)

        # Prefix-collision path escape must raise ValueError
        with self.assertRaises(ValueError):
            reg.activate("escape")

    def test_engine_restores_attachments_on_first_turn_failure(self) -> None:
        img = self.tmp_path / "shot.png"
        img.write_bytes(_make_png())

        class FailingPipe:
            def connect(self, progress_runner=None) -> None:
                raise RuntimeError("remote down")

            def close(self) -> None:
                pass

        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        session = ChatSession(session="t", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty))
        session.remote_pipe = FailingPipe()  # type: ignore[assignment]
        session.attach_path(img)

        ui = HeadlessUIAdapter()
        engine = AgentEngine(session=session, ui=ui)
        reply = engine.run_turn("analyze this")
        self.assertEqual(reply, "")
        self.assertEqual(len(session.pending_attachments), 1)
        self.assertEqual(session.pending_attachments[0].name, "shot.png")
        self.assertTrue(any(isinstance(e, AttachmentsChangedEvent) and e.count == 1 for e in ui.events))

        from core.session import get_daily_log_file, get_error_log_file

        self.assertIn("remote down", get_daily_log_file().read_text(encoding="utf-8"))
        self.assertIn("remote down", get_error_log_file().read_text(encoding="utf-8"))

    def test_engine_finalizes_when_thinking_omits_closing_tag(self) -> None:
        calls_seen: list[dict] = []

        class ThinkingOnlyThenFinalPipe:
            def connect(self, progress_runner=None) -> None:
                pass

            def close(self) -> None:
                pass

            def stream_chat(self, payload, progress_runner=None):
                calls_seen.append(dict(payload))
                if len(calls_seen) == 1:
                    yield {"type": "thinking", "text": "Forgot to close think tag and wrote answer here"}
                    yield {"type": "done"}
                else:
                    yield {"type": "content", "text": "Clean final answer."}
                    yield {"type": "done"}

        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        session = ChatSession(session="t", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty))
        session.remote_pipe = ThinkingOnlyThenFinalPipe()  # type: ignore[assignment]
        engine = AgentEngine(session=session, ui=HeadlessUIAdapter())
        reply = engine.run_turn("check schedule")
        self.assertEqual(reply, "Clean final answer.")
        self.assertEqual(len(calls_seen), 2)
        self.assertTrue(calls_seen[0]["think"])
        self.assertFalse(calls_seen[1]["think"])
        self.assertEqual(session.messages[-1], {"role": "assistant", "content": "Clean final answer."})

    def test_generic_export_event_without_hardcoded_tool_name(self) -> None:
        from core.hooks import ExportHook, ToolCallContext, TurnContext

        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        session = ChatSession(session="t", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty))
        ui = HeadlessUIAdapter(auto_approve=True)
        hook = ExportHook()
        ctx = TurnContext(session=session, ui=ui, user_input="export", log_user_text="export")
        call = ToolCallContext(
            name="custom_any_exporter",
            arguments={},
            label="custom_any_exporter",
            interactive=False,
            requires_confirm=False,
        )

        out_file = self.tmp_path / "summary.csv"
        out_file.write_text("k,v\na,1\n", encoding="utf-8")
        redacted = hook.on_tool_post_execute(
            ctx,
            call,
            json.dumps({"status": "exported", "file": str(out_file), "filename": "summary.csv", "row_count": 1}),
        )
        self.assertTrue(any(isinstance(e, ExportReadyEvent) and e.filename == "summary.csv" for e in ui.events))
        self.assertNotIn(str(out_file), redacted)

    def test_pipe_stderr_drain_and_clean_close_race(self) -> None:
        pipe = PersistentColabPipe("test")
        # Spawn a tiny local python child that prints >100KB to stderr without blocking, then exits when closed
        code = (
            "import sys, time\n"
            "for i in range(2500):\n"
            "    sys.stderr.write('warn line ' + ('x' * 50) + '\\n')\n"
            "sys.stderr.flush()\n"
            "sys.stdout.write('{\"type\":\"done\"}\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(5)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        pipe._proc = proc
        pipe._closed_intentionally = False
        pipe._start_stderr_drain(proc)
        # Child must reach stdout output without deadlocking on >128KB stderr
        line = proc.stdout.readline()  # type: ignore[union-attr]
        self.assertIn("done", line)
        pipe.close()
        self.assertTrue(pipe._closed_intentionally)
        self.assertIsNone(pipe._proc)

    def test_copy_to_downloads_avoids_overwrite_and_save_under_workspace(self) -> None:
        dl_dir = self.tmp_path / "Downloads"
        src = self.tmp_path / "report.xlsx"
        src.write_text("v1", encoding="utf-8")

        d1 = copy_to_downloads(src, downloads_dir=dl_dir)
        self.assertEqual(d1.name, "report.xlsx")
        src.write_text("v2", encoding="utf-8")
        d2 = copy_to_downloads(src, downloads_dir=dl_dir)
        self.assertEqual(d2.name, "report (1).xlsx")
        self.assertEqual(d1.read_text(encoding="utf-8"), "v1")
        self.assertEqual(d2.read_text(encoding="utf-8"), "v2")

        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        session = ChatSession(session="t", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty))
        saved = session.save_transcript()
        self.assertEqual(saved.parent.name, "transcripts")
        self.assertTrue(saved.is_file())

    def test_attachments_and_upload_pruning(self) -> None:
        img = self.tmp_path / "a b.png"
        img.write_bytes(_make_png())
        queued_img = load_attachment(img)
        self.assertEqual(queued_img.kind, "image")
        self.assertEqual(queued_img.image_b64, "")  # lazy: not encoded until send time
        mat_img = materialize_attachment(queued_img)
        self.assertTrue(bool(mat_img.image_b64))
        self.assertEqual(extract_local_paths_from_paste(str(img).replace(" ", "\\ ")), [img.resolve()])
        self.assertEqual(extract_local_paths_from_paste("regular prose text"), [])

        video = self.tmp_path / "demo.mp4"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        queued_vid = load_attachment(video)
        self.assertEqual(queued_vid.kind, "path")
        self.assertEqual(queued_vid.icon, "🎬")
        self.assertIs(materialize_attachment(queued_vid), queued_vid)
        video.unlink()
        with self.assertRaises(FileNotFoundError):
            materialize_attachment(queued_vid)

        pdf = self.tmp_path / "doc.pdf"
        pdf.write_bytes(b"%PDF-1.4\x00binary")
        queued_pdf = load_attachment(pdf)
        self.assertEqual(queued_pdf.text_content, "")
        mat_pdf = materialize_attachment(queued_pdf)
        self.assertEqual(mat_pdf.kind, "path")
        self.assertEqual(mat_pdf.text_content, "")

        txt = self.tmp_path / "note.txt"
        txt.write_text("hello lai", encoding="utf-8")
        queued_txt = load_attachment(txt)
        self.assertEqual(queued_txt.kind, "file")
        self.assertEqual(queued_txt.text_content, "")
        self.assertEqual(materialize_attachment(queued_txt).text_content, "hello lai")

        uploads = Path(self._tmp.name) / ".lai" / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        old_clip = uploads / "clipboard_20200101_000000.png"
        old_clip.write_bytes(b"old")
        old_ts = time.time() - 10 * 86400
        os.utime(old_clip, (old_ts, old_ts))
        fresh_clip = uploads / "clipboard_fresh.png"
        fresh_clip.write_bytes(b"new")

        removed = prune_old_uploads(max_age_days=7)
        self.assertEqual(removed, 1)
        self.assertFalse(old_clip.exists())
        self.assertTrue(fresh_clip.exists())

    def test_updater_check_dirty_guard_and_fast_forward_update(self) -> None:
        from core import get_version
        from core.updater import apply_update, check_for_updates, get_repo_info

        self.assertRegex(get_version(), r"^\d+\.\d+\.\d+")

        # Non-git directory returns no_git cleanly
        non_git = self.tmp_path / "plain_dir"
        non_git.mkdir()
        self.assertEqual(check_for_updates(non_git)["status"], "no_git")

        # Create a bare remote + two local clones to test real git fetch & ff-only pull
        bare = self.tmp_path / "remote.git"
        work_a = self.tmp_path / "work_a"
        work_b = self.tmp_path / "work_b"
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "LAI Test",
            "GIT_AUTHOR_EMAIL": "lai@example.com",
            "GIT_COMMITTER_NAME": "LAI Test",
            "GIT_COMMITTER_EMAIL": "lai@example.com",
        }
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(bare), str(work_a)], check=True, capture_output=True)
        (work_a / "VERSION").write_text("0.1.0\n", encoding="utf-8")
        (work_a / "remote").mkdir()
        (work_a / "remote" / "infer.py").write_text("# v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(work_a), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init v0.1.0"], cwd=str(work_a), env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "tag", "v0.1.0"], cwd=str(work_a), check=True, capture_output=True)
        subprocess.run(["git", "push", "-u", "origin", "HEAD", "--tags"], cwd=str(work_a), check=True, capture_output=True)

        subprocess.run(["git", "clone", str(bare), str(work_b)], check=True, capture_output=True)
        self.assertTrue(get_repo_info(work_b)["is_git"])
        self.assertEqual(get_version(work_b), "0.1.0")
        self.assertEqual(check_for_updates(work_b)["status"], "up_to_date")

        # Push an untagged commit first -> resolves as 0.1.0+1, then tag v0.2.0
        (work_a / "remote" / "infer.py").write_text("# v2\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(work_a), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "release v0.2.0"], cwd=str(work_a), env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "push"], cwd=str(work_a), check=True, capture_output=True)
        self.assertEqual(check_for_updates(work_b)["remote_version"], "0.1.0+1")

        subprocess.run(["git", "tag", "v0.2.0"], cwd=str(work_a), check=True, capture_output=True)
        subprocess.run(["git", "push", "--tags"], cwd=str(work_a), check=True, capture_output=True)

        chk = check_for_updates(work_b)
        self.assertEqual(chk["status"], "update_available")
        self.assertEqual(chk["remote_version"], "0.2.0")
        self.assertTrue(chk["remote_changed"])

        # Dirty working tree must block apply_update
        (work_b / "untracked.txt").write_text("wip", encoding="utf-8")
        self.assertEqual(apply_update(work_b)["status"], "dirty")
        (work_b / "untracked.txt").unlink()

        # Clean apply_update fast-forwards to v0.2.0 (resolved via Git tag without touching VERSION)
        res = apply_update(work_b)
        self.assertEqual(res["status"], "updated")
        self.assertEqual(res["new_version"], "0.2.0")
        self.assertEqual(get_version(work_b), "0.2.0")

    def test_context_compaction_preserves_recent_turns_and_handles_errors(self) -> None:
        from core.compact import SUMMARY_MARKER, compact_session, split_messages_for_compaction

        session = ChatSession(session="test", remote_dir="/tmp")
        session.messages.extend(
            [
                {"role": "user", "content": "Turn 1: check database " + ("x" * 600)},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"function": {"name": "demo_sql", "arguments": {"sql": "SELECT 1"}}}],
                },
                {"role": "tool", "tool_name": "demo_sql", "content": "row1,row2 " + ("y" * 800)},
                {"role": "assistant", "content": "Turn 1 answer: total is 42."},
                {"role": "user", "content": "Turn 2: analyze report"},
                {"role": "assistant", "content": "Turn 2 answer: report looks healthy."},
                {"role": "user", "content": "Turn 3: follow up"},
                {"role": "assistant", "content": "Turn 3 answer: done."},
            ]
        )

        # Keep 2 recent turns -> Turn 1 (including its tool_calls/tool pair) goes to old_msgs
        sys_msg, old_msgs, recent_msgs = split_messages_for_compaction(
            session.messages, keep_recent_turns=2, manual=False
        )
        self.assertIsNotNone(sys_msg)
        self.assertEqual(len(old_msgs), 4)
        self.assertEqual(recent_msgs[0]["content"], "Turn 2: analyze report")

        ui = HeadlessUIAdapter()

        # Error during compaction must leave session.messages untouched
        class FailingPipe:
            def connect(self, progress_runner=None):
                raise RuntimeError("network down")

        before_snapshot = list(session.messages)
        session.remote_pipe = FailingPipe()
        err_res = compact_session(session, ui, manual=True)
        self.assertFalse(err_res.compacted)
        self.assertEqual(err_res.reason, "error")
        self.assertEqual(session.messages, before_snapshot)

        # Successful compaction replaces old turns with summary + ack, preserving recent turns
        captured_payloads: list[dict] = []

        class SummaryPipe:
            def connect(self, progress_runner=None):
                pass

            def stream_chat(self, payload, progress_runner=None):
                captured_payloads.append(payload)
                yield {"type": "content", "text": "- Checked database, total = 42."}
                yield {"type": "done"}

        session.remote_pipe = SummaryPipe()
        ok_res = compact_session(session, ui, focus="keep totals", manual=True)
        self.assertTrue(ok_res.compacted)
        self.assertLess(ok_res.after_chars, ok_res.before_chars)
        self.assertGreaterEqual(ok_res.elapsed_sec, 0.0)
        self.assertFalse(captured_payloads[0]["think"])
        self.assertNotIn("tools", captured_payloads[0])
        self.assertEqual(session.messages[0]["role"], "system")
        self.assertTrue(session.messages[1]["content"].startswith(SUMMARY_MARKER))
        self.assertEqual(session.messages[2]["role"], "assistant")
        self.assertEqual(session.messages[3]["content"], "Turn 2: analyze report")
        self.assertEqual(session.messages[-1]["content"], "Turn 3 answer: done.")

        # Verify manual /compact emits a DividerEvent with stats and no PanelEvent
        from core.commands import commands
        from core.events import DividerEvent, PanelEvent

        cmd_ui = HeadlessUIAdapter()
        session.messages.extend(
            [
                {"role": "user", "content": "Turn 4: more work"},
                {"role": "assistant", "content": "Turn 4 answer."},
            ]
        )
        handled, _ = commands.dispatch(session, cmd_ui, "/compact")
        self.assertTrue(handled)
        dividers = [e for e in cmd_ui.events if isinstance(e, DividerEvent)]
        self.assertEqual(len(dividers), 1)
        self.assertIn("·", dividers[0].subtitle)
        self.assertFalse(any(isinstance(e, PanelEvent) for e in cmd_ui.events))

    def test_engine_auto_compacts_when_context_exceeds_threshold(self) -> None:
        from core.compact import SUMMARY_MARKER

        session = ChatSession(session="test", remote_dir="/tmp")
        # Build 3 prior turns large enough to exceed auto_compact_threshold
        for idx in range(1, 4):
            session.messages.append({"role": "user", "content": f"Old question {idx}: " + ("a" * 6000)})
            session.messages.append({"role": "assistant", "content": f"Old answer {idx}: " + ("b" * 6000)})

        class AutoCompactPipe:
            def __init__(self) -> None:
                self.calls = 0

            def connect(self, progress_runner=None):
                pass

            def stream_chat(self, payload, progress_runner=None):
                self.calls += 1
                if self.calls == 1:
                    # Compaction call (think=False)
                    yield {"type": "content", "text": "- Summarized Turn 1."}
                    yield {"type": "done"}
                else:
                    # Actual user turn
                    yield {"type": "content", "text": "Fresh answer after auto-compact."}
                    yield {"type": "done"}

        pipe = AutoCompactPipe()
        session.remote_pipe = pipe
        ui = HeadlessUIAdapter()
        engine = AgentEngine(session, ui)

        ans = engine.run_turn("Brand new question")
        self.assertEqual(ans, "Fresh answer after auto-compact.")
        self.assertEqual(pipe.calls, 2)
        self.assertTrue(session.messages[1]["content"].startswith(SUMMARY_MARKER))
        self.assertEqual(session.messages[-2]["content"], "Brand new question")
        self.assertEqual(session.messages[-1]["content"], "Fresh answer after auto-compact.")

    def test_pipe_daemon_multiplexes_single_underlying_pipe(self) -> None:
        import threading

        from core.pipe_daemon import PipeDaemonServer, _write_daemon_info, ping_daemon, stop_pipe_daemon

        class FakeUnderlyingPipe:
            def __init__(self) -> None:
                self.remote_model = "Qwen3.5-35B"
                self.connected = False
                self.chat_count = 0

            def is_alive(self) -> bool:
                return self.connected

            def connect(self, timeout=15.0) -> None:
                self.connected = True

            def request_status(self) -> str:
                return "GPU OK"

            def stream_chat(self, payload: dict):
                self.chat_count += 1
                yield {"type": "content", "text": f"reply #{self.chat_count}"}
                yield {"type": "done"}

            def close(self) -> None:
                self.connected = False

        underlying = FakeUnderlyingPipe()
        server = PipeDaemonServer(session="mux_test", remote_dir="/tmp", pipe=underlying)
        _write_daemon_info(
            "mux_test",
            {
                "pid": os.getpid(),
                "port": server.bound_port,
                "token": server.token,
                "session": "mux_test",
                "remote_dir": "/tmp",
            },
        )
        t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            # Guard against spawning any real background subprocess if loopback connect fails
            from unittest.mock import patch

            with patch("core.pipe_daemon.subprocess.Popen", side_effect=AssertionError("should reuse existing daemon")):
                # Two separate clients share the single underlying pipe through the daemon
                c1 = PersistentColabPipe("mux_test", "/tmp", use_daemon=True)
                c2 = PersistentColabPipe("mux_test", "/tmp", use_daemon=True)
                c1.connect()
                c2.connect()
                self.assertEqual(c1.remote_model, "Qwen3.5-35B")
                self.assertEqual(c2.remote_model, "Qwen3.5-35B")
                self.assertEqual(c1.request_status(), "GPU OK")

                ev1 = list(c1.stream_chat({"cmd": "chat", "messages": []}))
                ev2 = list(c2.stream_chat({"cmd": "chat", "messages": []}))
                self.assertEqual(ev1[0]["text"], "reply #1")
                self.assertEqual(ev2[0]["text"], "reply #2")
                self.assertEqual(underlying.chat_count, 2)

                # Closing client c1 must NOT close the shared underlying pipe
                c1.close()
                self.assertTrue(underlying.connected)

                # Wrong auth token is rejected
                bad = ping_daemon({"port": server.bound_port, "token": "wrong"}, timeout=1.5)
                self.assertIsNotNone(bad)
                assert bad is not None
                self.assertEqual(bad.get("type"), "error")

                # Graceful shutdown stops the daemon
                self.assertTrue(stop_pipe_daemon("mux_test"))
        finally:
            server.shutdown()
            server.close_all()
            t.join(timeout=2.0)

    def test_session_persistence_continue_and_resume(self) -> None:
        from core.events import SessionResumedEvent
        from core.session import list_saved_sessions

        s1 = ChatSession(session="t", remote_dir="/tmp")
        s1.messages.append({"role": "user", "content": "First topic question", "images": ["b64data"]})
        s1.messages.append({"role": "assistant", "content": "First topic answer"})
        saved_path = s1.save_state()
        self.assertIsNotNone(saved_path)

        # Fresh session starts clean (0 turns), then resumes latest via resume_session()
        s2 = ChatSession(session="t", remote_dir="/tmp")
        self.assertEqual(s2.user_turns(), 0)
        meta = s2.resume_session()
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta["turns"], 1)
        self.assertEqual(s2.messages[1]["content"], "First topic question")
        self.assertNotIn("images", s2.messages[1])
        self.assertEqual(s2.messages[2]["content"], "First topic answer")

        # /clear resets messages and allocates a new session_id without deleting saved archive
        old_id = s2.session_id
        s2.clear()
        self.assertEqual(s2.user_turns(), 0)
        self.assertNotEqual(s2.session_id, old_id)
        self.assertEqual(len(list_saved_sessions()), 1)

        # /resume completion dynamically lists saved conversations for arrow-key selection
        resume_opts = commands.complete("/resume ", s2.registry)
        self.assertGreaterEqual(len(resume_opts), 1)
        self.assertEqual(resume_opts[0][0], "/resume 1")

        # /resume command restores the saved session and emits SessionResumedEvent
        ui = HeadlessUIAdapter()
        handled, _ = commands.dispatch(s2, ui, "/resume")
        self.assertTrue(handled)
        self.assertEqual(s2.user_turns(), 1)
        self.assertTrue(any(isinstance(e, SessionResumedEvent) for e in ui.events))

    def test_scheduler_once_and_daily_tasks_and_daemon_service_control(self) -> None:
        import datetime

        from core.scheduler import SchedulerService, add_schedule, list_schedules, remove_schedule

        sent: list[tuple[str, str, str]] = []

        def fake_sender(platform: str, text: str, target: str) -> dict:
            sent.append((platform, text, target))
            return {"status": "sent"}

        t1 = add_schedule(
            kind="once",
            when="2026-12-24 14:00",
            message="对接银行",
            action="notify",
            platform="feishu",
        )
        t2 = add_schedule(
            kind="daily",
            when="09:00",
            message="早安提醒",
            action="notify",
            platform="feishu",
        )
        self.assertEqual(len(list_schedules()), 2)

        svc = SchedulerService(sender=fake_sender)
        # Before due time -> nothing fires
        self.assertEqual(svc.tick_once(datetime.datetime(2026, 12, 24, 8, 59)), 0)
        # At 09:00 -> daily task fires once, not twice
        self.assertEqual(svc.tick_once(datetime.datetime(2026, 12, 24, 9, 1)), 1)
        self.assertEqual(svc.tick_once(datetime.datetime(2026, 12, 24, 9, 2)), 0)
        # At 14:00 -> one-shot fires once and disables itself
        self.assertEqual(svc.tick_once(datetime.datetime(2026, 12, 24, 14, 0)), 1)
        self.assertEqual(svc.tick_once(datetime.datetime(2026, 12, 24, 14, 5)), 0)
        self.assertEqual(len(sent), 2)
        self.assertIn("对接银行", sent[1][1])

        # Verify task removal & bounded dynamic sleep calculation
        self.assertIsNotNone(remove_schedule(t1["id"]))
        self.assertEqual([it["id"] for it in list_schedules()], [t2["id"]])

        from core.scheduler import seconds_until_next_due

        # 7 seconds before 09:00 -> sleeps ~7s (not fixed 30s)
        t_near = add_schedule(kind="once", when="2026-12-25 09:00", message="准点")
        sleep_near = seconds_until_next_due([t_near], datetime.datetime(2026, 12, 25, 8, 59, 53), max_sleep=30.0)
        self.assertAlmostEqual(sleep_near, 7.0, delta=0.1)
        # Far away -> capped at max_sleep (30s)
        sleep_far = seconds_until_next_due([t_near], datetime.datetime(2026, 12, 25, 8, 0, 0), max_sleep=30.0)
        self.assertEqual(sleep_far, 30.0)

    def test_locked_pipe_proxy_and_service_restart_after_stop(self) -> None:
        import collections
        import threading

        from core.pipe_daemon import _LockedPipeProxy, _ManagedConnectorService

        closed = [False]

        class DummyPipe:
            remote_model = "qwen3:8b"
            remote_gpu = "Tesla T4"

            def is_alive(self) -> bool:
                return not closed[0]

            def connect(self, timeout=15.0) -> None:
                pass

            def request_status(self) -> str:
                return "ok"

            def stream_chat(self, payload: dict):
                yield {"type": "content", "text": "hi"}
                yield {"type": "done"}

            def close(self) -> None:
                closed[0] = True

        lock = threading.Lock()
        proxy = _LockedPipeProxy(DummyPipe(), lock)
        self.assertEqual(proxy.request_status(), "ok")
        self.assertEqual(list(proxy.stream_chat({}))[0]["text"], "hi")
        proxy.close()
        # Closing the service proxy must NEVER close the underlying shared SSH pipe
        self.assertFalse(closed[0])

        # Verify _ManagedConnectorService can cleanly restart right after stop()
        stopped_flags: list[threading.Event] = []

        class StubConnector:
            def __init__(self) -> None:
                self.ev = threading.Event()
                stopped_flags.append(self.ev)

            def run_forever(self) -> None:
                self.ev.wait(timeout=5.0)

            def stop(self) -> None:
                self.ev.set()

        svc = _ManagedConnectorService("connector:stub", lambda opts: StubConnector(), log_buf=collections.deque(maxlen=20))
        self.assertEqual(svc.start({})["status"], "started")
        self.assertTrue(svc.is_running())
        self.assertEqual(svc.stop()["status"], "stopped")
        self.assertFalse(svc.is_running())
        self.assertEqual(svc.start({})["status"], "started")
        self.assertEqual(svc.stop()["status"], "stopped")

    def test_engine_transient_retry_recovers_without_error_event(self) -> None:
        from core.events import ErrorEvent

        class FlakyPipe:
            def __init__(self) -> None:
                self.attempts = 0
                self.closed = 0

            def connect(self, progress_runner=None) -> None:
                pass

            def close(self) -> None:
                self.closed += 1

            def stream_chat(self, payload, progress_runner=None):
                self.attempts += 1
                if self.attempts == 1:
                    raise TimeoutError("Connection timed out")
                yield {"type": "content", "text": "Recovered reply."}
                yield {"type": "done"}

        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        session = ChatSession(session="t", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty))
        pipe = FlakyPipe()
        session.remote_pipe = pipe  # type: ignore[assignment]
        ui = HeadlessUIAdapter()
        engine = AgentEngine(session, ui)

        ans = engine.run_turn("ping")
        self.assertEqual(ans, "Recovered reply.")
        self.assertEqual(pipe.attempts, 2)
        self.assertEqual(pipe.closed, 1)
        self.assertFalse(any(isinstance(e, ErrorEvent) for e in ui.events))

    def test_engine_parallel_tools_preserve_order_and_step_persistence(self) -> None:
        from core.skills import ToolSpec

        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        reg = SkillRegistry(skills_dir=empty)

        def _slow_echo(tag: str = "") -> dict:
            time.sleep(0.08)
            return {"tag": tag}

        reg._active_tools["slow_echo"] = ToolSpec(
            name="slow_echo",
            description="slow echo",
            parameters={"type": "object", "properties": {"tag": {"type": "string"}}},
            handler=_slow_echo,
            skill_name="test",
            requires_confirm=False,
        )

        class MultiToolThenFailPipe:
            def __init__(self) -> None:
                self.step = 0

            def connect(self, progress_runner=None) -> None:
                pass

            def close(self) -> None:
                pass

            def stream_chat(self, payload, progress_runner=None):
                self.step += 1
                if self.step == 1:
                    yield {
                        "type": "tool_calls",
                        "calls": [
                            {"function": {"name": "slow_echo", "arguments": {"tag": "first"}}},
                            {"function": {"name": "slow_echo", "arguments": {"tag": "second"}}},
                            {"function": {"name": "slow_echo", "arguments": {"tag": "third"}}},
                        ],
                    }
                    yield {"type": "done"}
                else:
                    raise RuntimeError("hard failure on step 2")

        session = ChatSession(session="t", remote_dir="/tmp", registry=reg, persist=True)
        session.remote_pipe = MultiToolThenFailPipe()  # type: ignore[assignment]
        ui = HeadlessUIAdapter(auto_approve=True)
        engine = AgentEngine(session, ui, max_parallel_tools=3)

        t0 = time.monotonic()
        ans = engine.run_turn("run three tools")
        elapsed = time.monotonic() - t0

        # Parallel execution of 3 x 0.08s tools should finish well under serial 0.24s
        self.assertLess(elapsed, 0.21)
        self.assertEqual(ans, "")

        # Tool messages must preserve original call order and survive step-2 failure
        tool_msgs = [m for m in session.messages if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 3)
        self.assertEqual([json.loads(m["content"])["tag"] for m in tool_msgs], ["first", "second", "third"])

        # Step 1 state was incrementally persisted to disk before step 2 failed
        from core.session import get_sessions_dir

        saved_files = [p for p in get_sessions_dir().glob("*.json") if p.name != "latest.json"]
        self.assertEqual(len(saved_files), 1)
        saved_data = json.loads(saved_files[0].read_text(encoding="utf-8"))
        self.assertEqual(len([m for m in saved_data["messages"] if m.get("role") == "tool"]), 3)

    def test_engine_step_level_auto_compaction_mid_turn(self) -> None:
        from core.compact import SUMMARY_MARKER
        from core.skills import ToolSpec

        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        reg = SkillRegistry(skills_dir=empty)
        reg._active_tools["big_fetch"] = ToolSpec(
            name="big_fetch",
            description="returns large text",
            parameters={"type": "object", "properties": {}},
            handler=lambda: {"blob": "X" * 35000},
            skill_name="test",
            requires_confirm=False,
        )

        session = ChatSession(session="t", remote_dir="/tmp", registry=reg)
        # Seed 2 compact prior turns (below threshold before turn starts)
        session.messages.append({"role": "user", "content": "Old turn 1"})
        session.messages.append({"role": "assistant", "content": "Old answer 1"})
        session.messages.append({"role": "user", "content": "Old turn 2"})
        session.messages.append({"role": "assistant", "content": "Old answer 2"})

        class MidTurnCompactPipe:
            def __init__(self) -> None:
                self.calls = 0

            def connect(self, progress_runner=None) -> None:
                pass

            def close(self) -> None:
                pass

            def stream_chat(self, payload, progress_runner=None):
                self.calls += 1
                if self.calls == 1:
                    # Step 1: request big tool output (exceeds threshold after tool returns)
                    yield {
                        "type": "tool_calls",
                        "calls": [{"function": {"name": "big_fetch", "arguments": {}}}],
                    }
                    yield {"type": "done"}
                elif self.calls == 2:
                    # Step 2 pre-step hook triggers compaction call (think=False, no tools)
                    assert not payload.get("think")
                    assert "tools" not in payload
                    yield {"type": "content", "text": "- Compacted older turns mid-turn."}
                    yield {"type": "done"}
                else:
                    # Step 2 actual model call after compaction
                    yield {"type": "content", "text": "Done after mid-turn compaction."}
                    yield {"type": "done"}

        pipe = MidTurnCompactPipe()
        session.remote_pipe = pipe  # type: ignore[assignment]
        ui = HeadlessUIAdapter(auto_approve=True)
        engine = AgentEngine(session, ui)

        ans = engine.run_turn("fetch big data")
        self.assertEqual(ans, "Done after mid-turn compaction.")
        self.assertEqual(pipe.calls, 3)
        self.assertTrue(session.messages[1]["content"].startswith(SUMMARY_MARKER))
        self.assertEqual(session.messages[-1]["content"], "Done after mid-turn compaction.")

    def test_engine_stream_overflow_error_triggers_compaction_retry(self) -> None:
        from core.compact import SUMMARY_MARKER

        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        session = ChatSession(session="t", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty))
        session.messages.append({"role": "user", "content": "Turn 1"})
        session.messages.append({"role": "assistant", "content": "Answer 1"})
        session.messages.append({"role": "user", "content": "Turn 2"})
        session.messages.append({"role": "assistant", "content": "Answer 2"})

        class StreamOverflowPipe:
            def __init__(self) -> None:
                self.calls = 0

            def connect(self, progress_runner=None) -> None:
                pass

            def close(self) -> None:
                pass

            def stream_chat(self, payload, progress_runner=None):
                self.calls += 1
                if self.calls == 1:
                    yield {"type": "error", "message": "Ollama error: context length exceeded"}
                elif self.calls == 2:
                    yield {"type": "content", "text": "- Compacted after overflow."}
                    yield {"type": "done"}
                else:
                    yield {"type": "content", "text": "Recovered after overflow compaction."}
                    yield {"type": "done"}

        pipe = StreamOverflowPipe()
        session.remote_pipe = pipe  # type: ignore[assignment]
        ui = HeadlessUIAdapter()
        engine = AgentEngine(session, ui)
        ans = engine.run_turn("new question")
        self.assertEqual(ans, "Recovered after overflow compaction.")
        self.assertEqual(pipe.calls, 3)
        self.assertTrue(session.messages[1]["content"].startswith(SUMMARY_MARKER))
        from core.events import ErrorEvent

        self.assertFalse(any(isinstance(e, ErrorEvent) for e in ui.events))

        # Single-turn overflow must NOT compact away the only user turn and retry with assistant-ending messages
        solo_session = ChatSession(session="solo", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty))

        class SoloOverflowPipe:
            def __init__(self) -> None:
                self.calls = 0

            def connect(self, progress_runner=None) -> None:
                pass

            def close(self) -> None:
                pass

            def stream_chat(self, payload, progress_runner=None):
                self.calls += 1
                yield {"type": "error", "message": "Ollama error: context length exceeded"}

        solo_pipe = SoloOverflowPipe()
        solo_session.remote_pipe = solo_pipe  # type: ignore[assignment]
        solo_ui = HeadlessUIAdapter()
        solo_engine = AgentEngine(solo_session, solo_ui)
        self.assertEqual(solo_engine.run_turn("giant single prompt"), "")
        self.assertEqual(solo_pipe.calls, 1)
        self.assertEqual(len([e for e in solo_ui.events if isinstance(e, ErrorEvent)]), 1)

    def test_engine_confirm_tools_run_serially_and_emit_result_without_export_hook(self) -> None:
        from core.events import ToolResultEvent
        from core.skills import ToolSpec

        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        reg = SkillRegistry(skills_dir=empty)
        order: list[str] = []

        def _mutating_tool(tag: str = "") -> dict:
            order.append(f"start:{tag}")
            time.sleep(0.03)
            order.append(f"end:{tag}")
            return {"ok": tag}

        reg._active_tools["write_op"] = ToolSpec(
            name="write_op",
            description="mutating op",
            parameters={"type": "object", "properties": {"tag": {"type": "string"}}},
            handler=_mutating_tool,
            skill_name="test",
            requires_confirm=True,
        )

        class TwoWritePipe:
            def __init__(self) -> None:
                self.calls = 0

            def connect(self, progress_runner=None) -> None:
                pass

            def close(self) -> None:
                pass

            def stream_chat(self, payload, progress_runner=None):
                self.calls += 1
                if self.calls == 1:
                    yield {
                        "type": "tool_calls",
                        "calls": [
                            {"function": {"name": "write_op", "arguments": {"tag": "A"}}},
                            {"function": {"name": "write_op", "arguments": {"tag": "B"}}},
                        ],
                    }
                    yield {"type": "done"}
                else:
                    yield {"type": "content", "text": "All written."}
                    yield {"type": "done"}

        session = ChatSession(session="t", remote_dir="/tmp", registry=reg)
        session.always_allow_tools = True
        session.remote_pipe = TwoWritePipe()  # type: ignore[assignment]
        ui = HeadlessUIAdapter(auto_approve=True)
        # Empty hooks list verifies ToolResultEvent is emitted by engine itself
        engine = AgentEngine(session, ui, hooks=[])
        ans = engine.run_turn("write A and B")
        self.assertEqual(ans, "All written.")
        self.assertEqual(order, ["start:A", "end:A", "start:B", "end:B"])
        result_events = [e for e in ui.events if isinstance(e, ToolResultEvent)]
        self.assertEqual(len(result_events), 2)

    def test_backends_store_openai_sse_and_model_command_hot_swap(self) -> None:
        from unittest.mock import patch

        from core.backends import (
            DEFAULT_MODEL_NAME,
            OpenAICompatBackend,
            create_backend,
            get_active_model_name,
            is_model_configured,
            remove_api_key,
            save_api_key,
        )
        from core.backends.openai_compat import _convert_messages_to_openai

        secrets_file = self.tmp_path / ".secrets.json"
        old_sec = os.environ.get("LAI_SECRETS_FILE")
        old_prof = os.environ.get("LAI_MODEL_PROFILE")
        os.environ["LAI_SECRETS_FILE"] = str(secrets_file)
        os.environ.pop("LAI_MODEL_PROFILE", None)
        try:
            # 1. Key store CRUD & single-source-of-truth ModelSpec
            self.assertEqual(get_active_model_name(), DEFAULT_MODEL_NAME)
            self.assertTrue(is_model_configured("colab"))
            self.assertFalse(is_model_configured("deepseek"))
            saved = save_api_key("deepseek", "sk-test-1234567890", activate=True)
            self.assertEqual(saved.base_url, "https://api.deepseek.com/v1")
            self.assertEqual(get_active_model_name(), "deepseek/deepseek-flash")
            self.assertTrue(is_model_configured("deepseek"))

            # Verify .secrets.json stores only active + keys (no duplicated metadata)
            raw_sec = json.loads(secrets_file.read_text(encoding="utf-8"))
            self.assertEqual(raw_sec["models"]["active"], "deepseek/deepseek-flash")
            self.assertEqual(raw_sec["models"]["keys"]["deepseek"], "sk-test-1234567890")
            self.assertNotIn("profiles", raw_sec["models"])

            backend = create_backend("deepseek/deepseek-v4-pro")
            self.assertIsInstance(backend, OpenAICompatBackend)
            self.assertEqual(backend.remote_model, "deepseek-v4-pro")
            self.assertEqual(backend.ctx_size, 131072)
            self.assertEqual(backend.display_label(connected=True), "DeepSeek (deepseek)")
            self.assertEqual(backend.short_name, "deepseek-v4-pro")

            # 2. Message conversion (images + tool_calls + tool_call_id linkage)
            oai_msgs = _convert_messages_to_openai(
                [
                    {"role": "user", "content": "check", "images": ["AAAA"]},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"function": {"name": "get_time", "arguments": {"tz": "UTC"}}}],
                    },
                    {"role": "tool", "tool_name": "get_time", "content": '{"ok": true}'},
                ]
            )
            self.assertIsInstance(oai_msgs[0]["content"], list)
            call_id = oai_msgs[1]["tool_calls"][0]["id"]
            self.assertEqual(oai_msgs[2]["tool_call_id"], call_id)

            # 3. SSE streaming parser: reasoning_content + content + chunked tool_calls
            sse_lines = [
                b'data: {"choices":[{"delta":{"reasoning_content":"step1 "}}]}\n',
                b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n',
                b'data: {"choices":[{"delta":{"content":"world"}}]}\n',
                b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"echo","arguments":"{\\"x\\":"}}]}}]}\n',
                b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"42}"}}]}}]}\n',
                b"data: [DONE]\n",
            ]

            class FakeResp:
                def __iter__(self):
                    return iter(sse_lines)

                def close(self) -> None:
                    pass

            with patch("urllib.request.urlopen", return_value=FakeResp()):
                events = list(backend.stream_chat({"messages": [{"role": "user", "content": "hi"}]}))

            self.assertIn({"type": "thinking", "text": "step1 "}, events)
            content_text = "".join(e["text"] for e in events if e.get("type") == "content")
            self.assertEqual(content_text, "Hello world")
            tool_ev = next(e for e in events if e.get("type") == "tool_calls")
            self.assertEqual(tool_ev["calls"][0]["function"]["name"], "echo")
            self.assertEqual(tool_ev["calls"][0]["function"]["arguments"], {"x": 42})
            self.assertEqual(events[-1]["type"], "done")

            # 4. `/model list`, `/model config`, dynamic ctx_size, and `/model remove`
            empty = self.tmp_path / "empty_skills"
            empty.mkdir()
            session = ChatSession(session="t", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty))
            ui = HeadlessUIAdapter()
            self.assertEqual(session.active_model_profile, "deepseek/deepseek-flash")
            session.get_pipe()
            self.assertEqual(session.effective_ctx_size(), 131072)

            # `/model` (no args) refreshes live models into PanelEvent (no modal),
            # and `/model <id>` switches directly (same inline completion style as `/lang`)
            class FakeModelsResp:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self, n: int = -1) -> bytes:
                    return b'{"data":[{"id":"deepseek-flash"},{"id":"deepseek-v4-pro"},{"id":"deepseek-v4-pro-0813"}]}'

            from core.events import ModelChangedEvent

            with patch("urllib.request.urlopen", return_value=FakeModelsResp()):
                handled, _ = commands.dispatch(session, ui, "/model")
                self.assertTrue(handled)
                comps = [c for c, _ in commands.complete("/model ", session.registry)]
                self.assertIn("/model deepseek/deepseek-v4-pro-0813", comps)

                handled, _ = commands.dispatch(session, ui, "/model deepseek/deepseek-v4-pro-0813")
            self.assertTrue(handled)
            self.assertEqual(session.active_model_profile, "deepseek/deepseek-v4-pro-0813")
            self.assertEqual(session.get_pipe().remote_model, "deepseek-v4-pro-0813")
            self.assertTrue(session.get_pipe().is_alive())
            self.assertTrue(any(isinstance(e, ModelChangedEvent) for e in ui.events))

            # `/usage` on non-Colab backend must not invoke `colab usage`
            with patch("subprocess.run", side_effect=AssertionError("should not run colab usage")):
                handled, _ = commands.dispatch(session, ui, "/usage")
            self.assertTrue(handled)

            # `cred_list()` exposes model API keys as masked entries (never raw secrets)
            from skills.credentials.scripts.cred_store import cred_list

            creds = cred_list()
            self.assertEqual(creds["count"], 1)
            self.assertEqual(creds["connections"][0]["alias"], "model:deepseek")
            self.assertEqual(creds["connections"][0]["type"], "model")
            self.assertEqual(creds["connections"][0]["target"], "sk-te...7890")
            self.assertNotIn("sk-test-1234567890", json.dumps(creds))

            handled, _ = commands.dispatch(session, ui, "/model remove deepseek")
            self.assertTrue(handled)
            self.assertEqual(session.active_model_profile, DEFAULT_MODEL_NAME)
            self.assertIsNone(session.remote_pipe)
            self.assertFalse(remove_api_key("deepseek"))
        finally:
            if old_sec is None:
                os.environ.pop("LAI_SECRETS_FILE", None)
            else:
                os.environ["LAI_SECRETS_FILE"] = old_sec
            if old_prof is None:
                os.environ.pop("LAI_MODEL_PROFILE", None)
            else:
                os.environ["LAI_MODEL_PROFILE"] = old_prof

    def test_engine_cancel_mid_tool_batch_keeps_valid_tool_call_pairing(self) -> None:
        from core.backends.openai_compat import _convert_messages_to_openai
        from core.engine import AgentEngine
        from core.protocols import HeadlessUIAdapter
        from core.session import ChatSession
        from core.skills import ToolSpec

        class _TwoToolPipe:
            def __init__(self) -> None:
                self.closed = False

            def connect(self, progress_runner=None, timeout=None) -> None:
                pass

            def stream_chat(self, payload: dict, progress_runner=None):
                yield {
                    "type": "tool_calls",
                    "calls": [
                        {"id": "call_1", "function": {"name": "tool_a", "arguments": {}}},
                        {"id": "call_2", "function": {"name": "tool_b", "arguments": "[]"}},
                    ],
                }
                yield {"type": "done"}

            def close(self) -> None:
                self.closed = True

        session = ChatSession(session="test", remote_dir="/content/lai", persist=False)
        session.remote_pipe = _TwoToolPipe()
        ui = HeadlessUIAdapter(auto_approve=True)
        engine = AgentEngine(session, ui)

        def _cancelling_tool() -> dict:
            engine.cancel()
            return {"ok": True}

        session.registry._active_tools["tool_a"] = ToolSpec(
            name="tool_a",
            description="a",
            parameters={"type": "object", "properties": {}},
            handler=_cancelling_tool,
            skill_name="test",
            requires_confirm=False,
        )
        session.registry._active_tools["tool_b"] = ToolSpec(
            name="tool_b",
            description="b",
            parameters={"type": "object", "properties": {}},
            handler=lambda: {"ok": True},
            skill_name="test",
            requires_confirm=False,
        )
        # Force sequential execution so tool_a triggers cancel before tool_b runs
        engine.max_parallel_tools = 1
        engine.run_turn("run both")

        asst_msgs = [m for m in session.messages if m.get("role") == "assistant" and m.get("tool_calls")]
        tool_msgs = [m for m in session.messages if m.get("role") == "tool"]
        self.assertEqual(len(asst_msgs), 1)
        self.assertEqual(len(tool_msgs), 2)
        converted = _convert_messages_to_openai(session.messages)
        tool_ids = [m["tool_call_id"] for m in converted if m["role"] == "tool"]
        self.assertEqual(tool_ids, ["call_1", "call_2"])

    def test_secrets_and_scheduler_refuse_corrupt_overwrite_and_midnight_due(self) -> None:
        import datetime as dt

        from core.scheduler import add_schedule, get_schedules_file, is_task_due
        from core.secrets import update_secrets

        corrupt_sec = self.tmp_path / "corrupt.secrets.json"
        corrupt_sec.write_text("{not valid json", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            update_secrets(lambda d: d.__setitem__("k", "v"), path=corrupt_sec)
        self.assertEqual(corrupt_sec.read_text(encoding="utf-8"), "{not valid json")

        sched_file = get_schedules_file()
        sched_file.write_text("[broken", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            add_schedule(kind="daily", when="09:00", message="hi")
        self.assertEqual(sched_file.read_text(encoding="utf-8"), "[broken")
        sched_file.unlink()

        # Midnight grace window: 23:55 daily task checked at 00:02 next day must still fire
        task = {"kind": "daily", "when": "23:55", "enabled": True, "last_run": ""}
        self.assertTrue(is_task_due(task, dt.datetime(2026, 12, 29, 0, 2)))
        # Weekdays task at 23:55 Friday checked at 00:02 Saturday still fires for Friday's slot
        wd_task = {"kind": "weekdays", "when": "23:55", "enabled": True, "last_run": ""}
        self.assertTrue(is_task_due(wd_task, dt.datetime(2026, 12, 26, 0, 2)))  # Sat 00:02 -> Fri 23:55
        self.assertFalse(is_task_due(wd_task, dt.datetime(2026, 12, 27, 0, 2)))  # Sun 00:02 -> Sat 23:55

    def test_openai_compat_premature_eof_null_index_and_jpeg_mime(self) -> None:
        from unittest.mock import patch

        from core.backends.base import ModelOption, ModelSpec
        from core.backends.openai_compat import OpenAICompatBackend, _convert_messages_to_openai

        converted = _convert_messages_to_openai(
            [{"role": "user", "content": "look", "images": ["/9j/4AAQSkZJRg=="]}]
        )
        self.assertTrue(converted[0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

        spec = ModelSpec(
            name="deepseek",
            provider="openai",
            title="DeepSeek",
            base_url="https://api.example.com/v1",
            models=(ModelOption(id="deepseek-flash", ctx_size=131072),),
            requires_api_key=True,
        )
        backend = OpenAICompatBackend(spec, api_key="sk-test")

        class _TruncatedResp:
            def __init__(self, lines: list[bytes]) -> None:
                self._lines = lines

            def __iter__(self):
                return iter(self._lines)

            def close(self) -> None:
                pass

        # Premature EOF without [DONE] or finish_reason yields error instead of truncated tool_calls
        trunc_lines = [
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":null,"id":"c1","function":{"name":"foo","arguments":"{\\"a\\":"}}]}}]}\n',
        ]
        with patch("urllib.request.urlopen", return_value=_TruncatedResp(trunc_lines)):
            evs = list(backend.stream_chat({"messages": [{"role": "user", "content": "hi"}]}))
        self.assertTrue(any(e.get("type") == "error" for e in evs))
        self.assertFalse(any(e.get("type") == "tool_calls" for e in evs))

    def test_compact_session_cancelled_preserves_messages(self) -> None:
        import threading

        from core.compact import compact_session
        from core.protocols import HeadlessUIAdapter
        from core.session import ChatSession

        cancel_ev = threading.Event()

        class _CancellingPipe:
            def connect(self, progress_runner=None, timeout=None) -> None:
                pass

            def stream_chat(self, payload: dict, progress_runner=None):
                yield {"type": "content", "text": "Partial summary..."}
                cancel_ev.set()
                yield {"type": "content", "text": "more"}

        session = ChatSession(session="test", remote_dir="/content/lai", persist=False)
        session.remote_pipe = _CancellingPipe()
        for i in range(6):
            session.messages.append({"role": "user", "content": f"q{i}"})
            session.messages.append({"role": "assistant", "content": f"a{i}"})
        before = list(session.messages)

        res = compact_session(session, HeadlessUIAdapter(), manual=True, cancel_event=cancel_ev)
        self.assertFalse(res.compacted)
        self.assertEqual(res.reason, "cancelled")
        self.assertEqual(session.messages, before)

    def test_resume_session_blocks_path_traversal_and_malicious_session_id(self) -> None:
        from core.session import ChatSession, get_sessions_dir
        from core.workspace import get_workspace_dir

        outside = get_workspace_dir().parent / "escape.json"
        outside.write_text(json.dumps({"session_id": "x", "messages": [{"role": "user", "content": "hi"}]}), encoding="utf-8")

        sess = ChatSession(session="test", remote_dir="/content/lai", persist=False)
        self.assertIsNone(sess.resume_session("../../escape"))
        self.assertIsNone(sess.resume_session(str(outside.with_suffix(""))))

        # Malicious session_id inside a valid session file must be sanitized to the filename stem
        sdir = get_sessions_dir()
        valid_file = sdir / "good_session_1.json"
        valid_file.write_text(
            json.dumps({"session_id": "../../pwned", "messages": [{"role": "user", "content": "hello"}]}),
            encoding="utf-8",
        )
        restored = sess.resume_session("good_session_1")
        self.assertIsNotNone(restored)
        self.assertEqual(sess.session_id, "good_session_1")

    def test_workspace_dir_fallback_on_empty_separators(self) -> None:
        from core.workspace import get_workspace_dir

        old = os.environ.get("LAI_FILES_ROOT")
        os.environ["LAI_FILES_ROOT"] = os.pathsep + os.pathsep
        try:
            ws = get_workspace_dir()
            self.assertEqual(ws.name, ".lai")
        finally:
            if old is None:
                os.environ.pop("LAI_FILES_ROOT", None)
            else:
                os.environ["LAI_FILES_ROOT"] = old

    def test_empty_response_recovery_hook_keeps_tools_and_forwards_in_turn_reasoning(self) -> None:
        from core.backends.openai_compat import _convert_messages_to_openai
        from core.skills import ToolSpec

        empty = self.tmp_path / "empty_skills"
        empty.mkdir()
        reg = SkillRegistry(skills_dir=empty)
        reg._active_tools["ping_db"] = ToolSpec(
            name="ping_db",
            description="ping",
            parameters={"type": "object", "properties": {}},
            handler=lambda: {"visits": 42},
            skill_name="test",
            requires_confirm=False,
        )

        seen_payloads: list[dict] = []

        class ThinkingOnlyThenToolPipe:
            def __init__(self) -> None:
                self.calls = 0

            def connect(self, progress_runner=None) -> None:
                pass

            def close(self) -> None:
                pass

            def stream_chat(self, payload, progress_runner=None):
                self.calls += 1
                seen_payloads.append(dict(payload))
                if self.calls == 1:
                    # Thinking-only response with empty content and no tool_calls
                    yield {"type": "thinking", "text": "Need to call ping_db"}
                    yield {"type": "done"}
                elif self.calls == 2:
                    # Retry via EmptyResponseRecoveryHook MUST keep active tools
                    assert payload.get("tools"), "Retry must keep active tools"
                    assert payload.get("think") is False
                    yield {"type": "thinking", "text": "Calling ping_db now"}
                    yield {
                        "type": "tool_calls",
                        "calls": [{"function": {"name": "ping_db", "arguments": {}}}],
                    }
                    yield {"type": "done"}
                else:
                    yield {"type": "content", "text": "Total visits: 42"}
                    yield {"type": "done"}

        session = ChatSession(session="t", remote_dir="/tmp", registry=reg, persist=False)
        session.remote_pipe = ThinkingOnlyThenToolPipe()  # type: ignore[assignment]
        ui = HeadlessUIAdapter()
        engine = AgentEngine(session, ui)

        ans = engine.run_turn("how many visits?")
        self.assertEqual(ans, "Total visits: 42")
        self.assertEqual(len(seen_payloads), 3)

        # In-turn assistant(tool_calls) carries reasoning_content; older turns strip it
        oai_in_turn = _convert_messages_to_openai(
            [
                {"role": "user", "content": "q1"},
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning": "old turn thought",
                    "tool_calls": [{"id": "c1", "function": {"name": "ping_db", "arguments": {}}}],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "{}"},
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "q2"},
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning": "current turn thought",
                    "tool_calls": [{"id": "c2", "function": {"name": "ping_db", "arguments": {}}}],
                },
                {"role": "tool", "tool_call_id": "c2", "content": "{}"},
            ]
        )
        self.assertNotIn("reasoning_content", oai_in_turn[1])
        self.assertEqual(oai_in_turn[5].get("reasoning_content"), "current turn thought")

    def test_daemon_pipe_midstream_eof_raises_and_dangling_tool_closes(self) -> None:
        from unittest.mock import patch

        from core.pipe import PersistentColabPipe

        # 1. Daemon mode mid-stream EOF (got thinking chunk, then EOF without done/error) MUST raise
        class _FakeRFile:
            def __init__(self, lines: list[str]) -> None:
                self._lines = lines

            def __enter__(self):
                return iter(self._lines)

            def __exit__(self, *args):
                return False

        class _FakeSock:
            def __init__(self, lines: list[str]) -> None:
                self._lines = lines

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def settimeout(self, t) -> None:
                pass

            def sendall(self, data: bytes) -> None:
                pass

            def makefile(self, *args, **kwargs):
                return _FakeRFile(self._lines)

        pipe = PersistentColabPipe(session="test", use_daemon=True)
        pipe._daemon_info = {"pid": os.getpid(), "port": 1, "token": "tok"}
        with patch("socket.create_connection", return_value=_FakeSock(['{"type":"thinking","text":"partial"}\n'])):
            gen = pipe._daemon_request_lines("chat", payload={"messages": []})
            first = next(gen)
            self.assertEqual(first["text"], "partial")
            with self.assertRaises(RuntimeError):
                next(gen)

        # 2. _prepare_user_turn closes dangling role=tool before appending the next user message
        empty = self.tmp_path / "empty_dangling"
        empty.mkdir()
        sess = ChatSession(session="t", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty), persist=False)
        sess.messages.append({"role": "user", "content": "q1"})
        sess.messages.append({"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "x", "arguments": {}}}]})
        sess.messages.append({"role": "tool", "tool_name": "x", "content": "{}"})
        eng = AgentEngine(sess, HeadlessUIAdapter(), hooks=[])
        eng._prepare_user_turn("q2")
        self.assertEqual(sess.messages[-2]["role"], "assistant")
        self.assertEqual(sess.messages[-1]["role"], "user")

    def test_rg_binary_target_resolution_and_local_archive_install(self) -> None:
        import io
        import tarfile

        from core.tools_bin import (
            RG_VERSION,
            build_rg_download_url,
            download_rg_binary,
            get_bin_dir,
        )

        self.assertEqual(RG_VERSION, "16.0.0")
        mac_url = build_rg_download_url(system="Darwin", machine="arm64")
        self.assertEqual(
            mac_url,
            "https://github.com/BurntSushi/ripgrep/releases/download/16.0.0/ripgrep-16.0.0-aarch64-apple-darwin.tar.gz",
        )
        win_url = build_rg_download_url(system="Windows", machine="AMD64")
        self.assertTrue(win_url is not None and win_url.endswith("x86_64-pc-windows-msvc.zip"))

        # Build a tiny fake ripgrep tar.gz and install via file:// URL into `.lai/bin/`
        archive = self.tmp_path / "ripgrep-16.0.0-test.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            payload = b"#!/bin/sh\necho ripgrep 16.0.0\n"
            info = tarfile.TarInfo("ripgrep-16.0.0/rg")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))

        installed = download_rg_binary(version="16.0.0", url=archive.as_uri())
        self.assertTrue(installed.is_file())
        self.assertEqual(installed.parent, get_bin_dir())
        self.assertEqual((get_bin_dir() / "rg.version").read_text(encoding="utf-8").strip(), "16.0.0")
        self.assertTrue(os.access(installed, os.X_OK))

        # Verify worker.py discovers `.lai/bin/rg` when system PATH has no `rg`
        import importlib.util

        worker_path = Path(__file__).resolve().parents[1] / "skills" / "files" / "scripts" / "worker.py"
        spec = importlib.util.spec_from_file_location("test_files_worker_rg", worker_path)
        assert spec is not None and spec.loader is not None
        worker_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker_mod)

        ws = get_bin_dir().parent.resolve()
        note = ws / "note.txt"
        note.write_text("alpha needle beta\n", encoding="utf-8")
        # Fake rg that outputs ripgrep --json match payload for `note.txt`
        fake_match = json.dumps(
            {
                "type": "match",
                "data": {
                    "path": {"text": str(note)},
                    "lines": {"text": "alpha needle beta\n"},
                    "line_number": 1,
                },
            }
        )
        installed.write_text(f"#!/bin/sh\ncat <<'EOF'\n{fake_match}\nEOF\n", encoding="utf-8")
        installed.chmod(0o755)
        from unittest.mock import patch

        with patch.object(worker_mod.shutil, "which", return_value=None):
            res = worker_mod.handle_request(
                {"action": "search", "roots": [str(ws)], "args": {"query": "needle", "path": "."}}
            )
        self.assertEqual(res["engine"], "rg")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["matches"][0]["path"], "note.txt")

    def test_colab_model_presets_and_completion(self) -> None:
        from core.backends.colab import resolve_colab_preset
        from core.events import PanelEvent

        gpu, model, ctx = resolve_colab_preset("L4", "qwen4-35b")
        self.assertEqual(gpu, "L4")
        self.assertEqual(model, "hf.co/SC117/Qwen4-35B-A3B-abliterated-UD-GGUF:UD-Q2_K_XL")
        self.assertEqual(ctx, "16384")

        # Raw HuggingFace tree & blob URLs are normalized into Ollama hf.co/<repo>:<quant>
        _, hf_model, _ = resolve_colab_preset(
            "T4",
            "https://huggingface.co/SC117/Qwen4-35B-A3B-abliterated-UD-GGUF/tree/main/UD-Q2_K_XL",
        )
        self.assertEqual(hf_model, "hf.co/SC117/Qwen4-35B-A3B-abliterated-UD-GGUF:UD-Q2_K_XL")
        _, blob_model, _ = resolve_colab_preset(
            "L4",
            "https://huggingface.co/SC117/Qwen4-35B-A3B-abliterated-UD-GGUF/blob/main/UD-IQ4_XS/model.gguf",
        )
        self.assertEqual(blob_model, "hf.co/SC117/Qwen4-35B-A3B-abliterated-UD-GGUF:UD-IQ4_XS")

        # Multi-level /colab completion expands start -> GPU -> model presets
        lvl1 = [cmd for cmd, _ in commands.complete("/colab ")]
        self.assertIn("/colab start ", lvl1)
        self.assertIn("/colab sync ", lvl1)
        self.assertIn("/colab stop", lvl1)
        lvl2 = [cmd for cmd, _ in commands.complete("/colab start ")]
        self.assertIn("/colab start L4 ", lvl2)
        self.assertIn("/colab start T4 ", lvl2)
        l4_opts = [cmd for cmd, _ in commands.complete("/colab start L4 ")]
        t4_opts = [cmd for cmd, _ in commands.complete("/colab start T4 ")]
        self.assertIn("/colab start L4 qwen4-35b", l4_opts)
        self.assertIn("/colab start T4 qwen4-35b", t4_opts)

        # User-defined models persist in `.lai/colab_models.json` via `/colab add|models|rm`
        empty = self.tmp_path / "empty_skills_colab"
        empty.mkdir()
        sess = ChatSession(session="t", remote_dir="/tmp", registry=SkillRegistry(skills_dir=empty))
        ui = HeadlessUIAdapter()
        handled, _ = commands.dispatch(
            sess,
            ui,
            "/colab add qwen4-q4 https://huggingface.co/SC117/Qwen4-35B-A3B-abliterated-UD-GGUF/tree/main/UD-IQ4_XS L4 16384",
        )
        self.assertTrue(handled)
        self.assertIn("/colab start L4 qwen4-q4", [cmd for cmd, _ in commands.complete("/colab start L4 ")])
        self.assertNotIn("/colab start T4 qwen4-q4", [cmd for cmd, _ in commands.complete("/colab start T4 ")])
        self.assertIn("/colab rm qwen4-q4", [cmd for cmd, _ in commands.complete("/colab rm ")])

        _, resolved_custom, _ = resolve_colab_preset("L4", "qwen4-q4")
        self.assertEqual(resolved_custom, "hf.co/SC117/Qwen4-35B-A3B-abliterated-UD-GGUF:UD-IQ4_XS")

        ui.events.clear()
        commands.dispatch(sess, ui, "/colab models")
        self.assertTrue(any(isinstance(e, PanelEvent) and "qwen4-q4" in e.body for e in ui.events))

        commands.dispatch(sess, ui, "/colab rm qwen4-q4")
        self.assertNotIn("/colab start L4 qwen4-q4", [cmd for cmd, _ in commands.complete("/colab start L4 ")])

        # Corrupt colab_models.json refuses overwrite instead of silently wiping user data
        from core.backends.colab import get_colab_models_file, save_custom_colab_model

        get_colab_models_file().write_text("{corrupt json", encoding="utf-8")
        with self.assertRaises(ValueError):
            save_custom_colab_model("another", "qwen3:8b")


if __name__ == "__main__":
    unittest.main()
