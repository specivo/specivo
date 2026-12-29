# 群聊中的请求 {#requests-in-chats}

客户在群聊中发言后，应当有人答复。对于客户写的内容，Specivo 会保留一个 **请求**，直到内部人员答复、相关消息链接到工作项（Issue），或有人说明无需处理。它只依据消息的顺序和时间：不需要 AI。如果愿意，也可以让 AI [建议](#suggestions-of-an-ai)哪些内容看起来像请求，再由人员决定。

请求适用于[群聊来源](chat-sources.md)发送的每个群聊。你可以在项目的 **群聊 → 客户请求** 下找到它们，也可以在[群聊页面](chats.md)上看到。所有功能也都可以通过 [REST API](#read-requests) 使用。

## 请求列表 {#the-list-of-requests}

![项目的客户请求](../../assets/img/client-requests.webp)

**客户请求** 显示你可以打开的群聊中的请求，最先到期的排在最前面。标签页如下：

| 标签页 | 内容 |
|---|---|
| **开放** | 所有等待中的请求，包括已逾期的 |
| **已逾期** | 等待时间过长的请求 |
| **已回复但无工作项** | 已回复，但缺少项目所要求的工作项。仅在[项目要求创建工作项](#settings-of-a-project)时显示 |
| **已解决** | 已回复、已链接到工作项，或无需回复 |

每一行显示客户、开头的文字、请求已等待的[工作时间](#working-hours)、回复截止时间以及由谁处理。点击文字可跳转到群聊中的消息。可以按客户、负责人和群聊筛选。有人在群聊中答复后，该行会自动消失，无需重新加载页面。

**指派给我的** 显示所有项目中指派给你的请求。左侧边栏中的 **我的客户请求** 可从任意页面直达该列表。只要你在至少一个使用客户请求的项目中可以查看对话，就会看到这个入口。

每一行都有以下按钮。**创建工作项** 需要 **创建工作项** 权限，其他按钮需要 **管理对话** 权限。在群聊页面上，每个等待中的请求的第一条消息下方也有同样的按钮：

| 按钮 | 作用 |
|---|---|
| **创建工作项** | 从请求创建工作项。对话框显示该请求的消息，最多 50 条。**将消息复制到工作项中** 只复制这些消息，不会复制其他消息。如果群聊仅对其成员开放，此选项默认关闭，因为可能有更多人能阅读该工作项；此时主题也为空，由你自己填写 |
| **链接工作项** | 将消息链接到已有的工作项。启用语义搜索时，会先列出语义最接近的工作项 |
| **指派** | 说明由谁处理。只列出可以打开该群聊的人员 |
| **无需回复** | 将请求移出列表。可以填写原因 |
| **重新开放** | 让已回复或无需回复的请求从现在起重新等待。这类请求位于 **已解决** 下 |

你无法在 Specivo 中答复客户：在群聊中回复，请求即视为已回复。

如果在对话框打开期间，客户再次发言或编辑消息，或者其他人更改了该请求，Specivo 不会执行任何操作，并会给出提示。**创建工作项** 随后会显示消息的当前内容，并保留你已输入的内容：请阅读后再次点击按钮。其他对话框请关闭后重新打开。

## 哪些内容会成为请求 {#what-becomes-a-request}

客户连续写的内容算作一个请求。请求从其第一条消息开始，回复时限也从该消息算起。

- 群聊中的每个讨论串都有自己的请求。不属于任何讨论串的消息归在一起。
- 所有非内部人员都是客户，包括尚未映射的发送者。[群聊中谁是谁](chat-sources.md#who-is-who-in-a-chat)说明了哪些人算作内部人员。
- 机器人的消息和系统消息会被忽略。
- 来源发送较早的历史记录（`backfill`）时，已经逾期的消息不会产生请求。

| 状态 | 含义 |
|---|---|
| `open` | 等待答复 |
| `answered` | 内部人员已答复 |
| `linked` | 其中一条消息已链接到工作项 |
| `dismissed` | 有人说明无需处理，或其消息已被删除 |

### 哪些内容算作答复 {#what-counts-as-an-answer}

- 内部人员在同一讨论串中、客户最后一条消息之后发送的消息；
- 内部人员在群聊任意位置发送的、对该请求某条消息的回复；
- 内部人员对其中某条消息的表情回应（如果项目允许）。

客户在得到答复后再次发言，会产生新的请求。编辑消息或隐藏文本不会更改任何请求。被删除的消息会离开其所属的请求；如果它是唯一的消息，请求会以 `message_removed` 为原因标记为无需处理。已有工作项的请求会保持 `linked` 状态，直到你移除链接。

## 项目设置 {#settings-of-a-project}

拥有 **管理项目设置** 权限的人员可以在 **设置 → 客户请求** 下找到这些设置：

![客户请求的设置](../../assets/img/client-request-settings.webp)

也可以通过 `PATCH /api/v1/projects/ACME/` 设置：

| 字段 | 含义 |
|---|---|
| `conversation_request_rule` | `every_client_message`（默认），或 `marked_only`：只有被人标记的消息才会成为请求 |
| `request_requires_issue` | 已回复的请求是否仍需要工作项。默认 `false` |
| `requests_on_calendar` | 在[日历](../getting-started/calendar.md)、日程和符合条件的订阅中显示客户请求的截止时间。默认 `true` |
| `staff_reaction_answers` | 内部人员的表情回应是否算作答复。默认 `false` |
| `request_gap_hours` | 未答复的请求经过多少工作小时后逾期，范围 0.25 到 240。默认 4 |
| `request_issue_gap_hours` | 在需要工作项的项目中，已回复但没有工作项的请求经过多少工作小时后逾期。范围相同。默认 24 |
| `working_hours` | 团队的工作时间，见下文 |
| `conversation_suggestions_auto` | 出现新消息后，是否向项目的 AI 提供商请求[建议](#suggestions-of-an-ai)。默认 `false` |
| `ai_agent_confirm` | AI 智能体是否可以接受和驳回他人的建议。默认 `false` |

### 工作时间 {#working-hours}

只计算工作时间。未作任何设置时，工作时间为周一至周五 09:00 到 18:00，时区为管理员为实例设置的时区（**管理 → 设置**）。周五 17:00 提出的请求，如果回复时限为 4 小时，则在周一 12:00 到期。

```json
{"working_hours": {
  "timezone": "Asia/Bangkok",
  "weekdays": [1, 2, 3, 4, 5],
  "start": "09:00", "end": "18:00",
  "holidays": ["2026-12-10", "2026-12-31"]
}}
```

- `weekdays`：1 表示周一，7 表示周日。
- `start` 和 `end` 在每个工作日都相同，且至少相隔一小时。不支持跨越午夜的班次；`"24:00"` 表示当天结束。
- `holidays`：最多 400 个没有工作时间的日期。
- `timezone`：省略或发送 `null` 时，使用实例的时区。

该对象会替换原有对象：省略的字段会恢复为默认值。

更改时限或工作时间后，等待中的请求会得到新的截止时间。按新规则已经逾期的请求不会立即触发提醒，而是再经过一个完整的回复时限之后才提醒。如果开启 `request_requires_issue`，很久以前已回复的请求不会触发提醒。

## 提醒 {#reminders}

Specivo 每五分钟检查一次等待时间过长的请求，并发送[通知](../notifications/index.md)：

| 时机 | 通知谁 |
|---|---|
| 请求已逾期 | 该请求的负责人。如果没有负责人，则通知群聊的所有者；如果没有所有者，则通知其他成员 |
| 等待时间达到时限的两倍 | 项目中拥有 **管理对话** 权限且可以打开该群聊的所有人 |

- 只有可以打开该群聊的人员才会收到通知，之后也只有他们能看到该通知并将其计入数量。AI 智能体只有在其所代表的人员也能打开该群聊时才会收到通知。在项目中没有角色的管理员不会收到通知。
- 一条通知涵盖一个群聊中所有已逾期的请求。通知中只写明群聊名称，绝不包含所写的内容。点击通知会打开群聊并定位到第一个逾期请求。
- 有人答复、链接请求或将其标记为无需回复后，该请求会从通知中移除。最后一个请求移除后，通知变为 **已完成**。
- 如果某次提醒延迟发出，例如因为服务器停机，第二次提醒会在一个完整的回复时限之后发出。
- 群聊已暂停或已归档、其来源已暂停，或者项目已关闭或已归档时，不会通知任何人。

### 请求指派给谁 {#who-a-request-is-assigned-to}

将等待中的请求指派给其他人时，对方会立即收到通知，即使首次提醒已经发出也是如此；有人重新开放该请求时，对方会再次收到通知。你自己接手请求时不会收到通知。

它与提醒使用同一条通知：每人每个群聊一条，不包含所写的内容。请求被答复、链接、标记为无需回复，或被指派给其他人之后，会从该通知中移除。在最后一种情况下，逾期提醒会保留给原来的负责人。如果项目要求每个已回复的请求都有工作项，请求会一直保留在通知中，直到创建了工作项。

两者都遵循[通知设置](../notifications/settings.md)中的 **提及和指派** 类别，电子邮件也是如此。

## 读取请求 {#read-requests}

| 调用 | 用途 |
|---|---|
| `GET /api/v1/projects/ACME/conversation-requests/` | 项目的请求，最先到期的排在最前面。筛选参数：`status`、`overdue=true`、`client`、`assignee`、`conversation`（群聊编号） |
| `GET /api/v1/users/me/conversation-requests/` | 所有项目中指派给你的请求。筛选参数：`status`、`overdue=true` |

你能看到你可以打开的群聊中的请求，计数也只包含这些请求。响应中包含群聊、消息编号和提出请求的人，但不会重复所写的内容。

## 处理请求 {#work-with-a-request}

| 调用 | 用途 |
|---|---|
| `POST /api/v1/projects/ACME/conversations/chat/7/passages/18/request/` | 将消息 18 标记为请求。它从现在起开始等待。可以附上你读取该消息时的 `lock_version`：如果消息在此之后被编辑或隐藏，则返回 `409` |
| `PATCH /api/v1/projects/ACME/conversation-requests/{id}/`，附 `assignee_id` 和 `lock_version` | 说明由谁处理；`null` 表示不指派给任何人。该人员必须能够打开该群聊，并且[会收到通知](#who-a-request-is-assigned-to) |
| `POST …/conversation-requests/{id}/dismiss/`，附 `lock_version`，可选附 `reason` | 无需处理。所有可以打开该群聊的人员都能看到原因 |
| `POST …/conversation-requests/{id}/reopen/`，附 `lock_version` | 让已回复或已标记为无需处理的请求从现在起重新等待 |
| `POST …/conversation-requests/{id}/link/`，附 `target`（`ACME-12`）和 `lock_version` | 将其第一条消息链接到工作项，请求随之了结。已标记为无需处理的请求必须先重新开放 |
| `POST …/conversation-requests/{id}/issue/` | 从请求创建工作项 |

`lock_version` 随请求一起返回。如果它不是当前值，则返回 `409`：说明在你读取之后请求已发生变化，例如客户又发了言。

除创建工作项外，以上操作都需要 **管理对话** 权限；创建工作项需要能够打开该群聊，并在工作项所属项目中拥有 **创建工作项** 权限。

### 创建工作项 {#create-an-issue}

```bash
curl -X POST https://specivo.example.com/api/v1/projects/ACME/conversation-requests/42/issue/ \
  -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" \
  -d '{"subject": "Gate does not open", "tracker_id": 1}'
```

`project_key`、`description`、`assigned_to_id`、`priority_id`、`numbers`、`versions` 和 `lock_version` 都是可选的。`numbers` 列出用于创建工作项的请求消息，最多 50 条。工作项会链接到这些消息。`versions` 是你读取时每条消息的 `lock_version`，顺序与消息相同。如果其中某条消息在此之后被编辑、隐藏或删除，则返回 `409`，且不会创建任何内容。不提供 `versions` 时，会按当时的内容复制消息，即使与你读到的不同。

能阅读工作项的人往往比能阅读群聊的人多。因此由 `copy_quote` 决定是否将客户的消息复制到描述中。不提供它时，只有当群聊对整个项目开放、工作项位于同一项目，且该项目不是公开项目时，才会复制。如果群聊中有隐藏的文本，则不会复制任何内容，即使设置了 `"copy_quote": true`。如果请求包含多条消息，只会复制你在 `numbers` 中指定的消息；不提供它则返回 `422`，以确保你绝不会复制自己没有读过的消息。响应中的 `quote_copied` 说明实际处理结果。之后即使消息被隐藏或删除，副本仍会留在工作项中，Specivo 会将其列出：见[含有副本的工作项](chat-sources.md#issues-that-hold-a-copy)。

### 将消息链接到工作项 {#link-messages-to-an-issue}

| 调用 | 用途 |
|---|---|
| `GET /api/v1/projects/ACME/conversations/chat/7/links/` | 该群聊的消息所链接到的工作项和维基页面，仅限你有权查看的内容 |
| `POST …/conversations/chat/7/passages/18/links/`，附 `{"target": "ACME-12"}` | 链接消息 18。加上 `"last": 21` 则链接从 18 到 21 的消息，按时间顺序且位于同一讨论串中，最多 50 条 |
| `DELETE …/conversations/chat/7/links/{id}/` | 移除链接 |

这需要 **管理对话** 权限，以及编辑该工作项或维基页面的权限。链接到工作项会使这些消息所属的请求变为 `linked`。移除最后一个链接后，如果请求之前已回复，则变为 `answered`，否则重新变为 `open`。

### 可能与哪个工作项有关 {#which-issue-it-may-be-about}

`GET /api/v1/projects/ACME/conversation-requests/{id}/suggested-issues/` 列出项目中与该请求语义最接近的工作项，最多五个，且仅限你有权查看的工作项。它使用语义搜索的嵌入模型；不会向 AI 提供商发送任何内容，也不会存储任何内容。

- 如果你的实例没有嵌入模型，`available` 为 `false`。
- 如果消息尚未进入语义搜索，`indexed` 为 `false`。请过几分钟再次查询。
- 如果用于比较的文本中包含仅存在于[导入的文件](chat-sources.md#import-older-history)中的文字，`imported` 为 `true`。
- `score` 为 1 表示语义相同。如果确实是对应的工作项，请自行链接。

## AI 的建议 {#suggestions-of-an-ai}

AI 可以指出规则无法判断的情况。在人员接受之前，不会有任何变化：

| `kind` | 它表示 | 接受后 |
|---|---|---|
| `request` | 这些客户消息看起来像一个请求，其间没有其他人发言。使用 `marked_only` 时，会向项目的 AI 提供商请求这类建议 | 它们成为一个请求，从现在起开始等待 |
| `no_reply_needed` | 这个待处理的请求无需回复，例如一句“谢谢”。使用 `every_client_message` 时，会向提供商请求这类建议 | 该请求标记为无需处理 |

建议来自 AI 智能体（AI agent，通过 MCP 或 REST），或来自[项目的 AI 提供商](../projects/index.md#concept-extraction-ai)（如果已配置）。

建议显示在群聊页面的消息上方，带有 **接受** 和 **驳回** 按钮。消息下方的 **使用 AI 建议请求** 会询问项目的提供商。没有提供商时，该处会说明如何改由智能体完成。完全没有 AI 的实例不会显示这些内容。

| 调用 | 用途 |
|---|---|
| `GET …/conversations/chat/7/request-suggestions/` | 等待决定的建议。使用 `status=accepted` 或 `status=rejected` 可获取最近已决定的建议。`available` 说明项目是否有提供商 |
| `POST …/request-suggestions/run/` | 就最近的消息询问项目的提供商。建议稍后会出现在列表中。每个群聊每两分钟最多一次 |
| `POST …/request-suggestions/`，附 `items` | 供智能体使用：提出建议，见下文 |
| `POST …/request-suggestions/{id}/accept/` | 执行建议的内容。如果在此期间群聊已发生变化，则返回 `409` |
| `POST …/request-suggestions/{id}/reject/` | 保持一切不变。相同的消息不会再次被建议 |

所有可以打开该群聊的人员都能阅读建议。其余操作需要 **管理对话** 权限。

- 建议按编号引用消息，不包含消息的任何文本。其中某条消息被编辑、隐藏或删除后，与之相关的未决建议会消失。
- `decided_channel` 说明建议是如何决定的：`browser` 表示由已登录的人员决定，`api_key` 表示由智能体决定，`login_token` 表示由使用人员登录身份的脚本决定。
- 只有开启了项目设置 `ai_agent_confirm`，API 密钥或登录令牌才能接受或驳回建议，而且绝不能接受其自身账户提出的建议。

### AI 提供商会收到哪些内容 {#what-the-ai-provider-gets}

每次运行会发送最近消息的编号和文本（最多 100 条，总计约 20,000 个字符），以及每条消息是由客户还是内部人员所写。不会说明消息是谁写的；文本中出现的姓名会原样发送。较长的消息只发送前 1,000 个字符。隐藏的文本以占位符形式发送。已删除的消息不会发送，仅存在于[导入的文件](chat-sources.md#import-older-history)中的消息也不会发送：它们不会触发运行，任何建议（包括智能体的建议）也不会涉及它们。只有此项目的提供商会收到这些内容。所用 token 会计入发起询问的人员的 [AI 使用](../projects/ai-usage.md)，工具为 `specivo-conversations`。

设置 `"conversation_suggestions_auto": true` 后，运行也会自动启动：在新消息出现约五分钟后，且每个群聊在这段时间内最多一次。只有拥有 **管理项目设置** 权限且已登录的人员才能开启它，并且项目必须先配置提供商。没有新内容可询问时，不会发送任何内容。使用量记录在开启者名下，并且只发送此人可以打开和管理的群聊：对于仅限成员的群聊，此人必须是成员。此人失去管理项目的权限后，运行会停止。移除提供商后，该设置会关闭。

### 由你自己的智能体提出建议 {#suggestions-of-your-own-agent}

```json
{"items": [{"kind": "request", "passage_numbers": [18, 19], "quote": "open the gate"}]}
```

每次调用最多 50 个条目。每个条目单独检查；响应会说明每个条目是已存储，还是因何被丢弃（`reason`）。`quote` 必须逐字出现在其中一条消息中。它用于证明智能体已读过这些消息，不会被存储。对于 `no_reply_needed`，请列出该请求的所有消息。

## 通过 MCP {#over-mcp}

启用 `conversations` [工具集](../ai-agents/connecting.md#choose-toolsets)后，AI 智能体可以用 `specivo_conversation_requests` 处理请求（列出、标记、链接到工作项、创建工作项、指派、标记为无需处理、重新开放，以及提出、接受和驳回[建议](#suggestions-of-an-ai)），并用 `specivo_read_conversation` 读取消息。代表某人工作的智能体只能看到和更改该人员有权处理的请求。链接一段连续的消息以及移除链接需要通过 REST 完成。下文的报告对应 `specivo_conversation_report`。

## 报告 {#reports}

两份报告展示与客户协作的情况。你需要在项目中拥有 **查看对话** 和 **查看工作项** 权限。报告只统计你可以打开的群聊以及你有权查看的工作项和评论，因此同事看到的数字可能不同。

它们位于请求列表旁边：**请求报告** 和 **客户动态**。

![客户请求报告](../../assets/img/client-request-report.webp)

| 调用 | 用途 |
|---|---|
| `GET /api/v1/projects/ACME/reports/conversation-requests/?from=2026-12-01&to=2026-12-31` | 请求的处理情况。不提供日期时：最近 30 天。最多 366 天 |
| `GET /api/v1/projects/ACME/reports/client-activity/?days=14` | 工作项有变化但群聊沉寂的客户。`days` 为 1 到 180，默认 14 |

### 请求的处理情况 {#how-requests-are-handled}

报告包含一个总计、每个客户一行，以及每位请求负责人一行。逾期请求最多的行排在最前面。`null` 表示没有此项目客户的群聊，以及未指派给任何人的请求。你无权查看的人员合并为一行，显示为 **某人**。

| 字段 | 含义 |
|---|---|
| `open`、`overdue` | 当前等待中的请求，无论多久以前提出。在要求工作项的项目中，已回复但没有工作项的请求也会逾期 |
| `oldest_open_hours` | 最早的待处理请求已等待多长时间，以[工作时间](#working-hours)计 |
| `answered`、`linked`、`dismissed` | 在此时间段内开始的请求的当前状态 |
| `median_answer_hours` | 在此时间段内开始的请求得到首次答复的时间中位数，以工作时间计。对于重新开放的请求，从重新开放时算起 |

时间段中的日期按项目工作时间所用的时区计算。

### 群聊沉寂的客户 {#clients-whose-chats-are-silent}

对于项目中每个未归档的客户，报告会统计其工作项的变化（新建工作项、状态更改和评论），以及客户和内部人员在其群聊中写的内容。所统计的工作项是与其群聊链接的工作项；如果项目专为该客户而设，则为该项目的全部工作项。所统计的群聊涵盖该客户的所有项目。

| 字段 | 含义 |
|---|---|
| `new_issues`、`status_changes`、`comments` | 客户工作项的变化 |
| `client_messages`、`staff_messages` | 人员写的内容。内部人员指项目成员。机器人的消息和已删除的消息不计入 |
| `last_message_at` | 群聊中最近一条消息的时间，包括机器人的消息，即使早于 `days` 的范围。仅存在于[导入的文件](chat-sources.md#import-older-history)中的消息不计入 |

- `silent`：工作项有变化，但在你可以打开的群聊中没有人发言。工作仍在推进，所以你们可能是通过电话或 Specivo 未记录的其他渠道沟通的。
- `no_recorded_chat`：客户的项目中没有任何群聊关联此客户。这样的客户也可能是 `silent`。
- 如果客户有群聊，但你一个都无法打开，则该客户不会出现在报告中。
