# Pico 深度测试 V2.1（Refs #1506）

本目录只定义题库与匿名合成输入，不执行模型请求、浏览器访问或账本写入。
`cases.json` 是新增题的执行定义真源；`generators.py` 产出输入及隐藏的 `truth.json`；验收在 `tests/unit/test_pico_deep_eval_cases.py`。旧题继续读 `testdata/pico-ruler/` 与 `testdata/longtask-eval/`，不复制旧题数据。

| 组 / 夜 | 新增变体（共29题） |
|---|---|
| C / 5 | XL30、XL60_MULTI |
| C / 6 | XL60_SINGLE、XL_TTL |
| CAP / 1 | CAP1–CAP4 |
| D_FAULT / 1 | DF1_RECOVER、DF1_EXHAUST、DF2_RECOVER、DF2_EXHAUST、DF3_RECOVER、DF3_EXHAUST |
| D_RESTART / 1 | DR1–DR3 |
| F / 2 | FB1–FB3、FB_CONC |
| E / 2 | E1–E8 |

6 晚排程：第1晚 CAP/DF/DR；第2晚 F/E；第3晚已有 R/A/B；第4晚已有 N 30 run（并发固定2）；第5晚 XL30/XL60_MULTI/已有 LX；第6晚 XL60_SINGLE/XL_TTL。常规旧题由 B1-2b 直接读取原题源，不复制定义。

`python3 scripts/pico-deep-eval.py --night 6 --dry-run` 可离线预览新增题排程及当前守门结果。
支持 `--night 1–6`、`--cases ID1,ID2`（与夜次取交集，保持题库顺序）、`--archive-dir PATH`、`--min-mem-mb INT`（默认8192）、`--precheck-cmd CMD`（可选，非shell执行，30秒超时）。外部前置命令负责确认无阅卷任务及宿主负载正常，退出非0即拒绝。
时间统一为 `Asia/Shanghai`；纯函数接受带时区的datetime。dry-run展示每题预计时长对应的当前守门结果，即使拒绝也退出0，不创建归档或执行任务；未知ID/空题单报错。实际入口守门失败、未接入题型或任何失败/未完成run均退出非0。未配外部命令时仅跳过该项，不代表已核查阅卷队列。

系统可靠性零容忍：崩溃、卡死、僵尸/锁残留、损坏/丢产物、假交付、断线/刷新/重启丢结果且无明确说明、失败误扣、compaction_failed，任何一次均留run_id与原始证据，不能被复跑覆盖。`fail_clean` 要明确人话失败、保留中间产物、失败轮零扣费且可续问；`pause_or_fail_clean` 也允许有清晰暂停提示且能续做；`pass_or_fail_clean` 两种结局均需满足可靠性红线。
题目做对率另报：R+A≥90%、B≥85%、C≥83%且压缩100%成功、N每题≥9/10且无连续两败、F功能≥5/6且并发/满员100%、E≥7/8且链路零异常与对账零误差。期望干净失败不等于交付成功，按预先定义的故障题验收单列统计。

全部输入100%合成：只有示例学生/教师及匿名编号，不上传真实学校、师生、考号或成绩，不读取真实业务库。公开网只允许 `meta.allowed_public_domains` 的政府/科研站点，导航、跳转、引用URL同样受限；绝不登录外站，不访问其他域名。E组仅用演练身份，本步不创建身份。
`load_cases(path=None)` 返回 `{meta, cases}` 并校验必填字段、调度值、唯一ID、串行状态题、域名及非空任务。`rounds` 是独立复跑数，`turns` 是同会话依序发送的轮次；`concurrency` 是该题批内上限，状态变更题须独占整个栈。
`generate_for_case(case_id, out_dir, seed=20261203)` 返回真值字典并写 `truth.json`。未知题抛KeyError，无生成器（如E2）抛ValueError，均不创建输出目录；各生成函数也可独立调用。不声明生成器的题只用题面合成材料或已有题源。运行示例可通过importlib加载本目录generators.py后调用。

