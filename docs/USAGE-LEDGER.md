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
> 老师在工作台每条回复末尾看这一轮的实际 token。没有用量的显示「1 次」。
> **禁止** 定价、人民币、套餐、扣款、支付、发票、点池/余额列。本表与 API **不得** 出现 `price` / `currency` / `cost` / `charge` / `billing` 列。  
> edu-core 只拉 [用量导出](./contracts/usage-export.md)，按 `extra.bill_to` 区分个人、学校和老师自有接口。

## 0. 统一上游 = New API（防偏）

```text
渠道 / 密钥 / 轮询 / 账号管理  →  New API
模型调用（聊天 · 以后要计费的 LLM）→  只打 New API
产品用量账（谁/校/kind/模型/token）     →  Pico usage_events
每日上限                                 →  edu-core 按人设置，Pico 开轮前查账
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
| `model` | string \| null | **后端**模型 id（`deepseek-flash` 等）。禁止把 `pico-fast` 当计费型号 |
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

导出把 `extra.cached_tokens` 提到外层。命中的缓存已含在输入中，推理已含在输出中。失败和取消都保留实际用量。老师可以看到自己的 token，单价和公式不外露。

`config/channel-rates.json` 只用于渠道成本和未标价渠道禁用。老师自有接口（#1349 已封存）走 `personal_provider_scope` 时，模型行标记 `bill_to=personal`，保留实际用量，不占学校给的个人上限。

---

## 3. kind

| kind | 谁 emit |
|------|---------|
| `llm` | pico-api：`openai_compat` / `run_service` 终态。优先提供方 usage |
| `search` | gateway `web_search` / `web_fetch` |
| `sandbox` | preview / HTML 写入 / browser |
| `image` | 仅历史出图记录（#2044 已停用，保留旧价签）。使用 `usageMetadata` 返回的 token；没有时留空 |
| `api` | edu-core Docling 入库 `POST /v1/kb/ingest` 成功/明确失败：`source=kb_ingest`，token 全 null + unknown。幂等键 `kb_ingest:{school_id}:{item_kind}:{item_id}:{content_sha}`；kind 来自 body，`item_id` 来自 body（edu 原件 id）；缺 item id 时该槽用内容 SHA-256。文件按解码字节、文本按 UTF-8（解码失败按原始 base64）取哈希，不含 attempt。同内容不同 `item_id` 各记一行。`bill_to` 只认 JWT scopes；未返回 token 的调用记一次 |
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
| GET | `/v1/usage/summary` | 按北京日 × kind × `bill_to` 汇总 `event_count`、`calls`、`total_tokens` |
| GET | `/v1/usage/school-month?month=YYYY-MM` | **仅 `ai:admin`**：本校北京月按账号 × `bill_to` × kind，`prompt/completion/total_tokens`（只加已知行）、`unknown_count`、`event_count`、`calls`；edu 用量页读这个。另带 `entries`：同月按入口 `event_count` / `calls` / `total_tokens` |
| GET | `/v1/usage/events` | 明细列表；可筛 `kind`、`day`、`membership_id`、`status`（`succeeded` / `failed` / `cancelled`，按 `extra.status`，无则算成功；别的值 400 `usage.bad_status`） |
| GET | `/v1/usage/events/{id}` | 单条明细（跨账号 404） |
| GET | `/v1/usage` | 极简「我的用量」HTML（只读 · 非运营后台） |
| GET | `/v1/usage/tokens?run_id=` | 本轮 `total_tokens`，阶段为 live、pending 或 settled |
| POST | `/v1/internal/usage/record` | DSH 按 call_id 幂等记账，需服务令牌 |
| GET | `/v1/internal/usage/allowance` | DSH 取今日已用和学校上限，需服务令牌 |
| GET | `/v1/internal/usage/export` | **edu 拉数**：`PICO_HOOK_SERVICE_TOKEN` · 见 [usage-export.md](./contracts/usage-export.md) |

查询参数：`kind` · `day=YYYY-MM-DD`（北京日）· `limit` · `offset` · `membership_id`（仅 admin 且必须同校）。

**入口（edu-core#5288）：** `extra.entry` = edu 票上的 `<定位>.<来源>`（定位 `workbench` / `sidebar` / `brain` / `exam`），由验票时记进本请求上下文、工具调用随 bind 带；LibreChat 代理来的记 `workbench.web`，Pico 自动任务 `workbench.automation`；外部委托票缺 `entry` / `bill`、格式不对，或 `bill` 与 scopes 对不上，验票时直接 401 `auth.invalid`（`app/auth.py` `_require_entry_and_bill`），请求不执行、不入账；`unknown` 只会出现在历史行和没有委托票的内部路径。调用方 `extra` 写的不算。业主今日用量和 `school-month` 都带 `entries`；现网 `scripts/pico-usage-by-entry.py --hours 24` 按入口出数。

**学校账也是老师的用量（edu-core#4350）：** 汇总和明细列出本人所有行，`bill_to=school`（学校付）、`member`（本人）分开标；只有额度门（§9）只算 `member`。日界、月界一律北京时间（Asia/Shanghai），与额度门同一天。

**调用数 `calls`：** 一轮聊天一行，`extra.calls` = 这轮里上游实际回了 2xx 的请求数（沙盒路径在 run 代理 / llm-pass 计，直连路径在建流处计，`hosted` 在 `call_once` 计），等于 New API 那边的日志条数；按次行（如提取答案）记了 `extra.calls` 就按 `max(1, calls)`，没记的旧行算 1。`usage-reconcile.py` 对网关时，窗口两头默认挪到没有请求在跑的空当（`window.asked` / `snapped_to_quiet` 写明），不把一轮切成两半；`--no-snap` 照原样切。

响应无金额字段，`billing: false`。老师可查本人的 token 明细。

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

edu 票的 `allowance_tokens_today` 是个人当天整数上限。工作台网页代理换成本人后向学校取同一字段，学校不可用时返回原错误。定时自动化暂不检查每日上限。

单次运行另受 `PICO_RUN_MAX_TOTAL_TOKENS` 限制，默认 10,000,000，0 关闭。暂停继续沿用已消耗的 token。

| 规则 | 值 |
|------|----|
| 日界 | Asia/Shanghai 00:00（`shanghai_day_bounds_utc`） |
| 计入 | 本人 `bill_to=member` 的今日行；学校付的行不算个人额度 |
| 算法 | 一条 SQL 加总已记录的 `total_tokens`。失败和取消照算，空值跳过 |
| 拒绝 | 已用 ≥ 上限（包括上限 0）时，聊天、建任务、新建重试返回 403 `tokens.exhausted`。已在跑的继续，重复重试返回原运行 |
| 老师面 | 「今天的 AI 用量到上限了，明天 0 点恢复；急用请找学校管理员调高。」 |
| 不拦 | 票无上限、学校返回 null 或本轮走老师自有接口 |
| 开关 | `feat:kb` `feat:rerank` `feat:image` `feat:deep` `feat:office`。token 里一个 `feat:*` 都没有 = 全开；有任一 = 白名单 |
| 关掉的功能 | 网关 `feature.off` 一句「该功能未开启，可在设置里开启」；`pico-deep` 403；`/v1/kb/search` 403 |

**知识库计什么（不耗 token/费用即免费）：**

| 动作 | 记账 | 价签 |
|------|------|------|
| 只检索（hybrid，无精排） | 不记行 | 免费 |
| 精排 `rerank-pro` | `kind=search`，`source=kb_rerank`，记 New API 返回的 token | `new-api:zhipu:rerank-pro` |
| 入库 | `kind=api`，`model=kb-ingest-file`，进索引时 `extra.ok=true`，无 token 记一次 | `new-api:zhipu:kb-ingest-file` |
| `feat:rerank` 关 | 跳过精排，走免费路径，`rerank_skip=feature_off` | — |

Meili 自己打嵌入，Pico 看不到 token，入库只记调用次数。克隆文件（同 `content_sha`）仍各记一行——去重的根在 edu 重复推送。
