# Pico 生产部署核对清单

生产配置以 `.env.production.example` 为模板；真实密钥只保存在服务器，
不得写入 Git、日志或 PR 评论。

## 部署前

- [ ] `PICO_ENV=production`
- [ ] `PICO_JWT_SECRET` 为独立随机值（至少 32 字符），不是开发默认值
- [ ] `PICO_ACCEPT_TEST_ISSUER=false`
- [ ] `PICO_ALLOW_TEST_ISSUER_BREAK_GLASS=false`
- [ ] `PICO_OPENAI_PROXY_KEY` 为 LibreChat→Pico 内网专用随机值（至少 32 字符）
- [ ] 模型统一走 New API 网关：`DEEPSEEK_BASE_URL=http://127.0.0.1:3000/v1`，`DEEPSEEK_API_KEY` 填 New API 令牌（不是厂牌钥），`DEEPSEEK_MODEL` 填网关上有的模型名。`DEEPSEEK_*` 只是槽位名；模板里的厂牌直连地址要改掉，直连厂牌和 `KIMI_*` 只作本地 / 可选覆盖
- [ ] `PICO_MODEL_PROVIDER=deepseek`（选用上面的 `DEEPSEEK_*` 槽位，不是直连 DeepSeek）
- [ ] `PICO_ALLOWED_MODELS` **首项**为产品档位（推荐 `pico-fast,pico-deep`，实际模型由 `DEEPSEEK_MODEL` 定）；**禁止**把坏的 `kimi-k2.x` 放第一位作默认
- [ ] `PICO_CHAT_RPM`、`PICO_CHAT_MAX_CONCURRENT`、`PICO_RUN_MAX_TOKENS` 为正数
- [ ] `ALLOW_REGISTRATION=false`、`ALLOW_UNVERIFIED_EMAIL_LOGIN=false`
- [ ] `PICO_DEMO_SEED=0`
- [ ] LibreChat 的 `CREDS_KEY`、`CREDS_IV`、`JWT_SECRET`、
      `JWT_REFRESH_SECRET` 均为相互独立的随机值
- [ ] Pico API、Mongo 仅监听内网或 loopback；公网只开放 HTTPS
- [ ] **和 edu-core 同机**：pico 常驻服务都有内存上限（`docker-compose.host.yml` 的 `mem_limit`：pico-api 3g、librechat 2g、meili 6g（须容下整份 data.mdb，#1434）、mongo 1g、两个 edu 桥 256m、浏览器沙箱 512m、office 1g；new-api 在 `/home/ops/new-api` 自己的 compose 里 1g），pico#1324
- [ ] **浏览器沙箱出网**：`pico-sandbox` 在自己的网络 `pico-sb`（172.30.251.0/24）；宿主防火墙单元 `pico-ws-firewall.service` 里的 PICO-SB-FWD / PICO-SB-IN 只放行公网，私网、Tailscale、云元数据（100.100.100.200）和本机都不通。规则要 root：`sudo bash scripts/pi-runner-host-setup.sh`（幂等；`--check` 看状态，`--rollback` 撤掉），pico#1324。Tailscale 的 ts-forward 排在 DOCKER-USER 前面，发往 tailscale0 的包会被它直接放行，所以同一份拒绝清单还要在 mangle PREROUTING 的 PICO-EGRESS 链里再挂一次，pico-ws 和 pico-sb 都挂；`--check` 里的 `egress fw` 应显示 2 跳。核法：盒子或沙箱连 tailnet 上任一台的 22 端口，必须超时。盒子共用 pico-ws.slice，CPU 配额 5 核（`PICO_WS_CPU_QUOTA` 默认 500%，业主 10-17）
- [ ] **共享 ECS 端口**：Pico UI（LibreChat）loopback 钉 **18088**（`docker-compose.host.yml` / Nginx upstream）；**8080 归 edu-core-bff**，禁止把 LibreChat `PORT` 打回 8080

## 部署后

- [ ] `/health` 返回 `ok=true` 且 `git_sha` 等于已合入 main 的 SHA
- [ ] 默认 `pico-dev` Bearer 被拒绝
- [ ] 未在 `PICO_ALLOWED_MODELS` 中的 model 返回 4xx
- [ ] 超过 RPM/并发上限返回 429
- [ ] 开放注册关闭；未显式开启时不会播种固定密码账号
- [ ] GitHub PR 回写 `## DEPLOYED`（SHA、健康检查、清单结果；不得含密钥）
- [ ] 从公网跑 `bash tests/acceptance/reliability-live.sh`，核首屏静态包边缘缓存命中、登录页和 tip 3 秒内返回（[准备与口径](./RELIABILITY-AUDIT.md#边缘缓存配置和发版验收)）
- [ ] **交付类变更**：公网登录 UI 结果区可按**文件名**下载打开（见 `docs/ACCEPT-HUMAN-DELIVERY-SURFACE.md`）；**禁止**仅 API 冒烟代替 UI 下载 PASS

任何一项无法满足：停止部署，并在 PR 评论写 `## BLOCKED` 和原因。
