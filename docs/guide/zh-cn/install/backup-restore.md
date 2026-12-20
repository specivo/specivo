---
description: 本页介绍如何完整备份与恢复自托管的 Specivo，包括导出 PostgreSQL 数据库、备份数据目录、恢复数据库和数据目录，以及按计划定期执行备份。
---

# 备份与恢复 {#backup-restore}

一份完整的 Specivo 备份包含两部分：**数据库转储**（所有工作项（Issue）、维基（Wiki）页面、评论和历史记录）和**数据目录**（附件以及内置数据库的文件）。两者要一起备份，才能保持一致。如果你用的是自己的数据库而不是内置数据库，转储和恢复方法见[使用自己的数据库](#with-your-own-database)。

## 备份 {#back-up}

### 1. 导出数据库 {#1-dump-the-database}

```bash
docker compose exec db pg_dump -U specivo specivo > backup.sql
```

这条命令把整个数据库以纯 SQL 格式转储到宿主机上的 `backup.sql`。如果你在 `.env` 中改过 `POSTGRES_USER` 或 `POSTGRES_DB`，请用对应的值替换 `specivo`。命令不需要密码：`db` 容器内的 `psql` 和 `pg_dump` 通过容器的本地套接字登录。

### 2. 备份数据目录 {#2-back-up-the-data-directory}

`SPECIVO_DATA_DIR`（默认为 `./specivo-data`）存放附件、日志、主题和内置 Postgres 的文件。将它打包归档：

```bash
tar czf specivo-data-backup.tar.gz specivo-data
```

把 `backup.sql` 和 `specivo-data-backup.tar.gz` 放在一起，存到宿主机之外的位置，并在文件名中加上时间戳，方便区分不同的快照。

### 3. 把 `SECRET_KEY` 和备份一起保存 {#3-keep-secret_key-with-the-backup}

`.env` 中保存着 `SECRET_KEY` 以及数据库和缓存的密码。把 `.env` 的副本和转储放在一起，存放位置的保护级别要与转储本身相同。Specivo 用由 `SECRET_KEY` 派生的密钥加密数据库中的部分机密信息：[单点登录](single-sign-on/index.md#the-client-secret)（SSO）提供商的客户端密钥，以及单点登录会话中保存的 ID 令牌。已登录的会话和令牌也依赖它。

!!! tip "停机以获得完全一致的快照"
    要让备份尽可能一致，数据库转储和数据目录归档的时间应尽量接近。如果需要严格的时间点快照，先停止整个服务栈（`docker compose stop`），完成归档后再重新启动。

## 恢复 {#restore}

恢复就是把转储导入数据库，并把数据目录放回原处。

### 1. 恢复数据目录 {#1-restore-the-data-directory}

在服务栈停止的状态下，用归档替换数据目录：

```bash
docker compose down
tar xzf specivo-data-backup.tar.gz      # restores ./specivo-data
```

### 2. 恢复数据库 {#2-restore-the-database}

启动数据库服务，把转储导入其中：

```bash
docker compose up -d db
docker compose exec -T db psql -U specivo specivo < backup.sql
```

必须加上 `-T` 参数，转储才能通过 stdin 流式导入。导入完成后，启动服务栈的其余部分：

```bash
docker compose up -d
```

登录并确认工作项、维基页面和附件都在。

### 3. 仅恢复数据后，重建 AI 使用汇总 {#ai-usage-summary-after-restore}

按上面的方法恢复完整转储时，AI 使用汇总会随使用记录一起恢复，无需其他操作。如果你是把**仅数据**导入已有的数据库结构（`pg_dump --data-only`、`pg_restore --data-only`，或复制部分表），请在服务栈启动后重建一次汇总：

```bash
make ai-usage-rollup ARGS='--rebuild'
```

预算检查和 AI 支出报表读取的是使用量的每日汇总（`ai_usage_daily` 及其待处理变更 `ai_usage_daily_delta`），使用记录上的触发器会在写入记录时同步更新它。仅数据导入在写入记录时不会执行这些触发器（`--disable-triggers`），或者汇总表与记录来自不同时间点，因此汇总会与记录对不上，预算和报表就会显示错误的金额。重建会在一个事务中根据使用记录重新计算汇总；在它完成之前，使用量的写入会等待。不带参数运行 `make ai-usage-rollup` 可以只检查汇总而不修改。

!!! warning "恢复到相同版本"
    转储必须恢复到它导出时所用的**同一 Specivo 版本**（相同的 `SPECIVO_VERSION`）。数据库结构必须与正在运行的镜像一致。如果需要把数据迁到更新的版本，先在原版本上恢复，确认一切正常，再[升级](upgrading.md)，这样数据库迁移才会按正确的顺序执行。

## 使用自己的数据库 {#with-your-own-database}

上面的命令针对内置的 `db` 容器。如果使用[自己的数据库](configuration.md#external-database-and-redis)，请用与服务器主版本相同（或更新）的 PostgreSQL 客户端运行 `pg_dump` 和 `pg_restore`，例如使用该主版本的数据库镜像。先把密码读入变量，避免它留在 shell 历史记录中：

```bash
read -rs PGPASSWORD; export PGPASSWORD
docker run --rm -e PGPASSWORD -e PGSSLMODE=verify-full -e PGSSLROOTCERT=/ca.crt \
  -v "$PWD/certs/db-ca.crt:/ca.crt:ro" pgvector/pgvector:pg19 \
  pg_dump -h db.example.com -U specivo -d specivo -Fc --exclude-extension=vector > specivo.dump
```

TLS 模式和 CA 文件按你的数据库要求填写（见 [TLS](configuration.md#database-tls)）；如果数据库位于你信任的网络中，可以去掉这三个 TLS 选项。`-Fc` 让 pg_dump 输出自定义格式，`pg_restore` 读取的就是这种格式。`--exclude-extension=vector`（pg_dump 17 及以上版本）把 pgvector 排除在转储之外：这个扩展由超级用户创建，非超级用户角色无法恢复它。

恢复时，从一个空数据库开始：按[数据库角色及其权限](configuration.md#database-role)中的说明准备好，由超级用户创建 `vector` 扩展，并停止 Specivo 的应用容器（`docker compose stop nginx api celery-worker celery-embeddings celery-beat`）：

```bash
docker run --rm -i -e PGPASSWORD -e PGSSLMODE=verify-full -e PGSSLROOTCERT=/ca.crt \
  -v "$PWD/certs/db-ca.crt:/ca.crt:ro" pgvector/pgvector:pg19 \
  pg_restore -h db.example.com -U specivo -d specivo --no-owner --no-acl --exit-on-error \
  --single-transaction < specivo.dump
docker compose up -d
```

如果服务器运行 PostgreSQL 15 或 16，请使用同一主版本的客户端，并在导出时省略 `--exclude-extension=vector`。
生成转储目录，删除其中与 vector 扩展有关的两个条目，再用 `--use-list` 将目录传给 `pg_restore`。
如果使用客户端容器，请把 `restore.list` 挂载到容器内并填写容器中的路径。其余恢复参数与上面的命令相同。

```bash
pg_restore --list specivo.dump |
  sed -E '/ EXTENSION - vector[[:space:]]*$/d; / COMMENT - EXTENSION vector([[:space:]]|$)/d' > restore.list
```

`--no-owner --no-acl` 把恢复出的所有对象都归到执行恢复的角色名下。恢复过程会以该角色创建 `pg_trgm`、`ltree` 和 `btree_gist`。如果恢复到另一个 PostgreSQL 主版本，恢复后要重建搜索索引（`docker compose exec api python -m specivo.cli.reindex_fts`）。托管数据库服务自带的快照同样可用；从快照恢复时，扩展保持原样。

## 哪些内容依赖 `SECRET_KEY` {#what-depends-on-secret_key}

数据库转储包含单点登录相关的表（`sso_providers`、`user_identities` 和 `sso_group_mappings`）以及会话，因此恢复后，提供商列表、已关联的账户和用户组映射都会一并恢复。

如果恢复到 `SECRET_KEY` 不同的实例，已保存的客户端密钥将无法读取：提供商列表会显示 **无法读取，请重新输入**，你需要逐个打开提供商，重新输入密钥。除此之外不会丢失任何数据。提供商从 `SPECIVO_SSO_SECRET_*` 变量读取的密钥不在数据库中，无需重新输入，但新实例上必须设置该变量。之前已登录的用户可能需要重新登录。

## 从数据库和备份中清除已彻底删除的文本 {#erasing-purged-text}

管理员[彻底清除转录稿中的遮盖内容](../projects/meeting-review.md#purging-redacted-text-permanently)后，Specivo 会立即删除数据库中的这段文本，任何页面、API 或智能体都无法再读到它。但 PostgreSQL 和你的备份可能还会保留副本一段时间：

- **旧的行版本。** PostgreSQL 不会原地覆盖被修改的行：旧版本会留在表文件中，直到 `VACUUM` 将其清理；即使清理之后，这些字节也可能留在磁盘上，直到空间被重新使用。autovacuum 会自行处理，但时间不由你决定。
- **预写日志（WAL）。** 每一次变更都会经过 WAL，这段文本也不例外。`pg_wal` 中的段文件在检查点之后会被回收，但回收只是重命名，不会擦除：旧字节会一直保留，直到被新的 WAL 覆盖。`wal_keep_size` 和复制槽会让段文件保留得更久。如果你归档 WAL（用于时间点恢复）或运行了副本，归档和副本会一直保留这些内容，直到归档保留策略将其删除。
- **备份。** 清除操作之前生成的每一份转储都包含这段文本，直到你把转储删除。数据目录的副本（其中有内置数据库的文件，包括旧的行版本和 WAL）如果是在执行下面的步骤 1 和步骤 2 之前生成的，同样包含这段文本。

`VACUUM` 只会移除没有任何打开的事务或副本仍需要的行版本：长时间运行的事务、复制槽或 `hot_standby_feedback` 都可能让这些行版本保留下来。

要尽快清除，请在业务空闲时执行以下步骤：

1. 重写曾经存放这段文本的表，使表文件中不再留有旧的行版本。`VACUUM FULL` 运行期间会锁住每张表（转录页面和编辑操作都要等它完成），所以请在非工作时间执行：

    ```bash
    docker compose exec db psql -U specivo specivo -c \
      "VACUUM (FULL, VERBOSE) conv.passage_redactions, conv.passage_revision_originals, conv.passage_revisions, conv.passages, public.concept_mentions;"
    ```

    普通的 `VACUUM`（去掉 `FULL`）不会锁表，它把旧版本标记为可用空间，但这些字节会留在磁盘上，直到 PostgreSQL 写入新数据将其覆盖：

    ```bash
    docker compose exec db psql -U specivo specivo -c \
      "VACUUM (VERBOSE) conv.passage_redactions, conv.passage_revision_originals, conv.passage_revisions, conv.passages, public.concept_mentions;"
    ```

2. 关闭当前的 WAL 段并强制执行检查点，让包含清除操作的段可以被回收：

    ```bash
    docker compose exec db psql -U specivo specivo -c "SELECT pg_switch_wal();" -c "CHECKPOINT;"
    ```

    只执行 `CHECKPOINT` 的话，包含清除操作的当前段仍在使用中。被回收的段文件会保留旧字节，直到 PostgreSQL 向其中写入新的 WAL。如果开启了 `archive_mode`，切换操作会把该段发送到你的归档：不再需要用于恢复时，删除早于清除操作的已归档段，或者交给归档保留策略处理。

3. 删除清除操作之前生成的备份，或等它们过期。例如，转储和数据目录归档以带日期的文件名（`backup-2026-12-10.sql`、`specivo-data-backup-2026-12-10.tar.gz`）保存在同一个文件夹中，保留期为 30 天：

    ```bash
    find /var/backups/specivo -name 'backup-*.sql' -mtime +30 -delete
    find /var/backups/specivo -name 'specivo-data-backup-*.tar.gz' -mtime +30 -delete
    ```

    只有当清除操作之前生成的最后一份备份也被删除后，这段文本才算从备份中消失。请告诉提出清除请求的人这需要多长时间（即你的备份保留期）。

如果使用自己的数据库，用 `psql` 连接该数据库，执行同样的 `VACUUM` 和 `CHECKPOINT`（托管服务可能不允许执行 `CHECKPOINT`；其自带的快照和时间点恢复会在各自的保留期内保留这段文本）。如果你改过 `POSTGRES_USER` 或 `POSTGRES_DB`，请用对应的值替换 `specivo`。

## 定期备份 {#schedule-regular-backups}

按计划执行数据库转储（例如每晚运行的 cron 任务），并在宿主机之外保留若干天的历史备份。从未验证过的备份不算备份：定期在一次性的临时实例上演练恢复，这样在真正需要之前，你就能确认整个流程可用。
