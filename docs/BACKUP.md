# pico 备份（pico#1270、#1735）

> 本文记录脚本配置与巡检口径；生产主机各定时单元实际启停与运行态以实时 `systemctl --user list-timers 'pico-*'` 为准，不以静态文档替代实时状态。

**外传暂停期间只启用本地三组单元。** 每天 02:10（主机时区）在 ECS 上打包，最近 3 份完整备份留在本机。每小时巡检，北京时间周一 03:30 恢复演练。本地备份和源数据同机，不能覆盖整机或整盘丢失。原 Google Drive 外传三组保持停用。

## 暂停期间的本地日备

`bash scripts/backup-pico.sh run-local` 与 `run` 共用锁和下表的打包流程。它不探代理、不切片、不调用 rclone。写完 `SHA256SUMS` 和时间戳标记 `COMPLETE` 后，整目录原子移入 `$PICO_BACKUP_LOCAL_DIR/<时间戳>/`。默认用工作目录旁的 `pico-backup-local`（默认路径 `/data/ops/pico-backup-local`），两处必须在同一文件系统。新备份落定后按时间戳从新到旧保留 `PICO_BACKUP_LOCAL_KEEP` 份（默认 3），跳过没有 `COMPLETE` 的目录。打包或移入失败会清理本次工作目录、写 FAIL 并告警，保留旧备。

`bash scripts/backup-pico.sh drill-local` 把最新一份带 `COMPLETE` 的本地备份硬链接（同文件系统，避免整份物理复制；跨文件系统回退复制）进演练目录，执行下文相同的恢复校验。`drill-local --corrupt` 先复制出独立的 `mongo.archive.gz` 再翻字节，不改动源备份。日备和演练分别写 `~/logs/pico-backup-local-status.json` 和 `~/logs/pico-backup-local-drill-status.json`，共用 `~/logs/pico-backup.log`。本地巡检单元用 `PICO_BACKUP_STATUS_JSON` 指向本地日备状态，沿用 26 小时门槛和 12 小时告警间隔。

合入部署后，由 `ops` 在 `/opt/pico` 安装本地用户单元并核对首份备份。先完成首备再启巡检，避免空状态告警。

```bash
install -m 0644 deploy/systemd/pico-backup-local*.{service,timer} "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user start pico-backup-local.service
cat ~/logs/pico-backup-local-status.json
stamp=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["detail"].split()[0])' < ~/logs/pico-backup-local-status.json)
(cd "/data/ops/pico-backup-local/$stamp" && test -f COMPLETE && sha256sum -c SHA256SUMS)
systemctl --user start pico-backup-local-watch.service
systemctl --user start pico-backup-local-drill.service  # 仅在北京时间 22:00–次日 06:00 执行
tail -n 30 ~/logs/pico-backup.log  # 核对 OK、DRILL_OK、watch FRESH
systemctl --user enable --now pico-backup-local{,-watch,-drill}.timer
systemctl --user list-timers 'pico-backup*'
systemctl --user is-active pico-backup{,-watch,-drill}.{timer,service}  # 外传均应为 inactive
pgrep -cx rclone  # 应为 0
```

## 恢复外传时

**仅在获准恢复后操作。** 先用 `systemctl --user disable --now pico-backup-local{,-watch,-drill}.timer` 停本地三组定时器，等在跑的本地服务结束，再用 `systemctl --user enable --now pico-backup{,-watch,-drill}.timer` 启原三组。两套演练共用临时目录和容器名，不能同时跑。

原方案每天 02:10（ECS 用户定时器 `pico-backup.timer`）把 pico 的数据打包，传到本机以外的 Google Drive `gdrive:pico-backup/<时间戳>/`，保留 15 天。脚本：`scripts/backup-pico.sh`，定时器：`deploy/systemd/pico-backup*.{service,timer}`。

原先 edu-core 的 `edu-backup-pico.timer`（每天 03:40，`edu-backup-ops.sh run-pico`，只备老师盘 + mongo 到 `gdrive:edu-backup/pico/`，不含 pico.db、pico_data、LibreChat 上传，没有演练和新鲜度告警）在 #1270 上线时停掉并 disable，edu-core 侧同步删掉安装项。旧备份留在 `gdrive:edu-backup/pico/`，由 edu 的 prune 按 15 天自然过期。

