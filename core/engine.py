"""Core AgentEngine: UI-agnostic multi-step Tool Calling loop."""

from __future__ import annotations

import json
import re
import time
import traceback
from pathlib import Path
from typing import Any

import config
from core.compact import auto_compact_threshold, compact_session
from core.events import (
    AttachmentsChangedEvent,
    ErrorEvent,
    ExportReadyEvent,
    InfoEvent,
    ToolResultEvent,
    ToolStartEvent,
    WarningEvent,
)
from core.i18n import t
from core.protocols import UIAdapter
from core.session import ChatSession, append_daily_log, append_error_log

STEP_CHECKPOINT = 10
THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL)
TOOL_CALL_TAG_RE = re.compile(r"<tool_call>.*?</tool_call>\s*", re.DOTALL)


class AgentEngine:
    """Frontend-agnostic multi-turn conversation and tool-calling orchestrator."""

    def __init__(self, session: ChatSession, ui: UIAdapter) -> None:
        self.session = session
        self.ui = ui
        # Bind the active UI adapter so interactive tools work with any frontend
        self.session.registry.bind_ui(ui)

    def _call_remote(
        self,
        tools: list[dict[str, Any]] | None,
        *,
        think_override: bool | None = None,
    ) -> tuple[str, str, list[dict[str, Any]], bool, str]:
        pipe = self.session.get_pipe()
        payload: dict[str, Any] = {
            "cmd": "chat",
            "messages": self.session.messages,
            "think": self.session.think if think_override is None else think_override,
            "temperature": self.session.temperature,
            "max_tokens": self.session.max_tokens,
        }
        if tools:
            payload["tools"] = tools

        try:
            pipe.connect(progress_runner=self.ui.run_with_progress)
            events = pipe.stream_chat(payload, progress_runner=self.ui.run_with_progress)
            reply, thought, calls, ok = self.ui.render_stream(
                events,
                expand_think=self.session.expand_think,
                raw_mode=self.session.raw_mode,
                assistant_name=self.session.assistant_name,
            )
            return reply, thought, calls, ok, ("" if ok else t("stream.remote_error"))
        except KeyboardInterrupt:
            pipe.close()
            msg = t("engine.interrupted")
            self.ui.on_event(WarningEvent(msg))
            return "", "", [], False, msg
        except Exception as exc:
            err_msg = str(exc) or exc.__class__.__name__
            append_error_log("remote_call", err_msg, traceback.format_exc())
            self.ui.on_event(ErrorEvent(err_msg))
            return "", "", [], False, err_msg

    def run_turn(self, user_input: str) -> str:
        """Run a full user turn (including multimodal attachments and multi-step tool calls)."""
        self.session.ensure_current_date()
        attachments = self.session.pop_pending_attachments()
        if attachments:
            self.ui.on_event(AttachmentsChangedEvent(count=0))

        # Prune raw base64 images from older user turns so they are not re-uploaded every turn
        for prev in self.session.messages:
            if prev.get("role") == "user" and prev.get("images"):
                prev.pop("images", None)

        image_atts = [a for a in attachments if a.kind == "image"]
        file_atts = [a for a in attachments if a.kind == "file"]

        content_parts: list[str] = []
        for fa in file_atts:
            content_parts.append(
                f"【用户附加的本地文本文件：`{fa.name}`】\n"
                "（请直接基于下方文件内容回答用户的请求，不要误加载无关的外部技能。）\n\n"
                f"```\n{fa.text_content}\n```"
            )
        prompt_text = user_input.strip()
        if not prompt_text and image_atts:
            prompt_text = t("attach.default_image_prompt")
        elif not prompt_text and file_atts:
            prompt_text = t("attach.default_file_prompt")
        if prompt_text:
            content_parts.append(prompt_text)

        # Auto-compact older history before appending the new user turn so the
        # incoming message and recent turns stay intact while avoiding 16K truncation.
        chars_before = self.session.total_chars()
        if chars_before >= auto_compact_threshold(config.CTX_SIZE):
            compact_res = compact_session(self.session, self.ui, manual=False)
            if compact_res.compacted:
                self.ui.on_event(
                    InfoEvent(
                        t(
                            "compact.auto_done",
                            count=compact_res.compacted_messages,
                            before=compact_res.before_chars,
                            after=compact_res.after_chars,
                        )
                    )
                )

        user_msg: dict[str, Any] = {"role": "user", "content": "\n\n".join(content_parts)}
        if image_atts:
            user_msg["images"] = [a.image_b64 for a in image_atts]
        self.session.messages.append(user_msg)

        log_user_text = (
            " ".join(a.short_tag for a in attachments)
            + (f"\n\n{user_input.strip()}" if user_input.strip() else "")
        ).strip() or prompt_text

        chars = self.session.total_chars()
        warn_threshold = max(12000, int(config.CTX_SIZE * 2.2))
        if chars > warn_threshold:
            self.ui.on_event(
                WarningEvent(t("engine.ctx_warning", chars=chars, ctx_size=config.CTX_SIZE))
            )

        turn_ok = False
        need_wrapup_summary = False
        turn_start = time.monotonic()
        turn_tool_events: list[str] = []
        turn_thoughts: list[str] = []
        final_answer = ""
        last_error = ""
        tool_step_count = 0

        while True:
            current_tools = self.session.registry.ollama_tools()
            reply, thought_text, tool_calls, ok, err_msg = self._call_remote(current_tools or None)
            if not ok:
                last_error = err_msg
                break

            turn_ok = True
            clean_reply = THINK_BLOCK_RE.sub("", reply).strip()
            if thought_text.strip():
                self.session.thinking_history.append(thought_text.strip())
                turn_thoughts.append(thought_text.strip())

            # Natural termination: finish once the model emits no tool calls
            if not tool_calls:
                if clean_reply:
                    self.session.messages.append({"role": "assistant", "content": clean_reply})
                    final_answer = clean_reply
                elif thought_text.strip():
                    # Some thinking models omit </think> after long tool loops and leave content empty.
                    # Run one fast think=False finalization so the user gets a real reply and
                    # session.messages never stays dangling on a tool message.
                    reply2, _, _, ok2, err2 = self._call_remote(tools=None, think_override=False)
                    if ok2:
                        clean2 = TOOL_CALL_TAG_RE.sub("", THINK_BLOCK_RE.sub("", reply2)).strip()
                        if clean2:
                            self.session.messages.append({"role": "assistant", "content": clean2})
                            final_answer = clean2
                    elif err2:
                        last_error = err2
                break

            self.session.messages.append(
                {
                    "role": "assistant",
                    "content": clean_reply,
                    "tool_calls": tool_calls,
                }
            )
            aborted = self._execute_tool_calls(tool_calls, turn_tool_events)
            if aborted:
                break

            tool_step_count += 1
            if tool_step_count % STEP_CHECKPOINT == 0:
                decision = self.ui.ask_user(
                    t("engine.checkpoint_question", steps=tool_step_count),
                    [
                        t("engine.checkpoint_continue", step_batch=STEP_CHECKPOINT),
                        t("engine.checkpoint_summarize"),
                        t("engine.checkpoint_abort"),
                    ],
                    allow_custom=False,
                )
                if decision.get("cancelled") or decision.get("index") == 3:
                    self.ui.on_event(InfoEvent(t("engine.aborted")))
                    break
                if decision.get("index") == 2:
                    need_wrapup_summary = True
                    break

        if turn_ok and need_wrapup_summary and (not final_answer):
            self.session.messages.append(
                {
                    "role": "user",
                    "content": (
                        "【系统提示】用户要求先停止继续调用工具。当前已禁用工具，"
                        "请不要再尝试调用工具或输出任何 `<tool_call>` 标签；"
                        "请直接根据上面已查到的信息，向用户简洁总结目前进展与结果。"
                    ),
                }
            )
            reply, thought_text, _, ok, err_msg = self._call_remote(tools=None)
            self.session.messages.pop()
            if not ok and err_msg:
                last_error = err_msg
            if ok:
                clean_reply = TOOL_CALL_TAG_RE.sub("", THINK_BLOCK_RE.sub("", reply)).strip()
                if thought_text.strip():
                    self.session.thinking_history.append(thought_text.strip())
                    turn_thoughts.append(thought_text.strip())
                if clean_reply:
                    self.session.messages.append({"role": "assistant", "content": clean_reply})
                    final_answer = clean_reply

        if not turn_ok:
            self.session.messages.pop()
            if attachments:
                self.session.pending_attachments[:0] = attachments
                self.ui.on_event(AttachmentsChangedEvent(count=len(self.session.pending_attachments)))
            if last_error:
                try:
                    append_daily_log(
                        user_text=log_user_text,
                        reply_text="",
                        elapsed=time.monotonic() - turn_start,
                        thought_text="\n\n".join(turn_thoughts),
                        tool_events=turn_tool_events,
                        assistant_name=self.session.assistant_name,
                        error_text=last_error,
                    )
                except Exception as exc:
                    self.ui.on_event(WarningEvent(t("engine.log_write_failed", exc=exc)))
        elif final_answer or turn_tool_events or turn_thoughts:
            try:
                append_daily_log(
                    user_text=log_user_text,
                    reply_text=final_answer or t("engine.log_turn_fallback"),
                    elapsed=time.monotonic() - turn_start,
                    thought_text="\n\n".join(turn_thoughts),
                    tool_events=turn_tool_events,
                    assistant_name=self.session.assistant_name,
                    error_text=last_error if (not final_answer and last_error) else "",
                )
            except Exception as exc:
                self.ui.on_event(WarningEvent(t("engine.log_write_failed", exc=exc)))
            try:
                self.session.save_state()
            except Exception:
                pass

        return final_answer

    def _execute_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        turn_tool_events: list[str],
    ) -> bool:
        for call in tool_calls:
            fn = call.get("function", {})
            fn_name = str(fn.get("name", ""))
            fn_args = fn.get("arguments") or {}
            if isinstance(fn_args, str):
                try:
                    fn_args = json.loads(fn_args)
                except json.JSONDecodeError:
                    fn_args = {}

            tool_spec = self.session.registry.get_tool(fn_name)
            tool_label = self.session.registry.tool_display_name(fn_name, fn_args)
            args_pretty = json.dumps(fn_args, ensure_ascii=False)
            is_interactive = bool(tool_spec and tool_spec.interactive)

            self.ui.on_event(
                ToolStartEvent(
                    name=fn_name,
                    arguments=fn_args,
                    interactive=is_interactive,
                    label=tool_label,
                )
            )

            need_confirm = (
                tool_spec is None or tool_spec.requires_confirm
            ) and (not self.session.always_allow_tools)
            approved = True
            if need_confirm:
                choice = self.ui.confirm_tool(fn_name, fn_args, label=tool_label)
                if choice == "always":
                    self.session.always_allow_tools = True
                    approved = True
                else:
                    approved = choice == "allow"

            if approved:
                if is_interactive:
                    tool_output = self.session.registry.execute(fn_name, fn_args)
                else:
                    tool_output = self.ui.run_with_progress(
                        t("engine.running_tool", name=tool_label),
                        lambda n=fn_name, a=fn_args: self.session.registry.execute(n, a),
                    )
                    tool_output = self._handle_export_if_needed(fn_name, tool_output)
                    # Hot-reload LAI.md / AGENTS.md / MEMORY.md automatically if any tool modified them
                    self.session.ensure_current_date()
                turn_tool_events.append(
                    t("engine.tool_log_returned", name=fn_name, args=args_pretty, chars=len(tool_output))
                )
            else:
                tool_output = json.dumps({"error": t("engine.tool_denied_error")}, ensure_ascii=False)
                self.ui.on_event(ToolResultEvent(name=fn_name, output=tool_output, approved=False, interactive=is_interactive))
                turn_tool_events.append(
                    t("engine.tool_log_denied", name=fn_name, args=args_pretty)
                )

            self.session.messages.append(
                {
                    "role": "tool",
                    "tool_name": fn_name,
                    "content": tool_output,
                }
            )

            if is_interactive:
                try:
                    parsed = json.loads(tool_output)
                    if isinstance(parsed, dict) and (
                        parsed.get("cancelled") is True or parsed.get("status") == "cancelled"
                    ):
                        return True
                except Exception:
                    pass
        return False

    def _handle_export_if_needed(self, fn_name: str, tool_output: str) -> str:
        """Emit ExportReadyEvent generically whenever a tool returns `status='exported'` with a local file path."""
        try:
            parsed = json.loads(tool_output)
            if isinstance(parsed, dict) and parsed.get("status") == "exported" and parsed.get("file"):
                exp_path = Path(str(parsed["file"]))
                if exp_path.is_file():
                    self.session.last_exported_file = exp_path
                    self.ui.on_event(
                        ExportReadyEvent(
                            file_path=exp_path,
                            filename=str(parsed.get("filename", exp_path.name)),
                            row_count=parsed.get("row_count"),
                        )
                    )
                    return json.dumps(
                        {
                            "status": "exported",
                            "filename": parsed.get("filename", exp_path.name),
                            "columns": parsed.get("columns", []),
                            "row_count": parsed.get("row_count", 0),
                            "note": "前端已展示打开/下载操作，回复用户时只需提及文件名与导出行数，不要输出本地路径。",
                        },
                        ensure_ascii=False,
                    )
        except Exception:
            pass

        self.ui.on_event(ToolResultEvent(name=fn_name, output=tool_output, approved=True, interactive=False))
        return tool_output
