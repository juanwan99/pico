# 每日整跑清单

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

工作台左栏任务徽标验收（#1762，仅建校演练校，只在浏览器内改写任务列表响应，核对七种状态）运行 `node scripts/night-sandbox/p-workbench-ledger-status-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`。

工作台 Office 预览截断提示验收（#1901，仅建校演练校，结束时删除本次上传的文件和会话）运行 `node scripts/night-sandbox/p-workbench-office-preview-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`。

旧版浏览器代码高亮验收（#2023，仅建校演练校，需一条已有对话，只在浏览器内替换回复正文）运行 `node scripts/night-sandbox/p-legacy-code-live.mjs --base-url https://pico.aivia.asia --edu-login drill.t701 --edu-school dd792255-de1c-4c6e-a750-5b15c7a213c1`。
