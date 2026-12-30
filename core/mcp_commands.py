"""MCP server management slash command (`/mcp`) registered into the command registry."""

from __future__ import annotations

import shlex
from typing import Any

from core.events import ErrorEvent, InfoEvent, PanelEvent, WarningEvent
from core.i18n import t
from core.mcp import (
    MCPServerConfig,
    default_mcp_manager,
    get_mcp_config_file,
    get_mcp_server,
    list_mcp_servers,
    remove_mcp_server,
    save_mcp_server,
    set_mcp_enabled,
)
from core.protocols import UIAdapter
from core.session import ChatSession


def _refresh_session_mcp(session: ChatSession) -> None:
    session.registry.refresh_provider("mcp")
    session.refresh_system_prompt(reset_messages=False)


def _mcp_list(session: ChatSession, ui: UIAdapter, _rest: str) -> None:
    servers = list_mcp_servers()
    if not servers:
        ui.on_event(InfoEvent(t("cmd.mcp.empty", path=get_mcp_config_file())))
        return
    lines: list[str] = []
    for srv in servers:
        dot = "●" if srv.enabled else "○"
        target = srv.url if srv.transport == "http" else " ".join([srv.command, *srv.args]).strip()
        desc_part = f" — {srv.description}" if srv.description else ""
        lines.append(f"{dot} {srv.name}  [{srv.transport}]  {target}{desc_part}")
    ui.on_event(
        PanelEvent(
            title=t("cmd.mcp.list_title", count=len(servers)),
            body="\n".join(lines),
            transient=True,
        )
    )


def _mcp_add(session: ChatSession, ui: UIAdapter, rest: str) -> None:
    raw = rest.strip()
    if raw:
        try:
            parts = shlex.split(raw)
        except ValueError as exc:
            ui.on_event(WarningEvent(str(exc)))
            return
        if len(parts) < 2:
            ui.on_event(WarningEvent(t("cmd.mcp.add_usage")))
            return
        name = parts[0]
        target = parts[1]
        if target.startswith(("http://", "https://")):
            cfg = MCPServerConfig(name=name, transport="http", url=target)
        else:
            cfg = MCPServerConfig(name=name, transport="stdio", command=target, args=parts[2:])
        try:
            saved = save_mcp_server(cfg)
        except ValueError as exc:
            ui.on_event(WarningEvent(str(exc)))
            return
        _refresh_session_mcp(session)
        ui.on_event(InfoEvent(t("cmd.mcp.saved", name=saved.name, transport=saved.transport)))
        return

    fields: list[dict[str, Any]] = [
        {"key": "name", "label": t("cmd.mcp.field_name"), "placeholder": "wecom", "required": True, "focus": True},
        {"key": "transport", "label": t("cmd.mcp.field_transport"), "default": "http", "placeholder": "http / stdio", "required": True},
        {"key": "target", "label": t("cmd.mcp.field_target"), "placeholder": "https://... or npx -y @modelcontextprotocol/server-...", "required": True},
        {"key": "token", "label": t("cmd.mcp.field_token"), "placeholder": t("cmd.mcp.field_token_ph"), "secret": True},
        {"key": "description", "label": t("cmd.mcp.field_desc"), "placeholder": t("cmd.mcp.field_desc_ph")},
    ]
    form = ui.prompt_form(
        title=t("cmd.mcp.form_title"),
        fields=fields,
        submit_label=t("cmd.mcp.form_submit"),
    )
    if form is None:
        return

    transport = (form.get("transport") or "http").strip().lower()
    target = (form.get("target") or "").strip()
    if transport == "http":
        cfg = MCPServerConfig(
            name=form.get("name", ""),
            transport="http",
            url=target,
            description=form.get("description", ""),
        )
    else:
        try:
            cmd_parts = shlex.split(target) if target else []
        except ValueError as exc:
            ui.on_event(WarningEvent(str(exc)))
            return
        cfg = MCPServerConfig(
            name=form.get("name", ""),
            transport="stdio",
            command=cmd_parts[0] if cmd_parts else "",
            args=cmd_parts[1:] if len(cmd_parts) > 1 else [],
            description=form.get("description", ""),
        )
    try:
        saved = save_mcp_server(cfg, token=form.get("token"))
    except ValueError as exc:
        ui.on_event(WarningEvent(str(exc)))
        return
    _refresh_session_mcp(session)
    ui.on_event(InfoEvent(t("cmd.mcp.saved", name=saved.name, transport=saved.transport)))


