# SW Studio Windows Client (Tauri 2)

Tauri 2 + React 19 + TypeScript + Three.js desktop client for Blueprint-to-SolidWorks Studio.

## Architecture

- **Rust Backend (`src-tauri/`)**:
  - Manages the local `bp2sw-studio-bridge` sidecar (bundled under `resources/studio_bridge/` in release builds, or launched via `python -m bp2sw.studio_bridge` during development).
  - Proxies authenticated loopback requests (`GET`/`POST` strictly under `/local/`) via `bridge_request`.
  - Streams local preview files through `bridge_read_file` with Bearer authentication (never placing tokens in WebView query URLs) and enforces a 100 MiB read cap.
  - Exposes `reveal_in_explorer` with strict path validation.
- **Frontend (`src/`)**:
  - Dual-mode SolidWorks node selector (`local` COM on Windows and `remote` HTTP pairing node).
  - Interactive Three.js STL previewer with wireframe toggle, isometric reset, full WebGL resource disposal, and static PNG fallback.
  - Blueprint image viewer with zoom/pan/90-degree rotation and Blob URL lifecycle cleanup.
  - Native PDF drawing viewport with PNG preview fallback.
  - Task inspector with mass comparison, editable `spec_json` / `custom_script` / `notes`, QA review, and bounded job polling.

## Development

```powershell
.\scripts\dev_win_client.ps1
```

Or manually:

```bash
npm install
npm test
npm run build
cd src-tauri && cargo test
```

## Release Bundling

Release builds use `src-tauri/tauri.release.conf.json` so `resources/studio_bridge` is bundled into the NSIS and MSI installers:

```bash
npx tauri build --config src-tauri/tauri.release.conf.json --bundles nsis,msi
```
