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

6 晚排程：第1晚 CAP/DF/DR；第2晚 F/E；第3晚已有 R/A/B；第4晚已有 N 50 run（并发固定2）；第5晚 XL30/XL60_MULTI/已有 LX；第6晚 XL60_SINGLE/XL_TTL。B1-2 使用 `--include-legacy` 直接读取原套件，不复制定义；第3晚读取全部 R（排除R00）/LT/LC/LH/LV，第4晚暂按 R04/R08/R16/LC1/LH2 各10次（R08/LC1取自卡面既有并发场景，五题名单尚待线窗核定），第5晚全部LX。此全套件计划的实际run数以dry-run为准，与历史方案132次口径尚需线窗核定，未启动实测。

`python3 scripts/pico-deep-eval.py --night 6 --dry-run` 可离线预览新增题排程及当前守门结果。
支持 `--night 1–6`、`--cases ID1,ID2`（与夜次取交集，保持题库顺序）、`--archive-dir PATH`、`--min-mem-mb INT`（默认8192）、`--precheck-cmd CMD`（可选，非shell执行，30秒超时）。外部前置命令负责确认无阅卷任务及宿主负载正常，退出非0即拒绝。
时间统一为 `Asia/Shanghai`；纯函数接受带时区的datetime。dry-run展示每题预计时长对应的当前守门结果，即使拒绝也退出0，不创建归档或执行任务；未知ID/空题单报错。实际入口每次派发重新守门，拒绝、执行失败或未跑完均退出非0；CAP/DF/DR/FB_CONC/XL_TTL明确拒绝为 `pending_b1_3`，E题为 `pending_b2`。未配外部命令时仅跳过该项，不代表已核查阅卷队列。

系统可靠性零容忍：崩溃、卡死、僵尸/锁残留、损坏/丢产物、假交付、断线/刷新/重启丢结果且无明确说明、失败/中止误扣、compaction_failed，任何一次均留run_id与原始证据，不能被复跑覆盖。`fail_clean` 要明确人话失败、保留中间产物、失败轮零扣费且可续问；`pause_or_fail_clean` 也允许有清晰暂停提示且能续做；`pass_or_fail_clean` 两种结局均需满足可靠性红线。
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
B1-2执行示例：`python3 scripts/pico-deep-eval.py --night 5 --include-legacy --cases XL30,XL60_MULTI,LX2 --stack deep-night5 --idx 0 --model pico-deep --seed 20261203 --archive-dir /data/pico-deep-eval --precheck-cmd '<外部阅卷与负载检查命令>'`。只通过 `pico-ruler-stack.sh info` 连接18800/18810/18820的隔离栈，拒绝生产18765；凭据只读隔离栈env，绝不归档。
每批目录为 `<YYYYMMDD-HHMMSS>-<6位hex>`，原子建目录碰撞重试；每次独立复跑在 `runs/<case>/r<round>-<uid>/` 留meta/evidence/grade、输入及本地truth、原始observations、最终artifacts与逐轮 `artifacts/turns/RNN/` 快照。同名产物按内容下载更新，历史批次/run/轮次不覆写。附件只允许当轮白名单普通文件，拒绝truth（含大小写与别名）、越界和路径穿越；隐藏truth仅交离线checker。
meta保留隔离栈REVISION、编排代码HEAD、实际题定义、模型与seed；evidence从run/events独立读取后端模型、压缩、看图、浏览URL与时序。active_work_seconds以run.timing.rounds_ms的运行时原始模型起点及工具事件累计片段并集（含自动续跑），扣除同一turn内model.retry.delay_ms退避、续跑等待、排队、轮间静置、上传、下载和判分；缺原始计时标未知，不以缓冲后的agent.step.created_at或SSE墙钟代替。visited_urls只记HTTP(S)浏览地址，预览sandbox://不计入；公开网题随prompt下发其allowed_domains。普通题逐题限制并发，N固定读meta的2，状态题独占；结束越窗即留证并停止补派。
可靠性采证复用隔离runner的idle_only输出清单、Docker标签与工作区挂载路径、Pico积分结算接口，记录原始cleanup/billing回执；先关联工作区相对路径再归档，保留终稿及versions/同名文件，ZIP先复用服务端zip_with_utf8_flag归一化再比较，同时保留原包SHA；仅成功轮明确声称新增/修改交付而缺件时记假交付，不凭文件名判定。03:45独立计时器停止派发并取消后台run，收尾确认完成后才撤销计时器；tasks/run监控失败仍取消已知run，按本题工作区挂载独立清理Pi容器，错误如实记录。按sandbox.session采集的ID经现成sidecar接口关闭Chromium/LibreOffice并查询确认会话消失。旧题判分容器及新增题grade_case（含所有LibreOffice重算）共用绝对截止；新增题在独立进程组判分，超时终止整组。确认run终态、工作区空闲、容器与会话释放后才归还并发名额，预留至03:50收尾；采证失败或未知不伪造0，清理失败停全批。离线client_factory的workspace文件清单须给出原包sha256及归一化后的delivery_sha256，并提供与_StackPico一致的monitor、container_runs、close_sandbox、grade、billing接口；executor可直接注入完整执行证据。B1-3/B2专用采证及B1-4报表未实现，本步无真模型实测。
