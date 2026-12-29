#!/usr/bin/env python3
"""Local Ollama inference bridge (Python stdlib only, connects to 127.0.0.1).

Supported modes:
1. Persistent stdio NDJSON server (`--stdio`, reused over a single SSH pipe).
2. Multi-turn Base64 JSON (`--messages-b64`, optional `--tools-b64`).
3. Single-turn prompt / Base64 / stdin pipe (`-p`, `--b64`, or piped stdin).
4. Single `.md` file or batch directory processing.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

try:
    import config
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import config


def _detect_ollama_loaded_model(base_url: str = config.BASE_URL) -> str:
    """Query local 127.0.0.1 Ollama for the currently loaded or installed model."""
    for endpoint in ("/api/ps", "/api/tags"):
        try:
            req = urllib.request.Request(f"{base_url.rstrip('/')}{endpoint}", method="GET")
            with urllib.request.urlopen(req, timeout=2) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            models = data.get("models") or []
            if models and isinstance(models[0], dict):
                name = str(models[0].get("name") or models[0].get("model") or "").strip()
                if name:
                    return name
        except Exception:
            continue
    return ""


def resolve_model(explicit_model: str = "") -> str:
    if explicit_model:
        return explicit_model
    env_model = os.getenv("OLLAMA_MODEL", "").strip()
    if env_model:
        return env_model
    if config.ACTIVE_MODEL_FILE.exists():
        active = config.ACTIVE_MODEL_FILE.read_text(encoding="utf-8").strip()
        if active:
            return active
    detected = _detect_ollama_loaded_model()
    if detected:
        return detected
    return config.OLLAMA_MODEL


def build_user_content(content: str, instruction: str | None = None) -> str:
    content = content.strip()
    if instruction:
        return f"{instruction.strip()}\n\n---\n\n{content}"
    return content


TOOL_CALLS_SENTINEL = "__LAI_TOOL_CALLS__:"


def chat_completion(
    messages: list[dict[str, str]],
    model: str = "",
    base_url: str = config.BASE_URL,
    temperature: float = config.DEFAULT_TEMPERATURE,
    max_tokens: int = config.DEFAULT_MAX_TOKENS,
    ctx_size: int = config.CTX_SIZE,
    stream: bool = False,
    enable_thinking: bool = False,
    tools: list[dict] | None = None,
) -> str:
    """Send a multi-turn chat request to local 127.0.0.1 Ollama `/api/chat` and return the full text."""
    target_model = resolve_model(model)
    payload: dict = {
        "model": target_model,
        "messages": messages,
        "stream": stream,
        "think": enable_thinking,
        "options": {
            "temperature": temperature,
            "num_predict": max_tokens,
            "num_ctx": ctx_size,
        },
    }
    if tools:
        payload["tools"] = tools

    req = urllib.request.Request(
        url=f"{base_url.rstrip('/')}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            if not stream:
                data = json.loads(resp.read().decode("utf-8"))
                msg = data.get("message", {})
                out = msg.get("content", "")
                if msg.get("tool_calls"):
                    out += f"\n{TOOL_CALLS_SENTINEL}{json.dumps(msg['tool_calls'], ensure_ascii=False)}\n"
                return out

            chunks: list[str] = []
            collected_tool_calls: list[dict] = []
            in_thinking = False
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                event = json.loads(line)
                msg = event.get("message", {})

                thinking = msg.get("thinking")
                if thinking:
                    if not in_thinking:
                        print("<think>\n", end="", flush=True)
                        in_thinking = True
                    print(thinking, end="", flush=True)

                delta = msg.get("content")
                if delta:
                    if in_thinking:
                        print("\n</think>\n", end="", flush=True)
                        in_thinking = False
                    print(delta, end="", flush=True)
                    chunks.append(delta)

                if msg.get("tool_calls"):
                    collected_tool_calls.extend(msg["tool_calls"])

                if event.get("done"):
                    break

            if in_thinking:
                print("\n</think>", end="", flush=True)
            if collected_tool_calls:
                print(
                    f"\n{TOOL_CALLS_SENTINEL}{json.dumps(collected_tool_calls, ensure_ascii=False)}",
                    flush=True,
                )
            else:
                print(flush=True)
            return "".join(chunks)
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"无法连接到本地 Ollama 服务 {base_url}，请先运行 `python init_model.py` 启动服务。详情: {exc}"
        ) from exc


def ask(
    content: str,
    instruction: str | None = None,
    system: str = config.DEFAULT_SYSTEM_PROMPT,
    model: str = "",
    base_url: str = config.BASE_URL,
    temperature: float = config.DEFAULT_TEMPERATURE,
    max_tokens: int = config.DEFAULT_MAX_TOKENS,
    stream: bool = False,
    enable_thinking: bool = False,
) -> str:
    """Send a single-turn inference request to local 127.0.0.1 Ollama and return the full text."""
    messages: list[dict[str, Any]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": build_user_content(content, instruction)})
    return chat_completion(
        messages=messages,
        model=model,
        base_url=base_url,
        temperature=temperature,
        max_tokens=max_tokens,
        stream=stream,
        enable_thinking=enable_thinking,
    )


def _emit_ndjson(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _detect_gpu_name() -> str:
    """Return a short GPU label (e.g. 'Tesla T4', 'L4', 'A100') from nvidia-smi."""
    try:
        nv = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        first = next((ln.strip() for ln in (nv.stdout or "").splitlines() if ln.strip()), "")
        if first.startswith("NVIDIA "):
            first = first[len("NVIDIA ") :].strip()
        return first
    except Exception:
        return ""


def run_stdio_server(base_url: str, default_model: str = "") -> None:
    """Persistent stdio server: read JSON requests line-by-line from stdin and emit NDJSON events to stdout."""
    _emit_ndjson({"type": "ready", "model": resolve_model(default_model), "gpu": _detect_gpu_name()})

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req_obj = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit_ndjson({"type": "error", "message": f"请求 JSON 解析失败: {exc}"})
            continue

        cmd = req_obj.get("cmd", "chat")
        if cmd == "ping":
            _emit_ndjson({"type": "pong"})
            continue

        if cmd == "status":
            try:
                nv = subprocess.run(
                    [
                        "nvidia-smi",
                        "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                        "--format=csv",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                env = os.environ.copy()
                env["OLLAMA_HOST"] = f"{config.HOST}:{config.PORT}"
                ps = subprocess.run(
                    ["ollama", "ps"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                text = (nv.stdout or "").strip() + "\n--- ollama ps ---\n" + (ps.stdout or "").strip()
                _emit_ndjson({"type": "status", "text": text.strip()})
            except Exception as exc:
                _emit_ndjson({"type": "error", "message": f"获取状态失败: {exc}"})
            continue

        messages = req_obj.get("messages") or []
        tools = req_obj.get("tools") or None
        model = resolve_model(str(req_obj.get("model") or default_model))
        temperature = float(req_obj.get("temperature", config.DEFAULT_TEMPERATURE))
        max_tokens = int(req_obj.get("max_tokens", config.DEFAULT_MAX_TOKENS))
        ctx_size = int(req_obj.get("ctx_size", config.CTX_SIZE))
        enable_thinking = bool(req_obj.get("think", False))

        payload: dict = {
            "model": model,
            "messages": messages,
            "stream": True,
            "think": enable_thinking,
            "options": {
                "temperature": temperature,
                "num_predict": max_tokens,
                "num_ctx": ctx_size,
            },
        }
        if tools:
            payload["tools"] = tools

        http_req = urllib.request.Request(
            url=f"{base_url.rstrip('/')}/api/chat",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(http_req, timeout=600) as resp:
                collected_calls: list[dict] = []
                saw_done = False
                saw_error = False
                for resp_raw in resp:
                    resp_line = resp_raw.decode("utf-8", errors="replace").strip()
                    if not resp_line:
                        continue
                    event = json.loads(resp_line)
                    if event.get("error"):
                        saw_error = True
                        _emit_ndjson({"type": "error", "message": str(event["error"])})
                        break
                    msg = event.get("message", {})
                    thinking = msg.get("thinking")
                    if thinking:
                        _emit_ndjson({"type": "thinking", "text": thinking})
                    delta = msg.get("content")
                    if delta:
                        _emit_ndjson({"type": "content", "text": delta})
                    if msg.get("tool_calls"):
                        collected_calls.extend(msg["tool_calls"])
                    if event.get("done"):
                        saw_done = True
                        break
                if saw_error:
                    continue
                if not saw_done:
                    _emit_ndjson({"type": "error", "message": "Ollama stream ended unexpectedly before completion"})
                    continue
                if collected_calls:
                    _emit_ndjson({"type": "tool_calls", "calls": collected_calls})
                _emit_ndjson({"type": "done"})
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace").strip()
                parsed_err = json.loads(body)
                if isinstance(parsed_err, dict) and parsed_err.get("error"):
                    body = str(parsed_err["error"])
            except Exception:
                pass
            _emit_ndjson({"type": "error", "message": f"Ollama 返回 HTTP {exc.code}: {body or exc.reason}"})
        except Exception as exc:
            _emit_ndjson({"type": "error", "message": f"调用 Ollama 失败: {exc}"})


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="调用本地 127.0.0.1 Ollama 对 Markdown 进行推理")
    p.add_argument("input", nargs="?", help="输入 .md 文件或目录路径；留空则从 -p 或 stdin 读取")
    p.add_argument("--stdio", action="store_true", help="常驻管道模式（供本地 chat 复用单条 SSH 长连接）")
    p.add_argument("-m", "--model", default="", help="指定 Ollama 模型名（留空则自动读取当前已加载模型）")
    p.add_argument("-p", "--prompt", default="", help="直接传入文本作为 prompt（无需文件）")
    p.add_argument("--b64", default="", help="传入 Base64 编码的 UTF-8 文本")
    p.add_argument("--messages-b64", default="", help="传入 Base64 编码的多轮 messages JSON")
    p.add_argument("--tools-b64", default="", help="传入 Base64 编码的 Ollama tools Schema JSON")
    p.add_argument("-i", "--instruction", default="", help="附加在文档前的处理指令（如：总结要点）")
    p.add_argument("-s", "--system", default=config.DEFAULT_SYSTEM_PROMPT, help="System Prompt")
    p.add_argument("-o", "--output", default="", help="输出文件或目录路径（留空则打印到终端）")
    p.add_argument("--port", type=int, default=config.PORT, help="本地服务端口（默认 11434）")
    p.add_argument("--temperature", type=float, default=config.DEFAULT_TEMPERATURE, help="采样温度")
    p.add_argument("--max-tokens", type=int, default=config.DEFAULT_MAX_TOKENS, help="最大生成 token 数")
    p.add_argument("--think", action="store_true", help="开启模型思考模式（Qwen3 默认关闭以秒出结果）")
    p.add_argument("--no-stream", action="store_true", help="关闭流式输出")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    base_url = f"http://{config.HOST}:{args.port}"

    if args.stdio:
        run_stdio_server(base_url=base_url, default_model=args.model)
        return

    use_stream = (not args.no_stream) and (not args.output)

    # Mode 0: Multi-turn messages JSON
    if args.messages_b64:
        messages = json.loads(base64.b64decode(args.messages_b64).decode("utf-8"))
        tools = json.loads(base64.b64decode(args.tools_b64).decode("utf-8")) if args.tools_b64 else None
        result = chat_completion(
            messages=messages,
            model=args.model,
            base_url=base_url,
            temperature=args.temperature,
            max_tokens=args.max_tokens,
            stream=use_stream,
            enable_thinking=args.think,
            tools=tools,
        )
        if not use_stream:
            print(result)
        return

    # Mode 1: Batch directory processing
    if args.input and Path(args.input).is_dir():
        in_dir = Path(args.input)
        out_dir = Path(args.output) if args.output else in_dir / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True)
        md_files = sorted(in_dir.glob("*.md"))
        if not md_files:
            print(f"[infer] 目录 {in_dir} 下未找到 .md 文件", file=sys.stderr)
            return
        for idx, md_file in enumerate(md_files, 1):
            print(f"[infer] ({idx}/{len(md_files)}) 处理中: {md_file.name}", flush=True)
            text = md_file.read_text(encoding="utf-8")
            result = ask(
                content=text,
                instruction=args.instruction or None,
                system=args.system,
                model=args.model,
                base_url=base_url,
                temperature=args.temperature,
                max_tokens=args.max_tokens,
                stream=False,
                enable_thinking=args.think,
            )
            out_file = out_dir / md_file.name
            out_file.write_text(result, encoding="utf-8")
            print(f"[infer] 已保存: {out_file}", flush=True)
        return

    # Mode 2: Single file / inline prompt / Base64 / stdin pipe
    if args.b64:
        content = base64.b64decode(args.b64).decode("utf-8")
    elif args.prompt:
        content = args.prompt
    elif args.input:
        in_path = Path(args.input)
        if not in_path.exists():
            raise FileNotFoundError(f"找不到输入文件: {in_path}")
        content = in_path.read_text(encoding="utf-8")
    elif not sys.stdin.isatty():
        content = sys.stdin.read()
    else:
        print(
            "请提供输入：文件路径、-p/--prompt 文本，或通过管道传入（例如 `cat doc.md | python infer.py`）。",
            file=sys.stderr,
        )
        sys.exit(1)

    result = ask(
        content=content,
        instruction=args.instruction or None,
        system=args.system,
        model=args.model,
        base_url=base_url,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        stream=use_stream,
        enable_thinking=args.think,
    )

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(result, encoding="utf-8")
        print(f"[infer] 已保存到 {out_path}", flush=True)
    elif not use_stream:
        print(result)


if __name__ == "__main__":
    main()
