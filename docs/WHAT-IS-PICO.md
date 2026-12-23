# Pico 到底是什么（2026-08-01 正本清源）

```
DOC: docs/WHAT-IS-PICO.md
STATUS: BINDING · 覆盖一切冲突的产品口述与旧文档金句
FREEZE: docs/TRUTH-FREEZE.md v3.1 · LAW §0-supreme · AGENTS 文首工作法 · HANDOFF-WB-PI（产品六条）· DIRECTION-NOW §0-star v1.6
OWNER: Pico（juanwan99/edu-core#8350；考试阅卷通道归考试线）
TRUTH: 本页「是/不是/现状/目标」；代码与 DEPLOYED/TEST REPORT 可更新「现状」；不可偷偷改「目标」
```

---

## 0. 一句话

**先看 §1.1 北极星：Pico 是一个 AI、一套本事，在学校里坐三个位置（侧边栏 / Pico 工作台 / 学校智慧大脑）。** 本节讲引擎的用法，三个位置共用。

**Pico 的用法 = Grok 的用法。** 通用 LLM。老师的话是 user；系统纪律是 system，不得冒充人话。工具 / 材料 / Skill 是挂载，模型看老师的话决定用不用。问「这是什么」就解释；说「做成 Word」才交文件。

办公（Word / Excel / HTML / PPT）与编程等复杂任务并列，整体对标 Codex / Claude Code（业主 2026-09-30）。第一需求 = 长任务高质量跑完。能力并列，禁止焊死唯一路径。专用办公动词是捷径，不是天花板。天花板 = 隔离工作区真跑成熟办公库 + 上游 Pi 内建工具。工作环境交给隔离工作区容器（全出网；禁内网/宿主/元数据）；以后专用执行机用普通 Docker 或裸机；不碰生产机宿主 shell。Pico 只薄适配账本、授权、门脸。成熟文档 skill 可常驻。

工作台（LibreChat + Pico 账本）是壳和控制面，**不是**读正文猜任务的定向工作流。

**最高禁止：** 自己搞一套体系、做重体系、厚桥、第二能力核。只允许薄适配。

**禁止：** force_agent 自动挂交付 Skill、把「本轮必须交 N 个文件」焊进 user prompt、用课件/通知/模块词表定向、把专用动词当能力上限。

详见 [`DIRECTION-NOW.md` §0-star](./DIRECTION-NOW.md)。

---

## 1. 是什么（产品）

| 维度 | 定义 |
|------|------|
| **品类** | **通用 LLM**（用法对齐 Grok）+ 任务型工作台壳（对话 + 可挂载工具办事 + 产物账本）；办公与编程等复杂任务并列（业主 2026-09-30 · TRUTH-FREEZE P0e）；办事程度对标 WorkBuddy 六条；不做代码 IDE，不碰生产机宿主 shell，不自制 jail |
| **用户** | 教师/管理者等（学校场景）；可从 edu-core 带票免登进工作台 |
| **壳** | **`apps/librechat`（MIT）** 中文工作台；禁止回潮 web/nextchat/workbench；禁止拆闭源 WorkBuddy |
| **智能** | **统一 New API**（现网聊天 = `openai-responses`，出图 = 同一网关 Gemini 渠道；见 EXPERIENCE §34；槽位名仍 `DEEPSEEK_*` / `PICO_IMAGE_GATEWAY_*`）。对外身份只叫 Pico。禁止厂牌直连再造核 |
| **编排** | **默认真 Pi RPC**（`health.default_runtime=pi-true`）；hosted `pi_runtime` / Kimi Agent = 遗产回滚 |
| **过程真源** | **Pico 唯一 AI 账本**：Task / Run / Event / Artifact / Change(S7)… |
| **计量** | New API 管渠道/密钥/统计；Pico 记 `usage_events` 并派生积分；**不做钱** |
| **控制面** | 租户/membership、工具白名单、停止、重试、技能策略、限流与安全门 |
| **与 edu** | **Pico = AI 过程真源**；**edu = 业务数据真源**（钱/钱包/学籍）。edu 钱包只拉 Pico export，禁止另接模型第二账。本仓负责 AI 执行与用量账本，已通过委托票与 edu-core 接通（`docs/contracts/delegated-auth.md`），学校数据拿票走 edu BFF 接口。隔离只在代码归属：**禁止写 edu-cloud / edu-core** 两仓 |

