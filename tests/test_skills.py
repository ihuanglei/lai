"""Unit tests for built-in skills: db read-only validation, profile tools, credentials command."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from core.commands import commands
from core.session import ChatSession
from skills.db.scripts.db_tools import validate_readonly_sql
from skills.search.scripts.search_tools import (
    _BingResultParser,
    _DDGResultParser,
    _parse_bing_rss,
    extract_readable_text,
    validate_public_url,
)


class SkillsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_root = os.environ.get("LAI_FILES_ROOT")
        os.environ["LAI_FILES_ROOT"] = self._tmp.name

    def tearDown(self) -> None:
        if self._old_root is None:
            os.environ.pop("LAI_FILES_ROOT", None)
        else:
            os.environ["LAI_FILES_ROOT"] = self._old_root
        self._tmp.cleanup()

    def test_db_readonly_sql_allows_replace_function_blocks_writes(self) -> None:
        sql = "SELECT REPLACE(patient_name, ' ', '') AS clean_name FROM patients LIMIT 10"
        self.assertEqual(validate_readonly_sql(sql), sql)

        for bad in (
            "REPLACE INTO patients VALUES (1, 'a')",
            "DELETE FROM patients",
            "UPDATE patients SET name='x'",
            "DROP TABLE patients",
            "SELECT 1; DROP TABLE patients",
            "INSERT INTO patients VALUES (1)",
        ):
            with self.assertRaises(ValueError, msg=f"Should block: {bad}"):
                validate_readonly_sql(bad)

    def test_profile_skill_atomic_rename_and_hot_reload(self) -> None:
        session = ChatSession(session="test", remote_dir="/tmp")
        self.assertEqual(session.assistant_name, "LAI")

        act = session.registry.activate("profile")
        self.assertEqual(act["status"], "activated")

        before = json.loads(session.registry.execute("profile_get", {"target": "lai"}))
        res = json.loads(session.registry.execute("profile_set_name", {"name": "Jarvis"}))
        self.assertEqual(res["status"], "updated")

        # Hot-reload via mtime check (same mechanism used by AgentEngine)
        session.ensure_current_date()
        self.assertEqual(session.assistant_name, "Jarvis")
        after = json.loads(session.registry.execute("profile_get", {"target": "lai"}))
        self.assertEqual(after["lai"]["content"], before["lai"]["content"])

    def test_credentials_contributes_cred_command_and_interactive_tool(self) -> None:
        session = ChatSession(session="test", remote_dir="/tmp")
        cmd_names = [c.strip() for c, _ in commands.completion_items(session.registry)]
        self.assertIn("/cred", cmd_names)

        session.registry.activate("credentials")
        tool = session.registry.get_tool("cred_request_add")
        self.assertIsNotNone(tool)
        assert tool is not None
        self.assertTrue(tool.interactive)

    def test_skill_display_title_shown_on_load_skill(self) -> None:
        session = ChatSession(session="test", remote_dir="/tmp")
        self.assertEqual(session.registry.skill_display_name("profile"), "助手档案与记忆")
        self.assertEqual(session.registry.skill_display_name("unknown_id"), "unknown_id")
        display = session.registry.tool_display_name("load_skill", {"skill_name": "profile"})
        self.assertIn("助手档案与记忆", display)
        self.assertNotIn("profile", display)

    def test_search_skill_ssrf_guard_and_html_parsers(self) -> None:
        session = ChatSession(session="test", remote_dir="/tmp")
        self.assertEqual(session.registry.skill_display_name("search"), "联网搜索")
        act = session.registry.activate("search")
        self.assertEqual(act["status"], "activated")
        self.assertEqual(set(act["unlocked_tools"]), {"web_search", "web_fetch"})
        self.assertFalse(session.registry.get_tool("web_search").requires_confirm)
        self.assertFalse(session.registry.get_tool("web_fetch").requires_confirm)

        # SSRF guard blocks local, private, and non-http URLs
        for bad_url in (
            "http://127.0.0.1:11434/api/tags",
            "http://localhost/admin",
            "http://192.168.1.1/",
            "http://10.0.0.1/secret",
            "http://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
        ):
            with self.assertRaises((ValueError, PermissionError), msg=f"Should block {bad_url}"):
                validate_public_url(bad_url)

        # Readable HTML extractor strips script/style and keeps text
        title, text = extract_readable_text(
            "<html><head><title>LAI Docs</title><style>body{color:red}</style></head>"
            "<body><h1>Welcome</h1><script>alert(1)</script><p>Hello World</p></body></html>"
        )
        self.assertEqual(title, "LAI Docs")
        self.assertIn("Welcome", text)
        self.assertIn("Hello World", text)
        self.assertNotIn("alert(1)", text)
        self.assertNotIn("color:red", text)

        # DDG HTML parser extracts unwrapped URL, title, and snippet
        sample_ddg = (
            '<a class="result__a" href="/l/?uddg=https%3A%2F%2Fexample.com%2Fdoc">Example Doc</a>'
            '<a class="result__snippet">A concise summary.</a>'
        )
        parser = _DDGResultParser()
        parser.feed(sample_ddg)
        self.assertEqual(len(parser.results), 1)
        self.assertEqual(parser.results[0]["url"], "https://example.com/doc")
        self.assertEqual(parser.results[0]["snippet"], "A concise summary.")

        sample_bing = (
            '<li class="b_algo"><h2><a href="https://example.cn/weather">上海今日天气</a></h2>'
            '<div class="b_caption"><p>今天晴，最高 12°C，最低 4°C。</p></div></li>'
        )
        b_parser = _BingResultParser()
        b_parser.feed(sample_bing)
        self.assertEqual(len(b_parser.results), 1)
        self.assertEqual(b_parser.results[0]["title"], "上海今日天气")
        self.assertEqual(b_parser.results[0]["url"], "https://example.cn/weather")
        self.assertIn("12°C", b_parser.results[0]["snippet"])

        sample_rss = (
            '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
            "<item><title>2027年春节放假安排</title>"
            "<link>https://www.gov.cn/2027-holiday</link>"
            "<description>2027年春节放假调休日期具体安排如下。</description></item>"
            "</channel></rss>"
        )
        rss_res = _parse_bing_rss(sample_rss, 5)
        self.assertEqual(len(rss_res), 1)
        self.assertEqual(rss_res[0]["url"], "https://www.gov.cn/2027-holiday")
        self.assertIn("调休", rss_res[0]["snippet"])


if __name__ == "__main__":
    unittest.main()