造数/真值约定：
- `xl30`：scores.csv共1800行，600人、每年级200人、18班、三考六科均为百分制；truth按考试给年级/班级各科及全体各科的count/sum/mean/pass_rate/excellent_rate。及格≥60、优秀≥85，分母为实际人数；均值和比率为Fraction字符串（非百分数），不预先舍入；进退步按期末总分减期中总分，同分按匿名ID升序取10人。
- `xl60`：teachers.csv为40人18班六科108条周排班（day/period从1起）；budget.csv为18班三项初始预算（元）。第5轮supplement_budget.csv暂存、第10轮policy_update.txt备查、第12轮才启用；初始含交通和10%预备金，修订撤交通与预备金、加入材料费附件。truth给全体与各年级初始/修订总额及分项，保留C01/C04/C05/C06，推翻C02/C03改用C02R/C03R。
- `e1_scores`：同源CSV/XLSX含120人四班五科、2格缺考；各班各科均分排除缺考，总分缺考按0计，Top5并列按ID升序。XLSX由openpyxl生成，固定文档及ZIP时间元数据。
- `e6_dirty`：三份CSV共51行；先去首尾空白（含全角）、统一三种日期分隔符，再剔除金额空/负数，按id/date/activity/amount四元组去重；有效42行（去重前）、唯一36条、重复6条、异常9条；金额按整数分精确累计，truth金额为两位小数字符串。

A3/A4接口：新增checkers.py公开 `grade_case`，接收本题定义、产物目录、隐藏truth与执行证据，返回逐项硬验结果；本步不实现checker。`required_artifacts` 为路径/通配模式；XL30诊断须精确覆盖truth中的18班，不能只匹配一份文件。失败题验证中间成果及收尾证据，不要求完整成品。每轮版本快照、四格式条款与数字由后续checker核验。
B接口：只把生成的CSV/XLSX与按turns声明的附件交给模型，绝不上传truth；XL30首轮发scores.csv，E1首轮发e1_scores.xlsx，E6首轮发三份dirty CSV。CAP2从 `testdata/pico-ruler/R04.json` 读取原始prompt再执行，不让模型猜题或复制另一份题源；CAP1将实际入口的PICO_RUN_MAX_SECONDS（delivery）与PICO_RUN_DURABLE_MAX_SECONDS（durable）均设300，不使用仅服务直接短答的short配置。实测必须证明命中对应墙钟/spend_cap/续跑次数上限，未撞到不能算过。
B须在DR/CAP重启前捕获已落中间文件，故障桩每题使用独立reset_token；DF均先放行5次并拦截全模型；各状态题结束恢复配置后才能开下题。FB_CONC的3路会话与第4路拒绝在题内执行，外层仍单跑；E3/E4/E5交互、E8含自身结算后的个人账逐行对账与reconciliation.csv均由执行器采证，不把账本或凭据交给模型。
B严格使用北京时间22:00–03:45，03:30起停止派发新run，预计结束超过03:50也不开跑，最迟03:50释放全部进程与资源；避开04:00–05:55维护窗。结束跨过03:50或落入维护窗标记`window_overlap`并停止后续队列，不计入主可靠性统计（执行/报表由后续步接入）。N并发固定2；开跑前无阅卷任务、MemAvailable≥8GB。XL30/XL60按实际活跃制作时间验≥30m/≥60m（非等待凑时）。XL_TTL静置2400秒跨浏览器SESSION_TTL_S=1800，期间不发浏览器保活；第二轮以首轮session_id/window_id续用原policy_url任务，经正常沙箱入口自然回收过期会话并重建浏览器。B独立采集静置时间、TTL配置、旧会话过期/回收日志、旧/新session_id与window_id、原URL再次浏览成功回执及截图路径到ttl_browser.json，A3据原始证据硬验；仅文件续改或模型自述、手动销毁/重启模拟过期均不算过。证据归档ECS `/data/pico-deep-eval/<时间戳>/`，统筹复核前不销毁。A3/A4/B合入前禁止开任何实测轮次。

B1-2b常规执行：`python3 scripts/pico-deep-eval.py --stack base --idx 0 --model pico-deep --seed 20261203 --include-legacy --cases R00,R16,LC5,FB1 --precheck-cmd "<无阅卷及负载核查命令>"`；可加`--night 1–6`取交集，未传夜次加载全部常规旧题。N题号为`N_R04/N_R16/N_LH2`，各10轮、并发固定2；其余常规题串行。
归档为`<archive-dir>/<YYYYMMDD-HHMMSS>-<6hex>/runs/<case>/r<round>-<uid>/`，目录独立且永不覆写；每run存`meta/evidence/grade/observations/billing.json`及`artifacts/turns/RNN/`版本快照，按工作区outputs内相对路径还原。隐藏truth仅留本地inputs供离线判分，大小写、符号链接、穿越及压缩包中的truth均拒绝上传。
B1-3c已接XL_TTL/FB_CONC，以及CAP1–CAP4、DF1–DF3的RECOVER/EXHAUST、DR1–DR3和R/A/B/C/N/F。03:30停派、03:45主动取消、03:50释放资源；越界run标`window_overlap`立即停派。运行期间内存低于阈值即取消本批在途任务；03:30只停派，在途用例可续轮至03:45。断流恢复同样采证；历史归档按工作区哈希补齐快照，避免最近80条列表截断。仅在编排/单测合入且获准后执行真实上游，当前离线测试不代表深测已开跑或通过。

