# Contract: edu sidebar session

```
STATUS: BINDING for Pico · REQUIREMENT for edu-core
VERSION: 1.0 (2026-09-09 · #975 T-SIDEBAR-WIRE)
OWNER_PICO: juanwan99/pico
OWNER_SCHOOL: juanwan99/edu-core (not implemented in this repo)
UPSTREAM DESIGN: edu-core#604 (壳级 Pico 拟议层 · 2026-08-15 业主锁) · edu-core#829 (人看到的 = AI 看到的 · AI 权 = 人权) · edu-core#833 (会话跟人走，手跟页走)
```

## 0. One sentence

The sidebar is the same Pico as the workbench (same true Pi, same ledger and
shared capabilities; see §2.4), embedded next to a school page. It sees only **this teacher,
this page, this conversation**, and can **propose** changes to the left page
that the school executes after the teacher confirms.

## 1. Request shape (edu → `POST /v1/chat/completions`)

| Part | Requirement | Why |
|------|-------------|-----|
| `Authorization` | edu-minted JWT; `school_id` / `membership_id` come from claims only | AI 权 = 人权 |
| `messages[0].role=system` | contains the marker `附属，不是用户要求` and the page short profile as JSON (`{"page": {"title": …, "table"?: …, "affordances"?: […]}}`) | Pico recognises a sidebar turn by this marker, nothing else |
| `X-Conversation-Id` | **required** and **stable**; its lifetime is edu's call (today: one per teacher per browser tab, kept in sessionStorage, renewed only on 新对话 / logout / 换校 — edu-core#833 「会话跟人走，手跟页走」). Pico never generates one. | Pi memory lives in a session file keyed by `school / membership / conversation`. Pico does **not** replay `messages[]` history on the Pi path. |
| `model` | any allowed id; a sidebar turn that is not json_only always runs on Pi | the hands are not a side effect of the SKU string |
| `allowed_tools` | ignored for sidebar turns: Pico uses the shared tool source in §2.4 | #1522 / #1523 |
| `affordances[]` | optional; in `metadata.affordances`, or in the system JSON (`affordances` / `page.affordances`), or in the json_only user JSON | see §3 |
| `"output":"json_only_no_files"` / `X-Pico-Output` | the one-shot propose contract (#577); unchanged by this document | |
| `reasoning_effort` | OpenAI-standard, per request. Explicit `"none"` / `"off"` on any Pi entry (sidebar or workbench) spawns `--thinking off`: Responses maps off → `none`; Gemini maps off → `none`, then the existing proxy sends `thinking_level: minimal` (its floor); DeepSeek uses its existing disabled wire. Absent = unchanged Pi lane default: sidebar / fast `--thinking low`, deep `--thinking high`; Responses minimal…xhigh still map to `medium`. A named level is the level Gemini and DeepSeek get, sidebar included; DeepSeek has no medium and runs it as `high` (`run.model` records `high`). Direct / json_only `none` retains the existing wire parameters (Responses `low`, Gemini `low`, DeepSeek disabled). This step does not change school defaults. | #1183 / #1619 |

## 2. What Pico guarantees on a sidebar turn

1. **No cabinet.** SYSTEM never carries this teacher's workbench day-use block (recent ledger titles). #761.
2. **No cross-teacher session.** Session dir is `school / membership / conversation`; two teachers on the same page-keyed conversation id never share a Pi session file.
3. **History semantics.** Pi path ignores `messages[]` beyond the last user turn; continuity comes from the session file above. If edu omits `X-Conversation-Id`, every turn is a fresh session (allowed, but the rail is then stateless).
4. **Shared capabilities** (#1522 / #1523): 侧栏与工作台共用工具（除 `ask_user`），另带学校业务手；真源是 `services/orchestrator/pico_orchestrator/edu_sidebar.py:51` 的 `EDU_SIDEBAR_DEFAULT_TOOLS` / `EDU_SIDEBAR_ALLOWED_TOOLS`，用法见同文件第 41 行 `SIDEBAR_WORKBENCH_HINT`。需要文件 / 脚本 / 办公环境时，调用 `enter_workspace` 进入隔离工作区，Pi 内建 read/write/edit/bash 在工作区内使用；入口是否提供由现有执行环境决定（`services/orchestrator/pico_orchestrator/true_pi/runtime.py:517`）。学校数据经 `edu_query` 以老师本人权限只读（`services/orchestrator/pico_orchestrator/edu_agent_tools.py`），改左页走 §2.5 提案，不因能力大小把老师赶去工作台。11-11 原话「侧栏只挂 edu 发来的业务工具，浏览器沙箱 / 办公只留工作台」（edu-core#5324 / agent-policy#272）已被 12-03 / 12-04 放开取代（#1522）。Attachments arrive as text in the turn (edu inlines them) plus `workspace_read_file` by Pico file id; images ride the turn as images. **Not** `ask_user`: the rail streams `content` only and has no way to show or answer a parked choice, so a question is the turn's reply and the teacher's next turn answers it (edu-core#3728). Thinking follows §1 (default low; explicit none/off disables it); tool progress rides `content` so the rail can show it.
4b. **Lesson-prep box** (edu-core#5685, owner 11-15「需要有深度能力的ai」「可以」): the one exception to 4. A marked, non-json_only turn whose ticket `entry` is in `SIDEBAR_BOX_ENTRIES` (`sidebar.lesson-chat`) runs in the workspace box with Pi's own bash / read / write / edit and **no** Pico hands (no edu tools, no office, no web, no `ask_user`; the bridge registers none). Needs `X-Conversation-Id` (400 `conversation_required`) and the runner (503 `runner.unavailable`). Files come **in the request**: file parts of the last user message (`{"type":"file","file":{"filename","file_data":"data:…;base64,…"}}`) land in `/workspace/attachments/<filename>`; not via `/v1/files`. The workspace persists per conversation, so send a fresh conversation id when the files are a fresh start. Stream: the work (tool step lines, talk between calls) rides top-level `pico_progress` (a text piece; step lines are wrapped in newlines), `content` carries only the final answer. Thinking is not forced off (it rides `reasoning_content`). New / changed files under `outputs/` land as Pico files like the workbench: `GET /v1/artifacts?conversation_id=…`, then `DELETE` the same conversation when taken. Bill and entry come from the ticket as usual.
5. **Left-page hand.** When `affordances[]` is present: one extra tool `propose_page_mutation` (contracts/tools.md §4.7). Otherwise the model has no way to touch the left page and must say so — Pico puts that sentence in SYSTEM (`SIDEBAR_NO_HANDS_HINT`): no JSON / `affordanceId` / 「请确认」 in prose pretending to be a proposal.

## 3. Mutations envelope (Pico → edu)

Whenever the request carried `affordances[]`, the response has a **top-level**
field, present even when empty:

```json
{
  "id": "chatcmpl-…",
  "choices": [{ "message": { "role": "assistant", "content": "已拟好两处改动，请点对话下方的「确认执行」。" } }],
  "pico_mutations": [
    { "affordanceId": "input:lesson:l1:weekly", "params": { "weekly_lessons": 5 },
      "label": "英语 周课时", "tier": "work", "status": "staged" }
  ]
}
```

- Streaming: the same field rides the final `finish_reason:"stop"` chunk (next to `usage`).
- `affordanceId` is always one of the request's ids; anything else (including catalog command ids like `home.draft.grey`) is rejected with `page.affordance_unknown`. `params` is opaque to Pico. `tier` is copied from the affordance (`work` default, `final` for 回写/进绿/授权 — edu keeps them in separate confirm packs, edu-core#604 §5.3).
- Affordance `direct: true` = edu runs it on arrival, no confirm card (跳页 `shell.nav`, 制卡调版面). Pico's note / progress for it never ask the teacher to confirm (edu-core#5138).
- The human `content` stays human: no JSON blob for the shell to parse.
- Pico also writes one ChangeProposal ledger row (`status=proposed`) per turn with mutations — the audit trail (contracts/change-handoff.md). Confirm/execute is the school's; Pico writes nothing to the school.

edu must: show the confirm card from `pico_mutations`, run its own commands after confirm, and **not** take `content` prose as instructions.

## 3c. Page actions during the turn (edu-core#11560)

Hands marked `receipt: true` run on the open page while the turn is still going. The stream carries a top-level

```json
{ "pico_page_action": { "run_id": "…", "action_id": "…", "actions": [{ "command": "…", "object": "…", "summary": "…", "idempotency_key": "…", "params": {} }] } }
```

with the same action shape as `pico_proposal_call`. edu checks and stamps the actions as usual, runs them, and answers as the same teacher within 45 s:

`POST /v1/runs/{run_id}/page-result` `{ "action_id", "results": [{ "idempotency_key", "done": bool, "text"?: ≤16,000 }], "image_png_base64"?: PNG or JPEG, ≤4,000,000 chars }`

One result per action, refused ones included (`done: false` and why). An action that brings up another screen (next page, filter, another range) carries that screen in `text`, so the model answers in this turn. `404` not this teacher's run; `409` nobody is waiting any more. These actions never appear in the final `pico_mutations` / `pico_proposal_call`. Requests that do not stream must not mark `receipt`.

## 3b. Stream status fields

Failure metadata is carried on the SSE chunk that contains the existing human
error text. The text is unchanged, so old clients continue to render the same
message. A failed stream has:

```json
{"pico_error":{"code":"upstream_timeout","retryable":true,"owner":"model_upstream"}}
```

`pico_error.code` uses the same `_failure_code` classification as the
non-stream error body. When the run has a registered `FAIL_CODES` code, its
`retryable` and `owner` values take precedence. `retryable` tells the caller
whether sending the same turn again may help. `owner` identifies the failure
side, such as `model_upstream`, `budget_limit`, `tool`, `input`, or
`teacher_cancel`. Cancellation and client disconnects do not emit
`pico_error`.

When the shared retry layer retries a request or switches to a backup model
before the first token, the stream carries a status frame:

```json
{"pico_retry":{"attempt":2,"wait_s":2.0}}
```

`attempt` starts at 2. `wait_s` is the delay returned by `pause()` for that
attempt, including `0.0` for an immediate backup switch. The `pico_retry`
payload contains only these two fields and its chunk has an empty `delta`.
Each run's notices are isolated to its own stream.

On direct streams, each scheduled retry or switch produces exactly one frame
in attempt order, even if the last attempt fails or returns no text. All such
frames precede the first answer text, any `pico_error`, the finish chunk and
`[DONE]`. A first-attempt success has no retry frames. Once text has started,
Pico neither retries nor emits further retry frames. Existing clients may
ignore both top-level fields.

## 4. Left-page table reads

`page.table` is a 16×12 viewport, not the table. Pico has no window hand for the
left-page web table (contracts/sidebar-table-window.md v1.1). Until the school
ships a paging hand, the model fills only from seen cells + empty columns and
says the table is not fully read.

## 5. Out of scope

- Page-level memory (edu-core#498 L4) — later stage.
- Pico directly executing left-page mutations or writing school data. School data is read through `edu_query` as the teacher (read-only); the school catalog / `edu_run_pack` tools were withdrawn (#1813). Left-page proposals still follow §2.5 and §3.
- A second proposal object: `pico_propose_change` is legacy (hosted/Kimi, `/v1/tools/invoke`), not on the true-Pi gateway.
- Rebuilding the json_only propose path — unchanged in this stage.
