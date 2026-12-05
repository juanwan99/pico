# 已知借债清单（快模式 · 不堵本周北星）

```
DOC: docs/DEBT-BACKLOG.md
STATUS: ARCHIVED · 历史借债快照，不作现行待办清单
SUPERSEDED_BY: docs/TRUTH-FREEZE.md O1–O4 · docs/WHAT-IS-PICO.md §1.1 / §4
VOID_NOTE: D8「目标/唯一路径=开源 Kimi Agent 真接入」「现状自研环」「禁预埋其它运行时」作废；编排默认唯一为上游真 Pi，hosted loop / Kimi Agent 只回滚。其他债项仅代表写作时快照，未重新核实。
```

| ID | 债 | 来源 | 目标窗口 |
|----|-----|------|----------|
| D1 | SQLite 单机；无正式迁移框架 | 体检 P1 | 后置 |
| D2 | 自动化无 claim/lease/持久队列 | 体检 P1 | 后置 |
| D3 | Change handoff 无 outbox | 体检 P1 | 后置 |
| D4 | 事件 seq 无唯一约束 | 体检 P1 | 后置 |
| D5 | 限流仅单机 IP 内存 | P0 有意简化 | 多实例前必换 |
| D6 | usage 为估计值 | P0 | 后置接上游 |
| D7 | LibreChat CI 非完整 npm | 体检 P1 | 后置 |
| D8 | **编排名实分裂**：目标/唯一路径=开源 Kimi Agent 真接入；现状自研环；cli/sdk 多作 pin | 正本清源 2026-08-01 | **路线 P0 · 禁扩自研环 · 禁预埋其它运行时；走不通再议** |
| D9 | 像素 / WorkBuddy 全面对标 | 产品后置 | 后置 |
| D10 | M5 edu 真联调 | 需授权 | 授权后 |
| D11 | 未知 skill 工具已 deny-all，但回复 artifact extractor 仍可产生写入 | #70 生产 TEST REPORT @ `77e3181…` | **N3 回归修复** |

新增借债：PR 写 `DEBT: Dn 简述` 并追加本表一行。
