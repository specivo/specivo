---
description: 介绍运行 Specivo 所需的条件，包括一台装有 Docker 的主机，内置的 Postgres、Valkey、nginx 和 Celery 容器，以及两种受支持的安装方式。
---

# 概览与环境要求 {#overview-requirements}

Specivo 是自托管（私有化部署）软件：运行在你自己的服务器上，数据归你所有。本页说明软件的运行要求，以及两种受支持的安装方式。

## 准备条件 {#what-you-need}

- 一台 Linux 主机（小型云主机或自有服务器均可），已安装 **Docker** 和 **Docker Compose** 插件。
- 小团队大约需要 **2 核 CPU** 和 **2–4 GB 内存**。语义搜索和嵌入模型最占资源，不启用时按下限配置就能流畅运行。模型只加载在 `celery-embeddings` 容器中（加载后约占 1 GB），`api` 容器约需 300 MB。
- 几 GB 磁盘空间，用于存放数据库、附件和日志。存储占用随附件增加而增长。

要准备的就是这些。Specivo 运行时需要的一切都在容器内，不用事先搭建外部搜索服务、消息队列设备或托管数据库。

## 各组件如何协作 {#how-the-pieces-fit-together}

默认安装会运行若干容器，全部定义在克隆仓库后得到的 `docker-compose.yml` 中：

| 服务 | 镜像 | 作用 |
|---|---|---|
| nginx | `nginx:1-alpine` | 入口。监听 `SPECIVO_PORT`（默认 **9933**），并把请求代理到 API。 |
| api | `specivo/specivo` | 应用本身。位于 nginx 之后，在内部网络中监听 **8000** 端口。 |
| db | `pgvector/pgvector:pg19` | 带 pgvector 的 **PostgreSQL 19**，用于全文搜索和语义搜索。也支持 PostgreSQL 18，参见 [PostgreSQL 版本](configuration.md#postgresql-version)。 |
| valkey | `valkey/valkey:9-alpine` | 缓存和 Celery 消息代理。Valkey 是一款兼容 Redis 的服务器。 |
| celery-worker / celery-beat | `specivo/specivo` | 后台作业和定时任务。 |
| celery-embeddings | `specivo/specivo` | 为语义搜索生成内容的向量嵌入。只用一个进程，模型只加载一次。 |
| celery-media | `specivo/specivo`（标签以 `-media` 结尾） | 用 ffprobe 读取会议录制文件的时长和编解码器。该容器是隔离的：不连接数据库，不持有密钥，除 Valkey 外没有任何网络访问，在 Valkey 中也使用独立用户，只能访问自己的队列。参见 [录制文件元数据](configuration.md#recording-metadata)。 |

通过 `http://your-specivo-host:9933` 访问 Specivo。默认不对外暴露其他任何端口或服务。

!!! note "搜索在 PostgreSQL 内部完成"
    关键词搜索和语义搜索都由 PostgreSQL 完成（tsvector + pgvector），不需要运维 Elasticsearch 或其他外部搜索服务。

## 选择安装方式 {#pick-an-install-path}

**推荐：使用已发布的镜像通过 Docker 安装**。
对绝大多数人来说，这是最快的方式。先克隆仓库，拿到 compose 文件和 nginx 配置，再从 Docker Hub 拉取 `specivo/specivo` 镜像；如果无法访问 Docker Hub，可以从 GitHub Container Registry（`ghcr.io/specivo/specivo`）拉取同一镜像。参见 [Docker 快速上手](docker.md)。

**物理隔离（air-gapped）或离线环境**。
适用于无法访问外网的主机。在一台联网的机器上拉取并保存镜像，传输到离线主机后再加载。参见 [离线部署](air-gapped.md)。

## 从源码运行：用于评估或参与贡献 {#from-source-for-evaluation-or-contributing}

如果想阅读代码、动手修改 Specivo，或在本地评估，可以使用从源码搭建的开发环境。它需要 [uv](https://docs.astral.sh/uv/)：

```bash
make install    # install dependencies
make dev-up     # run the dev server with hot-reload
```

这种方式只用于评估和参与贡献。凡是要实际依赖的环境，请使用上面的 Docker 方式。

## 语义搜索是可选的 {#semantic-search-is-optional}

关键词搜索和 Specivo 的其他功能开箱即用。语义搜索（按内容的含义查找）需要嵌入模型。Specivo 在你自己的 CPU 上运行一个小型模型，不调用任何外部服务，但模型文件不包含在镜像中，需要下载一次。它的作用和启用方法参见 [语义搜索与向量嵌入](semantic-search.md)。

## 后续步骤 {#next-steps}

- [Docker 快速上手](docker.md)：几分钟内得到一个可用的实例。
- [配置](configuration.md)：环境变量、外部数据库、SMTP、密钥。
- [接收邮件](incoming-mail/index.md)：让用户通过电子邮件回复工作项（Issue）通知，内容包括邮件来源、发件人校验、邮件日志和安全性。
- [单点登录](single-sign-on/index.md)：让用户通过 Keycloak、authentik、Microsoft Entra ID 以及其他 OpenID Connect 提供商登录。
- [备份与恢复](backup-restore.md)：在正式依赖 Specivo 之前，先保护好数据。
- [从其他系统导入](importing.md)：借助迁移工具和导入包，把 Jira 等其他系统中的项目、工作项、历史记录、维基（Wiki）和附件导入进来。
