---
description: 在 Specivo 中用 AI 计费账户记录 AI 用量通过什么渠道付费（公司网关、公司套餐、个人订阅或 API 密钥）、由雇主还是员工付款，以及雇主报销的比例。
---

# AI 计费账户 {#ai-billing-accounts}

**计费账户** 说明 AI 用量通过什么渠道付费，以及 **付款方** 是雇主还是员工。它与费用类型并列，费用类型说明用量如何计价（按 token、按订阅、本地或免费）。常见的账户有：

| 类型 | 示例 | 通常的付款方 |
|---|---|---|
| 网关 | 公司的 LiteLLM 代理或其他 API 网关 | 雇主 |
| 订阅 | 公司套餐，或你自己的 Claude Max、ChatGPT Plus | 雇主或员工 |
| API 密钥 | 你自己用于工作的按 token 付费密钥 | 员工 |
| 本地模型 | 在你自己机器上运行的模型 | 两者皆可 |

账户分为两种：

- **公司账户**（实例账户）不属于任何人。由管理员管理，所有人都能看到，因此可以在自己上报工具的配置里按名称引用。
- **个人账户** 属于某一个人，只有本人和管理员能看到。你添加的每个 [AI 订阅](ai-subscriptions.md)都会得到一个类型为 *订阅* 的个人账户，它就是这项订阅的费用表。

账户不会被删除，只能停用：已经通过它付费的用量仍然指向它，新的用量不再匹配到它。

## 可抵扣的订阅税额 {#recoverable-subscription-tax}

在由雇主付款的计费账户上，把 **可抵扣税额比例** 设为 0 到 1 之间的值。由员工付款的账户上，只有管理员可以设置这个比例。比例留空时，员工付款的账户按 0 计算，雇主付款的账户使用 **管理 → AI 计费账户** 中的 **雇主可抵扣税额比例**。雇主默认值初始为 0。在账户上明确填入 0，即使雇主默认值更高，该账户也保留含税费用。