## 备份内容

| 文件 | 内容 | 怎么导 |
|--|--|--|
| `mongo.archive.gz` | LibreChat 对话 | `mongodump --archive --gzip` |
| `pico.db.gz` | 任务、账本（pico_data 里的 sqlite） | 一次性 API 镜像容器用 Python `sqlite3` 在线备份，上传前 `quick_check` |
| `pico-data.tgz` | pico_data 其余（会话、记忆）；不含 `*.bak*` 临时副本 | tar |
| `teacher-disks.tgz` | 老师盘 | tar |
| `librechat-files.tgz` | LibreChat 上传和图片 | tar |
| `meili.dump` | Meilisearch 索引（含向量）。从账本重建要把全库重新打一遍嵌入，又慢又花钱、还冲上游，所以照备 | `POST /dumps` |
| `SHA256SUMS` | 以上校验 | |
| `COMPLETE` | 完成标记，内容是时间戳。本地在移入前写入，外传在远端大小核对后最后上传 | |

- 仅外传时，大于 128 MB 的文件切成 `名字.part-000…` 分段上传：代理会在单个上传约 10 分钟后断开，分段后断了只重传那一段。`SHA256SUMS` 记的是整文件，演练时先拼回再校验。
- 日备和恢复演练共用工作目录 `${PICO_BACKUP_WORK:-/data/ops/pico-backup-work}`，默认与留存目录 `/data/ops/pico-backup-keep` 同在数据盘；可用 `PICO_BACKUP_WORK` 覆盖。
- 三个 tar 打的都是在用的目录：tar 读到一半有文件变了会退出 1，这时包是完整的，记一行日志照常往下走；退出 2 及以上才算失败（pico#1313）。包好不好由 sha256 和每周演练把关。
- 上传后用 `rclone check --size-only` 对一遍远端，对上了再传 `COMPLETE`；远端 `COMPLETE` 放好后才删本地临时目录。上传、远端核对、传 `COMPLETE` 任一步失败或在此期间收到 SIGTERM，本轮目录挪到 `${PICO_BACKUP_KEEP_DIR:-/data/ops/pico-backup-keep}/<stamp>/`，只留最近 7 份，由平台运维补传（#1419）。
- 日备定时器以 `ops` 运行，通过 Docker 从本地 `pico-api:v13` 镜像启动一次性容器，API 重建期间也可以拷库（#1419）。容器挂载 `pico_pico_data` 卷以便 SQLite 创建 WAL 的 `-shm`，源库以 `mode=ro` 打开。校验通过后，容器将快照交给本轮备份目录的属主，再由宿主压缩。
- 外传超时 6 小时（`TimeoutStartSec=6h`）：11-01 那次 2.14 GB 和 edu-core 备份抢代理，用了 2 小时 50 分（pico#1376）。打包阶段（导出、拷库、tar）失败时尚未设置留存用的 EXIT trap，半成品留在工作目录；被 SIGKILL 时也来不及执行 EXIT trap。所以每次开跑先（持锁）删掉工作目录里上次留下的时间戳目录（不碰留存目录）。
- 外传日备失败（包括 systemd 超时发出 SIGTERM）会写 `~/logs/pico-backup-status.json`（state=FAIL），并调用 `~/scripts/edu-backup-alert.py` 发信。日备、恢复演练和新鲜度巡检的运行日志只写 `~/logs/pico-backup.log`。
- 没跑起来（定时器停了、机器宕了）不会写 FAIL：`pico-backup-watch.timer` 每小时看一次，上次成功超过 26 小时就发信（12 小时内只发一封）。
- 通道：ECS 直连 Google 不通，走本机 sing-box 代理 `127.0.0.1:7893`（和 edu-core 备份同一个 rclone `gdrive` 远端）。

## 恢复演练

