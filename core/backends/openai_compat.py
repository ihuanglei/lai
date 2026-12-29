"""OpenAI-compatible SSE streaming backend (stdlib-only, zero third-party SDKs)."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any

from core.backends.base import (
    BackendContext,
    InferenceBackend,
    ModelOption,
    ModelSpec,
    passthrough_progress,
)
from core.i18n import t


def _guess_image_mime(b64: str) -> str:
    """Detect common image MIME types from a raw base64 prefix."""
    head = b64[:12]
    if head.startswith("/9j/"):
        return "image/jpeg"
    if head.startswith("iVBOR"):
        return "image/png"
    if head.startswith("UklGR"):
        return "image/webp"
    if head.startswith("R0lGOD"):
        return "image/gif"
    return "image/png"


def _shutdown_http_response_socket(resp: Any) -> None:
    """Force-shutdown the underlying raw socket of an active urllib HTTPResponse."""
    import socket as _socket

    for candidate in (
        getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None),
        getattr(getattr(resp, "fp", None), "_sock", None),
        getattr(resp, "_sock", None),
    ):
        if candidate is not None and hasattr(candidate, "shutdown"):
            try:
                candidate.shutdown(_socket.SHUT_RDWR)
            except Exception:
                pass
            break


def _convert_messages_to_openai(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert internal LAI message history into standard OpenAI Chat Completions format."""
    converted: list[dict[str, Any]] = []
    pending_tool_ids: list[tuple[str, str]] = []
    call_seq = 0
    last_user_idx = max(
        (i for i, m in enumerate(messages) if str(m.get("role") or "") == "user"),
        default=-1,
    )

    for msg_idx, msg in enumerate(messages):
        role = str(msg.get("role") or "")
        content = msg.get("content", "")

        if role == "user":
            pending_tool_ids.clear()
            images = msg.get("images") or []
            if images:
                parts: list[dict[str, Any]] = []
                text = str(content or "")
                if text:
                    parts.append({"type": "text", "text": text})
                for b64 in images:
                    raw_b64 = str(b64)
                    data_uri = (
                        raw_b64
                        if raw_b64.startswith("data:")
                        else f"data:{_guess_image_mime(raw_b64)};base64,{raw_b64}"
                    )
                    parts.append({"type": "image_url", "image_url": {"url": data_uri}})
                converted.append({"role": "user", "content": parts})
            else:
                converted.append({"role": "user", "content": str(content or "")})
            continue

        if role == "assistant":
            pending_tool_ids.clear()
            raw_calls = msg.get("tool_calls") or []
            out_msg: dict[str, Any] = {"role": "assistant", "content": str(content or "")}
            if raw_calls:
                # Forward in-turn reasoning_content for multi-step reasoning models (stripped on later turns).
                reasoning = str(msg.get("reasoning") or "").strip()
                if reasoning and msg_idx > last_user_idx:
                    out_msg["reasoning_content"] = reasoning
                oai_calls: list[dict[str, Any]] = []
                for call in raw_calls:
                    call_seq += 1
                    fn = call.get("function", {}) if isinstance(call, dict) else {}
                    fn_name = str(fn.get("name") or "")
                    fn_args = fn.get("arguments")
                    if isinstance(fn_args, str):
                        args_str = fn_args
                    else:
                        args_str = json.dumps(fn_args or {}, ensure_ascii=False)
                    call_id = str(call.get("id") or f"call_{call_seq}")
                    pending_tool_ids.append((fn_name, call_id))
                    oai_calls.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": fn_name, "arguments": args_str},
                        }
                    )
                out_msg["tool_calls"] = oai_calls
            converted.append(out_msg)
            continue

        if role == "tool":
            tool_name = str(msg.get("tool_name") or "")
            tool_call_id = str(msg.get("tool_call_id") or "")
            if not tool_call_id and pending_tool_ids:
                matched_idx = 0
                for idx, (pname, _) in enumerate(pending_tool_ids):
                    if pname == tool_name:
                        matched_idx = idx
                        break
                _, tool_call_id = pending_tool_ids.pop(matched_idx)
            if not tool_call_id:
                call_seq += 1
                tool_call_id = f"call_{call_seq}"
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": str(content or ""),
                }
            )
            continue

        converted.append({"role": role, "content": str(content or "")})

    return converted


def fetch_openai_models(base_url: str, api_key: str, *, timeout: float = 8.0) -> list[str]:
    """Query `GET {base_url}/models` and return sorted unique model IDs."""
    url = f"{base_url.rstrip('/')}/models"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "User-Agent": "LAI/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    data = parsed.get("data") if isinstance(parsed, dict) else parsed
    if not isinstance(data, list):
        return []
    seen: set[str] = set()
    ids: list[str] = []
    for item in data:
        if isinstance(item, dict) and item.get("id"):
            mid = str(item["id"]).strip()
            if mid and mid not in seen:
                seen.add(mid)
                ids.append(mid)
    return ids


