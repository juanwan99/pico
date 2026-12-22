# Pico

**一个 AI、一套本事，在学校里坐三个位置**：侧边栏、Pico 工作台、学校智慧大脑（北极星见 [docs/WHAT-IS-PICO.md](docs/WHAT-IS-PICO.md) §1.1）。本仓管三个位置共用的引擎和 Pico 工作台（非网盘、非教务 SaaS）。

## 目标（校正）

详见 **[docs/LAW-NO-SELF-BUILD-THIN-ADAPTER.md](docs/LAW-NO-SELF-BUILD-THIN-ADAPTER.md) §0-supreme**（最高：禁止自搞一套 / 禁止重体系）· **[AGENTS.md](AGENTS.md)** 文首工作法 · **[docs/DIRECTION-NOW.md](docs/DIRECTION-NOW.md) §0-star v1.6（引擎与工作台）** · **[docs/TRUTH-FREEZE.md](docs/TRUTH-FREEZE.md) v3.1** · **[docs/WHAT-IS-PICO.md](docs/WHAT-IS-PICO.md)** · 开窗目录 **[docs/README.md](docs/README.md)**

协作入口只认 **[AGENTS.md](AGENTS.md)**（协作流程正本由它指向）；任务进度与证据以 **GitHub Issue/PR/SHA/CI** 为准。

| | |
|--|--|
| 产品 | 一个 AI，三个位置；引擎是通用 LLM · 办公（真 Word/Excel/HTML/PPT）与编程等复杂任务并列 · 体验上限 = WorkBuddy 六条 |
| 模型 | 云端 HTTPS API（现网 New API `openai-responses`，见 EXPERIENCE §34；对外只叫 Pico） |
| 编排 | **默认 = 真 Pi**（`health.default_runtime=pi-true`）；hosted / Kimi = 遗产回滚 |
| 办公 | 天花板 = 隔离 `sandbox_office_lib`；办公文档生成器 `generate_docx/pptx/xlsx_document` 已拆；生图 / 结构图 / 生成网页常驻 |
| 账本 | **仅 Pico**（禁止与 edu 双 AI） |
| 范围 | **代码只写本仓**（归属边界）；已与学校系统 edu-core 双向对接（委托票、业务查询、成品落场、用量导出） |
| 真源冻结 | **[docs/TRUTH-FREEZE.md](docs/TRUTH-FREEZE.md) v3.1** |
| 最高法律 | 禁止自搞一套体系 · 禁止做重体系 · 只允许薄适配 |

```text
最高：禁止自搞一套体系。禁止做重体系。
目标：一个 AI、三个位置（侧边栏 / Pico 工作台 / 学校智慧大脑）
引擎与工作台：Web 上 WorkBuddy 程度（六条）· 第一需求 = 长任务高质量跑完 · 办公（Word/Excel/HTML/PPT）与编程并列 · 能力并列 · 隔离工作区交上游 Pi
方案：回 Pico 整车 + 默认真 Pi + New API 脑/计量 + 隔离办公库
不做：自研第二套能力核、Dify 门脸终局、场景考卷当对标、双核并列真源
```

## 当前产品壳

**LibreChat** → [`apps/librechat`](apps/librechat)（MIT 魔改，接 Pico OpenAI 兼容 API）

| 服务 | 地址 |
|------|------|
| 产品 UI | `0.0.0.0:8080`（LibreChat） |
| Pico API | `127.0.0.1:18765`（内网；勿当预览首页） |

```bash
./scripts/run-product.sh
```
