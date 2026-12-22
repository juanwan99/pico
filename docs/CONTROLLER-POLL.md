# 总管轮询（Grok · ARCHIVED）

```
DOC: docs/CONTROLLER-POLL.md
STATUS: ARCHIVED · 旧协作约定，仅供考古，不作派工依据
SUPERSEDED_BY: AGENTS.md（协作流程只认唯一通用任务协作规范正本 TASK-POLICY.md）
VOID_NOTE: 总管「主动轮询 GitHub」、按「docs/EXECUTION-QUEUE.md」「docs/VALIDATION-QUEUE.md」派工及「默认 false」的旧上下文约定均作废；正文留作历史（只更新了 7×24 退役一句），不作现行协作规范。
ROLE: ① 总管
```

## 职责

总管 **主动轮询 GitHub**（不依赖业主每次喊「审查」）：

1. `main` tip / open PR / 最近 merge  
2. `docs/EXECUTION-QUEUE.md` · `docs/VALIDATION-QUEUE.md`  
3. 活跃 PR 评论：`## CLAIM` / `## CANDIDATE` / `## DEPLOYED` / `## TEST REPORT` / `## BLOCKED`  
4. 据结果：**审合红档、标 DONE、派下一条 EQ/VQ、回 BLOCKED**  

## 节奏

- **对话总管限制：** 聊天回合才醒。
- **7×24 已退役：** 原脚本与手动 workflow 已随 pico#1940 删除（见 [`docs/CONTROLLER-BOT.md`](./CONTROLLER-BOT.md)）；审查与合入只走 `AGENTS.md`（`ap-review` / `ap-land`）。
- 对话仍在时：业主一问或间隙即轮询推进  
- 目标：被唤醒后 **立即** poll → 合/派/收口  
- 真源仍是 GitHub，不靠聊天记忆  
- 业主可在验证/执行 heartbeat 旁加一句「@总管 请 poll」的提醒，但总管仍须有对话回合

## 本轮动作模板

```text
poll → 分类（可合 / 等验 / 阻塞 / 空闲）
  → 更新队列 status
  → 空闲则派 EQ/VQ 新条目
  → 红档写 ## REVIEW
```

## 派工与上下文（固化）

- 更新 EXECUTION/VALIDATION 队列时 **必须** 带 `context_reset: false|true`
- **默认 false**；无业主值守时 **禁止** 要求各窗清上下文，除非会话已串台且提供冷启动必读
- 漏写按 false 执行
