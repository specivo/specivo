---
description: 在 Specivo 中用 AI 计费账户记录 AI 使用通过什么渠道付费（公司网关、公司套餐、个人订阅或 API 密钥）、由雇主还是员工付款，以及雇主报销的比例。
---

# AI 计费账户 {#ai-billing-accounts}

**计费账户** 说明 AI 使用是通过什么渠道付费的，以及 **付款方** 是雇主还是员工。它与费用类型并列：费用类型说明这些使用如何计价（按 token、按订阅、本地或免费）。常见的账户有：

| 类型 | 示例 | 通常的付款方 |
|---|---|---|
| 网关 | 公司的 LiteLLM 代理或其他 API 网关 | 雇主 |
| 订阅 | 公司套餐，或你自己的 Claude Max、ChatGPT Plus | 雇主或员工 |
| API 密钥 | 你自己用于工作的按 token 付费密钥 | 员工 |
| 本地模型 | 运行在你自己机器上的模型 | 两者皆可 |

账户分为两种：

- **公司账户**（实例账户）不属于任何人。由管理员管理，所有人可见，因此每个人都可以在自己上报工具的配置里指定某个公司账户。
- **个人账户** 属于某一个人，只有本人和管理员可见。你添加的每个 [AI 订阅](ai-subscriptions.md)都会得到一个类型为 *订阅* 的个人账户，它就是该订阅的费用表。

账户永远不会被删除，只能停用：已经通过它付费的使用仍然指向它，新的使用则不再匹配到它。

## 谁可以查看和修改 {#who-sees-and-changes-them}

