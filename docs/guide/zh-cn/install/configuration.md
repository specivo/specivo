---
description: 了解如何配置 Specivo，包括 .env 文件、关键环境变量、外部数据库与 Redis、数据目录、SMTP、反向代理与实时更新（WebSocket）以及嵌入模型。
---

# 配置 {#configuration}

Specivo 通过环境变量配置。Docker 栈只读取仓库根目录下的一个文件：`.env`。有三个机密值必须设置：`SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`；其余设置都有合理的默认值，需要时再覆盖。

## `.env` 文件 {#the-env-file}

所有设置和机密都放在 `.env` 里：端口、镜像版本、数据目录、注册模式、数据库和缓存的密码，以及 `SECRET_KEY`。只用一个文件是有原因的：Docker Compose 从 `.env` 读取 `docker-compose.yml` 中的 `${...}` 值，并把同一个文件传给容器，除此之外不读取任何其他文件。写在其他文件里的值（例如早期版本使用的 `.env.local`）不会到达容器。请把 `.env` 当作机密对待：不要纳入版本控制（仓库的 `.gitignore` 已经排除了它），并与数据库一起备份。

从示例文件开始，填入 `SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`：

```bash
cp .env.example .env
```

也可以让辅助脚本生成整个文件，并自动写入高强度的机密值：

```bash
make configure          # or: python scripts/configure.py
```

