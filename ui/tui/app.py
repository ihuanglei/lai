"""Full-screen Textual application (LaiTuiApp) wired to core.ChatSession, core.commands, and core.AgentEngine."""

from __future__ import annotations

import argparse
import os
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from rich.markup import escape as rich_escape
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import AppFocus, Click, Key
from textual.widgets import Button, Collapsible, Input, Markdown, OptionList, Rule, Static, TextArea
from textual.widgets._collapsible import CollapsibleTitle

import config
from connectors.commands import register_connector_commands
from core import __version__
from core.attachments import read_clipboard_text
from core.commands import commands
from core.compact import SUMMARY_MARKER, context_budget_chars
from core.engine import AgentEngine
from core.i18n import set_lang, t
from core.logging import append_daily_log, append_error_log
from core.session import ChatSession
from core.tools_bin import ensure_rg_in_background
from core.updater import check_for_updates
from ui.tui.adapter import TextualUIAdapter
from ui.tui.controllers import (
    CONN_BADGE_SPECS,
    ComposerController,
    ConnState,
    SpinnerController,
    format_conn_badge,
    resolve_conn_state,
    resolve_gauge_style,
)
from ui.tui.modals import ConfirmExitModal
from ui.tui.theme import ACCENT, CYAN, TEXT_DIM, TEXT_MUTED, TEXT_PRIMARY
from ui.tui.widgets import (
    ChatComposer,
    ExportCardWidget,
    build_assistant_turn,
    build_panel_body,
    format_tool_payload,
)

register_connector_commands(commands)

_HERO_MASCOT = "\n".join(
    [
        f"[{ACCENT}]     ▄▀████▄[/]",
        f"[{ACCENT}]▄   ▄████▀▀▀[/]",
        f"[{ACCENT}]██▄█████▀▀  [/]",
        f"[{ACCENT}] ▀█▀ ▀█     [/]",
    ]
)

_CLIPBOARD_NOTICES: dict[str, tuple[Any, str]] = {
    "empty": (lambda: t("attach.clipboard_empty"), "information"),
    "unsupported": (lambda: t("attach.clipboard_unsupported"), "warning"),
}


def _compact_cwd() -> str:
    cwd = Path.cwd().resolve()
    home = Path.home().resolve()
    try:
        rel = cwd.relative_to(home)
        return f"~/{rel.as_posix()}" if str(rel) != "." else "~"
    except ValueError:
        return str(cwd)


