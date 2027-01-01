#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAC_CLIENT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd "${MAC_CLIENT_DIR}/.." && pwd)"

export BP2SW_REPO_ROOT="${BP2SW_REPO_ROOT:-${REPO_ROOT}}"
if [[ -z "${BP2SW_PYTHON:-}" ]]; then
  if [[ -x "${REPO_ROOT}/.venv/bin/python" ]]; then
    export BP2SW_PYTHON="${REPO_ROOT}/.venv/bin/python"
  elif [[ -x "/opt/homebrew/bin/python3.12" ]]; then
    export BP2SW_PYTHON="/opt/homebrew/bin/python3.12"
  else
    export BP2SW_PYTHON="$(command -v python3)"
  fi
fi

cd "${MAC_CLIENT_DIR}"
swift build
exec "${MAC_CLIENT_DIR}/.build/debug/SWStudioApp"
