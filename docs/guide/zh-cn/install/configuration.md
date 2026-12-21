---
description: 介绍如何配置 Specivo，包括 .env 文件、关键环境变量、外部数据库与 Redis、数据目录、SMTP、反向代理与实时更新（WebSocket）以及嵌入模型。
---

# 配置 {#configuration}

Specivo 通过环境变量配置。Docker 栈只读取仓库根目录下的一个文件：`.env`。有三个密钥必须设置：`SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`；其余设置都有合理的默认值，需要时再覆盖。

## `.env` 文件 {#the-env-file}

`.env` 保存所有设置和密钥：端口、镜像版本、数据目录、注册模式、数据库和缓存的密码，以及 `SECRET_KEY`。只用一个文件是有原因的：Docker Compose 从 `.env` 读取 `docker-compose.yml` 中 `${...}` 的值，并把同一个文件传给容器，除此之外不读取任何其他文件。写在其他文件（例如早期版本的 `.env.local`）里的值不会到达容器。请把 `.env` 当作机密对待：不要纳入版本控制（仓库的 `.gitignore` 已经排除了它），并与数据库一起备份。

从示例文件开始，填入 `SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`：

```bash
cp .env.example .env
```

也可以让辅助脚本生成整个文件，并自动生成高强度的密钥：

```bash
make configure          # or: python scripts/configure.py
```

