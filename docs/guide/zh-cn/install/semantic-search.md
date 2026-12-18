---
description: 介绍 Specivo 语义搜索的工作原理与运行方式，包括向量嵌入的用途、默认模型 multilingual-e5-small、安装与回填、离线配置、更换模型和故障排查。
---

# 语义搜索与向量嵌入 {#semantic-search-and-embeddings}

Specivo 有两种搜索方式。**关键词搜索** 按字词匹配；**语义搜索** 按含义匹配，需要在你的服务器上运行一个 *嵌入模型*。本页说明这个模型的作用、如何启用、如何让它持续正常工作，以及出问题时怎么办。

本页内容全部是可选的。没有嵌入模型，Specivo 照常工作，关键词搜索仍然按字词查找内容。

## 向量嵌入的用途 {#what-embeddings-are-for}

向量嵌入是一组数字（默认模型为 384 个），代表一段文本的含义。含义相近的文本得到相近的数字，即使它们没有任何相同的词。Specivo 为每个内容 *分块*（chunk）存储一个向量嵌入，并把你的搜索词与它们比较。

向量嵌入 **只用于搜索**。Specivo 的其他功能，例如通知、“相关工作项（Issue）”或看板，都不使用它。

### 关键词、语义与混合 {#keyword-semantic-and-hybrid}

| 模式 | 查找方式 | 适用场景 | 是否需要模型 |
|---|---|---|---|
| **关键词** | PostgreSQL 全文搜索：把你输入的词按项目的搜索语言还原为词干后匹配 | 精确的名称、错误信息、ID | 不需要 |
| **语义** | 与搜索词在含义上的接近程度 | 搜“认证流程”能找到关于“登录步骤”的工作项 | 需要 |
| **混合** | 两种都运行并合并两份排名，两边都命中的结果排到最前 | 所有场景；面向人的默认模式 | 需要（用于语义那一半） |

`ACME-42` 这样的工作项编号在任何模式下都直接匹配并排在最前，有没有模型都一样。

关键词搜索对每一类结果（工作项、维基页面、评论、文件、决策）最多统计 1,000 条匹配。超过之后，结果数和筛选标签页显示 **1000+**，REST API 返回 `total_count: 1000` 和 `total_is_lower_bound: true`，MCP 显示 `1000+ total`。当一个词在某一类中匹配超过约 1,200 条时，只对其中最新的条目排名：要找到更早的条目，再加一个词，或者把范围缩小到某个项目。

各模式的提供位置：

