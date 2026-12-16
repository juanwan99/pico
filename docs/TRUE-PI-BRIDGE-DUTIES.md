> **项目法律：** [`LAW-NO-SELF-BUILD-THIN-ADAPTER.md`](./LAW-NO-SELF-BUILD-THIN-ADAPTER.md) — 桥必须薄；加厚 = 违法。

# 真 Pi 薄桥 · 职责清单与禁区

```text
DOC: docs/TRUE-PI-BRIDGE-DUTIES.md
DATE: 2026-08-10 · 现行补丁 2026-09-08
Issue: #431 · #433 · #435 · #436
默认 multi-step: pi-true（DEFAULT=1）· 回滚: HOSTED_LOOP=1
Pi 默认可见工具真源: pico_orchestrator/capability_loading.py CORE_VISIBLE_TOOLS
CLAIM-WB: NO
```

## 模块路径

| 路径 | 职责 |
|------|------|
| `pico_orchestrator/true_pi/config.py` | 开关：shadow / canary / default / hosted 回滚 |
| `pico_orchestrator/true_pi/client.py` | RPC JSONL 客户端 |
| `pico_orchestrator/true_pi/tool_server.py` | 127.0.0.1 工具回调服 |
| `pico_orchestrator/true_pi/events.py` | Pi 事件 → Pico ledger（含 compaction.*） |
| `pico_orchestrator/true_pi/runtime.py` | `run_true_pi_agent` + 门闩 + 最小 history |
| `pico_orchestrator/true_pi/shadow.py` | 双跑 + diff 报告 |
| `services/true_pi_bridge/pico-gateway-tools.ts` | Pi extension：注册 gateway 工具（含 #507 web_search/web_fetch） |
| `docs/OPS-TRUE-PI-ROLLBACK.md` | 部署 / 回滚一页 |

v7（加载纪律）：gateway 执行上限仍是全名单；Pi 默认只注册 CORE（`capability_loading.py`）。挂了 Skill 才按快照收窄/放出 EXTENDED。禁自研 tool_search。  
v8（结构图）：一个 `generate_diagram`（官方 mermaid + 沙箱 Playwright 截进账本）。禁自研排版核、禁 Kroki、禁抄 pi-diagram。D2 未接则诚实拒绝。  
v9（观察回执）：写/改/打开工具回 `observation`（落地事实，不是评分）。打开文档尽量把屏幕记入下一轮 `images[]`。门脸不编课堂文件。禁 PPT/课件及格线。禁自研反思核。禁把落盘催促焊进 user prompt。

## 允许的工具

**不要手抄本表当 CORE。** Pi 默认可见 = `CORE_VISIBLE_TOOLS`（`capability_loading.py`）。执行天花板 = `ALLOWED_GATEWAY_TOOLS`（`true_pi/config.py`）+ 隔离工作区 Pi 内建工具（业主 2026-09-28 A，实现走第 1 张卡）。成熟文档 skill 可常驻。网页手（`PAGE_HAND_TOOLS`，`sandbox_browser_*` 除 open）随 CORE 注册，但桥扩展开工时把它们移出模型工具表，`sandbox_browser_open` 成功（或本会话之前开过网页）后 `setActiveTools` 加回（#1342），加回时一律按注册顺序排，这一轮和之后每轮的工具表一模一样（Pi 按表的顺序发工具、重建系统提示，顺序一变上游缓存整段丢，#1346）。侧栏工具真源只读 `services/orchestrator/pico_orchestrator/edu_sidebar.py:51` 的 `EDU_SIDEBAR_DEFAULT_TOOLS` / `EDU_SIDEBAR_ALLOWED_TOOLS`，由 `edu_sidebar_tool_ceiling` 返回；使用约定读同文件第 41 行 `SIDEBAR_WORKBENCH_HINT`（#1522 / #1523）。不再手抄侧栏清单或把它写成不进工作区；权限和备课特例见 `contracts/sidebar-session.md` §2。edu_query 系列按老师本人票调 edu 只读查询，清单是 edu 登记表现拉的，edu 加查询不用改 Pico（edu-core#5147）。

