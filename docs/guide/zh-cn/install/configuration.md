---
description: 介绍如何配置 Specivo，包括 .env 文件、关键环境变量、外部数据库与 Redis、数据目录、SMTP、反向代理与实时更新（WebSocket）以及嵌入模型。
---

# 配置 {#configuration}

Specivo 通过环境变量配置。Docker 服务栈只读取仓库根目录下的一个文件：`.env`。有三项机密是必填的：`SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`；其余设置都有合理的默认值，按需覆盖即可。

## `.env` 文件 {#the-env-file}

`.env` 保存全部设置和机密：端口、镜像版本、数据目录、注册模式、数据库和缓存的密码，以及 `SECRET_KEY`。只用一个文件是有原因的：Docker Compose 从 `.env` 读取 `docker-compose.yml` 中的 `${...}` 值，并把同一个文件传给容器，除此之外不读取任何其他文件。写在其他文件（例如早期版本使用的 `.env.local`）里的值不会到达容器。请把 `.env` 当作机密对待：不要纳入版本控制（仓库的 `.gitignore` 已经排除了它），并与数据库一起备份。

从示例文件开始，填写 `SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`：

```bash
cp .env.example .env
```

也可以让辅助脚本生成整个文件，并自动生成高强度的机密：

```bash
make configure          # or: python scripts/configure.py
```

