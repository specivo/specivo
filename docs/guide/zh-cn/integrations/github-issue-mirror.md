---
description: "为 GitHub 仓库中的每个新 Issue 创建 Specivo 工作项并保持同步（包括评论）：配置 Webhook 与镜像 Issue 面板，设置标签等字段的规则，了解后续变更、通知、私有工作项和限制。"
---

# 镜像 GitHub Issue {#mirror-issues-from-github}

当有人在已连接的 GitHub 仓库中新建 Issue 时，Specivo 可以在你的项目中创建对应的工作项（Issue），并通知你指定的人。最常见的场景是公开仓库搭配私有的 Specivo 实例：任何人都可以在 GitHub 上报告问题，团队则在 Specivo 中处理。

镜像是[仓库集成](repositories.md)的一部分，使用同一个连接、Webhook URL、密钥和投递日志。它只单向工作：从 GitHub 到 Specivo。

当前版本中：

- 镜像新建的 Issue，并**跟踪后续变更**：标题和描述的编辑、关闭、重新开放、转移和删除。见 [GitHub 上的后续变更](#later-changes-on-github)。
- **新评论会复制** 到 Specivo 工作项。见[评论](#comments)。
- **规则** 可以根据 GitHub 上的标签和其他字段设置追踪器、优先级、标签、负责人、版本和状态。见[规则和筛选条件](#rules-and-filters)。
- **不会向 GitHub 发送任何内容**。Specivo 不需要仓库的写权限。
- 开启镜像时已经处于打开状态的 Issue，由你自行运行的脚本导入。见[已处于开放状态的 Issue](#issues-that-are-already-open)。
- 只有 GitHub 仓库可以镜像 Issue。**镜像 Issue** 按钮只显示在 GitHub 仓库所在的行。

## 镜像工作项包含的内容 {#what-a-mirrored-issue-gets}

| 来自 GitHub | 在 Specivo 中 |
|---|---|
| 标题 | 主题，超过 256 个字符的部分会被截断。没有可见文字的标题会变成 *GitHub issue #N*。 |
| 描述 | 描述，以 Markdown 保存。过长的文本会被截断。 |
| Issue 编号和链接 | 工作项侧边栏中的 **在 GitHub 上** 一行，链接到对应的 GitHub Issue。 |
| 创建者 | 同一行中的 **报告人**，附带其 GitHub 个人主页链接。 |

GitHub 上的标签、类型、里程碑、负责人和优先级，只有在你为其设置了[规则](#rules-and-filters)时才起作用。否则，Specivo 工作项的追踪器（Tracker，即工作项类型）、负责人和私有设置，取自你在下文面板中的配置。

镜像工作项的作者是 **Git** 服务账户（`$git`），而不是某个人：GitHub 登录名并不能说明对方在 Specivo 中是谁。工作项页面会改用文字显示 GitHub 上的报告人。

![工作项侧边栏中的“在 GitHub 上”一行](../../assets/img/github-issue-mirror-sidebar.webp)

## GitHub 上的后续变更 {#later-changes-on-github}

| 在 GitHub 上 | 在 Specivo 中 |
|---|---|
| 编辑了标题或描述 | 主题或描述也随之更改，除非有人在 Specivo 中修改过。 |
| 关闭或重新开放 | **Git** 会发表一条评论加以说明，关闭时附上 GitHub 给出的原因。Specivo 中的状态只会由[规则](#rules-and-filters)更改，此时不再发表评论。 |
| 标签、类型、里程碑、负责人或优先级发生变化 | [规则](#rules-and-filters)据此设置的内容也随之更改，除非有人在 Specivo 中修改过。 |
| 转移到另一个仓库 | **Git** 发表一条评论。如果该仓库已连接到同一项目，**在 GitHub 上** 一行会改为链接到那里的 Issue，Specivo 继续跟踪它；否则该行会注明不再跟踪后续更改。 |
| 删除 | **Git** 发表一条评论，并在 **在 GitHub 上** 一行中注明。Specivo 工作项会保留，删除之后到达的更改不会被采用。 |
| 仓库重命名或转移给另一个所有者 | 下一次投递时，其镜像工作项的链接会更新为新的名称和地址。用旧的 `owner/repo#8` 仍能找到该工作项。仓库集成会保留原名称，直到你保存新名称。 |

**以你的编辑为准。** 一旦有人在 Specivo 中更改了主题、描述或由规则设置的字段，GitHub 的版本就不再替换该字段；其他字段仍会跟踪。当该字段的值与 GitHub 一致时，会重新开始跟踪。**在 GitHub 上** 一行会在 *GitHub 上的不同之处* 后列出这些字段。REST API 在 `mirror.differs` 中列出它们，用于显示工作项的 MCP 工具也会列出。

如果 Specivo 尚不知道某个 Issue，而它是在开启镜像之后新建的，那么对它的更改会使 Specivo 创建对应的工作项。对更早 Issue 的更改会被忽略。对于 Specivo 中没有的 Issue，其删除也会被忽略：不会创建工作项，即使同一仓库中更早的投递在其后到达也是如此。这类删除绝不会阻止另一个已连接仓库的 Issue。投递可能延迟或重复到达；较早的投递绝不会撤销较新的投递。GitHub 的时间精确到整秒：如果某项内容在一秒之内改动后又改回，则以最后到达的投递为准。

在 Specivo 中删除的工作项会保持删除状态，无论 GitHub 上发生什么。移到另一个 Specivo 项目的工作项不再更改：镜像只为其原来的项目开启。

两个仓库都已连接时，只有在 **旧** 仓库的 Webhook 上报转移之后，链接才会随之移动。新 Issue 最多等待该上报一小时，之后会获得自己的 Specivo 工作项。如果旧仓库已不再连接或未镜像 Issue，则会立即创建。转移之后，旧仓库不能再更改该工作项，只能删除从它复制的评论。

Specivo 信任你输入的仓库名称，而不是投递中的名称或 ID。在 GitHub 上重命名之后，投递仍会被接受，镜像的工作项会链接到新地址，但集成会保留你输入的名称，直到你在其设置中保存新的名称和 URL。在此之前，它不会接管其他工作项：既不接管你移除的连接所留下的工作项，也不接管转移给它的工作项。如果仓库在 **断开连接** 期间被重命名，其工作项会保留在 Specivo 中，但不会重新开始跟踪。

GitHub 上报新名称后，**仓库** 选项卡上该仓库的行会显示它。点击 **使用新名称** 即可确认。如果在编辑对话框中保存 **任何其他** 名称，或在 GitHub 上报之前保存新名称，则会连接另一个仓库，对话框会向你发出警告：旧仓库的工作项会保留，只有重新连接旧仓库后才会再次跟踪。在 REST API 中，请在更新时将集成的 `reported_repo_name` 作为 `confirm_reported_name` 发回；如果 GitHub 在此之后又上报了其他名称，则返回 409 `repository_name_changed`。

!!! note "私有仓库与公开项目"
    如果仓库已变为私有，而 Specivo 中的工作项是公开的，则 GitHub 上的新文本不会写入该工作项。转移到私有仓库的 Issue 不会带走公开的工作项，私有仓库重命名后的新名称也不会显示在公开的工作项上。转移时，公开的工作项会保留，且不指明新位置；如果私有仓库也已连接，则会创建一个新的私有工作项。在这类公开工作项上，*GitHub 上的不同之处* 只能列出状态：私有仓库中的变化不应让所有人知道。仓库断开连接之后同样如此。

## 规则和筛选条件 {#rules-and-filters}

规则说明 GitHub 上的某个值在你的项目中代表什么。规则属于单个仓库，是 **镜像 Issue** 面板的一部分。

![“镜像 Issue”面板中某个仓库的规则](../../assets/img/github-issue-mirror-rules.webp)

点击 **添加规则**，选择规则的作用，输入 GitHub 上的值，再选择这里的值：

| 规则 | GitHub 上的值 | 设置 |
|---|---|---|
| **按标签设置追踪器** | 标签名称 | 追踪器 |
| **按标签设置优先级** | 标签名称 | 优先级 |
| **按 GitHub 标签添加标签** | 标签名称 | 项目的标签 |
| **按类型设置追踪器** | Issue 类型的名称 | 追踪器 |
| **按状态设置状态** | 以“已完成”“不计划处理”或“重复”关闭，或重新开放 | 状态 |
| **按负责人设置负责人** | GitHub 登录名 | 人员 |
| **按优先级设置优先级** | Issue 字段 **Priority** 的值 | 优先级 |

箭头用于上移或下移规则，叉号用于移除规则。规则下方的一行显示没有匹配规则时工作项会得到的值。完成后点击 **保存**。

- 每个字段以 **第一条匹配的规则为准**。设置追踪器时，类型优先于标签；设置优先级时，Priority 字段优先于标签。所有匹配规则对应的标签都会添加。不区分大小写。一个仓库最多可以有 **100 条规则**。
- **没有匹配时使用默认值**：面板中的追踪器和负责人，以及实例的默认优先级。
- 勾选 **根据里程碑设置版本** 后，工作项会获得项目中与其里程碑同名的开放版本。Specivo 绝不会创建版本、标签或人员。
- **规则只决定其指明的内容。** GitHub 上的标签或登录名只能从你列出的值中选取，不能选取其他值。没有规则能将工作项设为公开或私有。
- **私有工作项的负责人可以看到它。** 对于镜像创建的私有工作项，负责人是规则或面板中指明的人员。如果之后有人在 Specivo 中将工作项设为私有，GitHub 就不再更改其负责人。
- **保存规则不会更改任何已有的工作项。** 规则适用于新 Issue；对于已镜像的 Issue，则从该字段下次在 GitHub 上更改时起适用。
- **要镜像哪些 Issue** 下的筛选条件决定哪些 GitHub Issue 会获得 Specivo 工作项：只包括带有你要求的任一标签的 Issue，排除带有你所排除标签的 Issue；如果选择跳过机器人，还会排除由机器人创建的 Issue。如果 Issue 是在开启镜像之后新建的，之后添加的标签也会使其被镜像。已镜像的 Issue 无论带有什么标签都会继续跟踪。

保存时，Specivo 会检查规则指明的所有内容是否存在且可用。如果某个追踪器、标签、优先级、状态或人员之后被删除，则改用默认值，投递日志会指明是哪条规则。这类规则不会妨碍你保存其他设置。

!!! note "工作流规则"
    状态的更改以及已有工作项的追踪器更改，都以 **Git** 的身份、使用 **Issue mirror** 角色执行。在管理员于 **管理 → 工作流** 中授予状态流转之前，该角色没有任何状态流转。如果实例设有工作流规则，而该角色无权进行更改，则工作项保留原值，投递日志会加以说明。对于已关闭或重新开放的 Issue，Git 会改为添加评论。没有工作流规则的实例允许所有更改。面板会列出该角色缺少哪些状态流转，以及涉及哪个追踪器。工作流要求的必填字段不在其列；**用 Issue 试用** 会针对单个 Issue 检查这些字段。

### 试用规则 {#try-the-rules}

在 **用 Issue 试用** 下，输入一个已在这里镜像的 GitHub Issue 编号，然后点击 **试用规则**。Specivo 会显示一个与之相同的新 Issue 会得到什么，以及由哪条规则决定。它依据面板中当前的规则（无论是否已保存），不会更改任何内容。

![用某个 Issue 试用规则的结果](../../assets/img/github-issue-mirror-try.webp)

- **尚不可知** 表示 GitHub 尚未将 Issue 的这一部分告知 Specivo。Specivo 依据最近一次投递，不会向 GitHub 查询。在 0.23.0 版本之前镜像的 Issue，在 GitHub 上发生更改之前，信息并不完整。
- *工作流目前不允许 Git 为此工作项设置该值* 表示已镜像的工作项本身会保留原值。新工作项在任何情况下都会获得其追踪器。

### 其他人更改了设置时 {#when-someone-else-changed-the-settings}

如果在你打开面板期间有人保存了其他设置，你的 **保存** 会被拒绝，你输入的内容仍保留在面板中。**加载已保存的设置** 会丢弃你的更改并显示已保存的设置。**用我的设置替换** 则用你的设置取而代之。

### REST API 中的规则 {#rules-in-the-rest-api}

规则位于[仓库集成](repositories.md)的 `settings.issue_mirror` 中：

```json
{
  "rules": [
    {"source": "label", "value": "bug", "target": "tracker", "target_id": 2},
    {"source": "label", "value": "bug", "target": "tag", "target_id": 7},
    {"source": "state", "value": "completed", "target": "status", "target_id": 5}
  ],
  "milestones": true,
  "filters": {"with_labels": [], "without_labels": ["spam"], "skip_bots": true}
}
```

`source` 为 `label`、`type`、`state`（`completed`、`not_planned`、`duplicate`、`reopened`）、`assignee` 或 `priority`。更新会替换整个 `issue_mirror` 块，因此请一并发送其他设置。同时发回你读取的 `settings_version`：如果在此期间有人更改了设置、地址或范围，更新会被拒绝并返回 409 `repository_settings_changed`。

`POST /api/v1/projects/{key}/repositories/{id}/issue-mirror/try/` 附上已镜像 Issue 的 `number`，并可选附 `issue_mirror`，即可试用规则。`unsure` 列出其值仅为推测的字段，因为 GitHub 尚未发送这些字段所依赖的内容（`unknown`）。

如果仓库是私有的而 Specivo 中的工作项是公开的，则只有状态跟随 GitHub。其他字段和标签与文本一样保持不变。

## 评论 {#comments}

已镜像 Issue 上的新评论会成为 Specivo 中由 **Git** 发表的评论。第一行说明由谁撰写，并链接到 GitHub 上的评论，还带有 **GitHub** 徽标。

![工作项动态中从 GitHub 复制的评论](../../assets/img/github-issue-mirror-comment.webp)

**同步是单向的。** 你在 Specivo 中撰写的评论只留在这里：GitHub 上没有人能看到。镜像工作项的评论框上方会有提示。如需答复报告人，请在 GitHub 上撰写。

| 在 GitHub 上 | 在 Specivo 中 |
|---|---|
| 撰写评论 | 由 **Git** 发表的一条新评论。 |
| 编辑评论 | 文本也随之更改，评论显示为已编辑，除非有人在 Specivo 中修改过。当其文本与 GitHub 一致时，会重新开始跟踪。 |
| 删除评论 | 文本会被移除，即使有人在 Specivo 中修改过。会有一行说明该评论已在 GitHub 上删除，但不指明是谁删除的。 |

- **拉取请求** 上的评论、审查评论和表情回应不会复制。
- Issue 被镜像之前撰写的评论不会导入。如需补录某条评论，请在 Specivo 中已有对应工作项之后，从 GitHub 重新投递其 `created` 投递。这适用于 GitHub 仍列出且 Specivo 在支持评论之前没有拒绝过的投递。如果评论之后被编辑或删除，也请重新投递相应的投递。
- 机器人的评论与其他评论一样复制。
- 与服务账户的其他评论一样，搜索默认不包含复制的评论（`SEARCH_EXCLUDE_BOT_COMMENTS`，见[语义搜索](../install/semantic-search.md)）。
- 先于其 Issue 到达的评论会等待该 Issue。如果该 Issue 未被镜像，评论会被忽略；评论绝不会创建工作项。
- 如果仓库是私有的而 Specivo 中的工作项是公开的，新文本不会写入。删除操作仍会移除文本。
- 移到另一个 Specivo 项目的工作项不再获得评论，在 GitHub 上删除的评论也会在那里保留其文本。如果必须移除文本，请手动编辑该评论。
- GitHub 将 Issue 转移到另一个仓库后，较早的评论在那里可能有不同的 ID。Specivo 会通过作者和撰写时间识别它。如果可能对应两条评论，则两条都保持不变；对于删除操作，投递日志会加以说明。
- 只有在镜像开启且 Webhook 发送 **Issue comments** 时，删除操作才会到达 Specivo。在你关闭镜像或停用集成之前到达的删除操作，仍会移除文本。

**通知谁。** 与自动化发表的任何评论一样，负责人和关注者会收到新评论的通知。评论的编辑和删除不会通知任何人。

如需停止复制评论，请在面板中取消勾选 **从 GitHub 复制新评论**。之前复制的评论，其编辑和删除仍会跟踪。

## 配置镜像 {#set-it-up}

你需要拥有 **管理项目设置** 权限。如果仓库尚未连接，请先[连接仓库](repositories.md#connect-a-repository)。

### 在 Specivo 中 {#in-specivo}

1. 打开项目的 **设置 → 仓库**。
2. 在 GitHub 仓库所在的行，点击 **镜像 Issue**。
3. 勾选 **为 GitHub 上的每个新 Issue 在此创建工作项**。首次勾选时，你也会被加入 **要通知的人员** 列表。
4. 选择 **追踪器**，并填写其他字段（见[面板说明](#the-panel)）。
5. 点击 **保存**。

![“仓库”标签页中的“镜像 Issue”面板](../../assets/img/github-issue-mirror-panel.webp)

### 在 GitHub 上 {#on-github}

仓库的 Webhook 还必须发送 **Issues** 和 **Issue comments** 事件：

1. 在 GitHub 上打开该仓库的 **Settings → Webhooks**，编辑指向 Specivo 的 Webhook。
2. 在 **Which events would you like to trigger this webhook?** 下，选择 **Let me select individual events** 并勾选 **Issues** 和 **Issue comments**（或者选择 **Send me everything**）。
3. 保存 Webhook。

GitHub 必须能通过 Webhook URL 访问你的 Specivo 实例。Specivo 自身的登录不会造成阻碍，但防火墙或挡在 Webhook URL 前面的代理登录会。创建 Webhook 时 GitHub 会发送一次 `ping`，如果送达，投递日志中会显示 *已处理：已收到 Ping*。参见[在代码托管平台上设置 Webhook](repositories.md#set-up-the-webhook-on-the-forge)。

开启镜像之前，Issue 事件会得到应答，并在投递日志中记为 *已忽略：此仓库未开启 Issue 镜像；未存储任何内容*。如果要补录镜像关闭期间创建的 Issue，先开启镜像，再从 GitHub 重新投递该 Issue 的 `opened` 投递记录。

## 已处于开放状态的 Issue {#issues-that-are-already-open}

GitHub 只上报从现在起发生的事件。脚本 `replay_github_issues.py` 会列出仓库在 GitHub 上处于开放状态的 Issue，并将每一个都当作刚刚新建的 Issue 发送给 Specivo。你可以运行一次以导入已经开放的 Issue，也可以定期运行以补上从未到达的 Webhook。Specivo 本身仍然从不联系 GitHub。

!!! note "临时工具"
    在 Specivo 能够自行导入和轮询 GitHub Issue 之前，由此脚本填补空缺。届时它会被移除。

### 准备脚本 {#prepare-the-script}

1. 在 **镜像 Issue** 面板的 **已处于开放状态的 Issue** 下，点击 **创建重放密钥**。复制 Webhook URL 和密钥：密钥只显示一次。
2. 将 [`scripts/replay_github_issues.py`](https://github.com/specivo/specivo/blob/main/scripts/replay_github_issues.py) 复制到任意一台既能访问 `api.github.com` 又能访问你的 Specivo 实例的机器。它需要 Python 3.10 或更高版本，不需要其他依赖。
3. 将地址和密钥放入环境变量。对于私有仓库或有数千个 Issue 的仓库，还需设置有权读取其 Issue 的 GitHub 令牌；脚本只会将它发送给 GitHub。

    ```bash
    export SPECIVO_HOOK_URL='https://specivo.example.com/hooks/github/<id>/'
    read -rs SPECIVO_REPLAY_KEY && export SPECIVO_REPLAY_KEY
    ```

4. 先查看它会发送哪些内容，再实际运行：

    ```bash
    python3 replay_github_issues.py acme/widgets --dry-run
    python3 replay_github_issues.py acme/widgets
    ```

重放密钥只能在此仓库的项目中创建镜像工作项，不能执行其他操作：不能推送，也不能处理拉取请求、编辑或评论。不要将 Webhook 密钥交给脚本，因为它可以执行这些操作。即便如此，也请妥善保管重放密钥：持有它的人可以编造 Issue，从而耗尽每小时限额，或占据真实 Issue 的位置。不再需要时，请在面板中点击 **移除重放密钥**。

![“镜像 Issue”面板中刚创建的重放密钥](../../assets/img/github-issue-mirror-replay-key.webp)

重复运行脚本是安全的。Specivo 已有的 Issue 不会重复创建，中途停止的运行会由下一次运行补完。每次运行在创建 **50 个新 Issue** 后停止，因为 Specivo 每小时为一个仓库创建 60 个（见[限制](#limits)）；一小时后再次运行即可处理后续 Issue。对于大批量导入，管理员可以暂时调高 `ISSUE_MIRROR_ISSUES_PER_HOUR`，你则传入更大的 `--max-new`。在此期间 GitHub 上报的新 Issue 计入同一限额，因此可能需要等到下一小时。

### 导入时不通知任何人 {#import-without-telling-anybody}

1. 在面板中开启镜像，将 **要通知的人员** 列表留空，**新工作项的负责人** 不选任何人，并且不设置任何指定负责人的规则。在 GitHub 的 Webhook 中，不要勾选 **Issues**。
2. 如果项目有应保持静默的[出站 Webhook](webhooks.md)，请将其停用。已在浏览器中打开的页面仍会实时更新。
3. 运行脚本，直到它显示 *Nothing new*（没有新内容）。如果它每次都发送相同的 Issue，说明这些 Issue 失败了：[投递日志](#in-the-delivery-log)会说明原因。然后等待面板中的 **等待处理** 消失。
4. 填写 **要通知的人员** 和 **新工作项的负责人**，保存，然后启用出站 Webhook。在 GitHub 上勾选 **Issues** 和 **Issue comments**。
5. 再运行一次脚本，以处理在此期间新建的 Issue。

没有人关注导入的工作项，因此在有人关注之前，之后的评论不会通知任何人。

### 定期补录 {#catch-up-regularly}

如果 GitHub 无法访问你的实例，或并非总能访问，请通过 cron 使用 `--created-since` 运行脚本。以下示例每小时检查最近两天内新建的 Issue：

```cron
15 * * * * . $HOME/.config/specivo-replay.env && python3 $HOME/replay_github_issues.py acme/widgets --created-since 2d
```

将 `export` 行保存在该文件中，并使其只有你能读取（`chmod 600`）。

### 脚本不做的事 {#what-the-script-does-not-do}

- 它只发送 **开放的 Issue**。已关闭的 Issue 会被当作新工作送达。
- Specivo 工作项的日期为导入当天。报告人和指向 GitHub 的链接会保留。
- 导入之前撰写的评论不会复制。
- 它只负责创建。对于已镜像的 Issue，Specivo 错过的编辑、关闭和评论不会补上。
- 如果某个 Issue 在脚本运行期间于 GitHub 上关闭，它可能以开放状态送达。
- 你的规则和筛选条件照常适用，出站 Webhook 和实时更新也会触发，与任何新 Issue 相同。

### 脚本停止时 {#when-the-script-stops}

| 提示内容 | 处理方法 |
|---|---|
| Specivo 忽略了该 Issue | [投递日志](#in-the-delivery-log)会说明原因。如果镜像已关闭，请开启后重新运行脚本。如果日志指明了另一个仓库，请更正 Webhook URL 或 Specivo 中的仓库名称，然后使用新标签，例如 `--label 2`。 |
| Specivo 暂时不再接收（429） | 此仓库已有六十个新 Issue 在等待。请一小时后重新运行脚本。 |
| Specivo 拒绝了签名（401） | 密钥错误、已被替换或已被移除。请创建新密钥。 |
| Specivo 不认识此 Webhook URL（404） | 请检查 URL，并确认集成未被停用。 |
| 仓库现名为 *owner/new* | 在 Specivo 的仓库设置中保存新名称，然后在脚本中使用它。 |
| *Nothing new*，但缺少某些 Issue | 可能被[筛选条件](#rules-and-filters)排除。更改筛选条件后，请使用新标签运行脚本：Specivo 不会对同一投递检查两次。 |
| 已达到 GitHub 的请求限额 | 等到它指明的时间，或设置 `GITHUB_TOKEN`。 |

## 面板说明 {#the-panel}

| 字段 | 作用 |
|---|---|
| **为 GitHub 上的每个新 Issue 在此创建工作项** | 为此仓库开启或关闭镜像。关闭后其他设置会保留。 |
| **追踪器** | 必填。新工作项的追踪器。它必须有默认状态；如果追踪器在此项目中有必填字段，则会被拒绝，因为镜像工作项无法填写这些字段。 |
| **新工作项的负责人** | 可选。每个新工作项指派给的人。Git 必须有权把工作项指派给此人。 |
| **要通知的人员** | 最多 **20 人**。每人都会收到通知（并按各自的通知设置收到邮件），同时关注新工作项。字段下方的提示会显示人数，例如 *2 / 20 人*。 |
| **创建为私有工作项** | 默认关闭。见[私有工作项](#private-issues)。 |
| **从 GitHub 复制新评论** | 默认开启。见[评论](#comments)。 |
| **规则**、**要镜像哪些 Issue** | 见[规则和筛选条件](#rules-and-filters)。 |
| **用 Issue 试用** | 见[试用规则](#try-the-rules)。 |
| **已处于开放状态的 Issue** | 创建或移除重放密钥。见[已处于开放状态的 Issue](#issues-that-are-already-open)。 |

勾选该复选框后，面板还会重复列出在 GitHub 上要做的两个步骤，并在其下方显示镜像的运行情况：

| 行 | 含义 |
|---|---|
| **最近的工作项** | **你有权查看的**最新一个镜像工作项及其创建时间。无权查看私有工作项的人，看到的是自己能打开的最新一个，而不是更新的私有工作项。没有时显示 *暂无*。 |
| **最近的失败** | 发生失败后显示：最近一次投递失败的时间，以及是否会重试。如果原因是追踪器新增了必填字段，这里会显示 *追踪器有镜像工作项无法填写的必填字段*；其他失败的原因见投递日志。 |
| **等待处理** | 有 Issue 或评论在等待时显示：等待每小时限额（见[限制](#limits)）、等待重试，或在队列中排队。 |
| **过去 30 天内因等待过多而丢弃** | 因队列已满而有 Issue 或评论未被镜像时显示。 |

**投递日志** 会打开该仓库的[投递日志](#in-the-delivery-log)；**关闭** 则关闭面板且不保存。

项目必须已启用工作项追踪功能；否则保存时会提示你先启用。

### 无法选择的人员 {#people-you-cannot-choose}

保存时，Specivo 会检查 **新工作项的负责人** 和 **要通知的人员** 中的每个人。被拒绝的人，其人员标签上会出现标记，字段下方会显示提示信息：

| 提示信息 | 原因 | 处理方法 |
|---|---|---|
| ……*是智能体或服务账户，只能通知真人*。 | 智能体和服务账户不会收到邮件。 | 移除。 |
| ……*无法查看此项目中的工作项*。 | 对方不是成员，或其角色看不到工作项。 | 移除，或将其添加为成员。 |
| ……*无权查看他人的私有工作项，而这些工作项是私有的*。 | 工作项将是私有的，对方无法打开。 | 移除，或为其分配带有 **查看他人的私有工作项** 权限的角色。 |
| ……*已不再是你可见的活跃用户*。 | 账户已被锁定或删除，或者你无权查看该账户。 | 移除。 |
| *此人已不再是你可见的活跃用户。请另选他人，或留空*。 | 同上，针对 **新工作项的负责人**。 | 另选他人。 |
| *此追踪器在此项目中有必填字段*…… | 该追踪器无法使用。 | 选择其他追踪器。 |

### “未知成员”人员标签 {#the-unknown-person-chip}

你无权查看的人或已删除的账户会显示为 **未知成员**：Specivo 不会向你透露别人把谁加进了列表。保存前请移除这个人员标签，因为列表中只要还有它，保存就会被拒绝。你能看到的已锁定用户仍会显示姓名，保存时会以上述提示信息拒绝。

![“要通知的人员”中的“未知成员”人员标签](../../assets/img/github-issue-mirror-unknown-person.webp)

## 私有工作项 {#private-issues}

勾选 **创建为私有工作项**，可以让大多数成员看不到这些报告。只有以下人员可以打开私有的镜像工作项：

- **新工作项的负责人** 中指定的人；
- 管理员；
- 角色拥有项目权限 **查看他人的私有工作项** 且可查看所有工作项的成员；内置的 **Manager**（管理者）角色拥有该权限。参见[角色与权限](../install/roles.md#permissions)。

**要通知的人员** 中的每个人都必须属于以上之一，否则保存会被拒绝。如果要把该复选框改成与追踪器自身默认值不同的状态，需要 **将工作项设为私密** 权限。

### 私有仓库对接公开项目 {#a-private-repository-feeding-a-public-project}

如果 GitHub 仓库是私有的，而 Specivo 项目是公开的，那么无论复选框如何设置，工作项**始终创建为私有**。面板中该复选框显示为已勾选且置灰，附有说明 *此仓库始终开启：仓库是私有的，而此项目是公开的*，表单上方还有一条警告。

Specivo 要等 GitHub 第一次投递后才知道仓库是私有的，所以警告在 GitHub 发送过内容之后才会出现。即便如此，第一个镜像工作项仍然是私有的。首次投递之后请再保存一次面板，让 **要通知的人员** 按私有工作项重新检查：无法打开这些工作项的人不会收到通知。

![私有仓库连接到公开项目时的面板](../../assets/img/github-issue-mirror-private-repo.webp)

## 文本来自外部用户 {#the-text-comes-from-outsiders}

互联网上的任何人都可以在公开仓库中新建 Issue 或发表评论，因此 Specivo 把标题、描述和复制的评论视为他人撰写的文本：

- **带有标记**。侧边栏显示 **报告人** 和 **GitHub** 徽标，屏幕阅读器会将其读作 *项目外部人员，在 GitHub 上撰写*。AI 智能体（AI agent）使用的 MCP 工具也会说明这一点：工作项详情会注明镜像来源以及内容由外部用户撰写，工作项列表、评论列表和搜索结果会加上 `[written by an outside user]`，JSON 响应带有 `written_by_outside_user`。在 REST API 中，复制的评论的 `source` 为 `forge`。
- **提及不会通知任何人**。标题、描述或评论中的 `@login` 不会通知任何人，工作项编号和“fixes”之类的词也不会触发任何命令。
- **链接由 Specivo 生成**。指向 GitHub Issue 和报告人个人主页的链接根据仓库地址生成，而不是取自 payload。
- **图片遵循[外部图片](../install/external-images.md)设置**，与来自其他站点的图片一样。启用[**复制到 Specivo**](../install/external-images.md#copy-images-into-specivo) 时，Specivo 在创建工作项或复制评论时会请求复制最多 20 张图片，所以通常在有人打开工作项之前图片就已就绪。即使图片或其所在的评论在 GitHub 上被删除，副本仍会保留。
- **Markdown 会被清理**，方式与 Specivo 其他地方相同：脚本和不安全的链接会被移除。

!!! warning "出站 Webhook 转发文本时不带标记"
    针对工作项事件的[出站 Webhook](webhooks.md) 会像发送其他工作项一样发送镜像工作项的主题和描述，不会标记内容出自外部用户。复制的评论也会发送，其 `source` 为 `forge`；之后在 GitHub 上删除的评论无法从接收方收回，仍在重试的 Webhook 投递也会发送旧文本。将 Specivo 评论发布到 GitHub 的自动化必须跳过带有此 `source` 的评论，否则会陷入自问自答的循环。如果它对接 Slack、聊天机器人或其他自动化流程，请在那一端把这些文本视为不可信内容：聊天工具可能会把 `<!here>` 这样的字词变成对频道内所有人的提醒。

## 限制 {#limits}

- **每小时限额**。默认情况下，一个仓库每小时最多镜像 **60 个 Issue**。超出的 Issue 等到下一个小时，并计入 **等待处理**；它们会在限额允许时按顺序创建。管理员可以通过 `ISSUE_MIRROR_ISSUES_PER_HOUR` 修改这个数值（见[配置](../install/configuration.md#repository-integrations-and-webhooks)）。限额保存在 Valkey 中，因此只有 `RATE_LIMIT_ENABLED` 开启时才生效。
- **评论的每小时限额**。默认情况下，一个仓库每小时最多复制 **300 条新评论**（`ISSUE_MIRROR_COMMENTS_PER_HOUR`），与 Issue 分开计数。超出的评论会等待。编辑和删除不计入。
- **通知**。对于单个工作项，每小时只就镜像写入的前 **20 项内容** 通知人员：评论、编辑、关闭等。之后的内容会照常写入但不再通知，因此当 GitHub 上的讨论变得热烈时，请直接阅读该工作项。
- **积压上限**。同一个仓库同时最多有 **1,000 个 Issue** 等待，对 Issue 的更改也最多有同样数量，两者分开计数。新评论、编辑的评论和删除的评论同样如此，但对于 Specivo 从未收到过的 Issue，每类最多只能有 100 条等待。超过后，新的 Issue 或评论会被丢弃且不保存其文本，并计入 **过去 30 天内因等待过多而丢弃**。之后可从 GitHub 重新投递来镜像它。
- 来自[脚本](#issues-that-are-already-open)的 **重放 Issue** 与其他 Issue 一样计入每小时限额。当该仓库有 **60 个新 Issue** 在等待时，Specivo 不再接收重放的 Issue，因此它们绝不会填满积压队列。它们的请求有单独的每分钟限额。
- **每个 GitHub Issue 对应一个工作项**。同一个 GitHub Issue 的第二次投递不会被镜像两次。重新投递已处理过的投递记录不会产生任何变化。
- **Specivo 中没有的 Issue 和评论的删除操作** 也分开计数，每小时上限与上述两个数字相同。超出的会等待。在此期间，被删除的内容不会镜像，其等待中的文本会立即移除。
- **对 Issue 的更改** 按仓库有自己的限额，与其他投递的限额相同（`GIT_HOOK_RATE_LIMIT_PER_MINUTE`），因此有人反复编辑某个 Issue 时，不会延误推送和新 Issue。新评论和编辑的评论有另一项限额，删除的 Issue 和删除的评论也是如此。超出限额的投递会被拒绝；请从 GitHub 重新投递。

## 投递日志中的记录 {#in-the-delivery-log}

Issue 事件会出现在该仓库的[投递日志](repositories.md#troubleshooting-with-the-delivery-log)中，详情如下：

| 详情 | 状态 | 处理方法 |
|---|---|---|
| 已根据 *owner/repo#8* 创建 *ACME-12*。 | 已处理 | 正常。 |
| ……默认负责人已无法在此被指派工作项，因此未设置负责人。 | 已处理 | 工作项创建时没有负责人。在 **新工作项的负责人** 中另选他人，或恢复此人被指派工作项的权限。 |
| ……payload 中的 Issue 链接与仓库不符；Specivo 已自行生成链接。 | 已处理 | 正常；侧边栏中的链接指向真实的仓库。 |
| *owner/repo#8* 已镜像为 *ACME-12*。 | 已处理 | 同一个 GitHub Issue 再次送达。 |
| *owner/repo#8* 此前已镜像，其工作项已被删除；不会再次创建。 | 已处理 | 有人删除了该 Specivo 工作项；它保持删除状态。 |
| 此仓库未开启 Issue 镜像；未存储任何内容。 | 已忽略 | 镜像已关闭，或集成已停用。开启后，从 GitHub 重新投递你需要的 Issue。 |
| 已根据 *owner/repo#8* 更新主题和描述。 | 已处理 | 正常。 |
| *owner/repo#8* 的主题已更改，但工作项保留自己的主题。 | 已处理 | 有人在 Specivo 中更改了该字段，或文本来自私有仓库而工作项是公开的。 |
| *owner/repo#8* 没有需要更改的内容。 | 已处理 | 正常。 |
| …… 规则 3 的追踪器已不存在，因此使用了默认值。 | 已处理 | 更改或移除该[规则](#rules-and-filters)。优先级、标签、状态和人员同理。 |
| …… 项目中没有与里程碑同名的开放版本。 | 已处理 | 创建或重新开放该版本。工作项会在其里程碑下次更改时获得该版本。 |
| …… 工作流不允许 Git 更改状态。 | 已处理 | 在 **管理 → 工作流** 中为 **Issue mirror** 角色授予该状态流转。 |
| *owner/repo#8* 未被镜像：它没有任何所需的标签。 | 已忽略 | 正常：被[筛选条件](#rules-and-filters)排除。 |
| *owner/repo#8* 的更改早于已知内容。 | 已处理 | 正常：较新的更改先到达。 |
| *owner/repo#8* 未被镜像：它在开启镜像之前就已新建。 | 已忽略 | 正常。如需镜像，请从 GitHub 重新投递其 `opened` 投递，或运行[脚本](#issues-that-are-already-open)。 |
| *owner/repo#8* 正在等待创建它的投递。 | 已接受 | 正常：更改先于 Issue 本身到达。它会在 Issue 之后应用。 |
| *owner/repo#8* 正在等待其旧仓库的转移事件。 | 已接受 | 对于已转移的 Issue 属于正常情况。如果一直如此，请检查旧仓库的 Webhook。 |
| *owner/repo#8* 的工作项已移到另一个项目；那里的工作项不会更改。 | 已处理 | 正常：Specivo 只在集成所在的项目中跟踪工作项。 |
| *owner/repo#8* 已转移，但其新仓库的名称和 ID 分别属于此项目的两个连接。 | 已忽略 | 其中一个连接尚未收到 ping，或得到了错误的仓库 ID。请向两者重新投递 ping，或轮换错误连接的密钥，然后重新投递此投递。 |
| *owner/repo#8* 指明的 Issue 属于另一个仓库。 | 已忽略 | 如果仓库在断开连接期间被重命名，其 Issue 出现这种情况是正常的。否则，GitHub 不会发送这样的内容，而可能是知道 Webhook 密钥的人发送的：请[轮换密钥](repositories.md)。 |
| 仓库已从 *owner/old* 重命名为 *owner/new*。 | 已处理 | 正常；该提示显示在投递的处理结果之前。 |
| 仓库现名为 *owner/new*，而此项目的另一个连接已使用该名称。 | 已处理 | 集成保留旧名称并继续工作。请移除其中一个连接。 |
| 已将 *owner/repo#8* 上的评论复制到 *ACME-12*。 | 已处理 | 正常。 |
| 已更新 *owner/repo#8* 上的评论。 | 已处理 | 正常。 |
| 已移除 *owner/repo#8* 上被删除的评论的文本。 | 已处理 | 正常。 |
| *owner/repo#8* 上的评论已更改，但在 Specivo 中修改过的文本保持不变。 | 已处理 | 有人在 Specivo 中更改了该评论。 |
| 仓库是私有的，而 *owner/repo#8* 的工作项不是：评论的文本不会写入。 | 已处理 | 将 Specivo 工作项设为私有，即可获得新评论。 |
| *owner/repo#8* 上的评论正在等待其 Issue。 | 已接受 | 正常：评论先到达。它大约等待 10 分钟。 |
| *owner/repo#8* 在被镜像之前已在代码托管平台上删除；不会为其创建工作项。 | 已忽略 | 正常。 |
| *owner/repo#8* 在被镜像之前已在代码托管平台上删除。 | 已处理或已忽略 | 正常：该投递涉及一个已在 GitHub 上删除的 Issue。 |
| *owner/repo#8* 上的评论，该 Issue 未被镜像。 | 已忽略 | 对于开启镜像之前就已开放的 Issue 属于正常情况。待该 Issue 被镜像后，请重新投递该评论。 |
| *owner/repo#8* 上的评论已删除；未找到其副本。 | 已处理 | 正常：它没有被复制过。如果提示后面还提到转移，请查看该工作项；如果评论在那里，请手动移除其文本。 |
| *owner/repo#8* 已在代码托管平台上删除（或转移）；不采用后续更改。 | 已处理 | 正常：在此之后又有更改到达。 |
| 不复制此仓库的评论；未存储任何内容。 | 已忽略 | **从 GitHub 复制新评论** 已关闭。请开启它，然后重新投递你需要的评论。 |
| 载荷描述的不是 Issue 上的评论；未存储任何内容。 | 已忽略 | 正常：这是拉取请求上的评论。 |
| Issue 操作 *pinned* 不会被镜像；未存储任何内容。 | 已忽略 | 正常：不跟踪置顶和锁定。 |
| payload 描述的不是 Issue；未存储任何内容。 | 已忽略 | Issue 事件格式有误。 |
| 在处理此次投递之前，Issue 镜像已被关闭。 | 已忽略 | Issue 等待期间镜像被关闭。开启镜像并重新投递该 Issue。 |
| 已达到每小时 *60* 个镜像 Issue（或 *300* 条评论）的限额；此项需等待约 *N* 分钟。 | 已接受 | 轮到它时会创建。 |
| 等待中的 Issue（或评论）已过多；此项已被丢弃。请稍后在代码托管平台上重新投递。 | 已忽略 | 已达到[积压上限](#limits)。 |
| 该 Issue（或评论）在被镜像之前已在代码托管平台上删除。 | 已忽略 | 正常：其文本未保留。 |
| 处理失败：……第 *N* 次尝试（共 5 次），*S* 秒后进行。 | 已接受 | 临时错误；会自动重试。 |
| 处理失败：AppError (tracker_requires_metadata)。不再重试。 | 失败 | 追踪器新增了必填字段。在面板中选择其他追踪器并保存，然后从 GitHub 重新投递该 Issue。 |
| 处理失败：……不再重试。 | 失败 | 其他持续性错误，例如 Git 可能已无权在项目中添加工作项。重新保存面板，然后从 GitHub 重新投递该 Issue。 |
| 处理失败：……尝试 *N* 次后放弃。 | 失败 | 每次尝试都失败了。原因排除后，从 GitHub 重新投递该 Issue。 |

## 接下来 {#whats-next}

- [仓库集成](repositories.md)：提交、拉取请求和投递日志
- [出站 Webhook](webhooks.md)：把 Specivo 的事件发送到其他系统
- [外部图片](../install/external-images.md)：来自其他站点的图片如何显示
- [角色与权限](../install/roles.md)：谁可以查看私有工作项
