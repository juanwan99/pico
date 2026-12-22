# USAGE-LEDGER · 用量账本合同（统计/管理 · 不做钱）

```
DOC: docs/USAGE-LEDGER.md
STATUS: BINDING · T-USAGE-LEDGER (#506) · edu export 2026-08-29
REPO: juanwan99/pico ONLY
NOT: billing · price · currency · payment · packages · auto-debit · wallets · 点
NOT: LibreChat TokenUsage UI · Task/Run/Event 运行账本
EDU: docs/contracts/usage-export.md（edu-core 拉干净行；钱在 edu）
```

> **一本用量账，不是账单。** Pico 按账号记「谁、哪校、哪次任务、哪个**后端模型**、多少 token（或诚实缺）。  
> 老师看见的**积分**是同一本账的派生（服务端换算，三位小数），不是第二套账、不是点池。  
> **禁止** 定价、人民币、套餐、扣款、支付、发票、点池/余额列。本表与 API **不得** 出现 `price` / `currency` / `cost` / `charge` / `billing` 列。  
> **edu-core：** 只拉 [`docs/contracts/usage-export.md`](./contracts/usage-export.md) 上的 `points` 数字扣点；禁止再乘。`extra.bill_to=school` 扣学校额度，`extra.bill_to=personal`（pico#1331「我的接口」：走老师自带的 OpenAI 兼容接口）不扣任何额度（`points` 恒 0），否则扣该 `membership_id`。钱包仍在 edu。本仓不写 edu。

## 0. 统一上游 = New API（防偏）

```text
渠道 / 密钥 / 轮询 / 账号管理  →  New API
模型调用（聊天 · 出图 · 以后要计费的 LLM）→  只打 New API
产品用量账（谁/校/kind/模型/token）     →  Pico usage_events
人包积分                                 →  同一本账派生
钱 / 钱包 / 扣点                         →  edu-core 只认 export.points
```

禁止：Pico 直连厂牌再造核；Pico 自建点池/余额；edu 另接一套模型调用当第二账；Pico 自建检索/embedding 核。槽位名 `DEEPSEEK_*` 不是「现网是 DeepSeek」。

与现有概念的边界：

| 概念 | 位置 | 用途 |
|------|------|------|
| **用量账本（本文件）** | `usage_events` · pico-api | 跨 Run 的产品用量统计 |
| Task / Run / Event | `services/api/app/db.py` | 一次办事的运行账本（步骤/产物） |
| LibreChat TokenUsage | `apps/librechat` UI | 会话气泡估算展示 · **不是** 本账 |

---

## 1. 不做钱（硬约束）

```text
统一计量 = 统计 / 管理
不做：价格、币种、支付、套餐、自动扣费、发票
schema 与 JSON 合同禁止 money 字段
写入 extra_json 时剥掉 price/currency/cost/charge/amount/billing/payment/package/debit
```

---

## 2. 字段表（`usage_events`）

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | string UUID | 行主键 |
| `school_id` | string | 租户/学校 |
| `membership_id` | string | 账号（成员） |
| `kind` | string | 见 §3 |
| `model` | string \| null | **后端**模型 id（`gpt-5.6-sol` / 出图模型）。禁止把 `pico-fast` 当计费型号 |
| `prompt_tokens` | int \| null | 输入 token；未知则 null |
| `completion_tokens` | int \| null | 输出 token；未知则 null |
| `total_tokens` | int \| null | 合计；未知则 null |
| `tokens_unknown` | 0/1 | **诚实缺**：提供方未回 usage。**禁止当 0 计费** |
| `estimated` | 0/1 | **不再写入 1。** 历史 char/4 启动时 scrub 成 0 + unknown |
| `task_id` | string \| null | 关联 Task（运行账本） |
| `run_id` | string \| null | 关联 Run |
| `source` | string | 写入点：`openai_compat` / `run_service` / 后续卡 |
| `extra_json` | object | 非钱元数据（时长、查询次数、`bill_to`=`member`\|`school`\|`personal`、`entry`） |
| `idempotency_key` | string unique | 失败重试不重复记账 |
| `created_at` | datetime UTC | 记账时间 |

