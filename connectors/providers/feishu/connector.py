"""Feishu (Lark) WebSocket long-connection connector (no public IP or webhook required).

Requires the optional official SDK:
    .venv/bin/pip install lark-oapi
"""

from __future__ import annotations

import json
import re
import threading
import traceback
from pathlib import Path
from typing import Any

import config  # noqa: F401 - triggers `.env` loading
from connectors.base import BaseConnector, ChannelBridge, ChannelCallbacks, IncomingMessage
from core.logging import append_error_log
from core.workspace import get_workspace_dir

_FEISHU_MENTION_RE = re.compile(r"@_user_\d+\s*")
_MAX_CARD_CHARS = 12000


def build_markdown_card(text: str) -> str:
    """Wrap Markdown text into a Feishu interactive card JSON payload (supports in-place patch)."""
    body = (text or "").strip() or " "
    if len(body) > _MAX_CARD_CHARS:
        body = body[: _MAX_CARD_CHARS - 30] + "\n\n...(内容较长已截断)"
    card = {
        "config": {"wide_screen_mode": True},
        "elements": [
            {
                "tag": "markdown",
                "content": body,
            }
        ],
    }
    return json.dumps(card, ensure_ascii=False)


def clean_feishu_text(raw_content: str) -> str:
    """Extract plain text from a Feishu `text` message payload and strip `@_user_N` placeholders."""
    try:
        parsed = json.loads(raw_content)
        text = str(parsed.get("text", "")) if isinstance(parsed, dict) else str(raw_content)
    except Exception:
        text = str(raw_content or "")
    return _FEISHU_MENTION_RE.sub("", text).strip()


def infer_receive_id_type(target: str) -> str:
    """Infer Feishu `receive_id_type` from ID prefix (`ou_`=open_id, `oc_`=chat_id, `on_`=union_id)."""
    clean = (target or "").strip()
    if clean.startswith("ou_"):
        return "open_id"
    if clean.startswith("on_"):
        return "union_id"
    if clean.startswith("oc_"):
        return "chat_id"
    return "open_id" if "@" not in clean else "email"


def _feishu_state_file() -> Path:
    d = get_workspace_dir() / "connectors"
    d.mkdir(parents=True, exist_ok=True)
    return d / "feishu_state.json"


def _record_last_peer(user_id: str, chat_id: str) -> None:
    """Remember the latest Feishu user/chat IDs locally so outbound sends work without manual lookup."""
    if not user_id and not chat_id:
        return
    from core.fs import atomic_write_json, file_lock

    path = _feishu_state_file()
    try:
        with file_lock(path.with_suffix(".lock")):
            data: dict[str, str] = {}
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data.update({str(k): str(v) for k, v in loaded.items()})
                except Exception:
                    pass
            if user_id:
                data["last_user_id"] = user_id
            if chat_id:
                data["last_chat_id"] = chat_id
            atomic_write_json(path, data)
    except OSError:
        pass


def _load_last_peer() -> dict[str, str]:
    path = _feishu_state_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:
        return {}


