"""Architectural boundary, syntax, i18n parity, and English-comment guardrails."""

from __future__ import annotations

import ast
import json
import py_compile
import re
import tokenize
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN_UI_IN_CORE = {"rich", "textual", "prompt_toolkit"}
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _iter_project_py_files() -> list[Path]:
    return sorted(
        p
        for p in PROJECT_ROOT.rglob("*.py")
        if ".venv" not in p.parts and ".lai" not in p.parts and "__pycache__" not in p.parts
    )


class ArchitectureTest(unittest.TestCase):
    def test_all_python_files_compile(self) -> None:
        for path in _iter_project_py_files():
            compile(path.read_text(encoding="utf-8"), str(path), "exec")

    def test_core_and_ui_have_zero_skill_imports(self) -> None:
        for path in _iter_project_py_files():
            rel = path.relative_to(PROJECT_ROOT)
            top = rel.parts[0]
            if top not in ("core", "ui"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root_mod = alias.name.split(".")[0]
                        self.assertNotEqual(root_mod, "skills", f"{rel} must not import {alias.name}")
                        if top == "core":
                            self.assertNotIn(root_mod, FORBIDDEN_UI_IN_CORE, f"{rel} imports UI pkg {root_mod}")
                            self.assertNotEqual(root_mod, "connectors", f"{rel} must not import {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    root_mod = node.module.split(".")[0]
                    self.assertNotEqual(root_mod, "skills", f"{rel} must not import {node.module}")
                    if top == "core":
                        self.assertNotIn(root_mod, FORBIDDEN_UI_IN_CORE, f"{rel} imports UI pkg {root_mod}")
                        self.assertNotEqual(root_mod, "connectors", f"{rel} must not import {node.module}")

    def test_core_has_no_hardcoded_skill_tool_names(self) -> None:
        engine_src = (PROJECT_ROOT / "core/engine.py").read_text(encoding="utf-8")
        for banned in (
            "cred_request_add",
            "excel_export_sql",
            "excel_export_rows",
            "profile_set_name",
            "file_write",
            "file_append",
        ):
            self.assertNotIn(banned, engine_src)

        session_src = (PROJECT_ROOT / "core/session.py").read_text(encoding="utf-8")
        for banned in ("load_skill('profile')", "profile_set_name", "CURDATE", "NOW()"):
            self.assertNotIn(banned, session_src)

    def test_i18n_parity_and_no_unused_or_missing_keys(self) -> None:
        en = json.loads((PROJECT_ROOT / "locales/en.json").read_text(encoding="utf-8"))
        zh = json.loads((PROJECT_ROOT / "locales/zh.json").read_text(encoding="utf-8"))
        self.assertEqual(set(en.keys()), set(zh.keys()))

        used: set[str] = set()
        key_re = re.compile(r"""\bt\(\s*["']([a-zA-Z0-9_.-]+)["']""")
        for path in _iter_project_py_files():
            if path.relative_to(PROJECT_ROOT).parts[0] == "tests":
                continue
            used.update(key_re.findall(path.read_text(encoding="utf-8")))
        for k in en:
            if k.startswith(("cmd.desc.", "colab.init.")):
                used.add(k)

        self.assertEqual(used - set(en.keys()), set(), "Missing i18n keys")
        self.assertEqual(set(en.keys()) - used, set(), "Unused i18n keys")

    def test_no_top_level_import_cycles(self) -> None:
        from collections import defaultdict

        def _mod_name(p: Path) -> str:
            rel = p.relative_to(PROJECT_ROOT).with_suffix("")
            parts = list(rel.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            return ".".join(parts)

        all_mods = {
            _mod_name(p): p
            for p in _iter_project_py_files()
            if p.relative_to(PROJECT_ROOT).parts[0] != "tests" and _mod_name(p)
        }
        edges: dict[str, set[str]] = defaultdict(set)
        for m, p in all_mods.items():
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in tree.body:
                targets: list[str] = []
                if isinstance(node, ast.Import):
                    targets.extend(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    targets.append(node.module)
                    for a in node.names:
                        cand = f"{node.module}.{a.name}"
                        if cand in all_mods:
                            targets.append(cand)
                for target in targets:
                    parts = target.split(".")
                    while parts:
                        cand = ".".join(parts)
                        if cand in all_mods and cand != m:
                            edges[m].add(cand)
                            break
                        parts.pop()

        # Tarjan SCC on top-level import graph
        index = 0
        stack: list[str] = []
        on_stack: set[str] = set()
        indices: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        cycles: list[list[str]] = []

        def _dfs(v: str) -> None:
            nonlocal index
            indices[v] = lowlink[v] = index
            index += 1
            stack.append(v)
            on_stack.add(v)
            for w in sorted(edges.get(v, ())):
                if w not in indices:
                    _dfs(w)
                    lowlink[v] = min(lowlink[v], lowlink[w])
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            if lowlink[v] == indices[v]:
                comp: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.remove(w)
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) > 1:
                    cycles.append(sorted(comp))

        for v in sorted(all_mods):
            if v not in indices:
                _dfs(v)
        self.assertEqual(cycles, [], f"Top-level import cycles detected: {cycles}")

    def test_skills_have_no_cross_skill_top_level_imports(self) -> None:
        for path in _iter_project_py_files():
            rel = path.relative_to(PROJECT_ROOT)
            if rel.parts[0] != "skills" or len(rel.parts) < 3:
                continue
            own_skill = rel.parts[1]
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("skills."):
                    parts = node.module.split(".")
                    if len(parts) >= 2 and parts[1] != own_skill:
                        self.fail(f"{rel} must not import sibling skill `{node.module}`")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("skills."):
                            parts = alias.name.split(".")
                            if len(parts) >= 2 and parts[1] != own_skill:
                                self.fail(f"{rel} must not import sibling skill `{alias.name}`")

    def test_core_and_ui_comments_and_docstrings_are_english(self) -> None:
        for path in _iter_project_py_files():
            rel = path.relative_to(PROJECT_ROOT)
            if rel.parts[0] not in ("core", "ui"):
                continue
            src = path.read_text(encoding="utf-8")
            with open(path, "rb") as fp:
                for tok in tokenize.tokenize(fp.readline):
                    if tok.type == tokenize.COMMENT:
                        self.assertIsNone(CJK_RE.search(tok.string), f"CJK comment in {rel}:{tok.start}")
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    doc = ast.get_docstring(node)
                    if doc:
                        self.assertIsNone(CJK_RE.search(doc), f"CJK docstring in {rel}")

    def test_prompt_templates_exist_and_have_no_unused_or_missing_keys(self) -> None:
        from core.prompts import load_prompts

        prompts = load_prompts()
        used: set[str] = set()
        pat = re.compile(r'\bprompt\(\s*["\']([a-zA-Z0-9_.-]+)["\']')
        for path in _iter_project_py_files():
            if path.relative_to(PROJECT_ROOT).parts[0] == "tests":
                continue
            used.update(pat.findall(path.read_text(encoding="utf-8", errors="replace")))
        self.assertEqual(used - set(prompts.keys()), set(), "Missing prompt template keys")
        self.assertEqual(set(prompts.keys()) - used, set(), "Unused prompt template keys")


if __name__ == "__main__":
    unittest.main()