**没有** `price` / `currency` / `cost` / `charge` / `amount` / `billing` 列。

Token 规则：

- 有提供方 usage（Responses `response.completed` / chat `include_usage` / **真 Pi** `agent_end.messages[].usage` 与 compaction usage）→ 记整数，`estimated=0`。
- 无 usage → 三字段 null 且 `tokens_unknown=1`。**禁止**用用户可见正文做 char/4 冒充 token。
- **禁止写入 `estimated=1`。** 历史 char/4 行在启动时 scrub 成 unknown（§8）。
- `extra.ui_model` = 档位；`extra.cached_tokens` / `extra.cache_write_tokens` / `extra.reasoning_tokens` 可选。`prompt_tokens` 必须是**完整输入**（含 cache 命中）；提供方把 cache 从 prompt 拆出去时，写入路径要把 cache 加回 prompt，列不能混。reasoning 是输出的子集，不另加一遍。导出给 edu，老师面不回 token。
- 禁止用 `0` 假装「没用量」。
- `model` 禁止长期留 `pico-fast` / `pico-deep`；档位只进 `extra.ui_model`。
- **禁止**把 Pi `cost`、倍率、公式写入账本或 extra。

**积分（派生 · 业主 2026-09-03，统一价 2026-10-16 pico#1315）：** 读路径附加 `points`（`N.NNN` 或 `null`）。换算**只**在 `app/points_meter.py` + `config/channel-rates.json`。表上**不增加**人民币列。token 列仍是提供方桶。

```text
对话模型 token（不分模型、不分快速/深度）：
  售价 = 新输入×5 + 缓存命中×0.5 + 缓存写入×5 + 输出×10   # 元/百万 token，teacher_rate
  深度模式「想」的 token 已在输出里（reasoning ⊂ completion），不另加倍率
出图 / 检索 / 按次：
  成本 = 该渠道价签 × 张数或次数（出图有 usageMetadata 时按价签 token）
  售价 = 成本 × 2.5
积分 = 售价(元) × 100     # 1 元 = 100 积分
```

价签按 **渠道×模型**（同一模型不同渠道必须各有一条），记的是真实成本，统一价不改它。无价签 → 该渠道锁死，不准调用（对话模型也一样，统一价不放行没价签的模型）。钱/钱包在 edu-core；edu 拉 export 的 `points` **禁止再乘**。Pico 不做充值/支付/余额。`pico-fast`/`pico-deep` 是档位不是计费型号。出图优先用提供方 `usageMetadata`；没有则用价签的 `per_image_yuan`。unknown 且无按次价签 → `points=null`（不是 0）。老师面只见积分，禁止 token / 公式。每一轮钉在该条回复末尾：有积分显示「实际」。

**个人接口零积分（pico#1331「我的接口」；已封存 pico#1349，业主 10-18 下线，`model_endpoint.SEALED` 打开前不会再出现 `personal`）：** 老师在「设置 → 我的接口」填自己的 OpenAI 兼容地址/密钥后，该轮 `kind=llm` 仍按正常规则记 token（诚实账），但 `extra.bill_to="personal"` 时 `milli_from_row` 直接短路返回 `0`——不进统一价公式、不扣积分，因为这轮模型调用的钱已经由老师自己的服务商收了。这个 tag **只在 `openai_compat.py` 明确拿到 `personal_provider_scope` 配置时写**，从不由别处推断；按次功能（`search`/`kb`/`image`/`sandbox`）永远不带这个 tag，继续正常扣积分——「我的接口」只换模型调用那一刀，不是免费额度。

---

## 3. kind

