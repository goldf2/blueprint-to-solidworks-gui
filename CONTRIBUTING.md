# 协作开发指南 (Contributing Guide)

欢迎参与 **蓝图转 SolidWorks 智能工作台 (`blueprint-to-solidworks-gui`)** 的共同开发！

## 1. 开发环境准备

- **操作系统**：Windows 10 / 11
- **Python**：3.12+
- **CAD 环境**：
  - 仅开发 UI、识图解析、矢量转换或单元测试时，无需安装 SolidWorks；
  - 联调 3D 建模与国标工程图时，需本机已安装并运行 **SolidWorks 2025**（或兼容 COM 接口版本）；
  - 联调二进制 `.dwg` 转 `.dxf` 时，需本机安装 **AutoCAD**（调用无界面 `accoreconsole.exe`）。

```powershell
git clone https://github.com/goldf2/blueprint-to-solidworks-gui.git
cd blueprint-to-solidworks-gui
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\python.exe tests\test_unit.py
```

## 2. 模块结构与并行分工建议

多人协作时建议在 **GitHub Issues** 先认领任务，并尽量按模块解耦开发以减少冲突：

| 模块路径 | 职责范围 |
| :--- | :--- |
| `bp2sw/cad_ingest.py` | 多格式蓝图/CAD 接入（WMF/EMF、DWG/DXF 样条提取、DWF/DWFx、PDF） |
| `bp2sw/antigravity_agent.py` / `gemini_agent.py` | 智能体并发识图、异形件脚本生成与视觉 QA |
| `bp2sw/sw_engine.py` | SolidWorks COM 参数化建模、样条草图导入与国标工程图自动标注 |
| `bp2sw/physics_validator.py` / `schemas.py` | 结构化参数 Schema 与理论重量/边界校验 |
| `bp2sw/gui/` | PySide6 桌面界面、实时进度条、图片浏览器与设置弹窗 |
| `tests/test_unit.py` | 纯离线单元测试（GitHub Actions CI 必跑门禁） |

## 3. 分支与提交规范

1. **禁止直接向 `main` 推送**，请先同步主分支并切出任务分支：
   - 新功能：`feat/<简短英文名>`（如 `feat/gear-template`）
   - 修 Bug：`fix/<简短英文名>`（如 `fix/dwg-spline-layer`）
   - 文档/测试：`docs/<名称>` 或 `test/<名称>`
2. **提交信息推荐遵循 Conventional Commits**：`feat:`、`fix:`、`refactor:`、`docs:`、`test:`、`ci:`。
3. **提 PR 前必跑本地检查**：
   ```powershell
   .\.venv\Scripts\python.exe -m compileall -q main.py bp2sw tests
   .\.venv\Scripts\python.exe tests\test_unit.py
   ```

## 4. SolidWorks COM 关键开发注意事项

- SolidWorks 必须在**单线程 STA 队列**（`bp2sw/workers.py` 中的 `SolidWorksQueueWorker`）中调用，禁止多线程并发操作 COM；
- pywin32 中 `CDispatch` 对象满足 `callable(...) == True`，调用 0 参 COM 属性/方法一律使用 `unwrap(...)`（禁止直接写 `doc.EditRebuild3()`）；
- 草图绘制期间务必开启 `sm.AddToDB = True` 并在 `finally` 中恢复，避免 SolidWorks UI 自动吸附吞掉圆心或线段；
- **安全红线**：严禁提交任何 API Key、本机 `~/.bp2sw_gui_config.json` 或未脱敏的客户真实图纸/BOM 文件。
