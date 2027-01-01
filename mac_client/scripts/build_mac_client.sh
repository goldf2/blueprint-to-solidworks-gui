#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
APP_DIR="${REPO_ROOT}/dist/SWStudio.app"
ICON_ICNS="${REPO_ROOT}/mac_client/Resources/AppIcon.icns"
OUT_DIR="${REPO_ROOT}/release_artifacts"

cd "${REPO_ROOT}"

if [ -x "${REPO_ROOT}/.venv/bin/python" ]; then
  PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
else
  PYTHON_BIN="$(command -v python3)"
fi

if [ ! -f "${ICON_ICNS}" ]; then
  echo "Error: missing app icon at ${ICON_ICNS}" >&2
  exit 1
fi

APP_VERSION="$("${PYTHON_BIN}" -c '
import ast, pathlib
p = pathlib.Path("bp2sw/version.py")
tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
for node in tree.body:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id == "APP_VERSION":
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    print(node.value.value.strip())
                    raise SystemExit(0)
raise SystemExit("APP_VERSION not found in bp2sw/version.py")
')"

TAG="${SW_STUDIO_RELEASE_TAG:-sw-studio-v${APP_VERSION}}"
(
  export LC_ALL=C
  case "${TAG}" in
    *[!A-Za-z0-9._-]*|"") exit 1 ;;
  esac
) || {
  echo "Error: invalid tag characters in ${TAG}" >&2
  exit 1
}

BUNDLE_VER="${TAG#sw-studio-v}"
BUNDLE_VER="${BUNDLE_VER#v}"
if [ -z "${BUNDLE_VER}" ] || [ "${BUNDLE_VER}" = "." ] || [ "${BUNDLE_VER}" = ".." ]; then
  echo "Error: invalid bundle version derived from tag ${TAG}" >&2
  exit 1
fi

"${PYTHON_BIN}" -m PyInstaller --clean --noconfirm "${REPO_ROOT}/packaging/studio_bridge.spec"

(
  cd "${REPO_ROOT}/mac_client"
  swift test
  swift build -c release
)

rm -rf "${APP_DIR}"
mkdir -p "${APP_DIR}/Contents/MacOS" "${APP_DIR}/Contents/Resources/studio_bridge"
cp "${REPO_ROOT}/mac_client/.build/release/SWStudioApp" "${APP_DIR}/Contents/MacOS/SWStudioApp"
chmod +x "${APP_DIR}/Contents/MacOS/SWStudioApp"
cp -R "${REPO_ROOT}/dist/bp2sw-studio-bridge/." "${APP_DIR}/Contents/Resources/studio_bridge/"
chmod +x "${APP_DIR}/Contents/Resources/studio_bridge/bp2sw-studio-bridge"
cp "${ICON_ICNS}" "${APP_DIR}/Contents/Resources/AppIcon.icns"

cat > "${APP_DIR}/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>SW Studio</string>
  <key>CFBundleDisplayName</key>
  <string>SW Studio</string>
  <key>CFBundleIdentifier</key>
  <string>com.bp2sw.studio</string>
  <key>CFBundleExecutable</key>
  <string>SWStudioApp</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${BUNDLE_VER}</string>
  <key>CFBundleVersion</key>
  <string>${BUNDLE_VER}</string>
  <key>LSMinimumSystemVersion</key>
  <string>14.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
EOF

plutil -lint "${APP_DIR}/Contents/Info.plist"
"${APP_DIR}/Contents/Resources/studio_bridge/bp2sw-studio-bridge" --help

mkdir -p "${OUT_DIR}"
ZIP_NAME="SWStudio-${TAG}-macos-arm64.zip"
ZIP_PATH="${OUT_DIR}/${ZIP_NAME}"
rm -f "${ZIP_PATH}" "${ZIP_PATH}.sha256"
ditto -c -k --keepParent "${APP_DIR}" "${ZIP_PATH}"
(cd "${OUT_DIR}" && shasum -a 256 "${ZIP_NAME}" > "${ZIP_NAME}.sha256")

echo "Built app: ${APP_DIR}"
echo "Built zip: ${ZIP_PATH}"
echo "Checksum: ${ZIP_PATH}.sha256"
