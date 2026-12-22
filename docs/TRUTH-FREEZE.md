# Pico 真源冻结（TRUTH-FREEZE）

```
DOC: docs/TRUTH-FREEZE.md
STATUS: BINDING FREEZE v3.1
FROZEN_AT: 2026-09-30
PURPOSE: 固定产品/架构真源，防止聊天与旧文档再次冲掉校准结论
AUTHORITY: 业主书面确认 + HANDOFF-WB-PI + 本文件 + WHAT-IS-PICO + DIRECTION-NOW §0-star + LAW §0-supreme + AGENTS 文首工作法
SUPERSEDES: v2.2；v2.1；v2.0；v1.9；v1.8；v1.7；v1.6；v1.5；v1.4；v1.3；v1.2；v1.1；v1.0「唯一编排 = Kimi Agent / 禁 Pi」；主管/执行者编制；多窗日常碎派；「不要 bash / --no-builtin-tools 永在 / 无公网 bash / 禁止跨进程恢复 / Skill 只能收窄 / 厚桥四层对检查」作为现行禁令；「写代码是仆人 / 不对标 Codex·Cursor / 编程 Agent 不是 Pico」；一切未列入本冻结集的冲突口述、过时 README 金句、archive 旧文
OWNER_ORDER_2026-09-02: 最高要求：禁止自搞一套体系 / 禁止做重体系。工作法：人合一 · GitHub 唯一真源 · 工位分开。厚桥四层对检查的禁令已由 OWNER_ORDER_2026-09-28 放开。
OWNER_ORDER_2026-09-05: 北极星 v1.3 — 能力并列 · 禁焊死路径 · 专用动词是捷径 · 工作环境交成熟上游（#744 · #919）
OWNER_ORDER_2026-09-06: 北极星 v1.4 — 产品主线是办公（Word/Excel/HTML/PPT）；写代码是仆人（已由 OWNER_ORDER_2026-09-30 改为编程与办公并列）；本阶段接办公计算机。「不要 bash」作为现行禁令已由 OWNER_ORDER_2026-09-28 放开（宿主 shell 仍禁）。
OWNER_ORDER_2026-09-14: 知识库入库（kb/ingest）文字层为空的 PDF 与 png/jpg 走 RapidOCR 渲页兜底进 Meili（#994 阶段 2 · #997）。
OWNER_ORDER_2026-09-14b: 质量和效率压过旧禁令（#1005）。embedding / rerank **只准经 New API**，Pico 不认厂牌；Meili 可开 hybrid。回形针：原件进工作区优先；仍禁 Pico 自建 PDF 阅读器核。架构冻结 90 天 / 一天一部作废。
OWNER_ORDER_2026-09-08: 名实 — 默认核 = 真 Pi（`pi-true`），hosted `pi_runtime` 只回滚；聊天脑 = New API `openai-responses`（现网模型见 EXPERIENCE §34），不是「DeepSeek 聊天核」；隔离办公库是天花板。Pico 与 edu 的模型调用 / 统计 / 渠道管理终局统一走 New API；Pico 不做钱；edu 钱包只认 Pico export，禁止另接一套模型账。本仓仍禁止写 edu-cloud / edu-core。
OWNER_ORDER_2026-09-08b: 正本清源 — 知识库是 Meili 挂载，不是 Pico 检索产品。禁止 Pico 自选 embedding 厂牌，禁止把「待统一」写成施工卡。`generate_*` / inspect 投影是待拆污染，不是快路建设许可证。（2026-12-15 业主收窄：`generate_*` 只指办公文档生成器 `generate_docx/pptx/xlsx_document`，生成网页 / 生图 / 结构图是常驻能力，见 P0d。）
OWNER_ORDER_2026-09-08c: 办公计算机 v2 — 隔离容器内跑完整 Python + 办公库是天花板执行层，不算自制 jail。Pico 不维护 import 白名单 / AST jail；隔离靠容器合同，不靠解释器。方案 docs/PLAN-OFFICE-COMPUTER-V2.md · #959。宿主 shell 仍禁。
OWNER_ORDER_2026-09-28: 第一需求 = 长任务 / 复杂任务高质量跑完（#1090）。瓶颈 = harness。放开 A–F：A 真 Pi 打开内建工具（read/write/edit/bash），整个 Pi 跑在隔离工作区容器 · B 附件进工作区，模型自读自渲自检（撤厚桥四层对检查的禁令）· C 执行与 pico-api 进程分离，部署不杀在飞，Pi `--session` 续跑 · D 历史交 Pi 会话 + 官方 compaction，撤 Pico 截断 · E 撤墙钟熔断，只留成本/用量帽 · F Skill 可常驻成熟文档 skill。工作区全出网（仍禁内网/宿主/云元数据）。保留：租户隔离 · 密钥不进执行容器 · 不碰宿主 shell · Pico 唯一账本 · 发布走 edu · 本仓不写 edu · LAW §0-supreme。
OWNER_ORDER_2026-09-30: 整体向 Codex / Claude Code 看齐：连续、流畅的长任务，**编程等复杂任务与办公并列**（「写代码是仆人 / 不对标 Codex」SUPERSEDED）。Pi 内建 read/write/edit/bash 开放。执行搬专用机：**不要虚拟沙箱**（不要 gVisor），普通 Docker 或裸机即可；专用机不放 New API 钥 / Pico 库 / edu 库，机上 shell 不算「宿主 shell」。搬机前同机保留 gVisor（生产机有钥有库）。仍留：生产机宿主 shell 禁 · 密钥不进执行机 · 一次 run 一个工作目录 · Pico 唯一账本 · 发布走 edu · 本仓不写 edu · LAW §0-supreme。
RELATED: docs/HANDOFF-WB-PI.md → docs/DIRECTION-NOW.md（北极星）→ docs/MEMORY-RESET.md
```

