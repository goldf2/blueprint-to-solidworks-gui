# 蓝图转 SolidWorks 智能工作台 (`Blueprint-to-SolidWorks Studio`)

[![Release](https://img.shields.io/github/v/release/goldf2/blueprint-to-solidworks-gui?label=%E6%9C%80%E6%96%B0%E7%89%88%E6%9C%AC&color=2563eb)](https://github.com/goldf2/blueprint-to-solidworks-gui/releases)
[![CI](https://github.com/goldf2/blueprint-to-solidworks-gui/actions/workflows/ci.yml/badge.svg)](https://github.com/goldf2/blueprint-to-solidworks-gui/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-10b981.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12%2B-3776ab.svg)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Windows-SolidWorks%202025-0f172a.svg)](#环境要求)

一款面向机械设计工程师的 **Windows 本地桌面 GUI 工具**，将扫描蓝图与二维 CAD 图纸（图片、`WMF/EMF`、含样条曲线的 `DWG/DXF`、`DWF/DWFx`、`PDF`）通过 **Antigravity / Gemini 多模态智能体并发识图** 与 **SolidWorks 2025 COM 自动化引擎**，一键转换为 **3D 零件模型（`.SLDPRT` / `.STEP`）、国标工程图（`.SLDDRW` / `.pdf` / `.dwg`）及彩色进度统计表（`.xlsx`）**。

---

## 核心工作流

```mermaid
flowchart LR
    A["多格式输入<br/>JPG/PNG/WMF/DWG(样条)/DXF/DWF/PDF"] --> B["多模态并发识图<br/>自动扶正 + 尺寸/公差提取"]
    B --> C["理论质量物理验算<br/>孔位越界 & 重量偏差预警"]
    C --> D["SolidWorks 2025 单线程队列<br/>参数化建模 / 样条1:1草图 / 脚本自修复"]
    D --> E["按需导出产物<br/>SLDPRT / STEP / SLDDRW / PDF / DWG / XLSX"]
    E --> F["视觉质检 QA<br/>原图 vs 工程图对照打分"]
```

---

## 核心功能亮点

### 1. 多格式图纸与 CAD 矢量接入（`bp2sw/cad_ingest.py`）
| 输入格式 | 解析方式 | 特色能力 |
| :--- | :--- | :--- |
| **`.jpg / .png / .tif / .bmp / .webp`** | 原生高清读取 + EXIF 纠偏 | 支持手动/AI 自动顺时针扶正（0°/90°/180°/270°） |
| **`.dwg`（含样条曲线 `SPLINE`）** | 调用本机 AutoCAD 无界面 `accoreconsole.exe` 无损转 `.dxf` | 自动兼容中文路径；提取图面文字/尺寸辅助 AI 精读；**`import_dxf_sketch` 支持调用 SolidWorks `CreateSpline2` 将 NURBS 样条曲线 1:1 精准绘入草图直接拉伸/旋转** |
| **`.dxf`** | `ezdxf`（含容错恢复）+ `matplotlib` 高清渲染 | 原生解析 `SPLINE / ARC / CIRCLE / LINE / LWPOLYLINE / ELLIPSE / DIMENSION / TEXT` |
| **`.wmf / .emf`** | Pillow + Windows GDI+（`System.Drawing`）兜底 | 同时兼容 Aldus Placeable WMF、老式标准 WMF 与 EMF，白底高清渲染 |
| **`.dwfx / .dwf`** | `PyMuPDF` 原生解析 OpenXPS（`.dwfx`）+ ZIP 内嵌图提取 + AutoCAD 兜底 | 自动提取内嵌高清图与文本 |
| **`.pdf`** | `PyMuPDF` 高 DPI 渲染 + 矢量文字摘录 | 导入文件夹时自动按格式优先级去重，避免同图号重复入队 |

### 2. 三种智能体引擎一键切换
| 引擎模式 | 适用场景 | 说明 |
| :--- | :--- | :--- |
| **Antigravity 自动并发（默认推荐）** | 已有 Antigravity 订阅账号 | 后台多线程自动调用本机 `agy.exe`，**零额外 API Key 费用、完全免复制粘贴**；支持共享服务预热与随时【⏹ 停止】终止在途进程 |
| **Antigravity 对话协作（桥接）** | 希望在 Antigravity 对话窗口中派发子代理 | 一键导出批次清单并复制触发指令，桌面端每 1.5 秒自动监听热加载结果 |
| **Gemini API Key（独立模式）** | 独立使用 Google AI Studio API Key | 基于最新官方 `google-genai` Interactions API（支持 `gemini-4-neon`、`gemini-4-carbon`、`gemini-helium`、`gemini-3.5-flash-lite`） |

### 3. 参数化 + 异形件自修复 SolidWorks 2025 引擎
- **5 大内置参数化零件模板 + 国标自动标注工程图**：
  - `plate_with_holes`（多孔/长圆槽板件，支持多排孔自动分组链式标注）
  - `shaft_or_bolt`（多阶梯轴/螺栓，自动装饰螺纹线 + 逐段长度与台肩直径精确标注）
  - `v_pulley`（多槽 V 带轮，自动生成全剖视图 `A-A`、槽角/槽距、内孔与键槽标注）
  - `bushing_or_flange`（套筒/阶梯法兰盘，自动全剖视图 `A-A` 与均布孔 PCD 标注）
  - `profile_tube`（方管/矩形管/圆管/槽钢型材及安装孔）
- **异形件与样条件（`custom_script`）**：自动生成 SolidWorks Python COM 脚本；回转类异形件自动升级为全剖视图 `A-A`；内置**空实体（质量 = 0）检测保护**，首轮脚本报错或未生成实体时自动触发智能体修复重试。
- **国标图框自动填充**：自动写入 `代号 / 名称 / 材料 / 质量 / 型号 / 页码 / 版本`（`$PRPSHEET`）与技术要求、表面粗糙度注记。

### 4. 可配置保存位置与导出文件类型
点击窗口底部状态栏 **`📁 导出: ...`** 或 **【⚙ 设置 → 保存位置与生成类型】**：
- **路径与目录结构**：自定义主输出目录；支持“按类型自动分子目录（`01_零件_Parts` / `03_工程图_Drawings`）”或“全部平铺保存”；也可单独覆写 3D 零件目录与工程图目录；
- **导出格式自由多选**：`3D 建模 (.SLDPRT)`、`通用 3D (.STEP)`、`国标工程图 (.SLDDRW)`、`工程图 PDF (.pdf)`、`AutoCAD 图纸 (.dwg)`、`自动更新进度表 (.xlsx)`；
- **极速纯 3D 模式**：仅勾选 `.SLDPRT` / `.STEP` 时自动跳过工程图出图步骤，批量建模提速约 **2 倍**。

### 5. 实时进度监控、版本管理与一键自动更新
- **实时流动进度条与每秒耗时计时**：分阶段展示 `AI读取 → 自动扶正 → 生成脚本 → SW建模出图`，第 1 步识图完成后立刻刷新右侧参数 JSON；
- **内置自动更新器**：启动时静默检查 GitHub Releases 最新版本，也可随时点击右下角 **`v1.2.0 · 检查更新`**，支持 **SHA-256 完整性校验 + 一键下载替换并自动重启**（同时支持独立 `.exe` 便携版与本地源码版）。

### 6. 无头 SolidWorks 模式与 SaaS Worker CLI 用法（`bp2sw/headless_runner.py`）
面向无人值守批量出图与未来云端 SaaS Worker 队列部署，提供**零 Qt（不加载 PySide6）**的静默 SolidWorks 执行内核与结构化 JSON 契约：
- **桌面端一键开启**：在 **【⚙ 设置 → 保存位置与生成类型】** 勾选 **启用 SolidWorks 无头静默模式**，可选连接策略：
  - `attach_or_spawn`（推荐）：若本机已打开桌面 SolidWorks，则无侵入静默复用（不隐藏主窗口、退出时不关闭桌面进程），仅在新建文档期间隐藏文档窗口并屏蔽弹窗；若未运行则后台拉起隐藏实例。
  - `spawn_dedicated`：通过 `DispatchEx` 拉起独立隐藏实例（`Visible=False` / `UserControl=False`），并支持任务结束后安全回收自启实例（`sw_close_on_exit`）。
- **无头 CLI / SaaS Worker 调用示例**：
  ```powershell
  # 查看全部无头 CLI 参数（不加载 PySide6）
  .\.venv\Scripts\python.exe main.py --headless --help

  # 健康检查（检测 SolidWorks 连接与本机模板）
  .\.venv\Scripts\python.exe main.py --headless --health

  # 从单个或批量规格 JSON 无头出图（导出 STEP + PDF，独立实例并在退出时清理）
  .\.venv\Scripts\python.exe main.py --headless --spec .\part_spec.json --out .\out --step --pdf --spawn-isolated --close-sw --result-json .\result.json
  .\.venv\Scripts\python.exe main.py --headless --batch-specs .\specs_dir --out .\out --no-previews

  # 从完整 HeadlessJobRequest JSON 文件或标准输入（-）执行 SaaS 作业
  .\.venv\Scripts\python.exe main.py --headless --job .\job_request.json --result-json .\job_response.json
  Get-Content .\job_request.json -Raw | .\.venv\Scripts\python.exe main.py --headless --job -

  # 全流程（识图 -> 物理校验 -> 无头 SW 建模出图 -> 可选视觉 QA）
  .\.venv\Scripts\python.exe main.py --headless --blueprint .\scan01.png --out .\out --qa
  ```
- **退出码契约**：`0` = 全部成功（`ok`），`2` = 批次部分成功（`partial`），`1` = 全部失败或参数错误（`failed`）；标准输出返回严格符合 `HeadlessJobResponse` Schema（`schema_version: "1.0"`）的 JSON。

---

## 环境要求

- **操作系统**：Windows 10 / 11（64 位）
- **CAD 软件**：
  - 执行 3D 建模与出图需安装并运行 **SolidWorks 2025**（或兼容 COM 接口版本）；
  - 导入二进制 `.dwg` 文件需本机安装 **AutoCAD**（自动后台调用 `accoreconsole.exe`）；
  - 仅做识图、预览、参数编辑或单元测试时无需打开 SolidWorks。
- **Python 环境**（仅源码运行需要）：Python 3.12+

---

## 安装与快速启动

### 方式一：下载免安装 Windows 桌面 App（推荐，无需安装 Python）
1. 前往 **[GitHub Releases](https://github.com/goldf2/blueprint-to-solidworks-gui/releases)** 下载最新版 `Blueprint2SolidWorksStudio-v*-win64.zip`；
2. 解压到任意文件夹，先打开 **SolidWorks 2025**；
3. 双击 **`Blueprint2SolidWorksStudio.exe`** 即可启动。

### 方式二：从源码运行（适合开发者）
```powershell
git clone https://github.com/goldf2/blueprint-to-solidworks-gui.git
cd blueprint-to-solidworks-gui

python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt

# 启动桌面工作台
.\.venv\Scripts\python.exe main.py

# 查看版本 / 运行离线单元测试
.\.venv\Scripts\python.exe main.py --version
.\.venv\Scripts\python.exe tests\test_unit.py
```

---

## 项目目录结构

```text
blueprint-to-solidworks-gui/
├── main.py                        # 程序入口（支持 --version 与 PyInstaller 资源定位）
├── run_gui.bat                    # Windows 一键启动脚本
├── requirements.txt               # Python 依赖清单
├── assets/
│   └── app_icon.ico               # 应用图标
├── bp2sw/
│   ├── version.py                 # 应用版本号与语义版本比较
│   ├── updater.py                 # GitHub Releases 自动检查、SHA-256 校验与自更新引擎
│   ├── config.py                  # 持久化配置（引擎、输出目录、导出格式开关）
│   ├── schemas.py                 # Pydantic v2 结构化蓝图参数与 QA 报告模型
│   ├── cad_ingest.py              # 多格式图纸/CAD 接入（WMF/DWG/DXF/DWF/PDF）
│   ├── image_utils.py             # 图像方向扶正与高清编码
│   ├── physics_validator.py       # 理论体积/重量与孔位越界物理验算
│   ├── excel_tracker.py           # BOM 自动匹配解析与彩色 Excel 进度表导出
│   ├── antigravity_agent.py       # Antigravity CLI 并发引擎与文件桥接管理器
│   ├── gemini_agent.py            # 官方 google-genai Interactions API 引擎
│   ├── sw_engine.py               # SolidWorks 2025/2026 COM 建模、无头静默保护、样条草图导入与国标出图引擎
│   ├── headless_runner.py         # Zero-Qt 无头 SolidWorks SaaS Worker 编排器与 JSON CLI 入口
│   ├── workers.py                 # 并发识图 QThreadPool + 单线程 STA SolidWorks 队列
│   ├── presets.py                 # 内置 3 个离线示例样板（无需 API Key 可直接测试出图）
│   └── gui/                       # PySide6 暗色 CAD 桌面界面、更新弹窗与设置窗口
├── packaging/
│   └── bp2sw.spec                 # PyInstaller Windows x64 便携版打包配置
├── tests/
│   └── test_unit.py               # 离线单元测试套件（CI 必跑门禁）
└── .github/
    ├── workflows/ci.yml           # Push / PR 自动语法检查与单元测试流水线
    └── workflows/release.yml      # 打 v* 标签自动打包 Windows App 并发布 GitHub Release
```

---

## 自动化发版与客户端自动更新

仓库已内置 [release.yml](.github/workflows/release.yml) 自动化发版流水线。发布新版本只需 2 步：
1. 修改 `bp2sw/version.py` 中的 `APP_VERSION`（例如改为 `"1.1.0"`）并合并到 `main`；
2. 推送新版本标签（或在 GitHub Actions 手动运行 `Build & Publish Windows App Release`）：
   ```powershell
   git tag v1.1.0
   git push origin v1.1.0
   ```
GitHub Actions 会自动在云端运行单元测试 → PyInstaller 打包 `.exe` → `--version` 冒烟检测 → 生成 `.zip` 与 `.sha256` → 发布到 **GitHub Releases**。随后所有已安装旧版本的客户端在启动或点击 **检查更新** 时，即可自动检测到新版本并一键升级重启！

---

## 参与协作

欢迎提交 Issue 与 Pull Request！详细的协作规范、分支命名、模块分工及 SolidWorks COM 开发注意事项请阅读 **[CONTRIBUTING.md](CONTRIBUTING.md)**。

## Apple Silicon Mac 迁移与远程 SolidWorks 建模机

本项目支持 **macOS (`arm64`) 桌面客户端 + Windows SolidWorks 远程建模机** 解耦工作模式，并提供了完整的一键脚本与迁移文档：

- **[docs/HANDOFF_MAC_CONTINUATION.md](docs/HANDOFF_MAC_CONTINUATION.md)**：Mac 接续开发上下文移交文档（分支基线、架构地图、已验证避坑点与待办路线图，已脱敏）；
- **[docs/MAC_MIGRATION_AND_REMOTE_SW.md](docs/MAC_MIGRATION_AND_REMOTE_SW.md)**：Apple Silicon Mac 环境迁移、跨平台边界矩阵、数据/WAL 安全拷贝、局域网/Tailscale 远程配对与排障指南；
- **[scripts/setup_macos_dev.sh](scripts/setup_macos_dev.sh)**：Mac (`arm64`) 一键开发环境初始化脚本；
- **[scripts/start_sw_server.ps1](scripts/start_sw_server.ps1)**：Windows SolidWorks 建模机服务端一键启动脚本；
- **[scripts/build_macos.sh](scripts/build_macos.sh)**：Mac 本地 `.app` 与 SHA-256 校验打包脚本。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
