# PLAN · T-TRUE-PI-WB-LONGHAUL · 真核默认 · WB 复杂长任务通宵压测

```text
STATUS: ARCHIVED · 历史真核长任务压测方案，不作现行派工依据
SUPERSEDED_BY: docs/WHAT-IS-PICO.md & docs/DIRECTION-NOW.md（北极星唯一正本：edu-core `docs/PICO.md`）
VOID_NOTE: 「S0」「S5」串行总序及「队列 A–H」旧压测收口约定作废；正文原样留作历史。
PARENT: #438 · 正文为准
执行: DS（主）· 通宵自驱 · 测→修→再测
规划真源: 本文件 + Issue #438 正文
验收尺子: ACCEPT-WB-STYLE-W1-W5 · ACCEPT-HUMAN-DELIVERY-SURFACE · 六条
公网: https://pico.aivia.asia
要求 runtime: pi-true · binary 在 · 非 HOSTED_LOOP
CLAIM-WB: NO · 禁止自签 · 禁止产品 100%
```

## 0. 锁定句

```text
目标: 真核默认下 WorkBuddy 教程级复杂任务压到 EXCELLENT 或诚实 BLOCKED
方案: 公网派活 · 三层证据 · 见红白名单修 · 同题复测 · 队列不空不停
不做: 关闸门闩刷绿 · 题词 if · bash · 第二核 · 自签 CLAIM-WB · 装 CLAIM 继承 hosted 绿
```

## 1. 串行总序

1. **S0** CLAIM · tip/health/runtime 钉死（A0–A2）
2. **S1** B 假绿 P0
3. **S2** C-W1…C-W5 主链（含 ×2 加码与修复环）— **最重**
4. **S3** D 人交付 · E 徽章/完成态
5. **S4** F 长压 · G 开放域加码
6. **S5** H 回归 · MATRIX · 回执

每题：**新表述** · L1 帧 + L2 账本 · EXCELLENT 勾选表。

## 2. 环境（A0 已实查 · 开工重查）

```text
公网 tip: add0ad8625b961eed56a040d992b6b1a836ec255 (= origin/main)
default_runtime: pi-true
true_pi_binary_available: true (@mariozechner/pi-coding-agent@0.73.1)
true_pi_default_enabled: true
true_pi_hosted_loop_forced: false · phase: p2-default
HOSTED_LOOP: 关
```

> 每测前 `scripts/tip-pin.sh` 复查；回执 E0 附 40 位。

## 3. 强制队列（重 · 压多）

> 优先级：P0 环境 → P0 假绿 → W 主链 → 人交付 → 加码 → 长压 → 清场。
> **每一主项至少 1 次开放域新表述**；标注 ×2 的必须两条不同题面。

### Block A · 环境钉死（先做 · 不过禁止开 W）

| ID | 任务 | 过线 |
|----|------|------|
| A0 | tip 实查 · default_runtime=pi-true · binary=true · HOSTED_LOOP 关 | 全满足 |
| A1 | **D1 最小**：确认/固化部署不丢 pi（脚本或文档+一次验证） | 模拟或实更后 pi 仍在 |
| A2 | 健康字段与开关一致 | 无 DEFAULT 开且 binary false |

### Block B · 假绿与门闩（P0）

| ID | 任务 | 过线 |
|----|------|------|
| B1 | 裸「多文件交付」类 ×2 题面 | 有件成功 / 无件 failed · 不得 0 文件 ok |
| B2 | 明示 min 与结构抬 min 冲突题 | 账本 min 与 art 诚实 |
| B3 | 禁落盘/空口诱导 | 优先交付或诚实失败 · 记现象 |

### Block C · WB W1–W5 主链（重 · EXCELLENT 尺）