**用户可感知的成功：**  
打开公网工作台 → 登录 → 下任务 → 看到过程 → 拿到产物 → 能停、能找回、失败能再试 → 状态不撒谎。

### 1.1 Pico 北极星：一个 AI，三个位置（摘要 · 业主 2026-12-05，12-22 讲细）

**正本只有一份：edu-core `docs/PICO.md`「Pico 北极星：一个 AI，三个位置」。** 本节是给本仓开工看的摘要，和正本冲突以正本为准，要改先改正本。业主 12-05：「pico的三个 定位 先做项目北极星，别下一次又不知道，至上而下 深度优化和重构」。**业主讲过的定位不反问**（原话汇编 juanwan99/edu-core#8001）。

Pico 是一个 AI、一套本事，在学校里坐三个位置；不按本事大小分（能力不裁割），按「谁叫它动、替谁干、干多久」分。

业主 12-22 把三处讲细了：侧边栏「1 个是业务地图，能跳转   2.是本页面专精，帮我操控网页，特别是答题卡制卡」；后台「就是综合性的个人或者部门助手，能帮忙收集信息 提供建议」；「pico工作台是长任务 复杂任务」。

| 位置 | 一句话 | 头一条要求 | 记账 · 票上入口 |
|---|---|---|---|
| 侧边栏（核心） | 跟着老师在系统里走的管家：说一句，办一件（答、带到页、左边页面当场填好改好） | 接得上、办得成、快 | 个人账 · `sidebar.*` |
| Pico 工作台 | 交给它就能走开的长活：给材料、给一句要求，自己跑完交成品 | 不断、跑完、成品过关 | 个人账 · `workbench.*` |
| 学校智慧大脑（业主也叫「后台 pico」） | 没人叫也盯着全校：替个人和部门收集信息、给建议，把该办的事送到该办的人面前 | 准、送对人、人点了才动 | 自动跑的记公账，老师点「去办」之后记个人账 · `brain.*` |

考试阅卷走独立通道（`exam.*`），不在三个位置里。北极星表格（含「头一条要求」）与各位置的验收口径已由业主确认（2026-12-06 01:48 PST）；每个位置的「最低可用」和各自不做什么，仍以唯一正本 edu-core `docs/PICO.md` 为准（juanwan99/edu-core#8001）。

**本仓管什么**：三个位置共用的引擎（模型、工具、沙箱、账本）和 Pico 工作台这个位置；侧边栏、学校智慧大脑的页面和业务数据在 edu-core。在工作台里问学校的事，查得到、给得出点开就到的链接；要改系统里的东西，回到那一页由侧边栏接着办，工作台只存草稿。引擎只补基础能力，不做定向优化、不照具体题改提示词，内置提示词少。本页其余各节和 [`DIRECTION-NOW.md` §0-star](./DIRECTION-NOW.md) 讲的是引擎与工作台，放在这张表下面读。

记账规则：**老师自己点的记个人账，系统替学校跑的记公账，阅卷走考试通道。干活空间（隔离工作区）内执行不另扣积分，照现有模型/工具计费口径计入个人账。**（目标口径，见 juanwan99/agent-policy#272。）

---

## 2. 不是什么