| kind | 谁 emit |
|------|---------|
| `llm` | pico-api：`openai_compat` / `run_service` 终态。优先提供方 usage |
| `search` | gateway `web_search` / `web_fetch` |
| `sandbox` | preview / HTML 写入 / browser |
| `image` | `generate_image`（New API Gemini）。优先 `usageMetadata` token；没有则按张 `per_image_yuan` |
| `api` | edu-core Docling 入库 `POST /v1/kb/ingest` 成功/明确失败：`source=kb_ingest`，token 全 null + unknown。幂等键 `kb_ingest:{school_id}:{item_kind}:{item_id}:{content_sha}`；kind 来自 body，`item_id` 来自 body（edu 原件 id）；缺 item id 时该槽用内容 SHA-256。文件按解码字节、文本按 UTF-8（解码失败按原始 base64）取哈希，不含 attempt。同内容不同 `item_id` 各记一行。`bill_to` 只认 JWT scopes；无价签 `points=null` |
| `other` | 预留 |

非法 kind 拒绝写入（fail-closed）。

---

## 4. 本卡 llm 写入点

主路径（LibreChat → `/v1/chat/completions`）在 `_finalize_run` **commit 之后** 记账。  
REST `/v1/tasks` 在 `_execute_run` **commit 之后** 记账。

- 幂等键：`llm:{run_id}`（一轮 chat/run 一条 llm；多步若 Pi 回了分次 usage 则累加后再记）。
- 优先用编排层 `token_usage`（Responses / chat.completions native）。
- 提供方未回 usage：**记 unknown**，不要用 prompt+completion 字符估数当默认（估数会让 edu 收到 prompt_tokens=1 这种脏数）。
- **失败可重试、不得打断 Run**：写入吞掉异常；SQLite lock 最多 5 次；重复 `idempotency_key` 视为成功。
- **没成功的轮也记一行（edu-core#5295）**：终态不是 succeeded 的 llm 行带 `extra.status`（`failed` / `cancelled`）；`failed` 再带 `error_code`（`upstream_timeout` / `upstream_overloaded` / `empty_output` / `upstream_error`，与回给调用方的 `error.code` 同一判法）、`http_status`（504 / 503 / 502）、`error`（原文前 200 字，老师面不给）。没 `status` 的行 = 成功（含 11-12 之前的旧行）。

true_pi / hosted Pi **不另开第二账本**：走上述终态钩子。真 Pi 本轮用量只从 `agent_end.messages[].usage` 与 `compaction_end` 入账；**禁止**对 `message_update` 累计值逐条加，**禁止**把会话 jsonl / `get_session_stats` 当本轮。Pi `cost` 剥掉。提供方未回 usage 仍记 **诚实 unknown**。

LibreChat 气泡 TokenUsage **不是** 本账；老师壳 `chat.completion` **不回** usage token 字段。

---

## 5. 搜索 / 沙箱如何 emit（给 #507 / #508）

后续卡 **只调适配函数**，不要自建表、不要写钱字段。

```python
from app.usage_ledger import record_usage_event

# --- #507 搜索：每次 web_search / web_fetch 成功或明确失败后 ---
await record_usage_event(
    school_id=principal.school_id,
    membership_id=principal.membership_id,
    kind="search",
    task_id=task_id,
    run_id=run_id,
    source="web_search",  # 或 web_fetch
    extra={"provider": "deepseek", "tool": "web_search", "query_count": 1},
    idempotency_key=f"search:{run_id}:{tool_call_id}",
)

# --- #508 沙箱：看页 / 隔离写入（可计时长的预览）---
await record_usage_event(
    school_id=principal.school_id,
    membership_id=principal.membership_id,
    kind="sandbox",
    task_id=task_id,
    run_id=run_id,
    source="sandbox",
    extra={"duration_ms": 1234, "workspace_id": workspace_id, "artifact_id": artifact_id},
    idempotency_key=f"sandbox:{run_id}:{session_id}",
)
```

约定：

- `record_usage_event` 永不抛到主路径（与 llm 相同）。
- search/sandbox **不必**填 token 字段（保持 null + `tokens_unknown=1` 即可）。
- `extra` 只放工具/时长/次数；禁止单价与币种。
- 幂等键必须含 run 或 tool_call / session，便于重试。
- **#508 / #513：** `sandbox` 已 emit（不再是预留）。写入点：`sandbox_preview_inspect`（含 S2 光栅）、`generate_html_document` 预览落盘、可选 `sandbox_workspace_exec`。合同见 [`docs/SANDBOX-S1.md`](./SANDBOX-S1.md) · [`docs/SANDBOX-S2.md`](./SANDBOX-S2.md)。截图 `artifact_id` 可放进 extra；仍禁止钱字段。
- **#1052：** hybrid 检索记一行 `kind=search` · `source=kb_query_embed` · `model=embedding-3` · `tokens_unknown=1`。Meili 拥有查询嵌入 token，Pico 不编 0。`usage-reconcile.py` 按模型拆；嵌入不进头条 ok。

