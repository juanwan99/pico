# Pico contracts (machine-readable)

JSON Schema mirrors of `docs/contracts/*` **FROZEN v1.0**.

| Schema | Doc |
|--------|-----|
| `schemas/delegated-claims.schema.json` | delegated-auth |
| `schemas/tool-invoke.schema.json` | tools |
| `schemas/event.schema.json` | ai-facts events |
| `schemas/change-proposal.schema.json` | change-handoff |
| `schemas/usage-event.schema.json` | usage-export event |
| `schemas/usage-export.schema.json` | usage-export pull envelope |

`delegated-claims.schema.json` follows the live rules in `services/api/app/auth.py`:

- `entry` (`<place>.<source>`, place = `workbench` / `sidebar` / `brain` / `exam`) and `bill` (`member` / `school` / `grading`) are required on every ticket.
- Member ticket: `membership_id` is required.
- School patrol ticket (scope `ai:steward-public`): `membership_id` is forbidden and `bill` is never `member`.
- `bill` must match `scopes`: `school` / `grading` if and only if `ai:school-run`; `grading` if and only if `ai:exam-grading`.

Validate in CI via `tests/unit/test_contract_schemas.py`.
