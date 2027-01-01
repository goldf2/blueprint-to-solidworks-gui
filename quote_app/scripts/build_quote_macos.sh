#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
SPEC_PATH="${REPO_ROOT}/quote_app/packaging/quote_studio_macos.spec"
DIST_APP="${REPO_ROOT}/dist/MfgQuoteStudio.app"
APP_BIN="${DIST_APP}/Contents/MacOS/MfgQuoteStudio"
OUT_DIR="${REPO_ROOT}/release_artifacts"
SMOKE_FILE="$(mktemp -t quote_smoke_check.XXXXXX)"

cleanup() {
  rm -f "${SMOKE_FILE}"
}
trap cleanup EXIT

cd "${REPO_ROOT}"

if [ -x "${REPO_ROOT}/.venv/bin/python" ]; then
  PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
else
  PYTHON_BIN="$(command -v python3)"
fi

"${PYTHON_BIN}" -m PyInstaller --clean --noconfirm "${SPEC_PATH}"

if [ ! -x "${APP_BIN}" ]; then
  echo "Error: built app binary not found at ${APP_BIN}" >&2
  exit 1
fi

"${APP_BIN}" --smoke-check "${SMOKE_FILE}"
if ! grep -q "^QUOTE_SMOKE_OK" "${SMOKE_FILE}"; then
  echo "Error: smoke check did not report QUOTE_SMOKE_OK" >&2
  cat "${SMOKE_FILE}" >&2 || true
  exit 1
fi

VERSION="$("${PYTHON_BIN}" -m mfg_quote --version | awk '{print $2}')"
TAG="${MFG_QUOTE_RELEASE_TAG:-quote-studio-${VERSION}}"
case "${TAG}" in
  *[!A-Za-z0-9._-]*|"")
    echo "Error: invalid tag characters in ${TAG}" >&2
    exit 1
    ;;
esac

mkdir -p "${OUT_DIR}"
ZIP_NAME="MfgQuoteStudio-${TAG}-macos-arm64.zip"
ZIP_PATH="${OUT_DIR}/${ZIP_NAME}"
rm -f "${ZIP_PATH}" "${ZIP_PATH}.sha256"
ditto -c -k --keepParent "${DIST_APP}" "${ZIP_PATH}"
(cd "${OUT_DIR}" && shasum -a 256 "${ZIP_NAME}" > "${ZIP_NAME}.sha256")

echo "Built: ${ZIP_PATH}"
echo "Checksum: ${ZIP_PATH}.sha256"
