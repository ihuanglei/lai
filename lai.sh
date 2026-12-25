#!/usr/bin/env bash
# Drive Colab GPU + Ollama inference locally via google-colab-cli (127.0.0.1 only, no public port)
#
# Usage:
#   ./lai.sh [-c] [doc.md ...]                 Launch full-screen Textual TUI (default; -c continues last chat)
#   ./lai.sh start [L4|T4]                     Start Colab runtime (default L4), install Ollama, pull model
#   ./lai.sh sync [L4|T4]                      Reuse existing session (default L4): upload scripts & run init_model.py
#   ./lai.sh chat|tui [-c] [doc.md ...]        Explicit alias for launching Textual TUI
#   ./lai.sh connect feishu [start|stop|...]   Connect LAI to Feishu via WebSocket (no public IP needed)
#   cat doc.md | ./lai.sh ask "instruction"    Pipe local .md text for inference (never touches Colab disk)
#   ./lai.sh ask-file doc.md "inst" [out]      Run inference on a local file, optionally save output locally
#   ./lai.sh status                            Check remote GPU VRAM and Ollama status
#   ./lai.sh usage                             Check Colab compute unit balance and burn rate
#   ./lai.sh logs                              Tail remote Ollama server logs
#   ./lai.sh stop                              Release Colab runtime (stops compute unit billing)
#   ./lai.sh version                           Show current LAI version
#   ./lai.sh update [--check]                  Check or update LAI from Git remote (like `agy update`)
#   ./lai.sh help                              Show this help message

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SESSION="${LAI_SESSION:-lai}"
REMOTE_DIR="/content/lai"

usage() {
  sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
}

require_colab() {
  if ! command -v colab >/dev/null 2>&1; then
    echo "[lai] 未找到 colab 命令，请确认 google-colab-cli 已安装并在 PATH 中。" >&2
    exit 1
  fi
}

resolve_preset() {
  local gpu="${1:-L4}"
  local gpu_upper
  gpu_upper="$(printf "%s" "$gpu" | tr '[:lower:]' '[:upper:]')"

  RESOLVED_MODEL="${OLLAMA_MODEL:-}"
  RESOLVED_CTX="${LAI_CTX_SIZE:-}"

  if [[ -z "$RESOLVED_MODEL" ]]; then
    if [[ "$gpu_upper" == "L4" ]]; then
      RESOLVED_MODEL="hf.co/unsloth/Qwen3.5-35B-A3B-GGUF:UD-IQ4_XS"
      RESOLVED_CTX="${RESOLVED_CTX:-16384}"
    else
      RESOLVED_MODEL="qwen3:8b"
      RESOLVED_CTX="${RESOLVED_CTX:-8192}"
    fi
  else
    RESOLVED_CTX="${RESOLVED_CTX:-8192}"
  fi
}

upload_scripts() {
  colab ssh -s "$SESSION" -- "mkdir -p ${REMOTE_DIR}"
  colab upload -s "$SESSION" "${SCRIPT_DIR}/config.py" "${REMOTE_DIR}/config.py"
  colab upload -s "$SESSION" "${SCRIPT_DIR}/remote/init_model.py" "${REMOTE_DIR}/init_model.py"
  colab upload -s "$SESSION" "${SCRIPT_DIR}/remote/infer.py" "${REMOTE_DIR}/infer.py"
}

run_remote_init() {
  local env_str="OLLAMA_MODEL='${RESOLVED_MODEL}' LAI_CTX_SIZE='${RESOLVED_CTX}'"
  colab ssh -s "$SESSION" -- "${env_str} python3 ${REMOTE_DIR}/init_model.py"
}

cmd_start() {
  local gpu="${1:-L4}"
  resolve_preset "$gpu"

  echo "[lai] 1/4 创建 Colab 会话: session=${SESSION}, gpu=${gpu}"
  colab new -s "$SESSION" --gpu "$gpu"

  echo "[lai] 2/4 上传脚手架脚本到 ${REMOTE_DIR}"
  upload_scripts

  echo "[lai] 3/4 检查 GPU"
  colab ssh -s "$SESSION" -- "nvidia-smi --query-gpu=name,memory.total --format=csv"

  echo "[lai] 4/4 初始化 Ollama 并加载模型 (model=${RESOLVED_MODEL}, ctx=${RESOLVED_CTX})"
  run_remote_init

  if [[ "${LAI_SKIP_PIPE_DAEMON:-0}" != "1" ]]; then
    local py_bin="python3"
    if [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]]; then
      py_bin="${SCRIPT_DIR}/.venv/bin/python"
    fi
    PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m core.pipe_daemon start -s "$SESSION" --remote-dir "$REMOTE_DIR" || true
  fi

  echo ""
  echo "[lai] 就绪！现在可以开始对话或推理："
  echo "  ./lai.sh chat"
  echo "  cat your_doc.md | ./lai.sh ask \"请总结核心要点\""
  echo "  ./lai.sh stop   # 用完记得释放计算单元"
}

detect_remote_gpu() {
  local raw
  raw="$(colab ssh -s "$SESSION" -- "nvidia-smi --query-gpu=name --format=csv,noheader" 2>/dev/null || true)"
  if printf "%s" "$raw" | grep -qi "T4"; then
    echo "T4"
  elif printf "%s" "$raw" | grep -qi "A100"; then
    echo "A100"
  elif printf "%s" "$raw" | grep -qi "L4"; then
    echo "L4"
  else
    echo ""
  fi
}