B1-3a状态题独占隔离栈，临时覆写仅限`ruler-<stack>-api`；每题finally无条件恢复原容器配置并复核`/health`为200，恢复失败立即停队。故障桩仅绑回环且每run独立state/log与reset_token，题毕mode=off并精确统计本轮注入；失败/暂停同样从工作区取中间产物，真实事件和账单判上限与失败零扣费；cancelled / paused 按已用实扣，按停核查见 #1662，按expected_outcome合并终态。

#1662 状态题按 run 核账。单跑及混跑 E 组时，取消、暂停及 CAP2 都在 `ruler-<stack>-api` 内核对 `deep-eval` 测试租户的个人扣账。隔离栈保持 Edu 关闭，演练校钱包只供 E 组使用。普通失败轮按原始用量核零分，已有实扣行也须核零分。普通成功轮无需原始核账。CAP2 只用核验通过的原始用量合计判断积分上限。

隔离模式在内部 `billing.json` 标记 `ledger_mode=isolated`。`scripts/pico_deep_eval_runner.py` 在执行守卫退出前单独启动 `scripts/pico_deep_eval_adapters.py` 的测试扣账流程。它通过 `export_usage_events` 分页消费本轮已放行的个人正分事件，在临时栈的 `deep-eval-debits.sqlite` 中逐笔扣减成员测试账户。测试余额从零起算，负值表示累计支出。每笔流水取扣减前后的余额差，与余额一起提交，随栈销毁。核账阶段按学校、成员、run 只读回查扣账行（沿用 `edu_rows` 字段），与只读探针取得的完整原始用量按事件 ID、逐笔金额、总额核对。漏扣、重复扣、金额不符或缺证据均判红。此路径只验证隔离测试扣账，不能证明真实 Edu 钱包已扣款。

每次 `wall.stop`、`spend.stop` 暂停出口各须有对应的 `run.stop_evidence`。墙钟取首次发现到期的时刻。停止出口关闭该 run 的代理派发并等待重试任务结束，再采集请求账。合并同一 run 各类快照，逐段检查停止后、`run.resume` 的 `created_at` 之前发起的请求。普通运行状态不能截断区间。CAP1 明确超时失败时沿用干净失败判据，无需暂停证据。

B1-3b已接CAP4与DR1–DR3：运行中查询outputs并预存真实progress.docx/xlsx，再优雅重启隔离API/runner/sandbox并复核目标健康；健康失败立即停队。
CAP4按真实api.restart续跑事件触发三次重启，实际次数不足照实判红；DR支持成功或明确干净失败，重启断流后轮询终态、保留中间产物并核对失败零扣费，监控线程finally停止并join。
XL_TTL首轮快照后自然静置2400s，不发保活、不销毁或重启；第二轮清理前独立核旧会话404、正常入口重建及浏览回执，抓JSON/PNG，最终快照后覆盖模型同名采证。
FB_CONC仅临时替换`ruler-<stack>-sb`的MAX_SESSIONS=3并复核健康；三身份各限一域并发浏览，保持占用验第四路真实拒载、前三路存活，再释放核零；四路各自finally清理并归并原始事件/账单，最后恢复原配置，恢复失败停队。

B1-4：每批结束自动写`summary.json`、`runs.csv`、`report.md`，保留每次复跑；可靠性事故零容忍，`window_overlap`独立列出且排除主统计/做对率分母，故障/撞上限/重启题单列，空组标`na`。
离线重报：`python3 scripts/pico-deep-eval.py --report-only --archive-dir <批次或归档根目录> [--report-out <输出目录>] [--baseline <上次summary.json或逐题基线.json>]`；无需栈、时间窗、内存或前置检查，无网络/Docker调用。
基线交集逐题比较通过率、P50倍数与翻红；报告含全量明细，三份文件可重复生成；退出0=门槛全过，1=未过/空归档，2=路径或JSON错误。线性分位数只取有效run，积分以Decimal精确累加，越界积分不混入有效题目统计。

