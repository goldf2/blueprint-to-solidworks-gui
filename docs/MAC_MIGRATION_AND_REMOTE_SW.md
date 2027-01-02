# Apple Silicon Mac 迁移与远程 SolidWorks 解耦指南

本指南面向将 `Blueprint-to-SolidWorks Studio` 日常开发与办公迁移至 **Apple Silicon (`M1/M2/M3/M4`, `arm64`) macOS** 的工程师，同时说明如何通过局域网或加密组网（Tailscale / ZeroTier）远程调用 Windows SolidWorks 建模机。

---

## 1. Apple Silicon Mac 开发环境一键迁移

### 1.1 基础依赖安装（Homebrew）
在 Mac 终端依次执行：

```bash
# 安装 Homebrew（若尚未安装）
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"

# 安装 Python 3.12、Git 与 GitHub CLI
brew install python@3.12 git gh

# 登录 GitHub CLI（用于推送分支与触发/下载 CI 产物）
gh auth login
```

### 1.2 克隆仓库并运行一键初始化脚本
```bash
git clone https://github.com/goldf2/blueprint-to-solidworks-gui.git
cd blueprint-to-solidworks-gui

# 切换至当前开发分支（推送到远端后可直接 checkout）
git checkout feat/v1.3.0-unified-workbench

# 运行一键环境初始化（创建 .venv、安装依赖、compileall 与核心单测）
bash scripts/setup_macos_dev.sh
```

`scripts/setup_macos_dev.sh` 使用纯 LF 换行符，会自动完成：
- 检查 `Darwin` 系统与 `arm64` 架构；
- 验证 Python 3.12+；
- 创建 `.venv` 并安装 `requirements.txt` 与 `pyinstaller`；
- 运行 `python -m compileall -q main.py bp2sw mfg_quote tests`；
- 运行 `tests.test_macos_compat` 与 `tests.test_sw_remote` 离线测试。

### 1.3 Antigravity 与 Codex CLI 配置
- 在 Mac 安装 Antigravity 桌面端或 Codex CLI 后，在终端验证命令可用：
  ```bash
  which codex || true
  which agy || true
  ```
- 若在 Mac 上使用 `antigravity_cli` 或 `codex_cli`，打开软件【设置】检查 CLI 路径是否已指向 Mac 可执行路径（勿直接沿用 Windows 的 `C:\...\agy.exe`）。

---

## 2. 跨平台架构边界矩阵

| 模块 / 能力 | macOS (`arm64`) | Windows (`x64`) | 说明 |
| :--- | :--- | :--- | :--- |
| PySide6 桌面 GUI / 多项目标签页 | 原生支持 | 原生支持 | 无 Win32 强依赖 |
| 多模态 AI 识图 / 物理验算 / 查重去重 | 原生支持 | 原生支持 | 纯 Python + Pydantic |
| 工艺管理 / BOM 核价 / `mfg_quote` | 原生支持 | 原生支持 | SQLite + PySide6 |
| 项目包 `.bp2sw` / 文件管理 / 回收站 | 原生支持 | 原生支持 | Win32 文件属性调用已按平台隔离 |
| PDF / DXF / 图片 / WMF(基础) 接入 | 原生支持 | 原生支持 | `.dwg` 转 `.dxf` 依赖本机 AutoCAD `accoreconsole.exe` |
| 远程 SW 客户端 (`RemoteSWClient`) | 原生支持 | 原生支持 | 100% Python stdlib HTTP 客户端 |
| 本机 SolidWorks COM (`bp2sw/sw_engine.py`) | 不支持 | 原生支持 | `pywin32` / `pythoncom` 仅 Windows 可用 |
| 远程 SW 服务端 (`RemoteSWModelingServer`) | 仅测试/禁用启动 | 原生支持 | Mac 客户端界面已自动禁用“本机 SolidWorks”与“启动服务” |

> Mac 端默认执行模式：若已配置 `sw_remote_url` 则默认为 `remote`，否则默认为 `disabled`（仅识图与工艺模式）。

---

## 3. 项目数据与配置安全迁移清单

迁移前请先关闭所有正在运行的 `Blueprint2SolidWorksStudio` 桌面窗口，确保 SQLite 数据已完整落盘。