如果 `.env` 中已有 `SECRET_KEY`，再次运行 `make configure` 会保留它。密码也是如此，唯一的例外见[密钥](#secrets-secret_key)一节。

!!! note "用同一个用户运行 `configure.py` 和 Docker Compose"
    `configure.py` 创建的 `.env` 只有属主可读写（权限 `0600`）。Docker Compose 以运行它的用户身份读取该文件，所以 `configure.py` 和 `docker compose` 要用同一个用户运行，或者都用 `sudo` 运行。如果文件由一个用户创建，而栈由另一个用户启动，`docker compose` 就读不到它；这时用 `sudo chown <user> .env` 修改属主，不要放宽权限。

修改配置文件后，运行以下命令使其生效：

```bash
docker compose up -d
```

## 关键变量 {#key-variables}

| 变量 | 用途 / 默认值 |
|---|---|
| `COMPOSE_PROJECT_NAME` | 隔离一个实例（容器、网络、数据卷），以便在同一台主机上运行多个实例。默认 `specivo`。 |
| `SPECIVO_PORT` | nginx 对外的端口。默认 `9933`。 |
| `SPECIVO_DATA_DIR` | 持久化数据目录：数据库文件、日志、附件、主题。默认 `./specivo-data`。 |
| `SPECIVO_VERSION` | 镜像标签：`latest`，或固定的版本号，例如 `0.12.0`。 |
| `SPECIVO_IMAGE` | 镜像的拉取来源。默认 `specivo/specivo`（Docker Hub）。设为 `ghcr.io/specivo/specivo` 可从 GitHub Container Registry 拉取同一镜像，例如在 Docker Hub 无法访问的环境中。 |
| `POSTGRES_PASSWORD` | 使用内置 `db` 服务时 **必填**。内置 PostgreSQL 的密码，应为随机值，只能包含字母、数字和 `-._~`。Compose 用它拼出 `DATABASE_URL`，缺少时会给出提示并停止。见[密钥](#secrets-secret_key)。 |
| `POSTGRES_DB` / `POSTGRES_USER` | 内置 Postgres 的数据库名和用户名。默认 `specivo`。 |
| `SPECIVO_PG_IMAGE` | 内置 PostgreSQL 的镜像，它决定了主版本。默认 `pgvector/pgvector:pg19`；也支持 `pgvector/pgvector:pg18`。请在首次启动前选定，见 [PostgreSQL 版本](#postgresql-version)。 |
| `DATABASE_URL` | 默认不设置：Compose 会拼出 `postgresql+asyncpg://<user>:<POSTGRES_PASSWORD>@db:5432/<db>`。要使用自己的数据库就设置它；此时以它为准，也不再需要 `POSTGRES_PASSWORD`。 |
| `VALKEY_PASSWORD` | **必填**。内置 Valkey 的密码：服务器带着它启动，并拒绝没有提供密码的客户端。字符规则与 `POSTGRES_PASSWORD` 相同。 |
| `REDIS_URL` | 默认不设置：Compose 会拼出 `redis://:<VALKEY_PASSWORD>@valkey:6379/0`，即内置的 Valkey。要使用外部的 Redis 兼容服务器就设置它；此时以它为准。本指南中提到 Valkey 时，指的都是 `REDIS_URL` 所指向的服务器。 |
| `KILL_TOKEN` | 可选，紧急停止开关（kill switch）使用的应急令牌。不设置时，令牌方式关闭。设置的值必须至少 32 字节且不是占位符，否则 Specivo 不会启动。可以用 `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` 生成。 |
| `APP_URL` | Specivo 的公开地址，例如 `https://specivo.example.com`。邮件中的链接、仓库 Webhook URL 和[单点登录](single-sign-on/index.md)的地址都由它生成。见[公开地址（`APP_URL`）](#public-address-app_url)。 |
| `STEALTH_PREFIX` | 一个保密的路径，整个实例都在它之下提供服务，例如 `/x7k2-tracker`。默认不设置。见[路径前缀（`STEALTH_PREFIX`）](#path-prefix-stealth_prefix)。 |
| `SECRET_KEY` | **必填**。用于签名会话和令牌，并派生出加密已存储密钥的密钥。应为至少 32 字节的唯一随机值，写在 `.env` 中。缺少时 Docker Compose 会给出提示并停止，Specivo 也拒绝占位符和已公开的密钥。见[密钥](#secrets-secret_key)。 |
| `DEBUG` | 生产环境中为 `false`。 |
| `REGISTRATION_MODE` | `open` 允许任何人自行注册。要求凭邀请加入时，使用封闭模式。 |
| `CAPTCHA_ENABLED` | 注册表单上的验证码。 |
| `SEARCH_ENGINE_INDEXING` | 允许搜索引擎索引无需账户即可阅读的页面。默认 `false`。**管理 → 设置 → 匿名访问** 中的复选框优先于它。见[搜索引擎](#search-engines)。 |
| `ROBOTS_TXT` | 固定的 `robots.txt`，替换 Specivo 自己生成的那份。默认不设置。管理设置 `robots_txt` 优先于它。见[搜索引擎](#search-engines)。 |
| `CORS_ORIGINS` | 允许携带已登录用户的 Cookie 调用 API 的其他浏览器来源，例如 `["https://tools.example.com"]`。默认为空：Specivo 自己的页面不需要添加。只列出你信任的来源。 |
| `AUDIT_LOG_RETENTION_MONTHS` | [安全审计日志](audit-log.md)在当前月份之前保留的整月数；更早的月份每天清理一次。默认 `12`。`0` 表示全部保留。 |
| `MEETING_MEDIA_MAX_SIZE_MB` | 一场会议可保存的音频或视频录制文件的最大大小，单位 MB。默认 `500`，最大 `2000`。超出的上传会以 `413` 拒绝，磁盘上不留任何内容。其他附件仍按各自的 50 MB 上限。如果 Specivo 前面有你自己的代理，它在媒体路由上的请求体上限至少要有这么大，见[会议录制](#meeting-recordings)。录制文件保留多久是项目设置，即 `meeting_media_retention_days`。 |
| `FFPROBE_PATH` | 读取[录制文件元数据](#recording-metadata)的 ffprobe 可执行文件。默认：`PATH` 中的 `ffprobe`（镜像已内置）。路径不存在时，元数据功能关闭。 |
| `FFPROBE_TIMEOUT_SECONDS` | 一次探测最多可运行的秒数，超时即被终止。默认 `30`。 |
| `MEDIA_TOOL_MEMORY_MB` | 一次 ffprobe 运行可使用的地址空间，单位 MiB。默认 `1024`。 |
| `MEDIA_VALKEY_PASSWORD` | `specivo-media` 的密码，它是隔离的媒体 worker 使用的 Valkey 用户。必填；`make configure` 会生成它。见[录制文件元数据](#recording-metadata)。 |
| `MEDIA_QUEUE` | 媒体工具任务的 Celery 队列。默认 `media`，由 `celery-media` 读取。设为 `celery` 则改在 `celery-worker` 中运行，且必须同时设置 `MEDIA_ALLOW_UNISOLATED=true`（此时把 `celery-media` 缩容到 0，并让 `celery-worker` 使用 `-media` 镜像：只有该镜像包含 ffprobe）。 |
| `MEDIA_ALLOW_UNISOLATED` | 允许隔离的媒体 worker 之外的 worker 运行 ffprobe。默认 `false`。 |
| `ATTACHMENT_FILE_SWEEP` | 每晚的附件清理（UTC 02:40）如何处理附件目录中没有任何附件记录指向、且超过一天的文件：`delete` 将它们移到附件目录内的 `.sweep-trash/<YYYY-MM-DD>/`，`dry_run` 只在日志中逐个列出（路径、大小、修改时间），不动任何文件，`off` 保留它们。默认 `delete`。所属问题、页面、评论或会议已不存在的附件记录在任何模式下都会被删除；它们的文件随后就没有记录指向，和其他文件一样经过这项清理。附件目录只能属于一个 Specivo 实例：不要让两个实例共用它。见[附件清理回收站](#attachment-sweep-trash)。 |
| `ATTACHMENT_SWEEP_TRASH_DAYS` | 清理回收站中每个日期文件夹保留的天数，到期后被永久删除。默认 `14`。`0` 表示在同一次运行中直接删除，无法恢复。只有在 `delete` 模式下、且当晚制动没有停止清理时，才会清除旧文件夹。 |
| `ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT` / `ATTACHMENT_FILE_SWEEP_MIN_FILES` / `ATTACHMENT_FILE_SWEEP_MAX_FILES` | 这项清理的制动。以下情况下它不移动任何文件，并记录一条带有计数的 `ERROR` 日志：数据库中完全没有附件记录；磁盘上没有任何文件与记录匹配；将要移走的文件超过 `MAX_FILES` 个（默认 `1000`）；或者将要移走的文件超过 `MIN_FILES` 个（默认 `25`）且超过附件文件的 `MAX_SHARE_PERCENT`（默认 `10`；缩略图不计入）。它能发现空的或错误的数据库以及大范围的不一致，但发现不了小范围的不一致，例如从几天前的转储恢复的数据库：这时保护你的是回收站。在 `dry_run` 模式下，日志列出这些文件（最多 2000 行），然后说明制动是否会停止这次运行。 |
| `WIKI_TRASH_RETENTION_DAYS` | 已删除的维基（Wiki）页面在[维基回收站](../wiki/history-linking.md#delete-and-restore)中保留的天数。到期后，worker 每天一次将其连同历史记录、评论和附件永久删除。默认 `90`。`0` 表示回收站永久保留。 |
| `NOTIFICATION_RETENTION_DAYS` | 已读或已完成的[通知](../notifications/index.md#how-long-notifications-are-kept)在最后一次事件之后保留的天数，到期后每天清理一次。未读通知保留两倍时间。默认 `90`。`0` 表示全部保留。 |
| `AGENT_ACTIVITY_RETENTION_DAYS` | ai-usage 上报程序发送的[工作活动](../ai-agents/reporting-ai-usage.md#work-activity)保留的天数，按记录所属的 UTC 日期计算；更早的记录每天清理一次，摄入接口也会拒绝这么旧的记录（`expired`）。用量记录、费用、实测时间和智能体会话都会保留：较早的会话不再显示文件、行数、测试和工作时间线，并在下次重建时失去其子智能体行。每次删除了数据行的运行都会以 `agent_activity_purged` 记入审计日志。默认 `400`，这本来就是摄入接口接受的最早日期。`0` 表示全部保留；其他值至少为 `30`（设为 1 到 29 时 Specivo 不会启动）。 |
| `CREDENTIAL_AUDIT_RETENTION_MONTHS` | 凭据审计记录在当前月份之前保留的整月数。这份记录包含凭据代理（credential broker）为智能体签发的每一个访问外部系统（GitHub、GitLab）的短期凭据，以及每一次吊销。更早的数据行每天清理一次；凭据本身不受影响。计算方式与 `AUDIT_LOG_RETENTION_MONTHS` 相同（按 UTC）：设为 `24` 时，在 2026 年 12 月 18 日，保留的最早日期是 2024 年 12 月 1 日。每次删除了数据行的运行都会以 `credential_audit_purged` 记入审计日志。默认 `24`。`0` 表示全部保留；除此之外最小的值 `1` 仍会保留当前月份和上一个完整的月份。 |
| `TRUSTED_PROXIES` | 允许在 `X-Forwarded-For` 中指明客户端的反向代理地址，格式为地址或网段的 JSON 列表。默认 `[]`（连接的来源地址即客户端）；内置栈将其设为内置 nginx 的地址 `["10.213.47.2/32"]`。见[代理之后的客户端地址](#client-addresses-behind-a-proxy)。 |
| `TRUSTED_PROXY_HOPS` | Specivo 前面串联了几层代理。默认 `1`。 |
| `REALTIME_ENABLED` | 浏览器通过 `/ws/` 上的 WebSocket 接收实时更新。默认 `true`。你自己的反向代理必须放行它。见[实时更新（WebSocket）](#live-updates-websockets)。 |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_TLS` / `SMTP_USER` / `SMTP_PASSWORD` | 外发邮件（可选）。 |
| `SMTP_MESSAGE_ID_DOMAIN` | 外发邮件 `Message-ID` 和 `List-Id` 中的域名：必须是普通主机名，例如 `mail.example.com`；其他任何值都会让 Specivo 无法启动。默认：`SMTP_FROM` 的域名。 |
| `MARKDOWN_RENDER_DEADLINE_SECONDS` | 渲染一个 Markdown 字段（描述、评论、维基页面）可使用的 CPU 秒数，超过后改为以纯文本显示。实际耗时也不得超过该值的 4 倍。这是一道兜底措施：渲染会很慢的文本在渲染之前就已被拦下。它按 CPU 时间计算，所以主机繁忙不会触发它。默认 `2`，并按 `MARKDOWN_RENDER_SPEED_FACTOR` 缩放；实际中最大的页面在性能较好的机器上不到半秒即可渲染完。见[大小与复杂度限制](../reference/markdown.md#size-and-complexity-limits)。 |
| `MARKDOWN_RENDER_REQUEST_BUDGET_SECONDS` | 一个页面或一次 API 响应中所有 Markdown 字段（描述及其评论和历史记录）合计可使用的 CPU 秒数。用完后，剩余字段以纯文本显示。默认 `5`，并按 `MARKDOWN_RENDER_SPEED_FACTOR` 缩放。 |
| `MARKDOWN_RENDER_SPEED_FACTOR` | 上面两项设置是按当前性能较好的机器给出的。Specivo 会测量本主机渲染 Markdown 慢多少，每个进程在首次使用时测量一次（以 INFO 级别记录为 “Markdown render speed factor”），并把两项限制都乘以这个系数（介于 1 和 20 之间），这样大页面在慢速或低功耗硬件上仍能渲染。设置固定值可覆盖测量结果，例如 `1` 表示关闭缩放。默认：实测值。 |

## 密钥（`SECRET_KEY` 与服务密码） {#secrets-secret_key}

`SECRET_KEY` 是 Specivo 启动时唯一不可缺少的值。它没有默认值：`.env` 中没有它时，`docker compose` 会以 “SECRET_KEY is not set” 停止；密钥短于 32 字节、是占位符或是源代码中公开过的密钥时，应用本身也拒绝启动。生成一个密钥并写入 `.env`：

```bash
# .env
SECRET_KEY=<the output of the command below>
```

```bash
python3 -c "import secrets; print(secrets.token_hex(64))"
```

!!! warning "保管好密钥，不要在运行中的安装上更换"
    这个密钥用于签名登录令牌；Specivo 加密存储的机密（单点登录的客户端密钥，以及单点登录会话上保存的 ID 令牌）也是用它派生出的密钥加密的。换一个密钥会让所有人退出登录，还会让这些已存储的机密无法读取：Specivo 不会报错，但提供商列表会显示 **无法读取，请重新输入**，你需要逐个打开提供商，重新输入客户端密钥。请把密钥与数据库一起备份；见[备份与恢复](backup-restore.md#what-depends-on-secret_key)。

### 数据库和缓存的密码 {#database-and-cache-passwords}

内置的 PostgreSQL 和 Valkey 同样没有内置密码。`.env` 中没有它们时，Compose 会以 “POSTGRES_PASSWORD is not set” 或 “VALKEY_PASSWORD is not set” 停止；如果 `DATABASE_URL` 或 `REDIS_URL` 指向内置的 `db` 或 `valkey` 服务，却没有密码、使用了 `specivo` 这类已公开的密码，或密码短于 16 个字符，Specivo 会拒绝启动。`make configure` 会生成这两个密码。手动生成：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

只使用字母、数字和 `-._~`：密码会不经编码直接写进 URL。Compose 随后用它们拼出 `DATABASE_URL` 和 `REDIS_URL`。你自己设置的 URL 优先于拼出的 URL，所以使用自己的数据库或缓存服务器时，请参阅[外部数据库与 Redis](#external-database-and-redis)。

- **Valkey** 每次启动都会读取密码。密码不会出现在任何命令行上：容器把它写入一个只有 `valkey` 用户可读的配置文件（位于容器内部，绝不在挂载的数据卷上），再把该文件交给服务器，所以 `ps` 和 `docker inspect` 显示的命令中只有变量名。密码的值在容器的环境变量中，任何有 Docker 访问权限的人都能读到，就像他们能读到 `SECRET_KEY` 一样。健康检查通过环境变量传递密码。修改 `VALKEY_PASSWORD` 只需要执行 `docker compose up -d`。Valkey 中只有临时数据。
- **PostgreSQL** 只在首次创建数据目录（`<SPECIVO_DATA_DIR>/postgresql`）时应用 `POSTGRES_PASSWORD`。之后再改 `.env` 中的值不会改变数据库，应用会因 “password authentication failed” 而失败。因此 `make configure` 只在该目录为空或不存在时生成新密码，之后一直保留 `.env` 中的那个。要在运行中的安装上修改密码，先在数据库内部设置它：

    ```bash
    docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
    \getenv role POSTGRES_USER
    \getenv pw POSTGRES_PASSWORD
    SET log_min_error_statement = panic;
    SET log_statement = 'none';
    ALTER ROLE :"role" PASSWORD :'pw';
    SQL
    ```

    先把新值写入 `.env`，用 `docker compose up -d --wait db` 重建数据库容器，然后运行上面的命令，最后再执行一次 `docker compose up -d`。`psql` 通过容器的本地套接字登录，所以不需要旧密码。
- **数据目录已存在，但密码未知**。如果 `make configure` 发现数据目录中已有数据库，而 `.env` 中没有高强度的 `POSTGRES_PASSWORD`，它不会写入密码（新密码与数据库对不上），而是提示你自行设置。弱密码或已公开的密码（例如早期版本的 `specivo`）只有在你确认后才会保留（并且在你更换它之前，Specivo 不会用它启动）；在没有终端的环境中运行时，则会报错停止。

!!! warning "检查注册设置"
    同时检查 `REGISTRATION_MODE`。设为 `open` 时，任何能访问该 URL 的人都可以创建账户。私有部署请改用封闭模式，通过邀请添加成员。

## 外部数据库与 Redis {#external-database-and-redis}

内置的 `db` 和 `valkey` 服务用起来方便，但不是必需的。要改用自己的服务器或托管服务，把 URL 指向它们即可。你设置的 URL 优先于 Compose 用 `POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD` 拼出的 URL，所以使用自己的数据库时不需要 `POSTGRES_PASSWORD`：

```bash
# .env
DATABASE_URL=postgresql://specivo:pass@db.example.com:5432/specivo?sslmode=verify-full
PGSSLROOTCERT=/run/specivo/db-ca.crt
REDIS_URL=redis://:pass@cache.example.com:6379/0
```

Specivo 通过 asyncpg 连接，所以托管服务给出的普通 `postgresql://` 或 `postgres://` URL 会被当作 `postgresql+asyncpg://` 使用。密码中如果有字母、数字和 `-._~` 以外的字符，要以百分号编码的形式写入 URL（`@` 写作 `%40`，`/` 写作 `%2F`）。只有 URL 指向内置的 `db` 或 `valkey` 主机时，Specivo 才检查密码强度。

切换之前，先对新数据库运行[数据库检查](#database-check)：它会告诉你 Specivo 能否使用该数据库，不能的话需要改什么。

### Valkey 内存 {#valkey-memory}

Valkey 保存任务队列、速率限制计数器和审计节流的计数，所以它运行时不设内存上限，也不设淘汰策略：淘汰键会丢掉排队中的任务和计数器。在你自己的服务器上也请保持这样（`maxmemory-policy noeviction`）。Specivo 改为监视内存用量：

| 变量 | 说明 |
|---|---|
| `VALKEY_MEMORY_WARN_MB` | Valkey 内存用量的阈值，单位 MiB。超过后，健康检查（`/health/`）报告 `redis_memory: high` 和 `status: degraded`，worker 每 5 分钟记录一条警告。如果服务器自身设置了 `maxmemory`，且其 80% 低于该值，则以这 80% 为准。默认 `512`；`0` 表示只按服务器的 `maxmemory` 判断。 |

内存偏高时，健康检查仍然返回 HTTP 200，所以不会触发任何重启。需要告警的话，从主机上轮询 `/health/`（内置 nginx 只对私有网络响应它），在 `redis_memory` 持续为 `high` 时告警；或者监视 worker 日志中的 `past the warning threshold`。

### 关闭内置服务 {#turning-the-bundled-services-off}

使用自己的数据库时，不要让内置的 `db` 启动。否则它会在没有密码的情况下与你的数据库并行启动，拒绝创建数据库，并不断重启（`docker compose up --wait` 也会把它报告为不健康）。不要修改 `docker-compose.yml`，每次升级都会替换它。把下面的内容放进它旁边的 `docker-compose.override.yml`，Compose 会自动读取这个文件：

```yaml
# docker-compose.override.yml
services:
  db:
    profiles: [bundled-db]
  # valkey:                      # also with your own Redis or Valkey server
  #   profiles: [bundled-valkey]
```

带有 profile 而该 profile 未启用的服务不会启动；`api` 容器把 `db` 和 `valkey` 列为可选依赖，所以没有它们栈也能启动。运行 `make configure` 时，如果你回答使用自己的数据库或缓存服务器，它会替你写好这个文件（你自己写的 override 文件不会被改动，它只会打印出需要添加的行）。即使关闭了 `valkey` 服务，也要在 `.env` 中保留一个 `VALKEY_PASSWORD`（任意生成的值即可）：Compose 仍然要求它存在。

`scripts/pg-upgrade.sh` 和本指南中的 `docker compose exec db ...` 命令只适用于内置数据库。自有数据库的备份见[备份与恢复](backup-restore.md#with-your-own-database)。

### 版本与扩展 {#versions-and-extensions}

对 PostgreSQL 主版本的要求与内置数据库相同：**18** 和 **19** 经过测试并受支持，低于 18 时 Specivo 拒绝启动。见 [PostgreSQL 版本](#postgresql-version)。

数据库需要四个扩展：

| 扩展 | 用途 | 受信任 |
|---|---|---|
| `vector`（pgvector **0.8** 或更高版本） | 语义搜索和相似工作项（Issue） | 否：需由超级用户创建 |
| `pg_trgm` | 相似工作项建议 | 是 |
| `ltree` | 项目层级 | 是 |
| `btree_gist` | 防止 [AI 模型价格](ai-model-prices.md)的有效期相互重叠 | 是 |

`pg_trgm`、`ltree` 和 `btree_gist` 随 PostgreSQL 一起提供。pgvector 则不是：服务器上必须已经安装它。请使用 pgvector 0.8 或更高版本：语义搜索只有借助 0.8 的迭代索引扫描才会用上向量索引，在更早的版本上会逐一比较每个向量嵌入（内置镜像自带 0.8）。

### 数据库角色及其权限 {#database-role}

Specivo 不需要超级用户。数据库迁移以 `DATABASE_URL` 中的角色运行，应用也使用同一个角色。有两种可行的配置，都在 PostgreSQL 18 和 19 上测试过。

**角色拥有数据库（最简单）**。由超级用户（或云服务的管理角色）执行一次：

```sql
CREATE ROLE specivo LOGIN PASSWORD '...';
CREATE DATABASE specivo OWNER specivo;
\c specivo
CREATE EXTENSION vector;
```

之后迁移会自行创建 `pg_trgm`、`ltree` 和 `btree_gist`：它们是受信任的扩展，数据库的所有者可以创建。pgvector 在 PostgreSQL 18 和 19 上都不是受信任的扩展，所以由超级用户创建。作为所有者，该角色在 `public` 模式上也有 `CREATE` 权限，Specivo 的表就放在这个模式中。

**数据库由其他角色拥有**。这时该角色需要 `public` 模式上的 `USAGE` 和 `CREATE` 权限（PostgreSQL 15 及以后不再把这里的 `CREATE` 授予所有人），另外还需要以下二者之一：数据库上的 `CREATE` 权限，以便它创建三个受信任的扩展；或者由别人替它把四个扩展都创建好：

```sql
\c specivo
GRANT USAGE, CREATE ON SCHEMA public TO specivo;
CREATE EXTENSION vector;
CREATE EXTENSION pg_trgm;   -- or: GRANT CREATE ON DATABASE specivo TO specivo;
CREATE EXTENSION ltree;
CREATE EXTENSION btree_gist;
```

不需要其他任何权限：不需要 `CREATEDB`、`CREATEROLE`、`TEMPORARY`，也不需要加入类似超级用户的角色。如果缺少 pgvector 或其他某个扩展，而该角色又无法创建它，[数据库检查](#database-check)会阻止启动，并指出是哪个扩展以及服务器给出的原因。

### TLS {#database-tls}

在 URL 中用 libpq 的 `sslmode` 或 asyncpg 的 `ssl` 设置 TLS 模式：两者 Specivo 都接受，并作为 `ssl` 传递。可用的模式与 libpq 相同：`disable`、`allow`、`prefer`（默认）、`require`、`verify-ca` 和 `verify-full`。数据库位于你无法控制的网络另一端时，使用 `verify-full`：它会校验服务器证书及其主机名。

其他仅 libpq 支持的选项（`sslnegotiation`、`sslpassword`、`channel_binding`、`gssencmode` 等）同样会被拒绝：asyncpg 在 URL 中没有与它们对应的选项。

asyncpg 不从 URL 读取证书文件。URL 中带有 `sslrootcert`、`sslcert`、`sslkey` 或 `sslcrl` 时，Specivo 会拒绝它，并指出应改为设置哪个变量：

| libpq URL 中的写法 | 改为在 `.env` 中设置 |
|---|---|
| `sslrootcert=`（签发服务器证书的 CA） | `PGSSLROOTCERT=` |
| `sslcert=`、`sslkey=`（客户端证书） | `PGSSLCERT=`、`PGSSLKEY=` |
| `sslcrl=` | `PGSSLCRL=` |

`.env` 会传给应用容器，所以这些变量也会传到。证书文件本身必须在容器内部：在 `docker-compose.override.yml` 中把它挂载到每个连接数据库的服务里：

```yaml
# docker-compose.override.yml
services:
  db:
    profiles: [bundled-db]
  api:
    volumes: ["./certs/db-ca.crt:/run/specivo/db-ca.crt:ro"]
  celery-worker:
    volumes: ["./certs/db-ca.crt:/run/specivo/db-ca.crt:ro"]
  celery-embeddings:
    volumes: ["./certs/db-ca.crt:/run/specivo/db-ca.crt:ro"]
  celery-beat:
    volumes: ["./certs/db-ca.crt:/run/specivo/db-ca.crt:ro"]
```

该文件必须能被应用的用户（uid 10001）读取：对 CA 文件执行 `chmod 644` 即可。使用 `verify-ca` 或 `verify-full` 而没有设置 `PGSSLROOTCERT` 时，连接会失败：系统的 CA 存储不会被自动使用。如果服务器证书由公共 CA 签发，把 `PGSSLROOTCERT` 指向镜像中的 CA 存储 `/etc/ssl/certs/ca-certificates.crt`。`require` 只加密、不校验，除非给出了 CA 文件；那时它会像 `verify-ca` 一样校验证书，与 libpq 的行为一致。

### 连接池中间件 {#connection-poolers}

PgBouncer 这类连接池只能在 **会话模式** 下使用。**不支持事务模式和语句模式**。有几个后台任务（包括重建搜索索引、重建工作项链接图和回填智能体会话）会跨多个事务持有一把 PostgreSQL 会话级咨询锁，以保证同一时间只有一个在运行。在事务模式下，连接池会把每个事务交给任意一个服务器连接，于是锁在错误的连接上释放，实际上一直被持有：这些任务此后每次运行都会被跳过，直到连接池关闭那个服务器连接。（asyncpg 的预处理语句本身可以在 PgBouncer 1.21 及以上版本中使用，前提是设置了 `max_prepared_statements`；排除事务模式的原因是咨询锁。）

持有会话级咨询锁的有：搜索索引重建、链接图重建、向量嵌入回填、智能体会话回填、向量索引分区的创建和删除，以及每日的分区任务和保留期限任务。请求的[时间限制](#statement-timeouts)在两种模式下都能工作（它们使用 `SET LOCAL`，随事务结束而失效）；关闭语句缓存的 asyncpg（在 URL 中写 `prepared_statement_cache_size=0`）同样可以；排除事务模式的原因是咨询锁。

在会话模式下，按应用的需要设置连接池大小：`api` 容器最多保持 `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` 个连接（默认 10 + 20），每个 Celery worker 进程在执行任务时使用一到两个连接。`celery-worker` 每个 CPU 运行一个进程，`celery-embeddings` 运行 `EMBEDDING_WORKER_CONCURRENCY` 个进程（默认 1）。连接池小于总需求时，请求需要等待空闲连接；见[连接池](#connection-pool)。

### 托管服务 {#managed-services}

以下是我们对几种常见服务的了解。迁移之前，请核对服务商当前的扩展列表和 pgvector 版本：

- **AWS RDS 和 Aurora PostgreSQL** 的受支持扩展列表中包含 `vector`、`pg_trgm`、`ltree` 和 `btree_gist`。`vector` 由拥有 `rds_superuser` 角色的用户创建；主用户拥有该角色。使用 `verify-full` 时，下载 RDS 的 CA 证书包，并按上文把 `PGSSLROOTCERT` 指向它。
- **Google Cloud SQL for PostgreSQL**：创建扩展的角色需要 `cloudsqlsuperuser`（默认的 `postgres` 用户拥有该角色）。
- **Azure Database for PostgreSQL 灵活服务器**：扩展必须先在服务器参数 `azure.extensions` 中列为允许；迁移之前把 `vector`、`pg_trgm`、`btree_gist` 和 `ltree` 加进去。

### 升级外部数据库 {#upgrading-an-external-database}

自有数据库用服务商的工具或你自己的工具升级（`pg_upgrade`、转储再恢复，或托管服务的主版本升级）；`scripts/pg-upgrade.sh` 只适用于内置数据库。Specivo 只有两点要求：

1. **受支持的主版本**。先检查新服务器：

    ```bash
    docker compose stop nginx api celery-worker celery-embeddings celery-beat
    # ... upgrade the database ...
    docker compose run --rm --no-deps --entrypoint python api -m specivo.cli.db_check
    ```

    `--entrypoint python` 让容器只运行检查：按容器的正常启动方式，还会执行迁移。

    `pg_upgrade` 会让每个扩展停留在旧服务器上的版本，即使新服务器自带更新的版本。它把更新语句写入运行目录下的 `update_extensions.sql`（使用 Debian 和 Ubuntu 的 `pg_upgradecluster` 时，位于 `/var/log/postgresql/pg_upgradecluster-<old>-<new>-<cluster>.*/` 下）。以超级用户身份对每个数据库执行该文件，例如 `psql -d specivo -f update_extensions.sql`。如果没有这个文件，或者检查提示 pgvector 低于 0.8，就手动更新扩展：`ALTER EXTENSION vector UPDATE;`。

    同时检查服务器设置。`pg_upgrade` 不复制任何配置；`pg_upgradecluster` 会复制 `postgresql.conf`，但不复制其 `conf.d/` 目录中的文件，所以放在那里的调优项（`shared_buffers`、`max_connections` 等）会回到默认值，直到你把它们复制过去并重启服务器。把新服务器上 `SHOW max_connections;` 的结果与旧值对比：Specivo 的各个进程都需要连接。

2. 升级完成、栈重新启动后，**重建一次搜索索引**：

    ```bash
    docker compose up -d
    docker compose exec api python -m specivo.cli.reindex_fts
    ```

    （或者在 **管理 → 设置** 中点击 **立即重建索引**）。PostgreSQL 19 对某些词的词干提取结果与 18 不同（例如 *organization*）。无论是 `pg_upgrade` 之后还是恢复之后，已存储的搜索向量都保留着旧词干，因为恢复时数据行是在填充向量的触发器建立之前加载的。所以在重建之前，搜索会漏掉这些词。

Specivo 的设置无需任何改动，`SPECIVO_PG_IMAGE` 也不适用于你自己的数据库。

## 数据目录 {#the-data-directory}

容器重启后必须保留的一切都放在 `SPECIVO_DATA_DIR` 下（默认 `./specivo-data`）：

- `postgresql/`：内置数据库的文件
- 上传到工作项、维基页面和评论中的附件
- `logs/`：应用和 nginx 的日志
- 主题，以及嵌入模型（如果你下载了）

请把这个目录与数据库转储一起备份。见[备份与恢复](backup-restore.md)。

## 附件清理回收站 {#attachment-sweep-trash}

worker 每晚把没有任何记录指向、且超过一天的附件文件移到数据目录中的 `attachments/.sweep-trash/<YYYY-MM-DD>/`，
并保留它们所在的子文件夹（`meeting-media/`、`thumbnails/`）。worker 日志会写明每个文件及其大小和修改时间。
日期文件夹在 `ATTACHMENT_SWEEP_TRASH_DAYS`（默认 14）天后被永久删除。回收站只在 `delete` 模式下清除：在 `dry_run`
或 `off` 模式下，以及制动停止清理的那一晚，回收站都不会被清除。

要恢复文件，先确认数据库是正确的（或设置 `ATTACHMENT_FILE_SWEEP=off` 并重启 `celery-worker`），否则下一晚
又会把它们移走。然后把日期文件夹中的文件以硬链接的方式放回附件目录，再删除该文件夹。硬链接（`-l`）不占用额外空间，
`-n` 不会覆盖已经存在的文件：

```bash
docker compose exec celery-worker sh -c \
  'cd data/attachments && cp -al -n .sweep-trash/2026-12-20/. . && rm -r .sweep-trash/2026-12-20'
```

如果你修改过 `ATTACHMENT_UPLOAD_DIR`，请 `cd` 到该目录，而不是 `data/attachments`。

回收站和附件在同一块磁盘上，所以在清除之前会占用空间。附件目录只能属于一个 Specivo 实例：两个实例共用它时，
每个实例都会把对方的文件当作遗留文件。

## PostgreSQL 版本 {#postgresql-version}

Specivo 支持 PostgreSQL **18** 和 **19**。完整的测试套件在 19 上运行。PostgreSQL 18 由外部数据库冒烟测试和从 18 升级到 19 的冒烟测试覆盖。低于 18 时 Specivo 不会启动（见[数据库检查](#database-check)）：从 0.19.0 起，审计日志的读取依赖 PostgreSQL 18 新增的索引跳跃扫描（skip scan）。内置数据库一直是 18 或更新的版本；如果[自己的数据库](#external-database-and-redis)版本更旧，请先用服务商的主版本升级方式把它升级到 18 或 19（见[升级外部数据库](#upgrading-an-external-database)）。

内置数据库是 PostgreSQL 19，除非你用 `SPECIVO_PG_IMAGE` 另行选择：

```bash
# .env
SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
```

请在 **首次启动之前** 设置它。镜像把每个主版本的文件放在各自的子目录中（`<SPECIVO_DATA_DIR>/postgresql/18`、`.../19`），所以在已有数据的安装上，只手动修改 `SPECIVO_PG_IMAGE` 是不够的：新的主版本没有自己的数据时，数据库会拒绝启动并说明原因。要把现有数据库迁移到更新的主版本，请运行 `scripts/pg-upgrade.sh`，详见[升级 PostgreSQL](upgrading.md#upgrading-postgresql)。

使用[自己的数据库](#external-database-and-redis)时，对主版本的要求相同，而 `SPECIVO_PG_IMAGE` 不适用：见[升级外部数据库](#upgrading-an-external-database)。

## PostgreSQL 设置档位 {#postgresql-profiles}

内置 PostgreSQL 启动时使用按主机内存大小确定的设置，通过 `.env` 中的 `DB_PROFILE` 选择：

```bash
# .env
DB_PROFILE=medium
DB_SHM_SIZE=1g
```

| 档位 | 适用主机内存 | `shared_buffers` | `effective_cache_size` | `work_mem` | `maintenance_work_mem` | `max_connections` | 并行 worker（总数 / 每个查询 / 每次索引构建） | WAL 大小（最小 / 最大） | `DB_SHM_SIZE` |
|---|---|---|---|---|---|---|---|---|---|
| `small`（默认） | 2 到 4 GB | 256MB | 1GB | 8MB | 128MB | 100 | 2 / 1 / 1 | 256MB / 1GB | `1g` |
| `medium` | 8 到 16 GB | 2GB | 6GB | 16MB | 512MB | 200 | 4 / 2 / 2 | 1GB / 4GB | `1g` |
| `large` | 32 GB 及以上 | 8GB | 24GB | 32MB | 2GB | 300 | 8 / 4 / 4 | 2GB / 16GB | `4g` |
| `none` | | 镜像自身的设置 | | | | | | | |

这里的内存指整台主机的内存：各档位为 `api`、各个 worker、嵌入模型（每个 `celery-embeddings` 进程几百 MB）和 Valkey 留出了空间。每个档位还都假定使用 SSD 存储（`random_page_cost = 1.1`、`effective_io_concurrency = 200`），压缩预写日志（WAL），并且比 PostgreSQL 的默认值更早地对繁忙的表执行 vacuum 和 analyze。每个档位的完整设置以 `postgresql.conf` 行的形式列在下面。

修改 `DB_PROFILE` 后，重建数据库容器：`docker compose up -d db`。数据库日志会写明它启动时使用的档位（`docker compose logs db | grep profile`）。设为上述四个值以外的值时，数据库会给出提示并停止。

**共享内存**。并行查询和并行索引构建把工作内存放在容器的 `/dev/shm` 中，其大小为 `DB_SHM_SIZE`（默认 `1g`）。只有在有任务运行时才会占用。`small` 和 `medium` 用默认值就够；使用 `large` 时，设置 `DB_SHM_SIZE=4g`。`/dev/shm` 小于档位所需时，数据库仍会启动，并记录一条说明此事的警告。

**在档位之上加你自己的设置**。不要修改 `docker-compose.yml`，每次升级都会替换它。在 `docker-compose.override.yml` 中给出单项设置，它们优先于档位中的值：

```yaml
# docker-compose.override.yml
services:
  db:
    command: postgres -c work_mem=24MB -c max_connections=250
```

调高 `max_connections` 消耗的内存取决于各进程实际打开的连接，而不是这个上限本身；Specivo 会打开多少连接，见[连接池](#connection-pool)。

**`ALTER SYSTEM` 和挂载的 `postgresql.conf`**。档位通过服务器命令行（`-c`）传递设置，而 PostgreSQL 让命令行参数优先于 `postgresql.conf`，也优先于 `ALTER SYSTEM` 写入的 `postgresql.auto.conf`。因此，档位中给出的设置会忽略这两个文件：`ALTER SYSTEM SET work_mem = '64MB'` 会被保存并显示为待生效，但实际生效的仍是档位中的值。要用文件或 `ALTER SYSTEM` 管理设置，请设置 `DB_PROFILE=none`；只想改几项的话，像上面那样写在 `command:` 中。`postgresql.auto.conf` 中有设置而档位又处于开启状态时，数据库会在启动时记录一条警告（`docker compose logs db | grep auto.conf`）。

### 使用自己的数据库时 {#postgresql-profiles-external}

`DB_PROFILE` 只作用于内置的 `db` 服务。对于[自己的数据库](#external-database-and-redis)，按数据库主机的内存选出合适的档位，把它的设置行写进 `postgresql.conf`（或其 `conf.d/` 目录中的某个文件），然后重启 PostgreSQL：`shared_buffers`、`max_connections`、`max_worker_processes` 和 `autovacuum_max_workers` 只有重启后才生效。在托管服务上，把相同的值设为服务器参数。这些大小假定数据库与 Specivo 共用一台主机；如果数据库独占一台主机，`shared_buffers` 可以提高到内存的四分之一，`effective_cache_size` 可以提高到四分之三。

所有档位：

```ini
random_page_cost = 1.1
effective_io_concurrency = 200
wal_compression = on
checkpoint_completion_target = 0.9
autovacuum_vacuum_scale_factor = 0.05
autovacuum_analyze_scale_factor = 0.025
```

`small`（2 到 4 GB）：

```ini
shared_buffers = 256MB
effective_cache_size = 1GB
work_mem = 8MB
maintenance_work_mem = 128MB
max_connections = 100
max_worker_processes = 8
max_parallel_workers = 2
max_parallel_workers_per_gather = 1
max_parallel_maintenance_workers = 1
min_wal_size = 256MB
max_wal_size = 1GB
autovacuum_vacuum_cost_limit = 400
```

`medium`（8 到 16 GB）：

```ini
shared_buffers = 2GB
effective_cache_size = 6GB
work_mem = 16MB
maintenance_work_mem = 512MB
max_connections = 200
max_worker_processes = 8
max_parallel_workers = 4
max_parallel_workers_per_gather = 2
max_parallel_maintenance_workers = 2
min_wal_size = 1GB
max_wal_size = 4GB
autovacuum_max_workers = 4
autovacuum_vacuum_cost_limit = 1000
```

`large`（32 GB 及以上）：

```ini
shared_buffers = 8GB
effective_cache_size = 24GB
work_mem = 32MB
maintenance_work_mem = 2GB
max_connections = 300
max_worker_processes = 16
max_parallel_workers = 8
max_parallel_workers_per_gather = 4
max_parallel_maintenance_workers = 4
min_wal_size = 2GB
max_wal_size = 16GB
autovacuum_max_workers = 6
autovacuum_vacuum_cost_limit = 2000
```

查看服务器实际使用的设置：在 `psql` 中执行 `SHOW shared_buffers;`、`SHOW max_connections;` 等。如果服务器上的这些参数之前调过，两个值中取较大的那个。

## 请求时间限制 {#statement-timeouts}

请求执行的每条数据库语句都有时间限制（PostgreSQL 的 `statement_timeout`），这样一条慢查询就不会把一个数据库连接（连同其他所有人的请求）占住好几分钟。限制的大小取决于请求做什么：

| 请求类别 | 哪些请求 | 变量 | 默认值 |
|---|---|---|---|
| 读取 | 使用 `GET` 或 `HEAD` 的页面和 API 调用、实时更新（WebSocket）、只读的 MCP 工具（`readOnlyHint`） | `DB_STATEMENT_TIMEOUT_READ_SECONDS` | `10` |
| 写入 | 其他所有方法（`POST`、`PATCH`、`PUT`、`DELETE`）、会修改数据的 MCP 工具 | `DB_STATEMENT_TIMEOUT_WRITE_SECONDS` | `30` |
| 报告 | AI 支出报告、审计日志、冲刺分析、报销申请导出、管理端的重新计算和导入、删除项目或批量删除工作项，以及 MCP 工具 `specivo_ai_usage_report`、`specivo_knowledge_report` 和 `specivo_ai_reimbursement_claims` | `DB_STATEMENT_TIMEOUT_REPORT_SECONDS` | `120` |
| 健康检查 | `/health/` | `DB_STATEMENT_TIMEOUT_HEALTH_SECONDS` | `3` |
| 匿名 | 没有账户的访客的读取 | `DB_STATEMENT_TIMEOUT_ANONYMOUS_SECONDS` | `2` |

取值单位为秒，可以带小数（`2.5`）。设为 `0` 时，Specivo 不为该类别设置限制（匿名读取不能这样设），于是适用数据库自身的 `statement_timeout`：默认没有，或者是你用 `ALTER ROLE` 或 `ALTER DATABASE` 设置的值。限制作用于每条语句，而不是整个请求：执行五十条快速查询的页面不受影响。语句等待被其他修改锁住的行所花的时间也计入其中。写入要么全部完成，要么全部不做：其中一条语句被中断时，整个请求回滚，什么都不会保存。搜索在它自己的限制（15 秒）和请求的限制中取较低者停止。

语句超过限制时，PostgreSQL 会终止它，Specivo 的响应如下：

- **在浏览器中**，显示一个说明请求耗时过长的页面，状态码为 `503`（原地加载的页面局部会在原本出现的位置显示同样的信息）；
- **通过 REST API**，状态码 `503`，错误码为 `statement_timeout`，并带有 `details.timeout_seconds` 和响应头 `X-Specivo-Error: statement_timeout`；
- **通过 MCP**，返回一个工具错误，说明查询耗时过长以及如何缩小范围（加筛选条件、只查一个项目、调小 `limit`、分页）。

消息中给出的限制是终止该语句的那一个（对匿名访客而言是匿名限制）。每次超时都会由 `api` 以警告记录，包含路由、请求类别和限制：`docker compose logs api | grep "Statement timeout"`。如果用户在普通页面上就遇到超时，通常是数据库内存不足或正忙于别的事情：先检查[设置档位](#postgresql-profiles)。要调高某个限制，在 `.env` 中设置对应的变量，然后运行 `docker compose up -d`。

后台任务、数据库迁移和命令行工具没有自己的语句限制；它们有的是[任务时间限制](#task-time-limits)。

## 后台任务时间限制 {#task-time-limits}

每个后台任务都有一个软时间限制和一个硬时间限制。超过软限制时，任务会被要求停止：耗时较长的[维护任务](#maintenance-jobs)会做完手头的批次，记下进度后停止，下次运行从那里继续；其他任务立即停止，然后重试，或按计划再次运行。超过硬限制时，worker 进程会被终止。硬限制等于软限制再加上它的十分之一（至少一分钟）。

软限制按任务类别设置，单位为秒：

| 变量 | 任务 | 默认值 |
|---|---|---|
| `CELERY_SOFT_TIME_LIMIT_INDEXING` | 已更改内容的搜索索引和向量嵌入、单个项目的链接和术语表匹配、概念提取 | `1800`（30 分钟） |
| `CELERY_SOFT_TIME_LIMIT_MAINTENANCE` | 向量嵌入回填、搜索索引和链接图重建、模型删除、智能体会话重建、AI 费用重新计算、每晚的链接建议和向量统计 | `21600`（6 小时） |
| `CELERY_SOFT_TIME_LIMIT_REPORTS` | AI 支出预算检查、AI 使用汇总、智能体会话刷新 | `600` |
| `CELERY_SOFT_TIME_LIMIT_EMAIL` | 通知邮件、外发 Webhook、仓库事件 | `300` |
| `CELERY_SOFT_TIME_LIMIT_RETENTION` | 审计日志和对话的分区，旧通知、维基回收站和过期录制文件的清理 | `3600` |
| `CELERY_SOFT_TIME_LIMIT_CLEANUP` | 过期令牌、孤立的附件和对话 | `1800` |
| `CELERY_SOFT_TIME_LIMIT_DEFAULT` | 重复任务、汇率、AI 模型价格，以及插件添加的任务 | `900` |

少数任务保留着自己更短的限制（录制文件元数据、媒体 worker 的报告、Valkey 内存检查、审计节流）。在大型实例上，达到限制的向量嵌入回填会重试一次并从中断处继续；之后再次启动它，它会从停下的地方接着做。在 `.env` 中设置这些变量（每个 Specivo 容器都会读取 `.env`，由 worker 应用这些设置），然后运行 `docker compose up -d`。

## 连接池 {#connection-pool}

`api` 维护一个数据库连接池，供它的页面、REST 调用和 MCP 工具调用共用：

| 变量 | 说明 |
|---|---|
| `DB_POOL_SIZE` | 保持打开的连接数。默认 `10`。 |
| `DB_MAX_OVERFLOW` | 负载高时额外打开、之后再关闭的连接数。默认 `20`。 |
| `DB_POOL_TIMEOUT_SECONDS` | 请求等待空闲连接的时长，超时则失败。默认 `30`。 |

Celery worker 不维护连接池：运行中的任务打开自己的连接，持有任务锁期间再多打开一个，所以每个 worker 进程按两个计算。把这些加起来，总和要低于服务器的 `max_connections`，并为管理和备份留出余量：

```text
api processes × (DB_POOL_SIZE + DB_MAX_OVERFLOW)
+ 2 × (celery-worker processes + celery-embeddings processes + 1 for celery-beat)
+ about 10 in reserve (superuser connections, psql, pg_dump)
< max_connections
```

在 4 核主机上运行内置栈时：1 × 30 + 2 × (4 + 1 + 1) + 10 = 52，远低于 `small` 档位的 100。`celery-worker` 每个 CPU 运行一个进程，`celery-embeddings` 运行 `EMBEDDING_WORKER_CONCURRENCY` 个进程。负载均衡器后面的多个 `api` 容器各有自己的连接池。更大的连接池并不能让繁忙的数据库变快：请求在等待连接时，先找慢语句（它们会被记录，见[请求时间限制](#statement-timeouts)）。

## 数据库检查 {#database-check}

运行数据库迁移之前，`api` 容器会检查它所连接的数据库，并把结果写入日志（`docker compose logs api`）：

```text
Checking the database at postgresql+asyncpg://specivo:***@db:5432/specivo...
PostgreSQL 19.0, pgvector 0.8.1 (role specivo)
Database check passed.
```

Specivo 无法使用该数据库时，检查会 **阻止启动**：容器退出，日志说明原因和修复方法，Docker 会不断重启容器，直到数据库修好。以下情况会触发：

- 服务器版本低于 PostgreSQL 18；
- Specivo 需要的扩展 `vector`（pgvector **0.8** 或更高版本）、`pg_trgm`、`btree_gist` 和 `ltree` 中有一个未安装，且数据库角色无法创建它：服务器不提供该扩展、提供的 pgvector 低于 0.8，或拒绝了该角色。检查会在一个随后回滚的事务中尝试创建每个缺失的扩展，所以得到的是服务器自己的答复。pgvector 不是受信任的扩展：在自有数据库上，除非已经安装，否则需要由超级用户（或云服务的管理角色）执行一次 `CREATE EXTENSION vector;` 来创建；
- pgvector 已安装但低于 0.8。在服务器上安装更新的 pgvector，然后以超级用户或扩展所有者身份执行 `ALTER EXTENSION vector UPDATE;`。

在高于 19 的主版本上，检查会 **发出警告并继续启动**：这些版本未经测试。

**管理 → 管理控制台** 的 **数据库** 卡片显示 PostgreSQL 和 pgvector 的版本，并附带同样的警告。卡片只显示已安装的 pgvector。

要在切换之前检查某个数据库（例如新的外部数据库），针对它的 URL 运行检查。Specivo 可以使用该数据库时退出码为 0（包括有警告的情况），不能使用时为 1，检查无法运行时为 2（URL 无效或无法连接）。为了不让密码出现在 shell 历史记录和进程列表中，先把 URL 读入变量：

```bash
read -rs NEW_DATABASE_URL     # paste postgresql://user:pass@db.example.com:5432/specivo
docker compose exec -e NEW_DATABASE_URL="$NEW_DATABASE_URL" api \
  sh -c 'python -m specivo.cli.db_check --database-url "$NEW_DATABASE_URL"'
```

不带 `--database-url` 时，检查的是 `DATABASE_URL`。

## 长时间运行的维护任务 {#maintenance-jobs}

有三个任务会遍历整张表，或其中属于某个项目的部分：

- **搜索索引重建**（**管理 → 设置** 或项目搜索设置中的 **立即重建索引**，`make reindex-fts`）；
- **链接图重建**（项目或实例设置中的 **重建链接图**，`make rebuild-links`，以及每小时对从未建立过索引的项目执行的回填）；
- **模型的向量嵌入回填**（`POST /api/v1/admin/embedding-models/{id}/backfill/`）。

第四个任务 `audit_issue_ids` 在升级到 0.19.0 后运行一次，会自动启动：它为较早的每条安全审计记录补上其涉及的工作项，从最近的月份开始，每批 1,000 行，重启后会继续，直到每一行都补齐。

每个任务都按 ID 顺序小批量处理，每批单独提交：搜索索引约 1,000 行，或 100 个有变化的链接来源，或 256 个待嵌入的文本块。没有哪个批次会让事务保持打开超过几秒钟，所以 vacuum 跟得上，在大型实例上运行任务时数据库也不会堆积预写日志。

**断点续做**。每个批次还会记录任务的进度。如果任务中途停止（出错、worker 或容器重启、在命令行按下 Ctrl-C），对同一范围再次启动同一个任务时，会从最后提交的批次之后继续，而不是从头开始。以下情况下，新的运行会从头开始：

- 上一次运行已经完成；
- 你明确要求：在启动任务的 REST 调用上加 `?restart=true`，或在命令上加 `--restart`（`make reindex-fts ARGS=--restart`、`make rebuild-links ARGS=--restart`）；
- 请求的参数不同：向量嵌入回填的 `reembed` 不同、链接重建的 `force` 不同，或者在搜索语言更改之后重建搜索索引。

同一任务在同一范围内同时只能有一次运行处于活动状态。再请求一次会得到 `409`，命令行会提示另一次运行占用着该范围。

**跳过未变化的链接来源**。链接图重建会记住每个工作项描述、评论和维基页面在上次构建链接时的样子，并跳过此后文本没有变化的那些。以下情况下，文本仍会重建：

- 它包含指向缺失对象的链接，或者提到了构建时还不存在的项目标识或 `[[Word:Page]]` 页面：目标现在可能已经存在；
- 它链接到的对象在其链接构建之后发生了变化（页面移入回收站、被重命名或移动，工作项被移动或重新编号），它通过重命名留下的重定向链接到某个页面，或者有人上传了一个与它所链接的文件同名的更新文件；
- 自构建以来创建了项目或更改了项目标识：某个标识现在可能指向另一个项目。因此，发生这类变化后的第一次重建会把每段文本都重建一次。

在某段文本上次构建之前 10 分钟内的变化，都按构建之后的变化计算，这样重建读取文本时仍在保存中的变化永远不会被漏掉。如果没有其他变化，第二次重建只做读取。如果仍想全部重建（例如链接看起来不对），加上 `?force=true` 或 `--force`（`make rebuild-links ARGS=--force`）。

**进度**。设置卡片显示当前计数；中途停止的任务会显示 *在约 M 个中处理了 N 个后停止；下次运行会从这里继续。* 管理员可以通过 REST API 读取同样的记录：

```bash
curl -H "Authorization: Bearer $TOKEN" https://specivo.example.com/api/v1/admin/maintenance-jobs/
```

每一项给出任务（`embedding_backfill`、`embedding_model_retire`、`fts_reindex`、`link_rebuild`）及其范围（`instance`、`project:<id>`、`model:<id>`），以及 `state`（`running`、`done` 或 `failed`，失败时附 `error`：只有错误类型，完整错误在 worker 日志中）、`processed` 与 `total`（对整个实例的运行，这是根据数据库统计信息得出的估计值，由 `total_is_estimate` 标明）、`percent`、`started_at`、`last_batch_at` 和 `attempts`（1 加上每次续做的次数）。仍显示 `running` 但 `last_batch_at` 已经很旧的任务，说明它的 worker 已经丢失；再次启动它即可续做。每个任务的状态端点都以 `job` 字段携带同样的记录：`.../search/reindex/status/`、`.../links/rebuild/status/`、`/api/v1/admin/embedding-models/{id}/backfill/status/`，以及正在删除的模型的 `/api/v1/admin/embedding-models/{id}/retire/status/`。模型的停用是一个后台任务，会以逐渐加长的间隔重试；它的任务丢失时，状态中会显示 `stale: true`，对该模型再发一次 `DELETE` 即可重新启动它（见[更换模型](semantic-search.md#changing-the-model)）。

不是管理员的项目管理者可以看到项目的搜索索引和链接重建进度（`state`、`processed`、`total`、`resumable`）以及来源数量，但看不到任务的 `cursor`、`params` 或 `task_id`，也看不到有多少链接来源被重建或跳过，以及各个来源的错误：这些取决于指向该管理者可能看不到的项目的链接。

失败的向量嵌入回填会在一分钟后重试一次。在此之前，它一直持有该模型的运行锁，所以中间不会启动该模型的其他回填；只有当任务仍是失败的那一个时，重试才会续做。如果某个回填所用的模型不产生任何向量（其文件已被删除），它会以 `EmbeddingUnavailableError` 停止，而不是在什么都没嵌入的情况下完成。

## 邮件（SMTP） {#email-smtp}

配置 SMTP 后，Specivo 可以为[通知](../notifications/index.md)（提及、指派、评论，以及用户自行开启的状态和字段变更）和密码重置发送邮件。不配置邮件也完全可以使用：通知只是留在应用内。

```bash
# .env
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_TLS=true
SMTP_USER=notifications@example.com
SMTP_PASSWORD=...
```

关于同一个工作项的所有邮件主题相同，都是 `[KEY-123] issue subject`，并引用同一个会话线程，所以邮件客户端会把它们归为一组对话；每封邮件的第一行说明发生了什么（“…… 将其指派给你”“…… 发表了评论”）。每封邮件都带有 `Message-ID`、`Date` 和 `Auto-Submitted: auto-generated`，因此不会收到外出自动回复。关于工作项的邮件还带有 `X-Specivo-Issue`、`X-Specivo-Project` 和 `X-Specivo-Event`（`assignment`、`updated`、`comment` 或 `mention`），以及按项目区分的 `List-Id`，便于设置过滤规则。

每个人收到的邮件使用他自己的语言，即 **偏好设置** 中的语言；该语言不可用时，使用实例的默认语言。邮件中的时间按收件人的时区显示。邮件末尾有指向工作项或评论的链接，由 [`APP_URL`](#public-address-app_url) 生成。`APP_URL` 为空时，链接会省略。如果它仍指向 `localhost`，链接也会指向那里，Specivo 会在启动时记录一条警告。

通知邮件跟随应用内的通知。提及、指派和回复会在几秒内发出。评论和其他事件要等待每个人各自的延迟时间（默认 10 分钟，在其[通知设置](../notifications/settings.md)中调整），然后按工作项合并成一封邮件发出；收件人已经读过的通知不再发送。延迟的邮件由一个每分钟运行一次的任务发送。内置的 `celery-beat` 和 `celery-worker` 容器无需任何改动就会运行它。如果你运行自己的 beat 调度器，或者 worker 不读取默认的 `celery` 队列，请确保任务 `specivo.tasks.notifications.sweep_notification_emails` 每分钟被调度一次并有 worker 消费；否则只有即时邮件会发出。

邮件只发给能打开该工作项的人，所以私有工作项的主题不会泄露给其他人。被 `@username` 提及的人会收到一封说明此事的邮件；如果他同时关注了该工作项或是其负责人，关于这条评论他只会收到这一封邮件。

`Message-ID` 以 `SMTP_FROM` 的域名结尾。要使用其他域名（例如发件地址位于共享邮件服务商的域名下），可以这样设置：

```bash
# .env
SMTP_MESSAGE_ID_DOMAIN=specivo.example.com
```

该值必须是普通主机名（字母、数字、连字符和点）；其他任何值都会让 Specivo 拒绝启动。如果没有设置它，而 `SMTP_FROM` 的域名又不是普通主机名，则使用 `APP_URL` 的主机名。

## 公开地址（APP_URL） {#public-address-app_url}

所有会离开实例的地址，Specivo 都用 `APP_URL` 生成：邮件中的链接、[仓库集成](../integrations/repositories.md)的 Webhook URL、[单点登录](single-sign-on/index.md)提供商的重定向 URI 和后端通道登出 URI，以及它的 [SCIM](single-sign-on/scim.md) 基础 URL。它从不采用浏览器访问时所用的地址，因为客户端可以伪造这个地址。把它设为人和其他系统访问 Specivo 时使用的协议、主机和端口（非默认端口时才写），不要带 `STEALTH_PREFIX`，然后重启：

```bash
# .env
APP_URL=https://specivo.example.com
```

默认值 `http://localhost:8030` 只在运行 Specivo 的机器上有效。只要 `APP_URL` 为空或指向本机（`localhost` 或 `*.localhost` 名称、`127.0.0.1` 或其他回环地址、`::1`、`0.0.0.0`）：

- 显示这些 URL 供复制的页面（项目的 **设置 → 仓库**，以及单点登录提供商的 **连接** 和 **预配（SCIM）** 部分）会显示一条警告，并附上当前值；
- `DEBUG=false` 时，Web 应用和后台 worker 启动时各记录一条警告。

如果 `APP_URL` 是真实地址，但你是通过另一个主机名打开页面的，上述页面也会提示：你复制的 URL 使用的是 `APP_URL` 的主机，它未必是能访问到本实例的那个主机。

## 路径前缀（STEALTH_PREFIX） {#path-prefix-stealth_prefix}

`STEALTH_PREFIX` 让整个实例在你选定的路径下提供服务，这样扫描器探测常见地址（`/login/`、`/api/v1/`、`/static/`）时什么也找不到：

```bash
# .env
STEALTH_PREFIX=/x7k2-tracker
```

它覆盖所有内容：网页及其样式表、脚本、字体和图片，API，[MCP](../ai-agents/connecting.md) 端点，仓库 Webhook，单点登录和 SCIM，健康检查，[实时更新的套接字](#live-updates-websockets)，可安装应用（其起始页和作用范围）以及 API 文档。按上面的设置，用户在 `https://specivo.example.com/x7k2-tracker/` 登录，智能体连接到 `https://specivo.example.com/x7k2-tracker/mcp/`。页面发出的每个链接、表单、重定向和请求都在前缀之下，渲染后的 Markdown 中的链接（工作项引用、`[[wiki links]]` 和附件）也是如此。你在 Markdown 中自己写了路径的链接（`[spec](/issue/ACME-12/)`）同样会加上前缀；从地址栏复制的链接已经带有前缀，则保持原样。

前缀之外的请求只会得到一个不带任何信息的 `404 Not Found`，既不提 Specivo，也不提前缀。只有 `robots.txt` 和站点地图留在根路径下，而带前缀的实例永远不会被索引（见[搜索引擎](#search-engines)）。

- **格式**。一个或多个路径段，由字母、数字、`.`、`_`、`~` 和 `-` 组成。开头的斜杠会自动补上，结尾的斜杠会去掉。它不能以 Specivo 自己使用的路径（`/api`、`/static`、`/projects`、`/login` 等）开头；使用这样的值时 Specivo 不会启动。`APP_URL` 中不要带前缀：Specivo 会自己加上。
- **反向代理**。原样传递路径。代理把 `https://specivo.example.com/x7k2-tracker/...` 作为 `/x7k2-tracker/...` 转发给 Specivo；不得去掉或改写前缀。内置 nginx 已经这样处理，并从 `.env` 读取同一个 `STEALTH_PREFIX`，用于它的缓存、健康检查、MCP 流式传输和 WebSocket 规则。在 `.env` 中书写时不要带结尾的斜杠。
- **修改前缀**。修改后需要重启。书签、已安装的应用、MCP 客户端设置、仓库 Webhook 以及在身份提供商（IdP）处登记的地址都保存着旧路径，必须逐一更新。保存在 Markdown 中的链接不受影响：Specivo 在渲染时才加上前缀。

## 搜索引擎 {#search-engines}

默认情况下，搜索引擎不会索引任何内容。每个响应都带有 `X-Robots-Tag: noindex, nofollow, noarchive`，`/robots.txt` 的内容是 `Disallow: /`，`/sitemap.xml` 返回 404。

索引需要主动开启，而且只涉及没有账户的访客本来就能阅读的页面。以下条件全部满足时，页面才可被索引：

1. **已开启搜索引擎索引**：勾选 **管理 → 设置 → 匿名访问** 中的 **允许搜索引擎索引公开页面** 复选框，或设置 `SEARCH_ENGINE_INDEXING=true`。复选框优先于环境变量。
2. **已开启匿名访问**（同一卡片中的开关）。
3. **项目是公开的、处于活跃状态，并已选择加入** 匿名访问（工作项、维基，或两者）。
4. **页面无需账户即可访问**：项目列表、项目页面、项目的工作项列表、工作项页面和维基页面。

无论怎么设置都保持 `noindex` 的内容：私有项目、未选择加入的项目、已归档的项目、私有的工作项和评论、已登录访客看到的任何内容、登录页和密码页、错误页和重定向、管理页面、JSON API 和 MCP。搜索结果页，以及任何带查询字符串（筛选、排序、分页）打开的公开页面，都以 `noindex, follow` 发送：爬虫可以沿着其中的链接继续抓取，但不索引这些页面。可索引的页面仍保留 `noarchive` 和 `Cache-Control: no-store`，并带有用 [`APP_URL`](#public-address-app_url) 生成的 `<link rel="canonical">`；工作项页面和维基页面还会根据正文生成一段简短的 `<meta name="description">`。

索引生效且至少有一个项目可读时：

- **`/robots.txt`** 允许 `/projects/`、可读项目的页面（`/projects/KEY/`）和工作项（`/issue/KEY-`），禁止其他一切，并给出站点地图的地址。
- **`/sitemap.xml`** 是一个站点地图索引。它指向 `/sitemaps/projects.xml`（项目列表、项目页面和工作项列表），以及按项目划分的工作项和维基页面站点地图，每个最多 5,000 个 URL（`/sitemaps/KEY/issues-N.xml`、`/sitemaps/KEY/wiki-N.xml`）。其中只列出没有账户的访客可以打开的工作项和维基页面，并附带最后修改时间。链接由 `APP_URL` 生成，所以要先把它设为公开地址。

改动在下一次请求时生效：关闭匿名访问或索引，或让某个项目退出，都会立即把它从 `robots.txt` 和站点地图中移除，并恢复 `noindex`。已经被索引的页面，搜索引擎会按自己的节奏删除。

设置了 `STEALTH_PREFIX` 的实例永远不会被索引：`robots.txt` 和站点地图在根路径下提供，会暴露前缀。

**让某个公开项目不被搜索引擎收录**。索引设置对整个实例生效。要排除某个项目，同时仍允许无账户阅读，可以在管理设置 `robots_txt`（或 `ROBOTS_TXT`）中写入你自己的 `robots.txt`，它会替换自动生成的那份，例如：

```text
User-agent: *
Allow: /projects/$
Allow: /projects/ACME/
Allow: /issue/ACME-
Disallow: /

Sitemap: https://specivo.example.com/sitemap.xml
```

站点地图仍会列出每个可读的项目；如果介意这一点，就去掉 `Sitemap:` 那一行。

**仓库动态**。公开项目的工作项页面可能显示仓库动态：提交信息、分支名和拉取请求标题。项目一旦可被索引，搜索引擎也可能收录这些文字。请在公开项目并开启索引之前想清楚。

## 搜索速率限制 {#search-rate-limits}

每次搜索都要在数据库中执行查询，混合搜索或语义搜索还要在服务器的 CPU 上运行[嵌入模型](#semantic-search-model)（在 `celery-embeddings` worker 中，见[搜索查询在哪里嵌入](#query-embedding)）。因此搜索按客户端地址限速，适用于搜索页面和 REST 搜索端点（`GET /api/v1/search/`），适用于所有搜索模式，对有账户和没有账户的人都生效。没有账户的人使用的搜索与其他人相同，默认为混合搜索，但只能搜到不登录就可以阅读的内容。

| 变量 | 用途 / 默认值 |
|---|---|
| `SEARCH_RATE_LIMIT_ANONYMOUS_PER_MINUTE` | 一个客户端地址在未登录时每分钟可执行的搜索次数。默认 `10`。 |
| `SEARCH_RATE_LIMIT_PER_MINUTE` | 一个客户端地址在已登录时每分钟可执行的搜索次数。默认 `60`。它更高，是因为同一地址后面的整个办公室共用这个额度。 |
| `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` | 查询的向量嵌入在 Valkey 中保留的秒数，这样重复的查询或翻到下一页结果时不必再次运行模型。默认 `300`；`0` 表示关闭缓存。 |

两个额度相互独立，搜索页面和 REST 端点共用它们：从一个换到另一个不会重新计数。IPv6 客户端按其 /64 计数，与其他按地址的限制一样。只打开搜索页面而不搜索，不计入次数。

超过限制时，搜索页面显示一个简短的页面，说明搜索已暂停以及访客何时可以重试，状态码为 `429`，并带有 `Retry-After` 响应头（单位为秒）。REST API 返回 `429` 和它通常的 JSON 错误，错误码为 `rate_limit_exceeded`，并带有同样的响应头。其他所有受速率限制的网页也以同样的方式响应，只是措辞更通用。

在反向代理之后，要设置 [`TRUSTED_PROXIES`](#client-addresses-behind-a-proxy)，否则所有访客共用代理的额度。Valkey 不可用时，搜索不受限制，其他所有速率限制也是如此；`RATE_LIMIT_ENABLED=false` 会关闭全部速率限制。

## AI 报告速率限制 {#ai-report-rate-limits}

AI 使用图表和支出报告需要汇总一个人或一个项目的全部 AI 使用记录并换算金额，所以每个人每分钟有一个额度。以下功能共用这个额度：“我的 AI 使用”（其中的图表）、项目和实例的 AI 支出报告页面、报告 API（`GET /api/v1/projects/{key}/ai-usage/report/` 和 `GET /api/v1/ai-usage/report/`，JSON 和 CSV）以及 MCP 报告工具。

| 变量 | 用途 / 默认值 |
|---|---|
| `AI_REPORT_RATE_LIMIT_PER_MINUTE` | 一个人每分钟可加载的图表和报告数。默认 `30`。 |
| `AI_REPORT_RATE_LIMIT_ADMIN_PER_MINUTE` | 管理员的同一限制，他们还要查看实例报告。默认 `120`。 |
| `AI_USAGE_CHART_CACHE_SECONDS` | “我的 AI 使用”图表数据针对同一个人和同一组筛选条件在 Valkey 中保留的秒数。新增、编辑或删除的记录会立即显示；期间改动的汇率、价格和套餐会在这段时间内显示出来。默认 `60`；`0` 表示关闭缓存。 |

超过限制时，页面显示速率限制页面，API 返回 `429` 和错误码 `rate_limit_exceeded`，两者都带有 `Retry-After`。无论请求什么，一张图表最多有 120 个点（按所显示记录的时间范围，分别为日、周、月、季度或年）；时间范围很长而按日或按周分组的支出报告，会改为按周或按月分组。

## 代理之后的客户端地址 {#client-addresses-behind-a-proxy}

Specivo 在以下场合使用客户端的 IP 地址：按地址的速率限制（登录、单点登录、匿名读取、[搜索](#search-rate-limits)）、每个会话上显示的地址、API 密钥的 IP 允许列表，以及安全审计日志。在反向代理之后，连接来自代理。每层代理都会把它收到请求时的来源地址追加到 `X-Forwarded-For` 请求头中，所以客户端的地址就在这个请求头里。有两项设置决定 Specivo 相信什么：

- **`TRUSTED_PROXIES`**：连接到 Specivo 的代理的地址。只有来自这些地址的连接才可以指明客户端。来自其他任何地方的连接，无论发送什么请求头，其来源地址就是客户端。默认 `[]`：不信任任何代理。
- **`TRUSTED_PROXY_HOPS`**：Specivo 前面串联了几层代理。客户端地址取 `X-Forwarded-For` 中从右往左数的第这么多个条目。它左边的内容都是客户端写的，会被忽略，所以没有人能靠发送这个请求头来自选地址。默认 `1`。

请列出代理的确切地址，而不是整个私有网段：受信任网段中的任何主机都可以冒充任意客户端。

**这两项设置都与安全相关**。如果 `TRUSTED_PROXY_HOPS` 大于实际的代理层数，或者受信任网段比你的代理更宽，客户端就可以把自己写的地址放进 `X-Forwarded-For`，而 Specivo 会相信它。这样它就能绕过按地址的速率限制和 API 密钥的 IP 允许列表，并把任意地址写进审计日志。按地址记录的审计行（例如从第二个地址播放录制文件）按每人每小时设有上限，所以自选地址无法刷爆审计日志；但其中地址的可靠程度，完全取决于这两项设置。

### 内置栈 {#the-bundled-stack}

`docker-compose.yml` 把 nginx 和 api 放在它们专用的网络 `proxy`（`10.213.47.0/29`）中，nginx 使用固定地址 `10.213.47.2`，并设置 `TRUSTED_PROXIES=["10.213.47.2/32"]`。Docker 自动分配的地址（例如 api 的地址）只从 `10.213.47.4/30` 中取，所以不会与 nginx 的地址冲突。这个网络上没有其他东西，api 不发布任何端口，nginx 会追加它看到的地址，所以无需改动即可工作。如果这个网段在你的主机上已被占用（`docker compose up` 以 “Pool overlaps” 失败），在 `.env` 中另选一个。三项要一起改，并让 nginx 的地址落在子网之内、地址范围之外：

```bash
# .env
SPECIVO_PROXY_SUBNET=10.99.0.0/29
SPECIVO_PROXY_IP_RANGE=10.99.0.4/30
SPECIVO_NGINX_IP=10.99.0.2
```

除非你自己设置，否则 `TRUSTED_PROXIES` 跟随 `SPECIVO_NGINX_IP`。这些都要写在 `.env` 中：compose 文件不读取其他文件。

### nginx 前面还有一层代理 {#another-proxy-in-front-of-nginx}

HTTPS 终结器或 CDN 把请求转发给内置 nginx 时，就有两层串联的代理。外层代理写入客户端地址，nginx 再追加外层代理的地址，所以要设置：

```bash
# .env
TRUSTED_PROXY_HOPS=2
```

- **主机上的 nginx**（例如持有证书并转发到 `127.0.0.1:9933` 的那个）：`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 会追加客户端地址。内置 nginx 随后追加 Docker 连接它时的来源地址，即 `proxy` 网络的网关（默认子网下为 `10.213.47.4`）。如果希望外层代理丢弃客户端发来的请求头，用 `$remote_addr` 代替 `$proxy_add_x_forwarded_for`。
- **Caddy**：`reverse_proxy` 把 `X-Forwarded-For` 设为客户端地址，并且不传递客户端发来的请求头，除非你配置了 Caddy 自己的 `trusted_proxies`。
- **Traefik**：追加客户端地址。入口点上的 `forwardedHeaders.insecure` 要保持关闭，以免客户端发来的请求头被当作 Traefik 写的传下去。
- **Cloudflare**：追加访客地址。这时 nginx 必须只接受来自 Cloudflare 的连接（用防火墙把发布的端口限制为 Cloudflare 的地址段），因为绕过 Cloudflare 的请求可以在多出来的那个条目里填任何内容。

有外层代理而 `TRUSTED_PROXY_HOPS=1` 时，每个客户端都显示为外层代理的地址。外层代理与 Specivo 在同一台主机上时，这个地址就是 `proxy` 网络的网关，默认子网下为 `10.213.47.4`。**如果审计日志、会话列表或“上次登录”的地址只显示这一个地址，说明你需要 `TRUSTED_PROXY_HOPS=2`**。这样是安全的，但所有人共用一个速率限制桶，API 密钥的 IP 允许列表无法区分客户端，审计日志也无法显示请求来自哪里。跳数设得比实际代理层数多时，客户端可以自选地址。请准确计数。

如果外层代理是唯一的入口，只把内置 nginx 发布在回环地址上。否则，直接连接已发布端口的客户端会绕过外层代理，并能在本应由外层代理写入的条目中填任意地址：

```bash
# .env
SPECIVO_PORT=127.0.0.1:9933
```

外层代理随后转发到 `127.0.0.1:9933`。用防火墙规则只允许外层代理访问该端口也可以。

要验证设置，从另一台设备登录，或用错误的 API 密钥发送一个请求，然后打开 **管理 → 审计日志**：最新一行必须显示那台设备的地址，而不是 `10.213.47.4`。

### 不使用内置 nginx {#without-the-bundled-nginx}

如果你自己的代理（nginx、Caddy、Traefik）直接连接 api，把 `TRUSTED_PROXIES` 设为该代理的地址，并保持 `TRUSTED_PROXY_HOPS=1`。对 nginx 来说，常用的 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 就是正确的：它会追加客户端地址。

```bash
TRUSTED_PROXIES=["192.0.2.10/32"]
```

## 日历订阅 {#calendar-feeds}

用户可以通过一个保密的订阅地址，在日历应用中订阅自己在 Specivo 中的日期（见[日历订阅](../getting-started/calendar-feeds.md)）。订阅默认开启。要对整个实例关闭，以管理员身份把实例设置 `calendar_feeds_enabled` 设为 `false`：

```bash
curl -X PATCH https://specivo.example.com/api/v1/admin/settings/ \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"calendar_feeds_enabled": "false"}'
```

它为 `false` 时，每个订阅地址都返回 404，任何人都不能创建订阅或为订阅更换地址；用户仍然可以列出和撤销自己的订阅。把它改回 `true`（或用 `null` 清除）即可重新开启订阅：已有的地址会恢复可用。

订阅的密钥是其 URL 路径的一部分（`/calendar/feeds/<token>.ics`，位于 `STEALTH_PREFIX` 之后）。内置 nginx 和 Specivo 自己的日志会把它截断到前 8 个字符。你放在 Specivo 前面的代理则会记录完整路径，除非你另行配置。对 nginx 来说，在访问日志中截断令牌，并把该路径的错误日志限制为严重错误：

```nginx
# In the http block: the feed token cut to its first 8 characters
map $request_uri $specivo_log_uri {
    "~^(?<feed>[^?]*/calendar/feeds/[A-Za-z0-9_-]{0,8})" "${feed}...";
    default $request_uri;
}
log_format specivo '$remote_addr - [$time_local] "$request_method $specivo_log_uri" $status';

# In the server block
access_log /var/log/nginx/specivo.log specivo;
location /calendar/feeds/ {
    error_log /var/log/nginx/error.log crit;
    proxy_pass http://localhost:9933;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

在 Caddy（2.8 或更高版本）中，在站点块里用 `log_skip /calendar/feeds/*` 把这些请求排除在访问日志之外。

## MCP 会话 {#mcp-sessions}

通过 MCP（Streamable HTTP，位于 `/mcp/`）连接的 AI 智能体（AI agent）持有一个会话，并在每个请求的 `Mcp-Session-Id` 请求头中指明它。Specivo 把每个会话保存在 Valkey 中，所以智能体所在的电脑休眠、网络连接中断或 Specivo 重启都不会影响会话：智能体带着会话 ID 回来时，会话照常可用。

| 变量 | 用途 |
|---|---|
| `MCP_SESSION_TTL_SECONDS` | 会话在多久不使用后过期。每个请求都会重新开始计时，所以使用中的会话永远不会过期。默认 `604800`（7 天）。过期后，智能体的下一个请求会得到 HTTP 404，MCP 客户端随即自行开启新会话。 |
| `MCP_SESSION_IDLE_TIMEOUT_SECONDS` | 未使用的会话在内存中保留多久。它只是释放内存：下一个请求会从 Valkey 重建会话。默认 `3600`（1 小时）。 |

只有缓存服务器把数据保存到磁盘时，会话才能在它重启后继续存在。内置 Valkey 会这样做（仅追加文件）；外部 Redis 服务器没有这样做时，Specivo 会在启动时记录一条警告。没有持久化的话，缓存服务器重启时处于连接状态的智能体会开启新会话。

旧版的 SSE 传输（`/mcp/sse/`）不保存会话：事件流中断后，智能体会重新连接并继续工作，但它在流中断期间发送的请求会失败一次。智能体支持 Streamable HTTP 时，请为它配置这种方式（`"type": "http"`，URL 以 `/mcp/` 结尾）。

### Specivo 前面的代理 {#proxies-in-front-of-specivo}

MCP 响应是流式的。内置 nginx 已经为此配置好。如果 Specivo 前面还有其他代理（Caddy、Traefik、负载均衡器、Cloudflare），请确保它对 `/mcp/`：

- **不缓冲响应**。nginx 的写法：`proxy_buffering off;`。Specivo 还会发送 `X-Accel-Buffering: no`，基于 nginx 的代理会遵从它。
- **允许长时间的响应**。智能体连接期间会一直保持一个流，Specivo 每 15 秒在流上发送一次保活消息。读取超时至少一分钟就够了；内置 nginx 使用 `proxy_read_timeout 24h;`。
- **以 HTTP/1.1 或更高版本连接 Specivo**，并启用 keep-alive。nginx 的写法：`proxy_http_version 1.1;` 和 `proxy_set_header Connection "";`。
- **接受最大 4 MB 的请求体**。对于更大的 MCP 请求，Specivo 在读取之前就以 HTTP 413 拒绝；在 API 密钥检查通过之前不读取任何请求体；请求体超过 60 秒仍未传完时返回 408（最大的工具调用，即 1 MB 的转录稿导入，也绰绰有余）。内置 nginx 在 `/mcp/` 上设置了 `client_max_body_size 4m;`，并且和大多数代理一样，先接收完整个请求体再转发请求，所以密钥检查在代理拿到请求体之后才执行；前面的代理可以更早地拒绝更大的请求体，但不应拒绝更小的。

代理切断流并不会结束会话：智能体会重新连接并继续工作。

## 会议录制 {#meeting-recordings}

一场会议可以保存一个音频或视频录制文件（MP3、M4A/MP4、Ogg、WAV 或 WebM），大小上限为 `MEETING_MEDIA_MAX_SIZE_MB`（默认 500 MB）。其他附件仍限制为 50 MB。

- **内置 nginx** 只对上传路由 `/api/v1/projects/<key>/meetings/<n>/media/`（如果设置了 `STEALTH_PREFIX`，则在它之后）把 50 MB 的请求体上限提高到固定的 2 GB。它把请求体边接收边传给 Specivo，不缓冲到磁盘。Specivo 在读取请求体之前先检查调用者，并自行执行 `MEETING_MEDIA_MAX_SIZE_MB`（最大 `2000`），所以你只需要在 `.env` 中修改这个限制。
- **Specivo 前面你自己的代理**（主机上的 nginx、Caddy、Traefik、负载均衡器或 CDN）必须在该路由上接受大小为 `MEETING_MEDIA_MAX_SIZE_MB` 加 1 MB 的请求体。nginx 的写法：在对应的 `location`（或整个 server）中写 `client_max_body_size 501m;`。Caddy 和 Traefik 默认没有请求体上限。许多 CDN 把上传限制在 100 MB；在 CDN 之后请把 `MEETING_MEDIA_MAX_SIZE_MB` 设得更低。超过代理上限的上传会被代理以它自己的 `413` 页面拒绝。
- **播放和下载** 有各自的路由：`/api/v1/projects/<key>/meetings/<n>/media/stream/` 通过 HTTP 范围请求播放录制文件，所以可以跳到任意位置；`.../media/download/` 用于下载。两者对所有可以打开该会议的人开放，并记入[审计日志](audit-log.md#meeting-recordings)。通用的附件路由（`/api/v1/attachments/<id>/...`）从不提供录制文件。内置 nginx 原样传递 `Range`，不缓冲也不缓存，并在这两个路由上限制每个客户端地址最多 20 个打开的连接（超过则返回 `429`）。代理默认会传递 `Range` 请求头；不要去掉它，也不要缓存这些响应。nginx 按连接到它的地址统计连接数：在你自己的代理之后，或由 Docker 的用户态代理发布 nginx 端口时，所有客户端共用一个地址，所以如果有很多人同时播放录制文件，请调高 `nginx/default.conf` 中的 `limit_conn`。
- **保留期限**：项目管理者可以设置 `meeting_media_retention_days`（项目设置，`PATCH /api/v1/projects/<key>/`）。worker 每天一次删除该项目中召开时间（取结束时间，没有则取开始时间）早于这个天数的会议的录制文件。转录稿会保留。`0`（默认值）表示保留录制文件。向一场已经超过期限的会议上传的录制文件，会在下一次运行时删除。
- **客户端**：通过浏览器会话上传录制文件时要发送 `X-CSRF-Token` 请求头，Specivo 自己的页面就是这样做的；表单字段 `csrf_token` 只会从大小不超过附件上限的表单中读取。使用 API 密钥时两者都不需要。

### 录制文件元数据（ffprobe） {#recording-metadata}

每次上传之后，Specivo 会在后台用 `ffprobe`（FFmpeg 的一部分）读取录制文件的真实时长、容器格式和编解码器。随后会议会显示录制文件有多长、当前的浏览器能否播放，以及转录稿是否超出了它的结尾。探测运行之前，元数据处于 **等待中** 状态。

- **内置**：镜像安装了 Debian 的 `ffmpeg` 软件包，其中包含 `ffprobe`；镜像构建时的 `apt-get upgrade` 让它保持最新的补丁。它让镜像增大约 585 MB（磁盘占用）。
- **隔离**：ffprobe 解析的是用户上传的文件，所以它只在 `celery-media` 容器中运行：
    - 没有 `.env`，没有数据库 URL，也没有 `SECRET_KEY`；
    - 它唯一的网络是 `media`，只能访问 Valkey，别的都访问不到（没有数据库，没有互联网）；
    - 在 Valkey 中它以自己的用户 `specivo-media`（密码为 `MEDIA_VALKEY_PASSWORD`）登录，该用户只能使用 `media` 队列和 `media:*` 键。它读不到会话、令牌或缓存，不能改变消息的去向，也不能给其他 worker 排入任务：它把每个结果放在 `media:result:<task>` 下，主 worker 最多读取其中的 64 KiB，并在存储任何内容之前先检查它。结果一小时后过期。剩余的风险：被攻破的媒体 worker 仍然可以通过它自己的键占满 Valkey 的内存，直到这些键过期；Valkey 内存警告（`/health/` 中的 `redis_memory`，`VALKEY_MEMORY_WARN_MB`）会反映出这一点；
    - 它只能看到录制文件（`attachments/meeting-media`），而且是只读的，看不到数据目录中的其他文件；
    - 只读的根文件系统，没有任何 Linux capabilities，uid 10001，并有 CPU、内存和进程数限制（`MEDIA_WORKER_CPUS`、`MEDIA_WORKER_MEMORY`）；
    - worker 进程不可转储（not dumpable），所以 ffprobe 虽然以同一用户运行，却无法通过 `/proc` 读取它的环境变量（Valkey 密码）或内存。在无法这样设置的环境中，worker 不会启动，也不会运行任何工具；
    - worker 进程自身一次只执行一个任务（`--pool=solo`），它是容器的 PID 1：被劫持的 ffprobe 既杀不掉它也停不了它，而 ffprobe 留下的任何东西，即使在它的进程组之外，也会在运行结束后被杀掉。

    每次 ffprobe 运行还有自己的限制：`FFPROBE_TIMEOUT_SECONDS` 的实际运行时间（超时后其进程组被杀掉）、CPU 秒数、`MEDIA_TOOL_MEMORY_MB` 的内存、1 MiB 的输出、只能访问本地文件、只启用允许的媒体类型对应的解复用器（不支持会打开其他文件的播放列表或 concat 列表），以及干净的环境变量。离开 worker 的只有固定的失败代码，绝没有 ffprobe 自己的消息；它返回的元数据中也没有自由文本：流类型、容器、编解码器和 profile 名称都来自固定列表，版本号必须匹配一个简短的模式，其余都是有界的数字。主 worker 拒绝任何其他形式的结果。

    **剩余风险**：worker 能以只读方式看到每一个录制文件，而不只是它正在探测的那个。通过解码器漏洞被劫持的 worker 可以读取其他会议的录制文件，而它唯一的出口是它所探测的录制文件的元数据，该会议的读者能看到这些元数据。由于没有自由文本，每次探测只能在数字（时长、码率、大小、时间）中带出约 1 千比特（约 170 字节），每次上传探测一次。只把正在探测的那个文件交给 worker，是一项计划中的改进。
- **`MEDIA_VALKEY_PASSWORD`**：由 `make configure` 生成。内置 Valkey 每次启动时都用它创建 `specivo-media` 用户；`.env` 中没有它时，Compose 会以 “MEDIA_VALKEY_PASSWORD is not set” 停止。
- **自有 Valkey**：`REDIS_URL` 指向栈外的服务器时，按 `docker-compose.yml` 中的规则（`user specivo-media` 那一行）在该服务器上创建这个用户，设置 `MEDIA_REDIS_URL=redis://specivo-media:<password>@<host>:6379/0`，并在 `docker-compose.override.yml` 中把 `celery-media` 接入一个能访问该服务器的网络。
- **不使用 Docker**：从发行版安装 FFmpeg（`apt install ffmpeg`、`dnf install ffmpeg`、`brew install ffmpeg`），或设置 `FFPROBE_PATH`。最好的方式是为媒体队列单独运行一个 worker：以无特权用户运行，该用户访问不到你的数据库和互联网；环境变量中只有 `REDIS_URL`（指向类似 `specivo-media` 的 Valkey 用户）、`SPECIVO_MEDIA_WORKER=1` 和上面这些变量；对录制文件目录（`MEDIA_INPUT_DIR`，默认 `data/attachments/meeting-media`）有读取权限；并用 `celery -A specivo.tasks worker --queues=media --pool=solo --without-gossip --without-mingle --without-heartbeat` 启动。小规模安装也可以改在主 worker 中运行探测：设置 `MEDIA_QUEUE=celery` 和 `MEDIA_ALLOW_UNISOLATED=true`。这时不需要 ACL 用户，但 ffprobe 会与你的数据库凭据和密钥在同一环境中运行；没有 `MEDIA_ALLOW_UNISOLATED` 时，该 worker 会拒绝执行，元数据显示为 **不可用**。
- **没有 ffprobe**（未安装，或 `FFPROBE_PATH` 指向不存在的路径）：录制文件照常上传和播放；其元数据为 **不可用**，不会删除任何内容。
- **检查**：管理控制台有一张 **媒体元数据** 卡片，显示媒体 worker 报告的 ffprobe 版本（它在启动时和每小时报告一次；报告三小时后过期）；没有找到 ffprobe 或没有 worker 报告时，则显示一条说明。`docker compose logs celery-media` 会显示同一行内容（“Media tools: ffprobe ...”）。只有在已有媒体 worker 报告的情况下，探测才会入队，所以它们不会堆积在一个无人读取的队列中：在此之前，录制文件保持等待中状态。
- **重试**：一个每小时运行的任务会把丢失的探测（消息代理或 worker 曾经宕机）以及因可能恢复的原因而失败的探测（文件缺失、超时、没有 ffprobe）在六小时后重新入队，最多尝试五次；之后录制文件显示 `failed` 和 `gave_up`。升级之前保存的录制文件也由这个任务探测。

### 无法读取的上传会被删除 {#rejected-recordings}

如果 ffprobe 读取了上传的文件，并判定它不是带声音的录制文件，Specivo 会立即删除该文件。会议显示 `media_rejected` 和原因，转录稿保留：

- `unreadable`：ffprobe 报告数据无效：文件已损坏、被截断，或根本不是媒体文件（比如一个命名为 `.mp3` 且通过了类型检查的文本文件）；
- `no_media_streams`：容器中既没有音频也没有视频；
- `no_audio_stream`：没有声音的视频。保存会议是为了留下说过的话，生成转录稿也需要音频，所以无声视频不会保留。

这次删除会以 `meeting_media_rejected` 记入审计日志，包含会议、文件 ID、原因，以及 Specivo 自己对文件开头若干字节的检查结果（`main_side`：这些字节看起来同样不像可接受的媒体类型时为 `agree`，否则为 `disagree`）。这项检查只作记录，不会推翻判定结果。文件名从不写入日志。重新上传文件（必要时先转换格式）即可替换它。

除此之外没有任何情况会删除上传的文件：没有 ffprobe 或媒体 worker、超时、ffprobe 因限制被杀掉或崩溃、无法打开文件（权限问题），或以任何其他方式失败而没有判定数据无效时，文件都会保留并可以播放。可能恢复的失败会重试；崩溃不会重试，这样专门构造出来让解析器崩溃的文件就不会被一遍又一遍地解析。让 ffprobe 崩溃的文件会保留，但永远不会播放，对任何人都是如此，包括管理员：它只能下载（类型为 `application/octet-stream`），会议会说明原因。

**已接受的风险**：判定结果来自媒体 worker，而它解析的是不受信任的文件。通过解码器漏洞被劫持的媒体 worker，可以把交给它的录制文件（新上传的文件和失败探测的重试）判定为无法读取，从而使它们被删除。**数量异常** 会让这种情况暴露出来：整个实例一小时内被拒绝的文件超过 10 个时，会记录一条警告，管理控制台的 **媒体元数据** 卡片会显示 “Unusual number of rejected recordings”。请保留数据目录的备份。

### 按原样播放上传的文件 {#playing-uploads}

Specivo 按上传时的原样播放录制文件。提供下载时，使用上传时嗅探出的内容类型（只有允许的媒体类型可以播放，其他一律按下载处理），并带有 `nosniff`、沙箱化的 Content-Security-Policy 和 `Cross-Origin-Resource-Policy: same-origin`。这意味着：

- 精心构造的文件可以攻击播放者电脑上浏览器媒体解码器的漏洞。
- 录制文件可能带有个人元数据，例如位置、设备或所有者姓名，每个读者都可以下载到。
- Specivo 的文件响应头能阻止文件在本站点上作为网页运行，但保护不了解码器。

如果你无法为某个项目的读者作担保，就只让你信任的人向该项目上传录制文件，或者在上传之前先转换录制文件。“管理 → 设置”中的 **会议录制** 部分也有同样的提示。

## 实时更新（WebSocket） {#live-updates-websockets}

已登录的页面会与 Specivo 保持一个 WebSocket 连接，所以通知铃铛、看板和工作项页面会在你浏览时自动更新。套接字位于 `/ws/`，如果设置了 `STEALTH_PREFIX` 则在它之后（`https://specivo.example.com/x7k2-tracker/ws/`）。连接之前，页面先用一个普通请求向 `/api/v1/realtime/ticket/` 申请一张短期票据，所以除了正常的登录之外不涉及其他认证。匿名访客不会打开套接字。

内置 nginx 已经为此配置好。不需要额外的容器或服务。

### 你自己的反向代理 {#your-own-reverse-proxy}

如果 Specivo 前面有 Caddy、Traefik、负载均衡器、CDN 或你自己的 nginx（在内置 nginx 之前，或取代它），请确保它对 `/ws/`：

- **允许连接升级为 WebSocket**。nginx 需要 `proxy_http_version 1.1;`，并传递 `Upgrade` 和 `Connection` 请求头（见下面的示例）。Caddy 的 `reverse_proxy` 和 Traefik 无需额外设置就会传递升级请求。使用负载均衡器或 CDN 时，确认已开启 WebSocket。
- **让空闲连接保持的时间远超过 25 秒**。Specivo 每 25 秒在每个套接字上发送一条消息，浏览器会断开静默 60 秒的连接。空闲超时或读取超时设为 60 秒或更长即可；内置 nginx 使用 120 秒。大多数代理的默认值都在 60 秒以上。
- **原样传递浏览器发送的 `Host` 请求头，或者保证 `APP_URL` 正确**。只有打开套接字的页面来自本实例时，Specivo 才接受它：浏览器的 `Origin` 必须是 [`APP_URL`](#public-address-app_url) 中的地址，或者与 Specivo 收到的 `Host` 请求头指向相同的主机和端口。代理改写了 `Host`（例如改成 `localhost:9933`），而 `APP_URL` 又停留在默认值时，每个套接字都会以 `403` 失败。把 `APP_URL` 设为用户实际使用的地址是最简单的解决办法。
- **指明客户端**。每个地址的未认证套接字数量限制使用的是客户端地址，所以要像其他速率限制一样设置 [`TRUSTED_PROXIES` 和 `TRUSTED_PROXY_HOPS`](#client-addresses-behind-a-proxy)。否则代理后面的所有人共用一个限额。
- **不缓冲**。nginx 的写法：`proxy_buffering off;`。

对于放在内置栈前面的 nginx，可以使用这样一个配置块（如果使用了前缀，把它加到路径中）：

```nginx
location /ws/ {
    proxy_pass http://127.0.0.1:9933;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_buffering off;
    proxy_read_timeout 120s;
}
```

要从命令行检查代理，以你自己的地址作为 origin 发起一次升级请求。`101 Switching Protocols` 表示套接字可以通过。`403` 表示 Specivo 拒绝了它：origin 检查未通过（见上文的 `APP_URL`），或路径在 `STEALTH_PREFIX` 之外。`400`、`404`、`502` 或一个普通页面，表示代理没有传递升级请求：

```bash
curl -si --http1.1 -o /dev/null -w '%{http_code}\n' --max-time 3 \
  -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
  -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -H 'Origin: https://specivo.example.com' \
  https://specivo.example.com/ws/
```

在浏览器中，开发者工具的 **Network → WS** 下可以看到这个套接字。

### WebSocket 被拦截时 {#when-websockets-are-blocked}

没有 WebSocket，Specivo 仍然完全可用。连续五次尝试失败后，页面会暂停尝试一段时间：这时通知铃铛每分钟检查一次新通知，看板和工作项页面的行为与没有实时更新时一样（刷新页面才能看到别人的改动）。带实时内容的页面在套接字断开期间会显示“实时更新已暂停。正在重新连接……”。页面每分钟重试一次，连上后立即切换回来。

要完全关闭实时更新，例如在排查代理问题期间：

```bash
# .env
REALTIME_ENABLED=false
```

这时页面不申请票据，也不打开套接字，铃铛每分钟检查一次。

### 多个 API 进程 {#several-api-processes}

实时事件通过 Valkey 发送到每个 API 进程，所以用 `--workers` 运行 uvicorn，或在负载均衡器后面运行多个 `api` 容器，都不需要额外配置，也不需要粘性会话：票据保存在 Valkey 中，所以申请票据的请求和套接字可以落到不同的进程上。

如果你不使用镜像而是自己启动 uvicorn，请像镜像那样传入 `--ws-max-size 65536`，这样超过 64 KB 的帧在读入内存之前就会被拒绝。

### 限制 {#limits}

以下各项都是可选的；默认值适合大多数安装。

| 变量 | 用途 / 默认值 |
|---|---|
| `REALTIME_ENABLED` | 通过 WebSocket 的实时更新。默认 `true`。设为 `false` 时，票据端点返回 `404`，不接受任何套接字，页面改为轮询。 |
| `REALTIME_MAX_CONNECTIONS` | 一个 API 进程接受的套接字数。默认 `1000`。超出的会被关闭，浏览器稍后重试。 |
| `REALTIME_MAX_CONNECTIONS_PER_USER` | 每个人的套接字数（每个打开的标签页一个）。默认 `10`；再打开一个会关闭此人最早的那个，对应的标签页退回到轮询。 |
| `REALTIME_MAX_UNAUTHENTICATED_PER_IP` | 一个客户端地址可持有的、尚未用票据完成登录的套接字数。默认 `20`。 |
| `REALTIME_MAX_SUBSCRIPTIONS` | 一个套接字可同时订阅的项目和工作项数。默认 `50`。 |
| `REALTIME_MAX_MESSAGE_BYTES` | 浏览器可发送的最大消息。默认 `4096`。 |
| `REALTIME_INBOUND_MESSAGES` / `REALTIME_INBOUND_WINDOW_SECONDS` | 浏览器在每个时间窗口内可发送的消息数。默认每 `10` 秒 `20` 条。 |
| `REALTIME_SEND_QUEUE_SIZE` | 为一个响应慢的浏览器排队等待的消息数，超过后其套接字被关闭（它会重新连接并补上进度）。默认 `100`。 |
| `REALTIME_TICKET_RATE_LIMIT_PER_MINUTE` | 每个人每分钟可申请的票据数。默认 `30`。 |
| `REALTIME_HEARTBEAT_SECONDS` | 保持套接字存活的消息之间的间隔秒数。默认 `25`。要让它远低于代理的空闲超时，并且低于 60。 |
| `REALTIME_GRANT_TTL_SECONDS` | 套接字重新检查其用户是否仍可查看所订阅内容的最高频率（间隔秒数）。默认 `300`。成员和角色的变更无论如何都会立即生效。 |
| `REALTIME_GRANT_REFRESH_CONCURRENCY` | 一个进程同时运行的此类重新检查的数量。默认 `8`。 |

## 仓库集成与 Webhook {#repository-integrations-and-webhooks}

[仓库集成](../integrations/repositories.md)在 `APP_URL` 后接 `/hooks/...` 的地址上（如果设置了 `STEALTH_PREFIX`，则在它之后）接收来自 GitHub、GitLab、Gitea 和 Forgejo 的 Webhook，所以 `APP_URL` 必须是代码托管平台能够访问到的地址。仓库集成和[外发 Webhook](../integrations/webhooks.md) 都在后台容器中处理（`celery-worker`，并由 `celery-beat` 补上遗漏的部分）：这些容器停止期间，传入的投递以 *已接收* 状态等待，外发的以 *等待中* 状态等待，容器恢复运行后两者都会得到处理。

| 变量 | 用途 / 默认值 |
|---|---|
| `GIT_HOOK_MAX_BODY_BYTES` | 仓库集成接受的最大 Webhook 请求体；更大的返回 413。默认 `5242880`（5 MB），最小 `1024`。 |
| `GIT_HOOK_RATE_LIMIT_PER_MINUTE` | 一个仓库集成每分钟可接收的 Webhook 请求数，超过后 Specivo 返回 429。默认 `120`。 |
| `GIT_HOOK_UNKNOWN_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可向不匹配任何集成的 hook URL 发送的请求数，或签名错误的请求数。默认 `30`。 |
| `HERMES_EVENT_MAX_BODY_BYTES` | [Hermes 接收器](../ai-agents/hermes-events.md)接受的最大事件请求体；更大的返回 413。默认 `1048576`（1 MB），最小 `1024`。 |
| `HERMES_EVENT_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可发送的 Hermes 事件数，超过后 Specivo 返回 429。默认 `600`。 |
| `AI_USAGE_INGEST_RATE_LIMIT_PER_MINUTE` | 一个账户每分钟可向 [AI 使用上报 API](../ai-agents/reporting-ai-usage.md) 发送的批次数，超过后 Specivo 返回 429。默认 `60`。 |
| `WEBHOOK_TIMEOUT` | 外发 Webhook 的请求中每个步骤（连接、发送、读取响应）可用的秒数。默认 `30`；一次完整的尝试总会在 60 秒后被中断。 |

外发 Webhook 的投递日志会把成功和失败的投递保留 30 天。每小时运行的清理任务每次删除 1,000 条更早的记录，直到删完或运行满一分钟为止，这足以应对每小时数十万次投递；更多的积压会在后续几次运行中逐步消化。等待中的投递永远不会被删除。

## 单点登录：恢复访问 {#single-sign-on-getting-back-in}

身份提供商在 **管理 → 单点登录** 中配置，登录页面的设置在 **管理 → 设置 → 认证** 中。这些设置可以隐藏密码表单、让登录页面直接跳转到某个提供商，以及只允许管理员使用密码登录。它们都不会把管理员锁在外面：

- 密码表单隐藏时，登录页面仍然显示一个小的 **使用本地账户登录** 链接。它打开 `/login/?local=1`，这个地址始终显示表单，从不重定向。
- 如果身份提供商宕机，登录页面上的错误信息会链接到同一个表单。
- 如果单点登录（SSO）设置本身有误（提供商配置损坏，或所有管理员都被拒绝），打开下面的环境变量开关。在你再次关闭它之前，它会覆盖上述三项设置：

  ```bash
  # .env
  SSO_FORCE_LOCAL_LOGIN=true
  ```

  ```bash
  docker compose up -d   # recreates the containers with the new value
  ```

  它开启期间，Specivo 会在启动时记录一条警告。修好设置后，删除这一行并再次重建容器。
- 如果没有管理员知道密码，在主机上用 `make reset-password login=... password=...` 设置一个，或者用 `make create-admin login=... email=... password=...` 创建一个新的管理员。

| 变量 | 用途 / 默认值 |
|---|---|
| `SSO_FORCE_LOCAL_LOGIN` | 应急开关：始终显示密码表单，登录页面从不重定向到提供商，并允许每个用户用密码登录。默认 `false`。 |
| `SSO_IDP_RECHECK_MINUTES` | 续期 SSO 会话时，向身份提供商确认此人是否仍可登录的最高频率（按会话计，间隔分钟数）。默认：访问令牌的有效期 `ACCESS_TOKEN_EXPIRE_MINUTES`（15）。`0` 表示每次续期都确认。见[会话检查](single-sign-on/index.md#the-session-check)。 |

其他 SSO 变量见[单点登录](single-sign-on/index.md#settings-in-the-environment)。

## 导入的密码 {#imported-passwords}

只有从其他系统导入账户并让它们沿用原密码时，这些设置才有意义。导入包可以带上旧的密码哈希（见[从其他系统导入](importing.md)）。另请参阅[编写密码哈希插件](password-hasher-plugins.md)。

| 变量 | 用途 / 默认值 |
|---|---|
| `LEGACY_PASSWORD_ALGORITHMS` | 允许用于登录的导入密码格式，例如 `["redmine_sha1"]`。默认 `[]`：都不允许。 |
| `LEGACY_PASSWORD_HASHES_EXPIRE_AT` | 过了这个时刻，所有导入的密码都不再有效，相关用户需要走密码找回流程，例如 `2027-03-31T00:00:00Z`。默认不设置。 |
| `PASSWORD_HASHERS` | 额外的哈希器类，以点分路径给出，例如 `["acme_hashers.AcmeTrackerMd5"]`。 |
| `INSTALLED_PLUGINS` | 插件，以点分路径给出；插件可以提供密码哈希器。 |

## 汇率数据源 {#exchange-rate-feed}

| 变量 | 含义 |
|---|---|
| `EXCHANGE_RATE_FEED_ALLOW_PRIVATE_NETWORKS` | 允许可选的每日汇率抓取访问回环地址和私有地址，用于内部网络中自托管的 Frankfurter。默认 `false`：只允许公共地址。链路本地地址和云元数据地址无论如何都会被拒绝。见[汇率](exchange-rates.md#fetch-the-ecb-rates-automatically-optional)。 |
| `EXCHANGE_RATE_FEED_ALLOW_UNRESOLVED_VIA_PROXY` | 在代理之后，允许抓取使用在本服务器上无法解析的数据源主机（主机名只能通过代理解析）。这时它的地址无法在本机检查，所以 **你的代理必须执行出站规则**，拦截发往私有地址段和链路本地地址段的请求。默认 `false`：这样的主机会被拒绝。 |

抓取本身由管理员在 **管理 → 汇率** 中开启；它遵从 `HTTPS_PROXY` 和 `NO_PROXY`。

## 语义搜索模型 {#semantic-search-model}

混合搜索和语义搜索按语义匹配，这需要一个嵌入模型。Specivo 在你自己的 CPU 上运行 `multilingual-e5-small`（约 487 MB，384 维向量，支持约 100 种语言）。它不包含在 Docker 镜像中，也不会自动下载。你需要在栈运行时下载一次：

```bash
docker compose exec api python -m specivo.cli.download_model   # or: make download-model
```

模型保存到 `SPECIVO_DATA_DIR/models`，并按已发布的校验和逐个校验文件。见[语义搜索与向量嵌入](semantic-search.md#turn-it-on)。

没有专门用来开启它的设置：模型文件在 `SPECIVO_DATA_DIR/models` 中，它就是开启的。没有这些文件时，关键词搜索和其他一切功能正常工作，混合搜索的行为与关键词搜索相同。只支持这个内置的本地模型：没有托管的嵌入服务提供商，没有自带密钥（BYOK）选项，也无法切换到其他模型（见[更换模型](semantic-search.md#changing-the-model)）。

向量嵌入以半精度向量存储，每个模型有自己的分区和自己的向量索引；维度不超过 4,000 的模型会建立索引；删除模型时，它的向量在后台删除，不会锁住搜索。见[向量索引](semantic-search.md#vector-index)。

| 变量 | 用途 / 默认值 |
|---|---|
| `EMBEDDING_ONNX_THREADS` | 模型可使用的 CPU 线程数。默认 `2`；`0` 表示使用所有核心。 |
| `EMBEDDING_WORKER_CONCURRENCY` | `celery-embeddings` 容器中的进程数。默认 `1`；每个进程都会加载一份自己的模型副本。 |
| `EMBEDDING_QUEUE` | 嵌入任务的 Celery 队列。默认 `embeddings`，由 `celery-embeddings` 读取；设为 `celery` 则改在 `celery-worker` 中运行。 |
| `SEARCH_QUERY_EMBEDDER` | 搜索查询在哪里嵌入：`worker`（默认），由读取 `EMBEDDING_QUEUE` 的 worker 嵌入，`api` 从不加载模型；`local`，在每个 `api` 进程中嵌入，适用于没有 Celery worker 的部署。见[搜索查询在哪里嵌入](#query-embedding)。 |
| `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` | 搜索等待 worker 返回查询向量的秒数，超时后退回关键词匹配。默认 `3`（最多 `10`）。 |
| `SEARCH_INDEX_COMMENTS` | 为评论建立搜索索引。默认 `true`。 |
| `SEARCH_MIN_COMMENT_LENGTH` | 短于这个字符数的评论不建立索引。默认 `20`。 |
| `SEARCH_EXCLUDE_BOT_COMMENTS` | 跳过通过 API 密钥或由服务账户发表的评论。默认 `true`。 |
| `SEARCH_HNSW_EF_SEARCH` | 每次向量索引扫描时 pgvector 候选列表的大小（`hnsw.ef_search`，10 到 1000）。值越高，越能可靠地找到真正最近的匹配，速度也略慢。默认 `100`。 |
| `SEARCH_SEMANTIC_OVERFETCH` | 每个所需结果从向量索引中读取的最近文本块数量，读取之后才会剔除读者无权查看的结果（1 到 50）。默认 `4`。见[向量索引](semantic-search.md#vector-index)。 |
| `VECTOR_INDEX_BUILD_MEMORY` | 构建一个模型的向量索引时使用的内存（`maintenance_work_mem`），范围 `64MB` 到 `2047GB`，写法如 `512MB` 或 `1GB`。默认 `256MB`。使用并行 worker 时，它必须能放进数据库容器的 `/dev/shm`（`DB_SHM_SIZE`），否则构建会失败。见[构建索引](semantic-search.md#building-the-index)。 |
| `VECTOR_INDEX_BUILD_PARALLEL_WORKERS` | 向量索引构建可使用的额外进程数（`max_parallel_maintenance_workers`，0 到 64）。默认 `0`。使用 worker 时，数据库容器的 `/dev/shm` 要大于构建内存：先调高 `DB_SHM_SIZE`。 |
| `DB_SHM_SIZE` | 内置 `db` 容器的共享内存（`shm_size`），用于并行索引构建和并行查询。默认 `1g`。 |
| `SEARCH_SEMANTIC_MIN_SIMILARITY` | 文本块要算作语义匹配所需的最低余弦相似度（-1 到 1）；在混合搜索中，它只作用于仅凭语义找到的匹配。默认不设置，此时使用模型自身的最低值（`multilingual-e5-small` 为 `0.82`）；`-1` 表示关闭。见[最低相似度](semantic-search.md#minimum-similarity)。 |

### 搜索查询在哪里嵌入 {#query-embedding}

混合搜索或语义搜索要用同一个模型把查询转换为向量。`api` 不会为此加载模型，也不需要模型文件：`celery-embeddings` worker 本来就为建立索引持有模型，它同时嵌入查询，并通过 Valkey 把向量返回。不会新增任何网络监听端口，`api` 容器保持不含模型时的大小（约 300 MB）。在最近 `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` 秒内出现过的查询直接由缓存回答，不会发到 worker。查询只有前 1,000 个字符会被嵌入。

worker 在自己的数据库中查找模型，并使用与被比较的向量相同的模型和前缀（`multilingual-e5-small` 为 `query: `）嵌入查询；`api` 只接受来自该模型的向量。如果 worker 在 `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` 秒内没有回答（已停止、繁忙、启动后仍在加载模型，或那里缺少模型文件），这次搜索退回关键词匹配，`api` 日志会记录一次：`No embeddings worker answers search query embeddings ...`、`The embeddings worker did not answer a search query embedding within ...` 或 `The embeddings worker gave no vector for a search query (...)`。搜索在等待 worker 时，只要可以，就会把数据库连接还给连接池：仅限读取类请求（页面或 API 的 `GET`、只读的 MCP 工具），且其事务中没有要写入的内容。匿名访客的搜索在保存点（savepoint）内运行，会一直占用连接，因此最多只等待一秒（如果超时设置更短，则以超时为准）；其他无法归还连接的请求也是如此。

**搜索文本会经过 Valkey。** 每个请求和回复都用由 `SECRET_KEY` 派生的密钥加密并认证，因此查询文本不会以明文保存在 Valkey 或其追加日志（AOF）中；没有 `SECRET_KEY` 的 Valkey 客户端既不能读取查询，也不能伪造回答。所以 `api` 和 `celery-embeddings` 必须使用同一个 `SECRET_KEY`（内置的 Compose 文件把 `.env` 中的值同时提供给两者）。Valkey 只应能从 Compose 网络内部访问，内置部署就是这样：它不对外发布 Valkey 端口。使用外部服务器（`REDIS_URL`）时，请使用 `rediss://`（TLS），并使用一个不与其他应用或其他 Specivo 实例共用的数据库编号。`api` 和 worker 用各自的时钟比较请求的截止时间，因此部署在多台主机上时要保持时钟同步。

只读取嵌入队列的 worker（`celery-embeddings`）在启动时加载模型，加载完成后才开始回答。设置 `EMBEDDING_QUEUE=celery` 时，由通用的 `celery-worker` 读取嵌入任务并回答查询；它的每个进程在第一次查询或嵌入任务时加载模型，所以要按 `celery-worker` 的进程数为每个进程预留一份模型内存。只有 `prefork`（默认）和 `solo` 两种 Celery 进程池会回答查询；使用其他进程池启动的 worker 会记录一条警告，搜索退回关键词匹配。

完全不使用 Celery 时（例如开发环境的单进程），设置 `SEARCH_QUERY_EMBEDDER=local`：此时每个 `api` 进程在首次语义搜索时加载自己的一份模型，与 0.19.0 之前相同。

它的用途、现有内容如何建立索引、如何确认它在工作以及故障排查，见[语义搜索与向量嵌入](semantic-search.md)。离线主机见[离线部署](air-gapped.md#semantic-search-offline)。