| | 可查看 | 可添加、修改、停用 |
|---|---|---|
| 所有人 | 公司账户，以及自己的账户 | 自己的账户，前提是[自助管理](ai-subscriptions.md#who-sees-and-changes-them)已开启（默认开启） |
| 管理员 | 所有账户 | 所有账户 |

服务账户不拥有计费账户。这里的自助管理与订阅的自助管理是同一个开关。

## 字段 {#fields}

| 字段 | 含义 |
|---|---|
| 名称 | 显示给用户看的名字。 |
| Slug | 上报工具通过 `billing_account` 发送、用来指定账户的标识，例如 `corp-gateway`。只能包含小写字母、数字、点、短横线和下划线；在公司账户之间唯一，在每个人自己的账户之间也唯一。 |
| 类型 | 网关、订阅、API 密钥或本地模型。 |
| 付款方 | 雇主或员工。 |
| 报销比例 | 取值 0 到 1，仅用于员工付款的账户：雇主报销的支出比例，例如 `0.5` 表示一半。 |
| 默认费用类型 | 记录没有指明费用类型时，通过该账户的使用如何计价：API、订阅、本地或免费。网关通常是 *API*。 |
| 路由模式 | 工具上报的后端名称（即路由，例如网关在 OpenCode 或 Codex 中配置时使用的提供商 id）。路由与其中任一模式匹配的使用，都通过该账户付费。`*` 匹配任意文本；不区分大小写。 |
| 覆盖的工具 | 该账户按路由接收哪些工具的使用。一个都不勾选表示覆盖所有工具。 |

## 使用如何匹配到账户 {#how-usage-finds-its-account}

记录使用时，Specivo 按以下顺序选择账户，命中第一个即停止：

1. 有人手动为该条目设置的账户（或只设置付款方、不设账户），可以在[条目的编辑表单](../projects/ai-usage.md#correct-who-paid)中设置，也可以用 `specivo_ai_usage` 或通过 API 设置。在有人把它改回自动之前，该设置一直保留。
2. 记录中用 slug 指定的账户：先找你自己的账户，再找公司账户。
3. 路由模式与路由匹配、且覆盖该工具的公司账户。
4. 以同样方式匹配的你自己的账户。
5. 覆盖该工具的订阅，前提是记录没有要求费用类型，或要求的是 *subscription*。
6. 项目的[默认付款方](../projects/index.md#who-pays-for-ai-usage)，不关联账户。

账户的付款方就是该条目的付款方。以上都没有命中时，付款方为 *未知*。

创建带路由模式的账户，或者修改账户的付款方、路由模式、工具、默认费用类型或启用状态时，这些变更会应用到受影响的已记录使用上；其中费用类型发生变化的，会重新计价。

## 公司账户 {#company-accounts}

打开 **管理 → AI 计费账户**。填写 **添加公司账户** 下方的表单，然后点击 **添加账户**。如果是网关，在 **路由模式** 中列出网关用户的工具上报的路由名称，在 **付款方** 中选择 **雇主**，并把默认费用类型设为 **API（按 token 付费）**。点击账户上的 **编辑** 可以修改或停用它。管理员还可以从 **管理 → AI 订阅**（**计费账户** 列）打开某个人的账户并修改。

![管理中的 AI 计费账户页面](../../assets/img/admin-ai-billing-accounts.webp)

## 配置公司网关 {#set-up-a-company-gateway}

公司网关是由公司付费的 API 代理，例如一台 LiteLLM 服务器。只需一个公司账户，所有人经过网关的使用就都由雇主付款，大家不必为此配置任何上报规则。下面的示例中，网关地址为 `https://llm.corp.example.com`。

**1. 让工具指向网关**。每个工具会把自己使用的后端作为 **路由** 上报：

| 工具 | 配置 | 上报的路由 |
|---|---|---|
| Claude Code | `ANTHROPIC_BASE_URL=https://llm.corp.example.com`（网关的密钥放在 `ANTHROPIC_AUTH_TOKEN` 中），在 shell 中设置，或写在 `~/.claude/settings.json` 的 `env` 块里 | 主机名 `llm.corp.example.com` |
| Codex | `~/.codex/config.toml` 中的一个提供商，用 `model_provider` 选定（见下文） | 提供商的 id `corp` |
| OpenCode | `opencode.json` 中的一个自定义提供商（见下文） | 提供商的 id `corp` |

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

路由只决定谁付款。Specivo 仍然按模型为使用计价，采用模型所有者的官方定价（[AI 模型价格](ai-model-prices.md)）。

**2. 添加公司账户**。按上文的方法添加，在 **路由模式** 中列出表格里的每个路由，这里是 `corp` 和 `llm.corp.example.com`。**覆盖的工具** 留空，表示覆盖所有工具。

**3. 上报使用**。大家需要安装 0.4.0 或更高版本的 [AI 使用上报工具](https://github.com/specivo/ai-usage-reporter)。使用 Claude Code 时，运行 `ai-usage hooks install --tool claude-code`。这个钩子会记录每个会话的网关主机名，Claude Code 自己不记录这一信息。没有钩子时，上报工具只有在 URL 写在设置文件里时才能看到它，并且会把当前的值也用于更早的会话。只在 shell 中设置的 URL 则看不到。

**4. 检查结果**。`ai-usage show-payload` 会打印下一次推送将发送的记录，其中的 `route` 应为 `corp` 或 `llm.corp.example.com`。推送之后，条目的编辑表单会显示 **付款方** 为雇主，并显示网关账户。按 **计费账户** 分组的[支出报表](../projects/ai-spend-reports.md#who-paid)会显示网关的合计。添加账户时，路由匹配的已记录使用也会归到该账户下。

个人的上报规则可能会造成干扰。记录中指明的费用类型优先于账户的默认费用类型。因此，只指定工具的规则（例如 `tool = "codex"` 加 `cost_type = "subscription"`）也会作用于经过网关的使用。这些使用仍然归到网关账户，但会按“已由套餐覆盖”来计价，于是网关的支出显示为零。这类规则应同时指定路由，或者排在网关规则之后（参见上报工具文档中的[费用规则](https://github.com/specivo/ai-usage-reporter/blob/main/docs/index.md#costs)）。

## 你自己的账户 {#your-own-accounts}

从用户菜单或[个人资料](../getting-started/your-profile.md)打开 **我的 AI 计费账户**。页面列出你自己的账户，下方是可以在上报工具配置中指定的公司账户。用 **添加账户** 添加你用于工作的个人 API 密钥；如果雇主会报销其中一部分，设置 **报销比例**。**我的 AI 订阅** 会为每个订阅显示指向其账户的链接，你可以在账户中设置该订阅的报销比例。

![我的 AI 计费账户](../../assets/img/my-ai-billing-accounts.webp)

## 报销申请 {#reimbursement-claims}

你自己付费的使用，如果经过你某个设置了报销比例的账户，并且所在项目的 AI 默认付款方为 *雇主*（即公司的工作），就属于 **可报销**。每个这样的条目，金额为报销比例乘以席位费用（该条目在你当月订阅费中所占的部分）与按 token 付费支出之和。你自己项目中的使用永远不可报销。

一个月结束后，就可以申请报销：

1. 从用户菜单或[个人资料](../getting-started/your-profile.md)打开 **AI 报销申请**，选择月份，然后选择 **创建申请**。申请初始为草稿，以实例的报表币种计，并列出它涵盖的每个条目。
2. 核对条目。**刷新数据** 会把该月当前的数字更新到草稿中，例如有使用补报或价格被更正之后。
3. 选择 **提交审批**。管理员会收到邮件。从这时起，申请中的金额不再变化。**撤回** 可以把已提交的申请退回草稿。
4. 管理员打开 **管理 → AI 报销申请**，然后选择 **批准** 或 **驳回**（可以填写理由，你能看到）。款项支付后，管理员选择 **标记为已付款**。每次处理你都会收到邮件。任何人都不能处理自己的申请，管理员也不例外；管理员智能体也不能处理它所服务的人的申请。

每个月只能有一份申请。被驳回的申请是最终状态：你可以删除它，然后重新申请该月的报销。**导出 CSV** 会下载一份申请，每个条目一行，外加合计，方便录入你的报销系统。

申请会保留创建时的数字。之后如果它涵盖的条目被编辑、重新计价、移到其他账户或项目、被排除或删除，或者账户的报销比例发生变化，申请本身不会改变，而是被标记为 *已变更*，并标出受影响的条目。管理员可以批准原先申请的金额，也可以驳回，让你重新申请该月的报销。你提交之后才上报的该月使用不会加入申请。

提交、撤回、批准、驳回、付款和导出申请都会写入[审计日志](audit-log.md#ai-reimbursement-claims)。

## 预算与提醒 {#budgets-and-alerts}

**月度预算** 为一个自然月（按 UTC）内的 AI 使用费用设定上限，当月支出达到预算的一定比例时发送邮件。一项预算覆盖以下对象之一：

- **一个公司账户**，例如公司网关或公司套餐。管理员在 **管理 → AI 计费账户** 下该账户的页面上设置。
- **某个付款方支付的全部费用**：*雇主合计* 是公司承担的全部 AI 支出，所有账户和项目加在一起；*员工合计* 是大家自己支付的全部费用。管理员在同一页面的 **付款方预算** 下设置。
- **你自己的某个账户**。你在 **我的 AI 计费账户** 下该账户的页面上设置（前提是 AI 订阅自助管理已开启），管理员也可以替你设置。

每项预算有金额和币种，还有 **提醒阈值**：支出达到预算的这些百分比时发送邮件，默认为 *80, 100*，可以修改（最多 5 个，取值 1 到 1000，例如 *150* 表示支出超出预算一半时提醒）。关闭 **发送提醒** 后，预算及其进度仍然保留，但不再发邮件。

这里的支出就是[支出报表](../projects/ai-spend-reports.md)统计的当月至今的数字：按 token 付费的支出加上席位费用，即订阅费中由使用分摊的部分（对于公司套餐，还包括无人占用的席位的费用）。每笔金额按其当天的汇率换算为预算币种；暂时没有汇率的支出不计入，预算上会注明这一点。

Specivo 每小时检查一次预算。检查读取的是使用量的每日汇总，Specivo 会在写入使用记录时同步更新它（参见 [大型实例](../projects/ai-spend-reports.md#large-instances)），因此无论有多少条记录，检查都只需片刻。当月支出达到某个阈值时，所有在用的管理员都会收到邮件，个人账户的所有者也会收到，邮件使用各自的语言。**每个阈值每月只发一封邮件**：之后的检查以及调高金额都不会再次发送；下个月重新开始。每月第一天，检查还会查看刚结束的那个月，因此补报的使用仍然会触发提醒。

进度以进度条显示，并附支出和百分比，出现在以下位置：账户列表的 **本月预算** 列；每个账户的页面，同时列出已发送的提醒；**付款方预算** 下；以及 **管理 → AI 支出** 中实例报表下方的 **本月预算** 下。公司账户和付款方的预算只有管理员可见；个人账户的预算只有所有者和管理员可见。设置、修改和移除公司账户、付款方或他人账户上的预算，以及发送的每次提醒，都会写入[审计日志](audit-log.md#ai-spend-budgets)。

## 智能体通过其服务的人计费 {#agents-billed-through-the-person-they-work-for}

AI 智能体（AI agent）通常以服务账户的身份运行，而服务账户没有自己的订阅或计费账户。管理员可以指定它的 **服务对象**：打开 **管理 → 用户**，打开该智能体的账户，在 **服务对象** 区域搜索对应的人，然后选择 **保存**。**移除** 可以取消这一设置（“无：该智能体的使用通过它自己的账户计费”）。

此后，智能体的使用按这个人的使用来计费：Specivo 会在这个人带路由的个人账户、记录中用 slug 指定的这个人的账户、这个人的订阅和公司席位中查找账户，因此付款方、套餐、预算和报表都跟随这个人。条目仍然列在智能体名下。

![服务账户的服务对象区域](../../assets/img/admin-user-works-for.webp)

- 只有服务账户可以设置服务对象，对象必须是在用的人，且不能是它自己。管理员账户只能为管理员工作（参见[管理员智能体跟随其服务对象](../ai-agents/api-keys.md#administrator-agents-follow-their-person)）。
- 设置或清除服务对象时，智能体已有的条目会重新计费。之后这个人的账户或席位发生变化时也是如此。
- 如果这个人被停用或锁定，新的使用以及重新计费的使用会回退到智能体自己的账户。已经计费的条目不会自动迁移。
- 智能体由员工付款的使用不会出现在这个人的月度[报销申请](#reimbursement-claims)中。
- 这项变更会记录在[审计日志](audit-log.md#agent-sessions-and-hermes-receivers)中。通过 API 设置：`PUT /api/v1/admin/users/{id}/works-for/`，请求体为 `{"works_for_id": 12}`，传 `null` 则清除；必须以已登录的管理员身份调用：API 密钥会得到 `403 api_key_not_allowed`。

## 通过 AI 智能体操作 {#with-your-ai-agent}

`specivo_ai_billing_accounts` 工具的功能与页面一致，操作对象是智能体所用 API 密钥对应的人：

| 操作 | 作用 |
|---|---|
| `list` | 列出公司账户和你自己的账户。`owner="instance"` 只列出公司账户；管理员可以传入登录名来查看他人的账户。`include_inactive` 会包含已停用的账户。 |
| `create` | 添加账户：`slug`、`name`、`kind`、`payer`，以及可选的 `reimburse_share`（字符串，例如 `"0.5"`）、`route_patterns`、`tool_slugs`、`default_cost_type`。`owner="instance"` 添加公司账户（仅管理员）。 |
| `update` | 修改一个账户（`account_id` 加上要改的字段）。`is_active=true` 重新启用账户；`""` 清除报销比例或默认费用类型。 |
| `deactivate` | 停用一个账户。 |

仅限部分项目的密钥会被拒绝。该工具所做的每次变更都会以 `ai_billing_accounts_changed` 写入[审计日志](audit-log.md#ai-billing-accounts)。`specivo_ai_subscriptions` 工具会显示每个订阅的计费账户。

`specivo_ai_reimbursement_claims` 工具用于处理报销申请：`list`（你自己的申请；管理员可以传 `user="all"` 或登录名，以及 `status`）、`get`、`create`（`month` 格式为 `YYYY-MM`，可选 `currency` 和 `note`）、`refresh`、`submit`、`withdraw`、`delete` 和 `export`（CSV）；管理员还可以使用 `approve`、`reject`（可选 `reason`）和 `paid`。它需要不受项目限制的密钥。

`specivo_ai_spend_budgets` 工具用于处理预算：`list`（管理员看到所有预算，其他人看到自己的，每项都带本月支出、百分比和已发送的提醒）、`create`（`billing_account` 为 id 或 slug，管理员也可以用 `payer`；`amount` 为字符串，例如 `"500"`；还有 `currency` 和可选的 `thresholds`，例如 `[50, 80, 100]`）、`update`（`budget_id` 加上 `amount`、`currency`、`thresholds` 或 `is_active`）和 `delete`（`budget_id`）。它需要不受项目限制的密钥，所做的每次变更都会以 `ai_spend_budgets_changed` 写入审计日志。

## 通过 API 操作 {#through-the-api}

报销比例是十进制 **字符串**，例如 `"0.5"`，不能是 JSON 数字。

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

| 端点 | 适用对象 |
|---|---|
| `GET /api/v1/my/ai-billing-accounts/` (`?include_inactive=true`)；`GET /api/v1/my/ai-billing-accounts/{id}/` | 任何已登录的人：公司账户和自己的账户 |
| `POST /api/v1/my/ai-billing-accounts/`；`PATCH /api/v1/my/ai-billing-accounts/{id}/`；`POST /api/v1/my/ai-billing-accounts/{id}/deactivate/` | 本人，操作自己的账户；需要开启自助管理 |
| `GET /api/v1/admin/ai-billing-accounts/`（`?scope=instance`、`personal` 或 `all`，`?user_id=`）；`POST`（用 `owner_user_id` 创建某个人的账户）；`GET`、`PATCH /api/v1/admin/ai-billing-accounts/{id}/`；`POST .../{id}/deactivate/` | 管理员 |

响应中的每个账户都会列出 `subscription_ids`，即以它作为费用表的订阅；每个订阅都有一个 `billing_account_id`。仅限部分项目的 API 密钥不能使用这些端点。

报销申请有自己的端点。金额为字符串，月份格式为 `YYYY-MM`：

```bash
# Claim March, then submit it
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://specivo.example.com/api/v1/my/ai-reimbursement-claims/ -d '{"month": "2026-03"}'
curl -X POST -H "Authorization: Bearer $TOKEN" \
  https://specivo.example.com/api/v1/my/ai-reimbursement-claims/42/submit/
```

| 端点 | 适用对象 |
|---|---|
| `GET`、`POST /api/v1/my/ai-reimbursement-claims/`；`GET`、`DELETE /api/v1/my/ai-reimbursement-claims/{id}/`；`POST .../{id}/refresh/`、`.../submit/`、`.../withdraw/`；`GET .../{id}/export/`（CSV） | 本人，操作自己的申请 |
| `GET /api/v1/admin/ai-reimbursement-claims/`（`?status=`、`?user_id=`）；`GET .../{id}/`；`POST .../{id}/approve/`、`.../reject/`（`{"reason": "..."}`）、`.../paid/`；`GET .../{id}/export/` | 管理员，但不能操作自己的申请（智能体也不能操作其所服务的人的申请） |

预算有自己的端点。金额为字符串；响应中的每项预算都带有本月的 `spend`、`percent`、已达到的阈值 `reached` 和已提醒的阈值 `alerted`，部分支出没有汇率时还带有 `unconverted`：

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

| 端点 | 适用对象 |
|---|---|
| `GET`、`POST /api/v1/my/ai-spend-budgets/`；`GET`、`PATCH`、`DELETE /api/v1/my/ai-spend-budgets/{id}/` | 本人，操作自己账户上的预算；修改需要开启自助管理 |
| `GET /api/v1/admin/ai-spend-budgets/`；`POST`（`billing_account_id` 或 `payer`）；`GET`、`PATCH`、`DELETE /api/v1/admin/ai-spend-budgets/{id}/` | 管理员 |

每份申请都会列出 `changed_entries`；其中的条目如果已与申请冻结时不同，会带有 `changed`（`deleted`、`excluded`、`billing` 或 `share`）。
