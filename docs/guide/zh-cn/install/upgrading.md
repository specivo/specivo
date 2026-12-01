---
description: 升级 Specivo 只需修改 SPECIVO_VERSION、拉取镜像并重启，数据库迁移会自动执行；升级前务必先备份，回滚时把版本固定回上一个标签。
---

# 升级 {#upgrading}

升级 Specivo 就是换用更新的 `specivo/specivo` 镜像。容器的入口脚本会在启动时应用新的数据库迁移，所以升级通常只需要两条命令。

!!! warning "每次升级前先备份"
    迁移可能会修改数据库结构，而且不一定可逆。拉取新镜像**之前**，先导出数据库并备份 `SPECIVO_DATA_DIR`，详见[备份与恢复](backup-restore.md)。一旦出问题，这份备份就是你的退路。

## 1. 选择目标版本 {#1-choose-the-target-version}

在 `.env` 中固定要升级到的版本，让每次升级都是有意为之：

```bash
# .env
SPECIVO_VERSION=0.1.11
```

`SPECIVO_VERSION=latest` 总是拉取最新发布的镜像。试用时这样做没问题，但对于正式使用的部署，请固定明确的标签，这样才能清楚当前运行的是哪个版本。

## 2. 拉取并重启 {#2-pull-and-restart}

```bash
docker compose pull
docker compose stop api celery-worker celery-embeddings celery-beat
docker compose up -d
```

`pull` 拉取新镜像；`stop` 停掉应用容器，确保一次性服务 `init-data` 准备数据目录时没有应用容器在运行；`up -d` 重新创建容器。启动时，入口脚本会等待数据库就绪并自动应用新的迁移，不需要你自己执行迁移步骤。

查看 API 日志，确认启动正常：

```bash
docker compose logs -f api
```

`api` 服务报告健康（healthy）后，升级即告完成。

## 回滚 {#rolling-back}

如果新版本运行异常，把版本固定回上一个标签并重启即可回滚：

```bash
# .env
SPECIVO_VERSION=0.1.10      # the version you were on before

docker compose pull
docker compose up -d
```

!!! danger "数据库结构迁移后可能需要恢复备份"
    如果失败的升级已经应用了迁移，数据库结构可能比旧镜像更新，这时只回滚镜像是不够的。你需要先恢复升级前导出的数据库和备份的 `SPECIVO_DATA_DIR`，再启动旧镜像。这正是升级前必须备份的原因。

## 建议 {#tips}

- 在生产环境中每次只升级一个次版本，不要一次跨越多个版本。
- 拉取镜像前，先阅读目标版本的发布说明。
- 升级后做一次简单的冒烟测试：登录、打开一个工作项（Issue）、搜索一次。

## 升级 PostgreSQL {#upgrading-postgresql}

每个 Specivo 版本都支持当前和上一个 PostgreSQL 主版本，只有在本页发布说明明确写出的版本中才会放弃某个主版本。新版本可能会把内置默认改为较新的主版本；在你升级之前，可以在 `.env` 中加一行继续使用上一个主版本。

| PostgreSQL | 状态 |
|---|---|
| 18、19 | 经过测试并受支持。内置默认为 19（自 0.17.0 起）。 |
| 15 到 17 | 可能可以工作，未经测试。Specivo 启动时会发出警告。 |
| 低于 15 | 不受支持。Specivo 拒绝启动。 |

