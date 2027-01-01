# SWStudioApp (Native macOS Client)

Native SwiftUI macOS client for the Blueprint-to-SolidWorks workbench. Connects over loopback HTTP (Bearer token auth) to the local Python headless bridge (`python -m bp2sw.studio_bridge --port 0 --exit-on-stdin-eof`).

## Requirements

- macOS 14+
- Xcode / Swift 5.9+ toolchain (tested with Swift 6.2.1)
- Repo Python environment (`.venv/bin/python` or `BP2SW_PYTHON`) containing `bp2sw.studio_bridge`

## Structure

- `Sources/SWStudioCore/`
  - `Models.swift`: Codable DTOs matching the `studio_bridge` HTTP JSON contract
  - `PairingParser.swift`: Pure Swift validator/parser for JSON and `bp2sw://remote?...` payloads
  - `STLMeshLoader.swift`: Pure Swift binary + ASCII STL loader to `SCNGeometry` (zero third-party dependencies)
  - `BridgeClient.swift`: `async/await` `URLSession` client with Bearer auth and explicit timeouts
  - `BridgeProcessManager.swift`: Launches `bp2sw.studio_bridge`, drains stderr safely, validates `READY` handshake, cleans up on stdin EOF
- `Sources/SWStudioApp/`
  - Three-column native `NavigationSplitView` (sidebar task queue, blueprint/3D/2D/split canvas + log drawer, inspector with mass check, spec/script editor, and QA rework)
  - Remote SW node status pill and pairing sheet
  - Settings sheet for output layout (`per_file_folder` vs `flat_alongside`), export formats, and AI engine / `auto` router
- `Tests/SWStudioTests/`
  - Unit tests for STL loading, pairing validation, DTO decoding, repo/Python discovery, and `BridgeClient`

## Commands

Run tests:

```bash
cd mac_client && swift test
```

Build and launch:

```bash
chmod +x mac_client/scripts/run_mac_client.sh
./mac_client/scripts/run_mac_client.sh
```

Environment overrides:

- `BP2SW_REPO_ROOT`: Path to repository root containing `bp2sw/studio_bridge.py`
- `BP2SW_PYTHON`: Path to Python executable used to launch the bridge
