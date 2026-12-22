# 测试任务 · T-CLAIM-WB-DEGREE-WEB

> **STATUS: ARCHIVED（历史档案 · #9712 核销）** — 旧核阶段验收记录，保留供历史查考；现行默认运行核说明见 `docs/TRUTH-FREEZE.md`，不再要求 `health=pi-agent`。

```
TYPE: TEST
PAIR: T-CLAIM-WB-DEGREE-WEB
EXEC: SOLO 取证
MODE: 开放域当场题 · 禁 aivia 固定卷冒充
```

## 前置

- [ ] health.git_sha = 声明 tip
- [ ] default_runtime=pi-agent · scope=all
- [ ] 已登录公网工作台

## 用例（六条 + 方案）

| ID | 条 | 步骤 | PASS |
|----|-----|------|------|
| C-T1 | tip | health 对齐 tip · kimi off · loop unavailable | 对齐 |
| C-T2 | #1 | 开放域自然语言派活（当场拟题） | 接得住 |
| C-T3 | #2 | ≥3 Skill/能力入口可见；点选 1 个有绑定 | 可见可选 |
| C-T4 | #3 | multi-step · runtime=pi-agent · step/tool 事件 | 真工具环 |
| C-T5 | #4 | 交件题真文件可下；短答无假文件 | 真产物 |
| C-T6 | #5 | 同会话改一版；历史/run 可回 | 可改可回 |
| C-T7 | #6 | 时间线/结果区；终态诚实；cancel 可用 | 完成态 |
| C-T8 | 方案 | DeepSeek resolve 或模型字段；Pi 默认 | 方案钉 |
| C-T9 | 诚实 | 不宣称 workDir/像素/真 MCP 协议/向量 KB 完备 | 限制写明 |
| C-T10 | 安全 | 18765/27017 不公网裸露 | 关 |

## 报告

```text
## TEST REPORT
PAIR: T-CLAIM-WB-DEGREE-WEB
MODE: SOLO
SHA:
日期:

| ID | 结果 | 证据（run_id/路径） |
|----|------|---------------------|
| C-T1 | | |
| C-T2 | | 题干摘要： |
| C-T3 | | skills: |
| C-T4 | | |
| C-T5 | | 文件： |
| C-T6 | | |
| C-T7 | | |
| C-T8 | | |
| C-T9 | | |
| C-T10 | | |

六条: 1__ 2__ 3__ 4__ 5__ 6__
verdict: PASS / FAIL（取证过程）
CLAIM-WB-DEGREE-WEB: PENDING
（YES 仅业主 ## OWNER DECISION）
```
