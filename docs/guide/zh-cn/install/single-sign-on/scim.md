---
description: 通过 SCIM 2.0 让身份提供商自动创建、更新和停用 Specivo 账户与用户组，涵盖 authentik、Microsoft Entra ID 和 Okta 的配置步骤、各操作的效果、现有账户的关联方式及故障排查。
---

# 使用 SCIM 预配 {#provisioning-with-scim}

启用 SCIM（System for Cross-domain Identity Management，2.0 版）后，身份提供商（IdP）会主动把人员和组推送到 Specivo，不必等他们登录：

- **首次登录前账户就已存在**，所以从第一天起就可以把他们加入项目、把工作项（Issue）指派给他们、在评论中提及他们。
- **在 IdP 禁用或删除某人，Specivo 中立即生效**：账户被停用，所有会话结束，所有 API 密钥被关闭。不必等待[会话检查](index.md#the-session-check)或后端通道登出（back-channel logout），而且 API 密钥也在覆盖范围内。
- **组跟随 IdP**：IdP 中的组会成为 Specivo 的[用户组](../../projects/index.md)，成员保持同步。

SCIM 与单点登录（SSO）配合使用，而不是取代它：用户仍然通过登录页上同一提供商的按钮登录。先配置好提供商（参见[单点登录](index.md)），再为它添加 SCIM。

## Specivo 支持的功能 {#what-specivo-supports}

| | |
|---|---|
| 资源 | 用户和组。 |
| 操作 | 两者均支持创建、读取、列出、替换（`PUT`）、更新（`PATCH`）和删除。 |
| 筛选 | `userName eq`、`externalId eq`、`emails[type eq "work"].value eq`（用户），`displayName eq` 和 `externalId eq`（组），`id eq`，可用 `and` 连接。其他筛选条件返回 `400 invalidFilter`。 |
| 分页 | `startIndex` 和 `count`，每页最多 200 条结果（`SCIM_MAX_RESULTS`）。 |
| 不支持 | 批量请求、排序、ETag、密码。IdP 发来的密码会被忽略。 |
| 认证 | 每个提供商一个 Bearer 令牌，在 Specivo 中生成。 |

每个提供商的基础 URL 为 `{APP_URL}/scim/v2/{slug}`，例如 `https://specivo.example.com/scim/v2/entra`（如果配置了隐蔽前缀，前缀位于 `/scim` 之前；提供商页面会显示确切的 URL）。有些 IdP 会先发送发现请求（`/ServiceProviderConfig`、`/ResourceTypes`、`/Schemas`），Specivo 也会应答。

## 在 Specivo 中开启 {#turning-it-on-in-specivo}

1. 打开 **管理 → 单点登录**，进入对应的提供商。如果是新建的提供商，先保存。
2. 在 **预配（SCIM）** 卡片中，复制 **SCIM 基础 URL**。
3. 点击 **生成令牌**。立即复制令牌：它只在这一次显示。和 API 密钥一样，Specivo 只保存它的哈希值。
4. 在 IdP 中填入基础 URL 和令牌（参见下文对应 IdP 的步骤）。
5. 勾选 **接受来自此提供商的预配**。在此之前，所有 SCIM 请求都会被拒绝。

卡片上会显示当前令牌的开头部分、IdP 最近一次发出请求的时间，以及它已预配的用户数和组数。

**轮换令牌** 会替换令牌：旧令牌立即失效，所以要马上在 IdP 中填入新令牌。**吊销令牌** 会删除令牌并关闭预配。已经预配的账户和用户组保持不变。生成令牌、轮换令牌和开启预配都需要管理员登录 Specivo 后操作；使用管理员的 API 密钥可以吊销令牌，但不能创建令牌。

令牌错误或缺失、提供商未开启预配、提供商已关闭（未勾选 **已启用**）、提供商不存在，这几种情况都返回相同的 `401` 响应，因此无法从响应推断出存在哪些提供商。所以关闭提供商会同时停止预配和登录。

## authentik {#authentik}

authentik 通过 SCIM 提供程序预配，该提供程序挂接在你为登录创建的应用上。

1. 在管理界面中打开 **Applications → Providers**，点击 **Create**，选择 **SCIM Provider**。
2. **URL**：填 Specivo 中的 SCIM 基础 URL。**Token**：填 Specivo 中生成的令牌。
3. 在 **Attribute mapping**（属性映射）下，保留 **authentik default SCIM Mapping: User** 和 **authentik default SCIM Mapping: Group**。它们会把用户名作为 `userName` 发送，并发送邮箱、姓名和 `active`。
4. 保持 **Exclude service accounts**（排除服务账户）开启。在 **Group filters**（组筛选）下，选择要发送到 Specivo 的组；一个都不选时，会发送所有组（每个组只包含已预配的成员）。
5. 打开 **Applications → Applications → Specivo**，在 **Backchannel Providers** 下添加新建的提供程序，然后保存。

authentik 预配的是该应用允许访问的用户，也就是在 **Policy / Group / User Bindings** 下绑定到应用的用户、组和策略。没有任何绑定的应用允许所有人访问，于是所有用户都会被预配。如果只想预配部分人员，可以给应用绑定一个组（这同时也限制了谁能登录）；也可以给 SCIM 提供程序单独建一个应用，绑定到要预配的组，并把提供程序作为后端通道提供程序添加到这个应用上。

用户或组发生变更时，authentik 会执行预配，并按计划定期执行全量同步。要立即启动一次同步，打开 SCIM 提供程序并点击 **Run sync again**。同步结果以及 Specivo 返回的错误都显示在那里，也可以在 **Events → Logs** 下查看。

## Microsoft Entra ID {#microsoft-entra-id}

Entra ID 从应用注册对应的企业应用程序执行预配。

1. 打开 **Microsoft Entra admin center → Enterprise applications → Specivo → Provisioning**。点击 **Get started**（或 **New configuration**），把 **Provisioning Mode** 设为 **Automatic**。
2. **Tenant URL**：填 Specivo 中的 SCIM 基础 URL。**Secret Token**：填 Specivo 中生成的令牌。点击 **Test Connection**。
3. 在 **Mappings** 下打开 **Provision Microsoft Entra ID Users**，检查以下属性：

    | Specivo（SCIM）属性 | Entra ID 属性 |
    |---|---|
    | `userName` | `userPrincipalName`（默认值） |
    | `emails[type eq "work"].value` | `mail` |
    | `active` | `Switch([IsSoftDeleted], , "False", "True", "True", "False")`（默认值） |
    | `displayName` | `displayName` |
    | `externalId` | `objectId`（默认值是 `mailNickname`，需要修改，见下文） |
    | `preferredLanguage` | `preferredLanguage`（可选） |

    默认列表中的其他属性（职务、地址、电话号码、企业扩展）会被接受并忽略。每个 Specivo 账户都需要邮箱地址，所以 `mail` 为空的用户会被拒绝（参见[没有邮箱的用户](#users-without-a-mailbox)）。
4. 如果要预配组，保持 **Provision Microsoft Entra ID Groups** 启用。只有分配给该应用的组，以及组内同样已分配的成员，才会被发送。
5. 在 **Settings** 下，把 **Scope** 设为 **Sync only assigned users and groups**，在 **Users and groups** 下分配用户和组，再把 **Provisioning Status** 设为 **On**。

Entra ID 大约每 40 分钟运行一个周期。要测试单个用户，使用 **Provision on demand**。在 Entra 中禁用某人（或取消对他的分配），下一个周期会发送值为 false 的 `active`；删除某人，则要等软删除期结束，大约 30 天后才发送删除请求。

Entra 的邮箱声明（claim）从不经过验证。所以为了让首次登录能匹配上，要把 `externalId` 映射到 `objectId`（第 3 步），并在 Specivo 提供商页面的 **声明（Claims）** 下把 **SCIM externalId 声明** 设为 `oid`。这样 Specivo 就按对象 ID 查找已预配的账户，参见[预配后的登录](#signing-in-after-provisioning)。

### 没有邮箱的用户 {#users-without-a-mailbox}

只有拥有 Exchange 邮箱（或手动设置了邮箱）的用户，Entra ID 才会填写 `mail`。对于 `mail` 为空的用户，它在请求中不带 `emails`，Specivo 则返回 `400 invalidValue`：“A user needs an email address”（用户需要邮箱地址）。预配日志会把该用户显示为失败。可以用下面任一方式给这些用户提供地址：

- **在用户上设置 `mail`**：在 Entra 中操作（**Users → 该用户 → Edit properties → Contact information → Email**）。这个地址确实能收信时，这是最好的办法。
- **回退到用户主体名称（UPN）**：在第 3 步的属性映射中编辑 `emails[type eq "work"].value` 这一行，把 **Mapping type** 设为 **Expression**，表达式设为 `Coalesce([mail], [userPrincipalName])`。有邮箱的用户照旧发送 `mail`，其余用户发送 UPN。只有当 UPN 是你邮件域名下的真实地址时才这样做：Specivo 会向该地址发送通知和密码重置链接，而 `@your-tenant.onmicrosoft.com` 形式的 UPN 通常什么也收不到。如果提供商设置了 **允许的邮箱域名**，UPN 的域名必须在列表中。

保存映射后，用 **Provision on demand** 测试一个用户，或者等待下一个周期。

## Okta {#okta}

Okta 从你为登录创建的应用集成执行预配。

1. 打开该应用，进入 **General → App Settings → Edit**，勾选 **Enable SCIM provisioning** 并保存。
2. 在新出现的 **Provisioning** 选项卡中，点击 **Integration** 下的 **Edit**：
    - **SCIM connector base URL**：填 Specivo 中的 SCIM 基础 URL。
    - **Unique identifier field for users**：`userName`。
    - **Supported provisioning actions**：**Push New Users**、**Push Profile Updates** 和 **Push Groups**。
    - **Authentication Mode**：**HTTP Header**，把 Specivo 中生成的令牌填为 **Bearer** 令牌。
   点击 **Test Connector Configuration**，然后点击 **Save**。
3. 在 **Provisioning → To App** 下，启用 **Create Users**、**Update User Attributes** 和 **Deactivate Users**。
4. 在 **Assignments** 下分配人员。如果要预配组，在 **Push Groups** 下添加。

取消分配或停用某个用户时，Okta 会停用该用户（`active` 为 false）；它不会通过 SCIM 删除用户。

## Keycloak 和其他提供商 {#keycloak-and-other-providers}

Keycloak 没有内置的 SCIM 客户端，请改用[会话检查和后端通道登出](index.md#offboarding-people)。其他支持 SCIM 2.0 的 IdP 用法相同：把基础 URL 交给它，并把令牌作为 Bearer 令牌填入。

## IdP 的各项操作在 Specivo 中的效果 {#what-each-idp-action-does-in-specivo}

| 在 IdP 中 | 在 Specivo 中 |
|---|---|
| 创建用户 | 创建一个 Specivo 账户：`userName` 成为登录名（见下文）；由于 IdP 为邮箱担保，邮箱标记为已验证；账户没有密码。如果使用该邮箱的账户已经存在，则改为关联该账户，参见[现有账户](#existing-accounts)。 |
| 修改用户 | 邮箱、显示名称、语言和时区随之更新。`userName` 变更后，如果新登录名未被占用，登录名也随之更新。 |
| 禁用用户（`active` 为 false） | 账户立即停用，效果与用户管理页面上的 **停用账户** 完全相同：所有会话结束，所有 API 密钥被关闭。 |
| 重新启用用户（`active` 为 true） | 如果账户是由 SCIM 停用的，则恢复为活跃状态。API 密钥保持关闭：由本人重新开启或创建新密钥。在 Specivo 中停用的账户（由管理员停用，或因登录被拒绝而停用）保持停用，直到管理员重新激活。 |
| 删除用户 | 账户按上述方式停用，从该提供商管理的用户组中移除，并且对 IdP 不再可见。账户不会被删除，所以工作项、评论和历史记录仍保留作者。如果 IdP 之后再次创建同一个人，原来的账户会恢复。 |
| 创建组 | 创建一个同名的 Specivo 用户组。在 **管理 → 用户组** 或项目的成员页面为它分配项目角色。 |
| 修改组成员 | 相应人员被加入 Specivo 用户组或从中移除。 |
| 重命名组 | Specivo 用户组随之重命名。 |
| 删除组 | Specivo 用户组被删除，组内成员关系以及它拥有的项目成员身份一并删除。 |

无论 IdP 发送什么，SCIM 都不会设置密码、管理员权限或服务账户标记。要把某人设为管理员，在 Specivo 中操作，或者使用[单点登录](index.md#groups-and-roles)的管理员组。

**SCIM 绝不会停用或删除管理员和服务账户，也不会更改它们的邮箱地址**。这一点对预配之后才在 Specivo 中成为管理员（或服务账户）的账户很重要。如果 IdP 禁用、删除这样的账户或更改其邮箱，Specivo 会返回 `400` 并说明原因，同时记录这次拒绝（`scim_request_refused`）；IdP 会把它显示为预配错误。先在 Specivo 中移除管理员权限，或者直接在 Specivo 中停用该账户。其他属性（显示名称、语言、时区、组成员关系）仍然跟随 IdP。

### 登录名 {#logins}

登录名由 `userName` 生成，规则与单点登录生成登录名相同：转为小写，只保留字母、数字、`_` 和 `-`；如果是邮箱地址，只取 `@` 之前的部分。`Alice.Smith@example.com` 会变成 `alice-smith`。如果邮箱形式的 `userName` 生成的登录名已被其他账户占用，新账户的登录名为 `alice-smith-2`。以 `$` 开头的 `userName` 会被拒绝：这类登录名属于系统账户。

### 现有账户 {#existing-accounts}

多数实例在开启 SCIM 时已经有账户了。IdP 创建用户时，如果使用相同邮箱地址的账户已经存在（ASCII 字母不区分大小写；Unicode 域名与其 IDNA `xn--` 形式视为相同），Specivo 会关联该账户，而不是再创建一个。但前提是提供商的 **现有账户** 设置为 **通过已验证的邮箱自动关联（管理员除外）**。登录时能否关联现有账户也由这个选项决定（[关联现有账户](index.md#linking-an-existing-account)）；如果保持默认值，IdP 会收到 `409 uniqueness`，需要你手动关联或重命名账户。关联后，原有的登录名和密码保留，个人资料从此跟随 IdP。在 Specivo 中已停用的账户被关联后仍保持停用。

SCIM 绝不会更改设有 Specivo 密码的账户的邮箱地址：IdP 会收到 `400 mutability`。密码重置邮件发往账户的邮箱，改动邮箱就等于把密码交给 IdP 指定的任何人。请在 Specivo 中修改邮箱，或者先移除密码。只通过 IdP 登录的账户会跟随 IdP 的邮箱变更。

如果提供商设置了 **允许的邮箱域名**，SCIM 同样遵守：创建或更新用户时，邮箱不在这些域名内的会收到 `400 invalidValue`。

以下账户**绝不会**被关联，IdP 会收到 `409 uniqueness`：

- 管理员
- 服务账户
- 系统账户（登录名以 `$` 开头）
- 已由其他提供商的 SCIM 预配，或已由本提供商以另一个 `userName` 预配

邮箱地址**从未验证**（或仍在等待验证）的现有账户也会被关联，但账户上的一切都不被信任：当初用这个地址注册的人，未必就是 IdP 预配的那个人。在把它标记为已验证之前，Specivo 会移除其密码、结束其会话、关闭其 API 密钥、删除待处理的密码重置链接，并断开其单点登录身份。审计日志把这一操作记录为 `scim_user_created`，动作为 `adopted_unverified`。之后此人通过 IdP 登录。邮箱已验证的账户则保留密码、会话和密钥。

如果 `userName` 本身就是合法的登录名（是 `alice`，而不是 `alice@example.com`），并且已有账户使用该登录名，那么该账户的邮箱也必须与用户的邮箱一致：登录名相同而邮箱不同的账户不会被关联，而是返回 `409 uniqueness`，因为登录名相同并不能说明是同一个人。这类情况需要手动处理：修改 Specivo 账户的邮箱或登录名；如果该账户应当由 IdP 管理，则移除其管理员标记。

一个用户或一个组最多只属于一个提供商的 SCIM。如果组名已被任何 Specivo 用户组使用，同样返回 `409 uniqueness`：IdP 绝不会接管现有的用户组及其拥有的项目角色。把两者之一重命名即可。

### 预配后的登录 {#signing-in-after-provisioning}

已预配的人员首次通过同一提供商登录时，只要满足以下条件之一，Specivo 就会把其 IdP 身份连接到已预配的账户（不管提供商登录策略中 **现有账户** 如何设置）：

- **令牌中的邮箱**，规则与自动关联相同：提供商被信任能够验证邮箱地址（**此提供商确实会验证邮箱地址**），并且令牌中带有 `email_verified: true`；
- **SCIM 的 `externalId`**，前提是你在 **声明（Claims）** 下把 **SCIM externalId 声明** 设为某个声明，并且 IdP 保证该声明的值与它通过 SCIM 发送的 `externalId` 相等。此项默认关闭。对于 Microsoft Entra ID，把 `externalId` 映射到 `objectId`，并把该声明设为 `oid`。

**仅凭用户名绝不会连接账户**。如果用户名声明（默认为 `preferred_username`，除非你修改了 **用户名声明**）与某个已预配人员的 SCIM `userName` 相同，但令牌中没有受信任且已验证的邮箱，或者邮箱是另一个，登录会被拒绝并返回 `sso_account_not_provisioned`，同时写入日志（`sso.account.scim_link_refused`）。这时即使开启了 **首次登录时创建账户**，Specivo 也不会创建第二个账户。否则，能在 IdP 自行选择用户名的人（或不发送邮箱的 IdP）就可能进入别人的账户。

所以，在用户登录之前，先配置好这两种匹配方式之一：IdP 确实验证邮箱时使用受信任的邮箱（Okta、Google、邮箱已验证的 Keycloak）；否则使用 externalId 声明（Entra ID，其邮箱从不经过验证）。authentik 的默认映射发送 `email_verified: false`；只有当 authentik 确实验证邮箱地址时，才把它改为发送 `true`，然后开启信任设置。

由其他提供商预配的账户绝不会被连接，**通过已验证的邮箱自动关联** 也不行。预配之后才在 Specivo 中成为管理员的账户同样不会自动连接；请在此人的个人资料中连接。

## 组：使用 SCIM 还是组声明 {#groups-scim-or-the-groups-claim}

开启预配后，提供商的 **每次登录时根据下方映射更新 Specivo 用户组成员关系** 设置会被跳过：成员关系由 IdP 通过 SCIM 管理，否则登录令牌中的组声明会在每次登录时撤销 SCIM 所做的更改。提供商页面在该设置下方有相应提示。**必需的组** 和管理员组仍然使用组声明。

管理员手动加入 SCIM 用户组的成员会保留；SCIM 只添加和移除由它自己建立的成员关系。只有由同一提供商预配的人员才能成为用户组的 SCIM 成员。

## 限制 {#limits}

| 设置 | 默认值 | 含义 |
|---|---|---|
| `SCIM_RATE_LIMIT_PER_MINUTE` | `600` | 每个提供商每分钟的请求数。超出后返回 `429` 并带 `Retry-After`；IdP 会重试。 |
| `SCIM_UNAUTHENTICATED_RATE_LIMIT_PER_MINUTE` | `30` | 令牌错误的请求数，按客户端地址计。这些请求不会占用提供商自身的配额。 |
| `SCIM_MAX_BODY_BYTES` | `1048576` | 请求体的最大字节数。超出的请求返回 `413`。 |
| `SCIM_MAX_RESULTS` | `200` | 单次列表响应最多包含的资源数。 |

每次 SCIM 变更都会写入日志（`specivo.scim`），并记录到[安全审计日志](../audit-log.md)中，事件为 `scim_user_created`、`scim_user_updated`、`scim_user_deprovisioned`、`scim_group_created`、`scim_group_updated`、`scim_group_deleted` 或 `scim_request_refused`，来源为该提供商。停用操作还会记录为 `user_deprovisioned`，原因为 `scim_deprovision`。令牌变更记录为 `scim_config_changed`。

## 故障排查 {#troubleshooting}

| 现象 | 检查 |
|---|---|
| 每个请求都返回 `401`，IdP 的连接测试也一样 | 提供商已关闭；Specivo 中没有勾选预配；令牌已被轮换或吊销；或者 IdP 没有用 `Authorization: Bearer` 的方式发送令牌。基础 URL 中的 slug 必须是该提供商的 slug。 |
| 原本正常，后来返回 `401` | 有人轮换或吊销了令牌。生成新令牌并填入 IdP。 |
| 创建用户时返回 `409 uniqueness` | `userName` 已存在；邮箱属于绝不会被关联的账户（管理员、服务账户、其他提供商的账户）；或者有账户使用该登录名但邮箱不同。参见[现有账户](#existing-accounts)。 |
| 创建组时返回 `409 uniqueness` | 已存在同名的 Specivo 用户组。把其中一个重命名。 |
| `400 invalidValue`：“A user needs an email address” | 用户在 IdP 中没有邮箱，或者缺少邮箱映射。Entra ID：映射 `mail`；没有邮箱的用户参见[没有邮箱的用户](#users-without-a-mailbox)。 |
| `400 invalidValue`：“Members must be users provisioned by this identity provider” | 组内有（尚）未预配的成员。先预配他们，或者把他们分配给应用。 |
| `400`：“This account is an administrator in Specivo” | IdP 试图禁用、删除管理员（或服务账户），或更改其邮箱。先在 Specivo 中移除管理员权限。 |
| IdP 已启用用户，但用户仍处于停用状态 | 账户是在 Specivo 中停用的，不是通过 SCIM 停用的。在 **管理 → 用户** 下重新激活。 |
| `400 invalidFilter` | IdP 发送了 Specivo 不支持的筛选条件。检查其属性映射中的匹配属性：必须是 `userName`、`externalId` 或工作邮箱。 |
| 人员已预配，但登录时提示 `sso_account_not_provisioned` | 受信任且已验证的邮箱和 externalId 声明都没有匹配上；仅用户名匹配是不够的。如果提供商确实验证邮箱，开启 **此提供商确实会验证邮箱地址**；否则设置 **SCIM externalId 声明**（Entra ID：`oid`，并把 `externalId` 映射到 `objectId`）。日志行 `sso.account.scim_link_refused` 会给出原因。 |
| 令牌中的组成员关系不再生效 | 开启预配后属于预期行为，参见[组：使用 SCIM 还是组声明](#groups-scim-or-the-groups-claim)。 |
| `429` | IdP 每分钟发送的请求数超过了 `SCIM_RATE_LIMIT_PER_MINUTE`。它会自行重试；首次同步量大时可以调高限制。 |