class FeishuConnector(BaseConnector):
    """Bridges Feishu IM events over official WebSocket long connection to LAI's ChannelBridge."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        session_name: str = "lai",
        remote_dir: str = "/content/lai",
        think: bool = True,
        allowed_users: set[str] | None = None,
        allowed_chats: set[str] | None = None,
    ) -> None:
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        if not self.app_id or not self.app_secret:
            raise ValueError(
                "Missing Feishu app_id or app_secret. "
                "Run `/connect feishu config` to save them securely in `.secrets.json`."
            )

        self._lark = self._import_sdk()
        self._client = (
            self._lark.Client.builder()
            .app_id(self.app_id)
            .app_secret(self.app_secret)
            .log_level(self._lark.LogLevel.WARNING)
            .build()
        )
        self._default_users = sorted(allowed_users or set())
        self._default_chats = sorted(allowed_chats or set())
        self._state_lock = threading.Lock()
        self._stopped = False
        self._ws_client: Any = None
        self._ws_loop: Any = None
        self.bridge = ChannelBridge(
            callbacks=ChannelCallbacks(
                send_text=self.send_markdown,
                update_text=self.update_markdown,
                send_file=self.send_file,
            ),
            session_name=session_name,
            remote_dir=remote_dir,
            think=think,
            allowed_users=allowed_users,
            allowed_chats=allowed_chats,
        )

    @staticmethod
    def _import_sdk() -> Any:
        try:
            import lark_oapi as lark  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Feishu connector requires the official SDK `lark-oapi`.\n"
                "Install it in your local venv:\n"
                "  .venv/bin/pip install lark-oapi"
            ) from exc
        return lark

    def default_target(self) -> str:
        if self._default_users:
            return self._default_users[0]
        if self._default_chats:
            return self._default_chats[0]
        peer = _load_last_peer()
        return peer.get("last_user_id") or peer.get("last_chat_id") or ""

    def send_message(self, target: str, text: str) -> str:
        return self.send_markdown(target, text)

    def send_markdown(self, chat_id: str, text: str, reply_to_id: str = "") -> str:
        from lark_oapi.api.im.v1 import (  # type: ignore[import-not-found]
            CreateMessageRequest,
            CreateMessageRequestBody,
            ReplyMessageRequest,
            ReplyMessageRequestBody,
        )

        card_json = build_markdown_card(text)
        if reply_to_id:
            req = (
                ReplyMessageRequest.builder()
                .message_id(reply_to_id)
                .request_body(
                    ReplyMessageRequestBody.builder()
                    .msg_type("interactive")
                    .content(card_json)
                    .build()
                )
                .build()
            )
            resp = self._client.im.v1.message.reply(req)
        else:
            req = (
                CreateMessageRequest.builder()
                .receive_id_type(infer_receive_id_type(chat_id))
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type("interactive")
                    .content(card_json)
                    .build()
                )
                .build()
            )
            resp = self._client.im.v1.message.create(req)

        if not resp.success():
            raise RuntimeError(f"Feishu send failed ({resp.code}): {resp.msg}")
        return str(getattr(resp.data, "message_id", "") or "")

    def update_markdown(self, message_id: str, text: str) -> None:
        from lark_oapi.api.im.v1 import (  # type: ignore[import-not-found]
            PatchMessageRequest,
            PatchMessageRequestBody,
        )

        req = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                PatchMessageRequestBody.builder()
                .content(build_markdown_card(text))
                .build()
            )
            .build()
        )
        resp = self._client.im.v1.message.patch(req)
        if not resp.success():
            raise RuntimeError(f"Feishu patch failed ({resp.code}): {resp.msg}")

    def send_file(self, chat_id: str, file_path: Path, caption: str = "") -> None:
        from connectors.base import validate_sendable_file
        from lark_oapi.api.im.v1 import (  # type: ignore[import-not-found]
            CreateFileRequest,
            CreateFileRequestBody,
            CreateMessageRequest,
            CreateMessageRequestBody,
        )

        safe_path = validate_sendable_file(file_path)
        ext = safe_path.suffix.lower().lstrip(".")
        file_type = ext if ext in ("xls", "xlsx", "doc", "docx", "ppt", "pptx", "pdf", "opus", "mp4") else "stream"

        with open(safe_path, "rb") as fh:
            up_req = (
                CreateFileRequest.builder()
                .request_body(
                    CreateFileRequestBody.builder()
                    .file_type(file_type)
                    .file_name(safe_path.name)
                    .file(fh)
                    .build()
                )
                .build()
            )
            up_resp = self._client.im.v1.file.create(up_req)

        if not up_resp.success() or not getattr(up_resp.data, "file_key", None):
            raise RuntimeError(f"Feishu file upload failed ({up_resp.code}): {up_resp.msg}")

        file_key = up_resp.data.file_key
        msg_req = (
            CreateMessageRequest.builder()
            .receive_id_type(infer_receive_id_type(chat_id))
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("file")
                .content(json.dumps({"file_key": file_key}))
                .build()
            )
            .build()
        )
        msg_resp = self._client.im.v1.message.create(msg_req)
        if not msg_resp.success():
            raise RuntimeError(f"Feishu file message failed ({msg_resp.code}): {msg_resp.msg}")
        if caption and caption.strip():
            try:
                self.send_message(chat_id, caption.strip())
            except Exception as exc:
                append_error_log("feishu.send_file_caption", str(exc))

    def _download_image(self, message_id: str, image_key: str) -> Path | None:
        from lark_oapi.api.im.v1 import GetMessageResourceRequest  # type: ignore[import-not-found]

        req = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(image_key)
            .type("image")
            .build()
        )
        resp = self._client.im.v1.message_resource.get(req)
        if not resp.success() or resp.file is None:
            return None
        uploads_dir = get_workspace_dir() / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        out_path = uploads_dir / f"feishu_{image_key}.png"
        out_path.write_bytes(resp.file.read())
        return out_path

    def _on_im_message(self, data: Any) -> None:
        """Handle incoming `im.message.receive_v1` event on a worker thread so WS stays responsive."""
        if self._stopped:
            return
        try:
            event = data.event
            msg = event.message
            sender = event.sender
            if getattr(sender, "sender_type", "") == "app":
                return

            chat_id = str(getattr(msg, "chat_id", "") or "")
            message_id = str(getattr(msg, "message_id", "") or "")
            msg_type = str(getattr(msg, "message_type", "") or "")
            raw_content = str(getattr(msg, "content", "") or "")
            sender_id_obj = getattr(sender, "sender_id", None)
            user_id = str(getattr(sender_id_obj, "open_id", "") or "")

            text = ""
            img_key = ""
            if msg_type == "text":
                text = clean_feishu_text(raw_content)
            elif msg_type == "image":
                try:
                    img_key = str(json.loads(raw_content).get("image_key", ""))
                except Exception:
                    img_key = ""
            else:
                return

            if not text and not img_key:
                return

            def _worker() -> None:
                try:
                    image_paths: list[Path] = []
                    incoming = IncomingMessage(
                        platform="feishu",
                        chat_id=chat_id,
                        user_id=user_id,
                        text=text,
                        message_id=message_id,
                        image_paths=image_paths,
                        reply_to_id=message_id,
                    )
                    authorized = self.bridge._is_authorized(incoming)
                    if authorized:
                        if img_key:
                            downloaded = self._download_image(message_id, img_key)
                            if downloaded is not None:
                                image_paths.append(downloaded)
                            elif not text:
                                return
                        print(
                            f"[feishu] message from user={user_id} chat={chat_id}: {text[:80] or '[image]'}",
                            flush=True,
                        )
                        _record_last_peer(user_id, chat_id)
                    self.bridge.handle_message(incoming)
                except Exception as exc:
                    append_error_log("feishu.worker", str(exc), traceback.format_exc())

            threading.Thread(target=_worker, daemon=True, name="lai-feishu-msg").start()
        except Exception as exc:
            append_error_log("feishu.on_message", str(exc), traceback.format_exc())

    def stop(self) -> None:
        """Mark connector stopped so callbacks are ignored immediately and close underlying WS loop."""
        import asyncio

        with self._state_lock:
            self._stopped = True
            ws = self._ws_client
            loop = self._ws_loop
            self._ws_client = None
            self._ws_loop = None
        if ws is not None and hasattr(ws, "_auto_reconnect"):
            try:
                setattr(ws, "_auto_reconnect", False)
            except Exception:
                pass
        if loop is not None and not loop.is_closed():
            async def _graceful_shutdown() -> None:
                # Close the underlying WebSocket transport directly instead of calling
                # lark_oapi's private `_disconnect()`, which races with `_receive_message_loop`
                # and raises `RuntimeError: Lock is not acquired.`.
                if ws is not None:
                    conn = getattr(ws, "_conn", None)
                    if conn is not None and hasattr(conn, "close"):
                        try:
                            await conn.close()
                        except Exception:
                            pass
                current = asyncio.current_task()
                for task in asyncio.all_tasks(loop):
                    if task is not current and not task.done():
                        task.cancel()

            try:
                asyncio.run_coroutine_threadsafe(_graceful_shutdown(), loop)
            except Exception:
                pass

    def run_forever(self) -> None:
        """Start the Feishu WebSocket long connection and block until interrupted."""
        import asyncio
        import lark_oapi.ws.client as lark_ws_client  # type: ignore[import-not-found]

        with self._state_lock:
            if self._stopped:
                return
            # Bind a dedicated event loop to this worker thread so stop/restart works cleanly in lai-daemon
            new_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(new_loop)
            lark_ws_client.loop = new_loop
            self._ws_loop = new_loop

        event_handler = (
            self._lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._on_im_message)
            .build()
        )
        ws_client = self._lark.ws.Client(
            self.app_id,
            self.app_secret,
            event_handler=event_handler,
            log_level=self._lark.LogLevel.INFO,
        )
        with self._state_lock:
            if self._stopped:
                try:
                    new_loop.close()
                except Exception:
                    pass
                self._ws_loop = None
                return
            self._ws_client = ws_client
        if not self.bridge.allowed_users and not self.bridge.allowed_chats:
            print(
                "[feishu] Warning: allowed_users is empty (all users who can reach the bot may chat). "
                "Run `/connect feishu config` to restrict allowed user open_ids.",
                flush=True,
            )
        print(
            f"[feishu] Connecting WebSocket (app_id={self.app_id[:8]}..., session={self.bridge.session_name})...",
            flush=True,
        )
        try:
            ws_client.start()
        except asyncio.CancelledError:
            if not self._stopped:
                raise
        except RuntimeError as exc:
            if not self._stopped:
                raise
            if "Event loop stopped" not in str(exc):
                raise
        finally:
            self._ws_client = None
            self._ws_loop = None
            try:
                if not new_loop.is_closed():
                    pending = asyncio.all_tasks(new_loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        new_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    new_loop.close()
            except Exception:
                pass
            self.bridge.close()
