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
REMOTE_DIR="${LAI_REMOTE_DIR:-/content/lai}"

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

run_py() {
  local py_bin
  py_bin="$(get_python_bin)"
  PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:$PYTHONPATH}" LAI_SESSION="$SESSION" LAI_REMOTE_DIR="$REMOTE_DIR" "$py_bin" "$@"
}

cmd_tui() {
  run_py -m ui.tui --session "$SESSION" --remote-dir "$REMOTE_DIR" "$@"
}

main() {
  local subcmd="${1:-}"
  if [[ -z "$subcmd" ]]; then
    cmd_tui
    exit $?
  fi

  case "$subcmd" in
    help|-h|--help)       usage ;;
    version|-v|--version) run_py -m core.updater --version; exit 0 ;;
    update)               shift; run_py -m core.updater "$@"; exit $? ;;
    connect)              shift; run_py -m connectors.cli "$@"; exit $? ;;
    colab)                shift; run_py -m core.backends.colab_cli "$@"; exit $? ;;
    chat|tui)             shift; cmd_tui "$@"; exit $? ;;
    -*)                   cmd_tui "$@" ;;
    *)
      if [[ -e "$subcmd" ]]; then
        cmd_tui "$@"
      else
        echo "[lai] Unknown command or missing file: ${subcmd} (run 'lai help' for usage)" >&2
        exit 1
      fi
      ;;
  esac
}

main "$@"
