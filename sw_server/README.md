# Standalone SolidWorks Modeling Server (`sw_server`)

Headless, zero-Qt HTTP modeling server for Windows SolidWorks workstations. It exposes the v1.1 remote modeling API without bundling `PySide6`, `shiboken6`, or `mfg_quote`.

## Quick Start (Python Source)

```powershell
.venv\Scripts\python.exe -m sw_server --host 0.0.0.0 --port 8765 --headless --parallel 1
```

Or use the standalone launcher script:

```powershell
powershell -ExecutionPolicy Bypass -File sw_server\scripts\start_server.ps1 -Port 8765 -Parallel 1
```

When `SWModelingServer.exe` is present next to the package or under `dist\SWModelingServer\`, `start_server.ps1` automatically prefers it over `.venv\Scripts\python.exe`.

## Client Pairing

On non-loopback binds (`0.0.0.0`), the server requires Bearer Token authentication by default and prints an auto-generated token if `--token` is omitted.

Pair clients using the JSON payload printed by the launcher:

```json
{"url":"http://<WINDOWS_LAN_IP>:8765","token":"<BEARER_TOKEN>"}
```

## Windows Firewall

If remote clients on the LAN cannot reach port `8765`, run once in an elevated PowerShell:

```powershell
New-NetFirewallRule -DisplayName "BP2SW Standalone SW Server" -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow
```

## Build Standalone Executable (Windows)

```powershell
.venv\Scripts\pyinstaller.exe sw_server\packaging\sw_server.spec --noconfirm
```

Output directory: `dist\SWModelingServer\SWModelingServer.exe` (console executable with zero Qt dependencies).

## HTTP API v1.1 Summary

All endpoints except unauthenticated loopback mode require `Authorization: Bearer <TOKEN>`.

- `GET /api/v1/health`: Service status, legacy counters, `protocol_version` (`"1.1"`), `server_mode` (`"standalone"`), and `capabilities` (`stl_preview`, `dwg_ingest`, `parallel_max`, `relay_ready`).
- `GET /api/v1/jobs`: Safe summary list of jobs (`job_id`, `status`, `drawing_number`, `part_name`, `error`, `error_type`, `log_count`). No raw tokens or server filesystem paths are returned.
- `POST /api/v1/jobs`: Queue a 3D build or 2D reannotation job (`export_options.export_stl_preview` enables lightweight `.stl` preview export).
- `GET /api/v1/jobs/{job_id}?log_offset=0`: Poll job state and incremental logs.
- `GET /api/v1/jobs/{job_id}/artifacts.zip`: Download generated CAD/PDF/DWG/PNG/STL artifacts with `manifest.json`.
- `POST /api/v1/jobs/{job_id}/cancel`: Cooperatively cancel a queued or running job.
- `DELETE /api/v1/jobs/{job_id}`: Delete job state and clean temporary files.
- `POST /api/v1/ingest/dwg`: Optional AutoCAD (`accoreconsole.exe`) binary `.dwg` to `.dxf` + PNG transcoding. Returns HTTP `501` with code `DWG_CONVERTER_UNAVAILABLE` if AutoCAD is not installed on the node.

## Cloud Relay Seam

`sw_server.relay_interface.AbstractRelayTransport` defines the minimal outbound relay contract (`connect`, `poll_next_job`, `report_progress`, `upload_result`, `close`) for future NAT-traversal deployments without changing job execution logic.
