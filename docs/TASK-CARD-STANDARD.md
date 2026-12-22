# 任务卡格式（ARCHIVED · 历史查阅）

```text
DOC: docs/TASK-CARD-STANDARD.md
STATUS: ARCHIVED · 旧卡面 v2.2（2026-08-24）约定，仅供历史查阅，不作开卡、派工、关单依据
SUPERSEDED_BY: AGENTS.md（协作流程只认唯一通用任务协作规范正本 TASK-POLICY.md；卡面要素见正本 §1，审查与收口见 §2）
VOID_NOTE: 四行短卡与「FROZEN 卡面」、开窗戳 / `stamp-ok`、派发条、「本窗合一」包办开改合部关、`CLAIM` 自签回执、「本窗对账后关」、无 `stamp-ok` 拒领均作废。
```

**现在开卡**：按正本 §1 写模块与入口路径、目标、范围、验收（含反例）、授权、E2E；可用 `.github/ISSUE_TEMPLATE/` 的执行卡。
审查走 `ap-review`，合入发版走 `ap-land`，验收走 `ap-accept`（快道例外见正本 §2），过了才关单。

## 仍成立的事实

- 发版目录只有 `/opt/pico`，只走 `prod-update`；`/home/ops/pico` 不是发版目录。
- 生产版本只认 40 位 SHA：`curl -fsS https://pico.aivia.asia/api/pico/tip`。合了就部，docs 也部。
- 禁止读正文猜任务、`force_agent` 自动挂交付、把「必须交文件」焊进 user prompt（DIRECTION-NOW §0-star）。

## 历史

2026-08 起用「结果 / 不准 / 过门 / 部署」四行卡替代更早的 315 长表，两者都不再使用。原文见 git 历史。
