"""Unit tests for cross-session long-term memory store, hybrid search, recall hook, skill, and /memory command."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from core.commands import commands
from core.engine import AgentEngine
from core.events import InfoEvent, PanelEvent, WarningEvent
from core.hooks import MemoryRecallHook, TurnContext
from core.logging import append_daily_log
from core.memory import MemoryStore, default_memory_store
from core.protocols import UIAdapter
from core.session import ChatSession, append_local_memory
from core.skills import SkillRegistry


class _CaptureUI(UIAdapter):
    def __init__(self) -> None:
        self.events: list[Any] = []

    def on_event(self, event: Any) -> None:
        self.events.append(event)

    def run_with_progress(self, label: str, fn):
        return fn()

    def render_stream(self, events, *, expand_think=False, raw_mode=False, assistant_name="LAI"):
        chunks: list[str] = []
        for ev in events:
            if ev.get("type") == "content":
                chunks.append(str(ev.get("text", "")))
        return "".join(chunks), "", [], True

    def confirm_tool(self, name: str, arguments: dict[str, Any], label: str = "") -> str:
        return "allow"

    def ask_user(self, question: str, options=None, allow_custom=True) -> dict[str, Any]:
        return {"cancelled": True}

    def prompt_form(self, title: str, fields: list[dict[str, Any]], submit_label: str = ""):
        return None


class _EchoPipe:
    profile_name = "mock"
    remote_model = "mock-model"
    short_name = "mock"
    ctx_size = 32768
    is_closed = False

    def __init__(self) -> None:
        self.seen_payloads: list[dict[str, Any]] = []

    def connect(self, *a, **kw) -> None:
        pass

    def is_alive(self) -> bool:
        return True

    def close(self) -> None:
        self.is_closed = True

    def stream_chat(self, payload: dict[str, Any], progress_runner=None):
        self.seen_payloads.append(payload)
        yield {"type": "content", "text": "好的，已参考历史口径。"}
        yield {"type": "done"}


class MemoryTest(unittest.TestCase):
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

    def test_store_crud_dedup_secret_guard_and_pinning(self) -> None:
        store = MemoryStore()

        # Secret guard blocks credentials
        with self.assertRaises(ValueError):
            store.add("My OpenAI key is sk-1234567890abcdef1234567890")
        with self.assertRaises(ValueError):
            store.add("mysql://root:supersecret@10.0.0.1:3306/prod")

        item1, created1 = store.add(
            "医院到院人数统计口径：排除已退号记录，按初诊+复诊去重。",
            category="domain",
            tags=["his", "到院人数"],
            pinned=False,
        )
        self.assertTrue(created1)
        self.assertEqual(item1.category, "domain")
        self.assertIn("到院人数", item1.tags)

        # Near-duplicate merges instead of creating duplicate
        item1_dup, created_dup = store.add(
            "医院到院人数统计口径：排除已退号记录，按初诊+复诊去重。",
            tags=["口径"],
            pinned=True,
        )
        self.assertFalse(created_dup)
        self.assertEqual(item1_dup.id, item1.id)
        self.assertTrue(item1_dup.pinned)
        self.assertIn("口径", item1_dup.tags)
        self.assertEqual(store.count(), 1)

        # Update & delete
        updated = store.update(item1.id, pinned=False)
        self.assertIsNotNone(updated)
        self.assertFalse(updated.pinned)  # type: ignore[union-attr]
        self.assertTrue(store.delete(item1.id))
        self.assertFalse(store.delete(item1.id))
        self.assertEqual(store.count(), 0)

    def test_hybrid_cjk_ascii_search_across_memories_logs_and_sessions(self) -> None:
        store = MemoryStore()
        m1, _ = store.add(
            "门诊挂号表名为 patient_visit_department，按 created_time 过滤。",
            category="domain",
            tags=["his", "sql", "到院人数"],
        )
        store.add(
            "周报统一在周五下午 4 点发送，先给结论再放表格。",
            category="preference",
            tags=["周报"],
        )
        append_local_memory("测试环境数据库别名为 his_test。")
        append_daily_log(
            user_text="帮我查一下昨天医院的到院人数",
            reply_text="昨天到院总人数为 312 人。",
            elapsed=1.2,
            assistant_name="LAI",
        )
        sessions_dir = self.tmp_path / ".lai" / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        (sessions_dir / "20261228_100000_abcd.json").write_text(
            json.dumps(
                {
                    "session_id": "20261228_100000_abcd",
                    "updated_at": "2026-12-28T10:00:00",
                    "messages": [
                        {"role": "user", "content": "去年双十一复购率是多少？"},
                        {"role": "assistant", "content": "去年双十一复购率为 28.4%。"},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # Curated structured memory should rank top for domain query
        hits = store.search("到院人数 patient_visit_department", scope="all", limit=5)
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0].id, m1.id)
        self.assertEqual(hits[0].source, "memory")

        # Cross-session retrieval finds historical session answer
        sess_hits = store.search("双十一复购率", scope="sessions", limit=3)
        self.assertEqual(len(sess_hits), 1)
        self.assertIn("28.4%", sess_hits[0].content)

        # Cross-log retrieval finds daily log entry
        log_hits = store.search("昨天医院到院人数 312", scope="logs", limit=3)
        self.assertEqual(len(log_hits), 1)
        self.assertIn("312", log_hits[0].content)

    def test_pinned_system_prompt_and_auto_recall_hook(self) -> None:
        pinned_item, _ = default_memory_store.add(
            "所有金额默认保留两位小数，单位为万元。",
            category="preference",
            pinned=True,
        )
        unpinned_item, _ = default_memory_store.add(
            "HIS 门诊到院人数按 patient_visit_department.created_time 统计。",
            category="domain",
            tags=["his", "到院人数"],
            pinned=False,
        )

        empty_skills = self.tmp_path / "empty_skills"
        empty_skills.mkdir()
        sess = ChatSession(
            session="test",
            remote_dir="/tmp",
            registry=SkillRegistry(skills_dir=empty_skills),
        )
        sys_content = sess.messages[0]["content"]
        self.assertIn(pinned_item.content, sys_content)
        self.assertNotIn(unpinned_item.content, sys_content)

        # Running a turn with MemoryRecallHook injects unpinned memory ephemerally
        ui = _CaptureUI()
        pipe = _EchoPipe()
        sess.remote_pipe = pipe  # type: ignore[assignment]
        engine = AgentEngine(session=sess, ui=ui, hooks=[MemoryRecallHook(limit=3, min_score=0.5)])
        engine.run_turn("帮我按口径查一下 HIS 到院人数")

        self.assertEqual(len(pipe.seen_payloads), 1)
        sent_sys = pipe.seen_payloads[0]["messages"][0]["content"]
        self.assertIn("Recalled Long-Term Memory", sent_sys)
        self.assertIn(unpinned_item.id, sent_sys)
        # Persisted session system prompt must remain clean (ephemeral injection only)
        self.assertNotIn("Recalled Long-Term Memory", sess.messages[0]["content"])

    def test_memory_skill_and_slash_command(self) -> None:
        reg = SkillRegistry()
        self.assertIn("memory", reg._skill_map)
        reg.activate("memory")
        saved = reg.execute(
            "memory_save",
            {
                "content": "企业微信通知优先发送给研发群机器人。",
                "category": "project",
                "tags": ["wecom", "通知"],
            },
        )
        saved_obj = json.loads(saved)
        self.assertEqual(saved_obj["status"], "created")
        mid = saved_obj["item"]["id"]

        searched = json.loads(reg.execute("memory_search", {"query": "企业微信 研发群"}))
        self.assertEqual(searched["count"], 1)
        self.assertEqual(searched["hits"][0]["id"], mid)

        # Slash command /memory add, search, pin, unpin, rm
        sess = ChatSession(session="test", remote_dir="/tmp", registry=reg)
        ui = _CaptureUI()
        commands.dispatch(sess, ui, "/memory add 季度复盘统一使用周三上午。")
        self.assertTrue(any(isinstance(e, InfoEvent) for e in ui.events))

        ui.events.clear()
        commands.dispatch(sess, ui, "/memory search 季度复盘")
        self.assertTrue(any(isinstance(e, PanelEvent) and "季度复盘" in e.body for e in ui.events))

        ui.events.clear()
        commands.dispatch(sess, ui, f"/memory pin {mid}")
        self.assertTrue(default_memory_store.get(mid).pinned)  # type: ignore[union-attr]

        ui.events.clear()
        commands.dispatch(sess, ui, f"/memory unpin {mid}")
        self.assertFalse(default_memory_store.get(mid).pinned)  # type: ignore[union-attr]

        ui.events.clear()
        commands.dispatch(sess, ui, f"/memory rm {mid}")
        self.assertIsNone(default_memory_store.get(mid))

        ui.events.clear()
        commands.dispatch(sess, ui, "/memory rm mem_missing")
        self.assertTrue(any(isinstance(e, WarningEvent) for e in ui.events))

        # /memory subcommand completion & idempotent registration
        comp = [c for c, _ in commands.complete("/memory s", reg)]
        self.assertEqual(comp, ["/memory search "])
        from core.memory_commands import register_memory_commands
        before_specs = len(commands._specs)
        register_memory_commands(commands)
        self.assertEqual(len(commands._specs), before_specs)


if __name__ == "__main__":
    unittest.main()