如果 `.env` 中已有 `SECRET_KEY`，再次运行 `make configure` 会保留它。密码也是如此，唯一的例外见[机密](#secrets-secret_key)。

!!! note "用同一个用户运行 `configure.py` 和 Docker Compose"
    `configure.py` 创建的 `.env` 只有属主可读写（权限 `0600`）。Docker Compose 以运行它的用户身份读取该文件，所以要用同一个用户运行 `configure.py` 和 `docker compose`，或者两者都用 `sudo`。如果用一个用户创建了文件，却用另一个用户启动服务栈，`docker compose` 就读不到它；这时用 `sudo chown <user> .env` 修改属主，不要放宽权限。

修改该文件后，运行以下命令使其生效：

```bash
docker compose up -d
```

## 关键变量 {#key-variables}

| 变量 | 用途 / 默认值 |
|---|---|
| `COMPOSE_PROJECT_NAME` | 隔离一个实例（容器、网络、数据卷），这样可以在一台主机上运行多个实例。默认 `specivo`。 |
| `SPECIVO_PORT` | nginx 对外的端口。默认 `9933`。 |
| `SPECIVO_DATA_DIR` | 持久化数据目录：数据库文件、日志、附件、主题。默认 `./specivo-data`。 |
| `SPECIVO_VERSION` | 镜像标签：`latest`，或固定的发布版本，例如 `0.12.0`。 |
| `SPECIVO_IMAGE` | 镜像的拉取来源。默认 `specivo/specivo`（Docker Hub）。设为 `ghcr.io/specivo/specivo` 可从 GitHub Container Registry 拉取同一个镜像，例如在 Docker Hub 被屏蔽的环境中。 |
| `SPECIVO_MEDIA_IMAGE` | `celery-media` 使用的完整镜像引用。默认使用应用的镜像仓库和版本，并在标签后追加 `-media`。 |
| `POSTGRES_PASSWORD` | 使用内置 `db` 服务时**必填**。内置 PostgreSQL 的密码，应为随机值，只能包含字母、数字和 `-._~`。Compose 用它拼出 `DATABASE_URL`，缺少时会报错并停止。见[机密](#secrets-secret_key)。 |
| `POSTGRES_DB` / `POSTGRES_USER` | 内置 Postgres 的数据库名和用户名。默认 `specivo`。 |
| `SPECIVO_PG_IMAGE` | 内置 PostgreSQL 的镜像，它决定了数据库的主版本。默认 `pgvector/pgvector:pg19`；也支持 `pgvector/pgvector:pg18`。请在首次启动前选定，见 [PostgreSQL 版本](#postgresql-version)。 |
| `DATABASE_URL` | 默认不设置：Compose 会拼出 `postgresql+asyncpg://<user>:<POSTGRES_PASSWORD>@db:5432/<db>`。要使用自己的数据库就设置它；此时以它为准，也不再需要 `POSTGRES_PASSWORD`。 |
| `VALKEY_PASSWORD` | **必填**。内置 Valkey 的密码：服务器带着它启动，并拒绝没有提供该密码的客户端。字符规则与 `POSTGRES_PASSWORD` 相同。 |
| `REDIS_URL` | 默认不设置：Compose 会拼出 `redis://:<VALKEY_PASSWORD>@valkey:6379/0`，即内置的 Valkey。要使用外部的 Redis 兼容服务器就设置它；此时以它为准。本指南中提到 Valkey 时，指的都是 `REDIS_URL` 中的服务器。 |
| `APP_URL` | Specivo 的公开地址，例如 `https://specivo.example.com`。邮件中的链接、仓库 webhook URL 和[单点登录（SSO）](single-sign-on/index.md)地址都由它生成。见[公开地址（`APP_URL`）](#public-address-app_url)。 |
| `STEALTH_PREFIX` | 一个保密的路径，整个实例都在该路径下提供服务，例如 `/x7k2-tracker`。默认不设置。见[路径前缀（`STEALTH_PREFIX`）](#path-prefix-stealth_prefix)。 |
| `SECRET_KEY` | **必填**。用于签发会话和令牌，并派生出加密已存储机密的密钥。必须是至少 32 字节、独一无二的随机值，写在 `.env` 中。缺少时 Docker Compose 会报错并停止；Specivo 也拒绝使用占位值和已公开的密钥。见[机密](#secrets-secret_key)。 |
| `DEBUG` | 生产环境设为 `false`。 |
| `REGISTRATION_MODE` | `open` 允许任何人自行注册。使用封闭模式可要求必须受邀才能加入。 |
| `CAPTCHA_ENABLED` | 注册表单上的验证码。 |
| `SEARCH_ENGINE_INDEXING` | 允许搜索引擎索引无需账户即可阅读的页面。默认 `false`。**管理 → 设置 → 匿名访问** 中的复选框会覆盖它。见[搜索引擎](#search-engines)。 |
| `ROBOTS_TXT` | 固定的 `robots.txt` 内容，替换 Specivo 自己生成的那份。默认不设置。管理设置 `robots_txt` 会覆盖它。见[搜索引擎](#search-engines)。 |
| `CORS_ORIGINS` | 允许携带已登录用户的 cookie 调用 API 的其他浏览器来源，例如 `["https://tools.example.com"]`。默认为空：Specivo 自己的页面不需要在这里登记。只列出你信任的来源。 |
| `AUDIT_LOG_RETENTION_MONTHS` | [安全审计日志](audit-log.md)在当前月份之前保留的完整月数；更早的月份每天清除一次。默认 `12`。`0` 表示全部保留。 |
| `MEETING_MEDIA_MAX_SIZE_MB` | 一场会议可保存的音频或视频录制文件的最大体积，单位 MB。默认 `500`，最大 `2000`。超出的上传会被拒绝并返回 `413`，磁盘上不留任何内容。其他附件仍受各自的 50 MB 限制。如果 Specivo 前面有你自己的代理，它对媒体路由的请求体限制至少要有这么大，见[会议录制文件](#meeting-recordings)。录制文件保留多久是项目设置，即 `meeting_media_retention_days`。 |
| `MEETING_MEDIA_PROJECT_QUOTA_GB` | 一个项目所有会议的录制文件总大小，单位 GB。默认 `20`；`0` 表示不设配额。会超出配额的上传会被拒绝并返回 `413`（`media_quota_exceeded`）。参见[会议录制文件](#meeting-recordings)。 |
| `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS` | 一个用户可同时进行的录制文件上传数。默认 `2`；`0` 表示不限。再多一个会被拒绝并返回 `429`（`media_uploads_busy`）。代表某人工作的智能体计入此人的名额。 |
| `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL` | 整个实例可同时进行的录制文件上传数，只在上传者已登录且有权上传后才计入。默认 `20`；`0` 表示不限。再多一个会被拒绝并返回 `429`（`media_uploads_busy`）和 `Retry-After: 30`。参见[会议录制文件](#meeting-recordings)。 |
| `MEETING_MEDIA_MAX_STREAMS_PER_USER` | 一个用户可同时打开的录制文件播放和下载响应数。默认 `10`；`0` 表示不限。再多一个会被拒绝并返回 `429`（`media_streams_busy`）和 `Retry-After: 5`。代表某人工作的智能体计入此人的名额。参见[会议录制文件](#meeting-recordings)。 |
| `MEETING_MEDIA_MIN_FREE_GB` | 上传录制文件后附件卷至少要保留的可用空间，单位 GB。默认 `2`；`0` 关闭这项检查。会使剩余空间低于该值的上传会被拒绝并返回 `507`（`insufficient_storage`）。 |
| `FFPROBE_PATH` | 用于读取[录制文件元数据](#recording-metadata)的 ffprobe 可执行文件。默认：`PATH` 中的 `ffprobe`（媒体镜像已内置）。路径不存在时，元数据功能关闭。 |
| `FFPROBE_TIMEOUT_SECONDS` | 一次探测最长可运行的秒数，超时即被终止。默认 `30`。 |
| `MEDIA_TOOL_MEMORY_MB` | 一次 ffprobe 运行可使用的地址空间，单位 MiB。默认 `1024`。 |
| `MEDIA_VALKEY_PASSWORD` | `specivo-media` 的密码，它是隔离的媒体 worker 所用的 Valkey 用户。必填；`make configure` 会生成它。见[录制文件元数据](#recording-metadata)。 |
| `MEDIA_QUEUE` | 媒体工具任务使用的 Celery 队列。默认 `media`，由 `celery-media` 读取。对于自行管理、已安装 ffprobe 的 worker，设为 `celery` 并且 `MEDIA_ALLOW_UNISOLATED=true` 时，探测任务会路由到 `celery-worker`。 |
| `MEDIA_ALLOW_UNISOLATED` | 允许隔离媒体 worker 以外的 worker 运行 ffprobe。默认 `false`。 |
| `MEDIA_ALLOW_UNSANDBOXED` | 在无法启用沙箱的主机上，允许 ffprobe 不经沙箱（Landlock、seccomp、prlimit）运行。默认 `false`；仅用于开发机。参见[录制文件元数据](#recording-metadata)。 |
| `ATTACHMENT_FILE_SWEEP` | 每晚的附件清理（02:40 UTC）如何处理附件目录中没有任何附件记录指向、且已存在超过一天的文件：`delete` 把它们移到附件目录内的 `.sweep-trash/<YYYY-MM-DD>/`；`dry_run` 只在日志中记录每个文件（路径、大小、修改时间），不做任何改动；`off` 不处理。默认 `delete`。所属工作项（Issue）、页面、评论或会议已不存在的记录，在任何模式下都会被删除；它们的文件随之失去对应记录，和其他文件一样走这套清理流程。附件目录必须只属于一个 Specivo 实例：绝不要让两个实例共用它。见[附件清理回收站](#attachment-sweep-trash)。 |
| `ATTACHMENT_SWEEP_TRASH_DAYS` | 清理回收站中每个日期文件夹保留的天数，到期后由清理任务永久删除。默认 `14`。`0` 表示在同一次运行中直接删除文件，无法找回。只有在 `delete` 模式下，并且当晚的清理没有被保护机制拦下时，才会清除旧文件夹。 |
| `ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT` / `ATTACHMENT_FILE_SWEEP_MIN_FILES` / `ATTACHMENT_FILE_SWEEP_MAX_FILES` | 这项清理的保护机制。出现以下任一情况时，它不移动任何文件，并记录一条带有各项数量的 `ERROR` 日志：数据库中没有任何附件记录；磁盘上没有任何文件与记录匹配；将被移走的文件超过 `MAX_FILES` 个（默认 `1000`）；或者将被移走的文件超过 `MIN_FILES` 个（默认 `25`），且占附件文件总数的比例超过 `MAX_SHARE_PERCENT`（默认 `10`；缩略图不计入）。它能拦住数据库为空、连错数据库以及大范围不一致的情况，但拦不住小范围的不一致，例如用几天前的转储恢复的数据库：这种情况下保护你的是回收站。在 `dry_run` 模式下，日志会列出这些文件（最多 2000 行），然后说明保护机制是否会拦下这次运行。 |
| `WIKI_TRASH_RETENTION_DAYS` | 已删除的维基（Wiki）页面在[维基回收站](../wiki/history-linking.md#delete-and-restore)中保留的天数，到期后由 worker 永久删除，连同其历史、评论和附件，每天执行一次。默认 `90`。`0` 表示回收站永久保留。 |
| `NOTIFICATION_RETENTION_DAYS` | 已读或已完成的[通知](../notifications/index.md#how-long-notifications-are-kept)在最后一次事件之后保留的天数，到期删除，每天执行一次。未读通知的保留时间是它的两倍。默认 `90`。`0` 表示全部保留。 |
| `AGENT_ACTIVITY_RETENTION_DAYS` | ai-usage 上报器发送的[工作活动](../ai-agents/reporting-ai-usage.md#work-activity)保留的天数，按其 UTC 日期计算；更早的记录每天删除一次，接收端也会拒绝这么旧的记录（`expired`）。使用条目、成本、测得的时间和智能体会话会保留：较早的会话不再显示文件、行数、测试和工作时间线，下次重建时还会失去其子智能体记录。每次删除了记录的运行都会以 `agent_activity_purged` 记入审计。默认 `400`，这本来也是接收端所能接受的最早日期。`0` 表示全部保留；否则至少为 `30`（设为 1 到 29 时 Specivo 不会启动）。 |
| `CREDENTIAL_AUDIT_RETENTION_MONTHS` | 凭据审计记录在当前月份之前保留的完整月数：凭据代理为智能体签发的、用于外部系统（GitHub、GitLab）的每一个短期凭据，以及每一次吊销，都记录在其中。更早的记录每天删除一次；凭据本身不受影响。计算方式与 `AUDIT_LOG_RETENTION_MONTHS` 相同（按 UTC）：设为 `24` 时，在 2026 年 12 月 18 日，保留的最早日期是 2024 年 12 月 1 日。每次删除了记录的运行都会以 `credential_audit_purged` 记入审计。默认 `24`。`0` 表示全部保留；除此之外的最小值 `1` 仍会保留当前月份和它之前的整个月。 |
| `SEARCH_IMPRESSIONS_ENABLED` | 搜索是否保存展示记录：已登录的人或智能体每搜索一次（网页、REST、MCP），就保存所返回那一页结果的引用、排名和得分，以及为其排序的嵌入模型，并挂在该次搜索的 `search_query` 审计记录的 id 之下（查询文本只保存在这条审计记录中）。不保存标题、摘要片段和查询文本。私有项目只有在项目设置 `search_impressions` 为 `true` 时才保存；公开项目除非该设置为 `false`，否则都保存。只有离线回放（`make eval-search`）和智能体的[证据链](../ai-agents/capabilities.md#how-this-was-written-the-evidence-trail)（一次搜索返回了哪些工作项，智能体随后又读了哪些）会读取这些记录。默认 `true`；`false` 表示都不保存。 |
| `SEARCH_IMPRESSION_RETENTION_DAYS` | 搜索展示记录保留的天数；更早的记录每天删除一次，每次删除了记录的运行都会以 `search_impressions_purged` 记入审计。查询文本留在审计日志中，受 `AUDIT_LOG_RETENTION_MONTHS` 约束。默认 `90`，取值范围 `1` 到 `730`：没有“全部保留”的选项，因为展示记录能反映每个人搜索过什么。本设置与 `AUDIT_LOG_RETENTION_MONTHS` 中较短的那个，也决定了智能体的证据链能回溯多久。 |
| `TRUSTED_PROXIES` | 允许通过 `X-Forwarded-For` 指明客户端的反向代理的地址，写成地址或网段的 JSON 列表。默认 `[]`（连接的来源地址即客户端）；内置服务栈会设为内置的 nginx，即 `["10.213.47.2/32"]`。见[代理之后的客户端地址](#client-addresses-behind-a-proxy)。 |
| `TRUSTED_PROXY_HOPS` | Specivo 前面串联了多少层代理。默认 `1`。 |
| `REALTIME_ENABLED` | 浏览器通过 `/ws/` 上的 WebSocket 接收实时更新。默认 `true`。你自己的反向代理必须放行它。见[实时更新（WebSocket）](#live-updates-websockets)。 |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_TLS` / `SMTP_USER` / `SMTP_PASSWORD` | 外发邮件（可选）。 |
| `SMTP_MESSAGE_ID_DOMAIN` | 外发邮件的 `Message-ID` 和 `List-Id` 中使用的域名：必须是普通主机名，例如 `mail.example.com`；任何其他值都会导致 Specivo 无法启动。默认：`SMTP_FROM` 的域名。 |
| `MARKDOWN_RENDER_DEADLINE_SECONDS` | 单个 Markdown 字段（描述、评论、维基页面）渲染时可使用的 CPU 秒数，超出后改为按纯文本显示。实际耗时也不能超过它的 4 倍。这是一道兜底防线：渲染慢的文本在渲染之前就会被拦下。它按 CPU 时间计算，所以主机繁忙不会触发它。默认 `2`，并按 `MARKDOWN_RENDER_SPEED_FACTOR` 缩放；在性能好的机器上，实际中最大的页面用时也不到半秒。见[大小与复杂度限制](../reference/markdown.md#size-and-complexity-limits)。 |
| `MARKDOWN_RENDER_REQUEST_BUDGET_SECONDS` | 一个页面或一次 API 响应中所有 Markdown 字段（描述、其评论及其历史）合计可使用的 CPU 秒数。用完之后，剩余字段按纯文本显示。默认 `5`，并按 `MARKDOWN_RENDER_SPEED_FACTOR` 缩放。 |
| `MARKDOWN_RENDER_SPEED_FACTOR` | 上面两项设置是按当前性能较好的机器定的。Specivo 会测量本机渲染 Markdown 慢多少，每个进程在首次使用时测一次（以 INFO 级别记录为 "Markdown render speed factor"），并把两个限制都乘以这个系数（介于 1 到 20 之间），这样在慢速或低功耗硬件上大页面仍能渲染。设置固定值可覆盖测量结果，例如 `1` 表示关闭缩放。默认：实测值。 |

## 机密（`SECRET_KEY` 与服务密码） {#secrets-secret_key}

`SECRET_KEY` 是 Specivo 启动时唯一不可或缺的值。它没有默认值：在 `.env` 中设置之前，`docker compose` 会报 "SECRET_KEY is not set" 并停止；如果密钥短于 32 字节，或者是占位值、源代码中公开过的密钥，应用本身也会拒绝启动。生成一个密钥并写入 `.env`：

```bash
# .env
SECRET_KEY=<the output of the command below>
```

```bash
python3 -c "import secrets; print(secrets.token_hex(64))"
```

!!! warning "保管好密钥，切勿在运行中的部署上更换"
    这个密钥用于签发登录令牌；Specivo 加密保存的机密（单点登录的客户端密钥，以及保存在单点登录会话上的 ID 令牌）也是用它派生出的密钥加密的。换了密钥，所有人都会被登出，这些已保存的机密也无法再解密：Specivo 不会报错，但提供商列表会显示 **无法读取，请重新输入**，你需要逐个打开提供商，重新输入客户端密钥。请把密钥与数据库一起备份；见[备份与恢复](backup-restore.md#what-depends-on-secret_key)。

### 数据库和缓存的密码 {#database-and-cache-passwords}

内置的 PostgreSQL 和 Valkey 同样没有预置密码。在 `.env` 中设置之前，Compose 会报 "POSTGRES_PASSWORD is not set" 或 "VALKEY_PASSWORD is not set" 并停止；如果 `DATABASE_URL` 或 `REDIS_URL` 指向内置的 `db` 或 `valkey` 服务，却没有密码、使用了 `specivo` 这类已公开的密码，或者密码短于 16 个字符，Specivo 也会拒绝启动。`make configure` 会生成这两个密码。手动生成：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

只使用字母、数字和 `-._~`：密码会不经编码直接写进 URL。之后 Compose 用它们拼出 `DATABASE_URL` 和 `REDIS_URL`。你自己设置的 URL 优先于拼出的 URL，所以使用自己的数据库或缓存服务器时，请参阅[外部数据库与 Redis](#external-database-and-redis)。

- **Valkey** 每次启动都会读取密码。密码不会出现在任何命令行中：容器把它写入一个只有 `valkey` 用户可读的配置文件（位于容器内部，绝不会落在挂载的数据卷上），再把这个文件交给服务器，所以 `ps` 和 `docker inspect` 显示的命令里只有变量名。密码的值在容器的环境变量中，任何有 Docker 访问权限的人都能读到，就像他们能读到 `SECRET_KEY` 一样。健康检查通过环境变量传递密码。修改 `VALKEY_PASSWORD` 只需要运行 `docker compose up -d`。Valkey 只保存临时数据。
- **PostgreSQL** 只在首次创建数据目录（`<SPECIVO_DATA_DIR>/postgresql`）时应用 `POSTGRES_PASSWORD`。之后再在 `.env` 中修改它不会改变数据库中的密码，应用会因 "password authentication failed" 而失败。因此，`make configure` 只在该目录为空或不存在时生成新密码，此后一直保留 `.env` 中的那个。要在运行中的部署上修改密码，先在数据库内部设置：

    ```bash
    docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
    \getenv role POSTGRES_USER
    \getenv pw POSTGRES_PASSWORD
    SET log_min_error_statement = panic;
    SET log_statement = 'none';
    ALTER ROLE :"role" PASSWORD :'pw';
    SQL
    ```

    先把新值写入 `.env`，并用 `docker compose up -d --wait db` 重建数据库容器，然后运行上面的命令，最后再运行一次 `docker compose up -d`。`psql` 通过容器的本地套接字登录，所以不需要旧密码。
- **数据目录已存在，但密码未知**。如果 `make configure` 在数据目录中发现了数据库，而 `.env` 中没有高强度的 `POSTGRES_PASSWORD`，它不会写入任何密码（新密码对不上），而是提示你自行设置。弱密码或已公开的密码（例如早期版本使用的 `specivo`）只有在你确认之后才会保留（而且在你更换它之前，Specivo 不会用它启动）；没有终端的运行会直接报错停止。

!!! warning "检查注册设置"
    同时检查 `REGISTRATION_MODE`。设为 `open` 时，任何能访问该 URL 的人都可以创建账户。私有部署请改用封闭模式，通过邀请让人加入。

### 外部系统凭据 {#external-system-credentials}

向凭据代理注册外部系统时，`config` 中每个公开文本值不要超过 2,048 个字符。更大的公开设置请使用结构化数据。凭据通过只写的 `secrets` 字段发送，每个值最多 8 KiB。

## 外部数据库与 Redis {#external-database-and-redis}

内置的 `db` 和 `valkey` 服务用起来方便，但不是必需的。要改用自己的服务器或托管服务，把 URL 指向它们即可。你设置的 URL 优先于 Compose 根据 `POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD` 拼出的 URL，所以使用自己的数据库时不需要 `POSTGRES_PASSWORD`：

```bash
# .env
DATABASE_URL=postgresql://specivo:pass@db.example.com:5432/specivo?sslmode=verify-full
PGSSLROOTCERT=/run/specivo/db-ca.crt
REDIS_URL=redis://:pass@cache.example.com:6379/0
```

Specivo 通过 asyncpg 连接，所以托管服务给出的普通 `postgresql://` 或 `postgres://` URL 会按 `postgresql+asyncpg://` 使用。如果密码中有字母、数字和 `-._~` 以外的字符，写入 URL 时要做百分号编码（`@` 写作 `%40`，`/` 写作 `%2F`）。只有当 URL 指向内置的 `db` 或 `valkey` 主机时，Specivo 才检查密码强度。

切换之前，先对新数据库运行[数据库检查](#database-check)：它会告诉你 Specivo 能否使用该数据库；如果不能，还会说明需要改什么。

### Valkey 内存 {#valkey-memory}

Valkey 保存任务队列、限流计数器和审计节流的计数，所以它运行时不设内存上限，也不设淘汰策略：淘汰键会丢掉排队中的任务和计数器。在你自己的服务器上也要保持这样（`maxmemory-policy noeviction`）。Specivo 改为监控内存：

| 变量 | 说明 |
|---|---|
| `VALKEY_MEMORY_WARN_MB` | Valkey 内存阈值，单位 MiB。超过后，健康检查（`/health/`）会报告 `redis_memory: high` 和 `status: degraded`，worker 每 5 分钟记录一条警告。如果服务器自己设置了 `maxmemory`，且它的 80% 更低，则以这个值为准。默认 `512`；`0` 表示只依据服务器的 `maxmemory`。 |

内存偏高时，健康检查仍然返回 HTTP 200，所以不会触发任何重启。要设置告警，可以从主机轮询 `/health/`（内置 nginx 只对私有网络响应该地址），在 `redis_memory` 持续为 `high` 时告警；或者监视 worker 日志中的 `past the warning threshold`。

### 关闭内置服务 {#turning-the-bundled-services-off}

使用自己的数据库时，不要让内置的 `db` 启动。否则它会在没有密码的情况下与你的数据库并排启动，拒绝创建数据库，并不断循环重启（`docker compose up --wait` 还会报告它不健康）。不要编辑 `docker-compose.yml`，每次升级都会替换它。把下面的内容写到它旁边的 `docker-compose.override.yml` 中；Compose 会自动读取这个文件：

```yaml
# docker-compose.override.yml
services:
  db:
    profiles: [bundled-db]
  # valkey:                      # also with your own Redis or Valkey server
  #   profiles: [bundled-valkey]
```

带有 profile 而该 profile 未启用的服务不会启动，而 `api` 容器把 `db` 和 `valkey` 列为可选依赖，所以没有它们服务栈也能启动。运行 `make configure` 时，如果你回答使用自己的数据库或缓存服务器，它会替你写好这个文件（你自己写的 override 文件不会被改动；它会打印出需要添加的行）。即使关闭了 `valkey` 服务，也要在 `.env` 中保留一个 `VALKEY_PASSWORD`（任意生成的值即可）：Compose 仍然要求它存在。

`scripts/pg-upgrade.sh` 以及本指南中的 `docker compose exec db ...` 命令只适用于内置数据库。自有数据库的备份见[备份与恢复](backup-restore.md#with-your-own-database)。

### 版本与扩展 {#versions-and-extensions}

外部 PostgreSQL 从 **15** 开始受支持。外部数据库冒烟测试在 **15**、**18** 和 **19** 上运行。主版本更早时，Specivo 拒绝启动。见 [PostgreSQL 版本](#postgresql-version)。

数据库需要四个扩展：

| 扩展 | 用途 | 受信任 |
|---|---|---|
| `vector`（pgvector **0.8** 或更高版本） | 语义搜索和相似工作项 | 否：需由超级用户创建 |
| `pg_trgm` | 相似工作项建议 | 是 |
| `ltree` | 项目层级 | 是 |
| `btree_gist` | 防止同一 [AI 模型价格](ai-model-prices.md)的各个时间段相互重叠 | 是 |

`pg_trgm`、`ltree` 和 `btree_gist` 随 PostgreSQL 一起提供。pgvector 不是：服务器上必须已经安装它。请使用 pgvector 0.8 或更高版本：语义搜索只有借助 0.8 的迭代索引扫描才会用到向量索引，在更早的版本上会逐一比较每个向量嵌入（内置镜像自带 0.8）。

### 数据库角色及其权限 {#database-role}

Specivo 不需要超级用户。迁移以 `DATABASE_URL` 中的角色运行，应用也使用同一个角色。从下面两种权限配置中选一种。

**角色拥有数据库（最简单）**。由超级用户（或云服务的管理员角色）执行一次：

```sql
CREATE ROLE specivo LOGIN PASSWORD '...';
CREATE DATABASE specivo OWNER specivo;
\c specivo
CREATE EXTENSION vector;
```

之后迁移会自行创建 `pg_trgm`、`ltree` 和 `btree_gist`：它们是受信任的扩展，数据库的所有者可以创建。pgvector 则需要超级用户来创建。作为所有者，该角色在 `public` 模式上也有 `CREATE` 权限，Specivo 的表就放在这个模式中。

**数据库归其他角色所有**。这时该角色需要 `public` 模式上的 `USAGE` 和 `CREATE` 权限（PostgreSQL 15 及以后不再向所有人授予该模式的 `CREATE`），另外二选一：要么拥有数据库上的 `CREATE` 权限，以便创建三个受信任的扩展；要么事先替它创建好全部四个扩展：

```sql
\c specivo
GRANT USAGE, CREATE ON SCHEMA public TO specivo;
CREATE EXTENSION vector;
CREATE EXTENSION pg_trgm;   -- or: GRANT CREATE ON DATABASE specivo TO specivo;
CREATE EXTENSION ltree;
CREATE EXTENSION btree_gist;
```

不需要其他任何权限：不需要 `CREATEDB`、`CREATEROLE`、`TEMPORARY`，也不需要加入类似超级用户的角色。如果缺少 pgvector 或其他某个扩展，而该角色又无法创建，[数据库检查](#database-check)会中止启动，并指出是哪个扩展以及服务器给出的原因。

### TLS {#database-tls}

在 URL 中用 libpq 的 `sslmode` 或 asyncpg 的 `ssl` 设置 TLS 模式：两种写法 Specivo 都接受，并统一作为 `ssl` 传递。可用的模式与 libpq 相同：`disable`、`allow`、`prefer`（默认）、`require`、`verify-ca` 和 `verify-full`。如果数据库与 Specivo 之间隔着不受你控制的网络，请使用 `verify-full`：它会校验服务器证书及其主机名。

其他仅 libpq 支持的选项（`sslnegotiation`、`sslpassword`、`channel_binding`、`gssencmode` 等）同样会被拒绝：asyncpg 在 URL 中没有与之对应的选项。

asyncpg 不从 URL 读取证书文件。URL 中带有 `sslrootcert`、`sslcert`、`sslkey` 或 `sslcrl` 时，Specivo 会拒绝它，并指出应改设哪个变量：

| libpq URL 中的写法 | 在 `.env` 中改设 |
|---|---|
| `sslrootcert=`（签发服务器证书的 CA） | `PGSSLROOTCERT=` |
| `sslcert=`、`sslkey=`（客户端证书） | `PGSSLCERT=`、`PGSSLKEY=` |
| `sslcrl=` | `PGSSLCRL=` |

`.env` 会传给应用容器，所以这些变量也会到达容器。证书文件本身必须位于容器内：在 `docker-compose.override.yml` 中，把它挂载到每一个连接数据库的服务里：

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

应用的用户（uid 10001）必须能读取该文件：对 CA 文件执行 `chmod 644` 即可。使用 `verify-ca` 或 `verify-full` 却没有设置 `PGSSLROOTCERT` 时，连接会失败：系统的 CA 证书库不会被自动使用。如果服务器证书由公共 CA 签发，把 `PGSSLROOTCERT` 指向镜像自带的证书库 `/etc/ssl/certs/ca-certificates.crt`。`require` 只加密、不做任何校验，除非提供了 CA 文件；这时它会像 `verify-ca` 一样校验证书，行为与 libpq 一致。

### 连接池代理 {#connection-poolers}

PgBouncer 这类连接池代理只能工作在**会话模式**下。**不支持事务模式和语句模式**。有几个后台作业（包括搜索索引重建、工作项链接图重建和智能体会话回填）会跨多个事务持有 PostgreSQL 的会话级咨询锁，以保证同一时间只有一个在运行。在事务模式下，连接池代理会把每个事务交给任意一条服务器连接，于是锁在错误的连接上释放，实际一直被占着：在连接池代理关闭那条服务器连接之前，这些作业之后的每次运行都会被跳过。（asyncpg 的预处理语句本身可以通过 PgBouncer 1.21 及以上版本工作，前提是设置了 `max_prepared_statements`；排除事务模式的原因是咨询锁。）

会获取会话级咨询锁的有：搜索索引重建、链接图重建、向量嵌入回填、智能体会话回填、向量索引分区的创建和删除，以及每天的分区和保留期作业。请求的[时间限制](#statement-timeouts)在两种模式下都能工作（它们是 `SET LOCAL`，随事务结束而失效），关闭了语句缓存的 asyncpg（URL 中加 `prepared_statement_cache_size=0`）也一样；排除事务模式的原因是咨询锁。

在会话模式下，要按应用的需要确定连接池大小：`api` 容器最多保持 `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` 条连接（默认 10 + 20），每个 Celery worker 进程在运行任务时使用一到两条。`celery-worker` 每个 CPU 运行一个进程，`celery-embeddings` 运行 `EMBEDDING_WORKER_CONCURRENCY` 个进程（默认 1）。连接池小于这个总数时，请求就要等待空闲连接；见[连接池](#connection-pool)。

### 托管服务 {#managed-services}

以下是我们对几种常见托管服务的了解。迁移之前，请核对服务商当前的扩展列表和 pgvector 版本：

- **AWS RDS 和 Aurora PostgreSQL** 支持的扩展中包含 `vector`、`pg_trgm`、`ltree` 和 `btree_gist`。拥有 `rds_superuser` 角色的用户可以创建 `vector`；主用户具有该角色。要使用 `verify-full`，请下载 RDS 的 CA 证书包，并按上文把 `PGSSLROOTCERT` 指向它。
- **Google Cloud SQL for PostgreSQL**：创建扩展的角色需要 `cloudsqlsuperuser`（默认的 `postgres` 用户具有该角色）。
- **Azure Database for PostgreSQL 灵活服务器**：扩展必须先在服务器参数 `azure.extensions` 中列入允许范围；迁移之前，把 `vector`、`pg_trgm`、`btree_gist` 和 `ltree` 加进去。

### 升级外部数据库 {#upgrading-an-external-database}

自有数据库要用服务商的工具或你自己的工具升级（`pg_upgrade`、转储后恢复，或托管服务的主版本升级）；`scripts/pg-upgrade.sh` 只适用于内置数据库。Specivo 只有两点要求：

1. **使用受支持的主版本**。先检查新服务器：

    ```bash
    docker compose stop nginx api celery-worker celery-embeddings celery-beat
    # ... upgrade the database ...
    docker compose run --rm --no-deps --entrypoint python api -m specivo.cli.db_check
    ```

    `--entrypoint python` 只运行检查：容器按通常方式启动时还会执行迁移。

    即使新服务器自带的扩展版本更新，`pg_upgrade` 也会让每个扩展停留在旧服务器上的版本。它会把所需的更新语句写入运行目录下的 `update_extensions.sql`（使用 Debian 和 Ubuntu 的 `pg_upgradecluster` 时，位于 `/var/log/postgresql/pg_upgradecluster-<old>-<new>-<cluster>.*/` 下）。以超级用户身份对每个数据库执行这个文件，例如 `psql -d specivo -f update_extensions.sql`。如果没有这个文件，或者检查提示 pgvector 低于 0.8，就手动更新扩展：`ALTER EXTENSION vector UPDATE;`。

    服务器设置也要检查。`pg_upgrade` 不复制任何配置；`pg_upgradecluster` 会复制 `postgresql.conf`，但不复制 `conf.d/` 目录中的文件，所以放在那里的调优参数（`shared_buffers`、`max_connections` 等）会回到默认值，直到你把它们复制过去并重启服务器。把新服务器上 `SHOW max_connections;` 的结果与旧值比较一下：Specivo 的各个进程都需要足够的连接。

2. **升级后重建一次搜索索引**，在服务栈重新启动之后执行：

    ```bash
    docker compose up -d
    docker compose exec api python -m specivo.cli.reindex_fts
    ```

    （或者在 **管理 → 设置** 下点击 **立即重建索引**。）PostgreSQL 19 对某些词的词干提取结果与 18 不同（例如 *organization*）。无论是 `pg_upgrade` 之后还是恢复之后，已存储的搜索向量都保留着旧词干，因为恢复时是先加载数据行，之后才创建填充向量的触发器。所以在重建之前，搜索会漏掉这些词。

Specivo 的设置无需任何改动，`SPECIVO_PG_IMAGE` 对自有数据库也不起作用。

## 数据目录 {#the-data-directory}

所有需要在容器重启后保留的内容都放在 `SPECIVO_DATA_DIR` 下（默认 `./specivo-data`）：

- `postgresql/`：内置数据库的文件
- 上传到工作项、维基页面和评论的附件
- `mail_in/`：收到的原始邮件，保留 30 天（见[接收邮件](#incoming-mail)）
- `logs/`：应用和 nginx 的日志
- 主题，以及嵌入模型（如果你下载了它）

备份这个目录的同时，还要做一份数据库转储。见[备份与恢复](backup-restore.md)。

## 附件清理回收站 {#attachment-sweep-trash}

每天夜里，worker 会把没有任何记录指向、且已存在超过一天的附件文件移到数据目录下的 `attachments/.sweep-trash/<YYYY-MM-DD>/` 中，并保留原来的子文件夹（`meeting-media/`、`thumbnails/`）。worker 日志会列出每个文件及其大小和修改时间。日期文件夹在 `ATTACHMENT_SWEEP_TRASH_DAYS`（默认 14）天后被永久删除。只有 `delete` 模式会清除回收站：在 `dry_run` 或 `off` 模式下永远不会清除，保护机制拦下清理的那一晚也不会。

要找回文件，先确认连接的数据库是正确的（或者设置 `ATTACHMENT_FILE_SWEEP=off` 并重启 `celery-worker`），否则第二天夜里它们又会被移走。然后把日期文件夹中的文件链接回附件目录，再删除该文件夹。硬链接（`-l`）不占用额外空间，`-n` 绝不会覆盖已经存在的文件：

```bash
docker compose exec celery-worker sh -c \
  'cd data/attachments && cp -al -n .sweep-trash/2026-12-20/. . && rm -r .sweep-trash/2026-12-20'
```

如果你改过 `ATTACHMENT_UPLOAD_DIR`，就 `cd` 到那个目录，而不是 `data/attachments`。

回收站与附件在同一块磁盘上，所以在被清除之前会一直占用空间。附件目录必须只属于一个 Specivo 实例：两个实例共用它时，各自都会把对方的文件当成多余文件。

## PostgreSQL 版本 {#postgresql-version}

Specivo 支持 **15** 及以上版本的[外部 PostgreSQL 服务器](#external-database-and-redis)。完整测试套件在 19 上运行。CI 在 15、18 和 19 上运行外部数据库冒烟测试，并测试内置数据库从 18 到 19 的升级。[数据库检查](#database-check)会对 15–17 发出警告，因为它们不在主要测试范围内。之所以最低要求 PostgreSQL 15，是因为需要 `NULLS NOT DISTINCT` 唯一约束。

内置数据库是 PostgreSQL 19，除非你用 `SPECIVO_PG_IMAGE` 另行指定：

```bash
# .env
SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
```

请在**首次启动之前**设置。镜像把每个主版本的文件放在各自的子目录中（`<SPECIVO_DATA_DIR>/postgresql/18`、`.../19`），所以在已有数据的部署上，光是手动修改 `SPECIVO_PG_IMAGE` 并不够：如果新的主版本没有自己的数据，数据库会拒绝启动并说明原因。要把现有数据库迁移到更新的主版本，请运行 `scripts/pg-upgrade.sh`，详见[升级 PostgreSQL](upgrading.md#upgrading-postgresql)。

要把外部服务器升级到更新的主版本，请使用服务商的主版本升级流程。见[升级外部数据库](#upgrading-an-external-database)。

## PostgreSQL 设置配置档 {#postgresql-profiles}

内置 PostgreSQL 启动时使用一组按主机内存确定的设置，通过 `.env` 中的 `DB_PROFILE` 选择：

```bash
# .env
DB_PROFILE=medium
DB_SHM_SIZE=1g
```

| 配置档 | 适用的主机内存 | `shared_buffers` | `effective_cache_size` | `work_mem` | `maintenance_work_mem` | `max_connections` | 并行 worker（总数 / 每个查询 / 每次索引构建） | WAL 大小（最小 / 最大） | `DB_SHM_SIZE` |
|---|---|---|---|---|---|---|---|---|---|
| `small`（默认） | 2 到 4 GB | 256MB | 1GB | 8MB | 128MB | 100 | 2 / 1 / 1 | 256MB / 1GB | `1g` |
| `medium` | 8 到 16 GB | 2GB | 6GB | 16MB | 512MB | 200 | 4 / 2 / 2 | 1GB / 4GB | `1g` |
| `large` | 32 GB 及以上 | 8GB | 24GB | 32MB | 2GB | 300 | 8 / 4 / 4 | 2GB / 16GB | `4g` |
| `none` | | 镜像自身的设置 | | | | | | | |

这里的内存指整台主机的内存：各配置档已经为 `api`、各个 worker、嵌入模型（每个 `celery-embeddings` 进程几百 MB）和 Valkey 留出了空间。每个配置档还假定使用 SSD 存储（`random_page_cost = 1.1`、`effective_io_concurrency = 200`），压缩预写日志，并且比 PostgreSQL 的默认设置更早地对繁忙的表执行 vacuum 和 analyze。各配置档的完整内容见下文，以 `postgresql.conf` 行的形式给出。

修改 `DB_PROFILE` 后，要重建数据库容器：`docker compose up -d db`。数据库日志会写明启动时使用的配置档（`docker compose logs db | grep profile`）。设为上述四个值以外的值时，数据库会报错并停止。

**共享内存**。并行查询和并行索引构建把工作内存放在容器的 `/dev/shm` 中，其大小为 `DB_SHM_SIZE`（默认 `1g`）。只有在有任务运行时才会用到它。`small` 和 `medium` 用默认值就够；使用 `large` 时，设置 `DB_SHM_SIZE=4g`。如果 `/dev/shm` 小于配置档所需的大小，数据库仍会启动，并记录一条警告说明这一点。

**叠加自己的设置**。不要编辑 `docker-compose.yml`，每次升级都会替换它。在 `docker-compose.override.yml` 中给出单项设置；它们优先于配置档中的值：

```yaml
# docker-compose.override.yml
services:
  db:
    command: postgres -c work_mem=24MB -c max_connections=250
```

调高 `max_connections` 时，耗费内存的是各进程实际打开的每条连接，而不是上限本身；Specivo 会打开多少条连接，见[连接池](#connection-pool)。

**`ALTER SYSTEM` 与挂载的 `postgresql.conf`**。配置档通过服务器的命令行（`-c`）传入设置，而 PostgreSQL 把命令行设置的优先级排在 `postgresql.conf` 和 `postgresql.auto.conf`（`ALTER SYSTEM` 写入的文件）之上。因此，配置档中指定的设置不受这两个文件影响：`ALTER SYSTEM SET work_mem = '64MB'` 会被保存，并显示为待生效，但实际起作用的仍是配置档中的值。要用文件或 `ALTER SYSTEM` 管理设置，请设置 `DB_PROFILE=none`；只想改少数几项时，按上面的方式写在 `command:` 中。如果 `postgresql.auto.conf` 中有设置，同时又启用了配置档，数据库会在启动时记录一条警告（`docker compose logs db | grep auto.conf`）。

### 使用自己的数据库 {#postgresql-profiles-external}

`DB_PROFILE` 只对内置的 `db` 服务起作用。使用[自己的数据库](#external-database-and-redis)时，按数据库主机的内存选一个合适的配置档，把其中的行写入 `postgresql.conf`（或它的 `conf.d/` 目录下的某个文件），然后重启 PostgreSQL：`shared_buffers`、`max_connections`、`max_worker_processes` 和 `autovacuum_max_workers` 只有重启后才生效。在托管服务上，把同样的值设为服务器参数。这些数值假定数据库与 Specivo 共用一台主机；如果数据库独占一台主机，`shared_buffers` 可以提高到内存的四分之一，`effective_cache_size` 可以提高到四分之三。

所有配置档共有：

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

要查看服务器实际使用的值，在 `psql` 中执行 `SHOW shared_buffers;`、`SHOW max_connections;` 等。如果服务器上的这些参数以前调优过，两个值中保留较大的那个。

## 请求时间限制 {#statement-timeouts}

请求执行的每条数据库语句都有时间限制（PostgreSQL 的 `statement_timeout`），这样一条慢查询就不会把一条数据库连接占用好几分钟，连带拖住其他所有人的请求。限制的长短取决于请求做什么：

| 请求类别 | 包含哪些请求 | 变量 | 默认值 |
|---|---|---|---|
| 读取 | 使用 `GET` 或 `HEAD` 的页面和 API 调用、实时更新（WebSocket）、只读的 MCP 工具（`readOnlyHint`） | `DB_STATEMENT_TIMEOUT_READ_SECONDS` | `10` |
| 写入 | 其他所有方法（`POST`、`PATCH`、`PUT`、`DELETE`）、会修改数据的 MCP 工具 | `DB_STATEMENT_TIMEOUT_WRITE_SECONDS` | `30` |
| 报表 | AI 支出报告、审计日志、冲刺（Sprint）分析、报销申请导出、管理端的重新计算和导入、删除项目或批量删除工作项，以及 MCP 工具 `specivo_ai_usage_report`、`specivo_knowledge_report` 和 `specivo_ai_reimbursement_claims` | `DB_STATEMENT_TIMEOUT_REPORT_SECONDS` | `120` |
| 健康检查 | `/health/` | `DB_STATEMENT_TIMEOUT_HEALTH_SECONDS` | `3` |
| 匿名 | 没有账户的访客发起的读取 | `DB_STATEMENT_TIMEOUT_ANONYMOUS_SECONDS` | `2` |

这些值以秒为单位，可以带小数（`2.5`）。设为 `0` 时，Specivo 不为该类别设置限制（匿名读取不能这样设），此时生效的是数据库自身的 `statement_timeout`：默认没有，或者是你用 `ALTER ROLE` 或 `ALTER DATABASE` 设置的值。限制针对每条语句，而不是整个请求：一个执行了五十条快速查询的页面不受影响。语句等待被其他修改锁住的行所花的时间也计算在内。写入要么全部成功，要么全部不生效：其中一条语句被中断时，整个请求回滚，什么都不会保存。搜索在它自己的限制（15 秒）和请求的限制中取较小者，到时即停。

语句超过限制时，PostgreSQL 会中止它，Specivo 的响应如下：

- **在浏览器中**：显示一个说明请求耗时过长的页面，状态码 `503`（页面中就地加载的局部内容会在原本出现的位置显示同样的提示）；
- **通过 REST API**：状态码 `503`，带有错误码 `statement_timeout` 和 `details.timeout_seconds`，以及响应头 `X-Specivo-Error: statement_timeout`；
- **通过 MCP**：返回一个工具错误，说明查询耗时过长，以及如何缩小查询范围（加筛选条件、限定一个项目、减小 `limit`、分页）。

提示中给出的限制，就是中止该语句的那一项（对匿名访客而言是匿名限制）。每次超时，`api` 都会记录一条警告，包含路由、请求类别和限制：`docker compose logs api | grep "Statement timeout"`。如果有人在普通页面上遇到超时，通常是数据库内存不足或正忙于其他事情：先检查[设置配置档](#postgresql-profiles)。要提高某项限制，在 `.env` 中设置对应的变量，然后运行 `docker compose up -d`。

后台任务、迁移和命令行工具没有自己的语句限制；它们受[任务时间限制](#task-time-limits)约束。

## 后台任务时间限制 {#task-time-limits}

每个后台任务都有一个软时间限制和一个硬时间限制。超过软限制后，任务会被要求停止：耗时长的[维护作业](#maintenance-jobs)会做完手头的批次，记录当前位置后停止，下次运行从那里继续；其他任务立即停止，之后重试或按计划再次运行。超过硬限制后，worker 进程会被终止。硬限制等于软限制再加上它的十分之一（至少一分钟）。

软限制按任务类别设置，单位为秒：

| 变量 | 任务 | 默认值 |
|---|---|---|
| `CELERY_SOFT_TIME_LIMIT_INDEXING` | 已更改内容的搜索索引和向量嵌入、单个项目的链接和术语表匹配、概念提取 | `1800`（30 分钟） |
| `CELERY_SOFT_TIME_LIMIT_MAINTENANCE` | 向量嵌入回填、搜索索引和链接图重建、模型删除、智能体会话重建、AI 成本重新计算、每晚的链接建议和向量统计 | `21600`（6 小时） |
| `CELERY_SOFT_TIME_LIMIT_REPORTS` | AI 支出预算检查、AI 使用摘要、智能体会话刷新 | `600` |
| `CELERY_SOFT_TIME_LIMIT_EMAIL` | 通知邮件、外发 webhook、仓库事件 | `300` |
| `CELERY_SOFT_TIME_LIMIT_RETENTION` | 审计日志和对话的分区，旧通知、维基回收站和过期录制文件的清除 | `3600` |
| `CELERY_SOFT_TIME_LIMIT_CLEANUP` | 过期令牌、孤立的附件和对话 | `1800` |
| `CELERY_SOFT_TIME_LIMIT_DEFAULT` | 重复工作项、汇率、AI 模型价格，以及插件添加的任务 | `900` |

少数任务保留了各自更短的限制（录制文件元数据、媒体 worker 的上报、Valkey 内存检查、审计节流）。在大型实例上，向量嵌入回填达到限制后会重试一次并从断点继续；此后需要你再次启动它，它会从停下的位置接着做。在 `.env` 中设置这些变量（每个 Specivo 容器都会读取该文件，由 worker 应用这些限制），然后运行 `docker compose up -d`。

## 连接池 {#connection-pool}

`api` 维护一个数据库连接池，供其页面、REST 调用和 MCP 工具调用共用：

| 变量 | 说明 |
|---|---|
| `DB_POOL_SIZE` | 保持打开的连接数。默认 `10`。 |
| `DB_MAX_OVERFLOW` | 负载升高时额外打开、之后再关闭的连接数。默认 `20`。 |
| `DB_POOL_TIMEOUT_SECONDS` | 请求等待空闲连接的最长时间，超时即失败。默认 `30`。 |

Celery worker 不使用连接池：运行中的任务会打开自己的连接，持有作业锁期间还会再开一条，所以每个 worker 进程按两条计算。把各项加起来，让总数低于服务器的 `max_connections`，并为管理操作和备份留出余量：

```text
api processes × (DB_POOL_SIZE + DB_MAX_OVERFLOW)
+ 2 × (celery-worker processes + celery-embeddings processes + 1 for celery-beat)
+ about 10 in reserve (superuser connections, psql, pg_dump)
< max_connections
```

内置服务栈在 4 核主机上：1 × 30 + 2 × (4 + 1 + 1) + 10 = 52，远低于 `small` 配置档的 100。`celery-worker` 每个 CPU 运行一个进程，`celery-embeddings` 运行 `EMBEDDING_WORKER_CONCURRENCY` 个进程。负载均衡器后面的多个 `api` 容器各有自己的连接池。加大连接池并不会让繁忙的数据库变快：请求在等待连接时，先去找慢语句（它们会被记入日志，见[请求时间限制](#statement-timeouts)）。

## 数据库检查 {#database-check}

在运行数据库迁移之前，`api` 容器会检查它所连接的数据库，并把结果写入日志（`docker compose logs api`）：

```text
Checking the database at postgresql+asyncpg://specivo:***@db:5432/specivo...
PostgreSQL 19.0, pgvector 0.8.1 (role specivo)
Database check passed.
```

如果 Specivo 无法使用该数据库，检查会**中止启动**：容器退出，日志说明原因和修复方法，Docker 会不断重启容器，直到数据库问题修复为止。以下情况会触发：

- 服务器版本低于 PostgreSQL 15；
- Specivo 需要的扩展 `vector`（pgvector **0.8** 或更高版本）、`pg_trgm`、`btree_gist` 和 `ltree` 中有某一个没有安装，而数据库角色又无法创建它：服务器不提供该扩展、提供的 pgvector 低于 0.8，或者拒绝该角色。检查会在一个随后回滚的事务中尝试创建每个缺失的扩展，所以得到的就是服务器自己给出的答复。pgvector 不是受信任的扩展：在自有数据库上，除非已经安装，否则需要由超级用户（或云服务的管理员角色）执行一次 `CREATE EXTENSION vector;` 来创建；
- pgvector 已安装但低于 0.8。在服务器上安装更新的 pgvector，并以超级用户或该扩展所有者的身份执行 `ALTER EXTENSION vector UPDATE;`。

在 PostgreSQL 15–17 或高于 19 的主版本上，检查会**发出警告并继续启动**。

**管理 → 管理控制台** 的 **数据库** 卡片会显示 PostgreSQL 和 pgvector 的版本，并附带同样的警告。卡片只显示已安装的 pgvector。

要在切换之前检查某个数据库（例如新的外部数据库），可以针对它的 URL 运行检查。Specivo 能使用该数据库时退出码为 0（包括有警告的情况），不能使用时为 1，检查无法运行时（URL 无效或连接不上）为 2。为了不让密码留在 shell 历史和进程列表中，先把 URL 读入一个变量：

```bash
read -rs NEW_DATABASE_URL     # paste postgresql://user:pass@db.example.com:5432/specivo
docker compose exec -e NEW_DATABASE_URL="$NEW_DATABASE_URL" api \
  sh -c 'python -m specivo.cli.db_check --database-url "$NEW_DATABASE_URL"'
```

不带 `--database-url` 时，检查的是 `DATABASE_URL`。

## 长时间运行的维护作业 {#maintenance-jobs}

有三个作业会遍历整张表，或其中属于某个项目的部分：

- **搜索索引重建**（**管理 → 设置** 下或项目搜索设置中的 **立即重建索引**，以及 `make reindex-fts`）；
- **链接图重建**（项目设置或实例设置中的 **重建链接图**、`make rebuild-links`，以及每小时对从未建过索引的项目执行的回填）；
- **某个模型的向量嵌入回填**（`POST /api/v1/admin/embedding-models/{id}/backfill/`）。

第四个作业 `audit_issue_ids` 在升级到 0.19.0 后运行一次，并且自动启动：它为较早的安全审计记录补上各自涉及的工作项，从最新的月份开始，每批 1,000 行，重启后会继续，直到每条记录都补全。

每个作业都按 id 顺序分小批处理，每批单独提交：搜索索引约 1,000 行，链接重建 100 个发生变化的链接源，向量嵌入 256 个分块。没有哪一批的事务会保持打开超过几秒，所以在大型实例上运行作业时，vacuum 跟得上，数据库也不会堆积预写日志。

**断点续跑**。每一批还会记录作业当前的位置。如果作业中途停止（出错、worker 或容器重启、在命令上按了 Ctrl-C），针对同一范围再次启动同一个作业时，它会从最后一个已提交的批次之后继续，而不是从头再来。以下情况下，新的运行会从头开始：

- 上一次运行已经完成；
- 你要求从头开始：在启动作业的 REST 调用上加 `?restart=true`，或在命令上加 `--restart`（`make reindex-fts ARGS=--restart`、`make rebuild-links ARGS=--restart`）；
- 这次请求的方式不同：链接重建使用了不同的 `force`，或者搜索语言变更之后的搜索索引重建。

每个范围内，同一作业同一时间只能有一次运行。再请求一次会得到 `409`，命令行则会提示该范围已被另一次运行占用。

**未变化的链接源会被跳过**。链接图重建会记住每个工作项描述、评论和维基页面在上次构建链接时的内容，此后文本没有变化的就跳过。但以下情况下，文本仍会重新构建：

- 它含有指向不存在对象的链接，或者提到了构建时还不存在的项目标识或 `[[Word:Page]]` 页面：目标现在可能已经存在；
- 它链接的对象在链接构建之后发生了变化（页面被移入回收站、被重命名或移动，工作项被移动或重新编号），它经由重命名留下的重定向到达某个页面，或者有人上传了与其链接的文件同名的更新文件；
- 自它构建以来，有项目被创建，或者有项目标识发生了变化：同一个标识现在可能指向另一个项目。因此，发生这类变化后的第一次重建会把每段文本都重新构建一遍。

在文本上次构建之前 10 分钟内发生的变化，也算作构建之后的变化，这样即使某个变化在重建读取文本时还在保存，也绝不会被漏掉。除此之外，在没有任何变化的情况下再次重建只会读取数据。要无论如何全部重建（例如链接看起来不对时），加上 `?force=true` 或 `--force`（`make rebuild-links ARGS=--force`）。

**进度**。设置卡片会显示当前的计数；中途停止的作业会显示 *Stopped after N of about M; the next run resumes there.*（已处理约 M 项中的 N 项后停止；下次运行从此处继续。）管理员可以通过 REST API 读取同样的记录：

```bash
curl -H "Authorization: Bearer $TOKEN" https://specivo.example.com/api/v1/admin/maintenance-jobs/
```

每个条目给出作业名（`embedding_backfill`、`embedding_model_drop`、`fts_reindex`、`link_rebuild`）及其范围（`instance`、`project:<id>`、`model:<id>`），还有 `state`（`running`、`done` 或 `failed`，后者带有 `error`：只含错误类型，完整错误在 worker 日志中）、`processed` 和 `total`（全实例范围的运行中，`total` 是根据数据库统计信息得出的估计值，由 `total_is_estimate` 标明）、`percent`、`started_at`、`last_batch_at` 和 `attempts`（1 加上每次续跑各计一次）。`requested_by_id` 和 `requested_by_login` 表示是谁启动了当前这次运行（包括续跑），`run_options` 表示启动方式（`restart`，链接重建还有 `force`）；由实例自行启动的运行（每小时的链接回填、升级后的回填、命令行运行），这两项都为空。请求一次运行还会向[审计日志](audit-log.md#embedding-models)写入 `maintenance_run_requested`。如果某个作业仍显示 `running`，但 `last_batch_at` 已经很久没有更新，说明它的 worker 已经丢失；再次启动它即可续跑。各作业的状态端点以 `job` 字段返回同样的记录：`.../search/reindex/status/`、`.../links/rebuild/status/`、`/api/v1/admin/embedding-models/{id}/backfill/status/`，以及正在删除的模型对应的 `/api/v1/admin/embedding-models/{id}/drop/status/`。模型的删除是一个后台任务，失败后会以逐渐加长的间隔重试；任务丢失时，其状态会显示 `stale: true`，再对该模型发一次 `DELETE` 就会重新启动（见[更换模型](semantic-search.md#changing-the-model)）。

不是管理员的项目经理可以看到项目的搜索索引和链接重建进度（`state`、`processed`、`total`、`resumable`）以及链接源数量，但看不到作业的 `cursor`、`params`、`task_id` 和启动者，也看不到有多少链接源被重建或跳过，以及各链接源的错误：这些信息涉及指向其他项目的链接，而这位项目经理未必有权查看那些项目。

向量嵌入回填失败后，会在一分钟后重试一次。在此之前，它一直持有该模型的运行锁，所以这期间该模型不会启动其他回填；只有当该作业仍是失败的那一个时，重试才会从断点继续。如果回填所用的模型产生不了向量（其文件已被删除），回填会以 `EmbeddingUnavailableError` 停止，而不是在什么都没嵌入的情况下显示完成。

## 邮件（SMTP） {#email-smtp}

配置了 SMTP 之后，Specivo 可以为[通知](../notifications/index.md)（提及、指派、评论，以及用户自己开启后的状态和字段变更）和密码重置发送邮件。不配置邮件也完全可以使用：通知只留在应用内。

```bash
# .env
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_TLS=true
SMTP_USER=notifications@example.com
SMTP_PASSWORD=...
```

关于同一个工作项的所有邮件都使用相同的主题 `[KEY-123] issue subject`，并指向同一个会话线索，所以邮件客户端会把它们归为一个会话；每封邮件的第一行说明发生了什么（“… 将此工作项指派给了你”“… 发表了评论”）。每封邮件都带有 `Message-ID`、`Date` 和 `Auto-Submitted: auto-generated`，所以不会收到外出自动回复。关于工作项的邮件还带有 `X-Specivo-Issue`、`X-Specivo-Project` 和 `X-Specivo-Event`（`assignment`、`updated`、`comment` 或 `mention`），以及按项目区分的 `List-Id`，便于设置过滤规则。

每个人收到的邮件都用其本人的语言撰写，即 **偏好设置** 中选择的语言；如果该语言不可用，则使用实例的默认语言。邮件中的时间按其所在时区显示。邮件末尾附有指向工作项或评论的链接，由 [`APP_URL`](#public-address-app_url) 生成。如果 `APP_URL` 为空，链接会被省略。如果它仍指向 `localhost`，链接也会指向那里，Specivo 会在启动时记录一条警告。

通知邮件跟随应用内的通知。提及、指派和回复在几秒内发出。评论和其他事件会等待每个人设定的延迟（默认 10 分钟，在各自的[通知设置](../notifications/settings.md)中调整），然后按工作项合并成一封邮件发出；如果对方已经读过某条通知，就不再为它发送邮件。延迟的邮件由一个每分钟运行一次的作业发送。内置的 `celery-beat` 和 `celery-worker` 容器无需任何改动就会运行它。如果你使用自己的 beat 调度器，或者 worker 不读取默认的 `celery` 队列，请确保任务 `specivo.tasks.notifications.sweep_notification_emails` 每分钟被调度一次并且有 worker 消费；否则只有即时邮件会发出。

邮件只发给能打开该工作项的人，所以私有工作项的主题绝不会传到其他人那里。通过 `@username` 被提及的人会收到一封说明此事的邮件；如果他们同时关注了该工作项或是其负责人，关于这条评论他们也只会收到这一封邮件。

`Message-ID` 以 `SMTP_FROM` 的域名结尾。要使用其他域名（例如发件地址位于共享邮件服务商的域名下时），可以单独设置：

```bash
# .env
SMTP_MESSAGE_ID_DOMAIN=specivo.example.com
```

该值必须是普通主机名（字母、数字、连字符和点）；其他任何值都会让 Specivo 拒绝启动。如果没有设置，而 `SMTP_FROM` 的域名又不是普通主机名，则使用 `APP_URL` 的主机名。

## 接收邮件 {#incoming-mail}

Specivo 也可以接收邮件。在管理员开启之前，这项功能处于关闭状态，不会存储或处理任何邮件。限制和路径在 `.env` 中设置：

```bash
# .env
MAIL_IN_STORAGE_DIR=data/mail_in
MAIL_IN_MAX_MESSAGE_MB=25
MAIL_IN_RAW_RETENTION_DAYS=30
MAIL_IN_LOG_RETENTION_DAYS=400
```

| 变量 | 含义 |
|---|---|
| `MAIL_IN_STORAGE_DIR` | 每封收到的邮件按原样保存在这里，一封邮件一个文件，只有应用可以读取。请放在数据卷上（默认的 `data/mail_in` 就在数据卷上）。 |
| `MAIL_IN_MAX_MESSAGE_MB` | 接受的最大邮件，`1` 到 `100`，默认 `25`。更大的邮件只记录其邮件头，并被拒收。 |
| `MAIL_IN_RAW_RETENTION_DAYS` | 收到的邮件保留的天数，`1` 到 `365`，默认 `30`。邮件中含有引用的文本和个人数据，因此每天运行的任务会在到期后删除它。 |
| `MAIL_IN_LOG_RETENTION_DAYS` | 邮件日志条目保留的天数，`30` 到 `3650`，默认 `400`，且不少于 `MAIL_IN_RAW_RETENTION_DAYS`。日志条目不含邮件正文（为了日志会保留主题、发件人和收件人）；Specivo 靠它识别再次发送的同一封邮件。 |

内容完全相同的邮件再次送达时，无论经由一个还是两个来源，都只存储和处理一次。内置的 `celery-beat` 运行两个任务来推进处理：`specivo.tasks.inbound_mail.sweep_inbound_messages`（每分钟：处理丢失或到了重试时间的邮件）和 `specivo.tasks.inbound_mail.purge_inbound_mail`（每天）。如果你使用自己的 beat 调度器，请调度这两个任务。

## 公开地址（APP_URL） {#public-address-app_url}

所有会离开实例的地址，Specivo 都根据 `APP_URL` 生成：邮件中的链接、[仓库集成](../integrations/repositories.md)的 webhook URL、[单点登录](single-sign-on/index.md)提供商的重定向 URI 和后端通道登出 URI，以及它的 [SCIM](single-sign-on/scim.md) 基础 URL。Specivo 绝不会从浏览器使用的地址中获取它们，因为那是客户端可以伪造的。把它设为人和其他系统访问 Specivo 所用的协议、主机和端口（非默认端口时才写），不要带 `STEALTH_PREFIX`，然后重启：

```bash
# .env
APP_URL=https://specivo.example.com
```

默认值 `http://localhost:8030` 只在运行 Specivo 的那台机器上有效。当 `APP_URL` 为空或指向本机时（`localhost` 或 `*.localhost` 名称、`127.0.0.1` 或其他回环地址、`::1`、`0.0.0.0`）：

- 显示这些 URL 供复制的页面（项目的 **设置 → 仓库**，以及单点登录提供商的 **连接** 和 **预配（SCIM）** 部分）会显示一条带有当前值的警告；
- `DEBUG=false` 时，Web 应用和后台 worker 在启动时各记录一条警告。

如果 `APP_URL` 是一个真实地址，而你是通过另一个主机名打开页面的，这些页面也会给出提示：你复制的 URL 带的是 `APP_URL` 的主机名，它未必能访问到这个实例。

## 路径前缀（STEALTH_PREFIX） {#path-prefix-stealth_prefix}

`STEALTH_PREFIX` 让整个实例在你选定的路径下提供服务，这样探测已知地址（`/login/`、`/api/v1/`、`/static/`）的扫描器什么也找不到：

```bash
# .env
STEALTH_PREFIX=/x7k2-tracker
```

它覆盖所有内容：网页及其样式表、脚本、字体和图片，API，[MCP](../ai-agents/connecting.md) 端点，仓库 webhook，单点登录和 SCIM，健康检查，[实时更新套接字](#live-updates-websockets)，可安装应用（其起始页和作用范围）以及 API 文档。按上面的设置，用户在 `https://specivo.example.com/x7k2-tracker/` 登录，智能体连接到 `https://specivo.example.com/x7k2-tracker/mcp/`。页面发出的每个链接、表单、重定向和请求都留在前缀之下，渲染后的 Markdown 中的链接（工作项引用、`[[wiki links]]` 和附件）也是如此。你在 Markdown 中自行写了路径的链接（`[spec](/issue/ACME-12/)`）同样会加上前缀；从地址栏复制的链接本来就带有前缀，会保持原样。

前缀之外的请求只会得到一个光秃秃的 `404 Not Found`，其中既不出现 Specivo，也不出现前缀。只有 `robots.txt` 和站点地图留在根路径下，而且带前缀的实例永远不会被索引（见[搜索引擎](#search-engines)）。

- **格式**。一个或多个路径段，由字母、数字、`.`、`_`、`~` 和 `-` 组成。开头的斜杠会自动补上，结尾的斜杠会被去掉。它不能以 Specivo 自己使用的路径开头（`/api`、`/static`、`/projects`、`/login` 等）；设成这样的值时 Specivo 不会启动。`APP_URL` 中不要带前缀：Specivo 会自行加上。
- **反向代理**。原样传递路径。代理把 `https://specivo.example.com/x7k2-tracker/...` 以 `/x7k2-tracker/...` 转发给 Specivo；不得去掉或改写前缀。内置 nginx 已经这样做了，并且从 `.env` 中读取同一个 `STEALTH_PREFIX`，用于其缓存、健康检查、MCP 流式传输和 WebSocket 规则。在 `.env` 中写这个值时不要带结尾的斜杠。
- **修改前缀**。修改后需要重启。书签、已安装的应用、MCP 客户端设置、仓库 webhook 以及在身份提供商（IdP）处登记的地址都还保留着旧路径，必须逐一更新。保存在 Markdown 中的链接仍然有效：Specivo 在渲染时才加上前缀。

## 搜索引擎 {#search-engines}

默认情况下，搜索引擎不会索引任何内容。每个响应都带有 `X-Robots-Tag: noindex, nofollow, noarchive`，`/robots.txt` 的内容是 `Disallow: /`，`/sitemap.xml` 返回 404。

索引需要主动开启，而且范围永远只限于没有账户的访客本来就能阅读的页面。同时满足以下所有条件时，页面才可以被索引：

1. **搜索引擎索引已开启**：勾选了 **管理 → 设置 → 匿名访问** 中的 **允许搜索引擎索引公开页面** 复选框，或者设置了 `SEARCH_ENGINE_INDEXING=true`。复选框优先于环境变量。
2. **匿名访问已开启**（同一张卡片中的开关）。
3. **项目是公开的、处于活动状态，并且已选择开放**工作项、维基或两者的匿名访问。
4. **页面无需账户即可访问**：项目列表、项目页面、项目的工作项列表、工作项页面和维基页面。

无论如何设置，以下内容始终保持 `noindex`：私有项目、未选择开放的项目、已归档的项目、私有工作项和评论、已登录访客看到的任何内容、登录和密码页面、错误页面和重定向、管理页面、JSON API 和 MCP。搜索结果页，以及带查询字符串（筛选、排序、分页）打开的任何公开页面，都以 `noindex, follow` 发送：爬虫可以沿着其中的链接继续抓取，但不索引这些页面。可索引的页面仍保留 `noarchive` 和 `Cache-Control: no-store`，并带有根据 [`APP_URL`](#public-address-app_url) 生成的 `<link rel="canonical">`；工作项和维基页面还会根据正文生成一段简短的 `<meta name="description">`。

索引生效且至少有一个项目可读时：

- **`/robots.txt`** 允许 `/projects/`、可读项目的页面（`/projects/KEY/`）和工作项（`/issue/KEY-`），禁止其余一切，并给出站点地图的地址。
- **`/sitemap.xml`** 是一个站点地图索引。它指向 `/sitemaps/projects.xml`（项目列表、项目页面和工作项列表），以及按项目划分的工作项和维基页面站点地图，每个最多 5,000 个 URL（`/sitemaps/KEY/issues-N.xml`、`/sitemaps/KEY/wiki-N.xml`）。其中只列出没有账户的访客能打开的工作项和维基页面，并附上最后修改时间。链接根据 `APP_URL` 生成，所以要先把它设为公开地址。

改动在下一次请求时生效：关闭匿名访问或索引，或者让某个项目退出，都会立即把它从 `robots.txt` 和站点地图中移除，并恢复 `noindex`。搜索引擎何时删除已经索引的页面，由它们自己的节奏决定。

设置了 `STEALTH_PREFIX` 的实例永远不会被索引：`robots.txt` 和站点地图在根路径下提供，会暴露前缀。

**让某个公开项目不被搜索引擎收录**。索引是整个实例范围的设置。要排除某个项目，同时保留它无需账户即可阅读，可以在管理设置 `robots_txt`（或 `ROBOTS_TXT`）中写入你自己的 `robots.txt`，它会替换自动生成的那份，例如：

```text
User-agent: *
Allow: /projects/$
Allow: /projects/ACME/
Allow: /issue/ACME-
Disallow: /

Sitemap: https://specivo.example.com/sitemap.xml
```

站点地图仍会列出每个可读的项目；如果介意这一点，就去掉 `Sitemap:` 这一行。

**仓库动态**。公开项目的工作项页面可以显示仓库动态：提交信息、分支名和拉取请求标题。项目一旦可被索引，搜索引擎也能抓到这些文本。请在把项目设为公开并开启索引之前想清楚。

## 搜索限流 {#search-rate-limits}

每次搜索都要在数据库中执行查询，混合搜索或语义搜索还要在服务器的 CPU 上运行[嵌入模型](#semantic-search-model)（在 `celery-embeddings` worker 中，见[搜索查询在哪里生成向量嵌入](#query-embedding)）。因此搜索按客户端地址限流，搜索页面和 REST 搜索端点（`GET /api/v1/search/`）、每一种搜索模式、有账户和没有账户的人都在限流范围内。没有账户的人用到的搜索与其他人相同，默认也是混合搜索，但范围只限于无需登录即可阅读的内容。

| 变量 | 用途 / 默认值 |
|---|---|
| `SEARCH_RATE_LIMIT_ANONYMOUS_PER_MINUTE` | 一个客户端地址在未登录状态下每分钟可执行的搜索次数。默认 `10`。 |
| `SEARCH_RATE_LIMIT_PER_MINUTE` | 一个客户端地址在已登录状态下每分钟可执行的搜索次数。默认 `60`。这个值更高，是因为同一个地址后面可能是整个办公室的人在共用。 |
| `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` | 查询的向量嵌入在 Valkey 中保留的秒数，这样重复的查询或翻到下一页结果时不必再次运行模型。默认 `300`；`0` 表示关闭缓存。 |

这两项额度相互独立，而搜索页面和 REST 端点共用它们：从一个换到另一个不会重新计数。IPv6 客户端按其 /64 前缀计数，与其他按地址的限流一致。只打开搜索页面而不搜索，不计入次数。

超出限制时，搜索页面会显示一个简短的页面，说明搜索已暂停以及何时可以重试，状态码 `429`，并带有 `Retry-After` 响应头（单位为秒）。REST API 返回 `429` 和通常的 JSON 错误，错误码为 `rate_limit_exceeded`，带有同样的响应头。其他受限流的网页也以同样的方式响应，只是措辞更笼统。

在反向代理之后，要设置 [`TRUSTED_PROXIES`](#client-addresses-behind-a-proxy)，否则所有访客共用代理的那一份额度。如果 Valkey 不可用，搜索不受限制，其他所有限流也是如此；`RATE_LIMIT_ENABLED=false` 会关闭全部限流。

## AI 报告限流 {#ai-report-rate-limits}

AI 使用图表和支出报告要汇总一个人或一个项目的全部 AI 使用情况，并换算金额，所以每个人在这方面有一份每分钟额度。共用这份额度的有：“我的 AI 使用”（其中的图表）、项目和实例的 AI 支出报告页面、报告 API（`GET /api/v1/projects/{key}/ai-usage/report/` 和 `GET /api/v1/ai-usage/report/`，JSON 和 CSV）以及 MCP 报告工具。

| 变量 | 用途 / 默认值 |
|---|---|
| `AI_REPORT_RATE_LIMIT_PER_MINUTE` | 一个人每分钟可加载的图表和报告数。默认 `30`。 |
| `AI_REPORT_RATE_LIMIT_ADMIN_PER_MINUTE` | 管理员的同一项限制，他们还要查看实例报告。默认 `120`。 |
| `AI_USAGE_CHART_CACHE_SECONDS` | “我的 AI 使用”图表数据针对同一个人和同一组筛选条件在 Valkey 中保留的秒数。新增、编辑或删除的条目会立即体现；期间变更的汇率、价格和套餐会在这段时间内体现。默认 `60`；`0` 表示关闭缓存。 |

超出限制时，页面显示限流页面，API 返回 `429` 和错误码 `rate_limit_exceeded`，两者都带有 `Retry-After`。无论请求什么，一张图表最多有 120 个点（按所显示条目的时间范围，以天、周、月、季度或年为单位）；时间范围很长却要求按天或按周分组的支出报告，会改为按周或按月分组。

## 代理之后的客户端地址 {#client-addresses-behind-a-proxy}

Specivo 在以下场合使用客户端的 IP 地址：按地址的限流（登录、单点登录、匿名读取、[搜索](#search-rate-limits)）、每个会话上显示的地址、API 密钥的 IP 允许列表，以及安全审计日志。在反向代理之后，连接来自代理。每一层代理都会把它收到请求的来源地址追加到 `X-Forwarded-For` 头中，所以客户端的地址就在这个头里。Specivo 相信什么，由两项设置决定：

- **`TRUSTED_PROXIES`**：与 Specivo 建立连接的代理的地址。只有来自这些地址的连接才可以指明客户端。来自其他任何地方的连接，无论发送什么头，其来源本身就被当作客户端。默认 `[]`：不信任任何代理。
- **`TRUSTED_PROXY_HOPS`**：Specivo 前面串联了多少层代理。客户端是 `X-Forwarded-For` 中从右往左数第这么多个的条目。它左边的所有内容都是客户端自己写的，会被忽略，所以没有人能靠发送这个头来指定自己的地址。默认 `1`。

要列出代理的确切地址，而不是整个私有网段：受信任网段中的任何主机都可以冒充任意客户端。

**这两项设置都关系到安全**。如果 `TRUSTED_PROXY_HOPS` 大于实际的代理层数，或者受信任的网段比你的代理所在范围更宽，客户端就可以把自己编造的地址写进 `X-Forwarded-For`，而 Specivo 会相信它。这样它就能绕过按地址的限流和 API 密钥的 IP 允许列表，并把任意地址写进审计日志。按地址记录的审计记录（例如从第二个地址播放录制文件）对每人每小时设有上限，所以变换地址无法刷爆审计日志，但日志中的地址有多可靠，完全取决于这两项设置。

### 内置服务栈 {#the-bundled-stack}

内置 nginx 在启动时读取同样的两项设置（它的入口脚本把它们写进配置，值无效时 nginx 会给出提示并停止）。随后它从 `X-Forwarded-For` 中取客户端地址，用于自己的访问日志，以及录制文件和 MCP 的连接数限制（参见[会议录制文件](#meeting-recordings)）。它对 `TRUSTED_PROXY_HOPS` 的处理并不是计数：nginx 从右往左跳过 `TRUSTED_PROXIES` 中的地址，取第一个它不信任的地址。只要客户端与 Specivo 之间的每一层代理都列在 `TRUSTED_PROXIES` 中，结果就与应用一致。所以外层代理也要列进去（参见[nginx 前面还有一层代理](#another-proxy-in-front-of-nginx)）。受此影响的只有连接数限制和 nginx 日志；应用自己的规则见上文。

`docker-compose.yml` 把 nginx 和 api 放在它们专用的网络 `proxy`（`10.213.47.0/29`）上，nginx 使用固定地址 `10.213.47.2`，并设置 `TRUSTED_PROXIES=["10.213.47.2/32"]`。Docker 自动分配的地址（例如 api 的地址）只从 `10.213.47.4/30` 中取，所以绝不会与 nginx 的地址冲突。这个网络上没有其他东西，api 不发布任何端口，nginx 会追加它看到的地址，所以无需改动就能正常工作。如果这个网段在你的主机上已被占用（`docker compose up` 报 "Pool overlaps" 失败），在 `.env` 中另选一个。三项要一起改，并让 nginx 的地址位于子网之内、地址范围之外：

```bash
# .env
SPECIVO_PROXY_SUBNET=10.99.0.0/29
SPECIVO_PROXY_IP_RANGE=10.99.0.4/30
SPECIVO_NGINX_IP=10.99.0.2
```

除非你自己设置，否则 `TRUSTED_PROXIES` 会跟随 `SPECIVO_NGINX_IP`。这些都要写在 `.env` 中：compose 文件不读取其他文件。

### nginx 前面还有一层代理 {#another-proxy-in-front-of-nginx}

如果有 HTTPS 终结器或 CDN 把请求转发给内置 nginx，就是两层代理串联。外层代理写入客户端的地址，nginx 再追加外层代理的地址，所以要设置：

```bash
# .env
TRUSTED_PROXY_HOPS=2
# The outer proxy's address as the bundled nginx sees it. On the same host that is the
# gateway of the proxy network, 10.213.47.4 with the default subnet.
TRUSTED_PROXIES=["10.213.47.2/32","10.213.47.4/32"]
```

只有在其他任何东西都无法直接访问已发布端口时，信任网关才是安全的：把端口绑定到回环地址（见下文），或用防火墙限制它。否则直接连接的客户端可以为连接数限制自行指定地址。

- **主机上的 nginx**（例如持有证书并转发到 `127.0.0.1:9933` 的那个）：`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 会追加客户端的地址。内置 nginx 随后追加 Docker 连接它时使用的地址，即 `proxy` 网络的网关（默认子网下为 `10.213.47.4`）。如果想让外层代理丢弃客户端发来的头，就用 `$remote_addr` 代替 `$proxy_add_x_forwarded_for`。
- **Caddy**：`reverse_proxy` 把 `X-Forwarded-For` 设为客户端的地址，并且不会传递客户端发来的头，除非你配置了 Caddy 自己的 `trusted_proxies`。
- **Traefik**：追加客户端的地址。入口点上的 `forwardedHeaders.insecure` 要保持关闭，这样客户端发来的头就不会被当成 Traefik 写的而原样传下去。
- **Cloudflare**：追加访客的地址。这时 nginx 必须只接受来自 Cloudflare 的连接（用防火墙把发布的端口限制为 Cloudflare 的地址段），因为绕过 Cloudflare 的请求可以在多出来的那个条目中写入任何内容。

**Docker 的用户态代理**。Docker 通过用户态代理转发已发布的端口时，连接是从 `proxy` 网络的网关（默认子网下为 `10.213.47.4`）到达 nginx 的，而不是从客户端。这样一来，对 nginx 和应用而言所有客户端都是同一个地址：按地址的限制和审计日志都无法区分客户端。可以按下文的方法用审计日志检查。在 Linux 上，在 `/etc/docker/daemon.json` 中关闭用户态代理（`{"userland-proxy": false}`，然后重启 Docker），让连接保留客户端的地址。如果你的 Docker 主机做不到这一点，就在前面保留一层外层代理，并按上文进行设置。

`TRUSTED_PROXY_HOPS=1` 而又存在外层代理时，每个客户端显示的都是外层代理的地址。外层代理与 Specivo 在同一台主机上时，这个地址就是 `proxy` 网络的网关，默认子网下为 `10.213.47.4`。**如果审计日志、会话列表或“上次登录”的地址只显示这一个地址，你就需要设置 `TRUSTED_PROXY_HOPS=2`**。这种状态本身是安全的，但所有人共用一个限流桶，API 密钥的 IP 允许列表无法区分客户端，审计日志也无法显示请求来自哪里。而跳数大于实际代理层数时，客户端就能自行指定地址。请准确计数。

如果外层代理是唯一的入口，就把内置 nginx 只发布在回环地址上。否则直接连接已发布端口的客户端会绕过外层代理，并能在本该由外层代理写入的条目中填入任意地址：

```bash
# .env
SPECIVO_PORT=127.0.0.1:9933
```

外层代理随后转发到 `127.0.0.1:9933`。用防火墙规则只允许外层代理访问该端口也可以。

要检查这项设置，从另一台设备登录，或者用错误的 API 密钥发送一个请求，然后打开 **管理 → 审计日志**：最新的一行必须显示那台设备的地址，而不是 `10.213.47.4`。

### 不使用内置 nginx {#without-the-bundled-nginx}

如果你自己的代理（nginx、Caddy、Traefik）直接连接 api，把 `TRUSTED_PROXIES` 设为该代理的地址，并保持 `TRUSTED_PROXY_HOPS=1`。对 nginx 而言，常见的 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 就是正确的：它会追加客户端的地址。

```bash
TRUSTED_PROXIES=["192.0.2.10/32"]
```

## 日历订阅 {#calendar-feeds}

用户可以通过一个保密的订阅地址，在日历应用中订阅自己在 Specivo 中的日期（见[日历订阅](../getting-started/calendar-feeds.md)）。订阅功能默认开启。

### 关闭或开启订阅 {#turn-feeds-off-or-on}

要在整个实例范围内关闭订阅，打开 **管理** 下的 **设置**，在 **日历订阅** 卡片中选择 **关闭** 并确认。也可以以管理员身份调用 API：

```bash
curl -X PATCH https://specivo.example.com/api/v1/admin/settings/calendar-feeds/ \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

关闭期间，每个订阅地址都返回 404，任何人都不能创建订阅或为订阅更换地址；用户仍然可以列出和吊销自己的订阅。重新开启（**开启**，或 `{"enabled": true}`）后，已有的地址恢复可用。对同一地址发送 `GET` 可以查看订阅是否开启。

每次变更都会以 `calendar_feeds_switch_changed` 记入[审计日志](audit-log.md)，包含新旧状态和有效订阅的数量。关闭订阅也可以使用管理员的 API 密钥，便于事件响应自动化；开启则需要管理员登录操作，因为它会让所有已有地址重新生效。通用的 `PATCH /api/v1/admin/settings/` 不再修改 `calendar_feeds_enabled`：它返回 422 `setting_managed_elsewhere`，并指明这个接口。

### 吊销某人的订阅 {#revoke-a-persons-feeds}

要在不停用账户的情况下让某个人的所有订阅地址失效（手机丢了，或订阅地址被贴到了不该出现的地方），打开 **管理** 下的 **用户**，选择此人，在 **日历订阅** 卡片中选择 **吊销全部日历订阅** 并确认。也可以在已登录的会话中调用：

```bash
curl -X POST https://specivo.example.com/api/v1/admin/users/42/calendar-feeds/revoke/ \
  -H "Authorization: Bearer $ADMIN_SESSION_TOKEN"
```

响应会给出吊销的订阅数量（`{"revoked": 2}`）。API 密钥会收到 403 `api_key_not_allowed`，也没有对应的 MCP 工具。这次吊销以 `calendar_feeds_revoked` 记入审计日志，包含数量，但绝不包含地址。其他人的订阅不受影响；此人之后可以新建订阅。此人的会话保持不变。

### 让某人在所有设备上退出登录 {#sign-a-person-out-everywhere}

该用哪个按钮：只有订阅地址泄露时，用 **吊销全部日历订阅**；怀疑有别人在使用这个账户时，用 **在所有设备上退出登录**。后者会一步结束此人在所有设备上的全部会话，并吊销其全部日历订阅。打开 **管理** 下的 **用户**，选择此人，在对应卡片中选择 **在所有设备上退出登录** 并确认。也可以在已登录的会话中调用：

```bash
curl -X POST https://specivo.example.com/api/v1/admin/users/42/sign-out-everywhere/ \
  -H "Authorization: Bearer $ADMIN_SESSION_TOKEN"
```

响应会给出两个数量（`{"sessions_revoked": 3, "calendar_feeds_revoked": 2}`）。此人待确认的邮箱地址变更和未使用的密码重置链接也会失效。API 密钥、密码和账户状态不会改变：如有需要，再另外重置密码或停用账户。要让自己在所有设备上退出登录，请改用你自己的会话页面。API 密钥会收到 403 `api_key_not_allowed`，也没有对应的 MCP 工具。这一操作以 `member_change` 记入审计日志，动作为 `signed_out_everywhere`，并带有两个数量。

只要 Specivo 结束某人的其他凭据，它就会自动吊销此人的订阅：管理员重置密码（在管理页面、API 或 `make reset-password` 中）、旧式密码到期、此人被迫修改密码、通过“忘记密码”邮件链接重置密码、此人的邮箱地址变更（由此人确认，或由管理员设置）、“在所有设备上退出登录”（此人自己操作、`POST /api/v1/auth/logout-all/`，或管理员操作）、停用账户，以及身份提供商删除此人（SCIM，或设为取消配置的后端通道注销）。每种情况都会在各自的审计记录中以 `calendar_feeds_revoked` 记下被吊销的订阅数。重新激活账户不会恢复其订阅：届时仍保留的订阅都会被吊销。此人主动修改自己的密码不会影响订阅。

### 代理日志中的订阅地址 {#feed-addresses-in-proxy-logs}

订阅的密钥是其 URL 路径的一部分（`/calendar/feeds/<token>.ics`，位于 `STEALTH_PREFIX` 之后）。内置 nginx 和 Specivo 自己的日志会把它截断到前 8 个字符。你放在 Specivo 前面的代理则会记录完整路径，除非你另行配置。对 nginx 而言，在访问日志中截断令牌，并把该路径的错误日志级别限制为严重错误：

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

在 Caddy（2.8 或更高版本）中，在站点块里加上 `log_skip /calendar/feeds/*`，让这些请求不进入访问日志。

## MCP 会话 {#mcp-sessions}

通过 MCP（Streamable HTTP，位于 `/mcp/`）连接的 AI 智能体（AI agent）持有一个会话，并在每个请求的 `Mcp-Session-Id` 头中标明它。Specivo 把每个会话保存在 Valkey 中，所以智能体所在的电脑休眠、网络连接中断或 Specivo 重启之后，会话都还在：智能体带着会话 id 回来时，会话照常可用。

| 变量 | 用途 |
|---|---|
| `MCP_SESSION_TTL_SECONDS` | 会话可以闲置多久而不过期。每个请求都会重新开始计时，所以使用中的会话永远不会过期。默认 `604800`（7 天）。过期之后，智能体的下一个请求会得到 HTTP 404，MCP 客户端随后会自行打开一个新会话。 |
| `MCP_SESSION_IDLE_TIMEOUT_SECONDS` | 闲置的会话在内存中保留多久。它只是释放内存：下一个请求会从 Valkey 重建会话。默认 `3600`（1 小时）。 |

只有当缓存服务器把数据保存到磁盘时，会话才能在它重启后保留。内置 Valkey 会这样做（仅追加文件）；外部 Redis 服务器没有这样做时，Specivo 会在启动时记录一条警告。没有持久化时，缓存服务器重启时处于连接状态的智能体会开启新会话。

旧版 SSE 传输（`/mcp/sse/`）不保存会话：事件流中断后，智能体会重新连接并继续工作，但它在流中断期间发送的请求会失败一次。只要智能体支持，就把它配置为使用 Streamable HTTP（`"type": "http"`，URL 以 `/mcp/` 结尾）。

### Specivo 前面的代理 {#proxies-in-front-of-specivo}

MCP 响应是流式传输的。内置 nginx 已经为此配置好。如果 Specivo 前面还有其他代理（Caddy、Traefik、负载均衡器、Cloudflare），请确保它对 `/mcp/`：

- **不缓冲响应**。nginx：`proxy_buffering off;`。Specivo 还会发送 `X-Accel-Buffering: no`，基于 nginx 的代理会遵从它。
- **允许长时间保持的响应**。智能体只要处于连接状态就会保持一个流打开，Specivo 每 15 秒在流上发送一次保活消息。读取超时至少一分钟就足够；内置 nginx 使用 `proxy_read_timeout 24h;`。
- **以 HTTP/1.1 或更高版本连接 Specivo**，并启用 keep-alive。nginx：`proxy_http_version 1.1;` 和 `proxy_set_header Connection "";`。
- **接受最大 4 MB 的请求体**。对于更大的 MCP 请求，Specivo 在读取之前就以 HTTP 413 拒绝；在检查 API 密钥之前不读取任何请求体；请求体超过 60 秒仍未传完时返回 408（最大的工具调用是导入 1 MB 的转录文本，这个上限绰绰有余）。内置 nginx 在 `/mcp/` 上设置了 `client_max_body_size 4m;`，并且和大多数代理一样，先收完整个请求体再转发请求，所以密钥检查发生在代理收到请求体之后；前面的代理可以更早地拒绝更大的请求体，但不应拒绝更小的。
- **允许每个客户端有足够多的打开连接**。内置 nginx 允许每个客户端地址打开 64 个 `/mcp/` 连接，超出后返回 HTTP 429（`limit_conn specivo_mcp 64;`）。一个智能体持有一个事件流，外加每个正在运行的工具调用一个连接，而 Specivo 最多同时运行 64 个工具调用，所以这项限制只是防止单个地址同时占着大量未传完的请求体。如果前面的代理不把客户端地址传给 nginx，所有客户端就共用代理的地址和这一项限制：在 nginx 上调高它，或者改在那个代理上按客户端限流。

智能体的事件流只在其 API 密钥可用期间保持打开：只有当前有效的密钥才能打开流；密钥被吊销或过期（或其所有者被停用）后，已打开的流会在一分钟内关闭。每次工具调用也都会检查密钥。

代理切断流并不会结束会话：智能体会重新连接并继续工作。

## 会议录制文件 {#meeting-recordings}

一场会议可以保存一个音频或视频录制文件（MP3、M4A/MP4、Ogg、WAV 或 WebM），大小上限为 `MEETING_MEDIA_MAX_SIZE_MB`（默认 500 MB）。其他附件仍限制为 50 MB。

- **内置 nginx** 只对上传路由 `/api/v1/projects/<key>/meetings/<n>/media/`（如果设置了 `STEALTH_PREFIX`，则位于它之后）把 50 MB 的请求体限制提高到固定的 2 GB 上限。它在请求体到达的同时就把它传给 Specivo，不缓冲到磁盘。Specivo 在读取请求体之前先检查调用者，并自行执行 `MEETING_MEDIA_MAX_SIZE_MB`（最大 `2000`），所以只需要在 `.env` 中修改这项限制。
- **Specivo 前面你自己的代理**（主机上的 nginx、Caddy、Traefik、负载均衡器或 CDN）必须在该路由上接受大小为 `MEETING_MEDIA_MAX_SIZE_MB` 再加 1 MB 的请求体。nginx：在针对该路由（或整个 server）的 `location` 中设置 `client_max_body_size 501m;`。Caddy 和 Traefik 默认没有请求体限制。许多 CDN 把上传限制在 100 MB；在这类 CDN 后面，要把 `MEETING_MEDIA_MAX_SIZE_MB` 设得更低。超过代理限制的上传会被代理用它自己的 `413` 页面拒绝。
- **播放和下载连接**（`.../media/stream/` 和 `.../media/download/`）按客户端地址限制：同时最多 20 个，超出返回 `429`。这里的地址是客户端的地址，由上面的代理设置决定；IPv6 客户端按 /64 网络计算，所以一台有很多地址的主机只有一份名额。整个实例同时最多可以有 200 个播放或下载连接。内置 nginx 会放弃 60 秒不读取数据的客户端（这是它的默认值，在这些路由上显式设置；每次写入都会重新计时，所以持续进行的慢速读取不会被切断）。
- **上传连接**（`.../media/`）在内置 nginx 中同样有限制：每个客户端地址同时最多 4 个（与播放一样计算，IPv6 按 /64），这样同一地址后面的第二个人也有余地；整个实例最多 200 个；再多一个返回 `429`。只计上传，删除录制文件不计。nginx 在 Specivo 检查发送者身份之前就开始计数，所以这 200 个只是兜底：真正起作用的实例级上限是下文的 `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL`（默认 20），由 Specivo 在认证之后计数。下文的每用户上传上限也同样适用。与播放一样，在 nginx 不信任的你自己的代理之后（参见[代理之后的客户端地址](#client-addresses-behind-a-proxy)），所有客户端共用一个地址，整个实例同时只能有 4 个上传。如果 Specivo 在请求体到达之前就拒绝了上传，nginx 会停止转发请求体，在发出响应后关闭连接，并在最多 10 秒内丢弃客户端仍在发送的数据（`lingering_time`，在该路由上设置）；在此之前该连接仍计入限制。不使用内置 nginx 时，Specivo 的拒绝响应带有 `Connection: close`，Specivo 发出响应后就关闭连接，而不是读完剩下的请求体。如果你自己的代理以流式方式把请求体转发给 Specivo，它也会就此停止；如果它先缓冲整个请求体（nginx 的默认行为，`proxy_request_buffering on`），则已经接收完了。
- **每用户的播放和下载**：`MEETING_MEDIA_MAX_STREAMS_PER_USER`（默认 10，`0` 关闭）限制一个用户同时打开的播放和下载响应数，不论来自哪些地址，这样一个账户就无法独占实例的 200 个连接。请求从被接受时开始计数，直到最后一个字节发出、请求失败或客户端离开；播放器的每个范围请求只在打开期间计数，`HEAD` 请求不计。再多一个会收到 `429`，代码为 `media_streams_busy`，并带有 `Retry-After: 5` 头，不写入审计日志。API 客户端应等待这么久再重试。会议页面和发言人页面上的播放器会自行重试：5 秒后重试，最多三次，播放器下方会显示一条简短提示；最后一次失败后，提示会说明其他标签页或应用中打开的录制文件太多，**重试** 按钮可以重新开始。通过 API 密钥的请求计入密钥所代表的人：此人自己的密钥，或为此人工作的智能体，都共用此人的名额，所以一个人的浏览器标签页、API 密钥和智能体加起来最多只能占这么多；不为任何人工作的智能体有自己的名额。计数保存在 Valkey 中；连不上 Valkey 时允许播放，并记录一条警告。
  响应无法靠慢速读取来占住名额。下载在前 60 秒过后，如果最近 60 秒内每秒发送不足 8 KiB，就会被结束。播放只计算 Specivo 等待播放器读取的时间，因为浏览器会预先读取，然后在播完已缓存的内容之前停止读取，而暂停的播放器什么都不读：一次等待持续 2 分钟（播放器停止读取），或者在 60 秒这样的等待中播放器每秒读取不足 8 KiB 时（播放器自上次暂停以来已读取至少 480 KiB 后，30 秒或更长的等待算作暂停，而不是慢速读取），播放响应就会被结束。无论速度多快，两者都在 6 小时后结束。Specivo 会重置连接，丢弃仍在排队等待读取的内容。内置 nginx 在把已经从 Specivo 收到的内容（最多几 MB）转发完之后关闭自己这一端：停止读取的客户端会被 nginx 的 60 秒发送超时断开，涓流式读取的客户端也只能多保持这么一会儿连接。Specivo 会立即释放名额，并在 `INFO` 级别记录两行：`Ended a file response`，附带原因（`too_slow`、`stalled` 或 `too_long`），以及 `Reset the connection of an answer cut on purpose`。这两行都无需告警。其他任何未完成的响应也以同样方式重置，uvicorn 仍会在 `ERROR` 级别记录（`ASGI callable returned without completing response.`）。审计日志中不写入任何内容。以这种方式被断开连接的浏览器播放器，在需要更多数据时会用范围请求重新获取，并从停止处继续，播放不会中断；下载管理器也一样。短的范围请求从不受影响。内置 nginx 还会关闭读取方暂停了 60 秒的连接。重置需要镜像中 uvicorn 的选项 `--http specivo.core.http_protocol:AbortingHttpToolsProtocol`；如果你自己运行 uvicorn 而不带这个选项，连接要等读取方取走排队的内容后才会关闭。
- **单个文件之外的限制**，每项都可以用 `0` 关闭，并且都在录制文件保存之前拒绝，磁盘上不留任何内容：
    - `MEETING_MEDIA_PROJECT_QUOTA_GB`（默认 20）限制一个项目所有会议的录制文件总量，包括上传者无法打开的会议。会超出配额的上传会收到 `413`，代码为 `media_quota_exceeded`（单个文件超过 `MEETING_MEDIA_MAX_SIZE_MB` 时仍为 `media_too_large`）。替换会议的录制文件时，旧文件按已释放计算。调低配额不会删除任何内容，只会拒绝新的上传。
    - `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS`（默认 2）限制一个用户同时进行的录制文件上传数：再多一个会收到 `429` `media_uploads_busy`，并带有 `Retry-After` 头。代表某人工作的智能体计入此人的名额，所以此人自己的密钥、浏览器和智能体共用这两个上传名额。计数保存在 Valkey 中；连不上 Valkey 时允许上传，并记录一条警告。
    - `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL`（默认 20）限制整个实例同时进行的录制文件上传数。上传只有在通过认证、被允许上传到该会议并且没有超出其用户自己的上限之后才占用名额，所以没有有效凭据的请求永远不会占用名额。再多一个会收到同样的 `429` `media_uploads_busy`，并带有 `Retry-After: 30`；与上面一样，连不上 Valkey 时允许上传。内置 nginx 还把上传限制为每个客户端地址 4 个打开的连接、整个实例 200 个；这 200 个是在登录之前计数的兜底，所以这项设置要保持在 200 以下。你自己放在 Specivo 前面的代理也可以有自己的上限，同样要高于这一项。
    - `MEETING_MEDIA_MIN_FREE_GB`（默认 2）让附件目录所在的卷保留这么多可用空间。Specivo 在上传前检查一次，按客户端声明的大小计算（没有声明时按允许的最大上传 `MEETING_MEDIA_MAX_SIZE_MB` 计算），之后每写入 1 MB 检查一次，文件全部到达后再检查一次：会使剩余空间低于该值的上传会收到 `507` `insufficient_storage`，已写入的部分文件会被删除。附件与 PostgreSQL 共用一个卷时，要把它设得远高于零，这样磁盘写满也不会让数据库停下来。这里的大小按二进制计算：1 GB 为 1024³ 字节。
- **上传速度**：上传在第一分钟之后，每 60 秒内必须至少带来 8 KiB/s 的数据，最多可暂停 60 秒，并且必须在按 256 KiB/s 传完其大小所需的时间内结束（大小按声明值计算，没有声明时按 `MEETING_MEDIA_MAX_SIZE_MB` 计算），但至少总有 10 分钟：默认 500 MB 时约为 33 分钟。更慢的上传会收到 `408` `request_timeout`，已写入的部分文件会被删除，其上传名额也会释放。崩溃的 worker 遗留的部分文件，在大约 2 小时 45 分钟未被改动后，会由一个每小时运行的作业删除。该作业用自己的时钟比较文件的修改时间：API 和媒体 worker 运行在不同主机上并共用附件卷时，要保持它们的时钟同步（NTP）。
- **播放和下载**有各自的路由：`/api/v1/projects/<key>/meetings/<n>/media/stream/` 通过 HTTP 范围请求播放录制文件，所以可以跳到任意位置；`.../media/download/` 用于下载。凡是可以打开该会议的人都能使用这两个路由，访问会记入[审计日志](audit-log.md#meeting-recordings)。通用的附件路由（`/api/v1/attachments/<id>/...`）绝不会提供录制文件。内置 nginx 原样传递 `Range`，不缓冲也不缓存，并且在这两个路由上每个客户端地址最多允许 20 个打开的连接（超出返回 `429`）。代理默认会传递 `Range` 头；不要去掉它，也不要缓存这些响应。nginx 按与它建立连接的地址统计连接数：在你自己的代理之后，或者由 Docker 的用户态代理发布 nginx 端口时，所有客户端共用一个地址；如果有很多人同时播放录制文件，就调高 `nginx/default.conf` 中的 `limit_conn`。
- **保留期**：项目经理可以设置 `meeting_media_retention_days`（项目设置，`PATCH /api/v1/projects/<key>/`）。worker 每天一次，删除该项目中举行时间（以结束时间为准，没有则以开始时间为准）早于这个天数的会议的录制文件。转录文本会保留。`0`（默认）表示保留录制文件。如果录制文件上传到一场本身已超过保留期的会议，它会在下一次运行时被删除。
- **客户端**：通过浏览器会话上传录制文件时要发送 `X-CSRF-Token` 头，Specivo 自己的页面就是这样做的；没有这个头时，上传会立即被拒绝并返回 `403`，Specivo 也绝不会在请求体中查找 `csrf_token` 表单字段。使用 API 密钥时两者都不需要。

### 录制文件元数据（ffprobe） {#recording-metadata}

每次上传之后，Specivo 会在后台用 `ffprobe`（FFmpeg 的一部分）读取录制文件的真实时长、容器格式和编解码器。之后会议页面会显示录制文件有多长、当前的浏览器能否播放，以及转录文本是否超出了录制文件的结尾。在探测运行之前，元数据处于 **等待中** 状态。

- **内置**：`celery-media` 使用标签以 `-media` 结尾的镜像，其中包含 Debian 的 `ffmpeg` 软件包，用来提供 `ffprobe`。
- **隔离**：ffprobe 解析的是用户上传的文件，所以它只在 `celery-media` 容器中运行：
    - 没有 `.env`，没有数据库 URL，也没有 `SECRET_KEY`；
    - 它唯一的网络是 `media`，只能访问 Valkey，别的都访问不到（没有数据库，没有互联网）；
    - 它在 Valkey 中以自己的用户 `specivo-media` 登录（密码为 `MEDIA_VALKEY_PASSWORD`），该用户只能使用 `media` 队列和 `media:*` 键。它读不到会话、令牌和缓存，改不了消息的去向，也不能给其他 worker 排入任务：它把每个结果留在 `media:result:<task>` 下，主 worker 最多读取其中 64 KiB，并在保存任何内容之前先做校验。结果在一小时后过期。剩余风险：被攻陷的媒体 worker 仍然可以通过自己的键占满 Valkey 的内存，直到这些键过期；Valkey 内存警告（`/health/` 中的 `redis_memory`、`VALKEY_MEMORY_WARN_MB`）能反映出这种情况；
    - 它只能看到录制文件（`attachments/meeting-media`），而且是只读的，看不到数据目录中的其他任何文件；
    - 只读的根文件系统，没有任何 Linux capability，uid 10001，并有 CPU、内存和进程数限制（`MEDIA_WORKER_CPUS`、`MEDIA_WORKER_MEMORY`）；
    - worker 进程不可转储，所以 ffprobe 虽然以同一用户运行，也无法通过 `/proc` 读取它的环境变量（Valkey 密码）或内存。在无法设置这一点的环境中，worker 不会启动，任何工具都不会运行；
    - worker 进程自身一次只处理一个任务（`--pool=solo`），它是容器的 PID 1：被劫持的 ffprobe 既杀不掉它，也无法让它停止；ffprobe 遗留的任何进程，即使在其进程组之外，也会在运行结束后被杀掉。

    每次 ffprobe 运行还有自己的限制，在启动前用 `prlimit` 设置：`FFPROBE_TIMEOUT_SECONDS` 秒的实际耗时（超时后其进程组被杀掉）、CPU 秒数、`MEDIA_TOOL_MEMORY_MB` 的内存、1 MiB 的输出、64 个打开的文件，并且不生成 core dump。它只启用允许的媒体类型对应的解复用器（不支持会打开其他文件的播放列表或 concat 列表），并使用干净的环境变量。离开 worker 的只有固定的失败代码，绝不包含 ffprobe 自己的消息；它返回的元数据中没有自由文本：流类型、容器、编解码器和 profile 名称都来自固定列表，版本号符合一个简短的模式，其余都是有界的数值。任何其他形式的结果，主 worker 一律拒绝。

    **沙箱**：ffprobe 运行在由内核强制执行的沙箱中，解码器漏洞无法关闭它：

    - worker 打开录制文件，把已打开的文件交给 ffprobe；ffprobe 不接收任何文件名；
    - **Landlock** 只允许 ffprobe 按路径打开它的系统库（`/usr` 之类）和它自己的可执行文件：打不开其他录制文件，也打不开 `/proc` 或 `/tmp`。它不能以写入方式打开任何文件，也不能创建、重命名或删除文件；它唯一能写的输出，是 worker 交给它的标准输出和标准错误；
    - **seccomp** 拒绝套接字、`ptrace`、读写其他进程的内存、`io_uring`、以写入方式打开任何文件、修改文件的大小、权限、所有者、时间或扩展属性、向 ffprobe 自身以外的任何进程发送信号、监视目录（`inotify`、`fanotify`），以及 ffprobe 从不需要的内核接口（匿名内存文件、密钥环、BPF、`userfaultfd`、性能计数器、命名空间和挂载）。

    这需要启用了 Landlock 的 Linux 5.13 或更高版本（2022 年以来的大多数发行版；用 `cat /sys/kernel/security/lsm` 检查其中是否有 `landlock`）、seccomp 配置允许 Landlock 调用的容器运行时（当前的 Docker 版本都允许；不允许时 worker 的启动日志行会说明），以及能读取已打开文件的 ffprobe 6.0 或更高版本（`-media` 镜像带有 FFmpeg 7.1、`prlimit` 和 libseccomp）。`docker compose logs celery-media` 中的启动日志行还会写明内核的 Landlock 版本：从版本 3（Linux 6.2）起 Landlock 自己就会拒绝截断文件，从版本 4（6.7）起拒绝 TCP，从版本 6（6.12）起拒绝向沙箱外发送信号；在更旧的内核上，这三项都由 seccomp 负责。缺少任何一部分时，什么都不会运行：worker 在启动时记录 "ffprobe cannot be sandboxed here (…)"，元数据显示为 **不可用**，并带有 `sandbox_unavailable`；与其他可能自行消失的失败一样，它会被重试（见下文的 **重试**）。`MEDIA_ALLOW_UNSANDBOXED=true` 允许 ffprobe 在无法启用沙箱的主机上不经沙箱运行；它只用于开发机（macOS），绝不能用于服务器，Linux 上的 `celery-media` worker 会忽略它。

    **剩余风险**：ffprobe 只能通过已打开的文件看到它正在探测的那个录制文件，但 `celery-media` worker 进程本身仍以只读方式挂载着所有录制文件。沙箱内的解码器漏洞无法访问它们。被探测文件自身的元数据能带出的内容与以前相同：数值（时长、码率、大小、时间），每次探测大约一千比特，只有该文件所属会议的读者能看到，而他们本来就可以下载这个录制文件。
- **`MEDIA_VALKEY_PASSWORD`**：由 `make configure` 生成。内置 Valkey 每次启动时都用它创建 `specivo-media` 用户；在 `.env` 中设置之前，Compose 会报 "MEDIA_VALKEY_PASSWORD is not set" 并停止。
- **自己的 Valkey**：`REDIS_URL` 指向服务栈之外的服务器时，要按 `docker-compose.yml` 中的规则（`user specivo-media` 那一行）在该服务器上创建这个用户，设置 `MEDIA_REDIS_URL=redis://specivo-media:<password>@<host>:6379/0`，并在 `docker-compose.override.yml` 中把 `celery-media` 接入一个能访问该服务器的网络。
- **不使用 Docker**：从发行版安装 FFmpeg（`apt install ffmpeg`、`dnf install ffmpeg`、`brew install ffmpeg`），或者设置 `FFPROBE_PATH`。最好的做法是为媒体队列单独运行一个 worker：以无特权用户运行，访问不到你的数据库和互联网；环境变量中只有 `REDIS_URL`（对应一个类似 `specivo-media` 的 Valkey 用户）、`SPECIVO_MEDIA_WORKER=1` 和上面那些变量；对录制文件目录（`MEDIA_INPUT_DIR`，默认 `data/attachments/meeting-media`）有读取权限；启动命令为 `celery -A specivo.tasks worker --queues=media --pool=solo --without-gossip --without-mingle --without-heartbeat`。小规模部署也可以改在主 worker 中运行探测：设置 `MEDIA_QUEUE=celery` 和 `MEDIA_ALLOW_UNISOLATED=true`，并用 `-media` 镜像运行 `celery-worker`（使用 Docker 时，只有这个镜像包含 ffprobe）。这样不需要 ACL 用户，但 ffprobe 会与你的数据库凭据和密钥运行在一起；没有设置 `MEDIA_ALLOW_UNISOLATED` 时，该 worker 会拒绝执行，元数据显示为 **不可用**。
- **没有 ffprobe**（未安装，或 `FFPROBE_PATH` 指向不存在的位置）：录制文件照常上传和播放；它们的元数据为 **不可用**，不会删除任何内容。
- **检查**：管理控制台有一张 **媒体元数据** 卡片，显示媒体 worker 上报的 ffprobe 版本（它在启动时和每小时上报一次；上报结果三小时后过期）；如果 worker 没有找到 ffprobe，或者没有任何 worker 上报过，卡片上会有相应说明。`docker compose logs celery-media` 会显示同样的一行（"Media tools: ffprobe ..."）。只有在有媒体 worker 上报过的情况下，探测任务才会入队，这样它们就不会堆积在一个没人读取的队列里：在此之前，录制文件一直处于等待中状态。
- **重试**：一个每小时运行的作业会把丢失的探测（消息代理或 worker 曾经宕机）以及因可能自行消失的原因而失败的探测（文件缺失、超时、没有 ffprobe）在六小时后重新入队，最多尝试五次；之后录制文件显示为 `failed`，并带有 `gave_up`。升级之前保存的录制文件也由同一个作业探测。
- **重新探测**：修复了原因之后（安装了 ffprobe、修好了挂载、启动了媒体 worker），已放弃的录制文件和发现 ffprobe 不可用的录制文件不会自动重新探测。这时管理控制台上的 **媒体元数据** 卡片会显示它们的数量和一个 **重新探测** 按钮；在主机上也可以运行 `make reprobe-media`（在运行中的 `api` 容器内：`docker compose exec api python -m specivo.cli.reprobe_media`；`--count` 只统计数量）。两者都会选取所有 `failed: gave_up` 和所有 `unavailable` 的录制文件，绝不包括其他失败（也不包括曾使 ffprobe 崩溃的录制文件），重置其尝试次数并把探测排入队列：立即排入 100 个，之后每小时运行的作业每小时最多排入 100 个，并有自己的重试，所以积压很多时需要几个小时。已经处于等待中的录制文件不受影响。对单场会议，管理员可以在会议详情中（**元数据**）看到录制文件的元数据状态；状态为失败或不可用时（不论原因，包括 `unreadable` 和 `ffprobe_crashed`）会显示 **重新探测**。如果 ffprobe 再次发现文件无法读取，上传的文件会被删除，与上传时一样。曾使 ffprobe 崩溃的录制文件在探测成功之前一直仅限下载；探测成功后，它又能在页面内播放，审计日志会记录 `meeting_media_download_only_lifted`。管理 API 提供同样的操作（`POST /api/v1/admin/meeting-media/reprobe/`、`POST /api/v1/admin/meeting-media/{meeting_id}/reprobe/`）。每个请求都以 `meeting_media_reprobe_requested` 记入审计。

### 无法读取的上传文件会被删除 {#rejected-recordings}

如果 ffprobe 读取上传的文件后，判定它不是带声音的录制文件，Specivo 会立即删除该文件。会议会显示 `media_rejected` 及其原因，转录文本会保留：

- `unreadable`：ffprobe 报告数据无效：文件损坏、被截断，或者根本不是媒体文件（比如一个命名为 `.mp3`、通过了类型检查的文本文件）；
- `no_media_streams`：容器中既没有音频也没有视频；
- `no_audio_stream`：没有声音的视频。保存会议是为了记录说过的话，转录也需要音频，所以无声视频不予保留。

这次删除会以 `meeting_media_rejected` 记入审计，包含会议、文件 id、原因，以及 Specivo 自己对文件开头若干字节的检查结果（`main_side`：这些字节看起来同样不像可接受的媒体类型时为 `agree`，看起来像时为 `disagree`）。这项检查只作记录，不会推翻判定结果。文件名绝不会写入日志。要替换文件，重新上传即可（必要时先转换格式）。

除此之外，没有其他情况会删除上传的文件：没有 ffprobe 或媒体 worker、超时、ffprobe 因触及限制被杀掉或崩溃、无法打开文件（权限问题），或者以任何其他方式失败但并未判定数据无效时，文件都会保留并可以播放。可能自行消失的失败会重试；崩溃不会重试，这样一个专门用来让解析器崩溃的文件就不会被一遍又一遍地解析。让 ffprobe 崩溃的文件会保留，但对任何人（包括管理员）都永远不会播放：它只能被下载（类型为 `application/octet-stream`），会议页面会说明原因。再次上传相同的字节（按 SHA-256 比较）时，不论上传到哪个项目的哪场会议，从上传起就仅限下载，不等它自己的探测运行。上传者看到的是通常的提示，看不到另一个文件的任何细节（它的项目、会议或上传者），不过在探测运行之前就仅限下载的录制文件，确实表明相同的字节曾在实例的某处让 ffprobe 崩溃。审计日志会记录 `meeting_media_download_only_inherited`。这项检查要求原文件仍然存在：原文件被删除或替换后，相同的字节在自己的探测等待期间又可以播放。与所有仅限下载的录制文件一样，这个副本只有在对它的探测成功后才能再次在页面内播放。

**已接受的风险**：判定来自媒体 worker，而它解析的是不可信的文件。通过解码器漏洞被劫持的媒体 worker，可以把交给它的录制文件（新上传的文件和失败探测的重试）说成无法读取，从而让它们被删除。**数量异常**会让这种情况显现出来：整个实例一小时内出现超过 10 次拒绝时，会记录一条警告，管理控制台的 **媒体元数据** 卡片会显示 "Unusual number of rejected recordings"（被拒绝的录制文件数量异常）。请保留数据目录的备份。

### 按原样播放上传的文件 {#playing-uploads}

Specivo 按上传时的原样播放录制文件。提供下载时，使用上传时嗅探出的内容类型（只有允许的媒体类型才会播放；其他一律作为下载），并带有 `nosniff`、沙箱化的 Content-Security-Policy 和 `Cross-Origin-Resource-Policy: same-origin`。这意味着：

- 精心构造的文件可以针对播放者电脑上浏览器媒体解码器的漏洞。
- 录制文件可能带有个人元数据，例如位置、设备或所有者姓名，而每个读者都能下载它。
- Specivo 的文件响应头能阻止文件在本站点上作为网页运行，但保护不了解码器。

如果你无法为某个项目的读者担保，就只让你信任的人向它上传录制文件，或者在上传之前先转换录制文件。**管理 → 设置 → 会议录制文件** 中也有同样的说明。

## 实时更新（WebSocket） {#live-updates-websockets}

已登录的页面会与 Specivo 保持一个 WebSocket 连接，所以通知铃铛、看板和工作项页面会在你查看时自动更新。这个套接字位于 `/ws/`，如果设置了 `STEALTH_PREFIX`，则位于它之后（`https://specivo.example.com/x7k2-tracker/ws/`）。连接之前，页面先通过一个普通请求向 `/api/v1/realtime/ticket/` 申请一张短期票据，所以除了正常的登录之外不涉及任何额外的认证。匿名访客不会打开套接字。

内置 nginx 已经为此配置好。不需要额外的容器或服务。

### 你自己的反向代理 {#your-own-reverse-proxy}

如果 Specivo 前面有 Caddy、Traefik、负载均衡器、CDN 或你自己的 nginx（位于内置 nginx 之前，或者取代它），请确保它对 `/ws/`：

- **允许连接升级为 WebSocket**。nginx 需要 `proxy_http_version 1.1;`，并传递 `Upgrade` 和 `Connection` 头（见下面的示例）。Caddy 的 `reverse_proxy` 和 Traefik 无需额外设置就会传递升级请求。在负载均衡器或 CDN 上，检查 WebSocket 是否已开启。
- **让空闲连接保持打开的时间远超过 25 秒**。Specivo 每 25 秒在每个套接字上发送一条消息，浏览器会断开静默了 60 秒的连接。空闲超时或读取超时设为 60 秒或更长即可；内置 nginx 使用 120 秒。大多数代理的默认值是 60 秒或更长。
- **按浏览器发送的原样传递 `Host` 头，或者保证 `APP_URL` 正确**。只有当打开套接字的页面来自本实例时，Specivo 才接受该套接字：浏览器的 `Origin` 必须是 [`APP_URL`](#public-address-app_url) 中的地址，或者其主机和端口与 Specivo 收到的 `Host` 头一致。代理改写了 `Host`（例如改成 `localhost:9933`），而 `APP_URL` 又保持默认值时，每个套接字都会以 `403` 失败。把 `APP_URL` 设为人们实际使用的地址是最简单的解决办法。
- **指明客户端**。每个地址的未认证套接字数量限制使用的是客户端地址，所以要像其他限流一样设置 [`TRUSTED_PROXIES` 和 `TRUSTED_PROXY_HOPS`](#client-addresses-behind-a-proxy)。否则代理后面的所有人共用一项限制。
- **不缓冲**。nginx：`proxy_buffering off;`。

对 nginx 而言，在内置服务栈前面使用类似下面的配置块（如果使用了前缀，把它加到路径中）：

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

要从命令行检查代理，以你自己的地址作为来源请求一次升级。`101 Switching Protocols` 表示套接字可以通过。`403` 表示 Specivo 拒绝了它：来源检查没有通过（见上文的 `APP_URL`），或者路径在 `STEALTH_PREFIX` 之外。`400`、`404`、`502` 或一个普通页面，表示代理没有把升级请求传下去：

```bash
curl -si --http1.1 -o /dev/null -w '%{http_code}\n' --max-time 3 \
  -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
  -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -H 'Origin: https://specivo.example.com' \
  https://specivo.example.com/ws/
```

在浏览器中，开发者工具的 **Network → WS** 下会显示这个套接字。

### WebSocket 被屏蔽时 {#when-websockets-are-blocked}

没有 WebSocket，Specivo 仍然完全可用。连续五次尝试失败后，页面会暂停尝试一段时间：这期间通知铃铛每分钟检查一次新通知，看板和工作项页面的行为与有实时更新之前相同（刷新页面才能看到其他人的改动）。套接字断开期间，带有实时内容的页面会显示“实时更新已暂停。正在重新连接……”。页面每分钟重试一次套接字，一旦连上就切换回来。

要彻底关闭实时更新（例如在排查代理问题期间）：

```bash
# .env
REALTIME_ENABLED=false
```

此后页面不再申请票据，也不打开套接字，通知铃铛每分钟检查一次。

### 多个 API 进程 {#several-api-processes}

实时事件经由 Valkey 到达每个 API 进程，所以用 `--workers` 运行 uvicorn，或者在负载均衡器后面运行多个 `api` 容器，都不需要额外配置，也不需要粘性会话：票据保存在 Valkey 中，所以票据请求和套接字可以落到不同的进程上。

如果你不使用镜像而是自己启动 uvicorn，请像镜像那样传入 `--ws-max-size 65536`，这样超过 64 KB 的帧在读入内存之前就会被拒绝。

### 限制 {#limits}

全部是可选项；默认值适合大多数部署。

| 变量 | 用途 / 默认值 |
|---|---|
| `REALTIME_ENABLED` | 通过 WebSocket 的实时更新。默认 `true`。设为 `false` 时，票据端点返回 `404`，不接受任何套接字，页面改为轮询。 |
| `REALTIME_MAX_CONNECTIONS` | 一个 API 进程接受的套接字数。默认 `1000`。超出的会被关闭，浏览器稍后重试。 |
| `REALTIME_MAX_CONNECTIONS_PER_USER` | 每个人的套接字数（每个打开的标签页一个）。默认 `10`；再打开一个时，会关闭此人最早的那个套接字，对应的标签页退回到轮询。 |
| `REALTIME_MAX_UNAUTHENTICATED_PER_IP` | 一个客户端地址可以持有的、尚未用票据完成登录的套接字数。默认 `20`。 |
| `REALTIME_MAX_SUBSCRIPTIONS` | 一个套接字可以同时关注的项目和工作项数量。默认 `50`。 |
| `REALTIME_MAX_MESSAGE_BYTES` | 浏览器可以发送的最大消息。默认 `4096`。 |
| `REALTIME_INBOUND_MESSAGES` / `REALTIME_INBOUND_WINDOW_SECONDS` | 浏览器在每个时间窗口内可以发送的消息数。默认每 `10` 秒 `20` 条。 |
| `REALTIME_SEND_QUEUE_SIZE` | 为一个慢速浏览器排队等待的消息数，超出后关闭其套接字（它会重新连接并补上进度）。默认 `100`。 |
| `REALTIME_TICKET_RATE_LIMIT_PER_MINUTE` | 每人每分钟可申请的票据数。默认 `30`。 |
| `REALTIME_HEARTBEAT_SECONDS` | 保持套接字存活的消息之间间隔的秒数。默认 `25`。它要远小于代理的空闲超时，并且小于 60。 |
| `REALTIME_GRANT_TTL_SECONDS` | 套接字重新检查其用户是否仍可查看所关注内容的最高频率。默认 `300`。成员和角色的变更无论如何都会立即生效。 |
| `REALTIME_GRANT_REFRESH_CONCURRENCY` | 一个进程同时执行的这类重新检查的数量。默认 `8`。 |

## 仓库集成与 webhook {#repository-integrations-and-webhooks}

[仓库集成](../integrations/repositories.md)在 `APP_URL` 后接 `/hooks/...` 的地址上（如果设置了 `STEALTH_PREFIX`，则位于它之后）接收来自 GitHub、GitLab、Gitea 和 Forgejo 的 webhook，所以 `APP_URL` 必须是代码托管平台能访问到的地址。仓库集成和[外发 webhook](../integrations/webhooks.md) 的工作都在后台容器中完成（`celery-worker`，并由 `celery-beat` 补上遗漏的部分）：这些容器停止期间，收到的投递以 *Accepted* 状态等待，外发的投递以 *Pending* 状态等待，容器恢复运行后两者都会被处理。

| 变量 | 用途 / 默认值 |
|---|---|
| `GIT_HOOK_MAX_BODY_BYTES` | 仓库集成接受的最大 webhook 请求体；更大的返回 413。默认 `5242880`（5 MB），最小 `1024`。 |
| `GIT_HOOK_RATE_LIMIT_PER_MINUTE` | 一个仓库集成每分钟可接收的 webhook 请求数，超出后 Specivo 返回 429。默认 `120`。 |
| `GIT_HOOK_UNKNOWN_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可以向不匹配任何集成的 hook URL 发送的请求数，或者签名错误的请求数。默认 `30`。 |
| `HERMES_EVENT_MAX_BODY_BYTES` | [Hermes 接收器](../ai-agents/hermes-events.md)接受的最大事件请求体；更大的返回 413。默认 `1048576`（1 MB），最小 `1024`。 |
| `HERMES_EVENT_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可发送的 Hermes 事件数，超出后 Specivo 返回 429。默认 `600`。 |
| `SPEECH_WEBHOOK_MAX_BODY_BYTES` | [语音服务](../integrations/speech-service.md)接收端接受的最大事件请求体；更大的请求返回 413。默认 `262144`（256 KB），至少 `1024`。 |
| `SPEECH_WEBHOOK_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可发送的语音服务事件数，超出后 Specivo 返回 429。默认 `600`。 |
| `SPEECH_REQUEST_TIMEOUT_SECONDS` | Specivo 等待语音服务响应的秒数。默认 `30`。 |
| `SPEECH_TRANSFER_TIMEOUT_SECONDS` | 向语音服务上传或从语音服务下载时等待数据的秒数。默认 `600`。 |
| `SPEECH_ALLOW_LOOPBACK` | 允许使用回环地址（`127.0.0.1`、`::1`）上的语音服务。默认 `false`：在容器内，回环地址就是 Specivo 自己。用于开发时在容器之外运行的实例。 |
| `AI_USAGE_INGEST_RATE_LIMIT_PER_MINUTE` | 一个账户每分钟可以向 [AI 使用接收 API](../ai-agents/reporting-ai-usage.md) 发送的批次数，超出后 Specivo 返回 429。默认 `60`。 |
| `WEBHOOK_TIMEOUT` | 外发 webhook 在请求的每个步骤（连接、发送、读取响应）上可花费的秒数。默认 `30`；一次完整的尝试总会在 60 秒后被中断。 |

外发 webhook 的投递日志把成功和失败的投递保留 30 天。每小时的清理任务每次删除 1,000 条更早的记录，直到删完或已运行满一分钟为止，这足以应付每小时几十万次投递；更大的积压会在之后的几次运行中逐步清完。等待中的投递永远不会被删除。

## 单点登录：重新登录的途径 {#single-sign-on-getting-back-in}

身份提供商在 **管理 → 单点登录** 中配置，登录页面的设置在 **管理 → 设置 → 认证** 中。这些设置可以隐藏密码表单、让登录页面直接跳转到某一个提供商，以及限制只有管理员才能使用密码登录。但它们都不会把管理员锁在外面：

- 密码表单被隐藏时，登录页面仍会显示一个小小的 **使用本地账户登录** 链接。它打开 `/login/?local=1`，这个地址总是显示表单，绝不重定向。
- 如果身份提供商不可用，登录页面上的错误提示会链接到同一个表单。
- 如果 SSO 设置本身有误（提供商配置损坏、所有管理员都被拒绝），打开下面的环境开关。在你再次关闭它之前，它会覆盖上述全部三项设置：

  ```bash
  # .env
  SSO_FORCE_LOCAL_LOGIN=true
  ```

  ```bash
  docker compose up -d   # recreates the containers with the new value
  ```

  开关打开期间，Specivo 会在启动时记录一条警告。修好设置后，删掉这一行，并再次重建容器。
- 如果没有任何管理员知道密码，可以在主机上用 `make reset-password login=... password=...` 设置一个，或者用 `make create-admin login=... email=... password=...` 创建一个新的管理员。

| 变量 | 用途 / 默认值 |
|---|---|
| `SSO_FORCE_LOCAL_LOGIN` | 应急开关：总是显示密码表单，绝不把登录页面重定向到提供商，并允许每个用户使用密码登录。默认 `false`。 |
| `SSO_IDP_RECHECK_MINUTES` | 续期 SSO 会话时，向身份提供商询问此人是否仍可登录的最高频率（按会话计）。默认：访问令牌的有效期，即 `ACCESS_TOKEN_EXPIRE_MINUTES`（15）。`0` 表示每次续期都询问。见[会话检查](single-sign-on/index.md#the-session-check)。 |

其他 SSO 变量列在[单点登录](single-sign-on/index.md#settings-in-the-environment)中。

## 导入的密码 {#imported-passwords}

只有在你从其他系统导入账户、并让它们沿用原密码时，这些设置才有意义。导入包可以带上旧的密码哈希（见[从其他追踪系统导入](importing.md)）。另见[编写密码哈希插件](password-hasher-plugins.md)。

| 变量 | 用途 / 默认值 |
|---|---|
| `LEGACY_PASSWORD_ALGORITHMS` | 允许用于登录的导入密码格式，例如 `["redmine_sha1"]`。默认 `[]`：都不允许。 |
| `LEGACY_PASSWORD_HASHES_EXPIRE_AT` | 过了这个时间点，所有导入的密码都不再有效，相关用户需要通过密码找回来登录，例如 `2027-03-31T00:00:00Z`。默认不设置。 |
| `PASSWORD_HASHERS` | 额外的哈希器类，以点分路径给出，例如 `["acme_hashers.AcmeTrackerMd5"]`。 |
| `INSTALLED_PLUGINS` | 插件，以点分路径给出；插件可以提供密码哈希器。 |

## 汇率数据源 {#exchange-rate-feed}

| 变量 | 含义 |
|---|---|
| `EXCHANGE_RATE_FEED_ALLOW_PRIVATE_NETWORKS` | 允许可选的每日汇率抓取访问回环地址和私有地址，用于内网中自托管的 Frankfurter。默认 `false`：只允许公网地址。链路本地地址和云元数据地址无论如何都会被拒绝。见[汇率](exchange-rates.md#fetch-the-ecb-rates-automatically-optional)。 |
| `EXCHANGE_RATE_FEED_ALLOW_UNRESOLVED_VIA_PROXY` | 在代理之后，允许抓取使用一个在本服务器上无法解析的数据源主机（名称只能通过代理解析）。这时无法在本机检查它的地址，所以**必须由你的代理对私有网段和链路本地网段执行出站规则**。默认 `false`：拒绝这样的主机。 |

抓取本身由管理员在 **管理 → 汇率** 中开启；它会遵循 `HTTPS_PROXY` 和 `NO_PROXY`。

## 语义搜索模型 {#semantic-search-model}

混合搜索和语义搜索按语义匹配，这需要一个嵌入模型。Specivo 在你自己的 CPU 上运行模型 `multilingual-e5-small`（约 487 MB，384 维向量，支持约 100 种语言）。它不包含在 Docker 镜像中，也不会自动下载。你需要在服务栈运行的状态下下载一次：

```bash
docker compose exec api python -m specivo.cli.download_model   # or: make download-model
```

模型保存到 `SPECIVO_DATA_DIR/models`，每个文件都会与公布的校验和比对。见[语义搜索与向量嵌入](semantic-search.md#turn-it-on)。

没有哪项设置用来开启它：只要模型文件在 `SPECIVO_DATA_DIR/models` 中，它就是开启的。没有这些文件时，关键词搜索和其他一切功能照常工作，混合搜索的表现与关键词搜索相同。只支持这个内置的本地模型：没有托管的嵌入服务商，没有自带密钥（BYOK）选项，也无法切换到其他模型（见[更换模型](semantic-search.md#changing-the-model)）。

向量嵌入以半精度向量存储，每个模型有自己的分区和自己的向量索引；维度不超过 4,000 的模型可以建立索引，删除模型时会在后台删除它的向量，不会锁住搜索。被替换（已停用）的模型会在宽限期之后自动删除；见[更换模型](semantic-search.md#changing-the-model)。另见[向量索引](semantic-search.md#vector-index)。

| 变量 | 用途 / 默认值 |
|---|---|
| `EMBEDDING_ONNX_THREADS` | 模型可使用的 CPU 线程数。默认 `2`；`0` 表示使用所有核心。 |
| `EMBEDDING_WORKER_CONCURRENCY` | `celery-embeddings` 容器中的进程数。默认 `1`；每个进程各自加载一份模型。 |
| `EMBEDDING_RETIRED_DROP_AFTER_DAYS` | 被替换（已停用）的嵌入模型及其向量保留的天数，以便你切换回去，到期后由每晚的任务删除。默认 `7`；`0` 表示一直保留，直到你自己删除。 |
| `EMBEDDING_QUEUE` | 向量嵌入作业使用的 Celery 队列。默认 `embeddings`，由 `celery-embeddings` 读取；设为 `celery` 则改在 `celery-worker` 中运行。 |
| `SEARCH_QUERY_EMBEDDER` | 搜索查询在哪里生成向量嵌入：`worker`（默认），由读取 `EMBEDDING_QUEUE` 的 worker 完成，所以 `api` 永远不加载模型；`local`，在每个 `api` 进程中完成，用于没有 Celery worker 的部署。见[搜索查询在哪里生成向量嵌入](#query-embedding)。 |
| `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` | 搜索等待 worker 返回查询向量嵌入的秒数，超时后退回到关键词匹配。默认 `3`（最大 `10`）。 |
| `SEARCH_INDEX_COMMENTS` | 为评论建立搜索索引。默认 `true`。 |
| `SEARCH_MIN_COMMENT_LENGTH` | 短于这个字符数的评论不建立索引。默认 `20`。 |
| `SEARCH_EXCLUDE_BOT_COMMENTS` | 跳过通过 API 密钥或由服务账户发表的评论。默认 `true`。 |
| `SEARCH_HNSW_EF_SEARCH` | 每次向量索引扫描时 pgvector 候选列表的大小（`hnsw.ef_search`，10 到 1000）。值越高，找到真正最近匹配的可靠性越高，速度也略慢。默认 `100`。 |
| `SEARCH_SEMANTIC_OVERFETCH` | 每需要一条结果，就从向量索引中读取这么多个最近的分块，之后再剔除读者无权查看的结果（1 到 50）。默认 `4`。见[向量索引](semantic-search.md#vector-index)。 |
| `VECTOR_INDEX_BUILD_MEMORY` | 构建模型向量索引时使用的内存（`maintenance_work_mem`），范围从 `64MB` 到 `2047GB`，写法如 `512MB` 或 `1GB`。默认 `256MB`。使用并行 worker 时，它必须能放进数据库容器的 `/dev/shm`（`DB_SHM_SIZE`），否则构建会失败。见[构建索引](semantic-search.md#building-the-index)。 |
| `VECTOR_INDEX_BUILD_PARALLEL_WORKERS` | 向量索引构建可使用的额外进程数（`max_parallel_maintenance_workers`，0 到 64）。默认 `0`。并行 worker 要求数据库容器中的 `/dev/shm` 大于构建内存：先调高 `DB_SHM_SIZE`。 |
| `DB_SHM_SIZE` | 内置 `db` 容器的共享内存（`shm_size`），供并行索引构建和并行查询使用。默认 `1g`。 |
| `SEARCH_SEMANTIC_MIN_SIMILARITY` | 分块要算作语义匹配所需的最小余弦相似度（-1 到 1）；在混合搜索中，它只作用于仅凭语义找到的匹配。默认不设置，此时使用模型自身的最小值（`multilingual-e5-small` 为 `0.82`）；`-1` 表示关闭。见[最小相似度](semantic-search.md#minimum-similarity)。 |

### 搜索查询在哪里生成向量嵌入 {#query-embedding}

混合搜索或语义搜索会用同一个模型把查询转换成向量。`api` 不会为此加载模型，也不需要模型文件：`celery-embeddings` worker 本来就为建立索引而持有模型，查询的向量嵌入也由它生成，再通过 Valkey 把向量送回。网络上没有新增任何监听端口，`api` 容器的内存占用也保持在不含模型时的水平（约 300 MB）。在最近 `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` 秒内出现过的查询直接由缓存应答，不会到达 worker。只有查询的前 1,000 个字符会用于生成向量嵌入。

worker 在它自己的数据库中查找模型，并使用与被比较向量相同的模型和前缀为查询生成向量嵌入（`multilingual-e5-small` 的前缀是 `query: `）；只有当向量来自该模型时，`api` 才会使用它。如果 worker 没有在 `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` 秒内应答（它已停止、正忙、启动后仍在加载模型，或者它那边缺少模型文件），这次搜索会退回到关键词匹配，`api` 日志会记录一次：`No embeddings worker answers search query embeddings ...`、`The embeddings worker did not answer a search query embedding within ...` 或 `The embeddings worker gave no vector for a search query (...)`。搜索等待 worker 期间，只要条件允许，就会把数据库连接还给连接池：前提是这是一个读取请求（页面或 API 的 `GET`、只读的 MCP 工具），并且其事务没有任何要写入的内容。匿名访客的搜索在一个保存点内运行，会一直占着连接，所以它最多等待一秒（如果超时设置更短，则以超时为准）；其他无法归还连接的请求也是如此。

**搜索文本会经过 Valkey**。每个请求和应答都用 `SECRET_KEY` 派生的密钥加密并认证，所以查询文本不会以明文保存在 Valkey 或它的仅追加文件中；没有 `SECRET_KEY` 的 Valkey 客户端既读不到查询，也无法应答查询。因此 `api` 和 `celery-embeddings` 必须使用相同的 `SECRET_KEY`（内置的 compose 文件把 `.env` 中的那个同时交给两者）。要像内置服务栈那样，让 Valkey 只能从 compose 网络访问：内置服务栈不发布任何 Valkey 端口。使用外部服务器（`REDIS_URL`）时，请使用 `rediss://`（TLS），并选一个没有被其他应用或其他 Specivo 实例使用的数据库编号。`api` 和 worker 会把请求的截止时间与各自的时钟比较，所以部署在多台主机上时，要保持时钟同步。

只读取嵌入队列的 worker（`celery-embeddings`）在启动时加载模型，加载完成后开始应答。设置 `EMBEDDING_QUEUE=celery` 时，通用的 `celery-worker` 会读取向量嵌入作业，同时也应答查询；这时它的每个进程会在第一次遇到查询或向量嵌入作业时加载模型，所以要为每个 `celery-worker` 进程预留一份模型的内存。只有 `prefork`（默认）和 `solo` 两种 Celery 进程池会应答查询；用其他进程池启动的 worker 会记录一条警告，搜索退回到关键词匹配。

完全没有 Celery 时（用于开发的单进程），设置 `SEARCH_QUERY_EMBEDDER=local`：每个 `api` 进程会在第一次语义搜索时加载自己的一份模型，与 0.19.0 之前的行为相同。

模型的用途、现有内容如何建立索引、如何检查它是否正常工作，以及故障排查，见[语义搜索与向量嵌入](semantic-search.md)。离线主机见[离线部署](air-gapped.md#semantic-search-offline)。