- **网页搜索页面** 提供 *混合*（默认）和 *关键词* 两种模式，没有账号的人也能用，范围是他们可以阅读的公开项目。嵌入查询要消耗 CPU，所以搜索改为按客户端地址限流，参见[搜索速率限制](configuration.md#search-rate-limits)。
- **REST API**（`GET /api/v1/search/`）接受 `mode=keyword`（默认）、`semantic` 或 `hybrid`。
- 通过 MCP 接入的 **AI 智能体**（AI agent）默认使用 `hybrid`，除非它们指定其他模式。参见[智能体能做什么](../ai-agents/capabilities.md)。

### 没有模型会失去什么 {#what-you-lose-without-a-model}

不会出故障，也不会报错。混合搜索会悄悄变成关键词搜索，语义搜索只返回你输入了编号的工作项。大家仍然能按字词找到工作内容，但无法按含义查找：搜索“认证流程”不会找出主题为“登录步骤”的工作项。

### 索引哪些内容 {#what-gets-indexed}

内容被切成分块，每个分块得到一个向量嵌入：

| 内容 | 分块 |
|---|---|
| 工作项 | 一个分块：主题加上描述 |
| 维基页面（Wiki） | 每个章节一个分块（在 `#`、`##` 和 `###` 标题处切分，代码块保持完整），每个分块前面加上页面标题。过小的章节会合并，超过约 1,500 个字符的章节会再拆分 |
| 评论 | 每条评论一个分块，前提是评论至少有 `SEARCH_MIN_COMMENT_LENGTH` 个字符（默认 20）。通过 API 密钥或由服务账户写的评论默认跳过 |
| 附件 | 一个分块，包含文件名和描述；附件带有提取的文本和 AI 描述时，也一并包含 |

模型最多读取一个分块的 512 个 token（大约是前 2,000 个字符）；长分块的其余部分不影响它的向量嵌入。

相关设置都在 `.env` 中：

| 变量 | 默认值 | 作用 |
|---|---|---|
| `SEARCH_INDEX_COMMENTS` | `true` | 设为 `false` 则不再索引评论 |
| `SEARCH_MIN_COMMENT_LENGTH` | `20` | 短于该长度的评论不索引 |
| `SEARCH_EXCLUDE_BOT_COMMENTS` | `true` | 通过 API 密钥或由服务账户发表的评论不索引 |

### 向量索引 {#vector-index}

向量嵌入通过 pgvector 存储在 PostgreSQL 中，采用半精度向量（`halfvec`，体积是全精度的一半，对排名没有明显影响）。每个嵌入模型在嵌入表中有自己的分区和自己的 **HNSW 索引**，因此语义搜索和混合搜索不必把查询与每一个已存储的向量嵌入逐一比较，就能找到最近的分块。向量大小不超过 4,000 个数字的模型都会建立索引，两个模型绝不共用索引。删除模型会立即删除它的分区，连同其中的全部向量（参见[更换模型](#changing-the-model)）。

每个向量嵌入还带有它所属的项目，因此搜索只从读者能读到内容的项目中读取候选：

- 这些项目中已嵌入的分块不超过 50,000 个时，搜索把查询与其中每一个分块比较。在这个规模下这样做很快，而且能找到所有匹配。
- 否则，它从索引读取这些项目中最近的分块：pgvector 在遍历索引时会跳过其他项目的向量，因此限定在某个项目内的搜索，或者在大型实例中只能看到少数几个项目的人所做的搜索，开销与管理员的搜索大致相同。
- 管理员搜索所有项目时，读取索引不带项目条件。

然后，搜索去掉读者在这些项目中无权查看的内容：私有工作项和私有备注、回收站中的页面、已关闭的模块。每条命中都会与工作项、评论或页面的当前状态核对，因此刚移到另一个项目的条目绝不会出现在原来的项目中。如果候选中可见的太少，搜索会从索引读取更大的范围，最多 10,000 个分块。如果仍然不够（当筛选条件、范围或标签只留下很少的候选时就会这样，例如状态筛选、只搜评论、只能看到自己工作项的人），搜索会把查询与仍可能匹配的每一个分块比较一次，使分页和总数一致：

- 搜索带有自己的筛选条件时（状态、追踪器或负责人等工作项筛选、标签、只搜评论这样的范围），比较该筛选条件留下的条目的分块：该状态的工作项、全部评论；
- 否则，比较读者所在项目的每一个分块（管理员搜索所有项目时：该模型的全部分块）。

只有当这些分块不超过 200,000 个时，它才这样做。超过之后，这种比较的开销会随实例内容增多而增长，因此搜索改为返回范围最大的那次索引读取找到的结果。留下不超过 50,000 个分块的筛选条件会完全跳过索引：搜索从一开始就把查询与其中每一个分块比较。所以选择性强的筛选条件（例如只有少数工作项处于的某个状态）无论实例多大，都能找到真正最近的匹配及其准确数量。在“全部”搜索中，工作项筛选不会缩小其他类别的结果（维基页面、评论、附件）：它们仍然计入分块数。统计筛选条件留下的分块数时，适用与搜索相同的时间限制；超时的统计按“太多”处理，于是搜索读取索引，总数为下限。

#### 语义搜索的总数 {#the-total-of-a-semantic-search}

搜索绝不会通过把查询与大型实例的每一个向量嵌入比较来统计匹配数。总数来自与结果相同的读取：

- 搜索把查询与读者所在项目的每一个分块比较过时（分块很少，或者上面所说的最后一次比较），总数是准确的。
- 搜索读取了索引时，总数是已读取分块中可见匹配的数量。如果这次读取覆盖了所有可能匹配的分块，总数就是准确的：最后读到的分块已经明显低于[最低相似度](#minimum-similarity)（低 0.02：索引返回分块的顺序只是大致有序，刚好停在略低于最低值处的读取可能漏掉一两个），或者索引中的分块比请求的数量少。否则更远处可能还有匹配。如果第一页是由较小范围的读取填满的，搜索会再读取一次最大范围（10,000 个分块）来计数，因此总数要么是准确的，要么达到该范围所能统计的最大值。
- 可能还有更多匹配时，总数是一个**下限**：REST 响应中 `total_is_lower_bound` 为 true，搜索页面和 MCP 的 `search` 工具会显示为例如 `120+`。只要还有结果，就可以继续翻页。

最后一次精确比较或统计超时时，总数也是下限：每一条语义搜索语句都适用与关键词搜索相同的时间限制。

混合搜索统计其融合列表中的结果，每个列表最多包含 100 条关键词命中和 100 条语义命中。任一列表已满，或者其语义部分如上所述提前停止时，它的总数是下限；这时搜索页面上按类别（工作项、维基页面、评论）显示的数量也会带 `+`，因为它们统计的是相同的列表。

带过滤条件的索引扫描在得到候选之前，要访问比不带过滤条件时更多的索引条目：对于所在项目只占大型实例一小部分的读者，最多 640,000 个。pgvector 还会在内存用量达到 `work_mem` 乘以 `hnsw.scan_mem_multiplier` 时结束扫描；搜索会在自己的事务中调高这个倍数，让条目上限成为结束扫描的条件，范围最大的扫描约占 150 MB。这样的扫描需要几秒钟。

索引需要 pgvector **0.8 或更高版本**，因为要用到它的迭代索引扫描；随附的数据库镜像已经满足。在更旧的 pgvector 上，搜索会比较每一个向量嵌入，并且每个进程记录一次警告日志。

| 变量 | 默认值 | 作用 |
|---|---|---|
| `SEARCH_HNSW_EF_SEARCH` | `100` | pgvector 每次索引扫描保留的候选数（`hnsw.ef_search`）。值越高，越能可靠地找到真正最近的分块，但会损失一些速度 |
| `SEARCH_SEMANTIC_OVERFETCH` | `4` | 去掉不可见分块之前，为每个所需结果读取的最近分块数。如果很多读者只能看到其所在项目的一部分内容（只能看自己的工作项、看不到私有工作项），就调高它 |

索引查找是近似的：在大型实例上，一个相近的匹配结果的排名可能与精确比较相差一两位。调高 `SEARCH_HNSW_EF_SEARCH` 可以缩小这种差异。

#### 建立索引 {#building-the-index}

模型的索引基于已存储的向量建立一次：在某个模型的首次回填创建其存储时，或者重建丢失的索引时。有两个设置控制建立过程：

| 变量 | 默认值 | 作用 |
|---|---|---|
| `VECTOR_INDEX_BUILD_MEMORY` | `256MB` | 建立索引所用的内存（`maintenance_work_mem`，例如 `1GB`，至少 `64MB`）。图能完全放进内存时，建立速度会快好几倍。在我们的测试中，`1GB` 能容纳约 740,000 个 384 维向量的图，因此 100 万个向量约需 1.4 GB |
| `VECTOR_INDEX_BUILD_PARALLEL_WORKERS` | `0` | 建立索引可以使用的额外进程数（`max_parallel_maintenance_workers`，最多 `64`，仍受服务器 `max_parallel_workers` 的限制）。`0` 表示在一个进程中建立 |

并行建立时，图保存在共享内存中，大小约等于建立所用的内存，位于数据库容器的 `/dev/shm`。Docker 默认只给容器 64 MB 的 `/dev/shm`，所以默认设置不使用并行进程。随附的 `db` 服务根据 `DB_SHM_SIZE`（默认 `1g`）设置 `shm_size`；开启并行进程之前，把它设得比 `VECTOR_INDEX_BUILD_MEMORY` 更大，并确认数据库容器有这么多富余内存。内存放不进 `/dev/shm` 的并行建立会失败，启动它的回填也会随之失败。这些设置由 `api` 容器（seed）和 worker（回填）读取。使用自己的数据库时，在那台服务器上配置 `/dev/shm` 的大小。

搜索读取的是整个嵌入表的查询规划器统计信息。PostgreSQL 的 autovacuum 会维护每个模型分区的统计信息，但从不维护它们所属的表本身，因此一个 worker 任务每天对它执行一次 analyze（`analyze-vector-tables`，UTC 04:00）；如果从未执行过，seed 会在启动时执行一次；每次回填结束后也会执行。

### 最低相似度 {#minimum-similarity}

任何查询都有最近的分块，哪怕它与你的内容毫无关系。所以语义搜索只在分块与查询的相似度达到最低值时才把它算作命中。低于该值的分块不出现在结果中，也不计入结果数；没有真正匹配的查询会显示普通的“无结果”页面。

相似度是两个向量嵌入的余弦相似度，范围从 -1 到 1；它也是 REST API 在 `semantic` 模式下为每条结果返回的 `score`。相关文本和无关文本各能得多少分取决于模型，所以除非你自己设置，最低值由模型决定：

| 模型 | 默认最低值 |
|---|---|
| `multilingual-e5-small` 及 E5 系列的其他模型 | `0.82` |
| 其他任何模型 | 无：每个最近的分块都算命中 |

E5 模型给任何一对文本的打分都偏高，大约在 0.7 到 0.9 之间。在工作项和维基文本上实测，搜索某个分块确实描述的内容时，得分为 0.81 到 0.89（通常为 0.87）；与内容无关的搜索（菜谱、体育、随机字母，或 “trash” 这样的单个词）最高只到 0.81。默认值就设在略高于这个数的位置。

在 **混合** 搜索中，最低值只作用于语义那一半。所有关键词匹配都保留；仅凭含义找到的结果必须达到最低值。

| 变量 | 默认值 | 作用 |
|---|---|---|
| `SEARCH_SEMANTIC_MIN_SIMILARITY` | 未设置（使用模型的默认值） | 最低余弦相似度，范围从 `-1` 到 `1`。如果语义搜索漏掉了措辞不够贴近的匹配，就调低；如果仍然出现无关结果，就调高。`-1` 表示关闭这个阈值 |

要针对你的内容调整它，先临时设为 `-1` 并重启 `api` 容器。然后通过 REST API（`GET /api/v1/search/?q=...&mode=semantic`）搜索几个你确定存在的内容和几个应该搜不到的内容，比较排在前面的结果的 `score`。把变量设在这两组分数之间，再重启一次。

## 默认模型 {#the-default-model}

| | |
|---|---|
| 名称 | `multilingual-e5-small`（来自 Hugging Face 上的 `intfloat/multilingual-e5-small` 仓库，MIT 许可证），固定在修订版本 `fd1525a9fd15` |
| 格式 | ONNX，通过 ONNX Runtime 在 CPU 上运行。不需要 GPU、外部服务或 API 密钥 |
| 大小 | 下载约 487 MB：模型文件约 470 MB，分词器约 17 MB |
| 向量大小 | 每个分块 384 个数字 |
| 语言 | 约 100 种 |
| 相似度 | 余弦相似度，基于长度归一化的向量 |

这个模型是一个输入文本、输出数字的网络。Specivo 会自动加上该模型系列要求的前缀：内容加 `passage: `，搜索文本加 `query: `。你不需要自己处理。

### 存放位置 {#where-it-lives}

模型 **不** 在 Docker 镜像里，**不** 在发布包里，也 **不会** 在首次使用时自动下载。你需要把模型文件放到数据目录下的 `models` 文件夹中：

```
<SPECIVO_DATA_DIR>/models/multilingual-e5-small.onnx
<SPECIVO_DATA_DIR>/models/tokenizer.json
```

`SPECIVO_DATA_DIR` 默认为 `./specivo-data`，Docker Compose 把它挂载到 `api`、`celery-worker` 和 `celery-embeddings` 容器的 `/app/data`，因此文件位于 `/app/data/models/`。数据目录的常规[备份](backup-restore.md)也会包含它们。

Specivo 只读取这两个文件，下载命令也只获取这两个文件。

**没有启用或停用的设置**。文件存在就是开关。Specivo 每次需要向量嵌入时都会查找这些文件，所以添加文件后不必重启。全新安装时模型已经在数据库中注册好了（由 entrypoint 完成），所以只需要添加文件。

### CPU 与内存 {#cpu-and-memory}

- 模型在某个进程首次使用它时加载到内存，之后一直驻留。每个执行嵌入的进程至少要预留模型文件大小的内存。这只涉及 `celery-embeddings` 容器：它嵌入内容，也替 `api` 嵌入搜索查询（见[搜索查询在哪里嵌入](configuration.md#query-embedding)），所以 `api` 从不加载模型。嵌入任务进入单独的队列（`embeddings`），只有 `celery-embeddings` 读取它，并且默认只运行 **1 个进程**，所以无论有多少核，内存中只保留一份模型。通用的 `celery-worker` 从不加载模型。请在你的主机上实测；小团队符合[概览](index.md)中 2 核 CPU / 2 到 4 GB 内存的建议。
- 要在大型主机上加快嵌入，在 `.env` 中设置 `EMBEDDING_WORKER_CONCURRENCY`（默认 `1`）；每多一个进程就多占一份模型的内存。要让通用 worker 执行嵌入而不使用单独的容器，设置 `EMBEDDING_QUEUE=celery` 并停止 `celery-embeddings`。修改其中任何一项后都要重启整套服务。
- 推理默认使用 **2 个 CPU 线程**。在 `.env` 中设置 `EMBEDDING_ONNX_THREADS` 可以修改：数值越高，索引越快，占用的 CPU 也越多；`0` 表示让模型使用所有核。修改后重启整套服务。
- 嵌入一次搜索查询只处理一段很短的文本，开销很小：几十毫秒，加上与 worker 往返约 1 毫秒。为大型实例建立索引才是重负载（参见[为已有内容建立索引](#index-existing-content)）。`celery-embeddings` 停止期间，混合搜索的效果与关键词搜索相同。

## 启用 {#turn-it-on}

1. **下载模型** 到数据目录，在运行中的 `api` 容器内执行：

    ```bash
    docker compose exec api python -m specivo.cli.download_model
    ```

    `make download-model` 执行的是同一条命令，在代码检出目录或发布包中都可以运行。它要求 `api` 容器能访问 `huggingface.co`（使用代理时，为容器设置 `HTTPS_PROXY`），并写入 `/app/data/models`，即主机上的 `<SPECIVO_DATA_DIR>/models`。每个文件都来自固定的修订版本，并在替换任何现有文件之前校验 SHA-256；校验失败的文件会被丢弃，命令以错误退出。已经存在且校验和正确的文件会跳过，所以可以放心重复运行。加上 `--force` 则无论如何都重新下载。主机离线时，命令会停止并列出文件及其 URL 和校验和。

    `scripts/download-model.sh`（在代码仓库和发布包中）可以在没有 Docker 的主机上完成同样的事，例如为物理隔离（air-gapped）的服务器准备文件：`bash scripts/download-model.sh /path/to/models`。它需要 `curl`，以及 `sha256sum` 或 `shasum`。

2. **为已有内容建立索引**（见下文）。新内容按[内容如何被索引](#how-content-is-indexed)中的说明自动处理。

3. **检查是否生效**（见下文）。

主机无法联网时，在一台联网的机器上下载，再把 `models` 文件夹复制过去，详见[离线部署](air-gapped.md#semantic-search-offline)。

## 内容如何被索引 {#how-content-is-indexed}

索引分两步完成，只有第二步需要模型。

1. **分块，立即完成**。工作项、维基页面、评论或附件被创建、编辑或删除时，它的分块会在这次变更所在的同一个数据库事务中写入、替换或删除。关键词搜索马上就能读到。这一步不需要模型，也不需要 worker，开销很小，不会拖慢保存。
2. **向量嵌入，几秒之后**。变更保存后，Specivo 为 `celery-embeddings` worker 排入一个任务，由它嵌入新的分块。任务执行完后，语义搜索和混合搜索就能找到这些内容，通常只需几秒。连续的快速编辑通常只按最新文本嵌入一次。

编辑只会重写文本有变化的分块。编辑长维基页面中的一个章节，只会替换该章节的分块并重新嵌入；其他分块保留原有的向量嵌入，即使上方新增的章节把它们往下挤了（它们只更新位置）。没有改动的保存不写入任何内容。有两种例外会重写页面的全部分块：重命名页面（每个分块都以标题开头），以及改变了小章节合并方式的编辑（见上表），这可能把它之后的章节移到其他分块中。

这涵盖了内容变更的所有途径：Web 界面、REST API、通过 MCP 接入的智能体、重复任务、把工作项移到另一个项目（它的分块、评论和附件随之移动），以及引用了工作项的提交信息。导入会在运行结束时为它带入的全部内容建立索引。

| 事件 | 关键词搜索 | 语义搜索 |
|---|---|---|
| 工作项、维基页面、评论或附件被创建或编辑 | 立即生效 | worker 完成嵌入后生效 |
| 其中某一项被删除，或维基页面被移入回收站 | 立即消失 | 立即消失 |
| 维基页面从回收站恢复 | 立即生效 | worker 完成嵌入后生效 |
| 评论被设为私有 | 立即对无权查看私有评论的人隐藏 | 同左 |

需要了解的几点：

- **语义索引要求 `celery-embeddings` worker 处于运行状态**。标准的 Compose 文件会启动它。没有它，关键词搜索仍然能找到所有内容，但新增和编辑过的内容要等 worker（或下文的回填）处理之后，语义搜索才能找到。排队的任务保存在 Valkey 中，worker 恢复后继续执行。
- **没有模型文件时不会排入任何任务**。分块仍然会写入，所以关键词搜索是完整的。之后添加文件时，运行一次回填，嵌入这期间写入的内容。嵌入 worker 启动时会在日志中说明语义索引是否开启。
- 如果保存变更时无法连接 Valkey，变更仍会保存，并且可以通过关键词搜索到；`api` 会记录一条警告，内容留待回填时嵌入。
- 索引问题以警告级别记录，并带有内容类型及其 ID。它们绝不会导致保存本身失败。
- 上面的评论设置在评论写入和编辑时生效。之后修改这些设置，只影响此后写入或编辑的评论；要让它们也作用于更早的评论，运行回填。

## 为已有内容建立索引 {#index-existing-content}

回填会遍历每个工作项、维基页面、评论和附件，让它们的分块与内容和当前设置保持一致，并为还没有向量嵌入的分块生成嵌入。它会索引每一个附件，不管有没有描述，也不管附件挂在工作项、评论还是维基页面上。它会删除按当前评论设置应排除的评论的分块，以及已不存在的条目的分块。你可以随时放心地重复运行：文本没有变化的分块会保留原有的向量嵌入。添加模型文件之后要运行一次，修改评论设置之后也要运行一次。日常不需要运行，因为新增和编辑的内容在保存时就会被索引。

```bash
docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings
```

`make backfill-embeddings` 执行的是同一条命令（用 `make backfill-embeddings ARGS=--reembed` 传递选项）。它在持有模型的 `celery-embeddings` 容器中运行；设置了 `EMBEDDING_QUEUE=celery` 时，加上 `EMBED_SERVICE=celery-worker`。它在前台运行，打印进度，结束时报告做了什么：

```
Chunked 1840 sources into 2312 chunks; removed 3 stale sources.
Embedded 2312 chunks with multilingual-e5-small; 2312 of 2312 chunks now have an embedding.
```

工作成果按小批次保存，所以用 Ctrl+C 中断只会损失很少的进度，之后可以重新开始。耗时随分块数量增长，也取决于 CPU。首次大规模回填请在服务器空闲时运行；如果有富余的核，可以在此期间调高 `EMBEDDING_ONNX_THREADS`。

| 选项 | 作用 |
|---|---|
| `--reembed` | 重新计算每个分块的向量嵌入，而不只是处理没有嵌入的分块。替换模型文件后使用。旧的向量嵌入逐个替换，所以期间语义搜索仍然可用 |
| `--require-model` | 没有可运行的模型时，不做任何事，以退出状态 2 停止。适合用在要求语义搜索已开启的脚本中 |

运行成功时退出状态为 0，有没有模型都一样；有条目无法索引时为 1（日志会逐一列出）。

!!! note "没有模型时只写入关键词分块"
    如果缺少模型文件，回填仍会写入每个分块（关键词搜索只需要这些），但不嵌入任何内容。结束时它会用一条警告说明这一点：*Only keyword-search chunks were written; 0 chunks were embedded and semantic search stays off.*（只写入了关键词搜索分块；嵌入了 0 个分块，语义搜索保持关闭。）要启用语义搜索，添加文件后再运行一次。

管理员也可以通过 `POST /api/v1/admin/embedding-models/{id}/backfill/` 在后台为某个已注册的模型启动回填。它在 `celery-embeddings` worker 上运行，为该模型下还没有嵌入的分块生成嵌入；加上 `?reembed=true` 可重新计算每一个向量嵌入，例如在替换模型文件之后。它不重建分块文本（分块文本在内容保存时就保持最新，上面的命令则会重建它）。如果模型无法在本机运行（例如缺少文件），或者该模型已有回填正在运行，它会返回 `409`。它需要管理员账号；Web 界面中没有对应的按钮。

后台回填每处理 256 个分块提交一次。如果它中途停止，再次启动会从最后一个已提交的批次之后继续；`?restart=true` 则从第一个分块重新开始。可以通过 `GET /api/v1/admin/embedding-models/{id}/backfill/status/` 跟踪进度，参见[长时间运行的维护任务](configuration.md#maintenance-jobs)。

## 检查是否生效 {#check-that-it-works}

1. **文件在不在？**

    ```bash
    docker compose exec api ls -l /app/data/models
    ```

    你应该看到 `multilingual-e5-small.onnx` 和 `tokenizer.json`。

2. **日志是否一致？** 嵌入 worker 启动时会说明语义索引是否开启，每个进程首次加载模型时会记录下面这行日志。模型缺失时，`api` 每次需要嵌入搜索查询都会记录一条警告。

    ```bash
    docker compose logs celery-embeddings api | grep -iE "semantic indexing|embedding model|ONNX model"
    ```

    ```
    Semantic indexing is on: embedding with multilingual-e5-small
    Loaded ONNX model multilingual-e5-small from /app/data/models/multilingual-e5-small.onnx (threads=2)
    Local embedding model 'multilingual-e5-small' is not available (missing ONNX/tokenizer files)
    ```

3. **有内容被索引了吗？** 比较分块数和向量嵌入数。worker 处理完积压后，两者应该接近相等。

    ```bash
    docker compose exec db psql -U specivo specivo -c \
      "SELECT (SELECT count(*) FROM search_chunks) AS chunks,
              (SELECT count(*) FROM chunk_embeddings) AS embeddings;"
    ```

    （如果你改过 `POSTGRES_USER` 和 `POSTGRES_DB`，请换成自己的值。）分块很多而向量嵌入为零，说明分块是在缺少模型文件时生成的，或者 `celery-embeddings` worker 没有运行。检查 worker，添加文件，然后再运行一次回填。

4. **按含义搜索能用吗？** 找一段你确定存在于某个工作项中的内容，换一种说法，用 [API 密钥](../ai-agents/api-keys.md)搜索：

    ```bash
    curl -H "Authorization: Bearer spv_your_api_key_here" \
      "https://your-specivo-host/api/v1/search/?q=sign-in+flow&mode=semantic"
    ```

    如果返回的结果中不包含你输入的词，说明语义搜索在正常工作。

## 更换模型 {#changing-the-model}

**只支持随附的本地模型 `multilingual-e5-small`**。托管的嵌入服务提供商和自带密钥（BYOK）的方式都不可用，也不支持切换到其他模型。没有对应的设置项，也没有对应的界面。

- 模型是 `embedding_models` 表中的行，搜索使用标记为默认的那一个。seed 命令负责注册本地模型（每次 `api` 容器启动时都会运行）。`/api/v1/admin/embedding-models/` 下的管理员 REST API 可以列出模型、删除模型和启动[回填](#index-existing-content)，但不能注册模型。
- 数据库最多允许一个默认模型。如果旧版本留下了多个默认模型，升级到 0.9.0（迁移 0039）时会清除多余的默认标记，保留本地模型。
- 如果默认行指向其他提供商，例如由旧版本注册的提供商，Specivo 会把它当作文件缺失的模型：记录一条警告，不嵌入任何内容，混合搜索返回关键词结果。默认模型不能删除（API 返回 `409`）：先清除它的默认标记（在 `psql` 中执行 `UPDATE embedding_models SET is_default = false WHERE id = <id>;`），通过 API 删除该行，再重启 `api` 容器，让 seed 重新把本地模型设为默认，然后运行回填。
- 通过 API 删除模型（`DELETE /api/v1/admin/embedding-models/{id}/`）会在后台停用它，并返回 `202`。一个 worker 任务在不锁定嵌入表的情况下分离该模型的分区，因此搜索和索引可以照常进行；然后删除这些分区及其向量和索引，再删除模型。可以通过 `GET /api/v1/admin/embedding-models/{id}/retire/status/` 跟踪进度（模型删除后 `job.state` 为 `done`）；在此之前，模型列表把该模型标记为 `retiring`，针对它的回填会被拒绝，seed 也不会动它（不会把它设为默认，也不会重新为它创建存储）。表繁忙时，任务会稍后重试，间隔逐渐拉长（从 30 秒到 30 分钟，总共约三个半小时）；被中断的分离会由下一次尝试完成，其他模型被中断的分离也是如此，因为 PostgreSQL 一次只分离一个表的一个分区。如果仍然失败（`job.state` 为 `failed`），再发送一次 `DELETE`。如果执行任务的 worker 崩溃，任务会被放回队列；如果它仍然丢失了（队列被清空），状态在 45 分钟没有进展后会显示 `stale: true`，再发送一次 `DELETE` 即可重新启动。正在回填的模型要等回填结束后才能删除（`409`）。其他模型的向量不受影响。
- 每次分离的结束阶段以及随后的删除，都会短暂地阻止对搜索分块和模型表的写入：PostgreSQL 要移动被分离表的外键。分离会等待当时正在保存的内容，最多 3 秒；保存内容也会在它后面等待同样长的时间：每次尝试中，一次保存最多会多花 3 秒。未能及时获得锁的分离会让分区处于半分离状态，由下一次尝试完成。
- 如果有人在模型停用期间手动把它设为默认模型，它的行会被保留，并重新获得空的存储，任务则以 `embedding_model_made_default` 失败：为它运行一次[回填](#index-existing-content)。停用请求及其结果、回填的启动都记录在[审计日志](audit-log.md#embedding-models)中。
- 不同模型的向量无法相互比较。每个模型都有自己的[向量索引](#vector-index)，无论向量大小如何；改用另一个模型意味着用它重新嵌入全部内容。如果将来支持这种做法，本页会补充说明。

## 故障排查 {#troubleshooting}

**语义搜索或混合搜索除了关键词结果之外什么也找不到**。
按[检查是否生效](#check-that-it-works)中的列表逐项排查：`/app/data/models` 中的文件、日志行、分块数和向量嵌入数。常见原因有：没有模型文件；文件放错了文件夹（必须是挂载为 `/app/data` 的文件夹 *里面* 的 `models` 文件夹，并且 `.env` 中的 `SPECIVO_DATA_DIR` 对所有容器都必须指向同一位置）；`celery-embeddings` worker 已停止；添加文件后还没有运行过回填。
如果这些都没问题，可能是语义匹配的得分低于[最低相似度](#minimum-similarity)：在 REST API 中查看它们的 `score`，必要时调低 `SEARCH_SEMANTIC_MIN_SIMILARITY`。

**语义搜索返回了与查询毫无关系的结果**。
低于[最低相似度](#minimum-similarity)的结果会被排除，但很短或非常笼统的查询仍然可能达到这个值。把 `SEARCH_SEMANTIC_MIN_SIMILARITY` 稍微调高一点（例如调到 `0.84`），然后重启 `api` 容器。

**我确定存在的结果搜不到，或者看起来是旧的**。
在关键词模式下，确认你能打开该条目：搜索只显示你有权查看的内容，短于 `SEARCH_MIN_COMMENT_LENGTH` 的评论和机器人写的评论不会被索引。在语义模式下，`celery-embeddings` worker 可能还没有嵌入最新的文本；确认它在运行，并查看它的日志中有没有警告。0.9.0 之前产生、从未回填过的内容可能没有向量嵌入；运行回填即可。参见[内容如何被索引](#how-content-is-indexed)。

**模型下载失败**。
*Cannot reach huggingface.co* 表示 `api` 容器无法连接到 Hugging Face。使用代理时，为容器设置 `HTTPS_PROXY`；在防火墙后面时，放行该主机；否则在另一台机器上用 `scripts/download-model.sh` 下载，再把文件复制过来（参见[离线部署](air-gapped.md#semantic-search-offline)）。错误信息会列出两个文件及其 URL 和校验和。*Checksum mismatch* 表示收到的文件不是固定版本的那个文件，例如被代理改动过；该文件已被丢弃，没有替换任何现有文件。下载失败不会留下不完整的文件，再次运行命令时会跳过已经完整的文件。

**索引很慢**。
嵌入在 CPU 上运行，每次模型调用处理 32 个分块。回填期间调高 `EMBEDDING_ONNX_THREADS`，并给 `api` 和 `celery-embeddings` 容器分配更多的核；如果内存够再放一份模型，也可以调高 `EMBEDDING_WORKER_CONCURRENCY`。保存不会变慢：内容在保存之后才由 worker 嵌入，所以集中出现大量变更时，只是语义搜索稍晚一点跟上。

**大型实例上搜索很慢**。
语义搜索从[向量索引](#vector-index)读取最近的分块，所以它的开销随分块数量增长得很慢。检查每个模型的索引是否存在且有效：

    docker compose exec db psql -U specivo -d specivo -c \
      "SELECT m.name, x.indisvalid FROM embedding_models m
         LEFT JOIN pg_index x ON x.indexrelid = to_regclass('ix_chunk_embeddings_m' || m.id || '_hnsw')"

结果应该是 `t`。`indisvalid` 为空表示索引缺失：启动一次[回填](#index-existing-content)，它会建立索引（建立期间内容保存会等待）。`f` 表示索引已损坏；在同一个 `psql` 中执行 `REINDEX INDEX CONCURRENTLY ix_chunk_embeddings_m<id>_hnsw`，可以在不阻塞搜索的情况下重建。还要检查 pgvector 的版本（`SELECT extversion FROM pg_extension WHERE extname = 'vector'`）：0.8 之前的版本不会使用索引。还要检查向量嵌入是否带有项目索引（`\d chunk_embeddings` 会列出 `ix_chunk_embeddings_project_id`）；没有它，分块很少的读者搜索会很慢。索引就绪之后，慢的情形是读者只能看到其所在项目的一部分内容（例如只能看自己的工作项），因为搜索会不断扩大候选集，直到凑够他们可以查看的结果；调高 `SEARCH_SEMANTIC_OVERFETCH` 可以用更少的步数达到。混合搜索还会运行一次关键词搜索，这往往占它耗时的大头。

**`celery-embeddings` 容器占用大量内存**。
模型在每个进程首次执行嵌入时加载，之后一直驻留。这是正常现象：仅模型文件就有约 470 MB。`celery-embeddings` 默认运行 1 个进程；如果你调高过 `EMBEDDING_WORKER_CONCURRENCY`，把它调低。如果内存仍然紧张，给容器分配更多内存，或者不放模型文件，只使用关键词搜索。通用的 `celery-worker` 不会加载模型；如果它加载了，检查 `EMBEDDING_QUEUE` 是否被设成了 `celery`。除非设置了 `SEARCH_QUERY_EMBEDDER=local`，`api` 也不会加载模型。出于同样的原因，回填命令在 `celery-embeddings` 中运行；请在那里运行它，而不是在 `api` 中。

**混合搜索只找到关键词匹配，`api` 日志说嵌入 worker 没有回答**。
`api` 会向 `celery-embeddings` 请求每个新查询的向量。`No embeddings worker answers ...` 表示没有 worker 在运行：检查 `docker compose ps celery-embeddings` 及其日志。`... did not answer a search query embedding within ...` 表示它在运行但太慢：刚启动时它仍在加载模型（就绪后日志会出现 `Answering search query embeddings for the API`），或者在核数较少的主机上很忙。如果经常出现，调高 `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS`。`... gave no vector for a search query (...)` 会给出原因：`unavailable`（该容器中缺少模型文件）、`other_model`（`api` 和 worker 看到的模型不同；更换模型后两者都要重启）。如果 `api` 和 worker 的 `SECRET_KEY` 不同，`api` 日志会出现上面的超时消息，worker 日志会出现 `Dropped a query embedding request this worker cannot read`：请给两者设置相同的 `SECRET_KEY`。worker 无法嵌入时会记录 `Not answering search query embeddings yet: ...`。见[搜索查询在哪里嵌入](configuration.md#query-embedding)。
