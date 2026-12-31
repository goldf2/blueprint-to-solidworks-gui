#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

OS_NAME="$(uname -s)"
if [[ "$OS_NAME" != "Darwin" ]]; then
  echo "ERROR: build_macos.sh must run on macOS (Darwin), got: $OS_NAME" >&2
  exit 1
fi

HOST_ARCH="$(uname -m)"
ARCH="${BP2SW_MAC_ARCH:-arm64}"
if [[ "$ARCH" != "arm64" && "$ARCH" != "x86_64" ]]; then
  echo "ERROR: Unsupported BP2SW_MAC_ARCH='$ARCH' (expected 'arm64' or 'x86_64')." >&2
  exit 1
fi
if [[ "$HOST_ARCH" != "arm64" ]]; then
  echo "WARNING: Host architecture is '$HOST_ARCH' (not Apple Silicon 'arm64')." >&2
fi
export BP2SW_MAC_ARCH="$ARCH"

PYTHON_BIN="${PYTHON_BIN:-python3}"
VENV_DIR="$ROOT_DIR/.venv"
if [[ ! -d "$VENV_DIR" ]]; then
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller

python -m compileall -q main.py bp2sw mfg_quote tests

pyinstaller --clean --noconfirm packaging/bp2sw_macos.spec

APP_BUNDLE="dist/Blueprint2SolidWorksStudio.app"
APP_BIN="$APP_BUNDLE/Contents/MacOS/Blueprint2SolidWorksStudio"
if [[ ! -x "$APP_BIN" ]]; then
  echo "ERROR: Expected app binary not found or not executable: $APP_BIN" >&2
  exit 1
fi

SMOKE_OUT="$(mktemp)"
trap 'rm -f "$SMOKE_OUT"' EXIT
python - "$APP_BIN" "$SMOKE_OUT" <<'PY'
import pathlib
import subprocess
import sys

app_bin = sys.argv[1]
smoke_out = pathlib.Path(sys.argv[2])
res = subprocess.run([app_bin, "--smoke-check", str(smoke_out)], timeout=120, check=False)
if res.returncode != 0:
    if smoke_out.exists():
        print(smoke_out.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
    raise SystemExit(res.returncode)
if not smoke_out.exists() or "SMOKE_OK" not in smoke_out.read_text(encoding="utf-8", errors="replace"):
    raise SystemExit("ERROR: --smoke-check did not produce SMOKE_OK output.")
print(smoke_out.read_text(encoding="utf-8").strip())
PY

APP_VERSION="$(python -c 'from bp2sw.version import APP_VERSION; print(APP_VERSION)')"
OUT_ZIP="dist/Blueprint2SolidWorksStudio-v${APP_VERSION}-macos-${ARCH}.zip"
OUT_SHA="${OUT_ZIP}.sha256"

rm -f "$OUT_ZIP" "$OUT_SHA"
ditto -c -k --sequesterRsrc --keepParent "$APP_BUNDLE" "$OUT_ZIP"
(
  cd dist
  shasum -a 256 "$(basename "$OUT_ZIP")" > "$(basename "$OUT_SHA")"
)

echo "Built artifact: $OUT_ZIP"
echo "Checksum file:  $OUT_SHA"