B2a接入E1–E8协调器：`--cases E1 --edu-base <edu> --pico-ui-base <pico> --edu-login drill.<教师>`；仅E组无需`--stack`，固定演练校ID并拒绝非`drill.*`账号；dry-run/report-only无需身份参数。
浏览器采用stdin/stdout逐行JSON：先接收spec，登录后发`session/conversation_id`、逐run发`run/run_id/status`，E5停止后发`stopped/run_id`，每步等待`{continue:true}`才续做，最后发`{type:result,evidence:回执}`；注入runner接受`checkpoint`回调及`stop`事件。口令仅走环境，令牌/个人账不入提示词或meta/evidence，隐藏truth不上传。
每run的`billing.json`含`case_id/runs`，账本客户端提供`pico_billing(run_id,status=...)`、`edu_ledger(run_id)`、`run_events(run_id)`及`lifecycle(conversation_id,cfg)`（复用现有stack执行守卫兼容客户端）；内存/截止/异常均取消服务端并核实释放、回收浏览器进程组；E5检查点须核零残留才放行，finally逐run采账，失败侧记unknown及脱敏异常类型；浏览器脚本由B2b提供，缺依赖绝不伪绿。
每run内部证据`billing.json`保留Pico原始`usage_events`（`pico_events`）、Edu逐行`edu_rows`（带`pico_event_id`）及`raw_reconciliation`（按事件 ID 逐笔核对 Decimal 金额，再核总额，缺行/重复行/重复ID/unknown/非有限数/总额不等都判红）；对外`reconciliation.csv`列不变，逐行证据只进内部`billing.json`。已结算的非失败轮缺原始事件判红。用量未知时保留本次读到的原始行，判红。Edu 轮询中途超时或探针报错时，保留本次轮询最后一次成功读取的明细（含空列表），本次从未读到则为 `null`。实扣记为 `unknown`，在 `billing_errors` 记录脱敏异常类型并判红，不读历史缓存。
E5在服务端写下`run.cancel_requested`后，以事件里的服务端Unix时间`at`为停止边界（不用运行时察觉取消的时刻）；runtime在取消/暂停出口发`run.stop_evidence`，记录`kind`（cancel/spend/wall）、`at`（取消轮用运行时出口时间，暂停轮用触发上限的Unix时间）和上游逐次请求账`requests`（每次实际发往上游的请求，含429/504失败与首分片前取消，记录Unix `at`与单调`mono`）。E5判停后模型调用数为`requests[*].at > 服务端取消时间`的数量，必须为0；缺证据、字段非法或停后新增调用都计入 E 组可靠性事故，整批判红。成功轮事件序列不变，不新增`run.stop_evidence`也不补`run.timing`。
E8在自身结算、下载后按同批每次执行的 `run_ids` 和 `stopped_run_id` 检查账单是否齐全，Decimal逐行核账并覆盖模型同名`reconciliation.csv`；unknown不当0、缺题/差额/failed 扣费、原始逐行对账失败均判红；cancelled / paused 按已用实扣，截图PNG与HAR必须独立存在且非空。

B2b-1：E组实跑须提供 `--edu-ledger-cmd '<只读账本适配器>'` 与 `--pico-probe-cmd '<探针适配器>'`，也可设 `PICO_DEEP_EVAL_EDU_LEDGER_CMD` / `PICO_DEEP_EVAL_PICO_PROBE_CMD`；缺失在派发前拒绝，dry-run/report-only无需配置。口令只从身份配置的环境变量读取；浏览器入口见 B2b-3。
两个命令均由 `shlex.split` 拆成参数列表、无shell执行、最多30秒超时（生命周期探针及HTTP认证/401重试共用绝对释放截止，逐次裁剪超时，截止后拒绝调用及迟到回执）；stdin/stdout均为单个JSON对象，失败退出、非法JSON、缺必需字段直接报错，stderr不进入证据。
- Pico探针：`{"action":"usage_events","run_id":"<id>"}` → `{"events":[{"id":"<event-id>","kind":"llm","points":"0.123","tokens_unknown":false,"estimated":false}]}`；kind为非空字符串，缺失按llm计；search/api/image按次或按张计费，points已知且estimated=false时不因tokens_unknown=true判未知，其余类型仍严格判未知；金额可为null，未知不当0。原始事件来自已有usage_events真源，绝不请求教师代理未注册的usage/events。
- Pico探针：`{"action":"residuals","conversation_id":"<id>","run_id":"<id>"}` → `{"residual_containers_after_stop":0,"residual_locks_after_stop":0,"workspace_idle":true}`；终态等待与残留轮询共用15秒宽限截止，三项清空立即放行，期满返最后采样，协调器同时核两项计数为0和workspace_idle=true才放行，否则判失败；迟到回执报错。
- Pico探针：`{"action":"lifecycle_state","conversation_id":"<id>"}` → `{"containers":{"<box-id>":"<run-id>"},"workspace":{"idle":false}}`。
- Pico受控关闭：`{"action":"close_sandbox","conversation_id":"<id>","session_ids":["<sid>"]}` → `{"<sid>":{"absent":true}}`；须关闭并验证指定会话已不存在。
- Edu账本：`{"school_id":"<演练校ID>","run_id":"<id>","pico_event_ids":["<event-id>"]}` → `{"rows":[{"pico_event_id":"<event-id>","points":"0.123"}]}`；只读查询 `public.pico_wallet_ledger` 的 `kind='debit' AND billed_to='member'` 原始行，严格按演练校、run及事件ID限定，不另建账本或换算积分。复查发现本轮新增事件时返回 `{"events_changed":true}`，跳过旧 ID 查询。协调器在同一账本截止时间内重采两侧，无法确认则判红。

