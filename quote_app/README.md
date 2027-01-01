# MfgQuote Studio (Standalone Process Planning & Quoting Workbench)

MfgQuote Studio is the standalone process planning, cost quoting, and production scheduling workbench split from the SolidWorks modeling client. It runs natively on macOS (Apple Silicon) and Windows x64 with **zero dependency on SolidWorks, `bp2sw`, or `sw_server`**.

## Key Capabilities

- Imports BOM Excel workbooks, JSON blueprint specs, and companion drawing folders.
- Imports SW Studio companion sidecar directories (`*.bp2sw.json`, canonical `schema_version: 1` and legacy `bp2sw.sidecar.v1`) directly without requiring `bp2sw` or a live SolidWorks installation.
- Prioritizes part weight sources automatically:
  1. `calculated_mass_kg` (`SW 3D实测质量`)
  2. `bom_weight_kg` (`BOM清单单重`)
  3. `spec.blueprint_weight_kg` (`图纸标题栏单重`)
  4. `0.0` (`未提供单重`)
- Verifies companion freshness against the parent source blueprint (`<stem>/../<source_filename>`) using SHA-256 while rejecting symlinks, path traversal, and out-of-root references.
- Resolves `preview_upright` and `sldprt` artifacts strictly inside each companion folder (`<stem>/`).

## Running from Source

### macOS

```bash
./quote_app/scripts/run_quote_macos.sh
./quote_app/scripts/run_quote_macos.sh --open-sidecar-dir /path/to/drawings
```

### Windows

```powershell
.\quote_app\scripts\run_quote_win.ps1
.\quote_app\scripts\run_quote_win.ps1 --open-sidecar-dir D:\drawings
```

### CLI Flags

- `--version` / `-V`: Print `MfgQuoteStudio v<version>` and exit.
- `--smoke-check <out_file>`: Verify standalone runtime imports, `shop_rates.json`, and confirm neither `bp2sw` nor `sw_server` is loaded into `sys.modules`.
- `--open-sidecar-dir <dir>`: Open a directory containing `*.bp2sw.json` sidecars immediately after launch.

## Importing Companion Directories from SW Studio

SW Studio writes each processed drawing into a sibling companion folder:

```text
drawings/
  42201.pdf
  42201/
    42201.bp2sw.json
    42201.SLDPRT
    .preview/
      42201_upright.png
```

In MfgQuote Studio:

1. Open **文件(F) -> 导入 SW 伴生图纸目录 (.bp2sw.json)...** (or the matching toolbar import menu item).
2. Alternatively, use **打开图纸目录（含工艺文档）...** — if no BOM Excel or `_工艺文档` folder is found, it automatically falls back to scanning `*.bp2sw.json` sidecars.
3. Non-parts (`manual_non_part`, `spec.is_non_part`, or `spec.category == "non_part"`) are skipped, corrupt JSON files are logged and skipped without aborting the batch, and missing or modified source drawings are flagged in `verification_notes`.

## Packaging

### macOS Apple Silicon (`.app`)

```bash
./quote_app/scripts/build_quote_macos.sh
```

Uses `quote_app/packaging/quote_studio_macos.spec` (`bundle_identifier`: `com.yufeng.mfgquotestudio`), runs `--smoke-check`, and writes a `.zip` and `.sha256` into `release_artifacts/`.

### Windows x64 (`onedir`)

```powershell
pyinstaller --clean --noconfirm quote_app/packaging/quote_studio_win.spec
```

Both specs explicitly exclude `bp2sw`, `sw_server`, `win32com`, `pythoncom`, `pywintypes`, `ezdxf`, `google.genai`, `tkinter`, `PyQt5`, `PyQt6`, and `pytest`.

## Releases

GitHub Actions workflow `.github/workflows/release-quote-studio.yml` builds and tests macOS (`macos-14`) and Windows (`windows-latest`) on tags matching `quote-studio-v*` or manual `workflow_dispatch`.