| 不是 | 说明 |
|------|------|
| 网盘 / 5GB 文件主产品 | 文件是产物与附件，不是产品中心 |
| 教务 SaaS / 成绩主库 | 学籍班课考在 edu |
| 自托管大模型训练集群 | 默认买 API |
| 自研「Agent OS」终局品牌 | **目标禁止**；代码里若有薄工具环 = **待归位债务** |
| 读正文猜任务的定向 Agent | **禁止**。特定任务只因老师挂了文件/Skill/工具。见 DIRECTION-NOW §0-star |
| Live Preview 沙箱端口故事 | 业主主路径是 **公网 HTTPS** |
| 公开发布通道 | **否**。发布是 Edu 专用申请、校管批准。Pico 不挂 `/p/{id}` 当产品 |
| 编程 Agent | **是，与办公并列**（业主 2026-09-30）：对标 Codex / Claude Code 的连续长任务。代码 IDE 不是；不碰生产机宿主 shell |

---

## 3. 结构（四层）

```text
1. 壳     LibreChat 工作台 UI
2. 控制面  Pico API：身份、Run 生命周期、产物、S7、安全
3. 编排核  默认真 Pi（目标 vs 现状见 §4）
4. 模型    云端 HTTPS API（现网 New API · EXPERIENCE §34）
```

---

## 4. 编排 · 目标 vs 现状（彻底诚实）

### 4.1 目标（BINDING · TRUTH-FREEZE v2.0）

```text
编排 = 上游真 Pi RPC（默认唯一 multi-step）
     + Pico 账本 / 白名单 / S7 / 停止·重试控制面
模型 = New API（聊天 openai-responses · 出图同一网关；槽位 DEEPSEEK_*）
计量 = New API 管渠道；Pico 记用量；edu 只认 export（本仓不写 edu）
办公天花板 = 隔离面真跑 python-docx / openpyxl / python-pptx
generate_* / spec = 快路，不是天花板
hosted pi_runtime / Kimi Agent = 遗产回滚，非产品默认
禁止：自研 Agent OS 当产品主叙事或终局
禁止：双核并列真源（真 Pi + hosted + Kimi 同时「官方唯一」）
```

### 4.2 实现事实（2026-09-19 · **不是目标** · 以生产 tip 核）

> **真源：** TRUTH-FREEZE **v3.1** + DIRECTION-NOW §0-star v1.6。  
> 旧 v1.0「唯一核 = Kimi Agent / 禁 Pi」**已作废**。  
> 旧「默认 = hosted `pi_runtime` / DeepSeek 聊天核」**不是现网**。  
> `run_agent_loop` **从未**是产品目标；已移除，**禁止**复活为终局叙事。  
> `docs/ARCHITECTURE.md`（旧稿曾写 Kimi 目标）与 `docs/OVERALL-ARCHITECTURE.md`（7 月点池草案）**不是现网**。

```text
编排默认：真 Pi（health.default_runtime=pi-true）   ✅ 现网（须以生产 tip 核）
模型默认：New API openai-responses（§34）          ✅ 现网脑；对外只叫 Pico
出图：同一 New API Gemini 渠道                      ✅ 现网
Meili                                              ✅ 挂载；hybrid + New API embed/rerank（#1006）· Pico 不自选厂牌
计量：Pico usage_events → 积分；edu 认 export       ✅ 合同；本仓不写 edu
Kimi Agent / hosted pi_runtime                    ⚠️ 遗产回滚 · 非默认（PICO_HOSTED_LOOP / PICO_KIMI_AGENT_RUNTIME）
隔离办公库 sandbox_office_lib                     ✅ pico-office 无网容器完整 Python（#959/#964）
generate_docx/pptx / inspect / sandbox_pptx_lib   ❌ 网关已拆（#952）· 不是 EXTENDED 别名
HTML 仍 generate_html_document                    ⚠️ 捷径还在；不是第二办公核
老师聊天选路沙箱                                  ✅ 写路只 sandbox_office_lib
「目标/长期是自研环」                              ❌ 污染 · 禁止
「唯一目标仍是 Kimi Agent」                        ❌ 过期 v1.0 · 禁止再写
「hosted pi_runtime 是产品默认」                   ❌ 过期 · 禁止再写
「DeepSeek 是现网聊天核」                          ❌ 过期叙事 · 禁止再写
「Pico/edu 再直连厂牌做第二套计费」                ❌ 违法 · LAW §2.14 / P0f
```