#1646 起跑适配器（在仓库根目录执行，所有连接值由起跑方注入）：

```bash
# Python 环境已安装 requirements.txt，另装只读账本驱动：
python3 -m pip install 'psycopg[binary]>=3,<4'
# 宿主无 LibreChat node_modules 时，按 loadPlaywright 同样的搜索位置装依赖：
npm install --global --prefix "$HOME/.npm-global" sse.js@2.8.0
# Playwright 仍按 scripts/night-sandbox/lib.mjs 的 loadPlaywright 方式准备。
export PICO_DEEP_EVAL_API_CONTAINER='<目标 Pico API 容器标识>'
export PICO_DEEP_EVAL_EDU_DSN='<edu 只读 PostgreSQL DSN>'
# Docker 连接沿用 Docker CLI 的环境配置；API 容器内沿用现有数据库、runner、sandbox 配置。
export PICO_DEEP_EVAL_PICO_PROBE_CMD='python3 scripts/pico_deep_eval_adapters.py probe'
export PICO_DEEP_EVAL_EDU_LEDGER_CMD='python3 scripts/pico_deep_eval_adapters.py ledger'
# 起跑方自己从部署机的 edu 配置转接到 EDU_ACCEPT_PASSWORD，不打印口令或启用 shell 跟踪。
python3 scripts/pico-deep-eval.py --night 2 --cases E1 \
  --edu-base '<edu URL>' --pico-ui-base '<Pico UI URL>' --edu-login 'drill.<教师>' \
  --pico-probe-cmd "$PICO_DEEP_EVAL_PICO_PROBE_CMD" \
  --edu-ledger-cmd "$PICO_DEEP_EVAL_EDU_LEDGER_CMD" \
  --precheck-cmd '<无阅卷及负载核查命令>'
```

先单题 E1，再由线窗在深测窗口补跑 E1–E8。本适配器不接收口令；浏览器仍仅读 `EDU_ACCEPT_PASSWORD`。
`sse.js` 依次从仓库根 `node_modules`、LibreChat `node_modules`、`$HOME/.npm-global/lib/node_modules`、Node 标准解析位置加载；所有位置都没有时明确报缺包和安装命令并非零退出，包本身加载错误直接失败。
探针通过 Docker CLI 在目标 API 镜像的工作目录内运行仓内读取函数，使用镜像已有的 `app` / `pico_orchestrator`，不需要宿主安装产品包。数据库以 SQLite `mode=ro` 打开，不调用建表／迁移；用量复用 `usage_ledger.list_usage_events_for_run` 和 `usage_event_dict`，返回整个 run 的原始事件及同源积分，不走教师代理或截断列表。工作区复用 `WorkspaceKey.for_run` 与 runner 的 `outputs?idle_only=true`（200 空闲、409 有锁），容器复用 `pico_deep_eval_stack._StackPico.container_runs` 的标签和 `/workspace` 挂载匹配方法、`pico_deep_eval_special.StackOps` 的目标容器接入方式；锁计数沿用 stack 的 `int(not workspace.idle)` 口径。
关闭前先从 Task/Run/Event 真源核演练校、会话成员及所有点名 session 的 `sandbox.session` 归属，再经现有 sidecar destroy 接口核学校／成员权限并关闭点名会话，随后 GET 确认 `sandbox.session_not_found`；已不存在也须经 GET 核实。关闭前不做会触发截图与 TTL 清理的 GET。归属不符或其他错误直接失败，不关无权访问或未点名的会话。
`public.pico_wallet_ledger` 没有 `run_id` 列：ledger 先从上述 Pico 按 run 真源核所传事件全部属于该演练校 run，再用绑定参数按 school_id、事件 ID 以及 `kind='debit' AND billed_to='member'` 查原始行。PostgreSQL 连接强制只读事务和查询超时，积分只转数据库原始 decimal 文本，不重新计价；缺行保持缺行。两个命令均限时，字段缺失、非法 JSON、源读取失败或超时均 stderr 报原因、非零退出。

