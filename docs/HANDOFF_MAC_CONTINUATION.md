# macOS 接续开发移交文档 (`HANDOFF_MAC_CONTINUATION.md`)

> 适用范围：在 Apple Silicon macOS 设备上开启新的开发会话，无缝接续 `Blueprint-to-SolidWorks Studio` 研发。  
> 本文档已完全脱敏，不含任何密钥、Token、局域网地址、个人目录或私有项目数据。

---

## 1. 当前代码基线与开场提示

- **仓库**：`https://github.com/goldf2/blueprint-to-solidworks-gui`
- **活动开发分支**：`feat/v1.3.0-unified-workbench`（`main` 分支保持稳定基线，勿直接推送或强推 `main`）
- **当前版本**：`v1.3.3-rc.4`（`bp2sw/version.py`）
- **配套迁移与远程 SW 文档**：[`docs/MAC_MIGRATION_AND_REMOTE_SW.md`](MAC_MIGRATION_AND_REMOTE_SW.md)

在 Mac 上打开新对话时，可直接发送：

```text
请先阅读 docs/HANDOFF_MAC_CONTINUATION.md 和 docs/MAC_MIGRATION_AND_REMOTE_SW.md，
确认当前分支为 feat/v1.3.0-unified-workbench、版本为 v1.3.3-rc.4，
然后协助我继续下一步开发。
```

---

## 2. Apple Silicon macOS 快速启动

```bash
git clone -b feat/v1.3.0-unified-workbench https://github.com/goldf2/blueprint-to-solidworks-gui.git
cd blueprint-to-solidworks-gui

# 1. 初始化 Python 虚拟环境与依赖（scripts/*.sh 已通过 .gitattributes 固定 LF）
chmod +x scripts/setup_macos_dev.sh
./scripts/setup_macos_dev.sh
source .venv/bin/activate

# 2. 启动桌面工作台（macOS 自动默认为远程/免 SW 模式）
python main.py

# 3. 跑无头单元测试
QT_QPA_PLATFORM=offscreen python -m compileall -q bp2sw mfg_quote tests
QT_QPA_PLATFORM=offscreen python -m unittest -v \
  tests.test_model_router_and_sw_quality \
  tests.test_task_queue \
  tests.test_multi_project \
  tests.test_sw_remote \
  tests.test_macos_compat \
  tests.test_file_manager_and_trash
```

远程连接 Windows SolidWorks 建模机：
1. 在 Windows 宿主机运行 `scripts/start_sw_server.ps1`（或在 Windows GUI 打开 `工具 -> 远程 SolidWorks 建模中心` 启动服务并复制配对码）。
2. 在 macOS 端打开 `工具 -> 远程 SolidWorks 建模中心`，粘贴配对码（JSON 或 `bp2sw://remote?...` URI），测试连通并保存即可远程派发建模与出图。

---

## 3. 核心架构与已完成功能（`v1.3.0` -> `v1.3.3-rc.4`）

### 3.1 多项目工作台与 Scheme A1 界面
- **多项目壳**（`bp2sw/gui/multi_project_window.py`）：支持同时打开多个 `.bp2sw` 项目包标签页切换与并发操作，共享 `SolidWorksQueueWorker` 并通过 `ProjectSWProxy` 隔离信号与队列控制。
- **左导轨四模块**：`蓝图SW`、`工艺`（Tabs 0, 1）、`报价`（Tabs 3, 5）、`基础库`。已永久移除旧 MRP II 排产标签页 UI。
- **报价右侧辅助栏**（`mfg_quote/gui/`）：7:3 分栏可折叠 `aux_panel`，包含：
  - 方案切换置顶卡片（`CostingScheme` 按组件/单件勾除核算，无重复工具栏控件）；
  - 辅助页签 `商务汇总与调参`（10 行瀑布汇总 + 6 项实时费率微调）；
  - 辅助页签 `工艺明细与蓝图`（5 列工序表 + 懒加载紧凑蓝图预览）。
- **性能优化**：`matplotlib` / `openpyxl` / `exporters` 懒加载、`RateSettingsWidget` 延迟填表、主题幂等守卫，500+ 零件首切与同步速度提升显著。
- **保存与重算**：报价工具栏提供 `保存方案`；工艺页 `重新计算 (F5)` 会刷新未提交调参、校验基础库费率、按需自动同步已识图零件并刷新全表（仅更新内存结果，需手动保存落盘）。