### 3.1 需要拷贝的文件/目录清单
| 来源（Windows） | 目标（macOS） | 说明 |
| :--- | :--- | :--- |
| `%USERPROFILE%\.bp2sw_gui_config.json` | `~/.bp2sw_gui_config.json` | GUI 全局配置（需按需修改路径类字段，如 `output_dir`、`agy_cli_path`） |
| `%USERPROFILE%\.bp2sw\` | `~/.bp2sw/` | 全局状态与缓存目录（若存在） |
| 项目包 `*.bp2sw`（如 `10B4s.bp2sw`、`13b4s.bp2sw`） | `~/Projects/` 或自定义目录 | 项目完整数据库、图纸与输出产物 |
| `mfg_quote/config/` 与 `mfg_quote.db` | 对应仓库目录或项目数据目录 | 工艺参数与核价基础库（若独立使用） |

### 3.2 SQLite WAL Checkpoint 安全拷贝规范
拷贝任何 SQLite 数据库（如 `.bp2sw` 内的数据库或 `mfg_quote.db`）之前，严禁只拷贝 `.db` 主文件而忽略 `-wal` / `-shm` 日志文件。推荐先执行一次 WAL checkpoint：

```powershell
# 在 Windows 源端关闭程序后，可选执行 checkpoint 合并 WAL 日志
.\.venv\Scripts\python.exe -c "import sqlite3, sys; p=sys.argv[1]; c=sqlite3.connect(p); print(c.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()); c.close()" "D:\path\to\project.bp2sw\project.db"
```

如果未做 checkpoint，请务必将主文件与同名 `-wal`、`-shm` 文件作为一个整体打包拷贝。

### 3.3 安全红线
- 严禁将任何 API Key、Bearer Token、`~/.bp2sw_gui_config.json`、`*.bp2sw` 业务项目包或 `mfg_quote.db` 提交到 Git 仓库。
- 若发现密钥曾经明文分享或误入日志，请立即重新生成并轮换。

---

## 4. Mac 客户端与 Windows SolidWorks 建模机远程解耦实操

### 4.1 在 Windows SolidWorks 主机启动建模服务
推荐使用仓库自带的一键启动脚本 `scripts/start_sw_server.ps1`：

```powershell
# 默认绑定 0.0.0.0:8765，无头静默模式，1 个 STA 并发槽
powershell -ExecutionPolicy Bypass -File .\scripts\start_sw_server.ps1

# 指定端口、密钥与多实例并发（1-4）
powershell -ExecutionPolicy Bypass -File .\scripts\start_sw_server.ps1 -Port 8765 -Token "your_strong_token" -Parallel 2

# 若需在桌面观察 SolidWorks 界面，可加 -NoHeadless
powershell -ExecutionPolicy Bypass -File .\scripts\start_sw_server.ps1 -NoHeadless
```

脚本会自动检测 `.venv\Scripts\python.exe` 或便携版 `Blueprint2SolidWorksStudio.exe`，并打印检测到的局域网 IP、配对 JSON 提示以及防火墙放行指令。

### 4.2 Windows 防火墙放行 8765 端口
在管理员 PowerShell 中执行一次：

```powershell
New-NetFirewallRule -DisplayName "BP2SW Remote SW Server" -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow
```

### 4.3 一键复制与粘贴配对配置
1. **Windows 端 GUI**：点击左侧栏 **【远程SW】** -> 切换到 **【本机 SW 建模机服务 (Windows 服务端)】** -> 点击 **【启动服务】** -> 点击 **【复制客户端配对配置】**（生成紧凑 JSON `{"url":"http://...","token":"..."}`）。
2. **Mac 端 GUI**：点击左侧栏 **【远程SW】** -> 默认打开 **【连接远程 SW 建模机 (客户端)】** -> 点击 **【粘贴配对配置】**（自动解析 JSON 或 `bp2sw://remote?url=...&token=...` 并切换为 `remote` 模式） -> 点击 **【测试连通性】** 查看往返延迟（`ms`）、主机名、SW 状态与队列/并发槽位 -> 点击 **【保存并应用】**。

修改后，`MultiProjectShellWindow` 会自动将远程 SW 参数同步并广播到所有已打开的项目标签页，并写入本地配置。

### 4.4 局域网与 Tailscale / ZeroTier 跨网加密互联
- **同局域网**：直接填写 Windows 主机的 RFC1918 地址（如 `http://192.168.1.50:8765`），建议在路由器中为建模机绑定静态 DHCP IP。
- **跨网 / 远程办公**：推荐在 Windows 建模机与 Mac 上同时安装 **Tailscale** 或 **ZeroTier**，使用虚拟内网 IP（如 Tailscale `100.x.y.z`）访问，所有流量自动经 WireGuard / 端到端加密传输，无需将 `8765` 端口暴露到公网。
- **安全建议**：不要把未配置 TLS 反向代理的 HTTP 服务直接端口映射到公网。

