# 语音服务连接 {#speech-service-connection}

Specivo 可以连接一个 [Specivo Speech](https://github.com/specivo/specivo-speech) 服务，由它转换会议录制文件并生成转录稿。Specivo 本身不处理任何媒体：处理工作由该服务完成，运行在你自己的硬件上，或交给其运维人员允许的远程供应商。本页介绍如何配置连接。只有选择启用的项目才会发送录制文件，见[使用语音服务转录或转换](../projects/meetings.md#transcribe-or-convert-with-the-speech-service)。

没有连接时，Specivo 照常工作：你上传文本转录稿，并保留原始录制文件。

全局管理员在 **管理 → 语音服务** 页面（`/admin/integrations/speech/`）中设置连接，也可以通过管理员 REST API 设置（见下文）。其他人都无法读取或修改它。通过 API 操作时，限定了项目的密钥会被拒绝；代表非管理员工作的管理员智能体同样会被拒绝。

## 准备工作 {#what-you-need}

- 服务的基础 URL，例如 `https://speech.example.com`。请使用 `https`。只有位于你自己网络中的主机（它解析出的每个地址都是私有地址）才接受普通的 `http`，例如 `http://10.0.0.5:8100`。不要写 `/v1`，Specivo 会自动加上。URL 中不能包含用户名、查询字符串或片段（连空的 `?` 或 `#` 也不行）。
- Specivo 永远不会连接链路本地地址或云元数据地址（`169.254.0.0/16`、`fd00:ec2::254` 等）、`0.0.0.0` 或组播地址。只有设置了 `SPEECH_ALLOW_LOOPBACK=true` 时，它才会连接环回地址（`127.0.0.1`、`::1`），这适用于开发时在容器之外运行的服务实例；在容器内部，环回地址指向的是 Specivo 自己。
- 服务的 API 密钥（`ssk_...`），由服务的运维人员创建。申请 `batch` 和 `read` 作用域；如果使用 webhook 模式（见下文），还需要 `webhooks`。
- 使用 webhook 模式时：`APP_URL` 设置为 Specivo 的公开地址（见[配置](../install/configuration.md#public-address-app_url)），并且服务能够访问到它。

## 管理页面 {#the-administration-page}

**管理 → 语音服务** 分为四个部分：

- **连接**：基础 URL、API 密钥、结果的返回方式（webhook 或轮询）以及 **开启连接**。与 API 一样（见下文），**保存** 会先与服务核对连接。问题会显示在对应字段旁边（Specivo 不连接的 URL、需要重新输入的密钥），或者连同服务自己的错误显示在页面顶部（例如密钥错误时显示 `unauthorized`）。
  密钥字段始终为空：已存储的密钥从不显示，管理员也看不到。占位文字会说明是否已存储密钥。留空即保留已存储的密钥，输入新密钥即替换它，或者勾选 **移除已存储的密钥**（仅在连接关闭时可用）。
- **最近检查**：最近检查是否通过，以及检查时间；**测试连接** 会立即再检查一次。下方列出服务报告的能力：它的处理策略（仅在自己的硬件上处理，或允许远程供应商）、它的模型及其运行位置、支持的语言、能否区分发言人，以及能接受的最大录制文件。
- **Webhook**：接收端的地址、是否已在服务上注册、最近一次接收事件和最近一次拒绝事件的时间（附有审计日志的链接）。**重新注册**（仅 webhook 模式）会轮换签名密钥，见下文。
- **任务**：实例的所有任务，最新的排在最前，可按状态和项目筛选：发送时间、项目和会议、任务类型、状态和返回结果、录制文件的大小和时长、服务的错误代码以及发起者。这里从不显示转录稿文本或警告。受限会议只显示其引用和状态；只有参加了该会议的管理员才能看到它的标题。

## 通过 API 保存连接 {#save-the-connection-through-the-api}

```sh
printf 'Authorization: Bearer %s\n' "$SPECIVO_ADMIN_KEY" | curl -s -H @- \
  -X PATCH -H "Content-Type: application/json" \
  -d '{"base_url": "https://speech.example.com", "api_key": "ssk_...", "enabled": true}' \
  "$SPECIVO_URL/api/v1/admin/speech/connection/"
```

Specivo 在保存之前会核对连接：用该密钥向服务查询其能力（`GET /v1/capabilities`）。

- 检查成功时，连接被保存，返回结果中列出服务的能力：模型、语言、功能和限制。Specivo 只保留它认识的字段，且每个字段的大小都有上限；不符合服务约定的返回结果会导致检查失败（`bad_response`）。
- 如果在开启连接（`"enabled": true`）时检查失败，什么都不会保存。返回 `422`，代码为 `speech_check_failed`，服务自己的错误放在 `details.service` 中（例如密钥错误时为 `unauthorized`，密钥缺少所需作用域时为 `insufficient_scope`，以及 `unreachable`，或者 Specivo 不连接的地址对应的 `blocked_address`）。
- 在 webhook 模式下，开启连接的保存操作还会注册接收端。没有 `webhooks` 作用域的密钥也会被保存，但接收端不会注册（`"registered": false`）；此时会议任务改用轮询，其状态也会注明这一点（`webhook_unavailable`）。如果服务因其他原因拒绝注册，返回 `422`，代码为 `speech_webhook_registration_failed`，什么都不会保存。
- 如果连接保持关闭时检查失败，设置仍会以关闭状态保存，错误会显示为最近检查的结果。

如果在 Specivo 检查期间，另一次保存修改了 URL 或密钥，返回 `409` `speech_connection_changed`：请重新读取连接，然后再次发送修改。

未提供的字段保持原值。`"api_key": ""` 会移除密钥，这只能在连接关闭时进行。

密钥是只写的。任何返回结果、页面或日志都不会显示它；返回结果中只有 `has_api_key`。Specivo 用由 `SECRET_KEY` 派生的密钥加密存储它。如果你更换了 `SECRET_KEY`，需要重新输入密钥（并重新注册 webhook）。

密钥只会发送给输入它时对应的那台服务器。修改 URL 的协议、主机或端口时，请在同一个请求中再次发送密钥。

每次向服务发出请求时，Specivo 都会重新解析其主机名，按上述规则检查每个地址，然后连接经过检查的地址。因此，如果某个域名之后指向了别处（DNS 重绑定），请求会以 `blocked_address` 被拒绝，而不会去连接它。

## 结果如何返回 {#how-results-come-back}

`receiver_mode` 决定 Specivo 如何得知任务已结束：

| 模式 | 工作方式 | 适用场景 |
|---|---|---|
| `webhook` | 开启连接时，Specivo 在服务上注册它的接收端（`{APP_URL}/api/v1/integrations/speech/webhook/`，事件为 `job.succeeded`、`job.failed`、`job.cancelled`）。任务结束时，服务发送一个签名事件。 | 当 `APP_URL` 设置为外部可访问的地址（不是 `localhost`，也不是私有 IP）时的默认值。 |
| `poll` | 不注册任何内容。Specivo 读取它认为仍未结束的任务。 | 服务无法访问 Specivo（有防火墙，或没有公开地址）。其他情况下的默认值。 |

在 webhook 模式下，轮询也会运行，作为未收到事件时的后备：新任务每两分钟轮询一次，对于已运行两小时或更久的任务，逐步放慢到每 30 分钟一次。24 小时后仍没有结果的任务会再读取一次；如果仍未结束，就会作为失败放弃（`timed_out`）。当服务无法访问、繁忙或拒绝密钥时，本轮轮询会提前停止。

接收端只接受满足以下条件的事件：签名有效（Standard Webhooks，使用 Specivo 注册时服务给出的密钥）、时间戳与服务器时钟相差不超过五分钟，并且其 id 在过去 24 小时内未处理过。其他事件都会被拒绝，并以 `speech_webhook_rejected` 记入[审计日志](../install/audit-log.md)。无论任务结束的消息来自 webhook 还是轮询，都只处理一次；服务运维人员要求重新投递的事件保留原来的 id，如果 Specivo 已经有该任务的结果，它会被丢弃。

切换到 `poll` 会删除服务上的端点。重新注册 webhook 会创建一个带有新签名密钥的新端点，并删除旧端点，这就是轮换密钥的方法：

```sh
printf 'Authorization: Bearer %s\n' "$SPECIVO_ADMIN_KEY" | curl -s -H @- -X POST \
  "$SPECIVO_URL/api/v1/admin/speech/connection/webhook/"
```

更换密钥时，Specivo 会（用旧密钥）删除用旧密钥注册的端点，并用新密钥注册一个新端点，因此同一服务上另一个租户的密钥可以立即生效。移除密钥也会删除端点。

## 读取和检查连接 {#read-and-check-the-connection}

| 请求 | 作用 |
|---|---|
| `GET /api/v1/admin/speech/connection/` | 连接信息：URL、模式、是否开启、是否已存储密钥和 webhook 密钥、接收端的 URL、最近一次接收和拒绝事件的时间、上次获取的能力以及最近检查 |
| `PATCH /api/v1/admin/speech/connection/` | 保存连接（见上文） |
| `POST /api/v1/admin/speech/connection/check/` | 立即重新检查；结果在 `last_check` 中，检查通过时会替换能力信息 |
| `POST /api/v1/admin/speech/connection/webhook/` | 重新注册 webhook（仅 webhook 模式） |

`enabled` 是总开关。关闭后不会启动新任务；已发送的任务仍会完成或超时，其结果仍会被接收（通过 webhook 或轮询）。要完全停止接收事件，请切换到 `poll` 或移除密钥：两者都会删除服务上的端点。

每次保存和每次注册都会以 `speech_connection_changed` 记入审计日志，记录修改了什么，但绝不记录密钥或签名密钥。

## 设置 {#settings}

| 变量 | 用途 / 默认值 |
|---|---|
| `SPEECH_WEBHOOK_MAX_BODY_BYTES` | 接收端接受的最大事件正文；超出时返回 413。默认 `262144`（256 KB）。 |
| `SPEECH_WEBHOOK_RATE_LIMIT_PER_MINUTE` | 单个客户端地址每分钟可以发送的事件数，超出后 Specivo 返回 429。默认 `600`。 |
| `SPEECH_REQUEST_TIMEOUT_SECONDS` | Specivo 等待服务响应的时长。默认 `30`。 |
| `SPEECH_TRANSFER_TIMEOUT_SECONDS` | 向服务上传或从服务下载时，等待数据的最长时间。默认 `600`。 |
| `SPEECH_ALLOW_LOOPBACK` | 允许使用位于环回地址（`127.0.0.1`、`::1`）上的服务。默认 `false`；仅适用于在容器之外运行的实例。 |

轮询后备在 `celery-worker` 中运行，由 `celery-beat` 启动（任务 `poll-speech-jobs`）。
