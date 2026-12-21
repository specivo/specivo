---
description: 用 Docker 安装 Specivo：克隆仓库、运行 docker compose up、创建第一个管理员账户，然后通过 9933 端口登录。
---

# 使用 Docker 快速开始 {#quick-start-with-docker}

这是运行 Specivo 的推荐方式：克隆仓库（获取 compose 文件和 nginx 配置），启动整套服务，然后创建第一个管理员用户。应用镜像和媒体镜像从 Docker Hub 拉取（也可以从 GitHub Container Registry 拉取，见下文），无需自行构建。

## 1. 克隆并启动 {#1-clone-and-start}

```bash
git clone https://github.com/specivo/specivo.git
cd specivo
[ -e .env ] || (umask 077; printf 'SECRET_KEY=%s\nPOSTGRES_PASSWORD=%s\nVALKEY_PASSWORD=%s\nMEDIA_VALKEY_PASSWORD=%s\n' "$(openssl rand -hex 64)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > .env)
docker compose up -d
```

这条命令会创建 `.env`，其中包含随机生成的签名密钥、PostgreSQL 和 Valkey 的密码，以及供隔离的媒体 worker 单独使用的 Valkey 密码。缺少这些值，Compose 会拒绝启动：它们没有内置默认值。签名密钥用于签发登录令牌，并加密 Specivo 保存的各类机密；数据库和缓存服务器只接受各自的密码。请保留这个文件，详见[配置](configuration.md#secrets-secret_key)。更喜欢回答问题而不是敲命令？`make configure` 会询问端口、数据目录和第一个管理员，并替你写好整个 `.env`。

`docker compose up -d` 会拉取 `specivo/specivo:latest` 和 `specivo/specivo:latest-media`，以及 Postgres、Valkey 和 nginx 镜像。只有 `celery-media` 使用包含 `ffprobe` 的那个镜像。该命令在后台启动各个服务。首次运行需要下载镜像，要稍等片刻。

!!! tip "Docker Hub 无法访问或速度慢？"
    每个版本也会同步发布到 GitHub Container Registry，镜像名为 `ghcr.io/specivo/specivo`，标签和镜像摘要都与 Docker Hub 上的相同。要从那里拉取，在运行 `docker compose up -d` 之前，把下面这行写入 `.env`（与 `docker-compose.yml` 位于同一目录）：

    ```bash
    SPECIVO_IMAGE=ghcr.io/specivo/specivo
    ```

    不需要 GitHub 账号。Postgres、Valkey 和 nginx 镜像仍然来自 Docker Hub；如果 Docker Hub 无法访问，请为这几个镜像配置镜像加速源（registry mirror）。

可以查看启动过程：

```bash
docker compose ps
docker compose logs -f api
```

!!! note "数据库迁移和初始数据会自动完成"
    API 容器的入口脚本会等待数据库就绪，执行全部数据库迁移，并写入默认的追踪器、状态、优先级和元数据预设。使用 Docker 部署时，**不需要**手动运行 `migrate` 或 `seed`：`api` 服务状态变为 healthy 时，数据库已经准备就绪。

## 2. 创建第一个管理员用户 {#2-create-the-first-admin-user}

第一个账户没有公开注册入口，需要在命令行创建：

```bash
docker compose exec api python -m specivo.cli.admin create \
  --login admin --email you@example.com --password 'choose-a-strong-one'
```

请使用你能收到邮件的真实地址，并设置一个强密码。之后这个账户就可以在界面里创建项目、邀请其他用户，并管理一切。

## 3. 登录 {#3-sign-in}

打开 **http://localhost:9933**（或 `http://your-specivo-host:9933`），用刚设置的登录名和密码登录。接下来，按照 [上手前 10 分钟](../getting-started/first-10-minutes.md) 创建一个项目和第一个工作项（Issue）。

## 上生产环境之前 {#before-you-go-to-production}

默认配置是为本地快速启动调校的，不适合直接对外部署。有三件事需要留意：

!!! warning "妥善保管 SECRET_KEY"
    没有默认密钥：只有 `.env` 中设置了 `SECRET_KEY`，整套服务才能启动。不要泄露它，备份数据库时一并备份它，并且绝不要在已运行的实例上修改它。`POSTGRES_PASSWORD` 也是如此：PostgreSQL 只在首次创建数据库时应用这个密码，之后如果要改，必须同时在数据库内部修改。详见[配置](configuration.md#secrets-secret_key)。

!!! tip "固定版本"
    `latest` 适合试用，但正式部署时应固定到某个具体版本，让每次升级都是有意为之。在 `.env` 中设置 `SPECIVO_VERSION`（例如 `SPECIVO_VERSION=0.1.10`），然后重新运行 `docker compose up -d`。

!!! tip "按主机规格调整数据库"
    内置的 PostgreSQL 默认使用 `small` 配置档，在 2 GB 内存的主机上可以安全运行。主机内存达到 8 GB 或以上时，在 `.env` 中设置 `DB_PROFILE=medium`（32 GB 起可设为 `large`，并同时设置 `DB_SHM_SIZE=4g`），然后运行 `docker compose up -d`。详见 [PostgreSQL 配置档](configuration.md#postgresql-profiles)。

准备加固部署时，请通读[配置](configuration.md)一文，其中涵盖机密管理、注册模式、CORS、SMTP，以及如何连接外部数据库。

## 停止与重启 {#stopping-and-restarting}

```bash
docker compose stop      # stop the stack, keep data
docker compose up -d     # start it again
docker compose down      # stop and remove containers (data in SPECIVO_DATA_DIR is kept)
```

数据保存在 `SPECIVO_DATA_DIR`（默认 `./specivo-data`）中，所以 `down` 不会清除数据。在正式依赖这套安装之前，请先阅读 [备份与恢复](backup-restore.md)。