这个比例作用于[套餐上记录的发票税额](ai-subscriptions.md#gross-fees-and-invoice-tax)。修改比例也会影响过去期间的报表。支出报表仍沿用原有的报表货币和汇率规则。

## 谁能查看和修改 {#who-sees-and-changes-them}

| | 可查看 | 可添加、修改、停用 |
|---|---|---|
| 所有人 | 公司账户和自己的账户 | 自己的账户，前提是[自助管理](ai-subscriptions.md#who-sees-and-changes-them)已开启（默认开启） |
| 管理员 | 所有账户 | 所有账户 |

服务账户不拥有计费账户。这里的自助管理与订阅的自助管理是同一个开关。

## 字段 {#fields}

| 字段 | 含义 |
|---|---|
| 名称 | 显示给用户看的名字。 |
| Slug | 上报工具在 `billing_account` 中发送的值，用来指定账户，例如 `corp-gateway`。只能包含小写字母、数字、点、短横线和下划线；在公司账户之间唯一，在每个人自己的账户之间也唯一。 |
| 类型 | 网关、订阅、API 密钥或本地模型。 |
| 付款方 | 雇主或员工。 |
| 报销比例 | 0 到 1 之间，仅用于员工付款的账户：雇主报销的那部分支出，例如 `0.5` 表示一半。 |
| 默认费用类型 | 记录没有指明时，通过该账户的用量如何计价：API、订阅、本地或免费。网关通常是 *API*。 |
| 路由模式 | 工具上报的后端名称（即路由，例如网关在 OpenCode 或 Codex 中配置时使用的 provider id）。路由匹配其中任意一个模式的用量，都通过该账户付费。`*` 匹配任意文本；不区分大小写。 |
| 覆盖的工具 | 账户按路由接收哪些工具的用量。一个都不勾选表示覆盖所有工具。 |

## 用量如何匹配到账户 {#how-usage-finds-its-account}

记录用量时，Specivo 按以下顺序选择账户，命中第一个即停止：

1. 有人在条目上手动指定的账户（或不带账户的付款方）：可以在[条目的编辑表单](../projects/ai-usage.md#correct-who-paid)上指定，也可以用 `specivo_ai_usage` 或通过 API 指定。在有人把它改回自动之前，这个指定一直保留。
2. 记录按 slug 指定的账户：先找你自己的，再找公司账户。
3. 路由模式匹配该路由、并且覆盖该工具的公司账户。
4. 以同样方式匹配的你自己的账户。
5. 覆盖该工具的订阅，前提是记录没有要求费用类型，或要求的是 *subscription*。
6. 项目的[付款方默认值](../projects/index.md#who-pays-for-ai-usage)，不带账户。

账户的付款方就是条目的付款方。以上都没有命中时，付款方为 *未知*。

创建带路由模式的账户，或者修改账户的付款方、路由模式、工具、默认费用类型或启用状态，都会把变更应用到受影响的已有用量上；其中费用类型发生变化的用量会重新计价。

## 公司账户 {#company-accounts}

打开 **管理 → AI 计费账户**。填写 **添加公司账户** 下方的表单，然后点击 **添加账户**。如果是网关，在 **路由模式** 中列出用户的工具上报的路由名称，**付款方** 选择 **雇主**，默认费用类型选择 **API（按 token 付费）**。点击账户上的 **编辑** 可以修改或停用它。管理员也可以从 **管理 → AI 订阅**（**计费账户** 列）打开某个人的账户并修改。

![管理后台的 AI 计费账户页面](../../assets/img/admin-ai-billing-accounts.webp)

## 配置公司网关 {#set-up-a-company-gateway}

公司网关是由公司付费的 API 代理，例如一台 LiteLLM 服务器。只需一个公司账户，所有人经过网关的用量就都由雇主付款，各人不需要为此配置任何上报规则。下面的示例中，网关地址是 `https://llm.corp.example.com`。

**1. 让工具指向网关**。每个工具会把实际使用的后端作为 **路由** 上报：

| 工具 | 配置 | 上报的路由 |
|---|---|---|
| Claude Code | `ANTHROPIC_BASE_URL=https://llm.corp.example.com`（网关密钥放在 `ANTHROPIC_AUTH_TOKEN` 中），在 shell 里设置，或写入 `~/.claude/settings.json` 的 `env` 块 | 主机名 `llm.corp.example.com` |
| Codex | `~/.codex/config.toml` 中的一个 provider，用 `model_provider` 选中（见下文） | provider 的 id，即 `corp` |
| OpenCode | `opencode.json` 中的自定义 provider（见下文） | provider 的 id，即 `corp` |

```toml
# ~/.codex/config.toml
model_provider = "corp"

[model_providers.corp]
name = "Company gateway"
base_url = "https://llm.corp.example.com/v1"
env_key = "CORP_LLM_KEY"
```

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "corp": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Company gateway",
      "options": {"baseURL": "https://llm.corp.example.com/v1", "apiKey": "{env:CORP_LLM_KEY}"},
      "models": {"deepseek-v4-pro": {}}
    }
  }
}
```

路由只决定谁付款。Specivo 仍然按模型给用量计价，采用模型所有者的官方定价（[AI 模型价格](ai-model-prices.md)）。

**2. 添加公司账户**。按上文的方法添加，在 **路由模式** 中列出表格里的所有路由，这里是 `corp` 和 `llm.corp.example.com`。**覆盖的工具** 留空，表示覆盖所有工具。

**3. 上报用量**。用户需要 [AI 使用上报工具](https://github.com/specivo/ai-usage-reporter) 0.4.0 或更高版本。使用 Claude Code 时，运行 `ai-usage hooks install --tool claude-code`。这个 hook 会记录每个会话的网关主机名，Claude Code 自己不记录这一信息。没有 hook 时，上报工具只能看到写在 settings 文件里的 URL，并且会把当前的值也用于更早的会话。只在 shell 里设置的 URL 是看不到的。

**4. 检查结果**。`ai-usage show-payload` 会打印下一次推送将发送的记录，其中的 `route` 应该是 `corp` 或 `llm.corp.example.com`。推送之后，条目的编辑表单上 **付款方** 显示为雇主，并显示网关账户。按 **计费账户** 分组的[支出报表](../projects/ai-spend-reports.md#who-paid)会显示网关的合计。添加账户时，路由匹配的已有用量也会归到该账户。

用户自己的上报规则可能造成干扰。记录指明的费用类型优先于账户的默认值。因此，只指定工具的规则（例如 `tool = "codex"` 加 `cost_type = "subscription"`）也会作用于网关用量。这部分用量仍然归到网关账户，但会按套餐已覆盖的方式计价，于是网关的支出显示为零。这类规则应该同时指定路由，或者排在网关规则之后（参见上报工具文档中的[费用规则](https://github.com/specivo/ai-usage-reporter/blob/main/docs/index.md#costs)）。

## 你自己的账户 {#your-own-accounts}

从用户菜单或[个人资料](../getting-started/your-profile.md)打开 **我的 AI 计费账户**。页面列出你自己的账户，下方是可以在上报工具配置中引用的公司账户。用 **添加账户** 添加工作中使用的个人 API 密钥；如果雇主报销其中一部分，再设置 **报销比例**。**我的 AI 订阅** 中，每项订阅都有一个指向其账户的链接，在那里设置该订阅的报销比例。

![我的 AI 计费账户](../../assets/img/my-ai-billing-accounts.webp)

## 报销申请 {#reimbursement-claims}

你自己付款的用量，如果经过一个设有报销比例的本人账户，并且所在项目的 AI 付款方默认值是 *雇主*（即公司的工作），就成为 **可报销** 用量。每个这样的条目，金额等于报销比例乘以席位成本（该条目在当月订阅费用中分摊的部分）与按 token 付费支出之和。你个人项目中的用量永远不可报销。

一个月结束后，就可以申请报销：

1. 从用户菜单或[个人资料](../getting-started/your-profile.md)打开 **AI 报销申请**，选择月份，然后选择 **创建申请**。申请初始为草稿，使用实例的报表货币，并列出它涵盖的每个条目。
2. 检查这些条目。**刷新数据** 会把该月的最新数字更新到草稿中，例如有用量补报或价格被更正之后。
3. 选择 **提交审批**。管理员会收到邮件。从这时起，申请中的金额不再变化。**撤回** 可以把已提交的申请退回草稿。
4. 管理员打开 **管理 → AI 报销申请**，然后 **批准** 或 **驳回**（可填写理由，你能看到）。款项发出后，管理员选择 **标记为已付款**。每次决定你都会收到邮件。任何人都不能审批自己的申请，管理员也不例外；管理员的 AI 智能体（AI agent）也不能审批其服务对象的申请。

每个月只能有一份申请。被驳回的申请不能再改：需要的话可以删除它，然后重新申请这个月。**导出 CSV** 会下载一份申请，每个条目一行，外加合计，供你的费用报销系统使用。

申请保留创建时的数字。它涵盖的条目之后被编辑、重新计价、移到其他账户或项目、被排除或删除，或者账户的比例发生变化时，申请本身不会改变，而是被标记为 *已变更*，受影响的条目也会带上标记。管理员可以按原申请金额批准，也可以驳回申请，让你重新申请这个月。提交之后才上报的当月用量不会加入申请。

申请的提交、撤回、批准、驳回、付款和导出都会写入[审计日志](audit-log.md#ai-reimbursement-claims)。

## 预算与提醒 {#budgets-and-alerts}

**月度预算** 限定一个自然月（UTC）内 AI 用量的费用上限，当月支出达到预算的一定比例时发送邮件。一项预算覆盖以下三者之一：

- **一个公司账户**，例如公司网关或公司套餐。管理员在 **管理 → AI 计费账户** 下该账户的页面上设置。
- **某个付款方支付的全部费用**：*雇主合计* 是公司承担的全部 AI 支出，所有账户和项目加在一起；*员工合计* 是员工自己支付的全部费用。管理员在同一页面的 **付款方预算** 下设置。
- **你自己的某个账户**。你在 **我的 AI 计费账户** 下该账户的页面上设置（前提是 AI 订阅自助管理已开启），管理员也可以替你设置。

每项预算有金额和货币，还有 **提醒阈值**：支出达到预算的这些百分比时发送邮件，默认为 *80, 100*，可以修改（最多 5 个，取值 1 到 1000，例如 *150* 表示支出超出预算一半时提醒）。关闭 **发送提醒** 后，预算及其进度保留，但不再发邮件。

支出就是[支出报表](../projects/ai-spend-reports.md)对当月至今的统计：按 token 付费的支出加上席位成本，即用量分摊到的订阅费用（对于公司套餐，还包括无人占用的席位的费用）。每笔金额按其发生当天的汇率换算成预算的货币；暂时没有汇率的支出不计入，预算上会注明这一点。

Specivo 每小时检查一次预算。检查读取的是用量的每日汇总，Specivo 在写入用量时同步更新这份汇总（参见[大型实例](../projects/ai-spend-reports.md#large-instances)），所以无论条目有多少，检查都只需片刻。当月支出达到某个阈值时，所有在用的管理员会收到邮件；如果是个人账户，账户所有者也会收到。邮件使用各人自己的语言。**每个阈值每月只发一封邮件**：之后的检查不会重发，调高金额也不会重发；下个月重新开始。每月第一天，检查还会查看刚结束的那个月，所以补报的用量仍会触发提醒。

进度以进度条显示，并附有支出和百分比，出现在以下位置：账户列表的 **本月预算** 列；每个账户的页面，同时列出已发送的提醒；**付款方预算** 下；以及 **管理 → AI 支出** 中实例报表下方的 **本月预算**。公司账户和付款方的预算只有管理员能看到；个人账户的预算只有账户所有者和管理员能看到。在公司账户、付款方或他人账户上设置、修改和移除预算，以及发送的每一次提醒，都会写入[审计日志](audit-log.md#ai-spend-budgets)。

## 智能体通过其服务对象计费 {#agents-billed-through-the-person-they-work-for}

智能体通常以服务账户身份运行，而服务账户没有自己的订阅或计费账户。管理员可以指定它 **服务于** 哪个人：打开 **管理 → 用户**，打开该智能体的账户，在 **服务对象** 区域搜索这个人，然后选择 **保存**。**移除** 可以取消指定（“无：该智能体的用量通过它自己的账户计费”）。

此后，智能体的用量按这个人的用量计费：Specivo 依次在此人带路由的个人账户、记录中指向此人账户的 slug、此人的订阅和公司席位中查找账户，因此付款方、套餐、预算和报表都跟随此人。条目仍然列在智能体名下。

![服务账户的“服务对象”区域](../../assets/img/admin-user-works-for.webp)

- 只有服务账户可以服务于某个人，对象必须是在用的用户，并且不能是它自己。管理员账户只能服务于管理员（参见[管理员智能体跟随其服务对象](../ai-agents/api-keys.md#administrator-agents-follow-their-person)）。
- 设置或清除服务对象，会对智能体的已有条目重新计费。此人的账户或席位之后发生变化时也是如此。
- 如果此人被停用或锁定，新用量和被重新计费的用量会回落到智能体自己的账户。已经计费的条目不会自动移动。
- 智能体由员工付款的用量不会出现在此人的月度[报销申请](#reimbursement-claims)中。
- 这项变更会记录到[审计日志](audit-log.md#agent-sessions-and-hermes-receivers)。通过 API 操作：`PUT /api/v1/admin/users/{id}/works-for/`，请求体为 `{"works_for_id": 12}`，或用 `null` 清除。必须以已登录的管理员身份调用，使用 API 密钥会返回 `403 api_key_not_allowed`。

## 通过 AI 智能体操作 {#with-your-ai-agent}

`specivo_ai_billing_accounts` 工具的功能与上述页面相同，操作对象是智能体所用 API 密钥对应的那个人：

| 操作 | 作用 |
|---|---|
| `list` | 列出公司账户和你的账户。`owner="instance"` 只列出公司账户；管理员可以传入登录名来查看他人的账户。`include_inactive` 会加上已停用的账户。 |
| `create` | 添加账户：`slug`、`name`、`kind`、`payer`，以及可选的 `reimburse_share`（字符串，例如 `"0.5"`）、`route_patterns`、`tool_slugs`、`default_cost_type`。`owner="instance"` 添加公司账户（仅管理员）。 |
| `update` | 修改一个账户（`account_id` 加上要改的字段）。`is_active=true` 重新启用；`""` 清除比例或默认费用类型。 |
| `deactivate` | 停用一个账户。 |

仅限部分项目的密钥会被拒绝。该工具所做的每项变更都以 `ai_billing_accounts_changed` 写入[审计日志](audit-log.md#ai-billing-accounts)。`specivo_ai_subscriptions` 工具会显示每项订阅的计费账户。

`specivo_ai_reimbursement_claims` 工具处理报销申请：`list`（你自己的；管理员可以传入 `user="all"` 或登录名，以及 `status`）、`get`、`create`（`month` 格式为 `YYYY-MM`，可选 `currency` 和 `note`）、`refresh`、`submit`、`withdraw`、`delete` 和 `export`（CSV）；管理员还可以使用 `approve`、`reject`（可选 `reason`）和 `paid`。它需要不受项目限制的密钥。

`specivo_ai_spend_budgets` 工具处理预算：`list`（管理员看到所有预算，其他人看到自己的，每项都带有本月的支出、百分比和已发送的提醒）、`create`（`billing_account` 为 id 或 slug，管理员也可以用 `payer`；`amount` 为字符串，例如 `"500"`；还有 `currency` 和可选的 `thresholds`，例如 `[50, 80, 100]`）、`update`（`budget_id` 加上 `amount`、`currency`、`thresholds` 或 `is_active`）和 `delete`（`budget_id`）。它需要不受项目限制的密钥，所做的每项变更都以 `ai_spend_budgets_changed` 写入审计日志。

## 通过 API 操作 {#through-the-api}

比例是十进制 **字符串**，例如 `"0.5"`，不能用 JSON 数字。

```bash
# A company gateway (administrators)
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://specivo.example.com/api/v1/admin/ai-billing-accounts/ \
  -d '{"slug": "corp-gateway", "name": "Company gateway", "kind": "gateway", "payer": "employer",
       "route_patterns": ["corp-*"], "default_cost_type": "api"}'

