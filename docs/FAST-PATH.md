# 快路径（技术命令参考）

```
DOC: docs/FAST-PATH.md
STATUS: REFERENCE · 只留部署与点聊的技术命令，不定协作流程
ORG: AGENTS.md（协作流程只认它指向的正本 TASK-POLICY.md；派工、审查、合入、验收、关单按正本走）
VOID_NOTE: 旧单窗阶段包、窗 1/2/3/4 分工、绿/黄/红分档合入均作废
UPDATED: 2026-08-06
OWNER_ORDER: 在必要安全下砍掉一切阻碍
```

## 一句话

**改 → CI 绿 + 独立审 → 合 → 装 tip → 点聊/停 → 三行回执。**

---

---

## KEEP · 必要安全（不可砍）

| 门禁 | 为什么留 |
|------|----------|
| 密钥 / JWT / `.env` 不进 GitHub、不进 Issue | 泄露即事故 |
| 生产 `PICO_KIMI_AGENT_RUNTIME` 默认 **OFF**；canary 名单默认 **空** | 防全量误切 Agent |
| **未业主书面授权** 不得生产开 flag / 默认切 KA-3 / 清 zombie DB | 授权边界 |
| 工具 **AllowlistGateway**；危险 host 工具关断证明 | 学校场景底线 |
| `prod-update` **exact SHA** + health.git_sha 对齐 | 防假部署 |
| CI 绿再合 main（lint/test） | 防直接推坏 main |
| GitHub 只 squash；合完自动删头枝 | 防整枝合、防死枝当在飞。仓库设置，不另做清理器 |
| PR/commit 不写 Closes / Fixes / close #n | GitHub 会关 Issue；「Do not close #n」也会关。过门后手关 |
| 对用户路径：login / 真聊 / 停 至少各一次（改动碰运行时/UI 时） | 防「合了但不能用」 |
| 禁 edu-cloud 写仓；禁 PROXY=1 进应用；禁 Plan B 换核 | 真源红线 |
| 禁宣称「WB 程度 / CLAIM-WB-DEGREE-WEB」除非六条+GitHub 证据 | 防假完成 |
| 禁宣称默认核仍是 Kimi（产品叙事） | 默认 = 真 Pi + New API（`docs/TRUTH-FREEZE.md`） |

除此以外的旧仪式默认视为 **可砍税**；正本规定的审查、验收、关单不在可砍之列。

---

## CUT · 已砍 / 禁止再搞（阻碍速度）

| 砍掉 | 说明 |
|------|------|
| 自动 E1 队列当派工权威 | SUPERSEDED |
| 同一功能默认拆：调查卡+写入卡+部署卡+烟测卡+视觉卡+文档卡 | **禁止**；最多「写一 PR + 装一次 + 点一次」 |
| KA 再拆 3A/3B/3C… 每缺口一张 Issue 等一轮 | **禁止**；同主题 **一个 PR 打尽** |
| 无登录态的窗1 硬跑 chat/stop | 必 BLOCKED，纯浪费 |
| 为清理而写的第三套 CONTROLLER OS / RACI / 状态机 | 禁止 |
| 文档轮转代替用户价值 | 禁止用长文冒充进度 |
| 未授权生产开 flag「为了快」 | **不是快，是炸** |

**PR 本身不砍。** 慢的是「碎 PR + 等人贴卡」，不是「有一个 PR」。

---

## 命令（部署）

```bash
# /opt/pico 与 .git 属部署用户（非 root）
git fetch origin main
TIP=$(git rev-parse origin/main)
PICO_DEPLOY_SHA=$TIP bash scripts/prod-update.sh
# 跳板：bash scripts/remote-health.sh
```

## 回执（最少）

```text
SHA: <health.git_sha>
chat: OK/FAIL
stop: OK/FAIL
```

有 Issue 就贴评论；**不要**为回执再开新流程 Issue。

---

## 权威顺序

业主授权 > TRUTH-FREEZE 目标/禁项 > AGENTS.md 指向的协作正本 > 本页技术命令 > 聊天

---

## 遗产：Kimi canary（历史 · 非现行回滚路径）

现行默认真 Pi 与事故回滚见 [OPS-TRUE-PI-ROLLBACK.md](./OPS-TRUE-PI-ROLLBACK.md)。

```text
1) 窗1：prod-update tip（flag 仍可先 OFF 装码）
2) 窗1：仅当已授权 → RUNTIME=1 + CANARY_MEMBERSHIP_IDS=单会员
3) recreate pico-api；health 核 SHA + runtime_enabled + canary_configured
4) 窗4：一次验完真 provider / runtime / 账本 / deny / cap / cancel
5) 失败：RUNTIME=0、名单空、recreate，基线 chat/stop
6) 通过后再议扩名单或 #170 默认切流；此前不宣称接入完成
```

**五条底线：** 单会员白名单 · 危险工具关 · 只经 AllowlistGateway · 限额/取消/审计 · exact SHA 可回滚。