---

## 0. 怎么用（防丢失）

1. **新窗 / 总管 / 执行窗（默认单窗 SOLO）** 必读顺序：  
   `HANDOFF-WB-PI` → `TRUTH-FREEZE` → `WHAT-IS-PICO` → `STATE-NOW` → `AGENTS.md` → 任务卡  
2. **改目标类句子**（产品是什么、编排唯一路径、禁项）= **升冻结小版本**（v1.2…）并走 PR，禁止只在聊天改口。  
3. **改实现现状**（生产 SHA、某门是否 PASS）= 更新 `STATE-NOW` + GitHub 证据；**不要**改写本文件的「目标」段。  
4. `docs/archive/**` = **历史**，默认 **非真源**。  
5. 进度真源永远是：**GitHub PR / exact SHA / CI / `## DEPLOYED` / `## TEST REPORT`**。

---

## 1. 冻结决策集 v2.0（目标 · 不可被本窗改写）

### 1.1 产品是什么

| # | 冻结句 |
|---|--------|
| S0 | **最高要求**：绝对禁止自己搞一套体系。绝对禁止做重体系 / 厚桥 / 第二能力核。只允许薄适配。桥变厚=违法。本条压过本表其余行与一切任务卡。真源：LAW §0-supreme |
| P0 | **用法 = Grok**：通用 LLM；老师的话是 user；系统纪律是 system，不得冒充人话；工具/材料/Skill 是挂载，模型自己决定调不调。没点名不交件。禁止读正文猜任务、force_agent 自动挂交付、把「必须交 N 个文件」焊进 user prompt。真源：DIRECTION-NOW §0-star |
| P0b | **第一需求 = 长任务高质量跑完**（业主 2026-09-28 · #1090）。瓶颈 = harness。Pico 不自研 PDF/办公阅读核、不交件监工。附件进隔离工作区，模型自读自渲自检（「厚桥四层对检查的禁令」SUPERSEDED）。历史交 Pi 会话 + 官方 compaction，撤 Pico 截断。 |
| P0c | **能力并列 · 禁焊死路径**（#744）：多项能力同时可被模型选用。禁止把「必须真图 / 必须某厂 / 必须某工具」写成唯一主路。先扎实能力，再优化编排。以后多源自动编排仍用上游 Pi，禁止自研第二编排核。 |
| P0d | **专用动词是捷径，工作环境交成熟上游**（#919 · 业主 2026-09-28 放开 A/F）：天花板 = 隔离工作区里的成熟办公库 + 上游 Pi 内建工具。办公文档生成器 `generate_docx/pptx/xlsx_document`（spec→generate 快路）/ inspect / 按地址薄改是**已拆污染**（#952），禁止再当快路建设、禁止加厚 spec；生成网页 `generate_html_document`、生图 `generate_image`、画结构图 `generate_diagram` 是保留的常驻能力，不算待拆（业主 2026-12-15 收窄）。成熟文档 skill 可常驻；其余 Skill 仍只收窄，不得当权限裁剪器藏已承诺能力。文件、程序执行、依赖、进程生命周期交给隔离工作区容器（整个 Pi 在箱内）。Pico 保留身份授权、唯一账本、产品对象、交互与交付门闩。新能力先问哪段成熟方案接走职责。 |
| P0e | **办公与编程并列**（业主 2026-09-06 + 2026-09-28 + 2026-09-30）：Word / Excel / HTML / PPT 是主场景；编程等复杂任务同样要连续跑完，整体对标 Codex / Claude Code。天花板 = 隔离工作区真跑 python-docx / openpyxl / python-pptx + 文档 skill 工艺 + 上游 Pi 内建 read/write/edit/bash。不要自制通用 jail。不要 Pi 市场办公包。**生产机（有 New API 钥 / Pico 库 / edu 库）宿主 shell 仍禁。密钥不进执行机。** 专用执行机（无钥无库）用普通 Docker 或裸机，不要虚拟沙箱；搬机前同机保留 gVisor。工作区容器全出网（禁内网/宿主/云元数据）。隔离容器内完整 Python + 办公库是天花板执行层，不算 bash、不算自制 jail。Pico 不维护 import 白名单 / AST jail。执行与 pico-api 进程分离；部署不杀在飞；中断用 Pi `--session` 续跑。撤墙钟熔断，只留成本/用量帽。 |
| P0f | **模型与计量上游 = New API**（业主 2026-09-08）：聊天、出图、以及后续要统计/计费的模型调用只打 New API（现网 `127.0.0.1:3000`，槽位名可仍是 `DEEPSEEK_*` / `PICO_IMAGE_GATEWAY_*`）。渠道、密钥、轮询、账号管理在 New API。Pico 只记 `usage_events` 并派生积分。钱在 edu-core，只拉 Pico export 的 `points`，禁止再乘，禁止 edu 另接厂牌直连当第二账。禁止为 DeepSeek/Kimi/Claude/Grok 再造直连核。对外身份只叫 Pico。知识库 = Meili 挂载（chunk 级）；**embedding / rerank 只准经 New API**，禁止 Pico 自选厂牌。本仓不写 edu。 |
| P1 | Pico = **任务型 AI 工作台（Web）** 底座（对话 + 办事 + 产物 + 唯一 AI 账本 + 控制面）；办事程度类 WorkBuddy（六条）。P1 不得压过 P0。办事 = 办公文件与编程等复杂任务并列。 |
| P2 | **不是** 网盘 / 教务 SaaS / 成绩主库 / 自托管大模型默认 / Dify 门脸终局 / 场景考卷对标 / 定向猜任务的办公机器人 |
| P3 | 用户成功 = 公网登录 → 开放派活 → 多步过程可见 → 真产物 → 能停、能找回、同会话可改 → 状态诚实 |
| P4 | 壳 = **`apps/librechat`（MIT）**；禁止回潮 web/nextchat/workbench；禁止拆闭源 WorkBuddy |
| P5 | 与 edu：Pico = **AI 过程真源**；edu-core = **业务事实真源**（钱/钱包/学籍）；两边已接通：edu-core 签委托票、经 BFF 调 Pico，Pico 拿票走 BFF 接口，不直连 edu 库；本仓只是代码归属边界，**禁止写 edu-cloud / edu-core** 两仓；**禁止 Agent 写成绩/教务库**。计量合同见 P0f / C11 / `USAGE-LEDGER.md` |

