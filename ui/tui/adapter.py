"""Textual UIAdapter implementation bridging background AgentEngine threads to Textual widgets."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, TypeVar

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


class TextualUIAdapter(UIAdapter):
    """Thread-safe implementation of core.protocols.UIAdapter for Textual."""

    def __init__(self, app: LaiTuiApp) -> None:
        self._app = app
        self._modal_lock = threading.Lock()
        self._pending_modals: set[threading.Event] = set()

    def _call_ui(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if getattr(self._app, "_unmounted", False):
            return None
        if threading.get_ident() == self._app.ui_thread_id:
            return fn(*args, **kwargs)
        try:
            return self._app.call_from_thread(fn, *args, **kwargs)
        except RuntimeError:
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
                self._app.push_screen(modal, _on_dismiss)
            else:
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
        if isinstance(event, InfoEvent):
            self._call_ui(self._app.append_status_line, event.message, "event-info")
        elif isinstance(event, WarningEvent):
            self._call_ui(self._app.append_status_line, f"⚠ {event.message}", "event-warn")
        elif isinstance(event, ErrorEvent):
            self._call_ui(self._app.append_status_line, f"✖ {event.message}", "event-err")
        elif isinstance(event, ToolStartEvent):
            if event.interactive:
                return
            self._call_ui(
                self._app.append_tool_start,
                event.name,
                event.arguments,
                event.label or event.name,
            )
        elif isinstance(event, ToolResultEvent):
            if event.interactive:
                return
            self._call_ui(self._app.finish_tool_call, event.name, event.output, event.approved)
        elif isinstance(event, ExportReadyEvent):
            self._call_ui(
                self._app.append_export_card,
                event.file_path,
                event.row_count,
                event.tool_name,
            )
        elif isinstance(event, PanelEvent):
            self._call_ui(
                self._app.append_panel_card,
                event.title,
                event.body,
                event.markdown,
                event.markup,
                event.transient,
            )
        elif isinstance(event, DividerEvent):
            self._call_ui(self._app.append_divider_banner, event.title, event.subtitle)
        elif isinstance(event, ThinkingEvent):
            self._call_ui(self._app.append_thinking_card, event.title, event.content, False)
        elif isinstance(event, ClearViewEvent):
            self._call_ui(self._app.clear_chat_view)
        elif isinstance(event, LanguageChangedEvent):
            self._call_ui(self._app.refresh_localized_chrome)
        elif isinstance(event, AttachmentsChangedEvent):
            self._call_ui(self._app.refresh_attachment_bar)
        elif isinstance(event, SessionResumedEvent):
            self._call_ui(self._app.replay_session_messages)
        elif isinstance(event, ModelChangedEvent):
            self._call_ui(self._app.refresh_status_bar)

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
        speaker = assistant_name or "LAI"
        think_chunks: list[str] = []
        answer_chunks: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        t_start = time.monotonic()
        think_done_at: float | None = None
        last_refresh = 0.0

        progress_token = self._call_ui(
            self._app.push_progress,
            t("stream.working_plain"),
            track_elapsed=True,
        )
        stream_handle: dict[str, Any] | None = None

        try:
            for ev in events:
                etype = ev.get("type")
                if etype == "thinking":
                    think_chunks.append(str(ev.get("text", "")))
                    now = time.monotonic()
                    if now - last_refresh >= 0.12:
                        elapsed = now - t_start
                        t_text = "".join(think_chunks)
                        if stream_handle is None:
                            stream_handle = self._call_ui(
                                self._app.begin_assistant_stream,
                                expand_think,
                                raw_mode,
                                speaker,
                            )
                        self._call_ui(
                            self._app.update_stream_thinking,
                            stream_handle,
                            t("stream.thought_title", sec=elapsed, chars=len(t_text)),
                            t_text,
                        )
                        last_refresh = now
                elif etype == "content":
                    delta = str(ev.get("text", ""))
                    if not delta:
                        continue
                    if think_chunks and think_done_at is None:
                        think_done_at = time.monotonic() - t_start
                    if stream_handle is None:
                        stream_handle = self._call_ui(
                            self._app.begin_assistant_stream,
                            expand_think,
                            raw_mode,
                            speaker,
                        )
                        if think_chunks:
                            t_text = "".join(think_chunks).strip()
                            t_sec = think_done_at or (time.monotonic() - t_start)
                            self._call_ui(
                                self._app.update_stream_thinking,
                                stream_handle,
                                t("stream.thought_title", sec=t_sec, chars=len(t_text)),
                                t_text,
                            )
                    answer_chunks.append(delta)
                    now = time.monotonic()
                    if now - last_refresh >= 0.08:
                        self._call_ui(
                            self._app.update_stream_answer,
                            stream_handle,
                            "".join(answer_chunks),
                            raw_mode,
                        )
                        last_refresh = now
                elif etype == "tool_calls":
                    tool_calls.extend(ev.get("calls") or [])
                elif etype == "error":
                    return "", "", [], False
                elif etype == "done":
                    break
        finally:
            self._call_ui(self._app.pop_progress, progress_token)

        think_text = "".join(think_chunks).strip()
        answer_text = "".join(answer_chunks)
        total_sec = time.monotonic() - t_start

        if stream_handle is None and (think_text or answer_text):
            stream_handle = self._call_ui(
                self._app.begin_assistant_stream, expand_think, raw_mode, speaker
            )

        if stream_handle is not None:
            if think_text:
                t_sec = think_done_at if think_done_at is not None else total_sec
                # If the model finished without emitting answer text or tool calls, expand thinking so nothing is hidden
                auto_expand = (not answer_text.strip()) and (not tool_calls)
                self._call_ui(
                    self._app.update_stream_thinking,
                    stream_handle,
                    t("stream.thought_title", sec=t_sec, chars=len(think_text)),
                    think_text,
                    force_expand=auto_expand,
                )
            if answer_text:
                self._call_ui(
                    self._app.update_stream_answer,
                    stream_handle,
                    answer_text,
                    raw_mode,
                )
            self._call_ui(self._app.finish_assistant_stream, stream_handle, total_sec)

        return answer_text, think_text, tool_calls, True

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
