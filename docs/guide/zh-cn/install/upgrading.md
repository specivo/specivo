---
description: 升级 Specivo 只需修改 SPECIVO_VERSION、拉取镜像并重启，数据库迁移会自动执行；升级前务必备份，需要回滚时把版本固定回上一个标签即可。
---

# 升级 {#upgrading}

升级 Specivo 就是换用更新的 `specivo/specivo` 镜像。容器的入口脚本会在启动时应用新的数据库迁移，所以升级通常只需要两条命令。

!!! warning "每次升级前先备份"
    迁移可能会修改数据库结构，而且不一定可逆。拉取新镜像**之前**，先导出数据库并备份 `SPECIVO_DATA_DIR`，
    参见[备份与恢复](backup-restore.md)。一旦出问题，这份备份就是你的退路。

## 1. 选择目标版本 {#1-choose-the-target-version}

在 `.env` 中固定要升级到的版本，让每次升级都是有意为之：

```bash
# .env
SPECIVO_VERSION=0.1.11
```

`SPECIVO_VERSION=latest` 总是拉取最新发布的镜像。试用时这样没问题，但对于要长期依赖的部署，请固定一个明确的标签，这样你才清楚当前运行的到底是哪个版本。

## 2. 拉取并重启 {#2-pull-and-restart}

```bash
docker compose pull
docker compose stop api celery-worker celery-embeddings celery-beat
docker compose up -d
```

`pull` 拉取新镜像；`stop` 停止应用容器，确保一次性服务 `init-data` 准备数据目录时没有应用容器在运行；`up -d` 重新创建容器。启动时，入口脚本会等待数据库就绪，并自动应用新的迁移，不需要你自己执行迁移步骤。

查看 API 日志，确认启动正常：

```bash
docker compose logs -f api
```

`api` 服务报告健康（healthy）后，升级就完成了。

## 回滚 {#rolling-back}

如果新版本运行异常，把版本固定回上一个标签并重启即可回滚：

```bash
# .env
SPECIVO_VERSION=0.1.10      # the version you were on before

docker compose pull
docker compose up -d
```

!!! danger "数据库结构已迁移时，可能需要恢复备份"
    如果失败的升级已经应用了迁移，数据库结构可能比旧镜像要求的更新，仅靠回滚镜像是不够的。
    这种情况下，先恢复升级前导出的数据库和备份的 `SPECIVO_DATA_DIR`，再启动旧镜像。
    这正是升级前必须备份的原因。

## 建议 {#tips}

- 在生产环境中每次只升级一个次版本，不要一次跨越多个版本。
- 拉取之前，先阅读目标版本的发布说明。
- 升级后做一次简单的冒烟测试：登录，打开一个工作项（Issue），执行一次搜索。

## 升级 PostgreSQL {#upgrading-postgresql}

每个 Specivo 版本都支持当前和上一个 PostgreSQL 主版本；只有在本页的升级说明明确写出时，某个版本才会停止支持某个主版本。新版本可能把内置的默认数据库换成更新的主版本；在你升级之前，只需在 `.env` 中加一行，就可以继续使用上一个主版本。

| PostgreSQL | 状态 |
|---|---|
| 18、19 | 已测试并受支持。内置默认版本为 19（自 0.17.0 起）。 |
| 低于 18 | 自 0.19.0 起不支持。Specivo 拒绝启动。 |

