# ADR · Durable Run（P-LONG-DURABLE · 包 B）

```
DOC: docs/ADR-DURABLE-RUN.md
STATUS: BINDING for #304
STAGE: P-LONG-DURABLE
BASE: 2424f66734ef1bdc6ab2e17c3cc6b00228b8108b
```

## Context

Package A made multi-step delivery finish within ~15 minutes (900s cap) without
the 120s suicide timeout. Runs were still **tied to the browser SSE lifetime**:
closing the tab cancelled the in-process agent (`stream disconnected`).

Package B goal: approach mainstream “leave and come back” long-task feel —
**not** “raise `MAX_SECONDS` to 8h and call it durable.”

## Decision

### 1. Lifecycle (ledger is source of truth)

```text
queued → preparing → running → succeeded | failed | cancelled
```

- **Server ledger (SQLite Task/Run/Event/Artifact)** is authoritative.
- Browser connection is a **subscriber**, not the owner of the job.
- Explicit user **Stop** sets `cancel_requested` and remains sticky.

### 2. Page close / SSE disconnect (DEFAULT)

| Event | Default behavior |
|-------|------------------|
| Client closes tab / aborts SSE | **Job continues** on the API process |
| Explicit cancel API | Job cancels (sticky) |
| API process restart / deploy | API 内 owner 会中断；符合条件的工作区 run 在启动后以同 run、同 Pi 会话续跑（默认最多 2 次；`services/api/app/settings.py:86`），不是所有孤儿都判失败。其余孤儿按停止请求记 cancelled 或 failed（`services/api/app/run_resume.py:120`、`services/api/app/run_resume.py:153`；`services/api/app/run_service.py:410`） |

Config: `PICO_RUN_DETACH_ON_DISCONNECT=1` (default true).  
When false (legacy/debug): disconnect cancels (pre-B behavior).

### 3. Caps (tiered; durable is a tier, not “only longer timeout”)

| Tier | Use | Default wall |
|------|-----|--------------|
| short | direct model chat | **1800s（30 分钟）** |
| delivery | agent multi-step | **14400s（4 小时）** |
| durable | long job + agent when detach on | **21600s（6 小时）** |

现状为代码默认预算，运行配置可覆盖，不代表已核生产配置（`services/api/app/settings.py:69`、`services/api/app/settings.py:74`、`services/api/app/settings.py:78`；`services/orchestrator/pico_orchestrator/run_caps.py:18`、`services/orchestrator/pico_orchestrator/run_caps.py:24`、`services/orchestrator/pico_orchestrator/run_caps.py:30`）。Agent 路径仍有墙钟截止；`max_seconds=0` 才不设 Pico 墙钟截止（`services/orchestrator/pico_orchestrator/run_caps.py:37`）。**目标 · 未做到：** TRUTH-FREEZE P0e / LAW §3b E 要求撤墙钟熔断，只留成本/用量帽；本表不是方向变更。

Raising only `MAX_SECONDS` without detach/checkpoint is **out of scope / reject**.

### 4. Events & reconnect

- All progress is appended as `events` (seq ordered).
- Clients poll `GET /v1/runs/{id}` + `/events` or resubscribe `GET /v1/runs/{id}/stream`.
- Detach emits `run.client_detached` (job still `running`).
- Heartbeats: `run.heartbeat` (package A) continue under durable.

### 5. Checkpoint granularity

| Kind | What is stored |
|------|----------------|
| Agent tools | Each `tool.result` also emits `run.checkpoint` with tool name + short summary |
| Durable job | Stage index + wall elapsed + optional Artifact blob per stage |
| Resume | Terminal failed/cancelled → `POST /v1/runs/{id}/retry` (package A) **or** durable-job continue from last stage |

重启自动续跑的现状：必须有持久工作区会话的恢复记录、执行环境仍启用、没有停止请求、仍在 durable 总墙钟内且重启续跑次数未用完（默认最多 2 次，`services/api/app/settings.py:86`）；恢复沿用同 run 和 Pi 会话，不重置总预算（`services/api/app/run_resume.py:120`、`services/api/app/run_resume.py:153`、`services/api/app/run_resume.py:197`；`services/orchestrator/pico_orchestrator/true_pi/runner.py:332`）。这与上表终态后的手动 retry 是两件事。

### 6. Deploy / drain

- **Page close**: safe (detach).
- **Deploy/restart 现状**：部署脚本先等在飞任务排空（默认 900s），超时仍继续切换；API 停机再等 45s，未完成的 owner 会被取消。启动时仅符合 §5 条件的工作区 run 自动续跑，其他孤儿收成 cancelled / failed，发版仍可能打断任务（`scripts/prod-update.impl.sh:251`、`scripts/prod-update.impl.sh:257`；`services/api/app/main.py:194`；`services/api/app/run_service.py:77`、`services/api/app/run_service.py:410`；`services/api/app/run_resume.py:153`）。
- **目标 · 未做到**：LAW §3b C / TRUTH-FREEZE P0e 的「部署不杀在飞任务；中断用 Pi `--session` 续跑」仍未全部做到。已有条件式续跑不等于部署连续性保证；实测与修复跟踪见 juanwan99/edu-core#8062 / juanwan99/edu-core#8074。
- No multi-region HA / 8h SLA in this package.

## Consequences

- Teachers can close the tab during a long pico-agent or durable job and reopen to see progress/result.
- ≥30 minute wall-clock gold path is implemented as a **durable job** (checkpointed stages) plus detach proof on agent path; not a fake clock skip.
- Package A HTML courseware regression remains green under delivery caps.

## Out of scope (later)

- True multi-worker durable queue, 8h SLA, perfect HA drain.
- Changing default model / restoring agent loop.
