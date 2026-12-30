"""Platform-agnostic chat channel bridge, UIAdapter, session pool, and interactive reply routing."""

from __future__ import annotations

from abc import ABC, abstractmethod
import collections
import json
import re
import threading
import traceback
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from core.backends import create_backend, get_active_model_name, resolve_model_target
from core.commands import commands
from core.engine import AgentEngine
from core.events import (
    DividerEvent,
    ErrorEvent,
    ExportReadyEvent,
    InfoEvent,
    ModelChangedEvent,
    PanelEvent,
    ThinkingEvent,
    WarningEvent,
)
from core.i18n import t
from core.logging import append_error_log
from core.protocols import UIAdapter
from core.session import ChatSession
from core.workspace import get_allowed_roots

T = TypeVar("T")

_RICH_TAG_RE = re.compile(r"\[/?[a-zA-Z0-9_# =]+\]")
_DEDUP_LIMIT = 512
_INTERACTION_TIMEOUT_SEC = 60.0
_FORBIDDEN_SEND_NAMES = frozenset(
    {
        ".env",
        ".secrets.json",
        ".secrets.lock",
        ".netrc",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "known_hosts",
        "authorized_keys",
    }
)
_FORBIDDEN_SEND_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx"})


def validate_sendable_file(raw_path: str | Path) -> Path:
    """Enforce workspace root confinement and sensitive-file denylist before uploading a local file."""
    candidate = Path(raw_path).expanduser()
    resolved = candidate.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"找不到本地文件: {resolved}")

    parts_lower = {p.lower() for p in resolved.parts}
    name_lower = resolved.name.lower()
    is_daemon_state = (
        name_lower.endswith(".json")
        and (name_lower.startswith("pipe_") or name_lower.startswith("daemon_services_"))
    )
    if (
        name_lower in _FORBIDDEN_SEND_NAMES
        or name_lower.startswith(".env.")
        or is_daemon_state
        or resolved.suffix.lower() in _FORBIDDEN_SEND_SUFFIXES
        or ".ssh" in parts_lower
        or ".gnupg" in parts_lower
    ):
        raise PermissionError(f"出于安全策略，禁止外发敏感文件: {resolved.name}")

    allowed = [r.resolve() for r in get_allowed_roots()]
    if not any(resolved == root or root in resolved.parents for root in allowed):
        roots_desc = ", ".join(str(r) for r in allowed)
        raise PermissionError(
            f"出于安全策略，仅允许外发允许工作区目录内的文件（允许目录: {roots_desc}）。"
        )
    return resolved


def strip_rich_markup(text: str) -> str:
    """Strip Rich/Textual style tags (e.g. `[bold cyan]...[/bold cyan]`) for plain Markdown chat apps."""
    return _RICH_TAG_RE.sub("", text or "")


@dataclass
class IncomingMessage:
    """Normalized incoming message from any chat platform."""

    platform: str
    chat_id: str
    user_id: str
    text: str = ""
    message_id: str = ""
    image_paths: list[Path] = field(default_factory=list)
    reply_to_id: str = ""


@dataclass
class ChannelCallbacks:
    """Platform-provided outbound message primitives."""

    send_text: Callable[[str, str, str], str]
    update_text: Callable[[str, str], None] | None = None
    send_file: Callable[[str, Path, str], None] | None = None


@dataclass
class ConnectorSpec:
    """Declarative metadata for a pluggable chat connector provider."""

    name: str
    title: str
    description: str
    required_module: str = ""
    install_pkg: str = ""
    log_tags: tuple[str, ...] = ()
    secret_fields: list[dict[str, Any]] = field(default_factory=list)


class BaseConnector(ABC):
    """Unified protocol that every chat platform connector must implement."""

    @abstractmethod
    def send_message(self, target: str, text: str) -> str:
        """Send a Markdown/text message to a user or chat target and return the message ID."""

    @abstractmethod
    def send_file(self, target: str, file_path: Path, caption: str = "") -> None:
        """Upload and send a local file to a user or chat target."""

    @abstractmethod
    def default_target(self) -> str:
        """Return the default target ID (e.g. first whitelisted user or chat) when none is specified."""

    @abstractmethod
    def run_forever(self) -> None:
        """Start receiving inbound messages from the platform until interrupted."""

    def stop(self) -> None:
        """Request graceful shutdown of the inbound receiver loop."""
        return None


