# sw_relay — Con01 Coolify 部署说明

`sw_relay` 是零第三方依赖（100% Python 3.12 标准库）的 SolidWorks 云端中继服务，通过 Casdoor SSO 提供统一登录、节点长轮询与跨网段建模任务转发。

## 1. Casdoor 凭据准备

1. 打开 Casdoor 管理页：
   `https://casdoor.xiangshu.me/applications/admin/sw-studio`
2. 确认组织为 `oaktechz-saas`，应用 `Client ID` 为 `1e2b09d2864bbd3b0f07`。
3. 确认回调地址包含：
   `https://sw.oaktechz.com/auth/casdoor/callback`
4. 复制应用的 `Client secret`，填入 Coolify 环境变量 `CASDOOR_CLIENT_SECRET`（切勿提交到仓库或打印到日志）。

## 2. Coolify 部署清单（Con01）

- 构建方式：Dockerfile（`sw_relay/Dockerfile`，构建上下文设为仓库根目录 `.`）
  或 Docker Compose（`sw_relay/docker-compose.yml`）
- 绑定域名：`https://sw.oaktechz.com` -> 容器端口 `8788`
- 持久化卷：挂载 `/data`（保存 `relay.db` SQLite WAL 数据库与 `jobs/` 任务产物）
- 环境变量（参考 `sw_relay/.env.example`）：
  - `RELAY_HOST=0.0.0.0`
  - `RELAY_PORT=8788`
  - `RELAY_PUBLIC_ORIGIN=https://sw.oaktechz.com`
  - `RELAY_DATA_DIR=/data`
  - `CASDOOR_ENDPOINT=https://casdoor.xiangshu.me`
  - `CASDOOR_ORG=oaktechz-saas`
  - `CASDOOR_APP=sw-studio`
  - `CASDOOR_CLIENT_ID=1e2b09d2864bbd3b0f07`
  - `CASDOOR_CLIENT_SECRET=<从 Casdoor 管理页复制>`
  - `RELAY_ALLOW_DEV_LOGIN=false`
  - `RELAY_GITHUB_REPO=goldf2/blueprint-to-solidworks-gui`
  - `RELAY_GITHUB_TOKEN=<可选，用于提高 GitHub Releases API 速率限制，切勿写入日志或仓库>`
  - `RELAY_UPDATE_CACHE_TTL_SEC=300`（范围 30..3600 秒）

## 3. 健康检查

部署完成后验证：

```bash
curl -fsS https://sw.oaktechz.com/healthz
```

期望返回包含 `"ok": true`、`"service": "sw-relay"`、`"casdoor_configured": true` 的 JSON。

## 4. 自动更新 feed 与代理接口（公开只读）

- `GET /updates/v1/latest?app=sw-studio&platform=macos-arm64&include_prerelease=0`
  - 支持应用：`sw-studio`（平台 `macos-arm64`、`win64`、`sw-server-win64`）、`quote-studio`（平台 `macos-arm64`、`win64`）。
  - 基于 TTL 缓存查询 GitHub Releases，校验对应 `.sha256` 文件为 64 位小写十六进制，上游短暂故障时回退到过期缓存。
- `GET /updates/v1/download?app=sw-studio&platform=macos-arm64&tag=sw-studio-v1.3.3-rc.4`
  - 仅代理已通过缓存校验的 GitHub Release 资产 URL（含重定向主机白名单校验，防止 SSRF），上限 512 MB。

## 5. 安全说明

- 生产环境务必保持 `RELAY_ALLOW_DEV_LOGIN=false`。
- `/auth/v1/dev-login` 即使启用也仅接受真实回环地址（`127.0.0.1` / `::1`）。
- 设备访问令牌仅以 SHA-256 哈希形式写入 `device_sessions`，不会明文落盘。
- 如需反向代理（Traefik / Nginx），请确保 `POST /relay/v1/nodes/*/poll` 的读超时大于 `RELAY_POLL_TIMEOUT_SEC`（建议 >= 60s），且 `client_max_body_size` >= 260m 以支持 `artifacts.zip` 上传。
