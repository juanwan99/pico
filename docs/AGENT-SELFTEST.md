# Agent 本地自测说明

```
DOC: docs/AGENT-SELFTEST.md
STATUS: REFERENCE · 只讲 scripts/agent-selftest.sh 怎么跑，不定协作流程
ORG: AGENTS.md（审查、发版、验收只认它指向的正本 TASK-POLICY.md）
```

`scripts/agent-selftest.sh` 是本地栈回归，**不碰生产**。`SELFTEST_OK` 只说明本地栈能跑，不能代替独立审（`ap-review`）、合入发版（`ap-land`）或目标环境验收（`ap-accept`）。

## 测什么

| 目标 | 覆盖 |
|------|------|
| Pico API（默认 `127.0.0.1:18765`，`PICO_API` 可改） | `/health` 与 readiness 摘要、短聊、`pico-agent` 回复 |
| 账本与隔离 | 产物入账、S7 变更新建与确认、membership 隔离、受控 Skill 快照 |
| 产品 UI（默认 `127.0.0.1:8080`，`PICO_UI` 可改） | 登录页、登录接口；装了 Playwright 时另截登录页，没装则跳过 |

脚本会真调模型（短聊、`pico-agent`、产物等项）：本地 `.env` 要配好密钥（见 `.env.example`，不进 Git），并产生真实用量。

生产检查不在本脚本内：用 `AGENTS.md` 登记的 `E2E-SMOKE` 与「每日整跑清单」。

## 命令

```bash
# 栈已启动时；UI 登录凭据只从当前进程环境传入
DEMO_EMAIL='<temporary-email>' DEMO_PASSWORD='<temporary-12+-char-password>' \
  bash scripts/agent-selftest.sh

# 不需要 UI 凭据时只跑 API 路径
PICO_SELFTEST_API_ONLY=1 bash scripts/agent-selftest.sh
# 期望 SELFTEST_OK
```

启动自测会先检查 `/health` readiness 摘要：`edu_mode`、限流 RPM、并发上限及
membership/IP 键作用域。摘要只暴露非敏感配置；自测仅报告校验结果，不回显配置或密钥。