### 1.2 架构四层

| # | 层 | 冻结选择 |
|---|-----|----------|
| A1 | 壳 | LibreChat |
| A2 | 控制面+账本 | 仅 Pico（Task/Run/Event/Artifact/Change…） |
| A3 | 编排运行时 | **默认唯一：真 Pi RPC**（`health.default_runtime=pi-true` · `run_true_pi_agent`）。hosted `pico_orchestrator.pi_runtime` = 事故回滚（`PICO_HOSTED_LOOP=1`），不是产品默认 |
| A4 | 模型 | **统一走 New API**。现网聊天脑 = New API `openai-responses`（模型名见 EXPERIENCE §34）。出图走同一 New API 的 Gemini 渠道。槽位名可仍是 `DEEPSEEK_*`。对外身份只叫 Pico。Kimi 密钥 = 可选后备，非叙事。禁止「DeepSeek 聊天核」当现网。禁止再为厂牌直连再造核 |

### 1.3 编排名实（关键）

| # | 冻结句 |
|---|--------|
| O1 | **目标（默认唯一编排核）** = **上游真 Pi** 驱动多步工具环；事件进入 Pico 账本。hosted loop / Kimi Agent 只回滚。能力并列，不把某一工具/厂商焊成唯一办事路径。以后多源自动编排仍用 Pi，禁止自研第二编排核。 |
| O2 | **模型** = New API（现网 `openai-responses`；槽位 `DEEPSEEK_*`）。产品对外不以厂牌为叙事。Kimi 不是产品脑。统计/渠道管理在 New API，不在 Pico 自研计费 OS。 |
| O3 | `run_agent_loop` = **已移除**（KA-4 HARD）；**禁止**复活为产品目标。 |
| O4 | **Kimi Agent** = **遗产/可选回滚**（`PICO_LEGACY_KIMI_AGENT_RUNTIME`），**不再**产品唯一目标。 |
| O5 | **禁止双核并列真源**（Pi + Reasonix + Kimi 同时「官方唯一」）。默认只钉 Pi。 |
| O6 | Reasonix 等实验须 flag，不得写「唯一目标」。 |
| O7 | 刷新/历史/停止/重试 = **控制面与壳通路**，不得单独用来证明 O1 已完成。 |

