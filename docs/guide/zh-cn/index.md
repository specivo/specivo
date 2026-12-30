---
description: Specivo 是自托管的项目跟踪、团队维基与 AI 安全自动化平台，可跟踪工作项、关联相关工作、按语义搜索、让 AI 智能体在系统内工作，并按人员和功能查看 AI 支出。
---

# Specivo 用户指南 {#specivo-user-guide}

**Specivo** 是一个自托管（私有化部署）平台，把团队的工作和知识集中在一处：项目跟踪、维基（Wiki），再加上一个集成层，让 AI 智能体（AI agent）直接在系统*内部*工作，而不是在外围绕着它转。平台运行在你自己的服务器上，数据归你所有，也不按用户数收费。

本指南面向每天使用 Specivo 的人：创建和跟踪工作项（Issue）、编写维基页面、接入 AI 助手。如果你要安装和运维 Specivo，请直接看[安装 Specivo](install/index.md)。要从 Jira 等其他项目管理系统迁移过来？请看[从其他系统导入](install/importing.md)。

![Specivo 仪表盘：需要关注的事项、正在工作的智能体、AI 支出以及智能体工时与人员工时的对比、下一个版本和冲刺，还有人员与智能体的最近动态](../assets/img/hero-dashboard.webp)

## Specivo 能做的四件事 {#four-things-specivo-does}

- **跟踪工作**。工作项带有类型、状态、优先级、负责人和子工作项，彼此之间还可以建立[关联](issues/relations.md)。可以按[项目、版本和冲刺（Sprint）](projects/index.md)组织工作。
- **沉淀知识**。每个项目都有自己的[维基](wiki/index.md)，支持 Markdown、完整的版本历史和一键回退。页面和工作项可以互相链接，决策不会丢失。
- **与 AI 智能体协作**。内置的 [MCP 服务器](ai-agents/index.md)让 AI 助手可以安全地读取和更新工作项、维基页面，并使用搜索；它们通过 MCP 执行的每一步操作都会记入[审计日志](install/audit-log.md)。人员自己所做的修改则保留在工作项和维基的历史记录中。
- **掌握 AI 支出**。查看每个人、每个项目、每项功能在 AI 上花了多少，涵盖 Claude Code、Codex、Gemini CLI、OpenCode 等工具，个人订阅、团队席位和 API 密钥都算在内。用量会[自动上报](ai-agents/reporting-ai-usage.md)，关联到对应的工作项，并汇总到 [AI 支出报告](projects/ai-spend-reports.md)中。

## 第一次使用？ {#new-here}

如果你是第一次使用 Specivo，先看 **[上手 10 分钟](getting-started/first-10-minutes.md)**，它会带你完成登录、找到自己的项目、打开工作项并发表评论。然后阅读 **[核心概念](getting-started/core-concepts.md)**，了解本指南后续反复用到的几个词：工作项、追踪器（Tracker）、版本、冲刺、维基。

## 快速导航 {#find-your-way-around}

| 如果你想…… | 阅读 |
|---|---|
| 了解什么是工作项并创建一个 | [工作项](issues/index.md) → [创建工作项](issues/creating.md) |
| 有事需要你处理时收到提醒，并且不用刷新页面就能看到变更 | [通知](notifications/index.md)、[实时更新](notifications/live-updates.md) |
| 在看板上把工作项从一个状态移到另一个状态 | [使用看板](issues/board.md) |
| 关联存在阻塞、重复或相关关系的工作项 | [关联](issues/relations.md) |
| 添加故事点、git 分支等结构化字段 | [工作项元数据](metadata/index.md) |
| 规划版本发布和冲刺 | [版本与路线图](projects/versions.md)、[冲刺](projects/sprints.md) |
| 让工作项按计划自动重复创建 | [重复任务](projects/recurring-tasks.md) |
| 按天查看到期的工作，逾期和有风险的排在最前 | [日历](getting-started/calendar.md) |
| 在自己的日历应用中查看截止日期、版本和冲刺 | [日历订阅](getting-started/calendar-feeds.md) |
| 用甘特图查看项目计划以及工作项之间的关联 | [时间线](projects/timeline.md) |
| 编写和整理文档 | [维基与知识库](wiki/index.md) |
| 把 GitHub、GitLab、Gitea 或 Forgejo 的提交和拉取请求关联到工作项 | [代码仓库集成](integrations/repositories.md) |
| 在工作项或维基页面发生变更时通知其他系统 | [出站 Webhook](integrations/webhooks.md) |
| 连接 Specivo Speech 服务，用于录音和转写 | [语音服务连接](integrations/speech-service.md) |
| 阅读和搜索与客户的群聊 | [项目的群聊](integrations/chats.md) |
| 将 Telegram 群聊记录到项目中 | [连接 Telegram 群聊](integrations/telegram.md) |
| 通过机器人服务将群聊发送到项目 | [群聊来源](integrations/chat-sources.md) |
| 查看客户的哪些消息仍在等待答复 | [群聊中的请求](integrations/client-requests.md) |
| 了解记录群聊之前需要确定的事项，并设置人们看到的通知 | [记录群聊：通知与同意](install/recording-chats.md) |
| 接入 Claude Code、Codex 或其他 AI 客户端 | [AI 智能体与 MCP](ai-agents/index.md) |
| 按人员、项目和功能查看团队的 AI 支出 | [AI 使用](projects/ai-usage.md)、[AI 支出报告](projects/ai-spend-reports.md) |
| 安装或自托管 Specivo | [安装 Specivo](install/index.md) |
| 让大家通过回复邮件来回应通知 | [接收邮件](install/incoming-mail/index.md) |
| 让大家通过你的身份提供商登录 | [单点登录](install/single-sign-on/index.md) |
| 从 Jira 等其他项目管理系统迁移过来 | [从其他系统导入](install/importing.md) |

!!! tip "内置搜索"
    在 Specivo 的任意位置按 <kbd>⌘K</kbd>（<kbd>Ctrl+K</kbd>）即可搜索。搜索采用 **混合搜索**，既匹配精确关键词，*也*匹配语义，所以即使你前一次写的是“登录流程”，后一次写的是“认证时序”，也能找到相关工作。详见[查找工作项](issues/finding.md)。
