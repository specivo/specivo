---
description: 通过 HTTP 把自建邮件服务器收到的邮件投递给 Specivo，涵盖创建 HTTP 来源、请求格式与响应含义、Postfix 管道配置、轮换密钥和代理设置。
---

# 配合 Postfix 使用 HTTP 来源 {#http-source-with-postfix}

HTTP 来源是 Specivo 提供的一个 URL，你的邮件服务器把每封邮件 POST 到这个地址。如果你自建邮件服务器，并且服务器能把邮件交给某个命令处理（Postfix、Exim 和大多数邮件服务器都可以），就适合用这种方式。服务器一投递，邮件就立即进入 Specivo，无需轮询。

## 创建来源 {#create-the-source}

1. 打开 **管理 → 接收邮件 → 来源**。
2. 在 **添加 HTTP 来源** 下方输入 **名称**（例如“回复邮件”），然后点击
   **添加 HTTP 来源**。
3. Specivo 会显示该来源的 **URL** 和 **密钥**。**现在就把两者都复制下来：它们只显示这一次**。

创建来源需要已登录的浏览器会话。URL 形如
`https://tracker.example.com/api/v1/mail/inbound/<token>/`，如果你使用了 `STEALTH_PREFIX`，它会加在 `/api` 前面。URL 中的 token 用来标识来源，密钥则用来证明请求确实来自你的邮件服务器。

其余设置都在来源的页面上：