### 1.4 能力边界

| # | 做 | 不做（冻结期内默认） |
|---|----|----------------------|
| C1 | 日用可靠（刷新/历史/停止/重试通路）；隔离工作区容器跑整个 Pi + 完整 Python 办公库（全出网、禁内网/宿主/元数据、无密钥） | 业务机开放 host shell；自研沙箱核 / 自制 jail（含 pico-api 进程内 AST/import 白名单解释器）；密钥进执行容器 |
| C2 | 租户/membership 数据隔离 | 把数据隔离叫「每校执行沙箱」并当主线；一人一机云桌面 |
| C3 | 公网 HTTPS 工作台 | 以 Live Preview 为业主主路径 |
| C4 | Skill 前台可见可选；成熟文档 skill 可常驻 | 自研 MCP 协议栈 / 自研向量库内核 |
| C5 | MCP / KB = 接入现成组件（分期）；隔离工作区 / 专用执行机 Pi 内建 bash/FS | 生产机开放 Host Shell |
| C6 | S7：业务变更需确认 | AI 直接改正式成绩 |
| C7 | WorkBuddy **Web 六条**；长任务高质量跑完 | 桌面 exe / 像素 1:1 / 固定场景考卷冒充完成 |
| C8 | 原件进工作区；模型自读自渲自检 | Pico 自研 PDF 阅读核 / 办公投影核 / 交件监工 / Pico 硬帽截窗 |
| C9 | 天花板 = 隔离工作区（完整 Python + Pi 内建工具）；成熟文档 skill 可常驻 | 把专用动词当能力上限；用 Skill 藏已承诺能力；加厚 spec；Pico 替模型决定能不能 import |
| C10 | 办公与编程并列：真 Word/Excel/HTML/PPT，编程等复杂任务连续跑完；执行在工作区容器 / 专用执行机 | 生产机 host shell；把 generate_* 当上限 |
| C11 | 模型调用与计量统一 New API；Pico `usage_events` → 积分；edu 钱包只消费 export | Pico 做钱/点池；edu 另接模型直连第二账；为厂牌再造直连核；Pico 自建检索/embedding 核 |

### 1.5 协作与仓

