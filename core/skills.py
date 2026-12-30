"""Progressive-disclosure local Skill registry (Anthropic / Antigravity layout, zero UI dependencies)."""

from __future__ import annotations

import contextvars
import importlib.util
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from core.i18n import t
from core.prompts import prompt
from core.workspace import get_workspace_dir
from core.workspace import PROJECT_ROOT

FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)

# Context-local active UIAdapter (thread- and task-isolated for concurrent daemon services)
_ACTIVE_UI_VAR: contextvars.ContextVar[Any] = contextvars.ContextVar("lai_active_ui", default=None)


def set_active_ui(ui: Any) -> None:
    _ACTIVE_UI_VAR.set(ui)


def get_active_ui() -> Any:
    return _ACTIVE_UI_VAR.get()


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    m = FRONTMATTER_RE.match(text.lstrip("\ufeff"))
    if not m:
        return {}, text.strip()
    meta_block, body = m.group(1), m.group(2).strip()
    meta: dict[str, Any] = {}
    for line in meta_block.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip().strip("'\"")
        low = v.lower()
        if low == "true":
            meta[k] = True
        elif low == "false":
            meta[k] = False
        else:
            meta[k] = v
    return meta, body


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]
    skill_name: str
    requires_confirm: bool = True
    interactive: bool = False
    label: str = ""
    label_arg: str | tuple[str, ...] = ""

    def display_name(self, arguments: dict[str, Any] | None = None) -> str:
        """Return the skill-defined display label (with optional arg hint), falling back to raw name."""
        base = self.label or self.name
        if not arguments or not self.label_arg:
            return base
        keys = (self.label_arg,) if isinstance(self.label_arg, str) else self.label_arg
        for k in keys:
            val = str(arguments.get(k) or "").strip()
            if val and val != ".":
                if len(val) > 28:
                    val = val[:27] + "…"
                return f"{base} ({val})"
        return base

    def to_ollama_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class SkillCommandMeta:
    name: str
    description: str
    skill_name: str
    takes_arg: bool = False
    desc_key: str = ""
    readonly_subcommands: tuple[str, ...] = ()

    def allows_while_busy(self, arg: str) -> bool:
        if not self.readonly_subcommands:
            return False
        first = (arg.strip().split(None, 1)[0].lower()) if arg.strip() else ""
        return first in self.readonly_subcommands

    @property
    def desc(self) -> str:
        return t(self.desc_key) if self.desc_key else self.description

    @property
    def completion_text(self) -> str:
        return f"{self.name} " if self.takes_arg else self.name


@dataclass
class SkillMeta:
    name: str
    description: str
    path: Path
    skill_md_path: Path | None = None
    title: str = ""
    entry: str = ""
    kind: str = "tool"
    requires: list[str] = field(default_factory=list)
    default_confirm: bool = True
    eager: bool = False
    command: SkillCommandMeta | None = None
    activated: bool = False
    instructions: str = ""
    tools: list[ToolSpec] = field(default_factory=list)
    command_handlers: dict[str, Callable[..., Any]] = field(default_factory=dict)
    loader: Callable[[SkillMeta], tuple[str, list[ToolSpec]]] | None = None
    provider_ns: str = ""

    @property
    def display_name(self) -> str:
        """Return the skill author's friendly display title, falling back to machine name."""
        return self.title or self.name


class SkillProvider(Protocol):
    """Plugin interface for dynamically supplying virtual skills (e.g. external MCP servers)."""

    namespace: str

    def discover(self) -> list[SkillMeta]:
        ...


_DEFAULT_SKILL_PROVIDERS: dict[str, SkillProvider] = {}


def register_default_skill_provider(provider: SkillProvider) -> None:
    """Register a dynamic SkillProvider used by default SkillRegistry instances."""
    _DEFAULT_SKILL_PROVIDERS[provider.namespace] = provider