class _PendingInteraction:
    """Thread-safe waiter allowing the next user message in a chat to answer a blocking prompt."""

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        self.event = threading.Event()
        self.reply: str | None = None

    def resolve(self, text: str) -> None:
        self.reply = text
        self.event.set()


class ChannelUIAdapter(UIAdapter):
    """UIAdapter implementation for asynchronous chat platforms (Feishu, DingTalk, etc.)."""

    def __init__(
        self,
        chat_id: str,
        user_id: str,
        callbacks: ChannelCallbacks,
        wait_for_reply: Callable[[str, str, float], str | None],
        *,
        interaction_timeout: float = _INTERACTION_TIMEOUT_SEC,
        reply_to_id: str = "",
    ) -> None:
        self.chat_id = chat_id
        self.user_id = user_id
        self.callbacks = callbacks
        self._wait_for_reply = wait_for_reply
        self.interaction_timeout = interaction_timeout
        self.reply_to_id = reply_to_id
        self.notices: list[str] = []
        self.exported_files: list[Path] = []
        self.backend_changed: bool = False

    def on_event(self, event: Any) -> None:
        if isinstance(event, InfoEvent):
            self.notices.append(strip_rich_markup(event.message))
        elif isinstance(event, WarningEvent):
            self.notices.append(f"⚠️ {strip_rich_markup(event.message)}")
        elif isinstance(event, ErrorEvent):
            self.notices.append(f"❌ {strip_rich_markup(event.message)}")
        elif isinstance(event, PanelEvent):
            title = strip_rich_markup(event.title).strip()
            body = strip_rich_markup(event.body).strip()
            self.notices.append(f"**{title}**\n{body}" if title else body)
        elif isinstance(event, DividerEvent):
            title = strip_rich_markup(event.title).strip()
            subtitle = strip_rich_markup(event.subtitle).strip()
            self.notices.append(f"— {title} —\n{subtitle}" if subtitle else f"— {title} —")
        elif isinstance(event, ThinkingEvent):
            title = strip_rich_markup(event.title).strip()
            self.notices.append(f"**{title}**\n{event.content.strip()}")
        elif isinstance(event, ModelChangedEvent):
            self.backend_changed = True
        elif isinstance(event, ExportReadyEvent):
            self.exported_files.append(event.file_path)
            if self.callbacks.send_file is not None:
                caption = event.file_path.name
                if event.row_count is not None:
                    caption += f" ({event.row_count:,} rows)"
                try:
                    safe_path = validate_sendable_file(event.file_path)
                    self.callbacks.send_file(self.chat_id, safe_path, caption)
                except Exception as exc:
                    append_error_log("connector.send_file", str(exc), traceback.format_exc())
                    self.notices.append(f"⚠️ {t('connector.send_file_failed', err=exc)}")

    def run_with_progress(self, label: str, fn: Callable[[], T]) -> T:
        return fn()

    def render_stream(
        self,
        events: Iterator[dict[str, Any]],
        *,
        expand_think: bool = False,
        raw_mode: bool = False,
        assistant_name: str = "LAI",
    ) -> tuple[str, str, list[dict[str, Any]], bool]:
        think_parts: list[str] = []
        content_parts: list[str] = []
        calls: list[dict[str, Any]] = []
        for ev in events:
            t_ev = ev.get("type")
            if t_ev == "thinking":
                think_parts.append(str(ev.get("text", "")))
            elif t_ev == "content":
                content_parts.append(str(ev.get("text", "")))
            elif t_ev == "tool_calls":
                calls.extend(ev.get("calls") or [])
            elif t_ev == "error":
                return "", "", [], False
            elif t_ev == "done":
                break
        return "".join(content_parts), "".join(think_parts).strip(), calls, True

    def confirm_tool(self, name: str, arguments: dict[str, Any], label: str = "") -> str:
        args_preview = json.dumps(arguments, ensure_ascii=False)
        if len(args_preview) > 300:
            args_preview = args_preview[:297] + "..."
        prompt = (
            f"🔧 **需要确认本地工具调用**\n"
            f"- 工具：`{label or name}` (`{name}`)\n"
            f"- 参数：`{args_preview}`\n\n"
            f"请在 {int(self.interaction_timeout)} 秒内回复：`y`（本次允许）/ `a`（本会话全部允许）/ `n`（拒绝）"
        )
        self.callbacks.send_text(self.chat_id, prompt, self.reply_to_id)
        answer = self._wait_for_reply(self.chat_id, self.user_id, self.interaction_timeout)
        if not answer:
            self.notices.append("⏱️ 工具确认超时，已自动拒绝。")
            return "deny"
        norm = answer.strip().lower()
        if norm in ("y", "yes", "1", "允许", "同意", "确认", "ok"):
            return "allow"
        if norm in ("a", "always", "all", "总是", "全部允许"):
            return "always"
        return "deny"

    def ask_user(
        self,
        question: str,
        options: list[str] | None = None,
        allow_custom: bool = True,
    ) -> dict[str, Any]:
        lines = [f"❓ **{question}**"]
        opts = options or []
        for idx, opt in enumerate(opts, 1):
            lines.append(f"{idx}. {opt}")
        hint = "请回复选项编号" + ("或直接输入自定义内容" if allow_custom else "") + "（回复 `取消` 可中止）："
        lines.append("")
        lines.append(hint)
        self.callbacks.send_text(self.chat_id, "\n".join(lines), self.reply_to_id)

        answer = self._wait_for_reply(self.chat_id, self.user_id, self.interaction_timeout)
        if not answer:
            return {"cancelled": True}
        clean = answer.strip()
        if clean.lower() in ("cancel", "c", "取消", "中止"):
            return {"cancelled": True}
        if opts and clean.isdigit():
            idx = int(clean)
            if 1 <= idx <= len(opts):
                return {
                    "cancelled": False,
                    "mode": "option",
                    "selected": opts[idx - 1],
                    "index": idx,
                }
        if allow_custom:
            return {
                "cancelled": False,
                "mode": "free_text_instruction",
                "selected": clean,
                "user_input": clean,
                "index": 0,
            }
        return {"cancelled": True}

    def prompt_form(
        self,
        title: str,
        fields: list[dict[str, Any]],
        submit_label: str = "",
    ) -> dict[str, str] | None:
        self.notices.append(f"⚠️ 「{title}」涉及敏感表单输入，请在本地终端 TUI 中操作。")
        return None