| # | 冻结句 |
|---|--------|
| W0 | **工作法**：派工、审查、合入、验收只认 `AGENTS.md` 指向的正本 `TASK-POLICY.md`（旧「本窗合一」已作废）。GitHub Issue/PR/SHA/CI + 公网 tip = 唯一真源。发版目录只有 `/opt/pico`（只 prod-update）；ECS 的 `/home/ops/pico` 不是发版目录，禁止从它 compose/build（#1186）。卫生=对账。禁止主管/执行者日常编制、mailbox、ECS 第二账本 |
| W1 | 只写 `juanwan99/pico`（产品主仓） |
| W2 | 禁 PROXY=1；禁打印密钥 |
| W3 | 每张 PR 都要独立审（`ap-review`），经 `ap-land` 合入、发版，再按正本到目标环境独立验收（`ap-accept`；快道例外见正本 §2）；旧窗1/2/4 与主管/执行者仅历史别名；无自动 E1 派工 |
| W4 | CLAIM-WB / 全球产品 PASS 不代签；DEPLOYED ≠ 产品 PASS；禁假绿 CLAIM。验收通过才关卡 |
| W5 | aivia-workbench = 非产品主仓；Dify/场景卷 ≠ WB 程度完成 |

### 1.6 多仓（只读认知 · 不写 edu）

```text
Pico     → 产品主仓 · AI 执行与账本 · 门脸
aivia    → 过渡参考/水管（已降级）
edu-core → 教育业务事实（已接通 · 委托票 + BFF）
edu-cloud→ 现网服役/对账（非本仓工作区）
```

---

## 2. 冻结文档集（防丢失 · 权威序）

| 序 | 路径 | 角色 |
|----|------|------|
| **T0** | **HANDOFF-WB-PI.md** | 产品目标与六条（2026-08-06 业主拍板） |
| **T1** | **TRUTH-FREEZE.md**（本页） | 目标冻结清单 |
| **T2** | **WHAT-IS-PICO.md** | 产品定义 |
| **T3** | **STATE-NOW.md** | 开窗索引（对不上以 GitHub + tip 为准） |
| **T4** | **AGENTS.md** | 执行 HARD · 文首工作法 |

---

## 3. 相对 v1.0 的变更（本版）

| 旧 v1.0 | 新 v1.1 |
|---------|---------|
| 唯一编排 = 开源 Kimi Agent | **默认 = Pi** |
| 禁止预埋 Pi | **作废**；Pi 升为默认核 |
| 模型 Kimi 优先 | **DeepSeek 主模型** |
| 编排 ENGINEERING = Kimi 故事 | **产品故事 = Pi + DeepSeek**；Kimi = 回滚 |

---

## 4. 实现现状指针（非目标）

> 细节以 `STATE-NOW` + GitHub 为准。

| 项 | 摘要 |
|----|------|
| 编排默认 | 真 Pi（`health.default_runtime=pi-true` · `PICO_TRUE_PI_DEFAULT=1`）。核以生产 tip 为准 |
| 模型默认 | New API `openai-responses`（EXPERIENCE §34）。槽位名仍 `DEEPSEEK_*`。出图同一 New API。Meili = chunk 关键词挂载；hybrid 等 New API embedding 渠道 live |
| 计量 | Pico `usage_events` + 派生积分；edu 拉 export。渠道管理在 New API。Pico 不做钱 |
| 办公写路径 | 天花板 = 隔离 `sandbox_office_lib`。办公文档生成器 `generate_docx/pptx/xlsx_document` / inspect = 已拆（#952）；生成网页 / 生图 / 结构图常驻。老师聊天选路见 #944。**执行后端现状：独立无网办公容器，完整 Python + 成熟办公库；API 只作调用与产物门闩，不再用进程内受限解释器隔离**（#959 / #964；`services/orchestrator/pico_orchestrator/office/sandbox_lib.py:165`、`services/orchestrator/pico_orchestrator/office/sandbox_lib.py:262`；`docker-compose.host.yml:242`）。与 WHAT-IS-PICO §4.2 的隔离办公库条目一致 |
| 遗产 | hosted `pi_runtime`、Kimi Agent 模块仍在仓内，flag 开启才走 |
| 自研环 | 仍删除；不得回流 |

---

## 5. 版本

