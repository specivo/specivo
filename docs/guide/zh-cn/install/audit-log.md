---
description: 了解 Specivo 安全审计日志会记录哪些事件、不记录哪些操作、默认保留多久、管理员如何查看和筛选，以及日志中包含哪些个人数据。
---

# 安全审计日志 {#security-audit-log}

Specivo 的安全审计日志记录登录、访问权限变更、管理操作、单点登录（SSO）与账户预配，以及 AI 智能体（AI agent）通过 MCP 执行的所有操作。每个实例都会记录，无需开启。管理员可以在 **管理 → 审计日志** 中查看，也可以通过 API 读取。

## 记录哪些内容 {#what-is-recorded}

每条记录包含时间、**事件类型**（一个代码，例如 `login_failure` 或 `scim_user_created`）、执行操作的账户，以及请求来源：客户端地址、请求 ID 和浏览器或客户端名称（User-Agent）。涉及某个项目或对象的记录还会注明该项目或对象。**详情** 中保存各类 ID、编号、标识、计数和简短名称，参见[详情中包含的内容](#what-the-details-hold)。

审计日志页面把事件类型归入以下类别：

| 类别 | 包含内容 |
|---|---|
| 登录 | 密码登录及登录失败、被拒绝的凭据（`auth_failure`）、密码重置与修改、电子邮件地址变更。 |
| 访问 | 被拒绝的权限检查（`access_denied`）、通过 API 查看资源、搜索、项目成员和用户组变更、角色的创建、修改或删除（参见[角色与权限](roles.md#audit-log)）、匿名访问设置。 |
| 智能体 | 仅由智能体通过 MCP 执行的操作：读取和列出工作项（Issue）、维基（Wiki）页面、项目、成员和版本，以及创建或修改工作项、评论、维基页面、版本、关联、重复模板、工时记录和 AI 订阅。 |
| 工作项和维基 | 附件、维基页面的删除与恢复、冲刺（Sprint）的开始与完成、标签、被丢弃的计时器。由智能体写入的记录带有 **MCP** 标记。 |
| 管理 | 项目标识重命名；代码仓库集成改用其他提供商；元数据架构变更；账户停用；货币的启用或停用；报表货币变更；汇率的添加、编辑、删除或导入；汇率设置以及自动获取汇率的开启或关闭；AI 模型价格的添加、修改或删除；内置价格表的加载；管理员对他人 AI 订阅的添加、修改或删除；AI 订阅自助功能的开启或关闭。管理员对用户的操作（创建、锁定、重置密码、API 密钥）归入“访问”类别，事件类型为 `member_change`。 |
| 单点登录 | 单点登录的登录及失败、账户的创建、关联或解除关联、角色同步、提供商配置。 |
| 预配 | SCIM 用户和用户组变更、被拒绝的 SCIM 请求、SCIM 令牌变更。 |
| 会话 | 被撤销的会话、单点登录退出（包括 back-channel 退出）、身份提供商（IdP）拒绝续期的会话。 |
| AI 使用 | 以他人名义记录的 AI 使用、由非所有者修改的条目、被排除出报表或重新纳入的条目、被删除的条目、价格变更后重新计算的费用，以及智能体通过 MCP 记录或修改的 AI 使用。 |
| API 请求 | API 密钥或 bearer 令牌通过 REST API 执行的操作：每次写入（`api_request`）以及读取的汇总（`api_key_used`）。参见 [REST API 请求](#rest-api-requests)。 |

每次 MCP 工具调用都会记录，详情中带有 `source: mcp`，并包含该次调用的客户端地址、请求 ID 和 User-Agent。

### REST API 请求 {#rest-api-requests}

智能体通过 MCP 执行的操作会逐次调用记录。使用 API 密钥或 bearer 令牌（放在 `Authorization` 请求头中的访问令牌）通过 REST API 发出的请求同样会记录，`/api/v1/` 下的所有路由都由同一套机制处理：

| 事件 | 写入时机 | 详情 |
|---|---|---|
| `api_request` | 每次写入记录一条：`POST`、`PUT`、`PATCH` 和 `DELETE`，请求被拒绝时也会记录 | `method`、`route`（路由模板，例如 `/api/v1/issues/{issue_ref}/`）、`status`（HTTP 状态码）、`auth`（`api_key` 或 `token`）、使用密钥时的 `api_key_id` 和 `api_key_name`，以及 `params`：指明对象的路径参数（工作项编号、项目标识、维基 slug、各类 ID）。成功的写入总有单独的一条记录。一分钟内被拒绝的写入超过 60 次后，其余的会合并为一条 `api_request` 汇总记录（见下文） |
| `api_key_used` | 针对读取请求（`GET` 和 `HEAD`），每个密钥（或令牌）每 5 分钟记录一条 | `reads`（次数）、`routes`（时间窗口内读取过的每个路由模板及其次数）、`statuses`（按 HTTP 状态码统计的读取次数）、`refused`（返回错误状态码的读取次数）、`ips` 和 `user_agents`（时间窗口内出现过的每个客户端地址和 User-Agent 及其次数，因此即使密钥在第一个位置的时间窗口内又从另一处被使用，也能看出来）、`window_seconds` |

`api_request` 记录与其他记录一样，会注明账户、客户端地址、User-Agent 和请求 ID；如果调用属于某个智能体会话，还会注明该会话（并计入会话的调用总数）。路由中指明了项目时，记录也会注明项目，`404` 除外：`404` 可能意味着调用方无权查看该项目，这时项目标识只保留在 `params` 中。在审计日志页面中，这些记录带有 **API** 徽标，“资源”列显示 `METHOD route`。

被拒绝的写入会连同状态码一起记录：出现 `403`、`404`、`409` 或 `422`，说明有密钥在试探。只有被拒绝的请求才计入每分钟 60 条的上限，因此大量垃圾请求不会把真正的写入挤出日志。超出上限的拒绝会在这一分钟结束时合并为一条汇总记录：`summary: true`、`writes`（次数）、`routes`（`METHOD route` 及其次数）、`statuses`、`ips` 和 `user_agents`。请求体、查询字符串和 `Authorization` 请求头从不保存，原始路径也不保存，只保存路由模板和上面列出的参数。这条记录在响应发出之后写入，使用独立的事务；如果写入失败，请求本身已经成功，失败信息会写入应用日志。没有 Valkey 时，读取窗口和汇总窗口按服务器进程分别维护，每次被拒绝的写入都会单独记录一条。每个窗口最多列出 50 个地址、50 个 User-Agent 和 50 个路由，其余的计入 `ips_omitted`、`user_agents_omitted` 和 `routes_omitted`。

以下请求不在此记录：使用浏览器会话发出的请求（它们有登录事件可查）；接收工具批量提交、每批自行记录一次的端点（AI 使用和智能体活动的接收端点、Hermes 事件）；因凭据问题被拒绝的请求（记为 `auth_failure`）。

## 不记录哪些内容 {#what-is-not-recorded}

- **用户在 Web 界面中对工作项和维基页面的编辑**。在浏览器中编辑工作项、发表评论或修改维基页面，不属于审计事件。使用 API 密钥或令牌通过 REST API 做同样的编辑，则会记为 `api_request`，但不含内容。这些变更保存在工作项的历史记录和维基页面的修订版本中，包括修改人和修改时间；使用密钥或由智能体通过 MCP 做的编辑，两处都有记录。
- **通过的权限检查**。打开你有权查看的页面不会写入任何记录；检查被拒绝时才会记录（`access_denied`）。
- **不带凭据的请求**。已退出登录的浏览器标签页、爬虫或端口扫描器调用 API 时不会写入任何记录，浏览器会话只是过期的情况也一样。
- **重复的拒绝**。凭据提交后被拒绝（令牌错误，或 API 密钥无效、已停用或已过期）时，记为 `auth_failure`，按客户端地址和原因每分钟记录一次，而不是每个请求一次。API 和 MCP 的拒绝分开计数，来自 MCP 端点的带有 **MCP** 标记。
- 对公开项目的 **匿名读取**。

## 查看日志 {#reading-it}

**管理 → 审计日志**（`/admin/audit-log/`）按时间倒序列出事件。时间按你的时区显示，精确到秒；把鼠标悬停在时间上可以看到对应的 UTC 时间，便于与服务器日志对照。点击某条记录上的 **显示**，可以展开详情、请求 ID 和 User-Agent。记录产生之后被删除的用户或项目，显示为 `#` 加其 ID。

![审计日志筛选栏，包含类别、事件类型、用户、项目、起始、截止和 IP 地址](../../assets/img/audit-log.webp)

可以按 **类别**、**事件类型**、**用户**、**项目**、**起始**、**截止** 和 **IP 地址** 筛选。事件类型、用户和项目是搜索字段：输入几个字母，再从建议中选择（选中的值显示为带清除按钮的胶囊标签）。事件类型只提示所选类别下的类型；用户按登录名和显示名称在所有账户中搜索；项目按标识和名称在所有项目中搜索，包括已归档的项目。**起始** 和 **截止** 接受一个日期和一个可选的时间（含秒），均按你的时区计算：只填日期时，起始从 00:00:00 算起，截止到当天结束；填了时间则精确匹配，截止包含那一整秒。未指定起始日期时，页面显示最近 30 天的记录；清空该字段则不设下限。

地址栏中的参数保持可读（`login=alex`、`project=ACME`、`event_type=login_failure`、`date_from=2026-11-27&time_from=14:05:09`，或 `date_from=2026-11-27T14:05:09`），因此链接可以直接分享。已经没有任何账户使用的登录名仍然可用：页面会显示提到该登录名的事件（管理员对该账户的操作、指名该登录名的失败登录），以及曾经使用它的账户所做的操作。已删除或已重命名项目的标识也是如此：页面会显示曾使用该标识的项目的事件。如果日志中没有任何记录提到某个登录名或标识，会在对应字段下方提示。

### 从账户页面进入 {#from-an-accounts-page}

在 **管理 → 用户** 中打开某个账户的页面，账户上次登录的时间（个人账户为 **上次登录**）或上次 API 调用的时间（服务账户为 **上次 API 调用**）是一个链接。点击后打开审计日志，并按该账户的登录名筛选（服务账户还会限定为其 API 请求），起始时间为该时间之前 1 小时（按你的时区），因此不用调整筛选条件就能看到那条记录。把鼠标悬停在时间上，可以看到带秒的时间、你的时区和 UTC 时间。从未登录过的账户显示 **从未**，不带链接。在 API 请求纳入审计之前发生的调用（参见 [REST API 请求](#rest-api-requests)）没有对应的记录可供跳转。

同一页面上的 **动态** 链接会打开仪表盘的 **近期动态** 信息流，且只显示该账户的内容：你有权查看的工作项变更、评论、维基编辑、工时记录和关联的提交（服务账户则打开 **智能体** 信息流）。两者结合就能回答“这个密钥做了什么”：审计日志显示每一次调用，动态信息流显示它造成的变更。

同样的数据可以通过 `GET /api/v1/admin/audit-logs/` 获取，支持的筛选参数有 `event_type`、`event_types`（要指定多个时重复该参数）、`user_id`、`login`、`project_id`、`ip_address`、`after`、`before`、`offset` 和 `limit`。每个条目都带有 `user_login` 和 `project_key`。事件类型或登录名不存在时返回 `422`。

只有实例管理员可以读取审计日志。通过 API 读取时可以使用管理员的 API 密钥；仅限部分项目的密钥不行。

## 保留期限 {#retention}

记录默认保留 **12 个月**，按完整的自然月计算：在 2026 年 11 月 4 日，保留的最早一天是 2025 年 11 月 1 日。每日任务（worker 启动时也会运行一次）会删除更早的月份。要修改保留期限，设置下面的环境变量，然后重启整个服务栈：

| 变量 | 含义 |
|---|---|
| `AUDIT_LOG_RETENTION_MONTHS` | 除当前月份外，审计日志保留的完整月数。默认值为 `12`。设为 `0` 表示永久保留。 |

这项设置有意不放在管理页面中：安全证据保留多久，不应该能通过管理员的会话或 API 密钥修改。

日志存储在 `security_audit_logs` 表的按月分区中，因此删除一个月的数据很快。如果任务在 5 秒内拿不到表锁，就会放弃，第二天再试。日志是数据库的一部分，因此[备份](backup-restore.md)会包含它。

## 详情中包含的内容 {#what-the-details-hold}

对象的 ID、编号、标识、slug、名称和标题（文件名、页面标题、冲刺名称）、代码、计数、账户的登录名、用户组名称，以及截断到 500 个字符的搜索文本。绝不包含令牌、密钥或任何作为密码输入的内容，也绝不包含工作项、评论、描述或维基页面的正文。

登录失败时，只有当登录名对应一个已存在的账户才会记录该登录名；否则记录中只写 `login_known: false`，这样误输入到登录名字段的密码就不会被保存。密码重置请求对邮箱地址的处理方式相同：只有地址与某个账户匹配时才保存，否则记录中写 `email_known: false`。

### 电子邮件地址变更 {#email-address-changes}

| 事件 | 账户 | 详情 |
|---|---|---|
| `email_change_requested` | 用户本人 | `new_email`、`address_in_use`（该地址已被其他账户使用：未发送链接）、`resend` |
| `email_change_failed` | 用户本人 | `reason`：密码错误、未在身份提供商处重新登录，或确认链接已被使用、已被替换、已取消、已过期，或其地址在此期间被其他账户占用 |
| `email_changed` | 用户本人或管理员 | `by`（`user` 或 `admin`）、`target_user_id`、`target_login`、`old_email`、`new_email`；由用户本人修改时还有 `revoked_sessions` |

与任何请求都不匹配的确认链接不会写入记录。参见[你的个人资料](../getting-started/your-profile.md#changing-your-email-address)。

### 代码仓库提供商变更 {#repository-provider-changes}

| 事件 | 账户 | 详情 |
|---|---|---|
| `repository_provider_changed` | 保存变更的用户 | `old_provider`、`new_provider`、`old_repository`、`new_repository`、`secret_rotated`；记录会注明项目和集成（`repository_integration` 及其 ID） |

更换集成的提供商会生成新的 webhook URL 和新的密钥；密钥本身从不写入日志。对代码仓库集成的其他编辑不属于审计事件。参见[代码仓库集成](../integrations/repositories.md#change-the-provider)。

### 货币 {#currencies}

| 事件 | 账户 | 详情 |
|---|---|---|
| `currency_toggled` | 管理员 | `code`、`is_active` |
| `reporting_currency_changed` | 管理员或项目经理 | `scope`（`instance` 或 `project`）、针对项目时的 `project_key`、`old`、`new`；项目的值为 `null` 表示跟随实例设置 |

保存与当前相同的值不会写入记录。参见[货币与报表货币](currencies.md)。

### 开发链接 {#development-links}

| 事件 | 账户 | 详情 |
|---|---|---|
| `development_link_detached` | 解除关联的用户 | `issue`、`item_type`（`commit` 或 `pull_request`）、`item_id`、`item`（提交的 SHA，或 `#N` / `!N`）、`repository`；记录会注明项目和工作项 |
| `development_link_moved` | 移动链接的用户 | 同上，另有 `target_issue` 和 `target_project_id` |

通过 API 把提交或拉取请求从工作项上解除关联，或移到另一个工作项时写入。提交信息和拉取请求标题从不写入日志。参见[代码仓库集成](../integrations/repositories.md#correcting-links-detach-and-move)。

### 汇率 {#exchange-rates}

| 事件 | 账户 | 详情 |
|---|---|---|
| `exchange_rate_created` | 管理员 | `rate_id`、`rate_date`、`base`、`quote`、`rate`、`source`（`manual`） |
| `exchange_rate_updated` | 管理员 | 同上，另有 `changes`：每个变更字段的 `old` 和 `new` |
| `exchange_rate_deleted` | 管理员 | 被删除的汇率：`rate_id`、`rate_date`、`base`、`quote`、`rate`、`source` |
| `exchange_rates_imported` | 管理员 | `rows`、`created`、`updated`、`unchanged`、`date_from`、`date_to` |
| `exchange_rates_fetch_toggled` | 管理员 | `enabled`、`url` |
| `exchange_rate_settings_changed` | 管理员 | `changes`：`pivot`、`max_age_days` 或 `fetch_url`，各带 `old` 和 `new` |

CSV 预览、被拒绝的导入以及保存未变更的值都不会写入记录。每日自动获取本身不是审计事件，最近一次的结果显示在管理页面上。参见[汇率](exchange-rates.md)。

### AI 模型价格 {#ai-model-prices}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_model_price_created` | 管理员 | `price_id`、`provider`、`model`、`currency`、`effective_from`、`effective_to`、`source`（`admin`）、`is_active`、`prices`（已设置的每项价格，按每 100 万 token 计）；如果它终止了该模型的上一个价格，还有 `closed_price_id` |
| `ai_model_price_updated` | 管理员 | 同上，另有 `changes`：每个变更字段（`effective_to`、`is_active`、`aliases`、`note`）的 `old` 和 `new` |
| `ai_model_price_deleted` | 管理员 | 被删除的价格，字段同 `ai_model_price_created` |
| `ai_model_prices_seeded` | 管理员；由 worker 启动时加载则为空 | `as_of`（内置价格表的日期）、`inserted`、`closed`、`history_inserted`、`aliases_updated`、`unchanged`、`skipped`（均为计数） |

保存未变更的值，以及加载没有带来任何变化的内置价格表，都不会写入记录。安装后的首次加载在数据库迁移中完成，不纳入审计。参见 [AI 模型价格](ai-model-prices.md)。

### AI 订阅 {#ai-subscriptions}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_subscription_created` | 管理员 | `subscription_id`、`target_user_id`、`target_login`（订阅的持有人）、`provider`、`plan_key`、`plan_name`、`tool_slugs`、`amount`、`currency`、`billing_period`、`starts_on`、`ends_on` |
| `ai_subscription_updated` | 管理员 | 同上，另有 `changes`：每个变更字段的 `old` 和 `new`；备注有变更时只显示为 `notes: {"changed": true}` |
| `ai_subscription_deleted` | 管理员 | 被删除的订阅，字段同 `ai_subscription_created` |
| `ai_subscription_member_added` | 管理员 | 企业席位套餐中的一个席位：`subscription_id`、`plan_name`、`member_id`、`target_user_id`、`target_login`（成员）、`starts_on`、`ends_on` |
| `ai_subscription_member_updated` | 管理员 | 同上，另有 `changes`：`starts_on` 或 `ends_on` 的 `old` 和 `new` |
| `ai_subscription_member_removed` | 管理员 | 被移除的席位，字段同 `ai_subscription_member_added` |
| `ai_subscriptions_self_service_toggled` | 管理员 | `enabled` |
| `ai_subscriptions_changed` | 智能体所用密钥所属的账户，通过 MCP（`specivo_ai_subscriptions` 的添加、更新、终止或删除，以及席位操作） | `tool: "ai_subscriptions"`、`source: "mcp"`、`op`、`subscription_ids`、`target_login`（订阅属于谁；企业套餐没有此项），变更时还有被修改的 `fields`，席位操作时还有 `member_id` |

只有管理员对 **他人** 订阅或企业席位套餐的变更才记为 `ai_subscription_*`。企业套餐的事件没有 `target_login`，另有 `seat_count`；其席位的每次变更都会记录。用户对自己订阅的变更、管理员对自己订阅的变更都不记录，但通过 MCP 做的每次变更都会记为 `ai_subscriptions_changed`，与其他智能体工具调用一样。备注从不复制到日志中。参见 [AI 订阅](ai-subscriptions.md)。


### AI 计费账户 {#ai-billing-accounts}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_billing_account_created` | 管理员 | `account_id`、`slug`、`name`、`kind`、`owner`（`instance`，或账户所有者的登录名）、`owner_user_id`、`payer`、`reimburse_share`、`route_patterns`、`tool_slugs`、`default_cost_type`、`is_active` |
| `ai_billing_account_updated` | 管理员 | 同上，另有 `changes`：每个变更字段的 `old` 和 `new` |
| `ai_billing_account_deactivated` | 管理员 | 字段同 `ai_billing_account_updated`，在变更停用了该账户时写入 |
| `ai_usage_payer_default_changed` | 修改项目设置的人 | `project_key`、`old`、`new`（`employer`、`employee` 或 `none`）、`entries` 和 `changed`（检查过的和实际修改的使用条目数） |
| `ai_billing_accounts_changed` | 智能体所用密钥所属的账户，通过 MCP（`specivo_ai_billing_accounts` 的创建、更新或停用） | `tool: "ai_billing_accounts"`、`source: "mcp"`、`op`、`account_ids`、`owner`，更新时还有被修改的 `fields` |

企业账户的每次变更都会记录，管理员对 **他人** 个人账户的变更也会记录。用户对自己账户的变更不记录，但通过 MCP 做的每次变更都会记为 `ai_billing_accounts_changed`。如果某次变更导致使用记录重新计价，还会写入 `ai_usage_costs_recomputed`。参见 [AI 计费账户](ai-billing-accounts.md)。

### 项目 AI 提供商 {#project-ai-providers}

| 事件 | 账户 | 详情 |
|---|---|---|
| `project_ai_provider_changed` | 管理员 | `op`（`set` 或 `removed`）、`project_key`；`set` 时还有 `provider`、`model`、`host`（取自 base URL）和 `api_key`（`set`、`kept` 或 `removed`；密钥本身从不记录） |

参见[概念提取](../projects/index.md#concept-extraction-ai)。

### AI 报销申请 {#ai-reimbursement-claims}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_reimbursement_claim_submitted` | 提交申请的人 | `claim_id`、`holder_user_id`、`holder_login`、`month`（`YYYY-MM`）、`currency`、`total`、`entries`、`status_from`、`status_to` |
| `ai_reimbursement_claim_withdrawn` | 提交申请的人 | 同上 |
| `ai_reimbursement_claim_approved` | 管理员 | 同上，另有 `changed_entries`：申请提交后被编辑、重新计价或移除的条目 |
| `ai_reimbursement_claim_rejected` | 管理员 | 同上，另有 `reason_given`（理由本身从不复制到日志中） |
| `ai_reimbursement_claim_paid` | 管理员 | 同上 |
| `ai_reimbursement_claim_exported` | 下载 CSV 的人 | 同上，另有 `format` |
| `ai_reimbursement_claims_changed` | 智能体所用密钥所属的账户，通过 MCP（`specivo_ai_reimbursement_claims`） | `tool: "ai_reimbursement_claims"`、`source: "mcp"`、`op`、`claim_ids`、`holder` |

这些事件属于 **AI 使用** 类别，`ai_reimbursement_claims_changed` 除外（属于 **智能体** 类别）。草稿的创建、刷新和删除不记录。参见 [AI 计费账户](ai-billing-accounts.md#reimbursement-claims)。

### AI 支出预算 {#ai-spend-budgets}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_spend_budget_created` | 设置预算的人 | `budget_id`、`target`（`billing_account` 或 `payer`）、`account_id`、`account_slug`、`owner`（`instance` 或所有者的登录名）、`payer`、`amount`、`currency`、`thresholds`、`is_active` |
| `ai_spend_budget_updated` | 修改预算的人 | 同上，另有 `changes`：每个变更字段的 `old` 和 `new` |
| `ai_spend_budget_deleted` | 删除预算的人 | 字段同 `ai_spend_budget_created` |
| `ai_spend_budget_alert_sent` | 无（每小时检查任务） | 同上，另有 `month`（`YYYY-MM`）、已达到的 `thresholds`、`spend` 和 `recipients`（收到邮件的人数） |
| `ai_spend_budgets_changed` | 智能体所用密钥所属的账户，通过 MCP（`specivo_ai_spend_budgets`） | `tool: "ai_spend_budgets"`、`source: "mcp"`、`op`、`budget_ids`、`target` |

企业账户和付款方的预算始终会记录，管理员对 **他人** 预算的变更也会记录；用户对自己预算的变更不记录，通过 MCP 做的除外。前三个事件属于 **管理** 类别，`ai_spend_budget_alert_sent` 属于 **AI 使用** 类别，`ai_spend_budgets_changed` 属于 **智能体** 类别。参见 [AI 计费账户](ai-billing-accounts.md#budgets-and-alerts)。

### AI 使用 {#ai-usage}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `ai_usage_logged_for_other` | 记录该使用的账户 | `entry_id`、`target_user_id`、`target_login`（使用归属于谁）、`source`、`tool`、`provider`、`model`、`usage_date`、`project_key`、`issue`、`reporter_api_key_id`；如果上报程序为它已替该用户记录过的条目发来新的总量，还有 `status: "updated"` 和 `revision`（重发时没有新内容则不写入记录） |
| `ai_usage_updated_by_other` | 修改他人条目的人 | 同上，另有 `changes`：每个变更字段的 `old` 和 `new`；评论有变更时只显示为 `comments: {"changed": true}` |
| `ai_usage_billing_overridden` | 手动设置或清除条目计费账户的人（无论是自己的条目还是他人的条目） | 条目信息同上，另有 `override`（`set` 或 `cleared`）、`changes`（`billing_method`、`billing_account_id`、`payer` 和 `cost_type` 中发生变更的各项，带 `old` 和 `new`）以及 `billing_account`（账户 slug 的 `old` 和 `new`）。如果同时还修改了其他字段，仍会为那些字段写入 `ai_usage_updated_by_other` |
| `ai_usage_excluded`、`ai_usage_included` | 把条目排除出报表或重新纳入的人 | 条目信息同上 |
| `ai_usage_deleted` | 删除条目的人 | 条目信息，另有其 `tokens` 和 `cost_type` |
| `ai_usage_logged`、`ai_usage_changed` | 智能体账户，通过 MCP（`specivo_log_ai_usage`；`specivo_ai_usage` 的更新、排除或纳入条目） | `tool: "log_ai_usage"` 或 `"ai_usage"`、`source: "mcp"` 以及 `entry_id`；记录条目时还有 `target_login`、`tool`、`model`、`usage_date`、`project_key` 和 `issue`，修改时还有 `op` 和被修改的 `fields` |
| `ai_usage_costs_recomputed` | 发起重新计算的管理员 | `provider`、`models`、`from`、`to`、`entries`（读取的条目数）、`changed`，以及按货币统计的边际成本和 API 等价价值在 `before` / `after` 的总额 |

用户通过 Web 界面或 REST API 为自己记录的使用不在此记录：他们随时可以看到自己的条目。通过 MCP 记录的则会记录（`ai_usage_logged`），与其他智能体工具调用一样。评论是自由文本，从不复制到日志中；提示词、代码或文件名也从不随 AI 使用一起保存。
### 智能体会话与 Hermes 接收器 {#agent-sessions-and-hermes-receivers}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `agent_session_linked` | 智能体账户，通过 MCP（`specivo_agent_session` 设置客户端会话 ID 或当前处理的工作项） | 会话，以及工作项（记录归入该工作项所在的项目）；工作项被清除（`issue_ref=""`）时，`issue_cleared` 保存原来的编号。清除一个没有工作项的会话不会写入记录 |
| `notifications_updated` | 智能体账户，通过 MCP（`specivo_notifications` 把通知标为已读或已完成：`read`、`done`、`read_all`） | `tool: "notifications"`、`source: "mcp"`、`op`、它指定的 `ids`、`issue_ref` 或 `project_key`，以及 `updated`（变更的数量）；指定了工作项或项目时，记录归入对应的项目 |
| `member_change`，带 `action: "agent_works_for_changed"` | 管理员 | `target_user_id`、`target_login`（智能体）、`works_for_id` 和 `previous_works_for_id` |
| `hermes_receiver_created`、`hermes_receiver_updated`、`hermes_receiver_deleted` | 管理该接收器的人 | 接收器 |
| `hermes_event_rejected` | 无（发送方未登录） | 事件被拒绝的原因 |
| `agent_session_started`、`agent_session_ended` | 接收器的账户 | 会话，来自 Hermes 事件 |
| `agent_tool_called`、`agent_approval_requested`、`agent_approval_resolved`、`agent_subagent_started`、`agent_subagent_stopped` | 接收器的账户 | 步骤：工具名称、状态及其指定的编号和标识，从不包含发送给工具的内容或工具返回的内容 |

参见 [Hermes 事件](../ai-agents/hermes-events.md)和[智能体会话](../ai-agents/capabilities.md#agent-sessions)。

## 个人数据 {#personal-data}

审计日志包含个人数据，所有实例管理员都可以读取：

- 所记录的用户和智能体的 **客户端地址**（IP）和 **User-Agent**。
- 执行操作或被操作账户的 **登录名**。
- 电子邮件地址变更事件中的 **电子邮件地址**：旧地址、新地址，以及请求变更的目标地址。
- 用户和智能体输入的 **搜索文本**（最多 500 个字符）。

保留期限不要超过实际需要，在隐私声明中提及该日志，并在答复个人数据查询请求时把它包含在内。部署在反向代理之后时，设置 [`TRUSTED_PROXIES`](configuration.md#client-addresses-behind-a-proxy)，让日志记录客户端的地址，而不是代理的地址。
