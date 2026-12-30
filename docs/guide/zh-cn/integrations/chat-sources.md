---
description: 设置群聊来源，将群聊连接到项目，对应其中的人员，并通过 REST API 发送消息、编辑和较早的历史记录。
---

# 群聊来源 {#chat-sources}

群聊来源是一种机器人服务，它将群聊消息发送到 Specivo，使之成为项目中的对话。Specivo 不与聊天平台通信，也从不持有机器人在该平台上的令牌。这些由机器人服务负责，它再通过本页介绍的 REST API 发送收到的内容。

Telegram 有现成的机器人：见[连接 Telegram 群聊](telegram.md)。

连接有外部人员参与的群聊之前，请阅读[记录群聊：通知与同意](../install/recording-chats.md)。由运行实例的人负责确保记录行为合法。

如果智能体本身就在群聊中，也可以改用 MCP 发送消息，使用 `specivo_ingest_messages`（工具集 `conversations`，每次调用最多 100 个事件）。其规则和结果与 [REST 调用](#what-the-bot-service-sends)相同。连接群聊和记录通知仍需通过 REST 完成。

## 设置来源 {#set-up-a-source}

管理员为每个机器人服务完成一次即可。先在每个接收群聊的项目中启用 **对话** 模块。然后打开 **管理 → 对话 → 来源**，选择 **新建来源**。

![群聊来源列表，包括每个机器人的账户、状态和群聊数量](../../assets/img/admin-chat-sources.webp)

在表单中：

1. 选择类型并填写名称。
2. 让 Specivo 为机器人创建服务账户，并选择它要发送到的项目。该账户会在这些项目中获得 **Conversation bot** 角色，可以发送消息但不能读取任何内容，还会获得一个仅限用于这些项目的 API 密钥。你也可以使用已有的服务账户；它会保留自己的角色和密钥。该账户不能是管理员；如果它的权限不止发送消息，来源页面会发出警告。
3. 设置群聊是否需要[记录通知](#the-recording-notice)、在群聊中删除的消息如何处理，以及谁可以打开新群聊。
4. 复制 API 密钥。**它只显示一次。** 来源页面会说明机器人服务还需要哪些信息：你的 Specivo 地址和来源 ID。

你可以在来源页面上更改这些设置、暂停和恢复来源，以及再创建一个密钥，例如用于另一个项目。新密钥不会使旧密钥失效：请在 **管理 → 用户** 下的服务账户页面吊销旧密钥。

### 使用 API {#with-the-api}

同样的操作可以分步完成：

1. 在 **管理 → 用户** 中为机器人创建 **服务账户**（见[使用专用服务账户](../ai-agents/api-keys.md#use-a-dedicated-service-account)）。
2. 在每个接收群聊的项目中启用 **对话** 模块，并将该账户添加到项目，为其授予只有 **向对话发送消息** 权限的角色。机器人不需要读取权限，使用此角色也无法读取任何对话。
3. 为该账户创建仅限用于这些项目的 API 密钥。
4. 创建来源：

```bash
curl -X POST https://specivo.example.com/api/v1/conversation-sources/ \
  -H "Authorization: Bearer $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"kind": "telegram", "name": "Team bot", "service_account_id": 12}'
```

| 字段 | 含义 |
|---|---|
| `kind` | `telegram`、`slack`、`whatsapp`、`teams` 或 `generic` |
| `name` | 最多 100 个字符 |
| `service_account_id` | 唯一可以为此来源发送消息的账户。必须是不具备管理员身份的活跃服务账户 |
| `settings.default_access` | 连接代码未指明时，谁可以打开群聊：`members`（默认）或 `project` |
| `settings.require_notice` | 群聊是否只有在机器人发布[记录通知](#the-recording-notice)之后才接收消息。默认 `true` |
| `settings.on_source_delete` | 如何处理在群聊中删除的消息：`purge`（默认）或 `hide`，见[编辑与删除](#edits-and-deletions) |

`GET /api/v1/conversation-sources/` 列出来源。`PATCH /api/v1/conversation-sources/{id}/` 配合当前的 `lock_version` 可更改来源。`"status": "paused"` 会使其停止：机器人尝试存储的任何内容都会得到 `409 source_paused`，直到你将其重新设为 `active`。只有删除仍然生效，见[群聊或其来源暂停期间](#while-a-chat-or-its-source-is-paused)。

如果服务账户代表某人工作，该人员也需要在项目中拥有 **向对话发送消息** 权限。否则调用会被拒绝并返回 `403 on_behalf_of_not_permitted`。

## 连接群聊 {#connect-a-chat}

群聊通过代码连接，因此没有人能擅自将机器人加入某个群组并把其中的消息发送到你的项目。

1. 拥有 **管理对话** 权限的人员在[项目的群聊页面](chats.md#connect-a-chat)上为项目生成代码，或使用：

    ```bash
    curl -X POST https://specivo.example.com/api/v1/projects/ACME/conversations/connect-codes/ \
      -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" -d '{"access": "members"}'
    ```

    响应包含 `code` 和 `expires_at`。代码只显示一次，只能用于一个群聊，30 分钟后过期。`access` 可以省略：此时使用来源的默认值。提供 `client_id` 时，群聊从一开始就属于该[客户](#clients)。

2. 该人员在群聊中将代码发送给机器人。
3. 机器人上报该群聊和代码，Specivo 随即创建对话。生成代码的人员是对话的创建者和首位所有者。

如果在已连接的群聊中向机器人发送代码，代码会被用掉，但不会连接任何内容。如果生成代码的人员失去项目中的 **管理对话** 权限，或其账户被锁定，代码也会失效。

## 记录通知 {#the-recording-notice}

在机器人告知群聊中的人员该群聊会被记录之前，群聊不接收任何消息。连接群聊后，机器人会：

1. 请求文本：`GET /api/v1/conversation-sources/{id}/notice/?lang=th`。响应包含 `language`、`version` 和 `text`。如果没有所请求语言的文本，返回的语言可能不同。
2. 以纯文本形式在群聊中发布该文本，并将消息置顶。
3. 用 `notice` 事件上报，地址与消息相同：

```json
{"type": "notice", "external_id": "1041", "occurred_at": "2026-12-03T10:40:00+07:00",
 "language": "en", "version": 2, "pinned": true}
```

`external_id` 是包含通知的消息的 ID，`occurred_at` 是平台为该消息给出的时间。不要使用机器人自己的时钟：在该时间之前撰写的消息会丢失。`language` 和 `version` 取自响应。如果机器人无法置顶，则发送 `"pinned": false`；此时仍会接收消息。群聊的首个通知必须是当前版本。如果有更新的版本，该事件为 `invalid`：请重新获取文本、发布并上报新通知。消息之后被置顶或取消置顶时，请用新的 `pinned` 再次发送该事件。如果通知在群聊中被删除，请重新发布并上报新消息。

在上报之前，批次会得到 `422 notice_required`，其中的内容都不会存储。如果批次包含 `delete` 事件，则按[暂停期间](#while-a-chat-or-its-source-is-paused)的方式处理：应用删除操作，其他事件为 `paused`，原因为 `notice_required`。上报可以与消息放在同一批次中，顺序不限。

在首个通知之前撰写的内容会以 `before_notice` 为原因标记为 `dropped`，在 `backfill` 模式下以及来自[导出文件](#import-older-history)时也是如此。

`GET /api/v1/conversation-sources/{id}/chats/` 显示每个群聊的 `notice`。当其 `state` 为 `out_of_date` 时，说明有新文本：请获取文本，发布并置顶，然后上报。请不时检查。在此期间仍会接收消息。

## 客户 {#clients}

客户是你的项目所服务的组织。一个客户可以有多个项目，一个项目也可以有多个客户。一个群聊属于一个项目，也可以归属于该项目的某个客户。

在项目中拥有 **管理客户** 权限的人员可以在 **客户** 页面为其添加客户，侧边栏会向他们显示该页面。你可以在那里创建客户、更改其名称和备注、将其链接到项目，以及将其归档。客户页面会列出其项目以及与其相关的群聊。**你只能看到自己可以打开的项目和群聊**，数量也只统计这些内容，因此两个人看到的列表可能不同。

![客户页面，包括其备注、项目和群聊](../../assets/img/client-page.webp)

使用 API：

```bash
curl -X POST https://specivo.example.com/api/v1/clients/ \
  -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" \
  -d '{"name": "Harbour Lines", "projects": [{"key": "ACME", "dedicated": false}]}'
```

| 调用 | 用途 |
|---|---|
| `GET /api/v1/clients/` | 你所有项目的客户。`q` 按名称搜索，`archived=true` 包括已归档的客户 |
| `GET /api/v1/projects/ACME/clients/` | 某个项目的客户 |
| `PATCH /api/v1/clients/{key}/`，附 `lock_version` | 更改 `name`、`notes` 或 `home_project`，或用 `"archived": true` 归档客户 |
| `PUT /api/v1/clients/{key}/projects/`，附 `lock_version` | 替换客户的项目。列表中必须包含主项目。你看不到的项目会保持链接 |
| `PATCH /api/v1/projects/ACME/conversations/chat/7/`，附 `client_id` 和 `lock_version` | 说明群聊的对方是哪个客户；`null` 会移除客户。需要 **管理对话** 权限 |
| `PATCH /api/v1/projects/ACME/external-participants/{id}/`，附 `client_id` | 说明没有账户的人员属于哪个客户。需要 **创建和编辑会议** 权限 |

- 如果项目仅为该客户而设，请设置 `dedicated`。此时该项目的所有工作项（Issue）都算作该客户的工作项。在其他项目中，如果工作项链接了该客户某个群聊中的消息，则算作该客户的工作项。一个项目只能专属于一个客户。
- 群聊或人员只能归属于其所在项目的客户。要选择客户，你还需要在该项目中拥有 **查看工作项** 权限，且项目已启用工作项跟踪。
- 名称在整个 Specivo 中必须唯一，不区分大小写。地址中的标识由最初的名称生成，之后永不更改。
- 已归档的客户会保留其群聊，但不能再选择该客户。客户无法删除。
- 取消客户与项目的链接后，该项目的群聊不再显示该客户。重新链接后会再次显示。

### 谁能看到客户 {#who-sees-clients}

所有可以查看项目工作项的人员都能看到其客户的名称。在公开项目中，这可能是每个已登录的用户。未登录的访客永远看不到客户。该列表不会透露是否存在与某个客户的群聊。

可以打开群聊的人员都能看到其客户的名称。只有管理员能看到客户的所有项目。

### 谁可以更改客户 {#who-changes-a-client}

客户是一条共享记录，其中一个项目是它的 **主项目**。只有在主项目中拥有 **管理客户** 权限的人员以及管理员才能重命名或归档客户、阅读其备注，以及更改其项目或主项目。其他项目只是使用该客户：可以将其用于自己的群聊和人员，但不能更改客户或解除链接。

- 主项目是添加客户时指定的第一个项目，或 `home_project` 中的项目。
- 要链接另一个项目，或为其更改 `dedicated`，你在该项目中也需要 **管理客户** 权限。取消链接时，只需要主项目中的权限。
- 要更换主项目，请将 `home_project` 设为该客户的另一个项目。你在两个项目中都需要 **管理客户** 权限。主项目本身无法取消链接。
- 如果你看不到主项目，则不会向你显示其名称：`home_project` 为 `null`，`has_home` 为 `true`。
- 主项目关闭工作项跟踪期间，只有管理员可以更改该客户。
- **主项目被删除后**，客户仍保留在其他项目中，但只有管理员可以更改它。存在这类客户时，**客户** 页面会提示管理员并将其列出。在 API 中，此时 `has_home` 为 `false`，`GET /api/v1/clients/?without_home=true` 会列出这些客户，包括已归档的客户。管理员需要设置新的 `home_project`；如果客户已没有任何项目，则先为其链接一个项目。

## 群聊中谁是谁 {#who-is-who-in-a-chat}

Specivo 通过账户在平台上的 ID（`external_user_id`）识别发送者。姓名和登录名会显示出来，但绝不用于判定身份：任何人都可以使用同事的名字。每位发送者归为以下之一：

| 角色 | 人员 |
|---|---|
| `staff` | 已映射到身为项目成员的用户 |
| `client` | 其他所有人，包括尚未映射的发送者 |
| `bot` | 平台标识为机器人的账户 |

### 关联你自己的聊天账户 {#link-your-own-chat-account}

通过关联，你可以证明某个聊天账户属于你：

1. 登录 Specivo 后生成代码：在个人资料的 **已关联的聊天账户** 下点击 **关联账户**。也可以使用 API。API 密钥无法执行此操作，因此请使用 `POST /api/v1/auth/login/` 返回的登录令牌，或使用浏览器会话：

    ```bash
    curl -X POST https://specivo.example.com/api/v1/users/me/chat-accounts/ \
      -H "Authorization: Bearer $LOGIN_TOKEN"
    ```

    代码只显示一次，只能用于一个账户，30 分钟后过期。新代码会取代之前的代码。

2. 从你的聊天账户以私聊方式将代码发送给机器人。你在群组中写的内容其他人也能看到，而最先发送代码的账户会获得关联。机器人可能会显示代码属于谁，并请你确认。

!!! warning
    绝不要向机器人发送别人给你的代码。这会把你的聊天账户关联到 *对方* 的 Specivo 用户，对方随后就能阅读你参与发言的群聊。

从此以后，你在该来源的每个群聊中都会以本名显示，并成为你发过言的群聊的成员，包括之后连接的群聊。你只是普通成员，绝不会成为所有者，而且仍需要项目中的 **查看对话** 权限才能打开群聊。账户首次关联时，也会涵盖它之前写的内容，但已在群聊中映射到其他人的情况除外。如果有人将你从某个群聊中移除，关联不会让你重新加入。

`GET /api/v1/users/me/chat-accounts/` 列出你的账户，`DELETE /api/v1/users/me/chat-accounts/{id}/` 移除关联。移除关联也会移除因该关联而获得的成员资格，但不会移除由他人授予的成员资格。

你写过的消息仍保留在你的名下。此后使用该账户发言的人会被视为尚未映射的新发送者，因为账户可能易主。因此，转让账户时请移除关联。之后的关联，无论是你的还是他人的，都从下一条消息起生效：它不涵盖此前写的内容，即使机器人延迟发送也是如此。判断依据是消息的发送时间，因此请确保机器人和服务器的时钟准确。

代码在机器人当时可以发送到的项目中立即生效，在其他项目中则从你的下一条消息起生效。

管理员可以在来源的每个群聊中为他人执行同样的操作。设置关联需要浏览器会话，读取和移除关联也可以使用 API 密钥：

| 调用 | 用途 |
|---|---|
| `GET /api/v1/conversation-sources/{id}/links/` | 来源中已关联的账户 |
| `PUT /api/v1/conversation-sources/{id}/links/{external_user_id}/`，附 `{"user_id": 12}` | 将账户关联到用户，取代之前的关联 |
| `DELETE /api/v1/conversation-sources/{id}/links/{external_user_id}/` | 移除关联 |

### 手动映射人员 {#map-people-by-hand}

拥有 **管理对话** 权限的群聊成员可以说明某位发送者是谁。`GET /api/v1/projects/ACME/conversations/chat/7/people/` 列出群聊中的人员及其角色。对于尚未映射的发送者，它会建议同名的人员。这只是供你核对的提示，并不是证明。

```bash
curl -X PATCH https://specivo.example.com/api/v1/projects/ACME/conversations/chat/7/people/31/ \
  -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" \
  -d '{"external_name": "Dana Wong"}'
```

发送 `user_id`、`user_login`、`external_participant_id` 或 `external_name` 中的一个。空请求体表示该发送者不是 Specivo 认识的任何人，并且在账户的关联发生变化之前，不会自动为其建立映射。

- 如果用户是项目成员，映射到该用户会使发送者成为内部人员。这不会让任何人获得群聊的访问权限。内部人员和客户所写的内容决定[请求](client-requests.md)的状态。新映射从下一条消息起生效，不会更改已有的请求。
- 映射到外部参与者会被记住：同一账户下次在该项目的其他群聊中发言时，会自动完成映射，但不适用于其他项目。在对整个项目开放的群聊中，只有当另一个同样开放的群聊已指明此人时才会这样做，因此不会把仅在封闭群聊中出现的人员展示给所有人。
- 仅在限成员群聊中指明的外部参与者，对所有无法打开该群聊的人员隐藏。

### 不希望被记录的人员 {#people-who-do-not-want-to-be-recorded}

当有人告诉机器人不要记录自己时，例如通过 `/norecord`，机器人会转告 Specivo：

```bash
curl -X POST https://specivo.example.com/api/v1/conversation-sources/3/identities/501/preferences/ \
  -H "Authorization: Bearer $BOT_KEY" -H "Content-Type: application/json" \
  -d '{"do_not_record": true}'
```

从此以后，该账户在来源的任何群聊中发送的内容都不会存储：其消息、编辑和表情回应会得到 `dropped`，原因为 `do_not_record`。之前存储的内容会保留，删除仍然生效。`{"do_not_record": false}` 会从那时起重新记录此人。响应说明当前的状态：对于已被[擦除](../install/configuration.md#erasure-requests)并屏蔽的人员，无论机器人发送什么，该值都保持 `true`。

请只为提出要求的账户发送此调用。使用浏览器登录的管理员可以对同一地址使用 `PUT` 进行相同的设置，而且只有这样，`false` 才能解除对已擦除人员的屏蔽。

## 机器人服务发送的内容 {#what-the-bot-service-sends}

每个调用都使用来源的服务账户的 API 密钥。对任何其他账户（包括管理员）来说，来源在这些地址上不存在（404）。`{chat}` 是群聊在平台上的 ID，最多 200 个字符，需经过 URL 编码。它不能包含斜杠。

| 调用 | 用途 |
|---|---|
| `PUT /api/v1/conversation-sources/{id}/chats/{chat}/` | 平台提供的群聊信息：`title`、`type`、`can_read_all`、`member_count`，首次还包括 `connect_code`。如果此调用连接了群聊，返回 201，否则返回 200。没有代码时，未知群聊返回 `404 chat_not_connected` |
| `POST /api/v1/conversation-sources/{id}/chats/{chat}/events/` | 一批事件：消息以及与其相关的变化 |
| `GET /api/v1/conversation-sources/{id}/chats/{chat}/cursor/` | 机器人的读取位置 |
| `PUT /api/v1/conversation-sources/{id}/chats/{chat}/cursor/` | 移动读取位置 |
| `GET /api/v1/conversation-sources/{id}/chats/` | 已连接的群聊，以及各自的通知状态 |
| `GET /api/v1/conversation-sources/{id}/notice/` | 要发布的[记录通知](#the-recording-notice)，语言由 `lang` 指定 |
| `POST /api/v1/conversation-sources/{id}/links/` | 有人发送了[关联代码](#link-your-own-chat-account)：`external_user_id` 和 `link_code`，可选 `display_name` 和 `username`。响应包含 `user_display_name`，即该账户现在所属的 Specivo 用户的名称 |
| `POST /api/v1/conversation-sources/{id}/links/check/` | 请求体相同，在关联之前使用。响应只包含 `user_display_name`，即代码所属用户的名称。代码不会被用掉 |
| `POST /api/v1/conversation-sources/{id}/identities/{external_user_id}/preferences/` | 某人[是否希望被记录](#people-who-do-not-want-to-be-recorded) |

机器人应在关联之前询问。它先检查代码，在发送代码的私聊中显示名称，只有在发送者同意后才关联账户。这样，拿到他人代码的人就能察觉。请提示对方：只有代码是自己生成的，才可确认。请以纯文本发送名称，不使用平台的格式，也不要发送到其他地方：显示名称是人们自己选择的。

检查和关联合计每个来源每分钟最多调用 30 次，代码错误的调用也计算在内。

在有人于 Specivo 中重命名对话之前，对话标题会跟随平台上的标题。

### 消息 {#messages}

```json
{
  "mode": "live",
  "events": [
    {
      "type": "message",
      "external_id": "1042",
      "version": 0,
      "occurred_at": "2026-12-03T10:41:00+07:00",
      "sender": {"external_user_id": "501", "display_name": "Dana Wong", "username": "dana", "is_bot": false},
      "text": "The gate opens at nine.",
      "text_origin": "typed",
      "reply_to_external_id": "1040"
    }
  ]
}
```

| 字段 | 含义 |
|---|---|
| `mode` | `live`（默认），或用于较早历史记录的 `backfill` |
| `type` | `message`。其他类型见[下文](#other-events) |
| `external_id` | 消息的 ID，在群聊中唯一。最多 200 个字符的字符串 |
| `version` | 初始内容为 `0`。编辑是同一事件的完整内容加上更大的编号，例如编辑时间 |
| `occurred_at` | 消息的发送时间，带时区偏移；最早为十年前，最晚为一小时后。首次收到的时间会保留，编辑后也不变 |
| `sender` | 发送者。`external_user_id` 为必填。如果没有名称，读者会看到“未知发送者”。只有系统消息才可省略 `sender` |
| `text` | 必填；只有带附件的消息才可为空。换行会保留，多个空行合并为一个，不可见字符会移除。超过 10,000 个字符的文本会被截断，结果中会注明 `truncated` |
| `text_origin` | `typed`（默认）、`transcription`、`caption` 或 `system` |
| `reply_to_external_id` | 此消息所回复的消息。它可以稍后到达 |
| `thread` | 消息所属的话题：`external_id`。`title` 会被忽略且不存储，因为平台常用消息中的文字生成标题，消息删除后这些文字就会残留 |
| `attachments` | 最多 20 个附件文件的描述。Specivo 不接收文件本身 |

附件有一个 `kind`（`voice`、`audio`、`video`、`photo`、`document`、`sticker` 或 `other`），以及以下可选项：`filename`、`content_type`、以字节为单位的 `size`、`duration_ms`、`external_file_id` 和 `text`（从文件中提取的内容，例如语音转写文本）。一条消息的所有附件合计最多保留 30,000 个字符的此类文本。在对话中搜索时，也会查找此文本和文件名。对于语音消息，请将转写文本作为消息的 `text` 发送，并附上 `"text_origin": "transcription"`；没有转写文本时，发送空的 `text` 和附件。

**不要用消息中的文字来生成名称。** 消息删除后，群聊标题、发送者名称和附件文件名都会保留，因此 Specivo 无法移除机器人复制到其中的文字。

### 其他事件 {#other-events}

```json
{"type": "delete", "external_id": "1042"}
{"type": "reaction", "external_id": "1042", "occurred_at": "2026-12-03T10:45:00+07:00",
 "sender": {"external_user_id": "502"}, "emoji": "👍", "action": "add"}
{"type": "member", "occurred_at": "2026-12-03T09:00:00+07:00",
 "sender": {"external_user_id": "502", "display_name": "Kai Moon"}, "action": "joined"}
```

| `type` | 含义 |
|---|---|
| `delete` | 消息在群聊中被删除。它可以先于对应的消息到达，此时该消息不会被存储 |
| `reaction` | 有人为消息添加（`add`）或撤回（`remove`）了表情回应。关于同一表情回应的两个事件，以较晚的为准；时间相同时以 `remove` 为准 |
| `member` | 有人加入（`joined`）或离开（`left`）。连同此人的姓名保存在对话中；不会添加消息 |

在同一批次中，表情回应可以先于对应的消息，但不能出现在更早的批次中。

### 批次与结果 {#batches-and-results}

一个批次最多包含 500 个事件，大小不超过 1 MiB。消息可以按任意顺序到达；人们阅读时按发送顺序显示。

响应为 200，按相同顺序为每个事件返回一个结果：

```json
{"ref": "chat:ACME/7", "results": [
  {"index": 0, "external_id": "1042", "result": "stored", "number": 18, "reason": null, "truncated": false, "errors": []}
]}
```

| `result` | 含义 |
|---|---|
| `stored` | 新消息，或先于对应消息到达的删除 |
| `updated` | 更高的版本替换了消息，或已应用删除、表情回应、成员或通知事件 |
| `duplicate` | 已经存储过。没有任何变化 |
| `stale` | 已存储更新的内容。没有任何变化 |
| `dropped` | 未存储。`reason` 为以下之一：`too_old_for_retention`（早于[群聊的保留期限](../install/configuration.md#conversation-retention)）、`redacted`（有人隐藏了此消息中的文本，因此不接受编辑）、`deleted`、`expired`、`before_notice`（在群聊[被告知会被记录](#the-recording-notice)之前撰写）、`do_not_record`（发送者[不希望被记录](#people-who-do-not-want-to-be-recorded)）、`erased_person`（发送者已被[擦除](../install/configuration.md#erasure-requests)且不再被记录），或 `unknown_message`（对 Specivo 中不存在的消息的表情回应） |
| `paused` | 未存储，因为群聊或其来源已暂停、群聊已归档，或尚无记录通知；`reason` 会说明是哪一种。请保留该事件，不要将游标移过它，稍后重新发送。对于已归档的群聊，[无需等待](#while-a-chat-or-its-source-is-paused) |
| `invalid` | 事件有误；`errors` 指出相关字段。其他事件会存储。未知字段视为错误 |

**超时或收到 5xx 响应后，请重新发送同一批次。** 已存储的内容会返回 `duplicate`。

### 群聊或其来源暂停期间 {#while-a-chat-or-its-source-is-paused}

删除操作仍会应用，因为它们只会移除文本。所以请继续发送：

- 至少包含一个 `delete` 事件的批次返回 200。删除操作会应用，其他事件均为 `paused`。请保留这些事件，不要将游标移过它们，待暂停结束后重新发送。
- 不含 `delete` 事件的批次返回 `409 conversation_paused` 或 `409 source_paused`。

**已归档的群聊** 处理方式相同，代码为 `conversation_archived`：在平台上删除的消息也会在 Specivo 中删除。但已归档的群聊不会自行重新开放，因此机器人无需保留其他事件。它可以继续移动游标，只发送删除操作。如果有人重新启用该群聊，机器人未保留的消息就会缺失，除非它能从平台重新读取这些消息。

账户仍需拥有相应权限。

!!! warning
    暂停无法阻止被盗的密钥：持有密钥的人仍可删除消息。请吊销该密钥，或停用服务账户。仅锁定账户是不够的：锁定会阻止密码登录，但不会阻止 API 密钥。

### 整个调用的错误 {#errors-for-a-whole-call}

| 状态码 | 代码 | 处理方法 |
|---|---|---|
| 400 | `invalid_json`、`invalid_batch` | 请求体不是批次。不要重复发送 |
| 403 | `permission_denied`、`on_behalf_of_not_permitted` | 该账户或其所代表的人员缺少权限 |
| 404 | `chat_not_connected` | 请求连接代码 |
| 404 | `not_found` | 来源或账户错误，或模块未启用 |
| 408 | `request_timeout` | 请求体超过一分钟才到达。请重新发送 |
| 409 | `notice_incomplete` | 在管理员[填写由谁记录](../install/recording-chats.md#fill-in-who-you-are)之前，无法提供记录通知 |
| 409 | `account_already_linked` | 该账户已关联到另一位用户。需由该用户或管理员先移除关联 |
| 409 | `conversation_paused`、`source_paused` | 批次中没有删除操作。请保留事件，稍后重试 |
| 409 | `conversation_archived` | 批次中没有删除操作。在有人重新启用之前，该群聊[只接收删除操作](#while-a-chat-or-its-source-is-paused) |
| 413 | `batch_too_large` | 发送更小的批次 |
| 422 | `too_many_events`、`connect_code_invalid`、`link_code_invalid` | 拆分批次；请求新代码 |
| 422 | `notice_required` | 发布[记录通知](#the-recording-notice)并上报，然后重新发送该批次 |
| 429 | `rate_limit_exceeded`、`conversation_busy` | 按 `Retry-After` 中的秒数等待。`conversation_busy`：同一群聊的另一个调用仍在运行，因此每个群聊一次只发送一个批次 |

每个来源每分钟最多 600 次调用，见[配置](../install/configuration.md#repository-integrations-and-webhooks)中的 `CONVERSATION_INGEST_RATE_LIMIT_PER_MINUTE`。

### 游标 {#cursor}

机器人可以将其读取位置保存在 Specivo 中。游标包含两个可选的字符串 `stream` 和 `backfill`，每个最多 500 个字符。要移动游标，请将你上次读取的值作为 `expected` 发送：

```json
{"expected": {"stream": "1041"}, "cursor": {"stream": "1042"}}
```

如果游标已不是 `expected` 的值，则返回 `409 cursor_conflict` 且不作任何更改，因此同一机器人的两个副本无法相互覆盖位置。请在批次存储之后再移动游标。

## 导入较早的历史记录 {#import-older-history}

机器人只能看到它在群聊中期间写的内容。如果它曾经离线，例如因为服务器停机，你可以用聊天应用自己导出的文件补上缺少的内容。这适用于已连接机器人的 **Telegram 超级群组和频道**，需要 **管理对话** 权限。目前还没有对应的页面，请使用 API。

**在群聊的首个[记录通知](#the-recording-notice)之前** 写的内容永远不会存储，从文件导入也一样。只有关闭了 `require_notice` 的来源才接收此类消息。

**1. 导出群聊。** 在 Telegram Desktop 中打开群聊，然后在其菜单中选择 **Export chat history**。选择格式 **Machine-readable JSON**。不需要媒体文件。导出的文件为 `result.json`，最大 50 MB，最多 500,000 条消息。历史记录较长时，请选择日期范围并分多次导出。

**普通群组**（basic group）或私聊的文件会被拒绝（`unsupported_chat_type`）：在这类群组中，每位成员的应用对消息的编号都不同，因此 Specivo 无法判断机器人已发送过哪些消息。请先将群组升级为超级群组。升级之前写的内容无法导入。

**2. 查看导入的效果。** 此操作不会存储任何内容：

```bash
curl -X POST https://specivo.example.com/api/v1/projects/ACME/conversations/chat/7/history/preview/ \
  -H "Authorization: Bearer $MY_KEY" -H "Content-Type: application/json" --data-binary @result.json
```

| 字段 | 含义 |
|---|---|
| `ok`、`error` | 文件能否导入到此群聊。如果不能，`error` 包含 `code`、在文件中的位置（`path`）和 `message` |
| `messages`、`first_at`、`last_at` | 文件包含多少条消息，以及起止时间 |
| `already_stored` | 群聊中已有的消息，或曾经有但已被人删除的消息。导入时将其计为 `duplicate` 或 `deleted`，或计为 `too_old_for_retention` |
| `stored_from`、`too_early` | 在此时间之前撰写的消息不会存储（原因是记录通知，或[群聊只保留一定时间](../install/configuration.md#conversation-retention)），以及此类消息的数量 |
| `skipped` | 被排除的条目：`service`（有人加入、消息被置顶）、`unsupported`、`no_text`（例如投票）、`rich_text`（以区块排版的消息，例如表格；文件中没有其纯文本）、`no_sender`、`before_supergroup`（在群组成为超级群组之前撰写） |
| `people_count`、`people` | 有多少人发过言，以及每人的数量 |
| `sample` | 文件中的前 20 条消息，包括不会存储的消息 |

**3. 导入。** 将同一文件发送到 `.../chat/7/history/`。小文件会立即存储，返回 200。超过 1 MB 或 500 条消息的文件返回 `202`，由 worker 在后台存储。`GET .../chat/7/` 中的 `history_import` 会向管理者显示 `state`，以及 `entries` 中已完成的数量（`position`）。`counts` 说明各条消息的处理结果：

| 计数 | 含义 |
|---|---|
| `stored` | 群聊中的新消息 |
| `duplicate` | 群聊中已有该消息。即使文件中的文本更新，也不会更改 |
| `before_notice`、`too_old_for_retention` | 撰写时间过早，见上文 |
| `not_recorded` | 发送者[不希望被记录](#people-who-do-not-want-to-be-recorded)，或已被[擦除](../install/configuration.md#erasure-requests)并屏蔽。对于重新开始记录的人员，在此之前写的所有内容也不会导入 |
| `deleted` | 已在 Specivo 或群聊中删除，不会恢复 |
| `invalid` | 时间在未来或超过十年前，或文本为空 |
| `skipped` | 不是消息的条目 |

需要了解的事项：

- 你可以重复发送同一文件，或发送内容重叠的文件。无论由机器人还是文件带入，每条消息只存储一次。较新的导出不会更改已存储的消息，即使这些消息后来被编辑过。
- 导入的消息不会产生[请求](client-requests.md)，也不会答复请求，之后同样不会，并且不会通知任何人。机器人也发送这些消息后，它们才会计入。如果其中还有需要答复的消息，请手动将其标记为请求。
- 格式会被去除。链接保留其文字，不保留其地址。对于文件，只保留名称、类型和大小。
- 发送者与机器人上报的账户相同。文件绝不会重命名 Specivo 已知的账户。文件不会说明谁是机器人，因此机器人的消息看起来与人员的消息一样。仅凭文件也不会将账户与[关联了它](#link-your-own-chat-account)的用户联系起来，无论关联发生在导入之前还是之后：只有在机器人于此群聊中上报该账户时才会建立联系。在此之前，人员列表中该账户带有 `imported`。
- Specivo 按原样接收文件，而导入者可能改动过它。因此，仅由文件带入的每条消息都会注明这一点：在 `GET .../chat/7/passages/` 中 `imported` 为 `true`，`imported_by` 是导入它的人员或智能体。AI 智能体会在发送者旁看到 `from a file imported by …`。搜索结果、工作项和维基页面上的引文、链接图以及上下文包也会注明，复制到新工作项中的引文会以一条说明开头。该说明是工作项文本的一部分，会一直保留。机器人也发送该消息后，消息上的标记会消失。
- 此类消息不计入[客户动态报告](client-requests.md#clients-whose-chats-are-silent)，在链接图中不算作某人在群聊中发过言，也不影响群聊最近一条消息的时间。它们不会触发 [AI 建议](client-requests.md#suggestions-of-an-ai)，不会为此发送给 AI 提供商，也没有建议会涉及它们。如果某个请求仅以此类消息为依据（因为你手动标记了其中一条），它不会出现在任何日历或订阅中；请求列表中该请求带有 `imported`。提醒和请求报告仍会统计你手动标记的请求。机器人发送这些消息本身也不会触发建议：下一条新消息才会触发。
- **机器人发送的内容优先于** 文件。当机器人发送某条此前仅由文件带入的消息时，其文本和发送者会替换来自文件的内容，无论版本如何。如果机器人未指明发送者，该消息就没有发送者。如果发送者或时间不同，来自文件的消息会被删除（或按 `on_source_delete` 的设置隐藏），机器人的消息会作为新消息存储。历史记录会说明来自文件的消息已被替换（`replaced_import`），但不会说明文件中原来的内容：因为群聊中没有人写过它。
- 有人在 Specivo 中删除或隐藏的内容，在机器人也发送该消息时仍保持原样，[审计日志](../install/audit-log.md)会加以记录。这仅适用于同一条消息：如果时间或发送者不同，机器人的消息会被存储，审计日志中会有两者的编号。
- 当机器人上报某条仅存在于文件中的消息已被删除时，该消息也会随之移除。如果设置为隐藏而不是删除，它会保留标记：机器人只确认了曾有一条消息，并未确认其内容。
- 文件不会将任何人添加为群聊成员，包括[关联了账户](#link-your-own-chat-account)的人员。他们在群聊中写下一条消息时才会成为成员。
- [法律保留](../install/configuration.md#legal-hold)会保留群聊中已有的内容。它不允许文件带入超过群聊保留期限的消息。
- 每个群聊一次只能运行一个导入（`409 history_import_running`）。要停止导入，请暂停群聊：导入会以错误 `conversation_paused` 结束。已存储的内容会保留。
- 导入以启动它的人员或密钥的身份执行。如果其失去权限或更改密码，或者超过 24 小时，导入就会结束。
- 如果你在 Specivo 前面部署了自己的代理，它必须在此路由上接受 50 MB 的请求。请在该处关闭请求缓冲（nginx：`proxy_request_buffering off;`），否则代理会将文件短暂写入自己的磁盘。自带的 nginx 不会这样做。

**文件存放在哪里。** 预览以及小文件的导入只在内存中读取文件。较大的文件会保存在数据库中，直到其导入结束（无论是完成、失败还是被停止），然后删除。在此期间生成的[备份](../install/backup-restore.md)会包含该文件。在此期间有人删除的消息，在导入结束之前仍存在于文件中，但不会再次存储。管理员确认擦除某人后，同一来源的群聊中未完成的导入会结束，其文件会被删除（`state` 为 `cancelled`）。当群聊本身正处于某个擦除的处理过程中时，不会启动任何导入（`409 erasure_running`）。你自己的 `result.json` 副本包含他人的消息：用完后请删除。

## 编辑与删除 {#edits-and-deletions}

**已编辑的消息** 显示新文本。对话的历史记录会保留旧文本以及来源的版本。如果有人隐藏了消息中的文本，哪怕只是一部分，之后的编辑也不再应用，因为它们可能会带回被隐藏的文字。

**在群聊中删除的消息** 按来源的 `on_source_delete` 设置处理：

- `purge`：文本被永久删除，消息显示为 `[deleted]`。历史记录中的早期文本、附件和表情回应也会删除，消息中曾被隐藏的文本同样如此。消息会保留其编号、时间和发送者，对它的回复也会保留。
- `hide`：消息显示为 `[redacted]`。已登录的项目管理员或 Specivo 管理员仍可在历史记录中阅读被隐藏的文本。

群聊处于[法律保留](../install/configuration.md#legal-hold)状态时，无论设置如何，消息都只会被隐藏。

**拥有“管理对话”权限的人员** 可以在 Specivo 中删除消息，无论来源的设置如何，都是永久删除。如果有人隐藏了消息中的文本，则只有项目管理员或 Specivo 管理员在浏览器中登录后才能删除，因为被隐藏的文本也会一并删除：

```bash
curl -X DELETE https://specivo.example.com/api/v1/projects/ACME/conversations/chat/7/passages/18/ \
  -H "Authorization: Bearer $MY_KEY"
```

**删除整个群聊** 需要 **删除对话** 权限。如果群聊中有被隐藏且尚未清除的文本，则只有上述人员可以删除，而且同样必须在浏览器中登录。对于设置为 `hide` 的来源，从群聊中第一条消息被删除起就属于这种情况。删除项目会删除其群聊，不进行此项检查。

无论来源之后发送什么，已删除的消息都不会恢复。删除之前生成的备份在过期之前仍包含该文本。

隐藏消息中的部分或全部文本，也会隐藏其所有附件的名称和文本。

### 含有副本的工作项 {#issues-that-hold-a-copy}

从[请求](client-requests.md#create-an-issue)创建的工作项可能重复了客户写的内容。隐藏或删除消息不会更改工作项，因此 Specivo 会告诉你需要查看哪些工作项：

- 隐藏或删除消息的响应会在 `quote_copies` 中列出它们。
- `GET /api/v1/projects/ACME/conversations/chat/7/quote-copies/` 列出含有该群聊中目前已隐藏或已删除消息副本的所有工作项，包括在群聊本身中删除的消息。需要 **管理对话** 权限。

`issues` 列出你有权查看的工作项，`hidden_count` 统计其他工作项：需要由能打开它们的人员来检查。如果消息已被复制，`quote_copy` 为 `copied`；如果创建工作项时未复制消息，但其标题或描述可能重复了消息内容，则为 `unknown`。更改工作项的描述后，它仍会留在列表中，因为其历史记录仍显示旧描述。删除工作项会移除这些文字，[擦除](../install/configuration.md#erasure-requests)写下这些内容的人员也是如此。

## 记录了哪些内容 {#what-is-recorded}

每个批次都会保留 API 密钥、智能体会话以及账户所代表的人员，或注明它不代表任何人。设置来源、连接群聊、映射人员、关联账户、发送消息、导入较早的历史记录、删除操作、未应用的编辑以及被拒绝的调用，都会写入[安全审计日志](../install/audit-log.md#conversations)，且不包含任何消息文本。
