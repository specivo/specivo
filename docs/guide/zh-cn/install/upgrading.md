---
description: 升级 Specivo 只需修改 SPECIVO_VERSION、拉取镜像并重启，数据库迁移会自动执行。升级前务必备份，出问题时固定回上一个版本标签即可回滚。
---

# 升级 {#upgrading}

升级 Specivo 就是换用更新的 `specivo/specivo` 镜像。容器的入口脚本会在启动时应用所有新的数据库迁移，所以一次升级通常只需要两条命令。

!!! warning "每次升级前都要备份"
    迁移可能修改数据库结构，而且不一定可逆。拉取新镜像**之前**，先导出数据库并备份 `SPECIVO_DATA_DIR`。参见[备份与恢复](backup-restore.md)。一旦出了问题，这份备份就是你的退路。

## 1. 选择目标版本 {#1-choose-the-target-version}

在 `.env` 中固定要升级到的版本，让每次升级都是有意为之：

```bash
# .env
SPECIVO_VERSION=0.1.11
```

`SPECIVO_VERSION=latest` 总是拉取最新发布的镜像。试用时这样没问题，但对于正式依赖的部署，请固定一个明确的标签，这样你才清楚当前运行的到底是哪个版本。

## 2. 拉取并重启 {#2-pull-and-restart}

```bash
docker compose pull
docker compose stop api celery-worker celery-embeddings celery-media celery-beat
docker compose up -d
```

`pull` 拉取新镜像；`stop` 停止应用容器，确保一次性的 `init-data` 服务准备数据目录时没有任何应用容器在运行；`up -d` 重新创建容器。启动时，入口脚本会等待数据库就绪并自动应用所有新迁移，不需要你自己执行迁移步骤。

查看 API 日志，确认启动正常：

```bash
docker compose logs -f api
```

`api` 服务报告健康后，升级就完成了。

## 回滚 {#rolling-back}

如果新版本运行异常，把版本固定回上一个标签并重启即可回滚：

```bash
# .env
SPECIVO_VERSION=0.1.10      # the version you were on before

docker compose pull
docker compose up -d
```

!!! danger "数据库结构迁移后可能必须恢复备份"
    如果失败的升级已经应用了迁移，数据库结构可能比旧镜像更新，仅靠回滚是不够的。这时需要先恢复升级前导出的数据库和备份的 `SPECIVO_DATA_DIR`，再启动旧镜像。升级前必须备份，原因就在这里。

## 建议 {#tips}

- 在生产环境中每次只升级一个次版本，不要一次跨越多个版本。
- 拉取镜像前，先阅读目标版本的发布说明。
- 升级后做一次简单的冒烟测试：登录，打开一个工作项（Issue），执行一次搜索。

## 升级 PostgreSQL {#upgrading-postgresql}

每个 Specivo 版本都支持 PostgreSQL 的当前大版本和上一个大版本；只有在本页说明中明确写出的版本里，才会停止支持某个大版本。新版本可能把内置数据库的默认值改为更新的大版本；在升级数据库之前，你可以在 `.env` 中加一行配置，继续使用上一个大版本。

| PostgreSQL | 状态 |
|---|---|
| 18、19 | 已测试并受支持。内置默认版本为 19（自 0.17.0 起）。 |
| 低于 18 | 自 0.19.0 起不再支持，Specivo 会拒绝启动。 |

