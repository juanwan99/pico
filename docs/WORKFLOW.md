# Pico 执行工作流（ARCHIVED · 历史查阅）

```text
DOC: docs/WORKFLOW.md
STATUS: ARCHIVED · 旧工作流 v0.4（2026-08-22），仅供历史查阅，不作派工、合入、关单依据
SUPERSEDED_BY: AGENTS.md（协作流程只认唯一通用任务协作规范正本 TASK-POLICY.md）
VOID_NOTE: 绿 / 黄 / 红风险分档、「绿档 = CI + 自检」即合、四行卡或直接 PR、CANDIDATE 三行回执均作废；PR 一律独立审（`ap-review`）后经 `ap-land` 合入发版，再验收。
REPO: juanwan99/pico ONLY
```

## 仍成立的边界

| 项 | 约定 |
|------|------|
| 代码归属 | 本仓只写 `juanwan99/pico`；不把 edu 业务写进 pico 当第二套 SaaS；禁止直推 main |
| 不另造 | 调度器、mailbox、进度账本 |
| 本地预览 | 产品 UI 只绑 loopback `127.0.0.1:8080`；API 与 Mongo 不对外发布（`docker-compose.yml`） |
| 生产 | `https://pico.aivia.asia` · 发版目录 `/opt/pico`，只走 `prod-update` |
| 已部署 | 只认 `/api/pico/tip` 的 `git_sha` |

## 历史

旧文按改动路径分绿 / 黄 / 红三档决定要不要独立审，现已不分档。原文见 git 历史。
