---
description: 将 Telegram 群聊连接到 Specivo 项目：创建机器人、设置来源和服务账户、运行机器人、用代码连接群聊，以及群聊人员可用的命令。
---

# 连接 Telegram 群聊 {#connect-a-telegram-chat}

[Specivo Telegram 机器人](https://github.com/specivo/specivo-telegram-bot)将 Telegram 群聊记录为项目中的对话。机器人由你自己运行，可以与 Specivo 放在一起，也可以放在另一台机器上。它不需要公网地址，也不需要数据库，Specivo 永远不会获得机器人的令牌。

连接有外部人员参与的群聊之前，请阅读[记录群聊：通知与同意](../install/recording-chats.md)。没有共享机器人，也没有托管版 Specivo：**由运行它们的人负责确保记录行为合法。**

## 设置机器人 {#set-up-the-bot}

由管理员完成一次即可。

### 1. 在 Telegram 中创建机器人 {#1-make-the-bot-in-telegram}

1. 在 Telegram 中给 **@BotFather** 发消息，发送 `/newbot`，然后选择名称和用户名。回复中包含机器人的令牌。请像密码一样保管它：拿到它的人就能控制机器人。
2. 确保机器人能看到消息。Telegram 机器人默认处于 **privacy mode**（隐私模式），只能看到命令和对它自己的回复。请执行以下操作之一：
    - **将机器人设为每个群聊的管理员**，只授予 **Pin messages**（置顶消息）权限。这样它还能看到表情回应，并能在大型群组中看到谁加入和离开。推荐使用这种方式。
    - 或者向 @BotFather 发送 `/setprivacy`，选择该机器人，然后选择 **Disable**。此设置对它所在的所有群组生效。对于机器人已加入的群组，需要先将其移除再重新添加。

### 2. 准备 Specivo {#2-prepare-specivo}

1. [填写由谁记录以及向谁咨询](../install/recording-chats.md#fill-in-who-you-are)。否则没有可发布的通知，也不会记录任何内容。
2. 在 **管理 → 对话 → 来源** 下[设置来源](chat-sources.md#set-up-a-source)，类型为 **Telegram**，并让 Specivo 创建服务账户。如果使用已有账户，其 **服务对象** 必须为空：机器人不代表任何人。
3. 复制仅显示一次的 API 密钥，以及来源 ID。

### 3. 启动机器人 {#3-start-the-bot}

```bash
git clone https://github.com/specivo/specivo-telegram-bot && cd specivo-telegram-bot
cp .env.example .env    # fill in the four values at the top
docker build -t specivo-telegram-bot .
docker run -d --name specivo-telegram-bot --restart unless-stopped --env-file .env \
  --read-only --cap-drop ALL --security-opt no-new-privileges specivo-telegram-bot
```

这四个值分别是 @BotFather 提供的令牌、你的 Specivo 地址、来源的 `id` 和 API 密钥。其他设置见机器人的 [README](https://github.com/specivo/specivo-telegram-bot#settings)。每个令牌只运行一个机器人副本。

如需将语音消息转为文本，还要为机器人提供[语音服务](speech-service.md)的地址和密钥。如果没有语音服务，语音消息会被记录，但不含所说的文字。不希望被记录的人的语音永远不会发送到该服务。

## 连接群聊 {#connect-a-chat}

1. 在项目中拥有 **管理对话** 权限的人员[生成连接代码](chat-sources.md#connect-a-chat)。代码只能用于一个群聊，30 分钟后过期。
2. 该人员将机器人加入群聊，并在其中发送 `/connect` 和代码。
3. 机器人发布记录通知，并在允许时将其置顶。从那时起写的内容会被记录，此前写的内容不会被记录。

如果机器人无法看到所有消息，它会在群聊中说明一次，并告知处理方法。

普通群组（basic group）升级为超级群组（supergroup）时，Telegram 会为它分配新的 ID，因此对 Specivo 来说这是一个新群聊。机器人会在群聊中说明这一点。请用新代码重新连接；旧对话会保留已有内容。

## 群聊中的人员可以执行的操作 {#what-the-people-in-the-chat-can-do}

| 命令 | 位置 | 作用 |
|---|---|---|
| `/forget`，作为对某条消息的回复 | 在群聊中 | 移除该消息的记录副本。供消息作者和群聊管理员使用。Telegram 中的消息保留不变 |
| `/norecord` | 在与机器人的私聊中 | 从现在起，在该机器人所在的任何群聊中都不再记录此人写的内容。之前记录的内容会保留 |
| `/record` | 在与机器人的私聊中 | 重新开始记录此人 |

如果来源设置为用 `hide` 处理已删除的消息，或者对话处于法律保留状态，那么执行 `/forget` 之后，Specivo 管理员仍可阅读该消息。

另有两个命令供你的团队使用：

- 在与机器人的私聊中发送 `/link` 和[关联代码](chat-sources.md#link-your-own-chat-account)，可将你的 Telegram 账户与 Specivo 用户关联。机器人会显示代码属于谁，并在关联之前询问。只有代码是你自己生成的，才可确认。
- 在群聊中发送 `/notice` 会重新发布记录通知，例如在有人删除通知之后。供群聊管理员使用。

## 记录哪些内容 {#what-is-recorded}

记录文本和说明文字、编辑、回复、话题、表情回应，以及谁加入和离开，以 Telegram 告知机器人的内容为限。对于照片、文件或视频消息，Specivo 只获得类型、名称和大小；文件本身仍留在 Telegram。

Telegram 并不会把所有情况都告知机器人：

- **在 Telegram 中删除消息，不会在 Specivo 中删除它。** 请使用 `/forget`，或在 Specivo 中删除。
- 其他机器人的消息，以及机器人加入群聊之前的消息，永远不会到达它。对于超级群组，你可以从导出文件[导入较早的历史记录](chat-sources.md#import-older-history)。通知发布之前的消息在导入时也会被排除。
- 服务中断后，如果机器人在 24 小时内恢复，它会从停止的位置继续。Telegram 为机器人保留消息的时间不会超过 24 小时。

## 出现问题时 {#if-something-does-not-work}

| 你看到的情况 | 处理方法 |
|---|---|
| 机器人不回复 `/connect` | 检查它是否在运行：`docker logs specivo-telegram-bot`。令牌被拒绝或地址错误都会在日志中指出 |
| “This code is wrong, used or older than 30 minutes”（代码错误、已使用或已超过 30 分钟） | 生成新代码。每个代码只能使用一次 |
| “Specivo did not take the code now”（Specivo 目前未接受该代码） | 来源已暂停，或服务账户无权向此项目发送消息。请检查其角色以及其 API 密钥所限定的项目 |
| “Nothing is recorded yet”（尚未记录任何内容） | [填写由谁记录以及向谁咨询](../install/recording-chats.md#fill-in-who-you-are)。机器人会在十分钟内发布通知 |
| 只收到部分消息 | 机器人处于隐私模式。请将它设为群聊管理员 |
| 日志提示另一个机器人副本正在运行 | 停止其中一个。Telegram 只会把消息提供给一个程序 |

## 下一步 {#whats-next}

- [记录群聊：通知与同意](../install/recording-chats.md)：编写你自己的通知文本，以及需要先决定的事项
- [群聊来源](chat-sources.md)：谁可以打开群聊、消息保留多久，以及 API
- [客户请求](client-requests.md)：等待答复的消息
