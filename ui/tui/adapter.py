"""Textual UIAdapter implementation bridging background AgentEngine threads to Textual widgets."""

from __future__ import annotations

import inspect
import threading
import time
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, TypeVar

from textual.css.query import NoMatches

from core.events import (
    AttachmentsChangedEvent,
    ClearViewEvent,
    DividerEvent,
    ErrorEvent,
    ExportReadyEvent,
    InfoEvent,
    LanguageChangedEvent,
    ModelChangedEvent,
    PanelEvent,
    SessionResumedEvent,
    ThinkingEvent,
    ToolResultEvent,
    ToolStartEvent,
    WarningEvent,
)
from core.i18n import t
from core.protocols import UIAdapter
from ui.tui.modals import AskUserModal, ConfirmToolModal, FormModal

if TYPE_CHECKING:
    from ui.tui.app import LaiTuiApp

T = TypeVar("T")


class _StreamRenderer:
    """Encapsulates incremental UI updates for a single assistant response stream."""

    def __init__(
        self,
        adapter: TextualUIAdapter,
        *,
        expand_think: bool,
        raw_mode: bool,
        speaker: str,
    ) -> None:
        self._adapter = adapter
        self._app = adapter._app
        self._expand_think = expand_think
        self._raw_mode = raw_mode
        self._speaker = speaker
        self._think_chunks: list[str] = []
        self._answer_chunks: list[str] = []
        self._tool_calls: list[dict[str, Any]] = []
        self._started_at = time.monotonic()
        self._think_done_at: float | None = None
        self._last_refresh = 0.0
        self._handle: dict[str, Any] | None = None
        self._aborted = False
        self._finished = False
        self._handlers: dict[str, Callable[[dict[str, Any]], None]] = {
            "thinking": self._on_thinking,
            "content": self._on_content,
            "tool_calls": self._on_tool_calls,
            "error": self._on_error,
            "done": self._on_done,
        }

    def _ensure_started(self) -> dict[str, Any]:
        if self._handle is None:
            self._handle = self._adapter._call_ui(
                self._app.begin_assistant_stream,
                self._expand_think,
                self._raw_mode,
                self._speaker,
            )
        return self._handle

    def _on_thinking(self, ev: dict[str, Any]) -> None:
        self._think_chunks.append(str(ev.get("text", "")))
        now = time.monotonic()
        if now - self._last_refresh < 0.12:
            return
        t_text = "".join(self._think_chunks)
        handle = self._ensure_started()
        self._adapter._call_ui(
            self._app.update_stream_thinking,
            handle,
            t("stream.thought_title", sec=now - self._started_at, chars=len(t_text)),
            t_text,
        )
        self._last_refresh = now

    def _on_content(self, ev: dict[str, Any]) -> None:
        delta = str(ev.get("text", ""))
        if not delta:
            return
        if self._think_chunks and self._think_done_at is None:
            self._think_done_at = time.monotonic() - self._started_at
        was_unstarted = self._handle is None
        handle = self._ensure_started()
        if was_unstarted and self._think_chunks:
            t_text = "".join(self._think_chunks).strip()
            t_sec = self._think_done_at or (time.monotonic() - self._started_at)
            self._adapter._call_ui(
                self._app.update_stream_thinking,
                handle,
                t("stream.thought_title", sec=t_sec, chars=len(t_text)),
                t_text,
            )
        self._answer_chunks.append(delta)
        now = time.monotonic()
        if now - self._last_refresh >= 0.08:
            self._adapter._call_ui(
                self._app.update_stream_answer,
                handle,
                "".join(self._answer_chunks),
                self._raw_mode,
            )
            self._last_refresh = now

    def _on_tool_calls(self, ev: dict[str, Any]) -> None:
        self._tool_calls.extend(ev.get("calls") or [])

    def _on_error(self, _ev: dict[str, Any]) -> None:
        self._aborted = True

    def _on_done(self, _ev: dict[str, Any]) -> None:
        self._finished = True

    def consume(
        self, events: Iterator[dict[str, Any]]
    ) -> tuple[str, str, list[dict[str, Any]], bool]:
        progress_token = self._adapter._call_ui(
            self._app.push_progress,
            t("stream.working_plain"),
            track_elapsed=True,
        )
        try:
            for ev in events:
                handler = self._handlers.get(str(ev.get("type", "")))
                if handler is not None:
                    handler(ev)
                if self._aborted:
                    return "", "", [], False
                if self._finished:
                    break
        finally:
            self._adapter._call_ui(self._app.pop_progress, progress_token)

        think_text = "".join(self._think_chunks).strip()
        answer_text = "".join(self._answer_chunks)
        total_sec = time.monotonic() - self._started_at

        if self._handle is None and (think_text or answer_text):
            self._ensure_started()

        if self._handle is not None:
            if think_text:
                t_sec = self._think_done_at if self._think_done_at is not None else total_sec
                # Expand thinking when no answer or tool call was emitted so nothing is hidden
                auto_expand = (not answer_text.strip()) and (not self._tool_calls)
                self._adapter._call_ui(
                    self._app.update_stream_thinking,
                    self._handle,
                    t("stream.thought_title", sec=t_sec, chars=len(think_text)),
                    think_text,
                    force_expand=auto_expand,
                )
            if answer_text:
                self._adapter._call_ui(
                    self._app.update_stream_answer,
                    self._handle,
                    answer_text,
                    self._raw_mode,
                )
            self._adapter._call_ui(self._app.finish_assistant_stream, self._handle, total_sec)

        return answer_text, think_text, self._tool_calls, True