class SkillRegistry:
    """Progressive Skill registry: discovers metadata at startup and loads scripts lazily."""

    def __init__(
        self,
        skills_dir: Path | None = None,
        *,
        providers: list[SkillProvider] | None = None,
    ) -> None:
        self._explicit_dir = skills_dir is not None
        self.skills_dir = skills_dir if skills_dir is not None else (PROJECT_ROOT / "skills")
        self._lock = threading.RLock()
        self.skills: list[SkillMeta] = []
        self._skill_map: dict[str, SkillMeta] = {}
        self._active_tools: dict[str, ToolSpec] = {}
        self._module_cache: dict[str, Any] = {}
        self._providers: dict[str, SkillProvider] = {}
        if providers is not None:
            for p in providers:
                self._providers[p.namespace] = p
        elif not self._explicit_dir:
            self._providers.update(_DEFAULT_SKILL_PROVIDERS)
        self._ui: Any = None
        self.discover()

    def _skill_search_dirs(self) -> list[Path]:
        """Return directories to scan for skills (built-in `skills/` plus private `.lai/skills/`)."""
        if self._explicit_dir:
            return [self.skills_dir]
        dirs = [self.skills_dir]
        local_skills = get_workspace_dir() / "skills"
        if local_skills.resolve() != self.skills_dir.resolve():
            dirs.append(local_skills)
        return dirs

    def bind_ui(self, ui: Any) -> None:
        self._ui = ui

    def _register_skill_dir_unlocked(self, child: Path) -> SkillMeta | None:
        """Parse and register a single skill directory without disturbing other active skills."""
        if not child.is_dir() or child.name.startswith(("_", ".")):
            return None
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            return None

        meta, _ = _parse_frontmatter(skill_md.read_text(encoding="utf-8"))
        if meta.get("enabled") is False:
            return None

        name = str(meta.get("name") or child.name)
        title = str(meta.get("title") or meta.get("display_name") or "").strip()
        desc = str(meta.get("description") or "")
        entry = str(meta.get("entry") or "").strip()
        raw_req = str(meta.get("requires") or "").strip()
        requires = [r.strip() for r in re.split(r"[\s,，]+", raw_req) if r.strip()]
        kind = str(meta.get("kind") or ("domain" if requires else "tool")).strip().lower()
        default_confirm = bool(meta.get("confirm", True))
        eager = bool(meta.get("eager", False))
        cmd_raw = str(meta.get("command") or "").strip()
        cmd_meta: SkillCommandMeta | None = None
        if cmd_raw.startswith("/"):
            raw_ro = str(meta.get("command_readonly") or "").strip()
            ro_subs: tuple[str, ...] = ()
            if raw_ro:
                ro_subs = tuple(
                    "" if tok in ("*", "default", '""') else tok.lower()
                    for tok in (p.strip() for p in raw_ro.split(","))
                    if tok
                )
            cmd_meta = SkillCommandMeta(
                name=cmd_raw.lower(),
                description=str(meta.get("command_desc") or desc),
                skill_name=name,
                takes_arg=bool(meta.get("command_takes_arg", False)),
                desc_key=str(meta.get("command_desc_key") or "").strip(),
                readonly_subcommands=ro_subs,
            )

        item = SkillMeta(
            name=name,
            title=title,
            description=desc,
            path=child,
            skill_md_path=skill_md,
            entry=entry,
            kind=kind,
            requires=requires,
            default_confirm=default_confirm,
            eager=eager,
            command=cmd_meta,
        )
        if name in self._skill_map:
            self.skills = [s for s in self.skills if s.name != name]
        self.skills.append(item)
        self._skill_map[name] = item
        return item

    def discover(self) -> None:
        with self._lock:
            self.skills.clear()
            self._skill_map.clear()
            self._active_tools.clear()
            self._module_cache.clear()

            for base_dir in self._skill_search_dirs():
                if not base_dir.is_dir():
                    continue
                for child in sorted(base_dir.iterdir()):
                    self._register_skill_dir_unlocked(child)

            if not self._explicit_dir:
                for p in _DEFAULT_SKILL_PROVIDERS.values():
                    self._providers.setdefault(p.namespace, p)
            for provider in self._providers.values():
                self._load_provider_skills_unlocked(provider)
            self._activate_eager_skills()

    def _load_provider_skills_unlocked(self, provider: SkillProvider) -> None:
        for meta in provider.discover():
            meta.provider_ns = provider.namespace
            if meta.name in self._skill_map:
                self.skills = [s for s in self.skills if s.name != meta.name]
            self.skills.append(meta)
            self._skill_map[meta.name] = meta

    def register_provider(self, provider: SkillProvider) -> None:
        """Attach a dynamic SkillProvider and load its virtual skills."""
        with self._lock:
            self._providers[provider.namespace] = provider
            self.refresh_provider(provider.namespace)

    def refresh_provider(self, namespace: str) -> None:
        """Reload all virtual skills belonging to `namespace` without disturbing disk skills."""
        with self._lock:
            if namespace not in self._providers and namespace in _DEFAULT_SKILL_PROVIDERS:
                self._providers[namespace] = _DEFAULT_SKILL_PROVIDERS[namespace]
            for sk in list(self.skills):
                if sk.provider_ns == namespace:
                    for tool in sk.tools:
                        self._active_tools.pop(tool.name, None)
                    self._skill_map.pop(sk.name, None)
            self.skills = [s for s in self.skills if s.provider_ns != namespace]
            provider = self._providers.get(namespace)
            if provider is not None:
                self._load_provider_skills_unlocked(provider)

    def _activate_eager_skills(self) -> None:
        """Pre-activate lightweight skills declared with `eager: true` so tools are ready immediately."""
        for sk in list(self.skills):
            if sk.eager and not sk.activated:
                try:
                    self.activate(sk.name)
                except Exception:
                    pass

    def reset_active(self) -> None:
        with self._lock:
            self._active_tools.clear()
            for sk in self.skills:
                sk.activated = False
                sk.instructions = ""
                sk.tools.clear()
            if not self._explicit_dir:
                for p in _DEFAULT_SKILL_PROVIDERS.values():
                    self._providers.setdefault(p.namespace, p)
            for provider in self._providers.values():
                self._load_provider_skills_unlocked(provider)
            self._activate_eager_skills()

    def _load_provider_skills_unlocked(self, provider: SkillProvider) -> None:
        for meta in provider.discover():
            meta.provider_ns = provider.namespace
            if meta.name in self._skill_map:
                self.skills = [s for s in self.skills if s.name != meta.name]
            self.skills.append(meta)
            self._skill_map[meta.name] = meta

    def register_provider(self, provider: SkillProvider) -> None:
        """Attach a dynamic SkillProvider and load its virtual skills."""
        with self._lock:
            self._providers[provider.namespace] = provider
            self.refresh_provider(provider.namespace)

    def refresh_provider(self, namespace: str) -> None:
        """Reload all virtual skills belonging to `namespace` without disturbing disk skills."""
        with self._lock:
            if namespace not in self._providers and namespace in _DEFAULT_SKILL_PROVIDERS:
                self._providers[namespace] = _DEFAULT_SKILL_PROVIDERS[namespace]
            for sk in list(self.skills):
                if sk.provider_ns == namespace:
                    for tool in sk.tools:
                        self._active_tools.pop(tool.name, None)
                    self._skill_map.pop(sk.name, None)
            self.skills = [s for s in self.skills if s.provider_ns != namespace]
            provider = self._providers.get(namespace)
            if provider is not None:
                self._load_provider_skills_unlocked(provider)

    def snapshot_skills(self) -> list[tuple[SkillMeta, bool, list[ToolSpec]]]:
        """Return a thread-safe snapshot of `(skill, is_active, tools)` for display."""
        with self._lock:
            return [(sk, sk.activated, list(sk.tools)) for sk in list(self.skills)]

    def _resolve_entry_file(self, skill: SkillMeta) -> Path | None:
        if skill.entry:
            skill_root = skill.path.resolve()
            candidate = (skill_root / skill.entry).resolve()
            if not candidate.is_relative_to(skill_root):
                raise ValueError(f"Skill `{skill.name}` entry path escapes skill directory: {skill.entry}")
            return candidate if candidate.is_file() else None
        return None

    def _load_entry_module(self, script_path: Path, skill: SkillMeta) -> Any:
        """Load and cache a skill's entry module so tools and slash commands share one instance."""
        with self._lock:
            if skill.name in self._module_cache:
                return self._module_cache[skill.name]
            mod_name = f"lai_skill_{skill.name}_entry"
            spec = importlib.util.spec_from_file_location(mod_name, script_path)
            if spec is None or spec.loader is None:
                return None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self._module_cache[skill.name] = module
            return module

    def _sync_command_handlers(self, module: Any, skill: SkillMeta) -> None:
        raw_commands = getattr(module, "COMMANDS", {}) if module is not None else {}
        if isinstance(raw_commands, dict):
            skill.command_handlers = {
                str(k).lower(): fn for k, fn in raw_commands.items() if callable(fn)
            }

    def _load_tools_module(self, script_path: Path, skill: SkillMeta) -> list[ToolSpec]:
        module = self._load_entry_module(script_path, skill)
        if module is None:
            return []

        self._sync_command_handlers(module, skill)

        raw_tools = getattr(module, "TOOLS", [])
        loaded: list[ToolSpec] = []
        for item in raw_tools:
            if not isinstance(item, dict):
                continue
            fn_name = str(item["name"])
            raw_label_arg = item.get("label_arg", "")
            if isinstance(raw_label_arg, (list, tuple)):
                label_arg: str | tuple[str, ...] = tuple(str(x).strip() for x in raw_label_arg if str(x).strip())
            else:
                label_arg = str(raw_label_arg or "").strip()
            loaded.append(
                ToolSpec(
                    name=fn_name,
                    description=str(item.get("description", "")),
                    parameters=item.get(
                        "parameters", {"type": "object", "properties": {}}
                    ),
                    handler=item["handler"],
                    skill_name=skill.name,
                    requires_confirm=bool(
                        item.get("requires_confirm", skill.default_confirm)
                    ),
                    interactive=bool(item.get("interactive", False)),
                    label=str(item.get("label", "")).strip(),
                    label_arg=label_arg,
                )
            )
        return loaded

    def skill_commands(self) -> list[SkillCommandMeta]:
        """Return optional slash commands declared by discovered skills."""
        with self._lock:
            return [sk.command for sk in self.skills if sk.command is not None]

    def dispatch_skill_command(
        self,
        cmd_name: str,
        session: Any,
        ui: Any,
        arg: str,
    ) -> tuple[bool, str | None]:
        """Lazily load and execute a skill-contributed slash command if registered."""
        key = cmd_name.lower()
        handler: Callable[..., Any] | None = None
        with self._lock:
            for sk in self.skills:
                if sk.command is None or sk.command.name != key:
                    continue
                if key not in sk.command_handlers:
                    entry_file = self._resolve_entry_file(sk)
                    if entry_file is not None:
                        module = self._load_entry_module(entry_file, sk)
                        self._sync_command_handlers(module, sk)
                handler = sk.command_handlers.get(key)
                break
        if handler is None:
            return False, None
        return True, handler(session, ui, arg)

    def _activate_single(self, skill: SkillMeta) -> None:
        with self._lock:
            if skill.activated:
                return
            if skill.loader is not None:
                instructions, tools = skill.loader(skill)
                skill.instructions = instructions
                skill.tools = tools
                for tool in skill.tools:
                    self._active_tools[tool.name] = tool
                skill.activated = True
                return
            if skill.skill_md_path is None:
                skill.activated = True
                return
            _, body = _parse_frontmatter(skill.skill_md_path.read_text(encoding="utf-8"))
            skill.instructions = body
            entry_file = self._resolve_entry_file(skill)
            if entry_file is not None:
                skill.tools = self._load_tools_module(entry_file, skill)
                for tool in skill.tools:
                    self._active_tools[tool.name] = tool
            skill.activated = True

    def activate(self, skill_name: str, _visited: set[str] | None = None) -> dict[str, Any]:
        with self._lock:
            return self._activate_locked(skill_name, _visited=_visited)

    def _activate_locked(self, skill_name: str, _visited: set[str] | None = None) -> dict[str, Any]:
        skill = self._skill_map.get(skill_name)
        if skill is None and not self._explicit_dir:
            # Incrementally register a newly installed `.lai/skills/<name>` without resetting active tools
            local_dir = get_workspace_dir() / "skills" / skill_name
            if (local_dir / "SKILL.md").is_file():
                self._register_skill_dir_unlocked(local_dir)
                skill = self._skill_map.get(skill_name)
        if skill is None:
            available = [s.name for s in self.skills]
            return {"error": f"未找到名为 `{skill_name}` 的 Skill。可用列表: {available}"}

        is_root_call = _visited is None
        visited = _visited if _visited is not None else set()
        if skill_name in visited:
            return {"skill": skill_name, "status": "already_visited"}
        visited.add(skill_name)

        # Avoid re-injecting thousands of instruction chars when the model reloads an already-active skill
        if is_root_call and skill.activated:
            dep_tools: list[str] = []
            seen_deps: set[str] = set()
            stack = [skill]
            while stack:
                cur = stack.pop()
                if cur.name in seen_deps:
                    continue
                seen_deps.add(cur.name)
                for tool in cur.tools:
                    if tool.name not in dep_tools:
                        dep_tools.append(tool.name)
                for dep_name in cur.requires:
                    dep_skill = self._skill_map.get(dep_name)
                    if dep_skill is not None and dep_skill.name not in seen_deps:
                        stack.append(dep_skill)
            return {
                "skill": skill.name,
                "status": "already_active",
                "unlocked_tools": dep_tools,
                "note": "该 Skill 及其依赖已在当前会话激活，请直接调用已解锁工具，无需重复加载。",
            }

        self._activate_single(skill)

        activated_deps: list[str] = []
        dep_instructions: list[str] = []
        unlocked: list[str] = [tool.name for tool in skill.tools]

        for dep_name in skill.requires:
            dep_skill = self._skill_map.get(dep_name)
            if dep_skill is None or dep_name in visited:
                continue
            was_active = dep_skill.activated
            dep_res = self.activate(dep_name, _visited=visited)
            if dep_name not in activated_deps:
                activated_deps.append(dep_name)
            for sub_dep in dep_res.get("activated_dependencies") or []:
                if sub_dep not in activated_deps:
                    activated_deps.append(sub_dep)
            for tool_name in dep_res.get("unlocked_tools") or []:
                if tool_name not in unlocked:
                    unlocked.append(tool_name)
            for tool in dep_skill.tools:
                if tool.name not in unlocked:
                    unlocked.append(tool.name)
            if not was_active:
                dep_body = str(dep_res.get("instructions") or dep_skill.instructions or "").strip()
                if dep_body:
                    dep_instructions.append(f"## 依赖技能说明：{dep_name}\n{dep_body}")

        refs_dir = skill.path / "references"
        ref_files = (
            sorted(
                p.name
                for p in refs_dir.iterdir()
                if p.is_file() and not p.name.startswith(".")
            )
            if refs_dir.is_dir()
            else []
        )

        combined_instructions = skill.instructions
        if dep_instructions:
            combined_instructions += "\n\n---\n" + "\n\n---\n".join(dep_instructions)

        return {
            "skill": skill.name,
            "status": "activated",
            "activated_dependencies": activated_deps,
            "unlocked_tools": unlocked,
            "references": ref_files,
            "instructions": combined_instructions,
        }

    def _ask_user_handler(
        self,
        question: str,
        options: list[str] | None = None,
        allow_custom: bool = True,
    ) -> dict[str, Any]:
        ui = self._ui or get_active_ui()
        if ui is None:
            return {"cancelled": True, "reason": "当前运行模式未绑定交互界面"}
        return ui.ask_user(question=question, options=options, allow_custom=allow_custom)

    def _meta_ask_user_tool(self) -> ToolSpec:
        return ToolSpec(
            name="ask_user",
            description=prompt("skills.ask_user.desc"),
            parameters={
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": prompt("skills.ask_user.question_desc"),
                    },
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": prompt("skills.ask_user.options_desc"),
                    },
                },
                "required": ["question"],
            },
            handler=self._ask_user_handler,
            skill_name="_core",
            requires_confirm=False,
            interactive=True,
            label=t("tool.meta.ask_user"),
        )

    def _meta_load_skill_tool(self) -> ToolSpec:
        names = [s.name for s in self.skills]
        return ToolSpec(
            name="load_skill",
            description=prompt("skills.load_skill.desc"),
            parameters={
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "description": prompt("skills.load_skill.name_desc", names=", ".join(names)),
                        "enum": names,
                    }
                },
                "required": ["skill_name"],
            },
            handler=self.activate,
            skill_name="_core",
            requires_confirm=False,
            label=t("tool.meta.load_skill"),
            label_arg="skill_name",
        )

    def ollama_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            schemas = [self._meta_ask_user_tool().to_ollama_schema()]
            if self.skills:
                schemas.append(self._meta_load_skill_tool().to_ollama_schema())
            schemas.extend(tool.to_ollama_schema() for tool in list(self._active_tools.values()))
            return schemas

    def get_tool(self, name: str) -> ToolSpec | None:
        with self._lock:
            if name == "ask_user":
                return self._meta_ask_user_tool()
            if name == "load_skill" and self.skills:
                return self._meta_load_skill_tool()
            return self._active_tools.get(name)

    def skill_display_name(self, skill_name: str) -> str:
        """Resolve a skill's friendly display title, falling back to its machine name."""
        with self._lock:
            sk = self._skill_map.get(skill_name)
            return sk.display_name if sk is not None else skill_name

    def tool_display_name(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        """Resolve a tool's skill-defined display label, falling back to its raw name."""
        tool = self.get_tool(name)
        if tool is None:
            return name
        if name == "load_skill" and arguments and arguments.get("skill_name"):
            resolved_args = dict(arguments)
            resolved_args["skill_name"] = self.skill_display_name(str(arguments["skill_name"]))
            return tool.display_name(resolved_args)
        return tool.display_name(arguments)

    def execute(self, name: str, arguments: dict[str, Any]) -> str:
        tool = self.get_tool(name)
        if tool is None:
            return json.dumps({"error": f"未知或尚未激活的工具: {name}"}, ensure_ascii=False)
        token = _ACTIVE_UI_VAR.set(self._ui) if self._ui is not None else None
        try:
            result = tool.handler(**(arguments or {}))
            if isinstance(result, str):
                return result
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception as exc:
            return json.dumps({"error": f"工具执行失败: {exc}"}, ensure_ascii=False)
        finally:
            if token is not None:
                _ACTIVE_UI_VAR.reset(token)

    def system_prompt_appendix(self) -> str:
        """Inject generic routing guidelines and auto-grouped Skill metadata (zero domain hardcoding)."""
        with self._lock:
            skills_snapshot = list(self.skills)
        domain_skills = [s for s in skills_snapshot if s.kind == "domain"]
        base_skills = [s for s in skills_snapshot if s.kind != "domain"]

        lines = [
            prompt("skills.routing_header"),
            prompt("skills.routing_rule_1"),
            prompt("skills.routing_rule_2"),
            prompt("skills.routing_rule_3"),
        ]
        if domain_skills:
            lines.append(prompt("skills.domain_section"))
            for sk in domain_skills:
                lines.append(f"- `{sk.name}`: {sk.description}")
        if base_skills:
            lines.append(prompt("skills.base_section"))
            for sk in base_skills:
                lines.append(f"- `{sk.name}`: {sk.description}")
        return "\n".join(lines)
