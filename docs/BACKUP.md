# pico 备份（pico#1270）

每天 02:10（ECS 用户定时器 `pico-backup.timer`）把 pico 的数据打包，传到本机以外的 Google Drive `gdrive:pico-backup/<时间戳>/`，保留 15 天。脚本：`scripts/backup-pico.sh`，定时器：`deploy/systemd/pico-backup*.{service,timer}`。

**只留这一套。** 原先 edu-core 的 `edu-backup-pico.timer`（每天 03:40，`edu-backup-ops.sh run-pico`，只备老师盘 + mongo 到 `gdrive:edu-backup/pico/`，不含 pico.db、pico_data、LibreChat 上传，没有演练和新鲜度告警）在本卡上线时停掉并 disable，edu-core 侧同步删掉安装项。旧备份留在 `gdrive:edu-backup/pico/`，由 edu 的 prune 按 15 天自然过期。

| 文件 | 内容 | 怎么导 |
|--|--|--|
| `mongo.archive.gz` | LibreChat 对话 | `mongodump --archive --gzip` |
| `pico.db.gz` | 任务、账本（pico_data 里的 sqlite） | 一次性 API 镜像容器用 Python `sqlite3` 在线备份，上传前 `quick_check` |
| `pico-data.tgz` | pico_data 其余（会话、记忆）；不含 `*.bak*` 临时副本 | tar |
| `teacher-disks.tgz` | 老师盘 | tar |
| `librechat-files.tgz` | LibreChat 上传和图片 | tar |
| `meili.dump` | Meilisearch 索引（含向量）。从账本重建要把全库重新打一遍嵌入，又慢又花钱、还冲上游，所以照备 | `POST /dumps` |
| `SHA256SUMS` | 以上校验 | |
| `COMPLETE` | 传完标记：远端逐个文件大小对上之后最后传，内容是时间戳 | |

- 大于 128 MB 的文件切成 `名字.part-000…` 分段上传：代理会在单个上传约 10 分钟后断开，分段后断了只重传那一段。`SHA256SUMS` 记的是整文件，演练时先拼回再校验。
- 日备和恢复演练共用工作目录 `${PICO_BACKUP_WORK:-/data/ops/pico-backup-work}`，默认与留存目录 `/data/ops/pico-backup-keep` 同在数据盘；可用 `PICO_BACKUP_WORK` 覆盖。
- 三个 tar 打的都是在用的目录：tar 读到一半有文件变了会退出 1，这时包是完整的，记一行日志照常往下走；退出 2 及以上才算失败（pico#1313）。包好不好由 sha256 和每周演练把关。
- 上传后用 `rclone check --size-only` 对一遍远端，对上了再传 `COMPLETE`；远端 `COMPLETE` 放好后才删本地临时目录。上传、远端核对、传 `COMPLETE` 任一步失败或在此期间收到 SIGTERM，本轮目录挪到 `${PICO_BACKUP_KEEP_DIR:-/data/ops/pico-backup-keep}/<stamp>/`，只留最近 7 份，由平台运维补传（#1419）。
- 日备定时器以 `ops` 运行，通过 Docker 从本地 `pico-api:v13` 镜像启动一次性容器，API 重建期间也可以拷库（#1419）。容器挂载 `pico_pico_data` 卷以便 SQLite 创建 WAL 的 `-shm`，源库以 `mode=ro` 打开。校验通过后，容器将快照交给本轮备份目录的属主，再由宿主压缩。
- 超时 6 小时（`TimeoutStartSec=6h`）：11-01 那次 2.14 GB 和 edu-core 备份抢代理，用了 2 小时 50 分（pico#1376）。打包阶段（导出、拷库、tar）失败时尚未设置留存用的 EXIT trap，半成品留在工作目录；被 SIGKILL 时也来不及执行 EXIT trap。所以每次开跑先（持锁）删掉工作目录里上次留下的时间戳目录（不碰留存目录）。
- 日备失败（包括 systemd 超时发出 SIGTERM）会写 `~/logs/pico-backup-status.json`（state=FAIL），并调用 `~/scripts/edu-backup-alert.py` 发信。日备、恢复演练和新鲜度巡检的运行日志只写 `~/logs/pico-backup.log`。
- 没跑起来（定时器停了、机器宕了）不会写 FAIL：`pico-backup-watch.timer` 每小时看一次，上次成功超过 26 小时就发信（12 小时内只发一封）。
- 通道：ECS 直连 Google 不通，走本机 sing-box 代理 `127.0.0.1:7893`（和 edu-core 备份同一个 rclone `gdrive` 远端）。

