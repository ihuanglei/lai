"""Unit tests for external skill installation (local dir, .zip, Zip Slip guard, Git URL, /skills command)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

from core.commands import commands
from core.events import InfoEvent, PanelEvent, WarningEvent
from core.protocols import UIAdapter
from core.session import ChatSession
from core.skill_installer import (
    SOURCE_META_FILENAME,
    commit_skill_install,
    get_installed_skills_dir,
    list_installed_skills,
    parse_git_source,
    prepare_skill_install,
    remove_installed_skill,
)
from core.skills import SkillRegistry


class _CaptureUI(UIAdapter):
    def __init__(self, *, confirm_yes: bool = True) -> None:
        self.events: list[Any] = []
        self.confirm_yes = confirm_yes
        self.asked: list[str] = []

    def on_event(self, event: Any) -> None:
        self.events.append(event)

    def run_with_progress(self, label: str, fn):
        return fn()

    def render_stream(self, events, *, expand_think=False, raw_mode=False, assistant_name="LAI"):
        return "", "", [], True

    def confirm_tool(self, name: str, arguments: dict[str, Any], label: str = "") -> str:
        return "allow"

    def ask_user(self, question: str, options=None, allow_custom=True) -> dict[str, Any]:
        self.asked.append(question)
        if options and self.confirm_yes:
            return {"mode": "option", "selected": options[0], "index": 1}
        return {"cancelled": True}

    def prompt_form(self, title: str, fields: list[dict[str, Any]], submit_label: str = ""):
        return None


class SkillInstallerTest(unittest.TestCase):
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

    def _make_sample_skill_dir(self, name: str, *, entry: str = "", extra_script: bool = False) -> Path:
        d = self.tmp_path / f"src_{name}"
        d.mkdir(parents=True, exist_ok=True)
        entry_line = f"entry: {entry}\n" if entry else ""
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Sample external skill {name}\n{entry_line}---\n\n# {name}\nInstructions.\n",
            encoding="utf-8",
        )
        if entry:
            ep = d / entry
            ep.parent.mkdir(parents=True, exist_ok=True)
            ep.write_text("TOOLS = []\n", encoding="utf-8")
        if extra_script:
            sp = d / "scripts" / "helper.js"
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text("console.log('hi');\n", encoding="utf-8")
            (d / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
        return d

    def test_parse_github_tree_and_git_urls(self) -> None:
        self.assertEqual(
            parse_git_source("https://github.com/anthropics/skills/tree/main/skills/pdf"),
            ("https://github.com/anthropics/skills.git", "main", "skills/pdf"),
        )
        self.assertEqual(
            parse_git_source("https://github.com/example/my-skill"),
            ("https://github.com/example/my-skill", "", ""),
        )
        self.assertIsNone(parse_git_source("/tmp/local-skill"))

    def test_zip_install_and_zip_slip_rejection(self) -> None:
        # 1) Valid wrapped zip installs cleanly
        good_zip = self.tmp_path / "good.zip"
        with zipfile.ZipFile(good_zip, "w") as zf:
            zf.writestr(
                "wrapped-dir/SKILL.md",
                "---\nname: pdf-guide\ndescription: PDF workflow guide\n---\n\n# PDF Guide\n",
            )
            zf.writestr("wrapped-dir/references/spec.md", "Reference content")

        prepared = prepare_skill_install(str(good_zip))
        try:
            self.assertEqual(prepared.name, "pdf-guide")
            self.assertEqual(prepared.source_kind, "zip")
            dest = commit_skill_install(prepared)
        finally:
            prepared.cleanup()

        self.assertTrue((dest / "SKILL.md").is_file())
        self.assertTrue((dest / "references" / "spec.md").is_file())
        meta = json.loads((dest / SOURCE_META_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(meta["name"], "pdf-guide")
        self.assertEqual(list_installed_skills(), ["pdf-guide"])

        # 2) Zip Slip path traversal is rejected
        bad_zip = self.tmp_path / "evil.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../escape.txt", "pwned")
        with self.assertRaises(ValueError):
            prepare_skill_install(str(bad_zip))

    def test_skills_slash_command_install_confirm_complete_and_remove(self) -> None:
        sess = ChatSession(session="test", remote_dir="/tmp", registry=SkillRegistry())
        ui = _CaptureUI(confirm_yes=True)

        # Install pure-instruction skill with external scripts & package.json (no confirm needed, shows manual install command)
        src_doc = self._make_sample_skill_dir("doc-helper", extra_script=True)
        commands.dispatch(sess, ui, f"/skills install {src_doc}")
        self.assertIn("doc-helper", sess.registry._skill_map)
        self.assertTrue(any(isinstance(e, WarningEvent) for e in ui.events))
        self.assertTrue(
            any(isinstance(e, PanelEvent) and "npm install" in e.body for e in ui.events)
        )

        # Completion offers `remove doc-helper`
        sub_comp = [c for c, _ in commands.complete("/skills i", sess.registry)]
        self.assertEqual(sub_comp, ["/skills install "])
        rm_comp = [c for c, _ in commands.complete("/skills remove d", sess.registry)]
        self.assertEqual(rm_comp, ["/skills remove doc-helper"])

        # Skill with executable `entry:` prompts confirmation; cancelling aborts install
        src_exec = self._make_sample_skill_dir("exec-skill", entry="scripts/run.py")
        ui_deny = _CaptureUI(confirm_yes=False)
        commands.dispatch(sess, ui_deny, f"/skills install {src_exec}")
        self.assertEqual(len(ui_deny.asked), 1)
        self.assertNotIn("exec-skill", sess.registry._skill_map)

        # Built-in skill cannot be removed; user-installed skill removes cleanly
        ui.events.clear()
        commands.dispatch(sess, ui, "/skills remove memory")
        self.assertTrue(any(isinstance(e, WarningEvent) for e in ui.events))
        self.assertIn("memory", sess.registry._skill_map)

        ui.events.clear()
        commands.dispatch(sess, ui, "/skills remove doc-helper")
        self.assertNotIn("doc-helper", sess.registry._skill_map)
        self.assertFalse((get_installed_skills_dir() / "doc-helper").exists())

        # `/skill` alias lists skills in transient drawer
        ui.events.clear()
        commands.dispatch(sess, ui, "/skill")
        self.assertTrue(any(isinstance(e, PanelEvent) and e.transient for e in ui.events))

    def test_skill_manager_agent_tools_and_hot_activation(self) -> None:
        reg = SkillRegistry()
        ui = _CaptureUI(confirm_yes=True)
        reg.bind_ui(ui)
        self.assertIn("skill_manager", reg._skill_map)
        reg.activate("skill_manager")

        # Install a skill with package.json via agent tool
        src_doc = self._make_sample_skill_dir("agent-installed", extra_script=True)
        res = json.loads(reg.execute("skill_install", {"source": str(src_doc)}))
        self.assertEqual(res["status"], "installed")
        self.assertEqual(res["name"], "agent-installed")
        self.assertTrue(any("npm install" in d["command"] for d in res.get("dependency_commands", [])))

        # Immediately loadable in the same turn without restarting
        act = reg.activate("agent-installed")
        self.assertEqual(act["status"], "activated")

        # Executable entry requires interactive confirmation; rejecting cancels install
        src_exec = self._make_sample_skill_dir("agent-exec", entry="scripts/run.py")
        reg.bind_ui(_CaptureUI(confirm_yes=False))
        res_cancel = json.loads(reg.execute("skill_install", {"source": str(src_exec)}))
        self.assertEqual(res_cancel["status"], "cancelled")

        # List & remove via agent tools
        listed = json.loads(reg.execute("skill_list", {}))
        self.assertEqual(listed["count"], 1)
        removed = json.loads(reg.execute("skill_remove", {"name": "agent-installed"}))
        self.assertEqual(removed["status"], "removed")
        self.assertEqual(list_installed_skills(), [])


if __name__ == "__main__":
    unittest.main()