### 4.5 常见排障表
| 现象 | 常见原因 | 排查与解决 |
| :--- | :--- | :--- |
| 连接超时 / 不可达 | 防火墙拦截或 IP 不可达 | 确认 Windows 防火墙已放行 TCP `8765`；确认未使用 Clash/TUN 虚拟 IP `198.18.x.x` |
| HTTP 401 未授权 | Bearer Token 不一致 | 在 Windows 服务端重新复制配对配置，在 Mac 端重新粘贴并保存 |
| 延迟高或上传 DXF 超时 | 跨网链路抖动 | 检查 Tailscale 是否走了中继（DERP）；适当增大客户端“任务超时”秒数 |
| 建模提示 SolidWorks 连接失败 | 建模机 SW 未安装/授权异常 | 在 Windows 主机手动打开一次 SolidWorks 确认许可正常，再重试 |
| 并发 `parallel > 1` 抢占实例 | 交互模式或 PID 碰撞 | `parallel > 1` 仅在无头模式（`headless=True`）下启用 `spawn_dedicated` + `avoid_pids` 实例隔离；若传 `-NoHeadless` / 取消无头勾选，会自动降为 `parallel=1` 并给出警告；若发生 PID 碰撞会拒绝共享并报错 |
| Mac 上【本机 SolidWorks】置灰 | 平台保护机制 | 正常现象，macOS 无 Win32 COM，请选择远程建模机或免 SW 模式 |

---

## 5. Mac 日常开发、测试、打包与分支状态

### 5.1 日常开发与测试
```bash
source .venv/bin/activate
python main.py

# 语法检查与核心回归测试
python -m compileall -q main.py bp2sw mfg_quote tests
QT_QPA_PLATFORM=offscreen python -W ignore::UserWarning -m unittest tests.test_macos_compat tests.test_sw_remote -q
```

### 5.2 本地打包 Apple Silicon `.app`
```bash
bash scripts/build_macos.sh
```
产物位于 `dist/Blueprint2SolidWorksStudio.app`、`dist/Blueprint2SolidWorksStudio-v*-macos-arm64.zip` 以及对应的 `.sha256` 校验文件。

### 5.3 GitHub Actions `macos-14` 云构建
仓库已内置 `.github/workflows/build-macos.yml`：
- **手动触发**：进入 GitHub Actions -> `Build macOS (Apple Silicon)` -> `Run workflow`（可选 `arm64` 或 `x86_64`）。
- **标签发布**：推送 `v*` 标签后会自动校验 `APP_VERSION`、运行测试、打包 `.app` 并上传到 GitHub Release。

### 5.4 当前分支状态（核对基准）
- `main`：`55ab60b`（与 `origin/main` 同步）
- `feat/v1.3.0-unified-workbench`：`f592295`（相对 `origin/feat/v1.3.0-unified-workbench` 领先 7 个提交；Phase 3 工作区更改尚未提交）

完成评审与提交后，在 Windows 源端推送分支即可在 Mac 拉取：
```bash
# Windows 源端（确认提交完成后执行）
git push origin feat/v1.3.0-unified-workbench

# Mac 目标端
git fetch origin
git checkout -B feat/v1.3.0-unified-workbench origin/feat/v1.3.0-unified-workbench
```

---

## 6. Antigravity 自定义智能体与技能目录迁移清单

如需在 Mac 上保留相同的自定义规则、技能与 MCP 配置，可按需拷贝以下目录（拷贝前检查并剔除含硬编码 Windows 路径或明文密钥的片段）：

| 来源（Windows） | 目标（macOS） | 说明 |
| :--- | :--- | :--- |
| `%USERPROFILE%\.gemini\config\` | `~/.gemini/config/` | Antigravity 插件、规则与自定义配置 |
| `%USERPROFILE%\.gemini\config\skills\` | `~/.gemini/config/skills/` | 本地自定义技能目录（如 `bp2sw-concurrent-reader`） |
| `%USERPROFILE%\.codex\`（若使用） | `~/.codex/` | Codex CLI 配置文件（勿同步明文凭据缓存） |

迁移后在 Mac 重启 Antigravity 或 Codex CLI，确保路径与可执行文件检查通过。
