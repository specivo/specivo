---
description: 在 Specivo 中以任意货币登记个人付费的固定费用 AI 套餐及公司团队套餐的席位，让相应的 AI 使用量计为订阅覆盖，并在支出报告中分摊套餐费用。
---

# AI 订阅 {#ai-subscriptions}

很多人使用 AI 时购买的是 **固定费用套餐**，而不是按 token 计费：Claude Pro 或 Max、ChatGPT Plus 或 Pro、Cursor Pro、GitHub Copilot、Google AI Pro。Specivo 为这些个人套餐（即“席位”）维护一份登记表，用途有两个：

- 套餐所覆盖工具产生的 AI 使用量会计为 **由订阅覆盖**，而不是计为按量付费支出或来源未知。
- [支出报告](../projects/ai-spend-reports.md)把每个套餐的费用分摊到它覆盖的使用量上，使用量按 [API 价格](ai-model-prices.md)估值。这样你就能比较席位的实际花费与同样的使用量按 token 计费时的花费。

订阅属于个人：每个订阅只归一个人所有。由公司付费、多人共用的套餐（例如 Team 或 Enterprise 套餐）属于[公司席位套餐](#company-seat-plans)。每个订阅都是一个个人[计费账户](ai-billing-accounts.md)的费用计划，该账户随订阅一同创建，记录套餐由谁付费、雇主报销其中多大比例；**计费账户** 列链接到该账户。

## 总费用与发票税额 {#gross-fees-and-invoice-tax}

在 **总费用** 中填写订阅周期的全部费用。在 **其中税额（可选）** 中填写发票上列出的税额合计，货币与费用相同。个人订阅和公司席位套餐都可以这样填。如果发票上没有税，填 0 或留空。通过 REST 和 MCP 提交时，总费用用 `amount`，可选的税额用 `tax_amount`。

**可抵扣税额比例** 在关联的[计费账户](ai-billing-accounts.md)上设置。比例为 `0.5` 时，席位费用会扣除已登记税额的一半。例如，总费用 112.00 USD，其中税额 12.00 USD，按这个比例计入报告的费用就是 106.00 USD。计算员工的报销金额时，报销申请仍然使用总费用。在 **我的 AI 使用** 页面，雇主付费的套餐按净费用计算杠杆率，员工付费的套餐按总费用计算。没有登记税额的周期，在报告中按全额费用计算。

## 谁能查看和修改 {#who-sees-and-changes-them}

| | 可查看 | 可添加、修改、删除 |
|---|---|---|
| 本人 | 自己的订阅 | 自己的订阅，前提是自助管理已开启（默认开启） |
| 管理员 | 所有人的订阅 | 所有人的订阅 |
| 其他人，包括项目经理 | 无 | 无 |

服务账户不持有订阅：AI 智能体（AI agent）代某个人上报的使用量，会匹配到这个人的套餐。

管理员可以在 **管理 → AI 订阅 → 谁可以修改订阅** 中关闭 **自助管理**。关闭后，每个人仍能看到自己的订阅，但只有管理员可以修改。管理员添加、修改或删除 **别人的** 订阅时，这次变更会写入[审计日志](audit-log.md#ai-subscriptions)。

## 添加你的订阅 {#add-your-subscription}

从用户菜单或[个人资料](../getting-started/your-profile.md)打开 **我的 AI 订阅**。

1. 在 **从套餐开始** 下选择你的套餐，点击 **填入**。表单会填好该套餐的提供商、覆盖的工具和建议价格。
2. 把 **费用** 和 **货币** 改成你实际支付的金额和币种，例如每月 `3500` THB 或 `90` EUR。如果按年付费，选择 **每年**。
3. 设置 **首日**。套餐仍在使用时 **末日** 留空，取消订阅时再填写。
4. 点击 **添加订阅**。

!!! note "建议价格仅供参考"
    列表中各套餐的价格，是这一版 Specivo 发布时各提供商公布的美国标价。这些价格可能已经过时，也不含税费和地区定价。请始终填写你实际被扣的金额。

列表中的套餐有 Claude Pro、Claude Max 5x、Claude Max 20x、ChatGPT Plus、ChatGPT Pro、Cursor Pro、GitHub Copilot Pro、Pro+ 和 Max、Google AI Pro、Google AI Ultra（5x 和 20x）以及 SuperGrok。其他套餐请选择 **自定义**，然后输入套餐名称、提供商和费用。

费用的小数位数不能超过所用货币的小数位数（USD 或 THB 为两位，JPY 没有小数），并且必须大于零。任何已启用的[货币](currencies.md)都可以使用。

要修改或结束订阅，点击 **编辑**。取消订阅时，请设置 **末日**，不要删除订阅：删除会把这个套餐从以往的支出报告中一并移除。

## 订阅覆盖哪些使用量 {#which-usage-a-subscription-covers}

每个订阅都指定一个 **提供商**，还可以指定它覆盖的 **工具**。

- **勾选了工具**：套餐覆盖这些工具的使用量，不管它们用的是哪个模型。Cursor Pro 覆盖 Cursor，即使 Cursor 运行的是 Claude 或 GPT 模型。
- **没有勾选工具**：套餐覆盖 **其提供商的** 工具，也就是默认提供商与套餐提供商相同的工具，并且只在这些工具使用该提供商的模型时覆盖。Claude Pro 覆盖 Claude Code，ChatGPT Plus 覆盖 Codex，Google AI Pro 覆盖 Gemini CLI。其他厂商的工具即使调用了同样的模型，也不在覆盖范围内。

一个人有多个套餐都能覆盖同一笔使用量时，列出了该工具的套餐优先于覆盖提供商工具的套餐；两个套餐属于同一类时，开始时间最晚的优先。

### 日期与时区 {#days-and-time-zones}

首日和末日都 **按 UTC 日计**，并且两天都计入。一个从 3 月 1 日到 3 月 31 日的套餐，覆盖从 3 月 1 日 00:00 UTC 起、到 4 月 1 日 00:00 UTC 之前（不含该时刻）的使用量。使用量按其发生时间所在的 UTC 日匹配，所以曼谷时间 4 月 1 日 06:30（UTC 时间 3 月 31 日 23:30）的使用量仍在覆盖范围内。AI 使用量计价时用的也是这条日界线。

### 费用如何按月分摊 {#how-the-fee-is-spread-over-months}

报告按自然月计算套餐费用：

- 按月付费的套餐，在它完整覆盖的每个月计入全部费用。
- 按年付费的套餐，每月计入费用的十二分之一。
- 套餐在某个月中途开始或结束、只覆盖了这个月的一部分时，按覆盖天数的比例计入：一个 20 USD 的套餐从 4 月 21 日开始，4 月计入 20 的 10/30，约 6.67 USD。

金额保持套餐的货币不变；报告用[汇率](exchange-rates.md)换算。

## 公司席位套餐 {#company-seat-plans}

**公司席位套餐** 是由公司付费的 Team 或 Enterprise 套餐：一笔费用对应若干个 **席位**，每个席位在一段日期内由一个人持有。管理员在 **管理 → 公司 AI 套餐** 中管理这些套餐；每次变更（包括成员变更）都会写入[审计日志](audit-log.md#ai-subscriptions)。

### 添加套餐 {#add-a-plan}

1. 打开 **管理 → 公司 AI 套餐**。
2. 在 **添加公司套餐** 下，输入套餐名称和提供商、每月或每年的 **整个套餐的费用**、货币、套餐包含的 **席位** 数量以及首日。勾选它覆盖的工具；如果覆盖的是其提供商的工具，则不勾选，规则与个人套餐相同。
3. 点击 **添加套餐**。套餐页面随即打开。

费用可以为 **零**：有些套餐的成本记在别处，但你仍希望它的使用量显示为已覆盖、由公司支付。个人订阅的费用必须大于零。

每个套餐都有一个类型为 **订阅** 的公司[计费账户](ai-billing-accounts.md)，由 **雇主** 付费。付费方不能改为员工。

### 给成员分配席位 {#give-people-their-seats}

在套餐页面的 **席位** 下，输入成员的 **登录名** 和席位的 **首日**（默认为今天），然后点击 **添加席位**。末日可以不填。

- **有人离开**：设置其席位的 **末日**，然后点击 **结束席位**。此前各月仍保留各自分摊的费用，以往月份的报告不会变化。
- **席位录入有误**：点击 **移除**。这些日期不再算作持有席位，就像从未持有过一样。
- 同一个套餐，一个人同一时间最多持有一个席位；任何一天，持有席位的人数都不能超过套餐的席位数。请先给套餐增加席位，或者结束某个人的席位。

添加、修改或移除席位时，从受影响的第一天起，这个人的 AI 使用量会重新匹配。因此，在席位登记之前上报的使用量会归入这个套餐，或者从这个套餐中移出。

### 覆盖哪些使用量 {#which-usage-it-covers}

公司套餐覆盖成员在持有席位期间的使用量，规则与个人套餐相同：覆盖它列出的工具，或者其提供商的工具。一个人既持有席位，**又** 有自己的套餐可以覆盖同一笔使用量时，**优先使用公司套餐**。如果要把部分使用量改记到个人套餐上，可以让使用量上报程序指定该套餐的计费账户，也可以由本人手动设置某条记录的计费方式。

### 费用如何分摊 {#how-the-fee-is-shared}

费用按 **席位均分**：成员在整月持有席位时，每月承担 `fee ÷ seats`；只持有了一个月的一部分时，按持有天数的比例承担。例如，一个 750 USD、25 个席位的套餐，每位成员每月承担 30 USD；4 月 16 日加入的成员（4 月共 30 天，持有 15 天）在 4 月承担 15 USD。

每位成员承担的份额，会分摊到 **本人** 当月在该套餐下的使用量上，方式与个人套餐的费用相同。成员某个月没有这类使用量时，该月的份额计为 **未分摊的席位费用**，无人持有的席位也是如此。无人持有的席位在实例报告中显示为不带人员的一行。

套餐由公司付费，所以它的使用量属于 **雇主** 支出，席位费用 **一律不可报销**。

## AI 工具 {#ai-tools}

上报 AI 使用量的工具列在 **管理 → AI 订阅 → AI 工具** 中。Specivo 初始包含 Claude Code、Codex、Gemini CLI、Cursor、GitHub Copilot、OpenCode 和 Other。

| 字段 | 含义 |
|---|---|
| Slug | 工具和上报程序发送的名称，例如 `claude-code`。创建后不可更改。 |
| 名称 | 显示给用户的名称。 |
| 默认提供商 | 使用量没有上报提供商时，为该工具假定的模型提供商；这个提供商的套餐不必列出该工具也能覆盖它。使用多个提供商的工具（例如 Cursor）留空。 |
| 位置 | 在列表中的顺序。 |
| 启用 | 未启用的工具不会出现在选择列表中。 |

使用量上报程序发来 Specivo 还不认识的工具时，该工具会 **自动添加，且处于未启用状态**，所以新的上报程序不必升级就能工作。启用该工具并为它设置名称和默认提供商后，它才会出现在选择列表中。工具永远不会被删除。

## 让 AI 智能体代劳 {#with-your-ai-agent}

通过 [MCP](../ai-agents/connecting.md) 连接到 Specivo 的智能体可以替你登记订阅。把发票交给它，然后提出要求，例如：

> 这是我今年的 Claude 和 ChatGPT 发票。请把它们登记为我的 AI 订阅。

智能体使用 `specivo_ai_subscriptions` 工具：

| 操作 | 作用 |
|---|---|
| `presets` | 列出各套餐及其建议价格，方便智能体把每张发票对应到套餐。 |
| `list` | 显示你的订阅。管理员可以指定其他人（`user`）。 |
| `add` | 一次调用登记一个或多个周期，例如发票上的每一次套餐变更。每个周期包含套餐（或带提供商和名称的自定义套餐）、费用、货币、计费周期、首日和末日，以及备注。 |
| `update` | 更正一个订阅。 |
| `end` | 设置一个订阅的末日，默认为今天。 |
| `delete` | 删除一个订阅。建议优先使用 `end`：删除会把这个套餐从以往的报告中移除。 |
| `list`、`add` 加 `company=true` | 管理员：列出或添加公司席位套餐。`add` 的每个周期都要给出 `seat_count`；费用可以是 `"0"`。`update`、`end` 和 `delete` 也接受公司套餐的 `subscription_id`。 |
| `members` | 管理员：列出公司套餐（`subscription_id`）中持有席位的人。 |
| `add_member` | 管理员：给某个人（`user`，填登录名）分配席位，从 `starts_on`（默认为今天）开始，可选填 `ends_on` 作为结束日期。 |
| `end_member` | 管理员：设置某个席位（`member_id` 或 `user`）的末日，默认为今天。 |
| `remove_member` | 管理员：移除录入有误的席位（`member_id`）。建议优先使用 `end_member`。 |

把每个发票周期登记为一个单独的订阅，金额填实际扣款金额（含税），货币用发票上的货币；后面还有其他周期的，每个周期都要填末日。例如，Claude Max 5x，100 USD，1 月 21 日至 2 月 25 日；然后是 Max 20x，200 USD，3 月 26 日至 5 月 25 日；之后又换回 Max 5x。

`add` 要么全部成功，要么全部不生效。只要有一个周期有误（未知的套餐、费用不是数字、末日早于首日），就不会添加任何内容，智能体会得知每个周期需要修正什么。

每次返回的结果都会显示各订阅的套餐、费用、货币、日期和覆盖的工具，并在同一套餐系列的两个周期出现重叠或留有空档时给出 **警告**。套餐系列指你名下提供商相同、覆盖工具也相同的套餐，所以 Claude Pro、Max 5x 和 Max 20x 是一个系列，ChatGPT Plus 是另一个系列。在上面的例子中，智能体会对 2 月 26 日至 3 月 25 日的空档发出警告。警告不会阻止任何操作，因为空档往往是真实的（某个月你没有付费），重叠也是（在计费周期中途升级）。

这个工具遵循与页面相同的规则：它代表智能体所用 API 密钥的所有者操作；除非此人是管理员，否则写入操作需要开启自助管理；管理员对别人订阅的修改会记入审计。有两类密钥会被拒绝，并各自返回说明原因的消息：

- **限定在部分项目内的密钥**。 订阅属于账户，请使用不受限制的个人密钥。
- **服务账户的密钥**。 订阅属于个人。请用你自己的个人密钥连接智能体，或者请管理员代为登记。

这个工具做出的每次变更，也会以 `ai_subscriptions_changed` 写入[审计日志](audit-log.md#ai-subscriptions)，与智能体做出的其他变更一样。

## 通过 API {#through-the-api}

金额是十进制 **字符串**，例如 `"20.00"`，绝不是 JSON 数字；日期格式为 `YYYY-MM-DD`。

```bash
# Add your own subscription from a plan, with your own price
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://specivo.example.com/api/v1/my/ai-subscriptions/ \
  -d '{"plan_key": "claude-max-5x", "amount": "3500", "currency": "THB", "starts_on": "2026-11-01"}'

# Record that it ended
curl -X PATCH -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://specivo.example.com/api/v1/my/ai-subscriptions/42/ -d '{"ends_on": "2027-01-31"}'
```

| 端点 | 谁可以调用 |
|---|---|
| `GET /api/v1/ai-tools/` (`?include_inactive=true`) | 任何已登录用户 |
| `GET /api/v1/ai-subscription-presets/` | 任何已登录用户 |
| `GET`, `POST /api/v1/my/ai-subscriptions/`; `GET`, `PATCH`, `DELETE /api/v1/my/ai-subscriptions/{id}/` | 本人，仅限自己的订阅；写入需要开启自助管理 |
| `GET`, `POST /api/v1/admin/ai-subscriptions/` (`?user_id=`, `?provider=`, `?active_on=`); `GET`, `PATCH`, `DELETE /api/v1/admin/ai-subscriptions/{id}/` | 管理员 |
| `GET`, `PATCH /api/v1/admin/ai-subscriptions/settings/` (`{"self_service": false}`) | 管理员 |
| `GET`, `POST /api/v1/admin/ai-company-plans/` (`?active_on=`); `GET`, `PATCH`, `DELETE /api/v1/admin/ai-company-plans/{id}/` | 管理员 |
| `GET`, `POST /api/v1/admin/ai-company-plans/{id}/members/` (`{"login": "alice", "starts_on": "2026-11-01"}`); `PATCH`, `DELETE /api/v1/admin/ai-company-plans/{id}/members/{member_id}/` (`{"ends_on": "2027-01-31"}`) | 管理员 |
| `GET`, `POST /api/v1/admin/ai-tools/`; `PATCH /api/v1/admin/ai-tools/{slug}/` | 管理员 |

使用套餐的 `plan_key` 时，省略的字段取该套餐的值；使用 `custom` 时，需要提供 `provider`、`plan_name`、`amount` 和 `currency`。限定在部分项目内的 API 密钥不能调用这些端点：订阅属于账户，不属于项目。
