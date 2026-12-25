# 过门与发版

机读命令见 [AGENTS.md 的 E2E 过门登记](../AGENTS.md#e2e-过门登记)，包括两条 `PR-CHECK:` 和发版命令 `SHIP:`。
命中 `E2E-PATHS` 的 PR，回执附 `E2E: <命令> → <结果> @<环境>`。`prod-update` 末尾跑同一条冒烟，失败即部署失败（#1095）。

## 提审与合入

写完提交后后台敲 `bin/ap-pr <卡号或地址> --what '<改了什么>' --real '<跑真数据的命令>' --search '<搜同类位置的命令>'`（跑上面 `PR-CHECK:`、开 PR、送独立审）；审完后台收口 `bin/ap-land <PR 号或地址> --issue <卡号或地址> --head <审过的 40 位 SHA> [--accept]`。

## 发版与退出码

指定版本运行 `PICO_DEPLOY_SHA=<40位> bash /opt/pico/scripts/prod-update.sh`。传入主干旧 SHA 会回滚到该版本。用 `curl -fsS https://pico.aivia.asia/api/pico/tip` 核对版本。

失败非零退出：`scripts/prod-update.sh` 与 `scripts/prod-update.impl.sh` 均开启 `set -euo pipefail`；发版锁等待 1800 秒超时（exit 5）、参数/SHA 异常（exit 2/3）、镜像/运行前提异常（exit 13/15）、健康检查/监听/UI/冒烟失败（exit 4/5/6/7/8/16）均非零退出。`ssh` 原样传回远端命令的非零退出码，`ap-land` 会停在 `ship` 且不起验收。

## 纯文档 PR

合入后由 `AGENTS.md` 的 `SHIP:` 用 `--latest` 发版。仅改 `docs/` 且通过非镜像快速路径检查时，脚本更新发版凭据并跑冒烟，无需重启。下段只适用于走常规蓝绿切换的情况。

纯文档 PR 现状：合了就部，docs 也部。上述命令部署 `origin/main`，`prod-update.impl.sh` 要求 `/health` 与 `/api/pico/tip` 的 `git_sha` 与该 SHA 严格一致（`PICO_SMOKE_EXPECT_SHA`）；现行脚本会走蓝绿无停机切换刷新 `pico-api` 服务，包含 `edu-accept-lock` 排队与等待 `inflight_runs` 排空（超时按现行脚本继续切换）。按 agent-policy#492，暂不做纯文档跳过重启，不另造发版机制。

## 制卡解析回归

制卡解析（edu-core#3703）：改了读卷提示词或读法（`packages/exam-answer-extract/`、`services/api/app/exam_answer_extract.py`）或换读卷模型，先起本 PR 临时栈，在 edu-core 跑十份固定真卷回归 `bash scripts/exam-card-parse-regress.sh --pico <临时栈地址>`（自己 `export PICO_EDU_ISS` / `PICO_EDU_JWT_SECRET`），合入发版后再跑 `--prod`。回执写 `E2E: bash scripts/exam-card-parse-regress.sh --pico <url> → PASS（对 n，已知未修 k，新错 0） @<环境>`；有新错先修，修不了不合。样卷在 edu-core `apps/bff/src/modules/exam/fixtures/card-parse-regress/`。