历史偏航：约 2026-07-29 自研多步环进仓 → 后清债；2026-08-06 业主纠偏为 **Pi + 云端 API**（当时口令 DeepSeek）；其后现网脑切 New API，核切真 Pi。  
实现是否已在公网 tip 对齐，以 GitHub + `curl tip` 为准，**不得**用本节冒充 DEPLOYED。

### 4.3 即日起纪律

1. **默认唯一 multi-step = 真 Pi**；事件入 Pico 账本。对外身份 = Pico，不以厂牌为叙事。  
2. **禁止**再写「编排唯一 = 开源 Kimi Agent」或「禁预埋 Pi」——那是 v1.0。  
3. **禁止**再写「默认核 = hosted `pi_runtime`」——那是切真 Pi 之前的实现句。  
4. **禁止**复活 `run_agent_loop` / 自研 Agent OS 当产品主叙事。  
5. hosted loop / Kimi Agent 仅作 **遗产回滚**（显式 flag）；不得与真 Pi 并列「官方唯一」。  
6. 刷新/历史/停止/重试属控制面与壳通路，不得单独证明 O1 已完成。  
7. 若 Pi 路径证伪走不通：停止擅自换核，**书面交业主**；不得静默切到第二「唯一」核。  
8. 本阶段 **不做** 连接器 / MCP / Skill 摊子上架；禁定向题词 if。  
9. 办公：隔离库是天花板。加专用动词而 `generate_*` 照旧 = 不算进步。禁止把调用面 PASS 说成老师聊天已走沙箱。  
10. **模型/计量只走 New API。** 禁止厂牌直连再造核。Pico 不做钱。edu 只认 export。本仓不写 edu。

---

## 5. 阶段（摘要）

> **OVERRIDE 2026-09-08：** CLAIM-WB-DEGREE-WEB 业主已签 YES（2026-08-26 · #449/#316，以 STATE-NOW 为准）。下表「阶段二不开」是 8 月初句，已过期。现行阶段车辆 = [`PLAN-OFFICE-COMPUTER-V2.md`](./PLAN-OFFICE-COMPUTER-V2.md)（办公计算机换后端 · #959）。

| 阶段 | 状态 |
|------|------|
| 公网可跑 / 主链可演示 | 具备 |
| 日用可靠 + 交付语义 | 已收口（假绿门 / 人包 / 续改） |
| WorkBuddy 程度（六条） | 业主 YES @ 2026-08-26 |
| 办公计算机（隔离容器完整 Python · 删 jail） | **现行主线** #959 |
| edu AI 入口走 Pico | 已接通；入口与账别清单见 edu-core `docs/PICO.md`「AI 功能总表」 |
| 像素终局 | 后置 |

---

## 6. HARD

只写 `juanwan99/pico`；禁 edu-cloud；禁 PROXY=1；禁打印密钥；GitHub 为进度真源。

---

## 7. 三句记忆

1. Pico 是 AI 工作台底座（壳 + 账本 + 控制面 + 模型 API），不是网盘/教务。  
2. **目标默认：真 Pi 编排 + 云端 API 脑**（TRUTH-FREEZE v3.0）；hosted / Kimi 是遗产回滚。办公天花板 = 隔离工作区 + 上游 Pi 内建工具，不是 `generate_*`。第一需求 = 长任务高质量跑完。  
3. **最高：禁止自搞一套体系、禁止做重体系。** 自研工具环与双核并列真源均禁止；实现现状以 GitHub + tip 为准，禁止假称完成。
