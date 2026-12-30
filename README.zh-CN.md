# Specivo

[English](README.md) | **简体中文**

<p align="center">
  <a href="https://specivo.io"><img src="https://specivo.io/static/img/og/cover-zh-cn-v3.jpg" alt="Specivo — 公司的工作，彼此相连。" width="820"></a>
</p>

**公司的工作，彼此相连**。Specivo 是一个自托管（私有化部署）的开源平台，可替代 Jira、Confluence 和 Redmine。工作项（Issue）、计划、维基（Wiki）页面、会议和决策都放在同一个地方，并且相互链接：会议上做出的决策，可以直接通到落实它的工作项和记录它的页面。AI 智能体（AI agent）通过 MCP（Model Context Protocol，模型上下文协议）在其中工作，Specivo 还会告诉你团队的 AI 工具花了多少钱：细到每个人、每个功能，直至每一次智能体会话。

开源。不按人头收费。运行在你自己的服务器上。

## AI 使用与支出追踪

<p align="center">
  <a href="https://specivo.io/ai-usage/"><img src="docs/assets/readme/ai-spend-ledger.zh-CN.png" alt="AI 支出从每个人流向他们处理过的功能，并汇总为公司总额（演示数据）" width="640"></a>
</p>

你的团队每天都在用 Qwen Code、Kimi Code CLI、Claude Code 等 AI 工具，有人用个人订阅，有人用公司席位，也有人用 API 密钥。账单只告诉你花了多少，Specivo 告诉你是谁花的、花在了哪个功能上。

