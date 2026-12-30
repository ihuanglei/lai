"""Skill management slash command (`/skills`, alias `/skill`) registered into CommandRegistry."""

from __future__ import annotations

from typing import Any

from core.events import ErrorEvent, InfoEvent, PanelEvent, WarningEvent
from core.i18n import t
from core.protocols import UIAdapter
from core.session import ChatSession
from core.skill_installer import (
    commit_skill_install,
    inspect_skill_dependencies,
    is_installed_skill_path,
    list_installed_skills,
    prepare_skill_install,
    remove_installed_skill,
)


def _refresh_session_skills(session: ChatSession) -> None:
    session.registry.discover()
    session.refresh_system_prompt(reset_messages=False)


def _skills_list(session: ChatSession, ui: UIAdapter, _rest: str) -> None:
    snapshot = session.registry.snapshot_skills()
    if not snapshot:
        ui.on_event(InfoEvent(t("cmd.skills.empty")))
        return
    lines: list[str] = []
    for sk, is_active, sk_tools in snapshot:
        state = t("cmd.skills.state_active") if is_active else t("cmd.skills.state_lazy")
        origin = (
            "mcp"
            if sk.kind == "mcp"
            else (
                t("cmd.skills.origin_installed")
                if is_installed_skill_path(sk.path)
                else t("cmd.skills.origin_builtin")
            )
        )
        t_list = (
            ", ".join(tool.name for tool in sk_tools)
            if is_active
            else (sk.entry or t("cmd.skills.domain_label"))
        )
        heading = f"{sk.display_name} ({sk.name})" if (sk.title and sk.title != sk.name) else sk.name
        lines.append(f"• {heading} [{sk.kind} · {origin} · {state}] — {sk.description}  ({t_list})")
    ui.on_event(
        PanelEvent(
            title=t("cmd.skills.panel_title", count=len(snapshot)),
            body="\n".join(lines),
            transient=True,
        )
    )


def _skills_install(session: ChatSession, ui: UIAdapter, rest: str) -> None:
    source = rest.strip()
    if not source:
        ui.on_event(WarningEvent(t("cmd.skills.install_usage")))
        return

    try:
        prepared = ui.run_with_progress(
            t("cmd.skills.installing", source=source),
            lambda: prepare_skill_install(source),
        )
    except Exception as exc:
        ui.on_event(ErrorEvent(t("cmd.skills.install_failed", err=exc)))
        return

    try:
        yes_label = t("cmd.skills.confirm_yes")
        no_label = t("cmd.skills.confirm_no")

        if prepared.entry:
            ans = ui.ask_user(
                t("cmd.skills.confirm_entry", name=prepared.name, entry=prepared.entry),
                [yes_label, no_label],
                allow_custom=False,
            )
            if ans.get("selected") != yes_label:
                ui.on_event(InfoEvent(t("cmd.skills.install_cancelled")))
                return

        if prepared.already_installed:
            ans = ui.ask_user(
                t("cmd.skills.confirm_overwrite", name=prepared.name),
                [yes_label, no_label],
                allow_custom=False,
            )
            if ans.get("selected") != yes_label:
                ui.on_event(InfoEvent(t("cmd.skills.install_cancelled")))
                return

        dest = commit_skill_install(prepared, overwrite=prepared.already_installed)
        _refresh_session_skills(session)
        ui.on_event(InfoEvent(t("cmd.skills.installed", name=prepared.name, path=dest)))

        if prepared.has_scripts_dir and not prepared.entry:
            ui.on_event(WarningEvent(t("cmd.skills.notice_external_scripts", name=prepared.name)))
        dep_hints = inspect_skill_dependencies(dest)
        if dep_hints:
            lines = [t("cmd.skills.deps_manual_header", name=prepared.name), ""]
            for hint in dep_hints:
                meta_part = f" ({hint.note})" if hint.note else ""
                lines.append(f"- **{hint.manifest}**{meta_part}")
                if hint.missing_runtime:
                    lines.append(f"  - {t('cmd.skills.deps_missing_runtime', runtime=hint.missing_runtime)}")
                if hint.command:
                    lines.append(f"  ```sh\n  {hint.command}\n  ```")
            ui.on_event(
                PanelEvent(
                    title=t("cmd.skills.deps_panel_title", name=prepared.name),
                    body="\n".join(lines),
                    markdown=True,
                    transient=True,
                )
            )
    except Exception as exc:
        ui.on_event(ErrorEvent(t("cmd.skills.install_failed", err=exc)))
    finally:
        prepared.cleanup()


def _skills_remove(session: ChatSession, ui: UIAdapter, rest: str) -> None:
    name = rest.strip().lower()
    if not name:
        ui.on_event(WarningEvent(t("cmd.skills.remove_usage")))
        return
    if not remove_installed_skill(name):
        if name in session.registry._skill_map:
            ui.on_event(WarningEvent(t("cmd.skills.cannot_remove_builtin", name=name)))
        else:
            ui.on_event(WarningEvent(t("cmd.skills.not_installed", name=name)))
        return
    _refresh_session_skills(session)
    ui.on_event(InfoEvent(t("cmd.skills.removed", name=name)))


def _skills_reload(session: ChatSession, ui: UIAdapter, _rest: str) -> None:
    _refresh_session_skills(session)
    ui.on_event(InfoEvent(t("cmd.skills.reloaded", count=len(session.registry.skills))))


_SKILL_SUBCOMMANDS = {
    "list": _skills_list,
    "install": _skills_install,
    "add": _skills_install,
    "remove": _skills_remove,
    "rm": _skills_remove,
    "uninstall": _skills_remove,
    "reload": _skills_reload,
}


def _complete_skills(completed: list[str], prefix: str) -> list[tuple[str, str]]:
    if not completed:
        return [
            ("install ", "Install a skill from local path, .zip, or GitHub URL"),
            ("remove ", "Remove a user-installed skill from .lai/skills/"),
            ("reload", "Reload all local and installed skills"),
        ]
    if len(completed) == 1 and completed[0].lower() in ("remove", "rm", "uninstall"):
        return [(name, "Installed skill (.lai/skills)") for name in list_installed_skills()]
    return []


def _skills_readonly(arg: str) -> bool:
    first = (arg.strip().split(None, 1)[0].lower()) if arg.strip() else ""
    return first in ("", "list")


def register_skill_commands(registry: Any) -> None:
    """Register `/skills` (and `/skill` alias) into the given CommandRegistry (idempotent)."""
    if registry.has_command("/skills"):
        return

    @registry.register(
        "/skills",
        "cmd.desc.skills",
        aliases=("/skill",),
        completer=_complete_skills,
        allow_while_busy=_skills_readonly,
    )
    def cmd_skills(session: ChatSession, ui: UIAdapter, arg: str) -> None:
        stripped = arg.strip()
        if not stripped:
            _skills_list(session, ui, "")
            return
        parts = stripped.split(None, 1)
        sub = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""
        handler = _SKILL_SUBCOMMANDS.get(sub)
        if handler is None:
            ui.on_event(WarningEvent(t("cmd.skills.usage")))
            return
        handler(session, ui, rest)
