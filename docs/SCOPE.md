# Scope split

| In Pico | In edu-cloud |
|---------|----------------|
| AI workspace UI | School membership, exams, grades, deploy |
| 默认唯一编排核 = 上游真 Pi；hosted loop / Kimi Agent 只回滚（TRUTH-FREEZE O1；选路：`services/orchestrator/pico_orchestrator/runtime.py:215`、`services/orchestrator/pico_orchestrator/true_pi/config.py:390`） | Business APIs and data owners |
| Model API keys & providers (AI) | Production OneFlow for school app |
| Generic artifacts | Domain tables (students, exams, …) |
| Tool interface | Tool implementations that read/write school DB |

File/object bytes for chat attachments may start minimal in Pico; full school file product remains an edu concern unless explicitly moved.