cmd_sync() {
  local gpu="${1:-}"
  if [[ -z "$gpu" ]]; then
    gpu="$(detect_remote_gpu)"
    if [[ -n "$gpu" ]]; then
      echo "[lai] 自动检测到远程 GPU: ${gpu}"
    else
      gpu="L4"
      echo "[lai] 未能自动识别远程 GPU，默认使用: ${gpu}（可手动传 /colab sync T4）"
    fi
  fi
  resolve_preset "$gpu"

  echo "[lai] 同步脚本到已有会话 ${SESSION}:${REMOTE_DIR} (gpu=${gpu})"
  upload_scripts

  echo "[lai] 初始化 Ollama 并加载模型 (model=${RESOLVED_MODEL}, ctx=${RESOLVED_CTX})"
  run_remote_init

  if [[ "${LAI_SKIP_PIPE_DAEMON:-0}" != "1" ]]; then
    local py_bin="python3"
    if [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]]; then
      py_bin="${SCRIPT_DIR}/.venv/bin/python"
    fi
    PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m core.pipe_daemon start -s "$SESSION" --remote-dir "$REMOTE_DIR" || true
  fi
}

cmd_ask() {
  local instruction="${1:-}"
  if [[ -t 0 ]]; then
    echo "[lai] 请通过管道或重定向传入 Markdown 内容，例如：" >&2
    echo "  cat doc.md | ./lai.sh ask \"请总结要点\"" >&2
    exit 1
  fi

  local payload_b64
  payload_b64="$(base64 | tr -d '\n')"

  local escaped_inst
  escaped_inst="$(printf "%s" "$instruction" | sed "s/'/'\\\\''/g")"

  local remote_cmd="python3 ${REMOTE_DIR}/infer.py --b64 '${payload_b64}'"
  if [[ -n "${LAI_SYSTEM_PROMPT:-}" ]]; then
    local escaped_sys
    escaped_sys="$(printf "%s" "$LAI_SYSTEM_PROMPT" | sed "s/'/'\\\\''/g")"
    remote_cmd="LAI_SYSTEM_PROMPT='${escaped_sys}' ${remote_cmd}"
  fi

  if [[ -n "$instruction" ]]; then
    colab ssh -s "$SESSION" -- "${remote_cmd} -i '${escaped_inst}'" < /dev/null
  else
    colab ssh -s "$SESSION" -- "${remote_cmd}" < /dev/null
  fi
}

cmd_ask_file() {
  local input_file="${1:-}"
  local instruction="${2:-}"
  local output_file="${3:-}"

  if [[ -z "$input_file" || ! -f "$input_file" ]]; then
    echo "[lai] 找不到输入文件: ${input_file}" >&2
    exit 1
  fi

  if [[ -n "$output_file" ]]; then
    cmd_ask "$instruction" < "$input_file" | tee "$output_file"
    echo "[lai] 结果已保存到本地: ${output_file}" >&2
  else
    cmd_ask "$instruction" < "$input_file"
  fi
}

cmd_tui() {
  local py_bin="python3"
  if [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]]; then
    py_bin="${SCRIPT_DIR}/.venv/bin/python"
  fi
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" LAI_SESSION="$SESSION" "$py_bin" -m ui.tui --session "$SESSION" --remote-dir "$REMOTE_DIR" "$@"
}

cmd_status() {
  colab ssh -s "$SESSION" -- "nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv && echo '--- ollama ps ---' && OLLAMA_HOST=127.0.0.1:11434 ollama ps"
}

cmd_usage() {
  colab usage
}

cmd_logs() {
  colab ssh -s "$SESSION" -- "tail -n 60 /tmp/ollama_server.log"
}

cmd_stop() {
  local py_bin="python3"
  if [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]]; then
    py_bin="${SCRIPT_DIR}/.venv/bin/python"
  fi
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m core.pipe_daemon stop -s "$SESSION" >/dev/null 2>&1 || true
  echo "[lai] 正在释放 Colab 会话: ${SESSION}"
  colab stop -s "$SESSION"
  echo "[lai] 已释放，计算单元停止计费。"
}

cmd_version() {
  local py_bin="python3"
  if [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]]; then
    py_bin="${SCRIPT_DIR}/.venv/bin/python"
  fi
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m core.updater --version
}

cmd_update() {
  local py_bin="python3"
  if [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]]; then
    py_bin="${SCRIPT_DIR}/.venv/bin/python"
  fi
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m core.updater "$@"
}

cmd_connect() {
  local py_bin="python3"
  if [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]]; then
    py_bin="${SCRIPT_DIR}/.venv/bin/python"
  fi
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m connectors.cli "$@"
}

main() {
  local subcmd="${1:-}"
  if [[ -z "$subcmd" ]]; then
    cmd_tui
    exit $?
  fi

  case "$subcmd" in
    help|-h|--help)       usage ;;
    version|-v|--version) cmd_version; exit 0 ;;
    update)               shift; cmd_update "$@"; exit $? ;;
    connect)              shift; cmd_connect "$@"; exit $? ;;
    chat|tui)             shift; cmd_tui "$@"; exit $? ;;
  esac

  case "$subcmd" in
    start)    shift; require_colab; cmd_start "$@" ;;
    sync)     shift; require_colab; cmd_sync "$@" ;;
    ask)      shift; require_colab; cmd_ask "$@" ;;
    ask-file) shift; require_colab; cmd_ask_file "$@" ;;
    status)   shift; require_colab; cmd_status "$@" ;;
    usage)    shift; require_colab; cmd_usage "$@" ;;
    logs)     shift; require_colab; cmd_logs "$@" ;;
    stop)     shift; require_colab; cmd_stop "$@" ;;
    -*)       cmd_tui "$@" ;;
    *)
      if [[ -e "$subcmd" ]]; then
        cmd_tui "$@"
      else
        echo "[lai] 未知命令或文件不存在: ${subcmd}（输入 ./lai.sh help 查看帮助）" >&2
        exit 1
      fi
      ;;
  esac
}

main "$@"