本节讲的是**内置**数据库（`db` 服务）。如果使用[自己的数据库](configuration.md#external-database-and-redis)，请用数据库提供方的工具升级，然后按[升级外部数据库](configuration.md#upgrading-an-external-database)中的说明检查数据库，并重建一次搜索索引。

### 为什么需要脚本 {#why-a-script}

数据库镜像把每个大版本的文件放在数据目录下各自的子目录中（`<SPECIVO_DATA_DIR>/postgresql/18`、`.../19`）。新的大版本无法读取旧版本的文件，所以数据必须先导出再恢复。如果只修改 `SPECIVO_PG_IMAGE`，数据库会拒绝启动，应用无法运行，`db` 的日志会显示：

```text
Specivo: this image runs PostgreSQL 19, but the data directory holds: /var/lib/postgresql/18/docker (PostgreSQL 18)
  Starting would create an empty database, so the database does not start.
```

把 `SPECIVO_PG_IMAGE` 改回原值并运行 `docker compose up -d`，就能像之前一样启动，然后再使用脚本升级。

### 开始之前 {#before-you-start}

- **备份**：和每次升级前一样（参见[备份与恢复](backup-restore.md)）。
- **目录布局**：脚本只迁移采用 PostgreSQL 18 及更高版本布局（`<SPECIVO_DATA_DIR>/postgresql/18/docker`）的数据库，Specivo 自内置 PostgreSQL 18 起一直使用这种布局。其他布局会被脚本拒绝。
- **服务器设置**不会带过去：新服务器以镜像的默认设置启动。如果你用 `ALTER SYSTEM` 改过设置（脚本会就此给出警告），或者手动编辑过 `postgresql.conf` 或 `pg_hba.conf`，升级后需要重新设置。
- **磁盘空间**：脚本要求同一块磁盘上的可用空间约为 `<SPECIVO_DATA_DIR>/postgresql/18` 大小的两倍，再加 512 MB：一份用于导出文件，一份用于新数据库。脚本在做任何改动之前会先检查这一点。
- **停机时间**：从开始导出到 Specivo 在新数据库上运行，这段时间 Specivo 处于离线状态。小型实例不到 1 分钟（我们测试时，75 MB 的数据库用了 31 秒）；数据库越大，耗时越长。搜索索引在最后重建，此时 Specivo 已经恢复运行。

### 执行升级 {#run-the-upgrade}

0.18.0 之前版本的离线包不包含 `scripts/pg-upgrade.sh`。如果你的离线包更旧，可以从仓库克隆中对应版本的标签取出脚本（以 0.17.0 为例：`git show v0.17.0:scripts/pg-upgrade.sh > scripts/pg-upgrade.sh && chmod +x scripts/pg-upgrade.sh`），或者使用 0.18.0 及之后版本的离线包，其中已包含该脚本。

在 Specivo 目录（即包含 `docker-compose.yml` 和 `.env` 的目录）下，保持服务栈运行在旧的大版本上，执行：

```bash
scripts/pg-upgrade.sh pgvector/pgvector:pg19
```

脚本会先请你确认（加 `--yes` 可跳过询问），然后：

1. 检查新的大版本确实更新、该版本的数据库尚不存在，并检查可用磁盘空间。
2. 停止应用容器（`nginx`、`api` 和各个 Celery worker），保持 `db` 运行。
3. 把角色和数据库导出（`pg_dump`，自定义格式）到 `<SPECIVO_DATA_DIR>/postgresql/pg-upgrade`。
4. 在旧版本旁边启动新的大版本，把导出文件恢复进去，并运行 `ANALYZE`。
5. 比较新旧数据库中每张表的行数和数据库迁移修订号，并对新数据库运行[数据库检查](configuration.md#database-check)。只要有任何差异，脚本就会在切换之前停止。
6. 把新数据库移到正式位置（`<SPECIVO_DATA_DIR>/postgresql/19`），在 `.env` 中设置 `SPECIVO_PG_IMAGE`（原文件保留为 `.env.before-pg-upgrade`），启动 Specivo 并重建搜索索引。

PostgreSQL 19 对部分单词的词干提取结果与 18 不同（例如英文中的 *organization* 和 *biologist*），而恢复出来的搜索索引里仍是 18 的词干，所以脚本要重建索引。如果最后这一步失败，重新运行脚本，或者手动重建：在 **管理 → 设置** 下点击 **立即重建索引**，或运行 `docker compose exec api python -m specivo.cli.reindex_fts`。

如果脚本在切换之前报错停止，旧数据库保持原样：排除原因后重新运行脚本（它会从新的导出重新开始），或者用 `docker compose up -d` 在旧数据库上启动 Specivo。如果脚本在切换之后停止，重新运行即可：它会先确认旧数据库在此期间没有变化，然后完成剩余步骤。

### 回滚 {#roll-back}

脚本只读取旧数据库，并把它的目录留在原处。要退回旧版本：

```bash
docker compose stop nginx api celery-worker celery-embeddings celery-beat
# .env
SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
docker compose up -d
```

升级之后写入 Specivo 的内容不在旧数据库里。一旦回滚并继续使用 Specivo，新数据库就过时了：`db` 服务会拒绝启动它，脚本也会拒绝复用它。再次升级之前，先把它移走，例如把 `<SPECIVO_DATA_DIR>/postgresql/19/docker` 重命名为 `docker.old`（需要 root 权限）。

### 释放空间 {#free-the-space}

Specivo 在新的大版本上稳定运行一段时间后，可以删除旧版本的目录和导出文件（这些文件属于数据库容器的用户，所以需要 root 权限）：

```bash
sudo rm -rf <SPECIVO_DATA_DIR>/postgresql/18 <SPECIVO_DATA_DIR>/postgresql/pg-upgrade
```

删除之后，除了你的备份，就没有别的退路了。

## 升级到 0.22.0 {#upgrading-to-0220}

### 来自其他站点的图片会被拦截 {#images-from-other-sites-are-blocked}

存放在其他站点上的 Markdown 图片不再加载。读者看到的是指向图片的链接，浏览器因此不会访问那个站点。Content-Security-Policy 原本就拒绝这些图片，所以它们之前显示为损坏的图片。要显示来自可信站点的图片，请在 **管理 → 设置 → 外部图片** 下列出这些站点（参见[外部图片](external-images.md)）。

### 来自其他站点的图片可以复制到 Specivo（迁移 `0229`） {#images-from-other-sites-can-be-copied-into-specivo-migration-0229}

外部图片设置新增了第三种模式 **复制到 Specivo**：worker 把每张图片下载一次，页面显示这份副本。迁移 `0229` 添加存放副本的表，随常规升级一起执行。在管理员选择该模式之前，一切保持不变。所有副本的总大小受 `EXTERNAL_IMAGE_COPY_QUOTA_MB`（默认 1024）限制，`EXTERNAL_IMAGE_COPY_BATCH`（默认 10）决定每分钟下载多少张。升级时照常重启 `celery-beat`。

### 查看他人私有工作项的权限（迁移 `0231`） {#permission-to-see-other-peoples-private-issues-migration-0231}

新增的项目权限 **查看他人的私有工作项** 允许某个角色的成员查看不属于自己的私有工作项，前提是该角色可以看到全部工作项。如果内置的 Manager（管理者）角色的权限是逐项列出的，迁移 `0231` 会为它加上这项权限；其他逐项列出权限的角色都不会获得它。

所有拥有 **完全访问** 的角色也都具备这项权限，因为这类角色拥有全部权限，并不限于 Manager：升级后，每个完全访问角色的成员都能看到他人的私有工作项；AI 智能体（AI agent）和内置 Git 账户如果拥有这样的角色，也同样能看到（合并自动化永远不会移动私有工作项，无论 Git 账户是什么角色）。迁移会在日志中记录 Manager 以外的完全访问角色，以及拥有这类角色的服务账户。你也可以自己查询：

```sql
SELECT name FROM roles WHERE permissions ? '*';
```

如果不想让某个完全访问角色看到私有工作项，在 **管理 → 角色** 中打开该角色的页面，取消勾选 **完全访问**，再逐项勾选它需要的权限，**查看他人的私有工作项** 保持不勾选。要把这项权限授予其他角色，在 **工作项** 下勾选它（参见[角色](roles.md#permissions)）。

### 仓库投递会重试（迁移 `0232`） {#repository-deliveries-are-retried-migration-0232}

所有仓库 webhook 投递（推送、拉取请求、CI 等）因临时错误失败后，现在都会重试：实际开始执行的尝试最多 5 次，各次之间依次等待 1、5、15 和 60 分钟。清扫任务每 60 秒运行一次，所以升级时要重启 `celery-beat`。状态为 `failed` 的投递即为最终失败；代码托管平台重新投递时会从头开始。仍在等待重试的投递不会被投递日志的清理任务清除。

## 升级到 0.21.0 {#upgrading-to-0210}

### 内置 nginx 读取代理设置 {#the-bundled-nginx-reads-the-proxy-settings}

内置 nginx 现在也会从 `.env` 读取 `TRUSTED_PROXIES` 和 `TRUSTED_PROXY_HOPS`，以便从 `X-Forwarded-For` 中取得客户端地址（参见[代理之后的客户端地址](configuration.md#client-addresses-behind-a-proxy)）。如果 nginx 前面还有你自己的外层代理，也要把它列入 `TRUSTED_PROXIES`。`/health/` 路由现在会检查客户端地址，因此经由外层代理访问它的可用性监控会被以 `403` 拒绝，除非它的地址已被放行（见上面的代理设置）。

### ffprobe 在沙箱中运行 {#ffprobe-runs-in-a-sandbox}

`celery-media` 现在在 `prlimit`、Landlock 和 seccomp 的限制下运行每个 ffprobe，并且只把要探测的那个录制文件交给它（参见[录制文件元数据](configuration.md#recording-metadata)）。在启用了 Landlock 的 Linux 5.13 或更高版本上使用内置的 `-media` 镜像，无需任何操作。自行管理的媒体 worker 需要 ffprobe 6.0 或更高版本、`prlimit`（util-linux）和 libseccomp。升级后，`docker compose logs celery-media` 应显示 "ffprobe runs sandboxed"。如果显示 "ffprobe cannot be sandboxed here"，探测会被拒绝（`sandbox_unavailable`），直到主机更新为止；录制文件仍可上传和播放，并由常规重试再次探测（最多 5 次，每次间隔 6 小时）。

### 重新上传曾使 ffprobe 崩溃的文件，仍然只能下载（迁移 `0177`） {#re-uploaded-files-that-crashed-ffprobe-stay-download-only-migration-0177}

如果上传文件的字节内容与某个探测时使 ffprobe 崩溃的录制文件相同，或与某个被限定为仅可下载的录制文件相同，那么它从一开始就只能下载，在任何项目中都是如此（参见[无法读取的上传文件会被删除](configuration.md#rejected-recordings)）。迁移 `0177` 在会议录制文件的内容哈希上添加一个部分索引，以并发方式构建；无需任何操作。

### 并发的录制文件上传改由 Specivo 在登录之后限制 {#concurrent-recording-uploads-are-capped-by-specivo-after-sign-in}

实例范围内同时进行的录制文件上传数上限，从内置 nginx 移到了 Specivo 中：`MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL`（默认 20，`0` 表示关闭）只统计已通过认证且被允许的上传，因此没有有效凭据的请求再也不能占满所有上传名额。超出上限的上传会收到 `429` `media_uploads_busy`，并带有 `Retry-After: 30`。每用户上限 `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS` 现在把智能体的上传计入它所代表的那个人，播放此前已是如此。内置 nginx 的实例范围上传上限从 20 提高到 200，继续作为兜底。无需任何操作；如果你在自己的 `nginx/default.conf` 副本中调高过 nginx 的上限，请改为设置这个新选项（参见[会议录制文件](configuration.md#meeting-recordings)）。

### 日历订阅：独立开关，并随账户凭据一起吊销 {#calendar-feeds-their-own-switch-and-revoked-with-the-accounts-credentials}

`calendar_feeds_enabled` 现在只能通过 `PATCH /api/v1/admin/settings/calendar-feeds/`（`{"enabled": false}`）或 **管理**、**设置** 中的 **日历订阅** 卡片修改；每次修改都会记入审计。通用的 `PATCH /api/v1/admin/settings/` 会以 422 `setting_managed_elsewhere` 拒绝这个键：请更新在那里设置它的脚本。当前值会保留。此外，以下操作现在也会吊销订阅：管理员重置密码、强制修改密码、通过“忘记密码”邮件链接重置密码、修改邮箱地址、旧式密码过期、“在所有设备上退出登录”、停用账户，以及身份提供商（IdP）取消配置账户。管理员可以吊销某个人的全部订阅，也可以让某个人在所有设备上退出登录（所有会话和订阅，`POST /api/v1/admin/users/{id}/sign-out-everywhere/`；参见[日历订阅](configuration.md#calendar-feeds)）。升级前已停用账户的订阅和之前一样返回 404，并在这类账户重新启用时被吊销。无需任何操作。

### 仅限会话的操作需要重新登录 {#session-only-actions-need-a-fresh-sign-in}

只允许真人在浏览器中执行的操作，现在要求使用浏览器自己的会话。这些操作包括：仅限会话的管理操作（单点登录（SSO）设置、重置密码、创建带密码的账户、解锁和重新启用账户、为其他用户创建密钥和 Hermes 接收器密钥、开启日历订阅、吊销某个人的订阅），遮蔽、清除和撤销遮蔽转录稿文本，读取被遮蔽的文本，以个人身份确认链接，创建或轮换自己的日历订阅，以及关联 SSO 账户或在那里重新登录以修改邮箱。在这些操作上，登录令牌会被以 403 `api_key_not_allowed` 拒绝，无论它是通过 `Authorization: Bearer` 发送的，还是作为会话 cookie 发送的。升级前建立的浏览器会话在这些操作上同样会被拒绝：重新登录一次即可。

### 遮蔽时列出包含被复制文字的工作项（迁移 `0179`） {#redactions-list-the-issues-that-hold-copied-words-migration-0179}

由会议段落创建的工作项现在会记录它包含或可能包含这些段落的文字；遮蔽某个段落时，会列出仍包含这些文字的工作项（参见[包含文字副本的工作项和决策](../projects/meeting-review.md#issues-and-decisions-that-hold-a-copy-of-the-words)）。在已有遮蔽的会议中，新建的工作项只得到指向段落的链接，不会包含文字。早期版本没有记录引文是否被复制，因此迁移 `0179`（新表 `passage_quote_copies`）把升级前由段落创建的每个工作项都标记为“可能包含这些词语”：该会议的每次遮蔽都会列出它们。如果某个工作项与段落的链接在升级前已被移除，它就没有记录，也不会被列出；遮蔽这类会议时，请自行检查这些工作项。除此之外无需任何操作。

### 遮蔽时也列出决策和由行动项创建的工作项（迁移 `0180`） {#redactions-also-list-decisions-and-issues-made-from-action-items-migration-0180}

遮蔽现在还会列出来源是该会议某个选区或段落的决策，以及由该会议行动项创建的工作项（参见[包含文字副本的工作项和决策](../projects/meeting-review.md#issues-and-decisions-that-hold-a-copy-of-the-words)）。迁移 `0180` 为 `passage_quote_copies` 添加 `decision_id`，并把所有以会议摘录为来源的现有决策，以及所有由行动项创建的工作项，记录为“可能包含这些词语”。如果某个决策的段落在升级前已被删除，它的摘录已经丢失，不会被列出。在 REST 响应中，`quote_copies` 新增 `decisions` 列表，每个条目新增 `kind`（`issue` 或 `decision`）；`hidden_count` 同时统计两者。无需任何操作。

### 转录稿导入：用两项确认取代 `force` {#transcript-import-two-confirmations-instead-of-force}

转录稿导入不再接受 `force`。现在由两个标志分别确认导入的两种后果，二者互不包含：`force_links` 允许替换操作移除当前段落上的链接、决策和行动项；`force_redactions` 允许向含有遮蔽的转录稿导入时恢复文件中的文本，包括被隐藏的文字。这适用于 REST 上传（`POST /api/v1/projects/{key}/meetings/{n}/transcript/`，表单字段或 JSON 字段均可）和 MCP 工具 `specivo_import_transcript`。导入时如果缺少必需的标志，会返回 `409` `transcript_has_links` 或 `transcript_has_redactions`；两个都缺少时返回 `transcript_needs_confirmation`；`details.confirmations` 列出每个 `code` 及用于确认它的 `flag`。仍然发送 `force` 的 REST 请求会被以 `422` 拒绝（字段 `force`）。审计事件 `meeting_transcript_imported` 记录的是 `force_links` 和 `force_redactions`，不再是 `force`。请更新发送 `force` 的脚本和智能体；除此之外无需任何操作。

### 三种头像颜色略微加深（迁移 `0200`） {#three-avatar-colours-are-a-little-darker-migration-0200}

`#5B8C5A`、`#B85C4A` 和 `#6B7B8D` 上的姓名首字母对比度一直低于 4.5:1，因此默认头像调色板改用 `#4F7D4E`、`#B65947` 和 `#5F6F80`。迁移 `0200` 会替换 `avatar_color_palette` 设置中以及每个人所选头像颜色中的旧值；其他颜色保持不变。无需任何操作。

### 已记住的发言人保留首次出现时的标签写法（迁移 `0201`） {#remembered-speakers-keep-the-label-as-first-heard-migration-0201}

会议系列现在会按最初的写法（"Team Lead"）保存每个已记住的发言人标签，同时保存匹配时使用的小写形式。迁移 `0201` 添加这一列，并用小写标签填充升级前已记住的发言人：它们原本的大小写无法恢复。要让某个标签按原样显示，请在系列页面上忘记它，然后重新映射。系列的响应（REST）新增 `hidden_topics`，即调用方看不到的常设议题数量。无需任何操作。

### 会议的语音任务（迁移 `0205`） {#speech-jobs-for-meetings-migration-0205}

项目可以把会议录制文件发送到已连接的语音服务，以获得转录稿或用于播放的副本（参见[使用语音服务转录或转换](../projects/meetings.md#transcribe-or-convert-with-the-speech-service)）。迁移 `0205` 添加 `speech_jobs` 表和可为空的列 `meetings.media_original_attachment_id`；现有会议保留各自的录制文件。每个项目的 `speech` 设置初始为关闭，所以在项目主动开启之前不会发送任何内容。处于 webhook 模式、但密钥没有 `webhooks` 作用域的连接，现在会被保存并改用轮询，不再被拒绝。无需任何操作。

### 向含有遮蔽的转录稿导入，需要管理员在浏览器中操作 {#importing-into-a-transcript-with-redactions-needs-an-administrator-in-the-browser}

向含有遮蔽的会议导入，无论是替换转录稿还是在其后追加，现在都需要实例管理员在浏览器中登录后操作，与撤销遮蔽的要求相同。API 密钥、智能体或登录令牌无论带什么标志，都会收到 `403` `transcript_redactions_forbidden`，被拒绝的尝试会以 `meeting_transcript_import_refused` 记入安全审计日志（参见[导入转录稿](../projects/meetings.md#importing-a-transcript)）。会议在替换或清除之后仍保持遮蔽状态，直到每一处遮蔽都被撤销。向这类会议导入的脚本和智能体需要改由人来操作；除此之外无需任何操作。

### 语音服务连接、会议提议和撤销遮蔽（迁移 `0178`、`0203`、`0204`） {#speech-service-connection-meeting-proposals-and-undoing-redactions-migrations-0178-0203-0204}

迁移 `0203` 添加空表 `speech_connection`；没有语音服务的实例行为与之前相同（参见[语音服务连接](../integrations/speech-service.md)）。迁移 `0204` 添加 `meeting_proposals` 表，并在 `meetings` 上添加四列，用于记录是谁通过被接受的提议写下了摘要：智能体提议摘要、决策、行动项和链接，由人在 **摘要与成果** 标签页中接受（参见[审阅提议](../projects/meetings.md#reviewing-proposals)）。迁移 `0178` 让转录稿历史记录能够记下管理员撤销遮蔽的操作。无需任何操作。

## 升级到 0.20.0 {#upgrading-to-0200}

迁移完成后，对于使用关键词建议的项目，每晚的链接建议清扫任务会为现有内容构建关键词画像。

### 跨项目的链接建议 {#link-suggestions-across-projects}

升级后，跨项目建议保持关闭。如果想使用，请在升级后启用实例级设置，并让两个项目都选择加入。参见[跨项目建议](../wiki/history-linking.md#suggestions-across-projects)。

### 媒体 worker 有了自己的镜像 {#the-media-worker-has-its-own-image}

拉取并重启之前，先用 0.20.0 版本的文件更新 `docker-compose.yml`。API 和通用 worker 仍使用 `SPECIVO_VERSION` 选定的镜像。`celery-media` 服务拉取的是在对应标签后加上 `-media` 的镜像，例如 `specivo/specivo:0.20.0-media`。两个标签都发布到 Docker Hub 和 GHCR。媒体镜像包含 `ffprobe`。

如果你维护自定义的 Compose 文件，请更新 `celery-media` 的镜像，并保留它的媒体网络、只读挂载和 Valkey ACL 设置。如果你镜像了这些镜像，请把两个标签都复制到自己的镜像仓库。如果媒体镜像的名称不同，或者你想固定它的摘要（digest），请设置 `SPECIVO_MEDIA_IMAGE`。

回滚到 0.20.0 之前的版本时，使用该版本的 Compose 文件。如果保留新的 Compose 文件，请把 `SPECIVO_MEDIA_IMAGE` 指向旧的共用镜像，例如 `specivo/specivo:0.19.0`。

### 按客户端地址限制 MCP 连接数 {#mcp-connections-per-client-address}

使用随版本发布的新 `nginx/default.conf`。它在 `/mcp/` 上添加了 `limit_conn_zone specivo_mcp` 和 `limit_conn specivo_mcp 64`：一个客户端地址最多可保持 64 个打开的 MCP 连接，超出后 nginx 返回 HTTP 429。一个智能体占用一个事件流，外加每个正在运行的工具调用一个连接，所以普通智能体不会达到这个上限。如果你用自己的文件替换了它，或者 Specivo 前面还有别的代理，请参见 [Specivo 前面的代理](configuration.md#proxies-in-front-of-specivo)：如果代理不传递客户端地址，所有客户端就共用一个地址，也共用这一个上限。

- **需要做什么**：使用新的 `nginx/default.conf`（或把这两行加到你自己的副本中），然后运行 `docker compose restart nginx` 让 nginx 读取它。

### `KILL_TOKEN` 已移除（迁移 `0161`） {#kill_token-is-gone-migration-0161}

紧急停止开关从未真正启用过：它的 API 没有挂载，所以 `KILL_TOKEN` 不起任何作用。0.20.0 移除了这个设置、未使用的代码及其两张空表（`kill_events`、`kill_trigger_configs`）。要停止某个智能体，请停用它的账户，或吊销它的 API 密钥和凭据，并关闭它的 Hermes 接收器。

- **需要做什么**：如果 `.env` 中有 `KILL_TOKEN=` 这一行，请删除。留在那里的值会被忽略，不会阻止升级。

### MCP 工具：参数重命名，返回内容更短 {#mcp-tools-renamed-parameters-and-shorter-answers}

用于指定对象的参数现在遵循统一的命名方式：`ref` 表示任意类型的对象，`issue_ref` 表示工作项，`other_ref` 表示成对关系中的另一端。旧名称已移除（没有别名）：

| 工具 | 旧参数 | 新参数 |
|---|---|---|
| `specivo_add_relation` | `issue_to_key` | `other_ref` |
| `specivo_metadata` | `target_ref` | `ref` |
| `specivo_tag` | `target_ref` | `ref` |
| `specivo_dismiss_finding` | `subject_ref` | `ref` |
| `specivo_decisions` | `target_ref`（link、unlink） | `other_ref` |
| `specivo_decisions` | `item_ref`（列表筛选） | `ref` |
| `specivo_link_passage` | `target_ref` | `other_ref` |

REST API 保留原有字段名（`POST /api/v1/issues/{key}/relations/` 上的 `issue_to_key`）。

工具输出的内容也有变化：

- `specivo_show_issue` 和 `specivo_read_wiki` 不再输出 `Lock version:`（没有哪个工作项或维基（Wiki）工具需要智能体提供它）。`Created:` 和 `Updated:` 的格式为 `2026-12-20 17:25 Asia/Bangkok`：精确到分钟，采用密钥所有者的时区，并写明时区名称。
- 它们的 `Links to:`、`Linked from:`、`Related:` 和 `Decisions:` 行最多列出 8 项，标题截断到 60 个字符，之后是 `+N more: specivo_get_links`。
- `Possibly related (suggested, not linked):` 最多列出 3 项，不带分数；使用 `metadata_only=true` 时省略这一行。分数可通过 `specivo_get_links(ref, include_suggestions=true)` 获取。
- `tools/list` 中的工具描述不再以 `Details: specivo_setup_guide(tool=...)` 结尾。
- `specivo_setup_guide()` 的大小从 57 KB 降到约 15 KB：包含概念、工具集和工作流。每个工具的细节在该工具的完整帮助中（`specivo_setup_guide(tool="<name>")`）。

- **需要做什么**：更新用旧名称调用这些工具的智能体技能、提示词和脚本。使用旧参数名或未知参数名的调用会失败，并返回该工具的参数列表，智能体可以据此自行纠正。

### 外部 PostgreSQL 15 至 17（迁移 `0163`） {#external-postgresql-15-to-17-migration-0163}

外部 PostgreSQL 15–17 又可以启动 Specivo 了。如果要从 0.18.0 直接升级，请先[备份](backup-restore.md)并停止整个 Specivo 服务栈，再让 0.20.0 镜像连接你现有的、受支持的外部数据库启动。镜像会应用中间的所有迁移。这些迁移所需的其他准备工作见 [0.19.0 升级步骤](#upgrade-steps-0190)。直接升级到 0.20.0 时，服务器可以是 PostgreSQL 15 或更高版本。

如果要把 0.19.0 的数据库迁到 PostgreSQL 15 或 16，请先在原服务器上把 Specivo 升级到 0.20.0，再导出数据。迁移 `0163` 会替换一个 AI 使用约束，该约束原来的表达式需要 PostgreSQL 17 或更高版本。跨越该迁移的降级需要 PostgreSQL 17 或更高版本。[数据库检查](configuration.md#database-check)会显示服务器版本、扩展检查结果，以及针对持续测试范围之外的大版本的警告。

### 审计事件获得事件 ID（迁移 `0166`） {#audit-events-get-an-event-id-migration-0166}

每条安全审计记录都会获得稳定的 `event_id` 和 `schema_version`，供新的[导出订阅源](audit-log.md#export-feed)使用。迁移会填充已有的行，因此会在一个事务中把整个审计日志重写一遍：每百万行约需 1 分钟。迁移结束之前审计日志处于锁定状态（请求会等待，所以请照常在停止服务栈的情况下升级），并且需要**大约等于整个审计日志及其索引大小的可用磁盘空间**，之后由 autovacuum 释放。升级前先查看大小：

```bash
docker compose exec db psql -U specivo -d specivo -c \
  "SELECT pg_size_pretty(sum(pg_total_relation_size(inhrelid))) FROM pg_inherits WHERE inhparent = 'security_audit_logs'::regclass"
```

如果磁盘空间不足，可以在升级前调低 `AUDIT_LOG_RETENTION_MONTHS`，让每日任务删掉较早的月份，或者扩容。

### 维护任务记录发起人（迁移 `0167`） {#maintenance-runs-record-who-started-them-migration-0167}

搜索索引重建、链接图重建和向量嵌入回填现在会记录是谁发起了当前这次运行（[任务记录](configuration.md#maintenance-jobs)中的 `requested_by_id`、`run_options`），请求重建索引或重建链接图时会向审计日志写入 `maintenance_run_requested`。审计日志自身的保留任务会为它删除的每个月份以及反复出现的失败各写一行（参见[保留期](audit-log.md#retention)）。升级前的运行记录没有发起人。无需手动操作。

### AI 使用数据的存储（迁移 `0168`） {#ai-usage-storage-migration-0168}

迁移 `0168` 把现有的 AI 使用数据复制到按月划分的数据库分区中。使用历史较多的部署，请为复制和索引构建留出时间。迁移会对使用表及引用它的表持有排他锁。如果 30 秒内无法获得某个锁，它会指出是哪张表，你可以在空闲的维护窗口重试。请为两份数据以及数据库预写日志（WAL）预留磁盘空间。降级会把这些行复制回一张表，并获取同样的锁。

### 更换嵌入模型（迁移 `0169`） {#replacing-the-embedding-model-migration-0169}

嵌入模型现在有了状态（`building`、`active`、`retired`）和模型文件的指纹，新模型可以在当前模型旁边构建，然后一步切换过去（参见[更换模型](semantic-search.md#changing-the-model)）。迁移把默认模型设为 `active`，把其他已注册的模型设为 `retired`（不带退役日期，因此自动删除不会动它；不需要的话请自行删除）。worker 启动时会填入当前活动模型的指纹。未使用的 `project_embedding_configs` 表被删除。

- **已重命名**：删除模型现在称为 drop。它的状态接口从 `.../embedding-models/{id}/retire/status/` 移到了 `.../{id}/drop/status/`，模型列表中显示的是 `dropping`，不再是 `retiring`，任务名为 `embedding_model_drop`，审计事件为 `embedding_model_drop_requested`、`embedding_model_dropped`、`embedding_model_drop_failed`。`embedding_model_retired` 现在表示模型被替换；旧的记录保留原来的含义。
- **已移除**：`backfill_embeddings` 的 `--reembed` 和后台回填的 `?reembed=true`。要使用新的模型文件，请把它们注册为新模型，不要覆盖旧文件；已注册模型下的文件如有改动会被拒绝（`embedding_model_files_changed`）。
- **新增设置**：`EMBEDDING_RETIRED_DROP_AFTER_DAYS`（默认 `7`）。
- **需要做什么**：升级本身无需任何操作。调用 `retire/status/` 或传递 `reembed` 的脚本需要改用新名称。

### 搜索曝光（迁移 `0171`） {#search-impressions-migration-0171}

已登录的人和智能体执行搜索时，现在会保存返回结果的 ID、排名和分数，用于离线比较嵌入模型（`make eval-search`）；参见[搜索曝光](../projects/index.md#search-impressions)。迁移添加空表 `search_impressions`。

- **新增设置**：`SEARCH_IMPRESSIONS_ENABLED`（默认 `true`）和 `SEARCH_IMPRESSION_RETENTION_DAYS`（默认 `90`）。
- **新增项目设置**：`search_impressions`。公开项目默认保存曝光记录，除非设为 `false`；私有项目在设为 `true` 之前不保存。
- **需要做什么**：要在私有项目中收集曝光记录，由项目管理者在登录状态下设置 `PATCH /api/v1/projects/{key}/ {"search_impressions": true}`。要完全不保存，设置 `SEARCH_IMPRESSIONS_ENABLED=false`。

### 智能体证据链（迁移 `0172`） {#agent-evidence-trail-migration-0172}

历史条目、维基版本和工作项现在会记录它们是在哪个代理会话中写入的，读者因此可以打开[智能体在写入之前搜索和阅读过的内容](../ai-agents/capabilities.md#how-this-was-written-the-evidence-trail)。迁移为 `journals`、`wiki_contents` 和 `issues` 添加可为空的 `agent_session_id` 列，并为 `wiki_contents` 添加 `on_behalf_of_id`（智能体是为谁写下这个版本的）；它不重写任何行，瞬间即可完成。

- **需要做什么**：无需任何操作。升级前的写入没有证据链。证据链能回溯的最长时间，取 `SEARCH_IMPRESSION_RETENTION_DAYS` 和 `AUDIT_LOG_RETENTION_MONTHS` 中较短的那个。

### 链接图日期（迁移 `0174`） {#link-graph-dates-migration-0174}

启动时会为现有的文本链接补上日期，取自工作项的创建日期、评论日期或维基页面最早的记录日期。这样，按日期范围读取时就能包含较早导入或恢复的文本中的链接。当前文本中的链接使用来源日期；已被移除的历史链接仍然不会出现。

链接图较大的实例请安排维护窗口：迁移 `0174` 会在链接表的排他锁下重写每一条已存储的文本链接，因此链接的读写都要等到它结束（即停机）。耗时和预写日志空间取决于这些链接的数量。如果 30 秒内无法获得锁，它会给出提示，你可以在空闲的维护窗口重试。降级会恢复这些链接原来的写入日期，并获取同样的锁。

### 链接建议记录两端的项目（迁移 `0176`） {#link-suggestions-record-both-projects-migration-0176}

为了支持[跨项目的链接建议](#link-suggestions-across-projects)，每条已存储的建议现在会记录两端各自所属的项目。迁移 `0176` 添加这一列，用一条 `UPDATE` 填充 `entity_suggestions` 的每一行，把它设为 `NOT NULL`，添加外键，并且不使用 `CONCURRENTLY` 构建索引。迁移运行期间该表处于锁定状态，所以建议数量很多的实例要留出几分钟时间和预写日志空间；小型实例瞬间即可完成。降级会删除跨项目建议以及允许这类建议的实例设置。

- **需要做什么**：除了留出时间，无需任何操作。每晚的计算会像之前一样补全建议。

## 升级到 0.19.0 {#upgrading-to-0190}

Specivo 0.19.0 是为大型实例打造的版本。它会执行 23 个迁移（`0138` 至 `0160`），为请求和后台任务加上时间限制，开始删除两类旧数据，并修改了少数 REST 和 MCP 的返回内容。请按顺序执行下面的步骤；步骤之后的各节逐一解释每项变更。

### 升级步骤（按顺序执行） {#upgrade-steps-0190}

**开始之前**，先做一次[备份](backup-restore.md)，并确认数据库运行的是 PostgreSQL 18 或更高版本：0.19.0 在更旧的服务器上会拒绝启动（参见 [PostgreSQL 最低要求为 18](#postgresql-18-is-the-minimum-migration-0156)）。内置的 `db` 服务已经运行 PostgreSQL 19。

1. **启动新版本之前，先停止整个服务栈。**新旧版本对评论、子工作项树和代理会话加锁时使用的键不同，所以两者绝不能同时运行。停止所有服务，固定新版本并拉取：

    ```bash
    docker compose down
    # .env
    SPECIVO_VERSION=0.19.0
    docker compose pull
    ```

2. **启动，并等待迁移 `0138` 至 `0160` 执行完毕。**`api` 容器在启动时执行这些迁移：

    ```bash
    docker compose up -d
    docker compose logs -f api
    ```

    有几个迁移会锁住某张表，直到整个升级提交为止：在此期间审计日志、搜索、链接图和 AI 使用都要等待。请把升级安排在空闲时段；下面各节给出了每百万行所需的时间。迁移 `0155` 和 `0156` 等待审计日志的锁最多 10 秒。如果有长事务持有该锁，迁移会停止并给出相应提示，`api` 不会启动。在并发构建索引时中断的升级，也用同样的办法完成。等该事务结束后，重新启动 `api`；它会执行剩余的迁移：

    ```bash
    docker compose restart api
    ```

    迁移 `0149` 也可能因为手动改过的 AI 使用记录而停止；它会输出修复方法（参见 [AI 支出读取每日汇总](#ai-spend-reads-a-daily-summary-migration-0149)）。

3. **调整数据库设置的规模。**内置 PostgreSQL 现在以 `small` 配置档启动，适合 2 到 4 GB 内存的主机。主机更大时，在 `.env` 中选择更大的配置档，并重新创建数据库容器。如果你用 `ALTER SYSTEM` 或挂载的 `postgresql.conf` 调优过内置数据库，请改为设置 `DB_PROFILE=none`，否则配置档会覆盖你的值：

    ```bash
    # .env
    DB_PROFILE=medium        # small, medium, large or none
    DB_SHM_SIZE=1g           # 4g with large
    docker compose up -d db
    ```

    使用[自己的数据库](configuration.md#postgresql-profiles-external)时，按数据库主机的内存选择合适的配置档，把其中的 `postgresql.conf` 配置行加进去，已有的更大的值保持不变，然后重启 PostgreSQL。接着检查 `max_connections`：

    ```bash
    docker compose exec db psql -U specivo specivo -c "SHOW max_connections"
    ```

    它必须大于 Specivo 打开的连接数：每个 `api` 进程 30 个（`DB_POOL_SIZE` 10 加 `DB_MAX_OVERFLOW` 20），每个 worker 进程 2 个，再预留约 10 个（参见[连接池](configuration.md#connection-pool)）。对于 4 核主机上的内置服务栈，`small` 配置档的 100 已经够用。

4. **对被重写的表执行 VACUUM。**迁移 `0141`、`0142`、`0147` 和 `0153` 会重写搜索相关表和维基历史的行。执行一次以下命令，回收空间并刷新规划器统计信息：

    ```bash
    docker compose exec db psql -U specivo specivo \
      -c "VACUUM (ANALYZE) search_chunks" \
      -c "VACUUM (ANALYZE) chunk_embeddings" \
      -c "VACUUM (ANALYZE) wiki_contents"
    ```

5. **在第一个夜晚到来之前，决定保留哪些旧数据。**两个新的夜间任务会删除旧数据：超过 400 天的智能体工作活动（UTC 02:20），以及超过 24 个月的凭据审计记录（UTC 02:25）。要全部保留，请在首次运行之前把两者都设为 `0`：

    ```bash
    # .env
    AGENT_ACTIVITY_RETENTION_DAYS=0
    CREDENTIAL_AUDIT_RETENTION_MONTHS=0
    docker compose up -d
    ```

    参见[工作活动保留 400 天](#work-activity-is-kept-for-400-days)和[凭据审计记录保留 24 个月](#the-credential-audit-trail-is-kept-for-24-months-migration-0155)。

6. **更新 ai-usage 上报程序**，每台上报使用数据的机器都要更新。服务器现在会以 `expired` 错误拒绝早于保留期的工作活动；新版上报程序会把这类记录直接结清，不再算作错误并重复发送。安装 0.10.2 或更高版本：

    ```bash
    uv tool install --force git+https://github.com/specivo/ai-usage-reporter@v0.10.2
    ```

7. **修正分页或批量读取的脚本。**以下 REST 和 MCP 的返回内容有变化：
    - 工作项列表拒绝大于 1,000 的 `offset`（`422`）。需要翻到更后面的脚本必须把每次响应中的 `next_cursor` 作为 `cursor` 传入（参见[大规模下的工作项列表](#issue-lists-at-scale-migration-0151-api-changes)）。计数到 1,000 为止，并设置 `total_is_lower_bound`。
    - 审计日志 API 默认读取最近 7 天，除非传入 `after` 或 `all_time=true`（参见[审计日志新增三个索引，默认范围改为 7 天](#the-audit-log-gets-three-indexes-in-migration-0148-and-a-7-day-default-range)）。
    - 维基历史列表不再包含每个版本的 `text`，除非传入 `include_text=true`。
    - 删除嵌入模型返回 `202`，不再是 `204`。
    - 超过时间限制的请求返回 `503`，错误码为 `statement_timeout`。
    - MCP 客户端同时运行的工具调用数超出上限时，会收到服务器繁忙的错误，应当重试（参见 [MCP 工具调用受到限制](#mcp-tool-calls-are-limited)）。

8. **在 `celery-embeddings` 中运行 `backfill_embeddings`。**嵌入模型现在位于这个 worker 中，不在 `api` 里：

    ```bash
    make backfill-embeddings
    # or
    docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings
    ```

9. **如果调高过 `api` 的内存上限，把它调低。**`api` 不再加载嵌入模型，只需要约 300 MB；1 GB 的上限已经绰绰有余。`celery-embeddings` 仍然需要约 1 GB。参见[搜索查询由 `celery-embeddings` 生成向量嵌入](#search-queries-are-embedded-by-celery-embeddings-the-api-stays-small)。

### 文件和工时记录会记下智能体当时为谁工作（迁移 `0138`） {#files-and-time-entries-record-the-person-an-agent-worked-for-migration-0138}

智能体上传的文件和它记录的工时，现在会记下智能体当时是为谁工作的。这样的文件或记录只算作那个人自己的，不会算作智能体之后所服务的人的：把智能体转给另一个人之后，新的人需要具备通用权限，才能修改原来那个人的文件和记录。迁移 `0138` 添加这一列，并根据工作项历史（上传条目和代表某人写下的评论）为较早的文件填充该列；历史中查不到的文件不算任何人的。较早的工时记录不会被填充。

通过提交命令（`ACME-12 @2h`）记录的工时，来源现在保存为 `commit`，不再是 `manual`；由人记录的这类条目会显示 **提交** 徽标（参见[通过提交记录工时](../projects/time-tracking.md#log-time-from-a-commit)）。升级前记录的条目仍为 `manual`。你不需要运行任何命令。迁移 `0150` 为凭据校验添加一个小索引，同样不需要任何操作。

### 智能体只能读取它所服务的人可见的内容 {#agents-read-only-what-their-person-may-see}

[为某个人工作](../ai-agents/api-keys.md#what-the-agent-can-read)的智能体，现在只能读取双方都有权查看的内容：工作项、维基页面、搜索结果、工时记录和 AI 使用记录、摘录以及用户名。对于那个人看不到的工作项，智能体得到的是 `404`，就像它不存在一样；以前返回的是会记入审计的 `403`。如果智能体所服务的人已被停用，它什么也读不到。提供给这类智能体的状态，只限于那个人的工作流允许的状态。

升级后，在 **管理 → 用户** 下逐个打开智能体的账户。如果它被指派给了它所服务的人看不到的工作项，页面会显示警告并列出这些工作项，还有一个按钮可以取消智能体对它们的负责关系。管理员身份的智能体不能再批准、拒绝它所服务的人的 AI 报销申请，也不能把这类申请标记为已支付。

### 关闭工作项追踪后，所有人都看不到工作项 {#switching-off-issue-tracking-hides-issues-from-everyone}

关闭 **工作项追踪** 模块后，项目的工作项对所有人隐藏，包括管理员，维基和会议此前已是如此（参见[模块](../projects/index.md#modules)）。项目的工作项页面返回 `404`，REST 和 MCP 的列表及搜索不返回任何结果，创建工作项会被拒绝。维基页面的文件同样受维基模块和页面回收站的约束，对管理员也是如此。不会删除任何数据：重新打开模块后，一切都会重新显示。

### MCP 工具调用受到限制 {#mcp-tool-calls-are-limited}

一个 API 密钥可以同时运行 16 个 MCP 工具调用，一个人名下的所有密钥合计 24 个，每个 `api` 进程 64 个。超出上限的调用会立即失败，并返回 **The server is busy with too many tool calls; retry in a moment**（服务器正忙，工具调用过多，请稍后重试）。工具调用的审计记录在调用返回之后不久（约 0.1 秒）写入，而不是在返回之前。负载很高或数据库宕机时，部分审计记录可能被丢弃；每次丢弃都会记为一条警告日志，其中包含事件类型及数量。无需设置任何内容。

### 迁移 `0139` 运行期间审计日志被锁定 {#the-audit-log-is-locked-while-migration-0139-runs}

迁移 `0139` 在安全审计日志上构建一个索引（供审计限流的后台任务使用），并根据审计日志补全每条被拒绝的概念提及是由谁拒绝的。索引用普通的 `CREATE INDEX` 构建，在完成之前会阻塞对审计日志的写入；补全操作会把审计日志读一遍。日志很大时这需要几分钟；在此期间，要写审计记录的请求会等待。请把升级安排在空闲时段。你不需要运行任何命令：迁移在 `api` 容器启动时执行。

### 重复模板保留智能体保存它时所服务的人 {#recurring-patterns-keep-the-person-an-agent-saved-them-for}

有两列用于记录智能体保存重复模板时是为谁工作的，迁移 `0140` 删除这两列上的外键（及其索引），这样删除那个人就不会再让已停止的系列重新启动。如果最后保存别人模板的是智能体，为它记录的跳过原因也会在能够判断的情况下（由人创建的模板）改为新的 `last_writer_*` 代码。你不需要运行任何命令。如果某个系列在升级前就因为相关的人被删除而恢复了运行，迁移无法找出它；如果你删除过这样的人，请检查其智能体保存的模板，接管或停用它们。

一旦删除了其智能体保存过重复模板的人，就不要再降级到 `0140` 之前：降级会清除被删除者的 ID，为其停止的系列会作为自主智能体的系列恢复运行。

### 迁移 `0141` 和 `0142` 运行期间搜索被锁定 {#search-is-locked-while-migrations-0141-and-0142-run}

关键词搜索现在对每个查询都使用全文索引。为此，有两个迁移会把搜索数据重写一遍：

- `0141` 把每个搜索分块所属的项目和类型复制到分块上（`search_chunks`）。它先删除分块的全文索引，分批更新所有分块，再重新构建索引。
- `0142` 标记每个维基页面的当前版本（`wiki_contents.is_current`），并把覆盖所有维基版本的全文索引替换为只覆盖当前版本的索引。

两个迁移各自对自己的表加排他锁。所有待执行的迁移在一个事务中运行，所以两把锁都会持有到整个升级提交为止，而不只是 `0141` 和 `0142` 运行期间：搜索、新内容的索引以及维基页面的读取和保存都要等到那时。预计每百万个搜索分块约需 1 到 2 分钟，每百万个维基版本约需 1 分钟。你不需要运行任何命令：迁移在 `api` 容器启动时执行。升级后，对被重写的表执行 VACUUM（[第 4 步](#upgrade-steps-0190)）。

大批量导入维基（数千个带历史的页面）之后，等导入结束再运行一次 `docker compose exec db psql -U specivo specivo -c "VACUUM (ANALYZE) wiki_contents"`：每个导入的版本会被写两次（先插入，再标记为当前版本），VACUUM 会回收空间，并刷新维基搜索制定查询计划时所用的统计信息。

关键词搜索的计数现在每种类型到 1,000 条匹配为止，超出时显示 **1000+**（参见[语义搜索](semantic-search.md#keyword-semantic-and-hybrid)）。REST 客户端可读取 `GET /api/v1/search/` 新增的 `total_is_lower_bound` 字段。

### 迁移 `0143` 运行期间链接图被锁定 {#the-link-graph-is-locked-while-migration-0143-runs}

迁移 `0143` 把已存储文本链接（`entity_links`）的两个索引替换为同时包含链接 ID 的索引，这样即使某个对象有数千条链接，它的链接图也只读取要显示的那些链接。迁移先构建新索引，这会阻塞对链接的写入；然后删除旧索引，这需要排他锁，连读取也会被阻塞。所有待执行的迁移在一个事务中运行，所以锁会持有到整个升级提交为止：链接图、反向链接，以及在工作项、评论或维基页面被编辑后更新其链接的后台任务都要等到那时。预计每一千万条链接约需 1 分钟。你不需要运行任何命令：迁移在 `api` 容器启动时执行。

### 维护任务可以续跑，链接重建会跳过未变化的文本 {#maintenance-jobs-resume-and-the-link-rebuild-skips-unchanged-texts}

迁移 `0144` 添加两张空表：`maintenance_jobs`，供搜索索引重建、链接图重建和向量嵌入回填记录进度；`link_source_digests`，供链接图重建记下构建链接时每段文本的样子（以及其中是否提到了当时尚不存在的编号或页面）。迁移瞬间完成，不需要你做任何事。

这些任务现在分小批提交，重新启动时会从上次停下的地方继续；参见[长时间运行的维护任务](configuration.md#maintenance-jobs)。升级后第一次完整的链接图重建仍会读取并重建每一段文本，因为此时还没有摘要；之后的重建会跳过没有变化的文本。通过 REST API 启动任务的脚本可以照常工作；新增的 `restart` 参数（以及链接重建的 `force` 参数）是可选的。同一模型的回填正在运行时，向量嵌入回填端点现在返回 `409`。

### 为仪表盘动态和工作项自动补全新增索引 {#new-indexes-for-the-dashboard-activity-and-issue-autocomplete}

迁移 `0145` 按时间为 journals 建立索引（`ix_journals_created_at_id`），这样仪表盘动态只读取最新的条目，不必读取你能访问的全部条目。迁移 `0146` 在工作项主题上添加一个 trigram 索引（`ix_issues_subject_trgm`），用于工作项自动补全，现在输入 3 个字符起就能匹配主题（参见[按编号或主题选择工作项](../issues/finding.md#picking-an-issue-by-key-or-subject)）。

每个索引在构建期间会阻塞对所在表（`journals`、`issues`）的写入，而所有待执行的迁移在一个事务中运行，所以写入要等到整个升级提交。在一个有 200 万条 journals 和 20 万个工作项的测试实例上，每个索引约需三分之一秒；预计每一亿条 journals 需要几分钟，每一百万个主题较长的工作项最多需要 1 分钟（磁盘较慢或 `maintenance_work_mem` 较小时更久）。在大型实例上，可以事先以不阻塞写入的方式构建这两个索引；迁移发现它们已存在就会跳过：

```bash
docker compose exec db psql -U specivo specivo \
  -c "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_journals_created_at_id ON journals (created_at DESC, id DESC)" \
  -c "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_issues_subject_trgm ON issues USING gin (subject gin_trgm_ops)"
```

并发构建如果失败，会留下一个无效索引：把它删除（`DROP INDEX CONCURRENTLY ix_issues_subject_trgm`），然后重新运行命令。除此之外你不需要运行任何命令：迁移在 `api` 容器启动时执行。

### 迁移 `0147` 运行期间语义搜索被锁定 {#semantic-search-is-locked-while-migration-0147-runs}

语义搜索和混合搜索现在只从读者可见的项目中读取候选结果（参见[向量索引](semantic-search.md#vector-index)）。为此，迁移 `0147` 把每个分块所属的项目复制到它的向量嵌入上（`chunk_embeddings.project_id`，此后由触发器保持同步），并为其建立索引。它会重写每一行向量嵌入：对每个模型，先删除 HNSW 向量索引，分批复制项目，再重新构建索引，这比带着索引更新这些行快得多。

迁移对向量嵌入加排他锁，并锁住搜索分块禁止写入，以免在复制向量嵌入期间有分块更换项目。所有待执行的迁移在一个事务中运行，所以这些锁会持有到整个升级提交为止：语义搜索和混合搜索、新内容的索引及其向量嵌入的生成都要等到那时。时间主要花在构建索引上：在一个有 30 万条向量嵌入（每条 384 个数值）的测试实例上，复制用了不到 2 秒，构建索引约 4 分钟。预计耗时大致等于你的模型首次回填时构建索引的时间，再加上复制所需的时间（每百万条向量嵌入远不到 1 分钟）。没有嵌入模型或向量嵌入很少的实例几秒钟即可完成。你不需要运行任何命令：迁移在 `api` 容器启动时执行。升级后，对被重写的表执行 VACUUM（[第 4 步](#upgrade-steps-0190)）。

此后，把工作项或维基页面移到另一个项目时，也会用一条语句更新其向量嵌入上的项目。每条被更新的向量嵌入都要重新插入 HNSW 索引，所以一次移动很多对象（批量移动数千个工作项）所需的索引工作量，与当初为它们生成向量嵌入时大致相当。

### 语义搜索总数、模型删除和向量索引构建 {#semantic-totals-model-deletion-and-vector-index-builds}

- **总数。**语义搜索或混合搜索不再为了统计匹配数而把查询与每条向量嵌入逐一比较。总数来自找到结果的那些索引读取，所以在大型实例上它可能只是下限，显示为 `120+`（参见[语义搜索的总数](semantic-search.md#the-total-of-a-semantic-search)）。
- **选择性强的筛选条件**（很少有工作项处于的状态、某个标签、仅评论）会在筛选后剩下的分块上做精确排序，因此无论实例多大，都能找到真正最接近的匹配并给出精确总数。
- **删除模型**（`DELETE /api/v1/admin/embedding-models/{id}/`）现在返回 `202`，并在 worker 任务中让模型退役，不会锁住向量嵌入表；可在 `.../embedding-models/{id}/retire/status/` 跟踪进度。预期返回 `204` 的脚本需要改用新的状态码。在分离操作完成期间，保存内容最多可能多花 3 秒（参见[更换模型](semantic-search.md#changing-the-model)）。
- **审计日志**：退役请求、其结果以及后台回填的启动都会被记录（`embedding_model_retire_requested`、`embedding_model_retired`、`embedding_model_retire_failed`、`embedding_backfill_started`，归在“管理”类别下）。
- **新增设置**：`VECTOR_INDEX_BUILD_MEMORY`（默认 `256MB`）和 `VECTOR_INDEX_BUILD_PARALLEL_WORKERS`（默认 `0`），用于模型的索引构建，默认值与之前的取值相同。参见[构建索引](semantic-search.md#building-the-index)。
- **Compose 变更**：`db` 服务新增 `shm_size: ${DB_SHM_SIZE:-1g}`，为并行索引构建提供共享内存。它在 `db` 容器重新创建时生效，[第 1 步](#upgrade-steps-0190)中的 `docker compose down` 会做到这一点。
- 一个每日运行的 worker 任务（`analyze-vector-tables`，UTC 04:00）负责维护向量嵌入表的规划器统计信息；如果这些表还没有统计信息，首次启动时会分析一次。

### 迁移 `0148` 为审计日志新增三个索引，默认范围改为 7 天 {#the-audit-log-gets-three-indexes-in-migration-0148-and-a-7-day-default-range}

迁移 `0148` 为安全审计日志添加三个索引：

- 按时间（`ix_security_audit_created_at_id`，最新的在前），这样审计日志页面和 `GET /api/v1/admin/audit-logs/` 只读取一页，不必对范围内的每一行排序；
- 按管理操作所指向的登录名（`ix_security_audit_target_login`）和按失败登录所使用的登录名（`ix_security_audit_login_hint`），这样按一个已不属于任何账户的登录名筛选时，不必再读取整个日志。

每个索引都用 `CREATE INDEX CONCURRENTLY` 逐个分区构建，所以构建期间审计写入以及产生这些写入的请求可以照常进行。构建会等待开始时已在运行的事务结束。在一个有 300 万条审计记录的测试实例上，这些索引约需 2 秒；磁盘较慢或 `maintenance_work_mem` 较小时，预计每百万行需要几秒。如果升级被中断，重新启动即可：它会删除构建到一半的索引，并构建剩余部分。你不需要运行任何命令：迁移在 `api` 容器启动时执行。

本版本中的其他相关变化：

- 未指定起始日期时，审计日志页面读取**最近 7 天**（之前是 30 天）；页面会自动填入起始日期。
- 未指定 `after` 时，API（`GET /api/v1/admin/audit-logs/`）读取最近 7 天；之前读取全部。带 `user_id`、`login` 或 `ip_address` 的查询仍然读取全部历史，`all_time=true` 可让任何查询读取全部历史。响应在 `after`（无下界时为 `null`）和 `before` 中返回实际读取的范围。读取整个日志的脚本必须传入 `all_time=true` 或一个足够早的 `after`。
- 计数到 1,000 为止。超出时页面显示 `1000+`，API 返回 `total_is_lower_bound: true`，此时 `total_count` 是下限（比已统计的行数多 1，因此 `offset < total_count` 式的循环会继续翻页）。请用新增的 `has_more` 字段分页。
- 每日的保留任务在自己的连接上分离旧月份，每条语句各用一个事务，等待锁最多 1 秒（之前最多等 5 秒，并且把锁持有到整个任务结束）。它还会删除被中断的运行留下的已分离月份，并把无法删除的月份记为错误日志。参见[保留期](audit-log.md#retention)。

### AI 支出读取每日汇总（迁移 `0149`） {#ai-spend-reads-a-daily-summary-migration-0149}

每小时的预算检查和 AI 支出报表不再把周期内的每条使用记录逐一相加。迁移 `0149` 添加 `ai_usage_daily`，即计入统计（未被排除）的使用量按天以及按人、项目、工具、提供商、模型、成本类型、套餐、付款方、计费账户、路由、运行类型、配置和币种汇总的结果。`ai_usage_entries` 上的触发器在同一事务中，把每次写入作为一条变更记录到第二张表 `ai_usage_daily_delta`：包括上报程序、REST API、MCP 和导入送来的使用数据，编辑，排除与恢复计入，转移到其他人或项目，删除，成本重算，以及项目、套餐或计费账户的删除。写入方只向这张表追加行，所以并发的数据接收和正在进行的成本重算互不等待。

新增的 Celery beat 任务 `compact-ai-usage-rollup` 每分钟把这些变更合并进 `ai_usage_daily`。报表和预算检查会同时读取汇总和尚未合并的变更，所以写入一提交，结果就是准确的；这个任务只是让变更表保持短小。如果 `celery-beat` 长时间停止，报表仍然正确，但会随着变更表增长而变慢；`make ai-usage-rollup ARGS='--compact'` 可以手动合并。按工作项、分支、发布或冲刺（Sprint）分组或筛选的报表，智能体工时和墙上时钟时间，以及只能看到部分使用数据的人的报表，仍然读取原始记录（参见[大型实例](../projects/ai-spend-reports.md#large-instances)）。

迁移还添加了一项检查，要求每条使用记录的 `long_context` 中保存的都是整数 token 数，Specivo 自己写入的一直都是这样的值。添加之前，迁移会先查找不满足该检查的记录；如果有（被手动改过的记录），它会停止，给出这些记录的 ID 和一条可以直接运行的 `UPDATE ... SET long_context = NULL WHERE id IN (...)`，并且不做任何改动。修正或清空这些记录后，重新开始升级。

迁移在整个运行期间锁住 AI 使用记录：**AI 使用数据的读写**（报表、预算检查、使用列表、数据接收）都要等到升级提交。开始之前，它会等待正在使用这些记录的未结束事务，所以一个长事务（大范围的成本重算、耗时很长的导入）会把升级拖到它结束为止。所有待执行的迁移在一个事务中运行，所以等待会持续到整个升级提交。每百万条记录需要数秒：在一个有 300 万条记录的测试实例上，整个迁移（检查加填充）约 20 秒；预计每一千万条记录约 1 分钟，磁盘较慢时更久。你不需要运行任何命令：迁移在 `api` 容器启动时执行，beat 任务随 `celery-beat` 启动。

管理仪表盘显示 **AI 使用汇总** 卡片，其中列出等待合并的变更；最早的变更等待超过 15 分钟时会给出警告（说明 `celery-beat` 或 worker 没有运行，或者合并失败；错误信息在 worker 日志中）。每小时的预算检查在读取之前也会先合并这些变更。

要随时核对汇总与原始记录是否一致，并在不一致时重建汇总（恢复**仅含数据**的导出之后必须这样做；参见[备份与恢复](backup-restore.md#ai-usage-summary-after-restore)）：

```bash
make ai-usage-rollup                    # check; lists a few keys that differ
make ai-usage-rollup ARGS='--compact'   # fold the pending changes now (what the beat job does)
make ai-usage-rollup ARGS='--rebuild'   # rebuild from the entries (blocks usage writes meanwhile)
```

重建运行期间，使用数据的写入和读取汇总的报表都要等它完成。重建最多等待 30 秒，让正在写入使用数据的事务结束；如果它们仍未结束，重建会停止并给出说明，不做任何改动（退出状态为 2）。稍后再运行即可。

### 版本的系统级共享 {#system-sharing-for-versions}

只有实例管理员可以开始以 **系统** 范围共享版本。现有版本保留各自的共享范围。项目的版本管理者仍然可以编辑它们或缩小其范围。

### 大规模下的工作项列表（迁移 `0151`，API 变更） {#issue-lists-at-scale-migration-0151-api-changes}

迁移 `0151` 在 `issues` 上为时间线和日历添加三个小的部分索引（`ix_issues_project_start_date`、`ix_issues_project_due_date`、`ix_issues_project_dated_status`）。它们用 `CREATE INDEX CONCURRENTLY` 构建，所以构建期间可以照常创建和编辑工作项；60 万个工作项时，三个索引总共约需 1 秒。如果升级在构建期间被中断，运行 `docker compose restart api`：留下的无效索引会被删除并重新构建。

`GET /api/v1/projects/{key}/issues/` 中的不兼容变更：

- 计数在超过 1,000 条匹配后多数 1 条即停止；如果所请求页面的末尾（`offset` + `limit`）更靠后，则数到页面末尾之后 1 条为止。计数提前停止时，新字段 `total_is_lower_bound` 为 `true`：实际匹配的工作项比 `total_count` 所示的更多。
- 大于 1,000 的 `offset` 会被拒绝（`422`，字段 `offset`）。请用新的 `cursor` 参数分页：传入上一次响应的 `next_cursor`，并保持筛选条件和 `sort` 不变。最后一页返回 `"next_cursor": null`。参见[通过 REST API 分页](../issues/finding.md#paging-through-the-rest-api)。
- 用 `offset` 一直翻到 `total_count` 的脚本必须改用 `next_cursor`。

MCP 工具 `specivo_list_issues` 的变化相同：超过 1,000 时，标题行中的总数显示为 `1000+`，`offset` 到 1,000 为止，最后一行 `Next page: cursor=...` 给出下一次调用要用的游标。只有不超过 5,000 个工作项的列表才会合计工时；更大的列表会说明没有合计。

元数据筛选（`key=value`）现在使用元数据索引；匹配结果不变。

### 修复子工作项树（迁移 `0152`） {#sub-task-trees-are-repaired-migration-0152}

把子工作项移到顶层时，同一父工作项下排在它后面的子工作项可能被一起带进被移动工作项的新树中。它们的父工作项没有变，但子工作项列表和父工作项列表不再把它们显示在正确的位置。迁移 `0152` 检查每一棵树，并根据父子链接重建有问题的树。子工作项的顺序在能够恢复的情况下保持不变；如果原有顺序已经丢失，被一起带走的子工作项在同级之间的位置可能改变。修复不会改变工作项的最后更新时间。20 万个工作项的检查约需四分之一秒；你不需要运行任何命令。

以后要检查这些树（例如恢复备份之后），运行 `make issue-trees`；加上 `ARGS='--fix'` 可修复它报告的问题。修复运行期间，工作项的编辑会等待。父子链接形成环的工作项会被列出但不做处理：给其中一个换一个父工作项，然后重新运行。

此外，添加或移动子工作项不再把同一棵树中的其他工作项标记为已更新：因它而重新编号的工作项（包括父工作项）保留原来的 `updated_at`（父工作项的日期或进度随子工作项变化时，仍会得到新的更新时间）。按 `updated_after` 同步 `lft`、`rgt` 或 `root_id` 的客户端从此会漏掉这些变化；请把这些字段完整地重新同步一次。在同一棵树中同时创建的两个子工作项，也不会再互相占错位置。

### 编辑时只为变化的分块重新生成向量嵌入（迁移 `0153`，API 变更） {#edits-re-embed-only-changed-chunks-migration-0153-api-change}

编辑工作项、评论、维基页面或附件时，现在只重写文本发生变化的搜索分块，而不是全部分块。未变化的分块保留原有的向量嵌入，所以编辑维基不会再为整个页面重新生成向量嵌入，也不会在向量索引中留下死行。

迁移 `0153` 为 `search_chunks` 添加 `content_hash` 列（不重写表，不回填：现有分块在其来源下次被编辑时获得哈希），并把 `(source_id, chunk_index)` 上的唯一索引改为可延迟。新索引用 `CREATE INDEX CONCURRENTLY` 构建（每百万个分块几秒钟），所以构建期间搜索和保存照常进行；只有最后短暂的切换需要等待正在运行的搜索。如果升级在构建期间被中断，运行 `docker compose restart api`：留下的无效索引会被删除并重新构建。你不需要运行任何命令。

以前的维基编辑在向量索引中留下了死行。[第 4 步](#upgrade-steps-0190)中的 VACUUM 会把这些空间标记为可供新行重用（不会缩小文件）。

`GET /api/v1/projects/{key}/wiki/{slug}/versions/` 中的不兼容变更：历史列表不再包含每个版本的 `text`（值为 `null`）。传入 `include_text=true` 可以获取，或者从 `.../versions/{version}/` 读取单个版本，后者仍然返回文本。

### 写入最频繁的表上索引减少（迁移 `0154`） {#fewer-indexes-on-the-busiest-tables-migration-0154}

迁移 `0154` 删除了一批写入时要付出代价、读取时却用不上的索引，涉及写入最频繁的表：AI 使用记录、链接、智能体工作活动、评论和历史（`journals`）以及工作项。这些索引所在的列，其父行从不会被删除（用户、币种、AI 工具、计费账户），也没有哪个页面或报表需要它们。用户只会被停用，不会被删除，所以相关的列不需要为删除操作保留索引。删除 API 密钥、订阅、价格、附件、版本或项目时需要的索引都保留了下来，列表读取所依赖的工作项索引（追踪器（Tracker）、优先级、作者，以及智能体为其创建工作项的人）也同样保留。有 4 个索引改为部分索引（只包含有值的行），并新增 5 个索引：按订阅和日期索引 AI 使用记录（取代原来的订阅索引），`recurring_patterns` 上针对被删除的版本、冲刺和类别的 3 个索引，以及供下文清理任务使用的工作活动日期索引。`ix_tags_project_id` 被移除（标签名称的唯一索引已经覆盖它）。迁移的文档字符串列出了每个索引及其理由。

所有构建和删除都使用 `CONCURRENTLY`，所以升级期间 Specivo 可以照常工作。每次删除都要等待其所在表上正在运行的事务；每次构建要把表读两遍。如果升级被中断，运行 `docker compose restart api`。降级会重新构建被删除的索引。新旧版本对评论和代理会话加锁时使用的键不同，这就是[第 1 步](#upgrade-steps-0190)要先停止整个服务栈的原因。

### 工作活动保留 400 天 {#work-activity-is-kept-for-400-days}

ai-usage 上报程序发送的[工作活动](../ai-agents/reporting-ai-usage.md#work-activity)（每个智能体线程的文件、行数、测试和时间线）现在满 400 天后会被删除，按 UTC 日期计算，每天执行一次。升级后的首次运行会分批删除所有更早的数据，需要几个夜晚就用几个夜晚。使用记录、成本和实测时间会保留，代理会话也会保留。较早的会话下次被重建时（例如它的某条使用记录被移动），只会根据使用记录重建：它的子智能体行会消失，页面上也不再显示那部分工作。每次删除了数据的清理都会向[安全审计日志](audit-log.md#ai-usage)写入一条 `agent_activity_purged` 记录。数据接收端本来就拒绝超过 400 天的活动，所以上报程序重新发送旧记录也无法让它们回来。

要全部保留，请在升级后的第一个夜晚之前设置 `AGENT_ACTIVITY_RETENTION_DAYS=0`（[第 5 步](#upgrade-steps-0190)）。也可以设置更短的期限（至少 30 天；设为 1 到 29 时 Specivo 会拒绝启动）；这时数据接收端会对早于该期限的记录返回 `expired`。参见[配置](configuration.md)。

出站 webhook 投递日志现在在任何数据量下都能及时清理：每小时的清理任务会一直删除旧的投递记录，直到删完或运行满 1 分钟为止，不再是每次最多删除 50,000 条。

### 请求和后台任务有了时间限制；内置 PostgreSQL 采用配置档 {#requests-and-background-tasks-have-time-limits-the-bundled-postgresql-gets-a-settings-profile}

有三项新的默认设置可能改变现有部署的行为：

- **请求中的每条数据库语句都有时间限制。**读取（页面、`GET` API 调用、只读的 MCP 工具、实时更新）超过 **10 秒**即停止，写入为 **30 秒**，报表、管理导出、删除项目和批量删除工作项为 **120 秒**，健康检查为 3 秒。此前只有未登录的访客有时间限制（2 秒，保持不变）。超过限制的请求返回 `503`，错误码为 `statement_timeout`（浏览器中显示为一个页面，MCP 中是工具错误），并连同其路由记为一条警告日志；被中断的写入会整体回滚。如果某个以前加载很慢的页面现在因这个错误而中止，请在 `.env` 中调高限制（例如 `DB_STATEMENT_TIMEOUT_READ_SECONDS=30`，或设为 `0` 交由数据库自身的设置决定）并运行 `docker compose up -d`，同时检查下文提到的数据库内存设置。参见[请求时间限制](configuration.md#statement-timeouts)。
- **每个后台任务都有时间限制**：索引为 30 分钟，回填和重建为 6 小时，邮件、报表和清理任务更短。维护任务达到时间限制时，会在处理完当前批次后停止，在停下的位置记为失败，并在重试或下次运行时继续。参见[后台任务时间限制](configuration.md#task-time-limits)。
- **内置 PostgreSQL 以 `small` 配置档启动**，不再使用镜像的默认值：`shared_buffers` 256MB（原为 128MB），`work_mem` 8MB（原为 4MB），`maintenance_work_mem` 128MB（原为 64MB），`max_connections` 100（不变），并采用针对 SSD 的成本参数和更早触发的 autovacuum。它在 2 GB 内存的主机上是安全的。主机更大时，在 `.env` 中选择 `DB_PROFILE=medium` 或 `large`；`DB_PROFILE=none` 则像之前一样保留镜像自身的设置。参见 [PostgreSQL 配置档](configuration.md#postgresql-profiles)。

  **如果你用 `ALTER SYSTEM` 或挂载的 `postgresql.conf` 调优过内置数据库，**配置档现在会覆盖它所涉及的每一项设置，因为它是通过命令行传入这些设置的。在 `.env` 中设置 `DB_PROFILE=none` 可保留自己的设置，或者把它们移到 `docker-compose.override.yml` 的 `command:` 中。如果 `postgresql.auto.conf` 中有设置而配置档又处于启用状态，数据库启动时会记录一条警告：`docker compose logs db | grep auto.conf`。

使用自己的数据库时，服务器上没有任何变化：如果配置档的 `postgresql.conf` 配置行适合你的服务器，请自行应用（[使用自己的数据库](configuration.md#postgresql-profiles-external)）。`api` 的连接池现在通过 `DB_POOL_SIZE` 和 `DB_MAX_OVERFLOW` 设置（默认值 10 和 20 就是原来的固定值）；参见[连接池](configuration.md#connection-pool)。

### 代理会话页面从一列中读取每一步涉及的工作项（迁移 `0155`） {#agent-session-pages-read-the-issues-of-each-step-from-a-column-migration-0155}

迁移 `0155` 为安全审计日志添加 `issue_ids`：每一行所提到的工作项（详情中的工作项编号、被移动工作项的旧编号、工作项 ID，以及该行所针对的工作项）。触发器会为每个新行填充该列。针对尚未填充的行，会在每个月度分区上以 `CONCURRENTLY` 方式构建一个小索引，所以升级期间 Specivo 可以照常工作。添加该列时等待审计表的锁最多 10 秒；如果有长事务持有该锁，迁移会停止并给出相应提示：等该事务结束后运行 `docker compose restart api`。代理会话页面、它们的 REST 事件以及工作项的 **智能体** 标签页现在读取这一列，不必在每次请求时搜索每一行的详情。

升级前写入的行由后台任务 `audit_issue_ids` 填充。不需要任何人启动它：worker 会自行启动，从最新的月份开始，分成短片段执行，重启后从上次停下的地方继续。只有把日志完整扫过一遍、再也找不到需要填充的行，它才算完成。无论任务是否完成，凡是该列为空的行都按旧方式读取，所以任务运行期间页面不会有任何变化。可在 `GET /api/v1/admin/maintenance-jobs/?job=audit_issue_ids` 查看进度。全新安装没有需要填充的内容，迁移会直接把该任务标记为已完成。

与旧方式有一点不同：一行记录只按它写入时已存在的工作项编号来匹配。当时不对应任何工作项的编号（拼写错误，或后来才用该编号创建的工作项），之后不会再被匹配。

### 凭据审计记录保留 24 个月（迁移 `0155`） {#the-credential-audit-trail-is-kept-for-24-months-migration-0155}

凭据中介的记录（`credential_audit_logs`：为智能体访问外部系统签发的每个短期凭据，以及每次吊销）过去会无限增长。迁移 `0155` 按时间为它建立索引（以 `CONCURRENTLY` 方式构建），并由一个每日任务删除早于 `CREDENTIAL_AUDIT_RETENTION_MONTHS` 的行，默认 **24 个月**，与审计日志一样按完整的 UTC 月份计算。升级后的首次运行会分批删除所有更早的数据。每次删除了数据的运行都会向[安全审计日志](audit-log.md#credential-audit-trail)写入一条 `credential_audit_purged` 记录。

要全部保留，请在升级后的第一个夜晚之前设置 `CREDENTIAL_AUDIT_RETENTION_MONTHS=0`（[第 5 步](#upgrade-steps-0190)）。参见[配置](configuration.md)。

### 大型项目中的链接建议依然很快 {#suggested-links-stay-fast-in-large-projects}

链接建议会把每个对象与所在项目中的同类对象进行比较。项目中的工作项（或维基页面）超过 20,000 个时，现在改为搜索语义索引（HNSW），不再两两比较，所以大型项目的完整重建只需原来的一小部分时间。这类项目每次排序 2,000 个对象，每批单独提交，限时 10 分钟；如果重建达到后台任务的时间限制，会在新任务中从停下的地方继续。除了分数并列的情况，结果完全相同。较小的项目继续使用精确比较。无需任何操作。

### PostgreSQL 最低要求为 18（迁移 `0156`） {#postgresql-18-is-the-minimum-migration-0156}

Specivo 0.19.0 需要 PostgreSQL 18 或更高版本，在更旧的服务器上会拒绝启动。读取审计日志的某一段时，会用到其 B-tree 索引的跳跃扫描（skip scan），这是 PostgreSQL 18 新增的功能，所以迁移 `0156` 删除了审计日志 `created_at` 上的 BRIN 索引。删除操作需要短暂地对审计日志加排他锁，最多等待 10 秒；如果它放弃了，重新运行升级即可。内置的 `db` 服务已经运行 PostgreSQL 19。如果外部数据库低于 18，请先[升级数据库服务器](configuration.md#upgrading-an-external-database)，再升级 Specivo。

### 转录稿历史保持在同一个月份内（迁移 `0157` 至 `0159`） {#transcript-history-stays-in-one-month-migrations-0157-to-0159}

转录稿按月分区存储。现在，一次遮蔽会把它自己的行以及被它隐藏的历史行都放在其段落所在的月份（如果段落已不存在，则放在被它隐藏的行中最新的月份），这样任何一个月份都能从默认分区中拆分出来并整体删除，而删除较早的月份时，也绝不会带走仍然保留的段落上的遮蔽。迁移 `0157` 会移动旧版本存放在其他月份的行（跨月结束的会议，先被拆分，之后又被遮蔽）。被移动的历史行会得到新的 ID：当遮蔽隐藏了某个修订版本时，它在 API 中的 `id` 可能改变。此前写入的审计事件保留旧 ID。如果某个月份仍有指向其他月份的引用，`/health/` 会报告 `"partitions": "blocked"`，仪表盘的“会话存储”部分会指出是哪个月份。这样的月份会留在默认分区中，永远不会被删除。健康状态读取的是每日分区任务的检查结果（升级后 worker 运行过一次之前显示 `unknown`）。

改期会议现在也会同步移动其转录稿段落的时间。迁移 `0159` 会为升级前改期的会议设置时间（仅限带时间偏移的段落；其他段落保持原样）。每个段落仍留在它存储时所在月份的分区中：删除某个月份时，改期会议的行随存储时所在的月份一起删除，而不是随会议的新日期。

迁移 `0158` 在转录稿中指向用户、API 密钥、代理会话和外部参与者的列上添加索引，这样删除其中任何一个时，不必再扫描转录稿历史。索引在 Specivo 持续写入的同时构建（`CREATE INDEX CONCURRENTLY`，每次一个分区）；在大型实例上需要几分钟。升级不需要你做任何事。

### 搜索查询由 `celery-embeddings` 生成向量嵌入；`api` 保持轻量 {#search-queries-are-embedded-by-celery-embeddings-the-api-stays-small}

`api` 不再加载嵌入模型。此前，每个 `api` 进程在启动后第一次执行混合搜索或语义搜索时加载模型，容器内存从约 300 MB 涨到约 1 GB，内存上限为 1 GB 的容器会在这次搜索时被内核终止。现在，本来就为索引而加载着模型的 `celery-embeddings` worker 也负责为搜索查询生成向量嵌入，并通过 Valkey 把向量传回。结果不变：模型相同，`query: ` 前缀也相同，重复的查询仍由查询缓存直接应答。

**内置的 compose 文件不需要改动**，`.env` 也不需要改动：`celery-embeddings` 已经在运行，`SEARCH_QUERY_EMBEDDER=worker` 是默认值。升级后：

- `api` 容器需要约 300 MB。如果你为了模型调高过它的内存上限，现在可以调回去（1 GB 已经绰绰有余）。`celery-embeddings` 仍然需要约 1 GB。
- `celery-embeddings` 停止期间，或它启动后加载模型的那几秒钟内，混合搜索只返回关键词匹配，`api` 日志会说明嵌入 worker 没有应答。搜索最多等待它 `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS`（默认 3）秒。
- **你自己的 compose 文件中没有 `celery-embeddings`：**设置 `EMBEDDING_QUEUE=celery` 后，由通用的 `celery-worker` 应答查询，它的每个进程在第一次查询时加载模型（要为每个进程预留一份模型的内存）。如果完全没有 Celery worker，请在 `.env` 中设置 `SEARCH_QUERY_EMBEDDER=local`，像之前一样在 `api` 中生成向量嵌入。
- 请求和应答用由 `SECRET_KEY` 派生的密钥加密，所以 `api` 和 `celery-embeddings` 需要使用相同的 `SECRET_KEY`；内置的 compose 文件已经把 `.env` 中的那个密钥同时提供给两者。使用自己的 Valkey 时，参见[搜索查询在哪里生成向量嵌入](configuration.md#query-embedding)。
- `make backfill-embeddings` 现在在模型所在的 `celery-embeddings` 中运行，不在 `api` 中（使用 `EMBEDDING_QUEUE=celery` 时：`make backfill-embeddings EMBED_SERVICE=celery-worker`）。对应的命令是 `docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings`。
- MCP 搜索工具现在有了每用户的额度：每分钟 `SEARCH_RATE_LIMIT_PER_MINUTE` 次搜索（默认 60），与已登录用户在页面和 REST API 上的搜索相同。`specivo_search` 和带 `query` 的 `specivo_who_knows` 共用这一额度。超出后，工具返回 `rate_limit_exceeded` 以及需要等待的秒数。

参见[搜索查询在哪里生成向量嵌入](configuration.md#query-embedding)。

### 附件清理 {#attachment-clean-up}

一个新的夜间任务（UTC 02:40）会移除所属工作项、页面、评论或会议已不存在的附件行，然后清扫附件目录中存在超过一天、且没有任何行指向的文件。升级后的首次运行还会带走早期版本遗留的内容，例如已删除项目的文件。请在此之前备份附件目录。

清扫不会立即删除文件：它把文件移到附件目录内的 `.sweep-trash/<YYYY-MM-DD>/`，并在 14 天后删除对应日期的文件夹（`ATTACHMENT_SWEEP_TRASH_DAYS`）；在 `dry_run` 或 `off` 模式下，回收目录永远不会被清空。要撤销某个夜晚的清扫，先修复数据库（或设置 `ATTACHMENT_FILE_SWEEP=off`），再把文件链接回去，例如 `docker compose exec celery-worker sh -c 'cd data/attachments && cp -al -n .sweep-trash/2026-12-20/. . && rm -r .sweep-trash/2026-12-20'`（如果你改过 `ATTACHMENT_UPLOAD_DIR`，请 `cd` 到那个目录）。参见[附件清扫回收目录](configuration.md#attachment-sweep-trash)。

如果想先看看它会带走哪些文件，在 `.env` 中设置 `ATTACHMENT_FILE_SWEEP=dry_run` 并重启 `celery-worker`。这时 worker 日志会列出每个文件及其大小和修改时间，不会移动任何文件；孤立的行仍会被移除，但它们的文件会留下。列表确认无误后，把它改回 `delete`（默认值），或者设为 `off` 以保留所有文件。

如果要清走的文件超过 1000 个，或者超过 25 个且占文件总数的 10% 以上，清扫会自行停止，不移动任何文件，并记录一条 `ERROR` 日志。如果升级后的首次清理确实有这么大，而列表又是正确的，请在 `.env` 中把 `ATTACHMENT_FILE_SWEEP_MAX_FILES`（必要时还有 `ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT`）设得足够高，只用一个晚上，重启 `celery-worker`，第二天再把这一行删掉。附件目录必须只属于一个实例。这些设置参见[配置](configuration.md#key-variables)。

### 凭据中介历史（迁移 `0160`） {#credential-broker-history-migration-0160}

迁移 `0160` 把凭据审计日志（`credential_audit_logs`）的每一行重写一遍，以便保留每一行的系统名称和智能体登录名，所以耗时随这张表的大小增长。降级会删除升级后被删除的外部系统和智能体的审计行。

## 升级到 0.18.0 {#upgrading-to-0180}

### 关联历史重新按各自一侧显示 {#relation-history-shows-each-side-again}

从 0.14.0 到 0.17.x，以 `follows`、`blocked`、`duplicated` 或 `copied_from` 创建的关联，写入两个工作项历史时类型被颠倒了（“A 后继于 B”在 A 上显示成了“先于 B”）。迁移 `0107` 会为所有仍然存在的关联修正这些条目。你不需要做任何事：它在 `api` 容器启动时自动运行。

对于此后已被删除的关联，其条目无法与正确的条目区分开，仍保留颠倒的类型。

### 录制文件元数据和 `celery-media` worker {#recording-metadata-and-the-celery-media-worker}

0.18.0 在一个新的、隔离的 `celery-media` 容器中用 ffprobe 读取会议录制文件的时长和编解码器（参见[录制文件元数据](configuration.md#recording-metadata)）。

1. 在 `.env` 中添加 `MEDIA_VALKEY_PASSWORD`（重新运行 `make configure`，或添加一个由字母、数字和 `-._~` 组成的随机值）。在设置它之前，Compose 会停止并提示 "MEDIA_VALKEY_PASSWORD is not set"。内置 Valkey 用它创建 `specivo-media` 用户。
2. 使用新的 `docker-compose.yml`：它添加了这个服务，以及一个 Valkey 也会加入的内部 `media` 网络。如果 `REDIS_URL` 指向你自己的服务器，请在那里创建该用户并设置 `MEDIA_REDIS_URL`（参见配置页面）。
3. 照常运行 `docker compose up -d`。

镜像现在包含 Debian 的 `ffmpeg` 软件包，所以磁盘占用增加约 585 MB。迁移 `0110` 添加元数据列，并把已存储的录制文件标记为待处理；worker 会在一小时内探测它们。新的录制文件存放在 `attachments/meeting-media/` 下，这是媒体 worker 唯一能看到的目录。如果 ffprobe 无法把上传的文件识别为带声音的录制文件，文件会被删除，会议页面会说明原因（参见[无法读取的上传文件会被删除](configuration.md#rejected-recordings)）。已存储的录制文件在被 worker 探测时也适用这一规则，所以请先备份数据目录。`celery-media` worker 现在在自己的进程中一次只运行一个任务（`--pool=solo`）；请使用新的 `docker-compose.yml`。

录制文件通过 `GET /api/v1/projects/<key>/meetings/<n>/media/stream/` 播放，通过 `.../media/download/` 下载（即会议中的 `media.url` 和 `media.download_url`）。探测时使 ffprobe 崩溃的录制文件只能下载：`media.download_only` 为 true，`media.url` 为 null，流式播放路由返回 `409 media_download_only`。通用的附件路由对录制文件返回 `404`，对管理员也是如此。请使用新的 `nginx/default.conf`：它为这些路由添加了一个 location。如果使用自己的代理，请确保它为这些路由转发 `Range` 请求头，并且不缓存响应。

### 工作项会记住智能体是为谁创建的 {#issues-remember-whom-an-agent-created-them-for}

迁移 `0119` 添加 `issues.on_behalf_of_id`，并根据每个工作项的创建历史填充它（参见[使用专用的服务账户](../ai-agents/api-keys.md#use-a-dedicated-service-account)）。它自动运行；你不需要做任何事。智能体在本版本之前创建的不带描述的工作项没有这样的历史条目，因此不会被标记。

智能体自己的工作项现在跟随它所服务的人（参见[智能体为某个人创建的工作项](../ai-agents/api-keys.md#issues-an-agent-creates-for-a-person)）。为某个人工作的智能体，不再把自己创建但未标记的工作项算作自己的：如果它的角色只显示自己的工作项，它就看不到这些工作项了；无论什么角色，它都看不到其中的私有工作项；它也失去了仅凭作者身份才拥有的权利（解决讨论串、仅凭 *创建工作项* 权限添加文件）。要统计这些工作项，请以数据库所有者的身份运行：

```sql
SELECT i.id, i.subject, u.login
  FROM issues i JOIN users u ON u.id = i.author_id
 WHERE u.is_service_account AND u.works_for_id IS NOT NULL AND i.on_behalf_of_id IS NULL;
```

如果智能体仍然需要其中的一部分，把它们指派给它，或者给它一个能显示全部工作项的角色。只有对于一直为同一个人工作的智能体，你才可以自行把它的工作项标记给那个人：
`UPDATE issues SET on_behalf_of_id = <person id> WHERE author_id = <agent id> AND on_behalf_of_id IS NULL;`

### 数据库结构清理 {#schema-clean-up}

迁移 `0108` 使数据库与模型保持一致：两个 API 密钥列改为 `BIGINT`，`external_systems.is_active` 改为 `NOT NULL`，并删除三个未使用的索引。迁移 `0109` 把 `ai_usage_entries` 和 `agent_work_activities` 的上报程序 API 密钥列也改为 `BIGINT`。两者都自动运行；你不需要做任何事。修改列类型会在排他锁下重写表（`0108` 中是 `journals` 和 `agent_sessions`，`0109` 中是 `ai_usage_entries` 和 `agent_work_activities`），所以在大型实例上，升级可能带来几分钟的停机。

迁移 `0114` 把评论、历史条目和搜索分块的 ID 改为 `BIGINT`，删除已被其他索引覆盖的索引，并为没有索引的外键建立索引。它自动运行。它会重写 `journals`、`journal_details`、`search_sources`、`search_chunks`、`chunk_embeddings`、`attachments`、`import_id_map` 以及指向 `journals` 的表，所以这次升级比平时耗时更长；其中大部分时间花在重建 `chunk_embeddings` 的向量索引上。一旦有 ID 超出 `INTEGER` 范围，降级会被拒绝。

迁移 `0115` 把向量嵌入存储为半精度向量（`halfvec`），每个嵌入模型一个分区，每个分区有自己的向量索引。它自动运行：它复制已存储的向量（不重新生成向量嵌入）并重建向量索引，大部分时间花在后者上；之后向量嵌入占用的磁盘空间约为原来的一半。旧表要到迁移完成时才会删除，所以需要有同时容纳新旧两份数据的可用磁盘空间。降级会恢复旧表，但向量已被舍入为半精度。

## 升级到 0.17.0 {#upgrading-to-0170}

### 内置数据库现在是 PostgreSQL 19 {#the-bundled-database-is-now-postgresql-19}

除非 `.env` 中的 `SPECIVO_PG_IMAGE` 另有指定，`db` 服务现在运行 `pgvector/pgvector:pg19`。现有的内置数据库是 PostgreSQL 18，所以执行 `docker compose pull` 和 `docker compose up -d` 之后，数据库会**拒绝启动**并说明原因（参见[为什么需要脚本](#why-a-script)）；在你做出下面的选择之前，Specivo 无法运行：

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

要完全避免这次停机，请在拉取 0.17.0 **之前**把那一行加到 `.env` 中。使用[自己的数据库](configuration.md#external-database-and-redis)时没有任何变化。

## 升级到 0.16.0 {#upgrading-to-0160}

0.16.0 会执行 10 个数据库迁移，`0092` 至 `0101`。和每次升级一样，它们在 `api` 容器启动时自动运行。请先照常[备份](backup-restore.md)：第一个迁移会删除数据（见下文），没有导出文件就无法退回 0.15.0。

| 迁移 | 作用 |
|---|---|
| `0092` | 替换通知表和通知偏好表（见下文）。需要 PostgreSQL 15 或更高版本；内置镜像为 PostgreSQL 18。 |
| `0093` | 在历史上添加两个索引，加快删除用户的速度。 |
| `0094` | 记录每条工时记录的记录方式（`source`）。现有记录设为 `manual`。 |
| `0095`、`0096` | 存储实测的智能体工时和智能体工作活动。 |
| `0097` 至 `0101` | 添加代理会话相关的表和字段。`0097` 还会对部分现有连接重新分类，并清除它们的客户端名称和版本；不删除任何行。 |

### 通知功能重建，旧通知被删除 {#notifications-are-rebuilt-and-old-ones-are-deleted}

通知现在有了类型、原因以及已读和已完成状态，同一工作项上的重复事件在未读期间会合并为一组。迁移 `0092` 会**删除所有现有通知以及每个人的通知偏好**。所有人从默认设置开始，可以在[通知设置](../notifications/settings.md)中重新设置。关注的工作项发生状态和字段变更时的邮件通知现在默认**关闭**；其他邮件遵循[通知](../notifications/index.md#e-mail)中描述的新延迟和合并规则。

已读或已完成的通知在最后一次事件后 90 天删除，未读通知则在两倍于此的时间后删除。在 `.env` 中设置 `NOTIFICATION_RETENTION_DAYS` 可以调整（`0` 表示全部保留）。

通过 MCP、仓库钩子、提交命令和完成冲刺所做的评论和变更，现在会像在浏览器中所做的变更一样发送通知；工作项描述中的 @提及 会通知新被提及的人。

### 实时更新需要代理放行 WebSocket {#live-updates-need-websockets-through-your-proxy}

已登录的页面现在会在 `/ws/`（位于 `STEALTH_PREFIX` 之后）保持一个 WebSocket 连接，用于实时更新。请使用随版本发布的新 `nginx/default.conf`；其中有针对该路径的配置块。如果你用自己的文件替换了它，或者 Specivo 前面还有别的代理，请按[实时更新（WebSocket）](configuration.md#live-updates-websockets)操作：在 `/ws/` 上允许协议升级，让空闲连接保持打开的时间远超 25 秒，并原样传递 `Host`，或者把 `APP_URL` 设为人们实际使用的地址。在此之前，页面会退回到每分钟检查一次通知。如果你自己启动 uvicorn，请加上 `--ws-max-size 65536`。要关闭这项功能，设置 `REALTIME_ENABLED=false`；其他 `REALTIME_*` 设置是可选的限制项，列在[配置](configuration.md#live-updates-websockets)中。

### 自有代理之后的客户端地址 {#client-addresses-behind-your-own-proxy}

实时更新的限制按客户端地址统计连接数，审计日志和速率限制也一直需要真实的客户端地址。如果内置 nginx 前面有你自己的代理（主机上的 nginx、Caddy、Traefik、CDN），请在 `.env` 中设置 `TRUSTED_PROXY_HOPS=2`，`TRUSTED_PROXIES` 保持不变，并通过 `SPECIVO_PORT=127.0.0.1:9933` 让内置 nginx 只在回环地址上发布。如果缺少这项设置，表现就是每次登录、每条审计日志和每个会话显示的都是内置网络中的同一个地址。参见[代理之后的客户端地址](configuration.md#client-addresses-behind-a-proxy)。

### 代理会话重建 {#agent-sessions-are-rebuilt}

代理会话现在会列出每次对话及其子智能体，以及它处理过的每个工作项。升级后，只要 worker 和调度器容器在运行，Specivo 就会在后台根据已有数据构建它们。完成之前，**代理会话** 页面会显示 *正在重建代理会话*。没有 worker 时，运行一次 `docker compose exec api python -m specivo.cli.rebuild_agent_sessions --apply`。参见[重建代理会话](../ai-agents/capabilities.md#rebuilding-agent-sessions-operators)。

Specivo 不再根据时间重叠把使用数据归到某个会话。一条使用记录只凭客户端的会话 ID 归属于某个会话；没有会话 ID 的记录留在 AI 使用页面上，不出现在任何会话中。没有会话 ID 的连接则根据它们标记过的工作项关联到客户端会话。

### 0.16.0 之前由智能体记录的工时 {#time-entries-logged-by-agents-before-0160}

0.16.0 之前写入的工时记录全部标记为 `manual`，包括智能体用 `specivo_log_time` 或计时器在某个人的账户下记录的那些，所以这些工时仍然算作人的工时。要把它们标记为智能体记录，可以在[审计日志](audit-log.md)中找到写入每条记录的 MCP 调用，并在匹配结果没有歧义时打上标记：

```bash
docker compose exec api python -m specivo.cli.backfill_time_entry_source            # dry run: counts only
docker compose exec api python -m specivo.cli.backfill_time_entry_source --apply    # mark the matched entries
```

这个命令从不修改工时、日期、评论或作者，可以放心重复运行。`--since` 和 `--until`（日期）用于限定范围。如果某些记录对应的审计行已被 `AUDIT_LOG_RETENTION_MONTHS` 清除，这些记录保持 `manual`。

### 审计日志记录 REST API 写操作 {#the-audit-log-records-rest-api-writes}

使用 API 密钥或令牌通过 REST API 发出的请求，现在会记入[安全审计日志](audit-log.md#rest-api-requests)：每次写操作都会记录，读操作则记录汇总。日志行数会增加，如果你的智能体很活跃，请留意日志大小。审计日志自身的筛选器现在可以通过搜索选择事件类型、用户和项目，时间显示精确到秒。

### AI 模型价格 {#ai-model-prices}

内置的价格文件随本版本更新。原来没有价格的模型现在有了价格，已存储的相关使用数据会在 worker 首次启动时重新计价。以 `opencode-go/<model>` 或 `opencode/<model>` 上报的使用数据按模型所有者的标价计价。管理员手动设置的价格不会被改动。参见 [AI 模型价格](ai-model-prices.md)。

### `SECRET_KEY` 现在放在 `.env` 中 {#secret_key-now-lives-in-env}

Docker Compose 不再有内置的 `SECRET_KEY`，并且只从 `.env` 读取设置；`.env.local` 文件已不再使用。在 0.16.0 之前，如果 `.env` 中没有 `SECRET_KEY`，服务栈会以一个公开的默认密钥启动，用 `make configure` 安装的部署正是这种情况：它把密钥写进了 `.env.local`，而直接运行 `docker compose up -d` 从不会把它传给容器。这样一来，任何人都可以为该服务栈签发令牌。应用现在也会拒绝以占位符或源代码中公开的密钥启动。

请保留你现在使用的密钥。不要生成新的：换了密钥会让所有人退出登录，并使 Specivo 加密存储的机密信息（单点登录的客户端密钥，以及保存在单点登录会话上的 ID 令牌）无法读取。Specivo 会继续运行，但提供商列表会显示 **无法读取，请重新输入**，直到你重新输入每个客户端密钥。

如果你的服务栈一直在用旧的公开默认密钥运行，那就没有值得保留的密钥：Specivo 现在拒绝这个密钥。请生成一个新密钥（参见 [SECRET_KEY](configuration.md#secrets-secret_key)），写入 `.env`，并做好所有人需要重新登录、已存储的单点登录客户端密钥需要重新输入的准备。

在包含 `docker-compose.yml` 的目录中，执行以下步骤：

1. **确认密钥在哪里。**

    ```bash
    grep -c '^SECRET_KEY=' .env
    grep -c '^SECRET_KEY=' .env.local
    ```

    第一行输出 `1`：密钥在 `.env` 中，对它无需再做什么。如果第二条命令也输出 `1`，说明两个文件各有一个密钥。`make up` 用的是 `.env.local` 中的那个，直接运行 `docker compose` 用的是 `.env` 中的那个；用下面比较哈希的方法确认正在运行的服务栈用的是哪一个，并把它保留在 `.env` 中。

2. **如果密钥只在 `.env.local` 中，把它移过来。**用文本编辑器把整行 `SECRET_KEY=...` 复制到 `.env`。然后把 `.env.local` 中你需要的其他设置也都移到 `.env`，例如 SMTP 或 CAPTCHA 的值，或 `SPECIVO_SSO_SECRET_*` 变量，因为现在没有任何程序读取 `.env.local`。注意保护好 `.env`，等 `.env.local` 中不再有你需要的内容后把它删除：

    ```bash
    chmod 600 .env
    ```

3. **在不打印密钥的前提下检查结果。**

    ```bash
    docker compose config > /dev/null && echo ok
    ```

    输出 `ok` 表示 compose 找到了密钥。找不到时它会停止，并提示 `SECRET_KEY` 未设置。把这一行加到 `.env` 后重试。

    如果无法判断正在运行的服务栈用的是哪个密钥，可以询问容器，通过比较哈希来确认，这样密钥不会出现在屏幕上：

    ```bash
    docker compose exec api sh -c 'printf %s "$SECRET_KEY" | sha256sum'
    docker compose run --rm --no-deps -T --entrypoint sh api -c 'printf %s "$SECRET_KEY" | sha256sum'
    ```

    第一条命令询问正在运行的服务栈，第二条询问 Compose 现在从 `.env` 读到的值。哈希相同：`.env` 中就是正在使用的密钥。哈希不同：服务栈用的是另一个密钥（`.env.local`、shell 变量，或旧的默认值）。把你想保留的密钥写入 `.env`。

用 `make dev-up` 从源码启动的部署不需要任何操作：开发环境的服务栈自带密钥。

### 内置数据库和缓存服务器有了密码 {#the-bundled-database-and-cache-server-get-passwords}

在 0.16.0 之前，内置 PostgreSQL 使用固定密码 `specivo`，写在默认的 `DATABASE_URL` 中，内置 Valkey（之前是 Redis）则完全没有密码。`db` 和 `valkey` 服务不对外发布端口，但在有其他用户的主机上，任何能启动容器或能访问 Docker 网桥网络的人都可以连接。现在两者都使用随机密码，由你在 `.env` 中设置：

| 设置 | 作用 |
|---|---|
| `POSTGRES_PASSWORD` | 内置 PostgreSQL 的密码。`docker-compose.yml` 用它构造 `DATABASE_URL`，缺少时停止并提示 "POSTGRES_PASSWORD is not set"。 |
| `VALKEY_PASSWORD` | 内置 Valkey 的密码。服务器要求提供它，`docker-compose.yml` 用它构造 `REDIS_URL`（`redis://:<password>@valkey:6379/0`）。 |

密码只能由字母、数字和 `-._~` 组成，因为它们会不经编码直接写入 URL。下面的命令会生成这样的值并写入文件，不会显示出来。

PostgreSQL 只在首次创建数据目录时应用 `POSTGRES_PASSWORD`。你的数据库已经存在，密码是 `specivo`，所以只在 `.env` 中写入新值不起作用：还要在数据库内部修改密码（下文 Valkey 步骤的第 5 步会完成这件事）。Specivo 拒绝以 `specivo` 作为内置数据库的密码启动，所以这个密码不能保留。全新安装的数据目录是空的，`make configure` 会生成两个密码。Valkey 每次启动时都读取密码，所以以后修改 `VALKEY_PASSWORD` 只需重启。

在 `DATABASE_URL` 或 `REDIS_URL` 中指定的你自己的数据库或缓存服务器不受影响：这些 URL 优先于内置的默认值。如果 `.env` 为你自己的数据库设置了 `DATABASE_URL`，就不需要 `POSTGRES_PASSWORD`。只要 `valkey` 服务还在 `docker-compose.yml` 中，`VALKEY_PASSWORD` 就仍然是必需的；把它设为任意一个生成的值，或者移除该服务。

本版本还会拒绝强度不足的 `KILL_TOKEN`。这个令牌是可选的：不设置时，紧急停止开关的令牌路径处于关闭状态。如果设置了，值必须至少 32 字节，并且不能是占位符，否则 Specivo 不会启动。可以用 `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` 生成。

### 内置缓存服务器现在是 Valkey {#the-bundled-cache-server-is-now-valkey}

内置缓存服务器现在是 [Valkey](https://valkey.io) 9（`valkey/valkey:9-alpine`），不再是 Redis 7（`redis:7-alpine`）。Valkey 是采用 BSD-3 许可证的 Redis 分支，使用相同的协议，所以 Specivo 的工作方式与之前一样。内置服务也改了名：在 `docker-compose.yml` 中它叫 `valkey`，不再叫 `redis`；数据位于 `<SPECIVO_DATA_DIR>/valkey/`，不再是 `<SPECIVO_DATA_DIR>/redis/`；默认的 `REDIS_URL` 现在是 `redis://:<VALKEY_PASSWORD>@valkey:6379/0`（参见[密码一节](#the-bundled-database-and-cache-server-get-passwords)）。设置项本身仍叫 `REDIS_URL`。

Valkey 在一个新的空目录上启动，所以内置 Redis 的数据不会带过来。这些数据都是临时的：队列中等待的后台任务、速率限制计数器、缓存、MCP 代理会话、吊销标记和进行中的登录。第 7 步说明了丢失它们意味着什么。

如果 `REDIS_URL` 指向你自己的 Redis 7 或 8 服务器，可以继续使用：第 3 步中不要动那一行，第 7 步也不适用。如果旧的服务栈启动过内置的 `redis` 容器，第 2 步和第 6 步仍会移除该容器及其数据目录。本版本只更换了内置服务器。

在包含 `docker-compose.yml` 和 `.env` 的目录中，按以下顺序运行命令：

1. **停止旧的服务栈**，此时仍使用旧的 `docker-compose.yml`。记下时间：第 7 步要从这一刻算起。

    ```bash
    docker compose stop
    ```

2. **移除旧的 `redis` 容器。**新的 `docker-compose.yml` 不再声明它，所以趁旧文件还认识这个服务，现在就移除：

    ```bash
    docker compose rm -f redis
    ```

3. **编辑 `.env`。**这一次编辑涵盖三项发生变化的设置：`REDIS_URL`、密码和 `SECRET_KEY`。先看看文件里现在有什么，不要打印机密值：

    ```bash
    grep -nE '^(DATABASE_URL|REDIS_URL|POSTGRES_PASSWORD|VALKEY_PASSWORD|KILL_TOKEN)=' .env | sed -E 's/=.*/=.../'
    ```

    - **`REDIS_URL`**：如果这一行指向内置服务器（`redis://redis:6379/0` 或 `redis://valkey:6379/0`），**删除它**：Compose 现在会根据 `VALKEY_PASSWORD` 构造带密码的 URL。只有当它指向你自己的服务器时才保留。如果保留的行里还是旧主机名，`api` 容器将无法连接缓存服务器，也就无法启动。
    - **`DATABASE_URL`**：如果这一行是 `postgresql+asyncpg://specivo:specivo@db:5432/specivo`（0.16.0 之前 `make configure` 写入的值），同样**删除它**，原因相同。只有当它指向你自己的数据库时才保留。
    - **`VALKEY_PASSWORD`**：添加一个生成的密码。下面的命令会把它追加到文件中，不会打印出来：

        ```bash
        printf '\nVALKEY_PASSWORD=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
        ```

    - **`POSTGRES_PASSWORD`**：用于内置数据库。如果已有 `POSTGRES_PASSWORD=specivo` 这一行，先删除（同名的两行是错误的），再追加一个生成的密码。第 5 步会在数据库内部修改它：

        ```bash
        printf '\nPOSTGRES_PASSWORD=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
        ```

      如果 `DATABASE_URL` 指向你自己的数据库，就不需要它。
    - **`KILL_TOKEN`**：如果设置过，它必须通过新的检查（见上文）；否则请移除。

    趁文件还开着，把 [`SECRET_KEY` 现在放在 `.env` 中](#secret_key-now-lives-in-env)里关于 `SECRET_KEY` 和 `.env.local` 的修改一并完成。然后检查 Compose 是否接受这个文件：

    ```bash
    docker compose config > /dev/null && echo ok
    ```

4. **获取新文件并拉取镜像。**把你的克隆更新到该版本：它带来新的 `docker-compose.yml` 和 `nginx/default.conf`。如果你固定了版本，先在 `.env` 中设置 `SPECIVO_VERSION=0.16.0`。然后拉取：

    ```bash
    git pull        # or, to stay on the release tag: git fetch --tags && git checkout v0.16.0
    docker compose pull
    ```

    如果你改过 `docker-compose.yml`，`git pull` 可能因冲突而停止：请把你的改动移到新文件中。在无法访问互联网的主机上，不要用 `docker compose pull`，请按[离线部署](air-gapped.md)中的方法传输并加载镜像。

5. **启动新的服务栈。**要关闭第 7 步所说的吊销窗口，请等到距离第 1 步已过去 `ACCESS_TOKEN_EXPIRE_MINUTES` 分钟（默认 15）再启动。

    如果你在第 3 步为内置数据库设置了新的 `POSTGRES_PASSWORD`，请先在数据库内部修改密码。只启动数据库并等它变为健康状态（`--wait`），然后用容器自身环境中的值设置密码（密码不会出现在任何命令行上，也不会进入你的 shell 历史）：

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

    它必须输出 `ALTER ROLE`；一旦出错就会停止（`ON_ERROR_STOP`）。这条语句不会进入数据库日志。密码是在 `psql` 内部从容器环境中读取的，所以不会出现在你输入的任何命令行或 shell 历史中。使用自己的数据库时跳过这一步。容器内的 `psql` 通过本地套接字登录，不需要密码，所以即使旧密码与 `.env` 中的不同，这一步也能成功。

    然后启动全部服务。`--remove-orphans` 还会移除仍然存在的 `redis` 容器，例如你跳过了第 2 步的情况：

    ```bash
    docker compose up -d --remove-orphans
    ```

    Valkey 带着密码在新的空 `valkey/` 目录上启动。和每次升级一样，`api` 容器会应用迁移并变为健康状态。如果没有，运行 `docker compose logs api`：数据库报 `password authentication failed`，说明 `POSTGRES_PASSWORD` 与数据库内部的密码不一致（重新执行上面的 `ALTER ROLE`；旧密码 `specivo` 不能再用，Specivo 会拒绝它）；Valkey 报 `Authentication required`，说明 `.env` 中的 `REDIS_URL` 仍然指向不带密码的内置服务器（删除这一行）。

6. **删除旧的 Redis 数据。**已经没有任何程序读取 `<SPECIVO_DATA_DIR>/redis/` 了。其中的文件属于缓存服务器的用户，所以需要 `sudo`。使用默认数据目录时：

    ```bash
    sudo rm -rf ./specivo-data/redis
    ```

7. **缓存服务器清空意味着什么：**

    - Web 登录状态会保留，因为它们存储在数据库中。MCP 智能体会自行开始新的会话。仍在队列中等待的后台任务会被丢弃。
    - 吊销标记和被封禁的访问令牌不会带过来。在第 1 步之前的最后 `ACCESS_TOKEN_EXPIRE_MINUTES` 分钟（默认 **15**）内退出或吊销的会话，在其访问令牌过期之前可能重新可用。从第 1 步算起，让 API 保持停止 `ACCESS_TOKEN_EXPIRE_MINUTES` 分钟后再执行第 5 步，就能关闭这个窗口：届时吊销之前签发的所有访问令牌都已过期。
    - 升级时正在进行的登录（例如尚未完成的单点登录）必须重新开始。

### 运行时版本 {#runtime-versions}

镜像现在运行 Python 3.14，构建时使用 Node 24；内置缓存服务器是 Valkey 9（`valkey/valkey:9-alpine`），不再是 Redis 7。`docker compose pull && docker compose up -d` 会处理好镜像；缓存服务器请按上面 Valkey 一节的步骤操作。如果从源码运行 Specivo，需要 Python 3.14 或更高版本。外部 Redis 可以保持原样。

## 升级到 0.13.0 {#upgrading-to-0130}

### pg_trgm 和 btree_gist 扩展 {#the-pg_trgm-and-btree_gist-extensions}

迁移会创建两个 PostgreSQL 扩展：`pg_trgm`，用于[相似工作项建议](../issues/creating.md#similar-issues)；`btree_gist`，用于 [AI 模型价格](ai-model-prices.md)。内置数据库不需要任何操作。使用外部数据库时，执行迁移的角色需要对数据库有 `CREATE` 权限（两者都是受信任的扩展，不需要超级用户）；在 Azure flexible server 上，请先把 `pg_trgm` 和 `btree_gist` 加入 `azure.extensions`。参见[配置](configuration.md)。

### AI 模型价格取代智能体成本表 {#ai-model-prices-replace-the-agent-cost-tables}

未使用的 `agent_token_logs` 和 `model_cost_configs` 表及其未挂载的 API 路由被删除。新的 [AI 模型价格](ai-model-prices.md)表用内置价格表填充；每个模型的第一个内置价格从 2000 年 1 月 1 日起生效，所以较早的使用数据也能计价。

### 补全链接图 {#fill-in-the-link-graph}

工作项上的“提及于”和维基页面上的“链接来源”来自一张存储下来的链接图。新写入和编辑过的文本在保存时建立链接。升级后，或恢复较早的导出文件后，每个从未完整索引过的项目都会自动重建：有一个每小时运行的后台任务负责把重建加入队列，所以只要 worker 和调度器容器在运行，你就不需要做任何事。项目设置中的 **链接图** 卡片会显示 **上次重建：**，在重建运行之前则显示 **尚未建立索引——已排队重建**。

没有 worker 和调度器时，运行一次以下命令，为已有内容建立链接：

```bash
docker compose exec api python -m specivo.cli.rebuild_links
```

项目管理者也可以在[项目设置 → 搜索](../wiki/history-linking.md#the-project-link-graph)中用 **重建链接图** 按项目执行同样的操作。

### 元数据值会被校验 {#metadata-values-are-validated}

元数据架构现在会拒绝不符合架构的值，无论来自工作项页面、REST API 还是 AI 智能体。只检查本次保存所修改的内容：如果某个工作项已有的值不符合架构，它仍然可以编辑，但对该字段的写入会被拒绝，直到值符合架构为止（对于 `commits` 这样的列表，向其追加内容也算写入）。详情见[哪些内容会被拒绝](../metadata/values.md#what-is-refused)。之前写入过短值或格式错误值的智能体，现在会收到指明字段的错误。

升级前不必修复任何内容。升级后，请列出其值不符合架构的工作项并加以修正，这样人和智能体才能继续写入这些字段：

```bash
docker compose exec api python -m specivo.cli.admin metadata-check
docker compose exec api python -m specivo.cli.admin metadata-check --project ACME
```

它按项目和架构输出有多少工作项未通过、涉及哪些字段，以及工作项编号。它从不输出值，也不做任何修改。收紧架构之后请再运行一次。

### 工作流字段规则开始生效 {#workflow-field-rules-apply}

通过管理 API 创建的字段规则（每个状态下的必填字段或只读字段）现在会被强制执行，在每次保存工作项时生效，并且只判断本次保存所修改的内容。没有规则的实例不会有任何变化。引用未知字段的规则会被拒绝。参见[字段规则](../issues/statuses-workflow.md#field-rules)。

## 升级到 0.11.0 {#upgrading-to-0110}

0.11.0 版本把 Redmine 导入从 Specivo 中移了出去。Specivo 现在只负责加载导入包；导入包由迁移工具生成。对于从未执行过直接导入的实例，没有任何变化。

### 直接的 Redmine 导入已移除 {#the-direct-redmine-import-is-removed}

`import_data --source redmine`、`make import-redmine` 和 `importers` extra 都已移除，导入源插件钩子也一并移除。要从其他系统迁移，请参见[从其他系统导入](importing.md)；对于 Redmine，请使用 [Redmine 迁移工具](https://github.com/specivo/redmine-migration-tool/blob/main/docs/migrating-from-redmine.md)，它会生成一个可由 `python -m specivo.cli.import_data --source bundle` 加载的导入包。请更新使用旧选项的脚本和定时任务。

### 加载导入包之前，先为早先的直接导入重设键 {#re-key-an-earlier-direct-import-before-loading-a-bundle}

如果你用旧的直接导入方式导入过，那些行是以脱敏后的数据库 URL 为键的，而导入包以其清单中指定的实例为键。请先把它们移到导入包的键下，这样导入包就会接续之前的导入，而不是重复导入：

```bash
# Move the scope (leave out --yes first for a dry run that checks and counts)
python -m specivo.cli.admin import-map rename --system redmine \
    --from 'postgresql://redmine:***@db.internal/redmine' --to tracker.example.com --yes
# Then load the tool's bundle as a continuation of that import
python -m specivo.cli.import_data --source bundle --path /data/exports/redmine --continue-import
```

运行 `import-map list` 可查看当前的键。[导入包格式](https://github.com/specivo/specivo/blob/main/docs/import-bundle/v1.md)说明了 `source.system` 和 `source.instance`。

## 升级到 0.10.0 {#upgrading-to-0100}

0.10.0 版本新增了单点登录和三个迁移（0041 至 0043），入口脚本会在启动时应用它们。要保持原有的工作方式，不需要配置任何内容：在添加提供商之前，单点登录处于关闭状态，已登录的人保持登录。请检查以下各项。

### 内置服务栈新增 `proxy` 网络 {#the-bundled-stack-gets-a-proxy-network}

请使用新的 `docker-compose.yml`。它把 `nginx` 和 `api` 放到一个新网络 `proxy` 中，nginx 使用固定地址 `10.213.47.2`，这样 Specivo 在从 `X-Forwarded-For` 读取客户端地址时，就只信任这一个地址（参见[代理之后的客户端地址](configuration.md#client-addresses-behind-a-proxy)）。

- 如果 `docker compose up -d` 因 "Pool overlaps" 停止，说明这个网段在你的主机上已被占用。在 `.env` 中把 `SPECIVO_PROXY_SUBNET` 和 `SPECIVO_NGINX_IP` 设为空闲的网段和地址，然后重新运行。
- 如果你维护自己的 Compose 文件，请以同样的方式添加该网络，或者把 `TRUSTED_PROXIES` 设为你的代理的地址。`TRUSTED_PROXIES` 为空时，连接的来源地址就被当作客户端：在代理之后，所有人就会共用一个速率限制桶，在审计日志中也都是同一个地址。
- 如果内置 nginx 前面还有别的代理（Caddy、Traefik、CDN），请设置 `TRUSTED_PROXY_HOPS=2`。只有列在 `TRUSTED_PROXIES` 中的代理才能指明客户端地址，`TRUSTED_PROXY_HOPS` 则说明连续有几层这样的代理。
- 如果你用自己的文件替换了 `nginx/default.conf`，请保留 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`。你还可以沿用内置文件中新的 `specivo_no_query` 访问日志格式：访问日志不再包含查询字符串，因为其中可能带有单点登录的 code 和 state，以及链接中的一次性令牌。如果想清除这些信息，请删除或轮换旧的访问日志。

### 退出登录的方式变了 {#signing-out-changed}

- **退出登录** 按钮现在是一个向 `/logout/` 发送 POST 请求的表单。指向 `/logout/` 的书签或链接会打开“退出登录？”页面，不会让任何人退出登录。
- `POST /api/v1/auth/logout/` 返回 `200` 和 `{"end_session_url": ...}`，不再是 `204`。除非会话来自支持在提供商一侧退出登录的单点登录提供商，否则该值为 `null`。严格检查 `204` 的脚本必须接受 `200`。
- 退出登录现在会立即结束服务器上的会话并吊销其访问令牌。以前两者在过期之前一直有效。
- 重置密码（无论通过邮件、由管理员操作还是从命令行）会结束该账户的所有会话。

### 管理员 API 密钥的能力缩小 {#administrator-api-keys-do-less}

以下操作使用管理员的 API 密钥会被以 `403` 拒绝，错误码为 `api_key_not_allowed`：重置密码、解锁或重新启用用户、创建普通用户或管理员（仍然允许创建服务账户）、为其他用户创建密钥，以及修改单点登录设置。用密钥做这些事的自动化流程必须改为以已登录管理员的身份运行。参见[管理员密钥不能做什么](../ai-agents/api-keys.md#what-an-administrators-key-cannot-do)。

### 停用用户 {#deactivated-users}

管理员可以停用和重新启用用户（**管理 → 用户**，在用户的页面上）。停用会结束该用户的所有会话并关闭其 API 密钥；重新启用不会让这些密钥恢复可用。

### 如果要启用单点登录 {#if-you-turn-on-single-sign-on}

- 先设置 `APP_URL`：重定向地址和退出登录地址都由它构造。
- 存储在 Specivo 中的客户端密钥用由 `SECRET_KEY` 派生的密钥加密。如果轮换了 `SECRET_KEY`，请打开每个提供商，重新输入其客户端密钥。把 `.env` 和数据库导出文件一起备份；参见[备份与恢复](backup-restore.md#what-depends-on-secret_key)。
- 在你的身份提供商处登记重定向 URI；如果使用后端通道登出（back-channel logout），还要登记对应的 URI。参见[单点登录](single-sign-on/index.md)。
- 给自己留一条回来的路：[重新进入系统](configuration.md#single-sign-on-getting-back-in)。

这些迁移还会移除用户表中未使用的 `github_id` 和 `google_id` 列。

## 升级到 0.9.0 {#upgrading-to-090}

0.9.0 版本新增 8 个迁移（0033 至 0040），入口脚本会像对待其他迁移一样在启动时应用它们。大部分内容不需要任何操作，但有几件事值得在升级后处理或检查。

### 容器不再以 root 身份运行 {#the-containers-no-longer-run-as-root}

`api` 和 Celery 容器，以及你通过 `docker compose exec api ...` 运行的命令，现在都以非特权用户 `specivo`（UID/GID `10001`）运行。请使用新的 `docker-compose.yml`：其中的 `init-data` 服务会在 `api` 启动之前以 root 身份运行一次。它把数据目录下应用自己的子目录 `attachments/`、`avatars/`、`models/`、`state/` 和 `logs/app/` 交给应用，包括旧版本以 root 身份写在那里的文件；如果 `.bootstrap.json` 还在原处，它会把文件移到 `state/` 中。首次启动时，如果附件目录很大，这可能需要一点时间；之后的启动会跳过已经属于应用的目录。

- 运行 `docker compose up -d` 之前先停止应用容器，做法见[拉取并重启](#2-pull-and-restart)：旧的 `celery-worker`、`celery-embeddings` 或 `celery-beat` 容器还在运行时，不能运行 `init-data`。
- 它不会进入已经属于应用的目录。如果它报告某个这样的目录中有属于 root 的文件，请停止所有应用容器，然后运行 `docker compose run --rm init-data fix-permissions --all`。

- 数据目录本身仍属于 root（或属于你），`logs/`、`postgresql/`、`valkey/` 和 `logs/nginx/` 也一样：应用无法修改数据目录顶层的条目。
- 应用的日志文件从 `logs/specivo.log` 移到了 `logs/app/specivo.log`。旧文件留在原处；不再需要时请自行删除。
- 如果某个应用目录是符号链接、位于另一个文件系统上或属于其他用户，`init-data` 不会动它，只记录一条警告。请把目标目录直接挂载到该路径而不要使用符号链接，或者自己对它运行 `sudo chown -R 10001:10001`。
- 如果你维护自己的 Compose 文件，请添加 `init-data` 服务并让 `api` 依赖它，或者在启动新镜像之前自己准备好这些目录：`cd <SPECIVO_DATA_DIR> && sudo mkdir -p attachments avatars models state logs/app` 和 `sudo chown -R 10001:10001 attachments avatars models state logs/app`。否则 api 会在启动时记录一条警告，上传也会失败。
- 挂载到应用容器中的其他主机目录（自定义主题或错误页面目录、存放导入文件的目录）必须能被 UID `10001` 读取。
- 要完全不经过 root 步骤运行，请在 `docker-compose.override.yml` 中为 `init-data`、`api` 和各 Celery 服务设置 `user: "10001:10001"`；这时 `init-data` 不做任何改动。镜像也支持只读根文件系统（`read_only: true`，外加一个用于 `/tmp` 的 `tmpfs`）。
- 镜像现在有自己的 `HEALTHCHECK`，所以 `docker ps` 会显示每个 Specivo 容器的健康状态。

### 重建搜索索引 {#rebuild-the-search-index}

现在，在任何搜索模式下都能搜索 `ACME-42` 这样的工作项编号。旧文本需要重新索引之后，其中对某个编号的*提及*才能被搜到，所以迁移会把索引标记为需要重建。在你执行重建之前，仍然可以按工作项自己的编号找到它。请重建一次：

- 在 Web 界面中，进入 **管理 → 设置**，点击 **立即重建索引**；或者
- 从命令行执行：

  ```bash
  docker compose exec api python -m specivo.cli.reindex_fts
  ```

重建索引分小批进行，所以期间 Specivo 可以照常使用。升级后编辑的文本会在保存时被索引。按钮旁边的提示显示“搜索语言已更改”，它与语言设置使用的是同一个标记；重建完成后提示会消失。

### 评论可被搜索，索引随每次变更更新 {#comments-become-searchable-and-indexing-follows-every-change}

在 0.9.0 之前，评论要等有人运行向量嵌入回填之后才能被任何搜索找到，编辑过的工作项和维基页面在语义搜索中保留的还是旧文本。现在每次变更都在保存时被索引：关键词搜索立刻就能看到，新的 `celery-embeddings` 容器会在几秒后补上语义搜索所需的向量嵌入。参见[内容如何被索引](semantic-search.md#how-content-is-indexed)。

- 迁移 0037 让现有评论可以通过关键词搜索到。它遵循你的 `SEARCH_INDEX_COMMENTS`、`SEARCH_MIN_COMMENT_LENGTH` 和 `SEARCH_EXCLUDE_BOT_COMMENTS` 设置。无需任何操作。
- 请使用新的 `docker-compose.yml`：它添加了 `celery-embeddings` 服务，在单个进程中运行嵌入任务，因此模型只加载一次（`EMBEDDING_WORKER_CONCURRENCY`，默认 `1`）。如果你维护自己的 Compose 文件，请添加该服务，或者设置 `EMBEDDING_QUEUE=celery`，让 `celery-worker` 运行这些任务。它挂载的是同一个数据目录，所以模型文件不需要移动。
- 如果你使用语义搜索，请在升级后运行一次回填，让评论和升级前所做的编辑也得到向量嵌入。回填还会索引每个附件（包括没有描述的附件和维基页面上的附件），并删除被你的设置排除在外的评论分块。没有模型文件时，它只写入关键词分块并给出说明，这没有害处：

  ```bash
  docker compose exec api python -m specivo.cli.backfill_embeddings
  ```

  如果你设置过定时回填，现在不再需要了。
- `make download-model`、`make backfill-embeddings`、`make reindex-fts` 和 `make import-data` 现在在当前目录所对应服务栈的 `api` 容器中运行，所以在发行包中也能使用。模型下载命令现在是 `python -m specivo.cli.download_model`，它会校验校验和；发行包中的 `configure.py` 移到了 `scripts/configure.py`。

### 语义搜索有了向量索引 {#semantic-search-gets-a-vector-index}

迁移 0038 在已存储的向量嵌入上构建 HNSW 索引，这样语义搜索和混合搜索就不必再把查询与每个分块逐一比较（参见[向量索引](semantic-search.md#vector-index)）。

- 索引用 `CREATE INDEX CONCURRENTLY` 构建：构建期间 Specivo 照常工作，但迁移要等它完成，`api` 容器的启动也就要等它完成。几万个分块需要几秒钟（在笔记本电脑上，10 万个分块约 30 秒），数百万个分块需要几分钟。可以先用 `docker compose exec db psql -U specivo -d specivo -c "SELECT count(*) FROM chunk_embeddings"` 统计分块数量。
- 当索引能放进 PostgreSQL 的 `maintenance_work_mem`（默认 64 MB；按每个分块约 2 KB 估算）时，构建会快得多。放不下时 PostgreSQL 会记录一条提示。大型部署可以在升级期间调高它，例如执行 `ALTER SYSTEM SET maintenance_work_mem = '1GB'; SELECT pg_reload_conf();`，升级后再改回去。
- 要用上这个索引，需要 pgvector 0.8 或更高版本，内置的 `pgvector/pgvector:pg18` 镜像已满足要求。使用外部数据库时，用 `SELECT extversion FROM pg_extension WHERE extname = 'vector'` 检查。
- 如果构建被中断，下次启动时会删除构建到一半的索引并重新构建。

### 只支持内置嵌入模型 {#only-the-bundled-embedding-model}

管理员 API 不能再注册嵌入模型：只支持内置的本地模型 `multilingual-e5-small`，不支持托管的（自带密钥的）提供商。迁移 0039 只保留一个默认模型；如果旧版本留下了不止一个模型，它会保留本地模型作为默认模型。如果默认模型属于其他提供商，语义搜索会保持关闭，日志中会提示一次；要恢复本地模型，参见[更换模型](semantic-search.md#changing-the-model)。

### 检查工时记录权限 {#check-time-tracking-permissions}

读取工时记录现在需要项目中的 **查看工时记录** 权限，记录工时需要 **记录工时** 权限。在 0.9.0 之前，任何能打开项目的人都能读取其中的工时记录。升级后：

- **Reporter**（报告者）和内置的 **Non member**（非成员）角色不再能看到任何工时。如果希望某个角色的成员能看到，请为该角色添加 **查看工时记录**。
- 迁移会为 **Agent** 角色授予 **查看工时记录**，这样服务账户可以读回自己记录的工时。这只适用于名称仍为 *Agent* 的角色。如果你给它改过名，或者为智能体创建了自己的角色，请自行授予该权限。
- 拥有全部权限的 **Manager** 以及 **Developer**（开发者）没有变化。
- 任何有 **记录工时** 但没有 **查看工时记录** 的自定义角色，可以记录工时，但记录之后自己看不到。请在 **管理 → 角色** 下检查你的自定义角色。

参见[工时记录](../projects/time-tracking.md#who-can-do-what)。

### 新的角色和追踪器设置 {#new-role-and-tracker-settings}

**管理 → 角色** 和 **管理 → 追踪器** 是新增的页面。角色现在有 *用户可见性* 和 *工时记录可见性* 两项设置，追踪器可以设为 **默认私有**。所有现有角色和追踪器的初始值都保持目前的行为（所有人可见、所有工时记录可见、非私有），所以在你编辑之前不会有任何变化。参见[角色能看到什么](../projects/index.md#what-a-role-can-see)和[默认私有](../issues/creating.md#private-by-default)。

### 使用浏览器 cookie 的脚本需要 CSRF 令牌 {#scripts-that-use-browser-cookies-need-a-csrf-token}

通过登录 cookie 认证的调用，现在在修改密码、退出登录、退出全部会话、吊销会话以及 `/api/v1/auth/` 下任何其他会改变状态的请求中，都必须发送 `X-CSRF-Token` 请求头；只有四个本来就不需要会话的请求例外：登录、刷新令牌、忘记密码和重置密码。它的值是 Specivo 在任何 `GET` 请求中设置的 `csrf_token` cookie。没有它的请求会被以 `403 CSRF validation failed` 拒绝。Web 界面会自动发送这个请求头。

对于使用 API 密钥或 `Authorization: Bearer` 请求头的客户端，没有任何变化；脚本和智能体本来就应该用这种方式认证。

### 过长的 Markdown 会被拒绝 {#longer-markdown-is-refused}

工作项描述、评论、维基页面、版本描述或重复工作项的描述现在最多可容纳 **262,144 个字符**。超出时保存会被拒绝，并提示这个上限。已存储的超长内容（例如导入的内容）保持原样，并以纯文本显示。格式化耗时过长的文本也以纯文本显示。参见[大小和复杂度限制](../reference/markdown.md#size-and-complexity-limits)。

### 搜索分页有上限 {#search-paging-is-capped}

REST 搜索端点会以 `422` 拒绝大于 1000 的 `offset`，MCP 搜索工具接受的 `limit` 为 1 到 50。需要翻到更深处的客户端应当改为缩小查询范围。Web 搜索页面会把 offset 限制在上限内，而不是报错。

### 导入命令重命名 {#import-command-renamed}

`python -m specivo.cli.import_redmine` 改名为 `python -m specivo.cli.import_data`。请更新按名称调用旧模块的脚本或定时任务。从 0.11.0 起，直接的 Redmine 导入已经移除；参见[升级到 0.11.0](#upgrading-to-0110)。

Redmine 导入还会带入匿名访问和非成员访问、角色的可见性设置以及追踪器的默认私有设置。它绝不会打开实例范围的匿名访问开关。

### 你可能注意到的其他变化 {#other-changes-you-may-notice}

- 附加在你看不到的工作项上的文件，现在返回“未找到”而不是开始下载；项目的共享版本对无法打开该项目的人隐藏。
- 在 Markdown 中，`![chart](chart.png)` 这样的纯文件名会链接到同名附件。参见[按文件名链接到附件](../issues/attachments.md#link-to-an-attachment-by-filename)。
- 导入的账户可以保留原来的密码。这项功能默认关闭，直到你在 `LEGACY_PASSWORD_ALGORITHMS` 中列出某种算法；参见[配置](configuration.md#imported-passwords)。

### 邮箱域名统一存储形式（迁移 `0233`） {#one-stored-form-for-email-domains-migration-0233}

账户的邮箱地址现在以小写 IDNA 形式存储域名（`user@bücher.example` 存储为 `user@xn--bcher-kva.example`）；`@` 之前的部分按原样保留。同一地址的两种形式现在视为同一个地址，登录、SSO 和 SCIM 匹配以及“地址已被占用”检查都是如此。迁移 `0233` 分批重写已存储的地址，绝不合并账户。如果两个账户分别以两种形式持有同一个邮箱，两者都保持不变，迁移日志会按用户 ID 指出它们（`users.email: user X and user Y hold the same mailbox ...`）：请逐对手动处理。在处理之前，SSO 和 SCIM 不会选中其中任何一个账户。域名不是合法 IDNA 的地址保持原样，并记入日志。