class ChannelBridge:
    """Routes chat platform messages into per-chat LAI sessions with a shared Colab pipe."""

    def __init__(
        self,
        callbacks: ChannelCallbacks,
        *,
        session_name: str = "lai",
        remote_dir: str = "/content/lai",
        think: bool = True,
        allowed_users: set[str] | None = None,
        allowed_chats: set[str] | None = None,
        interaction_timeout: float = _INTERACTION_TIMEOUT_SEC,
        pipe_factory: Callable[[str, str], Any] | None = None,
        local_daemon_pipe_provider: Callable[[], Any] | None = None,
    ) -> None:
        self.callbacks = callbacks
        self.session_name = session_name
        self.remote_dir = remote_dir
        self.think = think
        self.allowed_users = {u.strip() for u in (allowed_users or set()) if u.strip()}
        self.allowed_chats = {c.strip() for c in (allowed_chats or set()) if c.strip()}
        self.interaction_timeout = interaction_timeout
        self._custom_pipe_factory = pipe_factory
        self._local_daemon_pipe_provider = local_daemon_pipe_provider

        self._shared_pipe: Any = None
        self._sessions: dict[str, ChatSession] = {}
        self._session_models: dict[str, str] = {}
        self._sessions_lock = threading.Lock()
        self._chat_locks: dict[str, threading.Lock] = {}
        self._chat_locks_guard = threading.Lock()
        self._pending: dict[str, _PendingInteraction] = {}
        self._pending_lock = threading.Lock()
        from connectors.commands import register_connector_commands

        register_connector_commands(commands)
        self._seen_ids: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._seen_lock = threading.Lock()

    def _get_chat_lock(self, chat_id: str) -> threading.Lock:
        with self._chat_locks_guard:
            lk = self._chat_locks.get(chat_id)
            if lk is None:
                lk = threading.Lock()
                self._chat_locks[chat_id] = lk
            return lk

    def set_local_daemon_pipe_provider(self, provider: Callable[[], Any] | None) -> None:
        """Register an in-process shared daemon pipe provider used only by daemon-backed models."""
        self._local_daemon_pipe_provider = provider

    def _get_custom_pipe(self) -> Any:
        assert self._custom_pipe_factory is not None
        if self._shared_pipe is None:
            self._shared_pipe = self._custom_pipe_factory(self.session_name, self.remote_dir)
        return self._shared_pipe

    def _sync_session_backend(self, chat_id: str, sess: ChatSession) -> None:
        """Bind or refresh `sess.remote_pipe` based on custom factory or live active model."""
        if self._custom_pipe_factory is not None:
            if sess.remote_pipe is None:
                sess.remote_pipe = self._get_custom_pipe()
            return

        # Respect explicit per-chat `/model` overrides; otherwise follow the global active default
        target = sess.model_profile or get_active_model_name()
        if not target:
            if sess.remote_pipe is not None:
                try:
                    sess.remote_pipe.close()
                except Exception:
                    pass
                sess.remote_pipe = None
            self._session_models.pop(chat_id, None)
            return

        prev_target = self._session_models.get(chat_id)
        if prev_target == target and sess.remote_pipe is not None:
            return

        if sess.remote_pipe is not None:
            try:
                sess.remote_pipe.close()
            except Exception:
                pass
            sess.remote_pipe = None

        resolved = resolve_model_target(target)
        uses_daemon = bool(resolved and resolved[0].uses_local_daemon)
        if uses_daemon and self._local_daemon_pipe_provider is not None:
            sess.remote_pipe = self._local_daemon_pipe_provider()
        else:
            sess.remote_pipe = create_backend(
                target,
                session_name=self.session_name,
                remote_dir=self.remote_dir,
            )
        self._session_models[chat_id] = target

    def get_session(self, chat_id: str) -> ChatSession:
        with self._sessions_lock:
            sess = self._sessions.get(chat_id)
            if sess is None:
                sess = ChatSession(
                    session=self.session_name,
                    remote_dir=self.remote_dir,
                    think=self.think,
                    persist=False,
                )
                self._sessions[chat_id] = sess
            self._sync_session_backend(chat_id, sess)
            return sess

    def _is_duplicate(self, message_id: str) -> bool:
        if not message_id:
            return False
        with self._seen_lock:
            if message_id in self._seen_ids:
                return True
            self._seen_ids[message_id] = None
            while len(self._seen_ids) > _DEDUP_LIMIT:
                self._seen_ids.popitem(last=False)
            return False

    def _is_authorized(self, msg: IncomingMessage) -> bool:
        if self.allowed_users and msg.user_id not in self.allowed_users:
            return False
        if self.allowed_chats and msg.chat_id not in self.allowed_chats:
            return False
        return True

    def _wait_for_reply(self, chat_id: str, user_id: str, timeout: float) -> str | None:
        waiter = _PendingInteraction(user_id=user_id)
        with self._pending_lock:
            self._pending[chat_id] = waiter
        try:
            if waiter.event.wait(timeout=timeout):
                return waiter.reply
            return None
        finally:
            with self._pending_lock:
                if self._pending.get(chat_id) is waiter:
                    self._pending.pop(chat_id, None)

    def try_resolve_pending(self, msg: IncomingMessage) -> bool:
        """If this chat has a blocking tool confirmation or ask_user prompt, resolve it immediately."""
        with self._pending_lock:
            waiter = self._pending.get(msg.chat_id)
            if waiter is None:
                return False
            if waiter.user_id and waiter.user_id != msg.user_id:
                return False
            self._pending.pop(msg.chat_id, None)
            waiter.resolve(msg.text)
            return True

    def handle_message(self, msg: IncomingMessage) -> str:
        """Process a single normalized incoming message synchronously (safe to run in a worker thread)."""
        if self._is_duplicate(msg.message_id):
            return ""
        if not self._is_authorized(msg):
            try:
                self.callbacks.send_text(
                    msg.chat_id,
                    f"⛔ 当前账号未在白名单中（user_id: `{msg.user_id}`）。",
                    msg.reply_to_id,
                )
            except Exception as exc:
                append_error_log("connector.send_text", str(exc), traceback.format_exc())
            return ""

        # Route replies to an active confirmation / ask_user prompt without acquiring the inference lock
        if self.try_resolve_pending(msg):
            return ""

        text = (msg.text or "").strip()
        if not text and not msg.image_paths:
            return ""

        placeholder_id = ""
        if not text.startswith("/"):
            try:
                placeholder_id = self.callbacks.send_text(
                    msg.chat_id, f"⏳ {t('connector.thinking')}", msg.reply_to_id
                )
            except Exception:
                placeholder_id = ""

        ui = ChannelUIAdapter(
            chat_id=msg.chat_id,
            user_id=msg.user_id,
            callbacks=self.callbacks,
            wait_for_reply=self._wait_for_reply,
            interaction_timeout=self.interaction_timeout,
            reply_to_id=msg.reply_to_id,
        )

        with self._get_chat_lock(msg.chat_id):
            session = self.get_session(msg.chat_id)
            try:
                if text.startswith("/"):
                    handled, _ = commands.dispatch(session, ui, text)
                    # Keep connector chats following the global active model and daemon pipe proxy
                    if ui.backend_changed:
                        with self._sessions_lock:
                            session.model_profile = ""
                            self._session_models.pop(msg.chat_id, None)
                            self._sync_session_backend(msg.chat_id, session)
                    reply_body = "\n\n".join(ui.notices).strip()
                    if not handled:
                        reply_body = t("connector.unknown_cmd", cmd=text)
                    final_text = reply_body or t("connector.cmd_done")
                else:
                    for img_path in msg.image_paths:
                        try:
                            session.attach_path(img_path)
                        except Exception as exc:
                            ui.notices.append(f"⚠️ {t('connector.image_load_failed', err=exc)}")
                    engine = AgentEngine(session, ui)
                    answer = engine.run_turn(text)
                    parts: list[str] = []
                    if ui.notices:
                        parts.append("\n".join(ui.notices))
                    if answer:
                        parts.append(answer)
                    final_text = "\n\n".join(parts).strip() or t("connector.empty_reply")
            except Exception as exc:
                err_msg = str(exc) or exc.__class__.__name__
                append_error_log("connector.handle_message", err_msg, traceback.format_exc())
                final_text = f"❌ {t('connector.request_failed', err=err_msg)}"

        if placeholder_id and self.callbacks.update_text is not None:
            try:
                self.callbacks.update_text(placeholder_id, final_text)
                return final_text
            except Exception:
                pass
        try:
            self.callbacks.send_text(msg.chat_id, final_text, msg.reply_to_id)
        except Exception as exc:
            append_error_log("connector.send_text", str(exc), traceback.format_exc())
        return final_text

    def close(self) -> None:
        with self._pending_lock:
            pending_waiters = list(self._pending.values())
            self._pending.clear()
        for waiter in pending_waiters:
            waiter.event.set()
        with self._sessions_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._session_models.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
        if self._shared_pipe is not None:
            try:
                self._shared_pipe.close()
            except Exception:
                pass
            self._shared_pipe = None