class TextualUIAdapter(UIAdapter):
    """Thread-safe implementation of core.protocols.UIAdapter for Textual."""

    def __init__(self, app: LaiTuiApp) -> None:
        self._app = app
        self._modal_lock = threading.Lock()
        self._pending_modals: set[threading.Event] = set()
        self._event_handlers: dict[type, Callable[[Any], None]] = {
            InfoEvent: lambda e: self._call_ui(self._app.append_status_line, e.message, "event-info"),
            WarningEvent: lambda e: self._call_ui(self._app.append_status_line, f"⚠ {e.message}", "event-warn"),
            ErrorEvent: lambda e: self._call_ui(self._app.append_status_line, f"✖ {e.message}", "event-err"),
            ToolStartEvent: self._on_tool_start,
            ToolResultEvent: self._on_tool_result,
            ExportReadyEvent: lambda e: self._call_ui(
                self._app.append_export_card, e.file_path, e.row_count, e.tool_name
            ),
            PanelEvent: lambda e: self._call_ui(
                self._app.append_panel_card, e.title, e.body, e.markdown, e.markup, e.transient
            ),
            DividerEvent: lambda e: self._call_ui(self._app.append_divider_banner, e.title, e.subtitle),
            ThinkingEvent: lambda e: self._call_ui(self._app.append_thinking_card, e.title, e.content, False),
            ClearViewEvent: lambda _e: self._call_ui(self._app.clear_chat_view),
            LanguageChangedEvent: lambda _e: self._call_ui(self._app.refresh_localized_chrome),
            AttachmentsChangedEvent: lambda _e: self._call_ui(self._app.refresh_attachment_bar),
            SessionResumedEvent: lambda _e: self._call_ui(self._app.replay_session_messages),
            ModelChangedEvent: lambda _e: self._call_ui(self._app.refresh_status_bar),
        }

    def _on_tool_start(self, event: ToolStartEvent) -> None:
        if not event.interactive:
            self._call_ui(
                self._app.append_tool_start,
                event.name,
                event.arguments,
                event.label or event.name,
            )

    def _on_tool_result(self, event: ToolResultEvent) -> None:
        if not event.interactive:
            self._call_ui(self._app.finish_tool_call, event.name, event.output, event.approved)

    def _call_ui(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if getattr(self._app, "_unmounted", False) or not getattr(self._app, "is_mounted", True):
            return None
        if threading.get_ident() == self._app.ui_thread_id:
            if inspect.iscoroutinefunction(fn):
                self._app.call_later(fn, *args, **kwargs)
                return None
            try:
                return fn(*args, **kwargs)
            except NoMatches:
                return None
        try:
            return self._app.call_from_thread(fn, *args, **kwargs)
        except (RuntimeError, NoMatches):
            return None

    def cancel_pending_modals(self) -> None:
        """Unblock any worker threads waiting on modal dialogs (e.g. during app exit)."""
        with self._modal_lock:
            waiters = list(self._pending_modals)
            self._pending_modals.clear()
        for ev in waiters:
            ev.set()

    def _show_modal(self, modal: Any) -> Any:
        if getattr(self._app, "_unmounted", False):
            return None
        done = threading.Event()
        result_box: dict[str, Any] = {}

        def _on_dismiss(value: Any) -> None:
            result_box["value"] = value
            done.set()

        with self._modal_lock:
            self._pending_modals.add(done)
        try:
            if getattr(self._app, "_unmounted", False):
                return None
            if threading.get_ident() == self._app.ui_thread_id:
                raise RuntimeError("Modal dialogs must be invoked from a worker thread.")
            try:
                self._app.call_from_thread(self._app.push_screen, modal, _on_dismiss)
            except RuntimeError:
                return None
            done.wait()
            return result_box.get("value")
        finally:
            with self._modal_lock:
                self._pending_modals.discard(done)

    def on_event(self, event: Any) -> None:
        handler = self._event_handlers.get(type(event))
        if handler is not None:
            handler(event)

    def run_with_progress(self, label: str, fn: Callable[[], T]) -> T:
        token = self._call_ui(self._app.push_progress, label, track_elapsed=True)
        try:
            return fn()
        finally:
            self._call_ui(self._app.pop_progress, token)

    def render_stream(
        self,
        events: Iterator[dict[str, Any]],
        *,
        expand_think: bool = False,
        raw_mode: bool = False,
        assistant_name: str = "LAI",
    ) -> tuple[str, str, list[dict[str, Any]], bool]:
        renderer = _StreamRenderer(
            self,
            expand_think=expand_think,
            raw_mode=raw_mode,
            speaker=assistant_name or "LAI",
        )
        return renderer.consume(events)

    def confirm_tool(self, name: str, arguments: dict[str, Any], label: str = "") -> str:
        res = self._show_modal(ConfirmToolModal(name, arguments, label=label))
        return res if res in ("allow", "always", "deny") else "deny"

    def ask_user(
        self,
        question: str,
        options: list[str] | None = None,
        allow_custom: bool = True,
    ) -> dict[str, Any]:
        res = self._show_modal(AskUserModal(question, options=options, allow_custom=allow_custom))
        return res if isinstance(res, dict) else {"cancelled": True}

    def prompt_form(
        self,
        title: str,
        fields: list[dict[str, Any]],
        submit_label: str = "",
    ) -> dict[str, str] | None:
        res = self._show_modal(FormModal(title=title, fields=fields, submit_label=submit_label))
        return res if isinstance(res, dict) else None
