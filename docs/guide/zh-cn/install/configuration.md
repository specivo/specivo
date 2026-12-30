---
description: 介绍如何配置 Specivo，包括 .env 文件、关键环境变量、外部数据库与 Redis、数据目录、SMTP、反向代理与实时更新（WebSocket）以及嵌入模型。
---

# 配置 {#configuration}

Specivo 通过环境变量配置。Docker 部署栈只读取仓库根目录下的一个文件：`.env`。其中三个密钥必填：`SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`；其余设置都有合理的默认值，需要时再覆盖。

## `.env` 文件 {#the-env-file}

`.env` 保存所有设置和密钥：端口、镜像版本、数据目录、注册模式、数据库和缓存的密码，以及 `SECRET_KEY`。只用一个文件是有原因的：Docker Compose 从 `.env` 读取 `docker-compose.yml` 中的 `${...}` 值，并把同一个文件传给各个容器，除此之外不读取任何其他文件。写在其他文件里的值（例如早期版本使用的 `.env.local`）不会到达容器。请把 `.env` 当作机密对待：不要纳入版本控制（仓库的 `.gitignore` 已经排除了它），并与数据库一起备份。

从示例文件开始，填入 `SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`：

```bash
cp .env.example .env
```

也可以让辅助脚本生成整个文件，并自动生成高强度的密钥：

```bash
make configure          # or: python scripts/configure.py
```

