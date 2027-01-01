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

## 3. 健康检查

部署完成后验证：

```bash
curl -fsS https://sw.oaktechz.com/healthz
```

期望返回包含 `"ok": true`、`"service": "sw-relay"`、`"casdoor_configured": true` 的 JSON。

## 4. 安全说明

- 生产环境务必保持 `RELAY_ALLOW_DEV_LOGIN=false`。
- `/auth/v1/dev-login` 即使启用也仅接受真实回环地址（`127.0.0.1` / `::1`）。
- 设备访问令牌仅以 SHA-256 哈希形式写入 `device_sessions`，不会明文落盘。
- 如需反向代理（Traefik / Nginx），请确保 `POST /relay/v1/nodes/*/poll` 的读超时大于 `RELAY_POLL_TIMEOUT_SEC`（建议 >= 60s），且 `client_max_body_size` >= 260m 以支持 `artifacts.zip` 上传。