本节讨论的是**内置**数据库（`db` 服务）。使用[自己的数据库](configuration.md#external-database-and-redis)时，请用服务商提供的工具升级它，然后按[升级外部数据库](configuration.md#upgrading-an-external-database)中的说明检查数据库并重建一次搜索索引。

### 为什么要用脚本 {#why-a-script}

数据库镜像把每个主版本的文件放在数据目录下各自的子目录中（`<SPECIVO_DATA_DIR>/postgresql/18`、`.../19`）。新的主版本无法读取旧主版本的文件，所以数据必须先转储再恢复。如果你只修改 `SPECIVO_PG_IMAGE`，数据库会拒绝启动，应用一直处于停止状态，`db` 日志中会显示：

```text
Specivo: this image runs PostgreSQL 19, but the data directory holds: /var/lib/postgresql/18/docker (PostgreSQL 18)
  Starting would create an empty database, so the database does not start.
```

把 `SPECIVO_PG_IMAGE` 改回原值并运行 `docker compose up -d`，即可像以前一样启动，然后再使用脚本。

### 开始之前 {#before-you-start}

- **备份**，和每次升级前一样（参见[备份与恢复](backup-restore.md)）。
- **目录布局**：脚本迁移的是按 PostgreSQL 18 及以上布局存放的数据库（`<SPECIVO_DATA_DIR>/postgresql/18/docker`），这是 Specivo 自从内置 PostgreSQL 18 以来一直使用的布局。其他布局会被脚本拒绝。
- **服务器设置**不会被带过去：新服务器以镜像的默认设置启动。如果你用 `ALTER SYSTEM` 修改过设置（脚本会对此发出警告），或者手动编辑过 `postgresql.conf` 或 `pg_hba.conf`，之后要重新设置。
- **磁盘空间**：脚本需要同一块磁盘上大约有 `<SPECIVO_DATA_DIR>/postgresql/18` 两倍大小的空闲空间，外加 512 MB：一份用于转储，一份用于新数据库。它会在做任何改动之前检查这一点。
- **停机时间**：从转储开始，直到 Specivo 在新数据库上运行为止，Specivo 都处于离线状态。小型实例不到一分钟（在我们的测试中，一个 75 MB 的数据库用了 31 秒）；时间随数据库大小增长。搜索索引在最后重建，那时 Specivo 已经重新运行。

### 运行升级 {#run-the-upgrade}

在 Specivo 目录（包含 `docker-compose.yml` 和 `.env` 的目录）中，在服务栈仍以旧主版本运行时执行：

```bash
scripts/pg-upgrade.sh pgvector/pgvector:pg19
```

脚本会请求确认（`--yes` 跳过确认），然后：

1. 检查新主版本是否更新、该主版本的数据库是否尚不存在，以及空闲磁盘空间。
2. 停止应用容器（`nginx`、`api` 和各个 Celery worker），让 `db` 继续运行。
3. 把角色和数据库转储（`pg_dump`，自定义格式）到 `<SPECIVO_DATA_DIR>/postgresql/pg-upgrade`。
4. 在旧主版本旁边启动新主版本，把转储恢复进去并运行 `ANALYZE`。
5. 比较新旧数据库中每张表的行数以及数据库迁移版本，并对新数据库运行[数据库检查](configuration.md#database-check)。任何差异都会让脚本在切换之前停止。
6. 把新数据库移到正式位置（`<SPECIVO_DATA_DIR>/postgresql/19`），在 `.env` 中设置 `SPECIVO_PG_IMAGE`（原文件保留为 `.env.before-pg-upgrade`），启动 Specivo 并重建搜索索引。

PostgreSQL 19 对某些词的词干提取与 18 不同（以英语为例，*organization* 和 *biologist*），而恢复出来的搜索索引仍保存着 18 的词干：这就是脚本要重建它的原因。如果最后这一步失败，再运行一次脚本，或者手动重建：在 **管理 → 设置** 中点击 **立即重建索引**，或运行 `docker compose exec api python -m specivo.cli.reindex_fts`。

如果脚本在切换之前出错停止，旧数据库保持原样：排除原因后再运行一次脚本（它会从新的转储重新开始），或者用 `docker compose up -d` 在旧数据库上启动 Specivo。如果它在切换之后停止，再运行一次即可：它会先确认旧数据库在此期间没有变化，然后完成最后的步骤。

### 回退 {#roll-back}

脚本只读取旧数据库，并保留它的目录。要回退：

```bash
docker compose stop nginx api celery-worker celery-embeddings celery-beat
# .env
SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
docker compose up -d
```

升级之后在 Specivo 中写入的内容不在旧数据库里。一旦你回退并使用了 Specivo，新数据库就过时了：`db` 服务会拒绝启动它，脚本也会拒绝重用它。再次升级之前，先把它移开，例如把 `<SPECIVO_DATA_DIR>/postgresql/19/docker` 重命名为 `docker.old`（以 root 身份）。

### 释放空间 {#free-the-space}

Specivo 在新主版本上稳定运行一段时间后，删除旧主版本的目录和转储（这些文件属于数据库容器的用户，所以要以 root 身份）：

```bash
sudo rm -rf <SPECIVO_DATA_DIR>/postgresql/18 <SPECIVO_DATA_DIR>/postgresql/pg-upgrade
```

此后，除了你的备份，就没有办法回退了。

## 升级到 0.17.0 {#upgrading-to-0170}

### 内置数据库现在是 PostgreSQL 19 {#the-bundled-database-is-now-postgresql-19}

除非 `.env` 中的 `SPECIVO_PG_IMAGE` 另有指定，`db` 服务现在运行 `pgvector/pgvector:pg19`。已有的内置数据库是 PostgreSQL 18，所以在 `docker compose pull` 和 `docker compose up -d` 之后，数据库会**拒绝启动**并给出说明（参见[为什么要用脚本](#why-a-script)）；在你选择以下其中一种做法之前，Specivo 会一直停止运行：

- **迁移到 PostgreSQL 19**（推荐）。脚本会用 `--from` 在 18 上启动你的数据库，完成迁移并切换 `.env`：

    ```bash
    scripts/pg-upgrade.sh --from pgvector/pgvector:pg18 pgvector/pgvector:pg19
    ```

    请先阅读[升级 PostgreSQL](#upgrading-postgresql)：做好备份，检查磁盘空间。

- **暂时继续使用 PostgreSQL 18**，0.17.0 仍然支持它：

    ```bash
    # .env
    SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
    ```

    然后运行 `docker compose up -d`。以后再用 `scripts/pg-upgrade.sh pgvector/pgvector:pg19` 升级。

如果想完全避免停机，请在拉取 0.17.0 **之前**把这一行加到 `.env` 中。使用[自己的数据库](configuration.md#external-database-and-redis)时，什么都不会变。

## 升级到 0.16.0 {#upgrading-to-0160}

0.16.0 会执行 10 个数据库迁移，从 `0092` 到 `0101`。和每次升级一样，它们在 `api` 容器启动时自动执行。升级前照常先做[备份](backup-restore.md)：第一个迁移会删除数据（见下文），没有数据库导出文件就无法回到 0.15.0。

| 迁移 | 作用 |
|---|---|
| `0092` | 替换通知表和通知偏好表（见下文）。需要 PostgreSQL 15 或更高版本；内置镜像为 PostgreSQL 18。 |
| `0093` | 为历史记录添加两个索引，删除用户更快。 |
| `0094` | 记录每条工时记录的录入方式（`source`）。已有记录统一标为 `manual`。 |
| `0095`、`0096` | 存储测得的 AI 智能体（AI agent）工时和智能体工作动态。 |
| `0097` 到 `0101` | 添加代理会话相关的表和字段。`0097` 还会重新归类部分已有连接，并清空它们的客户端名称和版本；不删除任何行。 |

### 通知功能重建，旧通知会被删除 {#notifications-are-rebuilt-and-old-ones-are-deleted}

通知现在带有类型、原因，以及已读和已完成两种状态；同一工作项上的重复事件在未读期间会合并显示。迁移 `0092` 会**删除所有已有通知和每个人的通知偏好**。所有人都从默认设置开始，可以在[通知设置](../notifications/settings.md)中重新配置。已关注工作项的状态和字段变更邮件现在默认**关闭**；其他邮件遵循新的延迟和合并规则，详见[通知](../notifications/index.md#e-mail)。

已读或已完成的通知在最后一次事件发生 90 天后删除，未读通知的保留时间是它的两倍。要调整保留期，在 `.env` 中设置 `NOTIFICATION_RETENTION_DAYS`（设为 `0` 则全部保留）。

通过 MCP、代码仓库钩子、提交命令和完成冲刺（Sprint）产生的评论和变更，现在会像浏览器中的操作一样发送通知；在工作项描述中 @提及某人时，新被提及的人也会收到通知。

### 实时更新需要代理放行 WebSocket {#live-updates-need-websockets-through-your-proxy}

已登录的页面现在会在 `/ws/`（位于 `STEALTH_PREFIX` 之后）保持一个 WebSocket 连接，用于实时更新。请采用随版本发布的新 `nginx/default.conf`，其中包含针对该路径的配置块。如果你已经换成了自己的配置文件，或者 Specivo 前面还有别的代理，请按[实时更新（WebSocket）](configuration.md#live-updates-websockets)操作：允许 `/ws/` 上的协议升级（Upgrade），让空闲连接的保持时间远超 25 秒，并原样透传 `Host`，或者把 `APP_URL` 设为用户实际访问的地址。在此之前，页面会退回到每分钟检查一次通知。如果你自己启动 uvicorn，请加上 `--ws-max-size 65536`。要关闭此功能，设置 `REALTIME_ENABLED=false`；其他 `REALTIME_*` 设置是可选的限制项，见[配置](configuration.md#live-updates-websockets)。

### 自建代理之后的客户端地址 {#client-addresses-behind-your-own-proxy}

实时更新的限制按客户端地址统计连接数，审计日志和限流也一直需要真实的客户端地址。如果内置 nginx 前面还有你自己的代理（宿主机上的 nginx、Caddy、Traefik 或 CDN），请在 `.env` 中设置 `TRUSTED_PROXY_HOPS=2`，`TRUSTED_PROXIES` 保持不变，并通过 `SPECIVO_PORT=127.0.0.1:9933` 让内置 nginx 只在本地回环地址上发布。漏掉这项设置的表现是：每次登录、每条审计日志和每个会话显示的都是内置网络中的同一个地址。详见[代理之后的客户端地址](configuration.md#client-addresses-behind-a-proxy)。

### 代理会话会重建 {#agent-sessions-are-rebuilt}

代理会话现在会列出每次对话及其子智能体，以及对话处理过的每个工作项。升级后，只要 worker 容器和调度器容器在运行，Specivo 就会在后台用已有数据构建这些会话。构建完成之前，**代理会话** 页面会显示 *正在重建代理会话*。如果没有 worker，执行一次 `docker compose exec api python -m specivo.cli.rebuild_agent_sessions --apply`。详见[重建代理会话](../ai-agents/capabilities.md#rebuilding-agent-sessions-operators)。

Specivo 不再根据时间重叠把用量归到某个会话。用量记录只凭客户端的会话 ID 归属会话；没有会话 ID 的记录仍会出现在 AI 使用页面上，但不属于任何会话。没有会话 ID 的连接，则根据它标记过的工作项关联到客户端会话。

### 0.16.0 之前由智能体记录的工时 {#time-entries-logged-by-agents-before-0160}

0.16.0 之前写入的工时记录全部标为 `manual`，包括智能体在某个人的账户下用 `specivo_log_time` 或计时器记录的那些，所以这些工时仍然算作人的工时。要把它们标记为智能体记录，需要在[审计日志](audit-log.md)中找到写入每条记录的 MCP 调用，并在匹配结果明确无歧义时加以标记：

```bash
docker compose exec api python -m specivo.cli.backfill_time_entry_source            # dry run: counts only
docker compose exec api python -m specivo.cli.backfill_time_entry_source --apply    # mark the matched entries
```

该命令绝不会修改工时、日期、评论或作者，可以放心重复执行。`--since` 和 `--until`（日期）用于限定范围。如果对应的审计记录已经被 `AUDIT_LOG_RETENTION_MONTHS` 清理掉，这些工时记录会保持 `manual`。

### 审计日志记录 REST API 的写操作 {#the-audit-log-records-rest-api-writes}

使用 API 密钥或令牌通过 REST API 发出的请求，现在会记入[安全审计日志](audit-log.md#rest-api-requests)：每次写操作各记一条，读操作则记一条汇总。日志行数会增加；如果你的智能体很活跃，请留意日志体积。审计日志自身的筛选器现在可以通过搜索选择事件类型、用户和项目，时间也精确到秒。

### AI 模型价格 {#ai-model-prices}

内置的价格文件已随本次发布更新。之前没有价格的模型现在有了价格，已存储的相关用量会在 worker 首次启动时重新计价。以 `opencode-go/<model>` 或 `opencode/<model>` 上报的用量，按模型所属厂商的官方标价计价。管理员手动设置的价格不会被改动。详见 [AI 模型价格](ai-model-prices.md)。

### `SECRET_KEY` 现在放在 `.env` 中 {#secret_key-now-lives-in-env}

Docker Compose 不再内置 `SECRET_KEY`，并且只从 `.env` 读取设置；`.env.local` 文件不再存在。在 0.16.0 之前，如果 `.env` 中没有 `SECRET_KEY`，部署栈会用一个公开的默认密钥启动，用 `make configure` 创建的安装正是如此：它把密钥写进 `.env.local`，而直接运行的 `docker compose up -d` 从不把它传给容器。这样任何人都可以为该部署栈签发令牌。现在应用还会拒绝占位符和源代码中公开的密钥。

请保留你现在使用的密钥，不要生成新的：换一个密钥会让所有人退出登录，也会让 Specivo 加密存储的机密（单点登录的客户端密钥，以及单点登录会话上保存的 ID 令牌）无法读取。Specivo 会继续运行，在你重新输入每个客户端密钥之前，提供商列表会显示 **无法读取，请重新输入**。

如果你的部署栈一直在用旧的公开默认密钥，那就没有值得保留的密钥：Specivo 现在会拒绝它。请生成一个新的（参见 [SECRET_KEY](configuration.md#secrets-secret_key)）并写入 `.env`，同时要预期所有人需要重新登录，并重新输入已存储的单点登录客户端密钥。

在存放 `docker-compose.yml` 的目录中，执行以下步骤：

1. **查明你的密钥在哪里。**

    ```bash
    grep -c '^SECRET_KEY=' .env
    grep -c '^SECRET_KEY=' .env.local
    ```

    第一行输出 `1`：密钥已经在 `.env` 中，不需要再为它做什么。如果第二条命令也输出 `1`，说明两个文件各有一个密钥。`make up` 用的是 `.env.local` 中的，直接运行的 `docker compose` 用的是 `.env` 中的；用下面的哈希值比较，找出正在运行的部署栈用的是哪一个，并把它保留在 `.env` 中。

2. **如果密钥只存在于 `.env.local`，把它移过来。** 用文本编辑器把整行 `SECRET_KEY=...` 复制到 `.env`。然后把 `.env.local` 中你需要的其他设置也移到 `.env`，例如 SMTP 或验证码的值，或某个 `SPECIVO_SSO_SECRET_*` 变量，因为现在没有任何东西会读取 `.env.local`。让 `.env` 保持私密，并在 `.env.local` 中不再有你需要的内容后删除它：

    ```bash
    chmod 600 .env
    ```

3. **在不打印密钥的前提下检查结果。**

    ```bash
    docker compose config > /dev/null && echo ok
    ```

    输出 `ok` 表示 compose 找到了密钥。找不到时它会停止，并提示 `SECRET_KEY` 未设置。把那一行加入 `.env` 后再试。

    如果你无法确定正在运行的部署栈用的是哪个密钥，可以问容器，比较哈希值，这样密钥不会出现在屏幕上：

    ```bash
    docker compose exec api sh -c 'printf %s "$SECRET_KEY" | sha256sum'
    docker compose run --rm --no-deps -T --entrypoint sh api -c 'printf %s "$SECRET_KEY" | sha256sum'
    ```

    第一条命令询问正在运行的部署栈，第二条询问 Compose 现在从 `.env` 读到的是什么。哈希值相同：`.env` 中的就是正在使用的密钥。哈希值不同：部署栈运行的是另一个密钥（`.env.local` 中的、某个 shell 变量，或旧的默认密钥）。把你想保留的密钥放进 `.env`。

用 `make dev-up` 从源码检出启动的安装不需要做任何事：开发部署栈自带密钥。

### 内置数据库和缓存服务器现在有密码 {#the-bundled-database-and-cache-server-get-passwords}

0.16.0 之前，内置 PostgreSQL 的密码固定为 `specivo`，写在默认的 `DATABASE_URL` 里；内置的 Valkey（以及之前的 Redis）则完全没有密码。`db` 和 `valkey` 服务不发布端口，但在有其他用户的主机上，任何能启动容器或访问 Docker 桥接网络的人都可能连上它们。现在两者都使用你在 `.env` 中设置的随机密码：

| 设置项 | 作用 |
|---|---|
| `POSTGRES_PASSWORD` | 内置 PostgreSQL 的密码。`docker-compose.yml` 用它构造 `DATABASE_URL`；缺少时提示 “POSTGRES_PASSWORD is not set” 并停止。 |
| `VALKEY_PASSWORD` | 内置 Valkey 的密码。服务器要求提供它，`docker-compose.yml` 用它构造 `REDIS_URL`（`redis://:<password>@valkey:6379/0`）。 |

只使用字母、数字和 `-._~`，因为它们会不经编码直接放进 URL。下面的命令会生成这样的值，并且写入时不显示出来。

PostgreSQL 只在首次创建数据目录时应用 `POSTGRES_PASSWORD`。你的数据库已经存在，密码是 `specivo`，所以在 `.env` 中写一个新值本身不起作用：要在数据库内部同时修改密码（下面 Valkey 步骤中的第 5 步会做这件事）。内置数据库使用 `specivo` 作为密码时，Specivo 会拒绝启动，所以它不能保留。全新安装的数据目录是空的，`make configure` 会生成两个密码。Valkey 每次启动都会读取密码，所以以后更换 `VALKEY_PASSWORD` 只需重启。

在 `DATABASE_URL` 或 `REDIS_URL` 中指定的自有数据库或缓存服务器不受影响：这些 URL 优先于内置的默认值。如果 `.env` 为自己的数据库设置了 `DATABASE_URL`，就不需要 `POSTGRES_PASSWORD`。只要 `valkey` 服务还在 `docker-compose.yml` 里，`VALKEY_PASSWORD` 仍然是必需的；可以设成任何生成的值，或者删除这个服务。

同一版本还会拒绝弱的 `KILL_TOKEN`。令牌是可选的：不设置时，终止开关的令牌路径关闭。设置的值必须至少 32 字节且不能是占位符，否则 Specivo 不会启动。生成方法：`python3 -c "import secrets; print(secrets.token_urlsafe(48))"`。

### 内置缓存服务器现在是 Valkey {#the-bundled-cache-server-is-now-valkey}

内置缓存服务器现在是 [Valkey](https://valkey.io) 9（`valkey/valkey:9-alpine`），取代 Redis 7（`redis:7-alpine`）。Valkey 是 Redis 的分支，采用 BSD-3 许可证，使用相同的协议，因此 Specivo 照常工作。内置服务也改了名：在 `docker-compose.yml` 中它叫 `valkey`，不再叫 `redis`；它的数据保存在 `<SPECIVO_DATA_DIR>/valkey/`，不再是 `<SPECIVO_DATA_DIR>/redis/`；默认的 `REDIS_URL` 现在是 `redis://:<VALKEY_PASSWORD>@valkey:6379/0`（参见[密码](#the-bundled-database-and-cache-server-get-passwords)）。这个设置项本身仍然叫 `REDIS_URL`。

Valkey 在一个新的空目录上启动，所以内置 Redis 的数据不会被带过来。这些数据都是临时的：队列中等待执行的后台任务、速率限制计数器、缓存、MCP 智能体会话、撤销标记以及进行中的登录。丢失这些数据意味着什么，见第 7 步。

如果你把 `REDIS_URL` 指向自己的 Redis 7 或 8 服务器，可以继续使用它：第 3 步中不要动那一行，第 7 步也不适用。如果旧的服务栈启动过内置的 `redis` 容器，第 2 步和第 6 步仍会删除这个容器及其数据目录。本次发布只改动内置服务器。

在存放 `docker-compose.yml` 和 `.env` 的目录中，按以下顺序执行这些命令：

1. **停止旧的服务栈**，此时仍使用旧的 `docker-compose.yml`。记下时间：第 7 步从这一刻开始计时。

    ```bash
    docker compose stop
    ```

2. **删除旧的 `redis` 容器**。新的 `docker-compose.yml` 不再声明它，所以要趁旧文件还认识这个服务时把它删掉：

    ```bash
    docker compose rm -f redis
    ```

3. **编辑 `.env`。** 这一次编辑涵盖三项发生变化的设置：`REDIS_URL`、密码和 `SECRET_KEY`。先看看文件现在有什么，不要把机密打印出来：

    ```bash
    grep -nE '^(DATABASE_URL|REDIS_URL|POSTGRES_PASSWORD|VALKEY_PASSWORD|KILL_TOKEN)=' .env | sed -E 's/=.*/=.../'
    ```

    - **`REDIS_URL`。** 如果这一行指向内置服务器（`redis://redis:6379/0` 或 `redis://valkey:6379/0`），**删除它**：现在 Compose 会用 `VALKEY_PASSWORD` 构造带密码的 URL。只有当它指向你自己的服务器时才保留。如果保留的行里仍是旧的主机名，`api` 容器将无法连接缓存服务器，也无法启动。
    - **`DATABASE_URL`。** 如果这一行是 `postgresql+asyncpg://specivo:specivo@db:5432/specivo`（0.16.0 之前 `make configure` 写入的内容），出于同样的原因也要**删除它**。只有当它指向你自己的数据库时才保留。
    - **`VALKEY_PASSWORD`。** 添加一个生成的密码。下面的命令会把它追加到文件，并且不会显示出来：

        ```bash
        printf '\nVALKEY_PASSWORD=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
        ```

    - **`POSTGRES_PASSWORD`**，针对内置数据库。如果已有 `POSTGRES_PASSWORD=specivo` 这一行，就删除它（同名的两行是错误的），然后追加一个生成的密码。第 5 步会在数据库内部更换它：

        ```bash
        printf '\nPOSTGRES_PASSWORD=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
        ```

      如果 `DATABASE_URL` 指向你自己的数据库，则不需要它。
    - **`KILL_TOKEN`。** 如果设置了它，必须通过新的检查（见上文）；否则请删除它。

    既然已经打开了 `.env`，请顺便完成 [`SECRET_KEY` 现在放在 `.env` 中](#secret_key-now-lives-in-env)里的 `SECRET_KEY` 和 `.env.local` 的改动。然后检查 Compose 是否接受这个文件：

    ```bash
    docker compose config > /dev/null && echo ok
    ```

4. **获取新文件并拉取镜像**。把你的克隆更新到这个版本：这会带来新的 `docker-compose.yml` 和 `nginx/default.conf`。如果你固定了版本，先在 `.env` 中设置 `SPECIVO_VERSION=0.16.0`。然后拉取：

    ```bash
    git pull        # or, to stay on the release tag: git fetch --tags && git checkout v0.16.0
    docker compose pull
    ```

    如果你修改过 `docker-compose.yml`，`git pull` 可能会因冲突而停止：请把你的修改迁移到新文件中。在无法联网的主机上，请按[离线部署](air-gapped.md)中的方法传输并加载镜像，而不是运行 `docker compose pull`。

5. **启动新的服务栈**。如果要关闭第 7 步所说的撤销窗口，请等到距第 1 步已过去 `ACCESS_TOKEN_EXPIRE_MINUTES` 分钟（默认 15 分钟）。

    如果你在第 3 步为内置数据库设置了新的 `POSTGRES_PASSWORD`，请先在数据库内部更换密码。只启动数据库并等它变为健康状态（`--wait`），然后用容器自己的环境变量设置密码（密码不出现在任何命令行上，也不进入 shell 历史）：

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

    它必须输出 `ALTER ROLE`；出错时会停止（`ON_ERROR_STOP`）。这条语句不会写入数据库日志。密码由 `psql` 在容器内从环境变量读取，所以不会出现在你输入的命令行或 shell 历史中。如果使用自己的数据库，就跳过这一步。容器内的 `psql` 通过本地套接字登录，不需要密码，所以即使旧密码与 `.env` 中的不同，这条命令也能执行。

    然后启动全部服务。`--remove-orphans` 还会删除仍然存在的 `redis` 容器，例如你跳过了第 2 步时：

    ```bash
    docker compose up -d --remove-orphans
    ```

    Valkey 在新的空 `valkey/` 目录上带着密码启动。`api` 容器会像每次升级一样应用迁移，并变为健康状态。如果没有，请运行 `docker compose logs api`：数据库报 `password authentication failed`，说明 `POSTGRES_PASSWORD` 与数据库内部的密码不一致（重复上面的 `ALTER ROLE`；旧的 `specivo` 回不来，Specivo 会拒绝它）；Valkey 报 `Authentication required`，说明 `.env` 中的 `REDIS_URL` 仍指向没有密码的内置服务器（删除这一行）。

6. **删除旧的 Redis 数据**。已经没有任何组件读取 `<SPECIVO_DATA_DIR>/redis/`。其中的文件属于缓存服务器的用户，所以需要 `sudo`。使用默认数据目录时：

    ```bash
    sudo rm -rf ./specivo-data/redis
    ```

7. **缓存服务器为空意味着什么**：

    - Web 登录会保留，因为它们存储在数据库中。MCP 智能体会自行开始新会话。队列中仍在等待的后台任务会被丢弃。
    - 撤销标记和被拦截的访问令牌不会保留下来。在第 1 步之前最后 `ACCESS_TOKEN_EXPIRE_MINUTES` 分钟（默认 **15** 分钟）内退出登录或撤销的会话，可能会重新生效，直到它的访问令牌过期。从第 1 步算起，在第 5 步之前让 API 保持停止 `ACCESS_TOKEN_EXPIRE_MINUTES` 分钟，就能关闭这个窗口：届时撤销之前签发的所有访问令牌都已过期。
    - 升级时正在进行的登录，例如尚未完成的单点登录，必须重新开始。

### 运行时版本 {#runtime-versions}

镜像现在运行 Python 3.14，构建时使用 Node 24，内置的缓存服务器为 `valkey/valkey:9-alpine`（Valkey 9，取代 Redis 7）。`docker compose pull && docker compose up -d` 会处理好镜像；缓存服务器请按上面 Valkey 一节的步骤操作。如果你从源码运行 Specivo，需要 Python 3.14 或更高版本。外部 Redis 可以保持不变。

## 升级到 0.13.0 {#upgrading-to-0130}

### pg_trgm 和 btree_gist 扩展 {#the-pg_trgm-and-btree_gist-extensions}

迁移会创建两个 PostgreSQL 扩展：`pg_trgm` 用于[相似工作项建议](../issues/creating.md#similar-issues)，`btree_gist` 用于 [AI 模型价格](ai-model-prices.md)。内置数据库不需要任何操作。使用外部数据库时，执行迁移的角色需要拥有该数据库的 `CREATE` 权限（两者都是受信任扩展，不需要超级用户）；在 Azure 灵活服务器（flexible server）上，需要先把 `pg_trgm` 和 `btree_gist` 加入 `azure.extensions`。详见[配置](configuration.md)。

### AI 模型价格取代智能体成本表 {#ai-model-prices-replace-the-agent-cost-tables}

未使用的 `agent_token_logs` 和 `model_cost_configs` 表已删除，对应的未挂载 API 路由也一并移除。新的 [AI 模型价格](ai-model-prices.md)表会用内置价格列表填充；每个模型的第一条内置价格自 2000 年 1 月 1 日起生效，因此更早的用量也会被计价。

### 补全链接图 {#fill-in-the-link-graph}

工作项上的“提及于”和维基（Wiki）页面上的“链接来源”都来自存储的链接图。新建和编辑过的文本会在保存时建立链接。升级之后，或者恢复了较早的数据库导出文件之后，每个从未完整索引过的项目都会自动重建：有一个每小时运行的后台任务负责把重建加入队列，所以只要 worker 容器和调度器容器在运行，你什么都不用做。项目设置中的 **链接图** 卡片会显示 **上次重建：**；重建运行之前则显示 **尚未索引——已排队等待重建**。

如果没有 worker 和调度器，执行一次下面的命令，为已有内容建立链接：

```bash
docker compose exec api python -m specivo.cli.rebuild_links
```

项目管理者也可以在[项目设置 → 搜索](../wiki/history-linking.md#the-project-link-graph)中用 **重建链接图** 对单个项目做同样的操作。

### 元数据值会被校验 {#metadata-values-are-validated}

元数据架构现在会拒绝不符合架构的值，无论它来自工作项页面、REST API 还是 AI 智能体。只校验本次保存改动的部分：如果工作项中已经存在不符合架构的值，这个工作项仍然可以编辑，但对该字段的写入会被拒绝，直到值符合架构为止（对 `commits` 这样的列表来说，追加也算写入）。详情见[哪些值会被拒绝](../metadata/values.md#what-is-refused)。之前写入过短或格式错误的值的智能体，现在会收到指明字段名的错误。

升级前不需要修复任何东西。升级后，列出值与架构不符的工作项并修复它们，这样人和智能体才能继续写入这些字段：

```bash
docker compose exec api python -m specivo.cli.admin metadata-check
docker compose exec api python -m specivo.cli.admin metadata-check --project ACME
```

该命令按项目和架构输出有多少个工作项未通过校验、涉及哪些字段，以及这些工作项的编号。它绝不输出具体的值，也不做任何修改。收紧架构后可以再执行一次。

### 工作流字段规则开始生效 {#workflow-field-rules-apply}

通过管理 API 创建的字段规则（按状态设置必填或只读字段）现在会强制执行：每次保存工作项时都会检查，并且只判断本次保存改动的部分。没有规则的实例不会有任何变化。引用了未知字段的规则会被拒绝。详见[字段规则](../issues/statuses-workflow.md#field-rules)。

## 升级到 0.11.0 {#upgrading-to-0110}

0.11.0 版本把 Redmine 导入功能从 Specivo 中移了出去。Specivo 现在只负责加载导入包，导入包由迁移工具生成。对于从未使用过直接导入的实例，没有任何变化。

### 移除 Redmine 直接导入 {#the-direct-redmine-import-is-removed}

`import_data --source redmine`、`make import-redmine` 和 `importers` 附加依赖（extra）已移除，导入源插件钩子也一并移除。要从其他系统迁移，请参阅[从其他系统导入](importing.md)；对于 Redmine，请使用 [Redmine 迁移工具](https://github.com/specivo/redmine-migration-tool/blob/main/docs/migrating-from-redmine.md)，它会生成一个导入包，再由 `python -m specivo.cli.import_data --source bundle` 加载。请更新使用了旧选项的脚本和定时任务。

### 加载导入包前，先为之前的直接导入更换键 {#re-key-an-earlier-direct-import-before-loading-a-bundle}

如果你用过旧的直接导入，它写入的行以脱敏后的数据库 URL 作为键，而导入包以其清单（manifest）中指明的实例作为键。请先把这些行迁到导入包使用的键上，这样导入包会接续之前的导入，而不是产生重复数据：

```bash
# Move the scope (leave out --yes first for a dry run that checks and counts)
python -m specivo.cli.admin import-map rename --system redmine \
    --from 'postgresql://redmine:***@db.internal/redmine' --to tracker.example.com --yes
# Then load the tool's bundle as a continuation of that import
python -m specivo.cli.import_data --source bundle --path /data/exports/redmine --continue-import
```

执行 `import-map list` 可以查看当前的键。[导入包格式](https://github.com/specivo/specivo/blob/main/docs/import-bundle/v1.md)文档中说明了 `source.system` 和 `source.instance`。

## 升级到 0.10.0 {#upgrading-to-0100}

0.10.0 版本新增了单点登录（SSO）和 3 个迁移（0041 到 0043），入口脚本会在启动时应用这些迁移。不需要任何配置就能像以前一样继续使用：在你添加提供商之前，单点登录处于关闭状态，已登录的用户也会保持登录。请检查以下几项。

### 内置部署栈新增 `proxy` 网络 {#the-bundled-stack-gets-a-proxy-network}

请采用新的 `docker-compose.yml`。它把 `nginx` 和 `api` 放进一个新网络 `proxy`，nginx 使用固定地址 `10.213.47.2`，这样 Specivo 从 `X-Forwarded-For` 读取客户端地址时，可以只信任这一个地址（见[代理之后的客户端地址](configuration.md#client-addresses-behind-a-proxy)）。

- 如果 `docker compose up -d` 因“Pool overlaps”而中止，说明这个网段在你的宿主机上已被占用。在 `.env` 中把 `SPECIVO_PROXY_SUBNET` 和 `SPECIVO_NGINX_IP` 设为空闲的网段和地址，然后重新执行。
- 如果你维护自己的 Compose 文件，请用同样的方式添加这个网络，或者把 `TRUSTED_PROXIES` 设为你的代理地址。`TRUSTED_PROXIES` 为空时，连接的来源地址就被当作客户端地址：在代理之后，所有人会共用一个限流桶，在审计日志中也显示为同一个地址。
- 如果内置 nginx 前面还有别的代理（Caddy、Traefik 或 CDN），设置 `TRUSTED_PROXY_HOPS=2`。只有你在 `TRUSTED_PROXIES` 中列出的代理才能指明客户端地址，`TRUSTED_PROXY_HOPS` 则说明这样的代理连续有几层。
- 如果你把 `nginx/default.conf` 换成了自己的文件，请保留 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`。你还可以从内置文件中沿用新的 `specivo_no_query` 访问日志格式：访问日志不再包含查询字符串，因为其中可能带有单点登录过程中的 code 和 state，以及链接里的一次性令牌。如果不想保留这些信息，请删除或轮转旧的访问日志。

### 退出登录的变化 {#signing-out-changed}

- **退出登录** 按钮现在是一个向 `/logout/` 提交 POST 请求的表单。通过书签或链接访问 `/logout/` 会打开“退出登录？”页面，不会让任何人退出登录。
- `POST /api/v1/auth/logout/` 现在返回 `200` 和 `{"end_session_url": ...}`，不再返回 `204`。除非会话来自支持在提供商一侧退出登录的单点登录提供商，否则该值为 `null`。只判断 `204` 的脚本必须改为接受 `200`。
- 退出登录现在会立即结束服务器上的会话，并撤销它的访问令牌。以前两者都会保持有效，直到过期。
- 重置密码（无论是通过邮件、由管理员操作还是在命令行执行）会结束该账户的所有会话。

### 管理员 API 密钥的权限收窄 {#administrator-api-keys-do-less}

用管理员的 API 密钥执行以下操作时，会被拒绝并返回 `403` 和错误码 `api_key_not_allowed`：重置密码、解锁或重新启用用户、创建普通用户或管理员（仍然允许创建服务账户）、为其他用户创建密钥，以及修改单点登录设置。用密钥执行这些操作的自动化流程，必须改为以已登录的管理员身份运行。详见[管理员密钥不能做什么](../ai-agents/api-keys.md#what-an-administrators-key-cannot-do)。

### 停用用户 {#deactivated-users}

管理员可以停用和重新启用用户（**管理 → 用户**，在用户页面上操作）。停用会结束该用户的所有会话并禁用其 API 密钥；重新启用不会让这些密钥恢复可用。

### 如果要启用单点登录 {#if-you-turn-on-single-sign-on}

- 先设置 `APP_URL`：重定向地址和退出登录地址都由它生成。
- 存储在 Specivo 中的客户端密钥，使用由 `SECRET_KEY` 派生的密钥加密。如果你轮换了 `SECRET_KEY`，需要打开每个提供商，重新输入它的客户端密钥。请把 `.env` 和数据库导出文件一起备份，见[备份与恢复](backup-restore.md#what-depends-on-secret_key)。
- 在身份提供商（IdP）处登记重定向 URI；如果使用后端通道登出（back-channel logout），还要登记对应的 URI。详见[单点登录](single-sign-on/index.md)。
- 给自己留一条能登录回来的后路：[恢复访问](configuration.md#single-sign-on-getting-back-in)。

这些迁移还会删除用户表中未使用的 `github_id` 和 `google_id` 列。

## 升级到 0.9.0 {#upgrading-to-090}

0.9.0 版本新增了 8 个迁移（0033 到 0040），入口脚本会像往常一样在启动时应用它们。大部分变化不需要你做什么，但有几件事值得在升级后处理或检查。

### 容器不再以 root 身份运行 {#the-containers-no-longer-run-as-root}

`api` 容器和 Celery 容器，以及你通过 `docker compose exec api ...` 执行的命令，现在都以非特权用户 `specivo`（UID/GID `10001`）运行。请采用新的 `docker-compose.yml`：其中的 `init-data` 服务会在 `api` 启动前以 root 身份运行一次。它把数据目录下的 `attachments/`、`avatars/`、`models/`、`state/` 和 `logs/app/` 这几个子目录交给应用，包括旧版本以 root 身份写入其中的文件；如果 `.bootstrap.json` 还在原处，它还会把这个文件移到 `state/` 中。首次启动时，如果附件目录很大，这一步可能需要一些时间；之后的启动会跳过已经属于应用的目录。

- 执行 `docker compose up -d` 之前先停掉应用容器，做法见[拉取并重启](#2-pull-and-restart)：旧的 `celery-worker`、`celery-embeddings` 或 `celery-beat` 容器还在运行时，不能运行 `init-data`。
- 它不会进入已经属于应用的目录。如果它报告某个这样的目录中含有属于 root 的文件，请停掉所有应用容器，然后执行 `docker compose run --rm init-data fix-permissions --all`。

- 数据目录本身仍归 root（或你自己）所有，`logs/`、`postgresql/`、`valkey/` 和 `logs/nginx/` 也是如此：应用无法修改数据目录顶层的条目。
- 应用的日志文件从 `logs/specivo.log` 移到了 `logs/app/specivo.log`。旧文件留在原处，不再需要时自行删除。
- 如果某个应用目录是符号链接、位于另一个文件系统上，或者属于其他用户，`init-data` 不会改动它，只会记录一条警告。请把目标挂载到该路径，不要用符号链接；或者自己对它执行 `sudo chown -R 10001:10001`。
- 如果你维护自己的 Compose 文件，请添加 `init-data` 服务并让 `api` 依赖它；或者在启动新镜像之前自己准备好这些目录：`cd <SPECIVO_DATA_DIR> && sudo mkdir -p attachments avatars models state logs/app`，然后 `sudo chown -R 10001:10001 attachments avatars models state logs/app`。否则 api 会在启动时记录一条警告，上传也会失败。
- 挂载到应用容器中的其他宿主机目录（自定义主题或错误页面目录、存放待导入文件的目录）必须能被 UID `10001` 读取。
- 如果完全不想有 root 步骤，在 `docker-compose.override.yml` 中为 `init-data`、`api` 和各个 Celery 服务设置 `user: "10001:10001"`；这样 `init-data` 就不会做任何改动。镜像也支持只读根文件系统（`read_only: true`，再为 `/tmp` 配一个 `tmpfs`）。
- 镜像现在自带 `HEALTHCHECK`，所以 `docker ps` 会显示每个 Specivo 容器的健康状态。

### 重建搜索索引 {#rebuild-the-search-index}

现在，在任何搜索模式下都可以搜索 `ACME-42` 这样的工作项编号。旧文本必须重新索引，才能搜到其中*提及*的编号，所以迁移会把索引标记为需要重建。在你重建之前，仍然可以用工作项自己的编号找到它。重建一次即可：

- 在 Web 界面的 **管理 → 设置** 中点击 **立即重建索引**；或者
- 在命令行执行：

  ```bash
  docker compose exec api python -m specivo.cli.reindex_fts
  ```

重建索引分小批执行，所以期间 Specivo 仍可正常使用。升级后编辑的文本会在保存时建立索引。按钮旁边的提示显示为“搜索语言已更改”，它和语言设置用的是同一个标记；重建完成后提示会消失。

### 评论可以搜索，索引随每次变更更新 {#comments-become-searchable-and-indexing-follows-every-change}

0.9.0 之前，在有人执行向量嵌入回填之前，任何搜索都找不到评论；编辑过的工作项和维基页面在语义搜索中也仍是旧文本。现在每次变更都会在保存时建立索引：关键词搜索立即可见，新增的 `celery-embeddings` 容器会在几秒后为语义搜索补上向量嵌入。详见[内容如何建立索引](semantic-search.md#how-content-is-indexed)。

- 迁移 0037 让已有评论可以通过关键词搜索。它遵循你的 `SEARCH_INDEX_COMMENTS`、`SEARCH_MIN_COMMENT_LENGTH` 和 `SEARCH_EXCLUDE_BOT_COMMENTS` 设置。无需任何操作。
- 请采用新的 `docker-compose.yml`：它新增了 `celery-embeddings` 服务，在单个进程中执行嵌入任务，因此模型只加载一次（`EMBEDDING_WORKER_CONCURRENCY`，默认为 `1`）。如果你维护自己的 Compose 文件，请添加这个服务，或者设置 `EMBEDDING_QUEUE=celery`，让 `celery-worker` 来执行这些任务。它挂载同一个数据目录，所以模型文件不需要移动。
- 如果你使用语义搜索，升级后执行一次回填，让评论和升级前所做的编辑也获得向量嵌入。回填还会为每个附件建立索引（包括没有描述的附件和维基页面上的附件），并删除被你的设置排除的评论的分块。如果没有模型文件，它只写入关键词分块并给出说明，这不会造成问题：

  ```bash
  docker compose exec api python -m specivo.cli.backfill_embeddings
  ```

  如果你之前设置过定时回填，现在已经不需要了。
- `make download-model`、`make backfill-embeddings`、`make reindex-fts` 和 `make import-data` 现在会在当前目录所属部署栈的 `api` 容器中执行，所以在发布包中也能使用。模型下载命令改为 `python -m specivo.cli.download_model`，它会校验校验和；发布包中的 `configure.py` 移到了 `scripts/configure.py`。

### 语义搜索新增向量索引 {#semantic-search-gets-a-vector-index}

迁移 0038 会在已存储的向量嵌入上构建 HNSW 索引，语义搜索和混合搜索不再需要把查询与每个分块逐一比较（见[向量索引](semantic-search.md#vector-index)）。

- 索引使用 `CREATE INDEX CONCURRENTLY` 构建：构建期间 Specivo 可以继续工作，但迁移要等它完成，`api` 容器的启动也因此要等它完成。几万个分块大约需要几秒（在笔记本电脑上，10 万个约 30 秒），数百万个则需要几分钟。可以先用 `docker compose exec db psql -U specivo -d specivo -c "SELECT count(*) FROM chunk_embeddings"` 统计你的分块数量。
- 如果索引能放进 PostgreSQL 的 `maintenance_work_mem`（默认 64 MB；按每个分块约 2 KB 估算），构建会快得多。放不下时 PostgreSQL 会在日志中给出提示。对于大型部署，可以在升级期间调大它，例如执行 `ALTER SYSTEM SET maintenance_work_mem = '1GB'; SELECT pg_reload_conf();`，升级后再改回去。
- 使用该索引需要 pgvector 0.8 或更高版本，内置的 `pgvector/pgvector:pg18` 镜像满足这一要求。使用外部数据库时，用 `SELECT extversion FROM pg_extension WHERE extname = 'vector'` 检查版本。
- 如果构建被中断，下次启动时会删除构建到一半的索引并重新构建。

### 只支持内置嵌入模型 {#only-the-bundled-embedding-model}

管理员 API 不能再注册嵌入模型：只支持内置的本地模型 `multilingual-e5-small`，不支持托管服务商（自带密钥）。迁移 0039 只保留一个默认模型；如果旧版本留下了多个模型，它会把本地模型保留为默认模型。如果默认模型来自其他提供商，语义搜索会保持关闭，日志中会提示一次；要换回本地模型，参阅[更换模型](semantic-search.md#changing-the-model)。

### 检查工时记录权限 {#check-time-tracking-permissions}

现在，查看工时记录需要项目中的 **查看工时记录** 权限，记录工时需要 **记录工时** 权限。0.9.0 之前，任何能打开项目的人都能查看其中的工时记录。升级后：

- **Reporter**（报告者）和内置的 **Non member**（非成员）角色不再能看到任何工时。如果某个角色的成员应该看到工时，请为该角色添加 **查看工时记录** 权限。
- 迁移会为 **Agent**（代理）角色授予 **查看工时记录** 权限，这样服务账户可以读回自己记录的工时。这只适用于名称仍为 *Agent* 的角色。如果你给它改过名，或者为智能体创建了自己的角色，请自行授予该权限。
- 拥有全部权限的 **Manager**（管理者）和 **Developer**（开发者）不受影响。
- 拥有 **记录工时** 但没有 **查看工时记录** 权限的自定义角色，可以记录工时，但记录之后看不到。请在 **管理 → 角色** 中检查你的自定义角色。

详见[工时记录](../projects/time-tracking.md#who-can-do-what)。

### 新的角色和追踪器设置 {#new-role-and-tracker-settings}

新增了 **管理 → 角色** 和 **管理 → 追踪器** 两个页面。角色现在有 *用户可见性* 和 *工时记录可见性* 两项设置，追踪器（Tracker，即工作项类型）可以设为 **默认私有**。所有已有角色和追踪器的初始值都保持现有行为（所有用户可见、所有工时记录可见、非私有），所以在你编辑之前不会有任何变化。详见[角色能看到什么](../projects/index.md#what-a-role-can-see)和[默认私有](../issues/creating.md#private-by-default)。

### 使用浏览器 Cookie 的脚本需要 CSRF 令牌 {#scripts-that-use-browser-cookies-need-a-csrf-token}

通过登录 Cookie 认证的调用，现在在执行修改密码、退出登录、退出所有会话、撤销会话，以及 `/api/v1/auth/` 下任何其他会改变状态的请求时，都必须发送 `X-CSRF-Token` 请求头。只有 4 个本来就无需会话的请求例外：登录、令牌刷新、忘记密码和重置密码。请求头的值就是 Specivo 在任意 `GET` 请求时设置的 `csrf_token` Cookie。缺少它的请求会被拒绝，返回 `403 CSRF validation failed`。Web 界面会替你发送这个请求头。

对于使用 API 密钥或 `Authorization: Bearer` 请求头的客户端，没有任何变化；脚本和智能体本来也应该用这种方式认证。

### 过长的 Markdown 会被拒绝 {#longer-markdown-is-refused}

工作项描述、评论、维基页面、版本描述和重复任务的描述，现在最多 **262,144 个字符**。超出时保存会被拒绝，并提示这个上限。已经存储的超长内容（例如导入的内容）会原样保留，并以纯文本显示。格式化耗时过长的文本也会以纯文本显示。详见[大小和复杂度限制](../reference/markdown.md#size-and-complexity-limits)。

### 搜索分页有上限 {#search-paging-is-capped}

REST 搜索端点会拒绝大于 1000 的 `offset`，返回 `422`；MCP 搜索工具接受的 `limit` 范围是 1 到 50。翻页深度超过这个范围的客户端，需要改为缩小查询范围。Web 搜索页面会把偏移量限制在上限内，而不是报错。

### 导入命令改名 {#import-command-renamed}

`python -m specivo.cli.import_redmine` 改成了 `python -m specivo.cli.import_data`。请更新所有按名称调用旧模块的脚本和定时任务。从 0.11.0 起，Redmine 直接导入已移除，见[升级到 0.11.0](#upgrading-to-0110)。

Redmine 导入还会带上匿名访问和非成员访问设置、角色的可见性设置，以及追踪器的默认私有设置。它绝不会打开实例级的匿名访问开关。

### 你可能注意到的其他变化 {#other-changes-you-may-notice}

- 如果文件所属的工作项你无权查看，访问该附件现在会返回“not found”，而不是开始下载；对于无法打开某个项目的人，该项目的共享版本也会隐藏。
- 在 Markdown 中，`![chart](chart.png)` 这样只写文件名的写法会链接到同名附件。详见[按文件名链接附件](../issues/attachments.md#link-to-an-attachment-by-filename)。
- 导入的账户可以保留原来的密码。此功能默认关闭，在 `LEGACY_PASSWORD_ALGORITHMS` 中列出算法后才会启用，见[配置](configuration.md#imported-passwords)。