class LaiTuiApp(App[None]):
    """Modern full-screen TUI for LAI with fixed bottom input, streaming Markdown, and collapsible thoughts."""

    CSS_PATH = "styles.tcss"
    BINDINGS = [
        Binding("ctrl+o", "toggle_latest_thinking", "Toggle Thinking", show=False, priority=True),
        Binding("ctrl+v", "paste_attachment", "Paste Image/File", show=False, priority=True),
        Binding("ctrl+x", "clear_attachments", "Clear Attachments", show=False, priority=True),
        Binding("ctrl+d", "quit_app", "Quit", show=False, priority=True),
        Binding("ctrl+c", "handle_ctrl_c", "Interrupt", show=False, priority=True),
        Binding("escape", "dismiss_suggest", "Close Menu / Cancel", show=False, priority=True),
    ]

    def __init__(
        self,
        session: ChatSession,
        preload_files: list[str] | None = None,
        auto_connect: bool = True,
        continue_session: bool = False,
        check_updates: bool = True,
    ) -> None:
        super().__init__()
        self.session = session
        self._preload_files = preload_files or []
        self._auto_connect = auto_connect
        self._continue_session = continue_session
        self._check_updates = check_updates
        self._conn_state: ConnState = (
            ConnState.UNCONFIGURED
            if not session.has_active_model
            else (ConnState.CONNECTING if auto_connect else ConnState.OFFLINE)
        )
        self._unmounted = False
        self._shutdown_done = False
        self.ui_thread_id: int = threading.get_ident()
        self.ui_adapter = TextualUIAdapter(self)
        self.engine = AgentEngine(session=self.session, ui=self.ui_adapter)
        self._busy = False
        self._turn_count = 0
        self._spinner = SpinnerController(self)
        self._composer = ComposerController(self)

    @property
    def _active_tools(self) -> list[dict[str, Any]]:
        return self._spinner.active_tools

    @property
    def _has_modal(self) -> bool:
        return len(self.screen_stack) > 1

    def compose(self) -> ComposeResult:
        yield VerticalScroll(id="chat-scroll")
        yield Static("", id="progress-bar")
        with Vertical(id="transient-drawer"):
            with Horizontal(id="drawer-header"):
                yield Static("", id="drawer-title")
                yield Static(t("tui.drawer.close_hint"), id="drawer-close-hint")
            yield VerticalScroll(id="drawer-scroll")
        yield OptionList(id="cmd-suggest")
        with Vertical(id="composer-dock"):
            yield Static("", id="attachment-bar")
            with Horizontal(id="composer-frame"):
                yield Static("❯", id="input-prompt")
                yield ChatComposer(placeholder=t("app.placeholder"), id="chat-input")
            yield Static("", id="status-bar")

    async def on_mount(self) -> None:
        self.ui_thread_id = threading.get_ident()
        self.query_one("#chat-scroll", VerticalScroll).can_focus = False
        self.query_one("#drawer-scroll", VerticalScroll).can_focus = False
        await self._mount_welcome_hero()
        self.refresh_localized_chrome()
        if self._continue_session:
            await self._resume_previous_session()
        self._attach_preloaded_files()
        self.refresh_attachment_bar()
        self.refresh_status_bar()
        self._restore_focus()
        self.call_after_refresh(self._restore_focus)
        if self._auto_connect:
            self._start_background_checks()

    async def _resume_previous_session(self) -> None:
        meta = self.session.resume_session()
        if meta is None:
            self.append_status_line(t("cmd.resume.empty"), "event-info")
            return
        await self.replay_session_messages()
        self.append_status_line(
            t("cmd.resume.done", turns=meta["turns"], title=meta["title"]),
            "event-info",
        )

    def _attach_preloaded_files(self) -> None:
        for fpath in self._preload_files:
            added, errors = self.session.attach_paths(fpath)
            for err in errors:
                self.append_status_line(f"✖ {err}", "event-err")
            for att in added:
                self.append_status_line(t("attach.added", badge=att.badge), "event-info")

    def _start_background_checks(self) -> None:
        if self.session.has_active_model:
            self._start_startup_probe()
        else:
            self._conn_state = ConnState.UNCONFIGURED
            self.refresh_status_bar()
            self.append_status_line(t("app.no_model_hint"), "event-info")
        if self._check_updates:
            self._start_update_check()
        ensure_rg_in_background()

    def _start_update_check(self) -> None:
        """Silently check for newer versions in a background daemon thread using `check_for_updates`."""
        def _check() -> None:
            try:
                res = check_for_updates()
            except Exception:
                return
            if self._unmounted or res.get("status") != "update_available":
                return
            hint = t(
                "app.update_available_hint",
                old=res.get("version", ""),
                new=res.get("remote_version", ""),
                count=len(res.get("commits", [])),
            )
            try:
                self.call_from_thread(self.append_status_line, hint, "event-info")
            except Exception:
                pass

        threading.Thread(target=_check, daemon=True, name="lai-update-check").start()

    def _start_startup_probe(self) -> None:
        """Pre-connect the active inference backend in a background daemon thread."""
        def _probe() -> None:
            pipe = self.session.get_pipe()
            try:
                pipe.connect(timeout=15.0)
                if self._unmounted:
                    return

                def _notify_connected() -> None:
                    self._conn_state = ConnState.CONNECTED
                    self.refresh_status_bar()

                try:
                    self.call_from_thread(_notify_connected)
                except Exception:
                    pass
            except Exception as exc:
                if self._unmounted or pipe.is_closed:
                    return
                first_line = next((ln.strip() for ln in str(exc).splitlines() if ln.strip()), str(exc))
                if len(first_line) > 120:
                    first_line = first_line[:117] + "..."

                def _notify_offline() -> None:
                    self._conn_state = ConnState.OFFLINE
                    self.refresh_status_bar()
                    self.append_status_line(pipe.offline_hint(first_line), "event-warn")

                try:
                    self.call_from_thread(_notify_offline)
                except Exception:
                    pass

        threading.Thread(target=_probe, daemon=True, name="lai-startup-probe").start()

    def _restore_focus(self) -> None:
        """Focus the active interactive surface: drawer when open, otherwise bottom composer."""
        if self._has_modal:
            return
        try:
            if self._is_drawer_open():
                self.query_one("#drawer-scroll", VerticalScroll).focus()
            else:
                self.query_one("#chat-input", ChatComposer).focus()
        except Exception:
            pass

    def _shutdown_session(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._unmounted = True
        self.engine.cancel()
        self.ui_adapter.cancel_pending_modals()
        self.session.close()

    def on_app_focus(self, event: AppFocus) -> None:
        self._restore_focus()

    def on_screen_resume(self) -> None:
        self._restore_focus()

    def on_click(self, event: Click) -> None:
        if self._has_modal:
            return
        if not isinstance(event.widget, (Button, CollapsibleTitle, OptionList, Input, TextArea)):
            self._restore_focus()

    def on_unmount(self) -> None:
        self._shutdown_session()

    def _welcome_hero_info(self) -> str:
        spec = CONN_BADGE_SPECS[self._conn_state]
        if not self.session.has_active_model:
            session_tag = t("hero.no_model_label")
            model_line = spec.hero_fallback()
        else:
            pipe = self.session.remote_pipe
            connected = self._conn_state == ConnState.CONNECTED
            session_tag = (
                pipe.display_label(connected=connected)
                if pipe is not None
                else self.session.active_backend_short_name
            )
            model_display = (
                pipe.display_model(connected=True) if (pipe is not None and connected) else ""
            )
            model_line = model_display or spec.hero_fallback()

        return "\n".join(
            [
                f"[bold {ACCENT}]LAI {__version__}[/bold {ACCENT}]",
                f"[{TEXT_PRIMARY}]{rich_escape(session_tag)}[/{TEXT_PRIMARY}]",
                f"[{TEXT_MUTED}]{rich_escape(model_line)}[/{TEXT_MUTED}]",
                f"[{TEXT_DIM}]{rich_escape(_compact_cwd())}[/{TEXT_DIM}]",
            ]
        )

    async def _mount_welcome_hero(self) -> None:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        hero = Vertical(
            Horizontal(
                Static(_HERO_MASCOT, id="hero-logo"),
                Static(self._welcome_hero_info(), id="hero-info"),
                id="hero-row",
            ),
            Rule(classes="hero-rule"),
            id="welcome-hero",
        )
        await scroll.mount(hero)

    def refresh_localized_chrome(self) -> None:
        if self.query("#hero-info"):
            self.query_one("#hero-info", Static).update(self._welcome_hero_info())
        if self.query("#drawer-close-hint"):
            self.query_one("#drawer-close-hint", Static).update(t("tui.drawer.close_hint"))
        self.query_one("#chat-input", ChatComposer).placeholder = t("app.placeholder")
        self.refresh_attachment_bar()
        self.refresh_status_bar()

    def refresh_attachment_bar(self) -> None:
        bar = self.query_one("#attachment-bar", Static)
        atts = self.session.pending_attachments
        if not atts:
            bar.styles.display = "none"
            bar.update("")
            return
        badges = "  ·  ".join(f"[bold {CYAN}]{rich_escape(a.badge)}[/bold {CYAN}]" for a in atts)
        hint = rich_escape(t("attach.bar_hint"))
        bar.update(f"📎 {badges}   [dim]({hint})[/dim]")
        bar.styles.display = "block"

    def attach_local_paths(self, paths: list[Path]) -> None:
        added_badges: list[str] = []
        for path in paths:
            try:
                att = self.session.attach_path(path)
                added_badges.append(att.badge)
            except Exception as exc:
                self.notify(str(exc), severity="error")
        if added_badges:
            self.refresh_attachment_bar()
            self.notify(t("attach.added", badge=", ".join(added_badges)))

    def action_paste_attachment(self) -> None:
        if self._has_modal or self._is_drawer_open():
            return
        att, status = self.session.attach_from_clipboard()
        if att is not None:
            self.refresh_attachment_bar()
            self.notify(t("attach.added", badge=att.badge))
            return
        if status == "text":
            clip_txt = read_clipboard_text()
            if clip_txt:
                inp = self.query_one("#chat-input", ChatComposer)
                inp.focus()
                inp.insert(clip_txt)
                inp.sync_height()
            return
        notice = _CLIPBOARD_NOTICES.get(status)
        if notice is not None:
            msg_fn, severity = notice
            self.notify(msg_fn(), severity=severity)  # type: ignore[arg-type]
        else:
            self.notify(t("attach.clipboard_failed", err=status), severity="error")

    def action_clear_attachments(self) -> None:
        if self._has_modal or self._is_drawer_open():
            return
        removed = self.session.clear_attachments()
        if removed:
            self.refresh_attachment_bar()
            self.notify(t("attach.cleared", count=removed))

    def refresh_status_bar(self) -> None:
        self._conn_state = resolve_conn_state(
            self._conn_state,
            has_active_model=self.session.has_active_model,
            pipe=self.session.remote_pipe,
        )
        if self.query("#hero-info"):
            self.query_one("#hero-info", Static).update(self._welcome_hero_info())

        think_part = t("app.toolbar_on") if self.session.think else t("app.toolbar_off")
        chars = self.session.total_chars()
        ctx_budget = context_budget_chars(self.session.effective_ctx_size())
        ratio = min(1.0, max(0.0, chars / ctx_budget))
        pct = int(round(ratio * 100))
        bar_width = 6
        filled = min(bar_width, int(round(ratio * bar_width)))
        gauge = ("▓" * filled) + ("░" * (bar_width - filled))
        stats = t("app.toolbar_stats", turns=self.session.user_turns(), think=think_part).lstrip()

        badge_text, badge_style = format_conn_badge(
            self._conn_state, self.session.active_backend_short_name
        )
        bar = Text(" ")
        bar.append(badge_text, style=badge_style)
        bar.append(" · ")
        bar.append(f"{gauge} {pct}%", style=resolve_gauge_style(pct))
        bar.append(" · ")
        bar.append(stats)
        self.query_one("#status-bar", Static).update(bar)

    def _is_near_bottom(self) -> bool:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        return scroll.scroll_y >= scroll.max_scroll_y - 4

    def _should_follow_stream(self, handle: dict[str, Any]) -> bool:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        if self._is_near_bottom():
            handle["auto_follow"] = True
            return True
        if handle.get("auto_follow") and scroll.scroll_y < handle.get("last_auto_scroll_y", 0) - 1:
            handle["auto_follow"] = False
            return False
        return bool(handle.get("auto_follow", False))

    def _scroll_to_bottom_after_refresh(self) -> None:
        if self._unmounted:
            return
        try:
            scroll = self.query_one("#chat-scroll", VerticalScroll)
            scroll.scroll_end(animate=False)
        except Exception:
            pass

    def _scroll_stream_to_bottom(self, handle: dict[str, Any]) -> None:
        if self._unmounted:
            return
        try:
            if not self._should_follow_stream(handle):
                return
            scroll = self.query_one("#chat-scroll", VerticalScroll)
            scroll.scroll_end(animate=False)
            handle["last_auto_scroll_y"] = scroll.scroll_y
        except Exception:
            pass

    def _scroll_if_near_bottom(self, force: bool = False) -> None:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        if force or scroll.scroll_y >= scroll.max_scroll_y - 4:
            scroll.scroll_end(animate=False)
            self.call_after_refresh(self._scroll_to_bottom_after_refresh)

    def push_progress(self, label: str, *, track_elapsed: bool = False) -> int:
        return self._spinner.push_progress(label, track_elapsed=track_elapsed)

    def pop_progress(self, token: int) -> None:
        self._spinner.pop_progress(token)

    def set_progress(self, label: str | None, *, track_elapsed: bool = False) -> None:
        self._spinner.set_progress(label, track_elapsed=track_elapsed)

    def append_status_line(self, message: str, css_class: str = "event-info") -> None:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        scroll.mount(Static(message, classes=css_class, markup=False))
        self._scroll_if_near_bottom()

    def append_divider_banner(self, title: str, subtitle: str = "") -> None:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        row = Horizontal(
            Rule(line_style="solid", classes="divider-line"),
            Static(f" {title} ", classes="divider-title", markup=False),
            Rule(line_style="solid", classes="divider-line"),
            classes="divider-row",
        )
        children: list[Any] = [row]
        if subtitle:
            children.append(Static(subtitle, classes="divider-subtitle", markup=False))
        scroll.mount(Vertical(*children, classes="divider-banner"))
        self._scroll_if_near_bottom()

    def append_tool_start(self, name: str, arguments: dict[str, Any], label: str = "") -> None:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        display_label = label or name
        body = Static(format_tool_payload(name, arguments), classes="tool-body")
        box = Collapsible(
            body,
            title=f"{self._spinner.current_frame} {t('tui.tool.running', name=display_label)}",
            collapsed=True,
            classes="tool-card",
        )
        scroll.mount(box)
        self._spinner.register_tool(name, display_label, arguments, box, body)
        self._scroll_if_near_bottom()

    def finish_tool_call(self, name: str, output: str, approved: bool) -> None:
        active = self._spinner.pop_tool(name)
        self._spinner.stop_if_idle()
        if active is None:
            if not approved:
                self.append_status_line(f"⚠ {t('tool.denied')}", "event-warn")
            return
        box: Collapsible = active["box"]
        body: Static = active["body"]
        label = active["label"]
        if approved:
            box.add_class("-done")
            box.title = t("tui.tool.done_title", name=label, chars=len(output))
            body.update(format_tool_payload(name, active["arguments"], output=output))
        else:
            box.add_class("-denied")
            box.title = t("tui.tool.denied_title", name=label)
            body.update(format_tool_payload(name, active["arguments"], denied=True))
        self._scroll_if_near_bottom()

    def cancel_active_tools(self) -> None:
        """Finalize any tool cards left spinning when a turn is cancelled or aborts."""
        if self._spinner.cancel_all_tools():
            self._scroll_if_near_bottom()

    def _is_drawer_open(self) -> bool:
        try:
            return self.query_one("#transient-drawer", Vertical).styles.display != "none"
        except Exception:
            return False

    def show_transient_drawer(
        self, title: str, body: str, markdown: bool = False, markup: bool = False
    ) -> None:
        drawer = self.query_one("#transient-drawer", Vertical)
        self._composer.hide_suggestions()
        self.query_one("#drawer-title", Static).update(title)
        self.query_one("#drawer-close-hint", Static).update(t("tui.drawer.close_hint"))
        dscroll = self.query_one("#drawer-scroll", VerticalScroll)
        dscroll.remove_children()
        dscroll.mount(build_panel_body(body, markdown=markdown, markup=markup))
        dscroll.scroll_home(animate=False)
        drawer.styles.display = "block"
        self.query_one("#chat-input", ChatComposer).disabled = True
        self.query_one("#composer-dock").add_class("-locked")
        dscroll.can_focus = True
        dscroll.focus()

    def dismiss_transient_drawer(self) -> bool:
        drawer = self.query_one("#transient-drawer", Vertical)
        if drawer.styles.display == "none":
            return False
        drawer.styles.display = "none"
        dscroll = self.query_one("#drawer-scroll", VerticalScroll)
        dscroll.can_focus = False
        self.query_one("#chat-input", ChatComposer).disabled = False
        self.query_one("#composer-dock").remove_class("-locked")
        self._restore_focus()
        return True

    def append_panel_card(
        self,
        title: str,
        body: str,
        markdown: bool = False,
        markup: bool = False,
        transient: bool = False,
    ) -> None:
        if transient:
            self.show_transient_drawer(title, body, markdown=markdown, markup=markup)
            return
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        card = Vertical(
            Static(title, classes="panel-title"),
            build_panel_body(body, markdown=markdown, markup=markup),
            classes="panel-card",
        )
        scroll.mount(card)
        self._scroll_if_near_bottom(force=True)

    def append_thinking_card(self, title: str, content: str, collapsed: bool = False) -> None:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        body = Static(content.strip(), classes="thinking-body", markup=False)
        scroll.mount(Collapsible(body, title=title, collapsed=collapsed, classes="thinking-box"))
        self._scroll_if_near_bottom(force=True)

    def append_export_card(
        self, file_path: Path, row_count: int | None = None, tool_name: str = ""
    ) -> None:
        active = self._spinner.pop_tool(tool_name)
        if active is not None:
            self._spinner.stop_if_idle()
            active["box"].add_class("-done")
            active["box"].title = t(
                "tui.tool.exported_title", name=active["label"], filename=file_path.name
            )
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        scroll.mount(ExportCardWidget(file_path, row_count=row_count))
        self._scroll_if_near_bottom(force=True)

    async def clear_chat_view(self) -> None:
        self._spinner.clear_tools()
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        await scroll.remove_children()
        self._turn_count = 0
        await self._mount_welcome_hero()
        self.refresh_localized_chrome()

    async def replay_session_messages(self) -> None:
        """Clear the chat viewport and replay restored messages from `self.session.messages`."""
        await self.clear_chat_view()
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        skip_next_ack = False
        speaker = self.session.assistant_name or "LAI"
        for msg in self.session.messages[1:]:
            role = msg.get("role")
            content = str(msg.get("content", "")).strip()
            if role == "user":
                if content.startswith(SUMMARY_MARKER):
                    summary_body = content[len(SUMMARY_MARKER) :].strip()
                    self.append_panel_card(t("compact.panel_title"), summary_body, markdown=True)
                    skip_next_ack = True
                elif content:
                    self.append_user_message(content)
            elif role == "assistant":
                if skip_next_ack:
                    skip_next_ack = False
                    continue
                if content:
                    container, _ = build_assistant_turn(
                        speaker, content, raw_mode=self.session.raw_mode
                    )
                    await scroll.mount(container)
        self.refresh_status_bar()
        self._scroll_if_near_bottom(force=True)

    def append_user_message(self, text: str, attachment_tags: list[str] | None = None) -> None:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        if self._turn_count > 0:
            scroll.mount(Rule(line_style="dashed", classes="turn-rule"))
        self._turn_count += 1
        msg = Text()
        msg.append("❯ ", style=f"bold {ACCENT}")
        if attachment_tags:
            for idx, tag in enumerate(attachment_tags):
                if idx > 0:
                    msg.append(" ")
                msg.append(tag, style=f"bold {CYAN}")
            if text:
                msg.append(" ")
        if text:
            msg.append(text)
        scroll.mount(Static(msg, classes="user-msg"))
        self._scroll_if_near_bottom(force=True)

    async def begin_assistant_stream(
        self,
        expand_think: bool,
        raw_mode: bool,
        assistant_name: str = "",
    ) -> dict[str, Any]:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        speaker = assistant_name or self.session.assistant_name or "LAI"
        container, answer_widget = build_assistant_turn(speaker, "", raw_mode=raw_mode)
        await scroll.mount(container)
        self._scroll_if_near_bottom(force=True)
        return {
            "container": container,
            "answer": answer_widget,
            "thinking_box": None,
            "thinking_body": None,
            "expand_think": expand_think,
            "auto_follow": True,
            "last_auto_scroll_y": scroll.scroll_y,
        }

    def update_stream_thinking(
        self,
        handle: dict[str, Any],
        title: str,
        text: str,
        *,
        force_expand: bool = False,
    ) -> None:
        box: Collapsible | None = handle["thinking_box"]
        body: Static | None = handle["thinking_body"]
        if box is None:
            body = Static(text, classes="thinking-body", markup=False)
            box = Collapsible(
                body,
                title=title,
                collapsed=False if force_expand else (not handle["expand_think"]),
                classes="thinking-box",
            )
            handle["container"].mount(box, before=handle["answer"])
            handle["thinking_box"] = box
            handle["thinking_body"] = body
        else:
            box.title = title
            if force_expand:
                box.collapsed = False
            if body is not None:
                body.update(text)
        self._scroll_if_near_bottom()

    def update_stream_answer(self, handle: dict[str, Any], text: str, raw_mode: bool) -> None:
        follow = self._should_follow_stream(handle)
        widget = handle["answer"]
        awaitable = widget.update(text)
        if not follow:
            return
        if isinstance(widget, Markdown) and awaitable is not None:
            async def _follow_markdown() -> None:
                try:
                    await awaitable
                except Exception:
                    return
                self.call_after_refresh(self._scroll_stream_to_bottom, handle)

            self.call_later(_follow_markdown)
        else:
            self._scroll_stream_to_bottom(handle)
            self.call_after_refresh(self._scroll_stream_to_bottom, handle)

    def finish_assistant_stream(self, handle: dict[str, Any], elapsed: float) -> None:
        handle["container"].mount(Static(f"{elapsed:.1f}s", classes="turn-elapsed"))
        self.refresh_status_bar()
        if self._should_follow_stream(handle):
            self._scroll_if_near_bottom(force=True)

    def action_toggle_latest_thinking(self) -> None:
        if self._has_modal:
            return
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        boxes = list(scroll.query(".thinking-box"))
        if boxes:
            boxes[-1].collapsed = not boxes[-1].collapsed
            return
        if self.session.thinking_history:
            latest_text = self.session.thinking_history[-1]
            self.append_thinking_card(
                t("app.latest_thinking_title", chars=len(latest_text)),
                latest_text,
                collapsed=False,
            )
        else:
            self.append_status_line(t("app.no_thinking"), "event-info")

    def action_dismiss_suggest(self) -> None:
        if self._has_modal:
            return
        if self._composer.hide_suggestions():
            self._restore_focus()
            return
        if self.dismiss_transient_drawer():
            return
        if self._busy:
            self.engine.cancel()

    def action_handle_ctrl_c(self) -> None:
        if self._has_modal:
            try:
                self.screen.dismiss(None)
            except Exception:
                pass
            if self._busy:
                self.engine.cancel()
            return
        if self._busy:
            self.engine.cancel()
            return
        inp = self.query_one("#chat-input", ChatComposer)
        if inp.text:
            inp.set_text("")
            return
        self.notify(t("app.ctrl_c_hint"))

    def action_quit_app(self) -> None:
        if isinstance(self.screen, ConfirmExitModal):
            self.screen.dismiss(True)
            return
        self._request_exit_confirm()

    def _request_exit_confirm(self) -> None:
        if isinstance(self.screen, ConfirmExitModal):
            return

        def _on_confirm(confirmed: bool | None) -> None:
            if confirmed:
                self._shutdown_session()
                self.exit()
            else:
                self.session.should_exit = False
                self._restore_focus()

        self.push_screen(ConfirmExitModal(), _on_confirm)

    @on(TextArea.Changed, "#chat-input")
    def _on_input_changed(self, event: TextArea.Changed) -> None:
        self._composer.update_suggestions(event.text_area.text)

    @on(OptionList.OptionSelected, "#cmd-suggest")
    def _on_suggest_selected(self, event: OptionList.OptionSelected) -> None:
        cmd_to_run = self._composer.select_suggestion(event.option_index)
        if cmd_to_run is not None:
            self._submit_text(cmd_to_run)
            self.query_one("#chat-input", ChatComposer).set_text("")

    def handle_composer_nav(self, key: str) -> bool:
        """Intercept Up/Down/Tab in ChatComposer for command menu & input history."""
        return self._composer.handle_nav(key)

    def on_key(self, event: Key) -> None:
        if self._has_modal or self._is_drawer_open():
            return
        inp = self.query_one("#chat-input", ChatComposer)
        if not inp.disabled and not inp.has_focus and event.is_printable and event.character:
            inp.focus()
            inp.insert(event.character)
            event.prevent_default()

    @on(ChatComposer.Submitted, "#chat-input")
    def _on_input_submitted(self, event: ChatComposer.Submitted) -> None:
        text = self._composer.resolve_submission(event.value, event.composer)
        if text is None:
            return
        if not text and not self.session.pending_attachments:
            event.composer.set_text("")
            return
        if self._submit_text(text):
            event.composer.set_text("")

    def _submit_text(self, text: str) -> bool:
        if self._busy:
            if text and commands.can_run_while_busy(text, self.session.registry):
                self._handle_readonly_command(text)
                return True
            self.notify(t("tui.busy_notice"), severity="warning")
            return False
        if text and not text.startswith("/"):
            self.dismiss_transient_drawer()
        self._busy = True
        self._composer.record_history(text)
        self._handle_submission(text)
        return True

    @work(thread=True, exclusive=False)
    def _handle_readonly_command(self, raw_cmd: str) -> None:
        try:
            commands.dispatch(self.session, self.ui_adapter, raw_cmd)
        except Exception as exc:
            err_detail = f"{exc.__class__.__name__}: {exc}"
            try:
                self.call_from_thread(
                    self.append_status_line,
                    f"✖ {t('app.unexpected_error', err=err_detail)}",
                    "event-err",
                )
            except Exception:
                pass

    @work(thread=True, exclusive=True)
    def _handle_submission(self, user_input: str) -> None:
        started = time.monotonic()
        try:
            if user_input:
                handled, rewritten = commands.dispatch(self.session, self.ui_adapter, user_input)
                if self.session.should_exit:
                    self.call_from_thread(self._request_exit_confirm)
                    return
                if handled:
                    self.call_from_thread(self.refresh_status_bar)
                    if not rewritten:
                        return
                    user_input = rewritten

            att_tags = [a.short_tag for a in self.session.pending_attachments]
            self.call_from_thread(self.append_user_message, user_input, att_tags)
            self.engine.run_turn(user_input)
            self.call_from_thread(self.refresh_status_bar)
        except Exception as exc:
            err_detail = f"{exc.__class__.__name__}: {exc}"
            tb = traceback.format_exc()
            try:
                err_path = append_error_log(f"tui: {user_input[:120]}", err_detail, tb)
                append_daily_log(
                    user_text=user_input or "(attachment)",
                    reply_text="",
                    elapsed=time.monotonic() - started,
                    assistant_name=self.session.assistant_name,
                    error_text=f"{err_detail} (see {err_path.name})",
                )
            except Exception:
                pass
            try:
                self.call_from_thread(
                    self.append_status_line,
                    f"✖ {t('app.unexpected_error', err=err_detail)}",
                    "event-err",
                )
                self.call_from_thread(self.set_progress, None)
                self.call_from_thread(self.refresh_status_bar)
            except Exception:
                pass
        finally:
            try:
                self.call_from_thread(self.cancel_active_tools)
            except Exception:
                pass
            self._busy = False


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=t("cli.desc"))
    p.add_argument("files", nargs="*", help=t("cli.arg.files"))
    p.add_argument("--session", default=os.getenv("LAI_SESSION", "lai"), help=t("cli.arg.session"))
    p.add_argument("--remote-dir", default="/content/lai", help=t("cli.arg.remote_dir"))
    p.add_argument("--system", default=config.DEFAULT_SYSTEM_PROMPT, help=t("cli.arg.system"))
    p.add_argument("--temperature", type=float, default=config.DEFAULT_TEMPERATURE, help=t("cli.arg.temperature"))
    p.add_argument("--max-tokens", type=int, default=config.DEFAULT_MAX_TOKENS, help=t("cli.arg.max_tokens"))
    p.add_argument("--no-think", action="store_true", help=t("cli.arg.no_think"))
    p.add_argument("-c", "--continue", dest="continue_session", action="store_true", help=t("cli.arg.continue"))
    p.add_argument("--lang", default=None, help=t("cli.arg.lang"))
    p.add_argument("--name", default="", help=t("cli.arg.name"))
    p.add_argument("--model", default="", help=t("cli.arg.model"))
    p.add_argument("-V", "--version", action="version", version=f"LAI v{__version__}")
    return p.parse_args()


def run_tui() -> None:
    args = parse_args()
    if args.lang:
        set_lang(args.lang)

    session = ChatSession(
        session=args.session,
        remote_dir=args.remote_dir,
        base_system=args.system,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        assistant_name_override=args.name,
        think=not args.no_think,
        model_profile=args.model,
    )
    app = LaiTuiApp(
        session=session,
        preload_files=args.files,
        continue_session=args.continue_session,
    )
    app.run()
