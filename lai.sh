#!/usr/bin/env bash
# LAI (Local AI) — Local-first terminal AI assistant
#
# Usage:
#   lai [-c] [file ...]                          Launch full-screen Textual TUI (default; -c continues last chat)
#   lai chat|tui [-c] [file ...]                 Explicit alias for launching Textual TUI
#   lai colab <start|sync|stop|status|usage|logs> [args...]
#                                                Manage Google Colab GPU runtime (optional backend)
#   lai connect <platform> [start|stop|...]      Manage chat connectors (e.g. Feishu)
#   lai update [--check]                         Check or update LAI from Git remote
#   lai version                                  Show current LAI version
#   lai help                                     Show this help message

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SESSION="${LAI_SESSION:-lai}"
REMOTE_DIR="/content/lai"

usage() {
  sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
}

get_python_bin() {
  if [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]]; then
    echo "${SCRIPT_DIR}/.venv/bin/python"
  else
    echo "python3"
  fi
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

cmd_colab_start() {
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
    local py_bin
    py_bin="$(get_python_bin)"
    PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m core.pipe_daemon start -s "$SESSION" --remote-dir "$REMOTE_DIR" || true
  fi

  echo ""
  echo "[lai] 就绪！现在可以开始对话："
  echo "  lai"
  echo "  lai colab stop   # 用完记得释放计算单元"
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

cmd_colab_sync() {
  local gpu="${1:-}"
  if [[ -z "$gpu" ]]; then
    gpu="$(detect_remote_gpu)"
    if [[ -n "$gpu" ]]; then
      echo "[lai] 自动检测到远程 GPU: ${gpu}"
    else
      gpu="L4"
      echo "[lai] 未能自动识别远程 GPU，默认使用: ${gpu}（可手动传 lai colab sync T4）"
    fi
  fi
  resolve_preset "$gpu"

  echo "[lai] 同步脚本到已有会话 ${SESSION}:${REMOTE_DIR} (gpu=${gpu})"
  upload_scripts

  echo "[lai] 初始化 Ollama 并加载模型 (model=${RESOLVED_MODEL}, ctx=${RESOLVED_CTX})"
  run_remote_init

  if [[ "${LAI_SKIP_PIPE_DAEMON:-0}" != "1" ]]; then
    local py_bin
    py_bin="$(get_python_bin)"
    PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m core.pipe_daemon start -s "$SESSION" --remote-dir "$REMOTE_DIR" || true
  fi
}

cmd_colab_status() {
  colab ssh -s "$SESSION" -- "nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv && echo '--- ollama ps ---' && OLLAMA_HOST=127.0.0.1:11434 ollama ps"
}

cmd_colab_usage() {
  colab usage
}

cmd_colab_logs() {
  colab ssh -s "$SESSION" -- "tail -n 60 /tmp/ollama_server.log"
}

cmd_colab_stop() {
  local py_bin
  py_bin="$(get_python_bin)"
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m core.pipe_daemon stop -s "$SESSION" >/dev/null 2>&1 || true
  echo "[lai] 正在释放 Colab 会话: ${SESSION}"
  colab stop -s "$SESSION"
  echo "[lai] 已释放，计算单元停止计费。"
}

cmd_colab() {
  local action="${1:-}"
  if [[ -z "$action" || "$action" == "help" || "$action" == "-h" || "$action" == "--help" ]]; then
    echo "Usage: lai colab <start [L4|T4] | sync [L4|T4] | stop | status | usage | logs>"
    exit 0
  fi
  shift
  require_colab
  case "$action" in
    start)  cmd_colab_start "$@" ;;
    sync)   cmd_colab_sync "$@" ;;
    stop)   cmd_colab_stop "$@" ;;
    status) cmd_colab_status "$@" ;;
    usage)  cmd_colab_usage "$@" ;;
    logs)   cmd_colab_logs "$@" ;;
    *)
      echo "[lai] 未知 colab 子命令: ${action}（可用: start | sync | stop | status | usage | logs）" >&2
      exit 1
      ;;
  esac
}

cmd_tui() {
  local py_bin
  py_bin="$(get_python_bin)"
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" LAI_SESSION="$SESSION" "$py_bin" -m ui.tui --session "$SESSION" --remote-dir "$REMOTE_DIR" "$@"
}

cmd_version() {
  local py_bin
  py_bin="$(get_python_bin)"
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m core.updater --version
}

cmd_update() {
  local py_bin
  py_bin="$(get_python_bin)"
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m core.updater "$@"
}

cmd_connect() {
  local py_bin
  py_bin="$(get_python_bin)"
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
    colab)                shift; cmd_colab "$@"; exit $? ;;
    chat|tui)             shift; cmd_tui "$@"; exit $? ;;
    -*)                   cmd_tui "$@" ;;
    *)
      if [[ -e "$subcmd" ]]; then
        cmd_tui "$@"
      else
        echo "[lai] 未知命令或文件不存在: ${subcmd}（输入 lai help 查看帮助）" >&2
        exit 1
      fi
      ;;
  esac
}

main "$@"
