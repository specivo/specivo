---
description: "配置 Specivo：.env 文件、关键环境变量、外部数据库与 Redis、数据目录、SMTP、反向代理与实时更新（WebSocket），以及嵌入模型的设置方法。"
---

# 配置 {#configuration}

Specivo 通过环境变量配置。Docker 部署栈只读取仓库根目录下的一个文件：`.env`。必需的机密有三个：`SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`；其余各项在你覆盖之前，合理的默认值会生效。

## `.env` 文件 {#the-env-file}

`.env` 存放所有设置和机密：端口、镜像版本、数据目录、注册模式、数据库和缓存服务器的密码，以及 `SECRET_KEY`。只用一个文件是有原因的：Docker Compose 读取 `.env` 来填充 `docker-compose.yml` 中的 `${...}` 值，并把同一个文件传给容器，除此之外它不读取任何其他文件。写在其他文件里的值，例如早期版本的 `.env.local`，永远到不了容器。请把 `.env` 当作机密文件对待：不要纳入版本控制（仓库的 `.gitignore` 已经忽略它），并与数据库一起备份。

从示例文件开始，并填入 `SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`：

```bash
cp .env.example .env
```

也可以让辅助脚本写出完整的文件，其中包含生成的强机密：

```bash
make configure          # or: python scripts/configure.py
```

