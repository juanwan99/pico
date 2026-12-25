> **真源 = GitHub Issue/PR/SHA/CI + 公网 tip。[`STATE-NOW.md`](./STATE-NOW.md) 三行与 [#634](https://github.com/juanwan99/pico/issues/634) 是索引。本页其余 = 目录。禁止新交接长文。**

**项目最高法律（禁止自搞一套 / 禁止重体系 / 只允许薄适配）：** [LAW-NO-SELF-BUILD-THIN-ADAPTER.md](./LAW-NO-SELF-BUILD-THIN-ADAPTER.md) §0-supreme

# Pico documentation index

```
STATUS: BINDING navigation · 现况不在本页
TRUTH: GitHub (Issue/PR/SHA/CI/DEPLOY) + 公网 tip outrank all prose
NOW: GitHub 执行卡（最多 1）· docs/STATE-NOW.md 是索引
FREEZE: docs/TRUTH-FREEZE.md v3.1
```

## 现行层（2026-09-08 · 开窗只认这些句）

冲突时：**LAW ≥ 北极星（总：[WHAT-IS-PICO](./WHAT-IS-PICO.md) §1.1；引擎与工作台：DIRECTION-NOW §0-star v1.6）≥ TRUTH-FREEZE v3.1 ≥ 本页此表 ≥ 其它 md。** GitHub + tip 压过一切散文。

| 句 | 现行 | 作废（禁止再当现网） |
|----|------|----------------------|
| 产品 | 一个 AI，三个位置（侧边栏 / Pico 工作台 / 学校智慧大脑）；引擎是通用 LLM，办公与编程等复杂任务并列（TRUTH-FREEZE P0e · 业主 2026-09-30） | 代码 IDE；生产机宿主 shell；自制 jail；教务 SaaS；场景考卷 |
| 编排 | 默认真 Pi（`health.default_runtime=pi-true`） | hosted `pi_runtime` 是默认；Kimi Agent 是唯一核 |
| 模型 | 聊天和非阅卷看图通过 New API 使用 DeepSeek，只有阅卷认手写用 Gemini。对外只叫 Pico | 另建厂牌直连通道 |
| 计量 | New API 管渠道/密钥/统计；Pico 记 `usage_events`→ 实际 token；edu 钱包只认 export | Pico 做钱；edu 另接模型第二账 |
| 办公天花板 | 隔离工作区（成熟办公库 + 上游 Pi 内建工具）；成熟文档 skill 可常驻 | spec / 办公文档生成器是真源或上限；pico-api 内 AST/import jail 当隔离 |
| 办公写路 | 只 `sandbox_office_lib`；办公文档生成器 `generate_docx/pptx/xlsx_document` / inspect / edit 已从网关拆除（#952）；生成网页 / 结构图常驻 | 把库存 spec 当天花板；再挂办公文档生成器别名 |
| Pico 自己 | 账本、授权、门闩、人包、门脸 | 第二套 Agent OS / 办公 OS / PDF 核 / 发布通道 / 计费 OS |
| 工作法 | 协作入口只认 [AGENTS.md](../AGENTS.md) · 本窗合一 · 代码只写本仓（归属边界；已与学校系统双向对接）· live = origin/main | 主管/执行者编制 · docs-only 不部 |

`CORRECTED-GOALS.md`、`DAY-TASK-*`、`docs/archive/**`、`docs/evidence/**`、过期 HANDOFF = 考古。CLAIMS 的 7 工具表是 2026-08-26 装订形状，不是现网 CORE。

## Do not

- Create extra **handoff / wave / status diary** Markdown. 现况入口 = [`STATE-NOW.md`](./STATE-NOW.md) + [#634 冻结令](https://github.com/juanwan99/pico/issues/634)。#573 已关。
- Treat anything under `docs/archive/` or `docs/evidence/` as current.
- Treat **#121 harness / multi-runtime** drafts as accepted architecture.
- Treat `DAY-TASK-*` / #310 / #627 / #628 / **#646** as current dispatch.
- Grow [`MEMORY-RESET.md`](./MEMORY-RESET.md) past archaeology; 经验只认 [`EXPERIENCE.md`](./EXPERIENCE.md)。
- Treat **`juanwan99/oneflow`** as BINDING（已 Archive）.
- Invent parallel `TRUTH.md` / `STEWARD.md` / 第二工具表文件名（逻辑认 edu，物理不复制）。

## Active documents (read in order when unsure)

| Priority | Path | Role |
|----------|------|------|
| **NOW** | **[STATE-NOW.md](./STATE-NOW.md)** | **开窗索引三行**（对不上以 GitHub + tip 为准） |
| **NOW** | **[#634](https://github.com/juanwan99/pico/issues/634)** | **冻结令** · 可钉现况三行评论 |
| 0 | **[DIRECTION-NOW.md](./DIRECTION-NOW.md)** | 引擎与工作台北极星 §0-star v1.6 · 长任务第一 · 办公与编程并列 · 能力并列 · 隔离工作区交上游 Pi |
| 0 | **[TRUTH-FREEZE.md](./TRUTH-FREEZE.md)** | 目标冻结 v3.1（真 Pi · 放开 A–F · New API 脑 · 知识库挂载 · 扫描件 OCR 兜底进库 · 隔离工作区） |
| 0 | **[WHAT-IS-PICO.md](./WHAT-IS-PICO.md)** | **总北极星 §1.1：一个 AI，三个位置** · 产品定义（§4 实现以 tip 为准） |
| 0 | **[LAW-NO-SELF-BUILD-THIN-ADAPTER.md](./LAW-NO-SELF-BUILD-THIN-ADAPTER.md)** | 禁止自研 |
| 0 | **[ADR-CAPABILITY-LOADING.md](./ADR-CAPABILITY-LOADING.md)** | 能力加载纪律（少常驻 · Skill 渐进披露 · 禁自研选工具核）· 不当在飞 |
| 0 | **[EXPERIENCE.md](./EXPERIENCE.md)** | 经验唯一 · 按域 · 派发点名 ≤3 · 不是产品规格 |
| — | [ACCEPTANCE-DAILY.md](./ACCEPTANCE-DAILY.md) | 每日整跑登记、手动验收命令与离线反例 |
| — | [GATES-AND-RELEASE.md](./GATES-AND-RELEASE.md) | 提审与合入、发版退出码、纯文档 PR 与制卡解析回归 |
| — | [TOOLING-CATALOG.md](./TOOLING-CATALOG.md) | 已归档旧工具表，仅供查阅 · 在用脚本以 `scripts/` 现物和 AGENTS.md 登记为准 |
| — | **[ADR-OFFICE-DOC-PIPELINE.md](./ADR-OFFICE-DOC-PIPELINE.md)** | 办公文档选型 · **spec 不是天花板**（v1.4 压过 8-26「spec 是真源」）· 不当在飞 |
| — | [MEMORY-RESET.md](./MEMORY-RESET.md) | 考古错误记忆 · 不当经验真源 |
| — | [TASK-CARD-STANDARD.md](./TASK-CARD-STANDARD.md) | 卡面冻结 · 禁改形状 |
| — | [templates/dispatch-slip.md](./templates/dispatch-slip.md) | 派发条 |
| — | [ONEFLOW.md](./ONEFLOW.md) | 旧仓内适配，仅供查阅 · 协作流程以 AGENTS.md 指向的正本为准 |
| — | GitHub PR/Issue/Actions | Task state & evidence |
| — | [AGENTS.md](../AGENTS.md) | **统一协作入口**（流程正本由它指向）· 本仓写法 |

下表旧文件全部 **索引/考古**，不当派工。TRUTH-FREEZE / WHAT-IS-PICO / FAST-PATH / VISUAL-GATE 仍可查，冲突时 **GitHub + 公网 tip 赢**。

## Historical (do not dispatch from)

| Path | Note |
|------|------|
| [PLAN-OFFICE-COMPUTER-V2.md](./PLAN-OFFICE-COMPUTER-V2.md) | ARCHIVED · 办公计算机 v2 历史阶段方案，只作学习账 |
| [PLAN-WORKENV-UPSTREAM.md](./PLAN-WORKENV-UPSTREAM.md) | ARCHIVED · 前一阶段方案，只作学习账；旧禁令与定位已作废（#1090 及后续纠偏） |
| [SPRINT-3DAY-PUSH.md](./SPRINT-3DAY-PUSH.md) | COMPLETED |
| [DAY-TASK-P0-PI-CUTOVER.md](./DAY-TASK-P0-PI-CUTOVER.md) | **不当现况** |
| [EXECUTION-QUEUE.md](./EXECUTION-QUEUE.md) | SUPERSEDED |
| [CORRECTED-GOALS.md](./CORRECTED-GOALS.md) | 考古快照 · 文中 Kimi 优先句已废 · **勿当当前目标** |
| [archive/](./archive/) | Retired |

## Hygiene rule

禁止新交接长文。禁止把本索引当现况。三行跟本卡 PR 顺手刷，禁止只改 STATE-NOW 的独立 PR。

## Owner entry (2026-08-26)

**现况:** [STATE-NOW.md](./STATE-NOW.md)  
**冻结令:** [#634](https://github.com/juanwan99/pico/issues/634)  
**在飞:** [#1091](https://github.com/juanwan99/pico/issues/1091)（线索 [#1090](https://github.com/juanwan99/pico/issues/1090)）  
**经验 / 工具:** [EXPERIENCE.md](./EXPERIENCE.md) · `scripts/` 现物和 [AGENTS.md](../AGENTS.md) 登记  
**北极星:** [WHAT-IS-PICO.md](./WHAT-IS-PICO.md) §1.1（总）· [DIRECTION-NOW.md](./DIRECTION-NOW.md) §0-star v1.6（引擎与工作台）  
**冻结:** [TRUTH-FREEZE.md](./TRUTH-FREEZE.md) v3.1  
**不当下一张:** #627 / #628 / #646 / 任何 DAY-TASK · 无业主点头不开办公减法卡