def _mcp_test(session: ChatSession, ui: UIAdapter, rest: str) -> None:
    name = rest.strip().lower()
    if not name:
        ui.on_event(WarningEvent(t("cmd.mcp.test_usage")))
        return
    if get_mcp_server(name) is None:
        ui.on_event(WarningEvent(t("cmd.mcp.not_found", name=name)))
        return
    try:
        info, tools = ui.run_with_progress(
            t("cmd.mcp.testing", name=name),
            lambda: default_mcp_manager.test_server(name),
        )
    except Exception as exc:
        ui.on_event(ErrorEvent(t("cmd.mcp.test_failed", name=name, err=exc)))
        return

    srv_info = info.get("serverInfo") if isinstance(info, dict) else None
    srv_label = (
        f"{srv_info.get('name', name)} {srv_info.get('version', '')}".strip()
        if isinstance(srv_info, dict)
        else name
    )
    lines = [t("cmd.mcp.test_ok_header", server=srv_label, count=len(tools))]
    for tool in tools[:30]:
        tname = str(tool.get("name", ""))
        tdesc = str(tool.get("description", "")).strip().splitlines()[0] if tool.get("description") else ""
        lines.append(f"- `{tname}`" + (f" — {tdesc[:100]}" if tdesc else ""))
    ui.on_event(
        PanelEvent(
            title=t("cmd.mcp.test_title", name=name, count=len(tools)),
            body="\n".join(lines),
            markdown=True,
            transient=True,
        )
    )


def _mcp_toggle(session: ChatSession, ui: UIAdapter, rest: str, *, enabled: bool) -> None:
    name = rest.strip().lower()
    if not name:
        ui.on_event(WarningEvent(t("cmd.mcp.toggle_usage")))
        return
    updated = set_mcp_enabled(name, enabled)
    if updated is None:
        ui.on_event(WarningEvent(t("cmd.mcp.not_found", name=name)))
        return
    _refresh_session_mcp(session)
    msg = t("cmd.mcp.enabled", name=name) if enabled else t("cmd.mcp.disabled", name=name)
    ui.on_event(InfoEvent(msg))


def _mcp_rm(session: ChatSession, ui: UIAdapter, rest: str) -> None:
    name = rest.strip().lower()
    if not name:
        ui.on_event(WarningEvent(t("cmd.mcp.rm_usage")))
        return
    if not remove_mcp_server(name):
        ui.on_event(WarningEvent(t("cmd.mcp.not_found", name=name)))
        return
    _refresh_session_mcp(session)
    ui.on_event(InfoEvent(t("cmd.mcp.removed", name=name)))


def _mcp_reload(session: ChatSession, ui: UIAdapter, _rest: str) -> None:
    default_mcp_manager.close_all()
    _refresh_session_mcp(session)
    ui.on_event(InfoEvent(t("cmd.mcp.reloaded", count=len(list_mcp_servers(enabled_only=True)))))


_MCP_SUBCOMMANDS = {
    "list": _mcp_list,
    "add": _mcp_add,
    "test": _mcp_test,
    "enable": lambda s, u, r: _mcp_toggle(s, u, r, enabled=True),
    "disable": lambda s, u, r: _mcp_toggle(s, u, r, enabled=False),
    "rm": _mcp_rm,
    "remove": _mcp_rm,
    "reload": _mcp_reload,
}


def _complete_mcp(completed: list[str], prefix: str) -> list[tuple[str, str]]:
    if not completed:
        return [
            ("add", "Add or update an external MCP server"),
            ("test ", "Test connection and list available MCP tools"),
            ("enable ", "Enable an MCP server"),
            ("disable ", "Disable an MCP server"),
            ("rm ", "Remove an MCP server and its credentials"),
            ("reload", "Reload MCP server definitions"),
        ]
    if len(completed) == 1 and completed[0].lower() in ("test", "enable", "disable", "rm", "remove"):
        return [
            (srv.name, srv.description or f"{srv.transport} MCP server")
            for srv in list_mcp_servers()
        ]
    return []


def register_mcp_commands(registry: Any) -> None:
    """Register `/mcp` into the given CommandRegistry (idempotent)."""
    if registry.has_command("/mcp"):
        return

    @registry.register("/mcp", "cmd.desc.mcp", completer=_complete_mcp)
    def cmd_mcp(session: ChatSession, ui: UIAdapter, arg: str) -> None:
        stripped = arg.strip()
        if not stripped:
            _mcp_list(session, ui, "")
            return
        parts = stripped.split(None, 1)
        sub = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""
        handler = _MCP_SUBCOMMANDS.get(sub)
        if handler is None:
            ui.on_event(WarningEvent(t("cmd.mcp.usage")))
            return
        handler(session, ui, rest)
