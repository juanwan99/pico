# Pico agent rules

协作流程只认正本 `$AGENT_POLICY_ROOT/TASK-POLICY.md`（默认 `/home/liang/agent-policy`），本文只写在 pico 里怎么写代码。
本仓归属 `edu-core · Pico` 线（线索卡 `juanwan99/edu-core#8350`）；考试阅卷通道（`exam.*`）归考试线。

**北极星**（业主 2026-12-05）：Pico 是一个 AI、一套本事，坐三个位置——侧边栏（核心：跟着老师走的管家，说一句办一件）、Pico 工作台（交给它就能走开的长活，自己跑完交成品）、学校智慧大脑（没人叫也盯着全校，把该办的事送到该办的人面前）。动手前先对 `docs/WHAT-IS-PICO.md` §1.1 归位；业主讲过的定位不反问。

```text
最高: 禁止自搞一套体系。禁止做重体系。只对成熟上游做薄适配，桥变厚=违法（docs/LAW-NO-SELF-BUILD-THIN-ADAPTER.md）
发版: 发版目录只有 /opt/pico：PICO_DEPLOY_SHA=<40位> bash /opt/pico/scripts/prod-update.sh（合了就部，docs 也部）
      /home/ops/pico 不是发版目录，禁止从它 compose/build（#1186）。tip: curl -fsS https://pico.aivia.asia/api/pico/tip
```

## 写法

- `services/api/app/`：FastAPI，一个功能一个文件、各带 `router`；新路由在 `main.py` import + `app.include_router`。整组要登录写 `APIRouter(dependencies=[Depends(require_person)])`（例 `edu_school.py`）。
- `services/orchestrator/pico_orchestrator/`：模型、真 Pi（`true_pi/`）、办公（`office/`）、用量钩子。Pi 看到的工具说明在 `services/true_pi_bridge/pico-gateway-tools.ts` + `agent_assets/system.md`。
- 库：SQLAlchemy async + sqlite，表在 `db.py`；没有 alembic，加列写进 `_migrate_sqlite_sync`。
- 配置：`settings.py` `get_settings()`（lru_cache，字段名大写即环境变量）；测试改环境要 `get_settings.cache_clear()` 并把 `db._engine` / `db._Session` 置 None。
- 日志 `logger = logging.getLogger(__name__)`；报错 `HTTPException(detail={"code","message"})`。
- 新出的列表、表格默认带排序、筛选（业主 11-11，agent-policy#365）：表格用 `apps/librechat/client/src/components/Workbench/PicoListTable.tsx`，列表 / 卡片用同目录 `PicoListBar.tsx` 的 `PicoListBar` + `usePicoListControls`。顺序本身有意义的（时间线、引用对照、状态看板）在容器旁写 `{/* ui-allow: 顺序例外 agent-policy#365：原因 */}`，样例 `RunTimeline.tsx`。
- 测：`make install` 后 `pytest -q tests/unit/<文件>`；CI 另跑 `ruff check services tests scripts`（行宽 100）、`scripts/catch_guard.py`、`tests/security`、`tests/integration`。

## 现成函数（先找这些，别另写）

| 要做的 | 用 |
|---|---|
| 鉴权 / 计费方 | `app/auth.py` `require_scope` `require_person` `require_service_token` `payer_for` `enforce_feature` |
| 记账（唯一 AI 账） | `app/usage_ledger.py` `record_usage_event`（不抛错）`emit_llm_usage_after_run` `enforce_allowance` `export_usage_events`；工具用量 `usage_hook.emit_*_usage`；token 解析 `usage_parse.parse_usage_blob` |
| 调模型 | `provider.py` `resolve_provider` `call_once` `stream_chat` `thinking_extra_body`；备用链 `brain_ha.brain_candidates`；重试 `upstream.race` / `worth_retry`；带图换模型 `vision.vision_model_for_images` |
| 解析模型 JSON | `packages/exam-answer-extract/extract.py` `strip_fence` `parse_json_array`；读卷入口 `extract_pages` |
| 给老师看的报错 | `teacher_text.teacher_safe` `user_errors.user_message_for_error`；脱敏 `redact.redact_tenant_payload` |
| 文件 / 办公 | `app/artifact_store.py` `LedgerArtifactStore`；`office/sandbox_lib.run_office_lib_source_async` |
| 出网 / 本机判断 | `web_guard.assert_public_http_url`（防 SSRF）；`app/loopback.request_on_loopback_socket` |
| 真 Pi / edu | `true_pi/client.TruePiRpcClient`（单测用 `FakeTransport`）；`edu_adapter.list_classes` |

## 常见坑（详见 docs/EXPERIENCE.md 对应条）