```text
现行原则（2026-09-28 · #1090）：
- 办公天花板 = 隔离工作区成熟办公库 + 上游 Pi 内建 read/write/edit/bash
- generate_docx/pptx/xlsx_document / sandbox_pptx_lib / inspect / verify / edit / render = 已从网关拆除，不是 EXTENDED 别名
- generate_html_document / generate_image / generate_diagram = 常驻 CORE（业主 2026-12-15）
- publish_* = EXTENDED 失败关闭，不进默认 CORE
- 禁宿主 shell / 未登记 MCP / 自研 tool_search。「禁 bash / 任意 FS」SUPERSEDED（箱内打开）
- 工作区容器全出网（禁内网/宿主/元数据）；密钥不进容器
- pico-api 内 AST/import jail 已删。sandbox_workspace_exec 已退出网关
```

下列为 **历史累加说明**（v1–v10），不是现行 CORE 抄本。

v1 曾增加：skill_instruction 注入、近 N 条 user/assistant history 文本、skill_snapshot 工具交并集。  
v2（#507）：DeepSeek 官方 `web_search` 转发 + 网关 `web_fetch`（SSRF 拒绝内网/metadata/管理域）。仍禁 bash / 任意 FS / 浏览器代登。  
v3（#608）：改已有 `.docx`/`.pptx` 走 PyPI `python-docx` / `python-pptx` 薄适配（禁止 `generate_*` 另造冒充改原件）。出图曾接 SiliconFlow（**业主 2026-08-27 已否决 · 废路径**；现只待智谱 glm-image）。侧栏进 Pi。  
v10（#857）：侧栏能读办公/PDF 正文；像素仍不进脑。旧 `.doc/.ppt/.xls` 人话另存。**其中「侧栏天花板固定读+网、禁 generate/出图」一句曾被 #905（`af0c431b`）推翻为「同一套 CORE 手」；11-11 按 edu-core#5324 收窄的学校业务手限制，已被 12-03 / 12-04 共用工具、按需进入工作区取代（#1522 / #1523），不作现行能力边界。** `inspect_document` 已随 #953 下架。侧栏 Pi 会话目录按 `school / membership / conversation` 分，SYSTEM 不带 day-use 柜（#975）。
v4（#646 T-GROK-PATH）：禁止把 Skill / Landing / 历史焊进 `prompt()`。短纪律进 Pi `SYSTEM.md`（通用，无场景 if）。`prompt()` 只留老师原文。工具白名单仍挂载，模型决定调不调。跑后门只认「声称交件却没落盘」，不认正文词表。  
v5（选型）：办公见 [`docs/ADR-OFFICE-DOC-PIPELINE.md`](./ADR-OFFICE-DOC-PIPELINE.md)。天花板已是隔离库，不是再加 inspect/render/edit 专用动词。禁桥内 bash、禁宿主机即兴 python-docx、禁 MCP 办公室栈。  
v11（#936/#938/#942）：`sandbox_office_lib` + `read_office_skill` + 已有文件 `artifact_id`。  
v12（#946）：`generate_*` 与 `sandbox_pptx_lib` 退出 CORE，留 EXTENDED 别名。DUTIES 本表不再手抄 CORE 名单。  
v6（#703 T-UNMASK-PI）：`prompt()` 可带 `images[]`；`models.json` 在 vision 模型上 `input: ["text","image"]`。仍禁 host bash / 任意 FS。spec 不是办公天花板。

## 禁止在桥内做

- host shell / 宿主任意文件系统（隔离工作区 Pi 内建工具已放开 · #1090 A）
- 未登记 MCP
- delivery_policy 全文复刻（只复用现有 `count_write_tool_successes` / min 门闩）
- 第二业务账本 / 第二 OS
- 无 live 冒烟强制切主
- 密钥写入日志 / Issue
- 删除 `pi_runtime.py`（回滚必须保留）
- **Pico 自研 PDF 阅读核**（抽文/OCR/渲页焊进 chat user 冒充已读）。附件进工作区、模型自检 = 允许（#1090 B）
- **办公投影器当能力核**（摘录/spec 条目墙当天花板）
- **交件监工**（force_agent / min_artifacts 词表 / 焊「必须交 N 个文件」）
- **硬帽截窗**（把 Pi/模型窗口用 Pico reserve/步数截短）。历史交官方 compaction（#1090 D）