| 版本 | 日期 | 变更 |
|------|------|------|
| **v1.0** | 2026-08-01 | 首次冻结：Kimi Agent 唯一 / 禁 Pi |
| **v1.1** | 2026-08-06 | 对齐 HANDOFF-WB-PI：默认 Pi + DeepSeek；Kimi 遗产回滚；禁双核真源；**单窗 SOLO**（废多窗日常派） |
| **v1.2** | 2026-08-11 | LAW：禁止自研 · 只做薄适配 |
| **v1.5** | 2026-09-02 | 最高句 + 厚桥四层 + 工作法 |
| **v1.6** | 2026-09-05 | 北极星 v1.3：能力并列 · 捷径/天花板 · 工作环境交成熟上游（P0c/P0d/C9） |
| **v1.7** | 2026-09-06 | 北极星 v1.4：办公主线（Word/Excel/HTML/PPT）· 写代码是仆人 · 本阶段接办公计算机 · 不要 bash（P0e/C10） |
| **v1.8** | 2026-09-08 | 名实：A3/O1 默认核 = 真 Pi（hosted 只回滚）；A4/O2/P0f 现网脑与计量上游 = New API（Pico+edu 统一，Pico 不做钱，本仓不写 edu）；办公天花板 = 隔离库，`generate_*` 是未退役快路；#942 只证调用面 |
| **v1.9** | 2026-09-08 | 正本清源：知识库=Meili 挂载，禁止 Pico embedding 厂牌路由与「待统一」施工卡；inspect 投影器退出 CORE；出图只认 New API gateway；`generate_*` 标待拆污染不是快路建设（2026-12-15 收窄为办公文档生成器，见 P0d） |
| **v2.0** | 2026-09-08 | 办公计算机 v2：「不要 bash」边界钉死（宿主 shell / 宿主 builtins / 通用 exec 动词）；隔离容器内完整 Python 是天花板执行层，不算 bash；pico-api 内解释器 jail 定性为自制 jail 待拆；C1/C9/C10 收窄 |
| **v2.1** | 2026-09-14 | 文件能读：kb/ingest 文字层为空 → RapidOCR 渲页兜底（轮子自带 ONNX，无 torch）；png/jpg 同口；Office 入库改直调 Docling 格式后端（DocumentConverter 在 no-torch 镜像导入即挂，现网 Office 入库曾 100% 断）；P0b 厚桥四层不动 |
| **v2.2** | 2026-09-15 | #1005：质量和效率压过旧禁令。embedding/rerank 只经 New API；Meili 可 hybrid；回形针原件优先、读不了才 OCR 文本 |
| **v3.0** | 2026-09-28 | 业主 #1090：第一需求 = 长任务高质量跑完。放开 A–F（Pi 内建工具进隔离工作区、附件自读自检、执行与 pico-api 分离、官方 compaction、撤墙钟熔断、文档 skill 可常驻）。「不要 bash / --no-builtin-tools 永在 / 无公网 bash / 禁止跨进程恢复 / Skill 只能收窄 / 厚桥四层对检查」SUPERSEDED。宿主 shell · 密钥不进容器 · 租户 · 唯一账本 · §0-supreme 仍留。 |
| **v3.1** | 2026-09-30 | 业主：整体向 Codex / Claude Code 看齐，编程与办公并列（「写代码是仆人」SUPERSEDED）；专用执行机不要虚拟沙箱，普通 Docker / 裸机，机上 shell 不算宿主 shell；搬机前同机留 gVisor。P0e/P1/P2/C5/C10 改写。 |

升版规则：任何 P0–W5 / A1–A4 / O1–O7 / C1–C11 的修改 → **新 PR**，标题含 `TRUTH-FREEZE`。

### v1.2 · 2026-08-11

- **项目法律：** [`docs/LAW-NO-SELF-BUILD-THIN-ADAPTER.md`](./LAW-NO-SELF-BUILD-THIN-ADAPTER.md) — **禁止自研 · 只做薄适配**
- 真核 = 上游 Pi harness + 薄桥；禁止桥膨胀；禁止自研 MCP/向量内核

### v1.6 · 2026-09-05

- 对齐 DIRECTION-NOW §0-star v1.3（#744 · #919）
- 新增 P0c（能力并列 · 禁焊死路径 · 多源仍用 Pi）
- 新增 P0d / C9（专用动词是捷径；工作环境交成熟上游；Skill 只收窄）
- C1 改为允许成熟隔离执行面薄接入；仍禁 host bash / 自研沙箱核 / 未验证采购

### v1.7 · 2026-09-06

- 对齐 DIRECTION-NOW §0-star v1.4（业主：办公是产品，写代码不是核心追求）
- 新增 P0e / C10（办公主线；写代码是仆人；本阶段接办公计算机；不要 bash）
- C1 / C5 / C9 收窄：禁 Pi 内建 bash、自制 jail、编程沙箱当卖点、加厚 spec 当天花板
- 终局「工作环境交成熟上游」仍有效；阶段车辆不再是 B1 bash / overlay 编程环境