- 模型只走 New API（`127.0.0.1:3000/v1`），不直连厂牌；Responses 必须 `stream:true`（§34）。现网主力与备用链看 §51 / §110。
- Gemini 3.x 走 Vertex `global`，`us-central1` 会 404（§99）；思考档位走 `extra_body.google.thinking_config`（§109）。
- token 拿不到记 unknown，不按字数估；edu 只拉 export（§36）。测试花的也是现网钥（§105）。
- 改 Python 里的工具说明 Pi 看不见，要改 `pico-gateway-tools.ts` / SYSTEM.md（§14 / §31）。
- `LedgerArtifactStore.read` 要传 `title=`（§30）；办公测试用 `PICO_OFFICE_URL=embedded`，生产禁用（§48）。
- git SHA 不当 Docker build-arg（§15）；同机只能一个 prod-update（flock，§97）；生产容器不继承宿主代理（§96）。
- 大表迁移：`init_db()` / `_migrate_sqlite_sync()` / `_migrate_postgres*()` 严禁对 `runs` `tasks` `events` `usage_events` 做同步全表 `UPDATE`（现网 `pico.db` >5GB / 40 万行，超 `health_at` 40s 且长持 SQLite 写锁，堵死蓝绿发版，#1929）。动前先在 ECS 只读核行数与荷载，优先 O(1) DDL + 水位线或离线小批；`tests/unit/test_db_migration_guard.py` 守门（裸 SQL、Core `update(RunRow)`、被它们引用的同文件函数都扫），按主键单行除外，确需豁免在该语句或 SQL 常量行尾写 `# large-table-update-ok: <原因>`。
- 吞错：`catch_guard.py` 挡新改行里的空 except / 不记原因就 return·continue；确有理由行尾写 `# swallow-ok: <原因>`。

## 每日整跑清单

界面卡的现网浏览器检查按「检查名 · 归属卡号 · 命令」在 `scripts/acceptance-daily.txt` 登记一行，登记了就算「每日整跑会重跑」。整跑把现网 LibreChat 容器的 `node_modules`、`client/node_modules` 只读挂到 `apps/librechat/` 下同名位置，客户端配置文件按现网版本随源码解出，检查用到 LibreChat 的包不另登记。只做匿名只读检查或使用建校演练校专用账号。ECS 每晚对现网执行，结果在 `/data/ops/pico-acceptance/<时间>-daily/summary.txt`。

工作台匿名只读 CSS 级联顺序与静态回退验收（#1726）：`node scripts/night-sandbox/p-workbench-css-cascade.mjs --base-url https://pico.aivia.asia`

工作台登录态手动验收（仅建校演练校，口令见 docs/UPSTREAM.md #1733）：`node scripts/night-sandbox/p-workbench-ui-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`
工作台结果区会话切换验收（同上，仅建校演练校，结束后删除本次会话）：`node scripts/night-sandbox/p-workbench-result-switch-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台结果区自动展开验收（#1683，纯文字不误弹、清空重进仍关闭，产物、网站和办公任务展开即停，仅建校演练校，口令见 docs/UPSTREAM.md #1733，结束后删除本次会话）运行 `node scripts/night-sandbox/p-workbench-result-panel-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`。离线反例运行 `node --test scripts/night-sandbox/p-workbench-result-panel-live.test.mjs`。

工作台左栏手动验收（#1685，仅建校演练校，口令见 docs/UPSTREAM.md #1733）运行 `node scripts/night-sandbox/p-workbench-sidebar-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`。
工作台项目工作区验收（#1684：四个页签、列表筛选无结果、项目不存在、删除确认 / 失败 / 删除，仅建校演练校，口令见 docs/UPSTREAM.md #1733，结束时删除本次临时项目）运行 `node scripts/night-sandbox/p-workbench-projects-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`。
工作台输入区与附件验收（#1728/#1670，仅建校演练校，需两条未分组历史会话；现网无代理，代理上传由 mock 浏览器检查和单测覆盖，口令见 docs/UPSTREAM.md #1733）运行 `node scripts/night-sandbox/p-workbench-composer-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`。离线反例运行 `node --test scripts/night-sandbox/p-workbench-composer-live.test.mjs`。
工作台回复正文文件链接验收（仅建校演练校，口令见 docs/UPSTREAM.md #1733）：`node scripts/night-sandbox/p-workbench-body-file-link-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台结果区沙箱会话结束与续流验收（#1746，仅建校演练校，口令见 docs/UPSTREAM.md #1733）运行 `node scripts/night-sandbox/p-workbench-sandbox-gone-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`。离线单测运行 `node --test scripts/night-sandbox/p-workbench-sandbox-gone-live.test.mjs`。

