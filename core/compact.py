"""LLM-based conversation context compaction (manual `/compact` and auto-trigger)."""

from __future__ import annotations

import json
import re
import time
import traceback
from dataclasses import dataclass
from typing import Any

import config
from core.i18n import t
from core.protocols import UIAdapter
from core.session import ChatSession, append_error_log

DEFAULT_KEEP_RECENT_TURNS = 2
SUMMARY_MARKER = "[Conversation Summary]"
_SUMMARY_ACK = "Understood. I have reviewed the conversation summary and will continue from here."
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL)
_MAX_SINGLE_MSG_CHARS = 3600


@dataclass
class CompactResult:
    """Outcome of a context compaction attempt."""

    compacted: bool
    before_chars: int
    after_chars: int
    compacted_messages: int = 0
    kept_messages: int = 0
    summary: str = ""
    elapsed_sec: float = 0.0
    reason: str = "ok"
    error: str = ""


def format_compact_size(chars: int) -> str:
    """Format a character count compactly (e.g. 850 -> '850', 23700 -> '23.7k')."""
    if chars >= 1000:
        return f"{chars / 1000:.1f}k"
    return str(chars)


def format_compact_duration(seconds: float) -> str:
    """Format compaction elapsed time (e.g. 3.2 -> '3.2s', 34.4 -> '34s', 75 -> '1m 15s')."""
    sec = max(0.0, float(seconds))
    if sec < 10.0:
        return f"{sec:.1f}s"
    rounded = int(round(sec))
    if rounded < 60:
        return f"{rounded}s"
    mins, rem = divmod(rounded, 60)
    return f"{mins}m {rem}s"


def auto_compact_threshold(ctx_size: int | None = None) -> int:
    """Return the character threshold (~75% of context window) for auto-compaction."""
    effective_ctx = config.CTX_SIZE if ctx_size is None else ctx_size
    return max(12000, int(effective_ctx * 1.8))


def context_budget_chars(ctx_size: int | None = None) -> int:
    """Return the nominal character budget corresponding to 100% of the context window."""
    return max(12000, int(auto_compact_threshold(ctx_size) / 0.75))


def _max_transcript_chars(ctx_size: int | None = None) -> int:
    """Return a safe upper bound for the transcript sent to the summarizer."""
    effective_ctx = config.CTX_SIZE if ctx_size is None else ctx_size
    return max(8000, int(effective_ctx * 1.5))