- `drill` 和 `drill-local` 默认只在北京时间 22:00 至次日 06:00 前启动。两组定时器均定在北京时间周一 03:30，白天补跑会被拒绝，等下周再跑。
- 北京时间 06:00（含）至 22:00（不含）启动会记日志并以非零码退出，不写演练状态、不发告警。显式加 `--allow-daytime` 可放行并记日志，可与 `--corrupt` 同用。
- MongoDB 和 Meilisearch 演练容器各限 `PICO_BACKUP_DRILL_CPUS`（默认 1 核）、`PICO_BACKUP_DRILL_MEMORY`（默认 `2g`，同步设 `--memory-swap`）与 `PICO_BACKUP_DRILL_BLKIO_WEIGHT`（默认 `100`）；对 `/` 与工作目录所在整盘（同盘去重）均限读、写速率 `PICO_BACKUP_DRILL_IO_BPS`（默认 `20mb`）及读、写 IOPS `PICO_BACKUP_DRILL_IO_IOPS`（默认 `400`）。Meilisearch 导入同时限 `--max-indexing-memory`（`PICO_BACKUP_DRILL_MEILI_INDEX_MEMORY`，默认 `512Mb`）和 `--max-indexing-threads`（`PICO_BACKUP_DRILL_MEILI_INDEX_THREADS`，默认 `1`），并通过 `TMPDIR=/meili_data/tmp` 把解压与排序临时文件落在工作目录盘、不写根盘 overlayfs，最多等 90 分钟。任一盘无法解析整盘时演练失败；中途收到 `SIGINT`/`SIGTERM` 时先停止并删除演练容器再清理本轮目录。

`bash scripts/backup-pico.sh drill`：拉带 `COMPLETE` 的最新一份（还在传、或传到一半被杀的目录没有标记，不挑；pico#1376），进临时容器恢复（`--network none`，不碰现网）。任何一项不过就失败、写 `~/logs/pico-backup-drill-status.json` 并发信，只有全过才打 `DRILL_OK`。`drill --corrupt` 故意改坏一个字节，用来证明坏包会在 sha256 这一步被拦下。它只检验演练本身：坏包被拦下就打 `CORRUPT_CAUGHT` 并以 0 退出，不写正式的演练状态、不发信，免得巡检把这次故意的失败当成真失败报警。只有坏包一路过了所有检查（`CORRUPT_MISSED`），才写 FAIL 并发信。逐项检查：
- sha256 全部对上；
- mongo 各集合条数（conversations、messages 不能为 0）；
- pico.db `quick_check` = ok，runs 条数 > 0；
- 各 tar 能完整读出、条目数 > 0；
- meili 导入后起得来，各索引文档数合计 > 0。

下载前用 GNU `df -BG --output=avail` 检查 `/` 和工作目录所在盘，分别至少可用 20 GB 和 30 GB（等于门槛放行）。可用 `PICO_BACKUP_DRILL_MIN_ROOT_GB`、`PICO_BACKUP_DRILL_MIN_WORK_GB` 覆盖门槛。不足时立即失败，详情包含路径、可用 GB 和门槛 GB，不调用 rclone 或启动恢复容器；`--corrupt` 在翻字节前遇到不足时以 `CORRUPT_PROBE_ERROR` 退出 1，保留正式演练状态。

临时库均绑定本轮目录：MongoDB 用 `$dir/mongo-db:/data/db`，Meilisearch 用 `$dir/meili-db:/meili_data` 和 `--db-path /meili_data/db`。Meilisearch 挂载覆盖镜像默认工作目录 `/meili_data`，使数据库 `db/` 和按相对路径创建的 `dumps/` 都落在本轮临时目录，避免非 root 用户写工作目录时权限不足。两个容器都以宿主当前用户的 `uid:gid` 运行，使恢复数据落在工作目录所在盘，宿主也能清理。退出时先 `docker rm -fv pico-drill-mongo pico-drill-meili`（同时删除匿名卷），再删除本轮目录。演练开跑前先确认有运行中的 API 容器，下载并校验后在取镜像前重新解析，避免蓝绿切换后仍查旧容器；显式设置 `PICO_BACKUP_API_CONTAINER` 时两次都使用覆盖值，不调用 `docker ps`。

仅在外传恢复后，在已安装 user unit 的主机上更新外传演练定时器（从部署目录运行）：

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
