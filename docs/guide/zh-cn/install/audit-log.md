---
description: 安全审计日志：Specivo 记录什么、不记录什么，保留多久，管理员如何查阅，以及其中包含的个人数据。
---

# 安全审计日志 {#security-audit-log}

Specivo 会保存一份安全审计日志，记录登录、访问权限变更、管理操作、单点登录与预配，以及 AI 智能体通过 MCP 所做的一切。每个安装实例都会记录，无需开启任何开关。管理员可在 **管理 → 审计日志** 中查阅，也可通过 API 读取。

## 记录的内容 {#what-is-recorded}

每一行包含时间、**事件类型**（一个代码，例如 `login_failure` 或 `scim_user_created`）、执行操作的账户，以及请求的来源：客户端地址、请求 id 和浏览器或客户端名称（user agent）。涉及某个项目或对象的行还会注明该项目或对象。**详情**中保存 id、标识、计数和简短名称；参见[详情中保存的内容](#what-the-details-hold)。

查看器把事件类型归入以下类别：

| 类别 | 包含的内容 |
|---|---|
| 登录 | 密码登录及其失败、被拒绝的凭据（`auth_failure`）、密码重置与修改、电子邮件地址变更。 |
| 访问 | 被拒绝的权限检查（`access_denied`）、通过 API 查看资源、搜索、项目成员和群组变更、角色的创建、修改或删除（参见[角色和权限](roles.md#audit-log)）、匿名访问设置。 |
| 智能体 | 只有智能体才会通过 MCP 做的事：读取和列出工作项、维基页面、项目、成员和版本，以及创建或修改工作项、评论、维基页面、版本、关联、重复模式、工时记录和 AI 订阅。 |
| 工作项和维基 | 附件、维基页面的删除与恢复、冲刺的开始与完成、标签、被丢弃的计时器。由智能体写入的行会标记 **MCP**。 |
| 管理 | 项目标识重命名、仓库集成迁移到另一个提供方、元数据模式变更、账户停用、货币的启用或停用、报告货币变更、汇率的添加、编辑、删除或导入、汇率设置以及汇率获取的开启或关闭、AI 模型价格的添加、修改或删除、内置价格的加载、管理员对他人 AI 订阅的添加、修改或删除、AI 订阅自助服务的开启或关闭、嵌入模型的停用，以及后台向量嵌入回填的启动。管理员对用户的操作（创建、锁定、重置密码、API 密钥）归在“访问”类别下，事件类型为 `member_change`。 |
| 单点登录 | 单点登录的登录及其失败、账户的创建、关联或取消关联、角色同步、提供方配置。 |
| 预配 | SCIM 用户和群组变更、被拒绝的 SCIM 请求、SCIM 令牌变更。 |
| 会话 | 被撤销的会话、单点登录登出（包括后端通道登出）、身份提供方拒绝续期的会话。 |
| AI 使用 | 以他人名义记录的 AI 使用、被所有者以外的人修改的条目、从报告中排除或重新纳入的条目、被删除的条目、价格变更后重新计算的成本，以及智能体通过 MCP 记录或修改的 AI 使用。 |
| API 请求 | API 密钥或 bearer 令牌通过 REST API 所做的操作：每一次写入（`api_request`）及其读取的汇总（`api_key_used`）。参见 [REST API 请求](#rest-api-requests)。 |

每一次 MCP 工具调用都会被记录，其详情中带有 `source: mcp`，并包含该次调用的客户端地址、请求 id 和 user agent。一次调用的行在调用应答之后不久写入（大约十分之一秒或更久），而不是在应答之前。在高负载下或数据库无法访问时，部分行可能被丢弃；这时 `api` 会记录一条警告，写明被丢弃的事件类型和数量，但绝不包含这些行的内容。

### REST API 请求 {#rest-api-requests}

智能体通过 MCP 所做的一切都是逐次调用记录的。使用 API 密钥或 bearer 令牌（在 `Authorization` 请求头中发送的访问令牌）通过 REST API 发出的请求同样会被记录，`/api/v1/` 下的所有路由都由同一套机制处理：

| 事件 | 写入时机 | 详情 |
|---|---|---|
| `api_request` | 每次写入一行：`POST`、`PUT`、`PATCH` 和 `DELETE`，请求被拒绝时也会写入 | `method`、`route`（路由模板，例如 `/api/v1/issues/{issue_ref}/`）、`status`（HTTP 状态码）、`auth`（`api_key` 或 `token`）、使用密钥时的 `api_key_id` 和 `api_key_name`，以及 `params`：指明对象的路径参数（工作项标识、项目标识、维基 slug、各种 id）。成功的写入总是单独占一行。一分钟内被拒绝的写入超过 60 次后，其余的会合并为一行 `api_request` 汇总（见下文） |
| `api_key_used` | 每个密钥（或令牌）每五分钟一行，针对其读取：`GET` 和 `HEAD` | `reads`（次数）、`routes`（该时间窗内读取过的每个路由模板及其次数）、`statuses`（按 HTTP 状态统计的读取次数）、`refused`（以错误状态应答的读取次数）、`ips` 和 `user_agents`（该时间窗内出现过的每个客户端地址和 user agent 及其次数，因此即使在第一个位置的时间窗之内，密钥在第二个位置被使用也会显现出来）、`window_seconds` |

与其他行一样，`api_request` 行会注明账户、客户端地址、user agent 和请求 id；当调用属于某个代理会话时，还会注明该会话（并计入该会话的调用总数）。路由指明了项目时，该行也会注明项目，但 `404` 除外：它可能意味着调用方无权查看该项目，这时项目标识只保留在 `params` 中。在查看器中，这些行带有 **API** 徽标，并在“资源”列中显示 `METHOD route`。

被拒绝的写入会连同其状态一起记录：`403`、`404`、`409` 或 `422` 表明某个密钥在试探。只有被拒绝的请求才计入每分钟 60 行的上限，因此一连串垃圾请求绝不会把真正的写入挤出日志。超出上限的拒绝会在该分钟结束时合并为一行汇总：`summary: true`、`writes`（次数）、`routes`（`METHOD route` 及其次数）、`statuses`、`ips` 和 `user_agents`。请求体、查询字符串和 `Authorization` 请求头从不存储，原始路径也不存储，只存储模板和上面列出的参数。该行在响应发出之后、在独立的事务中写入；如果写入失败，请求本身已经成功，失败信息会进入应用日志。
没有 Valkey 时，读取时间窗和汇总时间窗按服务器进程分别维护，每一次被拒绝的写入都单独占一行。每个时间窗最多列出 50 个地址、50 个 user agent 和 50 个路由；其余的计入 `ips_omitted`、`user_agents_omitted` 和 `routes_omitted`。

以下内容不在这里记录：通过浏览器会话发出的请求（它们有登录事件）、接收工具批量数据并按批次自行记录一次的端点（AI 使用和智能体动态的接收、Hermes 事件），以及因凭据被拒绝的请求（那是 `auth_failure`）。

## 不记录的内容 {#what-is-not-recorded}

- **人们在网页界面中对工作项和维基页面的编辑。** 在浏览器中编辑工作项、发表评论或修改维基页面都不是审计事件。使用 API 密钥或令牌通过 REST API 进行同样的编辑则会记录为 `api_request`，但不含其内容。这些变更保存在工作项的历史记录和维基页面的版本中，并注明由谁在何时所做；使用密钥进行的编辑或智能体通过 MCP 进行的编辑在两处都有记录。
- **成功的权限检查。** 打开你有权查看的页面不会写入任何内容；被拒绝的检查才会写入（`access_denied`）。
- **不带凭据的请求。** 已登出的浏览器标签页、爬虫或端口扫描器调用 API 不会写入任何内容，仅仅是过期了的浏览器会话也不会。
- **重复的拒绝。** 已出示但被拒绝的凭据（错误的令牌，或者无效、未启用或已过期的 API 密钥）会记录为 `auth_failure`，按客户端地址和原因每分钟记录一次，而不是每次请求记录一次。API 和 MCP 的拒绝分开计数，来自 MCP 端点的拒绝会标记 **MCP**。当被拒绝的密钥确实存在时（它未启用、已过期，或者使用它的地址不在其 IP 允许列表中），该行的详情会指明它（`api_key_id`），并且每个密钥单独计数。在 MCP 会话期间被拒绝的密钥，会连同被拒绝的那次调用的地址和请求 id 一起记录。
- 对公开项目的**匿名读取**。

## 查阅日志 {#reading-it}

**管理 → 审计日志**（`/admin/audit-log/`）按从新到旧的顺序列出事件。时间按你的时区显示，精确到秒；把鼠标悬停在某个时间上可以看到它的 UTC 时间，便于与服务器日志对照。某一行上的**显示**会展开它的详情、请求 id 和 user agent。此后已被删除的用户或项目显示为 `#` 加上其 id。

![审计日志的筛选栏，包含类别、事件类型、用户、项目、起始、截止和 IP 地址](../../assets/img/audit-log.webp)

可以按**类别**、**事件类型**、**用户**、**项目**、**起始**、**截止**和 **IP 地址**筛选。事件类型、用户和项目是搜索字段：输入几个字母，然后选择一条建议（选中的值显示为一个带清除按钮的标签）。事件类型只提示所选类别下的类型，用户会在所有账户中搜索登录名和显示名称，项目会在所有项目（包括已归档的项目）中搜索标识和名称。**起始**和**截止**接受一个日期和一个可选的、带秒的时间，均按你的时区计算：只填日期时，范围从 00:00:00（起始）到当天结束（截止）；填了时间则精确到该时间，截止包含那一整秒。未填起始日期时，页面显示最近 7 天：**起始**字段会自动填入对应的日期，筛选栏下方也有一行提示说明这一点。要查看更早的记录，选择更早的日期；清空该字段则不设下限。

列表下方的计数最多数到 1,000：匹配更多行的筛选显示为 `1000+`，你仍然可以继续翻页（超过这个数之后，每一页都计数到该页末尾）。统计大型日志的全部行需要数秒；要得到准确的数字，请缩小日期范围或增加筛选条件。

地址中保留可读的值（`login=alex`、`project=ACME`、`event_type=login_failure`、`date_from=2026-11-27&time_from=14:05:09`，或 `date_from=2026-11-27T14:05:09`），因此链接可以分享。已不属于任何账户的登录名仍然有效：页面会显示提到它的事件（管理员对该账户的操作、提到它的失败登录），以及曾经使用该登录名的账户所做的操作。已删除或已重命名的项目的标识也是如此：页面会显示曾经使用该标识的项目的事件。如果日志中没有任何内容提到某个登录名或标识，会在对应字段下方给出提示。

### 从账户页面进入 {#from-an-accounts-page}

在 **管理 → 用户 →（某个账户）** 中，该账户上次登录的时间（个人账户的**上次登录**）或上次 API 调用的时间（服务账户的**上次 API 调用**）是一个链接。它会打开本日志，并按该账户的登录名筛选（对服务账户，还会筛选到它的 API 请求），起点为该时间按你的时区往前一小时，因此无需调整筛选条件就能看到对应的条目。把鼠标悬停在该时间上，可以看到带秒的时间、你的时区和 UTC 时间。从未登录过的账户显示**从未**，没有链接。在 API 请求纳入审计之前发出的调用（参见 [REST API 请求](#rest-api-requests)）没有可以定位到的行。

同一页面上的**动态**链接会打开仪表盘的**近期动态**信息流，并且只显示该账户的内容：它的工作项变更、评论、维基编辑、工时记录和关联的提交中你有权查看的部分（对服务账户则是**智能体**信息流）。两者合起来就能回答“这个密钥做了什么”：审计日志显示每一次调用，动态信息流显示它所做的变更。

同样的数据可通过 `GET /api/v1/admin/audit-logs/` 获取，支持的筛选参数有 `event_type`、`event_types`（需要多个时重复该参数）、`user_id`、`login`、`project_id`、`ip_address`、`after`、`before`、`offset` 和 `limit`。每个条目都带有 `user_login` 和 `project_key`。未知的事件类型或登录名会返回 `422`。

不带 `after` 时，API 读取 `before`（或当前时间）之前的 7 天，与页面一致。当你查询某个人或某个地址（`user_id`、`login` 或 `ip_address`）时，它会读取全部历史，因为调查需要每一个事件；传入 `all_time=true` 时也是如此。响应会在 `after`（没有下限时为 `null`）和 `before` 中给出实际读取的范围。

`total_count` 在 1,000 行以内是精确值。超过之后它是一个下限，`total_is_lower_bound` 为 `true`：计数停在 1,000 之后的一行，或者当你请求的那一页的末尾更远时，停在该页末尾之后的一行。以 `offset < total_count` 为条件的循环仍能取到每一页，但更清楚的判断是 `has_more`：只要该页之后还有行，它就为 `true`。

只有实例管理员可以读取日志。管理员的 API 密钥可用于该 API；仅限于部分项目的密钥则不行。

## 保留期限 {#retention}

默认保留 **12 个月**的记录，按完整的自然月计算：在 2026 年 11 月 4 日，保留下来的最早一天是 2025 年 11 月 1 日。一个每日任务（worker 启动时也会运行）会删除更早的月份。可以通过环境变量修改，之后重启整套服务：

| 变量 | 含义 |
|---|---|
| `AUDIT_LOG_RETENTION_MONTHS` | 在当前月份之前要保留的审计日志的完整月数。默认 `12`。`0` 表示全部保留。 |

这个设置有意不放在管理页面中：安全证据保留多久，不应当能够从管理员的会话或 API 密钥中更改。

凭据代理有自己的一份记录（`credential_audit_logs`：发给智能体用于外部系统的每一个凭据，以及每一次撤销）。默认保留 **24 个月**，计算方式相同，更早的行由每日任务删除：可设置 `CREDENTIAL_AUDIT_RETENTION_MONTHS`（`0` 表示全部保留，参见[配置](configuration.md)）。每次删除了行的运行都会在本日志中写入一行 `credential_audit_purged`，即使该次运行后面的某一批失败也会写入。清理按行的存在时间计算，而不是按凭据的有效期：一个在保留期过后仍然有效的凭据会丢失其签发记录，因此保留期应长于你签发的最长有效期的凭据。

日志存储在 `security_audit_logs` 表的按月分区中，因此删除一个月的数据很快。该表还有一个默认分区，用于接收尚无分区的月份的行；正因为有它，PostgreSQL 分离某个月份时必须在表上持有一个短暂的排他锁。任务等待这个锁时，新的审计行（几乎每个请求都会写一行）也要等待，因此任务最多等待一秒，只在那一条语句期间持有锁，否则就放弃，第二天再试。让它等待的是对整个日志的长时间读取（不带日期、不加筛选的审计查询）。一直处于繁忙状态的月份会被 worker 记录为错误。已分离但未删除的月份（某次运行中途停止）会在下一次运行时删除。日志是数据库的一部分，因此[备份](backup-restore.md)中包含它。

## 详情中保存的内容 {#what-the-details-hold}

对象的 id、标识、slug、名称和标题（文件名、页面标题、冲刺名称）、代码、计数、账户的登录名、群组名称，以及截断到 500 个字符的搜索文本。绝不包含令牌、密钥或任何作为密码输入的内容，也绝不包含工作项、评论、描述或维基页面的正文。

失败的登录只有在登录名对应一个已存在的账户时才会记录该登录名；否则该行写的是 `login_known: false`，这样误输到登录名字段中的密码就不会被存储。密码重置请求对地址的处理方式相同：只有当地址与某个账户匹配时才会存储，否则该行写的是 `email_known: false`。

### 电子邮件地址变更 {#email-address-changes}

| 事件 | 账户 | 详情 |
|---|---|---|
| `email_change_requested` | 本人 | `new_email`、`address_in_use`（另一个账户正在使用该地址：未发送链接）、`resend` |
| `email_change_failed` | 本人 | `reason`：密码错误、未在身份提供方处重新登录，或者确认链接已被使用、已被替换、已取消、已过期，或其地址在此期间被另一个账户占用 |
| `email_changed` | 本人，或管理员 | `by`（`user` 或 `admin`）、`target_user_id`、`target_login`、`old_email`、`new_email`；由本人进行的变更还会加上 `revoked_sessions` |

与任何请求都不匹配的确认链接不会写入任何内容。参见[你的个人资料](../getting-started/your-profile.md#changing-your-email-address)。

### 仓库提供方变更 {#repository-provider-changes}

| 事件 | 账户 | 详情 |
|---|---|---|
| `repository_provider_changed` | 保存该变更的人 | `old_provider`、`new_provider`、`old_repository`、`new_repository`、`secret_rotated`；该行会注明项目和集成（`repository_integration` 及其 id） |

更改集成的提供方会给它一个新的 webhook URL 和一个新的密钥；密钥本身从不记录。对仓库集成的其他编辑不是审计事件。参见[仓库集成](../integrations/repositories.md#change-the-provider)。

### 货币 {#currencies}

| 事件 | 账户 | 详情 |
|---|---|---|
| `currency_toggled` | 管理员 | `code`、`is_active` |
| `reporting_currency_changed` | 管理员，或项目经理 | `scope`（`instance` 或 `project`）、针对项目时的 `project_key`、`old`、`new`；项目的 `null` 表示它跟随实例 |

保存一个已经设置好的值不会写入任何内容。参见[货币与报告货币](currencies.md)。

### 开发链接 {#development-links}

| 事件 | 账户 | 详情 |
|---|---|---|
| `development_link_detached` | 解除关联的人 | `issue`、`item_type`（`commit` 或 `pull_request`）、`item_id`、`item`（提交的 SHA，或 `#N` / `!N`）、`repository`；该行会注明项目和工作项 |
| `development_link_moved` | 移动它的人 | 同上，另加 `target_issue` 和 `target_project_id` |

通过 API 把某个提交或拉取请求从一个工作项上解除关联，或移到另一个工作项。提交信息和拉取请求标题从不记录。参见[仓库集成](../integrations/repositories.md#correcting-links-detach-and-move)。

### 汇率 {#exchange-rates}

| 事件 | 账户 | 详情 |
|---|---|---|
| `exchange_rate_created` | 管理员 | `rate_id`、`rate_date`、`base`、`quote`、`rate`、`source`（`manual`） |
| `exchange_rate_updated` | 管理员 | 同上，另加 `changes`：每个发生变化的字段及其 `old` 和 `new` |
| `exchange_rate_deleted` | 管理员 | 被删除的汇率：`rate_id`、`rate_date`、`base`、`quote`、`rate`、`source` |
| `exchange_rates_imported` | 管理员 | `rows`、`created`、`updated`、`unchanged`、`date_from`、`date_to` |
| `exchange_rates_fetch_toggled` | 管理员 | `enabled`、`url` |
| `exchange_rate_settings_changed` | 管理员 | `changes`：`pivot`、`max_age_days` 或 `fetch_url`，各带 `old` 和 `new` |

CSV 预览、被拒绝的导入以及保存未改动的值都不会写入任何内容。每日获取本身不是审计事件；它最近一次的结果显示在管理页面上。参见[汇率](exchange-rates.md)。

### AI 模型价格 {#ai-model-prices}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_model_price_created` | 管理员 | `price_id`、`provider`、`model`、`currency`、`effective_from`、`effective_to`、`source`（`admin`）、`is_active`、`prices`（每项已设置的每 100 万 token 价格）；当它终止了该模型的上一个价格时，还有 `closed_price_id` |
| `ai_model_price_updated` | 管理员 | 同上，另加 `changes`：每个发生变化的字段（`effective_to`、`is_active`、`aliases`、`note`）及其 `old` 和 `new` |
| `ai_model_price_deleted` | 管理员 | 被删除的价格，内容同 `ai_model_price_created` |
| `ai_model_prices_seeded` | 管理员；由 worker 在启动时加载时则为空 | `as_of`（内置列表的日期）、`inserted`、`closed`、`history_inserted`、`aliases_updated`、`unchanged`、`skipped`（均为计数） |

保存未改动的值，以及加载一份不引起任何变化的内置列表，都不会写入任何内容。安装实例的首次加载在数据库迁移中执行，不纳入审计。参见 [AI 模型价格](ai-model-prices.md)。

### AI 订阅 {#ai-subscriptions}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_subscription_created` | 管理员 | `subscription_id`、`target_user_id`、`target_login`（持有该订阅的人）、`provider`、`plan_key`、`plan_name`、`tool_slugs`、`amount`、`currency`、`billing_period`、`starts_on`、`ends_on` |
| `ai_subscription_updated` | 管理员 | 同上，另加 `changes`：每个发生变化的字段及其 `old` 和 `new`；备注的变化只显示为 `notes: {"changed": true}` |
| `ai_subscription_deleted` | 管理员 | 被删除的订阅，内容同 `ai_subscription_created` |
| `ai_subscription_member_added` | 管理员 | 公司席位套餐中的一个席位：`subscription_id`、`plan_name`、`member_id`、`target_user_id`、`target_login`（该成员）、`starts_on`、`ends_on` |
| `ai_subscription_member_updated` | 管理员 | 同上，另加 `changes`：`starts_on` 或 `ends_on` 及其 `old` 和 `new` |
| `ai_subscription_member_removed` | 管理员 | 被移除的席位，内容同 `ai_subscription_member_added` |
| `ai_subscriptions_self_service_toggled` | 管理员 | `enabled` |
| `ai_subscriptions_changed` | 智能体通过 MCP 所用密钥对应的账户（`specivo_ai_subscriptions` 的添加、更新、终止或删除，以及席位操作） | `tool: "ai_subscriptions"`、`source: "mcp"`、`op`、`subscription_ids`、`target_login`（谁的订阅；公司套餐则为空）、变更时发生变化的 `fields`，以及针对席位时的 `member_id` |

只有管理员对**他人**订阅的变更，或对公司席位套餐的变更，才会记录为 `ai_subscription_*`。公司套餐的事件没有 `target_login`，并会加上 `seat_count`；对其席位的每一次变更都会记录。人们对自己订阅的变更，以及管理员对自己订阅的变更，不会记录；但通过 MCP 进行的每一次变更都是 `ai_subscriptions_changed`，与智能体的每一次工具调用一样。备注从不复制到日志中。参见 [AI 订阅](ai-subscriptions.md)。


### AI 计费账户 {#ai-billing-accounts}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_billing_account_created` | 管理员 | `account_id`、`slug`、`name`、`kind`、`owner`（`instance`，或拥有它的人的登录名）、`owner_user_id`、`payer`、`reimburse_share`、`route_patterns`、`tool_slugs`、`default_cost_type`、`is_active` |
| `ai_billing_account_updated` | 管理员 | 同上，另加 `changes`：每个发生变化的字段及其 `old` 和 `new` |
| `ai_billing_account_deactivated` | 管理员 | 内容同 `ai_billing_account_updated`，在变更把账户停用时写入 |
| `ai_usage_payer_default_changed` | 更改该项目设置的人 | `project_key`、`old`、`new`（`employer`、`employee` 或 `none`）、`entries` 和 `changed`（检查过的和被更改的使用条目数） |
| `ai_billing_accounts_changed` | 智能体通过 MCP 所用密钥对应的账户（`specivo_ai_billing_accounts` 的创建、更新或停用） | `tool: "ai_billing_accounts"`、`source: "mcp"`、`op`、`account_ids`、`owner`，以及更新时发生变化的 `fields` |

对公司账户的每一次变更都会记录，管理员对**他人**个人账户的变更也会记录。人们对自己账户的变更不会记录，但通过 MCP 进行的每一次变更都是 `ai_billing_accounts_changed`。当某次变更导致使用记录重新计价时，还会写入 `ai_usage_costs_recomputed`。参见 [AI 计费账户](ai-billing-accounts.md)。

### 项目 AI 提供方 {#project-ai-providers}

| 事件 | 账户 | 详情 |
|---|---|---|
| `project_ai_provider_changed` | 管理员 | `op`（`set` 或 `removed`）、`project_key`；对于 `set` 还有 `provider`、`model`、`host`（基础 URL 的主机）和 `api_key`（`set`、`kept` 或 `removed`；密钥本身从不记录） |

参见[概念提取](../projects/index.md#concept-extraction-ai)。

### AI 报销申请 {#ai-reimbursement-claims}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_reimbursement_claim_submitted` | 提出申请的人 | `claim_id`、`holder_user_id`、`holder_login`、`month`（`YYYY-MM`）、`currency`、`total`、`entries`、`status_from`、`status_to` |
| `ai_reimbursement_claim_withdrawn` | 提出申请的人 | 同上 |
| `ai_reimbursement_claim_approved` | 管理员 | 同上，另加 `changed_entries`：自申请提出以来被编辑、重新计价或移除的条目 |
| `ai_reimbursement_claim_rejected` | 管理员 | 同上，另加 `reason_given`（原因本身从不复制到日志中） |
| `ai_reimbursement_claim_paid` | 管理员 | 同上 |
| `ai_reimbursement_claim_exported` | 下载该 CSV 的人 | 同上，另加 `format` |
| `ai_reimbursement_claims_changed` | 智能体通过 MCP 所用密钥对应的账户（`specivo_ai_reimbursement_claims`） | `tool: "ai_reimbursement_claims"`、`source: "mcp"`、`op`、`claim_ids`、`holder` |

这些事件属于 **AI 使用**类别，只有 `ai_reimbursement_claims_changed` 例外（**智能体**）。草稿的创建、刷新和删除不会记录。参见 [AI 计费账户](ai-billing-accounts.md#reimbursement-claims)。

### AI 支出预算 {#ai-spend-budgets}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_spend_budget_created` | 设置该预算的人 | `budget_id`、`target`（`billing_account` 或 `payer`）、`account_id`、`account_slug`、`owner`（`instance` 或所有者的登录名）、`payer`、`amount`、`currency`、`thresholds`、`is_active` |
| `ai_spend_budget_updated` | 修改它的人 | 同上，另加 `changes`：每个发生变化的字段及其 `old` 和 `new` |
| `ai_spend_budget_deleted` | 移除它的人 | 内容同 `ai_spend_budget_created` |
| `ai_spend_budget_alert_sent` | 无（每小时检查） | 同上，另加 `month`（`YYYY-MM`）、已达到的 `thresholds`、`spend` 和 `recipients`（向多少人发送了邮件） |
| `ai_spend_budgets_changed` | 智能体通过 MCP 所用密钥对应的账户（`specivo_ai_spend_budgets`） | `tool: "ai_spend_budgets"`、`source: "mcp"`、`op`、`budget_ids`、`target` |

针对公司账户和付款方的预算总是会记录，管理员对**他人**预算的变更也会记录；人们对自己预算的变更不会记录，通过 MCP 进行的除外。前三个事件属于**管理**类别，`ai_spend_budget_alert_sent` 属于 **AI 使用**，`ai_spend_budgets_changed` 属于**智能体**。参见 [AI 计费账户](ai-billing-accounts.md#budgets-and-alerts)。

### AI 使用 {#ai-usage}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `ai_usage_logged_for_other` | 记录该使用的账户 | `entry_id`、`target_user_id`、`target_login`（这是谁的使用）、`source`、`tool`、`provider`、`model`、`usage_date`、`project_key`、`issue`、`reporter_api_key_id`；当上报工具为它已替该人记录过的条目发送新的合计值时，还有 `status: "updated"` 和 `revision`（没有新内容的重复发送不会写入任何内容） |
| `ai_usage_updated_by_other` | 修改他人条目的人 | 同上，另加 `changes`：每个发生变化的字段及其 `old` 和 `new`；评论的变化只显示为 `comments: {"changed": true}` |
| `ai_usage_billing_overridden` | 手动设置或清除某个条目的计费账户的人（自己的条目或他人的条目） | 该条目，同上，另加 `override`（`set` 或 `cleared`）、`changes`（`billing_method`、`billing_account_id`、`payer` 和 `cost_type` 中每个发生变化的字段，各带 `old` 和 `new`）和 `billing_account`（`old` 和 `new` 的账户 slug）。与其他字段一起进行的变更，仍会为那些字段写入 `ai_usage_updated_by_other` |
| `ai_usage_excluded`、`ai_usage_included` | 把该条目从报告中排除或重新纳入的人 | 该条目，同上 |
| `ai_usage_deleted` | 删除该条目的人 | 该条目，另加它的 `tokens` 和 `cost_type` |
| `ai_usage_logged`、`ai_usage_changed` | 智能体账户，通过 MCP（`specivo_log_ai_usage`；`specivo_ai_usage` 更新、排除或纳入某个条目） | `tool: "log_ai_usage"` 或 `"ai_usage"`、`source: "mcp"`，以及 `entry_id`；记录的条目还会加上 `target_login`、`tool`、`model`、`usage_date`、`project_key` 和 `issue`，变更则加上其 `op` 和发生变化的 `fields` |
| `ai_usage_costs_recomputed` | 启动重新计算的管理员 | `provider`、`models`、`from`、`to`、`entries`（读取数）、`changed`，以及边际成本和 API 等价价值按货币统计的 `before` / `after` 合计 |
| `agent_activity_purged` | 无（每日的工作动态清理，参见[配置](configuration.md)中的 `AGENT_ACTIVITY_RETENTION_DAYS`） | `cutoff`（保留的第一天）、`retention_days`、`deleted`、`stopped_early`（剩余部分由下一次运行删除） |

人们通过网页或 REST API 为自己记录的使用不在这里记录：他们随时可以看到自己的条目。通过 MCP 记录的则会记录（`ai_usage_logged`），与智能体的每一次工具调用一样。评论是自由文本，从不复制到日志中；提示词、代码或文件名也绝不会随 AI 使用一起存储。

### 会议录制文件 {#meeting-recordings}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `meeting_media_uploaded`、`meeting_media_deleted` | 上传或删除该录制文件的人或智能体 | `number`（会议的编号），上传时还有 `replaced`、类型和大小；智能体的行会加上 `on_behalf_of` |
| `meeting_media_expired` | 无（每日保留期任务） | `number`、`retention_days` |
| `meeting_media_rejected` | 无（探测发现上传的文件无法读取并将其删除） | `number`、`attachment_id`、`reason`、`main_side` |
| `meeting_media_played` | 播放该录制文件的人 | `number`、`attachment_id`、`api_key_id`（浏览器会话则为空）；智能体的行会加上 `on_behalf_of`，自主智能体的行会加上 `autonomous` |
| `meeting_media_downloaded` | 下载该录制文件的人 | 同上；范围不包含第一个字节时有 `partial`；重复请求被计入本行时有 `suppressed` |

这些行会注明项目和会议，从不注明文件名。它们在文件发送之前写入，而不是在传输结束时写入，因此长时间的下载或暂停的播放器不会延迟对应的行。

播放器会用许多小的范围请求来获取录制文件，因此 `meeting_media_played` **按账户、API 密钥、录制文件、客户端地址和小时（UTC）各写入一次**：该小时内的第一个请求写入这一行，其余请求不写入任何内容，也不计数。同一小时内从第二个地址播放会写入第二行（同一个 IPv6 /64 内的地址算作一个）。一个人的浏览器会话和他的 API 密钥分开计算。对该流的任何 `GET` 都算数，包括以 `416` 应答的请求。

`meeting_media_downloaded` **每次下载写入一次**：针对的是以文件第一个字节应答的那个请求（没有 `Range` 请求头，或者范围包含第 0 个字节，无论写法如何）。同一账户、API 密钥和地址在一分钟内对同一录制文件的多次下载会计入下一行（`suppressed`），而不是逐一写入。下载路由上的其他每一个范围请求（分段下载或续传下载的其余部分，或者除第一个字节以外的几乎整个文件）会写入带 `partial` 的一行，按账户、API 密钥、录制文件、地址和小时各一次，其重复请求会被计数。以 `400` 或 `416` 拒绝的请求不发送任何内容，也不写入下载行。`HEAD` 请求两种事件都不写入。

该流也会把整个文件发送给任何请求它的人；这样的请求记录为 `meeting_media_played`，而不是下载。这两个事件说明的是使用了哪条路由，而不是客户端保留了文件的多少内容。

因调用方无权打开会议，或因会议没有录制文件而被拒绝的请求，两种事件都不写入。如果智能体被拒绝仅仅是因为它为之工作的人无权打开该会议，则改为写入 `on_behalf_of_refused`（权限 `view_meetings`）。

当缓存服务器（Valkey）无法访问时，Specivo 无法跨 worker 区分重复的请求。这时每个 worker 自行维护 `meeting_media_played` 的小时窗口：每个 worker、账户、API 密钥、录制文件、地址和小时最多一行，但绝不会一行都没有。下载行遵循同样的规则：每个 worker 维护自己的时间窗口（整个文件下载为一分钟，部分下载为一小时），并把它省略的下载次数作为 `suppressed` 计入同一键的下一行。如果 worker 先停止，这个计数就会丢失；这种情况会记录为警告。

### 会议片段链接 {#meeting-passage-links}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `meeting_passage_links_dropped` | 删除该片段或替换该转录稿的人或智能体 | `number`（会议的编号）和 `conversation_id`（其转录稿的 id）、`trigger`（`delete` 或 `replace`），以及 `links`：每个被移除链接的 `id`、其目标的 `kind`（`issue` 或 `wiki_page`）、`target_id` 和 `project_id`；智能体的行会加上 `on_behalf_of`，自主智能体的行会加上 `autonomous` |

当某个片段链接到工作项或维基页面时，它不能被删除，它的转录稿也不能在不带 `force` 的情况下被替换。目标无法触及的链接（回收站中的维基页面，或所属模块已关闭的项目中的条目）则不会阻止这两种操作：没有人能手动移除这样的链接，因此删除或替换操作会把它连同片段一起移除。由于页面可以恢复、模块也可以重新开启，每一次这样的移除都会记录在这里，并附上被带走的链接。本来就不会阻止任何操作的链接（被否决的建议、未确认的工作项标识链接）不会列出，没有移除此类链接的删除或替换也不会写入任何内容。一行最多列出 200 个链接；移除数量更多的替换会写入多行。

该行属于**工作项和维基**类别。它不在转录稿的历史记录中，后者是会议读者可以看到的。

### 代理会话和 Hermes 接收器 {#agent-sessions-and-hermes-receivers}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `agent_session_linked` | 智能体账户，通过 MCP（`specivo_agent_session` 设置客户端会话 id 或正在处理的工作项） | 会话，以及（归入工作项所在项目的）工作项；当工作项被清除时（`issue_ref=""`），`issue_cleared` 保存它原来的标识。清除一个没有工作项的会话不会写入任何内容 |
| `notifications_updated` | 智能体账户，通过 MCP（`specivo_notifications` 把通知标记为已读或已处理：`read`、`done`、`read_all`） | `tool: "notifications"`、`source: "mcp"`、`op`、它指明的 `ids`、`issue_ref` 或 `project_key`，以及 `updated`（更改了多少条）；指明了工作项或项目时，归入该工作项所在的项目或该项目 |
| 带 `action: "agent_works_for_changed"` 的 `member_change` | 管理员 | `target_user_id`、`target_login`（该智能体）、`works_for_id` 和 `previous_works_for_id` |
| `hermes_receiver_created`、`hermes_receiver_updated`、`hermes_receiver_deleted` | 管理该接收器的人 | 该接收器 |
| `hermes_event_rejected` | 无（发送方未登录） | 事件被拒绝的原因 |
| `agent_session_started`、`agent_session_ended` | 接收器的账户 | 会话，来自 Hermes 事件 |
| `agent_tool_called`、`agent_approval_requested`、`agent_approval_resolved`、`agent_subagent_started`、`agent_subagent_stopped` | 接收器的账户 | 该步骤：工具名称、状态和它指明的标识，绝不包含发送给工具的内容或工具返回的内容 |

参见 [Hermes 事件](../ai-agents/hermes-events.md)和[代理会话](../ai-agents/capabilities.md#agent-sessions)。

### 重复模式 {#recurring-patterns}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `recurring_author_refused` | 该模式的作者（生成器运行时无人登录） | 该模式、其项目、`reason`（`author_inactive`，或 `author_not_permitted` 并附上所缺的权限 `add_issues` 或 `set_issues_private`）和 `skipped`，即本次运行跳过了多少次生成。每次跳过了内容的生成运行写入一行；参见[重复任务](../projects/recurring-tasks.md#when-the-author-leaves) |
| `recurring_pattern_taken_over` | 接管该系列（通过网页、REST 或 MCP）并成为其现任作者的人 | 该模式、其项目、`previous_author_id` 和 `previous_author_person_id`（如果前任作者是智能体，则为当时为它记录的那个人）；调用方本来就是作者时不写入，除非调用方是一个智能体，且它现在为之工作的人已不是当时为它记录的那个人，或者最后的写入者是一个因重新指派而被停止的智能体。作为作者的智能体在被转给另一个人之后对其系列的编辑，也会写成这个事件 |
| `recurring_pattern_written_by_other` | 保存了非本人创作的模式、跳过了其中某次重复项或删除了该模式的人 | 该模式、其项目、`action`（`update`、`override`、`skip`、`split` 或 `delete`）、`author_id`、`author_person_id`、`on_behalf_of`（写入者为智能体时，它为之工作的人）；更新时有 `fields`，覆盖、跳过和拆分时有 `occurrence_at`，拆分时有 `new_pattern_id` |
| 针对 `recurring_pattern` 的 `access_denied` | 试图接管该系列的人 | 该模式、其项目、其本人所缺的权限（`add_issues` 或 `set_issues_private`）、`action` `take_over` 和 `author_id`；有节流。因智能体为之工作的人缺少权限而被拒绝时，改为写入 `on_behalf_of_refused` |
| 针对 `recurring_pattern` 的 `on_behalf_of_refused` | 创建或最后保存该模式的智能体（生成器运行时无人登录） | 该模式、其项目、`reason`（`on_behalf_of_inactive`、`on_behalf_of_not_permitted` 并附上所缺权限，或 `on_behalf_of_reassigned`）、`author_id`，以及 `via`：智能体创建了该模式时为 `author`，它最后保存了别人的模式时为 `last_writer`。按智能体和模式节流 |
| `reason` 为 `on_behalf_of_reassigned` 的 `on_behalf_of_refused` | 创建或最后保存该模式的智能体（生成器运行时无人登录） | 其项目、`on_behalf_of`（智能体保存该模式时所代表的人）和 `works_for`（它现在为之工作的人，或为空）。当智能体已在为别人工作，而某次生成运行跳过了内容时写入，其节流方式与该智能体的其他 `on_behalf_of_refused` 行相同；参见[重复任务](../projects/recurring-tasks.md#through-an-ai-agent) |

### 嵌入模型 {#embedding-models}

| 事件 | 账户 | 详情 |
|---|---|---|
| `embedding_model_retire_requested` | 发送 `DELETE` 的管理员 | `model_id`、`model_name`、`task_id`、`restarted`（重新启动了一次失败或丢失的停用）；通过 API 密钥时还有 `api_key_id`、`agent_session`，以及 `on_behalf_of` 或 `autonomous` |
| `embedding_model_retired` | 无（worker 任务） | `model_id`、`task_id`、`requested_by`（管理员的 id）、`dropped`（被删除分区的表）、`autonomous` |
| `embedding_model_retire_failed` | 无（worker 任务） | `model_id`、`task_id`、`requested_by`、`error`（只有错误名称和代码）、`autonomous`；在最后一次尝试失败时写入，以及该模型是或被设为默认模型时写入 |
| `embedding_backfill_started` | 启动回填的管理员 | `model_id`、`model_name`、`task_id`、`reembed`、`restart`，以及与上面相同的密钥主体信息 |

这些行会注明模型（`embedding_model` 及其 id）。参见[更换模型](semantic-search.md#changing-the-model)和[为已有内容建立索引](semantic-search.md#index-existing-content)。

### 凭据审计记录 {#credential-audit-trail}

| 事件 | 账户 | 详情 |
|---|---|---|
| `credential_audit_purged` | 无（每日的凭据审计清理，参见[配置](configuration.md)中的 `CREDENTIAL_AUDIT_RETENTION_MONTHS`） | `cutoff`（保留的第一天）、`retention_months`、`deleted`、`stopped_early`（剩余部分由下一次运行删除） |

该行注明的是这份记录（`credential_audit_log`，没有 id），属于**管理**类别。

## 个人数据 {#personal-data}

审计日志中包含个人数据，每一位实例管理员都可以读取：

- 它所记录的人和智能体的**客户端地址（IP）**和 **user agent**。
- 执行操作或被操作的账户的**登录名**。
- 电子邮件变更事件中的**电子邮件地址**：旧地址和新地址，以及请求变更到的地址。
- 人和智能体输入的**搜索文本**（最多 500 个字符）。

保留期限不要超过你的实际需要，在隐私声明中提及该日志，并在答复有关某人数据的请求时把它包含在内。在反向代理之后，请设置 [`TRUSTED_PROXIES`](configuration.md#client-addresses-behind-a-proxy)，让日志记录的是客户端的地址，而不是代理的地址。
