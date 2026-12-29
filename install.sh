#!/usr/bin/env bash
# One-line installer for LAI (Local AI)
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/ihuanglei/lai/main/install.sh | bash
#
# Optional environment overrides:
#   LAI_HOME      Install directory (default: ./lai, or current dir if already inside a LAI repo)
#   LAI_BIN_DIR   Bin directory for `lai` command (default: ~/.local/bin)
#   LAI_REPO_URL  Git repository URL (default: https://github.com/ihuanglei/lai.git)
#   LAI_BRANCH    Git branch to track (default: main)

set -euo pipefail

REPO_URL="${LAI_REPO_URL:-https://github.com/ihuanglei/lai.git}"
BRANCH="${LAI_BRANCH:-main}"
if [[ -n "${LAI_HOME:-}" ]]; then
  INSTALL_DIR="${LAI_HOME}"
elif [[ -d "${PWD}/.git" && -f "${PWD}/lai.sh" ]]; then
  INSTALL_DIR="${PWD}"
else
  INSTALL_DIR="${PWD}/lai"
fi
BIN_DIR="${LAI_BIN_DIR:-$HOME/.local/bin}"

info() { printf '\033[1;34m[lai]\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m[lai]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[lai]\033[0m %s\n' "$*" >&2; }
err()  { printf '\033[1;31m[lai]\033[0m %s\n' "$*" >&2; exit 1; }

# 1. Check prerequisites
command -v git >/dev/null 2>&1 || err "git is required. Please install git first."
command -v python3 >/dev/null 2>&1 || err "python3 (>= 3.10) is required. Please install Python 3 first."

PY_OK="$(python3 -c 'import sys; print(int(sys.version_info >= (3, 10)))' 2>/dev/null || echo 0)"
if [[ "$PY_OK" != "1" ]]; then
  PY_VER="$(python3 --version 2>&1 || true)"
  err "Python >= 3.10 is required (found: ${PY_VER})."
fi

# 2. Clone or fast-forward update repository
if [[ -d "${INSTALL_DIR}/.git" ]]; then
  info "Updating existing installation in ${INSTALL_DIR}..."
  if [[ -n "$(git -C "$INSTALL_DIR" status --porcelain)" ]]; then
    warn "Uncommitted changes detected in ${INSTALL_DIR}; skipping git pull."
  else
    git -C "$INSTALL_DIR" fetch --tags origin "$BRANCH"
    git -C "$INSTALL_DIR" pull --ff-only origin "$BRANCH"
  fi
elif [[ -e "$INSTALL_DIR" ]]; then
  err "${INSTALL_DIR} already exists and is not a Git repository. Set LAI_HOME to another path or remove it first."
else
  info "Cloning LAI into ${INSTALL_DIR}..."
  git clone --branch "$BRANCH" "$REPO_URL" "$INSTALL_DIR"
fi

INSTALL_DIR="$(cd "$INSTALL_DIR" && pwd)"
chmod +x "${INSTALL_DIR}/lai.sh"

# 3. Create .venv and install Python dependencies
if [[ ! -x "${INSTALL_DIR}/.venv/bin/python" ]]; then
  info "Creating Python virtual environment (${INSTALL_DIR}/.venv)..."
  python3 -m venv "${INSTALL_DIR}/.venv"
fi

info "Installing Python dependencies..."
"${INSTALL_DIR}/.venv/bin/pip" install --quiet -r "${INSTALL_DIR}/requirements.txt"

# 4. Install global `lai` command wrapper
mkdir -p "$BIN_DIR"
WRAPPER="${BIN_DIR}/lai"
{
  printf '#!/usr/bin/env bash\n'
  printf 'exec %q "$@"\n' "${INSTALL_DIR}/lai.sh"
} > "$WRAPPER"
chmod +x "$WRAPPER"

VERSION="$(PYTHONPATH="$INSTALL_DIR" "${INSTALL_DIR}/.venv/bin/python" -c 'from core import get_version; print(get_version())' 2>/dev/null || true)"
if [[ -z "$VERSION" && -f "${INSTALL_DIR}/VERSION" ]]; then
  VERSION="$(tr -d '[:space:]' < "${INSTALL_DIR}/VERSION")"
fi
VERSION="${VERSION:-unknown}"

ok "LAI v${VERSION} installed successfully!"
echo ""
echo "  Install dir : ${INSTALL_DIR}"
echo "  Command     : ${WRAPPER}"
echo ""

# 5. PATH reminder
case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    SHELL_RC="~/.zshrc"
    [[ "${SHELL:-}" == *bash* ]] && SHELL_RC="~/.bashrc"
    warn "${BIN_DIR} is not in your PATH yet. Add it by running:"
    echo "  echo 'export PATH=\"${BIN_DIR}:\$PATH\"' >> ${SHELL_RC} && source ${SHELL_RC}"
    echo ""
    ;;
esac

echo "Next steps:"
echo "  lai            # Launch full-screen TUI (run /model config deepseek or /colab start)"
echo "  lai update     # Check and apply future updates"
echo "  lai help       # Show all CLI commands"
