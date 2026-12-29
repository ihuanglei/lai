"""Shared native slash-command registry (UI-agnostic, zero direct Skill imports).

Optional Skill-contributed commands (e.g. `/cred` from `skills/credentials`) are
discovered dynamically from `session.registry.skill_commands()`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from core.backends import (
    DEFAULT_MODEL_NAME,
    canonical_model_id,
    create_backend,
    get_api_key,
    get_model_spec,
    get_provider_models,
    is_model_configured,
    list_model_specs,
    list_selectable_models,
    refresh_provider_models,
    remove_api_key,
    resolve_model_target,
    save_api_key,
)
from core.compact import compact_session, format_compact_duration, format_compact_size
from core.events import (
    AttachmentsChangedEvent,
    ClearViewEvent,
    DividerEvent,
    ErrorEvent,
    InfoEvent,
    LanguageChangedEvent,
    ModelChangedEvent,
    PanelEvent,
    SessionResumedEvent,
    ThinkingEvent,
    WarningEvent,
)
from core.daemon_commands import format_daemon_status_lines, format_service_badge
from core.i18n import get_lang, set_lang, t
from core.pipe_daemon import daemon_rpc
from core.protocols import UIAdapter
from core.scheduler import list_schedules, remove_schedule
from core.session import (
    ChatSession,
    append_local_memory,
    get_agents_file,
    get_daily_log_file,
    get_lai_file,
    get_logs_dir,
    get_memory_file,
    list_saved_sessions,
    load_memory_text,
)
from core.updater import apply_update, check_for_updates, get_repo_info
from core.workspace import copy_to_downloads, get_workspace_dir, open_local_file, reveal_local_file

CommandHandler = Callable[[ChatSession, UIAdapter, str], str | None]
CommandCompleter = Callable[[list[str], str], list[tuple[str, str]]]


@dataclass
class CommandSpec:
    name: str
    desc_key: str
    handler: CommandHandler
    takes_arg: bool = False
    aliases: tuple[str, ...] = ()
    completer: CommandCompleter | None = None
    allow_while_busy: bool | Callable[[str], bool] = False

    def allows_while_busy(self, arg: str) -> bool:
        if callable(self.allow_while_busy):
            return bool(self.allow_while_busy(arg))
        return bool(self.allow_while_busy)

    @property
    def desc(self) -> str:
        return t(self.desc_key)

    @property
    def completion_text(self) -> str:
        return f"{self.name} " if self.takes_arg else self.name


class CommandRegistry:
    def __init__(self) -> None:
        self._specs: list[CommandSpec] = []
        self._lookup: dict[str, CommandSpec] = {}

    def register(
        self,
        name: str,
        desc_key: str,
        *,
        takes_arg: bool = False,
        aliases: tuple[str, ...] = (),
        completer: CommandCompleter | None = None,
        allow_while_busy: bool | Callable[[str], bool] = False,
    ) -> Callable[[CommandHandler], CommandHandler]:
        def decorator(fn: CommandHandler) -> CommandHandler:
            spec = CommandSpec(
                name=name,
                desc_key=desc_key,
                handler=fn,
                takes_arg=takes_arg,
                aliases=aliases,
                completer=completer,
                allow_while_busy=allow_while_busy,
            )
            self._specs.append(spec)
            self._lookup[name] = spec
            for alias in aliases:
                self._lookup[alias] = spec
            return fn

        return decorator

    def completion_items(self, registry: Any | None = None) -> list[tuple[str, str]]:
        items = [(s.completion_text, s.desc) for s in self._specs]
        if registry is not None:
            for sc in registry.skill_commands():
                items.append((sc.completion_text, sc.desc))
        return items

    def complete(self, raw_input: str, registry: Any | None = None) -> list[tuple[str, str]]:
        """Return `(full_text, description)` completions for 1st, 2nd, or 3rd-level slash commands."""
        stripped = raw_input.lstrip()
        if not stripped.startswith("/") or "\n" in stripped:
            return []

        if " " not in stripped:
            return [
                (cmd, desc)
                for cmd, desc in self.completion_items(registry)
                if cmd.startswith(stripped)
            ]

        cmd_name, rest = stripped.split(" ", 1)
        spec = self._lookup.get(cmd_name.lower())
        if spec is None or spec.completer is None:
            return []

        trailing_space = rest.endswith(" ")
        parts = rest.split()
        if trailing_space:
            completed_tokens = parts
            prefix = ""
        elif parts:
            completed_tokens = parts[:-1]
            prefix = parts[-1]
        else:
            completed_tokens = []
            prefix = ""

        candidates = spec.completer(completed_tokens, prefix)
        base = " ".join([spec.name, *completed_tokens])
        out: list[tuple[str, str]] = []
        prefix_lower = prefix.lower()
        for token, desc in candidates:
            if token.lower().startswith(prefix_lower):
                out.append((f"{base} {token}", desc))
        return out

    def help_lines(self, registry: Any | None = None) -> list[str]:
        lines = [f"{s.name:<10} {s.desc}" for s in self._specs]
        if registry is not None:
            for sc in registry.skill_commands():
                lines.append(f"{sc.name:<10} {sc.desc}")
        return lines

    def can_run_while_busy(self, raw_input: str, registry: Any | None = None) -> bool:
        """Return True if `raw_input` is a read-only slash command safe to run during inference."""
        stripped = raw_input.strip()
        if not stripped.startswith("/") or "\n" in stripped:
            return False
        parts = stripped.split(None, 1)
        cmd_name = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        spec = self._lookup.get(cmd_name)
        if spec is not None:
            return spec.allows_while_busy(arg)
        if registry is not None:
            for sc in registry.skill_commands():
                if sc.name == cmd_name:
                    return sc.allows_while_busy(arg)
        return False

    def dispatch(
        self, session: ChatSession, ui: UIAdapter, raw_input: str
    ) -> tuple[bool, str | None]:
        stripped = raw_input.strip()
        if not stripped.startswith("/"):
            return False, None

        parts = stripped.split(None, 1)
        cmd_name = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        spec = self._lookup.get(cmd_name)
        if spec is not None:
            return True, spec.handler(session, ui, arg)

        handled, rewritten = session.registry.dispatch_skill_command(cmd_name, session, ui, arg)
        if handled:
            return True, rewritten

        ui.on_event(WarningEvent(t("cmd.unknown", cmd=cmd_name)))
        return True, None


commands = CommandRegistry()


def _static_subcommands(options: list[tuple[str, str]]) -> CommandCompleter:
    def _complete(tokens: list[str], prefix: str) -> list[tuple[str, str]]:
        if tokens:
            return []
        return options

    return _complete


def _readonly_subcommands(*allowed: str) -> Callable[[str], bool]:
    valid = frozenset(allowed)

    def _check(arg: str) -> bool:
        first = (arg.strip().split(None, 1)[0].lower()) if arg.strip() else ""
        return first in valid

    return _check


@commands.register(
    "/attach",
    "cmd.desc.attach",
    takes_arg=True,
    aliases=("/img", "/file"),
    completer=_static_subcommands([("clear", "Clear pending attachments")]),
)
def cmd_attach(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    sub = arg.strip().lower()
    if not sub or sub in ("list", "ls"):
        if not session.pending_attachments:
            ui.on_event(InfoEvent(t("attach.empty")))
            return
        lines = [f"• {a.badge}" for a in session.pending_attachments]
        ui.on_event(PanelEvent(title=t("attach.panel_title"), body="\n".join(lines), transient=True))
        return

    if sub in ("clear", "rm", "reset"):
        removed = session.clear_attachments()
        ui.on_event(AttachmentsChangedEvent(count=0))
        if removed:
            ui.on_event(InfoEvent(t("attach.cleared", count=removed)))
        else:
            ui.on_event(InfoEvent(t("attach.empty")))
        return

    added, errors = session.attach_paths(arg)
    for err in errors:
        ui.on_event(ErrorEvent(err))
    if added:
        ui.on_event(AttachmentsChangedEvent(count=len(session.pending_attachments)))
        for att in added:
            ui.on_event(InfoEvent(t("attach.added", badge=att.badge)))


@commands.register("/paste", "cmd.desc.paste")
def cmd_paste(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    att, status = session.attach_from_clipboard()
    if att is not None:
        ui.on_event(AttachmentsChangedEvent(count=len(session.pending_attachments)))
        ui.on_event(InfoEvent(t("attach.added", badge=att.badge)))
        return
    if status == "text":
        ui.on_event(InfoEvent(t("attach.clipboard_text_only")))
    elif status == "empty":
        ui.on_event(InfoEvent(t("attach.clipboard_empty")))
    elif status == "unsupported":
        ui.on_event(WarningEvent(t("attach.clipboard_unsupported")))
    else:
        ui.on_event(ErrorEvent(t("attach.clipboard_failed", err=status)))


@commands.register(
    "/open",
    "cmd.desc.open",
    completer=_static_subcommands(
        [
            ("dl", "Save latest export to ~/Downloads"),
            ("finder", "Reveal latest export in file manager"),
            ("list", "List recent exported files"),
        ]
    ),
)
def cmd_open(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    sub = arg.strip().lower()
    if sub in ("list", "ls"):
        exports_dir = get_workspace_dir() / "exports"
        files = (
            sorted(
                (f for f in exports_dir.iterdir() if f.is_file() and not f.name.startswith(".")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if exports_dir.is_dir()
            else []
        )
        if not files:
            ui.on_event(InfoEvent(t("cmd.open.empty")))
            return
        lines = [t("cmd.open.item", name=f.name, size=f.stat().st_size) for f in files[:20]]
        ui.on_event(PanelEvent(title=t("cmd.open.panel_title"), body="\n".join(lines), transient=True))
        return

    target = session.get_latest_export()
    if target is None:
        ui.on_event(InfoEvent(t("cmd.open.none")))
        return

    if sub in ("dl", "download"):
        dest = copy_to_downloads(target)
        ui.on_event(InfoEvent(t("cmd.open.saved_dl", name=dest.name)))
        return

    if sub in ("finder", "reveal", "dir"):
        reveal_local_file(target)
        ui.on_event(InfoEvent(t("cmd.open.revealed", name=target.name)))
        return

    open_local_file(target)
    ui.on_event(InfoEvent(t("cmd.open.opened", name=target.name)))


@commands.register(
    "/log",
    "cmd.desc.log",
    aliases=("/logs",),
    completer=_static_subcommands([("list", "List all daily chat logs")]),
    allow_while_busy=True,
)
def cmd_log(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    logs_dir = get_logs_dir()
    sub = arg.strip()

    if sub in ("list", "ls"):
        files = sorted(logs_dir.glob("*.md"), reverse=True)
        if not files:
            ui.on_event(InfoEvent(t("cmd.log.empty", dir=logs_dir)))
            return
        lines = [
            t("cmd.log.item", stem=f.stem, size=f.stat().st_size, path=f) for f in files[:30]
        ]
        ui.on_event(
            PanelEvent(title=t("cmd.log.list_title", dir=logs_dir), body="\n".join(lines), transient=True)
        )
        return

    if sub and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", sub):
        ui.on_event(WarningEvent(t("cmd.log.usage")))
        return

    log_path = get_daily_log_file(sub or None)
    if not log_path.is_file():
        ui.on_event(InfoEvent(t("cmd.log.not_found", path=log_path)))
        return

    content = log_path.read_text(encoding="utf-8", errors="replace").strip()
    preview = content[-4000:] if len(content) > 4000 else content
    if len(content) > 4000:
        preview = t("cmd.log.truncated") + preview

    ui.on_event(
        PanelEvent(
            title=t("cmd.log.panel_title", stem=log_path.stem, path=log_path),
            body=preview,
            markdown=True,
            transient=True,
        )
    )


@commands.register("/profile", "cmd.desc.profile", aliases=("/reload",))
def cmd_profile(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    session.refresh_system_prompt(reset_messages=False)
    lai_path = get_lai_file()
    agents_path = get_agents_file()
    mem_path = get_memory_file()
    body = "\n".join(
        [
            t("cmd.profile.name", name=session.assistant_name),
            t("cmd.profile.lai", chars=session.lai_chars, path=lai_path),
            t("cmd.profile.agents", chars=session.agents_chars, path=agents_path),
            t("cmd.profile.memory", chars=session.memory_chars, path=mem_path),
        ]
    )
    ui.on_event(PanelEvent(title=t("cmd.profile.panel_title"), body=body, transient=True))


@commands.register("/memory", "cmd.desc.memory", completer=_static_subcommands([("add ", "Append a new long-term memory entry")]))
def cmd_memory(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    if arg.startswith("add "):
        note = arg[4:].strip()
        if not note:
            ui.on_event(WarningEvent(t("cmd.memory.add_usage")))
            return
        saved_path = append_local_memory(note)
        session.refresh_system_prompt(reset_messages=False)
        ui.on_event(InfoEvent(t("cmd.memory.saved", path=saved_path)))
        return

    if arg == "reload":
        session.refresh_system_prompt(reset_messages=False)
        ui.on_event(InfoEvent(t("cmd.memory.reloaded", chars=session.memory_chars)))
        return

    mem_path, mem_text = load_memory_text()
    if not mem_text:
        ui.on_event(InfoEvent(t("cmd.memory.empty", path=mem_path)))
        return
    ui.on_event(
        PanelEvent(
            title=t("cmd.memory.panel_title", path=mem_path),
            body=mem_text,
            markdown=True,
            transient=True,
        )
    )


@commands.register("/skills", "cmd.desc.skills", allow_while_busy=True)
def cmd_skills(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    snapshot = session.registry.snapshot_skills()
    if not snapshot:
        ui.on_event(InfoEvent(t("cmd.skills.empty")))
        return
    lines: list[str] = []
    for sk, is_active, sk_tools in snapshot:
        state = t("cmd.skills.state_active") if is_active else t("cmd.skills.state_lazy")
        t_list = (
            ", ".join(tool.name for tool in sk_tools)
            if is_active
            else (sk.entry or t("cmd.skills.domain_label"))
        )
        heading = f"{sk.display_name} ({sk.name})" if (sk.title and sk.title != sk.name) else sk.name
        lines.append(f"• {heading} [{sk.kind} · {state}] — {sk.description}  ({t_list})")
    ui.on_event(
        PanelEvent(
            title=t("cmd.skills.panel_title", count=len(snapshot)),
            body="\n".join(lines),
            transient=True,
        )
    )


def _model_completer(completed: list[str], prefix: str) -> list[tuple[str, str]]:
    if not completed:
        return list_selectable_models()
    action = completed[0].lower()
    if len(completed) == 1:
        if action == "config":
            return [(s.name, s.title) for s in list_model_specs(api_key_only=True)]
        if action in ("use", "test"):
            return list_selectable_models()
        if action == "remove":
            return [
                (s.name, s.title)
                for s in list_model_specs(api_key_only=True)
                if is_model_configured(s.name)
            ]
    return []


def _configure_provider_key(
    session: ChatSession,
    ui: UIAdapter,
    spec: Any,
    inline_key: str = "",
) -> None:
    if inline_key:
        api_key = inline_key
    else:
        form = ui.prompt_form(
            t("cmd.model.form_title", preset=spec.title),
            [
                {
                    "key": "api_key",
                    "label": "API Key",
                    "default": "",
                    "placeholder": "sk-...",
                    "secret": True,
                    "required": True,
                    "focus": True,
                },
            ],
            submit_label=t("tui.btn.submit"),
        )
        if not form:
            ui.on_event(InfoEvent(t("cmd.model.form_cancelled")))
            return
        api_key = form.get("api_key", "").strip()

    prev_key = get_api_key(spec.name)
    try:
        saved = save_api_key(spec.name, api_key, activate=False)
        live_models = ui.run_with_progress(
            t("cmd.model.testing", name=saved.name),
            lambda: refresh_provider_models(saved.name, raise_on_error=True),
        )
        cur_resolved = resolve_model_target(session.active_model_profile)
        target_id = (
            session.active_model_profile
            if (cur_resolved is not None and cur_resolved[0].name == saved.name)
            else canonical_model_id(saved, live_models[0] if live_models else None)
        )
        session.switch_model(
            target_id,
            persist_default=True,
            connect_runner=ui.run_with_progress,
            connect_timeout=15.0,
        )
        ui.on_event(ModelChangedEvent(model_id=session.active_model_profile))
    except Exception as exc:
        if prev_key:
            save_api_key(spec.name, prev_key, activate=False)
        else:
            remove_api_key(spec.name)
        ui.on_event(ErrorEvent(str(exc)))
        return
    models_hint = ", ".join(opt.id for opt in live_models[:5])
    ui.on_event(InfoEvent(t("cmd.model.saved", name=saved.name, model=models_hint or saved.title)))


def _activate_model_target(session: ChatSession, ui: UIAdapter, target_id: str) -> None:
    try:
        backend = session.switch_model(
            target_id,
            persist_default=True,
            connect_runner=ui.run_with_progress,
            connect_timeout=15.0,
        )
        ui.on_event(ModelChangedEvent(model_id=session.active_model_profile))
    except Exception as exc:
        ui.on_event(ErrorEvent(str(exc)))
        return
    label = backend.remote_model or backend.display_label(connected=backend.is_alive())
    ui.on_event(InfoEvent(t("cmd.model.switched", name=target_id, model=label)))


@commands.register(
    "/model",
    "cmd.desc.model",
    takes_arg=True,
    completer=_model_completer,
)
def cmd_model(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    parts = arg.strip().split()
    action = parts[0].lower() if parts else "list"
    target = parts[1].strip() if len(parts) > 1 else ""
    api_specs = list_model_specs(api_key_only=True)
    providers_str = " | ".join(s.name for s in api_specs)

    if action == "list":
        active_id = session.active_model_profile
        active_resolved = resolve_model_target(active_id)
        active_provider = active_resolved[0].name if active_resolved else ""
        lines: list[str] = []
        for spec in list_model_specs():
            if not spec.requires_api_key:
                badge = format_service_badge(spec.name, active_provider == spec.name)
                detail = t("cmd.model.builtin_line", title=spec.title)
                lines.append(f"{badge}  {detail}")
                continue

            badge = format_service_badge(spec.name, active_provider == spec.name)
            if is_model_configured(spec.name):
                provider_models = ui.run_with_progress(
                    t("cmd.model.testing", name=spec.name),
                    lambda n=spec.name: get_provider_models(n, refresh=True),
                )
                lines.append(f"{badge}  {spec.title}")
                for opt in provider_models:
                    full_id = canonical_model_id(spec, opt)
                    opt_badge = format_service_badge(full_id, active_id == full_id)
                    lines.append(f"    {opt_badge}  ctx={opt.ctx_size:,}")
            else:
                detail = t("cmd.model.not_configured", title=spec.title, name=spec.name)
                lines.append(f"{badge}  {detail}")
        ui.on_event(PanelEvent(t("cmd.model.panel_title"), "\n".join(lines), transient=True))
        return

    if action == "config":
        if not target:
            ui.on_event(WarningEvent(t("cmd.model.config_usage", providers=providers_str)))
            return
        spec = get_model_spec(target)
        if spec is None or not spec.requires_api_key:
            ui.on_event(WarningEvent(t("cmd.model.unknown_provider", name=target, providers=providers_str)))
            return
        inline_key = parts[2].strip() if len(parts) > 2 else ""
        _configure_provider_key(session, ui, spec, inline_key=inline_key)
        return

    if action == "test":
        check_target = target or session.active_model_profile
        if not check_target:
            ui.on_event(WarningEvent(t("model.none_selected")))
            return
        resolved = resolve_model_target(check_target)
        if resolved is None:
            avail = " | ".join(mid for mid, _ in list_selectable_models()) or providers_str
            ui.on_event(WarningEvent(t("cmd.model.unknown_provider", name=check_target, providers=avail)))
            return
        spec, opt = resolved
        if not is_model_configured(spec.name):
            ui.on_event(WarningEvent(t("cmd.model.need_config", name=spec.name)))
            return
        canon = canonical_model_id(spec, opt)
        try:
            backend = create_backend(canon, context=session._backend_context())
            try:
                status_out = ui.run_with_progress(
                    t("cmd.model.testing", name=canon),
                    lambda: backend.request_status(),
                )
            finally:
                backend.close()
        except Exception as exc:
            ui.on_event(ErrorEvent(t("cmd.model.test_failed", name=canon, err=str(exc))))
            return
        ui.on_event(PanelEvent(t("cmd.model.test_title", name=canon), status_out, transient=True))
        return

    if action == "remove":
        if not target:
            ui.on_event(WarningEvent(t("cmd.model.usage")))
            return
        spec = get_model_spec(target)
        if spec is not None and not spec.requires_api_key:
            ui.on_event(WarningEvent(t("cmd.model.cannot_remove_builtin", name=spec.name)))
            return
        prev_active = resolve_model_target(session.active_model_profile)
        prev_pipe_profile = (
            getattr(session.remote_pipe, "profile_name", "").lower()
            if session.remote_pipe is not None
            else ""
        )
        if not remove_api_key(target):
            ui.on_event(WarningEvent(t("cmd.model.not_found", name=target)))
            return
        if (
            (prev_active is not None and prev_active[0].name == target.lower())
            or prev_pipe_profile == target.lower()
        ):
            session.clear_model()
            ui.on_event(ModelChangedEvent(model_id=""))
        ui.on_event(InfoEvent(t("cmd.model.removed", name=target)))
        return

    # Direct switch: `/model <model>` or `/model use <model>`
    switch_raw = target if action == "use" else parts[0]
    if not switch_raw:
        ui.on_event(WarningEvent(t("cmd.model.usage")))
        return
    resolved = resolve_model_target(switch_raw)
    if resolved is None:
        avail = " | ".join(mid for mid, _ in list_selectable_models()) or providers_str
        ui.on_event(WarningEvent(t("cmd.model.unknown_provider", name=switch_raw, providers=avail)))
        return
    spec, opt = resolved
    if not is_model_configured(spec.name):
        ui.on_event(WarningEvent(t("cmd.model.need_config", name=spec.name)))
        return
    _activate_model_target(session, ui, canonical_model_id(spec, opt))


@commands.register("/status", "cmd.desc.status")
def cmd_status(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    resolved = resolve_model_target(session.active_model_profile)
    uses_daemon = bool(resolved and resolved[0].uses_local_daemon)

    if not session.has_active_model:
        out = t("model.none_selected")
    else:
        try:
            out = session.get_pipe().request_status(progress_runner=ui.run_with_progress)
        except Exception as exc:
            out = ""
            ui.on_event(ErrorEvent(str(exc)))

    header_lines = format_daemon_status_lines(session.session, uses_daemon=uses_daemon)

    parts = [p for p in (out.strip(), "\n".join(header_lines).strip()) if p]
    if uses_daemon and len(parts) == 2:
        # For daemon-backed Colab, show local pipe & services above remote GPU output
        body = f"{parts[1]}\n\n{parts[0]}"
    else:
        body = "\n\n".join(parts)
    if body:
        ui.on_event(PanelEvent(title=t("cmd.status.panel_title"), body=body, transient=True))


@commands.register(
    "/schedule",
    "cmd.desc.schedule",
    completer=_static_subcommands(
        [
            ("start", "Start scheduler service in lai-daemon"),
            ("stop", "Stop scheduler service in lai-daemon"),
            ("remove ", "Remove a scheduled task by ID"),
        ]
    ),
    allow_while_busy=_readonly_subcommands("", "list"),
)
def cmd_schedule(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    tokens = arg.strip().split()
    action = tokens[0].lower() if tokens else "list"

    if action == "start":
        resp = daemon_rpc(
            session.session,
            {"cmd": "svc_start", "name": "scheduler"},
            remote_dir=session.remote_dir,
            auto_start=True,
            timeout=5.0,
        )
        if resp and resp.get("status") in ("started", "already_running"):
            ui.on_event(InfoEvent(t("cmd.schedule.started", pid=resp.get("pid"))))
        else:
            err = resp.get("error", "daemon unreachable") if resp else "daemon unreachable"
            ui.on_event(ErrorEvent(t("cmd.schedule.failed", err=err)))
        return

    if action == "stop":
        resp = daemon_rpc(
            session.session,
            {"cmd": "svc_stop", "name": "scheduler"},
            auto_start=False,
            timeout=3.0,
        )
        if resp and resp.get("status") == "stopped":
            ui.on_event(InfoEvent(t("cmd.schedule.stopped")))
        else:
            ui.on_event(InfoEvent(t("cmd.schedule.not_running")))
        return

    if action in ("remove", "del", "rm") and len(tokens) >= 2 and tokens[1].isdigit():
        removed = remove_schedule(int(tokens[1]))
        if removed is None:
            ui.on_event(WarningEvent(t("cmd.schedule.not_found", task_id=tokens[1])))
        else:
            ui.on_event(InfoEvent(t("cmd.schedule.removed", task_id=tokens[1], label=removed.get("label", ""))))
        return

    items = list_schedules(include_disabled=True)
    svc_resp = daemon_rpc(session.session, {"cmd": "svc_list"}, auto_start=False, timeout=1.5)
    sched_running = False
    if svc_resp and svc_resp.get("type") == "services":
        sched_running = any(
            s.get("name") == "scheduler" and s.get("running")
            for s in (svc_resp.get("services") or [])
        )
    state_label = t("cmd.schedule.state_on") if sched_running else t("cmd.schedule.state_off")

    lines = [t("cmd.schedule.service_state", state=state_label)]
    if not items:
        lines.append(t("cmd.schedule.empty"))
    else:
        for it in items:
            mark = "●" if it.get("enabled", True) else "✓"
            lines.append(
                f"{mark} #{it.get('id')} [{it.get('kind')} · {it.get('when')}] "
                f"({it.get('action')} → {it.get('platform')}) {it.get('label')}"
            )
    ui.on_event(PanelEvent(title=t("cmd.schedule.panel_title"), body="\n".join(lines), transient=True))


@commands.register("/usage", "cmd.desc.usage", allow_while_busy=True)
def cmd_usage(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    mins = (time.monotonic() - session.session_started_at) / 60.0
    provider_usage = (
        session.get_pipe().usage_summary(progress_runner=ui.run_with_progress)
        if session.has_active_model
        else None
    )

    body_lines = ([provider_usage, ""] if provider_usage else []) + [
        t(
            "cmd.usage.summary",
            turns=session.user_turns(),
            chars=session.total_chars(),
            mins=mins,
        )
    ]
    ui.on_event(PanelEvent(title=t("cmd.usage.panel_title"), body="\n".join(body_lines), transient=True))


@commands.register("/show", "cmd.desc.show")
def cmd_show(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    if not session.thinking_history:
        ui.on_event(InfoEvent(t("cmd.show.empty")))
        return
    try:
        idx = int(arg) if arg else 1
        if idx < 1 or idx > len(session.thinking_history):
            raise ValueError
    except ValueError:
        ui.on_event(WarningEvent(t("cmd.show.usage", count=len(session.thinking_history))))
        return
    target = session.thinking_history[-idx]
    label = t("cmd.show.latest") if idx == 1 else t("cmd.show.nth", idx=idx)
    ui.on_event(
        ThinkingEvent(
            title=t("cmd.show.title", label=label, chars=len(target)),
            content=target,
        )
    )


@commands.register("/think", "cmd.desc.think")
def cmd_think(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    session.think = not session.think
    state = t("cmd.state.on") if session.think else t("cmd.state.off")
    ui.on_event(InfoEvent(t("cmd.think.toggled", state=state)))


@commands.register("/expand", "cmd.desc.expand")
def cmd_expand(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    session.expand_think = not session.expand_think
    mode = t("cmd.expand.mode_expanded") if session.expand_think else t("cmd.expand.mode_collapsed")
    ui.on_event(InfoEvent(t("cmd.expand.toggled", mode=mode)))


@commands.register("/raw", "cmd.desc.raw")
def cmd_raw(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    session.raw_mode = not session.raw_mode
    mode = t("cmd.raw.mode_raw") if session.raw_mode else t("cmd.raw.mode_rendered")
    ui.on_event(InfoEvent(t("cmd.raw.toggled", mode=mode)))


@commands.register("/compact", "cmd.desc.compact")
def cmd_compact(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    res = compact_session(session, ui, focus=arg, manual=True)
    if res.reason == "nothing_to_compact":
        ui.on_event(InfoEvent(t("compact.nothing")))
        return
    if not res.compacted:
        ui.on_event(ErrorEvent(t("compact.failed", err=res.error or t("stream.remote_error"))))
        return
    ui.on_event(
        DividerEvent(
            title=t("compact.banner_title"),
            subtitle=t(
                "compact.stats",
                count=res.compacted_messages,
                before=format_compact_size(res.before_chars),
                after=format_compact_size(res.after_chars),
                summary=format_compact_size(len(res.summary)),
                elapsed=format_compact_duration(res.elapsed_sec),
            ),
        )
    )


@commands.register(
    "/resume",
    "cmd.desc.resume",
    completer=_static_subcommands([("list", "List saved conversations in this directory")]),
    allow_while_busy=_readonly_subcommands("list"),
)
def cmd_resume(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    clean = arg.strip()
    saved = list_saved_sessions(limit=10)
    if not saved:
        ui.on_event(InfoEvent(t("cmd.resume.empty")))
        return

    if clean.lower() == "list":
        lines = [
            f"{idx}. [{it['updated_at'][:16].replace('T', ' ')}] ({it['turns']}t) {it['title']}"
            for idx, it in enumerate(saved, 1)
        ]
        lines.append("")
        lines.append(t("cmd.resume.usage"))
        ui.on_event(PanelEvent(title=t("cmd.resume.panel_title"), body="\n".join(lines), transient=True))
        return

    target_id: str | None = None
    if clean:
        if clean.isdigit():
            idx = int(clean)
            if 1 <= idx <= len(saved):
                target_id = saved[idx - 1]["session_id"]
            else:
                ui.on_event(WarningEvent(t("cmd.resume.invalid", count=len(saved))))
                return
        else:
            target_id = clean

    meta = session.resume_session(target_id)
    if meta is None:
        ui.on_event(WarningEvent(t("cmd.resume.not_found")))
        return

    ui.on_event(SessionResumedEvent(title=meta["title"], turns=meta["turns"]))
    ui.on_event(
        InfoEvent(
            t(
                "cmd.resume.done",
                turns=meta["turns"],
                title=meta["title"],
            )
        )
    )


@commands.register("/clear", "cmd.desc.clear")
def cmd_clear(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    session.clear()
    ui.on_event(AttachmentsChangedEvent(count=0))
    ui.on_event(ClearViewEvent())
    ui.on_event(InfoEvent(t("cmd.clear.done")))


@commands.register("/save", "cmd.desc.save", takes_arg=True)
def cmd_save(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    out_path = session.save_transcript(arg)
    ui.on_event(InfoEvent(t("cmd.save.done", path=out_path)))


@commands.register("/lang", "cmd.desc.lang", takes_arg=True, completer=_static_subcommands([("zh", "Chinese UI"), ("en", "English UI")]))
def cmd_lang(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    if not arg:
        ui.on_event(InfoEvent(t("cmd.lang.current", lang=get_lang())))
        return
    try:
        new_lang = set_lang(arg, persist=True)
    except ValueError:
        ui.on_event(WarningEvent(t("cmd.lang.invalid", raw=arg)))
        return
    ui.on_event(LanguageChangedEvent(lang=new_lang))
    ui.on_event(InfoEvent(t("cmd.lang.switched", lang=new_lang)))


@commands.register("/version", "cmd.desc.version", aliases=("/about",), allow_while_busy=True)
def cmd_version(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    info = get_repo_info()
    lines = [t("cmd.version.current", version=info["version"])]
    if info["is_git"]:
        lines.append(
            t(
                "cmd.version.git",
                branch=info["branch"] or "-",
                commit=info["commit"] or "-",
            )
        )
        if info["remote_url"]:
            lines.append(t("cmd.version.remote", url=info["remote_url"]))
    ui.on_event(PanelEvent(title=t("cmd.version.panel_title"), body="\n".join(lines), transient=True))


@commands.register("/update", "cmd.desc.update", completer=_static_subcommands([("check", "Check for updates without applying")]))
def cmd_update(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    check_only = arg.strip().lower() in ("check", "--check")
    res = ui.run_with_progress(t("cmd.update.checking"), check_for_updates)
    status = res["status"]

    if status == "no_git":
        ui.on_event(WarningEvent(t("cmd.update.no_git")))
        return
    if status == "no_remote":
        ui.on_event(WarningEvent(t("cmd.update.no_remote")))
        return
    if status == "no_upstream":
        ui.on_event(WarningEvent(t("cmd.update.no_upstream")))
        return
    if status == "error":
        ui.on_event(ErrorEvent(t("cmd.update.failed", err=res.get("error", ""))))
        return
    if status == "up_to_date":
        ui.on_event(InfoEvent(t("cmd.update.up_to_date", version=res["version"])))
        return

    commits_body = "\n".join(f"• {c}" for c in res.get("commits", [])[:10])
    ui.on_event(
        PanelEvent(
            title=t(
                "cmd.update.available_title",
                old=res["version"],
                new=res["remote_version"],
                count=len(res.get("commits", [])),
            ),
            body=commits_body,
        )
    )
    if check_only:
        return

    if res.get("dirty"):
        ui.on_event(WarningEvent(t("cmd.update.dirty")))
        return

    decision = ui.ask_user(
        t("cmd.update.confirm_question", old=res["version"], new=res["remote_version"]),
        [t("cmd.update.confirm_yes"), t("cmd.update.confirm_no")],
        allow_custom=False,
    )
    if decision.get("cancelled") or decision.get("index") != 1:
        ui.on_event(InfoEvent(t("cmd.update.cancelled")))
        return

    applied = ui.run_with_progress(t("cmd.update.applying"), apply_update)
    if applied["status"] != "updated":
        ui.on_event(ErrorEvent(t("cmd.update.failed", err=applied.get("error", applied["status"]))))
        return

    ui.on_event(
        InfoEvent(
            t(
                "cmd.update.done",
                old=applied["old_version"],
                new=applied["new_version"],
                commit=applied.get("commit", ""),
            )
        )
    )
    if applied.get("deps_updated"):
        ui.on_event(InfoEvent(t("cmd.update.deps_updated")))
    elif applied.get("deps_error"):
        ui.on_event(WarningEvent(t("cmd.update.deps_failed", err=applied["deps_error"])))
    if applied.get("remote_changed"):
        ui.on_event(WarningEvent(t("cmd.update.remote_sync_hint")))


@commands.register("/help", "cmd.desc.help", allow_while_busy=True)
def cmd_help(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    ui.on_event(
        PanelEvent(
            title=t("cmd.help_header"),
            body="\n".join(commands.help_lines(session.registry)),
            transient=True,
        )
    )


@commands.register("/exit", "cmd.desc.exit", aliases=("/quit",))
def cmd_exit(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    session.should_exit = True


def _register_builtin_command_plugins() -> None:
    from core.backends.colab_commands import register_colab_commands
    from core.daemon_commands import register_daemon_commands

    register_colab_commands(commands)
    register_daemon_commands(commands)


_register_builtin_command_plugins()