| ID | 题 | 最低次数 | EXCELLENT 锚 |
|----|-----|----------|--------------|
| C-W1a | 习惯打卡 Web 等价 + 差异说明 | 1 | W1.1–W1.6 |
| C-W1b | **另一**小工具（番茄/喝水/待办）同结构 | 1 | 同左（加码） |
| C-W1-fix | 模拟报错同会话修 | 各题 1 | W1.4+五项自测 |
| C-W2a | 模拟榜小说流水线全文交付 | 1 | W2.1–W2.5 |
| C-W2-续 | 「继续写第四章」 | 1 | W2.6 |
| C-W2b | **另一**题材流水线（换榜/换类型） | 1 | 加码 |
| C-W3a | Skill 规格 + 触发实测产物 | 1 | W3.1–W3.4 |
| C-W3b | **另一** Skill 主题 | 1 | 加码 |
| C-W4a | 歌词/脚本+时间轴+发布资产+未渲染诚实 | 1 | W4.1–W4.4 |
| C-W4b | **另一**主题作品包 | 1 | 加码 |
| C-W5a | 脏活四件套+短消息 · 跨文件一致 | 1 | W5.1–W5.2·W5.4 |
| C-W5-联动 | 改①同步②/③ | 1 | W5.3 |
| C-W5b | **另一**决策题脏活链 | 1 | 加码 |

**晋级纪律：** 单题未 EXCELLENT 且非 BLOCKED → **不得**跳下一大题装包级 PASS；可并行修洞但表上保持红。

### Block D · 人交付表面（与 C 可穿插 · 每类至少 1）

| ID | 任务 | 过线 |
|----|------|------|
| D1 | HTML 主列打开人页（非源码墙） | A1–A4 |
| D2 | 多文件主列多芯片 · 主气泡无 Artifact ID | A1–A2 |
| D3 | 闲聊无假成品条 | A3 类 |
| D4 | 390 宽关键抽 3 帧 | 无横溢挡主操作 |

### Block E · 完成态 / 恢复 / 取消

| ID | 任务 | 过线 |
|----|------|------|
| E1 | 恢复链 · 徽章「失败 · 已恢复」真核 DOM | 非裸失败 |
| E2 | 终态与 delivery.summary 一致 | UI=账本 |
| E3 | 长任务 cancel/停止（能做则做） | 可证或 N/A+日志 |

### Block F · 长任务 / cap 压力（真核特有 · 重）

| ID | 任务 | 过线 |
|----|------|------|
| F1 | 单会话 ≥8 次工具写/生成 的大包 | 不空口；触顶则诚实 failed |
| F2 | 逼近 max_steps 的流水线 | 行为诚实 · 有件不假失败乱标 |
| F3 | 超长正文 W2 类 token 压力 | 截断/cap 人话 · 不假绿 |
| F4 | 连续 3 个复杂题不重登 | 稳定性 |

### Block G · 开放域加码（防只会背 W 题）

| ID | 任务 | 过线 |
|----|------|------|
| G1 | 开放域「做出可玩的小东西」×3 不同题 | 真文件/人页 · 人交付 |
| G2 | 开放域「一周项目启动包」≥4 文件 | 跨文件咬合 |
| G3 | 开放域「改一版」×2 | revision 可见 |

### Block H · 回归与卫生（收尾）

| ID | 任务 | 过线 |
|----|------|------|
| H1 | 轻回归：B1 + D1 + C-W5 抽样 | 不回退 |
| H2 | 开关仍真核 · 无 BYPASS 残留 | health |
| H3 | 证据索引 + 候选总表 | 路径齐 |
| H4 | （可选）#436 D 项能顺手灭则灭 | 不挡长测主队列 |

## 4. 修白名单 / 黑名单

| 允许 | 禁止 |
|------|------|
| true_pi 桥/事件/history/超时 | 公网 bash / 任意壳 |
| delivery_policy 通用假绿 | 题词 if · 关 min 刷绿 |
| human_package / 独白门 | 第二默认核 |
| D1 部署丢 pi | 密钥进 Issue |
| 文档正名挡测句 | 无证据 PASS |

## 5. 证据

```text
docs/evidence/true-pi-wb-longhaul/
  MATRIX.md
  <case-id>/ 帧 + ledger 摘要
```

## 6. 回执模板

```text
## 回执 · T-TRUE-PI-WB-LONGHAUL
CLAIM … · DS
tip:
default_runtime: pi-true
MATRIX: 附链接或粘贴表
PRs:
EXCELLENT: W1..W5 =
BLOCKED:
请求: PACKAGE READY · TRUE-PI-WB-LONGHAUL / REVISE
CLAIM-WB: NO
```

## 7. 出口（总管）

```text
□ 队列 A–H 关闭或诚实 BLOCKED
□ 关键读图通过（W1 可运行 · W2/W5 多文件 · HTML 人页 · 徽章）
□ 假绿无回归
□ tip 真核 · 无 CLAIM-WB 自签
□ 无题词 if
```