### v1.8 · 2026-09-08

- A3 / O1：默认唯一核 = 真 Pi RPC（`pi-true`）。`pi_runtime` 只保留为 `PICO_HOSTED_LOOP` 回滚，禁止再写成产品默认
- A4 / O2 / P0f / C11：现网聊天脑与出图 = New API。`DEEPSEEK_*` 是槽位名。Pico 与 edu 的统计/计费/渠道管理终局统一走 New API。Pico 只记用量；钱在 edu 只认 export。本仓不写 edu。禁止厂牌直连再造核
- 办公：隔离库已接线（#936 / #938 / #942 **调用面**）。`generate_*` 未从 CORE 退役。禁止把「库在」说成「老师聊天已走这条路」
- embedder 现网智谱 = 待统一缺口，不是新开第三条直连的许可证

### v1.9 · 2026-09-08

- 正本清源：Pico 禁止自选 Meili embedding 厂牌；知识库只挂载 Meili 关键词；禁止再开 T-EMBED 施工卡
- 出图只认 New API gateway；删除智谱/直连 Gemini 出图产品路
- `inspect_document` / `verify_document` 退出 CORE 常驻（办公投影器）
- `generate_*` / spec 标为待拆污染，禁止再写成快路建设许可证；模型面拆除走 #952（实现现状，不升冻结版本）。2026-12-15 业主收窄为办公文档生成器，生成网页 / 生图 / 结构图常驻（见 P0d）

### v2.0 · 2026-09-08

- 业主拍板 #959：办公计算机「换后端不换合同」。`sandbox_office_lib` 合同（名字/参数/回执）不变；执行后端从 pico-api 进程内受限解释器换成 `pico-office` 无网容器（同 `pico-sandbox` 镜像 · `network_mode: none` · unix socket · rlimit）
- P0e 加「不要 bash」边界句：隔离容器内完整 Python + 办公库 = 天花板执行层，不算 bash；Pico 不维护 import 白名单 / AST jail
- C1 / C9 / C10：自制 jail 明确包含 pico-api 进程内 AST/import 白名单解释器；禁止 Pico 替模型决定能不能 import；禁止给 Pi 注册通用 exec 动词
- 方案：`docs/PLAN-OFFICE-COMPUTER-V2.md`。`PLAN-WORKENV-UPSTREAM.md` 的 B1 / overlay / nft 段只作学习账

### v3.0 · 2026-09-28

- 业主书面 #1090：第一需求 = 长任务 / 复杂任务高质量跑完。对标 Cursor Auto 做长任务的体验。瓶颈判定 = harness。
- P0b 改写：撤「厚桥四层对检查」；附件进工作区，模型自读自渲自检。交件监工与 Pico 自研阅读核仍禁。
- P0d / P0e / C1 / C5 / C8 / C9 / C10：打开隔离工作区 Pi 内建 read/write/edit/bash；工作区全出网（禁内网/宿主/元数据）；执行与 pico-api 分离；Pi `--session` 续跑；撤 Pico 截断与墙钟熔断；成熟文档 skill 可常驻。
- 仍留：宿主 shell 禁、密钥不进执行容器、租户隔离、Pico 唯一账本、发布走 edu、本仓不写 edu、LAW §0-supreme。
- 旧禁令「不要 bash」「`--no-builtin-tools` 永在」「无公网 bash」「禁止跨进程恢复」「Skill 只能收窄」标 SUPERSEDED，禁止两套说法并存。

### v3.1 · 2026-09-30

- 业主（经 edu 管家线落字 + 本窗确认）：整体向 Codex / Claude Code 看齐——连续、流畅的长任务，包括编程等复杂任务。
- P0e / P1 / P2 / C10：办公与编程并列；「写代码是仆人」「不对标 Codex/Cursor」「编程 Agent 不是 Pico」SUPERSEDED。
- P0e / C5：专用执行机不要虚拟沙箱（不要 gVisor），普通 Docker 或裸机；机上不放 New API 钥 / Pico 库 / edu 库，机上 shell 不算宿主 shell。搬机前同机保留 gVisor。
- 仍留：生产机宿主 shell 禁、密钥不进执行机、一次 run 一个工作目录、Pico 唯一账本、发布走 edu、本仓不写 edu、LAW §0-supreme。