如果 `.env` 里已经有 `SECRET_KEY`，再次运行 `make configure` 会保留它。密码也一样，唯一的例外见[机密信息](#secrets-secret_key)。

!!! note "用同一个用户运行 `configure.py` 和 Docker Compose"
    `configure.py` 创建的 `.env` 只有所有者可读写（权限 `0600`）。Docker Compose 以运行它的用户身份读取该文件，因此要用同一个用户运行 `configure.py` 和 `docker compose`，或者两者都用 `sudo`。如果文件由一个用户创建，而服务栈由另一个用户启动，`docker compose` 就读不到它；这时用 `sudo chown <user> .env` 修改所有者，不要放宽权限。

修改配置文件后，运行以下命令使其生效：

```bash
docker compose up -d
```

## 关键变量 {#key-variables}

| 变量 | 用途 / 默认值 |
|---|---|
| `COMPOSE_PROJECT_NAME` | 隔离一个实例（容器、网络、数据卷），便于在同一台主机上运行多个实例。默认 `specivo`。 |
| `SPECIVO_PORT` | nginx 对外端口。默认 `9933`。 |
| `SPECIVO_DATA_DIR` | 持久化数据目录：数据库文件、日志、附件、主题。默认 `./specivo-data`。 |
| `SPECIVO_VERSION` | 镜像标签：`latest`，或固定的版本，例如 `0.12.0`。 |
| `SPECIVO_IMAGE` | 镜像的拉取来源。默认 `specivo/specivo`（Docker Hub）。设为 `ghcr.io/specivo/specivo` 可从 GitHub Container Registry 拉取同一镜像，例如在 Docker Hub 被屏蔽的环境中。 |
| `SPECIVO_MEDIA_IMAGE` | `celery-media` 使用的完整镜像引用。默认为应用镜像的仓库和版本，并在标签后追加 `-media`。 |
| `POSTGRES_PASSWORD` | 使用内置 `db` 服务时 **必填**。内置 PostgreSQL 的密码，应为随机值，只能包含字母、数字和 `-._~`。Compose 用它拼出 `DATABASE_URL`，缺少时会报错并停止。见[机密信息](#secrets-secret_key)。 |
| `POSTGRES_DB` / `POSTGRES_USER` | 内置 Postgres 的数据库名和用户名。默认 `specivo`。 |
| `SPECIVO_PG_IMAGE` | 内置 PostgreSQL 的镜像，决定其主版本。默认 `pgvector/pgvector:pg19`；也支持 `pgvector/pgvector:pg18`。请在首次启动前选定，见 [PostgreSQL 版本](#postgresql-version)。 |
| `DATABASE_URL` | 默认不设置：Compose 会拼出 `postgresql+asyncpg://<user>:<POSTGRES_PASSWORD>@db:5432/<db>`。使用自己的数据库时设置它；此时以它为准，也不再需要 `POSTGRES_PASSWORD`。 |
| `VALKEY_PASSWORD` | **必填**。内置 Valkey 的密码：服务器带着它启动，并拒绝不提供密码的客户端。字符规则与 `POSTGRES_PASSWORD` 相同。 |
| `REDIS_URL` | 默认不设置：Compose 会拼出 `redis://:<VALKEY_PASSWORD>@valkey:6379/0`，即内置的 Valkey。使用外部的 Redis 兼容服务器时设置它；此时以它为准。本指南中提到 Valkey 时，指的都是 `REDIS_URL` 所指向的服务器。 |
| `APP_URL` | Specivo 的公开地址，例如 `https://specivo.example.com`。邮件中的链接、代码仓库 webhook 的 URL 以及[单点登录（SSO）](single-sign-on/index.md)的地址都由它生成。见[公开地址（`APP_URL`）](#public-address-app_url)。 |
| `STEALTH_PREFIX` | 一个保密的路径，整个实例都在它之下提供服务，例如 `/x7k2-tracker`。默认不设置。见[路径前缀（`STEALTH_PREFIX`）](#path-prefix-stealth_prefix)。 |
| `SECRET_KEY` | **必填**。用于签名会话和令牌，并派生出加密已存储机密的密钥。应为至少 32 字节的唯一随机值，写在 `.env` 中。缺少时 Docker Compose 会报错并停止，Specivo 也拒绝使用占位值和已公开的密钥。见[机密信息](#secrets-secret_key)。 |
| `DEBUG` | 生产环境中为 `false`。 |
| `REGISTRATION_MODE` | `open` 允许任何人自行注册。使用封闭模式则必须凭邀请加入。 |
| `CAPTCHA_ENABLED` | 在注册表单上启用验证码。 |
| `SEARCH_ENGINE_INDEXING` | 允许搜索引擎索引无需账户即可阅读的页面。默认 `false`。**管理 → 设置 → 匿名访问** 中的复选框优先于它。见[搜索引擎](#search-engines)。 |
| `ROBOTS_TXT` | 固定的 `robots.txt`，替换 Specivo 自己生成的那份。默认不设置。管理设置 `robots_txt` 优先于它。见[搜索引擎](#search-engines)。 |
| `CORS_ORIGINS` | 允许携带已登录用户的 cookie 调用 API 的其他浏览器来源，例如 `["https://tools.example.com"]`。默认为空：Specivo 自己的页面不需要在此登记。只列出你信任的来源。 |
| `AUDIT_LOG_RETENTION_MONTHS` | 在当前月份之前，[安全审计日志](audit-log.md)保留的整月数；更早的月份每天清除一次。默认 `12`。`0` 表示全部保留。 |
| `MEETING_MEDIA_MAX_SIZE_MB` | 一场会议可保存的音频或视频录制文件的最大体积，单位 MB。默认 `500`，最大 `2000`。超出的上传会以 `413` 拒绝，磁盘上不留任何内容。其他附件仍受各自的 50 MB 限制。如果 Specivo 前面有你自己的代理，它在媒体路由上的请求体限制至少要有这么大，见[会议录制文件](#meeting-recordings)。录制文件保留多久由项目设置 `meeting_media_retention_days` 决定。 |
| `MEETING_MEDIA_PROJECT_QUOTA_GB` | 一个项目所有会议的录制文件总大小，单位 GB。默认 `20`；`0` 表示不设配额。会超出配额的上传以 `413`（`media_quota_exceeded`）拒绝。见[会议录制文件](#meeting-recordings)。 |
| `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS` | 一个用户可同时进行的录制文件上传数。默认 `2`；`0` 表示不设上限。再多一个会以 `429`（`media_uploads_busy`）拒绝。代表某人操作的 AI 智能体（AI agent）计入此人的额度。 |
| `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL` | 整个实例可同时进行的录制文件上传数，只在上传者已登录且有权上传之后才计数。默认 `20`；`0` 表示不设上限。再多一个会以 `429`（`media_uploads_busy`）拒绝，并带 `Retry-After: 30`。见[会议录制文件](#meeting-recordings)。 |
| `MEETING_MEDIA_MAX_STREAMS_PER_USER` | 一个用户可同时打开的录制文件播放和下载响应数。默认 `10`；`0` 表示不设上限。再多一个会以 `429`（`media_streams_busy`）拒绝，并带 `Retry-After: 5`。代表某人操作的智能体计入此人的额度。见[会议录制文件](#meeting-recordings)。 |
| `MEETING_MEDIA_MIN_FREE_GB` | 录制文件上传后，附件所在卷要保留的可用空间，单位 GB。默认 `2`；`0` 关闭此检查。会导致可用空间低于该值的上传以 `507`（`insufficient_storage`）拒绝。 |
| `FFPROBE_PATH` | 用于读取[录制文件元数据](#recording-metadata)的 ffprobe 可执行文件。默认：`PATH` 中的 `ffprobe`（媒体镜像已内置）。路径不存在时，元数据功能关闭。 |
| `FFPROBE_TIMEOUT_SECONDS` | 单次探测最多运行多少秒，超时即被终止。默认 `30`。 |
| `MEDIA_TOOL_MEMORY_MB` | 单次 ffprobe 运行可使用的地址空间，单位 MiB。默认 `1024`。 |
| `MEDIA_VALKEY_PASSWORD` | `specivo-media` 的密码，即隔离的媒体 worker 所用的 Valkey 用户。必填；`make configure` 会生成它。见[录制文件元数据](#recording-metadata)。 |
| `MEDIA_QUEUE` | 媒体工具任务使用的 Celery 队列。默认 `media`，由 `celery-media` 读取。对于自行管理且已安装 ffprobe 的 worker，在 `MEDIA_ALLOW_UNISOLATED=true` 时，设为 `celery` 会把探测任务交给 `celery-worker`。 |
| `MEDIA_ALLOW_UNISOLATED` | 允许非隔离媒体 worker 的其他 worker 运行 ffprobe。默认 `false`。 |
| `MEDIA_ALLOW_UNSANDBOXED` | 在无法应用沙箱（Landlock、seccomp、prlimit）的主机上，允许 ffprobe 不带沙箱运行。默认 `false`；仅限开发机器。见[录制文件元数据](#recording-metadata)。 |
| `EXTERNAL_IMAGE_COPY_QUOTA_MB` | Specivo 复制的所有外站图片的总大小（即[外部图片](external-images.md#copy-images-into-specivo)的 **复制到 Specivo** 模式）。默认 `1024`。会超出配额的图片不会保存，一天后再试。每张图片还受 `ATTACHMENT_MAX_SIZE_MB` 限制。 |
| `EXTERNAL_IMAGE_COPY_BATCH` | 每分钟交给 worker 下载的外站图片数量（复制模式），取值 1 到 100。默认 `10`。新图片地址的接收速度比这更慢，因此复制任务不会挤占邮件和通知。 |
| `ATTACHMENT_FILE_SWEEP` | 夜间附件清理（UTC 02:40）如何处理附件目录中没有任何附件记录指向、且存在超过一天的文件：`delete` 把它们移到附件目录内的 `.sweep-trash/<YYYY-MM-DD>/`，`dry_run` 只逐个记录日志（路径、大小、修改时间）而不做任何改动，`off` 则不处理。默认 `delete`。如果某条记录所属的工作项（Issue）、维基（Wiki）页面、评论或会议已不存在，无论哪种模式都会删除该记录；其文件随后失去对应记录，和其他文件一样进入这一清理流程。附件目录必须只属于一个 Specivo 实例：绝不要让两个实例共用。见[附件清理回收站](#attachment-sweep-trash)。 |
| `ATTACHMENT_SWEEP_TRASH_DAYS` | 清理回收站中按日期命名的文件夹保留多少天，之后被清理任务永久删除。默认 `14`。`0` 表示在同一次运行中直接删除文件，无法找回。只有在 `delete` 模式下、且当晚熔断机制没有拦停清理时，才会清除旧文件夹。 |
| `ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT` / `ATTACHMENT_FILE_SWEEP_MIN_FILES` / `ATTACHMENT_FILE_SWEEP_MAX_FILES` | 上述清理的熔断机制。出现以下任一情况时，它不移动任何文件，并记录一条带数量的 `ERROR` 日志：数据库中没有任何附件记录；磁盘上没有任何文件与记录匹配；要清理的文件超过 `MAX_FILES` 个（默认 `1000`）；或者要清理的文件超过 `MIN_FILES` 个（默认 `25`），且占附件文件的比例超过 `MAX_SHARE_PERCENT`（默认 `10`；缩略图不计入）。它能拦住数据库为空或连错库的情况，以及大规模的不一致；但拦不住小规模的不一致，例如用几天前的转储恢复的数据库：这种情况下保护你的是回收站。在 `dry_run` 模式下，日志会列出这些文件（最多 2000 行），然后说明熔断机制是否会拦停本次运行。 |
| `WIKI_TRASH_RETENTION_DAYS` | 已删除的维基页面在[维基回收站](../wiki/history-linking.md#delete-and-restore)中保留多少天，之后 worker 每天一次将其连同历史记录、评论和附件永久删除。默认 `90`。`0` 表示回收站永久保留。 |
| `NOTIFICATION_RETENTION_DAYS` | 已读或已完成的[通知](../notifications/index.md#how-long-notifications-are-kept)在最后一次事件之后多少天被删除，每天执行一次。未读通知的保留时间是它的两倍。默认 `90`。`0` 表示全部保留。 |
| `AGENT_ACTIVITY_RETENTION_DAYS` | ai-usage 上报器发送的[工作活动](../ai-agents/reporting-ai-usage.md#work-activity)保留多少天，按其 UTC 日期计算；更早的记录每天删除一次，接收接口也会拒绝这么旧的记录（`expired`）。使用条目、费用、测得的时间和智能体会话会保留：较早的会话不再显示文件、行数、测试和工作时间线，并在下次重建时丢失其子智能体的行。每次删除了记录的运行都会以 `agent_activity_purged` 记入审计。默认 `400`，这本来也是接收接口能接受的最早日期。`0` 表示全部保留；否则至少为 `30`（设为 1 到 29 时 Specivo 无法启动）。 |
| `CREDENTIAL_AUDIT_RETENTION_MONTHS` | 在当前月份之前，凭据审计记录保留的整月数：它记录凭据代理为智能体签发的每一个用于外部系统（GitHub、GitLab）的短期凭据，以及每一次吊销。更早的记录每天删除一次；凭据本身不受影响。计算方式与 `AUDIT_LOG_RETENTION_MONTHS` 相同（按 UTC）：设为 `24` 时，在 2026 年 12 月 18 日，保留的最早一天是 2024 年 12 月 1 日。每次删除了记录的运行都会以 `credential_audit_purged` 记入审计。默认 `24`。`0` 表示全部保留；除此之外的最小值 `1` 仍会保留当前月份和它之前的一整个月。 |
| `SEARCH_IMPRESSIONS_ENABLED` | 搜索是否保存展示记录：已登录的人或智能体每搜索一次（网页、REST、MCP），就保存所返回那一页结果的引用、排名和得分，以及为其排序的嵌入模型，并挂在该次搜索的 `search_query` 审计记录的 id 之下（只有这条审计记录保存查询文本）。不保存标题、摘要和查询文本。私有项目默认不保存，除非其项目设置 `search_impressions` 为 `true`；公开项目默认保存，除非该设置为 `false`。只有离线回放（`make eval-search`）和智能体的[证据链](../ai-agents/capabilities.md#how-this-was-written-the-evidence-trail)（搜索返回了哪些工作项、智能体随后阅读了哪些）会读取这些记录。默认 `true`；`false` 表示都不保存。 |
| `SEARCH_IMPRESSION_RETENTION_DAYS` | 搜索展示记录保留多少天；更早的记录每天删除一次，每次删除了记录的运行都会以 `search_impressions_purged` 记入审计。查询文本留在审计日志中，受 `AUDIT_LOG_RETENTION_MONTHS` 约束。默认 `90`，取值 `1` 到 `730`：没有“全部保留”的选项，因为展示记录能反映每个人搜索过什么。智能体的证据链最远能回溯多久，取决于本设置与 `AUDIT_LOG_RETENTION_MONTHS` 中较短的一个。 |
| `TRUSTED_PROXIES` | 允许在 `X-Forwarded-For` 中指明客户端的反向代理地址，格式为地址或网段的 JSON 列表。默认 `[]`（连接的来源地址即客户端）；内置服务栈会设为内置的 nginx，即 `["10.213.47.2/32"]`。见[代理之后的客户端地址](#client-addresses-behind-a-proxy)。 |
| `TRUSTED_PROXY_HOPS` | Specivo 前面串联了几层代理。默认 `1`。 |
| `REALTIME_ENABLED` | 通过 `/ws/` 上的 WebSocket 在浏览器中实时更新。默认 `true`。你自己的反向代理必须放行它。见[实时更新（WebSocket）](#live-updates-websockets)。 |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_TLS` / `SMTP_USER` / `SMTP_PASSWORD` | 外发邮件（可选）。 |
| `SMTP_MESSAGE_ID_DOMAIN` | 外发邮件的 `Message-ID` 和 `List-Id` 中使用的域名：必须是普通主机名，例如 `mail.example.com`；其他任何值都会导致 Specivo 无法启动。默认：`SMTP_FROM` 的域名。 |
| `MARKDOWN_RENDER_DEADLINE_SECONDS` | 单个 Markdown 字段（描述、评论、维基页面）渲染时最多可用的 CPU 秒数，超出后改为按纯文本显示。实际耗时也不得超过该值的 4 倍。这是一道兜底措施：渲染会很慢的文本在渲染之前就会被拦下。它按 CPU 时间计算，因此主机繁忙不会触发它。默认 `2`，并按 `MARKDOWN_RENDER_SPEED_FACTOR` 缩放；在较快的机器上，现实中最大的页面也用不到半秒。见[大小与复杂度限制](../reference/markdown.md#size-and-complexity-limits)。 |
| `MARKDOWN_RENDER_REQUEST_BUDGET_SECONDS` | 一个页面或一次 API 响应中所有 Markdown 字段（描述及其评论和历史记录）合计可用的 CPU 秒数。用完之后，剩余字段按纯文本显示。默认 `5`，并按 `MARKDOWN_RENDER_SPEED_FACTOR` 缩放。 |
| `MARKDOWN_RENDER_SPEED_FACTOR` | 上面两项设置是按当前较快的机器定的。Specivo 会测量本机渲染 Markdown 慢多少，每个进程在首次使用时测一次（以 INFO 级别记录为“Markdown render speed factor”），并把两个限制都乘以这个系数（1 到 20 之间），这样大页面在较慢或低功耗的硬件上也能渲染。设为固定值可覆盖测量结果，例如 `1` 表示关闭缩放。默认：实测值。 |

## 机密信息（`SECRET_KEY` 与服务密码） {#secrets-secret_key}

`SECRET_KEY` 是 Specivo 启动时唯一不可或缺的值。它没有默认值：在 `.env` 中设置之前，`docker compose` 会报“SECRET_KEY is not set”并停止；如果密钥短于 32 字节，或者是占位值、源代码中公开过的密钥，应用自身也会拒绝启动。生成一个并写入 `.env`：

```bash
# .env
SECRET_KEY=<the output of the command below>
```

```bash
python3 -c "import secrets; print(secrets.token_hex(64))"
```

!!! warning "保管好密钥，切勿在运行中的实例上更换"
    该密钥用于签名登录令牌；Specivo 加密存储的机密（单点登录的客户端密钥，以及保存在单点登录会话上的 ID 令牌）则用由它派生的密钥加密。换一个密钥会让所有人退出登录，还会使这些已存储的机密无法读取：Specivo 不会报错，但提供商列表会显示 **无法读取，请重新输入**，你需要逐个打开提供商，重新输入其客户端密钥。请把密钥与数据库一起备份；见[备份与恢复](backup-restore.md#what-depends-on-secret_key)。

### 数据库和缓存的密码 {#database-and-cache-passwords}

内置的 PostgreSQL 和 Valkey 同样没有内置密码。在 `.env` 中设置之前，Compose 会报“POSTGRES_PASSWORD is not set”或“VALKEY_PASSWORD is not set”并停止；如果 `DATABASE_URL` 或 `REDIS_URL` 指向内置的 `db` 或 `valkey` 服务，却没有密码、使用了 `specivo` 这类已公开的密码，或者密码短于 16 个字符，Specivo 也会拒绝启动。`make configure` 会生成这两个密码。手动生成：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

只使用字母、数字和 `-._~`：密码会不经编码直接写进 URL。随后 Compose 用它们拼出 `DATABASE_URL` 和 `REDIS_URL`。你自己设置的 URL 优先于拼出来的 URL，因此使用自己的数据库或缓存服务器时，请参阅[外部数据库与 Redis](#external-database-and-redis)。

- **Valkey** 每次启动都会读取密码。密码不会出现在任何命令行中：容器把它写入一个只有 `valkey` 用户可读的配置文件，该文件位于容器内部，绝不在挂载的数据卷上，再把这个文件交给服务器，因此 `ps` 和 `docker inspect` 显示的命令里只有变量名。密码的值在容器的环境变量中，任何有 Docker 访问权限的人都能读到，就像能读到 `SECRET_KEY` 一样。健康检查通过环境变量传递它。修改 `VALKEY_PASSWORD` 只需运行 `docker compose up -d`。Valkey 只保存临时数据。
- **PostgreSQL** 只在首次创建数据目录（`<SPECIVO_DATA_DIR>/postgresql`）时应用 `POSTGRES_PASSWORD`。之后在 `.env` 中修改它不会改变数据库，应用会因此报“password authentication failed”而失败。所以 `make configure` 只在该目录为空或不存在时生成新密码，之后就保留 `.env` 中已有的密码。要在运行中的实例上修改密码，先在数据库内部设置它：

    ```bash
    docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
    \getenv role POSTGRES_USER
    \getenv pw POSTGRES_PASSWORD
    SET log_min_error_statement = panic;
    SET log_statement = 'none';
    ALTER ROLE :"role" PASSWORD :'pw';
    SQL
    ```

    先把新值写入 `.env`，用 `docker compose up -d --wait db` 重建数据库容器，然后运行上面的命令，最后再运行一次 `docker compose up -d`。`psql` 通过容器的本地套接字登录，因此不需要旧密码。
- **数据目录已存在，但密码未知**。如果 `make configure` 在数据目录中发现了数据库，而 `.env` 中没有高强度的 `POSTGRES_PASSWORD`，它不会写入密码（新密码对不上），而是提示你自行设置。弱密码或已公开的密码（例如早期版本的 `specivo`）只有在你确认后才会保留（并且在你更换之前，Specivo 不会用它启动）；在没有终端的环境中运行则会报错停止。

!!! warning "检查注册设置"
    同时检查 `REGISTRATION_MODE`。设为 `open` 时，任何能访问该 URL 的人都可以创建账户。私有部署请改用封闭模式，通过邀请添加成员。

### 外部系统凭据 {#external-system-credentials}

向凭据代理注册系统时，`config` 中每个公开的文本值不要超过 2,048 个字符。较大的公开设置请使用结构化数据。凭据通过只写字段 `secrets` 发送，每个值最多 8 KiB。

## 外部数据库与 Redis {#external-database-and-redis}

内置的 `db` 和 `valkey` 服务用起来方便，但不是必需的。要改用自己的服务器或托管服务，把 URL 指向它们即可。你设置的 URL 优先于 Compose 根据 `POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD` 拼出的 URL，因此使用自己的数据库时不需要 `POSTGRES_PASSWORD`：

```bash
# .env
DATABASE_URL=postgresql://specivo:pass@db.example.com:5432/specivo?sslmode=verify-full
PGSSLROOTCERT=/run/specivo/db-ca.crt
REDIS_URL=redis://:pass@cache.example.com:6379/0
```

Specivo 通过 asyncpg 连接数据库，因此托管服务给出的普通 `postgresql://` 或 `postgres://` URL 会被当作 `postgresql+asyncpg://` 使用。如果密码包含字母、数字和 `-._~` 以外的字符，写入 URL 时要做百分号编码（`@` 写作 `%40`，`/` 写作 `%2F`）。只有当 URL 指向内置的 `db` 或 `valkey` 主机时，Specivo 才检查密码强度。

切换之前，先对新数据库运行[数据库检查](#database-check)：它会告诉你 Specivo 能否使用该数据库，不能的话需要改什么。

### Valkey 内存 {#valkey-memory}

Valkey 保存任务队列、限流计数器和审计节流的计数，因此它运行时不设内存上限，也不设淘汰策略：淘汰键会丢失排队中的任务和计数器。在你自己的服务器上也要保持这样（`maxmemory-policy noeviction`）。Specivo 改为监控内存：

| 变量 | 说明 |
|---|---|
| `VALKEY_MEMORY_WARN_MB` | Valkey 内存（MiB）超过该值后，健康检查（`/health/`）报告 `redis_memory: high` 和 `status: degraded`，worker 每 5 分钟记录一条警告。如果服务器自身设置了 `maxmemory`，且其 80 % 更低，则以后者为准。默认 `512`；`0` 表示只依据服务器的 `maxmemory`。 |

内存偏高时，健康检查仍返回 HTTP 200，因此不会触发重启。如需告警，可从主机轮询 `/health/`（内置 nginx 只对私有网络响应该地址），在 `redis_memory` 持续为 `high` 时告警；或者监视 worker 日志中的 `past the warning threshold`。

### 关闭内置服务 {#turning-the-bundled-services-off}

使用自己的数据库时，要阻止内置的 `db` 启动。否则它会在没有密码的情况下与你的数据库并行启动，拒绝创建数据库，然后不断重启（`docker compose up --wait` 也会报告它不健康）。不要编辑 `docker-compose.yml`，每次升级都会替换它。把下面的内容写到它旁边的 `docker-compose.override.yml` 中；Compose 会自动读取该文件：

```yaml
# docker-compose.override.yml
services:
  db:
    profiles: [bundled-db]
  # valkey:                      # also with your own Redis or Valkey server
  #   profiles: [bundled-valkey]
```

带有 profile 而该 profile 未启用的服务不会启动；`api` 容器把 `db` 和 `valkey` 列为可选依赖，因此没有它们服务栈也能启动。如果你在 `make configure` 中回答使用自己的数据库或缓存服务器，它会替你写好这个文件（你自己写的 override 文件不会被改动，它会打印出需要添加的行）。即使关闭了 `valkey` 服务，也要在 `.env` 中保留一个 `VALKEY_PASSWORD`（任意生成的值即可）：Compose 仍然要求它存在。

`scripts/pg-upgrade.sh` 以及本指南中的 `docker compose exec db ...` 命令只适用于内置数据库。备份自己的数据库，请参阅[备份与恢复](backup-restore.md#with-your-own-database)。

### 版本与扩展 {#versions-and-extensions}

外部 PostgreSQL 从 **15** 起受支持。外部数据库冒烟测试在 **15**、**18** 和 **19** 上运行。在更早的主版本上，Specivo 拒绝启动。见 [PostgreSQL 版本](#postgresql-version)。

数据库需要四个扩展：

| 扩展 | 用途 | 可信扩展 |
|---|---|---|
| `vector`（pgvector **0.8** 或更高版本） | 语义搜索和相似工作项 | 否：需由超级用户创建 |
| `pg_trgm` | 相似工作项建议 | 是 |
| `ltree` | 项目层级 | 是 |
| `btree_gist` | 防止同一 [AI 模型价格](ai-model-prices.md)的有效期重叠 | 是 |

`pg_trgm`、`ltree` 和 `btree_gist` 随 PostgreSQL 一起提供。pgvector 则不是：服务器上必须已安装它。请使用 pgvector 0.8 或更高版本：语义搜索只有借助 0.8 的迭代索引扫描才会用到向量索引，在更早的版本上会逐一比较每个向量嵌入（内置镜像自带 0.8）。

### 数据库角色及其权限 {#database-role}

Specivo 不需要超级用户。数据库迁移以 `DATABASE_URL` 中的角色运行，应用也使用同一角色。从以下权限方案中选择一种。

**角色拥有数据库（最简单）**。由超级用户（或云服务的管理员角色）执行一次：

```sql
CREATE ROLE specivo LOGIN PASSWORD '...';
CREATE DATABASE specivo OWNER specivo;
\c specivo
CREATE EXTENSION vector;
```

之后迁移会自行创建 `pg_trgm`、`ltree` 和 `btree_gist`：它们是可信扩展，数据库的所有者可以创建。pgvector 需要超级用户来创建。作为所有者，该角色在 `public` 模式上也拥有 `CREATE` 权限，Specivo 的表就放在这里。

**数据库归其他人所有**。这时该角色需要 `public` 模式上的 `USAGE` 和 `CREATE` 权限（PostgreSQL 15 及以后不再向所有人授予该模式的 `CREATE`），另外二选一：要么拥有数据库上的 `CREATE` 权限，以便创建三个可信扩展；要么由他人替它创建好全部四个扩展：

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

在 URL 中用 libpq 的 `sslmode` 或 asyncpg 的 `ssl` 设置 TLS 模式：Specivo 两者都接受，并以 `ssl` 传递。可用模式与 libpq 相同：`disable`、`allow`、`prefer`（默认）、`require`、`verify-ca` 和 `verify-full`。如果数据库要跨越你无法掌控的网络，请使用 `verify-full`：它会校验服务器的证书及其主机名。

其他仅 libpq 支持的选项（`sslnegotiation`、`sslpassword`、`channel_binding`、`gssencmode` 等）同样会被拒绝：asyncpg 在 URL 中没有对应的选项。

asyncpg 不从 URL 中读取证书文件。如果 URL 带有 `sslrootcert`、`sslcert`、`sslkey` 或 `sslcrl`，Specivo 会拒绝它，并指出应改设哪个变量：

| libpq URL 中的写法 | 改为在 `.env` 中设置 |
|---|---|
| `sslrootcert=`（签发服务器证书的 CA） | `PGSSLROOTCERT=` |
| `sslcert=`、`sslkey=`（客户端证书） | `PGSSLCERT=`、`PGSSLKEY=` |
| `sslcrl=` | `PGSSLCRL=` |

`.env` 会传给应用容器，这些变量也随之到达。证书文件本身必须位于容器内：在 `docker-compose.override.yml` 中把它挂载到每个连接数据库的服务里：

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

该文件必须能被应用的用户（uid 10001）读取：对 CA 文件执行 `chmod 644` 即可。使用 `verify-ca` 或 `verify-full` 却没有设置 `PGSSLROOTCERT` 时，连接会失败：系统的 CA 证书库不会被自动使用。如果服务器证书由公共 CA 签发，把 `PGSSLROOTCERT` 指向镜像自带的证书库 `/etc/ssl/certs/ca-certificates.crt`。`require` 只加密而不做任何校验，除非提供了 CA 文件；这时它会像 `verify-ca` 一样校验证书，与 libpq 的行为一致。

### 连接池中间件 {#connection-poolers}

PgBouncer 这类连接池中间件只能在 **会话模式** 下使用。**不支持事务模式和语句模式**。有几个后台作业（包括重建搜索索引、重建工作项链接图和回填智能体会话）会跨多个事务持有 PostgreSQL 会话级咨询锁，以保证同一时间只有一个在运行。在事务模式下，连接池会把每个事务交给任意一个服务器连接，于是锁在错误的连接上释放，实际一直被占用：这些作业此后每次运行都会跳过，直到连接池关闭那个服务器连接。（asyncpg 的预处理语句本身可以通过 PgBouncer 1.21 及以上版本工作，只要设置了 `max_prepared_statements`；排除事务模式的原因是咨询锁。）

会获取会话级咨询锁的有：搜索索引重建、链接图重建、向量嵌入回填、智能体会话回填、向量索引分区的创建和删除，以及每日的分区和保留期作业。请求的[时间限制](#statement-timeouts)在两种模式下都能工作（它们使用 `SET LOCAL`，随事务结束而失效），关闭语句缓存的 asyncpg（URL 中加 `prepared_statement_cache_size=0`）也一样；排除事务模式的原因是咨询锁。

在会话模式下，要按应用的需要设定连接池大小：`api` 容器最多保持 `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` 个连接（默认 10 + 20），每个 Celery worker 进程在执行任务时使用一到两个连接。`celery-worker` 每个 CPU 运行一个进程，`celery-embeddings` 运行 `EMBEDDING_WORKER_CONCURRENCY` 个进程（默认 1）。连接池小于总需求时，请求要等待空闲连接；见[连接池](#connection-pool)。

### 托管服务 {#managed-services}

以下是我们对常见托管服务的了解。迁移之前，请核对服务商当前的扩展列表和 pgvector 版本：

- **AWS RDS 和 Aurora PostgreSQL** 的受支持扩展中包含 `vector`、`pg_trgm`、`ltree` 和 `btree_gist`。`vector` 需由拥有 `rds_superuser` 角色的用户创建；主用户拥有该角色。使用 `verify-full` 时，下载 RDS 的 CA 证书包，并按上文把 `PGSSLROOTCERT` 指向它。
- **Google Cloud SQL for PostgreSQL**：创建扩展的角色需要 `cloudsqlsuperuser`（默认的 `postgres` 用户拥有它）。
- **Azure Database for PostgreSQL 灵活服务器**：扩展必须先在服务器参数 `azure.extensions` 中列入允许名单；迁移之前把 `vector`、`pg_trgm`、`btree_gist` 和 `ltree` 加进去。

### 升级外部数据库 {#upgrading-an-external-database}

自己的数据库由你用服务商的工具或自己的工具升级（`pg_upgrade`、转储后恢复，或托管服务的主版本升级）；`scripts/pg-upgrade.sh` 只适用于内置数据库。Specivo 只要求两件事：

1. **受支持的主版本**。先检查新服务器：

    ```bash
    docker compose stop nginx api celery-worker celery-embeddings celery-beat
    # ... upgrade the database ...
    docker compose run --rm --no-deps --entrypoint python api -m specivo.cli.db_check
    ```

    `--entrypoint python` 只运行检查：容器按常规方式启动的话还会执行迁移。

    `pg_upgrade` 会让每个扩展保持旧服务器上的版本，即使新服务器自带更新的版本。它把更新语句写入运行目录下的 `update_extensions.sql`（使用 Debian 和 Ubuntu 的 `pg_upgradecluster` 时，位于 `/var/log/postgresql/pg_upgradecluster-<old>-<new>-<cluster>.*/` 下）。以超级用户身份对每个数据库运行该文件，例如 `psql -d specivo -f update_extensions.sql`。如果没有这个文件，或者检查提示 pgvector 低于 0.8，手动更新扩展：`ALTER EXTENSION vector UPDATE;`。

    还要检查服务器设置。`pg_upgrade` 不复制任何配置；`pg_upgradecluster` 会复制 `postgresql.conf`，但不复制其 `conf.d/` 目录中的文件，因此放在那里的调优参数（`shared_buffers`、`max_connections` 等）会回到默认值，直到你把它们复制过来并重启服务器。在新服务器上执行 `SHOW max_connections;`，与旧值对比：Specivo 的各个进程需要足够的连接。

2. 升级之后、服务栈重新启动后，**重建一次搜索索引**：

    ```bash
    docker compose up -d
    docker compose exec api python -m specivo.cli.reindex_fts
    ```

    （或者使用 **管理 → 设置** 下的 **立即重建索引**。）PostgreSQL 19 对某些词的词干提取与 18 不同（例如 *organization*）。无论是 `pg_upgrade` 还是恢复之后，已存储的搜索向量都保留着旧词干，因为恢复时先加载数据行，之后才创建填充向量的触发器；所以在重建之前，搜索会漏掉这些词。

Specivo 的设置无需改动，`SPECIVO_PG_IMAGE` 也不作用于你自己的数据库。

## 数据目录 {#the-data-directory}

所有需要在容器重启后保留的内容都放在 `SPECIVO_DATA_DIR` 下（默认 `./specivo-data`）：

- `postgresql/`：内置数据库的文件
- 上传到工作项、维基页面和评论的附件
- `mail_in/`：收到的原始邮件，保留 30 天（见[接收邮件](#incoming-mail)）
- `logs/`：应用和 nginx 的日志
- 主题，以及嵌入模型（如果你下载了它）

备份该目录时要同时备份数据库转储。见[备份与恢复](backup-restore.md)。

## 附件清理回收站 {#attachment-sweep-trash}

每天夜间，worker 会把没有任何记录指向、且存在超过一天的附件文件移到数据目录下的 `attachments/.sweep-trash/<YYYY-MM-DD>/`，并保留它们原来的子文件夹（`meeting-media/`、`thumbnails/`）。worker 日志会记下每个文件的名称、大小和修改时间。按日期命名的文件夹在 `ATTACHMENT_SWEEP_TRASH_DAYS` 天（默认 14）之后永久删除。只有在 `delete` 模式下才会清除回收站：`dry_run` 或 `off` 模式下永远不清除，熔断机制拦停清理的那一晚也不清除。

要找回文件，先确认连接的数据库是正确的（或者设置 `ATTACHMENT_FILE_SWEEP=off` 并重启 `celery-worker`），否则第二天夜里它们又会被清走。然后把日期文件夹中的文件链接回附件目录，再删除该文件夹。硬链接（`-l`）不占用额外空间，`-n` 则保证不覆盖已存在的文件：

```bash
docker compose exec celery-worker sh -c \
  'cd data/attachments && cp -al -n .sweep-trash/2026-12-20/. . && rm -r .sweep-trash/2026-12-20'
```

如果你改过 `ATTACHMENT_UPLOAD_DIR`，把 `cd` 的目标从 `data/attachments` 换成那个目录。

回收站与附件在同一块磁盘上，因此在清除之前会一直占用空间。附件目录必须只属于一个 Specivo 实例：两个实例共用的话，各自都会把对方的文件当作多余文件。

## PostgreSQL 版本 {#postgresql-version}

Specivo 支持 **15** 及以上版本的[外部 PostgreSQL 服务器](#external-database-and-redis)。完整测试套件在 19 上运行。CI 在 15、18 和 19 上运行外部数据库冒烟测试，并测试内置数据库从 18 到 19 的升级。[数据库检查](#database-check)在 15–17 上会给出警告，因为它们不在主要测试范围内。`NULLS NOT DISTINCT` 唯一约束要求 PostgreSQL 15。

内置数据库是 PostgreSQL 19，除非你用 `SPECIVO_PG_IMAGE` 另行选择：

```bash
# .env
SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
```

请在 **首次启动之前** 设置。镜像把每个主版本的文件放在各自的子目录中（`<SPECIVO_DATA_DIR>/postgresql/18`、`.../19`），因此在已有数据的实例上，只手动修改 `SPECIVO_PG_IMAGE` 是不够的：新主版本没有自己的数据时，数据库会拒绝启动并说明原因。要把现有数据库迁移到更新的主版本，运行 `scripts/pg-upgrade.sh`，详见[升级 PostgreSQL](upgrading.md#upgrading-postgresql)。

外部服务器升级到更新的主版本，请使用服务商的主版本升级流程。见[升级外部数据库](#upgrading-an-external-database)。

## PostgreSQL 配置档 {#postgresql-profiles}

内置 PostgreSQL 启动时使用按主机内存设定的一组参数，由 `.env` 中的 `DB_PROFILE` 选择：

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

这里的内存指整台主机的内存：各配置档已为 `api`、各个 worker、嵌入模型（每个 `celery-embeddings` 进程占几百 MB）和 Valkey 留出了空间。每个配置档还假定使用 SSD 存储（`random_page_cost = 1.1`、`effective_io_concurrency = 200`），压缩预写日志（WAL），并且比 PostgreSQL 的默认设置更早地对繁忙的表执行 vacuum 和 analyze。各配置档的完整内容见下文，以 `postgresql.conf` 配置行的形式给出。

修改 `DB_PROFILE` 后，重建数据库容器：`docker compose up -d db`。数据库日志会写明启动时使用的配置档（`docker compose logs db | grep profile`）。使用上述四个值以外的值时，数据库会报错并停止。

**共享内存**。并行查询和并行索引构建把工作内存放在容器的 `/dev/shm` 中，其大小为 `DB_SHM_SIZE`（默认 `1g`）。只有在有任务运行时才会占用。`small` 和 `medium` 用默认值就够；使用 `large` 时，请设置 `DB_SHM_SIZE=4g`。`/dev/shm` 小于配置档的需要时，数据库仍会启动，并记录一条警告说明情况。

**在配置档之上叠加自己的设置**。不要编辑 `docker-compose.yml`，每次升级都会替换它。在 `docker-compose.override.yml` 中给出个别设置；它们优先于配置档的值：

```yaml
# docker-compose.override.yml
services:
  db:
    command: postgres -c work_mem=24MB -c max_connections=250
```

调高 `max_connections` 时，耗内存的是各进程实际打开的每个连接，而不是上限本身；Specivo 会打开多少连接，见[连接池](#connection-pool)。

**`ALTER SYSTEM` 与挂载的 `postgresql.conf`**。配置档通过服务器命令行（`-c`）传递设置，而 PostgreSQL 把命令行参数排在 `postgresql.conf` 和 `postgresql.auto.conf`（`ALTER SYSTEM` 写入的文件）之上。因此配置档指定的设置不受这两个文件影响：`ALTER SYSTEM SET work_mem = '64MB'` 会被保存并显示为待生效，但实际生效的仍是配置档的值。要用文件或 `ALTER SYSTEM` 管理设置，请设置 `DB_PROFILE=none`；只想改少数几项的话，按上文在 `command:` 中给出。如果 `postgresql.auto.conf` 中有设置而配置档又处于启用状态，数据库启动时会记录一条警告（`docker compose logs db | grep auto.conf`）。

### 使用自己的数据库 {#postgresql-profiles-external}

`DB_PROFILE` 只作用于内置的 `db` 服务。对于[自己的数据库](#external-database-and-redis)，按数据库主机的内存选择合适的配置档，把其中的配置行写入数据库的 `postgresql.conf`（或其 `conf.d/` 目录下的某个文件），然后重启 PostgreSQL：`shared_buffers`、`max_connections`、`max_worker_processes` 和 `autovacuum_max_workers` 只有重启后才生效。在托管服务上，把同样的值设为服务器参数。这些大小假定数据库与 Specivo 共用一台主机；数据库独占主机时，`shared_buffers` 可以调到内存的四分之一，`effective_cache_size` 可以调到四分之三。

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

查看服务器实际使用的值：在 `psql` 中执行 `SHOW shared_buffers;`、`SHOW max_connections;` 等。如果服务器上的这些参数以前调优过，两个值中保留较大的那个。

## 请求时间限制 {#statement-timeouts}

请求执行的每条数据库语句都有时间限制（PostgreSQL 的 `statement_timeout`），这样一条慢查询就不会把数据库连接占用好几分钟，连带拖住其他所有人的请求。限制的大小取决于请求做什么：

| 请求类别 | 包含的请求 | 变量 | 默认值 |
|---|---|---|---|
| 读取 | 使用 `GET` 或 `HEAD` 的页面和 API 调用、实时更新（WebSocket）、只读的 MCP 工具（`readOnlyHint`） | `DB_STATEMENT_TIMEOUT_READ_SECONDS` | `10` |
| 写入 | 其他所有方法（`POST`、`PATCH`、`PUT`、`DELETE`）、修改数据的 MCP 工具 | `DB_STATEMENT_TIMEOUT_WRITE_SECONDS` | `30` |
| 报表 | AI 支出报告、审计日志、冲刺（Sprint）分析、报销申请导出、管理端的重算和导入、删除项目或批量删除工作项，以及 MCP 工具 `specivo_ai_usage_report`、`specivo_knowledge_report` 和 `specivo_ai_reimbursement_claims` | `DB_STATEMENT_TIMEOUT_REPORT_SECONDS` | `120` |
| 健康检查 | `/health/` | `DB_STATEMENT_TIMEOUT_HEALTH_SECONDS` | `3` |
| 匿名 | 没有账户的访客发起的读取 | `DB_STATEMENT_TIMEOUT_ANONYMOUS_SECONDS` | `2` |

取值单位为秒，可以带小数（`2.5`）。设为 `0` 时，Specivo 不为该类别设置限制（匿名读取不能这样设），此时数据库自身的 `statement_timeout` 生效：默认没有，或者是你用 `ALTER ROLE` 或 `ALTER DATABASE` 设置的值。限制针对每条语句，而不是整个请求：一个页面执行五十条很快的查询不受影响。语句等待被其他修改锁住的行所花的时间也计入其中。写入要么全部成功，要么全部不生效：其中一条语句被中断时，整个请求回滚，什么都不会保存。搜索在它自身的限制（15 秒）和请求的限制两者中较小的一个处停止。

语句运行超过限制时，PostgreSQL 会终止它，Specivo 的响应如下：

- **在浏览器中**，显示一个说明请求耗时过长的页面，状态码 `503`（就地加载的页面局部会在原本的位置显示同样的消息）；
- **通过 REST API**，返回状态码 `503`，错误代码 `statement_timeout` 和 `details.timeout_seconds`，以及响应头 `X-Specivo-Error: statement_timeout`；
- **通过 MCP**，返回一个工具错误，说明查询耗时过长以及如何缩小范围（加筛选条件、限定一个项目、调小 `limit`、分页）。

消息中给出的限制就是终止该语句的那个限制（对匿名访客来说，是匿名类别的限制）。每次超时都由 `api` 记录为一条警告，包含路由、请求类别和限制值：`docker compose logs api | grep "Statement timeout"`。如果普通页面上也有人遇到超时，通常是数据库内存不足或正忙于其他事情：先检查[配置档](#postgresql-profiles)。要调高某个限制，在 `.env` 中设置对应变量，然后运行 `docker compose up -d`。

后台任务、迁移和命令行工具没有自己的语句限制；它们受[任务时间限制](#task-time-limits)约束。

## 后台任务时间限制 {#task-time-limits}

每个后台任务都有软、硬两个时间限制。超过软限制后，任务会被要求停止：耗时较长的[维护作业](#maintenance-jobs)会处理完手头这一批，记下进度后停止，下次运行从那里继续；其他任务则立即停止，随后重试或按计划再次运行。超过硬限制后，worker 进程会被结束。硬限制等于软限制再加上它的十分之一（至少一分钟）。

软限制按任务类别设置，单位为秒：

| 变量 | 任务 | 默认值 |
|---|---|---|
| `CELERY_SOFT_TIME_LIMIT_INDEXING` | 已变更内容的搜索索引和向量嵌入、单个项目的链接和术语表匹配、概念提取 | `1800`（30 分钟） |
| `CELERY_SOFT_TIME_LIMIT_MAINTENANCE` | 向量嵌入回填、搜索索引和链接图重建、模型删除、智能体会话重建、AI 费用重算、夜间的链接建议和向量统计 | `21600`（6 小时） |
| `CELERY_SOFT_TIME_LIMIT_REPORTS` | AI 支出预算检查、AI 使用汇总、智能体会话刷新 | `600` |
| `CELERY_SOFT_TIME_LIMIT_EMAIL` | 通知邮件、外发 webhook、代码仓库事件 | `300` |
| `CELERY_SOFT_TIME_LIMIT_RETENTION` | 审计日志和对话的分区，旧通知、维基回收站和过期录制文件的清除 | `3600` |
| `CELERY_SOFT_TIME_LIMIT_CLEANUP` | 过期令牌、孤立的附件和对话 | `1800` |
| `CELERY_SOFT_TIME_LIMIT_DEFAULT` | 重复工作项、汇率、AI 模型价格，以及插件添加的任务 | `900` |

少数任务保留各自更短的限制（录制文件元数据、媒体 worker 的上报、Valkey 内存检查、审计节流）。在大型实例上，向量嵌入回填达到限制后会重试一次并从断点继续；此后需要你再次启动它，它会从停下的地方接着做。在 `.env` 中设置这些变量（每个 Specivo 容器都读取该文件，由 worker 应用它们），然后运行 `docker compose up -d`。

## 连接池 {#connection-pool}

`api` 维护一个数据库连接池，由它的页面、REST 调用和 MCP 工具调用共用：

| 变量 | 说明 |
|---|---|
| `DB_POOL_SIZE` | 保持打开的连接数。默认 `10`。 |
| `DB_MAX_OVERFLOW` | 负载高时额外打开、之后再关闭的连接数。默认 `20`。 |
| `DB_POOL_TIMEOUT_SECONDS` | 请求等待空闲连接多久后失败。默认 `30`。 |

Celery worker 不维护连接池：运行中的任务自己打开一个连接，持有作业锁期间再多开一个，所以每个 worker 进程按两个连接算。把它们加起来，让总和低于服务器的 `max_connections`，并为管理和备份留出余量：

```text
api processes × (DB_POOL_SIZE + DB_MAX_OVERFLOW)
+ 2 × (celery-worker processes + celery-embeddings processes + 1 for celery-beat)
+ about 10 in reserve (superuser connections, psql, pg_dump)
< max_connections
```

内置服务栈运行在 4 核主机上时：1 × 30 + 2 × (4 + 1 + 1) + 10 = 52，远低于 `small` 配置档的 100。`celery-worker` 每个 CPU 运行一个进程，`celery-embeddings` 运行 `EMBEDDING_WORKER_CONCURRENCY` 个进程。负载均衡器后面的多个 `api` 容器各有自己的连接池。加大连接池并不能让繁忙的数据库变快：请求在等连接时，先找慢语句（它们有日志记录，见[请求时间限制](#statement-timeouts)）。

## 数据库检查 {#database-check}

在执行数据库迁移之前，`api` 容器会检查它所连接的数据库，并把结果写入日志（`docker compose logs api`）：

```text
Checking the database at postgresql+asyncpg://specivo:***@db:5432/specivo...
PostgreSQL 19.0, pgvector 0.8.1 (role specivo)
Database check passed.
```

如果 Specivo 无法使用该数据库，它会 **中止启动**：容器退出，日志说明原因和修复办法，Docker 会不断重启容器，直到数据库修好为止。出现这种情况的原因有：

- 服务器版本低于 PostgreSQL 15；
- Specivo 需要的某个扩展，即 `vector`（pgvector **0.8** 或更高版本）、`pg_trgm`、`btree_gist` 和 `ltree`，没有安装，而数据库角色又无法创建：服务器不提供它，提供的 pgvector 低于 0.8，或者拒绝了该角色。检查会在一个随后回滚的事务中逐个尝试创建缺失的扩展，因此得到的就是服务器自己给出的答复。pgvector 不是可信扩展：在你自己的数据库上，除非已经安装，否则需要由超级用户（或云服务的管理员角色）执行一次 `CREATE EXTENSION vector;` 来创建；
- pgvector 已安装但低于 0.8。在服务器上安装更新的 pgvector，然后以超级用户或扩展所有者的身份执行 `ALTER EXTENSION vector UPDATE;`。

在 PostgreSQL 15–17 或高于 19 的主版本上，它会 **给出警告并继续启动**。

**管理 → 管理控制台** 的 **数据库** 卡片会显示 PostgreSQL 和 pgvector 的版本，并附带同样的警告。该卡片只显示已安装的 pgvector。

要在切换之前检查某个数据库（例如新的外部数据库），针对它的 URL 运行检查。Specivo 可以使用该数据库时（包括有警告的情况）退出码为 0，不能使用时为 1，检查无法运行（URL 无效或连接不上）时为 2。为了不让密码留在 shell 历史和进程列表中，先把 URL 读入一个变量：

```bash
read -rs NEW_DATABASE_URL     # paste postgresql://user:pass@db.example.com:5432/specivo
docker compose exec -e NEW_DATABASE_URL="$NEW_DATABASE_URL" api \
  sh -c 'python -m specivo.cli.db_check --database-url "$NEW_DATABASE_URL"'
```

不带 `--database-url` 时，它检查 `DATABASE_URL`。

## 长时间运行的维护作业 {#maintenance-jobs}

有三个作业会遍历整张表，或者表中属于某个项目的部分：

- **搜索索引重建**（**管理 → 设置** 下或项目搜索设置中的 **立即重建索引**，`make reindex-fts`）；
- **链接图重建**（项目设置或实例设置中的 **重建链接图**，`make rebuild-links`，以及每小时一次、针对从未建过索引的项目的回填）；
- **某个模型的向量嵌入回填**（`POST /api/v1/admin/embedding-models/{id}/backfill/`）。

第四个作业 `audit_issue_ids` 在升级到 0.19.0 之后运行一次，并且自行启动：它为较早的安全审计记录补上各自涉及的工作项，从最新的月份开始，每批 1,000 行，重启后继续，直到每一行都补齐。

每个作业都按 id 顺序分小批处理，每批单独提交：大约 1,000 行搜索索引、100 个有变更的链接来源，或 256 个待嵌入的分块。没有哪一批会让事务打开超过几秒钟，因此在大型实例上运行作业时，vacuum 跟得上，数据库也不会堆积预写日志。

**断点续跑**。每一批还会记录作业的进度。如果作业中途停止（出错、worker 或容器重启、对命令按了 Ctrl-C），针对同一范围再次启动同一作业时，会从它最后提交的那一批之后继续，而不是从头再来。以下情况下，新的运行会从头开始：

- 上一次运行已经完成；
- 你明确要求：在启动作业的 REST 调用上加 `?restart=true`，或在命令上加 `--restart`（`make reindex-fts ARGS=--restart`、`make rebuild-links ARGS=--restart`）；
- 请求的参数不同：用另一个 `force` 值发起的链接重建，或搜索语言变更之后的搜索索引重建。

同一范围内，一个作业同时只能有一次运行处于活动状态。再请求一次会得到 `409`，命令行则会提示该范围已被另一次运行占用。

**未变更的链接来源会被跳过**。链接图重建会记住每个工作项描述、评论和维基页面在上次建立链接时的内容，此后文本没有变化的就跳过。但在以下情况下，文本仍会被重建：

- 它包含指向不存在对象的链接，或者提到了建立链接时尚不存在的项目标识或 `[[Word:Page]]` 页面：目标现在可能已经存在；
- 它链接到的对象在链接建立之后发生了变化（页面被移入回收站、重命名或移动，工作项被移动或重新编号），它通过重命名留下的重定向才能到达某个页面，或者有人上传了与它所链接的文件同名的更新文件；
- 自它建立链接以来，有项目被创建或有项目标识发生了变更：某个标识现在可能指向另一个项目。因此在这类变更之后的第一次重建会把每段文本都重建一遍。

发生在文本上次建立链接之前 10 分钟以内的变更，也算作在它之后，这样在重建读取文本时仍在保存中的变更就不会被漏掉。除此之外，在没有任何变化的情况下再次重建只会读取数据。想无论如何全部重建（例如链接看起来不对时），加上 `?force=true` 或 `--force`（`make rebuild-links ARGS=--force`）。

**进度**。设置页面中的卡片显示当前的处理数量；中途停止的作业会显示 *已在约 M 项中处理 N 项后停止；下次运行将从此处继续。* 管理员可以通过 REST API 读取同样的记录：

```bash
curl -H "Authorization: Bearer $TOKEN" https://specivo.example.com/api/v1/admin/maintenance-jobs/
```

每个条目都给出作业名称（`embedding_backfill`、`embedding_model_drop`、`fts_reindex`、`link_rebuild`）及其范围（`instance`、`project:<id>`、`model:<id>`），以及 `state`（`running`、`done` 或 `failed`，失败时附带 `error`：只有错误类型，完整的错误信息在 worker 日志中）、`processed` 与 `total`（实例范围的运行中，`total` 是根据数据库统计信息得出的估计值，用 `total_is_estimate` 标明）、`percent`、`started_at`、`last_batch_at` 和 `attempts`（1 加上每次续跑各计 1）。`requested_by_id` 和 `requested_by_login` 指明是谁启动了当前这次运行（包括续跑），`run_options` 说明启动方式（`restart`，链接重建还有 `force`）；由实例自行启动的运行（每小时的链接回填、升级后的回填、命令行运行）中，这两项为空。请求一次运行还会在[审计日志](audit-log.md#embedding-models)中写入 `maintenance_run_requested`。如果某个作业仍显示 `running`，但 `last_batch_at` 已经很久没有更新，说明它的 worker 丢了；再次启动即可续跑。每个作业的状态端点以 `job` 字段给出同样的记录：`.../search/reindex/status/`、`.../links/rebuild/status/`、`/api/v1/admin/embedding-models/{id}/backfill/status/`，以及针对正在删除的模型的 `/api/v1/admin/embedding-models/{id}/drop/status/`。删除模型是一个后台任务，失败后会以逐渐拉长的间隔重试；任务丢失时，它的状态会显示 `stale: true`，对该模型再发一次 `DELETE` 即可重新启动（见[更换模型](semantic-search.md#changing-the-model)）。

不是管理员的项目经理可以看到项目的搜索索引和链接重建进度（`state`、`processed`、`total`、`resumable`）以及来源数量，但看不到作业的 `cursor`、`params`、`task_id` 和启动者，也看不到有多少链接来源被重建或跳过，以及各来源的错误：这些信息涉及指向其他项目的链接，而该经理未必有权查看那些项目。

失败的向量嵌入回填会在一分钟后重试一次。在此之前它一直持有该模型的运行锁，因此期间不会有针对该模型的其他回填启动；只有当该作业仍是当初失败的那一个时，重试才会从断点继续。如果模型产生不了向量（它的文件已被删除），回填会以 `EmbeddingUnavailableError` 停止，而不是什么都没嵌入就算完成。

## 电子邮件（SMTP） {#email-smtp}

配置了 SMTP 之后，Specivo 可以为[通知](../notifications/index.md)（提及、指派、评论，以及用户自行开启的状态和字段变更）和密码重置发送电子邮件。不配置邮件也完全可以正常使用：通知只留在应用内。

```bash
# .env
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_TLS=true
SMTP_USER=notifications@example.com
SMTP_PASSWORD=...
```

关于同一个工作项的所有邮件主题相同，都是 `[KEY-123] issue subject`，并指向同一个邮件会话，因此邮件客户端会把它们归为一组对话；每封邮件的第一行说明发生了什么（“…… 已将其指派给你”“…… 发表了评论”）。每封邮件都带有 `Message-ID`、`Date` 和 `Auto-Submitted: auto-generated`，因此不会收到外出自动回复。关于工作项的邮件还带有 `X-Specivo-Issue`、`X-Specivo-Project` 和 `X-Specivo-Event`（`assignment`、`updated`、`comment` 或 `mention`），以及每个项目各自的 `List-Id`，便于设置过滤规则。

每个人收到的邮件都用其本人的语言书写，即 **偏好设置** 中设置的语言；该语言不可用时使用实例的默认语言。邮件中的时间按其时区显示。邮件末尾是指向工作项或评论的链接，由 [`APP_URL`](#public-address-app_url) 生成。`APP_URL` 为空时，链接会被省略。如果它仍指向 `localhost`，链接也会指向那里，Specivo 会在启动时记录一条警告。

通知邮件跟随应用内的通知。提及、指派和回复在几秒内发出。评论和其他事件会等待每个人设定的延迟（默认 10 分钟，在其[通知设置](../notifications/settings.md)中设置），然后按工作项合并成一封邮件发出；对方已经读过的通知不再发送邮件。延迟邮件由一个每分钟运行一次的作业发送。内置的 `celery-beat` 和 `celery-worker` 容器无需任何改动就会运行它。如果你运行自己的 beat 调度器，或者 worker 不读取默认的 `celery` 队列，请确保任务 `specivo.tasks.notifications.sweep_notification_emails` 每分钟被调度一次并有 worker 消费；否则只有即时邮件会发出。

邮件只发给能打开该工作项的人，因此私有工作项的主题不会泄露给其他任何人。被 `@username` 提及的人会收到一封说明此事的邮件；如果此人同时关注了该工作项或是其负责人，关于这条评论就只会收到这一封邮件。

`Message-ID` 以 `SMTP_FROM` 的域名结尾。要使用其他域名（例如发件地址使用的是共享邮件服务商的域名时），请设置：

```bash
# .env
SMTP_MESSAGE_ID_DOMAIN=specivo.example.com
```

该值必须是普通主机名（字母、数字、连字符和点）；其他任何值都会导致 Specivo 拒绝启动。如果没有设置它，而 `SMTP_FROM` 的域名又不是普通主机名，则使用 `APP_URL` 的主机名。

## 接收邮件 {#incoming-mail}

Specivo 可以接收邮件，这样大家就能通过电子邮件回复工作项通知。此功能默认关闭，要由管理员在 **管理 → 接收邮件** 中开启，在此之前不会存储或处理任何内容。配置方法、来源和设置页面的说明见[接收邮件](incoming-mail/index.md)。各项限制和路径在 `.env` 中设置：

```bash
# .env
MAIL_IN_STORAGE_DIR=data/mail_in
MAIL_IN_MAX_MESSAGE_MB=25
MAIL_IN_RAW_RETENTION_DAYS=30
MAIL_IN_LOG_RETENTION_DAYS=400
```

**存储与保留期**

| 变量 | 默认值 | 含义 |
|---|---|---|
| `MAIL_IN_STORAGE_DIR` | `data/mail_in` | 收到的每封邮件按原样保存的位置，每封一个文件，只有应用可读。请把它放在数据卷上（默认值即是如此）。 |
| `MAIL_IN_MAX_MESSAGE_MB` | `25` | 可接受的最大邮件大小，取值 `1` 到 `100`。更大的邮件只根据邮件头记录日志，然后被拒绝。 |
| `MAIL_IN_STORAGE_QUOTA_MB` | `10240` | 磁盘上同时保存的原始邮件总量，由所有来源共用（除非管理员另行设置，否则各来源平分）。至少为 `MAIL_IN_MAX_MESSAGE_MB`。配额用满时，会告知来源稍后重试。 |
| `MAIL_IN_RAW_RETENTION_DAYS` | `30` | 收到的邮件保留多少天，取值 `1` 到 `365`。邮件中含有引用的文本和个人数据，因此到期后由每日作业删除。 |
| `MAIL_IN_LOG_RETENTION_DAYS` | `400` | 邮件的日志记录保留多少天，取值 `30` 到 `3650`，且不得小于 `MAIL_IN_RAW_RETENTION_DAYS`（否则 Specivo 拒绝启动）。原始邮件删除后，这条记录只保留元数据（不含主题和地址）；Specivo 靠它识别重复发送的回复，因此回复地址的有效期不能超过它。 |

**来源**

| 变量 | 默认值 | 含义 |
|---|---|---|
| `MAIL_IN_HTTP_RATE_LIMIT_PER_MINUTE` | `120` | 同一客户端地址每分钟可向 HTTP 来源发送的请求数。超出的请求得到 `429`。计数保存在 Valkey 中，因此只在 `RATE_LIMIT_ENABLED` 开启时生效。 |
| `MAIL_IN_SOURCE_MESSAGES_PER_HOUR` | `600` | 每个来源每小时的邮件数。计数保存在 Valkey 中，因此只在 `RATE_LIMIT_ENABLED` 开启时生效。 |
| `MAIL_IN_HTTP_READ_SECONDS` | `120` | HTTP 来源等待整封邮件到达的最长时间，最大 `3600`。 |
| `MAIL_IN_DELIVERY_CONCURRENCY` | `4` | 每个进程同时存储的邮件数，取值 `1` 到 `64`。 |
| `MAIL_IN_POLL_INTERVAL_SECONDS` | `60` | 两次 IMAP 轮询之间的间隔，取值 `10` 到 `3600`。 |
| `MAIL_IN_POLL_BATCH` | `50` | 每次轮询从每个邮箱最多取回的邮件数，最大 `1000`。 |
| `MAIL_IN_POLL_SOURCE_SECONDS` | `60` | 每次轮询中每个邮箱的时间预算，取值 `5` 到 `600`。 |
| `MAIL_IN_IMAP_TIMEOUT_SECONDS` | `30` | IMAP 每个网络步骤的超时时间，最大 `300`。 |
| `MAIL_IN_IMAP_COMMAND_SECONDS` | `300` | 单条 IMAP 命令允许的最长耗时，最大 `3600`。 |
| `MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS` | `false` | 允许 IMAP 来源访问位于私有地址或回环地址上的邮件服务器（以及明文 IMAP）。见[内网中的邮件服务器](incoming-mail/imap-source.md#mail-servers-on-your-own-network)。 |

**回复**

| 变量 | 默认值 | 含义 |
|---|---|---|
| `MAIL_IN_REPLY_USER_PER_HOUR` | `30` | 一个人一小时内可通过电子邮件添加的回复数，所有工作项合计。 |
| `MAIL_IN_REPLY_ISSUE_PER_HOUR` | `60` | 一个工作项一小时内可通过电子邮件收到的回复数。 |
| `MAIL_IN_NOTICE_PER_HOUR` | `3` | 一个人一小时内可收到的拒收通知数。 |
| `MAIL_IN_NOTICE_PER_DAY` | `10` | 一个人一天内可收到的拒收通知数。 |

回复限制统计的是已经成为评论的回复。邮件附件的大小限制是 `ATTACHMENT_MAX_SIZE_MB`，与上传相同。

字节内容完全相同的邮件被再次投递时，无论经由同一个来源还是两个来源，都只存储和处理一次。内置的 `celery-beat` 运行以下作业来保证流程推进：`specivo.tasks.inbound_mail.sweep_inbound_messages`（每分钟：处理丢失或到了重试时间的邮件）、`specivo.tasks.inbound_mail.poll_mail_sources`（每 `MAIL_IN_POLL_INTERVAL_SECONDS` 秒）和 `specivo.tasks.inbound_mail.purge_inbound_mail`（每天 UTC 02:45：清除超过保留期的原始文件和日志记录）。如果你运行自己的 beat 调度器，这三个都要调度。

## 公开地址（APP_URL） {#public-address-app_url}

Specivo 用 `APP_URL` 生成所有离开实例的地址：邮件中的链接、[代码仓库集成](../integrations/repositories.md)的 webhook URL、[单点登录](single-sign-on/index.md)提供商的重定向 URI 和后端通道登出 URI，以及它的 [SCIM](single-sign-on/scim.md) 基础 URL。它从不采用浏览器访问时使用的地址，因为客户端可以伪造这个地址。把它设为人和其他系统访问 Specivo 时使用的协议、主机和端口（非默认端口时），不要带 `STEALTH_PREFIX`，然后重启：

```bash
# .env
APP_URL=https://specivo.example.com
```

默认值 `http://localhost:8030` 只在运行 Specivo 的机器上有效。当 `APP_URL` 为空或指向本机（`localhost` 或 `*.localhost` 名称、`127.0.0.1` 或其他回环地址、`::1`、`0.0.0.0`）时：

- 显示这些 URL 供复制的页面（项目的 **设置 → 代码仓库**，以及单点登录提供商的 **连接** 和 **预配（SCIM）** 部分）会显示一条带有当前值的警告；
- 在 `DEBUG=false` 的情况下，Web 应用和后台 worker 启动时各记录一条警告。

如果 `APP_URL` 是真实地址，而你是用另一个主机名打开页面的，同样的页面也会提示：你复制的 URL 带的是 `APP_URL` 的主机名，它未必能访问到这个实例。

## 路径前缀（STEALTH_PREFIX） {#path-prefix-stealth_prefix}

`STEALTH_PREFIX` 让整个实例在你选定的路径之下提供服务，这样探测已知地址（`/login/`、`/api/v1/`、`/static/`）的扫描器什么也找不到：

```bash
# .env
STEALTH_PREFIX=/x7k2-tracker
```

它覆盖一切：网页及其样式表、脚本、字体和图片，API，[MCP](../ai-agents/connecting.md) 端点，代码仓库 webhook，单点登录和 SCIM，健康检查，[实时更新的 socket](#live-updates-websockets)，可安装的应用（其起始页和作用范围），以及 API 文档。按上面的设置，用户在 `https://specivo.example.com/x7k2-tracker/` 登录，智能体连接到 `https://specivo.example.com/x7k2-tracker/mcp/`。页面发出的每个链接、表单、重定向和请求都留在前缀之下，渲染后的 Markdown 中的链接（工作项引用、`[[wiki links]]` 和附件）也一样。你在 Markdown 中自己写了路径的链接（`[spec](/issue/ACME-12/)`）同样会加上前缀；从地址栏复制的链接已经带有前缀，会保持原样。

前缀之外的请求只会得到一个光秃秃的 `404 Not Found`，其中既不提 Specivo，也不提前缀。只有 `robots.txt` 和站点地图留在根路径下，而带前缀的实例永远不会被索引（见[搜索引擎](#search-engines)）。

- **格式**。一个或多个路径段，由字母、数字、`.`、`_`、`~` 和 `-` 组成。开头的斜杠会自动补上，结尾的斜杠会去掉。它不能以 Specivo 自身使用的路径开头（`/api`、`/static`、`/projects`、`/login` 等）；使用这样的值时 Specivo 无法启动。`APP_URL` 不要带前缀：Specivo 会自己加上。
- **反向代理**。原样透传路径。代理把 `https://specivo.example.com/x7k2-tracker/...` 作为 `/x7k2-tracker/...` 转发给 Specivo；不得去掉或改写前缀。内置 nginx 已经这样做了，并且从 `.env` 中读取同一个 `STEALTH_PREFIX`，用于它的缓存、健康检查、MCP 流式传输和 WebSocket 规则。在那里写前缀时不要带结尾的斜杠。
- **修改前缀**。修改后要重启。书签、已安装的应用、MCP 客户端设置、代码仓库 webhook 以及在身份提供商（IdP）处登记的地址都保存着旧路径，必须逐一更新。保存在 Markdown 中的链接继续有效：Specivo 在渲染时加上前缀。

## 搜索引擎 {#search-engines}

默认情况下，搜索引擎不会索引任何内容。每个响应都带有 `X-Robots-Tag: noindex, nofollow, noarchive`，`/robots.txt` 的内容是 `Disallow: /`，`/sitemap.xml` 返回 404。

索引需要主动开启，而且范围永远只限于没有账户的访客本来就能阅读的页面。同时满足以下所有条件时，页面才可被索引：

1. **已开启搜索引擎索引**：勾选 **管理 → 设置 → 匿名访问** 中的复选框 **允许搜索引擎索引公开页面**，或设置 `SEARCH_ENGINE_INDEXING=true`。复选框优先于环境变量。
2. **已开启匿名访问**（同一卡片中的开关）。
3. **项目是公开的、处于活动状态，并且已选择加入**工作项、维基或两者的匿名访问。
4. **页面无需账户即可访问**：项目列表、项目页面、项目的工作项列表、工作项页面和维基页面。

无论怎么设置，以下内容始终是 `noindex`：私有项目、未选择加入的项目、已归档的项目、私有的工作项和评论、已登录访客看到的任何内容、登录和密码页面、错误页面和重定向、管理页面、JSON API 和 MCP。搜索结果页，以及带查询字符串（筛选、排序、分页）打开的任何公开页面，会带上 `noindex, follow` 发送：爬虫可以跟随其中的链接，但不索引这些页面。可索引的页面仍保留 `noarchive` 和 `Cache-Control: no-store`，并带有由 [`APP_URL`](#public-address-app_url) 生成的 `<link rel="canonical">`；工作项和维基页面还会根据正文生成一段简短的 `<meta name="description">`。

当索引生效且至少有一个项目可读时：

- **`/robots.txt`** 允许 `/projects/`、可读项目的页面（`/projects/KEY/`）和工作项（`/issue/KEY-`），禁止其他一切，并给出站点地图的位置。
- **`/sitemap.xml`** 是一个站点地图索引。它指向 `/sitemaps/projects.xml`（项目列表、项目页面和工作项列表），以及按项目划分的工作项和维基页面站点地图，每个最多 5,000 个 URL（`/sitemaps/KEY/issues-N.xml`、`/sitemaps/KEY/wiki-N.xml`）。其中只列出没有账户的访客能打开的工作项和维基页面，并附上最后修改时间。链接由 `APP_URL` 生成，因此要先把它设为公开地址。

变更在下一次请求时生效：关闭匿名访问或索引，或者让某个项目退出，会立即把它从 `robots.txt` 和站点地图中移除，并恢复 `noindex`。搜索引擎会按自己的节奏删除已经索引的页面。

带有 `STEALTH_PREFIX` 的实例永远不会被索引：`robots.txt` 和站点地图在根路径下提供，会暴露前缀。

**让某个公开项目不被搜索引擎收录**。索引是实例级别的设置。要排除某个项目，同时保留它无需账户即可阅读，可在管理设置 `robots_txt`（或 `ROBOTS_TXT`）中写入自己的 `robots.txt`，它会替换自动生成的那份，例如：

```text
User-agent: *
Allow: /projects/$
Allow: /projects/ACME/
Allow: /issue/ACME-
Disallow: /

Sitemap: https://specivo.example.com/sitemap.xml
```

站点地图仍会列出每个可读的项目；如果介意这一点，就去掉 `Sitemap:` 那一行。

**代码仓库动态**。公开项目的工作项页面可以显示代码仓库动态：提交信息、分支名称和拉取请求标题。项目一旦可被索引，搜索引擎也能抓取这些文本。请在公开项目并开启索引之前做好决定。

## 搜索限流 {#search-rate-limits}

每次搜索都要在数据库中执行查询，混合搜索或语义搜索还要在服务器的 CPU 上运行[嵌入模型](#semantic-search-model)（在 `celery-embeddings` worker 中，见[搜索查询在哪里嵌入](#query-embedding)）。因此搜索按客户端地址限流，适用于搜索页面和 REST 搜索端点（`GET /api/v1/search/`），适用于所有搜索模式，有账户和没有账户的人都受限制。没有账户的人使用的搜索与其他人相同，默认是混合搜索，但范围仅限于他们无需登录即可阅读的内容。

| 变量 | 用途 / 默认值 |
|---|---|
| `SEARCH_RATE_LIMIT_ANONYMOUS_PER_MINUTE` | 同一客户端地址在未登录状态下每分钟可执行的搜索次数。默认 `10`。 |
| `SEARCH_RATE_LIMIT_PER_MINUTE` | 同一客户端地址在已登录状态下每分钟可执行的搜索次数。默认 `60`。之所以更高，是因为同一地址后面的整个办公室共用这一额度。 |
| `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` | 查询的向量嵌入在 Valkey 中保留多少秒，这样重复的查询或翻到下一页结果时不必再次运行模型。默认 `300`；`0` 关闭缓存。 |

这两个额度相互独立，搜索页面和 REST 端点共用它们：从一个换到另一个不会重新计数。IPv6 客户端按其 /64 网段计数，与其他按地址的限制一样。只打开搜索页面而不搜索不计数。

超出限制时，搜索页面显示一个简短的页面，说明搜索已暂停以及访客何时可以重试，状态码为 `429`，并带 `Retry-After` 响应头（单位为秒）。REST API 返回 `429` 和它通常的 JSON 错误，代码为 `rate_limit_exceeded`，并带同样的响应头。其他所有受限流的网页也以同样的方式响应，只是措辞更通用。

在反向代理之后，要设置 [`TRUSTED_PROXIES`](#client-addresses-behind-a-proxy)，否则所有访客共用代理的额度。Valkey 不可用时，搜索不受限制，其他所有限流也一样；`RATE_LIMIT_ENABLED=false` 会关闭所有限流。

## AI 报告限流 {#ai-report-rate-limits}

AI 使用图表和支出报告要汇总一个人或一个项目的全部 AI 使用数据并换算金额，因此每个人每分钟有一个加载额度。这个额度由以下各处共用：我的 AI 使用（其中的图表）、项目和实例的 AI 支出报告页面、报告 API（`GET /api/v1/projects/{key}/ai-usage/report/` 和 `GET /api/v1/ai-usage/report/`，JSON 和 CSV）以及 MCP 报告工具。

| 变量 | 用途 / 默认值 |
|---|---|
| `AI_REPORT_RATE_LIMIT_PER_MINUTE` | 一个人每分钟可加载的图表和报告数。默认 `30`。 |
| `AI_REPORT_RATE_LIMIT_ADMIN_PER_MINUTE` | 管理员的同一额度，他们还要查看实例报告。默认 `120`。 |
| `AI_USAGE_CHART_CACHE_SECONDS` | 我的 AI 使用图表数据针对同一个人和同一组筛选条件在 Valkey 中保留多少秒。新增、编辑或删除的条目会立即显示；期间变更的汇率、价格和套餐会在这段时间内显示出来。默认 `60`；`0` 关闭缓存。 |

超出限制时，页面显示限流页面，API 返回 `429`，代码为 `rate_limit_exceeded`，两者都带 `Retry-After`。无论请求的范围多大，一张图表最多 120 个点（按日、周、月、季度或年，取决于所显示条目的时间跨度）；时间跨度很长的支出报告如果按日或周分组，会改为按周或月分组。

## 代理之后的客户端地址 {#client-addresses-behind-a-proxy}

Specivo 把客户端的 IP 地址用于按地址的限流（登录、单点登录、匿名读取、[搜索](#search-rate-limits)）、每个会话上显示的地址、API 密钥的 IP 允许列表以及安全审计日志。在反向代理之后，连接来自代理。每层代理都会把它收到请求时的来源地址追加到 `X-Forwarded-For` 请求头中，因此客户端的地址就在这个请求头里。Specivo 相信什么，由两项设置决定：

- **`TRUSTED_PROXIES`**：连接到 Specivo 的代理的地址。只有来自这些地址之一的连接才可以指明客户端。来自其他任何地方的连接，无论发送什么请求头，其来源地址本身就是客户端。默认 `[]`：不信任任何地址。
- **`TRUSTED_PROXY_HOPS`**：Specivo 前面串联了几层代理。客户端是 `X-Forwarded-For` 中从右数第这么多个的条目。它左边的内容都是客户端自己写的，会被忽略，因此没有人能靠发送这个请求头来自选地址。默认 `1`。

要列出代理的确切地址，而不是整个私有网段：受信任网段中的任何主机都可以冒称任意客户端。

**这两项设置都与安全相关**。如果 `TRUSTED_PROXY_HOPS` 大于实际的代理层数，或者信任的网段比你的代理范围更宽，客户端就可以把自己的地址写进 `X-Forwarded-For`，而 Specivo 会相信它。这样它就能绕过按地址的限流和 API 密钥的 IP 允许列表，并把任意地址写进审计日志。按地址记录的审计行（例如从第二个地址播放录制文件）按人、按小时设有上限，因此变换地址无法刷爆审计日志，但日志中地址的可靠程度完全取决于这两项设置。

### 内置服务栈 {#the-bundled-stack}

内置 nginx 在启动时读取同样的两项设置（它的入口脚本把它们写入配置，值无效时 nginx 会报错并停止）。然后它从 `X-Forwarded-For` 中取出客户端地址，用于自己的访问日志，以及录制文件和 MCP 的连接数限制（见[会议录制文件](#meeting-recordings)）。它处理 `TRUSTED_PROXY_HOPS` 的方式不是计数：nginx 从右边跳过 `TRUSTED_PROXIES` 中的地址，取第一个它不信任的地址。只要客户端与 Specivo 之间的每层代理都列在 `TRUSTED_PROXIES` 中，这个结果就与应用一致。所以外层代理也要列进去（见 [nginx 前面还有一层代理](#another-proxy-in-front-of-nginx)）。只有连接数限制和 nginx 日志依赖这一点；应用自身的规则见上文。

`docker-compose.yml` 把 nginx 和 api 放在它们专用的网络 `proxy`（`10.213.47.0/29`）中，nginx 使用固定地址 `10.213.47.2`，并设置 `TRUSTED_PROXIES=["10.213.47.2/32"]`。Docker 只从 `10.213.47.4/30` 中分配自动地址（例如 api 的地址），因此不会与 nginx 的地址冲突。该网络上没有别的东西，api 不发布任何端口，nginx 会追加它看到的地址，所以无需改动即可工作。如果这个网段在你的主机上已被占用（`docker compose up` 报“Pool overlaps”而失败），在 `.env` 中换一个。三项要一起改，并让 nginx 的地址位于子网之内、分配范围之外：

```bash
# .env
SPECIVO_PROXY_SUBNET=10.99.0.0/29
SPECIVO_PROXY_IP_RANGE=10.99.0.4/30
SPECIVO_NGINX_IP=10.99.0.2
```

除非你自己设置，否则 `TRUSTED_PROXIES` 跟随 `SPECIVO_NGINX_IP`。这些都要在 `.env` 中设置：compose 文件不读取其他文件。

### nginx 前面还有一层代理 {#another-proxy-in-front-of-nginx}

如果由 HTTPS 终结器或 CDN 转发给内置 nginx，就有两层串联的代理。外层代理写入客户端地址，nginx 再追加外层代理的地址，因此要设置：

```bash
# .env
TRUSTED_PROXY_HOPS=2
# The outer proxy's address as the bundled nginx sees it. On the same host that is the
# gateway of the proxy network, 10.213.47.4 with the default subnet.
TRUSTED_PROXIES=["10.213.47.2/32","10.213.47.4/32"]
```

只有在其他任何东西都无法直接访问已发布端口的情况下，信任网关才是安全的：把端口绑定到回环地址（见下文），或用防火墙挡住它。否则直连的客户端可以自选地址来规避连接数限制。

- **主机上的 nginx**（例如持有证书并转发到 `127.0.0.1:9933` 的那个）：`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 会追加客户端的地址。内置 nginx 随后追加 Docker 连接它时使用的地址，即 `proxy` 网络的网关（默认子网下为 `10.213.47.4`）。如果希望外层代理丢弃客户端发来的请求头，用 `$remote_addr` 代替 `$proxy_add_x_forwarded_for`。
- **Caddy**：`reverse_proxy` 把 `X-Forwarded-For` 设为客户端的地址，并且不透传客户端发来的请求头，除非你配置了 Caddy 自己的 `trusted_proxies`。
- **Traefik**：追加客户端的地址。入口点上的 `forwardedHeaders.insecure` 要保持关闭，这样客户端发来的请求头不会被当作 Traefik 写的而透传下去。
- **Cloudflare**：追加访客的地址。这时 nginx 必须只接受来自 Cloudflare 的连接（用防火墙把已发布端口限制为 Cloudflare 的地址范围），因为绕过 Cloudflare 的请求可以在多出来的那个条目里写入任何内容。

**Docker 的 userland proxy**。当 Docker 通过 userland proxy 转发已发布端口时，连接是从 `proxy` 网络的网关（默认子网下为 `10.213.47.4`）到达 nginx 的，而不是从客户端。这样对 nginx 和应用来说，所有客户端都是同一个地址：按地址的限制和审计日志无法区分客户端。按下文的方法用审计日志检查。在 Linux 上，在 `/etc/docker/daemon.json` 中关闭 userland proxy（`{"userland-proxy": false}`，然后重启 Docker），连接就能保留客户端的地址。如果你的 Docker 主机做不到，就在前面保留一层外层代理，并按上文设置。

在 `TRUSTED_PROXY_HOPS=1` 且有外层代理的情况下，每个客户端都显示为外层代理的地址。外层代理与 Specivo 在同一台主机上时，这个地址是 `proxy` 网络的网关，默认子网下为 `10.213.47.4`。**如果审计日志、会话列表或“上次登录”的地址都只显示这一个地址，你需要设置 `TRUSTED_PROXY_HOPS=2`**。这种状态是安全的，但所有人共用一个限流桶，API 密钥的 IP 允许列表无法区分客户端，审计日志也看不出请求来自哪里。跳数大于实际代理层数时，客户端可以自选地址。请准确计数。

如果外层代理是唯一的入口，就只在回环地址上发布内置 nginx。否则直接连接已发布端口的客户端可以跳过外层代理，在本该由外层代理写入的条目里填上任意地址：

```bash
# .env
SPECIVO_PORT=127.0.0.1:9933
```

外层代理随后转发到 `127.0.0.1:9933`。也可以用防火墙规则，只允许外层代理访问该端口。

要检查设置是否正确，从另一台设备登录，或者用错误的 API 密钥发一个请求，然后打开 **管理 → 审计日志**：最新一行显示的必须是那台设备的地址，而不是 `10.213.47.4`。

### 不使用内置 nginx {#without-the-bundled-nginx}

如果你自己的代理（nginx、Caddy、Traefik）直接连接 api，把 `TRUSTED_PROXIES` 设为该代理的地址，并保持 `TRUSTED_PROXY_HOPS=1`。对 nginx 来说，常见的 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 就是对的：它会追加客户端的地址。

```bash
TRUSTED_PROXIES=["192.0.2.10/32"]
```

## 日历订阅 {#calendar-feeds}

用户可以通过一个保密的订阅地址，在日历应用中订阅自己在 Specivo 中的日期（见[日历订阅](../getting-started/calendar-feeds.md)）。订阅功能默认开启。

### 关闭或开启订阅 {#turn-feeds-off-or-on}

要为整个实例关闭订阅，依次打开 **管理**、**设置**，在 **日历订阅** 卡片中选择 **关闭**，然后确认。也可以以管理员身份调用 API：

```bash
curl -X PATCH https://specivo.example.com/api/v1/admin/settings/calendar-feeds/ \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

订阅关闭期间，每个订阅地址都返回 404，任何人都不能创建订阅或为订阅更换地址；但仍可以列出和吊销自己的订阅。重新开启（**开启**，或 `{"enabled": true}`）后，原有地址恢复可用。对同一地址发 `GET` 可以查询订阅是否开启。

每次变更都以 `calendar_feeds_switch_changed` 记入[审计日志](audit-log.md)，包含变更前后的状态和活动订阅的数量。关闭订阅也可以用管理员的 API 密钥完成，便于事件响应自动化；开启订阅则需要管理员登录后操作，因为它会让所有现有地址恢复可用。通用的 `PATCH /api/v1/admin/settings/` 不再能修改 `calendar_feeds_enabled`：它返回 422 `setting_managed_elsewhere`，并指出应使用这个端点。

### 吊销某人的订阅 {#revoke-a-persons-feeds}

要在不停用账户的情况下让某人的所有订阅地址失效（手机丢了、订阅地址被贴到了不该贴的地方），依次打开 **管理**、**用户**、此人的页面，在 **日历订阅** 卡片中选择 **吊销全部日历订阅**，然后确认。或者，在已登录的会话中调用：

```bash
curl -X POST https://specivo.example.com/api/v1/admin/users/42/calendar-feeds/revoke/ \
  -H "Authorization: Bearer $ADMIN_SESSION_TOKEN"
```

响应会给出吊销了多少个订阅（`{"revoked": 2}`）。使用 API 密钥会得到 403 `api_key_not_allowed`，也没有对应的 MCP 工具。吊销操作以 `calendar_feeds_revoked` 记入审计日志，只记数量，绝不记地址。其他人的订阅不受影响；此人之后可以创建新的订阅。此人的会话保持不变。

### 让某人在所有设备上退出登录 {#sign-a-person-out-everywhere}

用哪个按钮：只是订阅地址泄露时，用 **吊销全部日历订阅**；怀疑有其他人在使用该账户时，用 **在所有设备上退出登录**。后者一步完成两件事：结束此人在所有设备上的每个会话，并吊销其全部日历订阅。依次打开 **管理**、**用户**、此人的页面，在对应卡片中选择 **在所有设备上退出登录**，然后确认。或者，在已登录的会话中调用：

```bash
curl -X POST https://specivo.example.com/api/v1/admin/users/42/sign-out-everywhere/ \
  -H "Authorization: Bearer $ADMIN_SESSION_TOKEN"
```

响应会给出两个数量（`{"sessions_revoked": 3, "calendar_feeds_revoked": 2}`）。此人待确认的邮箱地址变更和尚未使用的密码重置链接也会失效。API 密钥、密码和账户状态不会改变：需要的话，还要另外重置密码或停用账户。要让自己在所有设备上退出登录，请使用你自己的会话页面。使用 API 密钥会得到 403 `api_key_not_allowed`，也没有对应的 MCP 工具。该操作以 `member_change` 记入审计日志，动作为 `signed_out_everywhere`，并带两个数量。

凡是 Specivo 终止某人其他凭据的场合，它也会自动吊销此人的订阅：管理员重置密码（在管理页面、API 或 `make reset-password` 中），旧版密码过期，此人被强制修改密码，通过“忘记密码”邮件链接重置密码，此人的邮箱地址变更（由本人确认，或由管理员设置），“在所有设备上退出登录”（本人发起，即 `POST /api/v1/auth/logout-all/`，或管理员发起），停用账户，以及身份提供商移除此人（SCIM，或设置为取消预配的后端通道登出）。每种情况都会在各自的审计条目中以 `calendar_feeds_revoked` 记录吊销的订阅数量。重新启用账户不会恢复它的订阅：届时仍然存在的订阅都会被吊销。本人自行修改密码不影响其订阅。

### 代理日志中的订阅地址 {#feed-addresses-in-proxy-logs}

订阅的密钥是其 URL 路径的一部分（`/calendar/feeds/<token>.ics`，位于 `STEALTH_PREFIX` 之后）。内置 nginx 和 Specivo 自己的日志会把它截断为前 8 个字符。你放在 Specivo 前面的代理则会记录完整路径，除非你另行配置。对于 nginx，在访问日志中截断令牌，并把该路径的错误日志级别限制为严重错误：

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

在 Caddy（2.8 或更高版本）中，在站点块里用 `log_skip /calendar/feeds/*` 让这些请求不进入访问日志。

## MCP 会话 {#mcp-sessions}

通过 MCP（Streamable HTTP，位于 `/mcp/`）连接的 AI 智能体持有一个会话，并在每个请求的 `Mcp-Session-Id` 请求头中指明它。Specivo 把每个会话保存在 Valkey 中，因此智能体所在的电脑休眠、网络连接中断或 Specivo 重启之后，会话依然存在：智能体带着会话 id 回来时，会话照常可用。

| 变量 | 用途 |
|---|---|
| `MCP_SESSION_TTL_SECONDS` | 会话可以闲置多久而不过期。每个请求都会重新计时，因此使用中的会话永不过期。默认 `604800`（7 天）。过期之后，智能体的下一个请求会得到 HTTP 404，MCP 客户端随后会自行打开新会话。 |
| `MCP_SESSION_IDLE_TIMEOUT_SECONDS` | 闲置的会话在内存中保留多久。只是释放内存：下一个请求会从 Valkey 重建会话。默认 `3600`（1 小时）。 |

只有缓存服务器把数据保存到磁盘时，会话才能在它重启后保留。内置 Valkey 是这样做的（append-only 文件）；外部 Redis 服务器没有这样做时，Specivo 会在启动时记录一条警告。没有持久化的话，缓存服务器重启时处于连接状态的智能体会开始新会话。

旧版 SSE 传输（`/mcp/sse/`）不保存会话：事件流断开后，智能体重新连接并继续工作，但它在流断开期间发送的请求会失败一次。只要智能体支持，就把它配置为使用 Streamable HTTP（`"type": "http"`，URL 以 `/mcp/` 结尾）。

### Specivo 前面的代理 {#proxies-in-front-of-specivo}

MCP 响应是流式传输的。内置 nginx 已为此配置好。如果 Specivo 前面还有其他代理（Caddy、Traefik、负载均衡器、Cloudflare），要确保它对 `/mcp/`：

- **不缓冲响应**。nginx：`proxy_buffering off;`。Specivo 还会发送 `X-Accel-Buffering: no`，基于 nginx 的代理会遵守它。
- **允许长时间保持的响应**。智能体只要处于连接状态，就一直保持一个流打开，Specivo 每 15 秒在流上发送一次保活消息。读取超时至少一分钟就够；内置 nginx 使用 `proxy_read_timeout 24h;`。
- **用 HTTP/1.1 或更高版本连接 Specivo**，并启用 keep-alive。nginx：`proxy_http_version 1.1;` 和 `proxy_set_header Connection "";`。
- **接受最大 4 MB 的请求体**。对于更大的 MCP 请求，Specivo 不读取就以 HTTP 413 拒绝；在检查 API 密钥之前不读取任何请求体；请求体超过 60 秒仍未传完时返回 408（最大的工具调用是导入 1 MB 的转录文本，绰绰有余）。内置 nginx 在 `/mcp/` 上设置了 `client_max_body_size 4m;`，并且和大多数代理一样，先收完整个请求体再转发请求，因此密钥检查发生在代理收完请求体之后；前面的代理可以更早拒绝更大的请求体，但不应拒绝更小的。
- **允许每个客户端有足够多的打开连接**。内置 nginx 允许每个客户端地址打开 64 个 `/mcp/` 连接，超出后返回 HTTP 429（`limit_conn specivo_mcp 64;`）。一个智能体持有一个事件流，外加每个运行中的工具调用各一个连接，而 Specivo 最多同时运行 64 个工具调用，因此这项限制只是防止单个地址挂起大量未传完的请求体。如果代理不把客户端地址传给 nginx，所有客户端就共用代理的地址和这一个限制：在 nginx 上调高它，或者改在那层代理上按客户端限制。

只有当 API 密钥可用时，智能体的事件流才保持打开：只有当前有效的密钥才能打开流；密钥被吊销或过期（或其所有者被停用）后，已打开的流会在一分钟内关闭。每个工具调用也都会检查密钥。

代理切断流并不会结束会话：智能体重新连接后继续工作。

## 会议录制文件 {#meeting-recordings}

一场会议可以保存一个音频或视频录制文件（MP3、M4A/MP4、Ogg、WAV 或 WebM），大小不超过 `MEETING_MEDIA_MAX_SIZE_MB`（默认 500 MB）。其他附件仍限制为 50 MB。

- **内置 nginx** 只对上传路由 `/api/v1/projects/<key>/meetings/<n>/media/`（如果设置了 `STEALTH_PREFIX`，则在其之后）把 50 MB 的请求体限制提高到固定的上限 2 GB。它把请求体边接收边传给 Specivo，不缓冲到磁盘。Specivo 在读取请求体之前先检查调用者，并自行执行 `MEETING_MEDIA_MAX_SIZE_MB`（最大 `2000`），因此你只需在 `.env` 中修改这个限制。
- **Specivo 前面你自己的代理**（主机上的 nginx、Caddy、Traefik、负载均衡器或 CDN）必须在该路由上接受大小为 `MEETING_MEDIA_MAX_SIZE_MB` 加 1 MB 的请求体。nginx：在针对该路由（或整个 server）的 `location` 中设置 `client_max_body_size 501m;`。Caddy 和 Traefik 默认没有请求体限制。许多 CDN 把上传限制在 100 MB；在它们后面要把 `MEETING_MEDIA_MAX_SIZE_MB` 设得更低。超过代理限制的上传由代理以它自己的 `413` 页面拒绝。
- **播放和下载连接**（`.../media/stream/` 和 `.../media/download/`）按客户端地址限制：同时最多打开 20 个，超出返回 `429`。这里的地址是客户端的地址，由上文的代理设置决定；IPv6 客户端按 /64 网段计数，因此拥有很多地址的一台主机只有一份额度。整个实例最多同时保持 200 个播放或下载连接。客户端 60 秒不读取时，内置 nginx 会放弃它（这是它的默认值，在这些路由上显式设置；每次写入都会重新计时，因此读得慢但一直在读的连接不会被切断）。
- **上传连接**（`.../media/`）在内置 nginx 中同样受限：每个客户端地址同时最多打开 4 个（计数方式与播放相同，IPv6 按 /64），这为同一地址后面的第二个人留了余地；整个实例 200 个；再多一个得到 `429`。只有上传计数；删除录制文件不计数。nginx 在 Specivo 检查发送者身份之前就对连接计数，因此这 200 个只是兜底：真正起作用的实例级上限是下文的 `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL`（默认 20），由 Specivo 在认证之后计数。下文的每用户上传上限同样适用。与播放一样，如果前面是 nginx 不信任的你自己的代理（见[代理之后的客户端地址](#client-addresses-behind-a-proxy)），所有客户端共用一个地址，整个实例同时只能有 4 个上传。如果 Specivo 在请求体到达之前就拒绝了上传，nginx 会停止转发请求体，在响应之后关闭连接，并在最多 10 秒内丢弃客户端仍在发送的内容（`lingering_time`，在该路由上设置）；在此之前，这个连接仍计入限制。
  不使用内置 nginx 时，Specivo 的拒绝响应带有 `Connection: close`，Specivo 在发出响应后就关闭连接，不再读取请求体的其余部分。你自己的代理如果以流式方式把请求体传给 Specivo，也会就此停止；如果先缓冲整个请求体（nginx 的默认行为，`proxy_request_buffering on`），那它早已把请求体收完了。
- **每个用户的播放与下载**：`MEETING_MEDIA_MAX_STREAMS_PER_USER`（默认 10，`0` 关闭）限制一个用户同时打开的播放和下载响应数，无论来自哪些地址，这样一个账户就无法独占实例的 200 个连接。请求从被接受时开始计数，直到最后一个字节发出、请求失败或客户端离开为止；播放器的每个范围请求只在打开期间计数，`HEAD` 请求不计数。再多一个会得到 `429`，代码为 `media_streams_busy`，并带 `Retry-After: 5` 响应头，且不写入审计日志。API 客户端应等待这么长时间后重试。会议页面和发言人页面上的播放器会自行重试：5 秒后重试，最多三次，播放器下方会显示一条简短提示；最后一次重试之后，提示会说明在其他标签页或应用中打开的录制文件太多，并提供 **重试** 按钮从头再来。通过 API 密钥发出的请求计入密钥所代表的人：本人的密钥，或为此人工作的智能体，都共用此人的额度，因此一个人的浏览器标签页、API 密钥和智能体合计最多占用这么多；不为任何人工作的智能体有自己的额度。计数保存在 Valkey 中；Valkey 无法访问时，允许播放并记录一条警告。
  响应不能靠慢慢读取来占住位置。下载在开始 60 秒之后，如果最近 60 秒内的发送速度低于每秒 8 KiB，就会被结束。播放只统计 Specivo 等待播放器读取的时间，因为浏览器会预读一段，然后停止读取，直到把已有内容播完，而暂停的播放器什么都不读：当一次等待持续 2 分钟（播放器停止了读取），或者在累计 60 秒的这类等待中播放器的读取速度低于每秒 8 KiB 时，播放响应会被结束（30 秒或更长的等待算作暂停而不是慢速读取，前提是播放器自上次暂停以来已读取至少 480 KiB）。两者无论多快，都在 6 小时后结束。Specivo 会重置连接，丢弃仍在排队等待发给读取方的内容。内置 nginx 在把已从 Specivo 收到的内容（最多几 MB）转发完之后关闭它这一侧：已停止读取的读取方会被 nginx 的 60 秒发送超时断开，慢速读取的也只能多保持这么久的连接。Specivo 立即释放位置，并以 `INFO` 级别记录两行日志：`Ended a file response`，附带原因（`too_slow`、`stalled` 或 `too_long`），以及 `Reset the connection of an answer cut on purpose`。两者都不需要告警。其他任何未完成的响应也以同样的方式重置，并仍由 uvicorn 以 `ERROR` 级别记录（`ASGI callable returned without completing response.`）。审计日志中不写入任何内容。浏览器播放器的连接被这样结束后，需要更多数据时会用范围请求再次请求，从停下的位置继续，播放不会中断；下载管理器也一样。短的范围请求永远不受影响。读取方暂停 60 秒时，内置 nginx 也会关闭连接。重置连接需要镜像中的 uvicorn 选项 `--http specivo.core.http_protocol:AbortingHttpToolsProtocol`；如果你自己运行 uvicorn 而没有带上它，连接要等读取方取走已排队的内容之后才会关闭。
- **单个文件之外的限制**，每一项都可以用 `0` 关闭，并且都是在保存录制文件之前拒绝，磁盘上不留任何内容：
  - `MEETING_MEDIA_PROJECT_QUOTA_GB`（默认 20）限制一个项目所有会议的录制文件总量，包括上传者无权打开的会议。会超出它的上传得到 `413`，代码为 `media_quota_exceeded`（单个文件超过 `MEETING_MEDIA_MAX_SIZE_MB` 时仍是 `media_too_large`）。替换某场会议的录制文件时，旧文件按已释放计算。调低配额不会删除任何内容，只会拒绝新的上传。
  - `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS`（默认 2）限制一个用户同时进行的录制文件上传数：再多一个得到 `429` `media_uploads_busy`，并带 `Retry-After` 响应头。代表某人操作的智能体计入此人的额度，因此一个人自己的密钥、浏览器和智能体共用这两个上传名额。
    计数保存在 Valkey 中；Valkey 无法访问时，允许上传并记录一条警告。
  - `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL`（默认 20）限制整个实例同时进行的录制文件上传数。上传只有在通过认证、有权在该会议上传、且未超出其用户自身上限之后才占用名额，因此没有有效凭据的请求永远不会占用。再多一个同样得到 `429` `media_uploads_busy`，并带 `Retry-After: 30`；Valkey 无法访问时允许上传，与上文相同。内置 nginx 还把上传限制为每个客户端地址 4 个打开的连接、整个实例 200 个；这 200 个是在登录之前计数的兜底措施，因此本设置要低于 200。Specivo 前面你自己的代理也可以再加一层自己的上限，同样要高于本设置。
  - `MEETING_MEDIA_MIN_FREE_GB`（默认 2）让附件目录所在的卷保留这么多可用空间。Specivo 在上传之前检查一次，按客户端声明的大小计算（未声明时按允许的最大上传 `MEETING_MEDIA_MAX_SIZE_MB` 计算），每写入 1 MB 之后再检查一次，文件全部到达后还要检查一次：会导致可用空间低于该值的上传得到 `507` `insufficient_storage`，已写入的部分文件会被删除。如果附件与 PostgreSQL 共用一个卷，这个值要远大于零，以免磁盘写满导致数据库停止。这里的大小按二进制计算：1 GB 等于 1024³ 字节。
- **上传速度**：上传在每 60 秒内必须保持至少 8 KiB/s 的速度（第一分钟之后开始要求），最多可以暂停 60 秒，并且必须在按 256 KiB/s 传完其大小所需的时间内结束（按声明的大小计算，未声明时按 `MEETING_MEDIA_MAX_SIZE_MB`），但至少给 10 分钟：默认的 500 MB 大约是 33 分钟。更慢的上传得到 `408` `request_timeout`，已写入的部分文件会被删除，上传名额随之释放。worker 崩溃后留下的部分文件，在大约 2 小时 45 分钟没有改动之后，由每小时运行的作业删除。该作业拿文件的修改时间与自己的时钟比较：如果 API 和媒体 worker 运行在不同主机上并共享附件卷，要让它们的时钟保持同步（NTP）。
- **播放和下载** 有各自的路由：`/api/v1/projects/<key>/meetings/<n>/media/stream/` 通过 HTTP 范围请求播放录制文件，因此可以跳到任意位置；`.../media/download/` 用于下载。两者对所有有权打开该会议的人开放，并记入[审计日志](audit-log.md#meeting-recordings)。通用的附件路由（`/api/v1/attachments/<id>/...`）从不提供录制文件。内置 nginx 透传 `Range`，不缓冲也不缓存，并在这两个路由上允许每个客户端地址最多 20 个打开的连接（超出返回 `429`）。代理默认会透传 `Range` 请求头；不要去掉它，也不要缓存这些响应。nginx 按连接它的地址统计连接数：前面有你自己的代理，或者 Docker 的 userland proxy 在发布 nginx 端口时，所有客户端共用一个地址，因此如果有很多人同时播放录制文件，请调高 `nginx/default.conf` 中的 `limit_conn`。
- **保留期**：项目经理可以设置 `meeting_media_retention_days`（项目设置，`PATCH /api/v1/projects/<key>/`）。worker 每天一次删除该项目中举行时间（结束时间，没有则取开始时间）早于这个天数的会议的录制文件。转录文本会保留。`0`（默认）表示保留录制文件。如果录制文件上传到的会议本身已经超过保留期，它会在下一次运行时被删除。
- **客户端**：浏览器会话上传录制文件时要发送 `X-CSRF-Token` 请求头，与 Specivo 自己的页面一样；没有它，上传会立即以 `403` 拒绝，并且绝不会在请求体中查找 `csrf_token` 表单字段。API 密钥两者都不需要。

### 录制文件元数据（ffprobe） {#recording-metadata}

每次上传之后，Specivo 会在后台用 `ffprobe`（FFmpeg 的一部分）读取录制文件的实际时长、容器格式和编解码器。之后会议页面会显示录制文件有多长、当前的浏览器能否播放，以及转录文本是否超出了录制文件的结尾。探测运行之前，元数据处于 **等待中** 状态。

- **内置**：`celery-media` 使用标签以 `-media` 结尾的镜像。镜像中包含 Debian 的 `ffmpeg` 软件包，以提供 `ffprobe`。
- **隔离**：ffprobe 解析的是用户上传的文件，因此它只在 `celery-media` 容器中运行：
    - 没有 `.env`，没有数据库 URL，也没有 `SECRET_KEY`；
    - 它唯一的网络是 `media`，只能访问 Valkey，别的都访问不了（没有数据库，没有互联网）；
    - 在 Valkey 中，它以自己的用户 `specivo-media`（密码为 `MEDIA_VALKEY_PASSWORD`）登录，该用户只能使用 `media` 队列和 `media:*` 键。它不能读取会话、令牌或缓存，不能改变消息的去向，也不能给其他 worker 排入任务：它把每个结果留在 `media:result:<task>` 下，主 worker 最多读取其中的 64 KiB，并在存储任何内容之前先做检查。结果在一小时后过期。剩余的风险是：被攻陷的媒体 worker 仍然可以通过自己的键占满 Valkey 的内存，直到这些键过期；Valkey 内存警告（`/health/` 中的 `redis_memory`、`VALKEY_MEMORY_WARN_MB`）会反映出这种情况；
    - 它只能看到录制文件（`attachments/meeting-media`），而且是只读的，看不到数据目录中的其他任何文件；
    - 只读的根文件系统，没有 Linux capabilities，uid 10001，并有 CPU、内存和进程数限制（`MEDIA_WORKER_CPUS`、`MEDIA_WORKER_MEMORY`）；
    - worker 进程不可转储（not dumpable），因此 ffprobe 虽然以同一用户运行，也无法通过 `/proc` 读取它的环境变量（Valkey 密码）或内存。在无法这样设置的环境中，worker 不会启动，也不会运行任何工具；
    - worker 进程本身一次只执行一个任务（`--pool=solo`），它是容器的 PID 1：被劫持的 ffprobe 既杀不掉它，也停不了它；ffprobe 留下的任何东西，即使在其进程组之外，也会在运行结束后被杀掉。

    每次 ffprobe 运行还有自己的限制，在启动前用 `prlimit` 设置：`FFPROBE_TIMEOUT_SECONDS` 的挂钟时间（超时后杀掉其进程组）、CPU 秒数、`MEDIA_TOOL_MEMORY_MB` 的内存、1 MiB 的输出、64 个打开的文件，并且不产生 core dump。它只读取允许的媒体类型对应的解复用器（不支持会打开其他文件的播放列表和 concat 列表），并使用干净的环境。只有固定的失败代码会离开 worker，ffprobe 自己的消息从不外传；它返回的元数据不含任何自由文本：流类型、容器、编解码器和 profile 名称都来自固定列表，版本号要匹配一个简短的模式，其余都是有界的数字。主 worker 拒绝其他任何结果。

    **沙箱**：ffprobe 运行在由内核强制执行的沙箱中，解码器的漏洞无法把它关掉：

    - worker 打开录制文件，把已打开的文件交给 ffprobe；ffprobe 不接收文件名；
    - **Landlock** 只允许 ffprobe 按路径打开它的系统库（`/usr` 等）和它自己的可执行文件：打不开其他录制文件，打不开 `/proc`，也打不开 `/tmp`。它不能以写方式打开任何文件，也不能创建、重命名或删除任何文件；它唯一能写的输出是 worker 交给它的标准输出和标准错误；
    - **seccomp** 拒绝以下操作：套接字，`ptrace`，读写其他进程的内存，`io_uring`，以写方式打开任何文件，修改文件的大小、权限、所有者、时间或扩展属性，向 ffprobe 自身以外的任何进程发信号，监视目录（`inotify`、`fanotify`），以及 ffprobe 永远用不到的内核接口（匿名内存文件、密钥环、BPF、`userfaultfd`、性能计数器、命名空间和挂载）。

    这需要启用了 Landlock 的 Linux 5.13 或更高版本（2022 年以来的大多数发行版都满足；用 `cat /sys/kernel/security/lsm` 查看是否包含 `landlock`），容器运行时的 seccomp 配置要允许 Landlock 调用（当前的 Docker 版本都允许；不允许的话，worker 的启动日志行会指出），以及能读取已打开文件的 ffprobe 6.0 或更高版本（`-media` 镜像带有 FFmpeg 7.1、`prlimit` 和 libseccomp）。`docker compose logs celery-media` 中的启动日志行还会给出内核的 Landlock 版本：从版本 3（Linux 6.2）起 Landlock 自己就能拒绝截断，从版本 4（6.7）起拒绝 TCP，从版本 6（6.12）起拒绝向沙箱外发信号；在更旧的内核上，这三项都由 seccomp 负责。缺少任何一部分时，什么都不会运行：worker 在启动时记录“ffprobe cannot be sandboxed here (…)”，元数据显示为 **不可用**，并带 `sandbox_unavailable`；和其他可能自行消失的故障一样，它会被重试（见下文的 **重试**）。`MEDIA_ALLOW_UNSANDBOXED=true` 允许 ffprobe 在无法应用沙箱的主机上不带沙箱运行；它是为开发机器（macOS）准备的，绝不能用于服务器，Linux 上的 `celery-media` worker 会忽略它。

    **剩余的风险**：ffprobe 通过已打开的文件只能看到它正在探测的那个录制文件，但 `celery-media` worker 进程本身仍然以只读方式挂载着所有录制文件。沙箱内的解码器漏洞够不到它们。被探测文件自身的元数据所能带出的信息与以前一样：那些数字（时长、码率、大小、时间），每次探测大约一千比特，对该文件所属会议的读者可见，而他们本来就能下载这个录制文件。
- **`MEDIA_VALKEY_PASSWORD`**：由 `make configure` 生成。内置 Valkey 每次启动时都用它创建 `specivo-media` 用户；在 `.env` 中设置之前，Compose 会报“MEDIA_VALKEY_PASSWORD is not set”并停止。
- **自己的 Valkey**：如果 `REDIS_URL` 指向服务栈之外的服务器，要在那台服务器上按 `docker-compose.yml` 中的规则（`user specivo-media` 那一行）创建该用户，设置 `MEDIA_REDIS_URL=redis://specivo-media:<password>@<host>:6379/0`，并在 `docker-compose.override.yml` 中把 `celery-media` 接入一个能访问该服务器的网络。
- **不使用 Docker**：从发行版安装 FFmpeg（`apt install ffmpeg`、`dnf install ffmpeg`、`brew install ffmpeg`），或者设置 `FFPROBE_PATH`。最好的做法是为媒体队列单独运行一个 worker：以无特权的用户运行，访问不了你的数据库和互联网，环境中只有 `REDIS_URL`（对应一个类似 `specivo-media` 的 Valkey 用户）、`SPECIVO_MEDIA_WORKER=1` 和上述变量，对录制文件目录（`MEDIA_INPUT_DIR`，默认 `data/attachments/meeting-media`）有读取权限，并用 `celery -A specivo.tasks worker --queues=media --pool=solo --without-gossip --without-mingle --without-heartbeat` 启动。小规模部署也可以改在主 worker 中运行探测：设置 `MEDIA_QUEUE=celery` 和 `MEDIA_ALLOW_UNISOLATED=true`，并用 `-media` 镜像运行 `celery-worker`（使用 Docker 时，只有该镜像包含 ffprobe）。这样不需要 ACL 用户，但 ffprobe 会运行在你的数据库凭据和密钥旁边；没有 `MEDIA_ALLOW_UNISOLATED` 时，该 worker 会拒绝执行，元数据显示为 **不可用**。
- **没有 ffprobe**（未安装，或 `FFPROBE_PATH` 指向不存在的位置）：录制文件照常上传和播放；其元数据为 **不可用**，不会删除任何内容。
- **检查**：管理控制台有一张 **媒体元数据** 卡片，显示媒体 worker 上报的 ffprobe 版本（它在启动时和每小时各上报一次；上报信息三小时后过期）；如果它没有找到 ffprobe，或者没有任何 worker 上报，则显示一条提示。`docker compose logs celery-media` 会显示同样的一行（“Media tools: ffprobe ...”）。只有在媒体 worker 已上报的情况下，探测任务才会入队，这样它们就不会堆积在没有人读取的队列中：在此之前，录制文件保持等待中状态。
- **重试**：每小时运行的作业会把丢失的探测（消息代理或 worker 曾经宕机）以及因可能自行消失的原因而失败的探测（文件缺失、超时、没有 ffprobe）重新入队，间隔六小时，最多尝试五次；之后录制文件显示为 `failed`，并带 `gave_up`。升级之前保存的录制文件也由同一作业探测。
- **重新探测**：原因修复之后（安装了 ffprobe、修好了挂载、启动了媒体 worker），那些已经放弃重试或发现 ffprobe 不可用的录制文件不会自动再次探测。这时管理控制台的 **媒体元数据** 卡片会显示它们的数量和一个 **重新探测** 按钮；在主机上则运行 `make reprobe-media`（在运行中的 `api` 容器内：`docker compose exec api python -m specivo.cli.reprobe_media`；加 `--count` 只统计数量）。两种方式都会处理每一个 `failed: gave_up` 和每一个 `unavailable` 的录制文件，但不处理其他失败（也不处理曾让 ffprobe 崩溃的文件），重置其尝试次数并把探测入队：立即入队 100 个，之后每小时的作业每小时最多入队 100 个，并带有各自的重试，因此积压较多时需要几个小时。已经处于等待中的录制文件不会被改动。对于单场会议，管理员可以在会议详情（**元数据**）中看到录制文件的元数据状态；只要状态是失败或不可用，无论什么原因（包括 `unreadable` 和 `ffprobe_crashed`），都会出现 **重新探测**。如果 ffprobe 再次认定文件无法读取，该上传会被删除，与上传时的处理相同。探测时让 ffprobe 崩溃过的录制文件在探测成功之前只能下载；探测成功后，它恢复内嵌播放，审计日志记录 `meeting_media_download_only_lifted`。管理 API 提供同样的操作（`POST /api/v1/admin/meeting-media/reprobe/`、`POST /api/v1/admin/meeting-media/{meeting_id}/reprobe/`）。每个请求都以 `meeting_media_reprobe_requested` 记入审计。

### 无法读取的上传会被删除 {#rejected-recordings}

如果 ffprobe 读取上传的文件后认定它不是带声音的录制文件，Specivo 会立即删除该文件。会议会显示 `media_rejected` 及原因，转录文本保留：

- `unreadable`：ffprobe 报告数据无效：文件损坏、被截断，或者根本不是媒体文件（比如一个命名为 `.mp3` 并通过了类型检查的文本文件）；
- `no_media_streams`：容器中既没有音频也没有视频；
- `no_audio_stream`：没有声音的视频。保存会议是为了留下说过的话，转录也需要音频，因此不保留无声视频。

删除操作以 `meeting_media_rejected` 记入审计，包含会议、文件的 id、原因，以及 Specivo 自己对文件开头字节的检查结果（`main_side`：这些字节看起来也不像可接受的媒体类型时为 `agree`，否则为 `disagree`）。这项检查只做记录，不会推翻判定结果。文件名从不记入日志。重新上传文件（必要时先转码）即可替换它。

除此之外，没有任何情况会删除上传：没有 ffprobe 或媒体 worker、超时、ffprobe 因触及限制被杀或崩溃、打不开文件（权限问题），或者以其他任何方式失败但并未认定数据无效时，文件都会保留并可以播放。可能自行消失的故障会重试；崩溃不会重试，这样专门构造出来让解析器崩溃的文件就不会被一遍遍解析。让 ffprobe 崩溃的文件会保留，但对任何人（包括管理员）都不播放：只能下载（以 `application/octet-stream` 的形式），会议页面会说明原因。相同的字节内容（按 SHA-256 比较）再次上传到任何项目的任何会议时，从上传那一刻起就是仅可下载的，不等它自己的探测运行。上传者看到的是通常的提示，看不到另一个文件的任何细节（它的项目、会议或上传者）；不过，在自身探测运行之前就处于仅可下载状态的录制文件，确实会表明相同的字节内容曾在实例的某处让 ffprobe 崩溃过。审计日志记录 `meeting_media_download_only_inherited`。这项检查要求原文件仍然存在：原文件一旦被删除或替换，相同的字节内容在自身探测等待期间又可以播放了。和任何仅可下载的录制文件一样，这个副本只有在对它的探测成功之后才恢复内嵌播放。

**接受的风险**：判定来自媒体 worker，而它解析的是不受信任的文件。通过解码器漏洞被劫持的媒体 worker 可以把交给它的录制文件（新上传的文件和失败探测的重试）判为无法读取，使其被删除。**数量异常** 会让这种情况暴露出来：整个实例一小时内超过 10 次拒绝会记录一条警告，管理控制台的 **媒体元数据** 卡片会显示“被拒绝的录制文件数量异常”。请保留数据目录的备份。

### 按原样播放上传的文件 {#playing-uploads}

Specivo 按上传时的原样播放录制文件。下载时使用上传时嗅探出的内容类型（只有允许的媒体类型才会播放；其他一律作为下载处理），并带有 `nosniff`、沙箱化的 Content-Security-Policy 和 `Cross-Origin-Resource-Policy: same-origin`。这意味着：

- 精心构造的文件可以针对浏览器媒体解码器的漏洞，攻击任何播放它的人的电脑。
- 录制文件可能带有个人元数据，例如位置、设备或所有者的姓名，每个读者都能把它下载下来。
- Specivo 的文件响应头能阻止文件在本站点上作为网页运行，但保护不了解码器。

如果某个项目的读者你无法一一担保，就只让你信任的人向它上传录制文件，或者在上传之前先对录制文件转码。管理、设置中的 **会议录制文件** 也有同样的说明。

## 实时更新（WebSocket） {#live-updates-websockets}

已登录的页面会与 Specivo 保持一个打开的 WebSocket，这样通知铃铛、看板和工作项页面在你浏览时就能自动更新。socket 位于 `/ws/`，如果设置了 `STEALTH_PREFIX` 则在其之后（`https://specivo.example.com/x7k2-tracker/ws/`）。连接之前，页面先用一个普通请求向 `/api/v1/realtime/ticket/` 申请一张短期票据，因此除了正常登录之外不涉及其他任何东西。匿名访客不会打开 socket。

内置 nginx 已为此配置好。不需要额外的容器或服务。

### 自己的反向代理 {#your-own-reverse-proxy}

如果 Specivo 前面有 Caddy、Traefik、负载均衡器、CDN 或你自己的 nginx（在内置 nginx 之前，或取代它），要确保它对 `/ws/`：

- **允许连接升级为 WebSocket**。nginx 需要 `proxy_http_version 1.1;`，并透传 `Upgrade` 和 `Connection` 请求头（见下面的示例）。Caddy 的 `reverse_proxy` 和 Traefik 无需额外设置就会透传升级请求。在负载均衡器或 CDN 上，检查 WebSocket 是否已开启。
- **让空闲连接保持打开的时间远超 25 秒**。Specivo 每 25 秒在每个 socket 上发送一条消息，而浏览器会断开静默了 60 秒的连接。空闲超时或读取超时设为 60 秒或更长即可；内置 nginx 使用 120 秒。大多数代理的默认值都是 60 秒或更长。
- **按浏览器发送的原样透传 `Host` 请求头，或者保证 `APP_URL` 正确**。只有打开 socket 的页面来自本实例时，Specivo 才接受它：浏览器的 `Origin` 必须是 [`APP_URL`](#public-address-app_url) 中的地址，或者与 Specivo 收到的 `Host` 请求头的主机和端口相同。如果代理改写了 `Host`（例如改成 `localhost:9933`），而 `APP_URL` 又保持默认值，每个 socket 都会以 `403` 失败。把 `APP_URL` 设为大家实际使用的地址是最简单的解决办法。
- **指明客户端**。每个地址的未认证 socket 数量限制使用客户端地址，因此要像其他限流一样设置 [`TRUSTED_PROXIES` 和 `TRUSTED_PROXY_HOPS`](#client-addresses-behind-a-proxy)。否则代理后面的所有人共用一个限制。
- **不缓冲**。nginx：`proxy_buffering off;`。

对于 nginx，在内置服务栈前面使用类似下面的配置块（如果使用了前缀，把它加到路径上）：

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

要从命令行检查代理，以你自己的地址作为 origin 发起一次升级请求。`101 Switching Protocols` 表示 socket 可以通过。`403` 表示被 Specivo 拒绝：origin 检查没通过（见上文的 `APP_URL`），或者路径在 `STEALTH_PREFIX` 之外。`400`、`404`、`502` 或一个普通页面，表示代理没有透传升级请求：

```bash
curl -si --http1.1 -o /dev/null -w '%{http_code}\n' --max-time 3 \
  -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
  -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -H 'Origin: https://specivo.example.com' \
  https://specivo.example.com/ws/
```

在浏览器中，开发者工具的 **Network → WS** 下可以看到这个 socket。

### WebSocket 被拦截时 {#when-websockets-are-blocked}

没有 WebSocket，Specivo 仍然完全可用。连续五次尝试失败后，页面会暂停尝试一段时间：这期间通知铃铛每分钟检查一次新通知，看板和工作项页面则像实时更新出现之前那样工作（刷新页面才能看到其他人的修改）。socket 断开期间，带有实时内容的页面会显示“实时更新已暂停。正在重新连接……”。页面每分钟重试一次 socket，一旦连上就切换回来。

要彻底关闭实时更新（例如在排查代理问题期间）：

```bash
# .env
REALTIME_ENABLED=false
```

这时页面不申请票据，也不打开 socket，铃铛每分钟检查一次。

### 多个 API 进程 {#several-api-processes}

实时事件通过 Valkey 传到每个 API 进程，因此用 `--workers` 运行 uvicorn，或者在负载均衡器后面运行多个 `api` 容器，都不需要额外配置，也不需要粘性会话：票据保存在 Valkey 中，所以票据请求和 socket 可以落到不同的进程上。

如果你不使用镜像而是自己启动 uvicorn，请像镜像那样传入 `--ws-max-size 65536`，这样超过 64 KB 的帧在读入内存之前就会被拒绝。

### 限制 {#limits}

全部是可选项；默认值适合大多数部署。

| 变量 | 用途 / 默认值 |
|---|---|
| `REALTIME_ENABLED` | 通过 WebSocket 实时更新。默认 `true`。设为 `false` 时，票据端点返回 `404`，不接受任何 socket，页面改用轮询。 |
| `REALTIME_MAX_CONNECTIONS` | 一个 API 进程接受的 socket 数。默认 `1000`。超出的会被关闭，浏览器稍后重试。 |
| `REALTIME_MAX_CONNECTIONS_PER_USER` | 每个人的 socket 数（每个打开的标签页一个）。默认 `10`；再打开一个会关闭此人最早的那个，对应的标签页退回轮询。 |
| `REALTIME_MAX_UNAUTHENTICATED_PER_IP` | 一个客户端地址在凭票据登录之前可以持有的 socket 数。默认 `20`。 |
| `REALTIME_MAX_SUBSCRIPTIONS` | 一个 socket 可以同时关注的项目和工作项数量。默认 `50`。 |
| `REALTIME_MAX_MESSAGE_BYTES` | 浏览器可以发送的最大消息大小。默认 `4096`。 |
| `REALTIME_INBOUND_MESSAGES` / `REALTIME_INBOUND_WINDOW_SECONDS` | 浏览器在每个时间窗口内可以发送的消息数。默认每 `10` 秒 `20` 条。 |
| `REALTIME_SEND_QUEUE_SIZE` | 为一个慢速浏览器排队等待的消息数，超出后关闭其 socket（它会重新连接并补上进度）。默认 `100`。 |
| `REALTIME_TICKET_RATE_LIMIT_PER_MINUTE` | 每人每分钟的票据数。默认 `30`。 |
| `REALTIME_HEARTBEAT_SECONDS` | 保持 socket 存活的消息之间间隔多少秒。默认 `25`。要让它远小于代理的空闲超时，并且小于 60。 |
| `REALTIME_GRANT_TTL_SECONDS` | socket 最多每隔多久重新检查一次其所属的人是否仍可查看它关注的内容。默认 `300`。成员和角色的变更无论如何都会立即生效。 |
| `REALTIME_GRANT_REFRESH_CONCURRENCY` | 一个进程同时运行的这类重新检查的数量。默认 `8`。 |

## 代码仓库集成与 webhook {#repository-integrations-and-webhooks}

[代码仓库集成](../integrations/repositories.md)在 `APP_URL` 后接 `/hooks/...` 的地址上（如果设置了 `STEALTH_PREFIX`，则在其之后）接收来自 GitHub、GitLab、Gitea 和 Forgejo 的 webhook，因此 `APP_URL` 必须是代码托管平台能访问到的地址。它们和[外发 webhook](../integrations/webhooks.md) 的工作都在后台容器中完成（`celery-worker`，并由 `celery-beat` 补上遗漏的部分）：这些容器停止期间，收到的投递以 *已接受* 状态等待，外发的投递以 *等待中* 状态等待，容器恢复运行后都会被接着处理。

| 变量 | 用途 / 默认值 |
|---|---|
| `GIT_HOOK_MAX_BODY_BYTES` | 代码仓库集成接受的最大 webhook 请求体；更大的返回 413。默认 `5242880`（5 MB），至少 `1024`。 |
| `GIT_HOOK_RATE_LIMIT_PER_MINUTE` | 一个代码仓库集成每分钟可接收的 webhook 请求数，超出后 Specivo 返回 429。默认 `120`。 |
| `GIT_HOOK_UNKNOWN_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可向不匹配任何集成的 hook URL 发送、或带有错误签名的请求数。默认 `30`。 |
| `HERMES_EVENT_MAX_BODY_BYTES` | [Hermes 接收端](../ai-agents/hermes-events.md)接受的最大事件请求体；更大的返回 413。默认 `1048576`（1 MB），至少 `1024`。 |
| `HERMES_EVENT_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可发送的 Hermes 事件数，超出后 Specivo 返回 429。默认 `600`。 |
| `SPEECH_WEBHOOK_MAX_BODY_BYTES` | [语音服务](../integrations/speech-service.md)接收端接受的最大事件请求体；更大的返回 413。默认 `262144`（256 KB），至少 `1024`。 |
| `SPEECH_WEBHOOK_RATE_LIMIT_PER_MINUTE` | 一个客户端地址每分钟可发送的语音服务事件数，超出后 Specivo 返回 429。默认 `600`。 |
| `SPEECH_REQUEST_TIMEOUT_SECONDS` | Specivo 等待语音服务响应的秒数。默认 `30`。 |
| `SPEECH_TRANSFER_TIMEOUT_SECONDS` | 向语音服务上传或从它下载时，等待数据的最长秒数。默认 `600`。 |
| `SPEECH_ALLOW_LOOPBACK` | 允许语音服务位于回环地址（`127.0.0.1`、`::1`）。默认 `false`：在容器内部，回环地址就是 Specivo 自己。用于开发期间在容器之外运行的实例。 |
| `AI_USAGE_INGEST_RATE_LIMIT_PER_MINUTE` | 一个账户每分钟可向 [AI 使用数据接收 API](../ai-agents/reporting-ai-usage.md) 发送的批次数，超出后 Specivo 返回 429。默认 `60`。 |
| `WEBHOOK_TIMEOUT` | 外发 webhook 的请求中每一步（连接、发送、读取响应）可用的秒数。默认 `30`；一次完整的尝试总会在 60 秒后被中断。 |

外发 webhook 的投递日志把成功和失败的投递保留 30 天。每小时运行的清理任务每次删除 1,000 条更早的记录，直到删完或运行满一分钟为止，这个速度足以应对每小时数十万次投递；更大的积压会在之后几次运行中逐步消化。等待中的投递永远不会被删除。

## 单点登录：找回登录入口 {#single-sign-on-getting-back-in}

身份提供商在 **管理 → 单点登录** 中配置，登录页面的设置在 **管理 → 设置 → 认证** 中。这些设置可以隐藏密码表单，让登录页面直接跳转到某个提供商，以及把密码登录限制为仅管理员可用。但其中任何一项都不会把管理员锁在外面：

- 密码表单被隐藏时，登录页面仍会显示一个小小的 **使用本地账户登录** 链接。它打开 `/login/?local=1`，这个地址始终显示表单，绝不重定向。
- 身份提供商宕机时，登录页面上的错误信息会链接到同一个表单。
- 如果 SSO 设置本身有问题（提供商损坏、所有管理员都被拒绝），打开下面的环境变量开关。它会覆盖上述全部三项设置，直到你把它关掉：

  ```bash
  # .env
  SSO_FORCE_LOCAL_LOGIN=true
  ```

  ```bash
  docker compose up -d   # recreates the containers with the new value
  ```

  开关打开期间，Specivo 会在启动时记录一条警告。修好设置后，删除这一行并再次重建容器。
- 如果没有任何管理员知道密码，在主机上用 `make reset-password login=... password=...` 设置一个，或者用 `make create-admin login=... email=... password=...` 创建一个新管理员。

| 变量 | 用途 / 默认值 |
|---|---|
| `SSO_FORCE_LOCAL_LOGIN` | 应急开关：始终显示密码表单，登录页面绝不重定向到提供商，并允许每个用户用密码登录。默认 `false`。 |
| `SSO_IDP_RECHECK_MINUTES` | 续期 SSO 会话时，最多每隔多久向身份提供商询问一次此人是否仍可登录（按会话计）。默认：访问令牌的有效期 `ACCESS_TOKEN_EXPIRE_MINUTES`（15）。`0` 表示每次续期都询问。见[会话检查](single-sign-on/index.md#the-session-check)。 |

其他 SSO 变量列在[单点登录](single-sign-on/index.md#settings-in-the-environment)中。

## 导入的密码 {#imported-passwords}

只有在你从其他系统导入账户并让它们保留原密码时，这些设置才有用。导入包可以携带旧的密码哈希（见[从其他项目管理系统导入](importing.md)）。另请参阅[编写密码哈希插件](password-hasher-plugins.md)。

| 变量 | 用途 / 默认值 |
|---|---|
| `LEGACY_PASSWORD_ALGORITHMS` | 允许用于登录的导入密码格式，例如 `["redmine_sha1"]`。默认 `[]`：都不允许。 |
| `LEGACY_PASSWORD_HASHES_EXPIRE_AT` | 过了这个时刻，导入的密码全部失效，相关用户需通过密码找回来登录，例如 `2027-03-31T00:00:00Z`。默认不设置。 |
| `PASSWORD_HASHERS` | 额外的哈希器类，以点分路径给出，例如 `["acme_hashers.AcmeTrackerMd5"]`。 |
| `INSTALLED_PLUGINS` | 插件，以点分路径给出；插件可以提供密码哈希器。 |

## 汇率数据源 {#exchange-rate-feed}

| 变量 | 含义 |
|---|---|
| `EXCHANGE_RATE_FEED_ALLOW_PRIVATE_NETWORKS` | 允许可选的每日汇率抓取访问回环地址和私有地址，用于内网中自托管的 Frankfurter。默认 `false`：只允许公网地址。链路本地地址和云元数据地址无论如何都会被拒绝。见[汇率](exchange-rates.md#fetch-the-ecb-rates-automatically-optional)。 |
| `EXCHANGE_RATE_FEED_ALLOW_UNRESOLVED_VIA_PROXY` | 在代理之后，允许抓取使用在本服务器上无法解析的数据源主机（域名只能通过代理解析）。这时无法在本机检查它的地址，因此 **你的代理必须对私有网段和链路本地网段执行出站规则**。默认 `false`：拒绝这样的主机。 |

抓取功能本身由管理员在 **管理 → 汇率** 中开启；它遵循 `HTTPS_PROXY` 和 `NO_PROXY`。

## 语义搜索模型 {#semantic-search-model}

混合搜索和语义搜索按语义匹配，这需要嵌入模型。Specivo 在你自己的 CPU 上运行一个模型：`multilingual-e5-small`（约 487 MB，384 维向量，支持约 100 种语言）。它不包含在 Docker 镜像中，也不会自动下载。你需要在服务栈运行时下载一次：

```bash
docker compose exec api python -m specivo.cli.download_model   # or: make download-model
```

它会保存到 `SPECIVO_DATA_DIR/models`，并用已发布的校验和核对每个文件。见[语义搜索与向量嵌入](semantic-search.md#turn-it-on)。

没有用来开启它的设置：模型文件在 `SPECIVO_DATA_DIR/models` 中，它就是开启的。没有这些文件时，关键词搜索和其他一切功能正常工作，混合搜索的行为与关键词搜索相同。只支持这个内置的本地模型：没有托管的嵌入服务提供商，没有自带密钥（BYOK）选项，也无法切换到其他模型（见[更换模型](semantic-search.md#changing-the-model)）。

向量嵌入以半精度向量存储，每个模型有自己的分区和自己的向量索引；维度不超过 4,000 的模型会建立索引，删除模型时会在后台删除它的向量，不会锁住搜索。被替换（已停用）的模型在宽限期过后自动删除；见[更换模型](semantic-search.md#changing-the-model)。另见[向量索引](semantic-search.md#vector-index)。

| 变量 | 用途 / 默认值 |
|---|---|
| `EMBEDDING_ONNX_THREADS` | 模型可以使用的 CPU 线程数。默认 `2`；`0` 表示使用所有核心。 |
| `EMBEDDING_WORKER_CONCURRENCY` | `celery-embeddings` 容器中的进程数。默认 `1`；每个进程各加载一份模型。 |
| `EMBEDDING_RETIRED_DROP_AFTER_DAYS` | 被替换（已停用）的嵌入模型及其向量保留多少天以便切换回去，之后由夜间任务删除。默认 `7`；`0` 表示一直保留，直到你自己删除。 |
| `EMBEDDING_QUEUE` | 嵌入作业使用的 Celery 队列。默认 `embeddings`，由 `celery-embeddings` 读取；设为 `celery` 则改在 `celery-worker` 中运行。 |
| `SEARCH_QUERY_EMBEDDER` | 搜索查询在哪里嵌入：`worker`（默认），由读取 `EMBEDDING_QUEUE` 的 worker 完成，这样 `api` 永远不加载模型；`local`，在每个 `api` 进程中完成，用于没有 Celery worker 的部署。见[搜索查询在哪里嵌入](#query-embedding)。 |
| `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` | 搜索等待 worker 返回查询向量的秒数，超时后退回关键词匹配。默认 `3`（最大 `10`）。 |
| `SEARCH_INDEX_COMMENTS` | 为评论建立搜索索引。默认 `true`。 |
| `SEARCH_MIN_COMMENT_LENGTH` | 短于这么多字符的评论不建立索引。默认 `20`。 |
| `SEARCH_EXCLUDE_BOT_COMMENTS` | 跳过通过 API 密钥或由服务账户发表的评论。默认 `true`。 |
| `SEARCH_HNSW_EF_SEARCH` | 每次向量索引扫描时 pgvector 候选列表的大小（`hnsw.ef_search`，10 到 1000）。值越大，越能可靠地找到真正最近的匹配，速度略慢一些。默认 `100`。 |
| `SEARCH_SEMANTIC_OVERFETCH` | 每需要一条结果，就从向量索引中读取多少个最近的分块，之后再剔除读者无权查看的结果（1 到 50）。默认 `4`。见[向量索引](semantic-search.md#vector-index)。 |
| `VECTOR_INDEX_BUILD_MEMORY` | 构建模型的向量索引时使用的内存（`maintenance_work_mem`），从 `64MB` 到 `2047GB`，写法如 `512MB` 或 `1GB`。默认 `256MB`。使用并行 worker 时，它必须放得进数据库容器的 `/dev/shm`（`DB_SHM_SIZE`），否则构建失败。见[构建索引](semantic-search.md#building-the-index)。 |
| `VECTOR_INDEX_BUILD_PARALLEL_WORKERS` | 构建向量索引时可以使用的额外进程数（`max_parallel_maintenance_workers`，0 到 64）。默认 `0`。使用并行 worker 要求数据库容器中的 `/dev/shm` 大于构建内存：先调高 `DB_SHM_SIZE`。 |
| `DB_SHM_SIZE` | 内置 `db` 容器的共享内存（`shm_size`），供并行索引构建和并行查询使用。默认 `1g`。 |
| `SEARCH_SEMANTIC_MIN_SIMILARITY` | 分块要算作语义匹配所需的最小余弦相似度（-1 到 1）；在混合搜索中，它作用于仅凭语义找到的匹配。默认不设置，此时使用模型自身的最小值（`multilingual-e5-small` 为 `0.82`）；`-1` 表示关闭。见[最小相似度](semantic-search.md#minimum-similarity)。 |

### 搜索查询在哪里嵌入 {#query-embedding}

混合搜索或语义搜索用同一个模型把查询转换成向量。`api` 不为此加载模型，也不需要模型文件：`celery-embeddings` worker 本来就为建立索引而持有模型，它同时负责嵌入查询，并通过 Valkey 把向量传回来。网络上没有新增任何监听，`api` 容器也保持在不带模型时的大小（约 300 MB）。最近 `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` 秒内出现过的查询直接从缓存返回，不会到达 worker。查询只有前 1,000 个字符会被嵌入。

worker 在自己的数据库中查找模型，并使用待比较向量所属的模型和前缀来嵌入查询（对 `multilingual-e5-small` 来说是 `query: `）；只有向量来自该模型时，`api` 才会使用它。如果 worker 没有在 `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` 内响应（它已停止、正忙、启动后仍在加载模型，或者那里缺少模型文件），这次搜索会退回关键词匹配，`api` 日志会记录一次：`No embeddings worker answers search query embeddings ...`、`The embeddings worker did not answer a search query embedding within ...` 或 `The embeddings worker gave no vector for a search query (...)`。搜索在等待 worker 期间，会在条件允许时把数据库连接还给连接池：前提是这是一个读取请求（页面或 API 的 `GET`、只读的 MCP 工具），且其事务没有任何内容要写入。匿名访客的搜索运行在保存点内，要保留连接，因此最多等待一秒（超时时间更短时则以超时时间为准）；其他任何无法归还连接的请求也一样。

**搜索文本会经过 Valkey**。每个请求和响应都用由 `SECRET_KEY` 派生的密钥加密并认证，因此查询文本不会以明文形式存放在 Valkey 或其 append-only 文件中，没有 `SECRET_KEY` 的 Valkey 客户端既读不到查询，也无法伪造响应。所以 `api` 和 `celery-embeddings` 必须使用相同的 `SECRET_KEY`（内置的 compose 文件给两者的都是 `.env` 中的那个）。要像内置服务栈那样，让 Valkey 只能从 compose 网络访问：它不发布任何 Valkey 端口。使用外部服务器（`REDIS_URL`）时，请使用 `rediss://`（TLS），并使用没有其他应用、也没有其他 Specivo 实例使用的数据库编号。`api` 和各个 worker 会拿请求的截止时间与自己的时钟比较，因此部署在多台主机上时，要让时钟保持同步。

只读取嵌入队列的 worker（`celery-embeddings`）在启动时加载模型，加载完成后开始响应。设置 `EMBEDDING_QUEUE=celery` 时，通用的 `celery-worker` 既读取嵌入作业，也响应查询；这时它的每个进程会在第一次查询或嵌入作业时加载模型，因此要为每个 `celery-worker` 进程预留一份模型的内存。只有 `prefork`（默认）和 `solo` 这两种 Celery 进程池会响应查询；用其他进程池启动的 worker 会记录一条警告，搜索退回关键词匹配。

完全没有 Celery 时（开发用的单进程），设置 `SEARCH_QUERY_EMBEDDER=local`：每个 `api` 进程会在第一次语义搜索时加载自己的一份模型，与 0.19.0 之前的行为相同。

用途、现有内容如何建立索引、如何确认它正常工作以及故障排查，见[语义搜索与向量嵌入](semantic-search.md)。离线主机请参阅[离线部署](air-gapped.md#semantic-search-offline)。
