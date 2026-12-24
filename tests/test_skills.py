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

    def test_weather_skill_discovery_parsing_and_fallback(self) -> None:
        from unittest.mock import patch

        from core.skills import SkillRegistry
        from skills.weather.scripts import weather_tools

        reg = SkillRegistry()
        weather_skill = next((s for s in reg.skills if s.name == "weather"), None)
        self.assertIsNotNone(weather_skill)
        assert weather_skill is not None
        self.assertEqual(weather_skill.title, "天气查询")

        # Load skill and verify tool registration, confirm=false, and display label
        load_out = json.loads(reg.execute("load_skill", {"skill_name": "weather"}))
        self.assertEqual(load_out["status"], "activated")
        tool_spec = reg.get_tool("get_weather")
        self.assertIsNotNone(tool_spec)
        assert tool_spec is not None
        self.assertFalse(tool_spec.requires_confirm)
        self.assertEqual(reg.tool_display_name("get_weather", {"city": "北京"}), "查询天气 (北京)")

        # Mock Open-Meteo geocoding + forecast (also tests stripping trailing "市")
        def fake_get_json(url: str, timeout: int = 12) -> dict:
            if "geocoding-api.open-meteo.com" in url:
                if "%E5%8C%97%E4%BA%AC%E5%B8%82" in url:
                    return {"results": []}
                return {
                    "results": [
                        {
                            "name": "北京",
                            "admin1": "北京",
                            "country": "中国",
                            "latitude": 39.9042,
                            "longitude": 116.4074,
                        }
                    ]
                }
            return {
                "timezone": "Asia/Shanghai",
                "current": {
                    "time": "2026-12-24T09:30",
                    "temperature_2m": 3.5,
                    "apparent_temperature": 0.2,
                    "relative_humidity_2m": 40,
                    "weather_code": 0,
                    "wind_speed_10m": 12.6,
                    "wind_direction_10m": 350,
                },
                "daily": {
                    "time": ["2026-12-24", "2026-12-25"],
                    "weather_code": [0, 61],
                    "temperature_2m_max": [6.0, 4.0],
                    "temperature_2m_min": [-4.0, -5.0],
                    "precipitation_probability_max": [5, 70],
                },
            }

        with patch.object(weather_tools, "_http_get_json", side_effect=fake_get_json):
            res = weather_tools.get_weather("北京市", days=2)

        self.assertEqual(res["source"], "open-meteo")
        self.assertEqual(res["location"]["name"], "北京, 中国")
        self.assertEqual(res["current"]["condition"], "晴")
        self.assertEqual(res["current"]["wind_direction"], "北风")
        self.assertEqual(len(res["daily"]), 2)
        self.assertEqual(res["daily"][1]["condition"], "小雨")

        # Fallback to wttr.in when Open-Meteo raises an error
        def fake_fallback(url: str, timeout: int = 12) -> dict:
            if "open-meteo.com" in url:
                raise RuntimeError("timeout")
            return {
                "nearest_area": [{"areaName": [{"value": "Shanghai"}], "country": [{"value": "China"}]}],
                "current_condition": [
                    {
                        "temp_C": "11",
                        "FeelsLikeC": "10",
                        "humidity": "62",
                        "windspeedKmph": "15",
                        "winddir16Point": "NE",
                        "lang_zh": [{"value": "多云"}],
                    }
                ],
                "weather": [
                    {
                        "date": "2026-12-24",
                        "mintempC": "6",
                        "maxtempC": "13",
                        "hourly": [{"chanceofrain": "20", "lang_zh": [{"value": "多云"}]}],
                    }
                ],
            }

        with patch.object(weather_tools, "_http_get_json", side_effect=fake_fallback):
            fb = weather_tools.get_weather("上海", days=1)

        self.assertEqual(fb["source"], "wttr.in")
        self.assertEqual(fb["current"]["condition"], "多云")
        self.assertEqual(fb["daily"][0]["temp_max_c"], "13")

    def test_calendar_skill_lunar_holidays_and_countdown(self) -> None:
        import datetime
        from unittest.mock import patch

        from core.skills import SkillRegistry
        from skills.calendar.scripts import calendar_tools

        reg = SkillRegistry()
        cal_skill = next((s for s in reg.skills if s.name == "calendar"), None)
        self.assertIsNotNone(cal_skill)
        assert cal_skill is not None
        self.assertEqual(cal_skill.title, "日历与节假日")
        self.assertEqual(json.loads(reg.execute("load_skill", {"skill_name": "calendar"}))["status"], "activated")

        # Verify known Chinese New Year dates via built-in lunar table
        cny_2026 = calendar_tools.solar_to_lunar(datetime.date(2026, 2, 17))
        self.assertEqual((cny_2026["year"], cny_2026["month"], cny_2026["day"]), (2026, 1, 1))
        self.assertEqual(cny_2026["zodiac"], "马")
        self.assertEqual(calendar_tools.lunar_to_solar(2027, 1, 1), datetime.date(2027, 2, 6))

        # Mock offline/unpublished holiday fetch -> should return reference_festivals
        with patch.object(calendar_tools, "_fetch_holiday_json", return_value=None):
            info = calendar_tools.calendar_date_info("2026-02-17")
            self.assertIn("春节", info["festivals"])
            self.assertIn("正月初一", info["lunar"])

            hol = calendar_tools.calendar_holidays(2027)
            self.assertFalse(hol["published"])
            cny_ref = next(f for f in hol["reference_festivals"] if f["name"] == "春节")
            self.assertEqual(cny_ref["date"], "2027-02-06")

            cd = calendar_tools.calendar_countdown("春节")
            self.assertGreaterEqual(cd["days_remaining"], 0)
            self.assertEqual(cd["label"], "春节")

    def test_todo_skill_crud_and_markdown_persistence(self) -> None:
        from core.skills import SkillRegistry
        from skills.todo.scripts import todo_tools

        reg = SkillRegistry()
        todo_skill = next((s for s in reg.skills if s.name == "todo"), None)
        self.assertIsNotNone(todo_skill)
        assert todo_skill is not None
        self.assertEqual(todo_skill.title, "本地待办")
        self.assertEqual(json.loads(reg.execute("load_skill", {"skill_name": "todo"}))["status"], "activated")

        r1 = todo_tools.todo_add("提交周报", due="2026-12-26", priority="P1", tags="work")
        r2 = todo_tools.todo_add("买咖啡豆 #life", priority="P3")
        self.assertEqual(r1["item"]["id"], 1)
        self.assertEqual(r2["item"]["id"], 2)
        self.assertIn("life", r2["item"]["tags"])

        # Open list sorts P1 before P3; tag filter works
        open_all = todo_tools.todo_list(status="open")
        self.assertEqual(open_all["open_count"], 2)
        self.assertEqual([it["id"] for it in open_all["items"]], [1, 2])
        work_only = todo_tools.todo_list(status="open", tag="work")
        self.assertEqual([it["id"] for it in work_only["items"]], [1])

        # Complete #1, verify done list & Markdown persistence
        comp = todo_tools.todo_complete(1, done=True)
        self.assertEqual(comp["status"], "completed")
        self.assertEqual(todo_tools.todo_list(status="done")["done_count"], 1)
        md_text = todo_tools.get_todo_file().read_text(encoding="utf-8")
        self.assertIn("- [x] #1 [P1] [due: 2026-12-26] 提交周报 #work", md_text)

        # Remove #2
        rem = todo_tools.todo_remove(2)
        self.assertEqual(rem["status"], "removed")
        self.assertEqual(todo_tools.todo_list(status="all")["open_count"], 0)

    def test_scheduler_skill_discovery_and_crud(self) -> None:
        from unittest.mock import patch

        from core.skills import SkillRegistry
        from skills.scheduler.scripts import scheduler_tools

        reg = SkillRegistry()
        sk = next((s for s in reg.skills if s.name == "scheduler"), None)
        self.assertIsNotNone(sk)
        assert sk is not None
        self.assertEqual(sk.title, "定时提醒与任务调度")
        self.assertEqual(
            json.loads(reg.execute("load_skill", {"skill_name": "scheduler"}))["status"],
            "activated",
        )

        with patch.object(scheduler_tools, "daemon_rpc", return_value={"status": "started"}):
            added = scheduler_tools.schedule_add(
                kind="once",
                when="2026-12-25 10:00",
                message="开会提醒",
            )
            self.assertEqual(added["status"], "added")
            self.assertTrue(added["scheduler_running"])
            listed = scheduler_tools.schedule_list()
            self.assertEqual(listed["active_count"], 1)
            removed = scheduler_tools.schedule_remove(added["task"]["id"])
            self.assertEqual(removed["status"], "removed")


if __name__ == "__main__":
    unittest.main()
