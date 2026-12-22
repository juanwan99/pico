# 总管 Bot（ARCHIVED · 已退役）

```
DOC: docs/CONTROLLER-BOT.md
STATUS: ARCHIVED · 已退役，仅供考古
SUPERSEDED_BY: AGENTS.md（协作流程只认它指向的正本 TASK-POLICY.md；审查走 ap-review，合入与收口走 ap-land）
VOID_NOTE: 原脚本 scripts/controller_bot.py 与手动 workflow .github/workflows/controller-bot.yml 已于 pico#1940 删除；「CI 绿 + 黄/FAST 可自动合 main」「手动 Run workflow 代合」一律作废。
```

**禁止任何绕过独立审的自动合入路径**，包括恢复本脚本、另写定时或手动触发的代合 workflow。

## 历史

它曾定时扫 open PR，对 CI 绿的黄档 / 文档 PR 自动合 `main`，并在 PR 和日志 Issue（#475）写评论。
2026-09-05 因空转写 #475、黄档默代合停掉定时，只留手动触发；pico#1940 连脚本带 workflow 一起删除。原文与用法见 git 历史。