# Your own API key, half reimbursed
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://specivo.example.com/api/v1/my/ai-billing-accounts/ \
  -d '{"slug": "my-key", "name": "My API key", "kind": "api_key", "payer": "employee",
       "reimburse_share": "0.5", "default_cost_type": "api"}'
```

| 端点 | 调用方 |
|---|---|
| `GET /api/v1/my/ai-billing-accounts/` (`?include_inactive=true`); `GET /api/v1/my/ai-billing-accounts/{id}/` | 任何已登录的用户：公司账户和自己的账户 |
| `POST /api/v1/my/ai-billing-accounts/`; `PATCH /api/v1/my/ai-billing-accounts/{id}/`; `POST /api/v1/my/ai-billing-accounts/{id}/deactivate/` | 本人，操作自己的账户；需要开启自助管理 |
| `GET /api/v1/admin/ai-billing-accounts/` (`?scope=instance`, `personal` 或 `all`, `?user_id=`); `POST`（用 `owner_user_id` 指定个人账户的所有者）; `GET`, `PATCH /api/v1/admin/ai-billing-accounts/{id}/`; `POST .../{id}/deactivate/` | 管理员 |

响应中的每个账户都列出 `subscription_ids`，即以它为费用表的订阅；每项订阅都有 `billing_account_id`。仅限部分项目的 API 密钥不能使用这些端点。

报销申请有单独的端点。金额是字符串，月份格式为 `YYYY-MM`：

```bash
# Claim March, then submit it
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://specivo.example.com/api/v1/my/ai-reimbursement-claims/ -d '{"month": "2026-03"}'
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://specivo.example.com/api/v1/my/ai-reimbursement-claims/42/submit/
```

| 端点 | 调用方 |
|---|---|
| `GET`, `POST /api/v1/my/ai-reimbursement-claims/`; `GET`, `DELETE /api/v1/my/ai-reimbursement-claims/{id}/`; `POST .../{id}/refresh/`, `.../submit/`, `.../withdraw/`; `GET .../{id}/export/` (CSV) | 本人，操作自己的申请 |
| `GET /api/v1/admin/ai-reimbursement-claims/` (`?status=`, `?user_id=`); `GET .../{id}/`; `POST .../{id}/approve/`, `.../reject/` (`{"reason": "..."}`), `.../paid/`; `GET .../{id}/export/` | 管理员，但不能操作自己的申请（智能体也不能操作其服务对象的申请） |

预算有单独的端点。金额是字符串；响应中的每项预算都带有本月的 `spend`、`percent`、已达到的阈值 `reached` 和已提醒的阈值 `alerted`，部分支出没有汇率时还带有 `unconverted`：

```bash
# The company's whole AI spend (administrators)
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://specivo.example.com/api/v1/admin/ai-spend-budgets/ \
  -d '{"payer": "employer", "amount": "5000", "currency": "USD", "thresholds": [80, 100]}'

# Your own API key
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://specivo.example.com/api/v1/my/ai-spend-budgets/ \
  -d '{"billing_account_id": 12, "amount": "200", "currency": "USD"}'
```

| 端点 | 调用方 |
|---|---|
| `GET`, `POST /api/v1/my/ai-spend-budgets/`; `GET`, `PATCH`, `DELETE /api/v1/my/ai-spend-budgets/{id}/` | 本人，操作自己账户上的预算；修改需要开启自助管理 |
| `GET /api/v1/admin/ai-spend-budgets/`; `POST`（`billing_account_id` 或 `payer`）; `GET`, `PATCH`, `DELETE /api/v1/admin/ai-spend-budgets/{id}/` | 管理员 |

每份申请都列出 `changed_entries`；其中的条目如果已经与申请冻结时不同，会带有 `changed`（`deleted`、`excluded`、`billing` 或 `share`）。