本节讲的是**内置**数据库（`db` 服务）。如果使用[自有数据库](configuration.md#external-database-and-redis)，请用数据库服务商提供的工具升级，然后按[升级外部数据库](configuration.md#upgrading-an-external-database)中的说明检查数据库，并重建一次搜索索引。

### 为什么需要脚本 {#why-a-script}

数据库镜像把每个主版本的文件放在数据目录下各自的子目录中（`<SPECIVO_DATA_DIR>/postgresql/18`、`.../19`）。新的主版本无法读取旧主版本的文件，所以数据必须先导出再恢复。如果只修改 `SPECIVO_PG_IMAGE`，数据库会拒绝启动，应用也无法运行，`db` 的日志会显示：

```text
Specivo: this image runs PostgreSQL 19, but the data directory holds: /var/lib/postgresql/18/docker (PostgreSQL 18)
  Starting would create an empty database, so the database does not start.
```

把 `SPECIVO_PG_IMAGE` 改回原值，运行 `docker compose up -d` 恢复到之前的状态，然后使用脚本升级。

### 开始之前 {#before-you-start}

- **备份**：和每次升级前一样（参见[备份与恢复](backup-restore.md)）。
- **目录布局**：脚本只迁移采用 PostgreSQL 18 及更高版本布局的数据库（`<SPECIVO_DATA_DIR>/postgresql/18/docker`），Specivo 自内置 PostgreSQL 18 起一直使用这种布局。其他布局脚本会拒绝处理。
- **服务器设置**不会带过去：新服务器以镜像的默认设置启动。如果你用 `ALTER SYSTEM` 改过设置（脚本会就此给出警告），或者手动编辑过 `postgresql.conf` 或 `pg_hba.conf`，升级后需要重新设置。
- **磁盘空间**：脚本要求同一块磁盘上的可用空间约为 `<SPECIVO_DATA_DIR>/postgresql/18` 大小的两倍，再加 512 MB：一份用于导出文件，一份用于新数据库。脚本在做任何改动之前会先检查这一点。
- **停机时间**：从开始导出到在新数据库上运行起来，这段时间 Specivo 处于离线状态。小型实例不到一分钟（我们测试时，一个 75 MB 的数据库用了 31 秒）；数据库越大，耗时越长。搜索索引在最后重建，这时 Specivo 已经恢复运行。

### 执行升级 {#run-the-upgrade}

0.18.0 之前版本的离线包不包含 `scripts/pg-upgrade.sh`。如果你的离线包较旧，可以从仓库克隆中按你所用版本的标签取出脚本（以 0.17.0 为例：
`git show v0.17.0:scripts/pg-upgrade.sh > scripts/pg-upgrade.sh && chmod +x scripts/pg-upgrade.sh`），
或者使用 0.18.0 及更高版本的离线包，其中已包含该脚本。

在 Specivo 目录（即 `docker-compose.yml` 和 `.env` 所在的目录）下，在整套服务仍运行于旧主版本时执行：

```bash
scripts/pg-upgrade.sh pgvector/pgvector:pg19
```

脚本会先请你确认（`--yes` 可跳过询问），然后：

1. 检查新主版本确实更新、该主版本的数据库尚不存在，以及可用磁盘空间是否足够。
2. 停止应用容器（`nginx`、`api` 和各个 Celery worker），保持 `db` 运行。
3. 把角色和数据库导出（`pg_dump`，自定义格式）到
   `<SPECIVO_DATA_DIR>/postgresql/pg-upgrade`。
4. 在旧主版本旁边启动新主版本，把导出文件恢复进去，并运行 `ANALYZE`。
5. 比较新旧数据库中每张表的行数和数据库迁移版本号，并对新数据库运行[数据库检查](configuration.md#database-check)。只要有任何差异，脚本就会在切换之前停止。
6. 把新数据库移动到位（`<SPECIVO_DATA_DIR>/postgresql/19`），在 `.env` 中设置
   `SPECIVO_PG_IMAGE`（原文件保留为 `.env.before-pg-upgrade`），启动 Specivo 并重建搜索索引。

PostgreSQL 19 对部分单词的词干提取方式与 18 不同（例如英文中的 *organization* 和 *biologist*），而恢复出来的搜索索引里保存的仍是 18 的词干，所以脚本要重建索引。如果最后这一步失败，重新运行脚本，或者手动重建：在 **管理 → 设置** 下点击 **立即重建索引**，或运行 `docker compose exec api python -m specivo.cli.reindex_fts`。

如果脚本在切换之前因错误停止，旧数据库保持原样：排除原因后重新运行脚本（它会从新的导出重新开始），或者用 `docker compose up -d` 在旧数据库上启动 Specivo。如果脚本在切换之后停止，再运行一次：它会先确认旧数据库在此期间没有变化，然后完成剩下的步骤。

### 回滚 {#roll-back}

脚本对旧数据库只读不写，并且原样保留它的目录。要退回旧版本：

```bash
docker compose stop nginx api celery-worker celery-embeddings celery-beat
# .env
SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
docker compose up -d
```

升级之后在 Specivo 中写入的内容不在旧数据库里。回滚并继续使用 Specivo 之后，新数据库就过时了：`db` 服务会拒绝启动它，脚本也会拒绝复用它。再次升级之前，先把它挪走，例如把
`<SPECIVO_DATA_DIR>/postgresql/19/docker` 重命名为 `docker.old`（需要 root 权限）。

### 释放空间 {#free-the-space}

Specivo 在新主版本上稳定运行一段时间后，可以删除旧主版本的目录和导出文件（这些文件属于数据库容器的用户，所以需要 root 权限）：

```bash
sudo rm -rf <SPECIVO_DATA_DIR>/postgresql/18 <SPECIVO_DATA_DIR>/postgresql/pg-upgrade
```

删除之后，除了你的备份，就没有别的退路了。

## 升级到 0.19.0 {#upgrading-to-0190}

### PostgreSQL 18 是最低版本（迁移 `0156`） {#postgresql-18-is-the-minimum-migration-0156}

Specivo 0.19.0 需要 PostgreSQL 18 或更高版本，在更旧的服务器上拒绝启动。读取一段审计日志时会使用
PostgreSQL 18 新增的 B-tree 索引跳跃扫描，因此迁移 `0156` 删除了审计日志 `created_at` 上的 BRIN
索引。删除时会在审计日志上短暂持有排他锁，最多等待 10 秒；如果放弃了，请重新执行升级。内置的 `db`
服务已经运行 PostgreSQL 19。如果外部数据库低于 18，请先
[升级数据库服务器](configuration.md#upgrading-an-external-database)，再升级 Specivo。

### 转写历史保留在同一个月份中（迁移 `0157` 到 `0159`） {#transcript-history-stays-in-one-month-migrations-0157-to-0159}

转写内容按月份分区存储。现在，一次脱敏的记录以及它隐藏的历史记录都保存在其段落所在的月份（段落已不存在时，
取被隐藏记录中最新的月份），因此每个月份都可以完整地从默认分区中拆出并删除，删除较早的月份也不会带走仍然
保留的段落的脱敏记录。迁移 `0157` 会移动旧版本存放在其他月份中的记录（会议跨越月末，被拆分后又被脱敏）。
被移动的历史记录会获得新的 id：API 中某条修订的 `id` 可能在脱敏隐藏它时改变。之前写入的审计事件保留旧 id。
如果某个月份仍被其他月份指向，`/health/` 会报告 `"partitions": "blocked"`，仪表盘的“会话存储”部分会列出
该月份。这样的月份留在默认分区中，永远不会被删除。健康状态读取的是每日分区任务的结果（升级后 worker
运行一次之前显示 `unknown`）。

现在改期会议时，其转写段落的时间也会随之移动。迁移 `0159` 会修正升级前已改期会议中带时间偏移的段落时间（其他段落保持不变）。每个段落仍留在
存储时所在月份的分区中：删除某个月份时，改期会议的记录随其存储时的月份一起删除，而不是按会议的新日期。

迁移 `0158` 为转写中指向用户、API 密钥、智能体会话和外部参与者的列添加索引，删除其中之一时不再扫描整个转写
历史。索引在 Specivo 继续写入时创建（`CREATE INDEX CONCURRENTLY`，逐个分区）；在大型实例上需要几分钟。
升级无需您做任何操作。

### 搜索查询由 `celery-embeddings` 嵌入，`api` 保持精简 {#search-queries-are-embedded-by-celery-embeddings-the-api-stays-small}

`api` 不再加载嵌入模型。此前，每个 `api` 进程在启动后的第一次混合搜索或语义搜索时加载模型，容器内存从约 300 MB 涨到约 1 GB；内存上限为 1 GB 的容器会在这次搜索时被内核终止。现在，本来就为建立索引持有模型的 `celery-embeddings` worker 同时嵌入搜索查询，并通过 Valkey 返回向量。结果不变：模型和 `query: ` 前缀与之前相同，查询缓存仍然回答重复的查询。

**内置的 Compose 文件无需修改**，`.env` 也无需修改：`celery-embeddings` 本来就在运行，`SEARCH_QUERY_EMBEDDER=worker` 是默认值。升级之后：

- `api` 容器约需 300 MB。如果你曾为模型调高它的内存上限，可以调回去（1 GB 绰绰有余）。`celery-embeddings` 仍需约 1 GB。
- `celery-embeddings` 停止期间，或启动后加载模型的几秒内，混合搜索返回关键词匹配，`api` 日志会说明嵌入 worker 没有回答。搜索最多等待 `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` 秒（默认 3）。
- **自己的 Compose 文件中没有 `celery-embeddings`：** 设置了 `EMBEDDING_QUEUE=celery` 时，由通用的 `celery-worker` 回答查询，它的每个进程在第一次查询时加载模型（每个进程要预留一份模型内存）。完全没有 Celery worker 时，在 `.env` 中设置 `SEARCH_QUERY_EMBEDDER=local`，像以前一样在 `api` 中嵌入。
- 请求和回复使用由 `SECRET_KEY` 派生的密钥加密，所以 `api` 和 `celery-embeddings` 需要相同的 `SECRET_KEY`；内置的 Compose 文件已经把 `.env` 中的值提供给两者。使用自己的 Valkey 时，见[搜索查询在哪里嵌入](configuration.md#query-embedding)。
- `make backfill-embeddings` 现在在模型所在的 `celery-embeddings` 中运行，而不是在 `api` 中（设置了 `EMBEDDING_QUEUE=celery` 时：`make backfill-embeddings EMBED_SERVICE=celery-worker`）。对应的命令是 `docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings`。
- MCP 搜索工具现在按用户限速：每分钟 `SEARCH_RATE_LIMIT_PER_MINUTE` 次（默认 60），与页面和 REST API 上登录用户的搜索相同。`specivo_search` 和带 `query` 的 `specivo_who_knows` 共用这一额度。超过后，工具返回 `rate_limit_exceeded` 以及需要等待的秒数。

见[搜索查询在哪里嵌入](configuration.md#query-embedding)。

### 附件清理 {#attachment-clean-up}

新增的每晚任务（UTC 02:40）会删除所属问题、页面、评论或会议已不存在的附件记录，然后清理附件目录中超过一天、
没有任何记录指向的文件。升级后的第一次运行还会带走旧版本遗留的内容，例如已删除项目的文件。请在此之前备份
附件目录。

清理不会立即删除文件：它把文件移到附件目录内的 `.sweep-trash/<YYYY-MM-DD>/`，并在 14 天后删除这个日期文件夹
（`ATTACHMENT_SWEEP_TRASH_DAYS`）；在 `dry_run` 或 `off` 模式下，回收站永远不会被清除。要撤销某一晚的清理，
先修好数据库（或设置 `ATTACHMENT_FILE_SWEEP=off`），再把文件以硬链接的方式放回去，例如
`docker compose exec celery-worker sh -c 'cd data/attachments && cp -al -n .sweep-trash/2026-12-20/. . && rm -r .sweep-trash/2026-12-20'`
（如果你修改过 `ATTACHMENT_UPLOAD_DIR`，请 `cd` 到该目录）。见[附件清理回收站](configuration.md#attachment-sweep-trash)。

如果想先看看它会带走什么，在 `.env` 中设置 `ATTACHMENT_FILE_SWEEP=dry_run` 并重启 `celery-worker`。worker 日志会
逐个列出文件及其大小和修改时间，不会移动任何文件；孤立的附件记录仍会被删除，但它们的文件会保留。确认列表无误
后改回 `delete`（默认值），或设为 `off` 保留所有文件。

当将要移走的文件超过 1000 个，或超过 25 个且超过文件总数的 10% 时，清理会自行停止，不移动任何文件，并记录一条
`ERROR` 日志。如果升级后的第一次清理就这么大，而列表确实无误，请在 `.env` 中把
`ATTACHMENT_FILE_SWEEP_MAX_FILES`（必要时还有 `ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT`）临时调高一晚，重启
`celery-worker`，第二天再删掉这一行。附件目录只能属于一个实例。这些设置见[配置](configuration.md#key-variables)。

## 升级到 0.18.0 {#upgrading-to-0180}

### 关联历史重新按各自一侧显示 {#relation-history-shows-each-side-again}

从 0.14.0 到 0.17.x，以 `follows`、`blocked`、`duplicated` 或 `copied_from` 类型创建的关联，写入两个工作项的历史记录时类型是反的（“A 后继于 B”在 A 上显示成了“先于 B”）。迁移 `0107` 会修正所有仍然存在的关联对应的历史条目。你不需要做任何事：`api` 容器启动时它会自动运行。

已删除关联留下的条目无法与正确的条目区分开，因此仍保留反向的类型。

### 录制文件元数据与 `celery-media` worker {#recording-metadata-and-the-celery-media-worker}

0.18.0 使用 ffprobe 读取会议录制文件的时长和编解码器，这项工作在一个新的、隔离的
`celery-media` 容器中进行（参见[录制文件元数据](configuration.md#recording-metadata)）。

1. 在 `.env` 中添加 `MEDIA_VALKEY_PASSWORD`（重新运行 `make configure`，或添加一个由字母、数字和 `-._~` 组成的随机值）。没有它，Compose 会停止并提示“MEDIA_VALKEY_PASSWORD is not set”。内置的 Valkey 会用它创建 `specivo-media` 用户。
2. 换用新的 `docker-compose.yml`：它新增了这个服务，以及一个 Valkey 也会加入的内部网络 `media`。如果 `REDIS_URL` 指向你自己的服务器，请在那里创建该用户并设置
   `MEDIA_REDIS_URL`（参见配置页面）。
3. 照常运行 `docker compose up -d`。

镜像现在包含 Debian 的 `ffmpeg` 软件包，因此磁盘占用增加约 585 MB。迁移
`0110` 添加元数据列，并把已存储的录制文件标记为待处理；worker 会在一小时内探测它们。新的录制文件存放在 `attachments/meeting-media/` 下，这是媒体 worker 唯一能看到的目录。如果 ffprobe 无法把上传的文件识别为带声音的录制文件，该文件会被删除，会议中会说明原因（参见
[无法读取的上传文件会被删除](configuration.md#rejected-recordings)）。已存储的录制文件在被 worker 探测时同样适用这条规则，所以请先备份数据目录。`celery-media` worker 现在在自己的进程中一次只运行一个任务（`--pool=solo`）；请换用新的 `docker-compose.yml`。

录制文件通过 `GET /api/v1/projects/<key>/meetings/<n>/media/stream/` 播放，通过
`.../media/download/` 下载（即会议中的 `media.url` 和 `media.download_url`）。如果探测某个录制文件时 ffprobe 崩溃，该文件只能下载：`media.download_only` 为 true，`media.url` 为 null，流式播放路由返回 `409 media_download_only`。通用的附件路由对录制文件返回 `404`，对管理员也是如此。请换用新的
`nginx/default.conf`：它为这些路由新增了一个 location。如果前面有你自己的代理，请确保它为这些路由转发 `Range` 请求头，并且不缓存响应。

### 工作项会记录智能体是替谁创建的 {#issues-remember-whom-an-agent-created-them-for}

迁移 `0119` 添加 `issues.on_behalf_of_id`，并根据每个工作项的创建历史填充它（参见[使用专用的服务账户](../ai-agents/api-keys.md#use-a-dedicated-service-account)）。
它会自动运行，你不需要做任何事。在此版本之前由 AI 智能体（AI agent）创建且没有描述的工作项，没有这样的历史条目，因此保持未标记状态。

智能体自己的工作项现在跟随它所服务的人（参见
[智能体替某人创建的工作项](../ai-agents/api-keys.md#issues-an-agent-creates-for-a-person)）。
为某人工作的智能体，不再把自己创建但未标记的工作项算作自己的：如果它的角色只能看到自己的工作项，它就看不到这些工作项了；无论是什么角色，它都看不到其中的私有工作项；它还会失去仅凭作者身份才拥有的权限（把讨论标记为已解决、仅凭 *创建工作项* 权限添加文件）。要统计这类工作项，以数据库所有者身份运行：

```sql
SELECT i.id, i.subject, u.login
  FROM issues i JOIN users u ON u.id = i.author_id
 WHERE u.is_service_account AND u.works_for_id IS NOT NULL AND i.on_behalf_of_id IS NULL;
```

如果智能体仍然需要其中某些工作项，把它们指派给它，或者给它一个能看到所有工作项的角色。
只有当某个智能体一直为同一个人工作时，你才可以自己把它的工作项标记为替那个人创建：
`UPDATE issues SET on_behalf_of_id = <person id> WHERE author_id = <agent id> AND on_behalf_of_id IS NULL;`

### 数据库结构清理 {#schema-clean-up}

迁移 `0108` 让数据库与模型保持一致：两个 API 密钥列改为 `BIGINT`，
`external_systems.is_active` 改为 `NOT NULL`，并删除三个未使用的索引。迁移
`0109` 把 `ai_usage_entries` 和 `agent_work_activities` 中上报程序的 API 密钥列也改为
`BIGINT`。两者都会自动运行，你不需要做任何事。修改列类型会在排他锁下重写整张表（`0108` 涉及 `journals` 和 `agent_sessions`，
`0109` 涉及 `ai_usage_entries` 和 `agent_work_activities`），所以在大型实例上，这次升级可能需要几分钟的停机时间。

迁移 `0114` 把评论、历史条目和搜索分块的 id 改为 `BIGINT`，删除已被其他索引覆盖的索引，并为之前没有索引的外键建立索引。它会自动运行。它会重写 `journals`、`journal_details`、`search_sources`、`search_chunks`、
`chunk_embeddings`、`attachments`、`import_id_map` 以及指向 `journals` 的表，所以这次升级比平时耗时更长，其中大部分时间花在重建 `chunk_embeddings` 的向量索引上。一旦有 id 超出 `INTEGER` 范围，它的降级就会拒绝执行。

迁移 `0115` 把向量嵌入存储为半精度向量（`halfvec`），每个嵌入模型一个分区，每个分区有自己的向量索引。它会自动运行：复制已存储的向量（不会重新计算嵌入）并重建向量索引，后者占了大部分时间；之后向量嵌入占用的磁盘空间约为原来的一半。旧表要到迁移完成时才会删除，所以需要有足够的可用磁盘空间同时容纳新旧两份数据。它的降级会恢复旧表，其中的向量已舍入为半精度。

## 升级到 0.17.0 {#upgrading-to-0170}

### 内置数据库现在是 PostgreSQL 19 {#the-bundled-database-is-now-postgresql-19}

除非 `.env` 中的 `SPECIVO_PG_IMAGE` 另有指定，`db` 服务现在运行 `pgvector/pgvector:pg19`。现有的内置数据库是 PostgreSQL 18，所以执行 `docker compose pull` 和
`docker compose up -d` 之后，数据库会**拒绝启动**并说明原因（参见
[为什么需要脚本](#why-a-script)）；在你从下面两种做法中选定一种之前，Specivo 无法运行：

- **迁移到 PostgreSQL 19**（推荐）。脚本通过 `--from` 在 18 上启动你的数据库，迁移数据并切换 `.env`：

    ```bash
    scripts/pg-upgrade.sh --from pgvector/pgvector:pg18 pgvector/pgvector:pg19
    ```

    请先阅读[升级 PostgreSQL](#upgrading-postgresql)：做好备份，检查磁盘空间。

- **暂时留在 PostgreSQL 18**，0.17.0 仍然支持它：

    ```bash
    # .env
    SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
    ```

    然后运行 `docker compose up -d`。以后再用 `scripts/pg-upgrade.sh pgvector/pgvector:pg19` 升级。

要完全避免这次停机，请在拉取 0.17.0 **之前**就把这一行加到 `.env` 中。如果使用
[自有数据库](configuration.md#external-database-and-redis)，则没有任何变化。

## 升级到 0.16.0 {#upgrading-to-0160}

0.16.0 会运行十个数据库迁移，从 `0092` 到 `0101`。和每次升级一样，它们在 `api` 容器启动时自动运行。请先照常做好[备份](backup-restore.md)：第一个迁移会删除数据（见下文），没有导出文件就无法退回 0.15.0。

| 迁移 | 作用 |
|---|---|
| `0092` | 替换通知表和通知偏好表（见下文）。需要 PostgreSQL 15 或更高版本；内置镜像为 PostgreSQL 18。 |
| `0093` | 为历史记录添加两个索引，让删除用户更快。 |
| `0094` | 记录每条工时记录的来源（`source`）。现有记录变为 `manual`。 |
| `0095`、`0096` | 存储测得的智能体工时和智能体工作动态。 |
| `0097` 至 `0101` | 添加代理会话相关的表和字段。`0097` 还会对部分现有连接重新分类，并清除它们的客户端名称和版本；不会删除任何行。 |

### 通知功能重建，旧通知会被删除 {#notifications-are-rebuilt-and-old-ones-are-deleted}

通知现在有类型、原因以及已读和已完成状态；同一工作项上的重复事件在未读期间会合并为一组。迁移 `0092` **会删除所有现有通知以及每个人的通知偏好**。所有人都从默认设置开始，可以在
[通知设置](../notifications/settings.md)中重新设置。所关注工作项的状态和字段变更邮件现在默认**关闭**；其他邮件遵循[通知](../notifications/index.md#e-mail)中说明的新的延迟与合并规则。

已读或已完成的通知在最后一次事件发生 90 天后删除，未读通知在两倍于此的时间后删除。
在 `.env` 中设置 `NOTIFICATION_RETENTION_DAYS` 可以调整（`0` 表示全部保留）。

通过 MCP、仓库钩子、提交命令和完成冲刺所做的评论与变更，现在会像在浏览器中所做的变更一样发送通知；在工作项描述中使用 @提及，也会通知新提到的人。

### 实时更新需要代理放行 WebSocket {#live-updates-need-websockets-through-your-proxy}

已登录的页面现在会在 `/ws/`（位于 `STEALTH_PREFIX` 之后）保持一个 WebSocket 连接，用于实时更新。
请换用随版本提供的新 `nginx/default.conf`，其中有针对该路径的配置块。如果你用自己的文件替换了它，或者 Specivo 前面还有别的代理，请按
[实时更新（WebSocket）](configuration.md#live-updates-websockets)操作：允许 `/ws/` 上的协议升级，让空闲连接保持的时间远超过 25 秒，并原样传递 `Host`，或者把 `APP_URL` 设置为用户实际访问的地址。在此之前，页面会退回到每分钟检查一次通知。
如果你自己启动 uvicorn，请加上 `--ws-max-size 65536`。要关闭此功能，设置
`REALTIME_ENABLED=false`；其他 `REALTIME_*` 设置是可选的限制项，列在
[配置](configuration.md#live-updates-websockets)中。

### 自有代理后的客户端地址 {#client-addresses-behind-your-own-proxy}

实时更新的限制按客户端地址统计连接数，审计日志和限流也一直需要真实的客户端地址。如果内置 nginx 前面还有你自己的代理（宿主机上的 nginx、Caddy、Traefik、CDN），请在 `.env` 中设置 `TRUSTED_PROXY_HOPS=2`，`TRUSTED_PROXIES` 保持不变，并通过 `SPECIVO_PORT=127.0.0.1:9933` 让内置 nginx 只在回环地址上发布。缺少这项设置的表现是：每次登录、每条审计日志和每个会话显示的都是内置网络中的同一个地址。参见
[代理后的客户端地址](configuration.md#client-addresses-behind-a-proxy)。

### 代理会话会重建 {#agent-sessions-are-rebuilt}

代理会话现在会列出每次对话及其子智能体，以及它处理过的每个工作项。升级后，只要 worker 和调度器容器在运行，Specivo 就会在后台根据已有数据构建这些会话。构建完成之前，**代理会话** 页面会显示 *正在重建代理会话*。如果没有 worker，运行一次
`docker compose exec api python -m specivo.cli.rebuild_agent_sessions --apply`。参见
[重建代理会话](../ai-agents/capabilities.md#rebuilding-agent-sessions-operators)。

Specivo 不再根据时间重叠把用量归入某个会话。一条用量记录只凭客户端的会话 id 归属于某个会话；没有附带会话 id 的记录留在 AI 使用页面上，不显示在任何会话中。没有会话 id 的连接，则根据它们标记过的工作项关联到客户端会话。

### 0.16.0 之前由智能体记录的工时 {#time-entries-logged-by-agents-before-0160}

0.16.0 之前写入的工时记录全部标记为 `manual`，包括智能体在某个人的账户下用
`specivo_log_time` 或计时器记录的那些，所以这些工时仍然算作人的工时。要把它们标记为由智能体记录，需要在[审计日志](audit-log.md)中找到写入每条记录的 MCP 调用，并在匹配结果明确无歧义时做标记：

```bash
docker compose exec api python -m specivo.cli.backfill_time_entry_source            # dry run: counts only
docker compose exec api python -m specivo.cli.backfill_time_entry_source --apply    # mark the matched entries
```

该命令不会修改工时、日期、评论或作者，可以放心重复运行。`--since` 和
`--until`（日期）用于限定范围。如果对应的审计记录已经因 `AUDIT_LOG_RETENTION_MONTHS` 被清理，这些工时记录保持 `manual`。

### 审计日志会记录 REST API 写操作 {#the-audit-log-records-rest-api-writes}

使用 API 密钥或令牌通过 REST API 发出的请求，现在会记入
[安全审计日志](audit-log.md#rest-api-requests)：每次写操作各记一条，读操作记汇总。日志行数会增加，如果你的智能体很活跃，请留意日志大小。审计日志自身的筛选器现在可以通过搜索选择事件类型、用户和项目，时间显示精确到秒。

### AI 模型价格 {#ai-model-prices}

内置的价格文件随本次发布更新。之前没有价格的模型现在有了价格，已存储的相关用量会在 worker 首次启动时重新计价。以
`opencode-go/<model>` 或 `opencode/<model>` 上报的用量按模型所有者的官方标价计价。管理员手动设置的价格不会被改动。参见 [AI 模型价格](ai-model-prices.md)。

### `SECRET_KEY` 现在放在 `.env` 中 {#secret_key-now-lives-in-env}

Docker Compose 不再内置 `SECRET_KEY`，并且只从 `.env` 读取设置；
`.env.local` 文件已取消。在 0.16.0 之前，如果 `.env` 中没有 `SECRET_KEY`，整套服务会用一个公开的默认密钥启动。用 `make configure` 完成的安装正是这种情况：它把密钥写进了
`.env.local`，而直接运行 `docker compose up -d` 时，这个密钥根本不会传给容器。这样一来，任何人都可以为这套服务签发令牌。现在，如果密钥是占位值或源代码中公开过的密钥，应用也会拒绝启动。

保留你现在使用的密钥。不要生成新的：换了密钥，所有人都会被退出登录，Specivo 加密存储的机密信息（单点登录（SSO）的客户端密钥，以及保存在单点登录会话上的 ID 令牌）也将无法读取。Specivo 会继续运行，但在你重新输入每个客户端密钥之前，提供商列表会显示
**无法读取，请重新输入**。

如果你的服务一直在用旧的公开默认密钥运行，那就没有值得保留的密钥了：Specivo 现在拒绝使用它。生成一个新密钥（参见 [SECRET_KEY](configuration.md#secrets-secret_key)），写入
`.env`，并做好准备：所有人需要重新登录，已存储的单点登录客户端密钥需要重新输入。

在 `docker-compose.yml` 所在的目录下执行以下步骤：

1. **确认密钥在哪里。**

    ```bash
    grep -c '^SECRET_KEY=' .env
    grep -c '^SECRET_KEY=' .env.local
    ```

    第一行输出 `1`：密钥在 `.env` 中，对它不需要再做什么。如果第二条命令也输出 `1`，说明两个文件各有一个密钥。`make up` 用的是
    `.env.local` 中的那个，直接运行 `docker compose` 用的是 `.env` 中的那个；用下面的方法比较哈希值，确认正在运行的服务用的是哪一个，并把那一个保留在 `.env` 中。

2. **如果密钥只在 `.env.local` 中，把它移过来。** 用文本编辑器把整行 `SECRET_KEY=...` 复制到 `.env` 中。然后把 `.env.local` 中你需要的其他设置也都移到 `.env`，例如 SMTP 或 CAPTCHA 的值，或者 `SPECIVO_SSO_SECRET_*` 变量，因为现在已经没有任何程序读取
   `.env.local` 了。`.env` 不要让他人读到；确认 `.env.local` 中没有你还需要的内容后，把它删除：

    ```bash
    chmod 600 .env
    ```

3. **在不打印密钥的前提下检查结果。**

    ```bash
    docker compose config > /dev/null && echo ok
    ```

    输出 `ok` 表示 Compose 找到了密钥。找不到时它会停止，并提示 `SECRET_KEY` 未设置。把这一行加到 `.env` 后再试一次。

    如果无法确定正在运行的服务用的是哪个密钥，可以问容器，通过比较哈希值让密钥始终不出现在屏幕上：

    ```bash
    docker compose exec api sh -c 'printf %s "$SECRET_KEY" | sha256sum'
    docker compose run --rm --no-deps -T --entrypoint sh api -c 'printf %s "$SECRET_KEY" | sha256sum'
    ```

    第一条命令查询正在运行的服务，第二条查询 Compose 现在从 `.env` 读到的值。
    哈希值相同：`.env` 中就是正在使用的密钥。哈希值不同：服务在用另一个密钥运行
    （来自 `.env.local`、shell 变量或旧的默认值）。把你想保留的密钥写入 `.env`。

从源码检出目录用 `make dev-up` 启动的安装不需要做任何事：开发环境自带密钥。

### 内置数据库和缓存服务器有了密码 {#the-bundled-database-and-cache-server-get-passwords}

在 0.16.0 之前，内置 PostgreSQL 使用固定密码 `specivo`，它写在默认的
`DATABASE_URL` 中；内置的 Valkey（之前是 Redis）则根本没有密码。`db` 和 `valkey`
服务不对外发布端口，但在有其他用户的主机上，任何能启动容器或能访问 Docker 网桥网络的人都可以连接上去。现在两者都使用随机密码，由你在 `.env` 中设置：

| 设置 | 作用 |
|---|---|
| `POSTGRES_PASSWORD` | 内置 PostgreSQL 的密码。`docker-compose.yml` 用它生成 `DATABASE_URL`，缺少时会停止并提示“POSTGRES_PASSWORD is not set”。 |
| `VALKEY_PASSWORD` | 内置 Valkey 的密码。服务器要求提供该密码，`docker-compose.yml` 用它生成 `REDIS_URL`（`redis://:<password>@valkey:6379/0`）。 |

密码只能由字母、数字和 `-._~` 组成，因为它们会不经编码直接写入 URL。下面的命令会生成符合要求的值，并在不显示的情况下写入文件。

PostgreSQL 只在首次创建数据目录时应用 `POSTGRES_PASSWORD`。你的数据库已经存在，密码是 `specivo`，所以只在 `.env` 中写入新值不起任何作用：还要在数据库内部修改密码（下文 Valkey 步骤中的第 5 步会完成这件事）。如果内置数据库的密码是 `specivo`，Specivo 会拒绝启动，所以这个密码不能继续用。全新安装时数据目录是空的，`make configure`
会生成这两个密码。Valkey 每次启动时都会读取密码，所以以后修改 `VALKEY_PASSWORD`
只需要重启。

通过 `DATABASE_URL` 或 `REDIS_URL` 指定的自有数据库或缓存服务器不受影响：这些
URL 优先于内置的默认值。如果 `.env` 为你自己的数据库设置了 `DATABASE_URL`，就不需要
`POSTGRES_PASSWORD`。只要 `valkey` 服务还在
`docker-compose.yml` 中，`VALKEY_PASSWORD` 就仍然是必需的；把它设为任意一个生成的值，或者移除该服务。

这个版本还会拒绝强度不足的 `KILL_TOKEN`。该令牌是可选的：不设置时，紧急停止开关（kill switch）的令牌途径处于关闭状态。一旦设置，其值必须至少 32 字节且不是占位值，否则 Specivo
无法启动。可以用 `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` 生成。

### 内置缓存服务器现在是 Valkey {#the-bundled-cache-server-is-now-valkey}

内置缓存服务器现在是 [Valkey](https://valkey.io) 9（`valkey/valkey:9-alpine`），取代了 Redis 7（`redis:7-alpine`）。Valkey 是 Redis 的一个分支，采用 BSD-3 许可证，使用相同的协议，所以
Specivo 的工作方式和以前一样。内置服务也改了名：它在
`docker-compose.yml` 中叫 `valkey`，不再叫 `redis`；数据存放在 `<SPECIVO_DATA_DIR>/valkey/`，不再是
`<SPECIVO_DATA_DIR>/redis/`；默认的 `REDIS_URL` 现在是 `redis://:<VALKEY_PASSWORD>@valkey:6379/0`
（参见[密码一节](#the-bundled-database-and-cache-server-get-passwords)）。这项设置本身仍然叫 `REDIS_URL`。

Valkey 在一个新的空目录上启动，所以内置 Redis 的数据不会带过来。这些数据都是临时的：队列中等待的后台任务、限流计数器、缓存、MCP 智能体会话、吊销标记以及进行中的登录。第 7 步说明了丢失这些数据意味着什么。

如果你把 `REDIS_URL` 指向自己的 Redis 7 或 8 服务器，可以继续使用它：第 3 步中不要动那一行，第 7 步也不适用。如果你的旧服务启动过内置的 `redis` 容器，第 2 步和第 6 步仍然会移除该容器及其数据目录。这个版本只更换内置服务器。

在 `docker-compose.yml` 和 `.env` 所在的目录下，按以下顺序执行这些命令：

1. **停止旧的服务**，这时仍使用旧的 `docker-compose.yml`。记下时间：第 7 步要从这一刻开始计时。

    ```bash
    docker compose stop
    ```

2. **移除旧的 `redis` 容器。** 新的 `docker-compose.yml` 不再声明它，所以趁旧文件还认识这个服务，现在就把它移除：

    ```bash
    docker compose rm -f redis
    ```

3. **编辑 `.env`。** 这一次编辑涵盖发生变化的三项设置：`REDIS_URL`、两个密码和 `SECRET_KEY`。先在不打印机密信息的前提下，看看文件里现在有什么：

    ```bash
    grep -nE '^(DATABASE_URL|REDIS_URL|POSTGRES_PASSWORD|VALKEY_PASSWORD|KILL_TOKEN)=' .env | sed -E 's/=.*/=.../'
    ```

    - **`REDIS_URL`。** 如果这一行指向内置服务器（`redis://redis:6379/0` 或
      `redis://valkey:6379/0`），**把它删除**：Compose 现在会根据
      `VALKEY_PASSWORD` 生成带密码的 URL。只有当它指向你自己的服务器时才保留这一行。如果保留的行里还是旧的主机名，`api` 容器将连不上缓存服务器，无法启动。
    - **`DATABASE_URL`。** 如果这一行是 `postgresql+asyncpg://specivo:specivo@db:5432/specivo`
      （0.16.0 之前 `make configure` 写入的内容），同样**把它删除**，原因相同。只有当它指向你自己的数据库时才保留。
    - **`VALKEY_PASSWORD`。** 添加一个生成的密码。这条命令会在不打印的情况下把它追加到文件中：

        ```bash
        printf '\nVALKEY_PASSWORD=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
        ```

    - **`POSTGRES_PASSWORD`**，用于内置数据库。如果已有
      `POSTGRES_PASSWORD=specivo` 这一行，先把它删除（同名的两行是错误的），再追加一个生成的密码。第 5 步会在数据库内部修改它：

        ```bash
        printf '\nPOSTGRES_PASSWORD=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
        ```

      如果 `DATABASE_URL` 指向你自己的数据库，就不需要它。
    - **`KILL_TOKEN`。** 如果你设置了它，它必须通过新的检查（见上文）；否则把它移除。

    趁文件还开着，按
    [`SECRET_KEY` 现在放在 `.env` 中](#secret_key-now-lives-in-env)完成 `SECRET_KEY` 和 `.env.local` 的修改。然后检查 Compose 是否接受这个文件：

    ```bash
    docker compose config > /dev/null && echo ok
    ```

4. **获取新文件并拉取镜像。** 把你的克隆更新到该版本：它会带来新的
   `docker-compose.yml` 和 `nginx/default.conf`。如果你固定了版本，先在 `.env` 中设置
   `SPECIVO_VERSION=0.16.0`。然后拉取：

    ```bash
    git pull        # or, to stay on the release tag: git fetch --tags && git checkout v0.16.0
    docker compose pull
    ```

    如果你改过 `docker-compose.yml`，`git pull` 可能会因冲突而停止：把你的改动合并到新文件中。在无法联网的主机上，不要运行 `docker compose pull`，而是按
    [离线部署](air-gapped.md)中的方法传输并加载镜像。

5. **启动新的服务。** 要消除第 7 步所说的吊销窗口期，请等到距离第 1 步已经过去
   `ACCESS_TOKEN_EXPIRE_MINUTES` 分钟（默认 15）再启动。

    如果你在第 3 步为内置数据库设置了新的 `POSTGRES_PASSWORD`，先在数据库内部修改密码。只启动数据库并等待它变为健康状态（`--wait`），然后用容器自身环境中的值设置密码（密码不会出现在任何命令行中，也不会留在你的 shell 历史里）：

    ```bash
    docker compose up -d --wait db
    docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
    \getenv role POSTGRES_USER
    \getenv pw POSTGRES_PASSWORD
    SET log_min_error_statement = panic;
    SET log_statement = 'none';
    ALTER ROLE :"role" PASSWORD :'pw';
    SQL
    ```

    它必须输出 `ALTER ROLE`；出错时会立即停止（`ON_ERROR_STOP`）。这条语句不会写入数据库日志。密码是在 `psql` 内部从容器环境中读取的，所以不会出现在你输入的任何命令行中，也不会留在 shell 历史里。如果使用自己的数据库，跳过这一步。容器内的 `psql`
    通过本地套接字登录，不需要密码，所以即使旧密码与 `.env` 中的不同，这一步也能成功。

    然后启动全部服务。`--remove-orphans` 还会移除仍然存在的 `redis` 容器，例如你跳过了第 2 步的情况：

    ```bash
    docker compose up -d --remove-orphans
    ```

    Valkey 在新的空目录 `valkey/` 上带密码启动。和每次升级一样，`api` 容器会应用迁移并变为健康状态。如果没有，运行
    `docker compose logs api`：数据库报 `password authentication failed`，说明 `POSTGRES_PASSWORD`
    与数据库内部的密码不一致（重新执行上面的 `ALTER ROLE`；旧密码
    `specivo` 不能再用，Specivo 会拒绝它）；Valkey 报 `Authentication required`，说明 `.env` 中的 `REDIS_URL` 仍然指向不带密码的内置服务器（删除这一行）。

6. **删除旧的 Redis 数据。** 已经没有任何程序读取 `<SPECIVO_DATA_DIR>/redis/` 了。其中的文件属于缓存服务器的用户，所以需要 `sudo`。使用默认数据目录时：

    ```bash
    sudo rm -rf ./specivo-data/redis
    ```

7. **缓存服务器清空意味着什么：**

    - 网页端的登录状态会保留，因为它们存储在数据库中。MCP 智能体会自行开始新的会话。仍在队列中等待的后台任务会被丢弃。
    - 吊销标记和已封禁的访问令牌不会带过来。在第 1 步之前的最后 `ACCESS_TOKEN_EXPIRE_MINUTES` 分钟（默认 **15**）内退出登录或被吊销的会话，在其访问令牌过期之前可能重新生效。从第 1 步算起，让 API 保持停止
      `ACCESS_TOKEN_EXPIRE_MINUTES` 分钟后再执行第 5 步，就能消除这个窗口期：
      那时，吊销之前签发的所有访问令牌都已过期。
    - 升级时尚在进行中的登录（例如还没完成的单点登录）必须重新开始。

### 运行时版本 {#runtime-versions}

镜像现在运行 Python 3.14，构建时使用 Node 24；内置缓存服务器是 Valkey 9
（`valkey/valkey:9-alpine`），取代了 Redis 7。镜像由 `docker compose pull && docker compose up -d` 处理；缓存服务器请按上面 Valkey 一节的步骤操作。如果你从源码运行 Specivo，需要 Python 3.14 或更高版本。外部的 Redis 可以保持不变。

## 升级到 0.13.0 {#upgrading-to-0130}

### pg_trgm 和 btree_gist 扩展 {#the-pg_trgm-and-btree_gist-extensions}

迁移会创建两个 PostgreSQL 扩展：`pg_trgm` 用于
[相似工作项建议](../issues/creating.md#similar-issues)，`btree_gist` 用于 [AI 模型价格](ai-model-prices.md)。内置数据库不需要任何操作。在外部数据库上，执行迁移的角色需要拥有该数据库的 `CREATE` 权限（两者都是受信任扩展，不需要超级用户）；在
Azure flexible server 上，先把 `pg_trgm` 和 `btree_gist` 加入 `azure.extensions`。参见
[配置](configuration.md)。

### AI 模型价格取代智能体成本表 {#ai-model-prices-replace-the-agent-cost-tables}

未使用的 `agent_token_logs` 和 `model_cost_configs` 表连同它们未挂载的
API 路由一并删除。新的 [AI 模型价格](ai-model-prices.md)表会用内置价格表填充；每个模型的第一个内置价格自 2000 年 1 月 1 日起生效，所以更早的用量也能计价。

### 补全链接图 {#fill-in-the-link-graph}

工作项上的“提及于”和维基页面上的“链接来源”来自存储的链接图。新建和编辑过的文本在保存时就会建立链接。升级之后，或者恢复较旧的导出文件之后，每个从未完整索引过的项目都会自动重建：有一个每小时运行的后台任务负责把重建加入队列，所以只要 worker 和调度器容器在运行，你就不需要做任何事。项目设置中的 **链接图** 卡片会显示 **上次重建：**，重建运行之前则显示 **尚未索引——已排队重建**。

如果没有 worker 和调度器，运行一次下面的命令，为已有内容建立链接：

```bash
docker compose exec api python -m specivo.cli.rebuild_links
```

项目管理者也可以在
[项目设置 → 搜索](../wiki/history-linking.md#the-project-link-graph)中用 **重建链接图** 对单个项目执行同样的操作。

### 元数据值会被校验 {#metadata-values-are-validated}

元数据架构现在会拒绝不符合架构的值，无论它来自工作项页面、REST API 还是 AI
智能体。只检查本次保存所改动的内容：已经含有不符合架构的值的工作项仍然可以编辑，但对该字段的写入会被拒绝，直到值符合架构为止（对于 `commits` 这样的列表，向其追加内容也算写入）。详情见[哪些值会被拒绝](../metadata/values.md#what-is-refused)。以前写入过短或格式错误的值的智能体，现在会收到一条指明字段的错误。

升级之前不需要修复任何东西。升级之后，列出含有不符合架构的值的工作项并加以修复，这样人和智能体才能继续写入这些字段：

```bash
docker compose exec api python -m specivo.cli.admin metadata-check
docker compose exec api python -m specivo.cli.admin metadata-check --project ACME
```

它按项目和架构输出有多少工作项未通过、涉及哪些字段，以及工作项编号。它不会输出字段值，也不会修改任何内容。收紧架构后可以再运行一次。

### 工作流字段规则开始生效 {#workflow-field-rules-apply}

通过管理 API 创建的字段规则（按状态设定的必填或只读字段）现在会强制执行：每次保存工作项时都会检查，并且只判断本次保存所改动的内容。没有规则的实例不会有任何变化。引用未知字段的规则会被拒绝。参见
[字段规则](../issues/statuses-workflow.md#field-rules)。

## 升级到 0.11.0 {#upgrading-to-0110}

0.11.0 版本把 Redmine 导入功能移出了 Specivo。Specivo 现在只加载导入包，导入包由迁移工具生成。对于从未使用过直接导入的实例，没有任何变化。

### 直接导入 Redmine 的功能已移除 {#the-direct-redmine-import-is-removed}

`import_data --source redmine`、`make import-redmine` 和 `importers` extra 都已移除，导入源插件钩子也一并移除。要从其他系统迁移，参见[从其他项目管理系统导入](importing.md)；对于 Redmine，请使用
[Redmine 迁移工具](https://github.com/specivo/redmine-migration-tool/blob/main/docs/migrating-from-redmine.md)，它生成的导入包可以由
`python -m specivo.cli.import_data --source bundle` 加载。请更新使用旧选项的脚本和定时任务。

### 加载导入包之前，先为早先的直接导入更换键 {#re-key-an-earlier-direct-import-before-loading-a-bundle}

如果你用旧的直接导入功能导入过数据，这些行以脱敏后的数据库 URL 为键，而导入包以其清单（manifest）中指定的实例为键。先把它们迁移到导入包的键下，这样导入包会接续之前的导入，而不是产生重复数据：

```bash
# Move the scope (leave out --yes first for a dry run that checks and counts)
python -m specivo.cli.admin import-map rename --system redmine \
    --from 'postgresql://redmine:***@db.internal/redmine' --to tracker.example.com --yes
# Then load the tool's bundle as a continuation of that import
python -m specivo.cli.import_data --source bundle --path /data/exports/redmine --continue-import
```

运行 `import-map list` 可以查看当前的键。
[导入包格式](https://github.com/specivo/specivo/blob/main/docs/import-bundle/v1.md)说明了
`source.system` 和 `source.instance`。

## 升级到 0.10.0 {#upgrading-to-0100}

0.10.0 版本新增了单点登录和三个迁移（0041 至 0043），入口脚本会在启动时应用它们。不需要任何配置就能照常使用：在你添加提供商之前，单点登录处于关闭状态，已登录的人也保持登录。请检查以下几点。

### 内置部署新增 `proxy` 网络 {#the-bundled-stack-gets-a-proxy-network}

请换用新的 `docker-compose.yml`。它把 `nginx` 和 `api` 放在一个新网络 `proxy` 上，nginx 使用固定地址 `10.213.47.2`，这样 Specivo 从 `X-Forwarded-For` 读取客户端地址时，就可以只信任这一个地址（参见
[代理后的客户端地址](configuration.md#client-addresses-behind-a-proxy)）。

- 如果 `docker compose up -d` 因“Pool overlaps”而停止，说明这个地址段在你的主机上已被占用。在 `.env` 中把
  `SPECIVO_PROXY_SUBNET` 和 `SPECIVO_NGINX_IP` 设置为空闲的地址段和地址，然后重新运行。
- 如果你维护自己的 Compose 文件，请用同样的方式添加这个网络，或者把 `TRUSTED_PROXIES` 设置为你的代理地址。`TRUSTED_PROXIES` 为空时，连接的来源地址就被当作客户端地址：
  这样在代理之后，所有人会共用一个限流桶，在审计日志中也显示为同一个地址。
- 如果内置 nginx 前面还有别的代理（Caddy、Traefik、CDN），设置
  `TRUSTED_PROXY_HOPS=2`。只有你在 `TRUSTED_PROXIES` 中列出的代理才能指明客户端地址，
  `TRUSTED_PROXY_HOPS` 则说明连续有几层这样的代理。
- 如果你用自己的文件替换了 `nginx/default.conf`，请保留
  `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`。你也可以从内置文件中沿用新的
  `specivo_no_query` 访问日志格式：访问日志不再包含查询字符串，因为其中可能带有单点登录过程中的 code 和 state，以及链接中的一次性令牌。如果想清除这些信息，请删除或轮转旧的访问日志。

### 退出登录的方式变了 {#signing-out-changed}

- **退出登录** 按钮现在是一个向 `/logout/` 发送 POST 请求的表单。指向 `/logout/` 的书签或链接会打开“退出登录？”页面，不会让任何人退出登录。
- `POST /api/v1/auth/logout/` 现在返回 `200` 和 `{"end_session_url": ...}`，不再返回 `204`。除非会话来自支持在提供商一侧退出登录的单点登录提供商，否则该值为 `null`。只检查 `204` 的脚本必须改为接受 `200`。
- 退出登录现在会立即结束服务器上的会话并吊销其访问令牌。以前，两者在过期之前一直有效。
- 重置密码（无论是通过邮件、由管理员操作还是从命令行）会结束该账户的所有会话。

### 管理员 API 密钥的权限缩小了 {#administrator-api-keys-do-less}

用管理员的 API 密钥执行以下操作会被拒绝，返回 `403` 和错误码 `api_key_not_allowed`：重置密码、解锁或重新启用用户、创建普通用户或管理员（仍然可以创建服务账户）、为其他用户创建密钥，以及修改单点登录设置。用密钥做这些事的自动化脚本，必须改为以已登录的管理员身份运行。参见
[管理员的密钥不能做什么](../ai-agents/api-keys.md#what-an-administrators-key-cannot-do)。

### 停用用户 {#deactivated-users}

管理员可以停用和重新启用用户（**管理 → 用户**，在用户的页面上操作）。
停用会结束该用户的所有会话并关闭其 API 密钥；重新启用不会把这些密钥重新打开。

### 如果要启用单点登录 {#if-you-turn-on-single-sign-on}

- 先设置 `APP_URL`：重定向地址和退出登录地址都由它生成。
- 存储在 Specivo 中的客户端密钥，用由 `SECRET_KEY` 派生的密钥加密。如果你轮换了
  `SECRET_KEY`，请打开每个提供商，重新输入它的客户端密钥。把 `.env` 和数据库导出文件一起备份；参见[备份与恢复](backup-restore.md#what-depends-on-secret_key)。
- 在你的身份提供商（IdP）处注册重定向 URI；如果使用后端通道退出登录，还要注册对应的 URI。参见[单点登录](single-sign-on/index.md)。
- 给自己留一条退路：[重新进入系统](configuration.md#single-sign-on-getting-back-in)。

这些迁移还会删除用户表中未使用的 `github_id` 和 `google_id` 列。

## 升级到 0.9.0 {#upgrading-to-090}

0.9.0 版本新增了八个迁移（0033 至 0040），入口脚本会像往常一样在启动时应用它们。大部分变化不需要你操作，但有几件事值得在升级后处理或检查。

### 容器不再以 root 身份运行 {#the-containers-no-longer-run-as-root}

`api` 和 Celery 容器，以及你用 `docker compose exec api ...` 运行的命令，现在都以非特权用户 `specivo`（UID/GID `10001`）的身份运行。请换用新的 `docker-compose.yml`：其中的
`init-data` 服务会在 `api` 启动之前以 root 身份运行一次。它把数据目录下应用专用的子目录 `attachments/`、`avatars/`、`models/`、`state/` 和 `logs/app/` 交给应用，其中也包括旧版本以 root 身份写入的文件；如果 `.bootstrap.json` 还在原处，它会把这个文件移到 `state/` 中。首次启动时，如果附件目录很大，这可能需要一点时间；之后的启动会跳过已经属于应用的目录。

- 运行 `docker compose up -d` 之前先停止应用容器，做法见
  [拉取并重启](#2-pull-and-restart)：旧的 `celery-worker`、
  `celery-embeddings` 或 `celery-beat` 容器仍在运行时，`init-data` 不能运行。
- 它不会进入已经属于应用的目录。如果它报告某个这样的目录中有属于 root 的文件，
  请停止所有应用容器，然后运行 `docker compose run --rm init-data fix-permissions --all`。

- 数据目录本身仍归 root（或你自己）所有，`logs/`、`postgresql/`、`valkey/`
  和 `logs/nginx/` 也是如此：应用无法修改数据目录顶层的条目。
- 应用的日志文件从 `logs/specivo.log` 移到了 `logs/app/specivo.log`。旧文件留在原处；不再需要时自行删除。
- 如果某个应用目录是符号链接、位于另一个文件系统上，或者属于其他用户，`init-data` 不会动它，只记录一条警告。请把目标挂载到该路径，而不要使用符号链接；或者自己对它运行 `sudo chown -R 10001:10001`。
- 如果你维护自己的 Compose 文件，请添加 `init-data` 服务并让 `api` 依赖它，或者在启动新镜像之前自己准备好这些目录：
  `cd <SPECIVO_DATA_DIR> && sudo mkdir -p attachments avatars models state logs/app` 和
  `sudo chown -R 10001:10001 attachments avatars models state logs/app`。
  否则 api 启动时会记录一条警告，上传也会失败。
- 挂载到应用容器中的其他宿主机目录（自定义主题或错误页面目录、存放待导入文件的目录）必须能被 UID `10001` 读取。
- 要完全不经过 root 步骤运行，在 `docker-compose.override.yml` 中为 `init-data`、`api` 和各个 Celery
  服务设置 `user: "10001:10001"`；这样 `init-data` 就不会做任何改动。镜像也支持只读根文件系统（`read_only: true`，再加一个用于 `/tmp` 的 `tmpfs`）。
- 镜像现在自带 `HEALTHCHECK`，所以 `docker ps` 会显示每个 Specivo
  容器的健康状态。

### 重建搜索索引 {#rebuild-the-search-index}

现在在所有搜索模式下都可以搜索 `ACME-42` 这样的工作项编号。旧文本必须重建索引之后，其中*提到*的编号才能被搜到，所以迁移会把索引标记为需要重建。在你重建之前，仍然可以通过工作项自身的编号找到它。重建一次即可：

- 在网页界面中，进入 **管理 → 设置**，点击 **立即重建索引**；或者
- 从命令行：

  ```bash
  docker compose exec api python -m specivo.cli.reindex_fts
  ```

重建索引分小批进行，所以期间 Specivo 仍然可用。升级后编辑的文本在保存时就会被索引。按钮旁边的提示显示“搜索语言已更改”，它与语言设置使用的是同一个标记；重建完成后提示会消失。

### 评论可以被搜索，索引随每次变更更新 {#comments-become-searchable-and-indexing-follows-every-change}

在 0.9.0 之前，除非有人运行过向量嵌入回填，否则任何搜索都找不到评论，编辑过的工作项和维基（Wiki）页面在语义搜索中也仍是旧文本。现在每次变更都会在保存时被索引：关键词搜索立刻就能搜到，新增的 `celery-embeddings` 容器会在几秒后补上语义搜索所需的向量嵌入。参见
[内容的索引方式](semantic-search.md#how-content-is-indexed)。

- 迁移 0037 让现有评论可以通过关键词搜索到。它遵循你的
  `SEARCH_INDEX_COMMENTS`、`SEARCH_MIN_COMMENT_LENGTH` 和 `SEARCH_EXCLUDE_BOT_COMMENTS` 设置。
  不需要任何操作。
- 请换用新的 `docker-compose.yml`：它新增了 `celery-embeddings` 服务，在单个进程中运行嵌入任务，这样模型只需加载一次（`EMBEDDING_WORKER_CONCURRENCY`，默认
  `1`）。如果你维护自己的 Compose 文件，请添加该服务，或者设置 `EMBEDDING_QUEUE=celery`，让
  `celery-worker` 运行这些任务。它挂载的是同一个数据目录，所以模型文件不需要移动。
- 如果你使用语义搜索，升级后运行一次回填，让评论和升级前所做的编辑也获得向量嵌入。它还会索引所有附件（包括没有描述的附件和维基页面上的附件），并删除被你的设置排除在外的评论分块。没有模型文件时，它只写入关键词分块并给出说明，这不会造成任何问题：

  ```bash
  docker compose exec api python -m specivo.cli.backfill_embeddings
  ```

  如果你设置过定时回填，现在不再需要了。
- `make download-model`、`make backfill-embeddings`、`make reindex-fts` 和 `make import-data` 现在在当前目录对应部署的 `api` 容器中运行，所以在发布包中也能使用。模型下载命令现在是 `python -m specivo.cli.download_model`，它会校验校验和；发布包中的 `configure.py` 移到了 `scripts/configure.py`。

### 语义搜索有了向量索引 {#semantic-search-gets-a-vector-index}

迁移 0038 在已存储的向量嵌入上建立 HNSW 索引，这样语义搜索和混合搜索就不必再把查询与每个分块逐一比较（参见[向量索引](semantic-search.md#vector-index)）。

- 索引使用 `CREATE INDEX CONCURRENTLY` 建立：建立期间 Specivo 可以照常工作，但迁移（也就是 `api` 容器的启动）要等它完成。几万个分块需要几秒（在笔记本电脑上，10 万个分块约 30 秒），数百万个分块需要几分钟。可以先用
  `docker compose exec db psql -U specivo -d specivo -c "SELECT count(*) FROM chunk_embeddings"` 统计你的分块数。
- 如果索引能放进 PostgreSQL 的 `maintenance_work_mem`（默认 64 MB；按每个分块约 2 KB 估算），建立速度会快得多。放不下时 PostgreSQL 会在日志中给出提示。对于大型部署，可以在升级期间调高它，例如
  `ALTER SYSTEM SET maintenance_work_mem = '1GB'; SELECT pg_reload_conf();`，升级后再改回来。
- 要使用这个索引，需要 pgvector 0.8 或更高版本，内置的 `pgvector/pgvector:pg18` 镜像已满足要求。在外部数据库上，可以用 `SELECT extversion FROM pg_extension WHERE extname = 'vector'` 检查。
- 如果建立过程被中断，下次启动时会删除建到一半的索引并重新建立。

### 只支持内置嵌入模型 {#only-the-bundled-embedding-model}

管理员 API 不能再注册嵌入模型：只支持内置的本地模型
`multilingual-e5-small`，不支持托管的（自带密钥的）提供商。迁移
0039 只保留一个默认模型；如果旧版本留下了不止一个，它会保留本地模型作为默认模型。如果默认模型属于其他提供商，语义搜索将保持关闭，日志中会说明一次；要换回本地模型，参见[更换模型](semantic-search.md#changing-the-model)。

### 检查工时记录权限 {#check-time-tracking-permissions}

现在读取工时记录需要项目中的 **查看工时记录** 权限，记录工时需要 **记录工时** 权限。在 0.9.0 之前，任何能打开项目的人都可以读取其中的工时记录。
升级之后：

- **Reporter**（报告者）和内置的 **Non member**（非成员）角色不再能看到任何工时。如果某个角色的成员应该能看到，请为该角色添加 **查看工时记录** 权限。
- 迁移会为 **Agent**（智能体）角色授予 **查看工时记录** 权限，这样服务账户可以读回自己记录的工时。这只适用于名称仍为 *Agent* 的角色。如果你给它改过名，或者为智能体另建了角色，请自行授予该权限。
- 拥有全部权限的 **Manager**（管理者）以及 **Developer**（开发者）没有变化。
- 任何拥有 **记录工时** 但没有 **查看工时记录** 权限的自定义角色，可以记录工时，但记录之后看不到。请在 **管理 → 角色** 下检查你的自定义角色。

参见[工时记录](../projects/time-tracking.md#who-can-do-what)。

### 新增的角色与追踪器设置 {#new-role-and-tracker-settings}

**管理 → 角色** 和 **管理 → 追踪器** 是新增的页面。角色现在有 *用户可见性* 和 *工时记录可见性* 两项设置，追踪器（Tracker）可以设为 **默认私有**。
所有现有的角色和追踪器都以保持当前行为的值作为初始值（所有人可见、所有工时记录可见、非私有），所以在你编辑它们之前不会有任何变化。参见
[角色能看到什么](../projects/index.md#what-a-role-can-see)和
[默认私有](../issues/creating.md#private-by-default)。

### 使用浏览器 Cookie 的脚本需要 CSRF 令牌 {#scripts-that-use-browser-cookies-need-a-csrf-token}

通过登录 Cookie 认证的调用，现在必须在修改密码、退出登录、退出全部登录、吊销会话以及
`/api/v1/auth/` 下其他任何会改变状态的请求中发送 `X-CSRF-Token` 请求头，只有四个本来就不需要会话的请求例外：登录、刷新令牌、忘记密码和重置密码。它的值是 Specivo 在任意 `GET` 请求时设置的 `csrf_token` Cookie。
不带该请求头的请求会被拒绝，返回 `403 CSRF validation failed`。网页界面会自动为你发送这个请求头。

对于使用 API 密钥或 `Authorization: Bearer` 请求头的客户端，没有任何变化，脚本和智能体本来也应该用这种方式认证。

### 过长的 Markdown 会被拒绝 {#longer-markdown-is-refused}

工作项描述、评论、维基页面、版本描述或重复工作项的描述，现在最多可以包含 **262,144 个字符**。超出时保存会被拒绝，并提示这个上限。
已经存储的超长内容（例如导入的内容）保持原样，并以纯文本显示。格式化耗时过长的文本也以纯文本显示。参见
[大小与复杂度限制](../reference/markdown.md#size-and-complexity-limits)。

### 搜索分页有上限 {#search-paging-is-capped}

REST 搜索端点会拒绝大于 1000 的 `offset`，返回 `422`；MCP 搜索工具接受的 `limit` 为 1 到 50。需要翻到更深位置的客户端应该改为缩小查询范围。
网页搜索页面会把 offset 限制在上限以内，而不是报错。

### 导入命令已改名 {#import-command-renamed}

`python -m specivo.cli.import_redmine` 改成了 `python -m specivo.cli.import_data`。请更新所有按名称调用旧模块的脚本或定时任务。自 0.11.0 起，直接导入 Redmine 的功能已移除；
参见[升级到 0.11.0](#upgrading-to-0110)。

Redmine 导入还会带入匿名访问和非成员访问设置、角色的可见性设置以及追踪器的默认私有设置。它不会打开实例级的匿名访问开关。

### 你可能注意到的其他变化 {#other-changes-you-may-notice}

- 如果某个文件所附的工作项你无权查看，访问该文件现在会返回“未找到”，而不是开始下载；项目的共享版本对无法打开该项目的人隐藏。
- 在 Markdown 中，`![chart](chart.png)` 这样只写文件名的写法会链接到同名的附件。
  参见[按文件名链接附件](../issues/attachments.md#link-to-an-attachment-by-filename)。
- 导入的账户可以保留原来的密码。此功能默认关闭，要启用需在
  `LEGACY_PASSWORD_ALGORITHMS` 中列出相应算法；参见[配置](configuration.md#imported-passwords)。
