---
description: 了解 Specivo 安全审计日志记录哪些事件、不记录哪些内容、默认保留多长时间、管理员如何查看与筛选，以及日志中包含哪些个人数据。
---

# 安全审计日志 {#security-audit-log}

Specivo 会保留一份安全审计日志，记录登录、访问权限变更、管理操作、单点登录（SSO）与预配，以及 AI 智能体（AI agent）通过 MCP 所做的一切。每个实例都会记录，无需手动开启。管理员可以在 **管理 → 审计日志** 中查看，也可以通过 API 读取。

## 记录哪些内容 {#what-is-recorded}

每行记录包含时间、**事件类型**（一个代码，例如 `login_failure` 或 `scim_user_created`）、执行操作的账户，以及请求的来源：客户端地址、请求 ID、浏览器或客户端名称（用户代理，user agent）。涉及某个项目或对象的记录还会注明该项目或对象。**详情** 中保存 ID、标识、计数和简短名称，参见[详情中包含什么](#what-the-details-hold)。

查看页面把事件类型分为以下类别：

| 类别 | 包含的内容 |
|---|---|
| 登录 | 密码登录及登录失败、被拒绝的凭据（`auth_failure`）、密码重置与修改、电子邮件地址变更。 |
| 访问 | 未通过的权限检查（`access_denied`）、通过 API 查看资源、搜索、项目成员与用户组变更、角色的创建、修改或删除（参见[角色与权限](roles.md#audit-log)）、匿名访问设置。 |
| 智能体 | 只有智能体通过 MCP 才会做的操作：读取和列出工作项（Issue）、维基（Wiki）页面、项目、成员和版本，以及创建或修改工作项、评论、维基页面、版本、关联、重复模板、工时记录和 AI 订阅。 |
| 工作项和维基 | 附件、维基页面的删除与恢复、冲刺（Sprint）的开始与完成、标签、被丢弃的计时器。由智能体写入的记录带有 **MCP** 标记。 |
| 管理 | 项目标识重命名、代码仓库集成迁移到其他提供商、元数据架构变更、账户停用、货币的启用或停用、报表货币变更、汇率的添加、编辑、删除或导入、汇率设置以及汇率自动获取的开关、AI 模型价格的添加、修改或删除、内置价格的加载、管理员添加、修改或删除他人的 AI 订阅、AI 订阅自助功能的开关、嵌入模型的注册、激活、停用、重建和删除，以及后台向量嵌入回填的启动。管理员对用户的操作（创建、锁定、重置密码、API 密钥）归在“访问”类别下，事件类型为 `member_change`。 |
| 单点登录 | 单点登录的登录与失败、账户的创建、关联或取消关联、角色同步、提供商配置。 |
| 预配 | SCIM 用户和用户组变更、被拒绝的 SCIM 请求、SCIM 令牌变更。 |
| 会话 | 被撤销的会话、单点登录注销（包括后端通道注销，back-channel logout）、身份提供商（IdP）拒绝续期的会话。 |
| AI 使用 | 以他人名义记录的 AI 使用、由非所有者修改的条目、从报表中排除或重新纳入的条目、被删除的条目、价格变更后重新计算的费用，以及智能体通过 MCP 记录或修改的 AI 使用。 |
| API 请求 | API 密钥或 Bearer 令牌通过 REST API 所做的操作：每次写入（`api_request`）以及读取的汇总（`api_key_used`）。参见 [REST API 请求](#rest-api-requests)。 |

每次 MCP 工具调用都会被记录，详情中带有 `source: mcp`，并包含该调用的客户端地址、请求 ID 和用户代理。一次调用产生的记录在调用返回之后不久写入（约十分之一秒或更久），而不是之前。在负载很高或数据库不可达时，部分记录可能被丢弃；此时 `api` 会输出一条警告日志，列出事件类型和丢弃的数量，但绝不包含记录的内容。

### REST API 请求 {#rest-api-requests}

智能体通过 MCP 做的每件事都按调用逐条记录。使用 API 密钥或 Bearer 令牌（放在 `Authorization` 请求头中的访问令牌）通过 REST API 发出的请求同样会被记录，`/api/v1/` 下的所有路由都由同一套机制处理：

| 事件 | 写入时机 | 详情 |
|---|---|---|
| `api_request` | 每次写入一条：`POST`、`PUT`、`PATCH` 和 `DELETE`，请求被拒绝时也会记录 | `method`、`route`（路由模板，例如 `/api/v1/issues/{issue_ref}/`）、`status`（HTTP 状态码）、`auth`（`api_key` 或 `token`），使用密钥时还有 `api_key_id` 和 `api_key_name`，以及 `params`：用于指明对象的路径参数（工作项编号、项目标识、维基 slug、各类 ID，以及群聊、会议或决策的编号）。成功的写入总是单独占一行。一分钟内被拒绝的写入超过 60 次后，其余的会合并为一条 `api_request` 汇总记录（见下文） |
| `api_key_used` | 每个密钥（或令牌）每五分钟一条，汇总其读取请求：`GET` 和 `HEAD` | `reads`（读取次数）、`routes`（时间窗口内读取过的每个路由模板及其次数）、`statuses`（按 HTTP 状态统计的读取次数）、`refused`（返回错误状态的读取次数）、`ips` 和 `user_agents`（窗口内出现过的每个客户端地址和用户代理及其次数，因此即使在第一个来源的窗口内，密钥从第二个地方被使用也能看出来）、`window_seconds` |

与其他记录一样，`api_request` 记录会注明账户、客户端地址、用户代理和请求 ID；如果调用属于某个智能体会话，还会注明该会话（并计入会话的调用总数）。路由涉及项目时，记录会注明项目；但返回 `404` 时除外，因为这可能意味着调用方无权看到该项目，此时项目标识只保留在 `params` 中。在查看页面中，这些记录带有 **API** 标记，并在“资源”列显示 `METHOD route`。

被拒绝的写入会连同状态码一起记录：出现 `403`、`404`、`409` 或 `422` 说明有密钥在试探。只有被拒绝的请求才计入每分钟 60 行的限额，因此一波垃圾请求不会把真正的写入挤出日志。超出限额的拒绝请求会在这一分钟结束时合并为一条汇总记录：`summary: true`、`writes`（数量）、`routes`（`METHOD route` 及其次数）、`statuses`、`ips` 和 `user_agents`。请求体、查询字符串和 `Authorization` 请求头从不存储，原始路径也不存储，只保存路由模板和上面列出的参数。记录在响应发出之后写入，使用独立的事务；如果写入失败，请求本身已经成功，失败信息会进入应用日志。没有 Valkey 时，读取窗口和汇总窗口由每个服务器进程各自维护，每次被拒绝的写入都会单独占一行。每个窗口最多列出 50 个地址、50 个用户代理和 50 个路由，其余的计入 `ips_omitted`、`user_agents_omitted` 和 `routes_omitted`。

以下请求不在这里记录：通过浏览器会话发出的请求（它们有登录事件）、接收工具批量数据并按批次自行记录一次的端点（AI 使用和智能体活动的接收、Hermes 事件），以及因凭据问题被拒绝的请求（记为 `auth_failure`）。

## 不记录哪些内容 {#what-is-not-recorded}

- **用户在 Web 界面中对工作项和维基页面的编辑**。在浏览器中编辑工作项、发表评论或修改维基页面都不是审计事件。同样的编辑如果使用 API 密钥或令牌通过 REST API 完成，则记为 `api_request`，但不包含内容。这些改动保存在工作项的历史记录和维基页面的版本中，包括修改人和修改时间；使用密钥或由智能体通过 MCP 所做的编辑在两处都有记录。
- **通过的权限检查**。打开一个你有权查看的页面不会写入任何记录；未通过的检查才会写入（`access_denied`）。
- **不带凭据的请求**。已退出登录的浏览器标签页、爬虫或端口扫描器调用 API 不会写入任何记录，仅仅是会话过期的浏览器也一样。
- **重复的拒绝**。出示后被拒绝的凭据（错误的令牌，或者无效、已停用、已过期的 API 密钥）记为 `auth_failure`，按客户端地址和原因每分钟记录一次，而不是每个请求记录一次。API 和 MCP 的拒绝分开计数，来自 MCP 端点的带有 **MCP** 标记。如果被拒绝的密钥确实存在（已停用、已过期，或者来源地址不在它的 IP 允许列表中），记录的详情会注明该密钥（`api_key_id`），并且每个密钥单独计数。在 MCP 会话期间被拒绝的密钥，会连同被拒绝调用的地址和请求 ID 一起记录。
- **匿名读取** 公开项目。

## 查看日志 {#reading-it}

**管理 → 审计日志**（`/admin/audit-log/`）按从新到旧的顺序列出事件。时间按你的时区显示，精确到秒；把鼠标悬停在时间上可以看到 UTC 时间，方便与服务器日志对照。点击某行的 **显示** 可以展开详情：操作者、智能体的服务对象、渠道（Web、MCP、API、SCIM、单点登录或系统）、项目、智能体会话、地址、请求 ID 和用户代理，最后是原始详情。此后已被删除的用户或项目显示为 `#` 加上它的 ID。

### 操作者 {#who-acted}

**用户** 列显示的是真正执行操作的一方，而不仅仅是账户：

- **身份提供商**。身份提供商通过 SCIM 所做的变更，或者由它引发的单点登录事件（后端通道注销、它发送的会话或用户组声明（claim）），会显示提供商的名称，例如 **Keycloak (SCIM)**，而不是一个短横线。变更所针对的账户显示在 **资源** 列，并在 **显示** 中显示为 **受影响的用户**。浏览器中的登录失败仍然是匿名的；对提供商设置的修改会注明管理员（通过命令行修改时显示 **系统**）。
- **智能体**。智能体写入的记录显示其密钥所属的账户，并以标记的形式显示智能体客户端（`claude-code`、`codex`、`hermes`：客户端打开智能体会话时自报的名称；名称由客户端自己决定，所以应当信任账户，而不是标记）；如果是为某人服务的服务账户，还会显示 **服务对象** 和那个人的登录名。“服务对象”读取的是账户当前的设置；对它的修改本身也记录在日志中。
- **系统**。实例自身的任务（保留清理、维护）显示为 **系统**。

在智能体的记录上点击 **显示**，还会列出其智能体会话最新的若干步骤（最多 10 条），并附上该记录所属项目中会话页面的链接。

### 快速筛选 {#quick-filters}

在筛选条件上方，**所有人**、**仅人员**、**仅智能体** 和 **已拒绝** 可以一键缩小列表范围，并保留其他筛选条件：

| 快速筛选 | 包含的记录 |
|---|---|
| 仅人员 | 个人账户在没有智能体参与的情况下执行的操作：在浏览器中，或在智能体会话之外使用自己的密钥。 |
| 仅智能体 | 服务账户，以及任何通过 MCP 或在智能体会话中执行操作的账户。 |
| 已拒绝 | 拒绝与失败：`access_denied`、`auth_failure`、`login_failure`、`sso_login_failure`、`sso_session_rejected`、`scim_request_refused`、`on_behalf_of_refused`、`recurring_author_refused`、`hermes_event_rejected`、`speech_webhook_rejected`、`meeting_transcript_import_refused`、`mail_in_source_rejected`。 |

地址栏中对应的参数是 `who=people`、`who=agents` 或 `who=denied`。MCP 调用因缺少项目权限被拒绝时，会写入 `access_denied`，并带有该调用的智能体会话和密钥（`api_key_id`，为某人服务的智能体还有 `on_behalf_of`），因此它同时出现在 **仅智能体** 和 **已拒绝** 中；重复的拒绝按账户、密钥、项目和权限每分钟合并为一行。仅限管理员使用的 MCP 工具被拒绝时，目前还不记录。

![审计日志筛选栏，包含类别、事件类型、用户、项目、起始、截止和 IP 地址](../../assets/img/audit-log.webp)

可以按 **类别**、**事件类型**、**用户**、**项目**、**起始**、**截止** 和 **IP 地址** 筛选。事件类型、用户和项目是搜索框：输入几个字母，再从建议中选择（选中的值显示为一个带清除按钮的标签）。事件类型只提示所选类别下的类型；用户在所有账户的登录名和显示名称中搜索；项目在所有项目的标识和名称中搜索，包括已归档的项目。**起始** 和 **截止** 接受一个日期和一个可选的时间（精确到秒），按你的时区计算：只填日期时，起始从 00:00:00 算起，截止到当天结束；填了时间则精确匹配，截止时间包含那一整秒。未填起始日期时，页面显示最近 7 天：起始字段会自动填入对应日期，筛选条件下方也会有一行文字说明。要查看更早的记录，选择一个更早的日期；清空该字段则不设下限。

列表下方的计数到 1,000 为止：匹配结果更多时显示 `1000+`，你仍然可以继续翻页（超过这个数之后，每一页只计数到本页末尾）。对大型日志逐行计数需要好几秒；想得到确切数字，请缩小日期范围或增加筛选条件。

地址栏保留可读的值（`login=alex`、`project=ACME`、`event_type=login_failure`、`date_from=2026-11-27&time_from=14:05:09`，或 `date_from=2026-11-27T14:05:09`），因此链接可以直接分享。已经没有任何账户使用的登录名仍然有效：页面会显示提到它的事件（管理员对该账户的操作、指向它的登录失败），以及曾经使用这个登录名的账户所做的操作。已删除或已重命名项目的标识也一样：页面会显示曾经使用该标识的项目的事件。如果日志中没有任何记录提到某个登录名或标识，会在对应字段下方提示。

### 从账户页面进入 {#from-an-accounts-page}

在 **管理 → 用户 → 某个账户** 页面，账户最近一次登录的时间（个人账户为 **上次登录**）或最近一次 API 调用的时间（服务账户为 **上次 API 调用**）是一个链接。点击后会打开本日志，并按该账户的登录名筛选（服务账户还会限定为其 API 请求），起始时间为该时间之前一小时（按你的时区），因此不用调整筛选条件就能看到那条记录。把鼠标悬停在时间上，可以看到带秒的时间、你的时区和 UTC 时间。从未登录过的账户显示 **从未**，没有链接。在 API 请求开始纳入审计之前发出的调用（参见 [REST API 请求](#rest-api-requests)）没有可以定位的记录。

同一页面上的 **动态** 链接会打开仪表盘的 **近期动态** 信息流，并且只显示该账户的内容：你有权查看的工作项变更、评论、维基编辑、工时记录和关联的提交（服务账户则打开 **智能体** 信息流）。两者结合就能回答“这个密钥做了什么”：审计日志显示每一次调用，动态信息流显示它带来的变更。

同样的数据可以通过 `GET /api/v1/admin/audit-logs/` 获取，支持的筛选参数有 `event_type`、`event_types`（需要多个时重复传入）、`user_id`、`login`、`project_id`、`ip_address`、`after`、`before`、`offset` 和 `limit`。每个条目都带有 `user_login` 和 `project_key`。未知的事件类型或登录名返回 `422`。

不传 `after` 时，API 与页面一样，读取 `before`（或当前时间）之前的 7 天。如果你查询的是某个人或某个地址（`user_id`、`login` 或 `ip_address`），API 会读取全部历史，因为调查需要每一条事件；传入 `all_time=true` 时也是如此。响应会在 `after`（没有下限时为 `null`）和 `before` 中注明实际读取的范围。

`total_count` 在 1,000 行以内是精确值。超过之后它是一个下限，同时 `total_is_lower_bound` 为 `true`：计数会停在第 1,001 行；如果你请求的页面末尾更靠后，则停在页面末尾之后的一行。用 `offset < total_count` 做循环条件仍然可以遍历每一页，但更清晰的判断方式是 `has_more`：只要当前页之后还有记录，它就是 `true`。

每个条目还带有 `event_id` 和 `schema_version`（参见[导出数据流](#export-feed)）。

只有实例管理员可以读取日志。管理员的 API 密钥可以用于该 API；仅限部分项目的密钥不行。

## 导出数据流 {#export-feed}

要把日志复制到你自己的日志或安全系统（Loki、OpenSearch、Kafka、对象存储、SIEM），可以让 Vector、Fluent Bit 或 OpenTelemetry Collector 这类日志采集器读取导出数据流。Specivo 自己仍然读取自己的表；数据流是唯一的出口，采集器可以把它转换后送往任何目标。

```
GET /api/v1/admin/audit/export/?after=<cursor>&limit=500&profile=security
Authorization: Bearer spv_...
```

**谁可以读取**。仅限实例管理员：管理员的会话，或者管理员（个人或服务账户）名下未限定项目的 API 密钥。其他人一律返回 `403`。能读取数据流就能看到实例的每一行记录，所以请给采集器单独创建服务账户和密钥，采集器停用后撤销该密钥。

**响应**。格式为 `application/x-ndjson`，每行一个事件，从旧到新，最后一行是游标。响应头 `X-Specivo-Audit-Feed: 1` 表示数据流的版本。

```json
{"event_id":"019b3c1e-7a40-7c3e-9f1a-2b6d8e0c4a11","schema_version":1,"type":"access_denied","category":"access","occurred_at":"2026-12-20T09:15:02.418Z","actor":{"type":"agent","channel":"mcp","id":12,"login":"hermes-agent","service_account":true,"client":"hermes","works_for":{"id":3,"login":"alex","as_of":"now"},"provider":null,"subject":null},"project":{"id":4,"key":"ACME"},"resource":null,"permission":"edit_issues","agent_session":{"id":981},"request_id":"5f0c...","ip_address":"192.0.2.10","user_agent":"hermes/1.4","details":{"source":"mcp","permission":"edit_issues"}}
{"next_cursor":"djF8MjAyNi0xMi0yMFQwOToxNTowMi40MTgwMDArMDA6MDB8NDQyMQ","count":1,"feed_version":1,"lag_seconds":30}
```

| 字段 | 含义 |
|---|---|
| `event_id` | 事件的稳定 ID（UUIDv7）。请用它去重：重放或重试请求时会再次返回同一事件。 |
| `schema_version` | 该事件类型 `details` 结构的版本。当某个类型的详情发生接收方必须知道的变化时，版本号会递增，变化内容会列在这里。目前所有类型的版本都是 1。 |
| `type`、`category` | 事件类型及其类别（与查看页面的筛选条件一致）。 |
| `occurred_at` | 事件被记录的时间，UTC。 |
| `actor` | 操作者（参见[操作者](#who-acted)）：`type`（`user`、`agent`、`identity_provider`、`anonymous`、`system`）、`channel`（`web`、`mcp`、`api`、`scim`、`sso`、`system`）、账户的 `id` 和 `login`、`service_account`、智能体的 `client`、`works_for`（服务对象，取账户当前的设置）、`provider`（`slug`、`name`）以及 `subject`（身份提供商的变更所针对的账户）。 |
| `project`、`resource`、`permission`、`agent_session` | 记录所涉及的对象，没有则为 `null`。 |
| `request_id`、`ip_address`、`user_agent` | 请求的来源。 |
| `details` | 事件的详情，按配置档裁剪。 |

**游标**。保存最后一行中的 `next_cursor`，下次调用时作为 `after` 传入。游标是不透明的。不传 `after` 时，数据流从仍保留的最早一行开始；如果提供了 `since`（带时区的时间，例如 `since=2026-12-01T00:00:00Z`），则从该时间开始。同时传入 `after` 和 `since` 会返回 `422`，传入并非由数据流生成的游标也一样。没有事件的响应会原样返回你发送的游标（没有发送时为 `null`）：等一会儿再请求。要重放，发送一个更早的游标或 `since`；数据流能回溯到[保留期限](#retention)内仍保留的最早记录。

**迟到的记录**。记录的时间是写入它的事务的开始时间，而审计记录是在所记录的请求结束之后成批写入的，所以一行记录可能比更新的记录更晚提交。因此数据流只提供 30 秒之前的记录（最后一行中的 `lag_seconds`），并且不提供晚于“当前仍未结束且会写入数据库的最早事务的开始时间”的记录：一个长事务（大型导入、耗时较长的报表）会让数据流停在原地，直到事务结束。这样就不会漏掉任何迟提交的记录。可以设置 `AUDIT_EXPORT_LAG_SECONDS`（0 到 3600）来调整；采集器每 10 到 60 秒轮询一次的话，默认值就够用。

**限制**。`limit` 为每次调用 1 到 2,000 个事件，默认 500。每次调用按时间顺序从索引中读取一页，因此在大型日志的开头和末尾，调用的开销相同。只要页面是满的（`count` 等于 `limit`），就立即再次请求；否则等一会儿再发起下一次调用。

**配置档**。`profile=security`（默认）会去掉详情中可能包含用户或客户端输入的文本、姓名或电子邮件地址的键，不论嵌套多深（变更列表中的 `title` 条目也会去掉）：`query`、`q`、`search`、`title`、`old_title`、`new_title`、`subject`、`old_subject`、`new_subject`、`comment`、`text`、`message`、`description`、`filename`、`label`、`note`、`notes`、`body`、`content`、`snippet`、`email`、`old_email`、`new_email`、`name`、`old_name`、`new_name`、`display_name` 和 `term`。ID、类型、结果和原因会保留。外层信息（账户登录名、`ip_address`、`user_agent`、项目标识）在两种配置档中相同。`profile=full` 按存储的原样发送详情。无论哪种配置档，审计记录中都不会有密钥、令牌或密码相关的内容。

**数据流自身的留痕**。返回了事件的调用会写入一条 `audit_export_read` 记录（类别为“管理”）：谁读取的、从哪个游标或时间开始、多少个事件、下一个游标以及配置档。没有返回任何内容的调用，或者只返回了 `audit_export_read` 记录的调用，不写入记录，因此采集器轮询一个没有新事件的实例不会增加记录。每次使用 API 密钥的调用也会计入该密钥的 `api_key_used` 汇总。

下面是一个最简单的轮询脚本，它把游标保存在文件中，并把事件追加到采集器跟踪的文件里（用 cron 或 systemd 定时器每 30 秒运行一次；需要 `curl` 和 `jq`）：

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

游标在事件写入之后才保存，所以如果脚本在两步之间中断，下次运行时会再次返回这些事件；接收方按 `event_id` 去重即可。

## 保留期限 {#retention}

记录默认保留 **12 个月**，按完整的自然月计算：在 2026 年 11 月 4 日，保留的最早一天是 2025 年 11 月 1 日。一个每日任务（工作进程启动时也会运行）会删除更早的月份。可以通过环境变量修改，然后重启整套服务：

| 变量 | 含义 |
|---|---|
| `AUDIT_LOG_RETENTION_MONTHS` | 除当前月份外，审计日志保留的完整月数。默认 `12`。`0` 表示全部保留。 |

这项设置有意不放在管理页面中：安全证据保留多久，不应该能通过管理员的会话或 API 密钥修改。

凭据中介（credential broker）有自己单独的留痕（`credential_audit_logs`：每次为智能体签发的外部系统凭据，以及每次撤销）。它默认保留 **24 个月**，计算方式相同，更早的记录由每日任务删除：通过 `CREDENTIAL_AUDIT_RETENTION_MONTHS` 设置（`0` 表示全部保留，参见[配置](configuration.md)）。每次删除了记录的运行都会在本日志中写入一条 `credential_audit_purged` 记录，即使该次运行中后面的批次失败了也会写入。清理依据的是记录的存在时间，而不是凭据的：超过保留期限后仍然有效的凭据会失去其签发记录，所以保留期限应当长于你签发的最长凭据有效期。

日志存储在 `security_audit_logs` 表的按月分区中，因此删除一个月很快。该表还有一个默认分区，用来接收尚无对应分区的月份的记录；正因为有它，PostgreSQL 分离某个月的分区时必须对表短暂加排他锁。任务等待这把锁的时候，新的审计记录（几乎每个请求都会写入一条）也要等待，所以任务最多等待一秒，只在那一条语句执行期间持有锁，等不到就放弃，第二天再试。导致它等待的，是对整个日志的长时间读取（不带筛选条件和日期的审计查询）。如果某个月一直处于繁忙状态，工作进程会将其记为错误日志。已分离但尚未删除的月份（中途停止的运行所致）会由下一次运行删除。日志是数据库的一部分，因此[备份](backup-restore.md)会包含它。

保留清理会在日志中留下自己的记录，写入时不带账户（由工作进程写入）：

| 事件 | 详情 |
|---|---|
| `audit_partition_dropped` | 每删除一个月写入一条：`partition`（表名）、`bounds`（它的日期范围）、`rows_estimate`（PostgreSQL 的行数估计值；精确计数需要读取整个月的数据）、`retention_months`、`cutoff`（保留的第一天） |
| `audit_rows_pruned` | 从默认分区中删除的旧记录：`rows`、`cutoff` |
| `audit_retention_failed` | 某次运行未能删除某个月或未能删除默认分区中的旧记录，或者整体失败（`target` 为 `run`）：`failures`（每项包含 `target`、错误的类名和 `sqlstate`，从不包含错误消息）、`failed_days`（连续出现失败运行的天数，按 UTC 计算；同一天内多次失败只算一次）、`retention_months`、`cutoff` |
| `audit_retention_recovered` | 失败之后第一次没有失败的运行，保留功能已关闭时也会写入：`failed_days`（到此结束的连续失败天数） |

没有改动任何内容的运行不写入记录。连续 **3** 天出现失败的运行后，管理仪表盘会显示一条警告，直到某次运行成功为止。`sqlstate` 为 `55P03`（无法获得锁）表示对日志的长时间读取让任务拿不到锁；在 `pg_stat_activity` 中找到并结束它，下一次运行就会补上。

## 详情中包含什么 {#what-the-details-hold}

对象的 ID、标识、slug、名称和标题（文件名、页面标题、冲刺名称）、代码、计数、账户的登录名、用户组名称，以及截断到 500 个字符的搜索文本。绝不包含令牌、密钥或任何作为密码输入的内容，也绝不包含工作项、评论、描述或维基页面的正文。

登录失败时，只有当登录名对应一个已存在的账户才会记录它；否则记录中写的是 `login_known: false`，这样误填在登录名一栏里的密码就不会被存储。密码重置请求对地址的处理方式相同：只有当地址与某个账户匹配时才存储，否则记录中写的是 `email_known: false`。

### 电子邮件地址变更 {#email-address-changes}

| 事件 | 账户 | 详情 |
|---|---|---|
| `email_change_requested` | 本人 | `new_email`、`address_in_use`（另一个账户正在使用该地址：没有发送链接）、`resend` |
| `email_change_failed` | 本人 | `reason`：密码错误、没有在身份提供商处重新登录，或者确认链接已被使用、已被替换、已取消、已过期，或者其地址在此期间被另一个账户占用 |
| `email_changed` | 本人或管理员 | `by`（`user` 或 `admin`）、`target_user_id`、`target_login`、`old_email`、`new_email`、`revoked_sessions` 和 `calendar_feeds_revoked` |
| 带有 `action: "signed_out_everywhere"` 的 `member_change` | 管理员 | `target_user_id`、`target_login`、`sessions_revoked`、`calendar_feeds_revoked`、`email_changes_cancelled`、`password_resets_cancelled`（参见[让某人在所有设备上退出登录](configuration.md#sign-a-person-out-everywhere)） |

与任何请求都不匹配的确认链接不会写入记录。参见[个人资料](../getting-started/your-profile.md#changing-your-email-address)。

### 代码仓库集成 {#repository-provider-changes}

| 事件 | 账户 | 详情 |
|---|---|---|
| `repository_provider_changed` | 保存变更的人 | `old_provider`、`new_provider`、`old_repository`、`new_repository`、`secret_rotated`；记录会注明项目和集成（`repository_integration` 及其 ID） |

更改集成的提供商会为它生成新的 webhook URL 和新的密钥；密钥本身从不写入日志。参见[代码仓库集成](../integrations/repositories.md#change-the-provider)。

| 事件 | 账户 | 详情 |
|---|---|---|
| `issue_replay_key_created` | 创建密钥的人 | `replaced`：是否有另一个密钥因此失效 |
| `issue_replay_key_removed` | 移除密钥的人 | 无 |

[重放密钥](../integrations/github-issue-mirror.md#issues-that-are-already-open)本身从不写入日志。该行会指明项目和集成。

### 货币 {#currencies}

| 事件 | 账户 | 详情 |
|---|---|---|
| `currency_toggled` | 管理员 | `code`、`is_active` |
| `reporting_currency_changed` | 管理员或项目经理 | `scope`（`instance` 或 `project`），项目级变更还有 `project_key`，以及 `old`、`new`；项目的值为 `null` 表示沿用实例设置 |

保存与当前相同的值不会写入记录。参见[货币与报表货币](currencies.md)。

### 开发链接 {#development-links}

| 事件 | 账户 | 详情 |
|---|---|---|
| `development_link_detached` | 解除关联的人 | `issue`、`item_type`（`commit` 或 `pull_request`）、`item_id`、`item`（提交的 SHA，或 `#N` / `!N`）、`repository`；记录会注明项目和工作项 |
| `development_link_moved` | 移动它的人 | 同上，另有 `target_issue` 和 `target_project_id` |

指通过 API 把某个提交或拉取请求从工作项上解除关联，或移动到另一个工作项。提交消息和拉取请求标题从不写入日志。参见[代码仓库集成](../integrations/repositories.md#correcting-links-detach-and-move)。

### 汇率 {#exchange-rates}

| 事件 | 账户 | 详情 |
|---|---|---|
| `exchange_rate_created` | 管理员 | `rate_id`、`rate_date`、`base`、`quote`、`rate`、`source`（`manual`） |
| `exchange_rate_updated` | 管理员 | 同上，另有 `changes`：每个变更的字段及其 `old` 和 `new` |
| `exchange_rate_deleted` | 管理员 | 被删除的汇率：`rate_id`、`rate_date`、`base`、`quote`、`rate`、`source` |
| `exchange_rates_imported` | 管理员 | `rows`、`created`、`updated`、`unchanged`、`date_from`、`date_to` |
| `exchange_rates_fetch_toggled` | 管理员 | `enabled`、`url` |
| `exchange_rate_settings_changed` | 管理员 | `changes`：`pivot`、`max_age_days` 或 `fetch_url`，各带 `old` 和 `new` |

CSV 预览、被拒绝的导入以及保存未改动的值都不会写入记录。每日自动获取本身不是审计事件；它最近一次的结果显示在管理页面上。参见[汇率](exchange-rates.md)。

### AI 模型价格 {#ai-model-prices}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_model_price_created` | 管理员 | `price_id`、`provider`、`model`、`currency`、`effective_from`、`effective_to`、`source`（`admin`）、`is_active`、`prices`（已设置的每项价格，按每 100 万 token 计）；如果它终止了该模型的上一个价格，还有 `closed_price_id` |
| `ai_model_price_updated` | 管理员 | 同上，另有 `changes`：每个变更的字段（`effective_to`、`is_active`、`aliases`、`note`）及其 `old` 和 `new` |
| `ai_model_price_deleted` | 管理员 | 被删除的价格，内容与 `ai_model_price_created` 相同 |
| `ai_model_prices_seeded` | 管理员；由工作进程在启动时加载的则没有账户 | `as_of`（内置价格表的日期）、`inserted`、`closed`、`history_inserted`、`aliases_updated`、`unchanged`、`skipped`（均为计数） |

保存未改动的值，以及加载没有带来任何变化的内置价格表，都不会写入记录。安装后的首次加载在数据库迁移中执行，不纳入审计。参见 [AI 模型价格](ai-model-prices.md)。

### AI 订阅 {#ai-subscriptions}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_subscription_created` | 管理员 | `subscription_id`、`target_user_id`、`target_login`（订阅的持有人）、`provider`、`plan_key`、`plan_name`、`tool_slugs`、`amount`、`currency`、`billing_period`、`starts_on`、`ends_on` |
| `ai_subscription_updated` | 管理员 | 同上，另有 `changes`：每个变更的字段及其 `old` 和 `new`；备注有改动时只显示为 `notes: {"changed": true}` |
| `ai_subscription_deleted` | 管理员 | 被删除的订阅，内容与 `ai_subscription_created` 相同 |
| `ai_subscription_member_added` | 管理员 | 公司席位套餐中的一个席位：`subscription_id`、`plan_name`、`member_id`、`target_user_id`、`target_login`（成员）、`starts_on`、`ends_on` |
| `ai_subscription_member_updated` | 管理员 | 同上，另有 `changes`：`starts_on` 或 `ends_on` 及其 `old` 和 `new` |
| `ai_subscription_member_removed` | 管理员 | 被移除的席位，内容与 `ai_subscription_member_added` 相同 |
| `ai_subscriptions_self_service_toggled` | 管理员 | `enabled` |
| `ai_subscriptions_changed` | 智能体通过 MCP 使用的密钥所属的账户（`specivo_ai_subscriptions` 的添加、更新、终止或删除，以及席位操作） | `tool: "ai_subscriptions"`、`source: "mcp"`、`op`、`subscription_ids`、`target_login`（订阅属于谁；公司套餐没有此项），修改操作还有变更的 `fields`，席位操作还有 `member_id` |

只有管理员对 **他人** 订阅或公司席位套餐的修改才记为 `ai_subscription_*`。公司套餐的事件没有 `target_login`，但多一个 `seat_count`；对其席位的每次修改都会记录。用户修改自己的订阅、管理员修改自己的订阅都不记录；但通过 MCP 所做的每次修改都记为 `ai_subscriptions_changed`，与其他智能体工具调用一样。备注从不复制到日志中。参见 [AI 订阅](ai-subscriptions.md)。


### AI 计费账户 {#ai-billing-accounts}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_billing_account_created` | 管理员 | `account_id`、`slug`、`name`、`kind`、`owner`（`instance`，或所有者的登录名）、`owner_user_id`、`payer`、`reimburse_share`、`route_patterns`、`tool_slugs`、`default_cost_type`、`is_active` |
| `ai_billing_account_updated` | 管理员 | 同上，另有 `changes`：每个变更的字段及其 `old` 和 `new` |
| `ai_billing_account_deactivated` | 管理员 | 内容与 `ai_billing_account_updated` 相同，在变更停用了该账户时写入 |
| `ai_usage_payer_default_changed` | 修改项目设置的人 | `project_key`、`old`、`new`（`employer`、`employee` 或 `none`）、`entries` 和 `changed`（检查过的和实际修改的使用条目数） |
| `ai_billing_accounts_changed` | 智能体通过 MCP 使用的密钥所属的账户（`specivo_ai_billing_accounts` 的创建、更新或停用） | `tool: "ai_billing_accounts"`、`source: "mcp"`、`op`、`account_ids`、`owner`，更新操作还有变更的 `fields` |

对公司账户的每次修改都会记录，管理员对 **他人** 个人账户的修改也会记录。用户修改自己的账户不记录，但通过 MCP 所做的每次修改都记为 `ai_billing_accounts_changed`。如果某次修改导致使用记录重新计价，还会写入 `ai_usage_costs_recomputed`。参见 [AI 计费账户](ai-billing-accounts.md)。

### 项目 AI 提供商 {#project-ai-providers}

| 事件 | 账户 | 详情 |
|---|---|---|
| `project_ai_provider_changed` | 管理员 | `op`（`set` 或 `removed`）、`project_key`；`set` 时还有 `provider`、`model`、`host`（基础 URL 的主机）和 `api_key`（`set`、`kept` 或 `removed`；密钥本身从不记录） |

参见[概念提取](../projects/index.md#concept-extraction-ai)。

### AI 报销申请 {#ai-reimbursement-claims}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_reimbursement_claim_submitted` | 提出申请的人 | `claim_id`、`holder_user_id`、`holder_login`、`month`（`YYYY-MM`）、`currency`、`total`、`entries`、`status_from`、`status_to` |
| `ai_reimbursement_claim_withdrawn` | 提出申请的人 | 同上 |
| `ai_reimbursement_claim_approved` | 管理员 | 同上，另有 `changed_entries`：申请提出之后被编辑、重新计价或移除的条目 |
| `ai_reimbursement_claim_rejected` | 管理员 | 同上，另有 `reason_given`（原因本身从不复制到日志中） |
| `ai_reimbursement_claim_paid` | 管理员 | 同上 |
| `ai_reimbursement_claim_exported` | 下载 CSV 的人 | 同上，另有 `format` |
| `ai_reimbursement_claims_changed` | 智能体通过 MCP 使用的密钥所属的账户（`specivo_ai_reimbursement_claims`） | `tool: "ai_reimbursement_claims"`、`source: "mcp"`、`op`、`claim_ids`、`holder` |

这些事件属于 **AI 使用** 类别，只有 `ai_reimbursement_claims_changed` 例外（属于 **智能体** 类别）。草稿的创建、刷新和删除不记录。参见 [AI 计费账户](ai-billing-accounts.md#reimbursement-claims)。

### AI 支出预算 {#ai-spend-budgets}

| 事件 | 账户 | 详情 |
|---|---|---|
| `ai_spend_budget_created` | 设置预算的人 | `budget_id`、`target`（`billing_account` 或 `payer`）、`account_id`、`account_slug`、`owner`（`instance` 或所有者的登录名）、`payer`、`amount`、`currency`、`thresholds`、`is_active` |
| `ai_spend_budget_updated` | 修改预算的人 | 同上，另有 `changes`：每个变更的字段及其 `old` 和 `new` |
| `ai_spend_budget_deleted` | 移除预算的人 | 与 `ai_spend_budget_created` 相同 |
| `ai_spend_budget_alert_sent` | 无（每小时的检查） | 同上，另有 `month`（`YYYY-MM`）、已达到的 `thresholds`、`spend` 和 `recipients`（收到邮件的人数） |
| `ai_spend_budgets_changed` | 智能体通过 MCP 使用的密钥所属的账户（`specivo_ai_spend_budgets`） | `tool: "ai_spend_budgets"`、`source: "mcp"`、`op`、`budget_ids`、`target` |

针对公司账户和付款方的预算始终会记录，管理员对 **他人** 预算的修改也会记录；用户修改自己的预算不记录，通过 MCP 修改的除外。前三个事件属于 **管理** 类别，`ai_spend_budget_alert_sent` 属于 **AI 使用** 类别，`ai_spend_budgets_changed` 属于 **智能体** 类别。参见 [AI 计费账户](ai-billing-accounts.md#budgets-and-alerts)。

### AI 使用 {#ai-usage}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `ai_usage_logged_for_other` | 记录这笔使用的账户 | `entry_id`、`target_user_id`、`target_login`（使用记录属于谁）、`source`、`tool`、`provider`、`model`、`usage_date`、`project_key`、`issue`、`reporter_api_key_id`；如果上报程序为它已替该用户记录过的条目发送了新的合计值，还有 `status: "updated"` 和 `revision`（重复发送且没有新内容时不写入记录） |
| `ai_usage_updated_by_other` | 修改他人条目的人 | 同上，另有 `changes`：每个变更的字段及其 `old` 和 `new`；评论有改动时只显示为 `comments: {"changed": true}` |
| `ai_usage_billing_overridden` | 手动设置或清除某条目计费账户的人（无论是自己的条目还是他人的） | 条目信息同上，另有 `override`（`set` 或 `cleared`）、`changes`（`billing_method`、`billing_account_id`、`payer` 和 `cost_type` 中发生变化的各项，带 `old` 和 `new`）以及 `billing_account`（`old` 和 `new` 的账户 slug）。如果同时还修改了其他字段，仍会为那些字段写入 `ai_usage_updated_by_other` |
| `ai_usage_excluded`、`ai_usage_included` | 把条目从报表中排除或重新纳入的人 | 条目信息同上 |
| `ai_usage_deleted` | 删除条目的人 | 条目信息，另有它的 `tokens` 和 `cost_type` |
| `ai_usage_logged`、`ai_usage_changed` | 智能体账户，通过 MCP（`specivo_log_ai_usage`；`specivo_ai_usage` 更新、排除或纳入条目） | `tool: "log_ai_usage"` 或 `"ai_usage"`、`source: "mcp"` 以及 `entry_id`；记录条目时另有 `target_login`、`tool`、`model`、`usage_date`、`project_key` 和 `issue`，修改时另有 `op` 和变更的 `fields` |
| `ai_usage_costs_recomputed` | 发起重新计算的管理员 | `provider`、`models`、`from`、`to`、`entries`（读取的条目数）、`changed`，以及边际成本和 API 等价价值按货币统计的 `before` / `after` 合计 |
| `agent_activity_purged` | 无（每日的工作活动清理，参见[配置](configuration.md)中的 `AGENT_ACTIVITY_RETENTION_DAYS`） | `cutoff`（保留的第一天）、`retention_days`、`deleted`、`stopped_early`（剩余部分由下一次运行删除） |

用户通过 Web 界面或 REST API 为自己记录的使用不在这里记录：他们随时可以看到自己的条目。通过 MCP 记录的则会记录（`ai_usage_logged`），与其他智能体工具调用一样。评论是自由文本，从不复制到日志中；提示词、代码或文件名也从不随 AI 使用一起存储。

### 会议录制文件 {#meeting-recordings}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `meeting_media_uploaded`、`meeting_media_deleted` | 上传或删除录制文件的人或智能体 | `number`（会议的编号），上传时还有 `replaced`、类型和大小；智能体的记录另有 `on_behalf_of` |
| `meeting_media_expired` | 无（每日的保留清理任务） | `number`、`retention_days` |
| `meeting_media_rejected` | 无（探测发现上传的文件无法读取并将其删除） | `number`、`attachment_id`、`reason`、`main_side` |
| `speech_connection_changed` | 保存[语音服务连接](../integrations/speech-service.md)或重新注册其 webhook 的全局管理员 | `action`（`saved` 或 `webhook_registered`）、`changed`（发生变化的字段，密钥有变化时为 `api_key`）、`enabled`、`receiver_mode`、`service_host`、`api_key_changed`、`webhook_registered`、`check_ok`，能力检查失败时还有 `check_error_code`；从不包含密钥或签名密钥 |
| `speech_webhook_rejected` | 无（发送方未登录） | `reason`：`not_configured`、`secret_unreadable`、`missing_headers`、`invalid_signature`、`stale`（时间戳偏差超过五分钟）或 `invalid_payload`；按客户端地址和原因每分钟最多一条，其余的只计数 |
| `meeting_media_reprobe_requested` | 要求重新探测录制文件的管理员（通过命令行发起时为无） | `scope`（`all` 或 `meeting`）、`count`（被重置为待处理的录制文件数）、`queued`（立即入队的探测数；其余由每小时的任务入队），针对单个会议时还有 `meeting_id` 和 `number`；通过命令行发起时有 `cli`，通过 API 密钥发起时有其主体信息 |
| `meeting_media_download_only_inherited` | 上传录制文件的人或智能体 | `number`、`attachment_id`，以及 `matched_meeting_id` 和 `matched_attachment_id`：实例中任意位置存在一个字节内容相同的录制文件，它在探测时让 ffprobe 崩溃，或者被设为仅供下载，因此这次上传从一开始就设为仅供下载（匹配的文件可能在另一个项目中；上传者不会得到提示） |
| `meeting_media_download_only_lifted` | 无（媒体工作进程对某个仅供下载的录制文件探测成功，于是它又可以在线播放了：可能是曾让 ffprobe 崩溃、后来被重新探测的文件，也可能是与这类文件字节内容相同的上传） | `number`、`attachment_id` |
| `meeting_media_played` | 播放录制文件的人 | `number`、`attachment_id`、`api_key_id`（浏览器会话没有此项）；智能体的记录另有 `on_behalf_of`，自主运行的智能体另有 `autonomous` |
| `meeting_media_downloaded` | 下载录制文件的人 | 同上；范围请求不包含第一个字节时有 `partial`；重复请求被合并计入本行时有 `suppressed` |

记录会注明项目和会议，但从不包含文件名。记录在文件发送之前写入，而不是传输结束时，所以长时间的下载或暂停的播放器不会推迟记录的写入。

播放器会用许多小的范围请求来获取录制文件，因此 `meeting_media_played` **按账户、API 密钥、录制文件、客户端地址和小时（UTC）各写入一次**：这一小时内的第一个请求写入记录，其余请求不写入，也不计数。同一小时内从第二个地址播放会写入第二条记录（同一个 IPv6 /64 网段内的地址算作一个）。同一个人的浏览器会话和 API 密钥分开计算。对该流的任何 `GET` 请求都算，返回 `416` 的也算。

`meeting_media_downloaded` **每次下载写入一次**：针对返回文件第一个字节的那个请求（没有 `Range` 请求头，或者范围包含第 0 字节，不论范围怎么写）。同一账户、API 密钥和地址在一分钟内对同一录制文件的多次下载不会逐条写入，而是计入下一条记录（`suppressed`）。下载路由上的其他范围请求（分段下载或断点续传的后续部分，或者除第一个字节之外几乎整个文件）会写入带 `partial` 的记录，按账户、API 密钥、录制文件、地址和小时各一条，重复的只计数。被 `400` 或 `416` 拒绝的请求不发送任何内容，也不写入下载记录。`HEAD` 请求不写入这两种事件。

流式接口同样会把整个文件发送给任何请求它的人；这样的请求记为 `meeting_media_played`，而不是下载。这两种事件说明的是使用了哪条路由，而不是客户端保留了文件的多少内容。

如果请求因调用方无权打开会议或会议没有录制文件而被拒绝，这两种事件都不写入。如果智能体被拒绝仅仅是因为它的服务对象无权打开会议，则写入 `on_behalf_of_refused`（权限为 `view_meetings`）。

如果会议写入操作被拒绝仅仅是因为智能体的服务对象无权查看该会议，也会写入一条经过限流的 `on_behalf_of_refused` 事件。这包括该人员在项目中缺少 `view_meetings` 的情况。该行带有项目、所请求的权限，以及操作者、API 密钥和人员的 ID。会议及其内容不会泄露。

缓存服务器（Valkey）不可达时，Specivo 无法在多个工作进程之间识别重复请求。此时每个工作进程各自维护 `meeting_media_played` 的小时窗口：每个工作进程、账户、API 密钥、录制文件、地址和小时最多一条记录，但绝不会一条都没有。下载记录遵循同样的规则：每个工作进程维护自己的窗口（完整下载为一分钟，部分下载为一小时），并把略过的下载次数作为 `suppressed` 计入同一组合的下一条记录。如果工作进程在此之前停止，这个计数就会丢失；这种情况会记录为一条警告日志。

### 客户 {#clients}

| 事件 | 谁 | 详情 |
|---|---|---|
| `client_created` | 添加[客户](../integrations/chat-sources.md#clients)的人或智能体 | `project_ids`、`home_project_id` |
| `client_updated` | 更改客户、将其从归档中恢复、更换其主项目或将其链接到项目的人或智能体 | `changed`（字段名称）；更换主项目时有 `home_project_id`；涉及链接时还有 `linked`、`unlinked` 和 `dedicated`（项目 ID） |
| `client_archived` | 归档客户的人或智能体 | `changed` |

这些行只用 ID 指明客户，从不使用名称，也从不包含其备注。

### 对话 {#conversations}

| 事件 | 谁 | 详情 |
|---|---|---|
| `conversation_connected` | 创建群聊的人或智能体，或连接群聊的机器人 | `kind`、`number`、`access`、`status`、`members`（数量）；机器人还有 `source_id`、`connect_code_id` 和 `connected_by`（生成代码的人） |
| `conversation_updated` | 更改群聊标题、访问权限、状态或客户的人或智能体 | 与上一行相同但不含 `members`，另有 `changed`（字段名称）；设置新的保留时间时还有 `old_days` 和 `new_days` |
| `conversation_members_changed` | 更改成员列表的人或智能体；对于已关联的账户，则为发送消息或代码的机器人、设置关联的管理员，或移除关联的人 | `added`、`removed` 和 `role_changed`（用户 ID）、`origin`（`person`，对于[已关联的聊天账户](../integrations/chat-sources.md#link-your-own-chat-account)则为 `verified_identity`） |
| `conversation_speaker_mapped` | 说明发送者是谁的人或智能体 | `number`、`speaker_id`、`target`（`user`、`external` 或 `none`）、`target_id`、`mapped_by` |
| `chat_account_linked` | 转交代码的机器人，或设置关联的管理员 | `source_id`、`identity_id`、`user_id`（账户所属的用户）、`by`（`code` 或 `administrator`） |
| `chat_link_code_checked` | 在关联账户之前询问关联代码属于谁的机器人 | `user_id`（生成代码的人） |
| `chat_account_unlinked` | 移除关联的用户，或管理员 | 同上；`by` 为 `user` 或 `administrator` |
| `conversation_deleted` | 删除群聊的人或智能体 | `kind`、`number`、`access`、`status` |
| `chat_account_do_not_record_changed` | 转达某人要求的机器人，或管理员 | `identity_id`、`source_id`、`do_not_record`、`by`（`user` 或 `administrator`） |
| `conversation_erasure_previewed` | 查询某次[擦除](configuration.md#erasure-requests)会更改哪些内容的管理员 | 与下一行相同 |
| `conversation_erasure_requested` | 确认[擦除](configuration.md#erasure-requests)的管理员 | `accounts`（数量）、`external_participant_ids`、`block`、`status`、`counts` |
| `conversation_erasure_completed` | 无：由执行擦除或放弃擦除的任务写入 | 同上，另有最终的 `counts`、`status`（`done` 或 `failed`）、`error`、`confirmed_by_id` 和 `autonomous` |
| `conversation_legal_hold_set`、`conversation_legal_hold_cleared` | 为群聊或会议转录稿设置或解除[法律保留](configuration.md#legal-hold)的人或智能体 | `kind`、`number`、`access`、`status` |
| `conversation_retention_applied` | 无：每日的[保留期限任务](configuration.md#conversation-retention) | `autonomous`、`months_dropped`、`months_held` 和 `months_blocked`（类型和月份）、`partitions_dropped`、`conversations` 和 `conversation_ids`（逐条失去消息的对话，前 500 个）、`messages_deleted`（来自这些对话）、`requests_deleted`、`message_keys_deleted`、`ingest_batches_deleted`、`failures`（未完成的内容和错误类型）、`stopped_early` |
| `conversation_passage_redacted` | 隐藏消息或其中一部分的人；或服务账户，其群聊删除了一条在这里改为隐藏的消息 | `number`、`passage_number`、`redaction_id`、`revision_id`、`whole`、`history_only`、`hidden_revisions`（计数），以及由群聊删除时的 `reason`（`source_deleted`） |
| `conversation_passage_deleted` | 删除消息的人或智能体，或其群聊删除了消息的服务账户 | `number`、`numbers`（消息）、`mode`（`purge`：文本已不存在；`hide`：管理员仍可阅读）、`origin`（`person` 或 `source`）；来自来源时还有 `source_id`；如果有人隐藏或删除过来自[导入的文件](../integrations/chat-sources.md#import-older-history)的消息，而群聊中有其他消息取代了它们，则以 `replaced_by` 代替 `mode`（取代它们的消息编号，顺序相同） |
| `conversation_request_dismissed` | 说明[客户请求](../integrations/client-requests.md)无需处理的人或智能体 | `kind`、`number`、`request_id` |
| `conversation_request_reopened` | 重新开放请求的人或智能体 | 同上 |
| `conversation_request_reminded` | 无：由定时任务提醒人员有请求等待过久 | `autonomous`、`requests`（每个请求的新级别，1 或 2，按其 ID 列出）、`notified`（收到通知的人数） |
| `conversation_request_issue_created` | 从请求创建工作项的人或智能体 | 同上，另有 `issue_id` |
| `conversation_request_suggestions_asked` | 让项目的 AI 提供商就某个群聊给出[建议](../integrations/client-requests.md#suggestions-of-an-ai)的人或智能体；此操作会将该群聊最近的消息发送给提供商 | `kind`、`number`（群聊）；通过 API 密钥时还有该密钥、其智能体会话，以及 `on_behalf_of` 或 `autonomous` |
| `conversation_request_suggestion_decided` | 接受或驳回[建议](../integrations/client-requests.md#suggestions-of-an-ai)的人或智能体 | `suggestion_id`、`suggestion`（`request` 或 `no_reply_needed`）、`decision`、`request_id`；通过 API 密钥时还有该密钥、其智能体会话，以及 `on_behalf_of` 或 `autonomous` |
| `conversation_source_created` | 添加[群聊来源](../integrations/chat-sources.md)的管理员 | `kind`、`status`、`service_account_id`、`settings` |
| `conversation_source_updated` | 更改来源的管理员 | 同上，另有 `changed`（字段名称） |
| `conversation_source_paused` | 暂停来源的管理员 | 与更新相同 |
| `conversation_connect_code_created` | 生成连接代码的人或智能体 | `connect_code_id`、`access` |
| `conversation_ingested` | 发送消息的服务账户 | `source_id`、`kind`、`number`、`mode`，该次调用中 `stored`、`updated`、`duplicate`、`stale`、`invalid` 和 `dropped` 的事件数量，以及 `totals`（自群聊连接以来的相同计数） |
| `conversation_history_imported` | 从文件[导入较早的历史记录](../integrations/chat-sources.md#import-older-history)的人或智能体，在导入结束时写入 | `kind`、`number`、`import_id`、`state`（`done`、`failed` 或 `cancelled`）、`error`、`counts`，以及文件中消息的时间范围（`first_at`、`last_at`）；通过 API 密钥时还有该密钥、其智能体会话，以及 `on_behalf_of` 或 `autonomous` |
| `conversation_edit_suppressed` | 因有人隐藏了消息中的文本而未应用其编辑的服务账户；或发送了曾由他人[从文件导入](../integrations/chat-sources.md#import-older-history)后又删除的消息的账户 | `source_id`、`kind`、`number`、`numbers`（消息）和 `deleted`（其中已删除的消息） |
| `conversation_ingest_refused` | 调用被拒绝的账户 | `source_id`、`code`（`wrong_account`、`source_paused`、`module_off`、`ingest_not_permitted`、`conversation_paused`、`conversation_archived`、`connect_code_invalid`、`link_code_invalid`、`account_already_linked` 或 `notice_required`），以及已知时群聊的 `kind` 和 `number` |
| `conversation_notice_changed` | 发布[记录通知](recording-chats.md)文本，或更改其中组织或联系方式的管理员 | 新文本的 `language` 和 `version`；或 `settings`（已更改设置的名称），其后为因此产生新版本的每份文本各写一行 |
| `conversation_notice_posted` | 上报群聊中的通知，或上报其已置顶或不再置顶的服务账户 | `source_id`、`kind`、`number`、`language`、`version`、`pinned`、`posted_at`、`first_notice_at`（在此之前写的内容不会记录）和 `reported`：群聊中尚未有的每个通知的语言、版本和时间。仅更改 `pinned` 时，每分钟最多写入一次 |

`conversation_ingested` 和 `conversation_ingest_refused` 按来源、群聊、账户和代码每分钟最多写入一次，`conversation_edit_suppressed` 对相同的消息每分钟最多写入一次。下一行会以 `suppressed` 统计被省略的调用次数；对于已发送的消息，两行 `totals` 之差即为其间存储的全部内容。

通过 API 密钥进行的更改会附加 `api_key_id`、`agent_session_id`，以及 `on_behalf_of` 或 `autonomous`。任何一行都不包含标题、姓名或消息。

### 会议片段链接 {#meeting-passage-links}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `meeting_passage_links_dropped` | 删除片段或替换转录文本的人或智能体 | `number`（会议的编号）和 `conversation_id`（其转录文本的 ID）、`trigger`（`delete`、`replace`，或 `retention`：段落已过期，无人操作）以及 `links`：每个被移除链接的 `id`、目标的 `kind`（`issue` 或 `wiki_page`）、`target_id` 和 `project_id`；智能体的记录另有 `on_behalf_of`，自主运行的智能体另有 `autonomous` |
| `meeting_passage_rule_links_added` | 因导入转录文本或编辑片段而触发工作项编号规则的人或智能体 | `number`（会议的编号）和 `conversation_id`（其转录文本的 ID），以及 `links`：规则为其他项目的工作项创建的每个链接，包含 `id`、`issue_id` 和 `project_id`；智能体的记录另有 `on_behalf_of`，自主运行的智能体另有 `autonomous`。规则无法建立链接的编号从不列出 |
| `meeting_proposal_decided` | 接受或拒绝会议提议的人或智能体 | `number`（会议的编号）、`proposal_id`、`kind`（`summary`、`decision`、`action_item` 或 `link`）、`decision`（`accepted` 或 `rejected`）、提议的 `origin`（`agent` 或 `llm`）；接受时另有 `edited` 以及由此生成的对象的 ID（`decision_id`、`issue_id`、`action_item_id` 或 `passage_link_id`）；通过 API 密钥操作时有 `api_key_id`，以及 `on_behalf_of` 或 `autonomous`。提议的文本从不出现在记录中 |

片段只要还链接着某个工作项或维基页面，就不能删除；不使用 `force_links` 的话，它所在的转录文本也不能替换。但如果链接的目标已经无法访问（回收站中的维基页面，或者所在项目的对应模块已关闭），这个链接不会阻止这两种操作：没有人能手动移除它，所以删除或替换操作会连同片段一起把它移除。由于页面可以恢复、模块可以重新开启，每一次这样的移除都会连同被移除的链接记录在这里。本来就不构成阻碍的链接（被拒绝的建议、未确认的工作项编号链接）不会列出；删除或替换操作没有移除这类链接时，不写入记录。一行最多列出 200 个链接；替换操作移除的链接更多时，会写入多行。

这条记录属于 **工作项和维基** 类别。它不出现在转录文本的历史记录中，因为那是会议读者能看到的。

### 智能体会话和 Hermes 接收器 {#agent-sessions-and-hermes-receivers}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `agent_session_linked` | 智能体账户，通过 MCP（`specivo_agent_session` 设置客户端会话 ID 或正在处理的工作项） | 会话，以及工作项（记录归入该工作项所在的项目）；清除工作项时（`issue_ref=""`），`issue_cleared` 保存原来的编号。清除一个本来就没有工作项的会话不写入记录 |
| `notifications_updated` | 智能体账户，通过 MCP（`specivo_notifications` 把通知标记为已读或已完成：`read`、`done`、`read_all`） | `tool: "notifications"`、`source: "mcp"`、`op`、它指明的 `ids`、`issue_ref` 或 `project_key`，以及 `updated`（改动的数量）；指明了工作项或项目时，记录归入对应的项目 |
| 带有 `action: "agent_works_for_changed"` 的 `member_change` | 管理员 | `target_user_id`、`target_login`（智能体）、`works_for_id` 和 `previous_works_for_id` |
| `hermes_receiver_created`、`hermes_receiver_updated`、`hermes_receiver_deleted` | 管理该接收器的人 | 接收器 |
| `hermes_event_rejected` | 无（发送方未登录） | 事件被拒绝的原因 |
| `agent_session_started`、`agent_session_ended` | 接收器的账户 | 会话，来自 Hermes 事件 |
| `agent_tool_called`、`agent_approval_requested`、`agent_approval_resolved`、`agent_subagent_started`、`agent_subagent_stopped` | 接收器的账户 | 步骤：工具名称、状态和它指明的标识，从不包含发送给工具的内容或工具返回的内容 |

参见 [Hermes 事件](../ai-agents/hermes-events.md)和[智能体会话](../ai-agents/capabilities.md#agent-sessions)。

### 重复模板 {#recurring-patterns}

| 事件 | 操作者 | 详情 |
|---|---|---|
| `recurring_author_refused` | 模板的作者（生成器运行时没有人登录） | 模板、它的项目、`reason`（`author_inactive`；或 `author_not_permitted` 加上缺少的权限 `add_issues` 或 `set_issues_private`；或 `template_status_not_allowed`）以及 `skipped`，即本次运行跳过的重复项数量。每次跳过了内容的生成运行写入一条；参见[重复任务](../projects/recurring-tasks.md#when-the-author-leaves) |
| `recurring_pattern_taken_over` | 接管该系列（通过网页、REST 或 MCP）并成为其作者的人 | 模板、它的项目、`previous_author_id` 和 `previous_author_person_id`（如果前一位作者是智能体，则为当时为其记录的服务对象）；调用方本来就是作者时不写入，除非调用方是智能体，且它现在的服务对象与当时为它记录的不是同一个人，或者最后的写入者是因服务对象变更而被停止的智能体。作为作者的智能体在被调整给另一个人之后编辑自己的系列，也会写入此事件 |
| `recurring_pattern_written_by_other` | 保存、跳过某个重复项或删除非本人创建的模板的人 | 模板、它的项目、`action`（`update`、`override`、`skip`、`split` 或 `delete`）、`author_id`、`author_person_id`、`on_behalf_of`（写入者是智能体时，它的服务对象）；更新时有 `fields`，覆盖、跳过和拆分时有 `occurrence_at`，拆分时有 `new_pattern_id` |
| 针对 `recurring_pattern` 的 `access_denied` | 试图接管该系列的人 | 模板、它的项目、此人自己缺少的权限（`add_issues` 或 `set_issues_private`）、`action` 为 `take_over`，以及 `author_id`；有限流。如果被拒绝的是智能体的服务对象，则记为 `on_behalf_of_refused` |
| 针对 `recurring_pattern` 的 `on_behalf_of_refused` | 创建或最后保存该模板的智能体（生成器运行时没有人登录） | 模板、它的项目、`reason`（`on_behalf_of_inactive`、带权限的 `on_behalf_of_not_permitted`，或 `on_behalf_of_reassigned`）、`author_id` 以及 `via`：智能体是模板作者时为 `author`，智能体最后保存了他人的模板时为 `last_writer`。按智能体和模板限流 |
| `reason` 为 `on_behalf_of_reassigned` 的 `on_behalf_of_refused` | 创建或最后保存该模板的智能体（生成器运行时没有人登录） | 它的项目、`on_behalf_of`（智能体当时为谁保存的模板）和 `works_for`（它现在的服务对象，或者无）。当智能体已改为服务其他人、而生成运行又跳过了内容时写入，限流方式与该智能体的其他 `on_behalf_of_refused` 记录相同；参见[重复任务](../projects/recurring-tasks.md#through-an-ai-agent) |

### 嵌入模型与维护运行 {#embedding-models}

| 事件 | 账户 | 详情 |
|---|---|---|
| `embedding_model_registered` | 注册它的管理员 | `model_id`、`model_name`、`fingerprint`、`dimensions`；通过 API 密钥操作时另有 `api_key_id`、`agent_session` 以及 `on_behalf_of` 或 `autonomous`；通过命令行操作时有 `cli` |
| `embedding_model_activated` | 激活它的管理员 | `model_id`、`model_name`、`fingerprint`、`previous_model_id`、`suggestions_copied`（一并迁移的已忽略和已接受的链接建议），以及同上的主体信息 |
| `embedding_model_retired` | 激活其替代模型的管理员 | `model_id`、`model_name`、`fingerprint`、`replaced_by`，以及同上的主体信息。在 0.20.0 之前，这个名称表示模型的存储被删除（现在是 `embedding_model_dropped`） |
| `embedding_model_rebuilt` | 让已停用的模型重新开始构建的管理员 | `model_id`、`model_name`、`fingerprint`，以及同上的主体信息 |
| `embedding_model_drop_requested` | 发送 `DELETE` 的管理员，或者无 | `model_id`、`model_name`、`task_id`、`restarted`（失败或丢失的删除任务被重新启动）、`reason`（`requested`；已停用模型被自动删除时为 `grace_period`，此时带有 `autonomous`），以及同上的主体信息 |
| `embedding_model_dropped` | 无（工作进程任务） | `model_id`、`task_id`、`requested_by`（管理员的 ID）、`dropped`（分区被删除的表）、`autonomous` |
| `embedding_model_drop_failed` | 无（工作进程任务） | `model_id`、`task_id`、`requested_by`、`error`（只有错误的名称和代码）、`autonomous`；在最后一次尝试失败时写入，以及在该模型是默认模型或被设为默认模型时写入 |
| `embedding_backfill_started` | 启动它的管理员 | `model_id`、`model_name`、`task_id`、`restart`，以及同上的主体信息 |
| `maintenance_run_requested` | 要求重建全文搜索索引或重建链接图的人 | `job`（`fts_reindex` 或 `link_rebuild`）、`scope`（`instance` 或 `project:<id>`）、`task_id`、`restart`、`force`（仅重建操作），以及同上的密钥主体信息 |

这些运行的进度（对任务状态的 `GET` 请求）也会说明当前这次运行是谁启动的，不论是全新运行还是恢复运行：`requested_by_id`、`requested_by_login` 和 `run_options`（`restart`，重建操作还有 `force`）。由实例自己启动的运行（升级后的回填、命令行运行）不注明任何人。

记录会注明模型（`embedding_model` 及其 ID）。参见[更换模型](semantic-search.md#changing-the-model)和[为现有内容建立索引](semantic-search.md#index-existing-content)。

### 凭据审计留痕 {#credential-audit-trail}

| 事件 | 账户 | 详情 |
|---|---|---|
| `credential_audit_purged` | 无（每日的凭据审计清理，参见[配置](configuration.md)中的 `CREDENTIAL_AUDIT_RETENTION_MONTHS`） | `cutoff`（保留的第一天）、`retention_months`、`deleted`、`stopped_early`（剩余部分由下一次运行删除） |

这条记录注明的对象是该留痕本身（`credential_audit_log`，没有 ID），属于 **管理** 类别。

### 搜索展示记录 {#search-impressions}

| 事件 | 账户 | 详情 |
|---|---|---|
| `project_search_impressions_changed` | 修改项目 `search_impressions` 设置的人 | `project_key`、`old` 和 `new`（`true`、`false`，或 `null`：跟随项目的可见性）、`effective`（该项目的搜索结果现在是否会被存储） |
| `search_impressions_purged` | 无（每日的搜索展示记录清理，参见[配置](configuration.md)中的 `SEARCH_IMPRESSION_RETENTION_DAYS`） | `cutoff`（保留的最早时刻）、`retention_days`、`deleted`、`stopped_early`（剩余部分由下一次运行删除） |

项目设置的变更属于 **访问** 类别，清理属于 **管理** 类别。只有已登录的人才能让项目开始存储展示记录：通过 API 密钥操作会返回 403 `api_key_not_allowed`。

### 接收邮件 {#incoming-mail}

参见[接收邮件](incoming-mail/index.md)。

| 事件 | 账户 | 详情 |
|---|---|---|
| `mail_in_settings_changed` | 保存 **管理 → 接收邮件 → 设置** 的管理员 | `changes`：每项变更的设置及其 `old` 和 `new` 值 |
| `mail_source_created`、`mail_source_updated`、`mail_source_secret_rotated`、`mail_source_deleted` | 管理员 | `source_id`、`name`、`kind`（`http` 或 `imap`）；更新时另有 `changes`，即变更字段的名称 |
| `mail_source_raw_purged` | 点击 **清除已存储的原始邮件** 的管理员 | 上述邮件源字段以及 `files`，即移除的文件数 |
| `mail_in_source_rejected` | 无（某个 HTTP 邮件源拒绝了请求；按地址、原因和邮件源每分钟最多一条） | `reason`：`disabled`、`unknown_source`、`inactive_source`、`missing_secret`、`invalid_secret`、`secret_unreadable` 或 `secret_changed`；已知时还有 `source_id` |
| `mail_reply_accepted`、`mail_reply_rejected` | 回复地址被使用的那个人 | `inbound_message_id`、添加了评论时该评论的日志 ID、被拒绝时的 `reason`、信任级别和 `sender_mismatch` |
| `mail_reply_addresses_revoked` | 管理员 | 回复地址被撤销的人 |
| `project_conversation_retention_changed` | 更改项目群聊保留天数的人 | `project_key`、`old` 和 `new`（天数，或 `null`：与实例的保留时间相同）；通过 API 密钥时还有该密钥、其智能体会话，以及 `on_behalf_of` 或 `autonomous` |
| `project_conversation_suggestions_changed` | 开启或关闭[新消息后自动建议](../integrations/client-requests.md#suggestions-of-an-ai)的人 | `project_key`、`old` 和 `new`；通过 API 密钥时还有该密钥、其智能体会话，以及 `on_behalf_of` 或 `autonomous` |
| `project_reply_by_email_changed` | 修改项目 **邮件回复** 选项的人 | `project_key`、`old` 和 `new`（`true`、`false`，或 `null`：跟随实例默认值） |
| `inbound_message_raw_read` | 下载原始邮件或打开某人原始邮件的管理员 | `inbound_message_id`、`source_id` |
| `inbound_message_reprocessed` | 点击 **重新处理** 的管理员 | `inbound_message_id`、`previous_reason` |
| `inbound_mail_purged` | 无（每日清理） | `raw_files`、`orphan_files`、`rows`、`rows_cleared`、`tombstones_kept`、`tombstones_dropped`、`raw_retention_days`、`log_retention_days` |

回复和撤销属于 **登录** 类别，项目选项属于 **访问** 类别，其余属于 **管理** 类别。被拒绝的投递同时也出现在 **已拒绝** 中。

## 个人数据 {#personal-data}

审计日志包含个人数据，每位实例管理员都可以读取：

- 被记录的人和智能体的 **客户端地址（IP）** 和 **用户代理**。
- 执行操作或被操作的账户的 **登录名**。
- 电子邮件变更事件中的 **电子邮件地址**：旧地址和新地址，以及请求变更的目标地址。
- 人和智能体输入的 **搜索文本**（最多 500 个字符）。

保留期限不要超过实际需要，在隐私声明中提及这份日志，并在答复个人数据查询请求时把它包含在内。部署在反向代理之后时，请设置 [`TRUSTED_PROXIES`](configuration.md#client-addresses-behind-a-proxy)，这样日志记录的是客户端的地址，而不是代理的地址。
