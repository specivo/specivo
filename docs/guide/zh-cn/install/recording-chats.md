---
description: 在 Specivo 中记录群聊：运营者在连接群聊之前需要决定哪些事项，机器人发布并置顶的通知及其各语言文本，以及为什么在通知发布之前不会存储任何消息。
---

# 记录群聊：通知与同意 {#recording-chats-notice-and-consent}

[群聊来源](../integrations/chat-sources.md)会将群聊消息复制到项目中。群聊中的人员往往不是你的同事，他们也看不出有机器人正在记录。本页面向运行 Specivo 实例并决定连接哪些群聊的人员。

## 由谁负责 {#who-is-responsible}

**由运行实例的人负责确保记录群聊的行为合法。** 其他人都无法承担这一责任：Specivo 是你在自己的服务器上运行的软件。没有托管版 Specivo，也没有共享机器人。机器人由你创建、由你运行，消息保存在你的服务器上。

记录群聊属于处理个人数据。连接群聊之前，请决定以下事项：

- **记录的法律依据是什么。** 通常是合同或合法利益。在某些地方，你需要征得每个人的同意。除你所在地的法律外，参与者所在国家/地区的法律也可能适用。
- **如何告知群聊中的人员**，包括之后加入的人员。
- **消息保留多久。** 除非你另行设置，否则 Specivo 会[在 24 个月后删除群聊内容](configuration.md#conversation-retention)。
- **由谁答复**：当有人询问存储了哪些有关自己的内容，或希望将其移除时。
- **是否有内容离开你的服务器。** 如果你的机器人使用某项服务将语音消息转为文本，音频会发送到该服务。

如果群聊中的人员尚未得到告知，请不要连接该群聊。

Specivo 为此提供了一些工具：本页所述的通知、删除和隐藏消息，以及审计日志。这些工具本身并不能使记录行为合法，在你所在的地方，仅置顶一条通知也可能不够。本页内容不构成法律建议。如有疑问，请咨询律师。

## 通知 {#the-notice}

机器人会在每个群聊中发布通知，在允许时将其置顶，并向 Specivo 上报。**在机器人上报通知之前，Specivo 不会存储该群聊的任何消息**，也不会存储其中人员的姓名。它只存储机器人在连接群聊时上报的内容：标题、类型和成员数量。这由来源设置 `require_notice` 控制，默认开启。

以下是英文默认文本：

> This chat is recorded. Messages sent here are copied to the project workspace of [organisation] so that
> requests are tracked and answered. Voice messages are turned into text. The team working with you can
> read them. To have a message removed, reply to it with /forget. To stop your own messages being
> recorded, send /norecord to this bot in a private chat. Questions: [contact].

使用之前，请确认其内容符合你的实际情况。`/forget` 和 `/norecord` 是机器人的命令，不是 Specivo 的命令：

| 命令 | 机器人需要执行的操作 |
|---|---|
| `/forget`，作为对某条消息的回复 | 为该消息发送 [`delete` 事件](../integrations/chat-sources.md#other-events)。机器人只应为消息作者本人或你信任的人员执行此操作。如果 `on_source_delete` 设置为 `hide`，管理员仍可阅读该消息，因此不要承诺它已被移除 |
| `/norecord`，在与机器人的私聊中 | 通过[偏好设置调用](../integrations/chat-sources.md#people-who-do-not-want-to-be-recorded)告知 Specivo。之后不再存储此人的任何新内容。已存储的内容会保留；如需一并移除，请使用[擦除请求](configuration.md#erasure-requests) |

如果你的机器人没有这些命令，或不会将语音消息转为文本，请发布你自己的文本，去掉相应内容。

### 填写你的身份信息 {#fill-in-who-you-are}

文本中的 `[organisation]` 和 `[contact]` 会替换为两项设置的值。管理员在 **管理 → 对话 → 记录通知** 下填写，或使用 API：

```bash
curl -X PUT https://specivo.example.com/api/v1/admin/conversations/notice-settings/ \
  -H "Authorization: Bearer $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"organisation": "Acme Harbour", "contact": "privacy@acme.example"}'
```

请先完成这一步。如果文本引用了某项设置而该设置为空，机器人的请求会被拒绝并返回 `409 notice_incomplete`，机器人无法发布通知，新群聊也就无法开始记录。

### 编写你自己的文本 {#write-your-own-text}

在同一页面上打开某种语言，修改文本后选择 **预览**：你会看到群聊人员将看到的效果，其中的组织和联系方式已填好。**发布** 会立即使其成为当前文本。如需添加语言，请在列表下方输入其代码。

![发布后的英文记录通知，包括其文本和早期版本](../../assets/img/admin-chat-notice.webp)

也可以通过 API 完成：

```bash
curl -X POST https://specivo.example.com/api/v1/admin/conversations/notice-texts/ \
  -H "Authorization: Bearer $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"language": "th", "text": "แชตนี้มีการบันทึกโดย [organisation] ติดต่อ [contact]"}'
```

- 文本最多 2,000 个字符，提交后立即生效。`language` 是 `th` 或 `pt-br` 之类的代码。
- 每种语言单独计算版本。旧版本会保留，因此你可以查到某个群聊收到的告知内容：对同一地址发送 `GET` 会列出所有版本及其发布时的文字（`filled_text`），加上 `?language=th` 则只列出一种语言的版本。
- 占位符必须与上文完全一致。`[organization]` 或 `[Contact]` 会被拒绝。
- 机器人会请求某种语言。如果没有该语言的文本，它会得到本实例默认语言的文本；如果也没有，则得到英文文本。Specivo 已翻译的语言都有默认文本。
- 只有管理员可以查看或更改这些文本和设置。

### 更改文本时 {#when-you-change-the-text}

新文本，或者文本所引用的组织或联系方式发生更改，都会产生新版本。以该语言告知过的每个群聊，其通知都会显示为 `out_of_date`，直到机器人发布新文本。页面会按语言统计这些群聊的数量。**在此期间记录不会停止**：群聊中的人员知道自己正在被记录。如果更改的内容必须让他们事先知道，例如新增了用途，请在发布之前[暂停来源](../integrations/chat-sources.md#set-up-a-source)。

## 群聊显示的内容 {#what-a-chat-shows}

API 会向所有可以打开该群聊的人员及其机器人显示群聊的通知：

| `notice.state` | 含义 |
|---|---|
| `none` | 没有上报过通知。`require_notice` 开启时，不记录任何内容 |
| `posted` | 通知已在群聊中发布但未置顶，例如因为机器人没有置顶权限。消息会被记录。请手动置顶，或授予机器人该权限，以便之后加入的人员看到它 |
| `pinned` | 已发布并置顶 |
| `out_of_date` | 有更新的文本。机器人需要发布它 |

群聊的首个通知必须是当前文本。群聊只保留最新的通知，但每个新通知都会连同版本和时间写入[审计日志](audit-log.md#conversations)，保留时间与日志相同（默认 12 个月）。如果需要更长时间保留证明，请导出这些行。如果某个通知是在更新的通知之后才上报的，日志不会记录它，除非它的发布时间早于其他所有通知。

Specivo 只知道机器人上报的内容。如果有人在群聊中取消置顶或删除通知，而机器人没有上报，状态会保持不变。

## 哪些消息会被记录 {#which-messages-are-recorded}

`require_notice` 开启时，以消息 *撰写* 的时间为准：

- **在首个通知发布之前撰写：** 永远不会记录，即使机器人之后才发送、作为较早的历史记录发送，或有人[从文件导入](../integrations/chat-sources.md#import-older-history)，也是如此。在通知之前的表情回应以及人员加入或离开的记录同样如此。Specivo 依赖机器人上报的时间，但会拒绝声称早于其文本的通知。
- **在通知发布之后撰写：** 会被记录，即使机器人延迟发送。
- **已经记录：** 会保留，例如你之后才开启 `require_notice` 时。对此类消息的编辑会照常应用。

**删除始终生效**，无论有没有通知，因为删除只会移除文本。

**在 Specivo 提供通知功能之前连接的群聊** 会保留其消息，但在机器人上报通知之前不接收新消息。在此期间写的内容不会被记录。

如果你以其他方式告知人员，例如在合同中说明，可以为来源[关闭 `require_notice`](../integrations/chat-sources.md#set-up-a-source)。之后，该来源的所有群聊会立即开始记录，包括机器人发送或有人导入的任何内容，也包括更早撰写的内容。

## 另请参阅 {#see-also}

- [群聊来源](../integrations/chat-sources.md)：设置机器人服务，以及[机器人如何上报通知](../integrations/chat-sources.md#the-recording-notice)
- [擦除请求](configuration.md#erasure-requests)：移除某个人写过和说过的内容
- [安全审计日志](audit-log.md#conversations)：谁更改了文本，以及每个群聊何时收到告知
