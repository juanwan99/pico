# Contract: usage export (Pico meter → edu-core)

```
STATUS: FROZEN
VERSION: 1.0
DATE: 2026-12-24
OWNER: Pico meters · edu-core bills
SCHEMA: packages/contracts/schemas/usage-export.schema.json
PARENT: docs/USAGE-LEDGER.md
```

## Split

| Pico (this contract) | edu-core (not this repo) |
|----------------------|--------------------------|
| One usage ledger per school, membership, kind and backend model | Per-person daily token limit |
| Provider counts or null, plus `estimated` | Count calls without usage once, with no token deduction |
| Pull API below | Pull on a schedule; never a second AI run ledger |

Pico **must not** grow price/currency/wallet columns. edu **must not** persist a parallel Task/Run tree for product AI.  
Provider traffic for billable chat/image **must** go through **New API** (Pico does not open a second vendor SDK as the product brain). edu **must not** attach its own model-provider bill for the same Pico turns. This repo does not implement edu-core.

Keep the provider counts as recorded. Cache hits are included in prompt and reasoning in completion. Do not add either twice. Teacher-facing usage includes token columns. Rate and formula fields stay private.

## Event (one row)

Same shape as `GET /v1/usage/events` plus `schema: pico.usage.v1`.

| Field | Notes |
|-------|--------|
| `kind` | `llm` \| `search` \| `sandbox` \| `image` \| `api` \| `other` |
| `model` | **Backend** model id (`gpt-5.6-sol`, `gemini-…-image`). Not `pico-fast`. |
| `prompt_tokens` / `cached_tokens` / `completion_tokens` / `total_tokens` | Integers or `null`. Prompt is full input, including cache hits. |
| `tokens_unknown` | Provider did not return usage (agent/Pi often). **Do not treat as zero.** |
| `estimated` | As stored. New estimates are rejected and recorded as unknown. |
| `extra.ui_model` | Lane alias `pico-fast` / `pico-deep` when applicable |
| `extra.cache_write_tokens` / `extra.reasoning_tokens` | Optional details. |
| `extra.bill_to` | `member` (default), `school`, or `personal` (teacher endpoint). Only member usage counts towards the daily limit. |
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

Failed, cancelled and paused runs retain all reported counts. A call with no usage keeps nulls and counts once. The release rules above apply regardless of how many tokens were reported.

## DSH service access

Both routes require the export service token.

- `POST /v1/internal/usage/record` accepts `call_id`, `school_id`, `membership_id`, `conversation_id`, `kind: "llm"`, `model`, the four nullable token counts, `entry`, `bill_to` and optional `field_id`. `field_id` is allowed only with `bill_to: "school"` and must be a lowercase UUID. Use a unique call id, a registered workbench entry (`workbench.web` or `workbench.automation`) and one of the payer values above. Repeating the call returns the same `{"id": "..."}`. Retry a failed write with the same id. These events have no run and are immediately available for export.
- `GET /v1/internal/usage/allowance?school_id=…&membership_id=…` returns `used_tokens_today` from this ledger and `allowance_tokens_today` from the school's `GET /v1/pico/membership/allowance`. Null means unlimited. School request failures propagate to the caller.