- **启用来源**：关闭后，该 URL 拒绝所有邮件。
- **存储配额（MB，可选）**：该来源同一时间最多可保留多少原始邮件。留空表示在 `MAIL_IN_STORAGE_QUOTA_MB` 中平均分得一份。配额用完后，该来源的新邮件会收到“稍后重试”的响应（见下文），你的服务器会继续把邮件留在队列里。
- **信任其 Authentication-Results 标头**：HTTP 来源默认关闭。只有同时满足以下条件才应开启：前面的邮件服务器会写入这些标头，并删除发件人自行写入的同名标头；而且你信任每一个持有密钥的人，因为拿到密钥的人可以投递带有任意标头的邮件。参见[发件人检查](index.md#sender-checks)。

## URL 接受的请求 {#what-the-url-expects}

每封邮件发送一次 `POST`：

| 部分 | 值 |
|---|---|
| `Authorization` | `Bearer <secret>` |
| `Content-Type` | `message/rfc822`（或 `application/octet-stream`） |
| 请求体 | 收到的邮件原文，包含标头和正文，不做任何编码 |
| `X-Specivo-Envelope-From` | 可选。信封发件人，用尖括号括起来：`<alice@example.org>`；退信则为 `<>` |
| `X-Specivo-Envelope-To` | 可选。信封收件人；可重复该标头或用逗号分隔，最多 20 个 |

能传信封地址就尽量传。信封收件人是邮件实际投递到的回复地址，它不一定出现在 `To` 或 `Cc` 中；信封发件人为空则是判断退信最可靠的依据。

## 响应 {#the-answers}

响应只取决于请求本身，与邮件内容无关：

| 响应 | 含义 | 你的服务器应该怎么做 |
|---|---|---|
| `202` | 已存储 | 完成 |
| `200` | 同一封邮件此前已收到 | 完成 |
| `400` | 请求体为空，或 `Content-Length` 有误 | 退信 |
| `401` | 密钥缺失或错误（轮换密钥之后，或 `SECRET_KEY` 变更导致密钥无法读取时，也会返回此响应） | 退信；修正密钥 |
| `404` | 接收邮件功能已关闭，或来源不存在、已停用 | 退信 |
| `408` | 请求体未在 `MAIL_IN_HTTP_READ_SECONDS` 内传完 | 稍后重试 |
| `413` | 超过 `MAIL_IN_MAX_MESSAGE_MB`；会根据其标头记录为 *过大* | 退信 |
| `415` | `Content-Type` 为其他值 | 退信；修正请求 |
| `429` | 来自你服务器地址的请求过多，或该来源的每小时额度已用完（应用返回的响应带有 `Retry-After`；内置 nginx 的连接数限制返回的则没有） | 稍后重试 |
| `503` | 存储配额或该来源的配额已满，或存储繁忙（带有 `Retry-After: 60`） | 稍后重试 |

关闭接收邮件功能后会返回 `404`，邮件服务器把它视为永久失败：关闭期间邮件会被退回，而不是越积越多。

## Postfix {#postfix}

下面的配置把回复邮件通过管道交给一个小脚本，脚本用 `curl` 提交邮件，并把 HTTP 响应转换成 Postfix 需要的退出码：`0` 表示已投递，`75`（临时失败）表示留在队列中稍后重试，`69` 表示退信。

**1. 脚本**，`/usr/local/bin/specivo-mail-in`：

```sh
#!/bin/sh
# Called by Postfix as: specivo-mail-in SENDER RECIPIENT, with the message on stdin.
URL='https://tracker.example.com/api/v1/mail/inbound/<token>/'

code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 170 \
  --data-binary @- \
  -H @/etc/specivo/mail-in.header \
  -H 'Content-Type: message/rfc822' \
  -H "X-Specivo-Envelope-From: <$1>" \
  -H "X-Specivo-Envelope-To: $2" \
  "$URL") || exit 75

case "$code" in
  2??) exit 0 ;;
  408|429|5??) exit 75 ;;
  *) exit 69 ;;
esac
```

把密钥写入 `/etc/specivo/mail-in.header`，内容只有一行 `Authorization: Bearer <secret>`，并且只允许运行管道的用户读取，这样密钥就不会出现在进程列表中：

```bash
useradd -r -s /usr/sbin/nologin specivo-mail
install -d -m 0750 -o root -g specivo-mail /etc/specivo
printf 'Authorization: Bearer %s\n' '<secret>' > /etc/specivo/mail-in.header
chown root:specivo-mail /etc/specivo/mail-in.header && chmod 0640 /etc/specivo/mail-in.header
chmod 0755 /usr/local/bin/specivo-mail-in
```

这里的 `specivo-mail` 是专供管道使用的非特权系统用户。下面的传输配置中把 `null_sender=` 留空（否则 Postfix 会写入 `MAILER-DAEMON`），这样退信的发件人为空，`<$1>` 传到 Specivo 时就是 `<>`。

**2. 传输配置**，写在 `/etc/postfix/master.cf` 中：

```text
specivo   unix  -       n       n       -       8       pipe
  flags=DORq null_sender= user=specivo-mail argv=/usr/local/bin/specivo-mail-in ${sender} ${recipient}
```

其中的 `8` 限制同时进行的投递数。请保持在 8 或以下：内置 nginx 对同一地址最多接受 8 个未完成的投递，超出的部分会返回 `429`，只会让它们延后。这些 flags 会给邮件加上 `Delivered-To`、`X-Original-To` 和 `Return-Path` 标头。

**3. 把回复地址路由到该传输**，写在 `/etc/postfix/main.cf` 中。如果使用全收子域名（`{token}@reply.example.com`）：

```text
relay_domains = $mydestination, reply.example.com
transport_maps = hash:/etc/postfix/transport
specivo_destination_recipient_limit = 1
```

并在 `/etc/postfix/transport` 中写入：

```text
reply.example.com    specivo:
```

脚本一次只读取一个收件人，所以要用收件人数量限制让 Postfix 为每个收件人单独调用一次管道。如果使用加号地址（`reply+{token}@example.com`），请设置 `recipient_delimiter = +`，并改为映射基础地址：`reply@example.com    specivo:`。Postfix 会先查找 `reply+…@example.com`，找不到再回退到 `reply@example.com`。这个地址还必须是 Postfix 在该域名下接受的地址（本地别名或虚拟地址，取决于域名的配置方式）。

然后运行 `postmap /etc/postfix/transport` 和 `postfix reload`，再按[检查配置](index.md#check-the-set-up)中的说明发送一封测试回复。

如果该域名配有垃圾邮件过滤器，让它在邮件进入管道之前加上 `X-Spam-Flag` 标头：被它标记为垃圾邮件的邮件，Specivo 只记录、不处理。被它直接拒收的邮件不会到达 Specivo，这也没有问题。

## 轮换密钥 {#rotate-the-secret}

在来源页面的 **URL 和密钥** 下方，点击 **轮换密钥**。新密钥只显示一次；旧密钥立即失效，URL 保持不变。把新密钥写入
`/etc/specivo/mail-in.header`。在此期间到达的邮件会收到 `401` 并被退回，所以请选在邮件少的时段操作，或者先停用来源（此时邮件会以 `404` 退回），完成后再启用。

修改 `SECRET_KEY` 会让所有来源的密钥都无法读取：每个来源都会返回 `401`，直到你轮换它的密钥。

## 位于代理之后 {#behind-a-proxy}

内置 nginx 已经处理好了接收 URL：接受最大 101 MB 的请求体，每个地址允许 8 个未完成的投递，等待 Specivo 响应最长 180 秒，并且在访问日志中只保留 token 的前 8 个字符。

如果你在前面运行自己的反向代理，请为 `/api/v1/mail/inbound/` 这个 location 设置不小于 `MAIL_IN_MAX_MESSAGE_MB` 的请求体大小上限和大于 `MAIL_IN_HTTP_READ_SECONDS` 的读取超时，并且不要让 token 出现在访问日志中。仓库中的部署说明（`docs/deployment.md`）给出了 nginx 和 Caddy 的对应配置。

## 限制 {#limits}

| 变量 | 默认值 | 限制内容 |
|---|---|---|
| `MAIL_IN_HTTP_RATE_LIMIT_PER_MINUTE` | `120` | 单个客户端地址每分钟的请求数（需要 Valkey 和 `RATE_LIMIT_ENABLED`） |
| `MAIL_IN_SOURCE_MESSAGES_PER_HOUR` | `600` | 每个来源每小时的邮件数（需要 Valkey 和 `RATE_LIMIT_ENABLED`） |
| `MAIL_IN_HTTP_READ_SECONDS` | `120` | 整个请求体传完的时限 |
| `MAIL_IN_MAX_MESSAGE_MB` | `25` | 单封邮件的最大大小 |
| `MAIL_IN_STORAGE_QUOTA_MB` | `10240` | 磁盘上同一时间保留的原始邮件总量，所有来源共用 |
| `MAIL_IN_DELIVERY_CONCURRENCY` | `4` | 每个进程同时存储的投递数；多出的一个最多等待 5 秒，之后收到 `503` |

每个被拒绝的请求都会以 `mail_in_source_rejected` 写入[安全审计日志](../audit-log.md)，同一地址、同一原因、同一来源每分钟最多记录一次。

## 下一步 {#whats-next}

- [IMAP 邮箱](imap-source.md)：另一种来源。
- [邮件日志与故障排查](message-log.md)：跟踪邮件存储之后的处理过程。
- [接收邮件](index.md)：相关设置和测试回复。