如果 `.env` 中已经有 `SECRET_KEY`，再次运行 `make configure` 会保留它；两个密码也一样，唯一的例外见[机密信息](#secrets-secret_key)。

!!! note "用同一个用户运行 `configure.py` 和 Docker Compose"
    `configure.py` 创建的 `.env` 只有属主可读写（权限 `0600`）。Docker Compose 以运行它的用户身份读取该文件，所以要用同一个用户运行 `configure.py` 和 `docker compose`，或者两者都用 `sudo` 运行。如果用一个用户创建了文件，却用另一个用户启动部署栈，`docker compose` 将无法读取它；这时用 `sudo chown <user> .env` 修改属主，不要放宽文件权限。

修改 `.env` 后，执行以下命令使其生效：

```bash
docker compose up -d
```

## 关键变量 {#key-variables}

| 变量 | 用途 / 默认值 |
|---|---|
| `COMPOSE_PROJECT_NAME` | 隔离一个实例（容器、网络、数据卷），方便在同一台主机上运行多个实例。默认 `specivo`。 |
| `SPECIVO_PORT` | nginx 对外端口。默认 `9933`。 |
| `SPECIVO_DATA_DIR` | 持久化数据目录：数据库文件、日志、附件、主题。默认 `./specivo-data`。 |
| `SPECIVO_VERSION` | 镜像标签：`latest`，或固定的发布版本，例如 `0.12.0`。 |
| `SPECIVO_IMAGE` | 镜像的拉取来源。默认 `specivo/specivo`（Docker Hub）。设为 `ghcr.io/specivo/specivo` 可从 GitHub Container Registry 拉取同一镜像，适用于 Docker Hub 无法访问等情况。 |
| `POSTGRES_PASSWORD` | 使用内置 `db` 服务时**必需**。内置 PostgreSQL 的密码，随机生成，只含字母、数字和 `-._~`。Compose 用它构造 `DATABASE_URL`，缺少时会给出提示并停止。参见[机密信息](#secrets-secret_key)。 |
| `POSTGRES_DB` / `POSTGRES_USER` | 内置 Postgres 的数据库名和用户。默认 `specivo`。 |
| `DATABASE_URL` | 默认不设置：Compose 构造 `postgresql+asyncpg://<user>:<POSTGRES_PASSWORD>@db:5432/<db>`。要使用自己的数据库就设置它；此时它优先，也不需要 `POSTGRES_PASSWORD`。 |
| `VALKEY_PASSWORD` | **必需。** 内置 Valkey 的密码：服务器用它启动，并拒绝没有密码的客户端。字符规则与 `POSTGRES_PASSWORD` 相同。 |
| `REDIS_URL` | 默认不设置：Compose 构造 `redis://:<VALKEY_PASSWORD>@valkey:6379/0`，即内置的 Valkey。要使用外部的 Redis 兼容服务器就设置它；此时它优先。本指南中所说的 Valkey，指的是 `REDIS_URL` 中的服务器。 |
| `KILL_TOKEN` | 可选的应急终止开关令牌。不设置时，令牌路径关闭。设置的值必须至少 32 字节且不能是占位符，否则 Specivo 不会启动。可用 `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` 生成。 |
| `APP_URL` | Specivo 的公开地址，例如 `https://specivo.example.com`。邮件中的链接、仓库 webhook URL 和[单点登录（SSO）](single-sign-on/index.md)地址都由它生成。参见[公开地址（`APP_URL`）](#public-address-app_url)。 |
| `STEALTH_PREFIX` | 一个保密路径，整个实例都在该路径下提供服务，例如 `/x7k2-tracker`。默认未设置。参见[路径前缀（`STEALTH_PREFIX`）](#path-prefix-stealth_prefix)。 |
| `SECRET_KEY` | **必需。** 用于签名会话和令牌，并派生加密已存储机密的密钥。一个至少 32 字节的唯一随机值，写在 `.env` 中。缺少它时 Docker Compose 会给出提示并停止，Specivo 也会拒绝占位符和已公开的密钥。参见[机密信息](#secrets-secret_key)。 |
| `DEBUG` | 生产环境设为 `false`。 |
| `REGISTRATION_MODE` | `open` 允许任何人自行注册。使用封闭模式则必须凭邀请加入。 |
| `CAPTCHA_ENABLED` | 注册表单上的验证码。 |
| `SEARCH_ENGINE_INDEXING` | 允许搜索引擎索引无需账户即可阅读的页面。默认 `false`。**管理 → 设置 → 匿名访问** 中的复选框优先于它。参见[搜索引擎](#search-engines)。 |
| `ROBOTS_TXT` | 固定的 `robots.txt` 内容，替换 Specivo 自动提供的版本。默认未设置。管理设置 `robots_txt` 优先于它。参见[搜索引擎](#search-engines)。 |
| `CORS_ORIGINS` | 允许携带已登录用户的 cookie 调用 API 的其他浏览器来源，例如 `["https://tools.example.com"]`。默认为空：Specivo 自身的页面无需添加。只列出你信任的来源。 |
| `AUDIT_LOG_RETENTION_MONTHS` | [安全审计日志](audit-log.md)在当前月份之前保留的整月数；更早的月份每天清理一次。默认 `12`。`0` 表示全部保留。 |
| `WIKI_TRASH_RETENTION_DAYS` | 已删除的维基（Wiki）页面在[维基回收站](../wiki/history-linking.md#delete-and-restore)中保留的天数，到期后由 worker 每天一次将其连同历史记录、评论和附件永久删除。默认 `90`。`0` 表示回收站永久保留。 |
| `NOTIFICATION_RETENTION_DAYS` | 已读或已完成的[通知](../notifications/index.md#how-long-notifications-are-kept)在最后一次事件之后保留的天数，到期后每天清理一次。未读通知的保留时间是它的两倍。默认 `90`。`0` 表示全部保留。 |
| `TRUSTED_PROXIES` | 允许在 `X-Forwarded-For` 中指明客户端的反向代理地址，格式为地址或网段的 JSON 列表。默认 `[]`（连接的来源地址即客户端）；内置部署栈将其设为内置 nginx 的地址 `["10.213.47.2/32"]`。参见[代理后的客户端地址](#client-addresses-behind-a-proxy)。 |
| `TRUSTED_PROXY_HOPS` | Specivo 前面串联了几层代理。默认 `1`。 |
| `REALTIME_ENABLED` | 浏览器通过 `/ws/` 上的 WebSocket 接收实时更新。默认 `true`。如果使用自己的反向代理，必须让它放行。参见[实时更新（WebSocket）](#live-updates-websockets)。 |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_TLS` / `SMTP_USER` / `SMTP_PASSWORD` | 外发邮件（可选）。 |
| `SMTP_MESSAGE_ID_DOMAIN` | 外发邮件 `Message-ID` 和 `List-Id` 中使用的域名：必须是普通主机名，例如 `mail.example.com`；其他任何值都会导致 Specivo 无法启动。默认使用 `SMTP_FROM` 的域名。 |
| `MARKDOWN_RENDER_DEADLINE_SECONDS` | 单个 Markdown 字段（描述、评论、维基页面）渲染时可使用的 CPU 秒数，超出后改为以纯文本显示。实际耗时也不得超过该值的 4 倍。这是一道兜底防线：渲染缓慢的文本在渲染之前就会被拦截。它按 CPU 时间计算，所以主机繁忙不会触发它。默认 `2`，并按 `MARKDOWN_RENDER_SPEED_FACTOR` 缩放；在较快的机器上，现实中最大的页面也用不到半秒。参见[大小与复杂度限制](../reference/markdown.md#size-and-complexity-limits)。 |
| `MARKDOWN_RENDER_REQUEST_BUDGET_SECONDS` | 单个页面或单次 API 响应中所有 Markdown 字段（描述及其评论和历史记录）合计可使用的 CPU 秒数。用完后，其余字段以纯文本显示。默认 `5`，并按 `MARKDOWN_RENDER_SPEED_FACTOR` 缩放。 |
| `MARKDOWN_RENDER_SPEED_FACTOR` | 以上两项设置是针对当前较快的机器给出的。Specivo 会在每个进程首次使用时测量本机渲染 Markdown 慢多少（以 INFO 级别记录为 “Markdown render speed factor”），并把两个限制都乘以这个 1 到 20 之间的系数，这样在较慢或低功耗的硬件上大页面仍能渲染。设置固定值可覆盖测量结果，例如 `1` 表示关闭缩放。默认：实测值。 |

## 机密信息（`SECRET_KEY` 和服务密码） {#secrets-secret_key}

`SECRET_KEY` 是 Specivo 唯一缺了就无法启动的值。它没有默认值：`.env` 中没有它时，`docker compose` 会提示 “SECRET_KEY is not set” 并停止；应用本身也会拒绝短于 32 字节的密钥，以及占位符或源代码中公开的密钥。生成一个并写入 `.env`：

```bash
# .env
SECRET_KEY=<the output of the command below>
```

```bash
python3 -c "import secrets; print(secrets.token_hex(64))"
```

!!! warning "保管好密钥，不要在运行中的安装上更换它"
    这个密钥用于签名登录令牌，Specivo 加密存储的机密（单点登录的客户端密钥，以及单点登录会话上保存的 ID 令牌）也是用由它派生的密钥加密的。换一个密钥会让所有人退出登录，也会让这些已存储的机密无法读取：Specivo 不会出错，但提供商列表会显示 **无法读取，请重新输入**，你需要打开每个提供商，再次输入它的客户端密钥。请把密钥和数据库一起备份，参见[备份与恢复](backup-restore.md#what-depends-on-secret_key)。

### 数据库和缓存服务器的密码 {#database-and-cache-passwords}

内置的 PostgreSQL 和 Valkey 同样没有内置密码。`.env` 中没有它们时，Compose 会提示 “POSTGRES_PASSWORD is not set” 或 “VALKEY_PASSWORD is not set” 并停止；`DATABASE_URL` 或 `REDIS_URL` 指向内置的 `db` 或 `valkey` 服务，却没有密码、使用已公开的密码（例如 `specivo`）或密码短于 16 个字符时，Specivo 也会拒绝启动。`make configure` 会生成这两个密码。手动生成：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

只使用字母、数字和 `-._~`：密码会不经编码直接放进 URL。Compose 再用它们构造 `DATABASE_URL` 和 `REDIS_URL`。你自己设置的 URL 优先于构造出来的；使用自己的数据库或缓存服务器时，参见[外部数据库与 Redis](#external-database-and-redis)。

- **Valkey** 每次启动都会读取密码。密码不出现在任何命令行上：容器把它写入一个只有 `valkey` 用户能读取的配置文件（在容器内部，绝不放在挂载的卷上），再把这个文件交给服务器，所以 `ps` 和 `docker inspect` 显示的命令里只有变量名。值在容器的环境变量里，有 Docker 访问权限的人都能读到，`SECRET_KEY` 也是如此。健康检查通过环境变量传入密码。更换 `VALKEY_PASSWORD` 只需要 `docker compose up -d`。Valkey 只保存临时数据。
- **PostgreSQL** 只在首次创建数据目录（`<SPECIVO_DATA_DIR>/postgresql`）时应用 `POSTGRES_PASSWORD`。之后只改 `.env` 不会改变数据库，应用会报 “password authentication failed”。因此 `make configure` 只在该目录为空或不存在时生成新密码，之后保留 `.env` 中的那个。要在运行中的安装上更换它，先在数据库里设置：

    ```bash
    docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
    \getenv role POSTGRES_USER
    \getenv pw POSTGRES_PASSWORD
    SET log_min_error_statement = panic;
    SET log_statement = 'none';
    ALTER ROLE :"role" PASSWORD :'pw';
    SQL
    ```

    先把新值写入 `.env`，并用 `docker compose up -d --wait db` 重建数据库容器，再运行这条命令，最后再次 `docker compose up -d`。`psql` 通过容器的本地套接字登录，所以不需要旧密码。
- **数据目录已存在，密码未知。** 当 `make configure` 在数据目录中发现已有数据库，而 `.env` 中又没有强的 `POSTGRES_PASSWORD` 时，它不会写入密码（新密码与数据库对不上），并提示你自行设置。弱密码或已公开的密码（例如早期版本的 `specivo`）只有在你确认后才会保留（在你更换它之前 Specivo 不会启动）；没有终端的运行会报错并停止。

!!! warning "检查注册模式"
    同时检查 `REGISTRATION_MODE`。设为 `open` 时，任何能访问该 URL 的人都可以创建账户。私有部署应改用封闭模式，通过邀请添加成员。

## 外部数据库与 Redis {#external-database-and-redis}

内置的 `db` 和 `valkey` 服务用起来方便，但不是必需的。要改用托管服务，把相应的 URL 指向它们。你设置的 URL 优先于 Compose 用 `POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD` 构造的 URL，所以使用自己的数据库时不需要 `POSTGRES_PASSWORD`：

```bash
# .env
DATABASE_URL=postgresql+asyncpg://user:pass@db.example.com:5432/specivo
REDIS_URL=redis://:pass@cache.example.com:6379/0
```

密码中含有字母、数字和 `-._~` 以外的字符时，放进 URL 时要做百分号编码（`@` 写成 `%40`，`/` 写成 `%2F`）。只有 URL 指向内置的 `db` 或 `valkey` 主机时，Specivo 才会检查密码。

你的 PostgreSQL 必须提供 **pgvector** 扩展，因为搜索依赖它。请使用 pgvector **0.8 或更高版本**：语义搜索只有借助 0.8 的迭代索引扫描才会使用向量索引，在更早的版本上会逐一比较每个向量嵌入（内置的 `pgvector/pgvector:pg18` 镜像自带 0.8）。把 URL 指向别处之后，就可以从 `docker-compose.yml` 中移除 `db` 和 `valkey` 服务：它们被声明为可选依赖，没有它们应用也能启动。如果保留 `valkey` 服务，请在 `.env` 中保留一个 `VALKEY_PASSWORD`（任何生成的值都行）：Compose 仍然需要它。

数据库还需要 **pg_trgm** 扩展（相似工作项（Issue）建议功能要用到）和 **btree_gist** 扩展（用于防止同一 [AI 模型价格](ai-model-prices.md)的各个时段相互重叠）。两者都随 PostgreSQL 本身提供。和 pgvector 一样，它们由数据库迁移负责创建，创建失败时迁移会中止：

- 两者都是受信任扩展（PostgreSQL 13 及以上），所以只要数据库角色在该数据库上拥有 `CREATE` 权限即可安装，无需超级用户。
- AWS RDS 的受支持扩展列表中包含这两者。
- 在 Google Cloud SQL 上，角色需要具备 `cloudsqlsuperuser`。
- 在 Azure Database for PostgreSQL 灵活服务器上，扩展必须先添加到服务器参数 `azure.extensions` 中；迁移之前，先确认该列表中有 `pg_trgm` 和 `btree_gist`。

## 数据目录 {#the-data-directory}

所有需要在容器重启后保留的内容都位于 `SPECIVO_DATA_DIR` 下（默认 `./specivo-data`）：

- `postgresql/`：内置数据库的文件
- 上传到工作项、维基页面和评论的附件
- `logs/`：应用日志和 nginx 日志
- 主题，以及嵌入模型（如果你下载了的话）

备份时，除了数据库转储，还要一并备份这个目录。参见[备份与恢复](backup-restore.md)。

## 邮件（SMTP） {#email-smtp}

配置 SMTP 后，Specivo 可以为[通知](../notifications/index.md)（提及、指派、评论，以及用户自行开启的状态和字段变更）和密码重置发送邮件。不配置邮件也能正常使用：通知只会留在应用内。

```bash
# .env
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_TLS=true
SMTP_USER=notifications@example.com
SMTP_PASSWORD=...
```

同一个工作项的所有邮件使用相同的主题 `[KEY-123] issue subject`，并指向同一个会话线索，所以邮件客户端会把它们归为一组对话；每封邮件的第一行说明发生了什么（“… 将其指派给了你”“… 发表了评论”）。每封邮件都带有 `Message-ID`、`Date` 和 `Auto-Submitted: auto-generated`，因此不会收到外出自动回复。工作项相关的邮件还带有 `X-Specivo-Issue`、`X-Specivo-Project` 和 `X-Specivo-Event`（取值为 `assignment`、`updated`、`comment` 或 `mention`），以及按项目区分的 `List-Id`，方便设置过滤规则。

每位用户收到的邮件使用其本人的语言，即 **偏好设置** 中选择的语言；如果该语言不可用，则使用实例的默认语言。邮件中的时间按其所在时区显示。邮件末尾附有指向工作项或评论的链接，链接由 [`APP_URL`](#public-address-app_url) 生成。如果 `APP_URL` 为空，则不附链接。如果它仍指向 `localhost`，链接也会指向 `localhost`，Specivo 会在启动时记录一条警告。

通知邮件与应用内通知保持一致。提及、指派和回复在几秒内发出。评论和其他事件会等待每位用户设置的延迟时间（默认 10 分钟，在其[通知设置](../notifications/settings.md)中调整），然后按工作项合并为一封邮件发出；用户已读的通知不再发送邮件。延迟邮件由一个每分钟运行一次的任务发送。内置的 `celery-beat` 和 `celery-worker` 容器无需任何改动即可运行它。如果你运行自己的 beat 调度器，或者 worker 不读取默认的 `celery` 队列，请确保任务 `specivo.tasks.notifications.sweep_notification_emails` 每分钟被调度一次并且有 worker 消费；否则只有即时邮件会发出。

邮件只发给能打开该工作项的人，所以私有工作项的主题不会泄露给其他任何人。被 `@username` 提及的人会收到一封说明此事的邮件；如果他同时关注了该工作项或是其负责人，那么关于这条评论他只会收到这一封邮件。

`Message-ID` 以 `SMTP_FROM` 的域名结尾。要使用其他域名（例如发件地址位于共享邮件服务商的域名下），可以单独设置：

```bash
# .env
SMTP_MESSAGE_ID_DOMAIN=specivo.example.com
```

该值必须是普通主机名（字母、数字、连字符和点）；填入其他内容时 Specivo 会拒绝启动。如果未设置该变量，而 `SMTP_FROM` 的域名又不是普通主机名，则使用 `APP_URL` 中的主机名。

## 公开地址（APP_URL） {#public-address-app_url}

所有发往实例之外的地址，Specivo 都用 `APP_URL` 生成：邮件中的链接、[仓库集成](../integrations/repositories.md)的 webhook URL、[单点登录](single-sign-on/index.md)提供商的重定向 URI 和后端通道登出 URI，以及它的 [SCIM](single-sign-on/scim.md) 基础 URL。Specivo 从不采用浏览器访问时使用的地址，因为客户端可以伪造它。把 `APP_URL` 设为用户和其他系统访问 Specivo 时使用的协议、主机和端口（非默认端口时才需要写），不要带 `STEALTH_PREFIX`，然后重启：

```bash
# .env
APP_URL=https://specivo.example.com
```

默认值 `http://localhost:8030` 只在运行 Specivo 的那台机器上有效。当 `APP_URL` 为空或指向本机（`localhost` 或 `*.localhost` 形式的名称、`127.0.0.1` 或其他回环地址、`::1`、`0.0.0.0`）时：

- 显示这些 URL 供复制的页面（项目的 **设置 → 仓库**，以及单点登录提供商的 **连接** 和 **预配（SCIM）** 区域）会显示一条警告，并给出当前值；
- 在 `DEBUG=false` 时，Web 应用和后台 worker 启动时各记录一条警告。

如果 `APP_URL` 是真实地址，但你是通过另一个主机名打开页面的，这些页面同样会提示：你复制的 URL 使用的是 `APP_URL` 中的主机名，而它不一定能访问到当前实例。

## 路径前缀（STEALTH_PREFIX） {#path-prefix-stealth_prefix}

`STEALTH_PREFIX` 让整个实例在你指定的路径下提供服务，这样扫描器探测常见地址（`/login/`、`/api/v1/`、`/static/`）时一无所获：

```bash
# .env
STEALTH_PREFIX=/x7k2-tracker
```

它覆盖所有内容：网页及其样式表、脚本、字体和图片，API，[MCP](../ai-agents/connecting.md) 端点，仓库 webhook，单点登录和 SCIM，健康检查，[实时更新套接字](#live-updates-websockets)，可安装应用（其起始页和作用范围）以及 API 文档。按上面的设置，用户在 `https://specivo.example.com/x7k2-tracker/` 登录，AI 智能体（AI agent）连接到 `https://specivo.example.com/x7k2-tracker/mcp/`。页面发出的每个链接、表单、重定向和请求都保持在该前缀之下，渲染后的 Markdown 中的链接（工作项引用、`[[wiki links]]` 和附件）也是如此。你在 Markdown 中自己写了路径的链接（`[spec](/issue/ACME-12/)`）同样会加上前缀；从地址栏复制的链接已经带有前缀，会保持原样。

前缀之外的请求只会得到一个光秃秃的 `404 Not Found`，其中既不提 Specivo，也不提前缀。只有 `robots.txt` 和站点地图留在根路径下，而且带前缀的实例永远不会被索引（参见[搜索引擎](#search-engines)）。

- **格式**：一个或多个路径段，由字母、数字、`.`、`_`、`~` 和 `-` 组成。开头的斜杠会自动补上，结尾的斜杠会被去掉。它不能以 Specivo 自身使用的路径开头（`/api`、`/static`、`/projects`、`/login` 等）；遇到这样的值，Specivo 不会启动。`APP_URL` 中不要带前缀，Specivo 会自己加上。
- **反向代理**：原样传递路径。代理把 `https://specivo.example.com/x7k2-tracker/...` 以 `/x7k2-tracker/...` 转发给 Specivo，不得剥离或改写前缀。内置 nginx 已经这样做了，并且会从 `.env` 读取同一个 `STEALTH_PREFIX`，用于其缓存、健康检查、MCP 流式传输和 WebSocket 规则。在 `.env` 中写这个值时不要带结尾的斜杠。
- **修改前缀**：修改后需要重启。书签、已安装的应用、MCP 客户端设置、仓库 webhook 以及在身份提供商（IdP）处登记的地址都还保存着旧路径，必须逐一更新。保存在 Markdown 中的链接仍然有效：Specivo 在渲染时才添加前缀。

## 搜索引擎 {#search-engines}

默认情况下，搜索引擎不会索引任何内容。每个响应都带有 `X-Robots-Tag: noindex, nofollow, noarchive`，`/robots.txt` 的内容是 `Disallow: /`，`/sitemap.xml` 返回 404。

索引需要主动开启，而且范围只限于没有账户的访客本来就能阅读的页面。满足以下全部条件时，页面才可被索引：

1. **已开启搜索引擎索引**：勾选 **管理 → 设置 → 匿名访问** 中的 **允许搜索引擎索引公开页面** 复选框，或设置 `SEARCH_ENGINE_INDEXING=true`。复选框优先于环境变量。
2. **已开启匿名访问**（同一卡片中的开关）。
3. **项目是公开的、处于活动状态，并且已选择加入**工作项、维基或两者的匿名访问。
4. **页面无需账户即可访问**：项目列表、项目页面、项目的工作项列表、工作项页面和维基页面。

无论怎么设置，以下内容始终保持 `noindex`：私有项目、未选择加入的项目、已归档的项目、私有工作项和评论、已登录访客看到的任何内容、登录和密码页面、错误页面和重定向、管理页面、JSON API 和 MCP。搜索结果页，以及带查询字符串（筛选、排序、分页）打开的任何公开页面，会以 `noindex, follow` 发送：爬虫可以跟随其中的链接，但不会索引这些页面。可索引的页面仍保留 `noarchive` 和 `Cache-Control: no-store`，并带有由 [`APP_URL`](#public-address-app_url) 生成的 `<link rel="canonical">`；工作项页面和维基页面还会根据正文生成一段简短的 `<meta name="description">`。

在索引生效且至少有一个项目可读时：

- **`/robots.txt`** 允许抓取 `/projects/`、可读项目的页面（`/projects/KEY/`）和工作项（`/issue/KEY-`），禁止抓取其他所有内容，并给出站点地图的位置。
- **`/sitemap.xml`** 是一个站点地图索引。它指向 `/sitemaps/projects.xml`（项目列表、项目页面和工作项列表），以及按项目划分的工作项和维基页面站点地图，每个最多 5,000 个 URL（`/sitemaps/KEY/issues-N.xml`、`/sitemaps/KEY/wiki-N.xml`）。其中只列出没有账户的访客能打开的工作项和维基页面，并附带最后修改时间。链接由 `APP_URL` 生成，所以要先把它设为公开地址。

更改在下一次请求时生效：关闭匿名访问或索引，或者让某个项目退出匿名访问，都会立即把它从 `robots.txt` 和站点地图中移除，并恢复 `noindex`。至于已经被索引的页面，搜索引擎会按自己的节奏清除。

设置了 `STEALTH_PREFIX` 的实例永远不会被索引：`robots.txt` 和站点地图在根路径下提供，会暴露前缀。

**让某个公开项目不被搜索引擎收录**：索引是实例级的设置。要排除某个项目，同时保持它无需账户即可阅读，可以在管理设置 `robots_txt`（或 `ROBOTS_TXT`）中编写自己的 `robots.txt`，它会替换自动生成的版本，例如：

```text
User-agent: *
Allow: /projects/$
Allow: /projects/ACME/
Allow: /issue/ACME-
Disallow: /

Sitemap: https://specivo.example.com/sitemap.xml
```

站点地图仍会列出所有可读的项目；如果介意这一点，就去掉 `Sitemap:` 这一行。

**仓库动态**：公开项目的工作项页面可以显示仓库动态，包括提交说明、分支名称和拉取请求标题。项目一旦可被索引，搜索引擎也能抓取到这些文本。在公开项目并开启索引之前，请先考虑清楚。

## 搜索速率限制 {#search-rate-limits}

每次搜索都要在数据库中执行查询，混合搜索或语义搜索还要在服务器的 CPU 上运行[嵌入模型](#semantic-search-model)。因此，搜索按客户端地址限流，搜索页面和 REST 搜索端点（`GET /api/v1/search/`）都受限制，适用于所有搜索模式，也不区分是否有账户。没有账户的人使用的搜索与其他人相同，默认为混合搜索，但范围仅限于无需登录即可阅读的内容。

| 变量 | 用途 / 默认值 |
|---|---|
| `SEARCH_RATE_LIMIT_ANONYMOUS_PER_MINUTE` | 单个客户端地址在未登录状态下每分钟可执行的搜索次数。默认 `10`。 |
| `SEARCH_RATE_LIMIT_PER_MINUTE` | 单个客户端地址在已登录状态下每分钟可执行的搜索次数。默认 `60`。这个值更高，是因为同一地址背后的整个办公室共用这一额度。 |
| `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS` | 查询的向量嵌入在 Valkey 中保留的秒数，这样重复的查询或翻到下一页结果时无需再次运行模型。默认 `300`；`0` 表示关闭缓存。 |

这两项额度相互独立，搜索页面和 REST 端点则共用它们：从一个换到另一个不会重新计数。IPv6 客户端按其 /64 前缀计数，与其他按地址的限制一致。只打开搜索页面而不搜索不计入次数。

超出限制时，搜索页面会显示一个简短的页面，说明搜索已暂停以及访客何时可以重试，状态码为 `429`，并带有 `Retry-After` 响应头（单位为秒）。REST API 返回 `429` 和常规的 JSON 错误，错误码为 `rate_limit_exceeded`，并带有同样的响应头。其他所有受速率限制的网页也以同样的方式响应，只是措辞更通用。

位于反向代理之后时，要设置 [`TRUSTED_PROXIES`](#client-addresses-behind-a-proxy)，否则所有访客共用代理的额度。如果 Valkey 不可用，搜索不受限制，其他所有速率限制也是如此；`RATE_LIMIT_ENABLED=false` 会关闭全部速率限制。

## AI 报告速率限制 {#ai-report-rate-limits}

AI 使用图表和支出报告需要汇总某个用户或某个项目的全部 AI 使用数据并换算金额，所以每位用户每分钟有一个访问额度。以下各处共用这一额度：我的 AI 使用（其中的图表）、项目和实例的 AI 支出报告页面、报告 API（`GET /api/v1/projects/{key}/ai-usage/report/` 和 `GET /api/v1/ai-usage/report/`，JSON 和 CSV）以及 MCP 报告工具。

| 变量 | 用途 / 默认值 |
|---|---|
| `AI_REPORT_RATE_LIMIT_PER_MINUTE` | 单个用户每分钟可加载的图表和报告数量。默认 `30`。 |
| `AI_REPORT_RATE_LIMIT_ADMIN_PER_MINUTE` | 管理员的同一限制，他们还要查看实例报告。默认 `120`。 |
| `AI_USAGE_CHART_CACHE_SECONDS` | 同一用户在相同筛选条件下，我的 AI 使用图表数据在 Valkey 中保留的秒数。新增、编辑或删除的条目会立即显示；期间变更的汇率、价格和套餐会在这段时间内显示出来。默认 `60`；`0` 表示关闭缓存。 |

超出限制时，页面显示速率限制页面，API 返回 `429` 和错误码 `rate_limit_exceeded`，两者都带有 `Retry-After`。无论请求的范围多大，一张图表最多 120 个数据点（按所显示条目的时间范围，以日、周、月、季度或年为单位）；按日或按周分组的支出报告如果时间范围很长，会改为按周或按月分组。

## 代理后的客户端地址 {#client-addresses-behind-a-proxy}

Specivo 在以下场合使用客户端的 IP 地址：按地址的速率限制（登录、单点登录、匿名读取、[搜索](#search-rate-limits)）、每个会话上显示的地址、API 密钥的 IP 允许列表，以及安全审计日志。位于反向代理之后时，连接来自代理。每一层代理都会把它收到请求时的来源地址追加到 `X-Forwarded-For` 请求头中，所以客户端的地址就在这个请求头里。Specivo 相信什么，由两项设置决定：

- **`TRUSTED_PROXIES`**：与 Specivo 建立连接的代理的地址。只有来自这些地址的连接才能指明客户端是谁。来自其他任何地方的连接，无论发送什么请求头，其来源地址就是客户端。默认 `[]`：不信任任何地址。
- **`TRUSTED_PROXY_HOPS`**：Specivo 前面串联了几层代理。从 `X-Forwarded-For` 的右侧数起，第这么多个条目就是客户端。它左边的所有内容都是客户端写的，会被忽略，所以没有人能靠发送这个请求头来自选地址。默认 `1`。

要列出代理的确切地址，而不是整个私有网段：受信任网段内的任何主机都可以冒充任意客户端。

### 内置部署栈 {#the-bundled-stack}

`docker-compose.yml` 把 nginx 和 api 放在它们专用的网络 `proxy`（`10.213.47.0/29`）中，nginx 使用固定地址 `10.213.47.2`，并设置 `TRUSTED_PROXIES=["10.213.47.2/32"]`。Docker 只从 `10.213.47.4/30` 中自动分配地址（例如 api 的地址），所以它们不会与 nginx 的地址冲突。该网络中没有其他成员，api 不发布任何端口，nginx 会追加它看到的地址，所以无需改动即可工作。如果这个网段在你的主机上已被占用（`docker compose up` 失败并提示 “Pool overlaps”），就在 `.env` 中另选一个。三项要一起改，并让 nginx 的地址位于子网之内、自动分配范围之外：

```bash
# .env
SPECIVO_PROXY_SUBNET=10.99.0.0/29
SPECIVO_PROXY_IP_RANGE=10.99.0.4/30
SPECIVO_NGINX_IP=10.99.0.2
```

除非你自己设置，否则 `TRUSTED_PROXIES` 会跟随 `SPECIVO_NGINX_IP`。这些变量要写在 `.env` 中：compose 文件不读取其他文件。

### nginx 前面还有一层代理 {#another-proxy-in-front-of-nginx}

如果由 HTTPS 终结器或 CDN 转发到内置 nginx，就有两层串联的代理。外层代理写入客户端的地址，nginx 再追加外层代理的地址，所以要设置：

```bash
# .env
TRUSTED_PROXY_HOPS=2
```

- **主机上的 nginx**（例如持有证书并转发到 `127.0.0.1:9933` 的那个）：`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 会追加客户端的地址。随后内置 nginx 追加 Docker 连接它时使用的地址，即 `proxy` 网络的网关（默认子网下为 `10.213.47.4`）。如果希望外层代理丢弃客户端发来的请求头，把 `$proxy_add_x_forwarded_for` 换成 `$remote_addr`。
- **Caddy**：`reverse_proxy` 把 `X-Forwarded-For` 设为客户端的地址，并且不会传递客户端发来的请求头，除非你配置了 Caddy 自己的 `trusted_proxies`。
- **Traefik**：追加客户端的地址。入口点上的 `forwardedHeaders.insecure` 要保持关闭，这样客户端发来的请求头就不会被当作 Traefik 写的而透传下去。
- **Cloudflare**：追加访客的地址。这时 nginx 必须只接受来自 Cloudflare 的连接（用防火墙把发布的端口限制为 Cloudflare 的地址段），因为绕过 Cloudflare 的请求可以在多出来的那个条目中填入任何内容。

在有外层代理的情况下使用 `TRUSTED_PROXY_HOPS=1`，所有客户端都会显示为外层代理的地址。外层代理与 Specivo 运行在同一台主机上时，这个地址就是 `proxy` 网络的网关，默认子网下为 `10.213.47.4`。**如果审计日志、会话列表或“上次登录”地址中只出现这一个地址，就需要设置 `TRUSTED_PROXY_HOPS=2`**。这种状态是安全的，但所有人共用一个限流桶，API 密钥的 IP 允许列表无法区分客户端，审计日志也无法显示请求的来源。如果跳数大于实际的代理层数，客户端就可以自选地址。务必数准。

如果外层代理是唯一的入口，就只在回环地址上发布内置 nginx。否则，直接连接已发布端口的客户端会绕过外层代理，并能在本该由外层代理写入的条目中填入任意地址：

```bash
# .env
SPECIVO_PORT=127.0.0.1:9933
```

然后让外层代理转发到 `127.0.0.1:9933`。用防火墙规则只允许外层代理访问该端口也可以。

要验证设置，从另一台设备登录，或者用错误的 API 密钥发送一个请求，然后打开 **管理 → 审计日志**：最新的一行必须显示那台设备的地址，而不是 `10.213.47.4`。

### 不使用内置 nginx {#without-the-bundled-nginx}

如果你自己的代理（nginx、Caddy、Traefik）直接连接 api，把 `TRUSTED_PROXIES` 设为该代理的地址，并保持 `TRUSTED_PROXY_HOPS=1`。对于 nginx，常用的 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 就是正确的写法：它会追加客户端的地址。

```bash
TRUSTED_PROXIES=["192.0.2.10/32"]
```

## MCP 会话 {#mcp-sessions}

通过 MCP（Streamable HTTP，位于 `/mcp/`）连接的 AI 智能体持有一个会话，并在每个请求的 `Mcp-Session-Id` 请求头中指明它。Specivo 把每个会话保存在 Valkey 中，所以智能体所在的电脑休眠、网络连接中断或 Specivo 重启都不会影响会话：智能体带着会话 ID 回来时，会话照常可用。

| 变量 | 用途 |
|---|---|
| `MCP_SESSION_TTL_SECONDS` | 会话闲置多久后过期。每个请求都会重新开始计时，所以使用中的会话永远不会过期。默认 `604800`（7 天）。过期之后，智能体的下一个请求会收到 HTTP 404，MCP 客户端随即自行打开新会话。 |
| `MCP_SESSION_IDLE_TIMEOUT_SECONDS` | 闲置的会话在内存中保留多久。只影响内存释放：下一个请求会从 Valkey 重建会话。默认 `3600`（1 小时）。 |

只有当缓存服务器把数据保存到磁盘时，会话才能在它重启后保留。内置 Valkey 会这样做（使用 append-only 文件）；外部 Redis 服务器没有这样做时，Specivo 会在启动时记录一条警告。没有持久化时，缓存服务器重启时已连接的智能体会开始新会话。

旧版 SSE 传输（`/mcp/sse/`）不保留会话：事件流中断后，智能体会重新连接并继续工作，但它在流中断期间发送的请求会失败一次。只要智能体支持，就把它配置为使用 Streamable HTTP（`"type": "http"`，URL 以 `/mcp/` 结尾）。

### Specivo 前面的代理 {#proxies-in-front-of-specivo}

MCP 响应是流式传输的。内置 nginx 已经为此做好了配置。如果 Specivo 前面还有其他代理（Caddy、Traefik、负载均衡器、Cloudflare），请确保它对 `/mcp/` 做到以下几点：

- **不缓冲响应**：nginx 使用 `proxy_buffering off;`。Specivo 还会发送 `X-Accel-Buffering: no`，基于 nginx 的代理会遵守它。
- **允许长时间保持的响应**：智能体在连接期间会一直保持一个流处于打开状态，Specivo 每 15 秒在流上发送一次 keep-alive。读取超时至少设为一分钟就够了；内置 nginx 使用 `proxy_read_timeout 24h;`。
- **与 Specivo 之间使用 HTTP/1.1 或更高版本**，并启用 keep-alive。nginx 使用 `proxy_http_version 1.1;` 和 `proxy_set_header Connection "";`。

代理切断流不会结束会话：智能体会重新连接并继续工作。

## 实时更新（WebSocket） {#live-updates-websockets}

已登录的页面会与 Specivo 保持一个打开的 WebSocket，所以通知铃铛、看板和工作项页面会在你查看时自动更新。套接字位于 `/ws/`，如果设置了 `STEALTH_PREFIX`，则位于前缀之后（`https://specivo.example.com/x7k2-tracker/ws/`）。连接之前，页面先用一个普通请求向 `/api/v1/realtime/ticket/` 申请一张短期有效的票据，所以除了正常登录之外不涉及其他认证。匿名访客不会打开套接字。

内置 nginx 已经为此做好了配置。不需要额外的容器或服务。

### 自己的反向代理 {#your-own-reverse-proxy}

如果 Specivo 前面有 Caddy、Traefik、负载均衡器、CDN 或你自己的 nginx（位于内置 nginx 之前，或取代它），请确保它对 `/ws/` 做到以下几点：

- **允许连接升级为 WebSocket**：nginx 需要 `proxy_http_version 1.1;`，并传递 `Upgrade` 和 `Connection` 请求头（见下面的示例）。Caddy 的 `reverse_proxy` 和 Traefik 无需额外设置即可传递升级请求。在负载均衡器或 CDN 上，检查 WebSocket 是否已开启。
- **让空闲连接保持打开的时间远超 25 秒**：Specivo 每 25 秒在每个套接字上发送一条消息，浏览器会断开静默了 60 秒的连接。空闲超时或读取超时设为 60 秒或更长即可；内置 nginx 使用 120 秒。大多数代理的默认值是 60 秒或更长。
- **原样传递浏览器发送的 `Host` 请求头，或者保证 `APP_URL` 正确**：只有当打开套接字的页面来自本实例时，Specivo 才接受该套接字：浏览器的 `Origin` 必须是 [`APP_URL`](#public-address-app_url) 中的地址，或者与 Specivo 收到的 `Host` 请求头指向相同的主机和端口。如果代理改写了 `Host`（例如改成 `localhost:9933`），而 `APP_URL` 又保持默认值，所有套接字都会以 `403` 失败。最简单的解决办法是把 `APP_URL` 设为用户实际使用的地址。
- **指明客户端**：每个地址的未认证套接字数量限制使用的是客户端地址，所以要像配置其他速率限制那样设置 [`TRUSTED_PROXIES` 和 `TRUSTED_PROXY_HOPS`](#client-addresses-behind-a-proxy)。否则代理后面的所有人共用一个限额。
- **不做缓冲**：nginx 使用 `proxy_buffering off;`。

对于 nginx，可以在内置部署栈前面使用类似下面的配置块（如果使用了前缀，要把它加到路径中）：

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

要从命令行检查代理，以你自己的地址作为来源发起一次升级请求。`101 Switching Protocols` 表示套接字可以通过。`403` 表示 Specivo 拒绝了它：原因是来源检查未通过（见上文的 `APP_URL`），或者路径在 `STEALTH_PREFIX` 之外。`400`、`404`、`502` 或一个普通页面表示代理没有传递升级请求：

```bash
curl -si --http1.1 -o /dev/null -w '%{http_code}\n' --max-time 3 \
  -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' \
  -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -H 'Origin: https://specivo.example.com' \
  https://specivo.example.com/ws/
```

在浏览器中，开发者工具的 **Network → WS** 下可以看到这个套接字。

### WebSocket 被阻断时 {#when-websockets-are-blocked}

没有 WebSocket，Specivo 仍然完全可用。连续五次尝试失败后，页面会暂停尝试一段时间：这时通知铃铛每分钟检查一次新通知，看板和工作项页面的行为与没有实时更新时相同（刷新页面才能看到他人的更改）。套接字断开期间，带有实时内容的页面会显示“实时更新已暂停。正在重新连接……”。页面每分钟重试一次套接字，一旦连上就立即切换回来。

要彻底关闭实时更新（例如在排查代理问题期间）：

```bash
# .env
REALTIME_ENABLED=false
```

这时页面不再申请票据，也不打开套接字，铃铛每分钟检查一次。

### 多个 API 进程 {#several-api-processes}

实时事件经由 Valkey 送达每个 API 进程，所以用 `--workers` 运行 uvicorn，或者在负载均衡器后面运行多个 `api` 容器，都不需要额外配置，也不需要粘性会话：票据保存在 Valkey 中，所以票据请求和套接字可以落到不同的进程上。

如果你不使用镜像而是自己启动 uvicorn，要像镜像那样传入 `--ws-max-size 65536`，这样超过 64 KB 的帧在读入内存之前就会被拒绝。

### 限制 {#limits}

以下各项都是可选的；默认值适合大多数部署。

| 变量 | 用途 / 默认值 |
|---|---|
| `REALTIME_ENABLED` | 通过 WebSocket 实时更新。默认 `true`。设为 `false` 时，票据端点返回 `404`，不接受任何套接字，页面改为轮询。 |
| `REALTIME_MAX_CONNECTIONS` | 单个 API 进程接受的套接字数量。默认 `1000`。超出的会被关闭，浏览器稍后重试。 |
| `REALTIME_MAX_CONNECTIONS_PER_USER` | 每位用户的套接字数量（每个打开的标签页一个）。默认 `10`；再打开一个时，会关闭该用户最早的那个，对应的标签页退回到轮询。 |
| `REALTIME_MAX_UNAUTHENTICATED_PER_IP` | 单个客户端地址可持有的、尚未凭票据完成登录的套接字数量。默认 `20`。 |
| `REALTIME_MAX_SUBSCRIPTIONS` | 单个套接字可同时订阅的项目和工作项数量。默认 `50`。 |
| `REALTIME_MAX_MESSAGE_BYTES` | 浏览器可发送的最大消息。默认 `4096`。 |
| `REALTIME_INBOUND_MESSAGES` / `REALTIME_INBOUND_WINDOW_SECONDS` | 浏览器在每个时间窗口内可发送的消息数量。默认每 `10` 秒 `20` 条。 |
| `REALTIME_SEND_QUEUE_SIZE` | 为单个响应缓慢的浏览器排队等待的消息数量，超出后关闭其套接字（它会重新连接并补上进度）。默认 `100`。 |
| `REALTIME_TICKET_RATE_LIMIT_PER_MINUTE` | 每位用户每分钟可申请的票据数量。默认 `30`。 |
| `REALTIME_HEARTBEAT_SECONDS` | 保持套接字存活的消息之间间隔的秒数。默认 `25`。要让它远低于代理的空闲超时，并且低于 60。 |
| `REALTIME_GRANT_TTL_SECONDS` | 套接字重新检查其用户是否仍有权查看所订阅内容的最高频率，即两次检查的最短间隔秒数。默认 `300`。成员和角色的变更无论如何都会立即生效。 |
| `REALTIME_GRANT_REFRESH_CONCURRENCY` | 单个进程同时运行的此类重新检查的数量。默认 `8`。 |

## 仓库集成与 webhook {#repository-integrations-and-webhooks}

[仓库集成](../integrations/repositories.md)在 `APP_URL` 后接 `/hooks/...` 的地址上（如果设置了 `STEALTH_PREFIX`，则在前缀之后）接收来自 GitHub、GitLab、Gitea 和 Forgejo 的 webhook，所以 `APP_URL` 必须是代码托管平台能访问到的地址。仓库集成和[外发 webhook](../integrations/webhooks.md) 都在后台容器中处理（`celery-worker`，并由 `celery-beat` 补上遗漏的任务）：这些容器停止期间，收到的投递以 *已接收* 状态等待，外发的投递以 *待处理* 状态等待，容器恢复运行后两者都会被继续处理。

| 变量 | 用途 / 默认值 |
|---|---|
| `GIT_HOOK_MAX_BODY_BYTES` | 仓库集成接受的最大 webhook 请求体；超出的返回 413。默认 `5242880`（5 MB），最小 `1024`。 |
| `GIT_HOOK_RATE_LIMIT_PER_MINUTE` | 单个仓库集成每分钟可接收的 webhook 请求数量，超出后 Specivo 返回 429。默认 `120`。 |
| `GIT_HOOK_UNKNOWN_RATE_LIMIT_PER_MINUTE` | 单个客户端地址每分钟可向不匹配任何集成的 hook URL 发送的请求数量，签名错误的请求也计入其中。默认 `30`。 |
| `HERMES_EVENT_MAX_BODY_BYTES` | [Hermes 接收器](../ai-agents/hermes-events.md)接受的最大事件请求体；超出的返回 413。默认 `1048576`（1 MB），最小 `1024`。 |
| `HERMES_EVENT_RATE_LIMIT_PER_MINUTE` | 单个客户端地址每分钟可发送的 Hermes 事件数量，超出后 Specivo 返回 429。默认 `600`。 |
| `AI_USAGE_INGEST_RATE_LIMIT_PER_MINUTE` | 单个账户每分钟可向 [AI 使用数据上报 API](../ai-agents/reporting-ai-usage.md) 发送的批次数量，超出后 Specivo 返回 429。默认 `60`。 |
| `WEBHOOK_TIMEOUT` | 外发 webhook 请求的每个步骤（连接、发送、读取响应）可用的秒数。默认 `30`；整次尝试最长 60 秒，超时即中断。 |

## 单点登录：恢复登录入口 {#single-sign-on-getting-back-in}

身份提供商在 **管理 → 单点登录** 中配置，登录页面的设置在 **管理 → 设置 → 认证** 中。这些设置可以隐藏密码表单、让登录页面直接跳转到某个提供商，以及限制只有管理员可以用密码登录。但其中任何一项都不会把管理员锁在外面：

- 密码表单被隐藏时，登录页面仍会显示一个小的 **使用本地账户登录** 链接。它打开 `/login/?local=1`，这个地址始终显示表单，并且从不重定向。
- 如果身份提供商不可用，登录页面上的错误信息会链接到同一个表单。
- 如果单点登录设置本身有误（提供商配置损坏、所有管理员都被拒绝），打开下面的环境变量开关。在你再次关闭它之前，它会覆盖上述全部三项设置：

  ```bash
  # .env
  SSO_FORCE_LOCAL_LOGIN=true
  ```

  ```bash
  docker compose up -d   # recreates the containers with the new value
  ```

  开关打开期间，Specivo 会在启动时记录一条警告。修好设置后，删除这一行并再次重建容器。
- 如果没有任何管理员知道密码，可以在主机上用 `make reset-password login=... password=...` 设置一个，或者用 `make create-admin login=... email=... password=...` 创建一个新管理员。

| 变量 | 用途 / 默认值 |
|---|---|
| `SSO_FORCE_LOCAL_LOGIN` | 应急开关：始终显示密码表单，登录页面从不重定向到提供商，并允许所有用户用密码登录。默认 `false`。 |
| `SSO_IDP_RECHECK_MINUTES` | 续期单点登录会话时，向身份提供商确认该用户是否仍可登录的最高频率，即两次确认的最短间隔分钟数（按会话计）。默认为访问令牌的有效期 `ACCESS_TOKEN_EXPIRE_MINUTES`（15）。`0` 表示每次续期都确认。参见[会话检查](single-sign-on/index.md#the-session-check)。 |

其他单点登录变量列在[单点登录](single-sign-on/index.md#settings-in-the-environment)中。

## 导入的密码 {#imported-passwords}

只有从其他系统导入账户并让用户沿用原密码时，这些设置才有意义。导入包可以携带旧的密码哈希（参见[从其他追踪系统导入](importing.md)）。另请参阅[编写密码哈希插件](password-hasher-plugins.md)。

| 变量 | 用途 / 默认值 |
|---|---|
| `LEGACY_PASSWORD_ALGORITHMS` | 允许用于登录的导入密码格式，例如 `["redmine_sha1"]`。默认 `[]`：不允许任何格式。 |
| `LEGACY_PASSWORD_HASHES_EXPIRE_AT` | 过了这个时刻，所有导入的密码都将失效，相关用户需要通过找回密码重新设置，例如 `2027-03-31T00:00:00Z`。默认未设置。 |
| `PASSWORD_HASHERS` | 额外的哈希器类，以点分路径给出，例如 `["acme_hashers.AcmeTrackerMd5"]`。 |
| `INSTALLED_PLUGINS` | 以点分路径给出的插件；插件可以提供密码哈希器。 |

## 汇率数据源 {#exchange-rate-feed}

| 变量 | 含义 |
|---|---|
| `EXCHANGE_RATE_FEED_ALLOW_PRIVATE_NETWORKS` | 允许可选的每日汇率抓取访问回环地址和私有地址，用于连接内部网络中自托管的 Frankfurter。默认 `false`：只允许公网地址。链路本地地址和云元数据地址无论如何都会被拒绝。参见[汇率](exchange-rates.md#fetch-the-ecb-rates-automatically-optional)。 |
| `EXCHANGE_RATE_FEED_ALLOW_UNRESOLVED_VIA_PROXY` | 位于代理之后时，允许抓取使用在本服务器上无法解析的数据源主机（域名只能通过代理解析）。这时无法在本机检查其地址，所以**你的代理必须执行出站规则**，限制对私有地址段和链路本地地址段的访问。默认 `false`：拒绝这样的主机。 |

抓取功能本身由管理员在 **管理 → 汇率** 中开启；它遵循 `HTTPS_PROXY` 和 `NO_PROXY`。

## 语义搜索模型 {#semantic-search-model}

混合搜索和语义搜索按语义匹配，这需要一个嵌入模型。Specivo 在你自己的 CPU 上运行 `multilingual-e5-small`（约 487 MB，384 维向量，支持约 100 种语言）。它不包含在 Docker 镜像中，也不会自动下载。你需要在部署栈运行时手动下载一次：

```bash
docker compose exec api python -m specivo.cli.download_model   # or: make download-model
```

模型保存到 `SPECIVO_DATA_DIR/models`，每个文件都会对照已发布的校验和进行校验。参见[语义搜索与向量嵌入](semantic-search.md#turn-it-on)。

没有专门的开关来启用它：模型文件位于 `SPECIVO_DATA_DIR/models` 中时，它就处于启用状态。没有模型文件时，关键词搜索和其他所有功能正常工作，混合搜索的行为与关键词搜索相同。只支持这个内置的本地模型：不支持托管的嵌入服务提供商，没有自带密钥（BYOK）选项，也无法切换到其他模型（参见[更换模型](semantic-search.md#changing-the-model)）。

| 变量 | 用途 / 默认值 |
|---|---|
| `EMBEDDING_ONNX_THREADS` | 模型可使用的 CPU 线程数。默认 `2`；`0` 表示使用所有核心。 |
| `EMBEDDING_WORKER_CONCURRENCY` | `celery-embeddings` 容器中的进程数。默认 `1`；每个进程各自加载一份模型。 |
| `EMBEDDING_QUEUE` | 嵌入任务使用的 Celery 队列。默认 `embeddings`，由 `celery-embeddings` 读取；设为 `celery` 则改由 `celery-worker` 运行这些任务。 |
| `SEARCH_INDEX_COMMENTS` | 为评论建立搜索索引。默认 `true`。 |
| `SEARCH_MIN_COMMENT_LENGTH` | 短于这个字符数的评论不建立索引。默认 `20`。 |
| `SEARCH_EXCLUDE_BOT_COMMENTS` | 跳过通过 API 密钥或由服务账户发表的评论。默认 `true`。 |
| `SEARCH_HNSW_EF_SEARCH` | pgvector 每次向量索引扫描的候选列表大小（`hnsw.ef_search`，10 到 1000）。值越大，越能可靠地找到真正最接近的匹配，但会稍慢一些。默认 `100`。 |
| `SEARCH_SEMANTIC_OVERFETCH` | 每需要一条结果，从向量索引中读取多少个最近的分块，之后再剔除读者无权查看的结果（1 到 50）。默认 `4`。参见[向量索引](semantic-search.md#vector-index)。 |
| `SEARCH_SEMANTIC_MIN_SIMILARITY` | 分块被算作语义匹配所需的最低余弦相似度（-1 到 1）；在混合搜索中，它只作用于仅凭语义找到的匹配。默认未设置，此时使用模型自身的最低值（`multilingual-e5-small` 为 `0.82`）；`-1` 表示关闭。参见[最低相似度](semantic-search.md#minimum-similarity)。 |

关于它的用途、现有内容如何建立索引、如何检查它是否正常工作以及故障排查，参见[语义搜索与向量嵌入](semantic-search.md)。离线主机的做法参见[离线部署](air-gapped.md#semantic-search-offline)。