### 3.2 项目文件管理与统一回收站
- **同步目录管理**（`bp2sw/project_store.py`、`bp2sw/gui/file_manager_dialog.py`）：`ProjectFileManagerDialog` 支持新建/重命名/移动目录、移动任务、重命名原图，严格同步 `00_原始图纸_Sources/` + `01_零件_Parts/` + `03_工程图_Drawings/` + `.bp2sw_project.db`。
- **统一回收站**（`bp2sw/dedup.py`）：新增 `99_回收站_Trash/`（兼容读取历史 `99_重复隔离区_Quarantine/`），支持批次预览、一键还原（含自动重建空目录）与清空，并保护主本与共享文件不被误移。

### 3.3 自动挡模型分级路由（`v1.3.3-rc.4`）
- **核心模块**：`bp2sw/model_router.py`（纯 Python、零 API 开销启发式评分）。
- **选项标识**：在系统设置模型下拉框中选择 `auto (自动挡 · 按图纸复杂度分级)`（底层序列化为 `"auto"`）。
- **三档映射**：
  - `antigravity_cli`：`gemini-helium-medium` (fast) -> `gemini-4-neon-medium` (balanced) -> `gemini-4-neon-high` (high)
  - `gemini_api`：`gemini-helium` -> `gemini-4-carbon` -> `gemini-4-neon`
  - `openai_api`：`gpt-4.1-mini` -> `gpt-5.2` -> `gpt-5.4`
  - `codex_cli`：`gpt-5.2` -> `gpt-5.3-codex` -> `gpt-5.4`
- **动态超时与返工升档**：根据目标模型自动抬高超时下限（`240s` / `360s` / `480s`），失败或 QA 返工时自动升一档重跑。
- **QA 模型安全兜底**：严禁将字面量 `"auto"` 传入 QA 模型字段；`OpenAICompatibleAgent` / `CodexCLIAgent` / `GeminiBlueprintAgent` 与设置下拉框已做过滤与兜底。

### 3.4 统一任务队列管理（`v1.3.3-rc.4`）
- **核心控制器**：`bp2sw/task_queue.py`（`QueueEntryView` + `ManagedRunQueue`，纯 Python、`RLock` 线程安全，管理 `ai` 与 `qa` 排队和运行槽位）。
- **SolidWorks 队列扩展**：`bp2sw/workers.py`（`SolidWorksQueueWorker` + `ProjectSWProxy`）支持按项目独立暂停/恢复（A 项目暂停不影响 B 项目、暂停期间跳过脚本预生成、不忙等、不阻塞 `quit`/`check`/`update_cfg`）、置顶、上移/下移、重排（保留优先级带）、移出等待项、仅清空等待项（不打断运行中任务）。
- **界面入口**：`bp2sw/gui/task_queue_dialog.py`（非模态主题化 7 列表格窗口，阶段筛选、运行中项禁用重排/移出、1s 可见期刷新保留多选）；`MainWindow` 在日志栏右侧提供 `任务队列` 与 `暂停队列` 按钮（不占用 `main_toolbar` 宽度），菜单 `工具 -> 任务队列管理器... (Ctrl+Shift+Q)`，以及任务表右键 `加入队列 (置顶优先)` / `移出等待队列`。

### 3.5 SolidWorks 建模与 2D 工程图修复（`v1.3.3-rc.4`）
- **`_extrude_boss` 零厚度兜底**：`merge=True` 返回 `None` 时自动改用 `merge=False` 重试；仍失败则累加 `failed_boss_count` 并写入 `failed_feature_details`。
- **`_extrude_cut_through_all` 失败计数**与**未消耗草图自动隐藏**（`BlankSketch()` + `_hide_sketches`）。
- **静默失败即时修复**：`SWBuildWorker` 在 `failed_boss_count > 0` 或 `failed_cut_count > 0` 时直接触发脚本自修并按自动挡升档（AI 非取消异常时保留已建 `out` 不丢成果）。
- **脚本提示词强化**（全部 AI Agent）：禁用 `SelectByRay` 选任意实体面直接草绘孔/凸台，内置三大标准基准面 `(u, v) -> (X, Y, Z)` 符号对照表与薄板接缝重叠提示。
- **2D 原生标注增强**：优先 `view.SelectEntity` 选取可见圆孔边，并新增 `_dimension_visible_view_linear_edges` 自动标注外形总宽/总高；`reannotate_2d` 限制最多 1 轮防止重复空转。
- **客观质量分口径**：`bp2sw/quality_score.py` 中 `A/B/C/D/F + 数字` 为 AI 视觉质检实测分，`初评 <数字>` 为基于模板/重量偏差/失败特征的物理初评。

