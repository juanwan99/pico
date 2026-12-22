# Contract: Delegated Auth

```
STATUS: FROZEN
VERSION: 1.0
OWNER_VALIDATE: Pico
OWNER_ISSUE_PHASE1: Pico test issuer
OWNER_ISSUE_PHASE3: edu-core
SCHEMA: packages/contracts/schemas/delegated-claims.schema.json
```

## 1. Token transport

| Item | Value |
|------|-------|
| Header | `Authorization: Bearer <jwt>` |
| Type | JWT (JWS) |
| Phase 1 alg | `HS256` with shared `PICO_JWT_SECRET` (dev/test only) |
| Phase 3 alg | **`RS256` preferred** (edu private key; Pico holds edu public JWKS) |
| `aud` | always `pico-api` |
| Default TTL | **900 seconds** (max recommended 3600) |

## 2. Required claims

| Claim | Type | Required | Description |
|-------|------|----------|-------------|
| `iss` | string | yes | Phase 1: `pico-test-issuer`. Phase 3: edu stable issuer URI, e.g. `https://edu.example/iss/pico` |
| `aud` | string | yes | Must equal `pico-api` |
| `exp` | number | yes | Unix seconds |
| `iat` | number | yes | Unix seconds |
| `school_id` | string | yes | Tenant id (opaque string, not numeric-only requirement) |
| `membership_id` | string | yes, except patrol tickets | Actor membership within school. Required on every member ticket; **forbidden** on an `ai:steward-public` ticket (§3 rule 4) |
| `scopes` | string[] | yes | Non-empty subset of registered scopes; an unknown scope is rejected |
| `entry` | string | yes | Feature the call came from, `<place>.<source>`: place is `workbench`, `sidebar`, `brain` or `exam`; source is lowercase letters, digits and `-` (max 40). Recorded as usage `extra.entry` |
| `bill` | string | yes | `member`, `school` or `grading`. Must match `scopes` (§3 rule 5). `school` and `grading` both book `extra.bill_to=school` |
| `sub` | string | recommended | Stable subject; default `${school_id}:${membership_id}` |
| `jti` | string | optional | Unique token id for revoke/log |

### Registered scopes

| Scope | Grants |
|-------|--------|
| `ai:read` | List tasks/runs/events/artifacts/changes |
| `ai:run` | Create tasks, start/cancel runs, invoke tools |
| `ai:confirm` | Confirm change proposals |
| `ai:admin` | Reserved (platform); not used in school tokens Phase 1 |
| `ai:school-run` | Additive. School-paid run: required when `bill` is `school` or `grading`, forbidden when `bill` is `member`. edu's AI feature table decides the bill per `entry`; most exam entries, school patrol entries and some sidebar entries are school-paid (which exam entries bill the member: see edu's table). |
| `ai:exam-grading` | Additive. Exam marking lane (transcribe / score / rubric), not held by the chat rate limiter. Present if and only if `bill` is `grading`. |
| `ai:steward-public` | The school's public steward patrol: a role, not a person. No `membership_id`; Pico books it to the school under a fixed ledger slot. Person-only routes answer 403 `auth.steward_public_denied`. |
| `feat:kb` `feat:rerank` `feat:image` `feat:deep` `feat:office` | Teacher-chosen switches (#1042). **No `feat:*` in the token = all on.** Any `feat:*` present = allowlist; features not listed answer `feature.off` (403 / tool error). edu stores the choice; Pico only reads. |

Missing `ai:run` → cannot create tasks (403 `auth.forbidden`).

### Optional claims (#1042)

| Claim | Type | Description |
|-------|------|-------------|
| `allowance_points_today` | string `"N.NNN"` or number | This person's total available limit for today: the issuer's current remaining points + today's personal deductions already synced from Pico and booked by the issuer, not just the remaining balance. Before each turn, Pico compares `used_millipoints_today + quote` from its live ledger (today, Asia/Shanghai, member-billed rows) against this limit in the same units, covering incremental consumption within the usage sync window; over → 403 `points.exhausted` before the turn starts. Absent = no gate. Pico never stores it. |

## 3. Validation rules (Pico, fail-closed)

1. Verify signature with configured key/JWKS for `iss`.
2. Reject if `aud` ≠ `pico-api`.
3. Reject if `exp` ≤ now (clock skew allowance: **60s**).
4. Reject if `school_id` is empty (every ticket). Then by ticket kind:
   - **Member ticket** (no `ai:steward-public`): reject if `membership_id` is missing or empty.
   - **School public patrol ticket** (`ai:steward-public`): reject if it carries a `membership_id`.
5. Reject if `entry` or `bill` is missing or malformed, or if `bill` does not match `scopes`:
   - `school` and `grading` need `ai:school-run`; `member` must not carry it.
   - `grading` needs `ai:exam-grading`; `member` and `school` must not carry it.
   - `ai:steward-public` can never bill `member`.
6. **Never** trust `school_id` / scopes from request body or prompt.
7. Tool gateway re-checks `token.school_id` on every school-scoped tool.

## 4. Reject codes

| Code | HTTP | When |
|------|------|------|
| `auth.missing` | 401 | No `Authorization` bearer |
| `auth.invalid` | 401 | Bad signature / malformed JWT / missing claims / unknown scope / `entry` or `bill` missing, malformed or not matching `scopes` |
| `auth.expired` | 401 | `exp` passed |
| `auth.aud_mismatch` | 401 | Wrong audience |
| `auth.iss_unknown` | 401 | Issuer not in Pico trust set |
| `auth.forbidden` | 403 | Scope insufficient for route |
| `feature.off` | 403 | Teacher switched this feature off (`feat:*` allowlist) |
| `points.exhausted` | 403 | Today's allowance spent; next turn refused, running turn untouched |
| `tenant.cross_school` | 403 | Tool/input school ≠ token school |

Error body shape:

```json
{ "detail": { "code": "auth.expired", "message": "token expired" } }
```

## 5. Phase 1 test issuer (dev only)

| Item | Value |
|------|-------|
| Route | `POST /v1/dev/token` |
| Enabled when | `PICO_ENV != production` |
| Body | `{ "school_id", "membership_id", "scopes?" }` |
| Response | `{ "access_token", "token_type":"bearer", "expires_in", "claims_shape" }` |

## 6. Phase 3 edu issuer duties

edu-core MUST:

1. Authenticate the human/session in edu.
2. Mint Pico token only for **verified** membership in `school_id`.
3. Use short TTL; refresh via edu, not Pico.
4. Publish JWKS (if RS256) at a URL Pico configures as `PICO_EDU_JWKS_URL`.
5. Never send model API keys to the browser.

Pico MUST:

1. Drop Phase 1 HS256 test issuer in production.
2. Trust only configured edu `iss` + JWKS.
3. Keep validation path identical so claim shapes do not change.

## 7. Compatibility

Phase 1 tokens already use this claim set. Phase 3 changes **who signs**, not claim names.