---

## 6. 只读查询 API

鉴权：`ai:read`（本人）或 `ai:admin`（同校其它成员）。**永远按 `principal.school_id` 隔离**；跨校不可见。

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/v1/usage/summary` | 按北京日 × kind × `bill_to` 汇总：`event_count`、`calls`、`points`（无 token） |
| GET | `/v1/usage/school-month?month=YYYY-MM` | **仅 `ai:admin`**：本校北京月按账号 × `bill_to` × kind，`prompt/completion/total_tokens`（只加已知行）、`unknown_count`、`event_count`、`calls`；edu 用量页读这个。另带 `entries`：同月按入口 `event_count` / `calls` / `total_tokens` |
| GET | `/v1/usage/events` | 明细列表；可筛 `kind`、`day`、`membership_id`、`status`（`succeeded` / `failed` / `cancelled`，按 `extra.status`，无则算成功；别的值 400 `usage.bad_status`） |
| GET | `/v1/usage/events/{id}` | 单条明细（跨账号 404） |
| GET | `/v1/usage` | 极简「我的用量」HTML（只读 · 非运营后台） |
| POST | `/v1/usage/points/quote` | 发任务 UX 预计积分（不写 token 列） |
| GET | `/v1/usage/points?run_id=` | 本轮停下后的实际积分或 pending |
| GET | `/v1/internal/usage/export` | **edu 拉数**：`PICO_HOOK_SERVICE_TOKEN` · 见 [usage-export.md](./contracts/usage-export.md) |

查询参数：`kind` · `day=YYYY-MM-DD`（北京日）· `limit` · `offset` · `membership_id`（仅 admin 且必须同校）。

**入口（edu-core#5288）：** `extra.entry` = edu 票上的 `<定位>.<来源>`（定位 `workbench` / `sidebar` / `brain` / `exam`），由验票时记进本请求上下文、工具调用随 bind 带；LibreChat 代理来的记 `workbench.web`，Pico 自动任务 `workbench.automation`；外部委托票缺 `entry` / `bill`、格式不对，或 `bill` 与 scopes 对不上，验票时直接 401 `auth.invalid`（`app/auth.py` `_require_entry_and_bill`），请求不执行、不入账；`unknown` 只会出现在历史行和没有委托票的内部路径。调用方 `extra` 写的不算。业主今日用量和 `school-month` 都带 `entries`；现网 `scripts/pico-usage-by-entry.py --hours 24` 按入口出数。

**学校账也是老师的用量（edu-core#4350）：** 汇总和明细列出本人所有行，`bill_to=school`（学校付）、`member`（本人）分开标；只有额度门（§9）只算 `member`。日界、月界一律北京时间（Asia/Shanghai），与额度门同一天。

**调用数 `calls`：** 一轮聊天一行，`extra.calls` = 这轮里上游实际回了 2xx 的请求数（沙盒路径在 run 代理 / llm-pass 计，直连路径在建流处计，`hosted` 在 `call_once` 计），等于 New API 那边的日志条数；按次行（如提取答案）记了 `extra.calls` 就按 `max(1, calls)`，没记的旧行算 1。`usage-reconcile.py` 对网关时，窗口两头默认挪到没有请求在跑的空当（`window.asked` / `snapped_to_quiet` 写明），不把一轮切成两半；`--no-snap` 照原样切。

响应 **无** 金额字段。`billing: false` 明示本账不是收费系统。老师 JSON **无** token 列；`school-month`（校管）和导出才有 token 列。

---

## 7. 验收对照

1. 一次聊天后，该账号至少 1 条 `kind=llm`（backend model + native token **或** `tokens_unknown`）。
2. 另一账号拉不到该明细。
3. schema 无 price/currency 收费列。
4. 本文写清 search/sandbox/image emit。
5. edu 导出无金额字段；`billing: false`。
6. 不在 Pico 实现点池。

---

## 8. 历史脏行（一次性 scrub）

业主令：假 token 不得留在账上。启动 `init_db` 对 sqlite 执行 `scrub_dirty_usage_events_sync`：

| 旧行 | 处理后 |
|------|--------|
| `estimated=1`（char/4） | token 三字段 null · `tokens_unknown=1` · `estimated=0` · `extra.scrubbed=estimated_char4` |
| `model` = `pico-fast` / `pico-deep` 等档位 | `extra.ui_model` 保留档位；有 `run.model` 的 `backend_model` 则回填，否则 `model=null`（不拿「今天的脑」去猜旧行） |

**不删行**（谁/何时/kind 仍在）。LibreChat 气泡 `usage` 只回原生提供方数字，缺则省略字段。

edu 拉数：主机 `.env` 的 `PICO_HOOK_SERVICE_TOKEN`（`prod-update.sh` 空则生成；值不进 GitHub）。

---

## 9. 额度门 + 功能开关（#1042 · 业主 2026-09-16）

```text
学校日发积分（不累计）+ 个人充值 → 钱包/发放/清零/充值 都在 edu
edu 签 JWT 时带：allowance_points_today（今日总可用上限，一个数）+ scopes 里的 feat:*（老师自选的开关）
Pico：开轮前用自己账本算「今日已用 + 本轮预计」≤ allowance → 够就跑，不够 403 points.exhausted
      不存余额、不发积分、不做充值。门闩，不是钱包。
