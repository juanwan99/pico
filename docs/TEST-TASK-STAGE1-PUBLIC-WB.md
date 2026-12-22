> **STATUS: ARCHIVED（历史档案 · `#9712` 核销）** — 本文件为历史记录，不再作为现行目标、规格或过门；现行规范见 `AGENTS.md` 与 `docs/TRUTH-FREEZE.md`。

# 测试任务 · T-STAGE1-PUBLIC-WB

```
TYPE: TEST
PAIR: T-STAGE1-PUBLIC-WB
MODE: 公网浏览器优先 · 开放域 · 禁你好冒充交件
ACCEPT: docs/ACCEPT-STAGE1-PUBLIC-WB.md
```

## 用例矩阵

| ID | 小任务 | 公网步骤摘要 | EXCELLENT 见 ACCEPT |
|----|--------|--------------|---------------------|
| T-S1.1 | 入口 | 浏览器打开 /login 无证书警告 | §S1.1 |
| T-S1.2 | 登录 | 登录进工作台可输入 | §S1.2 |
| T-S1.3 | 派活 | 当场义工招募 Word 题开干 | §S1.3 |
| T-S1.4 | 产物 | 下载非空 OOXML/约定格式；UI 找得到 | §S1.4 |
| T-S1.5 | 改 | 同会话改周日+雨天 | §S1.5 |
| T-S1.6 | 短答 | 17+25→42 无文件 | §S1.6 |
| T-S1.7 | Skill | ≥3 可见；点选绑定 | §S1.7 |
| T-S1.8 | 停 | 过程可见；停止→cancelled | §S1.8 |
| T-S1.9 | 历史 | 点回先前任务 | §S1.9 |
| T-S1.10 | 失败 | 诚实中文 | §S1.10 |
| T-S1.11 | 回归 | pi-agent + DeepSeek + tip | §S1.11 |

## 包末报告

```text
## STAGE1 TEST ROLLUP
TIP:
| ID | grade | evidence |
| T-S1.1 | EXCELLENT|… | |
…
六条: 1__ 2__ 3__ 4__ 5__ 6__
STAGE1_PUBLIC_WB: PASS|FAIL
CLAIM-WB-DEGREE-WEB: NO
```
