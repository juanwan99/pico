# Pico agent rules

协作只认 `$AGENT_POLICY_ROOT/TASK-POLICY.md`。本仓归 edu-core · Pico（juanwan99/edu-core#8350），`exam.*` 归考试线。

**北极星** 先对 `docs/WHAT-IS-PICO.md` §1.1 归位，业主讲过的定位不反问。Pico 是一个 AI、一套本事，坐三个位置。
侧边栏是核心，跟着老师走，说一句办一件。工作台独立跑完长活交成品。学校智慧大脑主动把事送到该办的人面前。

**最高** 禁止自搞一套体系。禁止做重体系。只对成熟上游做薄适配（`docs/LAW-NO-SELF-BUILD-THIN-ADAPTER.md`）。

**发版** 发版目录只有 /opt/pico。/home/ops/pico 不是发版目录，禁止从它 compose/build。合了就部，docs 也部。

## 写法

- `services/api/app/` 每个功能一个文件，`main.py` 注册 router。整组登录用 `APIRouter(dependencies=[Depends(require_person)])`。报错用 `HTTPException`，detail 含 code、message。
- `db.py` 定表，加列进 `_migrate_sqlite_sync`。测试改环境后调 `get_settings.cache_clear()`，`db._engine`、`db._Session` 置 None。
- `services/orchestrator/pico_orchestrator/` 管模型、真 Pi、办公和用量。Pi 工具说明改 `services/true_pi_bridge/pico-gateway-tools.ts` 和 `agent_assets/system.md`。
- 新表格、列表默认排序筛选，用 Workbench 的 `PicoListTable` 或 `PicoListBar` + `usePicoListControls`。固定顺序在容器旁写 `{/* ui-allow: 顺序例外 agent-policy#365：原因 */}`。
- `make install` 后跑 `pytest -q tests/unit/<文件>`。禁止吞错，例外写 `# swallow-ok: <原因>`。

## 现成函数（先找这些，别另写）

- 鉴权 `app/auth.py` 的 require_scope、require_person、require_service_token、payer_for、enforce_feature。
- 唯一 AI 账 `app/usage_ledger.py` 的 record_usage_event、emit_llm_usage_after_run、enforce_allowance、export_usage_events。工具用 `usage_hook.emit_*_usage`，解析用 usage_parse.parse_usage_blob。
- 模型 `provider.py` 的 resolve_provider、call_once、stream_chat、thinking_extra_body。备用 brain_ha.brain_candidates，重试 upstream.race / worth_retry，带图 vision.vision_model_for_images。
- `packages/exam-answer-extract/extract.py` 的 strip_fence、parse_json_array、extract_pages。
- 报错 teacher_text.teacher_safe、user_errors.user_message_for_error，脱敏 redact.redact_tenant_payload。
- 文件 LedgerArtifactStore.read 传 title=，办公 office/sandbox_lib.run_office_lib_source_async。
- 出网 web_guard.assert_public_http_url，本机 app/loopback.request_on_loopback_socket。
- 真 Pi true_pi/client.TruePiRpcClient（测试 FakeTransport），edu_adapter.list_classes。

## 常见坑（docs/EXPERIENCE.md）

- 模型只走 New API，Responses 必须 `stream:true`。token 缺失记 unknown，edu 只拉 export。测试也用现网钥，`PICO_OFFICE_URL=embedded` 仅限测试。
- 初始化和迁移严禁同步全表 UPDATE runs、tasks、events、usage_events。先在 ECS 只读核行数和负载，优先 O(1) DDL + 水位线或离线小批。见 `test_db_migration_guard.py`。

[每日整跑清单](docs/ACCEPTANCE-DAILY.md) · [登记命令](scripts/acceptance-daily.txt)

## E2E 过门登记

[过门与发版](docs/GATES-AND-RELEASE.md) · 命中路径附 `E2E: <命令> → <结果> @<环境>`。ap-check 机读，每条独占一行。

E2E-PATHS: services/api/app/ services/orchestrator/ services/true_pi_bridge/ scripts/prod-update.sh scripts/prod-update.impl.sh scripts/e2e-smoke.sh scripts/apply-gateway-nginx.sh docker-compose.host.yml Dockerfile.pico-api.true-pi Dockerfile.pico-api librechat.yaml .github/workflows/
E2E-SMOKE: bash scripts/e2e-smoke.sh --prod
PR-CHECK: { [ -d .venv ] || python3.12 -m venv .venv; } && . .venv/bin/activate && pip install -q -r requirements-dev.txt && ruff check services tests scripts && python scripts/catch_guard.py "$AP_PR_BASE"
PR-CHECK: . .venv/bin/activate && t=$( { grep -E '^tests/unit/test_[A-Za-z0-9_]+\.py$' "$AP_PR_FILES"; sed -E '/\.md$/d; s#.*/##; s/\..*$//; s/-/_/g; /^(__init__|index|main|package)?$/d; s#.*#tests/unit/test_&*.py#' "$AP_PR_FILES"; } | while read -r p; do ls $p 2>/dev/null || :; done | sort -u) && if [ -n "$t" ]; then pytest -q -n 4 --dist loadfile $t; else echo '单测：没有改到的，也没有同名的（交给 CI）'; fi
ACCEPT-PRECHECK: main=$(git ls-remote origin refs/heads/main | cut -f1) && git fetch -q --no-write-fetch-head origin "$main" "$AP_ACCEPT_HEAD" && git show "$main:scripts/accept-precheck.py" | python3 -I -
SHIP: bootstrap=$(gh api 'repos/juanwan99/pico/contents/scripts/prod-update.sh?ref=main' -H 'Accept: application/vnd.github.raw') && printf '%s\n' "$bootstrap" | ssh -S none -o ServerAliveInterval=30 -o ServerAliveCountMax=6 ecs 'bash -s -- --latest'
