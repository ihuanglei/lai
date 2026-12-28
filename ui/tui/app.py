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
from textual.timer import Timer
from textual.widgets import Button, Collapsible, Input, Markdown, OptionList, Rule, Static, TextArea
from textual.widgets._collapsible import CollapsibleTitle
from textual.widgets.option_list import Option

import config
import connectors.commands  # noqa: F401 - register optional /connect command in TUI
from core import __version__
from core.attachments import read_clipboard_text
from core.commands import commands
from core.compact import SUMMARY_MARKER, context_budget_chars
from core.engine import AgentEngine
from core.i18n import set_lang, t
from core.session import ChatSession, append_daily_log, append_error_log
from core.updater import check_for_updates
from ui.tui.adapter import TextualUIAdapter
from ui.tui.modals import ConfirmExitModal
from ui.tui.widgets import (
    ChatComposer,
    ExportCardWidget,
    append_input_history,
    format_tool_payload,
    load_input_history,
    render_panel_body,
)

_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_HERO_MASCOT = "\n".join(
    [
        "[#7aa2f7]     ▄▀████▄[/]",
        "[#7aa2f7]▄   ▄████▀▀▀[/]",
        "[#7aa2f7]██▄█████▀▀  [/]",
        "[#7aa2f7] ▀█▀ ▀█     [/]",
    ]
)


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
        self._conn_state: str = (
            "connecting"
            if (auto_connect and session.has_active_model)
            else ("unconfigured" if not session.has_active_model else "idle")
        )
        self._unmounted = False
        self.ui_thread_id: int = threading.get_ident()
        self.ui_adapter = TextualUIAdapter(self)
        self.engine = AgentEngine(session=self.session, ui=self.ui_adapter)
        self._busy = False
        self._hist_path, self._history = load_input_history()
        self._hist_idx: int | None = None
        self._suggest_cmds: list[str] = []
        self._suppress_next_suggest = False
        self._turn_count = 0
        self._progress_stack: list[tuple[int, str, float | None]] = []
        self._progress_seq: int = 0
        self._spinner_idx: int = 0
        self._spinner_timer: Timer | None = None
        self._active_tools: list[dict[str, Any]] = []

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
            meta = self.session.resume_session()
            if meta is not None:
                await self.replay_session_messages()
                self.append_status_line(
                    t("cmd.resume.done", turns=meta["turns"], title=meta["title"]),
                    "event-info",
                )
            else:
                self.append_status_line(t("cmd.resume.empty"), "event-info")
        for fpath in self._preload_files:
            added, errors = self.session.attach_paths(fpath)
            for err in errors:
                self.append_status_line(f"✖ {err}", "event-err")
            for att in added:
                self.append_status_line(t("attach.added", badge=att.badge), "event-info")
        self.refresh_attachment_bar()
        self.refresh_status_bar()
        self._focus_input()
        self.call_after_refresh(self._focus_input)
        if self._auto_connect:
            if self.session.has_active_model:
                self._start_startup_probe()
            else:
                self._conn_state = "unconfigured"
                self.refresh_status_bar()
                self.append_status_line(t("app.no_model_hint"), "event-info")
            if self._check_updates:
                self._start_update_check()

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
                    self._conn_state = "connected"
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
                    self._conn_state = "offline"
                    self.refresh_status_bar()
                    self.append_status_line(pipe.offline_hint(first_line), "event-warn")

                try:
                    self.call_from_thread(_notify_offline)
                except Exception:
                    pass

        threading.Thread(target=_probe, daemon=True, name="lai-startup-probe").start()

    def _focus_input(self) -> None:
        """Keep focus on the bottom chat input whenever no modal dialog is active."""
        if len(self.screen_stack) > 1:
            return
        try:
            self.query_one("#chat-input", ChatComposer).focus()
        except Exception:
            pass

    def on_app_focus(self, event: AppFocus) -> None:
        self._focus_input()

    def on_screen_resume(self) -> None:
        self._focus_input()

    def on_click(self, event: Click) -> None:
        if len(self.screen_stack) > 1:
            return
        if not isinstance(event.widget, (Button, CollapsibleTitle, OptionList, Input, TextArea)):
            self._focus_input()

    def on_unmount(self) -> None:
        self._unmounted = True
        self.engine.cancel()
        self.ui_adapter.cancel_pending_modals()
        self.session.close()

    def _welcome_hero_info(self) -> str:
        if not self.session.has_active_model:
            session_tag = t("hero.no_model_label")
            model_line = t("hero.no_model_hint")
        else:
            pipe = self.session.remote_pipe
            connected = self._conn_state == "connected"
            if pipe is not None:
                session_tag = pipe.display_label(connected=connected)
                model_display = pipe.display_model(connected=True) if connected else ""
            else:
                session_tag = self.session.active_backend_short_name
                model_display = ""

            if connected:
                model_line = model_display or t("hero.model_offline")
            elif self._conn_state == "connecting":
                model_line = t("hero.model_pending")
            else:
                model_line = t("hero.model_offline")

        lines = [
            f"[bold #7aa2f7]LAI {__version__}[/bold #7aa2f7]",
            f"[#a9b1d6]{rich_escape(session_tag)}[/#a9b1d6]",
            f"[#828bb8]{rich_escape(model_line)}[/#828bb8]",
            f"[#5c658a]{rich_escape(_compact_cwd())}[/#5c658a]",
        ]
        return "\n".join(lines)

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
        badges = "  ·  ".join(f"[bold #7dcfff]{rich_escape(a.badge)}[/bold #7dcfff]" for a in atts)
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
        if len(self.screen_stack) > 1:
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
        if status == "empty":
            self.notify(t("attach.clipboard_empty"))
        elif status == "unsupported":
            self.notify(t("attach.clipboard_unsupported"), severity="warning")
        else:
            self.notify(t("attach.clipboard_failed", err=status), severity="error")

    def action_clear_attachments(self) -> None:
        if len(self.screen_stack) > 1:
            return
        removed = self.session.clear_attachments()
        if removed:
            self.refresh_attachment_bar()
            self.notify(t("attach.cleared", count=removed))

    def refresh_status_bar(self) -> None:
        pipe = self.session.remote_pipe
        if not self.session.has_active_model:
            self._conn_state = "unconfigured"
        elif pipe is not None and pipe.is_alive():
            self._conn_state = "connected"
        elif self._conn_state in ("connected", "unconfigured") or (
            self._conn_state == "connecting" and pipe is not None and pipe.is_closed
        ):
            self._conn_state = "offline"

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
        if pct >= 80:
            gauge_style = "#f7768e"
        elif pct >= 60:
            gauge_style = "#e0af68"
        else:
            gauge_style = "#7aa2f7"

        stats = t(
            "app.toolbar_stats",
            turns=self.session.user_turns(),
            think=think_part,
        ).lstrip()

        backend_name = self.session.active_backend_short_name
        bar = Text(" ")
        if self._conn_state == "connected":
            bar.append(t("app.conn_connected", name=backend_name), style="#9ece6a")
            bar.append(" · ")
        elif self._conn_state == "connecting":
            bar.append(t("app.conn_connecting", name=backend_name), style="#e0af68")
            bar.append(" · ")
        elif self._conn_state == "unconfigured":
            bar.append(f"○ {backend_name}", style="#e0af68")
            bar.append(" · ")
        elif self._conn_state == "offline":
            bar.append(t("app.conn_offline", name=backend_name), style="#f7768e")
            bar.append(" · ")
        bar.append(f"{gauge} {pct}%", style=gauge_style)
        bar.append(" · ")
        bar.append(stats)
        self.query_one("#status-bar", Static).update(bar)

    def _scroll_if_near_bottom(self, force: bool = False) -> None:
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        if force or scroll.scroll_y >= scroll.max_scroll_y - 4:
            scroll.scroll_end(animate=False)

    def _format_progress_text(self, frame: str) -> str:
        if not self._progress_stack:
            return ""
        _, label, started_at = self._progress_stack[-1]
        if started_at is not None:
            elapsed = time.monotonic() - started_at
            return f"{frame} {label} {elapsed:.1f}s"
        return f"{frame} {label}"

    def _sync_progress_bar(self) -> None:
        bar = self.query_one("#progress-bar", Static)
        if self._progress_stack:
            frame = _SPINNER_FRAMES[self._spinner_idx]
            bar.update(self._format_progress_text(frame))
            bar.styles.display = "block"
            self._ensure_spinner_running()
        else:
            bar.styles.display = "none"
            self._stop_spinner_if_idle()

    def _tick_spinner(self) -> None:
        self._spinner_idx = (self._spinner_idx + 1) % len(_SPINNER_FRAMES)
        frame = _SPINNER_FRAMES[self._spinner_idx]
        if self._progress_stack:
            self.query_one("#progress-bar", Static).update(self._format_progress_text(frame))
        for active in self._active_tools:
            box: Collapsible = active["box"]
            box.title = f"{frame} {t('tui.tool.running', name=active['label'])}"

    def _ensure_spinner_running(self) -> None:
        if self._spinner_timer is None:
            self._spinner_timer = self.set_interval(0.09, self._tick_spinner)

    def _stop_spinner_if_idle(self) -> None:
        if not self._progress_stack and not self._active_tools and self._spinner_timer is not None:
            self._spinner_timer.stop()
            self._spinner_timer = None

    def push_progress(self, label: str, *, track_elapsed: bool = False) -> int:
        self._progress_seq += 1
        token = self._progress_seq
        started_at = time.monotonic() if track_elapsed else None
        self._progress_stack.append((token, label, started_at))
        self._sync_progress_bar()
        return token

    def pop_progress(self, token: int) -> None:
        self._progress_stack = [item for item in self._progress_stack if item[0] != token]
        self._sync_progress_bar()

    def set_progress(self, label: str | None, *, track_elapsed: bool = False) -> None:
        self._progress_stack.clear()
        if label:
            self.push_progress(label, track_elapsed=track_elapsed)
        else:
            self._sync_progress_bar()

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
        frame = _SPINNER_FRAMES[self._spinner_idx]
        display_label = label or name
        body = Static(format_tool_payload(name, arguments), classes="tool-body")
        box = Collapsible(
            body,
            title=f"{frame} {t('tui.tool.running', name=display_label)}",
            collapsed=True,
            classes="tool-card",
        )
        scroll.mount(box)
        self._active_tools.append(
            {
                "name": name,
                "label": display_label,
                "arguments": arguments,
                "box": box,
                "body": body,
            }
        )
        self._ensure_spinner_running()
        self._scroll_if_near_bottom()

    def _pop_active_tool(self, name: str = "") -> dict[str, Any] | None:
        if not self._active_tools:
            return None
        if name:
            for idx, item in enumerate(self._active_tools):
                if item["name"] == name:
                    return self._active_tools.pop(idx)
        return self._active_tools.pop(0)

    def finish_tool_call(self, name: str, output: str, approved: bool) -> None:
        active = self._pop_active_tool(name)
        self._stop_spinner_if_idle()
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
        if not self._active_tools:
            self._stop_spinner_if_idle()
            return
        remaining = list(self._active_tools)
        self._active_tools.clear()
        for active in remaining:
            box: Collapsible = active["box"]
            body: Static = active["body"]
            label = active["label"]
            box.add_class("-denied")
            box.title = t("tui.tool.denied_title", name=label)
            body.update(format_tool_payload(active["name"], active["arguments"], denied=True))
        self._stop_spinner_if_idle()
        self._scroll_if_near_bottom()

    def show_transient_drawer(
        self, title: str, body: str, markdown: bool = False, markup: bool = False
    ) -> None:
        drawer = self.query_one("#transient-drawer", Vertical)
        self.query_one("#drawer-title", Static).update(title)
        self.query_one("#drawer-close-hint", Static).update(t("tui.drawer.close_hint"))
        dscroll = self.query_one("#drawer-scroll", VerticalScroll)
        dscroll.remove_children()
        if markdown:
            body_widget: Markdown | Static = Markdown(body)
        elif markup:
            body_widget = Static(body, markup=True)
        else:
            body_widget = Static(render_panel_body(body))
        dscroll.mount(body_widget)
        dscroll.scroll_home(animate=False)
        drawer.styles.display = "block"

    def dismiss_transient_drawer(self) -> bool:
        drawer = self.query_one("#transient-drawer", Vertical)
        if drawer.styles.display != "none":
            drawer.styles.display = "none"
            self._focus_input()
            return True
        return False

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
        if markdown:
            body_widget: Markdown | Static = Markdown(body)
        elif markup:
            body_widget = Static(body, markup=True)
        else:
            body_widget = Static(render_panel_body(body))
        card = Vertical(Static(title, classes="panel-title"), body_widget, classes="panel-card")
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
        active = self._pop_active_tool(tool_name)
        if active is not None:
            self._stop_spinner_if_idle()
            active["box"].add_class("-done")
            active["box"].title = t(
                "tui.tool.exported_title", name=active["label"], filename=file_path.name
            )
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        scroll.mount(ExportCardWidget(file_path, row_count=row_count))
        self._scroll_if_near_bottom(force=True)

    async def clear_chat_view(self) -> None:
        self._active_tools.clear()
        self._stop_spinner_if_idle()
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
                    speaker = self.session.assistant_name or "LAI"
                    header_txt = Text()
                    header_txt.append("● ", style="bold green")
                    header_txt.append(speaker, style="bold white")
                    container = Vertical(
                        Static(header_txt, classes="assistant-header"),
                        Markdown(content, classes="assistant-md")
                        if not self.session.raw_mode
                        else Static(content, classes="assistant-raw", markup=False),
                        classes="assistant-turn",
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
        msg.append("❯ ", style="bold #7aa2f7")
        if attachment_tags:
            for idx, tag in enumerate(attachment_tags):
                if idx > 0:
                    msg.append(" ")
                msg.append(tag, style="bold #7dcfff")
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
        header_txt = Text()
        header_txt.append("● ", style="bold green")
        header_txt.append(speaker, style="bold white")
        header = Static(header_txt, classes="assistant-header")
        answer_widget: Markdown | Static = (
            Static("", classes="assistant-raw", markup=False) if raw_mode else Markdown("", classes="assistant-md")
        )
        container = Vertical(header, answer_widget, classes="assistant-turn")
        await scroll.mount(container)
        self._scroll_if_near_bottom(force=True)
        return {
            "container": container,
            "answer": answer_widget,
            "thinking_box": None,
            "thinking_body": None,
            "expand_think": expand_think,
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
        widget = handle["answer"]
        widget.update(text)
        self._scroll_if_near_bottom()

    def finish_assistant_stream(self, handle: dict[str, Any], elapsed: float) -> None:
        handle["container"].mount(Static(f"{elapsed:.1f}s", classes="turn-elapsed"))
        self.refresh_status_bar()
        self._scroll_if_near_bottom()

    def action_toggle_latest_thinking(self) -> None:
        if len(self.screen_stack) > 1:
            return
        scroll = self.query_one("#chat-scroll", VerticalScroll)
        boxes = list(scroll.query(".thinking-box"))
        if boxes:
            latest = boxes[-1]
            latest.collapsed = not latest.collapsed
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
        if len(self.screen_stack) > 1:
            return
        suggest = self.query_one("#cmd-suggest", OptionList)
        if suggest.styles.display != "none":
            suggest.styles.display = "none"
            self.query_one("#chat-input", ChatComposer).focus()
            return
        if self.dismiss_transient_drawer():
            return
        if self._busy:
            self.engine.cancel()

    def action_handle_ctrl_c(self) -> None:
        if len(self.screen_stack) > 1:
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
                self._unmounted = True
                self.engine.cancel()
                self.ui_adapter.cancel_pending_modals()
                self.session.close()
                self.exit()
            else:
                self.session.should_exit = False
                self._focus_input()

        self.push_screen(ConfirmExitModal(), _on_confirm)

    def _update_command_suggestions(self, value: str) -> None:
        suggest = self.query_one("#cmd-suggest", OptionList)
        stripped = value.lstrip()
        if stripped.startswith("/") and "\n" not in stripped:
            matches = commands.complete(stripped, self.session.registry)
            if matches:
                suggest.clear_options()
                self._suggest_cmds = [cmd for cmd, _ in matches]
                col_w = min(28, max(10, max(len(cmd.strip()) for cmd, _ in matches)))
                for cmd, desc in matches:
                    suggest.add_option(
                        Option(
                            f"[bold #7aa2f7]{cmd.strip():<{col_w}}[/bold #7aa2f7]  [dim]{rich_escape(desc)}[/dim]"
                        )
                    )
                suggest.highlighted = 0
                suggest.styles.display = "block"
                return
        self._suggest_cmds = []
        suggest.styles.display = "none"

    @on(TextArea.Changed, "#chat-input")
    def _on_input_changed(self, event: TextArea.Changed) -> None:
        if self._suppress_next_suggest:
            self._suppress_next_suggest = False
            return
        self._update_command_suggestions(event.text_area.text)

    @on(OptionList.OptionSelected, "#cmd-suggest")
    def _on_suggest_selected(self, event: OptionList.OptionSelected) -> None:
        idx = event.option_index
        if 0 <= idx < len(self._suggest_cmds):
            cmd = self._suggest_cmds[idx]
            inp = self.query_one("#chat-input", ChatComposer)
            self.query_one("#cmd-suggest", OptionList).styles.display = "none"
            inp.set_text(cmd)
            inp.focus()
            if not cmd.endswith(" "):
                self._submit_text(cmd.strip())
                inp.set_text("")

    def handle_composer_nav(self, key: str) -> bool:
        """Intercept Up/Down/Tab in ChatComposer for command menu & input history."""
        inp = self.query_one("#chat-input", ChatComposer)
        suggest = self.query_one("#cmd-suggest", OptionList)
        if suggest.styles.display != "none" and self._suggest_cmds:
            if key == "down":
                suggest.action_cursor_down()
                return True
            if key == "up":
                suggest.action_cursor_up()
                return True
            if key == "tab":
                idx = suggest.highlighted or 0
                if 0 <= idx < len(self._suggest_cmds):
                    cmd = self._suggest_cmds[idx]
                    if cmd.endswith(" "):
                        # Advance straight into the next level of subcommand suggestions
                        inp.set_text(cmd)
                        self._update_command_suggestions(cmd)
                    else:
                        self._suppress_next_suggest = True
                        inp.set_text(cmd)
                        suggest.styles.display = "none"
                return True

        row = inp.cursor_location[0]
        last_row = max(0, inp.document.line_count - 1)
        if key == "up" and row == 0 and self._history:
            if self._hist_idx is None:
                self._hist_idx = len(self._history) - 1
            elif self._hist_idx > 0:
                self._hist_idx -= 1
            inp.set_text(self._history[self._hist_idx])
            return True
        if key == "down" and row == last_row and self._hist_idx is not None:
            if self._hist_idx < len(self._history) - 1:
                self._hist_idx += 1
                inp.set_text(self._history[self._hist_idx])
            else:
                self._hist_idx = None
                inp.set_text("")
            return True
        return False

    def on_key(self, event: Key) -> None:
        if len(self.screen_stack) > 1:
            return
        inp = self.query_one("#chat-input", ChatComposer)
        if not inp.has_focus:
            if event.is_printable and event.character:
                inp.focus()
                inp.insert(event.character)
                event.prevent_default()

    @on(ChatComposer.Submitted, "#chat-input")
    def _on_input_submitted(self, event: ChatComposer.Submitted) -> None:
        suggest = self.query_one("#cmd-suggest", OptionList)
        text = event.value.strip()
        if (
            suggest.styles.display != "none"
            and self._suggest_cmds
            and text.startswith("/")
            and "\n" not in text
        ):
            idx = suggest.highlighted or 0
            if 0 <= idx < len(self._suggest_cmds):
                chosen = self._suggest_cmds[idx]
                suggest.styles.display = "none"
                if chosen.endswith(" "):
                    event.composer.set_text(chosen)
                    self._update_command_suggestions(chosen)
                    return
                text = chosen.strip()

        suggest.styles.display = "none"
        event.composer.set_text("")
        if not text and not self.session.pending_attachments:
            return
        self._submit_text(text)

    def _submit_text(self, text: str) -> None:
        if self._busy:
            if text and commands.can_run_while_busy(text, self.session.registry):
                self._handle_readonly_command(text)
                return
            self.notify(t("tui.busy_notice"), severity="warning")
            return
        if text and not text.startswith("/"):
            self.dismiss_transient_drawer()
        self._busy = True
        if text:
            self._history.append(text)
            self._hist_idx = None
            append_input_history(self._hist_path, text)
        self._handle_submission(text)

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
