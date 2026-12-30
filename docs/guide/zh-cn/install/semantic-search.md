---
description: 介绍 Specivo 语义搜索的工作原理与运行方式，包括向量嵌入的用途、默认模型 multilingual-e5-small、安装与回填、离线配置、更换模型和故障排查。
---

# 语义搜索与向量嵌入 {#semantic-search-and-embeddings}

Specivo 有两种搜索方式。**关键词搜索** 按字词匹配**；语义搜索** 按含义匹配，需要在你的服务器上运行一个 *嵌入模型*。本页说明这个模型的作用、如何启用、如何让它持续正常工作，以及出问题时怎么办。

本页内容全部是可选的。没有嵌入模型，Specivo 照常工作，关键词搜索仍然按字词查找内容。

## 向量嵌入的用途 {#what-embeddings-are-for}

向量嵌入是一组数字（默认模型为 384 个），代表一段文本的含义。含义相近的文本得到相近的数字，即使它们没有任何相同的词。Specivo 为每个内容 *分块*（chunk）存储一个向量嵌入，并把你的搜索词与它们比较。

向量嵌入 **只用于搜索**。Specivo 的其他功能，例如通知、“相关工作项（Issue）”或看板，都不使用它。

### 关键词、语义与混合 {#keyword-semantic-and-hybrid}

| 模式 | 查找方式 | 适用场景 | 是否需要模型 |
|---|---|---|---|
| **关键词** | PostgreSQL 全文搜索：按项目的搜索语言把你输入的词还原为词干后匹配 | 精确的名称、错误信息、ID | 否 |
| **语义** | 按含义与你输入内容的接近程度 | 搜索“auth flow”能找到讲“login sequence”的工作项 | 是 |
| **混合** | 两种方式都运行，再合并两份排名，两边都命中的结果排到最前 | 所有场景；面向人的默认模式 | 是，语义部分需要 |

`ACME-42` 这样的工作项编号在所有模式下都会直接匹配并排在最前，有没有模型都一样。

关键词搜索对每一类内容（工作项、维基页面、评论、文件、决策）最多统计 1,000 条匹配。超过之后，结果数和筛选标签页显示 **1000+**，REST API 返回 `total_count: 1000` 和 `total_is_lower_bound: true`，MCP 则显示 `1000+ total`。如果一个词在某一类内容中匹配了大约 1,200 条以上，就只对其中最新的部分排序：再加一个词，或者把范围缩小到某个项目，才能找到更早的内容。

各模式的提供位置：