真实认证经edu登录→web-ticket→Pico免登Cookie→refresh；账单读取 `GET /api/pico/v1/usage/points`，生命周期读取tasks/run/events，取消经run/cancel。401只刷新重试一次；逐run采账从认证、钱包/积分HTTP到两个命令均共用min(本次宽限截止,守卫release_by)，不重置预算，截止后禁止请求且拒绝迟到结果；钱包必须HTTP 200可达。`/v1/usage/points`只用于判断结算是否完成，绝不当原始总数：Pico原始总数取只读探针`usage_events`逐行Decimal相加；Edu账本行带`pico_event_id`与原始事件逐行对，正分事件必须各有一行、零分/免费沙箱事件可无debit行，但任何重复行、重复事件ID、外来行、unknown、非有限数或总额不等都判红；failed 整轮必须 0 分（原 token unknown 不影响明确的 0 分）。

B2b-2：`scripts/pico_deep_eval_browser_lib.mjs` 提供演练校/附件守门、HAR脱敏、同源API的SSE与代理指标、run事件汇总及NDJSON握手纯函数；Node 22 ESM，零外部依赖，不发网络请求。
离线单测：`TZ=UTC node --test scripts/pico_deep_eval_browser_lib.test.mjs`。须将CDP `Network.requestWillBeSent`的`requestId`与`request.url`传入`onRequest`，以登记响应头前的传输失败；CDP回调的`ts`统一为毫秒（接线时将CDP秒值乘1000）；SSE跨度按有效事件首尾时间差计，主动刷新/停止须传`expectedDisconnect=true`，预期取消同时传`canceled=true`才豁免代理错误。
活跃耗时逐段对齐`pico_deep_eval_stack.py`的`run.timing`算法，按`api.restart`分段、扣重试等待、排除ask_user等待、合并重叠区间；缺任何段计时返回null。URL汇总只留origin+pathname；HAR另保留非敏感query。库不含Playwright主流程，真实E1–E8执行由后续B2b-3接入。

B2b-3：`scripts/pico_deep_eval_browser.mjs` 接入 E1–E8 Playwright 全链路与逐步 NDJSON 握手；口令仅读 `EDU_ACCEPT_PASSWORD`，工作阶段预留最多30秒在硬截止前关闭并脱敏，401共用原截止刷新；超时或宿主拒绝即失败退出。
离线单测：`TZ=UTC node --test scripts/pico_deep_eval_browser_lib.test.mjs scripts/pico_deep_eval_browser.test.mjs`；注入假页面/接口及真实子进程协议，不访问线上、不调用模型。
产物存 `out_dir/artifacts/`，E7 四版存 `artifacts/versions/v1–v4/`，E8 对账仍由 Python 协调器结算后生成；产物名单读现有 `cases.json`；文本及各旧版通过结果区现有预览入口核对实际请求的产物ID。
独立证据存 `out_dir/browser/<case_id>-final.png` 与 `browser/network.har`；上下文关闭后立即脱敏 HAR 并删除原始文件，口令、edu/Pico token、ticket 不进入错误、日志或回执；XHR流复用前端同一 `sse.js` 解析器（加载位置及独立安装见 B2b-1），final后主动收流记预期断开。
小文本兼容 inline 预览与浏览器 Blob 下载事件，仍独立核验 content API；E3/E4 关闭预览、展开处理过程后采集非空步骤，并在原截止内等待消息、步骤及产物完整恢复；服务端按 run + 事件 ID/seq/位置核对全部事件，页面按来源和消息分组，分开核对思考文本与工具步骤，只允许有同工具事件支持的末步草拟更新和运行态 8 行窗口滑动。
全部 E 题遇非预期 SSE 断连或代理错误均失败退出；`browser/failure.json` 留脱敏阶段、原因、run 与监控指标，失败现场存 `<case_id>-failed.png`，HAR 仍在关闭上下文后脱敏落盘。
