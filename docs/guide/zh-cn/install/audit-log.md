---
description: 了解 Specivo 安全审计日志会记录哪些事件、不记录哪些内容、默认保留多久、管理员如何查看和导出，以及日志中包含哪些个人数据。
---

# 安全审计日志 {#security-audit-log}

Specivo 的安全审计日志记录登录、访问权限变更、管理操作、单点登录（SSO）与预配，以及 AI 智能体（AI agent）通过 MCP 执行的所有操作。每个实例都会记录，无需手动开启。管理员可在 **管理 → 审计日志** 中查看，也可以通过 API 读取。

## 记录哪些内容 {#what-is-recorded}

每行记录包含时间、**事件类型**（一个代码，例如 `login_failure` 或 `scim_user_created`）、执行操作的账户，以及请求来源：客户端地址、请求 ID 和浏览器或客户端名称（用户代理，即 user agent）。涉及项目或对象的行还会注明它们。**详情** 中保存 ID、标识、计数和简短名称，参见[详情中包含什么](#what-the-details-hold)。

查看页面把事件类型归入以下类别：

| 类别 | 包含内容 |
|---|---|
| 登录 | 密码登录及失败、被拒绝的凭据（`auth_failure`）、密码重置和修改、电子邮件地址变更。 |
| 访问 | 被拒绝的权限检查（`access_denied`）、通过 API 查看资源、搜索、项目成员和用户组变更、角色的创建、修改或删除（参见[角色与权限](roles.md#audit-log)）、匿名访问设置。 |
| 智能体 | 只有智能体通过 MCP 才会执行的操作：读取和列出工作项（Issue）、维基（Wiki）页面、项目、成员和版本，以及创建或修改工作项、评论、维基页面、版本、关联、重复模板、工时记录和 AI 订阅。 |
| 工作项和维基 | 附件、维基页面的删除与恢复、冲刺（Sprint）的开始与完成、标签、被丢弃的计时器。由智能体写入的行带有 **MCP** 标记。 |
| 管理 | 项目标识重命名；代码仓库集成迁移到其他提供商；元数据架构变更；账户停用；币种的启用或停用；报表币种变更；汇率的添加、编辑、删除或导入；汇率设置以及汇率自动获取的开关；AI 模型价格的添加、修改或删除；内置价格的加载；管理员对他人 AI 订阅的添加、修改或删除；AI 订阅自助服务的开关；嵌入模型的注册、激活、退役、重建和删除；后台向量嵌入回填的启动。管理员对用户的操作（创建、锁定、重置密码、API 密钥）归在“访问”类别下，事件类型为 `member_change`。 |
| 单点登录 | 单点登录的登录及失败、账户的创建、关联或取消关联、角色同步、提供商配置。 |
| 预配 | SCIM 用户和用户组变更、被拒绝的 SCIM 请求、SCIM 令牌变更。 |
| 会话 | 被撤销的会话、单点登录登出（包括后端通道登出）、身份提供商（IdP）拒绝续期的会话。 |
| AI 使用 | 以他人名义记录的 AI 使用、被非所有者修改的条目、从报表中排除或重新纳入的条目、被删除的条目、价格变更后重新计算的成本，以及智能体通过 MCP 记录或修改的 AI 使用。 |
| API 请求 | API 密钥或 bearer 令牌通过 REST API 执行的操作：每次写入（`api_request`）和读取的汇总（`api_key_used`）。参见 [REST API 请求](#rest-api-requests)。 |

每次 MCP 工具调用都会被记录，详情中带有 `source: mcp`，并包含该调用的客户端地址、请求 ID 和用户代理。一次调用产生的行在调用返回之后不久（约十分之一秒或更久）写入，而不是之前。负载很高或数据库不可达时，部分行可能被丢弃；此时 `api` 会记录一条警告，列出事件类型和丢弃数量，但绝不包含行的内容。

### REST API 请求 {#rest-api-requests}

智能体通过 MCP 所做的一切都按调用逐条记录。使用 API 密钥或 bearer 令牌（放在 `Authorization` 请求头中发送的访问令牌）通过 REST API 发出的请求同样会被记录，`/api/v1/` 下的所有路由都走同一套机制：

| 事件 | 写入时机 | 详情 |
|---|---|---|
| `api_request` | 每次写入记一行：`POST`、`PUT`、`PATCH` 和 `DELETE`，请求被拒绝时也记 | `method`、`route`（路由模板，例如 `/api/v1/issues/{issue_ref}/`）、`status`（HTTP 状态码）、`auth`（`api_key` 或 `token`），使用密钥时还有 `api_key_id` 和 `api_key_name`，以及 `params`：指明对象的路径参数（工作项编号、项目标识、维基 slug、各类 ID）。成功的写入总有自己单独的一行。一分钟内被拒绝的写入超过 60 次后，其余的会合并成一条 `api_request` 汇总行（见下文） |
| `api_key_used` | 每个密钥（或令牌）每五分钟记一行，汇总其读取：`GET` 和 `HEAD` | `reads`（次数）、`routes`（窗口内读取过的每个路由模板及其次数）、`statuses`（按 HTTP 状态统计的读取次数）、`refused`（以错误状态响应的读取次数）、`ips` 和 `user_agents`（窗口内出现过的每个客户端地址和用户代理及其次数，这样即使还在第一个来源的窗口内，密钥在第二个地方被使用也能看出来）、`window_seconds` |

与其他行一样，`api_request` 行会注明账户、客户端地址、用户代理和请求 ID；如果调用属于某个智能体会话，还会注明该会话（并计入会话的调用总数）。路由中包含项目时，行会注明项目；`404` 除外，因为它可能表示调用方无权查看该项目，这时项目标识只保留在 `params` 中。在查看页面中，这些行带有 **API** 标记，并在“资源”列显示 `METHOD route`。

被拒绝的写入会连同状态码一起记录：出现 `403`、`404`、`409` 或 `422` 说明某个密钥在试探。只有被拒绝的请求才计入每分钟 60 行的上限，因此一阵垃圾请求不会把真正的写入挤出日志。超出上限的拒绝会在这一分钟结束时合并成一条汇总行：`summary: true`、`writes`（次数）、`routes`（`METHOD route` 及其次数）、`statuses`、`ips` 和 `user_agents`。请求体、查询字符串和 `Authorization` 请求头从不保存，原始路径也不保存，只保存模板和上面列出的参数。该行在响应发出之后、在单独的事务中写入；如果写入失败，请求本身已经成功，失败信息会进入应用日志。
没有 Valkey 时，读取窗口和汇总窗口按服务器进程分别维护，每次被拒绝的写入都有自己的一行。每个窗口最多列出 50 个地址、50 个用户代理和 50 个路由，其余的计入 `ips_omitted`、`user_agents_omitted` 和 `routes_omitted`。

这里不记录：通过浏览器会话发出的请求（它们有登录事件可查）、接收工具批量数据并按批次自行记录一次的端点（AI 使用和智能体活动上报、Hermes 事件），以及因凭据问题被拒绝的请求（那是 `auth_failure`）。

## 不记录哪些内容 {#what-is-not-recorded}

- **用户在 Web 界面中对工作项和维基页面的编辑**。在浏览器中编辑工作项、发表评论或修改维基页面不算审计事件。使用 API 密钥或令牌通过 REST API 做同样的编辑，则会记录为 `api_request`，但不含内容。这些变更保存在工作项的历史记录和维基页面的修订版本中，包含修改人和修改时间；使用密钥或由智能体通过 MCP 所做的编辑在两处都有记录。
- **成功的权限检查**。打开你有权查看的页面不会写入任何内容；被拒绝的检查才会写入（`access_denied`）。
- **不带凭据的请求**。已退出登录的浏览器标签页、爬虫或端口扫描器调用 API 不会写入任何内容，浏览器会话只是过期的情况也一样。
- **重复的拒绝**。凭据被提交后遭到拒绝（令牌无效，或 API 密钥无效、已停用或已过期）时，按客户端地址和原因每分钟记录一次 `auth_failure`，而不是每个请求一次。API 和 MCP 的拒绝分开计数，来自 MCP 端点的带有 **MCP** 标记。如果被拒绝的密钥确实存在（已停用、已过期，或者来源地址不在其 IP 允许列表内），行的详情会注明它（`api_key_id`），并且每个密钥单独计数。在 MCP 会话期间被拒绝的密钥，记录的是被拒绝的那次调用的地址和请求 ID。
- 对公开项目的 **匿名读取**。

## 查看日志 {#reading-it}

**管理 → 审计日志**（`/admin/audit-log/`）按从新到旧的顺序列出事件。时间按你的时区显示，精确到秒；把鼠标悬停在时间上可以看到 UTC 时间，便于和服务器日志对照。点击某一行的 **显示** 可打开详情：操作者、智能体所服务的人、渠道（Web、MCP、API、SCIM、单点登录或系统）、项目、智能体会话、地址、请求 ID 和用户代理，然后是原始详情。此后被删除的用户或项目显示为 `#` 加其 ID。

### 操作者 {#who-acted}

**用户** 列显示真正的操作者，而不只是账户：

- **身份提供商**。身份提供商通过 SCIM 做出的变更，或由它引发的单点登录事件（后端通道登出、它发送的会话或用户组声明（claim）），显示提供商的名称，例如 **Keycloak (SCIM)**，而不是一个短横线。变更所针对的账户显示在 **资源** 列，并在 **显示** 下显示为 **受影响的用户**。浏览器中失败的登录保持匿名；修改提供商设置的变更则注明管理员（命令行操作显示为 **系统**）。
- **智能体**。智能体写入的行显示其密钥所属的账户，并以标记形式显示智能体客户端（`claude-code`、`codex`、`hermes`：客户端打开智能体会话时自报的名称；名称由客户端自己决定，所以应当信任账户，而不是标记）；如果是为某个人工作的服务账户，还会显示 **服务对象** 和那个人的登录名。“服务对象”取自账户当前的设置；对它的修改本身也在日志中。
- **系统**。实例自身的任务（保留期清理、维护）显示 **系统**。

点击智能体所在行的 **显示**，还会列出其智能体会话最新的几个步骤（最多 10 个），并附有链接，指向该行所属项目中的会话页面。

### 快速筛选 {#quick-filters}

筛选条件上方的 **所有人**、**仅人员**、**仅智能体** 和 **已拒绝** 可以一键缩小列表范围，并保留其他筛选条件：

| 快速筛选 | 行 |
|---|---|
| 仅人员 | 个人账户在没有智能体参与的情况下操作：在浏览器中，或在智能体会话之外使用自己的密钥。 |
| 仅智能体 | 服务账户，以及通过 MCP 或在智能体会话中操作的任何账户。 |
| 已拒绝 | 拒绝和失败：`access_denied`、`auth_failure`、`login_failure`、`sso_login_failure`、`sso_session_rejected`、`scim_request_refused`、`on_behalf_of_refused`、`recurring_author_refused`、`hermes_event_rejected`、`speech_webhook_rejected`。 |

地址栏中对应的参数是 `who=people`、`who=agents` 或 `who=denied`。MCP 调用因项目权限被拒绝时，会写入 `access_denied`，并带有该调用的智能体会话和密钥（`api_key_id`；智能体为某人工作时还有 `on_behalf_of`），所以它同时出现在 **仅智能体** 和 **已拒绝** 下；重复的拒绝按账户、密钥、项目和权限每分钟合并为一行。仅限管理员使用的 MCP 工具被拒绝时，目前尚不记录。

![审计日志筛选栏，包含类别、事件类型、用户、项目、起始、截止和 IP 地址](../../assets/img/audit-log.webp)

可按 **类别**、**事件类型**、**用户**、**项目**、**起始**、**截止** 和 **IP 地址** 筛选。事件类型、用户和项目是搜索框：输入几个字母，然后选择一条建议（选中的值以 chip 形式显示，带清除按钮）。事件类型只提示所选类别下的类型；用户会在所有账户中搜索登录名和显示名称；项目会在所有项目（包括已归档的）中搜索标识和名称。**起始** 和 **截止** 接受一个日期和一个可选的、精确到秒的时间，均按你的时区计算：只填日期时，范围从 00:00:00（起始）到当天结束（截止）；填了时间则精确到该时刻，截止包含那一整秒。未填起始日期时，页面显示最近 7 天：起始字段会自动填上对应日期，筛选条件下方有一行文字说明。选择更早的日期可以往前查，清空该字段则不设下限。

列表下方的计数到 1,000 为止：匹配更多行的筛选会显示 `1000+`，你仍然可以继续翻页（超过之后的每一页会计数到该页末尾）。对大型日志逐行计数曾经要花好几秒；想要精确数字，请缩小日期范围或增加筛选条件。

地址中保留可读的值（`login=alex`、`project=ACME`、`event_type=login_failure`、`date_from=2026-11-27&time_from=14:05:09`，或 `date_from=2026-11-27T14:05:09`），因此链接可以分享。已经没有任何账户使用的登录名仍然有效：页面会显示提到它的事件（管理员对该账户的操作、指明它的失败登录），以及曾经使用该登录名的账户做过什么。已删除或已重命名项目的标识也是如此：页面显示曾经使用该标识的项目的事件。如果日志中没有任何内容提到某个登录名或标识，会在对应字段下方提示。

### 从账户页面进入 {#from-an-accounts-page}

在 **管理 → 用户**（选择某个账户）页面上，账户最近一次登录的时间（对人员显示为 **上次登录**）或最近一次 API 调用的时间（对服务账户显示为 **上次 API 调用**）是一个链接。点击后会打开本日志，并按该账户的登录名筛选（服务账户还会限定为其 API 请求），起始时间为该时间之前一小时（按你的时区），因此不用调整筛选条件就能看到那条记录。把鼠标悬停在时间上，可以看到带秒的时间、你的时区和 UTC 时间。从未登录过的账户显示 **从未**，没有链接。在 API 请求纳入审计之前发出的调用（参见 [REST API 请求](#rest-api-requests)）没有对应的行可供跳转。

同一页面上的 **动态** 链接会打开仪表盘的 **近期动态** 信息流，只显示该账户的内容：你有权查看的工作项变更、评论、维基编辑、工时记录和关联的提交（服务账户则打开 **智能体** 信息流）。两者结合起来就能回答“这个密钥做了什么”：审计日志显示每一次调用，动态信息流显示它造成的变更。

同样的数据可以通过 `GET /api/v1/admin/audit-logs/` 获取，支持的筛选参数有 `event_type`、`event_types`（需要多个时重复该参数）、`user_id`、`login`、`project_id`、`ip_address`、`after`、`before`、`offset` 和 `limit`。每个条目带有 `user_login` 和 `project_key`。未知的事件类型或登录名返回 `422`。

不带 `after` 时，API 与页面一样，读取 `before`（或当前时间）之前的 7 天。如果你按人或地址查询（`user_id`、`login` 或 `ip_address`），API 会读取全部历史，因为调查需要每一个事件；传入 `all_time=true` 时也是如此。响应会在 `after`（没有下限时为 `null`）和 `before` 中给出实际读取的范围。

`total_count` 在 1,000 行以内是精确值。超过之后它是一个下限，同时 `total_is_lower_bound` 为 `true`：计数会停在第 1,000 行之后的一行；如果你请求的页面末尾更靠后，则停在页面末尾之后的一行。以 `offset < total_count` 为条件的循环仍然能遍历每一页，但更清晰的判断是 `has_more`：只要当前页之后还有行，它就为 `true`。

每个条目还带有 `event_id` 和 `schema_version`（参见[导出数据流](#export-feed)）。

只有实例管理员可以读取日志。管理员的 API 密钥可用于该 API；限定在部分项目内的密钥则不行。

## 导出数据流 {#export-feed}

要把日志复制到你自己的日志或安全系统（Loki、OpenSearch、Kafka、对象存储、SIEM），可以让 Vector、Fluent Bit 或 OpenTelemetry Collector 这样的日志采集器读取导出数据流。Specivo 自身仍然读取自己的表；数据流是唯一的对外出口，采集器再把它转送到任何目标。

```
GET /api/v1/admin/audit/export/?after=<cursor>&limit=500&profile=security
Authorization: Bearer spv_...
```

**谁可以读取**。仅限实例管理员：管理员的会话，或者管理员（个人或服务账户）名下未限定项目的 API 密钥。其他人都会得到 `403`。数据流的读取者能看到实例的每一行，所以请给采集器单独的服务账户和密钥，采集器下线时撤销该密钥。

**响应**。`application/x-ndjson`，每行一个事件，从旧到新，最后一行是游标。响应头 `X-Specivo-Audit-Feed: 1` 标明数据流版本。

```json
{"event_id":"019b3c1e-7a40-7c3e-9f1a-2b6d8e0c4a11","schema_version":1,"type":"access_denied","category":"access","occurred_at":"2026-12-20T09:15:02.418Z","actor":{"type":"agent","channel":"mcp","id":12,"login":"hermes-agent","service_account":true,"client":"hermes","works_for":{"id":3,"login":"alex","as_of":"now"},"provider":null,"subject":null},"project":{"id":4,"key":"ACME"},"resource":null,"permission":"edit_issues","agent_session":{"id":981},"request_id":"5f0c...","ip_address":"192.0.2.10","user_agent":"hermes/1.4","details":{"source":"mcp","permission":"edit_issues"}}
{"next_cursor":"djF8MjAyNi0xMi0yMFQwOToxNTowMi40MTgwMDArMDA6MDB8NDQyMQ","count":1,"feed_version":1,"lag_seconds":30}
```

| 字段 | 含义 |
|---|---|
| `event_id` | 事件的稳定 ID（UUIDv7）。按它去重：重放或重试的请求会再次返回同一个事件。 |
| `schema_version` | 该事件类型 `details` 结构的版本。当某个类型的详情发生接收方必须知晓的变化时，版本号会增加，变更会列在这里。目前所有类型都是 1。 |
| `type`、`category` | 事件类型及其类别（与查看页面的筛选条件一致）。 |
| `occurred_at` | 事件的记录时间，UTC。 |
| `actor` | 操作者（参见[操作者](#who-acted)）：`type`（`user`、`agent`、`identity_provider`、`anonymous`、`system`）、`channel`（`web`、`mcp`、`api`、`scim`、`sso`、`system`）、账户的 `id` 和 `login`、`service_account`、智能体的 `client`、`works_for`（服务对象，取自账户当前的设置）、`provider`（`slug`、`name`）和 `subject`（身份提供商的变更所针对的账户）。 |
| `project`、`resource`、`permission`、`agent_session` | 该行注明的对象，或 `null`。 |
| `request_id`、`ip_address`、`user_agent` | 请求来源。 |
| `details` | 事件详情，按配置档裁剪。 |

**游标**。保存最后一行中的 `next_cursor`，下次调用时作为 `after` 发送。游标是不透明的。不带 `after` 时，数据流从仍保留的最旧一行开始；如果给了 `since`（带时区的时间，例如 `since=2026-12-01T00:00:00Z`），则从该时间开始。同时传 `after` 和 `since` 返回 `422`，传入并非由数据流生成的游标也一样。没有事件的响应会原样返回你发送的游标（没发送时为 `null`）：等一会儿再请求。要重放，发送较早的游标或 `since`；数据流最远可以回溯到[保留期](#retention)内仍保留的行。

**延迟提交的行**。行的时间是写入它的事务的开始时间，而审计行是在所记录的请求之后紧接着分批写入的，所以某一行可能比更新的行提交得更晚。因此数据流只返回早于 30 秒的行（最后一行中的 `lag_seconds`），并且不会返回比当前仍未结束、且向数据库写入的最早事务的开始时间更新的行：一个长事务（大型导入、耗时很长的报表）会拖住数据流，直到它结束。这样就不会漏掉晚提交的行。要调整这个值，设置 `AUDIT_EXPORT_LAG_SECONDS`（0 到 3600）；每 10 到 60 秒轮询一次的采集器用默认值即可。

**限制**。`limit` 为每次调用 1 到 2,000 个事件，默认 500。每次调用按时间顺序从索引读取一页，所以在大型日志的开头和末尾，调用的开销相同。页面是满的（`count` 等于 `limit`）时，立即再次请求；否则先等待再发起下一次调用。

**配置档**。`profile=security`（默认）会去掉可能包含用户或客户端所写文本、姓名和电子邮件地址的详情键，不论嵌套多深（变更列表中的 `title` 条目也会去掉）：`query`、`q`、`search`、`title`、`old_title`、`new_title`、`subject`、`old_subject`、`new_subject`、`comment`、`text`、`message`、`description`、`filename`、`label`、`note`、`notes`、`body`、`content`、`snippet`、`email`、`old_email`、`new_email`、`name`、`old_name`、`new_name`、`display_name` 和 `term`。ID、类型、结果和原因会保留。外层信封（账户登录名、`ip_address`、`user_agent`、项目标识）在两种配置档中相同。`profile=full` 按存储的原样发送详情。无论哪种配置档，审计行中都绝不包含机密、令牌和密码相关内容。

**自身的痕迹**。返回了事件的调用会写入一条 `audit_export_read` 行（类别为“管理”）：谁读取的、从哪个游标或时间开始、多少个事件、下一个游标以及配置档。没有返回任何内容、或只返回了 `audit_export_read` 行的调用不写入，所以采集器轮询一个安静的实例不会增加行。每次使用 API 密钥的调用也会计入该密钥的 `api_key_used` 汇总。

下面是一个最简单的轮询脚本：它把游标保存在文件中，并把事件追加到采集器所跟踪（tail）的文件里（用 cron 或 systemd timer 每 30 秒运行一次；需要 `curl` 和 `jq`）：

```sh
#!/bin/sh
set -eu
cursor=$(cat /var/lib/specivo-audit/cursor 2>/dev/null || true)
curl -fsS -H "Authorization: Bearer $SPECIVO_AUDIT_KEY" \
  "https://specivo.example.com/api/v1/admin/audit/export/?limit=2000${cursor:+&after=$cursor}" \
  > /var/lib/specivo-audit/page.ndjson
grep '"event_id"' /var/lib/specivo-audit/page.ndjson >> /var/log/specivo-audit.ndjson || true
tail -n 1 /var/lib/specivo-audit/page.ndjson | jq -r '.next_cursor // empty' > /var/lib/specivo-audit/cursor.new
[ -s /var/lib/specivo-audit/cursor.new ] && mv /var/lib/specivo-audit/cursor.new /var/lib/specivo-audit/cursor
```

游标只在事件写入之后才保存，所以如果中途停止，下次运行时会再次收到这些事件；接收方按 `event_id` 去重。

## 保留期 {#retention}

默认保留 **12 个月** 的行，按完整的自然月计算：在 2026 年 11 月 4 日，保留的最早一天是 2025 年 11 月 1 日。每日任务（worker 启动时也会运行）会删除更早的月份。通过环境变量修改，然后重启整个服务栈：

| 变量 | 含义 |
|---|---|
| `AUDIT_LOG_RETENTION_MONTHS` | 当前月份之前要保留的审计日志完整月数。默认 `12`。`0` 表示全部保留。 |

这项设置有意不放在管理页面中：安全证据保留多久，不应该能通过管理员的会话或 API 密钥修改。

凭据代理（credential broker）有自己的记录（`credential_audit_logs`：为访问外部系统而签发给智能体的每一个凭据，以及每一次撤销）。它默认保留 **24 个月**，计算方式相同，更早的行由每日任务删除：通过 `CREDENTIAL_AUDIT_RETENTION_MONTHS` 设置（`0` 表示全部保留，参见[配置](configuration.md)）。每次删除了行的运行都会在这里写入一条 `credential_audit_purged` 行，即使该次运行中后面的批次失败也会写入。清理依据的是行的存在时间，而不是凭据的：保留期过后仍然有效的凭据会失去其签发记录，所以保留期应当长于你签发的最长凭据有效期。

日志存储在 `security_audit_logs` 表的按月分区中，所以删除一个月很快。该表还有一个默认分区，用来接收尚无分区的月份的行；正因为有它，PostgreSQL 分离某个月份时必须短暂地对表加排他锁。任务等待这把锁时，新的审计行（几乎每个请求都会写一行）也要等待，所以任务最多等一秒，只在那一条语句期间持有锁，等不到就放弃，第二天再试。导致它等待的是对整个日志的长时间读取（不带日期、未加筛选的审计查询）。一直繁忙的月份会被 worker 记录为错误。已分离但未删除的月份（运行中途停止）会由下一次运行删除。日志是数据库的一部分，所以[备份](backup-restore.md)会包含它。

保留期清理会在日志中留下记录，写入时不带账户（由 worker 写入）：

| 事件 | 详情 |
|---|---|
| `audit_partition_dropped` | 每删除一个月份记一行：`partition`（表）、`bounds`（其日期范围）、`rows_estimate`（PostgreSQL 的行数估计；精确计数需要读取整个月份）、`retention_months`、`cutoff`（保留的第一天） |
| `audit_rows_pruned` | 从默认分区删除的旧行：`rows`、`cutoff` |
| `audit_retention_failed` | 某次运行未能删除某个月份或默认分区中的旧行，或整体失败（`target` 为 `run`）：`failures`（每项包含 `target`、错误的类名和 `sqlstate`，绝不包含错误消息）、`failed_days`（连续出现失败运行的天数，按 UTC 计；同一天多次失败只算一次）、`retention_months`、`cutoff` |
| `audit_retention_recovered` | 失败之后第一次没有失败的运行，保留期关闭时也会写入：`failed_days`（它终结的连续失败天数） |

没有改动任何内容的运行不写入行。连续 **3** 天出现失败的运行后，管理仪表盘会显示警告，直到某次运行成功为止。`sqlstate` 为 `55P03`（无法获得锁）表示对日志的长时间读取让任务拿不到锁；在 `pg_stat_activity` 中找到它并终止，下一次运行就会补上。

## 详情中包含什么 {#what-the-details-hold}

对象的 ID、标识、slug、名称和标题（文件名、页面标题、冲刺名称）、代码、计数、账户的登录名、用户组名称，以及截断到 500 个字符的搜索文本。绝不包含令牌、机密或任何作为密码输入的内容，也绝不包含工作项、评论、描述或维基页面的正文。

登录失败时，只有登录名对应现有账户才会记录它；否则该行写的是 `login_known: false`，这样误输到登录名字段里的密码就不会被保存。密码重置请求对地址的处理相同：只有地址与某个账户匹配时才保存，否则该行写的是 `email_known: false`。

### 电子邮件地址变更 {#email-address-changes}

| 事件 | 账户 | 详情 |
|---|---|---|
| `email_change_requested` | 本人 | `new_email`、`address_in_use`（该地址已被另一个账户使用：未发送链接）、`resend` |
| `email_change_failed` | 本人 | `reason`：密码错误、未在身份提供商处重新登录，或确认链接已被使用、被替换、被取消、已过期，或其地址在此期间被另一个账户占用 |
| `email_changed` | 本人或管理员 | `by`（`user` 或 `admin`）、`target_user_id`、`target_login`、`old_email`、`new_email`、`revoked_sessions` 和 `calendar_feeds_revoked` |
| `member_change`，其中 `action: "signed_out_everywhere"` | 管理员 | `target_user_id`、`target_login`、`sessions_revoked`、`calendar_feeds_revoked`、`email_changes_cancelled`、`password_resets_cancelled`（参见[让某人在所有设备上退出登录](configuration.md#sign-a-person-out-everywhere)） |

与任何请求都不匹配的确认链接不写入任何内容。参见[个人资料](../getting-started/your-profile.md#changing-your-email-address)。

### 代码仓库提供商变更 {#repository-provider-changes}

| 事件 | 账户 | 详情 |
|---|---|---|
| `repository_provider_changed` | 保存变更的人 | `old_provider`、`new_provider`、`old_repository`、`new_repository`、`secret_rotated`；该行注明项目和集成（`repository_integration` 及其 ID） |

更改集成的提供商会让它获得新的 webhook URL 和新的密钥；密钥本身绝不记入日志。对代码仓库集成的其他编辑不算审计事件。参见[代码仓库集成](../integrations/repositories.md#change-the-provider)。

### 币种 {#currencies}

| 事件 | 账户 | 详情 |
|---|---|---|
| `currency_toggled` | 管理员 | `code`、`is_active` |
| `reporting_currency_changed` | 管理员或项目经理 | `scope`（`instance` 或 `project`），项目级时还有 `project_key`，以及 `old`、`new`；项目的 `null` 表示跟随实例 |

保存已经设置的值不写入任何内容。参见[币种与报表币种](currencies.md)。

### 开发关联 {#development-links}

| 事件 | 账户 | 详情 |
|---|---|---|
| `development_link_detached` | 解除关联的人 | `issue`、`item_type`（`commit` 或 `pull_request`）、`item_id`、`item`（提交的 SHA，或 `#N` / `!N`）、`repository`；该行注明项目和工作项 |
| `development_link_moved` | 移动它的人 | 同上，另有 `target_issue` 和 `target_project_id` |

通过 API 把提交或拉取请求从工作项上解除关联，或移到另一个工作项。提交信息和拉取请求标题绝不记入日志。参见[代码仓库集成](../integrations/repositories.md#correcting-links-detach-and-move)。

### 汇率 {#exchange-rates}

| 事件 | 账户 | 详情 |
|---|---|---|
| `exchange_rate_created` | 管理员 | `rate_id`、`rate_date`、`base`、`quote`、`rate`、`source`（`manual`） |
| `exchange_rate_updated` | 管理员 | 同上，另有 `changes`：每个变更字段及其 `old` 和 `new` |
| `exchange_rate_deleted` | 管理员 | 被删除的汇率：`rate_id`、`rate_date`、`base`、`quote`、`rate`、`source` |
| `exchange_rates_imported` | 管理员 | `rows`、`created`、`updated`、`unchanged`、`date_from`、`date_to` |
| `exchange_rates_fetch_toggled` | 管理员 | `enabled`、`url` |
| `exchange_rate_settings_changed` | 管理员 | `changes`：`pivot`、`max_age_days` 或 `fetch_url`，各带 `old` 和 `new` |

CSV 预览、被拒绝的导入和保存未改动的值都不写入任何内容。每日获取本身不算审计事件；其最近一次结果显示在管理页面上。参见[汇率](exchange-rates.md)。

### AI 模型价格 {#ai-model-prices}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_model_price_created` | 管理员 | `price_id`、`provider`、`model`、`currency`、`effective_from`、`effective_to`、`source`（`admin`）、`is_active`、`prices`（已设置的每项价格，按每 100 万 token 计）；如果它终止了该模型的上一个价格，还有 `closed_price_id` |
| `ai_model_price_updated` | 管理员 | 同上，另有 `changes`：每个变更字段（`effective_to`、`is_active`、`aliases`、`note`）及其 `old` 和 `new` |
| `ai_model_price_deleted` | 管理员 | 被删除的价格，内容同 `ai_model_price_created` |
| `ai_model_prices_seeded` | 管理员；由 worker 在启动时加载则无账户 | `as_of`（内置列表的日期）、`inserted`、`closed`、`history_inserted`、`aliases_updated`、`unchanged`、`skipped`（均为计数） |

保存未改动的值、加载不带来任何变化的内置列表，都不写入任何内容。安装时的首次加载在数据库迁移中执行，不做审计。参见 [AI 模型价格](ai-model-prices.md)。

### AI 订阅 {#ai-subscriptions}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_subscription_created` | 管理员 | `subscription_id`、`target_user_id`、`target_login`（订阅的持有人）、`provider`、`plan_key`、`plan_name`、`tool_slugs`、`amount`、`currency`、`billing_period`、`starts_on`、`ends_on` |
| `ai_subscription_updated` | 管理员 | 同上，另有 `changes`：每个变更字段及其 `old` 和 `new`；备注有变化时只显示为 `notes: {"changed": true}` |
| `ai_subscription_deleted` | 管理员 | 被删除的订阅，内容同 `ai_subscription_created` |
| `ai_subscription_member_added` | 管理员 | 公司席位套餐中的一个席位：`subscription_id`、`plan_name`、`member_id`、`target_user_id`、`target_login`（成员）、`starts_on`、`ends_on` |
| `ai_subscription_member_updated` | 管理员 | 同上，另有 `changes`：`starts_on` 或 `ends_on` 及其 `old` 和 `new` |
| `ai_subscription_member_removed` | 管理员 | 被移除的席位，内容同 `ai_subscription_member_added` |
| `ai_subscriptions_self_service_toggled` | 管理员 | `enabled` |
| `ai_subscriptions_changed` | 智能体通过 MCP 使用其密钥的账户（`specivo_ai_subscriptions` 的添加、更新、终止或删除，以及席位操作） | `tool: "ai_subscriptions"`、`source: "mcp"`、`op`、`subscription_ids`、`target_login`（订阅属于谁；公司套餐没有此项），修改时还有被改动的 `fields`，席位操作时还有 `member_id` |

只有管理员对 **他人** 订阅或公司席位套餐的修改才记录为 `ai_subscription_*`。公司套餐的事件没有 `target_login`，另有 `seat_count`；对其席位的每次修改都会记录。用户对自己订阅的修改、管理员对自己订阅的修改都不记录；但通过 MCP 所做的每次修改都记为 `ai_subscriptions_changed`，与所有智能体工具调用一样。备注绝不会复制到日志中。参见 [AI 订阅](ai-subscriptions.md)。


### AI 计费账户 {#ai-billing-accounts}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_billing_account_created` | 管理员 | `account_id`、`slug`、`name`、`kind`、`owner`（`instance`，或所有者的登录名）、`owner_user_id`、`payer`、`reimburse_share`、`route_patterns`、`tool_slugs`、`default_cost_type`、`is_active` |
| `ai_billing_account_updated` | 管理员 | 同上，另有 `changes`：每个变更字段及其 `old` 和 `new` |
| `ai_billing_account_deactivated` | 管理员 | 内容同 `ai_billing_account_updated`，在变更停用了该账户时写入 |
| `ai_usage_payer_default_changed` | 修改项目设置的人 | `project_key`、`old`、`new`（`employer`、`employee` 或 `none`）、`entries` 和 `changed`（检查过的和被修改的使用条目数） |
| `ai_billing_accounts_changed` | 智能体通过 MCP 使用其密钥的账户（`specivo_ai_billing_accounts` 的创建、更新或停用） | `tool: "ai_billing_accounts"`、`source: "mcp"`、`op`、`account_ids`、`owner`，更新时还有被改动的 `fields` |

对公司账户的每次修改都会记录，管理员对 **他人** 个人账户的修改也会记录。用户对自己账户的修改不记录；但通过 MCP 所做的每次修改都记为 `ai_billing_accounts_changed`。如果某次修改导致使用记录重新计价，还会写入 `ai_usage_costs_recomputed`。参见 [AI 计费账户](ai-billing-accounts.md)。

### 项目 AI 提供商 {#project-ai-providers}

| 事件 | 账户 | 详情 |
|---|---|---|
| `project_ai_provider_changed` | 管理员 | `op`（`set` 或 `removed`）、`project_key`；`set` 时还有 `provider`、`model`、`host`（base URL 的主机）和 `api_key`（`set`、`kept` 或 `removed`；密钥本身绝不记录） |

参见[概念提取](../projects/index.md#concept-extraction-ai)。

### AI 报销申请 {#ai-reimbursement-claims}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_reimbursement_claim_submitted` | 提出申请的人 | `claim_id`、`holder_user_id`、`holder_login`、`month`（`YYYY-MM`）、`currency`、`total`、`entries`、`status_from`、`status_to` |
| `ai_reimbursement_claim_withdrawn` | 提出申请的人 | 同上 |
| `ai_reimbursement_claim_approved` | 管理员 | 同上，另有 `changed_entries`：申请提出之后被编辑、重新计价或移除的条目 |
| `ai_reimbursement_claim_rejected` | 管理员 | 同上，另有 `reason_given`（原因本身绝不复制到日志中） |
| `ai_reimbursement_claim_paid` | 管理员 | 同上 |
| `ai_reimbursement_claim_exported` | 下载 CSV 的人 | 同上，另有 `format` |
| `ai_reimbursement_claims_changed` | 智能体通过 MCP 使用其密钥的账户（`specivo_ai_reimbursement_claims`） | `tool: "ai_reimbursement_claims"`、`source: "mcp"`、`op`、`claim_ids`、`holder` |

这些事件属于 **AI 使用** 类别，只有 `ai_reimbursement_claims_changed` 属于 **智能体** 类别。草稿的创建、刷新和删除不记录。参见 [AI 计费账户](ai-billing-accounts.md#reimbursement-claims)。

### AI 支出预算 {#ai-spend-budgets}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_spend_budget_created` | 设置预算的人 | `budget_id`、`target`（`billing_account` 或 `payer`）、`account_id`、`account_slug`、`owner`（`instance` 或所有者的登录名）、`payer`、`amount`、`currency`、`thresholds`、`is_active` |
| `ai_spend_budget_updated` | 修改预算的人 | 同上，另有 `changes`：每个变更字段及其 `old` 和 `new` |
| `ai_spend_budget_deleted` | 移除预算的人 | 内容同 `ai_spend_budget_created` |
| `ai_spend_budget_alert_sent` | 无（每小时检查） | 同上，另有 `month`（`YYYY-MM`）、已达到的 `thresholds`、`spend` 和 `recipients`（收到邮件的人数） |
| `ai_spend_budgets_changed` | 智能体通过 MCP 使用其密钥的账户（`specivo_ai_spend_budgets`） | `tool: "ai_spend_budgets"`、`source: "mcp"`、`op`、`budget_ids`、`target` |

公司账户和付款方上的预算始终会记录，管理员对 **他人** 预算的修改也会记录；用户对自己预算的修改不记录，通过 MCP 修改除外。前三个事件属于 **管理** 类别，`ai_spend_budget_alert_sent` 属于 **AI 使用** 类别，`ai_spend_budgets_changed` 属于 **智能体** 类别。参见 [AI 计费账户](ai-billing-accounts.md#budgets-and-alerts)。

### AI 使用 {#ai-usage}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `ai_usage_logged_for_other` | 记录该使用的账户 | `entry_id`、`target_user_id`、`target_login`（使用归属于谁）、`source`、`tool`、`provider`、`model`、`usage_date`、`project_key`、`issue`、`reporter_api_key_id`；当上报程序（reporter）为某人已记录过的条目发送新的总量时，还有 `status: "updated"` 和 `revision`（重发时没有新内容则不写入） |
| `ai_usage_updated_by_other` | 修改他人条目的人 | 同上，另有 `changes`：每个变更字段及其 `old` 和 `new`；评论有变化时只显示为 `comments: {"changed": true}` |
| `ai_usage_billing_overridden` | 手动设置或清除条目计费账户的人（自己的或他人的条目） | 条目（同上），另有 `override`（`set` 或 `cleared`）、`changes`（`billing_method`、`billing_account_id`、`payer` 和 `cost_type` 中发生变化的每一项，带 `old` 和 `new`）和 `billing_account`（账户 slug 的 `old` 和 `new`）。与其他字段一起做出的修改仍会为那些字段写入 `ai_usage_updated_by_other` |
| `ai_usage_excluded`、`ai_usage_included` | 把条目从报表中排除或重新纳入的人 | 条目，同上 |
| `ai_usage_deleted` | 删除条目的人 | 条目，另有其 `tokens` 和 `cost_type` |
| `ai_usage_logged`、`ai_usage_changed` | 智能体账户，通过 MCP（`specivo_log_ai_usage`；`specivo_ai_usage` 更新、排除或纳入条目） | `tool: "log_ai_usage"` 或 `"ai_usage"`、`source: "mcp"` 和 `entry_id`；记录条目时另有 `target_login`、`tool`、`model`、`usage_date`、`project_key` 和 `issue`，修改时另有 `op` 和被改动的 `fields` |
| `ai_usage_costs_recomputed` | 发起重新计算的管理员 | `provider`、`models`、`from`、`to`、`entries`（读取数）、`changed`，以及边际成本和 API 等价价值按币种统计的 `before` / `after` 总额 |
| `agent_activity_purged` | 无（每日工作活动清理，参见[配置](configuration.md)中的 `AGENT_ACTIVITY_RETENTION_DAYS`） | `cutoff`（保留的第一天）、`retention_days`、`deleted`、`stopped_early`（剩余部分由下一次运行删除） |

用户通过 Web 或 REST API 为自己记录的使用不在这里记录：他们随时可以看到自己的条目。通过 MCP 记录的则会记录（`ai_usage_logged`），与所有智能体工具调用一样。评论是自由文本，绝不会复制到日志中；提示词、代码或文件名也绝不会随 AI 使用一起保存。

### 会议录制文件 {#meeting-recordings}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `meeting_media_uploaded`、`meeting_media_deleted` | 上传或删除录制文件的人或智能体 | `number`（会议编号），上传时还有 `replaced`、类型和大小；智能体的行另有 `on_behalf_of` |
| `meeting_media_expired` | 无（每日保留期任务） | `number`、`retention_days` |
| `meeting_media_rejected` | 无（探测发现上传的文件无法读取并将其删除） | `number`、`attachment_id`、`reason`、`main_side` |
| `speech_connection_changed` | 保存[语音服务连接](../integrations/speech-service.md)或重新注册其 Webhook 的全局管理员 | `action`（`saved` 或 `webhook_registered`）、`changed`（发生变化的字段，密钥变化时为 `api_key`）、`enabled`、`receiver_mode`、`service_host`、`api_key_changed`、`webhook_registered`，能力检查失败时还有 `check_ok` 和 `check_error_code`；绝不包含密钥或签名密钥 |
| `speech_webhook_rejected` | 无（发送方未登录） | `reason`：`not_configured`、`secret_unreadable`、`missing_headers`、`invalid_signature`、`stale`（时间戳偏差超过五分钟）或 `invalid_payload`；每个客户端地址和原因每分钟最多一行，其余计数 |
| `meeting_media_reprobe_requested` | 要求重新探测录制文件的管理员（从命令行发起时无） | `scope`（`all` 或 `meeting`）、`count`（重置为待探测的录制文件数）、`queued`（立即排队的探测数；其余由每小时任务排队），针对单场会议时还有 `meeting_id` 和 `number`；从命令行发起时为 `cli`，通过 API 密钥时为其主体信息 |
| `meeting_media_download_only_inherited` | 上传录制文件的人或智能体 | `number`、`attachment_id`，以及 `matched_meeting_id` 和 `matched_attachment_id`：实例中某个字节完全相同的录制文件曾使 ffprobe 崩溃或被设为仅限下载，因此这次上传从一开始就仅限下载（匹配到的文件可能在另一个项目中；上传者不会得知） |
| `meeting_media_download_only_lifted` | 无（媒体 worker 对一个仅限下载的录制文件探测成功，于是它又能在页面内播放：可能是曾使 ffprobe 崩溃、后来重新探测的文件，也可能是与这类文件字节相同的上传） | `number`、`attachment_id` |
| `meeting_media_played` | 播放录制文件的人 | `number`、`attachment_id`、`api_key_id`（浏览器会话没有此项）；智能体的行另有 `on_behalf_of`，自主智能体的行另有 `autonomous` |
| `meeting_media_downloaded` | 下载录制文件的人 | 同上；范围不包含第一个字节时有 `partial`；重复请求被合并计入该行时有 `suppressed` |

行会注明项目和会议，绝不包含文件名。行在文件发送之前写入，而不是传输结束时，所以长时间的下载或暂停的播放器不会延迟写入。

播放器会用许多小的范围请求获取录制文件，所以 `meeting_media_played` 的写入规则是 **每个账户、API 密钥、录制文件、客户端地址和小时各一次**（UTC）：该小时内的第一个请求写入行，其余请求不写入，也不计数。同一小时内从第二个地址播放会写入第二行（同一个 IPv6 /64 内的地址算作一个）。同一个人的浏览器会话和 API 密钥分开计。对流的任何 `GET` 都算，包括以 `416` 响应的。

`meeting_media_downloaded` **每次下载写入一次**：写入对象是以文件第一个字节作答的那个请求（没有 `Range` 请求头，或范围包含字节 0，不论写法如何）。同一账户、API 密钥和地址在一分钟内对同一录制文件的多次下载会合并计入下一行（`suppressed`），而不是逐条写入。下载路由的其他范围请求（分段或续传下载的剩余部分，或者缺少第一个字节的几乎整个文件）会写入一条带 `partial` 的行，按账户、API 密钥、录制文件、地址和小时各一次，重复的请求会计数。以 `400` 或 `416` 拒绝的请求不发送任何内容，也不写入下载行。`HEAD` 请求两种事件都不写入。

流式播放接口也会把整个文件发送给任何请求它的客户端；这样的请求记录为 `meeting_media_played`，而不是下载。这两个事件说明的是使用了哪个路由，而不是客户端保留了多少文件内容。

因调用方无权打开会议、或会议没有录制文件而被拒绝的请求，两种事件都不写入。如果智能体被拒绝仅仅是因为它所服务的人无权打开会议，则写入 `on_behalf_of_refused`（权限为 `view_meetings`）。

缓存服务器（Valkey）不可达时，Specivo 无法跨 worker 识别重复请求。这时每个 worker 自行维护 `meeting_media_played` 的小时窗口：每个 worker、账户、API 密钥、录制文件、地址和小时最多一行，但绝不会一行都没有。下载行遵循同样的规则：每个 worker 维护自己的窗口（完整下载为一分钟，部分下载为一小时），并把它略过的下载作为 `suppressed` 计入同一键的下一行。如果 worker 在此之前停止，计数会丢失；这会记录为一条警告。

### 会议片段链接 {#meeting-passage-links}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `meeting_passage_links_dropped` | 删除片段或替换转录文本的人或智能体 | `number`（会议编号）和 `conversation_id`（其转录文本的 ID）、`trigger`（`delete` 或 `replace`），以及 `links`：每个被移除链接的 `id`、其目标的 `kind`（`issue` 或 `wiki_page`）、`target_id` 和 `project_id`；智能体的行另有 `on_behalf_of`，自主智能体的行另有 `autonomous` |
| `meeting_passage_rule_links_added` | 其转录文本导入或片段编辑触发了工作项编号规则的人或智能体 | `number`（会议编号）和 `conversation_id`（其转录文本的 ID），以及 `links`：规则链接到其他项目工作项的每个链接，包含其 `id`、`issue_id` 和 `project_id`；智能体的行另有 `on_behalf_of`，自主智能体的行另有 `autonomous`。规则无法链接的编号从不列出 |
| `meeting_proposal_decided` | 接受或拒绝会议提议的人或智能体 | `number`（会议编号）、`proposal_id`、`kind`（`summary`、`decision`、`action_item` 或 `link`）、`decision`（`accepted` 或 `rejected`）、提议的 `origin`（`agent` 或 `llm`）；接受时另有 `edited` 以及所创建内容的 ID（`decision_id`、`issue_id`、`action_item_id` 或 `passage_link_id`）；通过 API 密钥时有 `api_key_id`，以及 `on_behalf_of` 或 `autonomous`。行中从不包含提议的文本 |

片段链接到工作项或维基页面期间无法删除，其转录文本不加 `force_links` 也无法替换。如果链接的目标已无法访问（回收站中的维基页面，或模块已关闭的项目中的条目），则两种操作都不会被阻止：没人能手动移除这样的链接，所以删除或替换会把它和片段一起移除。由于页面可以恢复、模块也可以重新开启，每次这样的移除都会记录在这里，并列出被带走的链接。本来就不构成阻止的链接（被拒绝的建议、未确认的工作项编号链接）不会列出；没有移除此类链接的删除或替换不写入任何内容。一行最多列出 200 个链接；移除更多链接的替换会写入多行。

该行属于 **工作项和维基** 类别。它不在转录文本的历史记录中，后者对会议读者可见。

### 智能体会话与 Hermes 接收器 {#agent-sessions-and-hermes-receivers}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `agent_session_linked` | 智能体账户，通过 MCP（`specivo_agent_session` 设置客户端会话 ID 或当前处理的工作项） | 会话，以及工作项（记在该工作项所属的项目下）；清除工作项（`issue_ref=""`）时，`issue_cleared` 保存原来的编号。清除没有工作项的会话不写入任何内容 |
| `notifications_updated` | 智能体账户，通过 MCP（`specivo_notifications` 把通知标为已读或已完成：`read`、`done`、`read_all`） | `tool: "notifications"`、`source: "mcp"`、`op`、它指明的 `ids`、`issue_ref` 或 `project_key`，以及 `updated`（改动了多少条）；指明了工作项或项目时，记在对应的项目下 |
| `member_change`，其中 `action: "agent_works_for_changed"` | 管理员 | `target_user_id`、`target_login`（智能体）、`works_for_id` 和 `previous_works_for_id` |
| `hermes_receiver_created`、`hermes_receiver_updated`、`hermes_receiver_deleted` | 管理该接收器的人 | 接收器 |
| `hermes_event_rejected` | 无（发送方未登录） | 事件被拒绝的原因 |
| `agent_session_started`、`agent_session_ended` | 接收器的账户 | 会话，来自 Hermes 事件 |
| `agent_tool_called`、`agent_approval_requested`、`agent_approval_resolved`、`agent_subagent_started`、`agent_subagent_stopped` | 接收器的账户 | 步骤：工具名称、状态和它指明的标识，绝不包含发送给工具的内容或工具返回的内容 |

参见 [Hermes 事件](../ai-agents/hermes-events.md)和[智能体会话](../ai-agents/capabilities.md#agent-sessions)。

### 重复模板 {#recurring-patterns}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `recurring_author_refused` | 模板的作者（生成器运行时，无人登录） | 模板、其项目、`reason`（`author_inactive`；或 `author_not_permitted` 并附所缺的权限 `add_issues` 或 `set_issues_private`；或 `template_status_not_allowed`）和 `skipped`（本次运行跳过了多少个重复项）。每次跳过了内容的生成运行记一行；参见[重复任务](../projects/recurring-tasks.md#when-the-author-leaves) |
| `recurring_pattern_taken_over` | 接管该系列并成为其作者的人（通过网页、REST 或 MCP） | 模板、其项目、`previous_author_id` 和 `previous_author_person_id`（如果上一位作者是智能体，这是为其记录的人）；调用方本来就是作者时不写入，除非调用方是智能体且它现在服务的人与为它记录的人不同，或者最后写入者是因重新分配而被停止的智能体。智能体作者在被转给另一个人之后对其系列的编辑，也记为该事件 |
| `recurring_pattern_written_by_other` | 保存模板、跳过其某个重复项或删除模板，而自己并非该模板作者的人 | 模板、其项目、`action`（`update`、`override`、`skip`、`split` 或 `delete`）、`author_id`、`author_person_id`、`on_behalf_of`（写入者是智能体时，它所服务的人）；更新时有 `fields`，覆盖、跳过和拆分时有 `occurrence_at`，拆分时有 `new_pattern_id` |
| `access_denied`，对象为 `recurring_pattern` | 试图接管该系列的人 | 模板、其项目、其本人缺少的权限（`add_issues` 或 `set_issues_private`）、`action` 为 `take_over`，以及 `author_id`；有限流。如果被拒绝的是智能体所服务的人，则记为 `on_behalf_of_refused` |
| `on_behalf_of_refused`，对象为 `recurring_pattern` | 创建或最后保存该模板的智能体（生成器运行时，无人登录） | 模板、其项目、`reason`（`on_behalf_of_inactive`、带权限的 `on_behalf_of_not_permitted`，或 `on_behalf_of_reassigned`）、`author_id` 和 `via`：智能体是模板作者时为 `author`，它最后保存了别人的模板时为 `last_writer`。按智能体和模板限流 |
| `on_behalf_of_refused`，`reason` 为 `on_behalf_of_reassigned` | 创建或最后保存该模板的智能体（生成器运行时，无人登录） | 其项目、`on_behalf_of`（智能体保存模板时所服务的人）和 `works_for`（它现在服务的人，或无）。由跳过了内容的生成运行在智能体已为他人工作时写入，限流方式与该智能体的其他 `on_behalf_of_refused` 行相同；参见[重复任务](../projects/recurring-tasks.md#through-an-ai-agent) |

### 嵌入模型与维护任务 {#embedding-models}

| 事件 | 账户 | 详情 |
|---|---|---|
| `embedding_model_registered` | 注册它的管理员 | `model_id`、`model_name`、`fingerprint`、`dimensions`；通过 API 密钥操作时还有 `api_key_id`、`agent_session` 以及 `on_behalf_of` 或 `autonomous`；通过命令行操作时有 `cli` |
| `embedding_model_activated` | 激活它的管理员 | `model_id`、`model_name`、`fingerprint`、`previous_model_id`、`suggestions_copied`（沿用过来的已忽略和已接受的链接建议），以及同上的主体信息 |
| `embedding_model_retired` | 激活其替代模型的管理员 | `model_id`、`model_name`、`fingerprint`、`replaced_by`，以及同上的主体信息。在 0.20.0 之前，这个名称表示模型的存储被删除（现在是 `embedding_model_dropped`） |
| `embedding_model_rebuilt` | 让已退役模型重新进入构建状态的管理员 | `model_id`、`model_name`、`fingerprint`，以及同上的主体信息 |
| `embedding_model_drop_requested` | 发送 `DELETE` 的管理员，或无 | `model_id`、`model_name`、`task_id`、`restarted`（失败或丢失的删除被重新启动）、`reason`（`requested`；已退役模型被自动删除时为 `grace_period`，此时带 `autonomous`），以及同上的主体信息 |
| `embedding_model_dropped` | 无（worker 任务） | `model_id`、`task_id`、`requested_by`（管理员的 ID）、`dropped`（分区被删除的表）、`autonomous` |
| `embedding_model_drop_failed` | 无（worker 任务） | `model_id`、`task_id`、`requested_by`、`error`（仅错误的名称和代码）、`autonomous`；在最后一次尝试失败时写入，模型是或被设为默认模型时也会写入 |
| `embedding_backfill_started` | 启动它的管理员 | `model_id`、`model_name`、`task_id`、`restart`，以及同上的主体信息 |
| `maintenance_run_requested` | 请求全文搜索重建索引或链接图重建的人 | `job`（`fts_reindex` 或 `link_rebuild`）、`scope`（`instance` 或 `project:<id>`）、`task_id`、`restart`、`force`（仅链接图重建），以及同上的密钥主体信息 |

这些运行的进度（对任务状态的 `GET`）也会说明当前这次运行由谁启动，不论是全新启动还是恢复运行：`requested_by_id`、`requested_by_login` 和 `run_options`（`restart`，重建时还有 `force`）。由实例自行启动的运行（升级后的回填、命令行运行）不注明任何人。

这些行会注明模型（`embedding_model` 及其 ID）。参见[更换模型](semantic-search.md#changing-the-model)和[为现有内容建立索引](semantic-search.md#index-existing-content)。

### 凭据审计记录 {#credential-audit-trail}

| 事件 | 账户 | 详情 |
|---|---|---|
| `credential_audit_purged` | 无（每日凭据审计清理，参见[配置](configuration.md)中的 `CREDENTIAL_AUDIT_RETENTION_MONTHS`） | `cutoff`（保留的第一天）、`retention_months`、`deleted`、`stopped_early`（剩余部分由下一次运行删除） |

该行注明这份记录（`credential_audit_log`，无 ID），属于 **管理** 类别。

### 搜索展示记录 {#search-impressions}

| 事件 | 账户 | 详情 |
|---|---|---|
| `project_search_impressions_changed` | 修改项目 `search_impressions` 设置的人 | `project_key`、`old` 和 `new`（`true`、`false` 或 `null`：跟随项目的可见性）、`effective`（项目的搜索结果现在是否会被保存） |
| `search_impressions_purged` | 无（每日搜索展示记录清理，参见[配置](configuration.md)中的 `SEARCH_IMPRESSION_RETENTION_DAYS`） | `cutoff`（保留的最早时刻）、`retention_days`、`deleted`、`stopped_early`（剩余部分由下一次运行删除） |

项目设置的变更属于 **访问** 类别，清理属于 **管理** 类别。只有已登录的人才能让项目开始保存展示记录：通过 API 密钥操作会返回 403 `api_key_not_allowed`。

## 个人数据 {#personal-data}

审计日志包含个人数据，每位实例管理员都可以读取：

- 所记录的人员和智能体的 **客户端地址**（IP）和 **用户代理**。
- 执行操作或被操作账户的 **登录名**。
- 电子邮件变更事件中的 **电子邮件地址**：旧地址和新地址，以及请求变更的目标地址。
- 人员和智能体输入的 **搜索文本**（最多 500 个字符）。

保留期不要超过实际需要，在隐私声明中提及该日志，并在答复个人数据查询请求时把它包含在内。部署在反向代理之后时，设置 [`TRUSTED_PROXIES`](configuration.md#client-addresses-behind-a-proxy)，让日志记录客户端的地址而不是代理的地址。