def split_messages_for_compaction(
    messages: list[dict[str, Any]],
    *,
    keep_recent_turns: int = DEFAULT_KEEP_RECENT_TURNS,
    manual: bool = False,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Split `messages` into `(system_msg, old_to_compact, recent_to_keep)` on user-turn boundaries.

    Splitting strictly on `role == "user"` boundaries ensures assistant `tool_calls`
    and their corresponding `role == "tool"` responses are never separated.
    """
    if not messages:
        return None, [], []

    if messages[0].get("role") == "system":
        system_msg: dict[str, Any] | None = messages[0]
        body = messages[1:]
    else:
        system_msg = None
        body = list(messages)

    if len(body) < 2:
        return system_msg, [], body

    user_indices = [
        idx
        for idx, msg in enumerate(body)
        if msg.get("role") == "user"
        and not str(msg.get("content", "")).startswith(SUMMARY_MARKER)
    ]

    keep_turns = max(0, keep_recent_turns)
    if len(user_indices) > keep_turns and keep_turns > 0:
        split_at = user_indices[-keep_turns]
        return system_msg, body[:split_at], body[split_at:]

    if manual:
        # When the user explicitly invokes /compact on a shorter conversation,
        # keep at most 1 recent turn (or compact the entire history if only 1 turn exists).
        if len(user_indices) > 1:
            split_at = user_indices[-1]
            return system_msg, body[:split_at], body[split_at:]
        if len(body) >= 2:
            return system_msg, body, []

    return system_msg, [], body


def _truncate_entry(text: str, limit: int = _MAX_SINGLE_MSG_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.65)
    tail = limit - head
    omitted = len(text) - head - tail
    return f"{text[:head]}\n...[omitted {omitted:,} chars]...\n{text[-tail:]}"


def _format_message_for_summary(msg: dict[str, Any]) -> str:
    role = str(msg.get("role", "unknown"))
    content = str(msg.get("content", "")).strip()

    if role == "tool":
        tool_name = str(msg.get("tool_name", "tool"))
        return f"[Tool: {tool_name}]\n{_truncate_entry(content)}"

    if role == "assistant":
        parts: list[str] = []
        if content:
            parts.append(_truncate_entry(content))
        tool_calls = msg.get("tool_calls") or []
        if tool_calls:
            call_strs: list[str] = []
            for call in tool_calls:
                fn = call.get("function", {}) if isinstance(call, dict) else {}
                name = str(fn.get("name", ""))
                args = fn.get("arguments", {})
                if not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False)
                call_strs.append(f"{name}({args[:200]})")
            parts.append("Called tools: " + "; ".join(call_strs))
        return "[Assistant]\n" + "\n".join(parts) if parts else ""

    if role == "user":
        if content.startswith(SUMMARY_MARKER):
            return f"[Previous Summary]\n{_truncate_entry(content)}"
        return f"[User]\n{_truncate_entry(content)}"

    return f"[{role}]\n{_truncate_entry(content)}" if content else ""


def build_compaction_messages(
    old_messages: list[dict[str, Any]],
    *,
    focus: str = "",
    ctx_size: int | None = None,
) -> list[dict[str, Any]]:
    """Build the stateless summarization prompt payload for the remote model."""
    budget = _max_transcript_chars(ctx_size)
    formatted: list[str] = []
    used = 0

    # Walk newest-to-oldest so if the transcript exceeds the safety budget,
    # more recent history is prioritized over the oldest entries.
    for msg in reversed(old_messages):
        block = _format_message_for_summary(msg)
        if not block:
            continue
        if used + len(block) + 2 > budget and formatted:
            break
        formatted.append(block)
        used += len(block) + 2

    formatted.reverse()
    transcript = "\n\n".join(formatted)

    focus_clause = (
        f"\nAdditional user focus to prioritize: {focus.strip()}\n"
        if focus.strip()
        else ""
    )

    system_prompt = (
        "You are a precise conversation summarizer for a local AI assistant. "
        "Compress the earlier conversation transcript into a concise, high-signal working summary "
        "so the assistant can continue seamlessly without losing important facts.\n"
        "Rules:\n"
        "- Write in the same language as the conversation.\n"
        "- Preserve concrete facts: user goals, confirmed conclusions, key numbers/metrics, "
        "exact file paths, table/field names, configuration values, and unresolved questions.\n"
        "- Omit redundant pleasantries, verbose raw logs, and superseded dead ends.\n"
        "- Do NOT call any tools or output <think>/<tool_call> tags.\n"
        "- Keep the summary concise and well-structured with short bullet points."
    )
    user_prompt = (
        "Summarize the following conversation history into a compact continuation summary.\n"
        "Include these sections (skip any that are empty):\n"
        "1. Goals & Current Task\n"
        "2. Key Findings, Data & Decisions\n"
        "3. Important Files / Entities / Paths\n"
        "4. Open Items & Constraints\n"
        f"{focus_clause}\n"
        "--- CONVERSATION TRANSCRIPT ---\n"
        f"{transcript}"
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def _collect_summary_from_pipe(
    session: ChatSession,
    ui: UIAdapter,
    prompt_messages: list[dict[str, Any]],
    *,
    cancel_event: Any | None = None,
) -> str:
    """Send a silent think=False summarization request over the persistent pipe."""
    if cancel_event is not None and cancel_event.is_set():
        return ""
    pipe = session.get_pipe()
    payload: dict[str, Any] = {
        "cmd": "chat",
        "messages": prompt_messages,
        "think": False,
        "temperature": 0.2,
        "max_tokens": min(1536, session.max_tokens),
    }

    def _run() -> str:
        pipe.connect()
        chunks: list[str] = []
        saw_done = False
        for ev in pipe.stream_chat(payload):
            if cancel_event is not None and cancel_event.is_set():
                return ""
            etype = ev.get("type")
            if etype == "content":
                chunks.append(str(ev.get("text", "")))
            elif etype == "done":
                saw_done = True
            elif etype == "error":
                raise RuntimeError(str(ev.get("message", t("stream.remote_error"))))
        if not saw_done or (cancel_event is not None and cancel_event.is_set()):
            return ""
        raw = "".join(chunks)
        return _THINK_BLOCK_RE.sub("", raw).strip()

    return ui.run_with_progress(t("compact.running"), _run)


def compact_session(
    session: ChatSession,
    ui: UIAdapter,
    *,
    focus: str = "",
    keep_recent_turns: int = DEFAULT_KEEP_RECENT_TURNS,
    manual: bool = False,
    cancel_event: Any | None = None,
) -> CompactResult:
    """Compact older messages in `session` via the remote LLM, preserving recent turns.

    On any remote error, cancellation, or incomplete response, `session.messages` is left untouched.
    """
    before_chars = session.total_chars()
    if cancel_event is not None and cancel_event.is_set():
        return CompactResult(
            compacted=False,
            before_chars=before_chars,
            after_chars=before_chars,
            reason="cancelled",
        )
    system_msg, old_msgs, recent_msgs = split_messages_for_compaction(
        session.messages,
        keep_recent_turns=keep_recent_turns,
        manual=manual,
    )
    if not old_msgs:
        return CompactResult(
            compacted=False,
            before_chars=before_chars,
            after_chars=before_chars,
            kept_messages=len(recent_msgs),
            reason="nothing_to_compact",
        )

    prompt_messages = build_compaction_messages(
        old_msgs,
        focus=focus,
        ctx_size=session.effective_ctx_size(),
    )
    started = time.monotonic()
    try:
        summary = _collect_summary_from_pipe(
            session,
            ui,
            prompt_messages,
            cancel_event=cancel_event,
        )
    except Exception as exc:
        err_msg = str(exc) or exc.__class__.__name__
        append_error_log("compact", err_msg, traceback.format_exc())
        return CompactResult(
            compacted=False,
            before_chars=before_chars,
            after_chars=before_chars,
            kept_messages=len(recent_msgs),
            elapsed_sec=time.monotonic() - started,
            reason="error",
            error=err_msg,
        )

    elapsed_sec = time.monotonic() - started
    if cancel_event is not None and cancel_event.is_set():
        return CompactResult(
            compacted=False,
            before_chars=before_chars,
            after_chars=before_chars,
            kept_messages=len(recent_msgs),
            elapsed_sec=elapsed_sec,
            reason="cancelled",
        )
    if not summary:
        return CompactResult(
            compacted=False,
            before_chars=before_chars,
            after_chars=before_chars,
            kept_messages=len(recent_msgs),
            elapsed_sec=elapsed_sec,
            reason="error",
            error=t("compact.empty_summary"),
        )

    new_messages: list[dict[str, Any]] = []
    if system_msg is not None:
        new_messages.append(system_msg)
    new_messages.append(
        {
            "role": "user",
            "content": f"{SUMMARY_MARKER}\n\n{summary}",
        }
    )
    new_messages.append(
        {
            "role": "assistant",
            "content": _SUMMARY_ACK,
        }
    )
    new_messages.extend(recent_msgs)

    session.messages = new_messages
    try:
        session.save_state()
    except Exception:
        pass
    after_chars = session.total_chars()
    return CompactResult(
        compacted=True,
        before_chars=before_chars,
        after_chars=after_chars,
        compacted_messages=len(old_msgs),
        kept_messages=len(recent_msgs),
        summary=summary,
        elapsed_sec=elapsed_sec,
        reason="ok",
    )