## 恢复演练

`bash scripts/backup-pico.sh drill`：拉带 `COMPLETE` 的最新一份（还在传、或传到一半被杀的目录没有标记，不挑；pico#1376），进临时容器恢复（`--network none`，不碰现网）。`pico-backup-drill.timer` 每周日 13:00（主机时区）自动跑，避开 02:10–06:20 日备尾巴、06:00–11:00 夜窗与发版高峰、11:00 每日整跑和 14:30 库备份，演练当天新传完的备份。任何一项不过就失败、写 `~/logs/pico-backup-drill-status.json` 并发信，只有全过才打 `DRILL_OK`。`drill --corrupt` 故意改坏一个字节，用来证明坏包会在 sha256 这一步被拦下。它只检验演练本身：坏包被拦下就打 `CORRUPT_CAUGHT` 并以 0 退出，不写正式的演练状态、不发信，免得巡检把这次故意的失败当成真失败报警。只有坏包一路过了所有检查（`CORRUPT_MISSED`），才写 FAIL 并发信。逐项检查：
- sha256 全部对上；
- mongo 各集合条数（conversations、messages 不能为 0）；
- pico.db `quick_check` = ok，runs 条数 > 0；
- 各 tar 能完整读出、条目数 > 0；
- meili 导入后起得来，各索引文档数合计 > 0。

下载前用 GNU `df -BG --output=avail` 检查 `/` 和工作目录所在盘，分别至少可用 20 GB 和 30 GB（等于门槛放行）。可用 `PICO_BACKUP_DRILL_MIN_ROOT_GB`、`PICO_BACKUP_DRILL_MIN_WORK_GB` 覆盖门槛。不足时立即失败，详情包含路径、可用 GB 和门槛 GB，不调用 rclone 或启动恢复容器；`--corrupt` 在翻字节前遇到不足时以 `CORRUPT_PROBE_ERROR` 退出 1，保留正式演练状态。

临时库均绑定本轮目录：MongoDB 用 `$dir/mongo-db:/data/db`，Meilisearch 用 `$dir/meili-db:/meili_data` 和 `--db-path /meili_data/db`。Meilisearch 挂载覆盖镜像默认工作目录 `/meili_data`，使数据库 `db/` 和按相对路径创建的 `dumps/` 都落在本轮临时目录，避免非 root 用户写工作目录时权限不足。两个容器都以宿主当前用户的 `uid:gid` 运行，使恢复数据落在工作目录所在盘，宿主也能清理。退出时先 `docker rm -fv pico-drill-mongo pico-drill-meili`（同时删除匿名卷），再删除本轮目录。演练开跑前先确认有运行中的 API 容器，下载并校验后在取镜像前重新解析，避免蓝绿切换后仍查旧容器；显式设置 `PICO_BACKUP_API_CONTAINER` 时两次都使用覆盖值，不调用 `docker ps`。

合入部署后，在已安装 user unit 的主机上更新定时器（从部署目录运行）：

```bash
install -m 0644 deploy/systemd/pico-backup-drill.timer "$HOME/.config/systemd/user/pico-backup-drill.timer"
systemctl --user daemon-reload
systemctl --user restart pico-backup-drill.timer
systemctl --user list-timers pico-backup-drill.timer
```

## 真恢复（出事时，人工）

1. 停对应容器。
2. mongo：`docker exec -i pico-mongo-1 mongorestore --archive --gzip --drop < mongo.archive.gz`。
3. pico.db：解压后替换 pico_data 里的 `pico.db`（先删 `pico.db-wal` / `pico.db-shm`）。
4. tar：解到原卷。
5. meili：用 `--import-dump` 起。
