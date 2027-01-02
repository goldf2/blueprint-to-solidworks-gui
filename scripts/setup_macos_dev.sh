#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

OS_NAME="$(uname -s)"
if [[ "$OS_NAME" != "Darwin" ]]; then
  echo "ERROR: setup_macos_dev.sh must run on macOS (Darwin), got: $OS_NAME" >&2
  exit 1
fi

HOST_ARCH="$(uname -m)"
if [[ "$HOST_ARCH" != "arm64" ]]; then
  echo "WARNING: Host architecture is '$HOST_ARCH' (not Apple Silicon 'arm64')." >&2
else
  echo "Detected Apple Silicon macOS ($HOST_ARCH)."
fi

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if command -v python3.12 >/dev/null 2>&1; then
    PYTHON_BIN="python3.12"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
  else
    echo "ERROR: Python 3.12+ not found. Install via Homebrew: brew install python@3.12" >&2
    exit 1
  fi
fi

"$PYTHON_BIN" - <<'PY'
import sys

if sys.version_info < (3, 12):
    raise SystemExit(
        f"ERROR: Python 3.12+ is required, got {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    )
print(f"Using Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
PY

VENV_DIR="$ROOT_DIR/.venv"
if [[ ! -d "$VENV_DIR" ]]; then
  echo "Creating virtual environment at $VENV_DIR ..."
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller

echo "Running bytecode syntax check ..."
python -m compileall -q main.py bp2sw mfg_quote tests

echo "Running macOS compatibility and remote SW unit tests ..."
QT_QPA_PLATFORM=offscreen python -W ignore::UserWarning -m unittest tests.test_macos_compat tests.test_sw_remote -q

cat <<'EOF'

Bootstrap completed successfully.

Next steps:
  1. Launch the desktop workbench (connects to Windows SW remotely or runs in AI/Quote mode):
     source .venv/bin/activate && python main.py

  2. Build a local Apple Silicon .app bundle and SHA-256 checksum:
     bash scripts/build_macos.sh

  3. Remote SolidWorks setup:
     Start scripts/start_sw_server.ps1 on the Windows SolidWorks host, then open
     "远程SW" on the left rail in the Mac app and click "粘贴配对配置".
EOF
