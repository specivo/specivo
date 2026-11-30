---
description: 通过 AI 用量上报 API 把 AI 编程工具（Claude Code、Codex、Gemini CLI）的 token 用量上报到 Specivo，涵盖批次、幂等桶、UTC 日、工作项归属和代同事上报。
---

# 向 Specivo 上报 AI 用量 {#reporting-ai-usage-to-specivo}

Specivo 可以记录 AI 编程工具的用量：token 数、请求数、模型，以及这些工作对应的工作项（Issue）。Specivo 自行为这些用量计价，并把结果与工作项上记录的工时放在一起展示，也会计入项目的支出报表。用量只通过一个端点进入系统，即 **AI 用量上报 API**（AI usage ingest API）。上报程序读取工具在本地写下的日志，再发送到这个端点。

本页面向配置或编写这类上报程序的开发者。完整的契约（含 JSON Schema 和示例）发布在 Specivo 仓库的 [`docs/contracts/ai-usage/v1/`](https://github.com/specivo/specivo/tree/main/docs/contracts/ai-usage/v1) 目录下，任何人都可以实现。

!!! note "智能体无法统计自己的 token"
    通过 MCP 连接的 AI 智能体（AI agent）看不到自己的 token 计数，因此无法自行准确上报用量。用量来自工具的本地日志，由上报程序在会话结束后或按定时任务读取。

## 开始之前 {#before-you-start}

1. **API 密钥**。在 **个人资料 → API 密钥** 下创建一个（参见 [API 密钥与作用域](api-keys.md)）。密钥所属的账户就是它发送的每条记录的*上报者*。
2. **权限**。该账户需要在用量所归属的项目中拥有 **记录 AI 使用** 权限。不归属任何项目的用量不需要权限。要代他人上报，还需要 **为他人记录 AI 使用** 权限（参见[代同事上报](#reporting-for-teammates)）。
3. **检查服务器**。`GET /api/v1/ai-usage/ingest` 返回服务器接受的契约版本、各项限制、服务器时钟以及它认识的 AI 工具：

```bash
curl -s -H "Authorization: Bearer $SPECIVO_API_KEY" \
  https://your-specivo-host/api/v1/ai-usage/ingest
```

```json
{
  "versions": ["specivo.ai-usage.v1"],
  "max_records": 500,
  "max_bytes": 1048576,
  "max_age_days": 400,
  "rate_limit": {"requests": 60, "window_seconds": 60},
  "server_time": "2026-11-06T12:00:00Z",
  "tools": ["claude-code", "codex", "gemini-cli"],
  "currencies": ["EUR", "THB", "USD"]
}
```

## 发送一个批次 {#send-a-batch}

`POST /api/v1/ai-usage/ingest` 接收一个批次，最多 500 条记录：

```bash
curl -s -X POST https://your-specivo-host/api/v1/ai-usage/ingest \
  -H "Authorization: Bearer $SPECIVO_API_KEY" \
  -H "Content-Type: application/json" \
  -d @batch.json
```

```json
{
  "schema": "specivo.ai-usage.v1",
  "client": {"name": "my-usage-reporter", "version": "0.1.0"},
  "records": [
    {
      "idempotency_key": "752cc282663658a7ec3ea666eb7b7aa62c4aeda5191f2594c426edb9c558bcc4",
      "tool": "claude-code",
      "provider": "anthropic",
      "model": "claude-opus-4-6",
      "session_id": "0f6c2a1e-session",
      "usage_date": "2026-11-05",
      "started_at": "2026-11-05T09:10:00+07:00",
      "ended_at": "2026-11-05T10:40:00+07:00",
      "request_count": 42,
      "tokens": {"input": 1200, "output": 9000, "cache_write_5m": 30000, "cache_read": 900000},
      "attribution": {"issue_ref": "ACME-12", "git_branch": "feat/acme-12-login"}
    }
  ]
}
```

只有 `idempotency_key`、`tool`、`model`、`usage_date` 和 `tokens` 是必填的。响应为 HTTP 200，每条记录对应一个结果：

```json
{
  "schema": "specivo.ai-usage.v1",
  "server_time": "2026-11-06T12:00:01Z",
  "summary": {"received": 1, "created": 1, "updated": 0, "unchanged": 0, "rejected": 0},
  "results": [
    {
      "index": 0,
      "idempotency_key": "752cc282663658a7ec3ea666eb7b7aa62c4aeda5191f2594c426edb9c558bcc4",
      "status": "created",
      "entry_id": 1042,
      "revision": 1,
      "attribution": {"method": "explicit", "project_key": "ACME", "issue_ref": "ACME-12"},
      "warnings": [],
      "error": null
    }
  ],
  "warnings": []
}
```

每条记录单独存储或拒绝。被拒绝的记录带有 `status: "rejected"` 和一个 `error`，其中包含 `code`、`message` 以及出错的 `field`；其余记录照常存储。

## 一条记录对应一个桶 {#one-record-one-bucket}

一条记录保存一个*桶*（bucket）的**完整总量**：一个工具的一次会话、一个模型、一个 **UTC** 日。Specivo 为每个桶保留一个条目，以 `idempotency_key` 作为键（按用户区分）。

- 每次都发送整个桶，而不是上次发送之后的变化量。Specivo 会**替换**总量，从不累加。
- 再次发送相同的总量不会产生任何变化（`unchanged`），所以重发是安全的。崩溃或断线之后，把当天的数据重新发一遍即可。
- 推荐的键是 `v1|<tool>|<session_id>|<model>|<usage_date>` 的 SHA-256 值。
- 如果有人在 Specivo 中把该条目排除在报表之外，之后的发送会更新它，但它仍保持排除状态。

## 日期和时间均为 UTC {#days-and-times-are-utc}

- `usage_date` 是 **UTC** 日期。跨过 UTC 午夜的会话要拆成两条记录，每天一条。以曼谷（UTC+7）为例，UTC 日在当地时间 07:00 切换。
- `started_at` 和 `ended_at` 必须带时区偏移（`Z` 或 `+07:00`）。`started_at` 换算成 UTC 后必须落在 `usage_date` 当天，`ended_at` 不得晚于当天结束。
- `usage_date` 不能是未来的日期，也不能早于 400 天前。
- Specivo 按 `started_at`（没有则按该 UTC 日的起点）为每条记录计价，使用那一刻有效的价格。

Specivo 在界面上仍按每个人自己的时区显示日期；在午夜前后，两者可能相差几个小时。

## 用量计入哪个工作项 {#which-issue-the-usage-counts-for}

Specivo 按顺序尝试以下线索，并记录最终采用的是哪一条：

1. **`attribution.issue_ref`**：你指定的工作项，例如取自环境变量 `SPECIVO_ISSUE`（此时加上 `"issue_ref_source": "env"`）。如果上报程序是从智能体自己的 Specivo MCP 调用中读到工作项的，则带上 `"issue_ref_source": "agent_log"` 发送；这样的工作项会先于下面各步尝试，但无法使用时只是跳过，不会导致记录被拒绝。
2. **智能体的 MCP 会话**：如果连接到 Specivo MCP 服务器的智能体在 `started_at` 与 `ended_at` 之间正在处理某个工作项，就采用该工作项。对于 **无人值守** 的运行（记录中带有 `"unattended": true`，或者有 [Hermes 事件](hermes-events.md)表明会话由 `cron` 启动），如果它没有标记任何工作项，但通过 MCP 恰好创建了一个，则整个运行期间都视为在处理它创建的那个工作项（方法为 `mcp_created`）。创建了多个工作项、标记了某个工作项或有人参与的运行不受此规则影响。如果用量在运行标记工作项或创建第二个工作项之前就已发送，下一次发送会把它移到被标记的工作项上，或者移回项目。
3. **`attribution.commits`**：会话中的提交所关联的工作项。
4. **`attribution.git_branch`**：分支名中的工作项编号，例如 `feat/acme-12-login`。
5. **`attribution.project_key`**，或者 **`attribution.repo`**（当它恰好匹配只连接到一个项目的仓库时）。
6. 否则该条目为 **未分配**，之后可以在 Specivo 中指定归属。

你明确指定的内容（`issue_ref`、`project_key`）必须可用：工作项不存在，或者无法在该项目中记录用量，记录都会被拒绝。`agent_log` 来源的工作项，以及 Specivo 自行推断出的结果（第 2 到第 5 步），在无法使用时会被跳过并给出警告 `attribution_dropped`，然后尝试下一条线索。

条目一旦有了归属，之后的发送会保留它，只有两种例外，且都只会让归属更精确：

- 条目有项目但没有工作项（例如智能体在选定工作项之前先做了调研），之后的发送如果找到**该项目**下的工作项，条目就会采用它。
- Specivo 推断出的工作项（来自 MCP 会话、提交或分支），或者此前来自智能体日志的工作项，会被智能体日志中的工作项替换。

Specivo 0.16.0 之前存储的无人值守运行用量会留在项目上，不带工作项，上报程序也不会重新发送。运维人员可以运行 `docker compose exec api python -m specivo.cli.attribute_unattended_usage`，把这些用量归到对应运行所创建的工作项上（默认是试运行，只统计数量；加 `--apply` 才写入，加 `--since YYYY-MM-DD` 则只处理近期条目）。它只修改有项目、没有工作项且没有人移动过的条目，并且只会归到同一项目的工作项上。它读取审计日志，因此早于审计日志保留期限的运行保持原样。重复运行不会产生任何变化。

指定了不同工作项或项目的发送会被拒绝，错误为 `attribution_conflict`；这种情况请在 Specivo 中移动条目。由人在 Specivo 中移动过的条目，方法显示为 `manual`，之后的发送永远不会改动它。

## 实测智能体时间 {#measured-agent-time}

记录还可以说明该桶内的智能体实际工作了多久：`active_time_version`、`active_seconds`（所有智能体线程的活跃时间之和）和 `active_spans`（任一线程处于活跃状态的左闭右开时间段 `[start, end)`）。三个字段要么全有，要么全无。AI 用量上报程序会为 Claude Code 和 Codex 会话发送这些字段（Codex 从上报程序 0.6.0 起），从上报程序 0.8.0 起也为 OpenCode 2 发送，对 Gemini CLI 也发送但粒度较粗。其他工具（Hermes、OpenCode 1、导入的 ccusage 报告）以及手动记录的条目（通过 REST 或 `specivo_log_ai_usage`）没有这些数据，显示为*未测量*，绝不会显示为零。

Specivo 据此为工作项显示两个数字，位置在工作项的 **时间** 标签页（参见[工时记录](../projects/time-tracking.md#measured-agent-time-on-the-time-tab)）和 **AI 使用** 标签页：

| 数字 | 含义 |
|---|---|
| **墙钟时间** | 所有时间段合并后的长度：多个智能体同时工作的时间只算一次。 |
| **智能体时间** | `active_seconds` 的总和：并行的智能体会累加。 |

两个数字都包含你能看到的子工作项，除非选择 **仅此问题**。墙钟时间绝不是其他墙钟时间的简单相加：父工作项的两个子工作项如果同时在处理，父工作项的墙钟时间会小于两者之和。被排除的条目不计入；条目移到另一个工作项时，它的时间也随之移走。谁能看到这些数字遵循 AI 用量的规则：每个人只统计自己有权读取的条目，绝不包含自己看不到的工作项的条目。

`GET /api/v1/issues/{issue_ref}/agent-time/` 返回这些数据（参数 `include_subissues`，默认 `true`）：`wall_seconds`、`active_seconds`、`measured_entries`、`unmeasured_entries`、`versions`、`sessions`、`partial_view`，以及智能体记录的工时记录，对应字段为 `estimate_hours`、`estimate_counted_hours` 和 `estimate_counted`。`specivo_show_issue` 会多输出一行，例如 `Agent time: 54 min wall clock, 1 h 12 min summed (measured)`。[AI 支出报表](../projects/ai-spend-reports.md#agent-hours-and-wall-clock)的每一行和合计都会显示这两个数字。

这些数据由上报程序（0.6.0 或更高版本）测量，因此会话已被上报的智能体不需要再用 `specivo_log_time` 记录自己的工时。智能体手动记录的工时作为估算值单独保存，参见[各个数字的含义](../projects/time-tracking.md#which-number-is-which)。

## 工作活动 {#work-activity}

除了用量，上报程序还可以发送一份摘要，说明智能体在自己的机器上做了什么：按类别（读取、搜索、编辑、shell、测试、git、网页、子代理、MCP、其他）统计的工具运行次数和耗时，改动的文件数和行数，测试运行次数和失败次数，启动的子代理，以及活跃时间段的时间线。每个会话、线程、UTC 日和工作项对应一条记录。Specivo 把它显示在工作项的[“智能体”标签页](capabilities.md#work-on-the-agents-machine)上对应会话的区块中，以及[智能体会话的页面](capabilities.md#a-sessions-page)上（按工作项拆分），除此之外不在任何地方显示：“时间”和“AI 使用”标签页上没有，支出报表里也没有。它不属于实测智能体时间。

每条记录都标明自己的**隐私级别**，由上报程序的配置按仓库选择：

| 级别 | 增加的内容 |
|---|---|
| `counts`（上报程序的默认值） | 次数、时长、行数合计和带标签的时间线。不含任何名称。 |
| `names` | 不带参数的命令名、MCP 服务器名、相对于仓库的文件路径、子代理类型。 |
| `commits` | 记录时间范围内所做提交的 SHA、分支和主题行。 |

`names` 和 `commits` 需要按仓库显式开启。上报程序的 `config.toml` 设置默认级别（`[activity] level`）以及每个仓库匹配模式的级别；客户的仓库请保持在 `counts` 或 `off`：

```toml
[activity]
level = "counts"
extra_commands = ["mytool"]      # optional: more command names the reporter may send at `names`

[activity.repos]
"github.com/acme/*" = "commits"
"github.com/client-x/*" = "counts"
"github.com/secret/*" = "off"
```

仓库未知的会话和关闭了 git 的会话，级别永远不会高于 `counts`；跨多个仓库的分组取其中最低的级别，会话转入另一个仓库后采用那个仓库的级别。`names` 和 `commits` 这两个级别都需要 git。文件名看起来像密钥的文件只计数、不报名称，看起来像凭据的分支名和提交主题会被略去。如果服务器接受的级别较少，每条记录会按它能接受的最高级别发送。`ai-usage doctor` 会打印每个匹配模式的级别，并在某个模式授予的级别高于全局级别时给出警告；`ai-usage show-payload` 会原样打印将要发送的新字段。在 Specivo 中，命令和文件显示在“智能体”标签页上每个线程的详情里，`commits` 级别下还会显示提交。

提示词、模型输出、文件内容、diff、命令参数、环境变量、绝对路径和工具输出在任何级别下都不会发送。记录中如果带有超出其级别的内容，Specivo 会拒绝该记录。

这些记录发送到 `POST /api/v1/agent-activity/ingest`，使用与用量相同的密钥，并在用量之后发送：每条记录用 `usage_key` 指明同一会话、同一天的某条用量记录的 `idempotency_key`，并随该条目一起删除。谁可以读取一条记录取决于该条目：你无权读取的条目的活动，或者你看不到的工作项的活动，永远不会展示给你。提交的 SHA 只留在“智能体”标签页和会话页面上，不会写入工作项的 `commits` 元数据。已发布的契约（含 Schema 和示例）在仓库的 `docs/contracts/agent-activity/v1/` 目录下；如果服务器对 `GET /api/v1/agent-activity/ingest` 返回 404，说明它不接收工作活动。

### 子代理与智能体会话 {#subagents-and-agent-sessions}

Specivo 的[智能体会话](capabilities.md#agent-sessions)中的子代理也来自工作活动。每条记录都标明自己的线程（主线程或某个子代理），因此每个子代理线程都会成为其父会话下的一个独立会话，并关联到其活动涉及的工作项。在 `names` 或 `commits` 级别下，子代理以其智能体类型命名；在 `counts` 级别下，显示为 **子代理** 加一个简短的线程 ID。没有工作活动，会话就没有子代理。如果项目中还没有任何会话带有上报程序的数据，列表会提示*子代理和实测时间来自 ai-usage 上报程序*。

从[上报程序 0.10.0](https://github.com/specivo/ai-usage-reporter/releases/tag/v0.10.0) 起，每条记录可以携带三个可选字段，在 `counts` 级别下均允许发送：

| 字段 | Specivo 如何使用 |
|---|---|
| `active_seconds` | 该线程自身的活跃秒数。当某个子代理的每条记录都带有此字段（且没有记录被略去）时，该子代理显示实测时间，而不是带“约”字的时间段总长。 |
| `models` | 该线程按模型统计的请求数和 token 数（最多 20 个模型）。子代理的 token 和费用显示为其会话用量的明细，绝不会超过会话的总量。 |
| `parent_thread` | 启动此线程的线程。由另一个子代理启动的子代理会列在它下面。父线程未知或出现循环时，则挂到主线程下。 |

服务器在 `GET /api/v1/agent-activity/ingest` 的 `optional_fields` 中列出它接受的字段（Specivo 0.16.0 及更高版本会列出全部三个，`limits.models` 为 20）。上报程序只在这种情况下才发送这些字段，因此较旧的服务器收到的记录与以前相同。`models` 中某一项的 token 数不得超过同一账户为该会话、该日期和该模型上报的用量；违反这一点的记录会被拒绝，错误为 `invalid_record`，字段为 `models.<index>`，所以要先推送用量，再推送活动。被拒绝后，上报程序会去掉 `models` 重新发送该记录。

上报程序自身的推送不算智能体工作：Specivo 不会为上报调用开启智能体会话，上报程序 0.10.0 还会在每个请求上加 `X-Agent-Background: 1` 标记。

## 代同事上报 {#reporting-for-teammates}

在每条记录上加 `"on_behalf_of": "<login>"`，就可以用一个共享账户为整个团队上报。为此，该账户需要在项目中拥有 **为他人记录 AI 使用** 权限，被代报的人必须是该项目的活跃成员。不归属任何项目的用量，只有管理员才能代他人上报。

每个条目都会显示是哪个账户、哪个密钥记录的；每个人都能看到以自己名义记录的全部用量；代他人记录的操作会写入[审计日志](../install/audit-log.md)。

为防止有人利用 `on_behalf_of` 探测哪些账户存在，如果账户无权在记录所属项目中代他人上报，那么无论登录名是否存在，它得到的都是同样的 `forbidden` 响应。代报记录请带上 `project_key`（或 `issue_ref`）：只有在该项目中拥有 **为他人记录 AI 使用** 权限的账户或管理员，才会得到精确的 `target_unknown`、`target_invalid` 和 `target_not_member` 错误码。

## 费用 {#costs}

只需发送 token 数，Specivo 会根据自己的 [AI 模型价格](../install/ai-model-prices.md)计算费用。

- `cost_type` 说明用量的付费方式：`api`、`subscription`、`local`、`free` 或 `unknown`。不填时，Specivo 采用支付这笔用量的[计费账户](../install/ai-billing-accounts.md#how-usage-finds-its-account)的默认费用类型（例如公司网关为 `api`）；账户没有默认值时为 `unknown`。没有账户时，如果此人有覆盖该工具的 [AI 订阅](../install/ai-subscriptions.md)，则为 `subscription`，否则为 `unknown`。你发送的费用类型始终优先。
- `route` 指明请求经过的后端，按工具自己的叫法填写：网关主机名、`openrouter` 这样的提供商 ID，或者公司的提供商配置名（最多 100 个字符）。它通过计费账户的路由匹配模式决定由谁付费，从不影响价格。`provider` 仍然表示模型的厂商。
- `billing_account` 用 slug 指定一个计费账户：此人自己的账户之一，或者公司账户。如果 slug 对应不到此人可用的任何账户，它会被忽略，Specivo 照常查找账户。每条记录的结果都会说明它得到的 `payer` 和 `billing_account`。为自己上报或以管理员身份上报时，被忽略的 slug 会带来警告 `billing_account_unknown`；代他人上报时，结果中不会给出对方的个人账户。
- 如果工具知道提供商实际收取的金额，用 `reported_cost` 发送（`{"amount": "1.2345", "currency": "USD"}`）。对于 `api` 用量，它就是支出。
- `input` token 不得包含缓存读取或写入；这些分别用 `cache_read`、`cache_write_5m` 和 `cache_write_1h` 发送。
- 对于有长上下文价格的模型，要发送两个**相互独立**的 token 桶。`tokens` 存放低于模型长上下文阈值的请求，`long_context_tokens` 存放超过阈值的请求。一个请求整体计入其中一个桶（它的全部输入、缓存和输出 token），并且 `long_context_tokens` 不是 `tokens` 的一部分：用量是两者之和。Specivo 按普通价格为 `tokens` 计价，按长上下文价格为 `long_context_tokens` 计价，因此同时计入两个桶的请求会被重复计费。示例见[契约](https://github.com/specivo/specivo/blob/main/docs/contracts/ai-usage/v1/README.md#long-context-tokens)。
- Specivo 中的 token 总量（条目列表、报表、CSV 导出）包含两个桶。带有长上下文用量的条目会显示其中有多少 token 按长上下文价格计费。

## 读取、更正和排除条目 {#read-correct-and-exclude-entries}

上报的用量存储为 AI 用量条目，与人和智能体手动记录的条目放在一起。REST API 的设计与工时记录一致；每个 URL 都必须带末尾的斜杠：

| 请求 | 作用 |
|---|---|
| `GET /api/v1/my/ai-usage/` | 以你的名义记录的条目，包括未分配的。筛选参数：`project_key`、`unassigned`、`tool`、`model`、`cost_type`、`source`、`excluded`、`from_date`、`to_date`、`offset`、`limit`。 |
| `GET /api/v1/projects/{key}/ai-usage/` | 项目中你有权读取的条目：你自己的和你上报的；如果 **查看 AI 使用** 设为*全部*，则是所有人的。筛选参数同上，另加 `user_id` 和 `issue_id`。 |
| `POST /api/v1/projects/{key}/ai-usage/` | 手动记录一个条目：`tool`、`model`、`usage_date`、`tokens`，以及可选的 `issue_id`、`cost_type`、`cost`（`{"amount": "0.42", "currency": "USD"}`）、`on_behalf_of` 和 `comments`。`POST /api/v1/my/ai-usage/` 记录一个不带项目的条目。 |
| `GET`, `PATCH`, `DELETE /api/v1/ai-usage/{id}/` | 读取、修改或删除一个条目。`PATCH` 带 `project_key`（或 `null`）可移动条目；`tokens` 只修改请求中给出的 token 类别；`billing_account_id` 或 `payer` 用于手动设置计费（见下文）。 |
| `POST /api/v1/ai-usage/{id}/exclude/`, `/include/` | 把条目排除在报表之外，或重新计入。 |

这样记录的条目，来源为 `api`（使用 API 密钥）或 `manual`（登录后操作）。智能体使用 MCP 工具 `specivo_log_ai_usage`（来源为 `mcp`）和 `specivo_ai_usage`（`op="list"`、`"get"`、`"update"`、`"exclude"`、`"include"`）；参见[智能体能做什么](capabilities.md)。

- 你可以修改以自己名义记录的条目；拥有项目的 **管理 AI 使用** 权限后，可以修改该项目中任何人的条目。把条目移到另一个项目时，权限检查与在那个项目中记录条目相同。
- 上报程序发送的条目，其 token、模型和工具保持不变：只有项目、工作项、评论和计费账户可以修改（修改其他字段会返回 `ai_usage_field_locked`）。错误的条目应当排除，而不是删除；之后重新发送同一个桶时，它仍保持排除状态。只有管理员可以删除上报的条目。
- 修改手动记录条目的用量会重新计价。条目所有者以外的人执行的编辑、排除或删除会写入[审计日志](../install/audit-log.md)。
- 每个条目都显示 `payer`、`billing_method`（决定计费的依据；由人设置时为 `manual`）和 `billing_account`（`id`、`slug`、`name`、`kind`、`instance`；没有账户或账户是别人的个人账户时为 `null`）。要更正计费，用 `PATCH` 发送 `billing_account_id`（条目所属人自己的账户之一或公司账户，必须处于启用状态且你能看到；该账户的付款方成为条目的付款方），或者只发送 `payer`（`employer` 或 `employee`，不带账户）。通过 MCP 时，`specivo_ai_usage` 的 `op="update"` 接受 `billing_account`（slug）或 `payer`。上报程序再次发送该桶时，以及账户发生变化时，这一选择都会保留。`billing_account_id: null`（MCP 中为 `billing_account=""`）会清除它，Specivo 随即重新判定计费。指定的账户如果不是条目所属人可用的，返回 `ai_usage_billing_account_unknown`。每次修改都会以 `ai_usage_billing_overridden` 记入审计。

## 限制与错误 {#limits-and-errors}

| 响应 | 含义 |
|---|---|
| 200 | 批次已读取。请检查每个结果的 `status`。 |
| 400 | 请求体不是 JSON（`invalid_json`），批次的外层结构有误（`invalid_batch`），或者服务器不接受该 `schema` 版本（`unsupported_schema`）。 |
| 401 | 没有 API 密钥，或密钥无效。 |
| 413 | 超过 500 条记录或超过 1 MiB（`batch_too_large`）：请拆分批次。 |
| 429 | 批次过多；等待 `Retry-After` 给出的秒数。默认限制为每个账户每分钟 60 个批次。 |

管理员可以通过环境变量 `AI_USAGE_INGEST_RATE_LIMIT_PER_MINUTE` 修改速率限制（参见[配置](../install/configuration.md)）。

契约的 README 列出了所有错误码和警告码，以及新版本的规则：v1 随时可能新增可选字段，因此请忽略响应中你不认识的字段。
