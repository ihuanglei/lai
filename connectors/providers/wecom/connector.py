"""WeCom (Enterprise WeChat) AI Bot WebSocket connector (no public IP required).

Connects outbound to WeCom's official WebSocket gateway (`wss://openws.work.weixin.qq.com`)
using `bot_id` + `secret`, handles `aibot_subscribe`, 30s heartbeat, auto-reconnect,
and streaming `aibot_respond_msg` / proactive `aibot_send_msg` (plus optional Webhook fallback).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import config  # noqa: F401 - ensures `.env` is loaded
from connectors.base import (
    BaseConnector,
    ChannelBridge,
    ChannelCallbacks,
    IncomingMessage,
    validate_sendable_file,
)
from core.fs import atomic_write_json, file_lock
from core.logging import append_error_log
from core.workspace import get_workspace_dir

DEFAULT_WECOM_WS_URL = "wss://openws.work.weixin.qq.com"
_HEARTBEAT_INTERVAL_SEC = 30.0
_AT_MENTION_RE = re.compile(r"^@\S+\s+")


def _peer_cache_file() -> Path:
    return get_workspace_dir() / "wecom_peer.json"


def _load_last_peer() -> dict[str, Any]:
    path = _peer_cache_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _record_last_peer(user_id: str, chat_id: str, chat_type: int = 1) -> None:
    if not user_id and not chat_id:
        return
    try:
        path = _peer_cache_file()
        with file_lock(path.with_suffix(".lock")):
            data = _load_last_peer()
            if user_id:
                data["last_user_id"] = user_id
            if chat_id:
                data["last_chat_id"] = chat_id
            data["last_chat_type"] = int(chat_type or 1)
            atomic_write_json(path, data)
    except Exception:
        pass


def clean_wecom_text(raw: str) -> str:
    """Strip leading `@Bot` mentions and surrounding whitespace from WeCom message text."""
    text = (raw or "").strip()
    while _AT_MENTION_RE.match(text):
        text = _AT_MENTION_RE.sub("", text, count=1).strip()
    return text


def infer_chat_type(chat_id: str, raw_chat_type: Any = None) -> int:
    """Infer WeCom `chat_type` (`1` = single/direct, `2` = group)."""
    if isinstance(raw_chat_type, int) and raw_chat_type in (1, 2):
        return raw_chat_type
    if isinstance(raw_chat_type, str):
        low = raw_chat_type.strip().lower()
        if low in ("group", "2"):
            return 2
        if low in ("single", "direct", "1"):
            return 1
    cid = (chat_id or "").strip()
    if cid.startswith(("wr", "R_", "chat_")):
        return 2
    return 1


def generate_req_id(prefix: str = "lai") -> str:
    return f"{prefix}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"


def build_subscribe_frame(bot_id: str, secret: str, req_id: str = "") -> dict[str, Any]:
    return {
        "cmd": "aibot_subscribe",
        "headers": {"req_id": req_id or generate_req_id("sub")},
        "body": {
            "bot_id": bot_id,
            "secret": secret,
        },
    }


def build_respond_stream_frame(
    req_id: str,
    chat_id: str,
    stream_id: str,
    content: str,
    *,
    finish: bool,
) -> dict[str, Any]:
    return {
        "cmd": "aibot_respond_msg",
        "headers": {"req_id": req_id},
        "body": {
            "chatid": chat_id,
            "msgtype": "stream",
            "stream": {
                "id": stream_id,
                "content": content,
                "finish": bool(finish),
            },
        },
    }


def build_send_msg_frame(
    chat_id: str,
    content: str,
    *,
    chat_type: int | None = None,
    req_id: str = "",
) -> dict[str, Any]:
    return {
        "cmd": "aibot_send_msg",
        "headers": {"req_id": req_id or generate_req_id("send")},
        "body": {
            "chatid": chat_id,
            "chat_type": infer_chat_type(chat_id, chat_type),
            "msgtype": "markdown",
            "markdown": {"content": content},
        },
    }


def parse_inbound_callback(frame: dict[str, Any]) -> tuple[IncomingMessage, str, int] | None:
    """Parse an inbound `aibot_msg_callback` frame into `(IncomingMessage, req_id, chat_type)`."""
    if not isinstance(frame, dict) or frame.get("cmd") != "aibot_msg_callback":
        return None
    headers = frame.get("headers") if isinstance(frame.get("headers"), dict) else {}
    body = frame.get("body") if isinstance(frame.get("body"), dict) else {}
    req_id = str(headers.get("req_id") or "")
    msg_id = str(body.get("msgid") or req_id or "")

    from_obj = body.get("from") if isinstance(body.get("from"), dict) else {}
    user_id = str(from_obj.get("userid") or body.get("userid") or "").strip()
    chat_type = infer_chat_type(str(body.get("chatid") or ""), body.get("chattype") or body.get("chat_type"))
    chat_id = str(body.get("chatid") or user_id).strip()
    if not chat_id:
        return None

    msg_type = str(body.get("msgtype") or "text").strip().lower()
    raw_text = ""
    if msg_type == "text":
        text_obj = body.get("text") if isinstance(body.get("text"), dict) else {}
        raw_text = str(text_obj.get("content") or "")
    elif msg_type == "mixed":
        mixed_obj = body.get("mixed") if isinstance(body.get("mixed"), dict) else {}
        items = mixed_obj.get("msg_item") if isinstance(mixed_obj.get("msg_item"), list) else []
        parts: list[str] = []
        for item in items:
            if isinstance(item, dict) and item.get("msgtype") == "text":
                t_obj = item.get("text") if isinstance(item.get("text"), dict) else {}
                if t_obj.get("content"):
                    parts.append(str(t_obj["content"]))
        raw_text = "\n".join(parts)
    else:
        return None

    clean_text = clean_wecom_text(raw_text)
    if not clean_text:
        return None

    incoming = IncomingMessage(
        platform="wecom",
        chat_id=chat_id,
        user_id=user_id,
        text=clean_text,
        message_id=msg_id,
        reply_to_id=req_id,
    )
    return incoming, req_id, chat_type


def send_webhook_markdown(webhook_url: str, text: str, *, timeout: float = 15.0) -> str:
    """Send a Markdown notification to a WeCom group robot Webhook URL."""
    url = (webhook_url or "").strip()
    if not url:
        raise ValueError("Missing WeCom webhook_url.")
    payload = json.dumps(
        {"msgtype": "markdown", "markdown": {"content": text}},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "LAI/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"WeCom webhook HTTP {exc.code}: {body or exc.reason}") from exc
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and int(data.get("errcode", 0)) != 0:
            raise RuntimeError(f"WeCom webhook error ({data.get('errcode')}): {data.get('errmsg')}")
    except json.JSONDecodeError:
        pass
    return generate_req_id("webhook")


class WeComConnector(BaseConnector):
    """WeCom AI Bot WebSocket long-connection connector (no public IP required)."""

    platform = "wecom"

    def __init__(
        self,
        bot_id: str,
        secret: str,
        *,
        webhook_url: str = "",
        ws_url: str = "",
        session_name: str = "lai",
        remote_dir: str = "/content/lai",
        think: bool = True,
        allowed_users: set[str] | None = None,
        allowed_chats: set[str] | None = None,
    ) -> None:
        self.bot_id = bot_id.strip()
        self.secret = secret.strip()
        self.webhook_url = webhook_url.strip()
        self.ws_url = (ws_url or os.getenv("WECOM_WS_URL", "") or DEFAULT_WECOM_WS_URL).strip()
        if not self.bot_id or not self.secret:
            raise ValueError(
                "Missing WeCom bot_id or secret. "
                "Run `/connect wecom config` to save them securely in `.secrets.json`."
            )

        self._default_users = sorted(allowed_users or set())
        self._default_chats = sorted(allowed_chats or set())
        self._state_lock = threading.Lock()
        self._stopped = False
        self._ws: Any = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._active_streams: dict[str, tuple[str, str]] = {}  # stream_id -> (req_id, chat_id)
        self._streams_lock = threading.Lock()

        self.bridge = ChannelBridge(
            callbacks=ChannelCallbacks(
                send_text=self._bridge_send_text,
                update_text=self._bridge_update_text,
                send_file=self.send_file,
            ),
            session_name=session_name,
            remote_dir=remote_dir,
            think=think,
            allowed_users=allowed_users,
            allowed_chats=allowed_chats,
        )

    @staticmethod
    def _import_websockets() -> Any:
        try:
            import websockets  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "WeCom connector requires the `websockets` package.\n"
                "Install it in your local venv:\n"
                "  .venv/bin/pip install websockets"
            ) from exc
        return websockets

    def default_target(self) -> str:
        if self._default_users:
            return self._default_users[0]
        if self._default_chats:
            return self._default_chats[0]
        peer = _load_last_peer()
        target = str(peer.get("last_chat_id") or peer.get("last_user_id") or "").strip()
        if target:
            return target
        if self.webhook_url:
            return "webhook"
        return ""

    def _send_frame_on_live_ws(self, frame: dict[str, Any], timeout: float = 10.0) -> bool:
        with self._state_lock:
            ws = self._ws
            loop = self._ws_loop
        if ws is None or loop is None or loop.is_closed():
            return False
        payload = json.dumps(frame, ensure_ascii=False)
        fut = asyncio.run_coroutine_threadsafe(ws.send(payload), loop)
        fut.result(timeout=timeout)
        return True

    def _bridge_send_text(self, chat_id: str, text: str, reply_to_id: str = "") -> str:
        """Send an initial reply frame (streaming placeholder when `reply_to_id` is present)."""
        if reply_to_id:
            stream_id = generate_req_id("stream")
            frame = build_respond_stream_frame(
                req_id=reply_to_id,
                chat_id=chat_id,
                stream_id=stream_id,
                content=text,
                finish=False,
            )
            if self._send_frame_on_live_ws(frame):
                with self._streams_lock:
                    self._active_streams[stream_id] = (reply_to_id, chat_id)
                return stream_id
        return self.send_message(chat_id, text)

    def _bridge_update_text(self, message_id: str, text: str) -> None:
        """Finalize a streaming reply (`finish=True`) using the tracked `stream_id`."""
        with self._streams_lock:
            entry = self._active_streams.pop(message_id, None)
        if entry is None:
            return
        req_id, chat_id = entry
        frame = build_respond_stream_frame(
            req_id=req_id,
            chat_id=chat_id,
            stream_id=message_id,
            content=text,
            finish=True,
        )
        self._send_frame_on_live_ws(frame)

    def send_message(self, target: str, text: str) -> str:
        """Proactively send a Markdown message via live WS, Webhook, or short-lived WS."""
        clean_target = (target or "").strip()
        if self.webhook_url and clean_target.lower() == "webhook":
            return send_webhook_markdown(self.webhook_url, text)

        req_id = generate_req_id("send")
        frame = build_send_msg_frame(clean_target, text, req_id=req_id)
        try:
            if self._send_frame_on_live_ws(frame):
                return req_id
        except Exception as exc:
            append_error_log("wecom.send_live_ws", str(exc))

        if self.webhook_url:
            return send_webhook_markdown(self.webhook_url, text)

        # Fallback: open a short-lived WebSocket connection to deliver the proactive message
        return self._send_via_oneshot_ws(frame, req_id)

    def _send_via_oneshot_ws(self, frame: dict[str, Any], req_id: str) -> str:
        websockets = self._import_websockets()

        async def _deliver() -> None:
            async with websockets.connect(self.ws_url, open_timeout=15, close_timeout=5) as ws:
                sub = build_subscribe_frame(self.bot_id, self.secret)
                await ws.send(json.dumps(sub, ensure_ascii=False))
                raw_ack = await asyncio.wait_for(ws.recv(), timeout=10)
                ack = json.loads(raw_ack) if isinstance(raw_ack, str) else {}
                if isinstance(ack, dict) and int(ack.get("errcode", 0)) != 0:
                    raise RuntimeError(f"WeCom auth failed ({ack.get('errcode')}): {ack.get('errmsg')}")
                await ws.send(json.dumps(frame, ensure_ascii=False))
                try:
                    raw_res = await asyncio.wait_for(ws.recv(), timeout=5)
                    res = json.loads(raw_res) if isinstance(raw_res, str) else {}
                    if isinstance(res, dict) and int(res.get("errcode", 0)) != 0:
                        raise RuntimeError(f"WeCom send failed ({res.get('errcode')}): {res.get('errmsg')}")
                except asyncio.TimeoutError:
                    pass

        asyncio.run(_deliver())
        return req_id

    def send_file(self, chat_id: str, file_path: Path, caption: str = "") -> None:
        """Validate outbound file against the workspace sandbox and notify recipient."""
        safe_path = validate_sendable_file(file_path)
        note = caption.strip() if caption and caption.strip() else safe_path.name
        self.send_message(
            chat_id,
            f"📎 **{safe_path.name}**\n> {note}（文件已保存于本地工作区 `{safe_path.name}`）",
        )

    def _dispatch_inbound_frame(self, frame: dict[str, Any]) -> None:
        if self._stopped:
            return
        parsed = parse_inbound_callback(frame)
        if parsed is None:
            return
        incoming, _, chat_type = parsed

        def _worker() -> None:
            try:
                if self._stopped:
                    return
                if self.bridge._is_authorized(incoming):
                    _record_last_peer(incoming.user_id, incoming.chat_id, chat_type=chat_type)
                self.bridge.handle_message(incoming)
            except Exception as exc:
                append_error_log("wecom.worker", str(exc), traceback.format_exc())

        threading.Thread(target=_worker, daemon=True, name="lai-wecom-msg").start()

    def stop(self) -> None:
        """Gracefully close the active WebSocket and cancel background tasks."""
        with self._state_lock:
            self._stopped = True
            ws = self._ws
            loop = self._ws_loop
            self._ws = None
            self._ws_loop = None

        if loop is not None and not loop.is_closed():
            async def _shutdown() -> None:
                if ws is not None:
                    try:
                        await ws.close()
                    except Exception:
                        pass
                current = asyncio.current_task()
                for task in asyncio.all_tasks(loop):
                    if task is not current and not task.done():
                        task.cancel()

            try:
                asyncio.run_coroutine_threadsafe(_shutdown(), loop)
            except Exception:
                pass

    async def _run_connection_loop(self, websockets: Any) -> None:
        backoff = 1.0
        while not self._stopped:
            try:
                print(
                    f"[wecom] Connecting WebSocket (bot_id={self.bot_id[:8]}..., session={self.bridge.session_name})...",
                    flush=True,
                )
                async with websockets.connect(
                    self.ws_url,
                    ping_interval=None,
                    open_timeout=15,
                    close_timeout=5,
                ) as ws:
                    with self._state_lock:
                        if self._stopped:
                            await ws.close()
                            return
                        self._ws = ws

                    sub = build_subscribe_frame(self.bot_id, self.secret)
                    await ws.send(json.dumps(sub, ensure_ascii=False))
                    raw_ack = await asyncio.wait_for(ws.recv(), timeout=10)
                    ack = json.loads(raw_ack) if isinstance(raw_ack, str) else {}
                    if isinstance(ack, dict) and int(ack.get("errcode", 0)) != 0:
                        raise RuntimeError(
                            f"WeCom aibot_subscribe failed ({ack.get('errcode')}): {ack.get('errmsg')}"
                        )

                    print("[wecom] Connected and subscribed to WeCom AI Bot gateway.", flush=True)
                    backoff = 1.0

                    async def _heartbeat() -> None:
                        while not self._stopped:
                            await asyncio.sleep(_HEARTBEAT_INTERVAL_SEC)
                            ping_frame = {
                                "cmd": "ping",
                                "headers": {"req_id": generate_req_id("ping")},
                            }
                            await ws.send(json.dumps(ping_frame))

                    hb_task = asyncio.create_task(_heartbeat())
                    try:
                        async for raw_msg in ws:
                            if self._stopped:
                                break
                            if not isinstance(raw_msg, str):
                                continue
                            try:
                                frame = json.loads(raw_msg)
                            except json.JSONDecodeError:
                                continue
                            if isinstance(frame, dict) and frame.get("cmd") == "aibot_msg_callback":
                                self._dispatch_inbound_frame(frame)
                    finally:
                        hb_task.cancel()
                        try:
                            await hb_task
                        except (asyncio.CancelledError, Exception):
                            pass
                        with self._state_lock:
                            if self._ws is ws:
                                self._ws = None
            except asyncio.CancelledError:
                if self._stopped:
                    return
                raise
            except Exception as exc:
                if self._stopped:
                    return
                err_str = str(exc) or exc.__class__.__name__
                print(f"[wecom] Disconnected ({err_str}); reconnecting in {backoff:.0f}s...", flush=True)
                append_error_log("wecom.ws", err_str)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)

    def run_forever(self) -> None:
        """Start the WeCom WebSocket long connection and block until stopped."""
        websockets = self._import_websockets()

        with self._state_lock:
            if self._stopped:
                return
            new_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(new_loop)
            self._ws_loop = new_loop

        if not self.bridge.allowed_users and not self.bridge.allowed_chats:
            print(
                "[wecom] Warning: allowed_users is empty (all users who can reach the bot may chat). "
                "Run `/connect wecom config` to restrict allowed user IDs.",
                flush=True,
            )

        try:
            new_loop.run_until_complete(self._run_connection_loop(websockets))
        except asyncio.CancelledError:
            if not self._stopped:
                raise
        finally:
            with self._state_lock:
                self._ws = None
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
