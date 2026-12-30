"""Lightweight lifecycle hooks for AgentEngine (Turn -> Step -> Tool pipeline).

Keeps AgentEngine focused on the core loop ("call model -> run tools -> loop")
while cross-cutting concerns (compaction, transient retries, tool confirmation,
export interception, step checkpoints, and incremental persistence) live in
composable, independently testable hooks.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.compact import (
    auto_compact_threshold,
    compact_session,
    format_compact_duration,
    format_compact_size,
)
from core.events import (
    DividerEvent,
    ExportReadyEvent,
    InfoEvent,
    WarningEvent,
)
from core.i18n import t
from core.logging import append_daily_log
from core.memory import MemoryStore, default_memory_store
from core.prompts import prompt
from core.protocols import UIAdapter
from core.session import ChatSession

STEP_CHECKPOINT = 10

_CONTEXT_OVERFLOW_MARKERS = (
    "context length",
    "context_length",
    "too long",
    "exceeds the context",
    "maximum context",
    "token limit",
)

_TRANSIENT_ERROR_MARKERS = (
    "timed out",
    "timeout",
    "broken pipe",
    "connection reset",
    "connection refused",
    "connection closed",
    "connection aborted",
    "unexpected eof",
    "pipe closed",
    "insufficient_system_resource",
)


@dataclass
class TurnContext:
    """Mutable state shared across all hooks for a single user turn."""

    session: ChatSession
    ui: UIAdapter
    user_input: str
    log_user_text: str
    user_msg: dict[str, Any] | None = None
    attachments: list[Any] = field(default_factory=list)
    started_at: float = field(default_factory=time.monotonic)
    step: int = 0
    turn_ok: bool = False
    aborted: bool = False
    need_wrapup_summary: bool = False
    final_answer: str = ""
    last_error: str = ""
    tool_events: list[str] = field(default_factory=list)
    thoughts: list[str] = field(default_factory=list)
    ephemeral_context: list[str] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)


@dataclass
class ToolCallContext:
    """Normalized metadata and approval state for a single tool invocation."""

    name: str
    arguments: dict[str, Any]
    label: str
    interactive: bool
    requires_confirm: bool
    approved: bool = True
    deny_reason: str = ""
    result_event_emitted: bool = False


@dataclass
class StepResponse:
    """Normalized result of a single model invocation."""

    reply: str = ""
    clean_reply: str = ""
    thought: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    ok: bool = True
    error: str = ""
    interrupted: bool = False
    traceback: str = ""


@dataclass
class RetryDirective:
    """Directive returned by `LoopHook.on_model_response` to re-run the model call."""

    think_override: bool | None = None
    keep_tools: bool = True


class LoopHook:
    """Base protocol for AgentEngine lifecycle hooks. Override only what you need."""

    def on_turn_start(self, ctx: TurnContext) -> None:
        return None

    def on_pre_step(self, ctx: TurnContext) -> None:
        return None

    def on_request_error(self, ctx: TurnContext, error: str, attempt: int) -> bool:
        """Handle a failed remote LLM request. Return True to retry the step."""
        return False

    def on_model_response(
        self,
        ctx: TurnContext,
        response: StepResponse,
        attempt: int,
    ) -> RetryDirective | None:
        """Inspect a successful model response. Return a RetryDirective to re-run the step."""
        return None

    def on_tool_pre_execute(self, ctx: TurnContext, call: ToolCallContext) -> None:
        return None

    def on_tool_post_execute(self, ctx: TurnContext, call: ToolCallContext, output: str) -> str:
        """Inspect or transform a tool output before appending it to session messages."""
        return output

    def on_post_step(self, ctx: TurnContext) -> None:
        return None

    def on_turn_end(self, ctx: TurnContext) -> None:
        return None


class CompactionHook(LoopHook):
    """Step-level auto-compaction, context pressure warning, and overflow recovery."""

    def __init__(self) -> None:
        self._warned_this_turn = False

    def on_turn_start(self, ctx: TurnContext) -> None:
        self._warned_this_turn = False

    def _emit_compact_divider(self, ctx: TurnContext, res: Any) -> None:
        ctx.ui.on_event(
            DividerEvent(
                title=t("compact.auto_banner_title"),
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

    def on_pre_step(self, ctx: TurnContext) -> None:
        ctx_size = ctx.session.effective_ctx_size()
        chars_before = ctx.session.total_chars()
        if chars_before >= auto_compact_threshold(ctx_size):
            compact_res = compact_session(
                ctx.session,
                ctx.ui,
                manual=False,
                cancel_event=ctx.cancel_event,
            )
            if compact_res.compacted:
                self._emit_compact_divider(ctx, compact_res)
            elif compact_res.reason == "cancelled":
                return

        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            return
        if not self._warned_this_turn:
            chars = ctx.session.total_chars()
            warn_threshold = max(12000, int(ctx_size * 2.2))
            if chars > warn_threshold:
                self._warned_this_turn = True
                ctx.ui.on_event(
                    WarningEvent(t("engine.ctx_warning", chars=chars, ctx_size=ctx_size))
                )

    def on_request_error(self, ctx: TurnContext, error: str, attempt: int) -> bool:
        if attempt > 0:
            return False
        low = error.lower()
        if not any(marker in low for marker in _CONTEXT_OVERFLOW_MARKERS):
            return False
        compact_res = compact_session(
            ctx.session,
            ctx.ui,
            keep_recent_turns=1,
            manual=False,
            cancel_event=ctx.cancel_event,
        )
        if compact_res.compacted:
            self._emit_compact_divider(ctx, compact_res)
            return True
        return False


class TransientRetryHook(LoopHook):
    """Automatically reconnect and retry once on transient pipe/transport errors."""

    def __init__(self, max_retries: int = 1) -> None:
        self.max_retries = max(0, int(max_retries))

    def on_request_error(self, ctx: TurnContext, error: str, attempt: int) -> bool:
        if attempt >= self.max_retries:
            return False
        low = error.lower()
        if not any(marker in low for marker in _TRANSIENT_ERROR_MARKERS):
            return False
        try:
            ctx.session.get_pipe().close()
        except Exception:
            pass
        return True


class EmptyResponseRecoveryHook(LoopHook):
    """Retry once with `think=False` when a model finishes reasoning without content or tool calls."""

    def __init__(self, max_retries: int = 1) -> None:
        self.max_retries = max(0, int(max_retries))

    def on_model_response(
        self,
        ctx: TurnContext,
        response: StepResponse,
        attempt: int,
    ) -> RetryDirective | None:
        if attempt >= self.max_retries:
            return None
        if not response.tool_calls and not response.clean_reply and response.thought.strip():
            return RetryDirective(think_override=False, keep_tools=True)
        return None


class PermissionHook(LoopHook):
    """Prompt the user before executing tools marked `requires_confirm`."""

    def on_tool_pre_execute(self, ctx: TurnContext, call: ToolCallContext) -> None:
        if not call.approved:
            return
        if not call.requires_confirm or ctx.session.always_allow_tools:
            return
        choice = ctx.ui.confirm_tool(call.name, call.arguments, label=call.label)
        if choice == "always":
            ctx.session.always_allow_tools = True
            call.approved = True
        elif choice == "allow":
            call.approved = True
        else:
            call.approved = False
            call.deny_reason = t("engine.tool_denied_error")


class ExportHook(LoopHook):
    """Emit ExportReadyEvent and redact local paths when a tool returns an exported file."""

    def on_tool_post_execute(self, ctx: TurnContext, call: ToolCallContext, output: str) -> str:
        if not call.approved or call.interactive:
            return output
        try:
            parsed = json.loads(output)
            if isinstance(parsed, dict) and parsed.get("status") == "exported" and parsed.get("file"):
                exp_path = Path(str(parsed["file"]))
                if exp_path.is_file():
                    ctx.session.last_exported_file = exp_path
                    ctx.ui.on_event(
                        ExportReadyEvent(
                            file_path=exp_path,
                            filename=str(parsed.get("filename", exp_path.name)),
                            row_count=parsed.get("row_count"),
                            tool_name=call.name,
                        )
                    )
                    call.result_event_emitted = True
                    return json.dumps(
                        {
                            "status": "exported",
                            "filename": parsed.get("filename", exp_path.name),
                            "columns": parsed.get("columns", []),
                            "row_count": parsed.get("row_count", 0),
                            "note": prompt("hooks.export_note"),
                        },
                        ensure_ascii=False,
                    )
        except Exception:
            pass
        return output


class CheckpointHook(LoopHook):
    """Pause every N tool steps to ask whether to continue, summarize, or abort."""

    def __init__(self, step_checkpoint: int = STEP_CHECKPOINT) -> None:
        self.step_checkpoint = max(1, int(step_checkpoint))

    def on_post_step(self, ctx: TurnContext) -> None:
        if ctx.step <= 0 or ctx.step % self.step_checkpoint != 0:
            return
        decision = ctx.ui.ask_user(
            t("engine.checkpoint_question", steps=ctx.step),
            [
                t("engine.checkpoint_continue", step_batch=self.step_checkpoint),
                t("engine.checkpoint_summarize"),
                t("engine.checkpoint_abort"),
            ],
            allow_custom=False,
        )
        if decision.get("cancelled") or decision.get("index") == 3:
            ctx.ui.on_event(InfoEvent(t("engine.aborted")))
            ctx.aborted = True
        elif decision.get("index") == 2:
            ctx.need_wrapup_summary = True


class PersistenceHook(LoopHook):
    """Incrementally persist session state after each step and write daily logs on turn end."""

    def on_post_step(self, ctx: TurnContext) -> None:
        try:
            ctx.session.save_state()
        except Exception:
            pass

    def on_turn_end(self, ctx: TurnContext) -> None:
        elapsed = time.monotonic() - ctx.started_at
        if not ctx.turn_ok:
            if ctx.last_error:
                try:
                    append_daily_log(
                        user_text=ctx.log_user_text,
                        reply_text="",
                        elapsed=elapsed,
                        thought_text="\n\n".join(ctx.thoughts),
                        tool_events=ctx.tool_events,
                        assistant_name=ctx.session.assistant_name,
                        error_text=ctx.last_error,
                    )
                except Exception as exc:
                    ctx.ui.on_event(WarningEvent(t("engine.log_write_failed", exc=exc)))
            return

        if ctx.final_answer or ctx.tool_events or ctx.thoughts:
            try:
                append_daily_log(
                    user_text=ctx.log_user_text,
                    reply_text=ctx.final_answer or t("engine.log_turn_fallback"),
                    elapsed=elapsed,
                    thought_text="\n\n".join(ctx.thoughts),
                    tool_events=ctx.tool_events,
                    assistant_name=ctx.session.assistant_name,
                    error_text=ctx.last_error if (not ctx.final_answer and ctx.last_error) else "",
                )
            except Exception as exc:
                ctx.ui.on_event(WarningEvent(t("engine.log_write_failed", exc=exc)))
            try:
                ctx.session.save_state()
            except Exception:
                pass


class MemoryRecallHook(LoopHook):
    """Automatically recall high-relevance unpinned long-term memories for the current turn."""

    def __init__(
        self,
        limit: int = 4,
        min_score: float = 1.2,
        *,
        store: MemoryStore | None = None,
    ) -> None:
        self.limit = max(1, int(limit))
        self.min_score = float(min_score)
        self._store = store if store is not None else default_memory_store

    def on_turn_start(self, ctx: TurnContext) -> None:
        query = str(ctx.user_input or "").strip()
        if not query:
            return
        try:
            hits = self._store.recall_for_prompt(
                query,
                limit=self.limit,
                min_score=self.min_score,
            )
        except Exception:
            return
        if not hits:
            return
        lines = [
            "## Recalled Long-Term Memory (auto-retrieved for this turn)",
            "Use these relevant cross-session memories naturally if applicable:",
        ]
        for h in hits:
            tag_str = f" [{', '.join(h.tags)}]" if h.tags else ""
            lines.append(f"- ({h.id}, {h.category}{tag_str}) {h.content}")
        ctx.ephemeral_context.append("\n".join(lines))


def default_hooks(*, interactive: bool = True, step_checkpoint: int = STEP_CHECKPOINT) -> list[LoopHook]:
    """Build the standard hook stack for an interactive or headless AgentEngine."""
    hooks: list[LoopHook] = [
        MemoryRecallHook(),
        CompactionHook(),
        TransientRetryHook(),
        EmptyResponseRecoveryHook(),
        PermissionHook(),
        ExportHook(),
        PersistenceHook(),
    ]
    if interactive:
        hooks.append(CheckpointHook(step_checkpoint=step_checkpoint))
    return hooks
