# 派发条（ARCHIVED · 历史模板）

```text
STATUS: ARCHIVED · 旧派发条模板，仅供历史查阅，禁止再用于派工
SUPERSEDED_BY: AGENTS.md（协作流程只认唯一通用任务协作规范正本 TASK-POLICY.md）
VOID_NOTE: 开窗戳 / `stamp-ok`、「本窗合一」、本窗对账自签收口均作废。
```

```text
【旧派发条 · 已作废 · 勿派发】
开窗戳：
同域在飞？ <无 / 本卡续 / #<n>>
残债新卡？ 否
———
派发 · T-改这里-ID
合同：https://github.com/juanwan99/pico/issues/<N>
一句话：<老师在 pico.aivia.asia 能看见什么>
禁止：部前关卡 · 直推 main · 残债新卡 · 证据 PR · 合了未部报 DONE · Closes 部前关卡 · 拆第二张 PR · 只改 STATE-NOW 的独立 PR · 请业主签卡 PASS · 焊提示词 · 窗里轮询 check-runs · 在 /opt/pico 改业务
经验：docs/EXPERIENCE.md · 点名 <最多3个编号>
工具：docs/TOOLING-CATALOG.md · 点名 <最多3个 id>（需要碰机时必含 tip-pin；合前必含 pr-ci-ready）
回执：评论 #<N> · live SHA=main · 1卡1PR · 结果句公网可见后本窗对账关
      收尾：三行已刷 · 本卡已关 · 同域 PR 已清 · 卫生勾完
      UI 卡：过门截图贴本回执（不进 PR）
起窗：本窗合一（写码 /home/ops/pico · 生产 /opt/pico 只 prod-update）
合前：bash scripts/pr-ci-ready.sh --pr N · 0 才合 · 1 订 subscribe-ci 再跑一眼 · 2 回原 PR 补

```
