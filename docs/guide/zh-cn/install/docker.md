---
description: 用 Docker 安装 Specivo：克隆仓库、运行 docker compose up、创建第一个管理员账户，然后通过 9933 端口登录。
---

# Docker 快速上手 {#quick-start-with-docker}

这是运行 Specivo 的推荐方式。你需要克隆仓库（取 compose 文件和 nginx 配置）、启动整个服务栈，再创建第一个管理员用户。应用镜像从 Docker Hub（或 GitHub Container Registry，见下文）拉取，无需自行构建。

## 1. 克隆并启动 {#1-clone-and-start}

```bash
git clone https://github.com/specivo/specivo.git
cd specivo
[ -e .env ] || (umask 077; printf 'SECRET_KEY=%s\nPOSTGRES_PASSWORD=%s\nVALKEY_PASSWORD=%s\n' "$(openssl rand -hex 64)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > .env)
docker compose up -d
```

第二行会把三个新的随机机密写入 `.env`：`SECRET_KEY`、内置 PostgreSQL 的密码（`POSTGRES_PASSWORD`）和内置 Valkey 的密码（`VALKEY_PASSWORD`）。没有它们，Compose 会拒绝启动：它们没有任何内置默认值。密钥用于签名登录令牌并加密 Specivo 存储的机密；数据库和缓存服务器只接受各自的密码。请保留这个文件，参见[配置](configuration.md#secrets-secret_key)。更想用问答的方式？`make configure` 会询问端口、数据目录和第一个管理员，并为你写出完整的 `.env`。

`docker compose up -d` 会拉取 `specivo/specivo:latest`（以及 Postgres、Valkey 和 nginx 镜像），然后在后台启动所有服务。首次运行需要等待镜像下载，稍等片刻即可。

!!! tip "Docker Hub 被屏蔽或速度很慢？"
    每个发布版本也会同步发布到 GitHub Container Registry，地址为 `ghcr.io/specivo/specivo`，标签和镜像摘要与 Docker Hub 完全一致。要从那里拉取，在运行 `docker compose up -d` 之前，把下面这行写进 `.env`（与 `docker-compose.yml` 放在同一目录）：

    ```bash
    SPECIVO_IMAGE=ghcr.io/specivo/specivo
    ```

    这不需要 GitHub 账号。Postgres、Valkey 和 nginx 镜像仍然来自 Docker Hub；如果 Docker Hub 无法访问，请为它们配置镜像加速源。

可以这样查看启动过程：

```bash
docker compose ps
docker compose logs -f api
```

!!! note "迁移和种子数据会自动完成"
    API 容器的入口脚本会等待数据库就绪，应用全部迁移，并写入默认的追踪器（Tracker）、状态、优先级和元数据预设。走 Docker 路线时，你**不需要**手动运行 `migrate` 或 `seed`：等 `api` 服务进入健康状态，数据库就已经准备好了。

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

默认配置是为快速本地体验调优的，不适合对外部署。有三处需要留意：

!!! warning "保管好你的 SECRET_KEY"
    没有默认密钥：部署栈只会用你的 `.env` 中的 `SECRET_KEY` 启动。不要与他人分享它，要和数据库一起备份，也不要在运行中的安装上更换它。`POSTGRES_PASSWORD` 也一样：PostgreSQL 只在首次创建数据库时应用它，之后不要只改 `.env` 而不在数据库中同时修改。参见 [配置](configuration.md#secrets-secret_key)。

!!! tip "锁定版本"
    `latest` 方便试用，但正式部署应锁定到具体版本，让每次升级都是有意为之。在 `.env` 中设置 `SPECIVO_VERSION`（例如 `SPECIVO_VERSION=0.1.10`），然后重新运行 `docker compose up -d`。

!!! tip "按主机规格配置数据库"
    自带的 PostgreSQL 默认使用 `small` 设置档位，在 2 GB 内存的主机上也能安全运行。主机内存达到 8 GB 或以上时，在 `.env` 中设置 `DB_PROFILE=medium`（32 GB 起可设为 `large`，同时设置 `DB_SHM_SIZE=4g`），然后运行 `docker compose up -d`。参见 [PostgreSQL 设置档位](configuration.md#postgresql-profiles)。

准备加固安装时，请通读 [配置](configuration.md)，其中涵盖密钥、注册模式、CORS、SMTP，以及如何接入外部数据库。

## 停止与重启 {#stopping-and-restarting}

```bash
docker compose stop      # stop the stack, keep data
docker compose up -d     # start it again
docker compose down      # stop and remove containers (data in SPECIVO_DATA_DIR is kept)
```

数据保存在 `SPECIVO_DATA_DIR`（默认 `./specivo-data`）中，所以 `down` 不会清除数据。在正式依赖这套安装之前，请先阅读 [备份与恢复](backup-restore.md)。
