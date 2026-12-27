# 蓝图转 SolidWorks 智能工作台 (Antigravity / Gemini + SolidWorks 2025)

一款面向机械工程图纸与 2D CAD 文件的本地 Windows 桌面 GUI 工具，支持 **多种图纸/CAD 输入格式**、**三种智能体识图引擎**、以及 **可配置的保存位置与多格式输出**。

## 支持的输入文件类型
- **扫描蓝图图片**：`.jpg` / `.jpeg` / `.png` / `.bmp` / `.tif` / `.tiff` / `.webp`
- **AutoCAD 二维图纸（含样条曲线 `SPLINE`）**：`.dwg`（自动调用本机 AutoCAD Core Console 无弹窗无损转 DXF）、`.dxf`
  - 自动提取图面文字/尺寸标注辅助 AI 精读，并可在 SolidWorks 2025 中通过原生 `import_dxf_sketch`（`CreateSpline2`）**1:1 导入样条曲线、圆弧与多段线轮廓直接拉伸/旋转**
- **Windows 矢量图元**：`.wmf` / `.emf`（兼容 Placeable WMF、标准 WMF 及 EMF，Windows GDI+ 高清渲染）
- **Autodesk 设计网页格式与 PDF**：`.dwfx`（OpenXPS 原生矢量渲染）、`.dwf`（内嵌图提取 + AutoCAD 兜底渲染）、`.pdf`（高 DPI 渲染 + 矢量文字摘录）

## 三种智能体引擎
1. **Antigravity 自动并发（默认推荐，订阅套餐·免粘贴·零额外 API 费用）**：后台自动多线程调用本机已登录订阅账号的官方 `agy.exe` CLI，带实时流动进度条、每秒耗时计时与分阶段日志；
2. **Antigravity 对话协作（手动触发桥接）**：导出批次清单并复制 1 行指令到剪贴板，贴到 Antigravity 对话窗口由 `bp2sw-concurrent-reader` 技能派发多子代理处理并实时热加载回桌面端；
3. **Gemini API Key（Google AI Studio）**：独立调用最新官方 `google-genai` Interactions API。

## 可配置保存位置与输出类型
点击主界面底部状态栏 **`📁 导出: ...`** 或顶部 **【⚙ 设置 → 保存位置与生成类型】**：
- **目录配置**：自由指定主输出目录；可切换“按类型自动分子目录”或“全部平铺保存”；也可单独覆写 3D 零件目录 / 工程图目录；
- **导出格式自由多选**：`.SLDPRT`（3D 建模）、`.STEP`（通用 3D）、`.SLDDRW`（国标工程图）、`.pdf`（工程图 PDF）、`.dwg`（AutoCAD 图纸）、`.xlsx`（彩色进度统计表）。仅勾选 3D 模型时自动跳过工程图，提速约 2 倍。

## 快速启动与自动更新
1. 确保本机已打开 **SolidWorks 2025**。
2. **方式一（免安装 Windows App，推荐给新用户）**：前往 [GitHub Releases](https://github.com/goldf2/blueprint-to-solidworks-gui/releases) 下载最新 `Blueprint2SolidWorksStudio-v*-win64.zip`，解压后双击 **`Blueprint2SolidWorksStudio.exe`** 即可运行（无需安装 Python）。
3. **方式二（源码运行）**：双击 `run_gui.bat`，或运行 `.venv\Scripts\python.exe main.py`（可运行 `main.py --version` 查看当前版本）。
4. **版本管理与自动更新**：软件启动时自动检查 GitHub Releases 新版本，也可随时点击底部状态栏 **`v1.0.0 · 检查更新`** 按钮一键下载、SHA-256 校验并自动重启升级（独立 `.exe` 与源码运行模式均支持）。