如果 `.env` 中已有 `SECRET_KEY`，再次运行 `make configure` 会保留它。密码也是如此，唯一的例外见[密钥与密码](#secrets-secret_key)。

!!! note "用同一个用户运行 `configure.py` 和 Docker Compose"
    `configure.py` 创建的 `.env` 只有属主可读写（权限 `0600`）。Docker Compose 以运行它的用户身份读取该文件，所以 `configure.py` 和 `docker compose` 要用同一个用户运行，或者都用 `sudo` 运行。如果文件由一个用户创建，却由另一个用户启动部署栈，`docker compose` 就读不到它；这时用 `sudo chown <user> .env` 修改属主，不要放宽权限。

修改任一文件后，用下面的命令使其生效：

```bash
docker compose up -d
```

## 关键变量 {#key-variables}

| 变量 | 用途 / 默认值 |
|---|---|
| `COMPOSE_PROJECT_NAME` | 隔离一个实例（容器、网络、数据卷），这样可以在一台主机上运行多个实例。默认 `specivo`。 |
| `SPECIVO_PORT` | nginx 的对外端口。默认 `9933`。 |
| `SPECIVO_DATA_DIR` | 持久化数据目录：数据库文件、日志、附件、主题。默认 `./specivo-data`。 |
| `SPECIVO_VERSION` | 镜像标签：`latest`，或固定的发布版本，例如 `0.12.0`。 |
| `SPECIVO_IMAGE` | 镜像的拉取来源。默认 `specivo/specivo`（Docker Hub）。设为 `ghcr.io/specivo/specivo` 可从 GitHub Container Registry 拉取同一镜像，例如在 Docker Hub 被屏蔽的环境中。 |
| `SPECIVO_MEDIA_IMAGE` | `celery-media` 使用的完整镜像引用。默认使用应用的镜像仓库和版本，并在标签后追加 `-media`。 |
| `POSTGRES_PASSWORD` | 使用内置 `db` 服务时**必填**。内置 PostgreSQL 的密码，应为随机值，只能包含字母、数字和 `-._~`。Compose 用它拼出 `DATABASE_URL`，缺少时会报错并停止。见[密钥与密码](#secrets-secret_key)。 |
| `POSTGRES_DB` / `POSTGRES_USER` | 内置 Postgres 的数据库名和用户名。默认 `specivo`。 |
| `SPECIVO_PG_IMAGE` | 内置 PostgreSQL 的镜像，它决定数据库的主版本。默认 `pgvector/pgvector:pg19`；也支持 `pgvector/pgvector:pg18`。请在首次启动前选定，见 [PostgreSQL 版本](#postgresql-version)。 |
| `DATABASE_URL` | 默认不设置：Compose 会拼出 `postgresql+asyncpg://<user>:<POSTGRES_PASSWORD>@db:5432/<db>`。要使用自己的数据库就设置它；此时以它为准，也不再需要 `POSTGRES_PASSWORD`。 |
| `VALKEY_PASSWORD` | **必填**。内置 Valkey 的密码：服务器带着它启动，并拒绝没有密码的客户端。字符规则与 `POSTGRES_PASSWORD` 相同。 |
| `REDIS_URL` | 默认不设置：Compose 会拼出 `redis://:<VALKEY_PASSWORD>@valkey:6379/0`，即内置的 Valkey。要使用外部的 Redis 兼容服务器就设置它；此时以它为准。本指南中提到的 Valkey，指的都是 `REDIS_URL` 中的服务器。 |
| `APP_URL` | Specivo 的公开地址，例如 `https://specivo.example.com`。邮件中的链接、仓库 Webhook URL 和[单点登录（SSO）](single-sign-on/index.md)的地址都由它生成。见[公开地址（`APP_URL`）](#public-address-app_url)。 |
| `STEALTH_PREFIX` | 一个保密的路径，整个实例都在该路径下提供服务，例如 `/x7k2-tracker`。默认不设置。见[路径前缀（`STEALTH_PREFIX`）](#path-prefix-stealth_prefix)。 |
| `SECRET_KEY` | **必填**。用于签名会话和令牌，并派生出加密已存储机密的密钥。应为至少 32 字节的唯一随机值，写在 `.env` 中。缺少时 Docker Compose 会报错并停止，Specivo 也拒绝占位值和已公开的密钥。见[密钥与密码](#secrets-secret_key)。 |
| `DEBUG` | 生产环境为 `false`。 |
| `REGISTRATION_MODE` | `open` 允许任何人自行注册。要求凭邀请加入时请使用封闭模式。 |
| `CAPTCHA_ENABLED` | 在注册表单上启用验证码。 |
| `SEARCH_ENGINE_INDEXING` | 允许搜索引擎索引无需账户即可阅读的页面。默认 `false`。**管理 → 设置 → 匿名访问** 中的复选框会覆盖它。见[搜索引擎](#search-engines)。 |
| `ROBOTS_TXT` | 固定的 `robots.txt`，用来替换 Specivo 自己提供的那份。默认不设置。管理设置 `robots_txt` 会覆盖它。见[搜索引擎](#search-engines)。 |
| `CORS_ORIGINS` | 允许携带已登录用户的 Cookie 调用 API 的其他浏览器来源，例如 `["https://tools.example.com"]`。默认为空：Specivo 自己的页面无需配置。只列出你信任的来源。 |
| `AUDIT_LOG_RETENTION_MONTHS` | [安全审计日志](audit-log.md)在当前月份之前保留的整月数；更早的月份每天清除一次。默认 `12`。`0` 表示全部保留。 |
| `MEETING_MEDIA_MAX_SIZE_MB` | 一场会议可保存的音频或视频录制文件的最大大小，单位 MB。默认 `500`，最大 `2000`。超过大小的上传会以 `413` 被拒绝，磁盘上不留任何内容。其他附件仍受各自的 50 MB 限制。如果 Specivo 前面有你自己的代理，它在媒体路由上的请求体限制至少要有这么大，见[会议录制文件](#meeting-recordings)。录制文件保留多久是项目设置 `meeting_media_retention_days`。 |
| `MEETING_MEDIA_PROJECT_QUOTA_GB` | 一个项目所有会议的录制文件总大小，单位 GB。默认 `20`；`0` 表示不设配额。会导致超出配额的上传以 `413`（`media_quota_exceeded`）被拒绝。见[会议录制文件](#meeting-recordings)。 |
| `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS` | 一个用户可同时进行的录制文件上传数。默认 `2`；`0` 表示不设上限。超出的上传以 `429`（`media_uploads_busy`）被拒绝。代表某人操作的 AI 智能体（AI agent）计入该人的额度。 |
| `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL` | 整个实例可同时进行的录制文件上传数，只在上传者已登录且有权上传之后才计数。默认 `20`；`0` 表示不设上限。超出的上传以 `429`（`media_uploads_busy`）和 `Retry-After: 30` 被拒绝。见[会议录制文件](#meeting-recordings)。 |
| `MEETING_MEDIA_MAX_STREAMS_PER_USER` | 一个用户可同时打开的录制文件播放和下载响应数。默认 `10`；`0` 表示不设上限。超出的请求以 `429`（`media_streams_busy`）和 `Retry-After: 5` 被拒绝。代表某人操作的智能体计入该人的额度。见[会议录制文件](#meeting-recordings)。 |
| `MEETING_MEDIA_MIN_FREE_GB` | 录制文件上传后，附件所在卷要保留的可用空间，单位 GB。默认 `2`；`0` 关闭此检查。会导致可用空间低于该值的上传以 `507`（`insufficient_storage`）被拒绝。 |
| `FFPROBE_PATH` | 用于读取[录制文件元数据](#recording-metadata)的 ffprobe 可执行文件。默认：`PATH` 中的 `ffprobe`（媒体镜像已内置）。路径不存在时，元数据功能关闭。 |
| `FFPROBE_TIMEOUT_SECONDS` | 一次探测最多运行多少秒，超时即被终止。默认 `30`。 |
| `MEDIA_TOOL_MEMORY_MB` | 一次 ffprobe 运行可使用的地址空间，单位 MiB。默认 `1024`。 |
| `MEDIA_VALKEY_PASSWORD` | `specivo-media` 的密码，它是隔离的媒体 worker 使用的 Valkey 用户。必填；`make configure` 会生成它。见[录制文件元数据](#recording-metadata)。 |
| `MEDIA_QUEUE` | 媒体工具任务使用的 Celery 队列。默认 `media`，由 `celery-media` 读取。如果自行管理的 worker 上装有 ffprobe，设为 `celery` 并配合 `MEDIA_ALLOW_UNISOLATED=true`，探测任务会交给 `celery-worker`。 |
| `MEDIA_ALLOW_UNISOLATED` | 允许隔离的媒体 worker 之外的 worker 运行 ffprobe。默认 `false`。 |
| `MEDIA_ALLOW_UNSANDBOXED` | 在无法启用沙箱（Landlock、seccomp、prlimit）的主机上，允许 ffprobe 不带沙箱运行。默认 `false`；仅用于开发机。见[录制文件元数据](#recording-metadata)。 |
| `EXTERNAL_IMAGE_COPY_QUOTA_MB` | Specivo 复制的所有来自其他站点的图片的总大小（[外部图片](external-images.md#copy-images-into-specivo)的 **复制到 Specivo** 模式）。默认 `1024`。会导致超出配额的图片不会被保存，一天后再重试。每张图片还受 `ATTACHMENT_MAX_SIZE_MB` 限制。 |
| `EXTERNAL_IMAGE_COPY_BATCH` | 每分钟交给 worker 下载的来自其他站点的图片数（复制模式），取值 1 到 100。默认 `10`。新图片地址的接收速度比这更慢，所以复制任务不会挤占邮件和通知。 |
| `ATTACHMENT_FILE_SWEEP` | 每晚的附件清理（02:40 UTC）如何处理附件目录中没有任何附件记录指向、且存在超过一天的文件：`delete` 把它们移到附件目录内的 `.sweep-trash/<YYYY-MM-DD>/`；`dry_run` 只把每个文件记入日志（路径、大小、修改时间），不做任何改动；`off` 不处理。默认 `delete`。所属工作项（Issue）、页面、评论或会议已不存在的记录在任何模式下都会被删除；它们的文件随后成为无记录文件，和其他文件一样由这次清理处理。附件目录必须只属于一个 Specivo 实例：绝不要让两个实例共用。见[附件清理回收站](#attachment-sweep-trash)。 |
| `ATTACHMENT_SWEEP_TRASH_DAYS` | 清理回收站中的日期文件夹保留多少天，之后被清理任务永久删除。默认 `14`。`0` 表示在同一次运行中直接删除文件，无法找回。旧文件夹只在 `delete` 模式下、且当晚刹车机制没有中止清理时才会被清除。 |
| `ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT` / `ATTACHMENT_FILE_SWEEP_MIN_FILES` / `ATTACHMENT_FILE_SWEEP_MAX_FILES` | 上述清理的刹车机制。出现以下情况时，它不移动任何文件，并记录一条带数量的 `ERROR` 日志：数据库中没有任何附件记录；磁盘上没有任何文件与记录匹配；要清理的文件超过 `MAX_FILES` 个（默认 `1000`）；或者要清理的文件超过 `MIN_FILES` 个（默认 `25`）且占附件文件的比例超过 `MAX_SHARE_PERCENT`（默认 `10`；缩略图不计入）。它能拦住数据库为空、连错数据库以及大范围不匹配的情况，但拦不住小范围的不匹配，例如用几天前的转储恢复的数据库：这种情况下保护你的是回收站。在 `dry_run` 模式下，日志会列出这些文件（最多 2000 行），然后说明刹车机制是否会中止这次运行。 |
| `WIKI_TRASH_RETENTION_DAYS` | 已删除的维基（Wiki）页面在[维基回收站](../wiki/history-linking.md#delete-and-restore)中保留多少天，之后 worker 会把它连同历史记录、评论和附件永久删除，每天执行一次。默认 `90`。`0` 表示回收站永久保留。 |
| `NOTIFICATION_RETENTION_DAYS` | 已读或已完成的[通知](../notifications/index.md#how-long-notifications-are-kept)在最后一次事件之后多少天被删除，每天执行一次。未读通知的保留时间是它的两倍。默认 `90`。`0` 表示全部保留。 |
| `AGENT_ACTIVITY_RETENTION_DAYS` | ai-usage reporter 发送的[工作活动](../ai-agents/reporting-ai-usage.md#work-activity)保留多少天，按其 UTC 日期计算；更早的记录每天删除一次，接收接口也会拒绝这么旧的记录（`expired`）。使用条目、费用、测得的时间和智能体会话会保留：较旧的会话不再显示文件、行数、测试和工作时间线，并在下次重建时失去其子智能体行。每次删除了记录的运行都会以 `agent_activity_purged` 记入审计。默认 `400`，这本来也是接收接口接受的最早日期。`0` 表示全部保留；否则至少为 `30`（设为 1 到 29 时 Specivo 不会启动）。 |
| `CONVERSATION_RETENTION_CHAT_MONTHS` / `CONVERSATION_RETENTION_EMAIL_MONTHS` / `CONVERSATION_RETENTION_MEETING_MONTHS` | 群聊、邮件对话和会议转录稿的文本在当前月份之前保留多少个整月；更早的月份每天清理一次，永久删除。默认分别为 `24`、`36` 和 `0`（`0` 表示全部保留）。见[对话保留多久](#conversation-retention)。 |
| `CREDENTIAL_AUDIT_RETENTION_MONTHS` | 凭据审计记录在当前月份之前保留的整月数：凭据代理为智能体签发的每一份访问外部系统（GitHub、GitLab）的短期凭据，以及每一次吊销，都记录在其中。更早的行每天删除一次；凭据本身不受影响。计算方式与 `AUDIT_LOG_RETENTION_MONTHS` 相同（按 UTC）：设为 `24` 时，在 2026 年 12 月 18 日，保留的最早日期是 2024 年 12 月 1 日。每次删除了记录的运行都会以 `credential_audit_purged` 记入审计。默认 `24`。`0` 表示全部保留；除此之外的最小值 `1` 仍会保留当前月份和它之前的一整个月。 |
| `SEARCH_IMPRESSIONS_ENABLED` | 搜索是否保存展示记录：对已登录的人或智能体的每次搜索（网页、REST、MCP），保存返回的那一页结果的引用、排名和得分，以及用于排序的嵌入模型，记录在该搜索的 `search_query` 审计行的 id 之下（查询文本只保存在这一审计行中）。不保存标题、摘要和查询文本。私有项目不保存，除非其项目设置 `search_impressions` 为 `true`；公开项目保存，除非该设置为 `false`。只有离线回放（`make eval-search`）和智能体的[证据链](../ai-agents/capabilities.md#how-this-was-written-the-evidence-trail)（一次搜索返回了哪些工作项、智能体随后读了哪些）会读取这些记录。默认 `true`；`false` 表示不保存。 |
| `SEARCH_IMPRESSION_RETENTION_DAYS` | 搜索展示记录保留多少天；更早的行每天删除一次，每次删除了记录的运行都会以 `search_impressions_purged` 记入审计。查询文本留在审计日志中，受 `AUDIT_LOG_RETENTION_MONTHS` 约束。默认 `90`，取值 `1` 到 `730`：没有“全部保留”的选项，因为展示记录反映了每个人搜索过什么。这个值与 `AUDIT_LOG_RETENTION_MONTHS` 中较短的一个，也决定了智能体的证据链能回溯多远。 |
| `TRUSTED_PROXIES` | 允许在 `X-Forwarded-For` 中指明客户端的反向代理地址，格式为地址或网段的 JSON 列表。默认 `[]`（连接的来源地址就是客户端）；内置部署栈将其设为内置 nginx 的地址 `["10.213.47.2/32"]`。见[代理之后的客户端地址](#client-addresses-behind-a-proxy)。 |
| `TRUSTED_PROXY_HOPS` | Specivo 前面串联了几层代理。默认 `1`。 |
| `REALTIME_ENABLED` | 浏览器通过 `/ws/` 上的 WebSocket 获得实时更新。默认 `true`。如果你有自己的反向代理，必须让它放行。见[实时更新（WebSocket）](#live-updates-websockets)。 |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_TLS` / `SMTP_USER` / `SMTP_PASSWORD` | 发送邮件（可选）。 |
| `SMTP_MESSAGE_ID_DOMAIN` | 外发邮件的 `Message-ID` 和 `List-Id` 中使用的域名：必须是普通主机名，例如 `mail.example.com`；其他任何值都会使 Specivo 无法启动。默认：`SMTP_FROM` 的域名。 |
| `MARKDOWN_RENDER_DEADLINE_SECONDS` | 一个 Markdown 字段（描述、评论、维基页面）渲染时最多可用的 CPU 秒数，超过则改为显示纯文本。实际耗时也不得超过该值的 4 倍。这是兜底措施：渲染会很慢的文本在渲染前就会被拦下。它按 CPU 时间计算，所以主机繁忙不会触发它。默认 `2`，并按 `MARKDOWN_RENDER_SPEED_FACTOR` 缩放；在性能好的机器上，实际中最大的页面也用不到半秒。见[大小和复杂度限制](../reference/markdown.md#size-and-complexity-limits)。 |
| `MARKDOWN_RENDER_REQUEST_BUDGET_SECONDS` | 一个页面或一次 API 响应中所有 Markdown 字段（描述及其评论和历史记录）合计可用的 CPU 秒数。用完之后，其余字段显示为纯文本。默认 `5`，并按 `MARKDOWN_RENDER_SPEED_FACTOR` 缩放。 |
| `MARKDOWN_RENDER_SPEED_FACTOR` | 上面两项设置是针对当前性能好的机器定的。Specivo 会测量本主机渲染 Markdown 慢多少倍，每个进程在首次使用时测一次（以 INFO 级别记录为 "Markdown render speed factor"），并把两个限制都乘以这个系数（介于 1 和 20 之间），这样在较慢或低功耗的硬件上大页面仍能渲染。设置固定值可以覆盖测量结果，例如设为 `1` 关闭缩放。默认：实测值。 |

## 密钥与密码（`SECRET_KEY` 和各服务密码） {#secrets-secret_key}

`SECRET_KEY` 是 Specivo 启动时唯一不可缺少的值。它没有默认值：`.env` 中没有它时，`docker compose` 会报 "SECRET_KEY is not set" 并停止；如果密钥短于 32 字节、是占位值或是源代码中公开过的密钥，应用本身也拒绝启动。生成一个并写入 `.env`：

```bash
# .env
SECRET_KEY=<the output of the command below>
```

```bash
python3 -c "import secrets; print(secrets.token_hex(64))"
```

!!! warning "保管好密钥，不要在运行中的实例上更换"
    这个密钥用于签名登录令牌；Specivo 加密存储的机密（单点登录的客户端密钥，以及保存在单点登录会话上的 ID 令牌）也是用它派生出的密钥加密的。更换密钥会让所有人退出登录，还会让这些已存储的机密无法读取：Specivo 不会报错，但提供商列表会显示 **无法读取，请重新输入**，你需要逐个打开提供商，重新输入客户端密钥。数据已被擦除并屏蔽的人员，如果在已连接的群聊中发言，会重新被记录。请把密钥与数据库一起备份，见[备份与恢复](backup-restore.md#what-depends-on-secret_key)。

### 数据库和缓存密码 {#database-and-cache-passwords}

内置的 PostgreSQL 和 Valkey 同样没有预设密码。`.env` 中没有它们时，Compose 会报 "POSTGRES_PASSWORD is not set" 或 "VALKEY_PASSWORD is not set" 并停止；如果 `DATABASE_URL` 或 `REDIS_URL` 指向内置的 `db` 或 `valkey` 服务，却没有密码、使用了 `specivo` 这类已公开的密码，或者密码短于 16 个字符，Specivo 也拒绝启动。`make configure` 会生成这两个密码。手动生成：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

只使用字母、数字和 `-._~`：密码会不经编码直接写进 URL。之后 Compose 用它们拼出 `DATABASE_URL` 和 `REDIS_URL`。你自己设置的 URL 优先于拼出的 URL，所以使用自己的数据库或缓存服务器时，请参阅[外部数据库和 Redis](#external-database-and-redis)。

- **Valkey** 每次启动时都会读取密码。密码不出现在任何命令行中：容器把它写入只有 `valkey` 用户可读的配置文件（文件在容器内部，绝不在挂载的数据卷上），再把该文件交给服务器，因此 `ps` 和 `docker inspect` 显示的命令中只有变量名。密码的值在容器的环境变量中，任何有 Docker 访问权限的人都能读到，就像能读到 `SECRET_KEY` 一样。健康检查通过环境变量传递密码。修改 `VALKEY_PASSWORD` 只需要运行 `docker compose up -d`。Valkey 只保存临时数据。
- **PostgreSQL** 只在首次创建数据目录（`<SPECIVO_DATA_DIR>/postgresql`）时应用 `POSTGRES_PASSWORD`。之后再改 `.env` 中的值不会改变数据库中的密码，应用会因 "password authentication failed" 而失败。因此，`make configure` 只在该目录为空或不存在时生成新密码，之后保留 `.env` 中的密码。要在运行中的实例上修改密码，先在数据库内设置：

    ```bash
    docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
    \getenv role POSTGRES_USER
    \getenv pw POSTGRES_PASSWORD
    SET log_min_error_statement = panic;
    SET log_statement = 'none';
    ALTER ROLE :"role" PASSWORD :'pw';
    SQL
    ```

    先把新值写入 `.env`，用 `docker compose up -d --wait db` 重建数据库容器，然后运行上面的命令，最后再运行一次 `docker compose up -d`。`psql` 通过容器内的本地套接字登录，所以不需要旧密码。
- **已有数据目录，但密码未知。** 如果 `make configure` 在数据目录中发现了数据库，而 `.env` 中没有高强度的 `POSTGRES_PASSWORD`，它不会写入密码（新密码与数据库不匹配），而是提示你自行设置。弱密码或已公开的密码（例如早期版本的 `specivo`）只有在你确认后才会保留（而且在你更换之前，Specivo 不会用它启动）；在没有终端的情况下运行则会报错停止。

!!! warning "检查注册设置"
    同时检查 `REGISTRATION_MODE`。设为 `open` 时，任何能访问该 URL 的人都可以创建账户。私有部署请改用封闭模式，通过邀请添加成员。

### 外部系统凭据 {#external-system-credentials}

向凭据代理注册系统时，`config` 中每个公开文本值不要超过 2,048 个字符。更大的公开设置请使用结构化数据。凭据通过只写字段 `secrets` 发送，每个值最多 8 KiB。

## 外部数据库和 Redis {#external-database-and-redis}

内置的 `db` 和 `valkey` 服务用起来方便，但不是必需的。要改用自己的服务器或托管服务，把 URL 指向它们即可。你设置的 URL 优先于 Compose 用 `POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD` 拼出的 URL，所以使用自己的数据库时不需要 `POSTGRES_PASSWORD`：

```bash
# .env
DATABASE_URL=postgresql://specivo:pass@db.example.com:5432/specivo?sslmode=verify-full
PGSSLROOTCERT=/run/specivo/db-ca.crt
REDIS_URL=redis://:pass@cache.example.com:6379/0
```

Specivo 通过 asyncpg 连接数据库，所以托管服务给出的普通 `postgresql://` 或 `postgres://` URL 会按 `postgresql+asyncpg://` 使用。密码中如果含有字母、数字和 `-._~` 以外的字符，写入 URL 时要做百分号编码（`@` 写作 `%40`，`/` 写作 `%2F`）。只有当 URL 指向内置的 `db` 或 `valkey` 主机时，Specivo 才检查密码强度。

切换之前，先对新数据库运行[数据库检查](#database-check)：它会告诉你 Specivo 能否使用该数据库，不能的话需要改什么。

### Valkey 内存 {#valkey-memory}

Valkey 保存任务队列、速率限制计数器和审计节流的计数，所以它运行时不设内存上限，也不设淘汰策略：淘汰键会丢失排队中的任务和计数器。在你自己的服务器上也要保持这样（`maxmemory-policy noeviction`）。Specivo 改为监控内存：

| 变量 | 说明 |
|---|---|
| `VALKEY_MEMORY_WARN_MB` | Valkey 内存阈值，单位 MiB。超过后，健康检查（`/health/`）报告 `redis_memory: high` 和 `status: degraded`，worker 每 5 分钟记录一条警告。如果服务器自己设有 `maxmemory`，且它的 80% 低于该值，则以这 80% 为准。默认 `512`；`0` 表示只按服务器的 `maxmemory` 判断。 |

内存偏高时健康检查仍返回 HTTP 200，所以不会触发任何重启。需要告警的话，从主机轮询 `/health/`（内置 nginx 只对私有网络应答该地址），在 `redis_memory` 持续为 `high` 时告警；或者监控 worker 日志中的 `past the warning threshold`。

### 关闭内置服务 {#turning-the-bundled-services-off}

使用自己的数据库时，不要让内置的 `db` 启动。否则它会在没有密码的情况下与你的数据库并行启动，拒绝创建数据库，并不断循环重启（`docker compose up --wait` 也会报告它不健康）。不要编辑 `docker-compose.yml`，每次升级都会替换它。把下面的内容写进它旁边的 `docker-compose.override.yml`，Compose 会自动读取该文件：

```yaml
# docker-compose.override.yml
services:
  db:
    profiles: [bundled-db]
  # valkey:                      # also with your own Redis or Valkey server
  #   profiles: [bundled-valkey]
```

带有 profile 的服务在该 profile 未启用时不会启动，而 `api` 容器把 `db` 和 `valkey` 列为可选依赖，所以没有它们部署栈也能启动。当你回答使用自己的数据库或缓存服务器时，`make configure` 会替你写好这个文件（你自己写的 override 文件不会被改动，它会打印需要添加的行）。即使关闭了 `valkey` 服务，也要在 `.env` 中保留一个 `VALKEY_PASSWORD`（任意生成的值即可）：Compose 仍然要求它存在。

`scripts/pg-upgrade.sh` 和本指南中的 `docker compose exec db ...` 命令只适用于内置数据库。自有数据库的备份见[备份与恢复](backup-restore.md#with-your-own-database)。

### 版本和扩展 {#versions-and-extensions}

外部 PostgreSQL 从 **15** 起受支持。外部数据库冒烟测试在 **15**、**18** 和 **19** 上运行。在更早的主版本上，Specivo 拒绝启动。见 [PostgreSQL 版本](#postgresql-version)。

数据库需要四个扩展：

| 扩展 | 用途 | 是否受信任 |
|---|---|---|
| `vector`（pgvector **0.8** 或更高版本） | 语义搜索和相似工作项 | 否：需由超级用户创建 |
| `pg_trgm` | 相似工作项建议 | 是 |
| `ltree` | 项目层级 | 是 |
| `btree_gist` | 防止 [AI 模型价格](ai-model-prices.md)的有效期重叠 | 是 |

`pg_trgm`、`ltree` 和 `btree_gist` 随 PostgreSQL 提供。pgvector 则不然：服务器上必须已安装它。请使用 pgvector 0.8 或更高版本：语义搜索只有借助 0.8 的迭代索引扫描才会用到向量索引，在更早的版本上会逐一比较每个向量嵌入（内置镜像自带 0.8）。

### 数据库角色及其权限 {#database-role}

Specivo 不需要超级用户。数据库迁移以 `DATABASE_URL` 中的角色运行，应用也使用同一个角色。从下面的权限方案中选一种。

**角色是数据库的所有者（最简单）。** 由超级用户（或云平台的管理员角色）执行一次：

```sql
CREATE ROLE specivo LOGIN PASSWORD '...';
CREATE DATABASE specivo OWNER specivo;
\c specivo
CREATE EXTENSION vector;
```

之后迁移会自行创建 `pg_trgm`、`ltree` 和 `btree_gist`：它们是受信任扩展，数据库的所有者可以创建。pgvector 需要超级用户来创建。作为所有者，该角色在 `public` 模式上也拥有 `CREATE` 权限，Specivo 的表就放在那里。

**数据库的所有者是其他角色。** 这时该角色需要 `public` 模式上的 `USAGE` 和 `CREATE` 权限（PostgreSQL 15 及以后不再向所有人授予该模式的 `CREATE`），另外二选一：要么拥有数据库上的 `CREATE` 权限，以便创建三个受信任扩展；要么由别人替它把四个扩展都建好：

```sql
\c specivo
GRANT USAGE, CREATE ON SCHEMA public TO specivo;
CREATE EXTENSION vector;
CREATE EXTENSION pg_trgm;   -- or: GRANT CREATE ON DATABASE specivo TO specivo;
CREATE EXTENSION ltree;
CREATE EXTENSION btree_gist;
```

不需要其他任何权限：不需要 `CREATEDB`、`CREATEROLE`、`TEMPORARY`，也不需要加入类似超级用户的角色。如果缺少 pgvector 或其他某个扩展，而角色又无法创建它，[数据库检查](#database-check)会中止启动，并指出是哪个扩展以及服务器给出的原因。

### TLS {#database-tls}

在 URL 中用 libpq 的 `sslmode` 或 asyncpg 的 `ssl` 设置 TLS 模式：Specivo 两者都接受，并以 `ssl` 传递。模式沿用 libpq 的定义：`disable`、`allow`、`prefer`（默认）、`require`、`verify-ca` 和 `verify-full`。如果数据库与你之间隔着不受你控制的网络，请使用 `verify-full`：它会校验服务器证书及其主机名。

其他仅 libpq 支持的选项（`sslnegotiation`、`sslpassword`、`channel_binding`、`gssencmode` 等）同样会被拒绝：asyncpg 在 URL 中没有对应的写法。

asyncpg 不从 URL 读取证书文件。Specivo 拒绝带有 `sslrootcert`、`sslcert`、`sslkey` 或 `sslcrl` 的 URL，并指出应改设哪个变量：

| libpq URL 中的写法 | 改为在 `.env` 中设置 |
|---|---|
| `sslrootcert=`（签发服务器证书的 CA） | `PGSSLROOTCERT=` |
| `sslcert=`、`sslkey=`（客户端证书） | `PGSSLCERT=`、`PGSSLKEY=` |
| `sslcrl=` | `PGSSLCRL=` |

`.env` 会传到应用容器，这些变量也随之传入。证书文件本身必须在容器内：在 `docker-compose.override.yml` 中把它挂载到每个连接数据库的服务里：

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

文件必须能被应用的用户（uid 10001）读取：CA 文件设为 `chmod 644` 即可。使用 `verify-ca` 或 `verify-full` 而没有设置 `PGSSLROOTCERT` 时，连接会失败：系统的 CA 证书库不会被自动使用。如果服务器证书由公共 CA 签发，把 `PGSSLROOTCERT` 指向镜像中的证书库 `/etc/ssl/certs/ca-certificates.crt`。`require` 只加密、不做任何校验，除非提供了 CA 文件；这时它会像 `verify-ca` 一样校验证书，与 libpq 的行为一致。

### 连接池代理 {#connection-poolers}

PgBouncer 这类连接池代理只能工作在**会话模式**下。**不支持事务模式和语句模式。** 有几个后台作业（包括搜索索引重建、工作项链接图重建和智能体会话补全）会跨多个事务持有 PostgreSQL 的会话级咨询锁，以保证同一时间只有一个在运行。在事务模式下，连接池代理会把每个事务交给任意一个服务器连接，于是锁会在错误的连接上释放，原来的锁一直被占着：这些作业之后的每次运行都会被跳过，直到连接池代理关闭那个服务器连接。（asyncpg 的预处理语句本身可以在 PgBouncer 1.21 及以后的版本中使用，只要设置了 `max_prepared_statements`；排除事务模式的原因是咨询锁。）

使用会话级咨询锁的有：搜索索引重建、链接图重建、向量嵌入回填、智能体会话回填、向量索引分区的创建和删除，以及每天的分区和保留期作业。请求的[时间限制](#statement-timeouts)在两种模式下都能工作（它们使用 `SET LOCAL`，随事务结束而失效），关闭了语句缓存的 asyncpg（URL 中加 `prepared_statement_cache_size=0`）也一样；排除事务模式的原因是咨询锁。

在会话模式下，按应用的需要设定池的大小：`api` 容器最多保持 `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` 个连接（默认 10 + 20），每个 Celery worker 进程在执行任务时使用一到两个连接。`celery-worker` 每个 CPU 运行一个进程，`celery-embeddings` 运行 `EMBEDDING_WORKER_CONCURRENCY` 个进程（默认 1）。池比总需求小的话，请求就得等待空闲连接；见[连接池](#connection-pool)。

### 托管服务 {#managed-services}

下面是我们对几种常见托管服务的了解。迁移之前，请查看服务商当前的扩展列表和 pgvector 版本：

- **AWS RDS 和 Aurora PostgreSQL** 的受支持扩展中包含 `vector`、`pg_trgm`、`ltree` 和 `btree_gist`。拥有 `rds_superuser` 角色的用户可以创建 `vector`；主用户具有该角色。要使用 `verify-full`，下载 RDS 的 CA 证书包，并按上文把 `PGSSLROOTCERT` 指向它。
- **Google Cloud SQL for PostgreSQL**：创建扩展的角色需要 `cloudsqlsuperuser`（默认的 `postgres` 用户具有该角色）。
- **Azure Database for PostgreSQL flexible server**：扩展必须先在服务器参数 `azure.extensions` 中放行；迁移之前把 `vector`、`pg_trgm`、`btree_gist` 和 `ltree` 加进去。

### 升级外部数据库 {#upgrading-an-external-database}

自有数据库由你用服务商的工具或自己的工具升级（`pg_upgrade`、转储后恢复，或托管服务的主版本升级）；`scripts/pg-upgrade.sh` 只适用于内置数据库。Specivo 只有两点要求：

1. **使用受支持的主版本。** 先检查新服务器：

    ```bash
    docker compose stop nginx api celery-worker celery-embeddings celery-beat
    # ... upgrade the database ...
    docker compose run --rm --no-deps --entrypoint python api -m specivo.cli.db_check
    ```

    `--entrypoint python` 只运行检查：容器的常规启动流程还会执行迁移。

    `pg_upgrade` 会让每个扩展保持旧服务器上的版本，即使新服务器附带了更新的版本。它把更新语句写入运行目录下的 `update_extensions.sql`（使用 Debian 和 Ubuntu 的 `pg_upgradecluster` 时，位于 `/var/log/postgresql/pg_upgradecluster-<old>-<new>-<cluster>.*/` 下）。以超级用户身份对每个数据库执行该文件，例如 `psql -d specivo -f update_extensions.sql`。如果没有这个文件，或者检查提示 pgvector 低于 0.8，就手动更新扩展：`ALTER EXTENSION vector UPDATE;`。

    还要检查服务器设置。`pg_upgrade` 不复制任何配置；`pg_upgradecluster` 会复制 `postgresql.conf`，但不复制其 `conf.d/` 目录中的文件，所以放在那里的调优参数（`shared_buffers`、`max_connections` 等）会回到默认值，直到你把它们复制过去并重启服务器。把新服务器上 `SHOW max_connections;` 的结果与旧值比较：Specivo 的各个进程都需要各自的连接。

2. 升级后、部署栈重新启动起来时，**重建一次搜索索引**：

    ```bash
    docker compose up -d
    docker compose exec api python -m specivo.cli.reindex_fts
    ```

    （或者在 **管理 → 设置** 下点击 **立即重建索引**。）PostgreSQL 19 对某些词的词干提取与 18 不同（例如 *organization*）。无论是 `pg_upgrade` 之后还是恢复之后，已存储的搜索向量都保留着旧词干，因为恢复时数据行在填充向量的触发器创建之前就已载入，所以在重建之前，搜索会漏掉这些词。

Specivo 的设置无需任何改动，`SPECIVO_PG_IMAGE` 也不适用于自有数据库。

## 只读副本 {#read-replica}

配置一个 PostgreSQL 热备库，从 `DATABASE_URL` 所用的数据库进行流复制。请使用数据库提供商的只读副本功能，或参照 [PostgreSQL 流复制指南][streaming]。让应用指向单个备库，而不是把读取分散到多个备库的端点；备库须使用相同的数据库、角色、扩展和会话设置，包括搜索路径、服务器端超时和 pgvector 默认值。主库和备库须使用相同的 PostgreSQL 主版本，并保持时钟同步。备库 URL 使用与主库相同的 [TLS 选项](#database-tls)。请像其他数据库凭据一样保密。数据库角色需要 `pg_control_system()`、`pg_control_checkpoint()` 和 `pg_control_recovery()` 的执行权限，PostgreSQL 默认授予这些权限。探测程序会先检查集群的系统标识符和 WAL 时间线，再使用重放位置。进行故障切换或恢复之前，请取消设置 `DATABASE_REPLICA_URL` 并重启 API。从新主库重建备库之后，再重新启用副本读取。

备库的 `max_connections` 至少要与主库相同。为主库的请求连接池预留连接，并为每个 API 进程另加一个主库探测连接。在备库上，为每个 API 进程预留 `REPLICA_POOL_SIZE + REPLICA_MAX_OVERFLOW` 再加一个探测连接，并为维护和其他客户端留出余量。

| 设置 | 默认值 | 行为 |
| --- | --- | --- |
| `DATABASE_REPLICA_URL` | 未设置 | 热备库的 URL。不设置时，所有读取都走主库。 |
| `REPLICA_STICKY_SECONDS` | 5 | 写入者在提交之后至少从主库读取多少秒。取此值与延迟上限中较大的一个，向上取整到整秒。 |
| `REPLICA_MAX_LAG_SECONDS` | 10 | 允许在备库上读取的最大重放延迟。 |
| `REPLICA_POOL_SIZE` | 5 | 每个 Web 进程的备库连接池大小。 |
| `REPLICA_MAX_OVERFLOW` | 10 | 每个 Web 进程允许的额外备库连接数。 |

将这些设置写入 `.env`，然后重新创建 `api` 容器。备库使用与主库相同的应用语句超时。如果两秒之内无法取得备库连接，或备库拒绝连接，请求会改用主库。副本连接池已满或备库连接耗尽，只影响正在等待的请求。如果读取期间连接断开或发生 PostgreSQL 恢复冲突，后续请求会转到主库。受影响的请求会返回错误，客户端可以重试。迁移和 worker 使用主库。

在备库上，使用 `max_standby_streaming_delay` 限制有冲突的读取可以将 WAL 重放推迟多久。推迟时间越短，数据越新，但被取消的读取也越多。`hot_standby_feedback` 会让主库更久地保留旧行，从而避免清理冲突，但可能加剧表膨胀。对于其他恢复冲突，PostgreSQL 仍可能取消读取。

备库健康时，已登录的调用方可以用它读取符合条件的内容：工作项和维基列表、关系图和上下文包、对话和段落、报告，以及 MCP 搜索的读取阶段。身份验证、数据库会话和 API 密钥检查，以及智能体当前所代表的人，都在主库上确定。MCP 搜索占用该主库连接期间，最多等待向量嵌入 worker 一秒，而不是完整的 `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS`。REST 和 Web 搜索会记录搜索活动，Web 工作项列表可能保存偏好设置，工作项详情可能将通知标记为已读，维基页面可能按需创建首页。这些请求和匿名请求都使用主库。读取后台任务状态也使用主库，包括导入历史记录期间的群聊详情，以及会议语音任务的状态和预览。

角色和可见性的更改，最多可能需要所配置的重放延迟上限这么长的时间，才会体现在新的备库读取中。这包括撤销成员资格、遮蔽和擦除、隐藏或删除的消息，以及删除的项目。已在进行中的读取可能会依据其开始时可见的状态完成。通过 API 密钥写入时，会将该密钥固定到主库；对于个人密钥或代表他人行事的密钥，还会固定该人员。使用密钥读取时会检查这两个标记。浏览器和令牌读取会检查该人员的标记。worker 不设置任何标记。

每个应用进程每五秒对重放进度采样一次。如果 Valkey 无法应答，或备库不可用、重放进度未知或超过延迟上限，应用会使用主库。连续两次采样正常后，才会将读取转到备库。**管理** 会显示最近一次观察到的副本状态。配置后，`/health/` 会报告 `replica`，副本发生故障时仍返回 HTTP 200。启动后进行前两次采样期间，以及所配置的备库无法用于读取时，其总体状态为 `degraded`。

[streaming]: https://www.postgresql.org/docs/19/warm-standby.html#STREAMING-REPLICATION

## 数据目录 {#the-data-directory}

所有需要在容器重启后保留的内容都放在 `SPECIVO_DATA_DIR` 下（默认 `./specivo-data`）：

- `postgresql/`：内置数据库的文件
- 上传到工作项、维基页面和评论的附件
- `mail_in/`：收到的原始邮件，保留 30 天（见[接收邮件](#incoming-mail)）
- `logs/`：应用和 nginx 的日志
- 主题和嵌入模型（如果你下载了模型）

备份这个目录时要同时做数据库转储。见[备份与恢复](backup-restore.md)。

## 附件清理回收站 {#attachment-sweep-trash}

每天晚上，worker 把没有任何记录指向、且存在超过一天的附件文件移到数据目录下的 `attachments/.sweep-trash/<YYYY-MM-DD>/`，并保留它们的子文件夹（`meeting-media/`、`thumbnails/`）。worker 日志会列出每个文件及其大小和修改时间。日期文件夹在 `ATTACHMENT_SWEEP_TRASH_DAYS` 天（默认 14）之后被永久删除。回收站只在 `delete` 模式下清除：使用 `dry_run` 或 `off` 时从不清除，刹车机制中止清理的那一晚也不清除。

要找回文件，先确认连接的是正确的数据库（或者设置 `ATTACHMENT_FILE_SWEEP=off` 并重启 `celery-worker`），否则第二天晚上它们又会被移走。然后把日期文件夹中的文件链接回附件目录，再删除该文件夹。硬链接（`-l`）不占额外空间，`-n` 不会覆盖已存在的文件：

```bash
docker compose exec celery-worker sh -c \
  'cd data/attachments && cp -al -n .sweep-trash/2026-12-20/. . && rm -r .sweep-trash/2026-12-20'
```

如果你改过 `ATTACHMENT_UPLOAD_DIR`，就 `cd` 到那个目录，而不是 `data/attachments`。

回收站与附件在同一块磁盘上，所以在清除之前会一直占用空间。附件目录必须只属于一个 Specivo 实例：两个实例共用的话，各自都会把对方的文件当成无主文件。

## PostgreSQL 版本 {#postgresql-version}

Specivo 支持 **15** 及以上版本的[外部 PostgreSQL 服务器](#external-database-and-redis)。完整测试套件在 19 上运行。CI 在 15、18 和 19 上运行外部数据库冒烟测试，并测试内置数据库从 18 到 19 的升级。在 15–17 上，[数据库检查](#database-check)会给出警告，因为它们不在主要测试范围内。要求 PostgreSQL 15 是因为要用到 `NULLS NOT DISTINCT` 唯一约束。

内置数据库是 PostgreSQL 19，除非你用 `SPECIVO_PG_IMAGE` 另行指定：

```bash
# .env
SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
```

请在**首次启动之前**设置。镜像把每个主版本的文件放在各自的子目录中（`<SPECIVO_DATA_DIR>/postgresql/18`、`.../19`），所以在已有数据的实例上，光是手动修改 `SPECIVO_PG_IMAGE` 并不够：新的主版本没有自己的数据时，数据库会拒绝启动并说明原因。要把现有数据库迁到更新的主版本，运行 `scripts/pg-upgrade.sh`，详见[升级 PostgreSQL](upgrading.md#upgrading-postgresql)。

要把外部服务器迁到更新的主版本，请使用服务商的主版本升级流程。见[升级外部数据库](#upgrading-an-external-database)。

## PostgreSQL 配置档 {#postgresql-profiles}

内置 PostgreSQL 启动时使用的参数按主机内存大小设定，通过 `.env` 中的 `DB_PROFILE` 选择：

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

这里的内存指整台主机的内存：配置档已经为 `api`、各个 worker、嵌入模型（每个 `celery-embeddings` 进程几百 MB）和 Valkey 留出了余量。每个配置档还假定使用 SSD 存储（`random_page_cost = 1.1`、`effective_io_concurrency = 200`），压缩预写日志，并且比 PostgreSQL 的默认设置更早地对繁忙的表执行 vacuum 和 analyze。各配置档的完整内容以 `postgresql.conf` 行的形式列在下文。

修改 `DB_PROFILE` 后，重建数据库容器：`docker compose up -d db`。数据库日志会写明启动时使用的配置档（`docker compose logs db | grep profile`）。上述四个值之外的取值会使数据库报错停止。

**共享内存。** 并行查询和并行索引构建把工作内存放在容器的 `/dev/shm` 中，其大小为 `DB_SHM_SIZE`（默认 `1g`）。只有在有任务运行时才会用到它。`small` 和 `medium` 用默认值就够；使用 `large` 时，设置 `DB_SHM_SIZE=4g`。`/dev/shm` 小于配置档所需时，数据库仍会启动，并在日志中给出相应警告。

**叠加你自己的设置。** 不要编辑 `docker-compose.yml`，每次升级都会替换它。在 `docker-compose.override.yml` 中给出单项设置，它们优先于配置档中的值：

```yaml
# docker-compose.override.yml
services:
  db:
    command: postgres -c work_mem=24MB -c max_connections=250
```

调高 `max_connections` 时，耗费内存的是各进程实际打开的每个连接，而不是上限本身；Specivo 会打开多少连接见[连接池](#connection-pool)。

**`ALTER SYSTEM` 和挂载的 `postgresql.conf`。** 配置档通过服务器命令行（`-c`）传入设置，PostgreSQL 把这些设置的优先级排在 `postgresql.conf` 和 `postgresql.auto.conf`（`ALTER SYSTEM` 写入的文件）之上。因此，配置档中出现的设置不受这两个文件影响：`ALTER SYSTEM SET work_mem = '64MB'` 会被保存并显示为待生效，但实际起作用的仍是配置档的值。要用文件或 `ALTER SYSTEM` 管理设置，请设置 `DB_PROFILE=none`；只想改少数几项的话，按上文在 `command:` 中给出。如果 `postgresql.auto.conf` 中有设置而配置档又处于启用状态，数据库启动时会记录一条警告（`docker compose logs db | grep auto.conf`）。

### 使用自己的数据库 {#postgresql-profiles-external}

`DB_PROFILE` 只作用于内置的 `db` 服务。对于[自有数据库](#external-database-and-redis)，按数据库主机的内存选一个合适的配置档，把其中的行写入它的 `postgresql.conf`（或其 `conf.d/` 目录下的某个文件），然后重启 PostgreSQL：`shared_buffers`、`max_connections`、`max_worker_processes` 和 `autovacuum_max_workers` 只有重启后才生效。在托管服务上，把同样的值设为服务器参数。这些数值假定数据库与 Specivo 共用一台主机；数据库独占主机时，`shared_buffers` 可以调到内存的四分之一，`effective_cache_size` 可以调到四分之三。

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

查看服务器实际使用的值：在 `psql` 中执行 `SHOW shared_buffers;`、`SHOW max_connections;` 等。如果服务器上的这些参数以前调优过，保留两个值中较大的那个。

## 请求时间限制 {#statement-timeouts}

请求执行的每条数据库语句都有时间限制（PostgreSQL 的 `statement_timeout`），这样一条慢查询就不会占住数据库连接长达数分钟，连带拖住其他所有人的请求。限制取决于请求做什么：

| 请求类别 | 包含哪些请求 | 变量 | 默认值 |
|---|---|---|---|
| 读取 | 使用 `GET` 或 `HEAD` 的页面和 API 调用、实时更新（WebSocket）、只读的 MCP 工具（`readOnlyHint`） | `DB_STATEMENT_TIMEOUT_READ_SECONDS` | `10` |
| 写入 | 其他所有方法（`POST`、`PATCH`、`PUT`、`DELETE`）、会修改数据的 MCP 工具 | `DB_STATEMENT_TIMEOUT_WRITE_SECONDS` | `30` |
| 报表 | AI 支出报告、审计日志、冲刺（Sprint）分析、报销申请导出、管理端的重新计算和导入、删除项目或批量删除工作项，以及 MCP 工具 `specivo_ai_usage_report`、`specivo_knowledge_report` 和 `specivo_ai_reimbursement_claims` | `DB_STATEMENT_TIMEOUT_REPORT_SECONDS` | `120` |
| 健康检查 | `/health/` | `DB_STATEMENT_TIMEOUT_HEALTH_SECONDS` | `3` |
| 匿名 | 没有账户的访客发起的读取 | `DB_STATEMENT_TIMEOUT_ANONYMOUS_SECONDS` | `2` |

取值的单位是秒，可以带小数（`2.5`）。设为 `0` 时，Specivo 不为该类别设置限制（匿名读取不能这样设），于是数据库自身的 `statement_timeout` 生效：默认没有，或者是你用 `ALTER ROLE` 或 `ALTER DATABASE` 设置的值。限制针对每条语句，而不是整个请求：一个页面执行五十条很快的查询不受影响。语句等待被其他修改锁住的行所花的时间也计入其中。写入要么全部成功，要么全部不生效：其中一条语句被中断时，整个请求回滚，什么都不会保存。搜索在它自身的限制（15 秒）和请求的限制两者中较小的那个到达时停止。

语句运行超过限制时，PostgreSQL 会终止它，Specivo 的应答如下：

- **在浏览器中**，显示一个说明请求耗时过长的页面，状态码为 `503`（就地加载的页面局部会在原本出现的位置显示同样的消息）；
- **通过 REST API**，返回状态码 `503`，错误代码为 `statement_timeout`，带有 `details.timeout_seconds`，以及响应头 `X-Specivo-Error: statement_timeout`；
- **通过 MCP**，返回工具错误，说明查询耗时过长以及如何缩小范围（加筛选条件、限定一个项目、调小 `limit`、分页）。

消息中提到的限制就是终止该语句的那一个（对匿名访客来说是匿名限制）。每次超时，`api` 都会记录一条警告，包含路由、请求类别和限制：`docker compose logs api | grep "Statement timeout"`。如果普通页面也会触发超时，通常是数据库内存不足或正忙于其他事情：先检查[配置档](#postgresql-profiles)。要调高某项限制，在 `.env` 中设置对应的变量，然后运行 `docker compose up -d`。

后台任务、迁移和命令行工具没有自己的语句限制；它们受[任务时间限制](#task-time-limits)约束。

## 后台任务时间限制 {#task-time-limits}

每个后台任务都有软、硬两个时间限制。超过软限制后，任务会被要求停止：耗时较长的[维护作业](#maintenance-jobs)会处理完手头这一批，记录当前进度后停止，下次运行从该处继续；其他任务立即停止，之后重试或按计划再次运行。超过硬限制后，worker 进程会被终止。硬限制等于软限制再加上它的十分之一（至少一分钟）。

软限制按任务类别设置，单位为秒：

| 变量 | 任务 | 默认值 |
|---|---|---|
| `CELERY_SOFT_TIME_LIMIT_INDEXING` | 已变更内容的搜索索引和向量嵌入、单个项目的链接和术语表匹配、概念提取 | `1800`（30 分钟） |
| `CELERY_SOFT_TIME_LIMIT_MAINTENANCE` | 向量嵌入回填、搜索索引和链接图重建、模型删除、智能体会话重建、AI 费用重新计算、每晚的链接建议和向量统计 | `21600`（6 小时） |
| `CELERY_SOFT_TIME_LIMIT_REPORTS` | AI 支出预算检查、AI 使用汇总、智能体会话刷新 | `600` |
| `CELERY_SOFT_TIME_LIMIT_EMAIL` | 通知邮件、外发 Webhook、仓库事件 | `300` |
| `CELERY_SOFT_TIME_LIMIT_RETENTION` | 审计日志和对话的分区，旧通知、维基回收站和过期录制文件的清除 | `3600` |
| `CELERY_SOFT_TIME_LIMIT_CLEANUP` | 过期令牌、孤立的附件和对话 | `1800` |
| `CELERY_SOFT_TIME_LIMIT_DEFAULT` | 重复工作项、汇率、AI 模型价格，以及插件添加的任务 | `900` |

少数任务保留各自更短的限制（录制文件元数据、媒体 worker 的报告、Valkey 内存检查、审计节流）。在大型实例上，向量嵌入回填到达限制后会重试一次并继续；之后再启动它，会从停下的地方接着做。在 `.env` 中设置这些变量（每个 Specivo 容器都读取它，由 worker 应用），然后运行 `docker compose up -d`。

## 连接池 {#connection-pool}

`api` 维护一个数据库连接池，供页面、REST 调用和 MCP 工具调用共用：

| 变量 | 说明 |
|---|---|
| `DB_POOL_SIZE` | 保持打开的连接数。默认 `10`。 |
| `DB_MAX_OVERFLOW` | 负载高时额外打开、之后再关闭的连接数。默认 `20`。 |
| `DB_POOL_TIMEOUT_SECONDS` | 请求等待空闲连接的最长时间，超过即失败。默认 `30`。 |

Celery worker 不维护连接池：运行中的任务打开自己的连接，持有作业锁期间再多开一个，所以每个 worker 进程按两个连接计算。把它们加起来，让总和低于服务器的 `max_connections`，并为管理和备份留出余量：

```text
api processes × (DB_POOL_SIZE + DB_MAX_OVERFLOW)
+ 2 × (celery-worker processes + celery-embeddings processes + 1 for celery-beat)
+ about 10 in reserve (superuser connections, psql, pg_dump)
< max_connections
```

内置部署栈运行在 4 核主机上时：1 × 30 + 2 × (4 + 1 + 1) + 10 = 52，远低于 `small` 配置档的 100。`celery-worker` 每个 CPU 运行一个进程，`celery-embeddings` 运行 `EMBEDDING_WORKER_CONCURRENCY` 个进程。负载均衡器后面的多个 `api` 容器各有自己的连接池。加大连接池不会让繁忙的数据库变快：请求在等待连接时，先找慢语句（它们会被记入日志，见[请求时间限制](#statement-timeouts)）。

## 数据库检查 {#database-check}

在运行数据库迁移之前，`api` 容器会检查它连接的数据库，并把结果写入日志（`docker compose logs api`）：

```text
Checking the database at postgresql+asyncpg://specivo:***@db:5432/specivo...
PostgreSQL 19.0, pgvector 0.8.1 (role specivo)
Database check passed.
```

如果 Specivo 无法使用该数据库，检查会**中止启动**：容器退出，日志说明原因和修复方法，Docker 会不断重启容器，直到数据库修好为止。以下情况会中止启动：

- 服务器版本低于 PostgreSQL 15；
- Specivo 需要的扩展 `vector`（pgvector **0.8** 或更高版本）、`pg_trgm`、`btree_gist` 和 `ltree` 中有一个未安装，而数据库角色又无法创建它：服务器没有提供该扩展、提供的 pgvector 低于 0.8，或者拒绝了该角色。检查会在一个随后回滚的事务中尝试创建每个缺失的扩展，所以给出的结论就是服务器自己的回答。pgvector 不是受信任扩展：在自有数据库上，除非已经安装，否则要由超级用户（或云平台的管理员角色）用 `CREATE EXTENSION vector;` 创建一次；
- pgvector 已安装但低于 0.8。在服务器上安装更新的 pgvector，然后以超级用户或扩展所有者的身份运行 `ALTER EXTENSION vector UPDATE;`。

在 PostgreSQL 15–17 上，或在高于 19 的主版本上，检查会**给出警告并继续启动**。

**管理 → 管理控制台** 的 **数据库** 卡片显示 PostgreSQL 和 pgvector 的版本，以及同样的警告。卡片只显示已安装的 pgvector。

要在切换之前检查某个数据库（例如新的外部数据库），针对它的 URL 运行检查。Specivo 能使用该数据库时退出码为 0（包括有警告的情况），不能使用时为 1，检查无法运行时为 2（URL 无效，或连接不上）。为了不让密码留在 shell 历史和进程列表中，先把 URL 读入变量：

```bash
read -rs NEW_DATABASE_URL     # paste postgresql://user:pass@db.example.com:5432/specivo
docker compose exec -e NEW_DATABASE_URL="$NEW_DATABASE_URL" api \
  sh -c 'python -m specivo.cli.db_check --database-url "$NEW_DATABASE_URL"'
```

不带 `--database-url` 时，它检查 `DATABASE_URL`。

## 长时间运行的维护作业 {#maintenance-jobs}

有三个作业会遍历整张表，或其中属于某个项目的部分：

- **搜索索引重建**（**管理 → 设置** 下或项目搜索设置中的 **立即重建索引**，`make reindex-fts`）；
- **链接图重建**（项目设置或实例设置中的 **重建链接图**，`make rebuild-links`，以及每小时对从未索引过的项目进行的回填）；
- **某个模型的向量嵌入回填**（`POST /api/v1/admin/embedding-models/{id}/backfill/`）。

第四个作业 `audit_issue_ids` 在升级到 0.19.0 之后运行一次，并且自动启动：它为较早的安全审计行补上各自涉及的工作项，从最新的月份开始，每批 1,000 行，重启后继续，直到每一行都补全。

每个作业都按 id 顺序分小批处理，每批单独提交：搜索索引约 1,000 行，链接是 100 个有变更的链接来源，向量嵌入是 256 个分块。任何一批占用事务的时间都不超过几秒，所以在大型实例上运行作业时，vacuum 能跟上，数据库也不会堆积预写日志。

**断点续跑。** 每一批还会记录作业的进度。如果作业中途停止（出错、worker 或容器重启、在命令上按了 Ctrl-C），针对相同范围再次启动同一作业时，它会从最后提交的那一批之后继续，而不是从头开始。以下情况下，新的运行会从头开始：

- 上一次运行已经完成；
- 你明确要求：在启动作业的 REST 调用上加 `?restart=true`，或在命令上加 `--restart`（`make reindex-fts ARGS=--restart`、`make rebuild-links ARGS=--restart`）；
- 请求的参数不同：链接重建使用了另一个 `force` 值，或者搜索语言变更后的搜索索引重建。

同一范围内，一个作业同时只能有一次运行处于活动状态。再请求一次会得到 `409`，命令行则提示该范围已被另一次运行占用。

**未变更的链接来源会被跳过。** 链接图重建会记住每个工作项描述、评论和维基页面在上次构建链接时的内容，之后文本没有变化的就跳过。以下情况下，文本仍会被重建：

- 它包含指向不存在对象的链接，或者提到了构建时还不存在的项目标识或 `[[Word:Page]]` 页面：目标现在可能已经存在；
- 它链接的对象在链接构建之后发生了变化（页面被移入回收站、重命名或移动，工作项被移动或重新编号），它通过重命名留下的重定向到达某个页面，或者有人上传了与它所链接的文件同名的更新文件；
- 它构建之后有项目被创建，或有项目标识发生了变更：同一个标识现在可能指向另一个项目。因此，这类变更之后的第一次重建会把每段文本都重建一次。

文本上次构建之前 10 分钟以内的变更都算作在它之后，所以即使重建读取文本时某项变更还在保存中，也不会被漏掉。除此之外，没有任何变更时的第二次重建只做读取。如果仍要全部重建（例如链接看起来不对），加上 `?force=true` 或 `--force`（`make rebuild-links ARGS=--force`）。

**进度。** 设置卡片显示实时计数，中途停止的作业显示 *已在约 M 项中的第 N 项处停止；下次运行将从此处继续。* 管理员可以通过 REST API 读取同样的记录：

```bash
curl -H "Authorization: Bearer $TOKEN" https://specivo.example.com/api/v1/admin/maintenance-jobs/
```

每个条目包含作业名称（`embedding_backfill`、`embedding_model_drop`、`fts_reindex`、`link_rebuild`）及其范围（`instance`、`project:<id>`、`model:<id>`），以及 `state`（`running`、`done` 或 `failed`，后者带有 `error`：只包含错误类型，完整错误在 worker 日志中）、`processed` 和 `total`（实例范围的运行使用数据库统计信息估算，以 `total_is_estimate` 标记）、`percent`、`started_at`、`last_batch_at` 和 `attempts`（1 加上每次续跑各计一次）。`requested_by_id` 和 `requested_by_login` 表示当前这次运行（包括续跑）由谁启动，`run_options` 表示启动方式（`restart`，链接重建还有 `force`）；对于实例自己启动的运行（每小时的链接回填、升级后的回填、命令行运行），这两项为空。请求运行还会向[审计日志](audit-log.md#embedding-models)写入 `maintenance_run_requested`。如果作业仍显示 `running`，但 `last_batch_at` 已经很旧，说明它的 worker 已经丢失；再次启动即可续跑。各作业的状态接口以 `job` 字段返回同样的记录：`.../search/reindex/status/`、`.../links/rebuild/status/`、`/api/v1/admin/embedding-models/{id}/backfill/status/`，以及针对正在删除的模型的 `/api/v1/admin/embedding-models/{id}/drop/status/`。模型的删除是一个后台任务，会以逐渐拉长的间隔重试；任务丢失时，其状态显示 `stale: true`，再次对该模型发起 `DELETE` 会重新启动它（见[更换模型](semantic-search.md#changing-the-model)）。

不是管理员的项目经理可以看到项目的搜索索引和链接重建进度（`state`、`processed`、`total`、`resumable`）以及来源数量，但看不到作业的 `cursor`、`params`、`task_id` 和启动者，也看不到有多少链接来源被重建或跳过，以及每个来源的错误：这些信息取决于指向其他项目的链接，而该项目经理未必能看到那些项目。

失败的向量嵌入回填会在一分钟后重试一次。在此之前它保留着模型的运行锁，所以期间不会有该模型的其他回填启动；只有当作业仍是失败的那一个时，重试才会续跑。如果模型无法生成向量（模型文件已被删除），回填会以 `EmbeddingUnavailableError` 停止，而不是在什么都没嵌入的情况下结束。

## 电子邮件（SMTP） {#email-smtp}

配置 SMTP 后，Specivo 可以为[通知](../notifications/index.md)（提及、指派、评论，以及个人开启后的状态和字段变更）和密码重置发送电子邮件。不配置邮件也能正常使用：通知只留在应用内。

```bash
# .env
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_TLS=true
SMTP_USER=notifications@example.com
SMTP_PASSWORD=...
```

同一个工作项的所有邮件主题相同，都是 `[KEY-123] issue subject`，并且指向同一个会话线索，所以邮件客户端会把它们归为一组对话；每封邮件的第一行说明发生了什么（“… 已将其指派给你”“… 发表了评论”）。每封邮件都带有 `Message-ID`、`Date` 和 `Auto-Submitted: auto-generated`，因此不会收到外出自动回复。关于工作项的邮件还带有 `X-Specivo-Issue`、`X-Specivo-Project` 和 `X-Specivo-Event`（`assignment`、`updated`、`comment` 或 `mention`），以及每个项目各自的 `List-Id`，可用于设置过滤规则。

每个人收到的邮件使用其本人的语言，即 **偏好设置** 中的语言；该语言不可用时，使用实例的默认语言。邮件中的时间按其所在时区显示。邮件末尾是指向工作项或评论的链接，由 [`APP_URL`](#public-address-app_url) 生成。`APP_URL` 为空时不附链接。如果它仍指向 `localhost`，链接也会指向那里，Specivo 会在启动时记录一条警告。

通知邮件跟随应用内的通知。提及、指派和回复会在几秒内发出。评论和其他事件要等待每个人各自的延迟时间（默认 10 分钟，在其[通知设置](../notifications/settings.md)中调整），按工作项合并成一封邮件发出；对方已读的通知不再发邮件。延迟邮件由一个每分钟运行一次的作业发送。内置的 `celery-beat` 和 `celery-worker` 容器无需任何改动就会运行它。如果你运行自己的 beat 调度器，或者 worker 不读取默认的 `celery` 队列，请确保任务 `specivo.tasks.notifications.sweep_notification_emails` 每分钟调度一次并且有 worker 消费；否则只有即时邮件会发出。[客户请求](../integrations/client-requests.md#reminders)的提醒需要每五分钟运行一次 `specivo.tasks.conversations.sweep_request_gaps`。

邮件只发给能打开该工作项的人，所以私有工作项的主题不会让其他任何人看到。被 `@username` 提及的人会收到一封说明此事的邮件；如果他同时关注了该工作项或是其负责人，关于这条评论他只会收到这一封。

`Message-ID` 以 `SMTP_FROM` 的域名结尾。要使用其他域名（例如发件地址在共享邮件服务商的域名下），请设置：

```bash
# .env
SMTP_MESSAGE_ID_DOMAIN=specivo.example.com
```

该值必须是普通主机名（字母、数字、连字符和点）；其他任何值都会使 Specivo 拒绝启动。如果没有设置，而 `SMTP_FROM` 的域名又不是普通主机名，就使用 `APP_URL` 的主机名。

## 接收邮件 {#incoming-mail}

Specivo 可以接收邮件，这样大家就能用电子邮件回复工作项通知。该功能默认关闭，要由管理员在 **管理 → 接收邮件** 下开启，在此之前不会存储或处理任何内容。设置方法、来源和设置页面见[接收邮件](incoming-mail/index.md)。各项限制和路径在 `.env` 中设置：

```bash
# .env
MAIL_IN_STORAGE_DIR=data/mail_in
MAIL_IN_MAX_MESSAGE_MB=25
MAIL_IN_RAW_RETENTION_DAYS=30
MAIL_IN_LOG_RETENTION_DAYS=400
```

**存储和保留期**

| 变量 | 默认值 | 含义 |
|---|---|---|
| `MAIL_IN_STORAGE_DIR` | `data/mail_in` | 每封收到的邮件按原样保存的位置，一封邮件一个文件，只有应用可读。请把它放在数据卷上（默认值就是这样）。 |
| `MAIL_IN_MAX_MESSAGE_MB` | `25` | 接受的最大邮件大小，取值 `1` 到 `100`。更大的邮件只根据邮件头记入日志，然后被拒绝。 |
| `MAIL_IN_STORAGE_QUOTA_MB` | `10240` | 磁盘上同时保存的原始邮件总量，由所有来源共用（每个来源平均分配，除非管理员另行设置）。至少为 `MAIL_IN_MAX_MESSAGE_MB`。配额用满后，来源会被告知稍后重试。 |
| `MAIL_IN_RAW_RETENTION_DAYS` | `30` | 收到的邮件保留多少天，取值 `1` 到 `365`。邮件中含有引用的文本和个人数据，所以到期后由每日作业删除。 |
| `MAIL_IN_LOG_RETENTION_DAYS` | `400` | 邮件的日志行保留多少天，取值 `30` 到 `3650`，并且不能小于 `MAIL_IN_RAW_RETENTION_DAYS`（否则 Specivo 拒绝启动）。原始邮件删除后，日志行只保留元数据（不含主题和地址）；Specivo 靠它识别重复发送的回复，所以回复地址的有效期不能超过它。 |

**来源**

| 变量 | 默认值 | 含义 |
|---|---|---|
| `MAIL_IN_HTTP_RATE_LIMIT_PER_MINUTE` | `120` | 一个客户端地址每分钟可向 HTTP 来源发送的请求数。超出的请求得到 `429`。计数保存在 Valkey 中，所以只在 `RATE_LIMIT_ENABLED` 开启时生效。 |
| `MAIL_IN_SOURCE_MESSAGES_PER_HOUR` | `600` | 每个来源每小时的邮件数。计数保存在 Valkey 中，所以只在 `RATE_LIMIT_ENABLED` 开启时生效。 |
| `MAIL_IN_HTTP_READ_SECONDS` | `120` | HTTP 来源等待整封邮件到达的最长时间，最大 `3600`。 |
| `MAIL_IN_DELIVERY_CONCURRENCY` | `4` | 每个进程同时存储的邮件数，取值 `1` 到 `64`。 |
| `MAIL_IN_POLL_INTERVAL_SECONDS` | `60` | 两次 IMAP 轮询之间的间隔，取值 `10` 到 `3600`。 |
| `MAIL_IN_POLL_BATCH` | `50` | 每次轮询从每个邮箱最多取回的邮件数，最大 `1000`。 |
| `MAIL_IN_POLL_SOURCE_SECONDS` | `60` | 每次轮询为每个邮箱分配的时间预算，取值 `5` 到 `600`。 |
| `MAIL_IN_IMAP_TIMEOUT_SECONDS` | `30` | 每个 IMAP 网络步骤的超时时间，最大 `300`。 |
| `MAIL_IN_IMAP_COMMAND_SECONDS` | `300` | 单条 IMAP 命令最长可执行的时间，最大 `3600`。 |
| `MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS` | `false` | 允许 IMAP 来源访问私有地址或回环地址上的邮件服务器（以及明文 IMAP）。见[内网中的邮件服务器](incoming-mail/imap-source.md#mail-servers-on-your-own-network)。 |

**回复**

| 变量 | 默认值 | 含义 |
|---|---|---|
| `MAIL_IN_REPLY_USER_PER_HOUR` | `30` | 一个人一小时内可通过电子邮件添加的回复数，所有工作项合计。 |
| `MAIL_IN_REPLY_ISSUE_PER_HOUR` | `60` | 一个工作项一小时内可通过电子邮件收到的回复数。 |
| `MAIL_IN_NOTICE_PER_HOUR` | `3` | 一个人一小时内可收到的拒收通知数。 |
| `MAIL_IN_NOTICE_PER_DAY` | `10` | 一个人一天内可收到的拒收通知数。 |

回复限制统计的是已成为评论的回复。邮件附件的大小限制是 `ATTACHMENT_MAX_SIZE_MB`，与上传相同。

字节完全相同的邮件再次投递时，无论经由同一个来源还是两个来源，都只存储和处理一次。内置的 `celery-beat` 运行以下作业来维持处理流程：`specivo.tasks.inbound_mail.sweep_inbound_messages`（每分钟：处理丢失或到了重试时间的邮件）、`specivo.tasks.inbound_mail.poll_mail_sources`（每 `MAIL_IN_POLL_INTERVAL_SECONDS` 秒）和 `specivo.tasks.inbound_mail.purge_inbound_mail`（每天 02:45 UTC：清除超过保留期的原始文件和日志行）。如果你运行自己的 beat 调度器，这三个都要调度。

## 公开地址（APP_URL） {#public-address-app_url}

所有发往实例之外的地址，Specivo 都用 `APP_URL` 生成：邮件中的链接、[仓库集成](../integrations/repositories.md)的 Webhook URL、[单点登录](single-sign-on/index.md)提供商的重定向 URI 和后端通道登出（back-channel logout）URI，以及它的 [SCIM](single-sign-on/scim.md) 基础 URL。Specivo 从不采用浏览器所用的地址，因为客户端可以伪造它。把 `APP_URL` 设为人和其他系统访问 Specivo 所用的协议、主机和端口（非默认端口时），不带 `STEALTH_PREFIX`，然后重启：

```bash
# .env
APP_URL=https://specivo.example.com
```

默认值 `http://localhost:8030` 只在运行 Specivo 的机器上有效。当 `APP_URL` 为空或指向本机（`localhost` 或 `*.localhost` 名称、`127.0.0.1` 或其他回环地址、`::1`、`0.0.0.0`）时：

- 显示这些 URL 供复制的页面（项目的 **设置 → 仓库**，以及单点登录提供商的 **连接** 和 **预配（SCIM）** 区域）会显示警告和当前值；
- `DEBUG=false` 时，Web 应用和后台 worker 启动时各记录一条警告。

如果 `APP_URL` 是真实地址，但你是通过另一个主机名打开页面的，这些页面也会给出提示：你复制的 URL 带的是 `APP_URL` 的主机名，它未必能访问到这个实例。

## 路径前缀（STEALTH_PREFIX） {#path-prefix-stealth_prefix}

`STEALTH_PREFIX` 让整个实例在你选定的路径下提供服务，这样探测已知地址（`/login/`、`/api/v1/`、`/static/`）的扫描器什么都找不到：

```bash
# .env
STEALTH_PREFIX=/x7k2-tracker
```

它覆盖所有内容：网页及其样式表、脚本、字体和图片，API，[MCP](../ai-agents/connecting.md) 端点，仓库 Webhook，单点登录和 SCIM，健康检查，[实时更新的 WebSocket](#live-updates-websockets)，可安装应用（其起始页和作用范围）以及 API 文档。按上面的设置，用户在 `https://specivo.example.com/x7k2-tracker/` 登录，智能体连接 `https://specivo.example.com/x7k2-tracker/mcp/`。页面发出的每个链接、表单、重定向和请求都留在前缀之下，渲染后的 Markdown 中的链接（工作项引用、`[[wiki links]]` 和附件）也是如此。你在 Markdown 中自己写了路径的链接（`[spec](/issue/ACME-12/)`）同样会加上前缀；从地址栏复制的链接已经带有前缀，保持原样。

前缀之外的请求只会得到一个光秃秃的 `404 Not Found`，其中既不提 Specivo 也不提前缀。只有 `robots.txt` 和站点地图留在根路径，带前缀的实例永远不会被索引（见[搜索引擎](#search-engines)）。

- **格式。** 一个或多个路径段，由字母、数字、`.`、`_`、`~` 和 `-` 组成。开头的斜杠会自动补上，结尾的斜杠会去掉。它不能以 Specivo 自己使用的路径开头（`/api`、`/static`、`/projects`、`/login` 等）；设成这样的值时 Specivo 不会启动。`APP_URL` 中不要带前缀：Specivo 会自己加上。
- **反向代理。** 原样传递路径。代理把 `https://specivo.example.com/x7k2-tracker/...` 以 `/x7k2-tracker/...` 转发给 Specivo；不能去掉前缀，也不能改写它。内置 nginx 已经这样做了，并从 `.env` 读取同一个 `STEALTH_PREFIX`，用于它的缓存、健康检查、MCP 流式传输和 WebSocket 规则。在 `.env` 中写这个值时不要带结尾的斜杠。
- **修改前缀。** 修改后要重启。书签、已安装的应用、MCP 客户端设置、仓库 Webhook 以及在身份提供商（IdP）处登记的地址都还是旧路径，必须逐一更新。保存在 Markdown 中的链接仍然有效：Specivo 在渲染时加上前缀。

## 搜索引擎 {#search-engines}

默认情况下，搜索引擎不会索引任何内容。每个响应都带有 `X-Robots-Tag: noindex, nofollow, noarchive`，`/robots.txt` 的内容是 `Disallow: /`，`/sitemap.xml` 返回 404。

索引需要主动开启，而且只涵盖没有账户的访客本来就能阅读的页面。同时满足以下所有条件时，页面才可被索引：

1. **已开启搜索引擎索引**：勾选 **管理 → 设置 → 匿名访问** 中的复选框 **允许搜索引擎索引公开页面**，或设置 `SEARCH_ENGINE_INDEXING=true`。复选框优先于变量。
2. **已开启匿名访问**（同一卡片中的开关）。
3. **项目是公开的、处于活动状态，并且已选择加入**工作项、维基或两者的匿名访问。
4. **页面无需账户即可访问**：项目列表、项目页面、项目的工作项列表、工作项页面和维基页面。

无论怎么设置都保持 `noindex` 的内容：私有项目、未选择加入的项目、已归档的项目、私有工作项和评论、已登录访客看到的任何内容、登录页和密码页、错误页和重定向、管理页面、JSON API 和 MCP。搜索结果页，以及任何带查询字符串（筛选、排序、分页）打开的公开页面，都以 `noindex, follow` 发送：爬虫可以跟随其中的链接，但不索引这些页面。可索引的页面保留 `noarchive` 和 `Cache-Control: no-store`，并带有用 [`APP_URL`](#public-address-app_url) 生成的 `<link rel="canonical">`；工作项页面和维基页面还带有根据正文生成的简短 `<meta name="description">`。

在索引生效且至少有一个项目可读时：

- **`/robots.txt`** 允许 `/projects/`、可读项目的页面（`/projects/KEY/`）和工作项（`/issue/KEY-`），禁止其他一切，并给出站点地图的地址。
- **`/sitemap.xml`** 是站点地图索引。它指向 `/sitemaps/projects.xml`（项目列表、项目页面和工作项列表），以及每个项目的工作项和维基页面站点地图，每个最多 5,000 个 URL（`/sitemaps/KEY/issues-N.xml`、`/sitemaps/KEY/wiki-N.xml`）。其中只列出没有账户的访客能打开的工作项和维基页面，并附上最后修改时间。链接由 `APP_URL` 生成，所以要先把它设为公开地址。

变更在下一次请求时生效：关闭匿名访问或索引，或让某个项目退出，都会立即把它从 `robots.txt` 和站点地图中移除，并恢复 `noindex`。搜索引擎已经索引的页面，会按它们自己的节奏移除。

带 `STEALTH_PREFIX` 的实例永远不会被索引：`robots.txt` 和站点地图在根路径提供，会暴露前缀。

**让某个公开项目不被搜索引擎收录。** 索引是实例级的设置。要排除某个项目，同时让它仍然无需账户即可阅读，可以在管理设置 `robots_txt`（或 `ROBOTS_TXT`）中写入你自己的 `robots.txt`，它会替换自动生成的那份，例如：

```text
User-agent: *
Allow: /projects/$
Allow: /projects/ACME/
Allow: /issue/ACME-
Disallow: /

Sitemap: https://specivo.example.com/sitemap.xml
```

站点地图仍会列出每个可读的项目；如果介意这一点，去掉 `Sitemap:` 那一行。

**仓库动态。** 公开项目的工作项页面可以显示仓库动态：提交信息、分支名称和拉取请求标题。项目一旦可被索引，搜索引擎也能抓到这些文本。请在公开项目并开启索引之前想清楚。

## 搜索速率限制 {#search-rate-limits}

每次搜索都要在数据库中执行查询，混合搜索和语义搜索还要在服务器 CPU 上运行[嵌入模型](#semantic-search-model)（在 `celery-embeddings` worker 中，见[搜索查询在哪里生成向量嵌入](#query-embedding)）。因此，搜索按客户端地址限速，搜索页面和 REST 搜索端点（`GET /api/v1/search/`）都受限，覆盖所有搜索模式，有没有账户都一样。没有账户的人使用的搜索与其他人相同，默认是混合搜索，但范围只限于他们不登录就能阅读的内容。

| 变量 | 用途 / 默认值 |
|---|---|
| `SEARCH_RATE_LIMIT_ANONYMOUS_PER_MINUTE` | 一个客户端地址在未登录状态下每分钟可执行的搜索数。默认 `10`。 |
| `SEARCH_RATE_LIMIT_PER_MINUTE` | 一个客户端地址在已登录状态下每分钟可执行的搜索数。默认 `60`。这个值更高，是因为同一地址背后可能是整个办公室在共用。 |
| `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` | 查询的向量嵌入在 Valkey 中保留的秒数，这样重复的查询或翻到下一页结果时不必再次运行模型。默认 `300`；`0` 关闭缓存。 |

两种额度相互独立，搜索页面和 REST 端点共用它们：从一个换到另一个不会重新计数。IPv6 客户端按 /64 计数，与其他按地址的限制一样。只打开搜索页面而不搜索，不计数。

超过限制后，搜索页面显示一个简短的页面，说明搜索已暂停以及访客何时可以重试，状态码为 `429`，并带有 `Retry-After` 响应头（单位为秒）。REST API 返回 `429` 和常规的 JSON 错误，代码为 `rate_limit_exceeded`，带同样的响应头。其他受速率限制的网页也以同样的方式应答，只是措辞更通用。

在反向代理之后，要设置 [`TRUSTED_PROXIES`](#client-addresses-behind-a-proxy)，否则所有访客共用代理的额度。Valkey 不可用时，搜索不受限制，其他所有速率限制也一样；`RATE_LIMIT_ENABLED=false` 会关闭全部速率限制。

## AI 报告速率限制 {#ai-report-rate-limits}

AI 使用图表和支出报告要汇总一个人或一个项目的全部 AI 使用记录并换算金额，所以每个人每分钟有一个使用额度。该额度由“我的 AI 使用”（其中的图表）、项目和实例的 AI 支出报告页面、报告 API（`GET /api/v1/projects/{key}/ai-usage/report/` 和 `GET /api/v1/ai-usage/report/`，JSON 和 CSV）以及 MCP 报告工具共用。

| 变量 | 用途 / 默认值 |
|---|---|
| `AI_REPORT_RATE_LIMIT_PER_MINUTE` | 一个人每分钟可加载的图表和报告数。默认 `30`。 |
| `AI_REPORT_RATE_LIMIT_ADMIN_PER_MINUTE` | 管理员的同一限制，他们还要查看实例报告。默认 `120`。 |
| `AI_USAGE_CHART_CACHE_SECONDS` | “我的 AI 使用”图表数据在 Valkey 中为同一个人和同一组筛选条件保留的秒数。新增、编辑或删除的条目立即显示；期间变更的汇率、价格和套餐在这段时间内显示出来。默认 `60`；`0` 关闭缓存。 |

超过限制后，页面显示速率限制页面，API 返回 `429` 和代码 `rate_limit_exceeded`，两者都带 `Retry-After`。无论请求什么，一张图表最多 120 个点（按所显示条目的时间跨度，以日、周、月、季度或年为单位）；时间跨度很长而按日或按周分组的支出报告，会改为按周或按月分组。

## 代理之后的客户端地址 {#client-addresses-behind-a-proxy}

Specivo 在以下地方用到客户端的 IP 地址：按地址的速率限制（登录、单点登录、匿名读取、[搜索](#search-rate-limits)）、每个会话上显示的地址、API 密钥的 IP 允许列表，以及安全审计日志。在反向代理之后，连接来自代理。每层代理都会把它收到请求的来源地址追加到 `X-Forwarded-For` 请求头中，所以客户端地址就在这个请求头里。Specivo 相信什么，由两项设置决定：

- **`TRUSTED_PROXIES`**：连接到 Specivo 的代理的地址。只有来自这些地址的连接才可以指明客户端。来自其他任何地方的连接，无论发送什么请求头，连接方本身就是客户端。默认 `[]`：不信任任何地址。
- **`TRUSTED_PROXY_HOPS`**：Specivo 前面串联了几层代理。客户端就是 `X-Forwarded-For` 中从右往左数第这么多个的条目。它左边的所有内容都是客户端写的，会被忽略，所以谁都无法通过发送这个请求头来自选地址。默认 `1`。

请列出代理的确切地址，不要写整个私有网段：受信任网段内的任何主机都可以冒称任意客户端。

**这两项设置都关系到安全。** 如果 `TRUSTED_PROXY_HOPS` 大于实际的代理层数，或者受信任的网段比你的代理范围更宽，客户端就可以把自己编的地址写进 `X-Forwarded-For`，而 Specivo 会相信它。这样它就能绕过按地址的速率限制和 API 密钥的 IP 允许列表，并把任意地址写进审计日志。按地址记录的审计行（例如从第二个地址播放录制文件）有每人每小时的上限，所以变换地址无法刷爆审计日志，但日志中地址的可靠程度完全取决于这两项设置。

### 内置部署栈 {#the-bundled-stack}

内置 nginx 在启动时读取同样的两项设置（它的入口脚本把它们写入配置，值无效时 nginx 会报错停止）。之后它从 `X-Forwarded-For` 中取出客户端地址，用于自己的访问日志，以及录制文件和 MCP 的连接数限制（见[会议录制文件](#meeting-recordings)）。它对 `TRUSTED_PROXY_HOPS` 的处理不是数层数：nginx 从右往左跳过 `TRUSTED_PROXIES` 中的地址，取第一个它不信任的地址。只要客户端与 Specivo 之间的每层代理都列在 `TRUSTED_PROXIES` 中，这就与应用的结果一致。所以外层代理也要列进去（见[在 nginx 前面再加一层代理](#another-proxy-in-front-of-nginx)）。受此影响的只有连接数限制和 nginx 日志；应用自己的规则见上文。

`docker-compose.yml` 把 nginx 和 api 放在它们专用的网络 `proxy`（`10.213.47.0/29`）上，nginx 使用固定地址 `10.213.47.2`，并设置 `TRUSTED_PROXIES=["10.213.47.2/32"]`。Docker 自动分配的地址（例如 api 的地址）只从 `10.213.47.4/30` 中取，所以绝不会与 nginx 的地址冲突。这个网络上没有别的东西，api 不发布任何端口，nginx 会追加它看到的地址，所以无需改动即可工作。如果该网段在你的主机上已被占用（`docker compose up` 报 "Pool overlaps" 而失败），在 `.env` 中另选一个。三项要一起改，nginx 的地址要在子网之内、但在自动分配范围之外：

```bash
# .env
SPECIVO_PROXY_SUBNET=10.99.0.0/29
SPECIVO_PROXY_IP_RANGE=10.99.0.4/30
SPECIVO_NGINX_IP=10.99.0.2
```

`TRUSTED_PROXIES` 跟随 `SPECIVO_NGINX_IP`，除非你自己设置了它。这些都写在 `.env` 中：compose 文件不读取其他文件。

### 在 nginx 前面再加一层代理 {#another-proxy-in-front-of-nginx}

当 HTTPS 终结器或 CDN 把请求转发给内置 nginx 时，就有两层串联的代理。外层代理写入客户端地址，nginx 再追加外层代理的地址，所以要设置：

```bash
# .env
TRUSTED_PROXY_HOPS=2
# The outer proxy's address as the bundled nginx sees it. On the same host that is the
# gateway of the proxy network, 10.213.47.4 with the default subnet.
TRUSTED_PROXIES=["10.213.47.2/32","10.213.47.4/32"]
```

只有在其他任何东西都无法直接访问已发布端口时，信任网关才是安全的：把端口绑定到回环地址（见下文），或用防火墙挡住。否则直连的客户端可以在连接数限制上自选地址。

- **主机上的 nginx**（例如持有证书并转发到 `127.0.0.1:9933` 的那个）：`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 会追加客户端地址。随后内置 nginx 追加 Docker 连接它时所用的地址，即 `proxy` 网络的网关（默认子网下是 `10.213.47.4`）。如果希望外层代理丢弃客户端发来的请求头，用 `$remote_addr` 代替 `$proxy_add_x_forwarded_for`。
- **Caddy**：`reverse_proxy` 把 `X-Forwarded-For` 设为客户端地址，不会传递客户端发来的请求头，除非你配置了 Caddy 自己的 `trusted_proxies`。
- **Traefik**：追加客户端地址。入口点上的 `forwardedHeaders.insecure` 要保持关闭，这样客户端发来的请求头就不会被当成 Traefik 写的而原样放行。
- **Cloudflare**：追加访客地址。这时 nginx 必须只接受来自 Cloudflare 的连接（用防火墙把已发布端口限制在 Cloudflare 的地址段内），因为绕过 Cloudflare 的请求可以在多出来的那个条目中写入任何内容。

**Docker 的 userland proxy（用户态代理）。** Docker 通过 userland proxy 转发已发布端口时，到达 nginx 的连接来自 `proxy` 网络的网关（默认子网下是 `10.213.47.4`），而不是客户端。这样在 nginx 和应用看来，所有客户端都是同一个地址：按地址的限制和审计日志无法区分客户端。按下文的方法用审计日志检查。在 Linux 上，在 `/etc/docker/daemon.json` 中关闭 userland proxy（`{"userland-proxy": false}`，然后重启 Docker），连接就会保留客户端地址。如果你的 Docker 主机做不到这一点，就在前面保留一层外层代理，并按上面的设置配置。

如果使用 `TRUSTED_PROXY_HOPS=1` 且有外层代理，每个客户端看起来都是外层代理的地址。外层代理与 Specivo 在同一台主机上时，这个地址就是 `proxy` 网络的网关，默认子网下是 `10.213.47.4`。**如果审计日志、会话列表或“上次登录”地址只显示这一个地址，你需要 `TRUSTED_PROXY_HOPS=2`。** 这样的状态是安全的，但所有人共用一个速率限制桶，API 密钥的 IP 允许列表无法区分客户端，审计日志也看不出请求来自哪里。如果跳数大于实际的代理层数，客户端就能自选地址。请准确数清楚。

如果外层代理是唯一入口，内置 nginx 只发布在回环地址上。否则直接连接已发布端口的客户端会绕过外层代理，并可以在本该由外层代理写入的条目中填任意地址：

```bash
# .env
SPECIVO_PORT=127.0.0.1:9933
```

这时外层代理转发到 `127.0.0.1:9933`。用防火墙规则只允许外层代理访问该端口也可以。

要检查设置是否正确，从另一台设备登录，或发送一个带错误 API 密钥的请求，然后打开 **管理 → 审计日志**：最新一行显示的必须是那台设备的地址，而不是 `10.213.47.4`。

### 不使用内置 nginx {#without-the-bundled-nginx}

如果你自己的代理（nginx、Caddy、Traefik）直接连接 api，把 `TRUSTED_PROXIES` 设为该代理的地址，并保持 `TRUSTED_PROXY_HOPS=1`。对 nginx 来说，常用的 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 是正确的：它会追加客户端地址。

```bash
TRUSTED_PROXIES=["192.0.2.10/32"]
```

## 日历订阅 {#calendar-feeds}

用户可以通过一个保密的订阅地址，在日历应用中订阅自己在 Specivo 中的日期（见[日历订阅](../getting-started/calendar-feeds.md)）。订阅默认开启。

### 关闭或开启订阅 {#turn-feeds-off-or-on}

要为整个实例关闭订阅，依次打开 **管理**、**设置**，在 **日历订阅** 卡片中选择 **关闭**，然后确认。或者以管理员身份调用 API：

```bash
curl -X PATCH https://specivo.example.com/api/v1/admin/settings/calendar-feeds/ \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

订阅关闭期间，每个订阅地址都返回 404，谁都不能创建订阅或为订阅更换新地址；用户仍可以列出和吊销自己的订阅。重新开启（**开启**，或 `{"enabled": true}`）后，原有地址恢复可用。对同一地址发送 `GET` 可以查询订阅是否开启。

每次变更都会以 `calendar_feeds_switch_changed` 记入[审计日志](audit-log.md)，包含新旧状态和活动订阅的数量。关闭订阅也可以用管理员的 API 密钥完成，便于事件响应自动化；开启订阅则需要管理员处于登录状态，因为它会让所有现有地址恢复可用。通用的 `PATCH /api/v1/admin/settings/` 不再修改 `calendar_feeds_enabled`：它返回 422 `setting_managed_elsewhere`，并指明这个端点。

### 吊销某个人的订阅 {#revoke-a-persons-feeds}

要让某个人的所有订阅地址失效而不停用账户（手机丢失、订阅地址被贴到了不该贴的地方），依次打开 **管理**、**用户**、该用户，在 **日历订阅** 卡片中选择 **吊销全部日历订阅**，然后确认。或者从已登录的会话中调用：

```bash
curl -X POST https://specivo.example.com/api/v1/admin/users/42/calendar-feeds/revoke/ \
  -H "Authorization: Bearer $ADMIN_SESSION_TOKEN"
```

应答中给出吊销了多少个订阅（`{"revoked": 2}`）。使用 API 密钥会得到 403 `api_key_not_allowed`，也没有对应的 MCP 工具。吊销操作以 `calendar_feeds_revoked` 记入审计日志，只记数量，从不记地址。其他人的订阅不受影响；此人之后可以创建新的订阅。此人的会话保持不变。

### 让某个人在所有设备上退出登录 {#sign-a-person-out-everywhere}

该用哪个按钮：只是订阅地址泄露时，用 **吊销全部日历订阅**；怀疑账户正被他人使用时，用 **在所有设备上退出登录**。后者一步结束此人在所有设备上的全部会话，并吊销其所有日历订阅。依次打开 **管理**、**用户**、该用户，在其卡片中选择 **在所有设备上退出登录**，然后确认。或者从已登录的会话中调用：

```bash
curl -X POST https://specivo.example.com/api/v1/admin/users/42/sign-out-everywhere/ \
  -H "Authorization: Bearer $ADMIN_SESSION_TOKEN"
```

应答中给出两个数量（`{"sessions_revoked": 3, "calendar_feeds_revoked": 2}`）。此人待确认的邮箱地址变更和未使用的密码重置链接也随之失效。API 密钥、密码和账户状态不变：有需要的话，再另行重置密码或停用账户。要让你自己在所有设备上退出登录，请使用你自己的会话页面。使用 API 密钥会得到 403 `api_key_not_allowed`，也没有对应的 MCP 工具。该操作以 `member_change` 记入审计日志，动作为 `signed_out_everywhere`，并带有两个数量。

凡是会让某人的其他凭据失效的操作，Specivo 也会自动吊销其订阅：管理员重置密码（在管理页面、通过 API 或 `make reset-password`）、旧版密码到期、此人被强制修改密码、通过“忘记密码”邮件链接重置、此人邮箱地址变更（本人确认，或由管理员设置）、“在所有设备上退出登录”（本人发起的 `POST /api/v1/auth/logout-all/`，或管理员发起）、停用账户，以及身份提供商移除此人（SCIM，或设为取消预配的后端通道登出）。这些操作各自的审计条目中都会以 `calendar_feeds_revoked` 记录被吊销的订阅数量。重新启用账户不会恢复订阅：账户当时仍有的订阅会在那时被吊销。用户自己修改密码时，订阅保留。

### 代理日志中的订阅地址 {#feed-addresses-in-proxy-logs}

订阅的密钥是其 URL 路径的一部分（`/calendar/feeds/<token>.ics`，位于 `STEALTH_PREFIX` 之后）。内置 nginx 和 Specivo 自己的日志只保留它的前 8 个字符。你放在 Specivo 前面的代理则会记录完整路径，除非你另行配置。对 nginx 来说，在访问日志中截断令牌，并把该路径的错误日志级别限定为严重错误：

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

通过 MCP（Streamable HTTP，位于 `/mcp/`）连接的 AI 智能体持有一个会话，并在每个请求的 `Mcp-Session-Id` 请求头中指明它。Specivo 把每个会话保存在 Valkey 中，所以智能体所在的电脑休眠、网络连接中断或 Specivo 重启之后，会话依然存在：智能体带着会话 id 回来时，会话照常可用。

| 变量 | 用途 |
|---|---|
| `MCP_SESSION_TTL_SECONDS` | 会话在多久不使用之后过期。每个请求都会重新开始计时，所以使用中的会话永不过期。默认 `604800`（7 天）。过期之后，智能体的下一个请求会得到 HTTP 404，MCP 客户端随后会自行打开新会话。 |
| `MCP_SESSION_IDLE_TIMEOUT_SECONDS` | 未使用的会话在内存中保留多久。只是释放内存：下一个请求会从 Valkey 重建会话。默认 `3600`（1 小时）。 |

只有缓存服务器把数据保存到磁盘时，会话才能在它重启后保留。内置 Valkey 会这样做（append-only file）；外部 Redis 服务器没有这样做时，Specivo 会在启动时记录一条警告。没有持久化的话，缓存服务器重启时已连接的智能体会开始新会话。

旧版 SSE 传输（`/mcp/sse/`）不保存会话：事件流断开后，智能体会重新连接并继续工作，但它在流中断期间发送的请求会失败一次。在智能体支持的情况下，请把它们配置为使用 Streamable HTTP（`"type": "http"`，URL 以 `/mcp/` 结尾）。

### Specivo 前面的代理 {#proxies-in-front-of-specivo}

MCP 响应是流式传输的。内置 nginx 已为此配置好。如果 Specivo 前面还有其他代理（Caddy、Traefik、负载均衡器、Cloudflare），请确保它对 `/mcp/`：

- **不缓冲响应。** nginx：`proxy_buffering off;`。Specivo 还会发送 `X-Accel-Buffering: no`，基于 nginx 的代理会遵从它。
- **允许长时间保持的响应。** 智能体在连接期间一直保持着一个流，Specivo 每 15 秒在流上发送一次保活消息。读取超时至少一分钟就够了；内置 nginx 使用 `proxy_read_timeout 24h;`。
- **使用 HTTP/1.1 或更高版本连接 Specivo**，并启用 keep-alive。nginx：`proxy_http_version 1.1;` 和 `proxy_set_header Connection "";`。
- **接受最大 4 MB 的请求体。** 对于更大的 MCP 请求，Specivo 在读取之前就以 HTTP 413 拒绝；在检查 API 密钥之前不读取请求体；请求体超过 60 秒仍未传完时返回 408（最大的工具调用是 1 MB 的转录文本导入，绰绰有余）。内置 nginx 在 `/mcp/` 上设置了 `client_max_body_size 4m;`，并且和大多数代理一样，先收完整个请求体再转发请求，所以密钥检查发生在代理收到请求体之后；前面的代理可以更早地拒绝更大的请求体，但不应拒绝更小的。
- **允许每个客户端有足够多的打开连接。** 内置 nginx 允许每个客户端地址有 64 个打开的 `/mcp/` 连接，超过后返回 HTTP 429（`limit_conn specivo_mcp 64;`）。一个智能体持有一个事件流，另外每个运行中的工具调用占一个连接，而 Specivo 最多同时运行 64 个工具调用，所以这只是防止单个地址同时占着大量未传完的请求体。如果前面的代理不把客户端地址传给 nginx，所有客户端就共用代理的地址和这一个限制：在 nginx 上调高它，或者改为在那层代理上做按客户端的限制。

智能体的事件流只在其 API 密钥可用期间保持打开：只有当前有效的密钥才能打开流；密钥被吊销或过期（或其所有者被停用）后，已打开的流会在一分钟内关闭。每个工具调用也都会检查密钥。

代理切断流不会结束会话：智能体会重新连接并继续工作。

## 会议录制文件 {#meeting-recordings}

一场会议可以保存一个音频或视频录制文件（MP3、M4A/MP4、Ogg、WAV 或 WebM），大小不超过 `MEETING_MEDIA_MAX_SIZE_MB`（默认 500 MB）。其他附件仍限制在 50 MB。

- **内置 nginx** 只对上传路由 `/api/v1/projects/<key>/meetings/<n>/media/`（如果设置了 `STEALTH_PREFIX`，则在其之后）把 50 MB 的请求体限制提高到固定上限 2 GB。它把请求体边接收边传给 Specivo，不缓冲到磁盘。Specivo 在读取请求体之前检查调用者，并自己执行 `MEETING_MEDIA_MAX_SIZE_MB`（最大 `2000`），所以你只需要在 `.env` 中修改限制。
- **Specivo 前面你自己的代理**（主机上的 nginx、Caddy、Traefik、负载均衡器或 CDN）必须在该路由上接受大小为 `MEETING_MEDIA_MAX_SIZE_MB` 加 1 MB 的请求体。nginx：在该路由的 `location` 中（或对整个 server）设置 `client_max_body_size 501m;`。Caddy 和 Traefik 默认没有请求体限制。许多 CDN 把上传限制在 100 MB；在它们后面要把 `MEETING_MEDIA_MAX_SIZE_MB` 设得更低。超过代理限制的上传会被代理用它自己的 `413` 页面拒绝。
- **播放和下载连接**（`.../media/stream/` 和 `.../media/download/`）按客户端地址限制：同时打开 20 个，超过后返回 `429`。这里的地址是客户端的地址，由上文的代理设置决定；IPv6 客户端按 /64 网络计数，所以拥有多个地址的同一台主机只有一份额度。整个实例可同时保持 200 个播放或下载连接。客户端 60 秒不读取时，内置 nginx 会放弃该连接（这是它的默认值，在这些路由上显式设置；每次写入都会重新计时，所以读得慢但一直在读的不会被切断）。
- **上传连接**（`.../media/`）在内置 nginx 中也有限制：每个客户端地址同时打开 4 个（计数方式与播放相同，IPv6 按 /64），这为同一地址后面的第二个人留出了余地；整个实例 200 个；超出的得到 `429`。只统计上传，删除录制文件不计。nginx 在 Specivo 检查发送者身份之前就统计连接，所以这 200 个只是兜底：真正起作用的实例级上限是下面的 `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL`（默认 20），由 Specivo 在认证之后统计。下面的每用户上传上限同样适用。与播放一样，如果前面有 nginx 不信任的你自己的代理（见[代理之后的客户端地址](#client-addresses-behind-a-proxy)），所有客户端共用一个地址，整个实例同时只能有 4 个上传。Specivo 在请求体到达之前就拒绝上传时，nginx 停止转发请求体，在应答之后关闭连接，并在最多 10 秒内丢弃客户端仍在发送的内容（`lingering_time`，在该路由上设置）；在此之前，该连接仍计入限制。
  不使用内置 nginx 时，Specivo 的拒绝应答带有 `Connection: close`，Specivo 在应答发出后直接关闭连接，而不是读完剩余的请求体。你自己的代理如果是把请求体流式转发给 Specivo 的，也会就此停止；如果是先缓冲整个请求体的（nginx 的默认行为，`proxy_request_buffering on`），那它已经把请求体全部收下了。
- **每用户的播放和下载：** `MEETING_MEDIA_MAX_STREAMS_PER_USER`（默认 10，`0` 关闭）限制一个用户同时打开的播放和下载响应数，不论来自哪些地址，这样单个账户无法独占实例的 200 个连接。请求从被接受时开始计数，直到最后一个字节发出、请求失败或客户端断开；播放器的每个范围请求只在打开期间计数，`HEAD` 请求不计数。超出的请求得到 `429`，代码为 `media_streams_busy`，带 `Retry-After: 5` 响应头，并且不写入审计日志。API 客户端应等待这么久之后重试。会议页面和发言人页面上的播放器会自行重试：5 秒后重试，最多三次，播放器下方有一条简短提示；最后一次尝试之后，提示会说明在其他标签页或应用中打开的录制文件太多，并提供 **重试** 按钮重新开始。通过 API 密钥发出的请求计入密钥所代表的人：某人自己的密钥，或为其工作的智能体，共用此人的额度，所以一个人的浏览器标签页、API 密钥和智能体合计最多占用这么多；不为任何人工作的智能体有自己的额度。计数保存在 Valkey 中；连不上 Valkey 时，允许播放并记录一条警告。
  响应不能靠慢慢读取来占住名额。下载在开始满 60 秒之后，如果最近 60 秒内的发送速度低于每秒 8 KiB，就会被结束。播放只统计 Specivo 等待播放器读取的时间，因为浏览器会预读，之后停止读取直到播完手头的内容，而暂停的播放器什么都不读：一次等待持续 2 分钟（播放器停止了读取），或者播放器在 60 秒的这类等待中读取速度低于每秒 8 KiB 时，播放响应会被结束（只要播放器自上次暂停以来已读取至少 480 KiB，30 秒或更长的等待算作暂停，不算慢速读取）。两者无论多快，都在 6 小时后结束。Specivo 会重置连接，丢弃仍在排队等待发给读取方的内容。内置 nginx 在把已从 Specivo 收到的内容（最多几 MB）转发完之后关闭它这一侧：已停止读取的读取方会被 nginx 的 60 秒发送超时断开，细水长流式读取的读取方也只能多保持这么一点时间。Specivo 立即释放名额，并以 `INFO` 级别记录两行日志：`Ended a file response`，带原因（`too_slow`、`stalled` 或 `too_long`），以及 `Reset the connection of an answer cut on purpose`。两者都不需要告警。其他未完成的应答也以同样方式重置，并仍由 uvicorn 以 `ERROR` 级别记录（`ASGI callable returned without completing response.`）。审计日志中不写入任何内容。连接被这样结束的浏览器播放器在需要更多数据时会用范围请求再次请求，从停下的地方继续，播放不会中断；下载管理器也是如此。短的范围请求永远不受影响。读取方暂停 60 秒时，内置 nginx 也会关闭连接。重置依赖镜像中的 uvicorn 选项 `--http specivo.core.http_protocol:AbortingHttpToolsProtocol`；如果你自己运行 uvicorn 而没有带上它，连接要等读取方取走已排队的内容之后才会关闭。
- **单个文件之外的限制**，每项都可以用 `0` 关闭，并且都在录制文件存储之前拒绝，磁盘上不留任何内容：
  - `MEETING_MEDIA_PROJECT_QUOTA_GB`（默认 20）限制一个项目所有会议的录制文件总量，包括上传者无法打开的会议。会导致超出配额的上传得到 `413`，代码为 `media_quota_exceeded`（单个文件超过 `MEETING_MEDIA_MAX_SIZE_MB` 时仍是 `media_too_large`）。替换会议的录制文件时，旧文件按已释放计算。调低配额不会删除任何内容，只会拒绝新的上传。
  - `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS`（默认 2）限制一个用户同时进行的录制文件上传数：超出的得到 `429` `media_uploads_busy`，带 `Retry-After` 响应头。代表某人操作的智能体计入该人的额度，所以一个人自己的密钥、浏览器和智能体共用这两个上传名额。
    计数保存在 Valkey 中；连不上 Valkey 时，允许上传并记录一条警告。
  - `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL`（默认 20）限制整个实例同时进行的录制文件上传数。上传只有在通过认证、有权操作该会议并且没有超出其用户自己的上限之后才占用名额，所以没有有效凭据的请求永远不会占用名额。超出的同样得到 `429` `media_uploads_busy`，带 `Retry-After: 30`；连不上 Valkey 时允许上传，同上。内置 nginx 还把上传限制在每个客户端地址 4 个打开的连接、整个实例 200 个；这 200 个是在登录之前统计的兜底值，所以这项设置要低于 200。Specivo 前面你自己的代理可以再加一层它自己的上限，同样要高于这项设置。
  - `MEETING_MEDIA_MIN_FREE_GB`（默认 2）让附件目录所在的卷保留这么多可用空间。Specivo 在上传之前检查（按客户端声明的大小计算；未声明时按允许的最大上传 `MEETING_MEDIA_MAX_SIZE_MB` 计算），每写入 1 MB 之后再检查，文件全部到达后再检查一次：会导致可用空间低于该值的上传得到 `507` `insufficient_storage`，已写入的部分文件会被删除。附件与 PostgreSQL 共用一个卷时，要让它远大于零，这样磁盘写满也不会使数据库停摆。这里的大小是二进制单位：1 GB 是 1024³ 字节。
- **上传速度：** 上传必须在每 60 秒内保持至少 8 KiB/s 的传入速度（第一分钟之后开始计算），最多可暂停 60 秒，并且必须在按 256 KiB/s 传完其大小所需的时间内结束（按声明的大小计算，未声明时按 `MEETING_MEDIA_MAX_SIZE_MB`），但至少给 10 分钟：默认的 500 MB 约为 33 分钟。更慢的上传得到 `408` `request_timeout`，其部分文件被删除，上传名额被释放。worker 崩溃后留下的部分文件，在约 2 小时 45 分钟无人改动之后由每小时运行的作业删除。该作业把文件的修改时间与自己的时钟比较：API 和媒体 worker 运行在不同主机上并共用附件卷时，要让它们的时钟保持同步（NTP）。
- **播放和下载**有各自的路由：`/api/v1/projects/<key>/meetings/<n>/media/stream/` 用 HTTP 范围请求播放录制文件，所以可以跳到任意位置；`.../media/download/` 用于下载。两者都对所有可以打开该会议的人开放，并记入[审计日志](audit-log.md#meeting-recordings)。通用的附件路由（`/api/v1/attachments/<id>/...`）从不提供录制文件。内置 nginx 原样传递 `Range`，不缓冲也不缓存，在这两个路由上每个客户端地址最多允许 20 个打开的连接（超过后返回 `429`）。代理默认会传递 `Range` 请求头；不要去掉它，也不要缓存这些响应。nginx 按连接到它的地址统计连接数：在你自己的代理之后，或由 Docker 的 userland proxy 发布 nginx 端口时，所有客户端共用一个地址，所以如果有很多人同时播放录制文件，请调高 `nginx/default.conf` 中的 `limit_conn`。
- **保留期：** 项目经理可以设置 `meeting_media_retention_days`（项目设置，`PATCH /api/v1/projects/<key>/`）。worker 每天一次删除该项目中举行时间（按结束时间，没有则按开始时间）早于该天数的会议的录制文件。转录文本保留。`0`（默认）表示保留录制文件。上传到一场已经超过该期限的会议的录制文件，会在下次运行时被删除。
- **客户端：** 浏览器会话上传录制文件时会发送 `X-CSRF-Token` 请求头，Specivo 自己的页面就是这样做的；没有它，上传会立即以 `403` 被拒绝，Specivo 绝不会到请求体中去找 `csrf_token` 表单字段。API 密钥两者都不需要。

### 录制文件元数据（ffprobe） {#recording-metadata}

每次上传之后，Specivo 在后台用 `ffprobe`（FFmpeg 的一部分）读取录制文件的实际时长、容器格式和编解码器。之后会议页面会显示录制文件有多长、当前的浏览器能否播放，以及转录文本是否超出了录制文件的结尾。探测运行之前，元数据处于 **等待中** 状态。

- **内置：** `celery-media` 使用标签以 `-media` 结尾的镜像。镜像中包含 Debian 的 `ffmpeg` 软件包，以提供 `ffprobe`。
- **隔离：** ffprobe 解析的是用户上传的文件，所以它只在 `celery-media` 容器中运行：
    - 没有 `.env`，没有数据库 URL，也没有 `SECRET_KEY`；
    - 它唯一的网络是 `media`，只能访问 Valkey，别的都访问不了（没有数据库，没有互联网）；
    - 在 Valkey 中，它以自己的用户 `specivo-media`（密码为 `MEDIA_VALKEY_PASSWORD`）登录，该用户只能使用 `media` 队列和 `media:*` 键。它读不到会话、令牌和缓存，改不了消息的去向，也不能给其他 worker 排入任务：它把每个结果放在 `media:result:<task>` 下，主 worker 最多读取其中的 64 KiB，并在保存任何内容之前先做检查。结果一小时后过期。剩余的风险：被攻破的媒体 worker 仍可以用自己的键占满 Valkey 的内存，直到这些键过期；Valkey 内存警告（`/health/` 中的 `redis_memory`、`VALKEY_MEMORY_WARN_MB`）会反映出这一点；
    - 它只能看到录制文件（`attachments/meeting-media`），而且是只读的，看不到数据目录中的其他任何文件；
    - 只读的根文件系统，没有 Linux capabilities，uid 10001，并有 CPU、内存和进程数限制（`MEDIA_WORKER_CPUS`、`MEDIA_WORKER_MEMORY`）；
    - worker 进程不可转储，所以 ffprobe 虽然以同一用户运行，也无法通过 `/proc` 读取它的环境变量（Valkey 密码）或内存。在无法这样设置的环境中，worker 不会启动，任何工具都不会运行；
    - worker 进程自身一次只运行一个任务（`--pool=solo`），它是容器的 PID 1：被劫持的 ffprobe 既杀不掉它也停不了它，而 ffprobe 留下的任何东西，即使在其进程组之外，也会在运行结束后被杀掉。

    每次 ffprobe 运行还有自己的限制，在启动前用 `prlimit` 设置：墙上时钟时间 `FFPROBE_TIMEOUT_SECONDS` 秒（到时其进程组被杀掉）、CPU 秒数、`MEDIA_TOOL_MEMORY_MB` 的内存、1 MiB 的输出、64 个打开的文件，并且不产生核心转储。它只读取允许的媒体类型对应的解复用器（不读取会打开其他文件的播放列表或 concat 列表），环境变量是干净的。离开 worker 的只有固定的失败代码，绝不包含 ffprobe 自己的消息；它返回的元数据不含自由文本：流类型、容器、编解码器和 profile 名称都取自固定列表，版本号符合一个简短的模式，其余都是有范围限制的数字。主 worker 拒绝其他任何结果。

    **沙箱：** ffprobe 在由内核强制执行的沙箱中运行，解码器的漏洞无法把它关掉：

    - 由 worker 打开录制文件，再把已打开的文件交给 ffprobe；ffprobe 不接收文件名；
    - **Landlock** 只允许 ffprobe 按路径打开它的系统库（`/usr` 等）和它自己的可执行文件：打不开其他录制文件，打不开 `/proc`，也打不开 `/tmp`。它不能以写入方式打开任何文件，也不能创建、重命名或删除任何文件；它唯一的输出是写到 worker 交给它的标准输出和标准错误；
    - **seccomp** 拒绝以下操作：套接字、`ptrace`、读写其他进程的内存、`io_uring`、以写入方式打开任何文件、修改文件的大小、权限、属主、时间或扩展属性、向 ffprobe 自身以外的任何进程发信号、监视目录（`inotify`、`fanotify`），以及 ffprobe 根本用不到的内核接口（匿名内存文件、密钥环、BPF、`userfaultfd`、性能计数器、命名空间和挂载）。

    这需要启用了 Landlock 的 Linux 5.13 或更高版本（2022 年以来的大多数发行版都满足；检查 `cat /sys/kernel/security/lsm` 的输出中有没有 `landlock`）、seccomp 配置允许 Landlock 调用的容器运行时（当前的 Docker 版本都允许；不允许的话，worker 的启动日志行会说明），以及能读取已打开文件的 ffprobe 6.0 或更高版本（`-media` 镜像带有 FFmpeg 7.1、`prlimit` 和 libseccomp）。`docker compose logs celery-media` 中的启动日志行还会给出内核的 Landlock 版本：从版本 3（Linux 6.2）起，Landlock 自己拒绝截断文件；从 4（6.7）起拒绝 TCP；从 6（6.12）起拒绝向沙箱外发信号；在更早的内核上，这三项都由 seccomp 覆盖。只要缺少任何一部分，就什么都不运行：worker 启动时记录 "ffprobe cannot be sandboxed here (…)"，元数据显示为 **不可用**，原因为 `sandbox_unavailable`；与其他可能自行消失的失败一样，它会被重试（见下文的**重试**）。`MEDIA_ALLOW_UNSANDBOXED=true` 允许 ffprobe 在无法启用沙箱的主机上不带沙箱运行；它是为开发机（macOS）准备的，绝不能用于服务器，Linux 上的 `celery-media` worker 会忽略它。

    **剩余风险：** ffprobe 只能通过已打开的文件看到它正在探测的那个录制文件，但 `celery-media` worker 进程自身仍以只读方式挂载着所有录制文件。沙箱内的解码器漏洞够不到它们。被探测文件借自身元数据能带出去的信息与以前一样：那些数字（时长、码率、大小、时间），每次探测大约一千比特，对该文件所属会议的读者可见，而他们本来就可以下载这个录制文件。
- **`MEDIA_VALKEY_PASSWORD`：** 由 `make configure` 生成。内置 Valkey 每次启动时都用它创建 `specivo-media` 用户；`.env` 中没有它时，Compose 会报 "MEDIA_VALKEY_PASSWORD is not set" 并停止。
- **使用自己的 Valkey：** 如果 `REDIS_URL` 指向部署栈之外的服务器，要在那台服务器上按 `docker-compose.yml` 中的规则（`user specivo-media` 那一行）创建该用户，设置 `MEDIA_REDIS_URL=redis://specivo-media:<password>@<host>:6379/0`，并在 `docker-compose.override.yml` 中把 `celery-media` 接入一个能访问该服务器的网络。
- **不使用 Docker：** 从发行版安装 FFmpeg（`apt install ffmpeg`、`dnf install ffmpeg`、`brew install ffmpeg`），或设置 `FFPROBE_PATH`。最好的做法是为媒体队列单独运行一个 worker：以无法访问数据库和互联网的非特权用户运行，环境变量中只有 `REDIS_URL`（使用类似 `specivo-media` 的 Valkey 用户）、`SPECIVO_MEDIA_WORKER=1` 和上面的变量，对录制文件目录有读取权限（`MEDIA_INPUT_DIR`，默认 `data/attachments/meeting-media`），并用 `celery -A specivo.tasks worker --queues=media --pool=solo --without-gossip --without-mingle --without-heartbeat` 启动。小规模部署也可以改在主 worker 中运行探测：设置 `MEDIA_QUEUE=celery` 和 `MEDIA_ALLOW_UNISOLATED=true`，并用 `-media` 镜像运行 `celery-worker`（使用 Docker 时，只有该镜像包含 ffprobe）。这样不需要 ACL 用户，但 ffprobe 会与你的数据库凭据和密钥运行在一起；不设置 `MEDIA_ALLOW_UNISOLATED` 时，该 worker 会拒绝运行探测，元数据显示为 **不可用**。
- **没有 ffprobe**（未安装，或 `FFPROBE_PATH` 指向不存在的位置）：录制文件仍可照常上传和播放；其元数据为 **不可用**，不会删除任何内容。
- **检查：** 管理控制台有一张 **媒体元数据** 卡片，显示媒体 worker 报告的 ffprobe 版本（它在启动时和每小时各报告一次；报告三小时后过期）；如果 worker 没找到 ffprobe，或者没有 worker 报告，则显示相应提示。`docker compose logs celery-media` 中有同样的一行（"Media tools: ffprobe ..."）。只有在有媒体 worker 报告过的情况下，探测任务才会入队，这样它们就不会堆积在没人读取的队列中：在此之前，录制文件保持等待中状态。
- **重试：** 每小时运行的作业会把丢失的探测（消息代理或 worker 当时不可用）和因可能自行消失的原因而失败的探测（文件缺失、超时、没有 ffprobe）在六小时后重新入队，最多尝试五次；之后录制文件显示为 `failed`，原因为 `gave_up`。升级之前存储的录制文件也由同一个作业探测。
- **重新探测：** 修复原因之后（安装了 ffprobe、修好了挂载、启动了媒体 worker），已放弃重试或发现 ffprobe 不可用的录制文件不会自动重新探测。这时管理控制台的 **媒体元数据** 卡片会显示这类文件的数量和 **重新探测** 按钮；在主机上，运行 `make reprobe-media`（在运行中的 `api` 容器内：`docker compose exec api python -m specivo.cli.reprobe_media`；`--count` 只统计数量）。两种方式都会处理每个 `failed: gave_up` 和每个 `unavailable` 的录制文件，绝不处理其他失败（也不处理曾让 ffprobe 崩溃的文件），重置其尝试次数并把探测入队：立即入队 100 个，之后由每小时的作业每小时最多入队 100 个，并沿用其自身的重试机制，所以积压较多时需要几个小时。已处于等待中的录制文件不受影响。对于单场会议，管理员可以在会议详情（**元数据**）中看到录制文件的元数据状态；只要它因任何原因失败或不可用，包括 `unreadable` 和 `ffprobe_crashed`，就会显示 **重新探测**。如果 ffprobe 再次发现文件无法读取，上传的文件会被删除，与上传时一样。探测时让 ffprobe 崩溃的录制文件在有一次探测成功之前只能下载；探测成功后，它恢复在线播放，审计日志记录 `meeting_media_download_only_lifted`。管理 API 提供相同的操作（`POST /api/v1/admin/meeting-media/reprobe/`、`POST /api/v1/admin/meeting-media/{meeting_id}/reprobe/`）。每个请求都以 `meeting_media_reprobe_requested` 记入审计。

### 无法读取的上传文件会被删除 {#rejected-recordings}

如果 ffprobe 读取上传的文件后判定它不是带声音的录制文件，Specivo 会立即删除该文件。会议显示 `media_rejected` 和原因，转录文本保留：

- `unreadable`：ffprobe 报告数据无效：文件损坏、被截断，或者根本不是媒体文件（比如一个命名为 `.mp3` 并通过了类型检查的文本文件）；
- `no_media_streams`：容器中既没有音频也没有视频；
- `no_audio_stream`：没有声音的视频。保存会议是为了留下说过的话，而转录需要音频，所以无声视频不予保留。

删除操作以 `meeting_media_rejected` 记入审计，包含会议、文件的 id、原因，以及 Specivo 自己对文件开头字节的检查结果（`main_side`：这些字节看起来也不像可接受的媒体类型时为 `agree`，否则为 `disagree`）。这项检查只做记录，不会推翻判定结果。文件名从不记入日志。重新上传文件（必要时先转换格式）即可替换。

其他任何情况都不会删除上传的文件：没有 ffprobe 或媒体 worker、超时、ffprobe 因触及限制被杀掉或崩溃、无法打开文件（权限问题），或者以其他任何方式失败但没有报告数据无效时，文件都会保留并可播放。可能自行消失的失败会被重试；崩溃不会重试，这样专门构造来搞垮解析器的文件就不会被一遍遍地解析。让 ffprobe 崩溃的文件会保留，但对任何人都永不播放，包括管理员：它只能被下载（作为 `application/octet-stream`），会议页面会说明原因。相同的字节（通过 SHA-256 比较）再次上传到任何项目的任何会议时，从上传那一刻起就只能下载，不等它自己的探测运行。上传者看到的是通常的提示，看不到另一个文件的任何细节（其项目、会议或上传者），不过在自身探测运行之前就只能下载的录制文件确实会提示：相同的字节曾在本实例的某处让 ffprobe 崩溃。审计日志记录 `meeting_media_download_only_inherited`。这项检查依赖原始文件仍然存在：原始文件一旦被删除或替换，相同的字节在自身探测等待期间又可以播放。与任何只能下载的录制文件一样，这个副本只有在针对它的探测成功之后才恢复在线播放。

**已接受的风险：** 判定结果来自媒体 worker，而它解析的是不受信任的文件。通过解码器漏洞被劫持的媒体 worker，可以把交给它的录制文件（新上传的文件和失败探测的重试）判为无法读取，从而使其被删除。**异常的数量**会让这种情况暴露出来：整个实例一小时内超过 10 次拒绝会记录一条警告，管理控制台的 **媒体元数据** 卡片会显示 "Unusual number of rejected recordings"。请保留数据目录的备份。

### 按原样播放上传的文件 {#playing-uploads}

Specivo 按上传时的原样播放录制文件。下载时使用上传时嗅探出的内容类型（只有允许的媒体类型可以播放，其他一律作为下载处理），并带有 `nosniff`、沙箱化的 Content-Security-Policy 和 `Cross-Origin-Resource-Policy: same-origin`。这意味着：

- 精心构造的文件可以针对播放者电脑上浏览器媒体解码器的漏洞下手。
- 录制文件可能带有个人元数据，例如位置、设备或所有者姓名，每个读者都可以把它下载下来。
- Specivo 的文件响应头能阻止文件在本站点上作为网页运行，但保护不了解码器。

如果某个项目的读者你无法担保，就只让你信任的人向它上传录制文件，或者在上传之前先转换录制文件。管理、设置中的 **会议录制文件** 也有同样的说明。

## 对话管理 {#conversations-administration}

管理员在 **管理 → 对话** 下管理与对话有关的一切。其他人无法打开这些页面。

| 选项卡 | 用途 |
|---|---|
| **来源** | 连接机器人、获取其 API 密钥、暂停来源，查看它带来多少个群聊以及上次发送内容的时间。见[设置来源](../integrations/chat-sources.md#set-up-a-source) |
| **记录通知** | 说明由谁记录以及向谁咨询，撰写机器人发布的文本，查看有多少个群聊仍显示较旧的文本。见[记录群聊](recording-chats.md#the-notice) |
| **保留与存储** | 查看设置、下次运行会删除的内容、法律保留以及每个月份的大小。见[下文](#conversation-retention) |
| **擦除请求** | 删除存储的有关某个人的内容。见[下文](#erasure-requests) |

**保留与存储** 不会更改任何内容：这些设置位于环境变量中。如果下个月的存储缺失、某个月份无法删除，或每日检查已有两天没有运行，它会发出警告。对于第一种和最后一种情况，请检查 Celery worker 和 `celery-beat`。无法删除的月份会保留，因为另一个月份的行引用了它；下次运行会重试。

客户有自己的页面，非管理员也可以使用：见[客户](../integrations/chat-sources.md#clients)。

## 对话保留多久 {#conversation-retention}

群聊保留 24 个月，邮件对话保留 36 个月，会议转录稿永久保留。以下三项设置可以更改保留时间，均为当前月份之前的整月数，按 UTC 计算：`CONVERSATION_RETENTION_CHAT_MONTHS`、`CONVERSATION_RETENTION_EMAIL_MONTHS` 和 `CONVERSATION_RETENTION_MEETING_MONTHS`。设为 `24` 时，2026 年 12 月 28 日的运行会删除 2024 年 12 月 1 日之前的所有内容。`0` 表示全部保留。更改后请重启 API 和各个 worker。

![显示设置、下次运行和法律保留的保留页面](../../assets/img/admin-chat-retention.webp)

`celery-beat` 每天 03:20 UTC 启动运行。以下内容会永久删除，没有回收站：

- 消息或转录稿，及其历史记录、隐藏的文本、附件的文本、表情回应、搜索索引和向量嵌入；
- 在此之前结束的[客户请求](../integrations/client-requests.md)；
- 从这些消息到工作项和维基页面的链接。

工作项、维基页面和会议会保留。群聊本身及其标题、成员和发送者姓名，有人从对话复制到工作项中的文字，以及会议的摘要、决策和行动项，也都会保留。由已过期的转录稿生成而无人接受的建议会被删除。录制文件有自己的设置，见[会议录制文件](#meeting-recordings)。

消息的时间以其发送时间为准。转录稿的时间以导入转录稿时会议的时间为准；之后将会议改到其他日期不会改变它。

已过期的消息不会恢复：如果机器人再次发送它（包括作为群聊历史记录发送），会得到 `dropped`，原因为 `too_old_for_retention`。如果会议早于转录稿的保留时间，其转录稿会以同一代码被拒绝。**导入早于群聊保留时间的历史记录之前，请先调高该设置。** 之后再调高不会恢复任何内容，已经失去消息的对话仍会拒绝更早的消息。

### 为项目或群聊设置更少的天数 {#fewer-days-for-a-project-or-a-chat}

项目或单个群聊可以将其消息保留更少的天数，但不能比实例更长。对于项目，上限为群聊设置和邮件设置中较短的一个：

- **项目：** 由有权管理该项目的人发送 `PATCH /api/v1/projects/{key}/`，附上 `{"conversation_retention_days": 90}`。如果比之前更短，还需要 **删除对话** 权限，因为它会删除消息。它适用于项目的所有群聊和邮件对话，包括只有其成员才能打开的对话，但不适用于项目的会议。
- **群聊：** 由有权管理对话的人发送 `PATCH /api/v1/projects/{key}/conversations/chat/{number}/`，附上 `conversation_retention_days` 和群聊的 `lock_version`。缩短时间还需要 **删除对话** 权限。

`null` 会移除该限制。如果同时适用多项限制，以最短的为准。下次运行会删除更早的内容。

### 保留对话：法律保留 {#legal-hold}

法律保留会使对话始终保留，不受各项设置影响：

```
PUT    /api/v1/projects/{key}/conversations/chat/{number}/legal-hold/
DELETE /api/v1/projects/{key}/conversations/chat/{number}/legal-hold/
```

对于会议转录稿，路径为 `/api/v1/projects/{key}/meetings/{number}/legal-hold/`。需要 **管理项目设置** 权限，并且你必须有权打开该对话。法律保留生效期间：

- 群聊或会议不能删除，转录稿不能替换，任何人都不能在这里删除群聊消息（409）。只有拥有 **管理项目设置** 权限的人会被告知原因是法律保留（`conversation_on_hold`）；其他人会被提示联系他们；
- 在聊天应用中删除的消息只会隐藏，即使来源设为 `purge` 也是如此：管理员仍可阅读。编辑会将旧文本保留在历史记录中；
- 会议的录制文件会保留，不受其[自身保留时间](#meeting-recordings)影响，任何人都不能删除或替换它（409）。你仍可以为没有录制文件的会议添加一个；如果添加的文件最终无法读取，它也会保留，且只能下载；
- 不能删除整个项目。响应（409）会在 `details.held` 中列出处于法律保留的对话（前 20 个），并在 `details.total` 中给出总数。法律保留要通过其群聊或会议解除，因此如果项目中对应的模块已关闭，请先开启。

如果某人在该对话中写过或说过内容，法律保留也会拒绝[擦除此人](#erasure-requests)。

法律保留不会阻止管理员清除隐藏的文本，也不会阻止编辑转录稿。同一月份的其他对话照常过期。解除法律保留后，后续运行会删除已超过保留时间的文本和录制文件。

### 查看下次运行会删除什么 {#see-what-the-next-run-deletes}

**管理 → 对话 → 保留与存储** 会显示设置、下次运行的时间、会失去消息的月份和对话，以及消息数量。`GET /api/v1/admin/conversations/retention/` 向管理员提供相同的信息。两者都不会更改任何内容。调低设置并重启 API 和各个 worker 后，请查看此页：运行所删除的内容只能从[备份](backup-restore.md)恢复。

显示为 `blocked` 的月份会保留，因为另一个月份的行引用了它。每次运行只要删除了内容或未能删除，都会以 `conversation_retention_applied` 记入[审计日志](audit-log.md#conversations)。如果某个月份正忙，会在约 50 分钟内重试，之后留到第二天。使用 `pg_dump` 备份时，所有表在其运行期间都处于忙碌状态，因此不要让它每天从 03:20 UTC 开始运行。

## 擦除请求 {#erasure-requests}

如果有人要求你删除 Specivo 存储的有关其本人的内容，管理员可以一次性擦除其在所有项目中的消息以及在会议中说过的话。**擦除无法撤销。** 请使用浏览器登录后，在 **管理 → 对话 → 擦除请求** 下操作。API 密钥不能擦除任何人：所有密钥都会被拒绝并返回 `403 api_key_not_allowed`，管理员自己的密钥也不例外。

1. 选择 **新建请求**，选取属于此人的所有条目：其在每个群聊来源中的账户，以及在每个项目中作为无账户人员的条目。可以按姓名、用户名或账户 ID 搜索。如果不允许再存储来自这些账户的任何内容，请勾选复选框。
2. 查看预览。它会列出此人和相关对话（从不显示消息），并说明哪些内容会保留以及原因。此时尚未擦除任何内容。
3. 输入页面显示的短语，例如 `ERASE 12`，然后确认。预览的有效期为 24 小时。
4. 在同一页面上查看进度。离开页面后，擦除会在后台继续。结束时会显示报告，其中只有数字和引用，没有姓名或文本。

![擦除预览：人员、对话和要输入的短语](../../assets/img/admin-chat-erasure.webp)

本节其余部分按 API 给出的内容说明每个步骤。页面以文字显示相同的信息。

拥有 Specivo 账户的人不能以此方式擦除：如果聊天账户已关联到用户，会被拒绝并返回 `409 account_linked_to_user`。如果需要擦除这些消息，请先[移除关联](../integrations/chat-sources.md#link-your-own-chat-account)。

### 1. 请求预览 {#1-ask-for-a-preview}

请求为 `POST /api/v1/admin/conversations/erasure-requests/`，附上属于此人的所有条目：其在群聊来源中的账户、外部参与者，或两者兼有。

```json
{
  "accounts": [{"source_id": 3, "external_user_id": "501"}],
  "external_participant_ids": [41],
  "block": true
}
```

此时尚未更改任何内容。响应会显示你所选条目的名称、各个对话及其中的消息数量，以及 `confirm_phrase`。继续之前，请查看以下内容：

- `connected_accounts` 和 `connected_participants` 与你所选的条目相关联，因为有人将它们对应到了一起，但它们 **不会被擦除**。如果它们属于同一个人，请重新请求预览，并将它们一并列入。
- `kept_speakers` 统计会保留的发言人，因为他们对应到了某个用户，或对应到了你未选取的人。
- `unmapped_speakers` 统计会议中无人对应的发言人，例如“Speaker 2”。他们说过的话 **不会** 被擦除。如果其中有此人，请先[对应该发言人](../projects/meetings.md)。仅将此人列为参会者的会议也会显示，原因也在于此。
- `merged_in` 统计他人的段落中有多少已合并到此人的段落。这些文字会随之擦除。
- `given_away` 统计有多少段落原属此人，后来被改为其他发言人。它们 **不会** 被擦除，因为更正错误的发言人就是这样操作的。如果这些话确实是此人说的，请先将发言人改回来。
- `replaced_history` 统计已替换的转录稿中仍需清除的含文本历史条目。替换转录稿时，通常会在导入期间清除这些文字。法律保留会保留转录稿及其历史记录。
- 对话上的 `legal_hold` 表示擦除会被拒绝。

使用 `block` 时，Specivo 也不会存储这些账户之后发送的任何内容：此类消息会得到 `dropped`，原因为 `erased_person`。不使用时，此人再次发言会像任何新人一样被记录。[要求不被记录](../integrations/chat-sources.md#people-who-do-not-want-to-be-recorded)的人在两种情况下都会保持屏蔽。对于直接给机器人发消息的人，请使用 `block`：重新连接其聊天时，会读取旧消息的机器人会将已擦除的内容重新带入，因为对 Specivo 来说这是一个新的聊天。

对已擦除账户的屏蔽取决于此实例的 `SECRET_KEY` 和群聊来源：账户的 ID 会被擦除，只保留它的带密钥哈希。更换密钥后，或将同一平台作为新来源连接时，Specivo 无法识别该账户，会重新记录它。届时请再次请求擦除，或再次设置“不记录”。

如果之后可能有人[导入旧的导出文件](../integrations/chat-sources.md#import-older-history)，也请使用 `block`。已删除的消息不会从文件中恢复，但 Specivo 从未有过的消息会被存储，包括此人未被记录期间的消息。

### 2. 确认 {#2-confirm}

`POST /api/v1/admin/conversations/erasure-requests/{id}/confirm/`，附上 `{"phrase": "ERASE 12", "fingerprint": "..."}`，两者均来自预览。预览的有效期为 24 小时。

指纹代表预览找到的所有内容：对话、段落和警告。如果其中任何一项已发生变化，例如有发言人被对应到此人，响应为 `409 preview_changed`，不会擦除任何内容。`details.preview` 是新的预览：请阅读它，然后使用其指纹确认。页面会自动显示新的预览。在此期间，此人在预览所列的群聊中写的内容不需要新的预览：它也会被擦除。如果确认之后、擦除进行期间，此人首次出现在某个对话中，同样如此。

只要有任何一个对话处于[法律保留](#legal-hold)，响应即为 `409 conversation_on_hold`，不会擦除任何内容。`details.held` 列出你有权管理的项目中的对话，`details.total` 统计全部对话。请解除法律保留，然后再次确认。

其余工作由 Celery worker 在后台完成。如果它停止运行，会在十分钟内继续。从确认时起，不再存储来自这些账户的任何新内容。相同来源的群聊中，[较早历史记录的导入](../integrations/chat-sources.md#import-older-history)会结束，其文件会被删除。在擦除结束之前，不能对相关对话设置法律保留，任何人也不能在其中对应发言人、编辑转录稿或遮蔽文本。如果此人在此期间要求不被记录，之后会保持屏蔽。

### 3. 阅读报告 {#3-read-the-report}

`GET /api/v1/admin/conversations/erasure-requests/{id}/` 会显示 `status`（`running`、`done` 或 `failed`）、各项计数，以及每个对话中仍需人工检查的内容。其中没有姓名，也没有文本。

- `copies` 列出可能重复了此人话语的工作项、决策和会议。`replaced` 表示该条目引用过此人，引文现在显示为 `[erased]`，并且其余部分中没有发现与所引消息类似的内容。它不会与有人手动粘贴到那里的此人其他消息进行比较。`check` 表示必须由人阅读：那里的副本可能也已替换，但可能仍有残留，或者该消息早已删除，已无人知道其内容。意译或翻译永远不会被发现。在引用此人的条目中，如果他人引用的某一行达到 20 个字符或更多，且此人说过完全相同的内容，则该行也会被替换。
- 群聊计数中的 `title_check` 表示其标题仍包含此人的姓名。请手动重命名该群聊。如果群聊名称与此人的姓名完全相同，则会自动重命名，机器人无法将该名称改回来。
- `given_away` 与预览中一样，列出已改为其他发言人的段落。请阅读它们以及从中复制的内容，必要时手动编辑。
- `merged_into` 列出其他人的转录稿段落，这些段落可能因合并而含有此人的话语。它们不会更改，请手动编辑。
- `has_recording` 标记其录制文件可能含有此人声音的会议。Specivo 无法单独去除某个人的声音，因此录制文件会保留。从确认时起，只有管理员和有权管理该项目的人在浏览器中登录后才能播放或下载它，与含有[被遮蔽的文本](../projects/meeting-review.md#redacted-text)的会议相同，并且不再将它发送给语音服务。必要时请手动删除。指向存放在别处的录制文件的 **链接**，对所有有权打开该会议的人仍然可见：请移除该链接，并删除那里的录制文件。
- 在 `counts` 中，`kept_speakers`、`connected_accounts` 和 `connected_participants` 说明预览所显示的内容中有多少保持不变；`unmapped_speakers` 和 `merged_in` 与预览中相同。

任何人都不能再向报告中列出的会议导入转录稿，因为文件会将这些话语重新带入。唯一的例外是尚未举行且从未有过转录稿或录制文件的会议。等待导入到这些会议的语音转录稿会被删除。

`failed` 会使这些账户保持屏蔽。请在 `error` 和 worker 日志中查找原因，然后再次确认同一请求。页面会显示还需擦除哪些人和哪些内容。通过 API 时，第一次尝试会返回 `409 preview_changed`，并将这些内容作为新的预览给出。管理员也可以通过[偏好设置调用](../integrations/chat-sources.md#people-who-do-not-want-to-be-recorded)解除屏蔽。

### 哪些内容会被擦除，哪些不会 {#what-is-erased-and-what-is-not}

| | |
|---|---|
| 消息和转录稿段落 | 文本变为 `[erased]`，对管理员也是如此。较早的版本、隐藏的文本、附件的名称和文本、表情回应、搜索索引和向量嵌入都会删除。编号、时间、回复和链接会保留 |
| 人员 | 群聊和转录稿中的姓名变为“Erased person”。账户、其名称及其在平台上的 ID 会被删除。外部参与者会被删除；如果仍有会议列出此人，则保留一行，但不含姓名、电子邮件、组织和客户 |
| 工作项、决策，以及会议的议程、备注和摘要 | 此人话语的副本会被替换，包括评论、历史记录、搜索索引和已存储的 Webhook 投递中的副本。历史记录不会显示它们已被替换 |
| 与机器人的直接聊天 | 失去其标题及其在平台上的 ID，并被归档 |

**不会擦除：**

- 其他人写的有关此人的内容，以及有人对此人话语的意译。这包括会议的标题和地点、工作项的自定义字段和术语表的描述；
- 维基页面、文件、已发送的邮件中以及 Webhook 接收方那里的副本；
- Specivo 所生成引文之外的简短文本，例如“好的，谢谢”，因为任何人都可能说出同样的话；
- 消息在平台上的 ID。在某些平台上，其中包含电话号码；
- 擦除之前制作的[备份](backup-restore.md)。它们在过期之前会一直包含该文本。恢复备份后，请重新执行擦除；
- 平台自己保存的群聊副本。

如果某个段落曾从此人的段落拆分出来或与之合并，则有人在其中[遮蔽](../projects/meeting-review.md#redacted-text)的文本无法再恢复。在决策中，没有账户的人员仅以姓名识别：该项目中所有同名的人在那里都会变为“Erased person”。

屏蔽以使用 `SECRET_KEY` 生成的哈希存储，而不是账户的 ID。如果你更改 `SECRET_KEY`，或将同一平台重新连接为新来源，这些账户会重新被记录。如果没有屏蔽，发送群聊较早历史记录的机器人也可能带入 Specivo 从未有过的消息。

每次预览、每次确认和每次擦除结束都会记入[审计日志](audit-log.md#conversations)。

## 实时更新（WebSocket） {#live-updates-websockets}

已登录的页面会与 Specivo 保持一个打开的 WebSocket，所以通知铃铛、看板和工作项页面会在你查看时自动更新。WebSocket 位于 `/ws/`，如果设置了 `STEALTH_PREFIX` 则在其之后（`https://specivo.example.com/x7k2-tracker/ws/`）。连接之前，页面通过一个发往 `/api/v1/realtime/ticket/` 的普通请求获取一张短期票据，所以除了正常登录之外不涉及任何其他机制。匿名访客不打开 WebSocket。

内置 nginx 已为此配置好。不需要额外的容器或服务。

PostgreSQL 将每条实时订阅权限查询语句限制在四秒以内；如果所配置的读取超时更短，则以后者为准。如果刷新失败，该订阅会跳过五秒内的更新，然后在下一个事件或心跳时重试。权限检查成功后，浏览器会重新获取当前状态。

### 你自己的反向代理 {#your-own-reverse-proxy}

如果 Specivo 前面有 Caddy、Traefik、负载均衡器、CDN 或你自己的 nginx（在内置 nginx 之前，或者取代它），请确保它对 `/ws/`：

- **允许连接升级为 WebSocket。** nginx 需要 `proxy_http_version 1.1;`，并传递 `Upgrade` 和 `Connection` 请求头（见下面的示例）。Caddy 的 `reverse_proxy` 和 Traefik 无需额外设置就会传递升级请求。使用负载均衡器或 CDN 时，检查是否已开启 WebSocket。
- **让空闲连接保持打开的时间远超 25 秒。** Specivo 每 25 秒在每个 WebSocket 上发送一条消息，浏览器会断开静默了 60 秒的连接。空闲超时或读取超时设为 60 秒或更长即可；内置 nginx 使用 120 秒。大多数代理的默认值是 60 秒或更长。
- **原样传递浏览器发送的 `Host` 请求头，或者保证 `APP_URL` 正确。** Specivo 只接受由本实例的页面打开的 WebSocket：浏览器的 `Origin` 必须是 [`APP_URL`](#public-address-app_url) 中的地址，或者与 Specivo 收到的 `Host` 请求头的主机和端口相同。如果代理改写了 `Host`（例如改成 `localhost:9933`），而 `APP_URL` 又保持默认值，所有 WebSocket 都会以 `403` 失败。把 `APP_URL` 设为大家实际使用的地址是最简单的解决办法。
- **指明客户端。** 每个地址的未认证 WebSocket 数量限制使用客户端地址，所以要像其他速率限制一样设置 [`TRUSTED_PROXIES` 和 `TRUSTED_PROXY_HOPS`](#client-addresses-behind-a-proxy)。否则代理后面的所有人共用一个限制。
- **不缓冲。** nginx：`proxy_buffering off;`。

对于放在内置部署栈前面的 nginx，可以使用这样一个配置块（如果使用了前缀，要把前缀加到路径上）：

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

要从命令行检查代理，以你自己的地址作为 origin 发起一次升级请求。`101 Switching Protocols` 表示 WebSocket 可以通过。`403` 表示 Specivo 拒绝了它：origin 检查没通过（见上文的 `APP_URL`），或者路径在 `STEALTH_PREFIX` 之外。`400`、`404`、`502` 或一个普通页面表示代理没有传递升级请求：

```bash
curl -si --http1.1 -o /dev/null -w '%{http_code}\n' --max-time 3 \
  -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
  -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -H 'Origin: https://specivo.example.com' \
  https://specivo.example.com/ws/
```

在浏览器中，开发者工具的 **Network → WS** 下可以看到这个 WebSocket。

### WebSocket 被拦截时 {#when-websockets-are-blocked}

没有 WebSocket，Specivo 仍然完全可用。连续五次尝试失败后，页面会暂停尝试一段时间：这时通知铃铛每分钟检查一次新通知，看板和工作项页面的行为与没有实时更新时一样（刷新页面才能看到其他人的修改）。WebSocket 断开期间，带实时内容的页面会显示“实时更新已暂停。正在重新连接……”。页面每分钟重试一次，一旦连上就切换回来。

要彻底关闭实时更新（例如在排查代理问题期间）：

```bash
# .env
REALTIME_ENABLED=false
```

这样页面不再请求票据，也不打开 WebSocket，铃铛每分钟检查一次。

### 多个 API 进程 {#several-api-processes}

实时事件通过 Valkey 传到每个 API 进程，所以用 `--workers` 运行 uvicorn，或者在负载均衡器后面运行多个 `api` 容器，都不需要额外配置，也不需要粘性会话：票据保存在 Valkey 中，所以票据请求和 WebSocket 可以落到不同的进程上。

如果你不使用镜像而是自己启动 uvicorn，请像镜像那样传入 `--ws-max-size 65536`，这样超过 64 KB 的帧在读入内存之前就会被拒绝。

### 限制 {#limits}

全部是可选项；默认值适合大多数部署。

| 变量 | 用途 / 默认值 |
|---|---|
| `REALTIME_ENABLED` | 通过 WebSocket 实时更新。默认 `true`。设为 `false` 时，票据端点返回 `404`，不接受任何 WebSocket，页面改为轮询。 |
| `REALTIME_MAX_CONNECTIONS` | 一个 API 进程接受的 WebSocket 数。默认 `1000`。超出的会被关闭，浏览器稍后重试。 |
| `REALTIME_MAX_CONNECTIONS_PER_USER` | 每个人的 WebSocket 数（每个打开的标签页一个）。默认 `10`；再打开一个会关闭此人最早的那个，对应的标签页退回轮询。 |
| `REALTIME_MAX_UNAUTHENTICATED_PER_IP` | 一个客户端地址在用票据完成登录之前可保持的 WebSocket 数。默认 `20`。 |
| `REALTIME_MAX_SUBSCRIPTIONS` | 一个 WebSocket 可同时关注的项目和工作项数。默认 `50`。 |
| `REALTIME_MAX_MESSAGE_BYTES` | 浏览器可发送的最大消息。默认 `4096`。 |
| `REALTIME_INBOUND_MESSAGES` / `REALTIME_INBOUND_WINDOW_SECONDS` | 浏览器在每个时间窗口内可发送的消息数。默认每 `10` 秒 `20` 条。 |
| `REALTIME_SEND_QUEUE_SIZE` | 为一个慢速浏览器排队等待的消息数，超过后关闭其 WebSocket（它会重新连接并补上进度）。默认 `100`。 |
| `REALTIME_TICKET_RATE_LIMIT_PER_MINUTE` | 每人每分钟的票据数。默认 `30`。 |
| `REALTIME_HEARTBEAT_SECONDS` | 保持 WebSocket 存活的消息之间的间隔秒数。默认 `25`。要让它远低于代理的空闲超时，并且低于 60。 |
| `REALTIME_GRANT_TTL_SECONDS` | WebSocket 最多每隔多久重新检查一次其用户是否仍有权查看所关注的内容。默认 `300`。成员和角色的变更无论如何都会立即生效。 |
| `REALTIME_GRANT_REFRESH_CONCURRENCY` | 一个进程同时运行的这类重新检查的数量。默认 `8`。 |

## 仓库集成和 Webhook {#repository-integrations-and-webhooks}

[仓库集成](../integrations/repositories.md)在 `APP_URL` 后接 `/hooks/...`（如果设置了 `STEALTH_PREFIX`，则在其之后）的地址上接收来自 GitHub、GitLab、Gitea 和 Forgejo 的 Webhook，所以 `APP_URL` 必须是代码托管平台能访问到的地址。仓库集成和[外发 Webhook](../integrations/webhooks.md) 的工作都在后台容器中完成（`celery-worker`，并由 `celery-beat` 捡起遗漏的任务）：这些容器停止期间，传入的投递以 *已接收* 状态等待，外发的投递以 *等待中* 状态等待，容器恢复运行后都会得到处理。

| 变量 | 用途 / 默认值 |
|---|---|
| `GIT_HOOK_MAX_BODY_BYTES` | 仓库集成接受的最大 Webhook 请求体；更大的返回 413。默认 `5242880`（5 MB），最小 `1024`。 |
| `GIT_HOOK_RATE_LIMIT_PER_MINUTE` | 一个仓库集成每分钟可接收的 Webhook 请求数，超过后 Specivo 返回 429。对 GitHub Issue 的更改（编辑、关闭等）、其评论、已删除的评论和重放的 Issue 各自分开计数，上限相同。默认 `120`。 |
| `GIT_HOOK_UNKNOWN_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可向不匹配任何集成的 hook URL 发送的请求数，签名错误的请求也计入。默认 `30`。 |
| `ISSUE_MIRROR_ISSUES_PER_HOUR` | 一个仓库每小时可[从 GitHub 镜像](../integrations/github-issue-mirror.md)的新工作项数；超出的等到下一个小时。默认 `60`，最小 `1`。计数保存在 Valkey 中，所以只在 `RATE_LIMIT_ENABLED` 开启时生效。 |
| `ISSUE_MIRROR_COMMENTS_PER_HOUR` | [镜像工作项上的新评论](../integrations/github-issue-mirror.md#comments)的同类限额。默认 `300`，最小 `1`。 |
| `HERMES_EVENT_MAX_BODY_BYTES` | [Hermes 接收器](../ai-agents/hermes-events.md)接受的最大事件请求体；更大的返回 413。默认 `1048576`（1 MB），最小 `1024`。 |
| `HERMES_EVENT_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可发送的 Hermes 事件数，超过后 Specivo 返回 429。默认 `600`。 |
| `SPEECH_WEBHOOK_MAX_BODY_BYTES` | [语音服务](../integrations/speech-service.md)接收器接受的最大事件请求体；更大的返回 413。默认 `262144`（256 KB），最小 `1024`。 |
| `SPEECH_WEBHOOK_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可发送的语音服务事件数，超过后 Specivo 返回 429。默认 `600`。 |
| `SPEECH_REQUEST_TIMEOUT_SECONDS` | Specivo 等待语音服务应答的秒数。默认 `30`。 |
| `SPEECH_TRANSFER_TIMEOUT_SECONDS` | 向语音服务上传或从语音服务下载时，等待数据的最长秒数。默认 `600`。 |
| `SPEECH_ALLOW_LOOPBACK` | 允许语音服务位于回环地址（`127.0.0.1`、`::1`）。默认 `false`：在容器内，回环地址就是 Specivo 自己。用于开发期间在容器之外运行的实例。 |
| `AI_USAGE_INGEST_RATE_LIMIT_PER_MINUTE` | 一个账户每分钟可向 [AI 使用接收 API](../ai-agents/reporting-ai-usage.md) 发送的批次数，超过后 Specivo 返回 429。默认 `60`。 |
| `CONVERSATION_INGEST_RATE_LIMIT_PER_MINUTE` | 一个[群聊来源](../integrations/chat-sources.md)每分钟可发起的调用数，超过后 Specivo 返回 429。默认 `600`。 |
| `WEBHOOK_TIMEOUT` | 外发 Webhook 的请求中每个步骤（连接、发送、读取应答）可用的秒数。默认 `30`；一次完整的尝试总会在 60 秒后被中断。 |

外发 Webhook 的投递日志把成功和失败的投递保留 30 天。每小时运行的清理任务每次删除 1,000 条更早的记录，直到删完或已运行一分钟为止，这足以应付每小时数十万次投递；更大的积压会在之后的几次运行中逐步清完。等待中的投递永远不会被删除。

## 单点登录：重新进入系统 {#single-sign-on-getting-back-in}

身份提供商在 **管理 → 单点登录** 中配置，登录页面的设置在 **管理 → 设置 → 身份验证** 中。这些设置可以隐藏密码表单、让登录页面直接跳转到某个提供商，以及只允许管理员用密码登录。但它们都不会把管理员锁在外面：

- 密码表单隐藏时，登录页面仍会显示一个小小的 **使用本地账户登录** 链接。它打开 `/login/?local=1`，这个地址始终显示表单，从不重定向。
- 身份提供商不可用时，登录页面上的错误信息会链接到同一个表单。
- 如果单点登录设置本身有误（提供商配置损坏、所有管理员都被拒绝），打开下面的环境变量开关。在你再次关闭它之前，它会覆盖全部三项设置：

  ```bash
  # .env
  SSO_FORCE_LOCAL_LOGIN=true
  ```

  ```bash
  docker compose up -d   # recreates the containers with the new value
  ```

  开关打开期间，Specivo 会在启动时记录一条警告。修好设置之后，删除这一行，再重建一次容器。
- 如果没有哪个管理员知道密码，在主机上用 `make reset-password login=... password=...` 设置一个，或者用 `make create-admin login=... email=... password=...` 创建新的管理员。

| 变量 | 用途 / 默认值 |
|---|---|
| `SSO_FORCE_LOCAL_LOGIN` | 应急开关：始终显示密码表单，登录页面从不重定向到提供商，并允许所有用户用密码登录。默认 `false`。 |
| `SSO_IDP_RECHECK_MINUTES` | 续期单点登录会话时，最多每隔多久向身份提供商确认一次此人是否仍可登录（按会话计）。默认：访问令牌的有效期 `ACCESS_TOKEN_EXPIRE_MINUTES`（15）。`0` 表示每次续期都确认。见[会话检查](single-sign-on/index.md#the-session-check)。 |

其他单点登录变量列在[单点登录](single-sign-on/index.md#settings-in-the-environment)中。

## 导入的密码 {#imported-passwords}

只有在你从其他系统导入账户、并让它们保留原密码时，这些设置才有意义。导入包可以带上旧的密码哈希（见[从其他系统导入](importing.md)）。另见[编写密码哈希插件](password-hasher-plugins.md)。

| 变量 | 用途 / 默认值 |
|---|---|
| `LEGACY_PASSWORD_ALGORITHMS` | 允许用于登录的导入密码格式，例如 `["redmine_sha1"]`。默认 `[]`：不允许任何格式。 |
| `LEGACY_PASSWORD_HASHES_EXPIRE_AT` | 过了这个时刻，所有导入的密码都不再有效，相关用户需要通过密码找回来登录，例如 `2027-03-31T00:00:00Z`。默认不设置。 |
| `PASSWORD_HASHERS` | 额外的哈希器类，以点分路径给出，例如 `["acme_hashers.AcmeTrackerMd5"]`。 |
| `INSTALLED_PLUGINS` | 插件，以点分路径给出；插件可以提供密码哈希器。 |

## 汇率数据源 {#exchange-rate-feed}

| 变量 | 含义 |
|---|---|
| `EXCHANGE_RATE_FEED_ALLOW_PRIVATE_NETWORKS` | 允许可选的每日汇率获取任务访问回环地址和私有地址，用于内网中自托管的 Frankfurter。默认 `false`：只允许公网地址。链路本地地址和云元数据地址无论如何都会被拒绝。见[汇率](exchange-rates.md#fetch-the-ecb-rates-automatically-optional)。 |
| `EXCHANGE_RATE_FEED_ALLOW_UNRESOLVED_VIA_PROXY` | 在代理之后，允许获取任务使用在本服务器上无法解析的数据源主机（名称只能通过代理解析）。这时它的地址无法在本机检查，所以**必须由你的代理执行出站规则**，拦住对私有网段和链路本地网段的访问。默认 `false`：这样的主机会被拒绝。 |

获取任务本身由管理员在 **管理 → 汇率** 中开启；它遵循 `HTTPS_PROXY` 和 `NO_PROXY`。

## 语义搜索模型 {#semantic-search-model}

混合搜索和语义搜索按语义匹配，这需要嵌入模型。Specivo 在你自己的 CPU 上运行一个模型：`multilingual-e5-small`（约 487 MB，384 维向量，支持约 100 种语言）。它不包含在 Docker 镜像中，也不会自动下载。你需要在部署栈运行的状态下下载一次：

```bash
docker compose exec api python -m specivo.cli.download_model   # or: make download-model
```

模型保存到 `SPECIVO_DATA_DIR/models`，并对照已发布的校验和检查每个文件。见[语义搜索和向量嵌入](semantic-search.md#turn-it-on)。

没有专门用来开启它的设置：只要模型文件在 `SPECIVO_DATA_DIR/models` 中，它就是开启的。没有模型文件时，关键词搜索和其他一切功能正常工作，混合搜索的表现与关键词搜索相同。只支持这个内置的本地模型：没有托管的嵌入服务提供商，没有自带密钥（BYOK）选项，也无法切换到其他模型（见[更换模型](semantic-search.md#changing-the-model)）。

向量嵌入以半精度向量存储，每个模型有自己的分区和自己的向量索引；最多 4,000 维的模型可以建立索引，删除模型时会在后台删除其向量，不会锁住搜索。被替换（已停用）的模型在宽限期之后自动删除；见[更换模型](semantic-search.md#changing-the-model)。另见[向量索引](semantic-search.md#vector-index)。

| 变量 | 用途 / 默认值 |
|---|---|
| `EMBEDDING_ONNX_THREADS` | 模型可使用的 CPU 线程数。默认 `2`；`0` 表示使用所有核心。 |
| `EMBEDDING_WORKER_CONCURRENCY` | `celery-embeddings` 容器中的进程数。默认 `1`；每个进程各自加载一份模型。 |
| `EMBEDDING_RETIRED_DROP_AFTER_DAYS` | 被替换（已停用）的嵌入模型及其向量保留多少天，以便你切换回去，之后由每晚的任务删除。默认 `7`；`0` 表示一直保留，直到你自己删除。 |
| `EMBEDDING_QUEUE` | 嵌入作业使用的 Celery 队列。默认 `embeddings`，由 `celery-embeddings` 读取；设为 `celery` 则改在 `celery-worker` 中运行。 |
| `SEARCH_QUERY_EMBEDDER` | 搜索查询在哪里生成向量嵌入：`worker`（默认），由读取 `EMBEDDING_QUEUE` 的 worker 完成，这样 `api` 永远不加载模型；`local`，在每个 `api` 进程中完成，用于没有 Celery worker 的部署。见[搜索查询在哪里生成向量嵌入](#query-embedding)。 |
| `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` | 搜索等待 worker 返回查询向量的秒数，超过后回退到关键词匹配。默认 `3`（最大 `10`）。 |
| `SEARCH_INDEX_COMMENTS` | 为评论建立搜索索引。默认 `true`。 |
| `SEARCH_MIN_COMMENT_LENGTH` | 短于这么多字符的评论不建立索引。默认 `20`。 |
| `SEARCH_EXCLUDE_BOT_COMMENTS` | 跳过通过 API 密钥或由服务账户发表的评论。默认 `true`。 |
| `SEARCH_HNSW_EF_SEARCH` | pgvector 每次向量索引扫描的候选列表大小（`hnsw.ef_search`，10 到 1000）。值越大，越能可靠地找到真正最近的匹配，速度也略慢。默认 `100`。 |
| `SEARCH_SEMANTIC_OVERFETCH` | 每个所需结果从向量索引中读取的最近分块数，之后再剔除读者无权查看的结果（1 到 50）。默认 `4`。见[向量索引](semantic-search.md#vector-index)。 |
| `VECTOR_INDEX_BUILD_MEMORY` | 构建模型向量索引时使用的内存（`maintenance_work_mem`），取值 `64MB` 到 `2047GB`，写法如 `512MB` 或 `1GB`。默认 `256MB`。使用并行 worker 时，它必须能放进数据库容器的 `/dev/shm`（`DB_SHM_SIZE`），否则构建失败。见[构建索引](semantic-search.md#building-the-index)。 |
| `VECTOR_INDEX_BUILD_PARALLEL_WORKERS` | 向量索引构建可使用的额外进程数（`max_parallel_maintenance_workers`，0 到 64）。默认 `0`。使用并行 worker 时，数据库容器的 `/dev/shm` 要大于构建内存：先调高 `DB_SHM_SIZE`。 |
| `DB_SHM_SIZE` | 内置 `db` 容器的共享内存（`shm_size`），供并行索引构建和并行查询使用。默认 `1g`。 |
| `CONVERSATION_EMBEDDINGS` | 会议和群聊的哪些部分生成向量嵌入：`recent`（最近 12 个月，默认）、`all` 或 `off`。无论如何设置，关键词搜索都涵盖全部内容。见[索引哪些内容](semantic-search.md#what-gets-indexed)。 |
| `SEARCH_SEMANTIC_MIN_SIMILARITY` | 分块要算作语义匹配所需的最小余弦相似度（-1 到 1）；在混合搜索中，它作用于仅凭语义找到的匹配。默认不设置，这时使用模型自身的最小值（`multilingual-e5-small` 为 `0.82`）；`-1` 关闭它。见[最小相似度](semantic-search.md#minimum-similarity)。 |

### 搜索查询在哪里生成向量嵌入 {#query-embedding}

混合搜索和语义搜索用同一个模型把查询转换成向量。`api` 不为此加载模型，也不需要模型文件：`celery-embeddings` worker 本来就为建立索引而加载着模型，查询的向量嵌入也由它生成，再通过 Valkey 把向量送回来。网络上没有新增任何监听，`api` 容器也保持不加载模型时的大小（约 300 MB）。最近 `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` 秒内出现过的查询直接从缓存应答，不会到达 worker。只有查询的前 1,000 个字符参与嵌入。

worker 在自己的数据库中查找模型，并使用与被比较向量相同的模型和前缀（`multilingual-e5-small` 的前缀是 `query: `）嵌入查询；只有当向量出自该模型时，`api` 才会使用它。如果 worker 在 `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` 秒内没有应答（它已停止、正忙、启动后还在加载模型，或者它那里缺少模型文件），这次搜索回退到关键词匹配，`api` 日志会记录一次：`No embeddings worker answers search query embeddings ...`、`The embeddings worker did not answer a search query embedding within ...` 或 `The embeddings worker gave no vector for a search query (...)`。搜索等待 worker 期间，会在条件允许时把数据库连接还给连接池：也就是事务中没有待写入内容的读取请求（页面或 API 的 `GET`、只读的 MCP 工具）。匿名访客的搜索运行在保存点内，会一直占着连接，所以最多等待一秒（超时时间更短的话，以超时时间为准）；其他无法归还连接的请求也是如此。

**搜索文本会经过 Valkey。** 每个请求和应答都使用由 `SECRET_KEY` 派生的密钥加密并认证，所以查询文本不会以明文存储在 Valkey 或其 append-only file 中，没有 `SECRET_KEY` 的 Valkey 客户端既读不到查询也无法应答查询。因此，`api` 和 `celery-embeddings` 必须使用相同的 `SECRET_KEY`（内置的 compose 文件给两者的都是 `.env` 中的那个）。让 Valkey 只能从 compose 网络访问，内置部署栈就是这样做的：它不发布 Valkey 端口。使用外部服务器（`REDIS_URL`）时，请使用 `rediss://`（TLS），以及一个没有其他应用、也没有其他 Specivo 实例使用的数据库编号。`api` 和各个 worker 用各自的时钟来比对请求的截止时间，所以部署在多台主机上时要保持时钟同步。

只读取嵌入队列的 worker（`celery-embeddings`）在启动时加载模型，加载完成后开始应答。设置 `EMBEDDING_QUEUE=celery` 时，通用的 `celery-worker` 既读取嵌入作业也应答查询；它的每个进程会在第一次遇到查询或嵌入作业时加载模型，所以要为每个 `celery-worker` 进程预留一份模型的内存。只有 Celery 的 `prefork`（默认）和 `solo` 池能应答查询；以其他池启动的 worker 会记录一条警告，搜索回退到关键词匹配。

完全不使用 Celery 时（开发用的单进程），设置 `SEARCH_QUERY_EMBEDDER=local`：每个 `api` 进程会在第一次语义搜索时加载自己的一份模型，与 0.19.0 之前的行为一样。

嵌入模型的用途、现有内容如何建立索引、如何检查它是否正常工作，以及故障排查，见[语义搜索和向量嵌入](semantic-search.md)。离线主机见[离线部署](air-gapped.md#semantic-search-offline)。
