# Contract: usage export (Pico meter → edu-core)

```
STATUS: FROZEN
VERSION: 1.0
DATE: 2026-08-29
OWNER: Pico meters · edu-core bills
SCHEMA: packages/contracts/schemas/usage-export.schema.json
PARENT: docs/USAGE-LEDGER.md
```

## Split

| Pico (this contract) | edu-core (not this repo) |
|----------------------|--------------------------|
| Unique usage meter: who / school / kind / model / tokens · derived `points` | Wallet, debit, invoices (same `points` number, no second conversion) |
| Honest `tokens_unknown` / `estimated` | Rate table, 点, SKU |
| Pull API below | Pull on a schedule; never a second AI run ledger |

Pico **must not** grow price/currency/wallet columns. edu **must not** persist a parallel Task/Run tree for product AI.  
Provider traffic for billable chat/image **must** go through **New API** (Pico does not open a second vendor SDK as the product brain). edu **must not** attach its own model-provider bill for the same Pico turns. This repo does not implement edu-core.

`points` on each event is Pico's already-converted meter (three decimals). edu debits that number as-is. **Do not multiply again.** null `points` is unknown, not zero. Conversion lives only in Pico (`points_meter.py` + `config/channel-rates.json`). **Token columns:** `prompt_tokens` is full input (cache reads included); `completion_tokens` is output; `total_tokens` is the provider total. `extra.cached_tokens` is a subset of prompt, not a second input pile. **Which conversion:** 积分 = 渠道成本(元) × 2.5 × 1000（1 元 = 1000 积分）. Cost comes from the channel price tag × tokens (or per-image / per-search-call). Unpriced channel is locked, not billed as zero. Reasoning is already in output. Export must not include rate / scale / formula / money fields. Teacher-facing Pico JSON omits token columns. Composer 预计 covers the resident package (this conversation's last priced bill, else a floor) so it is the same order of magnitude as 实际.

## Event (one row)

Same shape as `GET /v1/usage/events` plus `schema: pico.usage.v1`.

| Field | Notes |
|-------|--------|
| `kind` | `llm` \| `search` \| `sandbox` \| `image` \| `api` \| `other` |
| `model` | **Backend** model id (`gpt-5.6-sol`, `gemini-…-image`). Not `pico-fast`. |
| `prompt_tokens` / `completion_tokens` / `total_tokens` | Integers or `null`. Prompt is full input (includes cache reads). |
| `tokens_unknown` | Provider did not return usage (agent/Pi often). **Do not treat as zero.** |
| `estimated` | Always `false` after scrub. Pico no longer writes char/4. **Do not bill.** |
| `extra.ui_model` | Lane alias `pico-fast` / `pico-deep` when applicable |
| `extra.cached_tokens` / `extra.cache_write_tokens` / `extra.reasoning_tokens` | Optional ops fields. Cache read is a subset of prompt. Reasoning is a subset of completion. |
| `extra.bill_to` | `member` (default), `school`, or `personal`. Payer routing for edu wallets. Not a money field. `school` only when the token has `ai:school-run`. `personal` (pico#1331「我的接口」: teacher's own OpenAI-compatible endpoint; sealed since pico#1349, not written while `SEALED`) always carries `points="0.000"` — nothing to debit either wallet, edu needs no special-case. Missing on old rows → treat as `member`. |
| `points` | String `N.NNN` or `null`. Cost × 2.5 × 1000. **edu debits this as-is.** Do not rescale. Debit the **school** wallet when `extra.bill_to=school`; otherwise the membership wallet. |
| `billing` | Always `false` |

No `price` / `currency` / `cost` / `charge` / `amount`.

## Pull

```
GET /v1/internal/usage/export
Authorization: Bearer <PICO_HOOK_SERVICE_TOKEN>
```

Query: `school_id` · `kind` · `since` (ISO-8601) · `after_id` · `limit` (1–1000, default 200).

Only events without `run_id`, or whose `RunRow.status` is `succeeded`, `failed`,
`cancelled` or `paused`, are released. A running run's events wait for its terminal
state (paused is also visible); it does not hold back other runs or teachers.
Run state is read from `RunRow`, never copied into a second ledger.

Order: `release_at ASC, id ASC`, where `release_at = max(event.created_at, run.ended_at)`
(and `created_at` for events without a run or with no `ended_at`). `since` filters
this release key inclusively; `after_id` anchors at the event's current release key
and id, exclusively. A legacy `after_id` without `since` anchors at the original
`created_at` and id instead. Continue paging with the full `next` cursor.
For a cursor with saved `since` whose anchor
has moved forward (including after pause/resume), continue from that saved boundary to include
intervening events; this may replay the moved anchor. `next` is `{ after_id, since: release_at }` or `null`.
The event's `created_at` field stays its original creation time. Continuing from
an old cursor, or from the last event's `created_at` plus id on a final page, can
re-emit events during the switch; edu deduplicates by Pico event id. A paused run
is visible immediately; when resumed to running its events wait again, then
reappear with the same ids on completion.

A `failed` run exports **all** its events (including search/image/sandbox calls
written while running) with `points="0.000"`. Raw provider tokens and LLM
`extra.status="failed"` / error details remain for cost reconciliation. Teacher
stop (`cancelled`) and cap pause (`paused`) keep their existing usage-based points
(#1158); succeeded, personal-endpoint and unsuccessful-tool pricing are unchanged.
There is no release delay, negative event or refund flow. Fields and formats stay
the same; edu continues debiting exported points as-is.

## Phase 3

edu implements the wallet client. Pico does not push, does not store a balance, does not write edu-cloud. Pico attaches derived `points`; edu must not keep a second conversion.