```

`allowance_points_today` 是**今日总可用上限**：发行方计算的当前剩余 + 发行方已从 Pico 同步入账的今日个人扣分，**不是单纯的剩余额**。

Pico 每次开轮前用自身实时今日账本的 `used_millipoints_today + quote`（今日个人已用 + 本轮预计，换算到同一单位）与该上限比较；实时已用包含发行方拉账同步窗口内尚未同步入账的增量消费，因此同步窗口内的消费也自然计入额度门。

| 规则 | 值 |
|------|----|
| 日界 | Asia/Shanghai 00:00（`shanghai_day_bounds_utc`） |
| 计入 | 本人 `bill_to=member` 的今日行；学校付的行不算个人额度 |
| 预计 | `quote_millipoints_from_input_len`（驻留包 + 老师文字） |
| 拒绝 | 只在开轮前（`/v1/chat/completions`、`/v1/tasks`）；进行中的回答不掐 |
| 老师面 | 「今日积分已用完，明天 0 点恢复，或充值后再试。」 |
| 无 claim | 不设门（edu 未上线额度） |
| 开关 | `feat:kb` `feat:rerank` `feat:image` `feat:deep` `feat:office`。token 里一个 `feat:*` 都没有 = 全开；有任一 = 白名单 |
| 关掉的功能 | 网关 `feature.off` 一句「该功能未开启，可在设置里开启」；`pico-deep` 403；`/v1/kb/search` 403 |

**知识库计什么（不耗 token/费用即免费）：**

| 动作 | 记账 | 价签 |
|------|------|------|
| 只检索（hybrid，无精排） | 不记行 | 免费 |
| 精排 `rerank-pro` | `kind=search` `model=rerank-pro` `source=kb_rerank`，token 来自 New API 回的 usage | `new-api:zhipu:rerank-pro` ¥0.8/M（40 段一问 ≈ 12 积分） |
| 入库 | `kind=api` `model=kb-ingest-file`，`extra.ok` 只在真的进了索引才 true | `new-api:zhipu:kb-ingest-file` per_call ¥0.02（50 积分/文件）；失败不计价（`points=null`） |
| `feat:rerank` 关 | 跳过精排，走免费路径，`rerank_skip=feature_off` | — |

Meili 自己打嵌入，Pico 看不到 token，所以入库按文件不按 token。克隆文件（同 `content_sha`）仍各记一行——去重的根在 edu 重复推送。