---

## 4. 关键工程规范与已知避坑点

1. **开发与审查流程**：非平凡改动遵循 `code-builder` (TDD) -> 独立只读 `code-reviewer` -> 最多 3 轮有界返工至 `PASS`。
2. **零 Emoji 规范**：源码、QSS、UI 文案、日志、脚本与文档中禁止出现 Emoji。
3. **行尾换行**：`.gitattributes` 强制 `*.sh text eol=lf`，避免在 macOS 上因 CRLF 报 `/bin/bash^M`。
4. **遗留隔离区兼容**：保留 `bp2sw/dedup.py` 中的 `QUARANTINE_DIR_NAME = "99_重复隔离区_Quarantine"` 与 `resolve_quarantine_root()`，旧单元测试依赖它们。
5. **模型字段与 Pydantic v2 注意事项**：
   - `PartItem` 使用 `blueprint_path` 与 `upright_image`（非 `blueprint_image`）。
   - `ShopRatesConfig` 等模型比较相等性时使用 `.model_dump()`，避免 `__pydantic_private__` 缓存干扰。
   - `QToolBar.addWidget()` 控制显隐时须操作返回的 `QAction`。
6. **已知无关环境现象**：
   - Windows 离屏字体下 `tests.test_unit.TestMainWindowUILayout.test_menubar_and_toolbar_fit_1280` 与 `test_main_window_ux_banner_panel_filter_storage_and_logs` 存在预置 `main_toolbar` 宽度断言差异（`1330 <= 1280`），在修改工具栏时留意勿继续加宽。
   - 离屏测试退出阶段偶见 `mfg_quote/gui/image_viewer.py:373` / `bp2sw/gui/image_viewer.py:409` 的 `RuntimeError`（C++ `QGraphicsPixmapItem` 提前析构），不影响测试断言。
   - Live SolidWorks COM 行为（`view.SelectEntity`、`BlankSketch`、`FeatureExtrusion2(..., merge=False)`、`AddDimension2`）仍需在 Windows 实机 + SolidWorks 会话中回归验证。

---

## 5. 待办路线图与延后项

1. **Apple Silicon 实机验证与打包**：
   - 在真实 macOS arm64 环境检查中文字体、Retina HiDPI 缩放、弹窗布局与 `TaskQueueDialog` / `ProjectFileManagerDialog` / `SWRemoteServerDialog` 交互。
   - 通过 `.github/workflows/build-macos.yml` 或 `scripts/build_macos.sh` 验证 `.app` / `.dmg` 产物启动。
2. **远程 SolidWorks 联调**：
   - 在 Windows + macOS 之间实测 `bp2sw/sw_remote.py` 多实例并发 (`parallel=1..4` 无头模式) 与 `failed_boss_count` / `failed_feature_details` 字段透传。
3. **复杂钣金件与大型铸件专项优化**：
   - 多件焊接护盖、斜角度折边与多腔铸件的建模质量提升及 2D 工程图原生尺寸覆盖率改进。
4. **队列与自动挡小改进（可选）**：
   - `reannotate_2d` 轮次计数器与 `rebuild_3d` 解耦。
   - `_sheet_size_re` 仅匹配文件名而非父目录名。
   - `_stop_queues()` 停止时保留手动通过的 `prev_qa_status`。
   - 为 OpenAI / Codex / Gemini 的 `"auto"` 路由补充直接单元测试。
5. **远期大版本（用户已明确延后）**：
   - `con01` 云端控制面鉴权 / 出站 WebSocket SW 中继 / SaaS 服务。
6. **发布前检查**：
   - 合并 `feat/v1.3.0-unified-workbench` 至 `main` 或打正式 Release Tag 前，需跑通全量 `unittest` 并经用户确认。