def _extract_http_error(exc: urllib.error.HTTPError) -> str:
    body = ""
    try:
        raw = exc.read().decode("utf-8", errors="replace").strip()
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    err_obj = parsed.get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        body = str(err_obj["message"]).strip()
                    elif isinstance(err_obj, str):
                        body = err_obj.strip()
                    elif parsed.get("message"):
                        body = str(parsed["message"]).strip()
            except json.JSONDecodeError:
                body = raw[:240]
    except Exception:
        pass
    return f"HTTP {exc.code}: {body}" if body else f"HTTP {exc.code}: {exc.reason}"


def _iter_inline_think_events(text: str, state: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Split inline `<think>...</think>` blocks into normalized thinking/content events."""
    buf = state["buf"] + text
    state["buf"] = ""
    while buf:
        if state["in_think"]:
            end_idx = buf.find("</think>")
            if end_idx != -1:
                chunk = buf[:end_idx]
                if chunk:
                    yield {"type": "thinking", "text": chunk}
                state["in_think"] = False
                buf = buf[end_idx + len("</think>") :]
            else:
                keep = min(len(buf), len("</think>") - 1)
                emit, hold = buf[:-keep], buf[-keep:]
                if emit:
                    yield {"type": "thinking", "text": emit}
                state["buf"] = hold
                return
        else:
            start_idx = buf.find("<think>")
            if start_idx != -1:
                before = buf[:start_idx]
                if before:
                    yield {"type": "content", "text": before}
                state["in_think"] = True
                buf = buf[start_idx + len("<think>") :]
            else:
                keep = min(len(buf), len("<think>") - 1)
                emit, hold = buf[:-keep], buf[-keep:]
                if emit:
                    yield {"type": "content", "text": emit}
                state["buf"] = hold
                return


def _flush_inline_think(state: dict[str, Any]) -> Iterator[dict[str, Any]]:
    rem = state.get("buf", "")
    state["buf"] = ""
    if rem:
        yield {"type": "thinking" if state.get("in_think") else "content", "text": rem}


class OpenAICompatBackend(InferenceBackend):
    """Pure-stdlib OpenAI-compatible Chat Completions SSE backend."""

    provider = "openai"

    def __init__(
        self,
        spec: ModelSpec,
        model_opt: ModelOption | None = None,
        api_key: str = "",
        *,
        context: BackendContext | None = None,
    ) -> None:
        self.spec = spec
        self.model_opt = model_opt or spec.default_model
        if self.model_opt is None:
            raise ValueError(f"Provider `{spec.name}` defines no models.")
        self._api_key = (api_key or "").strip()
        self.profile_name = spec.name
        self.remote_model = self.model_opt.id
        self.remote_gpu = spec.title
        self.ctx_size = self.model_opt.ctx_size or 65536
        self._closed_intentionally = False
        self._connected = False
        self._active_resp: Any = None
        self._lock = threading.Lock()

    def display_label(self, *, connected: bool = False) -> str:
        return f"{self.spec.title} ({self.profile_name})"

    def is_alive(self) -> bool:
        return (
            self._connected
            and bool(self.spec.base_url and self._api_key and self.remote_model)
            and (not self._closed_intentionally)
        )

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": "LAI/1.0",
        }

    def connect(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
        timeout: float | None = 15.0,
    ) -> None:
        self._closed_intentionally = False
        if not self.spec.base_url or not self._api_key or not self.remote_model:
            self._connected = False
            raise RuntimeError(t("model.incomplete_profile", name=self.profile_name))
        if self._connected:
            return

        def _probe() -> None:
            url = f"{self.spec.base_url.rstrip('/')}/models"
            req = urllib.request.Request(
                url,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "User-Agent": "LAI/1.0",
                },
                method="GET",
            )
            eff_timeout = float(timeout) if (timeout is not None and timeout > 0) else 10.0
            try:
                with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                    _ = resp.read(256)
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    raise RuntimeError(_extract_http_error(exc)) from exc
                # Non-auth HTTP error on /models (some OpenAI-compatible gateways omit /models)
            except Exception as exc:
                raise RuntimeError(str(exc) or exc.__class__.__name__) from exc

        progress_runner(t("pipe.fetching_status"), _probe)
        with self._lock:
            self._closed_intentionally = False
            self._connected = True

    def close(self) -> None:
        with self._lock:
            self._closed_intentionally = True
            self._connected = False
            resp = self._active_resp
            self._active_resp = None
        if resp is not None:
            _shutdown_http_response_socket(resp)
            try:
                resp.close()
            except Exception:
                pass

    def _build_request_body(self, payload: dict[str, Any]) -> dict[str, Any]:
        messages = _convert_messages_to_openai(payload.get("messages") or [])
        body: dict[str, Any] = {
            "model": self.remote_model,
            "messages": messages,
            "stream": True,
        }
        if payload.get("temperature") is not None:
            body["temperature"] = payload["temperature"]
        if payload.get("max_tokens") is not None:
            body["max_tokens"] = payload["max_tokens"]
        tools = payload.get("tools")
        if tools:
            body["tools"] = tools
        return body

    def stream_chat(
        self,
        payload: dict[str, Any],
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
    ) -> Iterator[dict[str, Any]]:
        with self._lock:
            if self._closed_intentionally:
                return
        url = f"{self.spec.base_url.rstrip('/')}/chat/completions"
        req_data = json.dumps(self._build_request_body(payload), ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=req_data, headers=self._headers(), method="POST")

        try:
            resp = urllib.request.urlopen(req, timeout=120)
        except urllib.error.HTTPError as exc:
            yield {"type": "error", "message": _extract_http_error(exc)}
            return
        except Exception as exc:
            yield {"type": "error", "message": str(exc) or exc.__class__.__name__}
            return

        with self._lock:
            if self._closed_intentionally:
                try:
                    resp.close()
                except Exception:
                    pass
                return
            self._active_resp = resp

        think_state: dict[str, Any] = {"in_think": False, "buf": ""}
        tool_acc: dict[int, dict[str, str]] = {}
        saw_done = False
        finish_reason = ""

        try:
            for raw_line in resp:
                if self._closed_intentionally:
                    return
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    saw_done = True
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("error"):
                    err_obj = chunk["error"]
                    msg = (
                        str(err_obj.get("message", err_obj))
                        if isinstance(err_obj, dict)
                        else str(err_obj)
                    )
                    yield {"type": "error", "message": msg}
                    return

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice0 = choices[0] if isinstance(choices[0], dict) else {}
                if choice0.get("finish_reason"):
                    finish_reason = str(choice0["finish_reason"])
                    saw_done = True
                delta = choice0.get("delta") or {}
                if not isinstance(delta, dict):
                    continue

                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    yield {"type": "thinking", "text": str(reasoning)}

                content = delta.get("content")
                if content:
                    yield from _iter_inline_think_events(str(content), think_state)

                delta_tools = delta.get("tool_calls") or []
                for tc in delta_tools:
                    if not isinstance(tc, dict):
                        continue
                    raw_idx = tc.get("index")
                    idx = int(raw_idx) if raw_idx is not None else 0
                    entry = tool_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        entry["id"] = str(tc["id"])
                    fn = tc.get("function") or {}
                    if isinstance(fn, dict):
                        if fn.get("name"):
                            entry["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            entry["arguments"] += str(fn["arguments"])

            if self._closed_intentionally:
                return

            if not saw_done:
                yield {"type": "error", "message": "Stream ended unexpectedly before completion"}
                return
            if finish_reason and finish_reason not in ("stop", "tool_calls", "function_call", "length"):
                yield {
                    "type": "error",
                    "message": f"Model stopped abnormally (finish_reason={finish_reason})",
                }
                return

            yield from _flush_inline_think(think_state)

            if tool_acc:
                calls: list[dict[str, Any]] = []
                for idx in sorted(tool_acc.keys()):
                    entry = tool_acc[idx]
                    raw_args = entry["arguments"].strip()
                    parsed_args: Any = {}
                    if raw_args:
                        try:
                            loaded = json.loads(raw_args)
                            parsed_args = loaded if isinstance(loaded, dict) else {}
                        except json.JSONDecodeError:
                            parsed_args = {}
                    call_obj: dict[str, Any] = {
                        "function": {"name": entry["name"], "arguments": parsed_args}
                    }
                    if entry["id"]:
                        call_obj["id"] = entry["id"]
                    calls.append(call_obj)
                yield {"type": "tool_calls", "calls": calls}

            yield {"type": "done"}
        except Exception as exc:
            if self._closed_intentionally:
                return
            yield {"type": "error", "message": str(exc) or exc.__class__.__name__}
        finally:
            with self._lock:
                if self._active_resp is resp:
                    self._active_resp = None
            try:
                resp.close()
            except Exception:
                pass

    def request_status(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
    ) -> str:
        def _probe() -> str:
            t0 = time.monotonic()
            url = f"{self.spec.base_url.rstrip('/')}/models"
            req = urllib.request.Request(
                url,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "User-Agent": "LAI/1.0",
                },
                method="GET",
            )
            status_line = "reachable"
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    _ = resp.read(256)
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                status_line = f"OK ({elapsed_ms} ms)"
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    raise RuntimeError(_extract_http_error(exc)) from exc
                chat_url = f"{self.spec.base_url.rstrip('/')}/chat/completions"
                ping_body = json.dumps(
                    {
                        "model": self.remote_model,
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 1,
                        "stream": False,
                    }
                ).encode("utf-8")
                chat_req = urllib.request.Request(
                    chat_url,
                    data=ping_body,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                        "User-Agent": "LAI/1.0",
                    },
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(chat_req, timeout=15) as resp:
                        _ = resp.read(512)
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    status_line = f"OK ({elapsed_ms} ms)"
                except urllib.error.HTTPError as exc2:
                    raise RuntimeError(_extract_http_error(exc2)) from exc2
            return t(
                "backend.status_summary",
                title=self.spec.title,
                profile=self.profile_name,
                endpoint=self.spec.base_url,
                model=self.remote_model,
                ctx_size=self.ctx_size,
                health=status_line,
            )

        return progress_runner(t("pipe.fetching_status"), _probe)
