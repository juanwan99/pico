# TIP 探针 · 交付卡可观测 tip

```text
STATUS: BINDING 运维约定
CLAIM-WB: NO
PARENT: T-CAP-DELIVERY-FOUNDATION · G4
```

## 约定路径（完整 40 位 git_sha）

| 通道 | 命令 / URL | 说明 |
|------|------------|------|
| **公网 tip（推荐）** | `curl -sS https://pico.aivia.asia/api/pico/tip` | 仅 `{ok, git_sha, revision, service}`（`revision` = `git_sha`，与 edu `/api/health` 同名；LibreChat `routes/pico.js` 转出），**无需登录** |
| **内网 SSH（权威）** | `bash scripts/remote-health.sh [pico-prod]` | 生产 loopback `127.0.0.1:18765/health` |
| 登录后健康 | `GET /api/pico/health`（需 JWT） | 含 runtime/canary 摘要；勿当公网匿名口 |
| SPA `/health` | 返回纯文本 `OK` | **不是** tip；勿当 git_sha 源 |

## 回执模板（复制到执行卡）

```text
main tip: <40-char SHA from git rev-parse origin/main>
SOURCE_SHA: <deploy SHA>
live tip (public /api/pico/tip): <git_sha>
live tip (remote-health.sh): <git_sha>
三行是否对齐: 是|否
```

## 一票否决

- 仅 SPA `/health` 的 `OK` 写成 tip 对齐  
- 假 tip / 短 SHA / `unknown`  
- 把 canary membership 列表贴进 Issue  

## 只读版本证明（#1864 步 1 铺设 · 步 2 接口约定）

- **挂载与读侧契约（步 1 已落）**：
  - 生产 `pico-api` 只读挂载 `${PICO_RELEASE_PROOF_DIR_HOST:-./data/pico-release}:/run/pico-release:ro` 并设置 `PICO_RELEASE_PROOF_PATH=/run/pico-release/proof.json`（挂目录而非单文件，确保宿主机原子 `mv` 替换在容器内立即可见）。
  - 证明文件为 JSON 对象：`{"base_sha": "<40位小写hex>", "release_sha": "<40位小写hex>"}`（上限 4096 字节）。
  - 仅当当前镜像 `PICO_GIT_SHA` 为完整 40 位小写十六进制、证明文件合法且 `base_sha == PICO_GIT_SHA`、`release_sha` 为完整 40 位小写十六进制时，`/health`、`/v1/meta/tip`、`/v1/meta/version` 统一返回 `release_sha`（`git_sha` 与 `revision` 同口径）。
  - 证明缺失、损坏、超限、格式错或 `base_sha` 不匹配当前运行镜像时，一律 fail-closed 回退到实际 `PICO_GIT_SHA`。
  - 步 1 不激活纯文档免锁免重启路径，不写 `proof.json`，不改发版锁与重启边界。
- **步 2 写侧与防并发倒退约定（步 2 实施时落实）**：
  - **正常完整发版与显式回退**：在健康检查门之前，先删除旧 `proof.json`（或原子写入 `{"base_sha": "<TARGET>", "release_sha": "<TARGET>"}`），防止先从 `C` 走文档快道到 `D`（留下 `{C, D}`）、随后显式回退或完整重发到 `C` 时仍命中旧证明导致 `/health` 与 `/api/pico/tip` 误报 `D`。
  - **纯文档快道校验同一运行代码**：核实当前运行容器镜像 `base_sha` 与当前生效 `live_sha` 均已知且为 40 位 hex，取 `base_sha..target_sha` 完整范围差异（覆盖前序未发代码改动），要求每条变更（含改名源/目标）均命中严格白名单；显式 `PICO_DEPLOY_SHA` 回退、混合提交或未知运行版本一律回落完整发版。
  - **原子写入与防并发倒退**：快道写证明持独立证明短锁（不抢代码发版锁与验收锁），锁内再次校验 `target_sha` 相对已落盘 `release_sha` 为单调推进（`git merge-base --is-ancestor`，禁止并发后到旧 SHA 覆盖新 SHA），随后在同目录写临时文件 `fsync + mv` 原子替换 `proof.json`（权限 `0644`），并执行原有 `e2e-smoke.sh --prod` 核对现网生效 SHA 与 `target_sha` 一致。