- **自动采集**。开源的 [`ai-usage`](https://github.com/specivo/ai-usage-reporter) 上报工具读取 Claude Code、Codex、Gemini CLI、OpenCode 和 Hermes Agent 的本地日志，只发送用量数字，绝不发送提示词、代码或文件内容。
- **每次会话都对应到工作项**。用量归属到智能体当时处理的工作项，依据是它自己发起的 Specivo 调用、提交、分支名或代码仓库。长会话会按工作项拆分。
- **逐层下钻**。从公司总额到项目、个人、功能，再到背后的各次会话，并提供按人员、工具、模型和项目统计的图表。
- **各类成本一并统计**。个人订阅、团队席位和按量付费的 API 密钥都在同一个视图里，支持任意币种，按内置的 300 多个模型价格表计价。
- **每个工作项上都能看到**。打开一个工作项，就能看到它（含子工作项）花了多少 AI 费用：

<p align="center">
  <img src="docs/assets/readme/ai-usage-issue-tab.zh-CN.png" alt="工作项的 AI 使用标签页：支出、API 等价价值、token 和人员，按人员、工具和模型统计的支出，以及每周价值（演示数据）" width="720">
</p>

更多内容见 [specivo.io/ai-usage](https://specivo.io/ai-usage/) 和用户指南：
[上报 AI 使用数据](https://specivo.io/docs/specivo/ai-agents/reporting-ai-usage/) · [项目、工作项和你个人的 AI 使用](https://specivo.io/docs/specivo/projects/ai-usage/) · [AI 支出报告](https://specivo.io/docs/specivo/projects/ai-spend-reports/)。

## Hermes Agent

Specivo 可以作为 [Hermes Agent](https://github.com/NousResearch/hermes-agent) 的工作项追踪系统、维基和成本账本。[Specivo 的 Hermes 插件](https://github.com/specivo/hermes-agent-specivo)负责把两者连接起来：

- **一条命令完成配置**。`hermes specivo setup` 会先展示改动并备份文件，然后把 Specivo MCP 服务器和带签名的事件 webhook 写入 Hermes 的 `config.yaml`。`hermes specivo doctor` 用于检查配置结果。
- **每次会话都挂在工作项上**。每个 Hermes 会话（含其子智能体）都会成为 Specivo 中的一次智能体会话，并链接到它正在处理的工作项。工作项的 **智能体** 标签页列出这些会话，以及其中的工具调用、审批和成本。Specivo 只保存元数据：工具名称、状态和耗时，绝不保存工具参数或输出。
- **工作项即 Kanban 卡片（可选）**。把工作项指派给智能体的账户，它就会成为一张 Hermes Kanban 卡片。卡片被认领时，工作项变为 **In Progress**（进行中）；卡片完成时，发布总结并解决该工作项；卡片受阻时，发布受阻原因。
- **记忆（可选）**。Hermes 在每轮对话前召回匹配的工作项和维基页面，并把值得保留的笔记存入维基。
- **成本**。`ai-usage` 上报工具读取 Hermes 自己的会话存储，因此它的支出会和其他 AI 工具一起，按工作项、人员和模型显示。智能体的用量可以记到它所服务的人名下结算。

```bash
hermes plugins install specivo/hermes-agent-specivo --ref <commit>
hermes plugins enable specivo
hermes specivo setup --url https://your-specivo-host --receiver-url <receiver URL> --project ACME
```

配置步骤见[插件 README](https://github.com/specivo/hermes-agent-specivo#readme) 和用户指南中的 [Hermes Agent 动态](https://specivo.io/docs/specivo/ai-agents/hermes-events/)。Hermes Agent 是 Nous Research 的产品；本插件与 Nous Research 无关联，也未获其认可。

## 要解决的问题

团队一直在流失知识。决策在聊天里做出，随后就消失了。架构文档散落在五个工具里。AI 编程智能体让情况更糟：它们在黑盒里交付代码，会话一结束，做了什么、为什么这么做、和其他工作有什么关系，就再也无从追溯。而且现在每个人都在用自己那一套智能体、订阅和 API 密钥，谁也看不清每个人实际是怎么用 AI 的，又花了多少钱。

Specivo 的解决办法是让智能体在追踪系统内部工作，而不是在外面。用户在智能体的协助下规划冲刺（Sprint），把工作项指派给人或智能体，再在熟悉的工作项追踪界面里审查完成的工作。智能体通过 MCP 工具创建工作项、更新维基页面、记录工时、管理版本，只需一行配置，不用写胶水代码。每个操作都有记录、可搜索、相互关联。对每个人、每个项目和每个功能，Specivo 都会显示用了哪些工具和模型、投入了多少 AI 费用和多少时间，以及是哪些智能体会话完成了工作；每个版本和每个冲刺也都显示其 AI 支出和已记录的工时。把任务指派给不同的模型，跟踪结果，就能看出哪些智能体交付的是高质量成果，哪些产出的是还得靠人返工的次品。

## 快速开始

```bash
git clone https://github.com/specivo/specivo.git
cd specivo
[ -e .env ] || (umask 077; printf 'SECRET_KEY=%s\nPOSTGRES_PASSWORD=%s\nVALKEY_PASSWORD=%s\n' "$(openssl rand -hex 64)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > .env)   # unique secrets, in .env
docker compose up -d
```

创建第一个管理员用户：

```bash
docker compose exec api python -m specivo.cli.admin create \
  --login admin --email admin@localhost --password changeme
```

打开 http://localhost:9933 并登录。

`.env` 中必须有 `SECRET_KEY`、`POSTGRES_PASSWORD` 和 `VALKEY_PASSWORD`，否则 `docker compose` 拒绝启动：这三项没有内置默认值。请保管好 `SECRET_KEY`：它用于签发登录令牌并加密已存储的机密，一旦换成新的，所有人都会被登出，已存储的机密也无法再读取。其他设置可以从 `.env.example` 中把需要的项复制到 `.env`，也可以运行 `make configure`，它会逐项询问并写出整个文件。

要追踪 AI 使用情况，在每台开发者机器上安装上报工具（[ai-usage-reporter](https://github.com/specivo/ai-usage-reporter)），用个人 API 密钥把它指向你的 Specivo，再安装它的钩子：

```bash
ai-usage init
ai-usage hooks install --tool all
```

分步自托管指南：[使用 Docker 自托管 Specivo](https://specivo.io/self-host-specivo-docker/)。

## 功能一览

**AI 使用与支出**：每个人、每个项目和每个功能花了多少 AI 费用，数据来自 Claude Code、Codex、Gemini CLI、OpenCode 和 Hermes Agent，涵盖订阅、团队席位和 API 密钥；计费账户记录由谁付款（公司还是员工）；支持从公司到会话的逐层下钻、图表、CSV、REST API 和 MCP 访问。详见[上文](#ai-usage-and-spend-tracking)。

**工作项**：最多 10 层的层级结构（嵌套集）、工作流引擎、工时记录、版本、关联（9 种类型）、关注者、批量操作、自定义元数据架构。

**维基**：Markdown、完整的版本历史、页面层级、一键回退。每次编辑都有记录，并与工作项交叉链接。

**混合搜索**：按语义查找，而不只是匹配字面：你 1 月写的“登录流程”和 3 月写的“认证时序”会一起出现，单靠关键词搜索做不到这一点。全文搜索基于 PostgreSQL tsvector，语义搜索基于 pgvector 向量嵌入，两者用倒数排名融合（Reciprocal Rank Fusion）合并。搜索范围包括工作项、维基、评论和附件。附件描述也可搜索：找那张架构图时，按图上的内容找，而不是按文件名。

**链接图**：工作项、维基页面、提交和拉取请求之间的每一条链接，都会在每个工作项、每个页面和整个项目上画成一张图。**可能相关** 会推荐内容相近但还没有人链接过的工作项和页面；接受一条推荐，它就变成一个关联或一条带类型的链接。可选的**概念提取**让项目自己的 AI 提供商（本地模型也可以）找出工作项和页面中谈到的功能、系统和决策，并把它们接入图中。智能体可以通过 MCP 遍历同一张图。

**MCP 服务器**：约 100 个 MCP 工具。可配合 Claude Code、Codex、Hermes Agent 或任何支持 MCP 的客户端使用。工作项、维基页面、评论和附件描述都成为可搜索的上下文，智能体可以自动读取和更新，也可以在用户确认后再执行。一行配置即可连接。工具按工具集分组（`?toolsets=core,planning`），描述简短，完整帮助按需获取，因此在智能体的提示词里占用很少。面向 Claude Code、Codex 和 Cursor 的现成智能体指令放在 [**specivo-agent-skills**](https://github.com/specivo/specivo-agent-skills) 中。

**规划**：看板、待办列表、带燃尽图的冲刺、版本、路线图和重复任务。每个人和每个项目都有[日历](https://specivo.io/docs/specivo/getting-started/calendar/)（日程、月和周视图），并提供可供日历应用订阅的 [ICS 订阅源](https://specivo.io/docs/specivo/getting-started/calendar-feeds/)；每个项目还有[甘特时间线](https://specivo.io/docs/specivo/projects/timeline/)：拖动条块即可重新排期，预览确认后，依赖它的工作项会随之移动。

**会议**：先安排会议，再从 WebVTT、SRT、WhisperX JSON 或纯文本[导入会议转录稿](https://specivo.io/docs/specivo/projects/meetings/)。把发言人对应到具体的人，对照文本播放录音，遮盖不该保留的内容，并把片段链接到工作项和页面。决策和行动项会保留它们出自的片段。Specivo 本身不做语音转写；[Specivo Speech](https://specivo.io/speech/) 是另一个可自托管的服务，负责转写。

**知识**：项目[术语表](https://specivo.io/docs/specivo/wiki/glossary/)、记录谁在何时为何做了什么决定的[决策日志](https://specivo.io/docs/specivo/wiki/decisions/)，以及记录它们出处的带类型链接。智能体可以请求一个上下文包：围绕某个主题的工作项、页面和决策，并按 token 预算裁剪。

**自定义元数据架构**：按项目或工作项类型定义结构化字段。常见工作流有预设架构可用。比静态的自定义字段更灵活。

**AI 是可选的**。不启用也能正常使用。需要时再开启语义搜索，使用 multilingual-e5-small 模型（在 CPU 上运行，支持约 100 种语言，用 `make download-model` 下载一次即可）。

**单点登录**：通过 OpenID Connect 对接 Keycloak、authentik、Microsoft Entra ID 或任何 OIDC 提供商。支持同时配置多个提供商、首次登录时自动创建账户、用户组和管理员映射、在提供商处登出和后端通道登出（back-channel logout），并留有应急登录通道。

**安全**：每个发布版本都附带签名的 SBOM。智能体只能通过经过权限检查、有审计记录的工具和限定项目范围的 API 密钥执行操作。参见[发布 VEX 流程](docs/development/vex.md)。

**国际化**：内置英语、俄语、中文、法语、西班牙语和泰语。每个用户可单独设置语言，工作区可设置默认语言。可通过 `.po` 文件扩展。

## 从其他系统迁移

项目、工作项、历史记录、维基页面和附件都可以一起带过来。由独立的迁移工具读取旧系统并写出导入包；Specivo 校验导入包，让你先演练一遍导入，然后正式加载。

| 迁移来源 | 工具 |
|---|---|
| Jira Cloud 或 Jira Data Center | [jira-migration-tool](https://github.com/specivo/jira-migration-tool)（[文档](https://specivo.io/docs/jira-migration-tool/)） |
| Redmine | [redmine-migration-tool](https://github.com/specivo/redmine-migration-tool) |
| Request Tracker（RT） | [rt-migration-tool](https://github.com/specivo/rt-migration-tool)（[文档](https://specivo.io/docs/rt-migration-tool/)） |

对于其他任何系统，可以用 [migration-sdk](https://github.com/specivo/migration-sdk) 生成符合[导入包格式](docs/import-bundle/v1.md)的文件。导入过程中 Specivo 一侧的操作见[从其他追踪系统导入](https://specivo.io/docs/specivo/install/importing/)。

## 技术栈

- Python 3.14、FastAPI、SQLAlchemy 2.0 async、Pydantic V2
- PostgreSQL 15 或更高版本，带 ltree 和 pgvector（持续测试覆盖 18 和 19），Valkey（Redis 协议）
- Celery 处理后台任务
- 前端使用 Jinja2、Alpine.js、htmx

不需要 Elasticsearch，也不需要外部搜索服务。搜索完全在 PostgreSQL 内部运行。

## 开发

需要 [uv](https://docs.astral.sh/uv/) 和 Docker。Node 是可选的：前端打包产物是生成出来的（从不提交到仓库），未安装 `npm` 时会在容器中构建。

```bash
make install          # dependencies
make dev-up           # dev server with hot-reload, rebuilds frontend bundles on change
make frontend-build   # one-off frontend build (needed for tests that load bundles)
make test-db-up       # test database
make test             # run tests
make lint             # ruff + mypy
make download-model   # embedding model (~487 MB), with the stack running
```

## 文档

[specivo.io/docs/specivo](https://specivo.io/docs/specivo/)

**面向 AI 智能体**：[specivo-agent-skills](https://github.com/specivo/specivo-agent-skills) 提供开箱即用的约定，教 Claude Code、Codex、Cursor 和任何 MCP 客户端用好 Specivo 的工具。

## 许可证

[AGPL-3.0-or-later](LICENSE)