- **网页搜索页面** 提供 *混合*（默认）和 *关键词* 两种模式，没有账户的人也能用，搜索范围是他们可以阅读的公开项目。为查询生成向量嵌入要消耗 CPU，因此改为按客户端地址限制搜索频率，参见[搜索速率限制](configuration.md#search-rate-limits)。
- **REST API**（`GET /api/v1/search/`）接受 `mode=keyword`（默认）、`semantic` 或 `hybrid`。
- **AI 智能体** 通过 MCP 搜索时默认使用 `hybrid`，除非它们指定其他模式。参见[智能体能做什么](../ai-agents/capabilities.md)。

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
| 会议和群聊 | 每轮发言一个分块：同一发言人的连续段落，最多约 1,500 个字符；在群聊中，超过五分钟的停顿会结束一轮发言。消息附件的文本也包含在内 |

模型最多读取一个分块的 512 个 token（大约是前 2,000 个字符）；长分块的其余部分不影响它的向量嵌入。

相关设置都在 `.env` 中：

| 变量 | 默认值 | 作用 |
|---|---|---|
| `SEARCH_INDEX_COMMENTS` | `true` | 设为 `false` 则不再索引评论 |
| `SEARCH_MIN_COMMENT_LENGTH` | `20` | 短于该长度的评论不索引 |
| `SEARCH_EXCLUDE_BOT_COMMENTS` | `true` | 通过 API 密钥或由服务账户发表的评论不索引 |
| `CONVERSATION_EMBEDDINGS` | `recent` | 会议和群聊的哪些分块生成向量嵌入：`recent` 表示最近 12 个月，`all` 表示全部，`off` 表示不生成。无论如何设置，关键词搜索都覆盖全部分块 |

会议和群聊的分块及其向量嵌入与其他内容分开存放在月度分区中。段落被编辑、遮蔽或删除时，其分块以及对应的所有向量嵌入会在同一步骤中替换或移除，而不是由之后的任务处理。

### 向量索引 {#vector-index}

向量嵌入通过 pgvector 存储在 PostgreSQL 中，采用半精度向量（`halfvec`，体积是全精度的一半，对排序没有可察觉的影响）。每个嵌入模型在嵌入表中都有自己的分区和自己的 **HNSW 索引**，因此语义搜索和混合搜索不必把查询与每一条已存储的向量嵌入逐一比较，就能找到最近的文本块。向量长度不超过 4,000 个数的模型都会建立索引，两个模型绝不共用索引。删除模型会一次性删掉它的分区，连同其中的全部向量（参见[更换模型](#changing-the-model)）。

每条向量嵌入还记录了所属项目，因此搜索只从搜索者有内容可读的项目中读取候选：

- 这些项目中已嵌入的文本块不超过 50,000 个时，搜索会把查询与其中每一个逐一比较。在这个规模下速度很快，而且不会漏掉任何匹配。
- 否则，搜索从索引中读取这些项目里最近的文本块：pgvector 遍历索引时会跳过其他项目的向量，所以限定项目的搜索，或者在大型实例中只能看到少数几个项目的人发起的搜索，开销与管理员的搜索大致相同。
- 管理员搜索所有项目时，读取索引不带项目条件。

接着，搜索会去掉搜索者在这些项目中无权查看的内容：私有工作项和私有备注、回收站中的页面、已关闭的模块。每条命中都会对照工作项、评论或页面的当前状态检查，所以刚移到另一个项目的内容绝不会出现在原项目里。如果可见的候选太少，搜索会从索引中读取更大的集合，最多 10,000 个文本块。如果仍然不够（筛选条件、范围或标签只留下少量候选时会出现这种情况，例如按状态筛选、只搜评论、搜索者只能看到自己的工作项），搜索会把查询与所有仍可能匹配的文本块做一次逐一比较，让分页和总数保持一致：

- 搜索自带筛选条件时（状态、追踪器、负责人等工作项筛选条件，标签，或“只搜评论”这样的范围），比较的是筛选后剩下的条目的文本块：该状态的工作项、全部评论；
- 否则比较搜索者所在项目的全部文本块（管理员搜索所有项目时：整个模型）。

只有这些文本块不超过 200,000 个时才会这样做。超过这个数量，实例内容越多，比较的开销就越大，所以搜索改为返回最大范围那次索引读取找到的结果。筛选后剩下的文本块不超过 50,000 个时，会完全跳过索引：搜索从一开始就把查询与其中每一个逐一比较。因此，选择性强的筛选条件（例如只有少数工作项处于的某个状态）无论实例多大，都能找到真正最近的匹配及其准确数量。在“全部”搜索中，针对工作项的筛选条件不会缩小其他类型结果（维基页面、评论、附件）的范围：这些仍然计入文本块数量。统计筛选后剩余文本块的操作与搜索受同一时间限制；统计超时会被视为数量过多，于是搜索读取索引，总数为下限。

#### 语义搜索的结果总数 {#the-total-of-a-semantic-search}

在大型实例上，搜索绝不会为了统计匹配数而把查询与每一条向量嵌入逐一比较。总数与结果来自同一批读取：

- 搜索把查询与搜索者所在项目的每个文本块都比较过时（文本块很少，或者执行了上文最后那次比较），总数是准确的。
- 搜索读取的是索引时，总数是已读文本块中可见匹配的数量。如果这次读取已经覆盖了所有可能匹配的文本块，总数就是准确的：最后读到的文本块已经明显低于[最低相似度](#minimum-similarity)（低 0.02：索引返回的文本块只是大致有序，读取如果恰好在阈值之下结束，可能漏掉一两个），或者索引中的文本块比请求的数量少。否则，更远处可能还有匹配。如果第一页是靠较小范围的读取填满的，搜索会再读取一次最大的集合（10,000 个文本块）来计数，所以总数要么准确，要么达到该集合所能给出的最大值。
- 可能还有更多匹配时，总数是**下限**：REST 响应中 `total_is_lower_bound` 为 true，搜索页面和 MCP 的 `search` 工具会把它显示成 `120+` 这样的形式。只要还有结果，就可以继续翻页。

最后那次精确比较或计数超时时，总数同样是下限：语义搜索的每条语句都与关键词搜索受同一时间限制。

混合搜索统计的是融合后两个列表中的结果，关键词和语义命中各最多 100 条。任一列表已满，或者语义一侧像上文所述提前停止时，总数是下限；此时搜索页面上各类型（工作项、维基页面、评论）的计数也会带 `+`，因为它们统计的是同样的列表。

带筛选条件的索引扫描在凑齐候选之前，访问的索引条目比不带筛选的更多：如果搜索者的项目只占大型实例的一小部分，最多会访问 640,000 条。pgvector 还会在扫描占用的内存达到 `work_mem` 乘以 `hnsw.scan_mem_multiplier` 时结束扫描；搜索会在自己的事务中调高这个乘数，让扫描由条目上限来终止，最大范围的扫描约占用 150 MB。这样的扫描需要几秒钟。

索引依赖 pgvector 的迭代索引扫描，需要 **0.8 或更高版本**；自带的数据库镜像已包含。在更早的 pgvector 上，搜索会逐一比较每条向量嵌入，并且每个进程记录一次警告。

| 变量 | 默认值 | 作用 |
|---|---|---|
| `SEARCH_HNSW_EF_SEARCH` | `100` | pgvector 每次索引扫描保留的候选数（`hnsw.ef_search`）。值越高，越能可靠地找到真正最近的文本块，但会牺牲一些速度 |
| `SEARCH_SEMANTIC_OVERFETCH` | `4` | 在去掉不可见内容之前，每个所需结果读取的最近文本块数。如果很多搜索者只能看到所在项目的一部分内容（只能看自己的工作项、看不到私有工作项），可以调高 |

索引查找是近似的：在大型实例上，一个相近的匹配的排名可能与精确比较的结果相差一两位。调高 `SEARCH_HNSW_EF_SEARCH` 可以缩小这种差异。

#### 构建索引 {#building-the-index}

每个模型的索引只在已存储的向量上构建一次：模型首次回填创建其存储时，或者重建丢失的索引时。有两项设置控制构建过程：

| 变量 | 默认值 | 作用 |
|---|---|---|
| `VECTOR_INDEX_BUILD_MEMORY` | `256MB` | 构建使用的内存（`maintenance_work_mem`，例如 `1GB`，最小 `64MB`）。如果内存装得下索引的图，构建会快好几倍。在我们的测试中，`1GB` 的构建内存装下了约 740,000 个 384 维向量的图，所以 100 万个向量大约需要 1.4 GB |
| `VECTOR_INDEX_BUILD_PARALLEL_WORKERS` | `0` | 构建可以使用的额外进程数（`max_parallel_maintenance_workers`，最大 `64`，同时受服务器 `max_parallel_workers` 的限制）。`0` 表示单进程构建 |

并行构建把图放在共享内存里，大小与构建内存相当，位置是数据库容器的 `/dev/shm`。Docker 默认只给容器的 `/dev/shm` 分配 64 MB，所以默认设置不使用额外进程。自带的 `db` 服务根据 `DB_SHM_SIZE`（默认 `1g`）设置 `shm_size`；开启并行进程之前，先把它调到大于 `VECTOR_INDEX_BUILD_MEMORY`，并确认数据库容器确实有这么多空闲内存。并行构建所需的内存如果在 `/dev/shm` 中放不下，构建会失败，启动它的回填也随之失败。读取这些设置的是 `api` 容器（seed 命令）和 worker（回填）。使用自己的数据库时，请在那台服务器上调整 `/dev/shm` 的大小。

搜索读取的是整张嵌入表的查询规划器统计信息。PostgreSQL 的 autovacuum 会维护每个模型分区的统计信息，但从不维护分区所属的父表，因此有一个 worker 任务每天分析一次这张表（`analyze-vector-tables`，UTC 04:00），seed 命令在启动时发现从未分析过也会执行，回填每次运行结束后也会执行。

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

模型 **不** 在 Docker 镜像里**，不** 在发布包里，也 **不会** 在首次使用时自动下载。你需要把模型文件放到数据目录下的 `models` 文件夹中：

```
<SPECIVO_DATA_DIR>/models/multilingual-e5-small.onnx
<SPECIVO_DATA_DIR>/models/tokenizer.json
```

`SPECIVO_DATA_DIR` 默认为 `./specivo-data`，Docker Compose 把它挂载到 `api`、`celery-worker` 和 `celery-embeddings` 容器的 `/app/data`，因此文件位于 `/app/data/models/`。数据目录的常规[备份](backup-restore.md)也会包含它们。

Specivo 只读取这两个文件，下载命令也只获取这两个文件。

**没有启用或停用的设置**。文件存在就是开关。Specivo 每次需要向量嵌入时都会查找这些文件，所以添加文件后不必重启。全新安装时模型已经在数据库中注册好了（由 entrypoint 完成），所以只需要添加文件。

### CPU 和内存 {#cpu-and-memory}

- 进程第一次用到模型时会把它加载进内存，之后一直保留。每个执行嵌入的进程，至少要按模型文件的大小预留内存。这样的进程只在 `celery-embeddings` 容器里：它为内容生成向量嵌入，也替 `api` 为搜索查询生成向量嵌入（参见[搜索查询在哪里嵌入](configuration.md#query-embedding)），所以 `api` 从不加载模型。嵌入任务进入单独的队列（`embeddings`），只有 `celery-embeddings` 读取这个队列，而且它默认只运行**一个进程**，所以无论有多少个核心，内存中都只有一份模型。通用的 `celery-worker` 从不加载模型。请在你的主机上实测；小团队符合[概览](index.md)中 2 CPU、2 到 4 GB 的建议配置。
- 想在大型主机上加快嵌入速度，在 `.env` 中设置 `EMBEDDING_WORKER_CONCURRENCY`（默认 `1`）；每多一个进程，就多占一份模型的内存。想让通用 worker 执行嵌入、不用单独的容器，设置 `EMBEDDING_QUEUE=celery` 并停止 `celery-embeddings`。修改其中任何一项后都要重启整套服务。
- 推理默认使用 **2 个 CPU 线程**。在 `.env` 中设置 `EMBEDDING_ONNX_THREADS` 可以修改：数值越大，索引越快，占用的 CPU 也越多；`0` 表示让模型使用全部核心。修改后重启整套服务。
- 为搜索查询生成向量嵌入只需处理一段短文本，开销很小：几十毫秒，加上与 worker 往返的大约 1 毫秒。真正繁重的是为大型实例建立索引（参见[为已有内容建立索引](#index-existing-content)）。`celery-embeddings` 停止期间，混合搜索的表现与关键词搜索相同。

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

## 内容如何建立索引 {#how-content-is-indexed}

索引分两步完成，只有第二步需要模型。

1. **文本块，立即写入**。 创建、编辑或删除工作项、维基页面、评论或附件时，对应的文本块会在这次改动的同一个数据库事务中写入、替换或删除。关键词搜索马上就能读到。这一步不需要模型，也不需要 worker，开销小到不会拖慢保存。
2. **向量嵌入，几秒之后**。 改动保存后，Specivo 会给 `celery-embeddings` worker 排入一个任务，由它为新的文本块生成向量嵌入。任务执行完（通常在几秒内），语义搜索和混合搜索就能找到这些内容。连续的快速编辑通常只按最新文本嵌入一次。

编辑只会重写文本有变化的文本块。编辑长维基页面中的一个章节，只替换该章节的文本块并重新嵌入；其他文本块保留原有的向量嵌入，即使上方新增的章节把它们在页面中往下挤了（它们只更新位置）。没有改动的保存不会写入任何内容。有两种例外会重写页面的全部文本块：重命名页面（每个文本块都以标题开头），以及改变了小章节合并成文本块的方式的编辑（见上表），后者可能把之后的章节挪进别的文本块。

内容变更的所有途径都在此列：Web 界面、REST API、通过 MCP 接入的智能体、重复任务、把工作项移到另一个项目（它的文本块、评论和附件一起移动），以及引用了工作项的提交信息。导入则在运行结束时为导入的全部内容建立索引。

| 事件 | 关键词搜索 | 语义搜索 |
|---|---|---|
| 创建或编辑工作项、维基页面、评论或附件 | 立即生效 | worker 完成嵌入后生效 |
| 删除其中之一，或把维基页面移入回收站 | 立即消失 | 立即消失 |
| 从回收站恢复维基页面 | 立即生效 | worker 完成嵌入后生效 |
| 评论被设为私有 | 立即对无权查看私有备注的人隐藏 | 同左 |

需要了解的几点：

- **语义索引要求 `celery-embeddings` worker 处于运行状态**。 标准的 Compose 文件会启动它。没有它，关键词搜索仍能找到所有内容，但新建和编辑过的内容要等 worker（或下文的回填）处理之后，语义搜索才能找到。排队的任务保存在 Valkey 中，worker 恢复后继续执行。
- **没有模型文件时不会排入任何任务**。 文本块照常写入，所以关键词搜索是完整的。之后补上模型文件时，运行一次回填，为这期间写入的内容生成向量嵌入。嵌入 worker 启动时会在日志中说明语义索引是否开启。
- 保存改动时如果连不上 Valkey，改动仍会保存，也能通过关键词搜到；`api` 会记录一条警告，这些内容之后由回填来嵌入。
- 索引出现问题时以 warning 级别记录日志，并附上内容类型和 ID。这些问题绝不会导致保存失败。
- 上文的评论设置在评论写入和编辑时生效。之后再修改设置，只影响此后写入或编辑的评论；要让旧评论也按新设置处理，请运行回填。

## 为已有内容建立索引 {#index-existing-content}

回填会遍历每个工作项、维基页面、评论和附件，让它们的文本块与内容和当前设置保持一致，并为还没有向量嵌入的文本块生成向量嵌入。它会为每个附件建立索引，无论附件有没有描述，无论它挂在工作项、评论还是维基页面上。它会删除按当前评论设置应排除的评论的文本块，以及已不存在的条目的文本块。回填可以随时安全地重复运行：文本没有变化的文本块会保留原有的向量嵌入。添加模型文件之后要运行一次，修改评论设置之后也要运行一次。日常不需要运行，因为新建和编辑的内容在保存时就会建立索引。

```bash
docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings
```

`make backfill-embeddings` 运行的是同一条命令（用 `make backfill-embeddings ARGS=--require-model` 传递选项）。它在存放模型的 `celery-embeddings` 容器中运行；如果设置了 `EMBEDDING_QUEUE=celery`，需要加上 `EMBED_SERVICE=celery-worker`。它在前台运行，输出进度，结束时汇总所做的工作：

```
Chunked 1840 sources into 2312 chunks; removed 3 stale sources.
Embedded 2312 chunks with multilingual-e5-small; 2312 of 2312 chunks now have an embedding.
```

工作成果按小批次保存，所以用 Ctrl+C 中止几乎不会丢失进度，之后可以重新启动。耗时随文本块数量增长，也取决于 CPU。大规模的首次回填请安排在服务器空闲时运行；如果有富余的核心，可以在此期间调高 `EMBEDDING_ONNX_THREADS`。

| 选项 | 作用 |
|---|---|
| `--require-model` | 没有可运行的模型时，不做任何事，以退出状态码 2 停止。适合用在要求语义搜索必须开启的脚本中 |

运行成功时退出状态码为 0，有没有模型都一样；有条目无法建立索引时为 1（日志会逐一列出）。

!!! note "没有模型时只写入关键词文本块"
    如果缺少模型文件，回填仍会写入每个文本块（关键词搜索只需要这些），但不生成任何向量嵌入。结束时它会用一条警告说明：*Only keyword-search chunks were written; 0 chunks were embedded and semantic search stays off.*（只写入了关键词搜索用的文本块；嵌入了 0 个文本块，语义搜索保持关闭。）要启用语义搜索，补上模型文件后再运行一次。

管理员也可以通过 `POST /api/v1/admin/embedding-models/{id}/backfill/` 在后台为某个已注册的模型启动回填。它在 `celery-embeddings` worker 上运行，为该模型下还没有向量嵌入的文本块生成向量嵌入。它不重建文本块的文本（文本在内容保存时就保持最新，要重建请用上面的命令）。以下情况它会返回 `409`：模型无法在此运行（例如文件缺失或已被改动）、该模型的回填已在运行、模型已停用或正在删除。它需要管理员账户；Web 界面中没有对应的按钮。

后台回填每 256 个文本块提交一次。如果中途停止，重新启动会从最后一个已提交的批次之后继续；`?restart=true` 则从第一个文本块重新开始。可以通过 `GET /api/v1/admin/embedding-models/{id}/backfill/status/` 跟踪进度，参见[长时间运行的维护任务](configuration.md#maintenance-jobs)。

## 检查是否生效 {#check-that-it-works}

1. **文件在不在**？

    ```bash
    docker compose exec api ls -l /app/data/models
    ```

    你应该看到 `multilingual-e5-small.onnx` 和 `tokenizer.json`。

2. **日志是否一致**？ 嵌入 worker 启动时会说明语义索引是否开启，每个进程首次加载模型时会记录下面这行日志。模型缺失时，`api` 每次需要嵌入搜索查询都会记录一条警告。

    ```bash
    docker compose logs celery-embeddings api | grep -iE "semantic indexing|embedding model|ONNX model"
    ```

    ```
    Semantic indexing is on: embedding with multilingual-e5-small
    Loaded ONNX model multilingual-e5-small from /app/data/models/multilingual-e5-small.onnx (threads=2)
    Local embedding model 'multilingual-e5-small' is not available (missing ONNX/tokenizer files)
    ```

3. **有内容被索引了吗**？ 比较分块数和向量嵌入数。worker 处理完积压后，两者应该接近相等。

    ```bash
    docker compose exec db psql -U specivo specivo -c \
      "SELECT (SELECT count(*) FROM search_chunks) AS chunks,
              (SELECT count(*) FROM chunk_embeddings) AS embeddings;"
    ```

    （如果你改过 `POSTGRES_USER` 和 `POSTGRES_DB`，请换成自己的值。）分块很多而向量嵌入为零，说明分块是在缺少模型文件时生成的，或者 `celery-embeddings` worker 没有运行。检查 worker，添加文件，然后再运行一次回填。

4. **按含义搜索能用吗**？ 找一段你确定存在于某个工作项中的内容，换一种说法，用 [API 密钥](../ai-agents/api-keys.md)搜索：

    ```bash
    curl -H "Authorization: Bearer spv_your_api_key_here" \
      "https://your-specivo-host/api/v1/search/?q=sign-in+flow&mode=semantic"
    ```

    如果返回的结果中不包含你输入的词，说明语义搜索在正常工作。

## 更换模型 {#changing-the-model}

搜索同一时间只使用一个模型：**活跃**模型，即标记为默认的那个。要换成另一个模型，先在旧模型旁边构建新模型，这期间搜索继续使用旧模型；检查无误后，一步完成切换。旧模型会保留一段宽限期，方便你切换回去。

**只能注册本地 ONNX 模型**。 不支持托管的嵌入服务提供商，也不支持自带密钥（BYOK）的方式。自带的模型 `multilingual-e5-small` 在全新安装时由 seed 命令注册；其他模型需要你自己下载并注册。

### 状态 {#states}

| 状态 | 搜索 | 新内容 | 含义 |
|---|---|---|---|
| `building` | 不使用 | 也由它嵌入 | 正在填充；同一时间最多只有一个模型处于构建中 |
| `active` | 使用（默认模型） | 嵌入 | 搜索排序所用的模型 |
| `retired` | 不使用 | 不嵌入 | 已被替换；保留 `EMBEDDING_RETIRED_DROP_AFTER_DAYS` 天后删除 |

每个模型都保存着自身文件的指纹（对 ONNX 文件和 `tokenizer.json` 计算的 SHA-256）。如果已注册模型的文件发生变化，例如被另一次下载覆盖，Specivo 会拒绝用它生成向量嵌入（`embedding_model_files_changed`，每分钟记录一次日志），以免混入两个模型的向量，同时保留已存储的向量。请把原始文件放回去，或者把新文件注册为一个新模型。

### 替换模型 {#replace-the-model}

以下步骤在模型文件所在的 `celery-embeddings` 容器中执行，使用 `python -m specivo.cli.embedding_models`（`make embedding-models ARGS='...'` 效果相同）。`/api/v1/admin/embedding-models/` 下的管理员 REST API 提供同样的步骤；两种方式都需要管理员身份，没有对应的界面，每次变更都会记入[审计日志](audit-log.md#embedding-models)。

1. **放置文件**。 每个模型有自己的文件夹：
   `data/models/<model-name>/<model-name>.onnx` 和 `data/models/<model-name>/tokenizer.json`。
2. **注册模型**。 模型初始状态为 `building`，带有指纹和空的存储；它的向量索引要等填满之后才构建。

    ```bash
    python -m specivo.cli.embedding_models register e5-base --model-name multilingual-e5-base --dimensions 768
    ```

    API：`POST /api/v1/admin/embedding-models/`，参数为 `name`、`model_name`、`dimensions`（以及可选的 `passage_prefix`、`query_prefix`）。以下情况会被拒绝：已有模型正在构建、名称已被占用、文件缺失、相同的文件已经注册过。
3. **填充模型**。 从这时起，新建和编辑的内容由两个模型同时嵌入。回填负责嵌入更早的全部内容，然后在不锁表的情况下构建新模型的向量索引，并对其执行分析。如果中断，它会从停止的位置继续。

    ```bash
    python -m specivo.cli.embedding_models backfill <id>
    ```

    API：`POST /api/v1/admin/embedding-models/{id}/backfill/` 在 worker 上运行回填；通过 `GET .../backfill/status/` 跟踪进度。
4. **检查模型**。 `check <id>`（API 为 `GET .../{id}/check/`）会告诉你模型能否激活，不能时列出还缺什么：`chunks_missing`（并给出还有多少文本块没有向量）、`index_missing`、`files_missing`、`files_changed`、`dropping`、`not_building`。
5. **激活模型**。 检查通过之前，`activate <id>`（API 为 `POST .../{id}/activate/`）会被拒绝。它在一个事务中把新模型设为活跃模型并停用旧模型，所以此后的每次搜索都只用新模型排序，绝不会混用。已忽略和已接受的链接建议会保留下来；新的建议由新模型在后台计算。

要在宽限期内切换回去，执行 `rebuild <old id>`，它会把已停用的模型重新置为 `building` 并删除其向量索引；然后运行它的回填（只嵌入切换之后写入的内容，接着刷新它的文档向量并重新构建索引），再激活它。升级到 0.20.0 时被停用的模型没有指纹，无法重建（`embedding_model_unfingerprinted`）：请把它的文件注册为一个新模型。

### 删除模型 {#dropping-a-model}

已停用的模型在停用满 `EMBEDDING_RETIRED_DROP_AFTER_DAYS`（默认 `7`）天后自动删除；设为 `0` 可关闭自动删除。想提前删除，或者删除一个不再需要的构建中模型：执行 `drop <id>`，或调用 `DELETE /api/v1/admin/embedding-models/{id}/`，后者返回 `202`。活跃模型不能删除（`409`），正在回填的模型也不能。

- 一个 worker 任务会在不锁定嵌入表的情况下分离该模型的分区，所以搜索和索引照常进行；随后删除这些分区及其向量和索引，再删除模型本身。通过 `GET /api/v1/admin/embedding-models/{id}/drop/status/` 跟踪进度（模型删除完毕后 `job.state` 为 `done`）；在此之前，模型列表中它显示 `dropping: true`，对它的回填会被拒绝，seed 命令也不会动它。表繁忙时，任务稍后重试，间隔逐渐拉长（从 30 秒到 30 分钟，持续约三个半小时）；被中断的分离操作由下一次重试完成，其他模型被中断的分离操作也是如此，因为 PostgreSQL 对一张表一次只能分离一个分区。如果仍然失败（`job.state` 为 `failed`），重新发送 `DELETE`。worker 进程崩溃时，任务会退回队列；如果任务还是丢了（队列被清空），状态停滞 45 分钟后会显示 `stale: true`，再发一次 `DELETE` 即可重新启动。其他模型的向量不受影响。
- 每次分离的收尾阶段以及之后的删除，都会短暂锁定搜索文本块表和模型表，禁止写入：PostgreSQL 要迁移被分离表的外键。分离操作会等待当时正在保存的内容，最多 3 秒；保存内容也要在它后面等同样长的时间：每次重试可能让一次保存多花最多 3 秒。未能及时拿到锁的分离操作会让分区停留在半分离状态，由下一次重试完成。
- 如果有人在模型删除过程中手动把它设为默认，它的记录会保留，并重新获得空的存储，任务以 `embedding_model_made_default` 失败：请为它运行一次[回填](#index-existing-content)。
- 不同模型的向量无法相互比较，所以每个模型无论大小都有自己的[向量索引](#vector-index)，搜索绝不会混用两个模型。

## 故障排查 {#troubleshooting}

**语义搜索或混合搜索除了关键词结果之外什么都找不到**。
按[确认是否生效](#check-that-it-works)中的清单逐项排查：`/app/data/models` 中的文件、日志行、文本块和向量嵌入的数量。常见原因有：没有模型文件；文件放错了文件夹（必须是挂载为 `/app/data` 的文件夹 *内部* 的 `models` 文件夹，并且 `.env` 中的 `SPECIVO_DATA_DIR` 对所有容器都必须指向同一位置）；`celery-embeddings` worker 已停止；添加文件后还没有运行过回填。
如果这些都没问题，可能是语义匹配的得分低于[最低相似度](#minimum-similarity)：在 REST API 中查看它们的 `score`，必要时调低 `SEARCH_SEMANTIC_MIN_SIMILARITY`。

**语义搜索返回了与查询毫不相关的结果**。
低于[最低相似度](#minimum-similarity)的结果会被排除，但很短或非常笼统的查询仍可能达到这个阈值。把 `SEARCH_SEMANTIC_MIN_SIMILARITY` 稍微调高一点（例如调到 `0.84`），然后重启 `api` 容器。

**明知存在的结果没有出现，或者看起来是旧的**。
关键词模式下，先确认你能打开该条目：搜索只显示你有权查看的内容，而且长度小于 `SEARCH_MIN_COMMENT_LENGTH` 的评论和机器人写的评论不会建立索引。语义模式下，`celery-embeddings` worker 可能还没有为最新文本生成向量嵌入；确认它在运行，并查看它的日志中有没有警告。0.9.0 之前的内容如果从未回填过，可能没有向量嵌入；请运行回填。参见[内容如何建立索引](#how-content-is-indexed)。

**模型下载失败**。
*Cannot reach huggingface.co* 表示 `api` 容器无法访问 Hugging Face。在代理之后，为容器设置 `HTTPS_PROXY`；在防火墙之后，放行该主机；否则在另一台机器上用 `scripts/download-model.sh` 下载，再把文件复制过来（参见[离线部署](air-gapped.md#semantic-search-offline)）。错误信息会列出两个文件及其 URL 和校验和。*Checksum mismatch* 表示收到的文件不是锁定的那一个，例如被代理改动过；该文件已被丢弃，没有替换任何内容。下载失败不会留下不完整的文件，再次运行命令会跳过已经完整的文件。

**建立索引很慢**。
嵌入在 CPU 上运行，每次模型调用处理 32 个文本块。回填期间调高 `EMBEDDING_ONNX_THREADS`，并给 `api` 和 `celery-embeddings` 容器分配更多核心；如果内存放得下再多一份模型，也可以调高 `EMBEDDING_WORKER_CONCURRENCY`。保存不会被拖慢：内容保存之后才由 worker 嵌入，所以集中出现大量改动只意味着语义搜索稍晚一点跟上。

**大型实例上搜索很慢**。
语义搜索从[向量索引](#vector-index)中读取最近的文本块，所以开销随文本块数量增长得很慢。检查每个模型的索引是否存在且有效：

    docker compose exec db psql -U specivo -d specivo -c \
      "SELECT m.name, x.indisvalid FROM embedding_models m
         LEFT JOIN pg_index x ON x.indexrelid = to_regclass('ix_chunk_embeddings_m' || m.id || '_hnsw')"

结果应该是 `t`。`indisvalid` 为空表示索引缺失：启动一次[回填](#index-existing-content)，它会构建索引（构建期间保存内容需要等待）。`f` 表示索引已损坏；在同一个 `psql` 中执行 `REINDEX INDEX CONCURRENTLY ix_chunk_embeddings_m<id>_hnsw`，可以在不阻塞搜索的情况下重建。还要检查 pgvector 的版本（`SELECT extversion FROM pg_extension WHERE extname = 'vector'`）：0.8 之前的版本不会使用索引。再检查向量嵌入是否带有项目索引（`\d chunk_embeddings` 会列出 `ix_chunk_embeddings_project_id`）；没有它，文本块很少的搜索者搜索会很慢。索引都齐全时，较慢的情况是搜索者只能看到所在项目的一部分内容（比如只能看自己的工作项），因为搜索要不断扩大候选集，直到凑够他们可见的结果；调高 `SEARCH_SEMANTIC_OVERFETCH` 可以用更少的步数凑够。混合搜索还会执行一次关键词搜索，这往往占了它耗时的大头。

**`celery-embeddings` 容器占用大量内存**。
每个进程第一次执行嵌入时会加载模型，之后一直保持加载。这是正常现象：光模型文件就有约 470 MB。`celery-embeddings` 默认运行一个进程；如果你调高过 `EMBEDDING_WORKER_CONCURRENCY`，把它调低。如果内存仍然紧张，给容器分配更多内存，或者不放模型文件、只用关键词搜索。通用的 `celery-worker` 不加载模型；如果它加载了，检查 `EMBEDDING_QUEUE` 是否被设成了 `celery`。`api` 也不加载模型，除非设置了 `SEARCH_QUERY_EMBEDDER=local`。回填命令在 `celery-embeddings` 中运行也是出于同样的原因；请在那里运行，不要在 `api` 中运行。

**混合搜索只找到关键词匹配，`api` 日志显示嵌入 worker 没有应答**。
`api` 会向 `celery-embeddings` 请求每个新查询的向量。`No embeddings worker answers ...` 表示没有 worker 在运行：检查 `docker compose ps celery-embeddings` 及其日志。`... did not answer a search query embedding within ...` 表示 worker 在运行但太慢：刚启动时它还在加载模型（就绪后日志会显示 `Answering search query embeddings for the API`），或者主机核心少、它正忙。如果经常出现，调高 `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS`。`... gave no vector for a search query (...)` 会给出原因：`unavailable`（该容器中缺少模型文件）、`other_model`（`api` 和 worker 看到的模型不同；更换模型后要把两者都重启）。`api` 和 worker 的 `SECRET_KEY` 不一致时，`api` 日志显示上面的超时信息，worker 日志显示 `Dropped a query embedding request this worker cannot read`：给两者设置相同的 `SECRET_KEY`。worker 无法嵌入期间会记录 `Not answering search query embeddings yet: ...`。参见[搜索查询在哪里嵌入](configuration.md#query-embedding)。

## 无嵌入模型时的链接建议 {#link-suggestions-without-an-embedding-model}

在**项目设置 → 常规**中，将**链接建议方式**设为**自动**。如果项目具有当前默认模型生成的向量，Specivo
会使用这些向量，否则会按照项目的全文搜索语言查找措辞相似的问题和 Wiki 页面。也可以选择**措辞相似**、
**语义相似**或**关闭**。**关键词相似度阈值**默认为 0.25，调高阈值会减少建议。每晚的任务会刷新整个项目的
建议，索引更新时也会刷新发生变化的问题和页面的建议。

通过 REST API（`PATCH /api/v1/projects/<KEY>/`）设置时，对应的字段是 `similar_links_method`
（`auto`、`keyword`、`embedding` 或 `off`）、`similar_links_keyword_threshold`（0.05 到 0.9），以及对应
**建议链接到其他项目**的 `similar_links_cross_project`（`true` 或 `false`）。

跨项目语义建议会先从每个条目的向量中减去其所在项目的平均向量，再比较相似度。匹配结果必须达到
两个项目阈值中的较高值。启用方法请参阅[跨项目链接建议](../wiki/history-linking.md#suggestions-across-projects)。