工作台暂停后继续生成、手机换端与停止验收（#1607）运行 `node scripts/night-sandbox/p-workbench-continue-local.mjs`。需 Node 22.18+、仓内 Python 依赖、Pi（版本见 services/true_pi_bridge/README.md，命令在 PATH 或设 PICO_TRUE_PI_BIN）、Playwright Chromium，先在 apps/librechat 跑 `npm run frontend`。脚本自起本地临时栈，模型流由本地提供，截图和成品对账写入 `.gpt-out/workbench-continue-local/`。纯函数检查运行 `node --test scripts/night-sandbox/p-workbench-continue-local.test.mjs`。

工作台继续生成现网验收（#1607，仅建校演练校，口令见 docs/UPSTREAM.md #1733）：`node scripts/night-sandbox/p-workbench-continue-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台走表、第几步、计划条现网验收（#1967，仅建校演练校，口令见 docs/UPSTREAM.md #1733；真跑两条最短的活，其余各态只改写本页账本读取）：`node scripts/night-sandbox/p-workbench-progress-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`。离线单测运行 `node --test scripts/night-sandbox/p-workbench-progress-live.test.mjs`。

工作台匿名只读语言回退验收（#1689）运行 `node scripts/night-sandbox/p-workbench-i18n.mjs --base-url https://pico.aivia.asia`

工作台登录态语言切换验收（#1689，仅建校演练校，口令见 docs/UPSTREAM.md #1733）运行 `node scripts/night-sandbox/p-workbench-i18n-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台中文文案现网验收（#1808：空项目夹「暂无对话」、设置「清空全部对话」，仅建校演练校，口令见 docs/UPSTREAM.md #1733）：`node scripts/night-sandbox/p-workbench-copy-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

学校那边交来的活现网验收（#1983/#1994：带附件交进来、链接直接落到那段对话，换个人和不存在的编号都落到新对话，真跑一句最短的，仅建校演练校，口令见 docs/UPSTREAM.md #1733）：`node scripts/night-sandbox/p-workbench-from-school-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台停止任务不出红框、断流 / 网络错误 / 403 气泡原文验收（#1627，仅建校演练校，口令见 docs/UPSTREAM.md #1733）运行 `node scripts/night-sandbox/p-workbench-stop-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台发送守卫验收（#1686：项目上下文滤敏感字段、过期项目不串写、未知 JSON 报错人话化；#1776：带项目上下文的新会话，左栏标题是老师那句话，仅建校演练校，口令见 docs/UPSTREAM.md #1733）运行 `node scripts/night-sandbox/p-workbench-submit-guard-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台失败提示与重试验收（#1799，仅建校演练校，口令见 docs/UPSTREAM.md #1733，项目、任务和对话请求由浏览器拦截）运行 `node scripts/night-sandbox/p-workbench-failpaths-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`。离线反例运行 `node --test scripts/night-sandbox/p-workbench-failpaths-live.test.mjs`。

工作台首页输入与结果区开合验收（#1798：输入法组字时回车不发、发送被拒保留输入、手动收起的结果区在后续轮询和纯文本追问中不再弹开，仅建校演练校，口令见 docs/UPSTREAM.md #1733，结束时删除本次会话）运行 `node scripts/night-sandbox/p-workbench-collapse-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台附件切换对话验收（#1756：新对话首轮在跑时加的附件切到已有对话不顶掉那边的、回来还在，两个新对话同时首轮在跑各自附件不串，首轮跑完后刷新附件仍在；需至少一条历史会话，整轮约 4 分钟，仅建校演练校，口令见 docs/UPSTREAM.md #1733，结束时删除本次会话和上传的文件）运行 `node scripts/night-sandbox/p-workbench-attach-switch-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台改对话标题验收（#1815：顶部改名后顶部和左栏不刷新即显示新名、刷新后仍在，左栏改当前对话顶部跟着变，左栏改另一条顶部不变；新建两条会话，仅建校演练校，口令见 docs/UPSTREAM.md #1733，结束时删除本次会话）运行 `node scripts/night-sandbox/p-workbench-rename-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台登录信息打码验收（#1959：在公开练习登录页登一次，刷新后提问里填过的那串是 ***、别的字不差，接着问能续；另开一段登要真账号的网站、不给密码，它请老师在右边网页里自己输；真问三句，仅建校演练校，口令见 docs/UPSTREAM.md #1733，结束时删除本次会话）运行 `node scripts/night-sandbox/p-workbench-login-mask-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

