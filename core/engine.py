"""Core AgentEngine: thin, UI-agnostic Turn -> Step -> Tool Calling loop."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import re
import threading
import traceback
from typing import Any

from core.attachments import materialize_attachment
from core.events import (
    AttachmentsChangedEvent,
    ErrorEvent,
    ToolResultEvent,
    ToolStartEvent,
    WarningEvent,
)
from core.hooks import (
    LoopHook,
    RetryDirective,
    StepResponse,
    ToolCallContext,
    TurnContext,
    default_hooks,
)
from core.i18n import t
from core.logging import append_error_log
from core.prompts import prompt
from core.protocols import UIAdapter
from core.session import ChatSession

THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL)
TOOL_CALL_TAG_RE = re.compile(r"<tool_call>.*?</tool_call>\s*", re.DOTALL)
DEFAULT_MAX_PARALLEL_TOOLS = 4
MAX_REQUEST_RETRIES = 2
MAX_RESPONSE_RETRIES = 1


class AgentEngine:
    """Frontend-agnostic multi-turn conversation and tool-calling orchestrator.

    Drives the core loop ("call model -> run tools -> loop") while delegating
    cross-cutting concerns (compaction, transient retries, tool confirmation,
    export handling, checkpoints, persistence) to composable `LoopHook` plugins.
    """

    def __init__(
        self,
        session: ChatSession,
        ui: UIAdapter,
        *,
        hooks: list[LoopHook] | None = None,
        max_parallel_tools: int = DEFAULT_MAX_PARALLEL_TOOLS,
    ) -> None:
        self.session = session
        self.ui = ui
        self.hooks: list[LoopHook] = list(hooks) if hooks is not None else default_hooks()
        self.max_parallel_tools = max(1, int(max_parallel_tools))
        self._cancel_lock = threading.Lock()
        self._active_cancel: threading.Event | None = None
        # Bind the active UI adapter so interactive tools work with any frontend
        self.session.registry.bind_ui(ui)

    def cancel(self) -> bool:
        """Cooperatively cancel the active turn and abort any in-flight backend stream."""
        with self._cancel_lock:
            ev = self._active_cancel
        if ev is None:
            return False
        already = ev.is_set()
        ev.set()
        self.session.abort_active_stream()
        return not already

    def _build_request_messages(
        self, ephemeral_context: list[str] | None = None
    ) -> list[dict[str, Any]]:
        if not ephemeral_context:
            return self.session.messages
        extra = "\n\n---\n" + "\n\n".join(ephemeral_context)
        msgs = list(self.session.messages)
        if msgs and msgs[0].get("role") == "system":
            sys_msg = dict(msgs[0])
            sys_msg["content"] = str(sys_msg.get("content", "")) + extra
            msgs[0] = sys_msg
        else:
            msgs.insert(0, {"role": "system", "content": extra.lstrip("-\n ")})
        return msgs

    def _call_remote_once(
        self,
        tools: list[dict[str, Any]] | None,
        *,
        think_override: bool | None = None,
        cancel_event: threading.Event | None = None,
        ephemeral_context: list[str] | None = None,
    ) -> StepResponse:
        """Execute a single remote LLM stream call and return a normalized `StepResponse`."""
        if cancel_event is not None and cancel_event.is_set():
            msg = t("engine.interrupted")
            self.ui.on_event(WarningEvent(msg))
            return StepResponse(ok=False, error=msg, interrupted=True)

        pipe = self.session.get_pipe()
        payload: dict[str, Any] = {
            "cmd": "chat",
            "messages": self._build_request_messages(ephemeral_context),
            "think": self.session.think if think_override is None else think_override,
            "temperature": self.session.temperature,
            "max_tokens": self.session.max_tokens,
        }
        if tools:
            payload["tools"] = tools

        try:
            pipe.connect(progress_runner=self.ui.run_with_progress)
            if cancel_event is not None and cancel_event.is_set():
                msg = t("engine.interrupted")
                self.ui.on_event(WarningEvent(msg))
                return StepResponse(ok=False, error=msg, interrupted=True)
            events = pipe.stream_chat(payload, progress_runner=self.ui.run_with_progress)
            stream_errors: list[str] = []

            def _observe_stream():
                if cancel_event is not None and cancel_event.is_set():
                    return
                for ev in events:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    if ev.get("type") == "error":
                        msg = str(ev.get("message") or "").strip()
                        if msg:
                            stream_errors.append(msg)
                    yield ev

            reply, thought, calls, ok = self.ui.render_stream(
                _observe_stream(),
                expand_think=self.session.expand_think,
                raw_mode=self.session.raw_mode,
                assistant_name=self.session.assistant_name,
            )
            if cancel_event is not None and cancel_event.is_set():
                msg = t("engine.interrupted")
                self.ui.on_event(WarningEvent(msg))
                return StepResponse(reply=reply, thought=thought, ok=False, error=msg, interrupted=True)
            err_detail = "" if ok else (stream_errors[-1] if stream_errors else t("stream.remote_error"))
            clean_reply = THINK_BLOCK_RE.sub("", reply).strip()
            return StepResponse(
                reply=reply,
                clean_reply=clean_reply,
                thought=thought,
                tool_calls=calls,
                ok=ok,
                error=err_detail,
            )
        except KeyboardInterrupt:
            pipe.close()
            msg = t("engine.interrupted")
            self.ui.on_event(WarningEvent(msg))
            return StepResponse(ok=False, error=msg, interrupted=True)
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                msg = t("engine.interrupted")
                self.ui.on_event(WarningEvent(msg))
                return StepResponse(ok=False, error=msg, interrupted=True)
            err_msg = str(exc) or exc.__class__.__name__
            return StepResponse(ok=False, error=err_msg, traceback=traceback.format_exc())

    def _call_remote_with_recovery(
        self,
        ctx: TurnContext,
        tools: list[dict[str, Any]] | None,
        *,
        think_override: bool | None = None,
    ) -> StepResponse:
        """Call remote LLM and allow hooks (`on_request_error`) to recover and retry."""
        for attempt in range(MAX_REQUEST_RETRIES + 1):
            resp = self._call_remote_once(
                tools,
                think_override=think_override,
                cancel_event=ctx.cancel_event,
                ephemeral_context=ctx.ephemeral_context,
            )
            if resp.ok:
                return resp
            if resp.interrupted:
                ctx.aborted = True
                return resp

            recovered = False
            if attempt < MAX_REQUEST_RETRIES:
                for hook in self.hooks:
                    if hook.on_request_error(ctx, resp.error, attempt):
                        recovered = True
                        break
            if recovered:
                continue

            append_error_log("remote_call", resp.error, resp.traceback)
            self.ui.on_event(ErrorEvent(resp.error))
            return resp

        return StepResponse(ok=False, error=t("stream.remote_error"))

    def _call_model_with_hooks(
        self,
        ctx: TurnContext,
        tools: list[dict[str, Any]] | None,
    ) -> StepResponse:
        """Invoke the model and allow `LoopHook.on_model_response` to request a bounded retry."""
        eff_tools = tools
        think_override: bool | None = None
        last_resp = StepResponse(ok=False, error=t("stream.remote_error"))

        for attempt in range(MAX_RESPONSE_RETRIES + 1):
            resp = self._call_remote_with_recovery(
                ctx,
                eff_tools,
                think_override=think_override,
            )
            if resp.thought.strip():
                self.session.thinking_history.append(resp.thought.strip())
                ctx.thoughts.append(resp.thought.strip())
            last_resp = resp
            if not resp.ok or attempt >= MAX_RESPONSE_RETRIES:
                return resp

            directive: RetryDirective | None = None
            for hook in self.hooks:
                directive = hook.on_model_response(ctx, resp, attempt)
                if directive is not None:
                    break
            if directive is None:
                return resp

            think_override = directive.think_override
            eff_tools = tools if directive.keep_tools else None

        return last_resp

    def _prepare_user_turn(self, user_input: str) -> TurnContext | None:
        """Prepare attachments, append the user message, and build TurnContext."""
        self.session.ensure_current_date()
        raw_attachments = self.session.pop_pending_attachments()
        if raw_attachments:
            self.ui.on_event(AttachmentsChangedEvent(count=0))

        try:
            attachments = [materialize_attachment(a) for a in raw_attachments]
        except Exception as exc:
            if raw_attachments:
                self.session.pending_attachments[:0] = raw_attachments
                self.ui.on_event(AttachmentsChangedEvent(count=len(self.session.pending_attachments)))
            self.ui.on_event(ErrorEvent(str(exc)))
            return None

        # Prune raw base64 images and previous-turn reasoning from older turns
        for prev in self.session.messages:
            if prev.get("role") == "user" and prev.get("images"):
                prev.pop("images", None)
            elif prev.get("role") == "assistant" and prev.get("reasoning"):
                prev.pop("reasoning", None)

        image_atts = [a for a in attachments if a.kind == "image"]
        file_atts = [a for a in attachments if a.kind == "file"]
        path_atts = [a for a in attachments if a.kind == "path"]

        content_parts: list[str] = []
        for fa in file_atts:
            content_parts.append(
                prompt("engine.attachment_header", name=fa.name)
                + f"```\n{fa.text_content}\n```"
            )
        for pa in path_atts:
            content_parts.append(
                prompt(
                    "engine.attachment_path_header",
                    name=pa.name,
                    path=str(pa.path),
                    mime=pa.mime,
                    size=pa.size_label,
                )
            )
        prompt_text = user_input.strip()
        if not prompt_text and image_atts:
            prompt_text = t("attach.default_image_prompt")
        elif not prompt_text and (file_atts or path_atts):
            prompt_text = t("attach.default_file_prompt")
        if prompt_text:
            content_parts.append(prompt_text)

        # Close any dangling tool-result sequence left by a previously cancelled/interrupted turn
        if self.session.messages and self.session.messages[-1].get("role") == "tool":
            self.session.messages.append(
                {"role": "assistant", "content": "(previous turn interrupted)"}
            )

        user_msg: dict[str, Any] = {"role": "user", "content": "\n\n".join(content_parts)}
        if image_atts:
            user_msg["images"] = [a.image_b64 for a in image_atts]
        self.session.messages.append(user_msg)

        log_user_text = (
            " ".join(a.short_tag for a in attachments)
            + (f"\n\n{user_input.strip()}" if user_input.strip() else "")
        ).strip() or prompt_text

        return TurnContext(
            session=self.session,
            ui=self.ui,
            user_input=user_input,
            log_user_text=log_user_text,
            user_msg=user_msg,
            attachments=raw_attachments,
        )

    def run_turn(self, user_input: str) -> str:
        """Run a full user turn across one or more model + tool execution steps."""
        ctx = self._prepare_user_turn(user_input)
        if ctx is None:
            return ""
        with self._cancel_lock:
            self._active_cancel = ctx.cancel_event
        try:
            for hook in self.hooks:
                hook.on_turn_start(ctx)

            while not ctx.aborted and not ctx.need_wrapup_summary and not ctx.cancel_event.is_set():
                if not self._run_step(ctx):
                    break

            if ctx.turn_ok and ctx.need_wrapup_summary and not ctx.final_answer and not ctx.cancel_event.is_set():
                self._run_wrapup_summary(ctx)

            if not ctx.turn_ok:
                # First step failed before producing any state: roll back user turn and restore attachments
                if ctx.user_msg is not None and self.session.messages and self.session.messages[-1] is ctx.user_msg:
                    self.session.messages.pop()
                if ctx.attachments:
                    self.session.pending_attachments[:0] = ctx.attachments
                    self.ui.on_event(AttachmentsChangedEvent(count=len(self.session.pending_attachments)))

            for hook in self.hooks:
                hook.on_turn_end(ctx)

            return ctx.final_answer
        finally:
            with self._cancel_lock:
                if self._active_cancel is ctx.cancel_event:
                    self._active_cancel = None

    def _run_step(self, ctx: TurnContext) -> bool:
        """Execute a single Step (pre-step hooks -> model call -> tool batch -> post-step hooks).

        Returns True to continue looping into the next step, False to finish the turn.
        """
        for hook in self.hooks:
            hook.on_pre_step(ctx)

        current_tools = self.session.registry.ollama_tools()
        resp = self._call_model_with_hooks(ctx, current_tools or None)
        if not resp.ok:
            ctx.last_error = resp.error
            return False

        ctx.turn_ok = True
        if not resp.tool_calls:
            clean_reply = TOOL_CALL_TAG_RE.sub("", resp.clean_reply).strip()
            if clean_reply:
                self.session.messages.append({"role": "assistant", "content": clean_reply})
                ctx.final_answer = clean_reply
            return False

        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": resp.clean_reply,
            "tool_calls": resp.tool_calls,
        }
        if resp.thought.strip():
            assistant_msg["reasoning"] = resp.thought.strip()
        self.session.messages.append(assistant_msg)

        aborted = self._execute_tool_batch(ctx, resp.tool_calls)
        if aborted:
            ctx.aborted = True
            return False

        # Hot-reload LAI.md / AGENTS.md / MEMORY.md automatically if any tool modified them
        self.session.ensure_current_date()
        ctx.step += 1

        if ctx.cancel_event.is_set():
            ctx.aborted = True
            return False

        for hook in self.hooks:
            hook.on_post_step(ctx)

        return not ctx.aborted and not ctx.need_wrapup_summary

    def _run_wrapup_summary(self, ctx: TurnContext) -> None:
        """Request one final tool-free wrap-up summary after the user chooses Summarize."""
        wrapup_msg = {
            "role": "user",
            "content": prompt("engine.wrapup_prompt"),
        }
        self.session.messages.append(wrapup_msg)
        try:
            resp = self._call_remote_with_recovery(ctx, tools=None)
        finally:
            if self.session.messages and self.session.messages[-1] is wrapup_msg:
                self.session.messages.pop()
        if not resp.ok and resp.error:
            ctx.last_error = resp.error
        if resp.ok:
            clean_reply = TOOL_CALL_TAG_RE.sub("", resp.clean_reply).strip()
            if resp.thought.strip():
                self.session.thinking_history.append(resp.thought.strip())
                ctx.thoughts.append(resp.thought.strip())
            if clean_reply:
                self.session.messages.append({"role": "assistant", "content": clean_reply})
                ctx.final_answer = clean_reply

    def _parse_tool_call(self, call: dict[str, Any]) -> ToolCallContext:
        fn = call.get("function", {})
        fn_name = str(fn.get("name", ""))
        fn_args = fn.get("arguments") or {}
        if isinstance(fn_args, str):
            try:
                fn_args = json.loads(fn_args)
            except json.JSONDecodeError:
                fn_args = {}
        if not isinstance(fn_args, dict):
            fn_args = {}

        tool_spec = self.session.registry.get_tool(fn_name)
        tool_label = self.session.registry.tool_display_name(fn_name, fn_args)
        is_interactive = bool(tool_spec and tool_spec.interactive)
        requires_confirm = tool_spec is None or tool_spec.requires_confirm
        return ToolCallContext(
            name=fn_name,
            arguments=fn_args,
            label=tool_label,
            interactive=is_interactive,
            requires_confirm=requires_confirm,
        )

    def _execute_tool_batch(
        self,
        ctx: TurnContext,
        tool_calls: list[dict[str, Any]],
    ) -> bool:
        """Run pre-execute hooks sequentially, execute approved non-interactive tools in parallel,
        and apply post-execute hooks in original call order.
        """
        parsed_calls = [self._parse_tool_call(raw) for raw in tool_calls]

        def _append_cancelled_tool_results(start_idx: int = 0) -> None:
            """Ensure every tool_call in the assistant message gets a matching tool response."""
            cancelled_payload = json.dumps({"error": "cancelled"}, ensure_ascii=False)
            for rem in parsed_calls[start_idx:]:
                self.session.messages.append(
                    {
                        "role": "tool",
                        "tool_name": rem.name,
                        "content": cancelled_payload,
                    }
                )

        # Phase 1: Announce tool starts and run pre-execute hooks (e.g. confirmation prompts) sequentially
        for call_ctx in parsed_calls:
            if ctx.cancel_event.is_set():
                _append_cancelled_tool_results(0)
                return True
            self.ui.on_event(
                ToolStartEvent(
                    name=call_ctx.name,
                    arguments=call_ctx.arguments,
                    interactive=call_ctx.interactive,
                    label=call_ctx.label,
                )
            )
            for hook in self.hooks:
                hook.on_tool_pre_execute(ctx, call_ctx)

        # Phase 2: Execute approved non-interactive tools.
        # Only run in parallel when every call in the batch is a safe read-only tool
        # (requires_confirm=False, non-interactive, and not `load_skill` which mutates registry state).
        raw_outputs: list[str | None] = [None] * len(parsed_calls)
        non_interactive_indices = [
            idx
            for idx, c in enumerate(parsed_calls)
            if c.approved and not c.interactive
        ]
        can_parallel = (
            self.max_parallel_tools > 1
            and len(non_interactive_indices) > 1
            and all(
                not c.requires_confirm and not c.interactive and c.name != "load_skill"
                for c in parsed_calls
            )
        )

        if can_parallel:
            workers = min(self.max_parallel_tools, len(non_interactive_indices))
            labels = ", ".join(parsed_calls[i].label for i in non_interactive_indices[:3])
            if len(non_interactive_indices) > 3:
                labels += f" (+{len(non_interactive_indices) - 3})"

            def _run_parallel() -> dict[int, str]:
                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="lai-tool") as pool:
                    futures = {
                        idx: pool.submit(
                            self.session.registry.execute,
                            parsed_calls[idx].name,
                            parsed_calls[idx].arguments,
                        )
                        for idx in non_interactive_indices
                    }
                    return {idx: fut.result() for idx, fut in futures.items()}

            results_map = self.ui.run_with_progress(
                t("engine.running_tool", name=labels),
                _run_parallel,
            )
            for idx, out in results_map.items():
                raw_outputs[idx] = out
        else:
            for idx in non_interactive_indices:
                if ctx.cancel_event.is_set():
                    _append_cancelled_tool_results(0)
                    return True
                c = parsed_calls[idx]
                raw_outputs[idx] = self.ui.run_with_progress(
                    t("engine.running_tool", name=c.label),
                    lambda n=c.name, a=c.arguments: self.session.registry.execute(n, a),
                )

        # Phase 3: Run interactive tools sequentially, invoke post-execute hooks, and record messages in order
        for idx, call_ctx in enumerate(parsed_calls):
            if ctx.cancel_event.is_set():
                _append_cancelled_tool_results(idx)
                return True
            args_pretty = json.dumps(call_ctx.arguments, ensure_ascii=False)
            if call_ctx.approved:
                if call_ctx.interactive:
                    tool_output = self.session.registry.execute(call_ctx.name, call_ctx.arguments)
                else:
                    tool_output = raw_outputs[idx] or ""

                for hook in self.hooks:
                    tool_output = hook.on_tool_post_execute(ctx, call_ctx, tool_output)

                if not call_ctx.interactive and not call_ctx.result_event_emitted:
                    self.ui.on_event(
                        ToolResultEvent(
                            name=call_ctx.name,
                            output=tool_output,
                            approved=True,
                            interactive=False,
                        )
                    )
                    call_ctx.result_event_emitted = True

                ctx.tool_events.append(
                    t("engine.tool_log_returned", name=call_ctx.name, args=args_pretty, chars=len(tool_output))
                )
            else:
                reason = call_ctx.deny_reason or t("engine.tool_denied_error")
                tool_output = json.dumps({"error": reason}, ensure_ascii=False)
                self.ui.on_event(
                    ToolResultEvent(
                        name=call_ctx.name,
                        output=tool_output,
                        approved=False,
                        interactive=call_ctx.interactive,
                    )
                )
                ctx.tool_events.append(
                    t("engine.tool_log_denied", name=call_ctx.name, args=args_pretty)
                )

            self.session.messages.append(
                {
                    "role": "tool",
                    "tool_name": call_ctx.name,
                    "content": tool_output,
                }
            )

            if call_ctx.interactive and call_ctx.approved:
                try:
                    parsed = json.loads(tool_output)
                    if isinstance(parsed, dict) and (
                        parsed.get("cancelled") is True or parsed.get("status") == "cancelled"
                    ):
                        _append_cancelled_tool_results(idx + 1)
                        return True
                except Exception:
                    pass

        return False
