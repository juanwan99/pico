# 双机部署：写代码 ECS（跳板）+ Pico 生产机

> **STATUS: ARCHIVED（历史档案 · #9712 核销）** — 现行部署已收敛为单机 `/opt/pico` 的 `scripts/prod-update.sh`，见 `AGENTS.md`；下文仅供历史查考，章节号保留给历史脚本引用。

```
DOC: docs/DEPLOY-TWO-HOST.md
STATUS: ARCHIVED（原双机运维约定，已被单机发版替代）
DATE: 2026-07-30
UPDATED: 2026-08-01
```

## 0. 速度 · 通道前提（VELO V5）

`pico-prod` **不是**公网 DNS 名，**不是**会自动解析的主机名。  
它只是 **dev-ecs 上 `~/.ssh/config` 的 Host 别名**。未配置时：

```text
ssh: Could not resolve hostname pico-prod  →  部署 BLOCKED  →  合 main 对用户零价值
```

**一次性必须完成（业主/运维）：**

1. 在 **能 SSH 到生产机的机器**（文档称 dev-ecs）写入下面 `Host pico-prod`（`HostName` 用生产机 IP；文中以 `<prod-ip>` 占位）。  
2. `ssh -o BatchMode=yes pico-prod 'hostname; test -d /opt/pico && echo HAS_PICO'` 成功。  
3. 再允许任何「部署窗」任务；失败只写 `## BLOCKED`，禁止假 DEPLOYED。

**无跳板时的等价路径（不强制别名）：**

```bash
# 若你已在生产机本机 shell：
cd /opt/pico
PICO_DEPLOY_SHA=<40-char-main-tip> bash scripts/prod-update.sh
curl -sf http://127.0.0.1:18765/health
```

总管/执行窗 **不得**把「解析不了 pico-prod」写成产品代码问题。

## 1. 角色

| 主机 | 用途 | 标志 |
|------|------|------|
| **dev-ecs**（写代码 / Codex 常驻） | clone、改代码、测、开 PR | 有源码；通常无公网 Pico 的 8080/18765 |
| **pico-prod**（生产） | `/opt/pico`、docker、nginx、`pico.aivia.asia` | `curl 127.0.0.1:18765/health` 有 JSON |

代码只经 **GitHub main** 流向生产。dev-ecs **不**再起一套公网 Pico 冒充生产。

## 2. 拓扑（dev-ecs 当跳板）

```text
Codex @ dev-ecs  --git push/PR-->  GitHub main
Codex @ dev-ecs  --ssh pico-prod-->  /opt/pico pull + rebuild + DEPLOYED
```

业主选择：写代码 ECS 作 SSH 跳板，同一 Codex 兼顾开发与部署。

## 3. 一次性配置

### 3.1 生产机 pico-prod

- 路径：`/opt/pico` → 远程 `juanwan99/pico`
- 用户可 `git pull` + `docker compose`
- **属主：** `/opt/pico` 与 `.git`（含 `.git/objects`）必须属于**部署用户**（如 `ops:ops`）。若曾用 root 写过仓库，会出现 `git fetch` 权限失败（见 #175）；修复：`chown -R ops:ops /opt/pico`（用户名以现网为准），禁止长期 root 残留。
- 安全组：优先仅允许 **dev-ecs 内网 IP** 访问 22

**生产 fetch refspec 必须钉住 main：**

```bash
cd /opt/pico
git config --replace-all remote.origin.fetch \
  '+refs/heads/main:refs/remotes/origin/main'
test "$(git config --get-all remote.origin.fetch)" = \
  '+refs/heads/main:refs/remotes/origin/main'
```

禁止保留指向 preview 分支的 `remote.origin.fetch`。否则
`git fetch origin main` 可能只更新 `FETCH_HEAD`，而不更新部署脚本校验的
`origin/main`。配置后可用下列命令验证：

```bash
git fetch origin main
test "$(git rev-parse origin/main)" = "$(git rev-parse FETCH_HEAD)"
```

### 3.2 dev-ecs 上 `~/.ssh/config`

```sshconfig
Host pico-prod
  # 公网文档 IP（DEPLOY-PUBLIC）；变更时只改这一行，勿幻想 DNS 里有 pico-prod
  HostName <prod-ip>
  User REPLACE_DEPLOY_USER
  IdentityFile ~/.ssh/pico_prod_deploy
  IdentitiesOnly yes
  StrictHostKeyChecking accept-new
  ServerAliveInterval 30
  ServerAliveCountMax 3
```

（若需再跳：加 `ProxyJump other-host`。User/IdentityFile 必须换成真实部署账号与密钥。）

**禁止**在未配置 IdentityFile 时指望 `ssh pico-prod` 成功。

### 3.3 自检（在 dev-ecs）

一键只读核对生产 health：`bash scripts/remote-health.sh [SSH_HOST]`（默认 `pico-prod`）；成功仅打印 `ok` / `git_sha`，SSH、curl 或响应校验失败均非零退出。

```bash
ssh -o BatchMode=yes -o ConnectTimeout=8 pico-prod \
  'hostname; test -d /opt/pico && echo HAS_PICO; curl -sS --max-time 3 http://127.0.0.1:18765/health | head -c 240'
```

成功：`HAS_PICO` + health JSON。失败则停，禁止假 DEPLOYED。

### 3.4 密钥

- 独立部署密钥，只授权 pico-prod
- 权限 600；勿把 API key 放进 ssh 配置

## 4. 开发 + 部署环

1. Codex@dev-ecs：实现 → PR → CANDIDATE  
2. CI 绿 → 总管审查 → 总管合 main  
3. Codex@dev-ecs：ssh pico-prod 执行 pull/rebuild  
4. 公网冒烟 + PR 评论 `## DEPLOYED`  

## 5. 部署命令模板（dev-ecs 上）

```bash
PICO_DEPLOY_SHA="${PICO_DEPLOY_SHA:?set full 40-character main SHA}"

ssh -o BatchMode=yes pico-prod "set -euo pipefail
cd /opt/pico
if [ -x scripts/prod-update.sh ]; then
  PICO_DEPLOY_SHA=$PICO_DEPLOY_SHA bash scripts/prod-update.sh
else
  echo 'BLOCKED: exact-SHA deploy script missing' >&2
  exit 2
fi
curl -sS --max-time 5 http://127.0.0.1:18765/health
ss -lntp | grep -E '18765|8080|27017' || true
"
curl -sS -o /dev/null -w 'public_login=%{http_code}\n' https://pico.aivia.asia/login
```

评论：

```text
## DEPLOYED
- via: dev-ecs jump → pico-prod
- main SHA:
- health.git_sha:
- smoke:
```

## 6. 禁止

- 在 dev-ecs 创建 `/opt/pico` 当公网生产  
- 无 ssh 通写 DEPLOYED  
- 部署时改业务代码（生产只 pull）  
- PROXY=1；18765/27017/8080 绑公网  
- 与 edu 目录混用乱 cd  

## 7. 故障

| 现象 | 处理 |
|------|------|
| dev 无 /opt/pico、本机 8080 拒绝 | 正常；ssh pico-prod |
| ssh 超时 | 安全组/IP/密钥 |
| 认证后 session 挂 | ForceCommand / keys 里 command= |
| health 旧 SHA | 打错机或未 rebuild |

## 8. RACI

- 写入可同时 dev 编码 + jump 部署  
- 总管合 main 并核对 DEPLOYED  
- 交接只走 GitHub  