工作台追问迟答验收（#1606：追问真等 3 分钟超时后卡片转迟答、任务条不显示「在等你选」、点选后步骤框回执与 run.steer、成品在，整轮约 10 分钟，仅建校演练校，口令见 docs/UPSTREAM.md #1733，结束时删除本次会话）运行 `node scripts/night-sandbox/p-workbench-ask-late-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`

## E2E 过门登记（`ap-check` 机读，格式固定，每条独占一行）

命中下列路径的 PR，回执附 `E2E: <命令> → <结果> @<环境>`；`prod-update` 末尾跑同一条冒烟，失败即部署失败（#1095）。

E2E-PATHS: services/api/app/ services/orchestrator/ services/true_pi_bridge/ scripts/prod-update.sh scripts/prod-update.impl.sh scripts/e2e-smoke.sh scripts/apply-gateway-nginx.sh docker-compose.host.yml Dockerfile.pico-api.true-pi Dockerfile.pico-api librechat.yaml .github/workflows/
E2E-SMOKE: bash scripts/e2e-smoke.sh --prod
PR-CHECK: { [ -d .venv ] || python3.12 -m venv .venv; } && . .venv/bin/activate && pip install -q -r requirements-dev.txt && ruff check services tests scripts && python scripts/catch_guard.py "$AP_PR_BASE"
PR-CHECK: . .venv/bin/activate && t=$( { grep -E '^tests/unit/test_[A-Za-z0-9_]+\.py$' "$AP_PR_FILES"; sed -E '/\.md$/d; s#.*/##; s/\..*$//; s/-/_/g; /^(__init__|index|main|package)?$/d; s#.*#tests/unit/test_&*.py#' "$AP_PR_FILES"; } | while read -r p; do ls $p 2>/dev/null || :; done | sort -u) && if [ -n "$t" ]; then pytest -q -n 4 --dist loadfile $t; else echo '单测：没有改到的，也没有同名的（交给 CI）'; fi
ACCEPT-PRECHECK: main=$(git ls-remote origin refs/heads/main | cut -f1) && git fetch -q --no-write-fetch-head origin "$main" "$AP_ACCEPT_HEAD" && git show "$main:scripts/accept-precheck.py" | python3 -I -
SHIP: bootstrap=$(gh api 'repos/juanwan99/pico/contents/scripts/prod-update.sh?ref=main' -H 'Accept: application/vnd.github.raw') && printf '%s\n' "$bootstrap" | ssh -S none -o ServerAliveInterval=30 -o ServerAliveCountMax=6 ecs 'bash -s -- --latest'

写完提交后后台敲 `bin/ap-pr <卡号或地址> --what '<改了什么>' --real '<跑真数据的命令>' --search '<搜同类位置的命令>'`（跑上面 `PR-CHECK:`、开 PR、送独立审）；审完后台收口 `bin/ap-land <PR 号或地址> --issue <卡号或地址> --head <审过的 40 位 SHA> [--accept]`。

失败非零退出：`scripts/prod-update.sh` 与 `scripts/prod-update.impl.sh` 均开启 `set -euo pipefail`；发版锁等待 1800 秒超时（exit 5）、参数/SHA 异常（exit 2/3）、镜像/运行前提异常（exit 13/15）、健康检查/监听/UI/冒烟失败（exit 4/5/6/7/8/16）均非零退出。`ssh` 原样传回远端命令的非零退出码，`ap-land` 会停在 `ship` 且不起验收。

纯文档 PR 现状：合了就部，docs 也部。上述命令部署 `origin/main`，`prod-update.impl.sh` 要求 `/health` 与 `/api/pico/tip` 的 `git_sha` 与该 SHA 严格一致（`PICO_SMOKE_EXPECT_SHA`）；现行脚本会走蓝绿无停机切换刷新 `pico-api` 服务，包含 `edu-accept-lock` 排队与等待 `inflight_runs` 排空（超时按现行脚本继续切换）。按 agent-policy#492，暂不做纯文档跳过重启，不另造发版机制。

制卡解析（edu-core#3703）：改了读卷提示词或读法（`packages/exam-answer-extract/`、`services/api/app/exam_answer_extract.py`）或换读卷模型，先起本 PR 临时栈，在 edu-core 跑十份固定真卷回归 `bash scripts/exam-card-parse-regress.sh --pico <临时栈地址>`（自己 `export PICO_EDU_ISS` / `PICO_EDU_JWT_SECRET`），合入发版后再跑 `--prod`。回执写 `E2E: bash scripts/exam-card-parse-regress.sh --pico <url> → PASS（对 n，已知未修 k，新错 0） @<环境>`；有新错先修，修不了不合。样卷在 edu-core `apps/bff/src/modules/exam/fixtures/card-parse-regress/`。
