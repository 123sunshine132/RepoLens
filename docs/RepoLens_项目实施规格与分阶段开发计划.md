# RepoLens — Structure-Aware Codebase RAG Agent

## 项目实施规格与分阶段开发任务书（v1.3 契约冻结基线）

| 项目属性 | 内容 |
| :--- | :--- |
| 项目名称 | RepoLens |
| 文档版本 | v1.3（完成并发竞态、恢复协议、多段证据映射与评测口径闭环的冻结基线） |
| 项目定位 | Structure-Aware Codebase RAG Agent |
| 项目类型 | RAG + Agent + Full-stack Application |
| 第一版语言 | Python（被索引目标仓库语言） |
| 前端 | Next.js (App Router) + TypeScript |
| 后端 | FastAPI + Python 3.12 |
| Agent | LangGraph |
| 代码解析 | Tree-sitter (`py-tree-sitter` + `tree-sitter-python`) |
| 数据库与检索 | PostgreSQL 16 + Qdrant（按构建版本隔离的 Dense + Sparse BM25） |
| 缓存与任务队列 | Redis 7 + Celery（含租约心跳、幂等抢占与取消围栏） |
| 模型部署 | 远程模型 API（Chat / Embedding / Reranker）+ 本地 `fastembed` BM25 稀疏编码 |
| 部署 | Docker Compose（共享只读源码快照卷） |
| 目标 | 可部署、可评估、可演示、可写入 Agent 实习简历并经得起深度追问 |

---

# 1. 项目目标与范围

## 1.1 项目目标

开发一个面向 GitHub Python 代码仓库的结构感知 RAG Agent。

用户导入 GitHub 仓库后，可以针对仓库中的代码提出问题。系统通过代码结构解析、作用域感知的代码关系图、混合检索（稠密语义 + 稀疏关键词）与 Agent 多步规划检索，找到真实代码证据，并生成经过强绑定校验的文件路径、代码行号与源码片段引用回答。

核心问题：

> 如何让 Agent 理解一个陌生 Python 代码仓库，准确定位代码，追踪跨文件调用与引用关系，并严格基于可验证的代码证据回答开发者的问题？

## 1.2 核心使用场景

| 场景 | 用户问题 | 系统行为 |
| :--- | :--- | :--- |
| 项目理解 | 这个项目整体架构是什么？ | RepoMap（PageRank 核心符号树）、模块摘要、关键符号检索 |
| 符号定位 | `create_order` 函数在哪里？ | Symbol Lookup（数据库精确/前缀索引优先） |
| 代码问答 | 订单创建时如何检查库存？ | Hybrid Retrieval (Dense + Sparse BM25) + RRF + Reranker |
| 调用链分析 | 某个 API 从入口到数据库经历了什么？ | 多轮检索 + Call Graph（Callees 追踪） |
| 影响分析 | 修改某个函数可能影响哪些模块和测试？ | Callers + References + Tests 受限图扩展 |

## 1.3 第一版功能边界

### 必须实现

- GitHub 公共 Python 仓库导入（支持分支、Tag 或指定 Commit SHA）。
- **源码快照版本（`repository_versions`）与索引构建版本（`index_builds`）解耦**，支持原子切换活跃索引与幂等重建。
- 受控的只读源码快照存储，支撑完整/分段符号读取与前端源码查看。
- Python 文件语法解析（模块、类、函数、方法、装饰器、签名、Docstring）与有限词法作用域防遮蔽消歧。
- 结构化 AST Code Chunking（含超大单语句行级兜底切分，以及评估专用 Fixed-size Chunking 基线）。
- Import Graph（支持根包与 `src/` 布局、一层 `__init__.py` 重导出）、继承关系、符号引用与启发式 Call Graph。
- 按构建隔离的 Qdrant Collection（Dense Vector + Sparse BM25 Vector），消除跨仓 IDF 漂移并支持 $O(1)$ 清理。
- RRF 结果融合、Cross-Encoder Reranker、受限 Graph Expansion 与 PageRank RepoMap。
- 全链路分层 Token 预算控制的 LangGraph Agent（先组装受预算约束的候选上下文，再做证据充分性评估）。
- 服务端权威补齐与区间强绑定的引用校验（Citation Verification）及 SSE 草稿-终态收敛协议。
- Next.js 工作台界面（文件树、索引进度、SSE 流式问答、引用点击高亮定位）。
- 五组受控消融实验（分离切分、混合检索、代码图、多步 Agent 各自独立贡献）与阶段自动生成《代码导读与面试指南》。

### 第一版明确不做

- Java、Go、JavaScript 等其他编程语言解析。
- 私有 GitHub 仓库鉴权管理。
- 自动修改代码、自动提交 Git Commit 或 PR。
- 自动执行用户仓库代码或运行用户仓库中的测试。
- 完整 Python 静态类型推断引擎（不引入 Pyright/LSP 作为运行时索引强依赖，动态反射与猴子补丁归入 `UNRESOLVED`）。
- Multi-Agent 多智能体协作。
- Neo4j 等独立图数据库。
- Embedding 或 LLM 微调、自建 GPU 推理服务、多租户复杂权限管理。

第一版采用单用户、本地或可信环境部署模式。

---

# 2. 技术栈

## 2.1 最终技术选型（锁定核心兼容版本）

### Backend

| 技术 | 版本 / 约束 | 用途 |
| :--- | :--- | :--- |
| Python | `3.12.x` | 主开发语言 |
| uv | `>= 0.5` | 依赖与锁文件（`uv.lock`）管理 |
| FastAPI | `>= 0.115` | REST API 与 SSE 流式接口 |
| Pydantic | `v2` | 请求、响应、结构化输出和配置校验 |
| SQLAlchemy | `2.0.x` (`asyncpg`) | 异步 ORM 与事务控制 |
| Alembic | `>= 1.14` | 数据库迁移 |
| httpx | `>= 0.28` | 异步 HTTP 客户端（调用远程模型 API） |
| structlog | `>= 24.4` | 结构化脱敏日志 |

### Agent

| 技术 | 用途 |
| :--- | :--- |
| LangGraph | Agent 状态图、条件路由与循环控制 |
| LangChain Core | Tool、Message 和 Runnable 基础抽象 |
| langchain-openai | OpenAI-compatible Chat Model 适配（统一由 Provider 工厂管理） |
| langgraph-checkpoint-postgres | Agent 会话图状态持久化 |

### Code Parsing & Graph

| 技术 | 用途 |
| :--- | :--- |
| `tree-sitter` + `tree-sitter-python` (`>= 0.23`) | Python 源码语法树解析 |
| NetworkX (`>= 3.4`) | 运行时代码关系图构建与 PageRank 计算 |

### Retrieval

| 技术 | 用途 |
| :--- | :--- |
| Qdrant (`v1.13.x` 锁定镜像标签；若升级至 `>= v1.20` 亦保持同一稀疏接口规范) | 稠密向量与稀疏向量混合检索引擎 |
| Dense Embedding | 远程 API 代码语义向量检索 |
| Sparse BM25 (`fastembed >= 0.6` 的 `Qdrant/bm25` + Qdrant `Modifier.IDF`) | 代码标识符友好分词稀疏编码 + 构建内独立 IDF 加权 |
| Qdrant Prefetch + RRF | 服务端多路召回倒数排名融合 |
| Cross-Encoder Reranker | 远程 API 候选集精排 |

> **BM25、IDF 与 `avg_len` 复现说明**：虽然 Qdrant 新版本（如 v1.20+）已逐步增强全文索引的 BM25 能力，但为了显式掌控代码标识符分词（兼顾原词与 `snake_case` / `camelCase` 拆词）、精确区分文档编码（`embed`）与查询编码（`query_embed`），并**彻底消除跨仓库共用 Shard 导致的全局 IDF 相互污染**，第一版采用 **每个索引构建版本（`index_build`）独立 Qdrant Collection（`repolens_build_{uuid_hex}`）+ `fastembed` `Qdrant/bm25` 稀疏向量 + `Modifier.IDF`**。同时注意：`fastembed` 在客户端侧按传入的 `k / b / avg_len`（默认 `256.0`）计算文档长度归一化，独立 Collection 本身不会自动改变客户端 `avg_len`；因此构建时必须先对当前构建全量预处理后语料统计真实 `corpus_avg_len`，连同 `k=1.2, b=0.75` 及分词器版本一并固化写入 `index_builds.sparse_config`，供离线建库与在线查询双端加载同一参数。

### Database / Infrastructure / Frontend / Observability

- **存储与队列**：PostgreSQL 16、Qdrant、Redis 7、Celery 5、Docker 共享源码快照卷、Docker Compose。
- **前端**：Next.js (App Router)、React、TypeScript、Tailwind CSS、shadcn/ui、TanStack Query、`react-markdown`、Shiki（或 CodeMirror）轻量代码高亮查看器。
- **质量与观测**：Pytest、`pytest-asyncio`、`pytest-cov`、Ruff、Pyright、Langfuse（可选开关接入）、GitHub Actions。

## 2.2 模型与编码器接口设计

在 `app/providers/` 下统一定义四个解耦接口：

```python
class ChatModelProvider(Protocol):
    async def generate(
        self,
        messages: list[dict],
        response_schema: type[BaseModel] | None = None,
        tools: list[dict] | None = None,
        temperature: float = 0.0,
    ) -> Any:
        """非流式调用，用于查询改写、意图路由、证据充分性结构化评估等节点。"""
        ...

    async def stream(
        self,
        messages: list[dict],
        temperature: float = 0.0,
    ) -> AsyncIterator[str]:
        """流式生成回答草稿 Token。"""
        ...

    def get_langchain_model(self) -> BaseChatModel:
        """返回统一注入超时、重试与追踪回调的实例，供 LangGraph 节点复用。"""
        ...


class EmbeddingProvider(Protocol):
    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        ...

    async def embed_query(self, query: str) -> list[float]:
        ...


class SparseEncoder(Protocol):
    def encode_documents(self, texts: list[str]) -> list[SparseVector]:
        """调用代码标识符预处理 + fastembed SparseTextEmbedding.embed() 计算文档 TF 与长度归一化权重。"""
        ...

    def encode_query(self, query: str) -> SparseVector:
        """必须调用 query_embed() 生成查询侧稀疏向量，严禁混用文档侧 embed()。"""
        ...


class RerankerProvider(Protocol):
    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int,
    ) -> list[RerankItem]:
        """适配标准 /v1/rerank JSON 协议（{model, query, documents, top_n}）。"""
        ...
```

接口约束：
1. 模型 API Key 仅驻留后端，对 `429 / 5xx` 执行带抖动的指数退避有限重试，对 `400 / 401` 立即失败。
2. 每个 `index_build` 固化记录其构建时使用的 `embedding_model`、`embedding_dim`、`sparse_model` 和专属 `qdrant_collection`；在线检索严格按会话绑定的 `build_id` 路由到对应 Collection 并校验查询模型一致。
3. Reranker 由 `RERANKER_ENABLED` 显式控制：开启但调用失败时明确报错，严禁静默用 LLM 代替精排。

---

# 3. 系统整体架构与生命周期

```text
                         User
                           |
                           v
                 Next.js Frontend
                           |
                  HTTP REST / SSE
                           |
                           v
                     FastAPI (API)
                           |
        +------------------+------------------+
        |                  |                  |
        v                  v                  v
  Repo & Build API   File/Symbol API      Chat API (Redis Session Lock)
  (ls-remote + 入队)  (读不可变快照卷)          |
        |                                     v
        v                                 LangGraph
  Redis / Celery                              |
        |                                     v
        v                          Bounded Retrieval Tools
  Indexing Worker                             |
  (CAS 抢占 + 心跳 + 取消围栏)            +-----+------+
        |                               |            |
   +----+-----+----+                    v            v
   |          |    |                 Qdrant      Code Graph
   v          v    v           (Per-build Coll) (PG+NetworkX)
Tree-sitter  Emb  BM25                  |            |
   |          |    |                    +-----+------+
   +----------+----+                          |
              |                               v
              +-----------------------> PostgreSQL <---> Remote Model APIs
```

## 3.1 源码版本与索引构建双层隔离模型

为彻底解决“重新索引或升级模型时破坏不可变性、导致旧会话引用悬空以及 Collection 路由不明”的问题，明确区分两层实体：

1. **源码快照版本（`repository_versions`）**：由 `(repository_id, commit_sha)` 唯一确定，对应磁盘共享卷 `{REPO_STORAGE_DIR}/{repo_id}/{commit_sha}/` 下的只读源码文件。只要同一个 Commit 检出成功（`snapshot_status = READY`），磁盘源码永不修改。
2. **索引构建版本（`index_builds`）**：针对某个 `version_id` 的一次具体解析与向量化产物（包含 `purpose`、`parser_version`、`chunk_strategy`、`embedding_model`、`sparse_config`、`qdrant_collection`）。
   - 显式区分构建用途 `purpose = SERVING | EVALUATION`：**评估构建（如 Fixed-size 基线）永不自动激活为线上 `active_build_id`**。
   - 线上服务构建（`SERVING`）重试或升级参数 `reindex` 时，新建独立 `index_build`（递增 `build_no`），在全新 Collection 中完成构建并通过条件事务校验（仅当 `build_no` 大于当前活跃构建时）原子切换 `repository_versions.active_build_id`，防止并发慢构建倒覆盖新构建。
   - `chat_sessions` 在创建时绑定当时的 `build_id`。当产生新活跃构建时，旧会话继续读取其绑定的旧构建；若旧构建被显式归档清理，则该会话状态置为 `BUILD_ARCHIVED`，只读展示历史消息，禁止继续追加检索。

## 3.2 源码快照安全存储规范

1. Docker Compose 将 `REPO_STORAGE_DIR`（默认 `/data/repos`）挂载给 `worker`（`:rw`）和 `backend`（`:ro`）。
2. Worker 在临时目录 `.tmp_{job_id}` 完成指定 Commit 浅检出、文件过滤并**删除 `.git/` 目录**后，通过原子目录重命名（或幂等校验已存在的 `READY` 快照）落位到 `{REPO_STORAGE_DIR}/{repo_id}/{commit_sha}/`。
3. 任何文件读取接口必须执行 `resolved_path.is_relative_to(snapshot_root)` 校验。

---

# 4. 数据库 Schema

PostgreSQL 为权威存储，所有主键统一采用 `UUID`。

## 4.1 `repositories`

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键 |
| `remote_url` | `VARCHAR` | 规范化 GitHub HTTPS URL |
| `owner` | `VARCHAR` | 仓库所有者 |
| `name` | `VARCHAR` | 仓库名称 |
| `default_branch` | `VARCHAR` | 默认分支 |
| `status` | `VARCHAR` | `ACTIVE` / `DELETING`（用于删除围栏拦截后台残余写入） |
| `created_at` | `TIMESTAMPTZ` | 创建时间 |
| `updated_at` | `TIMESTAMPTZ` | 更新时间 |

约束：`UNIQUE(remote_url)`。

## 4.2 `repository_versions`（不可变源码快照层）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键 |
| `repository_id` | `UUID` | 外键 -> `repositories.id ON DELETE CASCADE` |
| `commit_sha` | `VARCHAR(40)` | 40 位 Commit SHA |
| `ref_name` | `VARCHAR` | 导入时传入的原始分支、Tag 或 SHA |
| `snapshot_path` | `TEXT` | 相对 `REPO_STORAGE_DIR` 的快照目录路径 |
| `snapshot_status` | `VARCHAR` | `PENDING` / `READY` / `FAILED` |
| `active_build_id` | `UUID` | 可空外键 -> 当前对外提供服务的最新 `READY` `index_builds.id`（`ON DELETE SET NULL`） |
| `created_at` | `TIMESTAMPTZ` | 创建时间 |

约束：`UNIQUE(repository_id, commit_sha)`。

## 4.3 `index_builds`（索引构建产物层）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键 |
| `version_id` | `UUID` | 外键 -> `repository_versions.id ON DELETE CASCADE` |
| `build_no` | `INTEGER` | 同一 `version_id` 下递增构建号（1, 2, ...） |
| `purpose` | `VARCHAR` | `SERVING`（线上服务构建）/ `EVALUATION`（消融评估专用，**永不自动激活为 `active_build_id`**） |
| `status` | `VARCHAR` | `PENDING` / `BUILDING` / `PARSED` / `READY` / `FAILED` / `CANCELLED` / `ARCHIVED` |
| `parser_version` | `VARCHAR` | 解析器与消歧规则版本（如 `v1.3`） |
| `chunk_strategy` | `VARCHAR` | `ast`（主索引）/ `fixed`（评估基线构建） |
| `qdrant_collection` | `VARCHAR` | 专属 Qdrant Collection 名称（如 `repolens_build_{uuid_hex}`） |
| `embedding_model` | `VARCHAR` | Dense Embedding 模型标识 |
| `embedding_dim` | `INTEGER` | 向量维度 |
| `sparse_config` | `JSONB` | 固化的稀疏编码完整配置：`{"model": "Qdrant/bm25", "tokenizer_version": "code_v1", "k": 1.2, "b": 0.75, "avg_len": 184.6}` |
| `error_message` | `TEXT` | 失败原因，可空 |
| `created_at` | `TIMESTAMPTZ` | 创建时间 |
| `ready_at` | `TIMESTAMPTZ` | 构建就绪时间，可空 |

约束：`UNIQUE(version_id, build_no)`，`UNIQUE(qdrant_collection)`。

## 4.4 `index_jobs`（可靠异步任务执行记录）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键 |
| `build_id` | `UUID` | 外键 -> `index_builds.id ON DELETE CASCADE` |
| `celery_task_id` | `VARCHAR` | Celery Task ID，可空 |
| `worker_id` | `VARCHAR` | 抢占执行该任务的 Worker 标识，可空 |
| `status` | `VARCHAR` | `QUEUED` / `RUNNING` / `SUCCESS` / `FAILED` / `CANCELLED` |
| `stage` | `VARCHAR` | `CLONING` / `SCANNING` / `PARSING` / `CHUNKING` / `EMBEDDING` / `VERIFYING` |
| `progress` | `INTEGER` | 进度 `0-100` |
| `total_files` | `INTEGER` | 待处理文件总数 |
| `processed_files` | `INTEGER` | 已处理文件数 |
| `dispatch_attempts` | `INTEGER` | 未成功入队（`enqueued_at IS NULL`）时的 Broker 派发尝试次数 |
| `enqueued_at` | `TIMESTAMPTZ` | 首次成功投递至 Broker 的时间戳，可空（核心分界：`NULL` 为待派发补偿，`NOT NULL` 为已入队正常等待消费） |
| `last_dispatch_at` | `TIMESTAMPTZ` | 最近一次向 Broker 发起派发或低频补投的时间戳，可空 |
| `heartbeat_at` | `TIMESTAMPTZ` | Worker 最近一次阶段/批次心跳时间 |
| `error_message` | `TEXT` | 错误信息，可空 |
| `started_at` | `TIMESTAMPTZ` | 开始时间，可空 |
| `finished_at` | `TIMESTAMPTZ` | 结束时间，可空 |
| `created_at` | `TIMESTAMPTZ` | 创建时间 |

部分唯一约束（防止同一 Build 重复并发执行）：
```sql
CREATE UNIQUE INDEX uq_active_index_job_per_build
ON index_jobs(build_id)
WHERE status IN ('QUEUED', 'RUNNING');
```

## 4.5 `files`

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键 |
| `build_id` | `UUID` | 外键 -> `index_builds.id ON DELETE CASCADE` |
| `path` | `TEXT` | 仓库内规范化相对路径 |
| `content_hash` | `VARCHAR(64)` | SHA-256 内容哈希 |
| `size_bytes` | `BIGINT` | 文件字节大小 |
| `line_count` | `INTEGER` | 文件总行数（1-based 上界） |
| `language` | `VARCHAR` | `python` / `markdown` |
| `is_test` | `BOOLEAN` | 是否测试文件 |
| `parse_status` | `VARCHAR` | `SUCCESS` / `PARTIAL_ERROR` / `FAILED` |
| `parse_error` | `TEXT` | 解析错误摘要，可空 |

约束：`UNIQUE(build_id, path)`。

## 4.6 `symbols`

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键 |
| `build_id` | `UUID` | 外键 -> `index_builds.id ON DELETE CASCADE` |
| `file_id` | `UUID` | 外键 -> `files.id ON DELETE CASCADE` |
| `parent_symbol_id` | `UUID` | 自引用外键 -> `symbols.id ON DELETE CASCADE`，可空 |
| `kind` | `VARCHAR` | `module` / `class` / `function` / `method` |
| `name` | `VARCHAR` | 短符号名 |
| `qualified_name` | `TEXT` | 完整限定名（依据探测到的包根或 `src/` 根计算） |
| `signature` | `TEXT` | 声明签名 |
| `docstring` | `TEXT` | 文档字符串，可空 |
| `start_line` | `INTEGER` | 起始行（1-based，含装饰器） |
| `end_line` | `INTEGER` | 结束行（1-based，闭区间） |
| `start_byte` | `BIGINT` | 起始字节偏移 |
| `end_byte` | `BIGINT` | 结束字节偏移 |
| `is_exported` | `BOOLEAN` | 是否公开导出符号 |
| `code_hash` | `VARCHAR(64)` | 符号源码哈希 |

约束：`UNIQUE(file_id, qualified_name, start_byte)`。

## 4.7 `code_chunks`

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键（同步作为 Qdrant Point ID） |
| `build_id` | `UUID` | 外键 -> `index_builds.id ON DELETE CASCADE` |
| `file_id` | `UUID` | 外键 -> `files.id ON DELETE CASCADE` |
| `symbol_id` | `UUID` | 外键 -> `symbols.id ON DELETE SET NULL`，可空 |
| `parent_chunk_id` | `UUID` | 父 Chunk ID，可空 |
| `chunk_type` | `VARCHAR` | `function` / `method` / `function_part` / `statement_part` / `line_span_part` / `class_summary` / `module_summary` / `markdown` / `fixed_window` |
| `content` | `TEXT` | 实际展示给模型的原始代码或概览文本 |
| `search_text` | `TEXT` | 用于检索编码的结构化增强文本（严格受 `CODE_CHUNK_MAX_TOKENS` 校验） |
| `content_hash` | `VARCHAR(64)` | 内容哈希 |
| `token_count` | `INTEGER` | `search_text` 的 Token 数量 |
| `start_line` | `INTEGER` | 外包起始行（1-based） |
| `end_line` | `INTEGER` | 外包结束行（1-based） |
| `source_spans` | `JSONB` | **实际包含在该 Chunk 正文中的连续原文行区间数组**（如 `[[10, 14], [50, 68]]`；未展示的方法体空洞绝不列入） |
| `metadata` | `JSONB` | 扩展元数据（如行内字节偏移 `start_byte/end_byte`、`navigational_only`、`is_truncated_literal`） |
| `created_at` | `TIMESTAMPTZ` | 创建时间 |

## 4.8 `symbol_edges`

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键 |
| `build_id` | `UUID` | 外键 -> `index_builds.id ON DELETE CASCADE` |
| `source_symbol_id` | `UUID` | 外键 -> `symbols.id ON DELETE CASCADE` |
| `target_symbol_id` | `UUID` | 外键 -> `symbols.id ON DELETE SET NULL`，未解析时为空 |
| `relation_type` | `VARCHAR` | `CALLS` / `IMPORTS_SYMBOL` / `INHERITS` / `REFERENCES` / `TESTS` |
| `target_name` | `TEXT` | 源码中原始目标表达式文本 |
| `resolution_status` | `VARCHAR` | `RESOLVED` / `CANDIDATE` / `UNRESOLVED` |
| `resolution_method` | `VARCHAR` | `LOCAL_LEXICAL` / `SELF_METHOD` / `INHERITED_CANDIDATE` / `EXPLICIT_IMPORT` / `INIT_REEXPORT` / `UNIQUE_GLOBAL_HEURISTIC` / `SHADOWED_OR_DYNAMIC` |
| `heuristic_weight` | `FLOAT` | **静态启发式关联权重**（`0.0 ~ 1.0`，仅用于图排序优先级，不代表统计校准概率） |
| `evidence_file_id` | `UUID` | 外键 -> `files.id ON DELETE CASCADE` |
| `start_line` | `INTEGER` | 关系发生行号（1-based） |

## 4.9 `file_imports`

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键 |
| `build_id` | `UUID` | 外键 -> `index_builds.id ON DELETE CASCADE` |
| `source_file_id` | `UUID` | 导入方文件 ID |
| `target_file_id` | `UUID` | 仓库内目标文件 ID（含经 `__init__.py` 一层重导出解析的目标），外部或未解析为空 |
| `imported_module` | `TEXT` | 导入模块路径 |
| `imported_name` | `VARCHAR` | `from x import y` 中的 `y`，可空 |
| `alias` | `VARCHAR` | 别名，可空 |
| `resolution_status` | `VARCHAR` | `RESOLVED` / `EXTERNAL` / `UNRESOLVED` |
| `line` | `INTEGER` | 行号 |

## 4.10 `chat_sessions` 与 `chat_messages`

`chat_sessions`：

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键 |
| `repository_id` | `UUID` | 外键 -> `repositories.id ON DELETE CASCADE` |
| `version_id` | `UUID` | 外键 -> `repository_versions.id ON DELETE CASCADE` |
| `build_id` | `UUID` | 外键 -> `index_builds.id ON DELETE SET NULL`（创建会话时锁定的索引构建） |
| `status` | `VARCHAR` | `ACTIVE` / `BUILD_ARCHIVED` |
| `title` | `VARCHAR` | 会话标题 |
| `created_at` | `TIMESTAMPTZ` | 创建时间 |
| `updated_at` | `TIMESTAMPTZ` | 更新时间 |

`chat_messages`（跨轮对话历史的**唯一权威源**）：

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` | 主键 |
| `session_id` | `UUID` | 外键 -> `chat_sessions.id ON DELETE CASCADE` |
| `client_request_id` | `UUID` | 客户端单次提问幂等标识（防止网络闪断重试导致重复生成与重复落库） |
| `run_id` | `UUID` | 服务端单次问答运行 ID（LangGraph Checkpointer 使用 `f"{session_id}:{run_id}"` 作为单轮独立 `thread_id`） |
| `role` | `VARCHAR` | `user` / `assistant` |
| `status` | `VARCHAR` | `COMPLETED` / `CANCELLED` / `FAILED` |
| `content` | `TEXT` | 经引用校验收敛后的最终权威消息正文 |
| `citations` | `JSONB` | 服务端强绑定补齐后的结构化引用列表 |
| `tool_summary` | `JSONB` | 工具调用轨迹摘要 |
| `created_at` | `TIMESTAMPTZ` | 创建时间 |

约束：`UNIQUE(session_id, client_request_id, role)`。

## 4.11 关键数据库索引

必须建立：
- `repository_versions(repository_id, commit_sha)`（唯一）
- `index_builds(version_id, build_no)`（唯一）
- `uq_active_index_job_per_build`（部分唯一）
- `index_jobs(status, enqueued_at, last_dispatch_at, created_at)`、`index_jobs(status, heartbeat_at)`（支撑未派发补偿、排队巡检与心跳超时回收）
- `files(build_id, path)`（唯一）
- `symbols(build_id, name)`、`symbols(build_id, qualified_name)`、`symbols(file_id, start_line)`
- `code_chunks(build_id, file_id)`、`code_chunks(symbol_id)`
- `symbol_edges(build_id, source_symbol_id, relation_type)`、`symbol_edges(build_id, target_symbol_id, relation_type)`
- `file_imports(build_id, source_file_id)`、`file_imports(build_id, target_file_id)`
- `chat_messages(session_id, status, created_at)`、`UNIQUE(session_id, client_request_id, role)`

所有在线检索与工具 SQL 一律强制限定会话绑定的 `build_id`。

---

# 5. Qdrant 向量索引设计

每个 `index_build` 创建独立 Collection：`repolens_build_{build_id_hex}`（记录于 `index_builds.qdrant_collection`）。

向量配置：
1. **命名稠密向量 `dense`**：`size = build.embedding_dim`，`distance = Cosine`。
2. **命名稀疏向量 `bm25`**：`SparseVectorParams(modifier=Modifier.IDF)`。
   - **代码感知分词预处理**：在送入 `fastembed` `SparseTextEmbedding("Qdrant/bm25")` 前，执行统一轻量代码归一化（保留原始标识符如 `create_order` / `OrderService` 的同时，附加下划线与驼峰拆分词元 `create order service`），并严格保证文档端调 `embed()`、查询端调 `query_embed()`。
   - **双端统计对齐（服务端 IDF + 客户端实测 `avg_len`）**：
     - Qdrant 独立 Collection 保证服务端词项 `IDF` 严格限定于当前构建语料；
     - `fastembed` 客户端默认固定 `avg_len = 256.0`，因此构建流水线在组装完全部 Chunk 的预处理文本后，**先执行一遍轻量词元长度统计得出当前构建真实的 `corpus_avg_len`**，将 `{"model": "Qdrant/bm25", "tokenizer_version": "code_v1", "k": 1.2, "b": 0.75, "avg_len": corpus_avg_len}` 写入 `index_builds.sparse_config`；离线编码与在线检索均读取该 `sparse_config` 初始化 `SparseTextEmbedding`，确保评分完全真实且 100% 可复现。

Payload 结构（存轻量过滤字段，正文统一从 PostgreSQL 按主键批量回填）：

```json
{
  "chunk_id": "uuid",
  "build_id": "uuid",
  "repo_id": "uuid",
  "version_id": "uuid",
  "file_path": "services/order_service.py",
  "symbol_id": "uuid-or-null",
  "symbol_name": "create_order",
  "qualified_name": "services.order_service.OrderService.create_order",
  "chunk_type": "method",
  "is_test": false,
  "start_line": 12,
  "end_line": 24
}
```

---

# 6. 代码索引 Pipeline 与可靠任务机制

## 6.1 任务幂等、孤儿重投、租约心跳与取消围栏（Task Reliability）

针对异步任务在实际运行中可能遭遇的“异常入队失败、DB 提交后进程崩溃未投递、Worker 领消息后崩溃、Worker OOM 僵死、重复投递、删除与激活竞态”全场景，强制实施以下五条协议：

1. **分离“派发失败补偿”与“正常排队等待”（严禁误杀排队任务）**：
   - **未入队派发补偿（`status = 'QUEUED' AND enqueued_at IS NULL`）**：API 提交 DB 事务后调用 `.apply_async()`，成功则立即写入 `enqueued_at = now(), last_dispatch_at = now(), dispatch_attempts = 1`；若抛异常或进程在投递前退出，`enqueued_at` 保持 `NULL`。巡检器对 `enqueued_at IS NULL` 的记录按 `last_dispatch_at`（为空取 `created_at`）执行指数退避重投（如 `30s * 2^dispatch_attempts`）：一旦投递成功立即置 `enqueued_at = now()` 转入正常排队；**仅当 `enqueued_at IS NULL` 且 `dispatch_attempts >= MAX_JOB_DISPATCH_ATTEMPTS`（默认 3）仍无法连通 Broker 时，才标记为 `FAILED (BROKER_DISPATCH_FAILED)`**。
   - **已入队等待消费（`status = 'QUEUED' AND enqueued_at IS NOT NULL`）**：表示消息已进入队列（可能只是 Worker 正忙于处理前序仓库索引），**绝不能因补投次数耗尽而将其判为 `FAILED`**。为防御极端情况下 Broker 重启丢消息或 Worker 在 CAS 抢占前退出，巡检器仅当 `now() - last_dispatch_at > JOB_REDISPATCH_INTERVAL_SECONDS`（默认 `300s`）时低频补投同一 `job_id` 并刷新 `last_dispatch_at = now()`（CAS 保证幂等无副作用，且补投不计入失败上限）；排队等待单独受长超时 `JOB_MAX_QUEUE_WAIT_SECONDS`（默认 `3600s`）约束，仅当 `now() - enqueued_at > 3600s` 仍无任何 Worker 消费时才置为 `FAILED (QUEUE_WAIT_TIMEOUT)`。
2. **CAS 原子抢占与禁止盲目重投**：Celery 配置 `task_acks_late = False`。Worker 入口执行原子条件更新：`UPDATE index_jobs SET status='RUNNING', worker_id=:wid, started_at=now(), heartbeat_at=now() WHERE id=:job_id AND status='QUEUED'`；受影响行数为 `0` 时说明已被其他实例抢占或已被取消，立即无副作用退出。
3. **心跳续期与僵尸回收顺序契约**：Worker 在每个阶段切换及每处理完一批文件/向量时更新 `heartbeat_at`。巡检器发现 `status = 'RUNNING' AND now() - heartbeat_at > JOB_STALE_TIMEOUT_SECONDS`（默认 600s）时，**先在数据库事务中原子将 `index_jobs` 与 `index_builds` 状态置为 `FAILED (WORKER_STALE_TIMEOUT)`**（立即剥夺旧慢速 Worker 后续提交激活的资格），再执行幂等 `delete_collection_if_exists(qdrant_collection)`。
4. **阶段边界取消与删除顺序契约（Cancellation Fencing）**：`DELETE` 仓库或取消构建时，**先在数据库将 `repositories.status = 'DELETING'` 或任务置为 `CANCELLED`**，再通知终止并清理外部存储；Worker 封装 `assert_job_active(job_id, wid)` 在克隆后、解析落库前、每批 Qdrant Upsert 前校验自身仍为合法活跃 Worker，一旦失效立即停止写入并幂等清理当前构建的专属 Collection 后退出。

## 6.2 文件发现与包根探测

- 支持 `.py` 与 `.md`；遵循 `.gitignore`，过滤敏感凭据、二进制文件、超限文件与外部符号链接，移除快照内 `.git/`。
- **Python 模块根自动探测**：识别仓库根目录包与标准 `src/` 布局（例如 `src/httpx/...` 映射为 `httpx....` 而非 `src.httpx....`），支持解析 `__init__.py` 中的一层显式重导出（`from .client import Client` + `__all__`）。

## 6.3 结构化 Chunking、三级超长切分与 `search_text` 硬上限守卫

- 标准切分：`function`、`method`（附所属类签名注释头）、`class_summary`、`module_summary`、`markdown`。每个 Chunk 精确记录其包含的连续原文行区间数组 `source_spans`（例如拼接了第 `10~14` 行类头的第 `50~68` 行方法，记录为 `[[10, 14], [50, 68]]`）。
- **预留头部预算与三级正文切分（确保最终 `search_text` 绝不超限）**：
  - 预留结构化头部预算 `HEADER_RESERVED_TOKENS = 200`（路径、限定名、截断后签名与简短 Docstring），正文上限设为 `BODY_MAX_TOKENS = CODE_CHUNK_MAX_TOKENS - HEADER_RESERVED_TOKENS`（默认 `1000` Tokens）：
  1. **一级（AST 语句切分）**：函数体超过 `BODY_MAX_TOKENS` 时，按顶层 AST 语句边界切分为 `function_part`；
  2. **二级（逻辑行滑窗切分）**：若单条 AST 语句节点（如多行字典、长 SQL）仍超过 `BODY_MAX_TOKENS`，按逻辑代码行滑动切分为 `statement_part`；
  3. **三级（超长单行字节/Token 窗口切分）**：若极端单行自身（如压缩单行巨型常量字符串或数组）仍超过 `BODY_MAX_TOKENS`，继续按 UTF-8 安全 Token 窗口切分为 `line_span_part`（记录所在行号并在 `metadata` 中保存行内 `start_byte..end_byte` 偏移；对纯数据字面量超过 4 个分片的尾部标记 `is_truncated_literal=true` 停止冗余向量化，完整原文仍可通过快照文件读取）。
  - 组装完最终 `search_text` 后执行硬断言 `count_tokens(search_text) <= CODE_CHUNK_MAX_TOKENS`。

## 6.4 有限词法作用域与启发式关系消歧

建立 `IMPORTS`、`IMPORTS_SYMBOL`、`INHERITS`、`CALLS`、`REFERENCES`、`TESTS` 关系，明确静态分析支持范围与防误绑规则：

1. **局部遮蔽检查（Shadowing Guard）**：在将 `foo()` 绑定到同文件顶层函数或模块导入符号前，必须先检查当前函数参数表、当前函数体内的局部赋值名（`foo = ...`、`for foo in ...`、`with ... as foo`）及内层嵌套定义是否遮蔽了 `foo`。若发生遮蔽且非显式已知类构造，标记为 `UNRESOLVED (SHADOWED_OR_DYNAMIC, heuristic_weight = 0.0)`，绝不错误绑定到顶层同名函数！
2. **明确分级的启发式权重（`resolution_method` + `heuristic_weight`）**：
   - `LOCAL_LEXICAL`（同文件未被遮蔽定义）：`RESOLVED`, `weight = 0.95`
   - `EXPLICIT_IMPORT` / `INIT_REEXPORT`（经模块路径或一层 `__init__.py` 明确导入）：`RESOLVED`, `weight = 0.90`
   - `SELF_METHOD`（当前类已定义的 `self.m()` / `cls.m()`，注：子类覆写动态分派不确定性在元数据中保留说明）：`RESOLVED`, `weight = 0.85`
   - `INHERITED_CANDIDATE`（沿已解析基类链找到的父类方法）：`CANDIDATE`, `weight = 0.75`
   - `UNIQUE_GLOBAL_HEURISTIC`（全仓唯一公开同名函数/方法且调用语法吻合）：`CANDIDATE`, `weight = 0.45`
   - 其余重名属性调用、高阶函数参数调用、反射调用：`UNRESOLVED`, `weight = 0.0`

## 6.5 构建完成与活跃构建条件激活（防 TOCTOU 竞态与防评估串线）

严格区分 **“构建产物就绪（Build Ready）”** 与 **“切换为线上活跃索引（Promote Active Build）”**，消除检查与提交之间的竞态窗口：

1. **Compare-And-Commit 原子终态校验**：当 PG 元数据、Qdrant Upsert 与点数一致性检查全部完成后，在单个数据库事务中先锁定所属 `repositories` 与 `repository_versions` 行（`FOR UPDATE`），然后执行带严格护栏的状态更新：
   - 必须同时满足：`repositories.status = 'ACTIVE'`、`index_builds.status = 'BUILDING'`，且 `UPDATE index_jobs SET status = 'SUCCESS', finished_at = now() WHERE id = :job_id AND status = 'RUNNING' AND worker_id = :wid` 受影响行数为 **`1`**。
   - **竞态拦截**：若上述条件任一不满足（例如在最后一次检查后、提交前，任务刚被超时回收或仓库刚进入 `DELETING`），事务**立即回滚**，严禁将构建置为 `READY`，随后 Worker 幂等删除该 `qdrant_collection` 并退出。
2. **按用途与构建号条件激活**：
   - 事务校验通过后，将 `index_builds.status` 置为 `READY`、`ready_at = now()`。
   - **若 `build.purpose == 'EVALUATION'`**：**严禁修改 `repository_versions.active_build_id`**，仅保留该 `READY` 评估构建供实验运行器按 `build_id` 指定查询。
   - **若 `build.purpose == 'SERVING'`**：仅当 `active_build_id IS NULL` 或当前活跃构建的 `build_no < build.build_no` 时，才更新 `repository_versions.active_build_id = build.id`（确保并发构建场景下，晚完成的旧构建绝不会倒覆盖已上线的新构建）。

---

# 7. Retrieval Pipeline 与全链路预算控制

## 7.1 分层预算体系（防止中间态撑爆上下文）

不仅约束最终回答上下文，对工具返回与中间推理全程实施硬预算：

```env
TOOL_OUTPUT_MAX_TOKENS=2000       # 单次工具返回最大 Token 数
RELATION_PAGE_LIMIT=20            # callers/callees/references 单次最大返回边数
REPO_MAP_TOKEN_BUDGET=1500        # RepoMap 骨架最大 Token 数
CONTEXT_TOKEN_BUDGET=8000         # 候选证据包（同时供评估与最终回答共用）最大 Token 数
CONTEXT_MAX_CHUNKS=12             # 候选证据包最大代码块数
AGENT_RUN_TIMEOUT_SECONDS=90      # 整次问答端到端硬超时
```

- 当 `read_symbol` 目标符号（如超长类）超过 `TOOL_OUTPUT_MAX_TOKENS` 时：若未指定行区间，返回类/函数签名 + Docstring + 成员方法签名目录及行号范围，提示 Agent 按需传入 `start_line, end_line` 读取具体片段。
- 关系查询工具按 `heuristic_weight DESC, file_path ASC` 排序分页，最多返回前 `RELATION_PAGE_LIMIT` 条并附带 `total_count` 与 `truncated: bool`。

## 7.2 Hybrid Retrieval -> Reranker -> Graph Expansion

1. **Query Router**：精确标识符规则直达符号索引，自然语言问题走结构化意图分类（`ARCHITECTURE / SYMBOL_LOOKUP / CODE_QA / CALL_FLOW / IMPACT_ANALYSIS / TEST_DISCOVERY / UNKNOWN`）。
2. **Hybrid Search**：针对当前会话绑定的 `build.qdrant_collection` 执行 `Prefetch(dense, top=30)` + `Prefetch(bm25, top=30)` + `Fusion.RRF(top=20)`。
3. **Reranker**：批量回填 `search_text` 后经 `RerankerProvider` 精排取 Top 10。
4. **Graph Expansion**：取最多 3 个已绑定符号的高分种子，按意图受限 1 跳扩展（最多 10 个邻居，保留 `resolution_method` 与 `heuristic_weight`，不挤占精排核心命中）。

## 7.3 Context Builder（前置组装带精确多段区间的权威证据包）

每次检索或补充检索完成后，**立即运行 `Context Builder`** 生成受 `CONTEXT_TOKEN_BUDGET`（8000 Tokens）约束的 `ContextPack`：
- 按文件与行号区间合并包含/重叠片段，补充所属类签名头。
- **多段真实可见源码区间（`source_spans`）**：每条入选证据 `ContextEvidenceItem` 严格记录**实际展示在 `ContextPack` 文本中的连续原文行区间列表 `source_spans: list[tuple[int, int]]`**（例如拼接了第 `10~14` 行类声明头与第 `50~68` 行方法体的证据，`source_spans = [(10, 14), (50, 68)]`；对于 `class_summary` / `module_summary`，仅将其实际展示的签名/Docstring 原文行区间记入 `source_spans`，或将其纯合成目录行标记为 `navigational_only = True` 不可直接作为实现代码引用，引导 Agent 调用 `read_symbol` 获取连续原文后再引用）。
- 为每个可引用片段分配本轮唯一短证据编号 `E1, E2, ..., Ek`，存入 `final_context_evidence: dict[str, ContextEvidenceItem]`。

---

# 8. LangGraph Agent、强绑定引用校验与流式收敛协议

## 8.1 只读工具集（全部锁定会话 `build_id` 与输出预算）

| Tool 名称 | 入参 | 说明 |
| :--- | :--- | :--- |
| `get_repo_map` | `focus_symbols: list[str] \| None = None` | 获取 PageRank 排序后的紧凑仓库结构图（`<= 1500` Tokens） |
| `search_code` | `query: str, top_k: int = 10, include_tests: bool = True` | 混合检索 + Reranker |
| `lookup_symbol` | `symbol_name: str, kind: str \| None = None` | 精确/后缀匹配符号定义元数据与行号范围 |
| `read_symbol` | `symbol_id: str, start_line: int \| None = None, end_line: int \| None = None` | 从只读快照卷读取符号源码（超预算自动返回骨架与分段提示） |
| `find_references` | `symbol_id: str, page: int = 1` | 分页查询指向该符号的所有关系边（上限 20 条/页） |
| `get_callers` | `symbol_id: str, page: int = 1` | 分页查询上游调用方 |
| `get_callees` | `symbol_id: str, page: int = 1` | 分页查询下游被调用方（显式区分 `RESOLVED / CANDIDATE / UNRESOLVED`） |
| `search_tests` | `symbol_id: str \| None = None, query: str \| None = None` | 查找关联测试边或检索测试文件 |

## 8.2 Workflow（先裁剪装包、再评估充分性）

为彻底消除“Evidence Assessment 看到大量未裁剪原始工具输出认为证据充分，结果后续被 Context Builder 截断丢失”的不一致，固定工作流顺序如下：

```text
START (校验请求幂等键与 Session 锁，从 PostgreSQL chat_messages 加载最近 5 轮 COMPLETED 历史)
  |
  v
QUERY_UNDERSTANDING & INTENT_ROUTER
  |
  v
INITIAL_RETRIEVAL & GRAPH_EXPANSION
  |
  v
CONTEXT_BUILDER (生成 <= 8000 Tokens 的权威候选包 ContextPack [E1..Ek])
  |
  v
EVIDENCE_ASSESSMENT (严格基于当前 ContextPack 判断是否足以回答问题)
  |
  +-------------------------------+
  |                               |
INSUFFICIENT                  SUFFICIENT
(未超迭代/工具/时间预算)      (或已达任一预算上限)
  |                               |
  v                               v
ADDITIONAL_RETRIEVAL        GENERATE_ANSWER (仅允许引用 ContextPack 中的 [Ei:start-end])
(执行带参 next_tool_calls，        |
 幂等签名去重)                    v
  |                         CITATION_VALIDATION (多段 source_spans 归属校验与服务端回填)
  +--> 回到 CONTEXT_BUILDER       |
                                  v
                                 END (先提交 COMPLETED chat_messages 事务，再推送 SSE final_answer)
```

## 8.3 证据多段区间强绑定校验（防张冠李戴与防摘要空洞错引）

1. **约束模型输出**：在 `GENERATE_ANSWER` 中，模型正文内联使用 `[E1:52-60]` 格式标记引用（无需模型手写文件路径和 Commit SHA）。
2. **服务端解析与严格 `source_spans` 归属校验**：
   - 提取所有内联引用标记 `(evidence_id, cited_start, cited_end)`；
   - **绑定检查 1**：`evidence_id` **必须存在于本轮最终 `ContextPack`（`final_context_evidence`）中**，且 `navigational_only != True`；
   - **绑定检查 2（防空洞与跨文件混搭）**：`cited_start` 与 `cited_end` **必须完整落在该条 `evidence_id` 的某一个连续可见原文子区间 `(span_start, span_end) in Ei.source_spans` 内部**（即存在某个子区间满足 `span_start <= cited_start <= cited_end <= span_end`；彻底杜绝“用证据 A 的 ID 配文件 B 的行号”以及“引用了类摘要中未实际展示的方法体行号”）；若只写了 `[E1]` 未写行号且 `E1.source_spans` 为单一连续区间，默认取该区间，若为多段非连续区间则要求必须指定具体子区间；
   - **服务端权威补齐**：由后端直接从 `final_context_evidence[evidence_id]` 与快照文件填充准确的 `file_path`、`symbol_name`、`commit_sha` 及对应 `cited_start..cited_end` 的真实源码 `snippet`。
3. **非法引用收敛**：越界、落入未展示空洞或指向不存在 `Ex` 的标记一律由服务端清洗剔除（若清洗后正文失去全部有效引用且非拒答题，允许在剩余时间预算内触发最多 1 次受控重生成，或附加明确的系统未验证说明），同时忠实记录校验前原始违规率。

## 8.4 消息持久化权威源、幂等恢复协议与 SSE 收敛

为彻底解决“业务表 `chat_messages` 与 LangGraph Checkpointer 双写不一致”以及“落库成功但 SSE 网络闪断导致客户端重试重复扣费生成”的问题，制定以下恢复协议：

1. **单一对话历史权威源（Single Source of Truth）**：
   - PostgreSQL 中 `status = 'COMPLETED'` 的 `chat_messages` 记录是跨轮对话历史的**唯一权威源**。每次新请求进入 `START` 节点时，直接从 `chat_messages` 按 `created_at` 查询最近 5 轮 `COMPLETED` 问答组装 `conversation_history`，**不从 LangGraph Checkpoint 读取跨轮对话历史**。
   - LangGraph PostgreSQL Checkpointer 的 `thread_id` 采用单次运行粒度 `f"{session_id}:{run_id}"`，仅用于记录单轮内部的节点流转快照、故障排查与可观测回放，从而使业务消息事务与 Checkpointer 完全解耦，不存在跨轮状态撕裂。
2. **请求幂等键重放（`client_request_id`）**：
   - `POST /api/v1/chat/stream` 请求体携带客户端生成的 `client_request_id: UUID`。
   - 入口先按 `(session_id, client_request_id, role='assistant')` 查询 `chat_messages`：若已存在 `COMPLETED` 记录（说明上次请求已完成落库，仅最后一步 SSE 响应在网络层丢失），服务端**不重新调用模型**，直接重放 `run_started -> final_answer -> run_finished` 事件流后结束。
3. **同一 Session 单活跃 Run 互斥**：未命中已完成幂等记录时，通过 Redis `SET session_lock:{session_id} {run_id} NX EX 120` 加锁（执行期间续期，`finally` 比对 `run_id` 释放）；并发请求立即返回 HTTP `409 Conflict`。
4. **先提交数据库、后发送 `final_answer` 的严格顺序与前端覆盖规则**：
   ```text
   run_started -> node_started -> tool_call -> tool_result -> token (流式草稿)
   -> [answer_reset (可选)] -> (服务端完成 PG 事务提交 user + COMPLETED assistant 消息)
   -> final_answer {message_id, content, citations, tool_summary} -> run_finished
   ```
   前端收到 `final_answer` 后**原子覆盖流式草稿气泡**；若在 PG 事务提交前客户端断连，中止任务并将记录记为 `CANCELLED`（或不提交 `COMPLETED`），保证任何未完成请求绝不污染后续对话历史。

---

# 9. FastAPI API 汇总

统一前缀：`/api/v1`。

- **健康检查**：`GET /api/v1/health`
- **仓库与构建生命周期**：
  - `POST /api/v1/repositories`（支持 `git_url`, `ref`, `force_reindex`；解析 SHA，复用活跃构建或创建新 `index_build` + `index_job`）
  - `GET /api/v1/repositories`
  - `GET /api/v1/repositories/{repo_id}`
  - `GET /api/v1/repositories/{repo_id}/versions`（含各版本下的 `active_build_id` 与历史构建列表）
  - `POST /api/v1/repositories/{repo_id}/versions/{version_id}/reindex`（创建新 `index_build`，完成后蓝绿切换 `active_build_id`）
  - `DELETE /api/v1/repositories/{repo_id}`（置 `DELETING` 围栏 -> 取消任务 -> Drop 关联 Qdrant Collections -> PG 级联删除 -> 清理快照目录）
- **任务状态**：`GET /api/v1/index-jobs/{job_id}`（读取时顺带检查心跳超时）
- **源码树、文件内容与 RepoMap**（均支持传入 `build_id`，未传时默认取 `version.active_build_id`）：
  - `GET /api/v1/repositories/{repo_id}/repo-map`
  - `GET /api/v1/repositories/{repo_id}/tree`
  - `GET /api/v1/repositories/{repo_id}/files/content`
- **符号与代码图**：
  - `GET /api/v1/repositories/{repo_id}/symbols`
  - `GET /api/v1/repositories/{repo_id}/symbols/{symbol_id}`
  - `GET /api/v1/repositories/{repo_id}/symbols/{symbol_id}/callers`
  - `GET /api/v1/repositories/{repo_id}/symbols/{symbol_id}/callees`
  - `GET /api/v1/repositories/{repo_id}/symbols/{symbol_id}/references`
- **独立检索评估接口**：`POST /api/v1/search`（指定 `build_id` 执行检索并返回各路排名）
- **会话与流式问答**：
  - `POST /api/v1/sessions`（锁定当前 `active_build_id`）
  - `GET /api/v1/repositories/{repo_id}/sessions`
  - `GET /api/v1/sessions/{session_id}`
  - `GET /api/v1/sessions/{session_id}/messages`
  - `DELETE /api/v1/sessions/{session_id}`
  - `POST /api/v1/chat/stream`

---

# 10. Next.js 前端

1. **Phase 4 最小闭环页（前移验证）**：先完成极简可用的聊天流 + 点击引用弹出源码行预览，第一时间端到端检验回答与引用质量。
2. **Phase 5 完整产品工作台**：
   - **Repository Dashboard（`/`）**：仓库导入、Commit 与 `index_build` 状态卡片、阶段进度轮询、失败/升级一键 `Reindex`、仓库删除。
   - **Repository Workspace（`/repos/[repoId]`）**：左侧 File Tree 与 PageRank RepoMap 切换；中间多会话管理、SSE 草稿流式显示与 `final_answer` 无缝收敛替换、折叠式工具轨迹展示（对 `BUILD_ARCHIVED` 旧会话提示一键基于最新构建开启新会话）；右侧/底部 **Code Viewer & Evidence Inspector**（语法高亮、点击 `[E1:14-20]` 自动加载对应文件滚动高亮第 14~20 行、展示 `resolution_method` 溯源标签）。

---

# 11. 测试与评估标准

## 11.1 单元与故障注入集成测试

除常规解析、三级切分、RRF、作用域防遮蔽单元测试外，集成测试**必须覆盖以下生命周期与竞态故障用例**：
1. **派发补偿与繁忙排队保护**：模拟 `enqueued_at IS NULL` 崩溃孤儿经退避重投恢复，以及 Broker 持续不可达时达上限置 `BROKER_DISPATCH_FAILED`；同时验证前序任务长时间占用 Worker 期间，后序已成功入队（`enqueued_at IS NOT NULL`）的排队任务**不会被巡检器误判失败**，并在前序完成后正常执行。
2. **杀 Worker 超时回收与并发新旧构建**：模拟 `RUNNING` 任务心跳超时回收，以及两个 `SERVING` 构建乱序完成时 `build_no` 较小者不会倒覆盖较新的 `active_build_id`。
3. **评估构建隔离断言**：运行 `purpose='EVALUATION'`（如 Fixed-size 基线）构建完成后，验证 `repository_versions.active_build_id` 保持原线上构建不变。
4. **TOCTOU 提交前窗口竞态**：注入钩子模拟 Worker 通过阶段检查后、最终激活事务提交前，任务被置为超时 `FAILED` 或仓库被置为 `DELETING`，验证 Compare-And-Commit 事务回滚、禁止激活且无残留 Qdrant Collection。
5. **请求幂等重放与张冠李戴/空洞错引拦截**：模拟相同 `client_request_id` 重试直接重放已落库 `COMPLETED` 消息不重复生成；构造“证据 A 的 ID + 文件 B 的行号”以及“落入多段 `source_spans` 中间未展示方法体空洞的行号”，验证 100% 拦截。

## 11.2 评测集分阶段建设与结构

- **基准仓库固定**：选定 2 个真实纯 Python 开源仓库并锁定 Commit SHA（如 `tiangolo/typer` + `encode/httpx`）。
- **两步走规模**：
  - **Phase 2 前置建立 20 道人工核验 Mini Dev 题**（涵盖定位、逻辑问答、跨文件调用、无答案题），使 Phase 2、Phase 3、Phase 4 逐步量化回归。
  - **Phase 6 扩充至完整 100 道人工核验评测集**（20 函数/类定位 + 15 模块理解 + 25 跨文件调用链 + 15 依赖与影响分析 + 15 测试定位 + 10 库外无答案题；划分为 **70 道开发集 + 30 道冻结 Holdout 测试集**）。
- 每道评测题至少标注：`question`、`repository_id`、`commit_sha`、`answerability`（`ANSWERABLE` / `UNANSWERABLE`）、`expected_files`、`expected_symbols`、`expected_line_spans` 以及标准答案核心事实点列表 `key_facts`（用于回答完整性评分）。

## 11.3 检索、Agent 与工程核心指标口径

### 1) 切分无关检索指标（Retrieval Metrics）

| 指标 | 目标参考值 | 精确计算口径 |
| :--- | :---: | :--- |
| `File Recall@10` | `>= 0.85` | Top 10 检索片段所属文件路径覆盖 `expected_files` 集合的平均比例 |
| `Symbol Recall@10` | `>= 0.80` | Top 10 检索片段 `source_spans` 与 `expected_symbols` 定义行区间存在有效交集的平均比例 |
| `Span Recall@10` | `>= 0.80` | `expected_line_spans` 中被 Top 10 检索片段 `source_spans` 累计行覆盖率 `>= 50%` 的比例 |
| `MRR@10` | `>= 0.50` | 首个满足 `expected_line_spans` 行覆盖率 `>= 50%` 片段排名的倒数均值 |

### 2) Agent 回答与引用指标（Agent & Citation Metrics）

| 指标 | 目标参考值 | 精确计算口径 |
| :--- | :---: | :--- |
| `Post-Validation Citation Validity` | `>= 0.98` | 最终输出引用中，真实存在于 `final_context_evidence` 且落入其 `source_spans` 有效连续子区间的比例（同时单列报告校验前 `Raw Validity` 与校验器 `Interception Rate`） |
| `Citation Support Accuracy` | `>= 0.80` | 已通过位置校验的引用代码片段确实在语义上支撑对应陈述句的比例（固定 Rubric 独立裁判评分 + 人工抽检复核） |
| `Task Success Rate` | `>= 0.70` | 对可回答题，最终回答准确覆盖该题预标注 `key_facts` 核心事实点 `>= 80%` 且无事实性编造的题目占比 |
| `Abstention Accuracy` | `>= 0.80` | 对 10 道 `UNANSWERABLE` 无答案题，明确声明仓库中未找到对应实现且未捏造代码的比例 |

### 3) 静态图质量与工程性能指标（Graph & Engineering Metrics）

- **静态图边精确率（Graph Edge Precision）**：随机抽样 100 条 `CALLS / IMPORTS_SYMBOL / INHERITS` 边人工核验，按 `resolution_method` 分桶报告真实精确率。
- **工程性能指标**：记录索引耗时、单次检索耗时、端到端 P50 / P95 延迟（演示仓初始参考目标：简单问题 P50 `<= 8s` / P95 `<= 20s`，复杂多跳问题 P95 `<= 45s`）、每问平均 Token 消耗、平均工具调用次数与存储占用（需注明模型、服务商与硬件环境）。

## 11.4 五组严格单变量受控消融实验（Ablation Study）

五组实验**强制锁定完全相同的生成模型、`temperature = 0`、回答提示词模板、`CONTEXT_TOKEN_BUDGET = 8000`，且全部统一经过相同的服务端 `Citation Verification` 流水线**（从而将“引用校验器的拦截贡献”与“Agent 多步检索规划的贡献”干净解耦）：

| 实验组 | 检索与上下文方案 | 检索轮次模式 | 严格单变量归因目标 |
| :--- | :--- | :--- | :--- |
| **G0 (Baseline)** | Fixed-size Chunk (`purpose=EVALUATION`) + Dense Only | 单轮检索生成 | 朴素固定窗口向量检索基线 |
| **G1** | AST Chunk + Dense Only | 单轮检索生成 | 对比 G0：单独量化 **AST 结构化切分** 的收益 |
| **G2** | AST Chunk + Hybrid (Dense + Sparse BM25 + RRF) + Reranker | 单轮检索生成 | 对比 G1：单独量化 **混合检索与精排** 的收益 |
| **G3** | G2 + Code Graph Expansion & PageRank RepoMap | 单轮检索生成 | 对比 G2：单独量化 **静态代码图扩展** 的收益 |
| **G4 (Final)** | G3 + LangGraph Multi-step Retrieval Planning | 多步规划检索生成 | 对比 G3：单独量化 **Agent 多步检索规划** 在复杂多跳问题上的净收益 |

> 注：针对每组同步输出 `Raw Citation Validity`（校验前）与 `Post-Validation Citation Validity`（校验后），单独量化 `Citation Verification` 模块拦截错引的防幻觉效果。

---

# 12. 项目代码与文档目录（功能域代码 + 跨模型台账 + 双层面试文档）

> **文件组织原则**：
> 1. **业务代码按功能领域（Domain）组织**，绝不按 `phase1/phase2` 划分目录。
> 2. **根目录 `AGENTS.md` + `PROGRESS.md` 负责“跨模型/跨会话工程交接”**：确保无论切换 GPT、Gemini 还是 Claude，新会话都能秒级对齐当前阶段、锁定参数与遗留事项。
> 3. **`docs/` 采用“固定功能手册（终局复习权威源）+ 阶段增量走查单（过程消化指南）”双层结构**：服务于开发者本人高效掌握全局与备战面试。

```text
repolens/
├── backend/
│   ├── app/
│   │   ├── api/v1/          # health, repositories, indexing, files, symbols, search, chat
│   │   ├── core/            # config, logging, exceptions, locks
│   │   ├── db/              # models, repositories, session, migrations
│   │   ├── ingestion/       # github_loader, snapshot_store, file_filter, package_layout
│   │   ├── parser/          # python_parser, scope_analyzer, symbol_extractor, relation_extractor
│   │   ├── indexing/        # chunker, embedding, vector_store, pipeline
│   │   ├── retrieval/       # dense_search, bm25_search, fusion, reranker, context_builder
│   │   ├── code_graph/      # graph_builder, graph_search, repo_map
│   │   ├── agent/           # state, tools, nodes, routing, citations, workflow
│   │   ├── providers/       # chat, embedding, sparse, reranker
│   │   ├── observability/   # tracing
│   │   ├── evaluation/      # dataset, metrics, ablation_runner, graph_precision
│   │   └── main.py
│   ├── worker/              # celery_app, tasks, heartbeat
│   ├── tests/               # fixtures, unit, integration, smoke
│   ├── scripts/             # index_repo.py, run_evaluation.py, dump_trace.py
│   ├── pyproject.toml
│   └── Dockerfile
│
├── frontend/
│   ├── src/
│   │   ├── app/
│   │   ├── components/      # chat, repository, code-viewer, evidence
│   │   ├── hooks/
│   │   ├── lib/             # api-client, sse-parser
│   │   └── types/
│   ├── package.json
│   └── Dockerfile
│
├── infra/
│   └── docker-compose.yml
│
├── evaluation/
│   ├── datasets/            # mini_dev_20.json, benchmark_100.json
│   ├── results/
│   └── reports/
│
├── docs/
│   ├── handbook/                                 # 【固定功能模块手册：随阶段演进，面试复习唯一权威源】
│   │   ├── 00_architecture_and_lifecycle.md      # 全局架构、源码/构建双层版本、异步任务幂等与锁
│   │   ├── 01_parsing_and_code_graph.md          # Tree-sitter、AST 切分、词法遮蔽消歧、PageRank RepoMap
│   │   ├── 02_hybrid_retrieval_and_indexing.md   # 构建级独立 Collection、Dense+BM25、RRF、Reranker
│   │   ├── 03_agent_streaming_and_citations.md   # LangGraph 状态机、分层预算、强绑定引用、SSE 收敛协议
│   │   └── 04_evaluation_and_ablation.md         # 切分无关指标、G0~G4 消融归因、图准确率与 Bad Case
│   │
│   └── walkthroughs/                             # 【分阶段增量导读指南：每阶段结束自动生成，每次 15 分钟消化】
│       ├── phase_0_guide.md
│       ├── phase_1_guide.md
│       ├── phase_2_guide.md
│       ├── phase_3_guide.md
│       ├── phase_4_guide.md
│       ├── phase_5_guide.md
│       └── phase_6_guide.md
│
├── AGENTS.md                                     # 【多模型统一入口规则：约束任意 AI 先读 PROGRESS.md 与本规格书】
├── PROGRESS.md                                   # 【跨模型推进与交接台账：阶段状态、锁定版本/SHA、实测命令、交接备注】
├── .env.example
├── .gitignore
├── README.md
└── Makefile
```

---

# 13. 分阶段开发计划（Phase 0 ~ Phase 6）

本计划完全厂商中立（适用于 GPT/Codex、Gemini、Claude 等任意同级编码 Agent）。每阶段单独执行，完成后**同步更新 `PROGRESS.md`、自动生成阶段导读指南并暂停进入人工 Review 检查点**，经开发者确认验收通过（状态更新为 `ACCEPTED`）并提交 Git Commit 后，再解锁下一阶段。

---

## Phase 0：工程初始化与基础设施

### 目标
建立前后端骨架、锁定版本的基础设施编排、共享源码快照卷、健康检查、跨模型交接台账与双层文档目录。

### 任务
1. 初始化 `backend`（`uv` + Python 3.12 + FastAPI + SQLAlchemy 2.0 + Alembic + structlog）与 `frontend`（Next.js App Router + TypeScript + Tailwind CSS）。
2. 配置 `infra/docker-compose.yml`（锁定 PostgreSQL 16、Qdrant 指定版本、Redis 7、Backend、Worker、Frontend 及共享快照卷 `repo_snapshots`）。
3. 实现统一配置、错误响应与 `/api/v1/health`（实测检查 PG、Qdrant、Redis 与快照卷权限）。
4. 配置 Ruff、Pyright、Pytest、GitHub Actions、`.env.example`、`Makefile`。
5. 初始化根目录 `AGENTS.md` 与 `PROGRESS.md`（按第 14.2 节模板建立状态总表与实测命令记录）。
6. 初始化 `docs/handbook/00_architecture_and_lifecycle.md` 初版并生成 `docs/walkthroughs/phase_0_guide.md`。

### Agent Task 0
```text
请根据 RepoLens 项目规格（v1.3）执行 Phase 0：工程初始化与基础设施。
只完成骨架与基础连通，不提前实现后续业务功能。完成后实测启动与基础测试，初始化根目录 AGENTS.md 与 PROGRESS.md（将 Phase 0 标为 WAITING_HUMAN_REVIEW），生成 docs/handbook/00_architecture_and_lifecycle.md 初版与 docs/walkthroughs/phase_0_guide.md（严格按第 14.4 节模板编写），汇报并停止。
```

---

## Phase 1：源码版本/索引构建双层存储、可靠任务与 AST 解析切分

### 目标
落地 `repository_versions` + `index_builds`（区分 `SERVING / EVALUATION`）双层 Schema、带未派发补偿/排队保护/CAS/心跳/Compare-And-Commit 竞态保护的索引框架、包根探测、Tree-sitter 解析与三级容错 AST Chunking（维护精确 `source_spans` 与 `search_text` 硬上限）。

### 阶段边界修订（开发者确认，2026-11-15）
- 新增 PARSED：阶段1解析任务 SUCCESS、构建 PARSED，不修改 active_build_id；阶段2为已有构建新增向量任务，真实向量校验后才进入 READY。阶段1实现并测试最终激活事务，但实际导入绝不伪造向量。
- 独立轻量维护进程复用后端镜像，每15秒巡检 PG，不依赖 Broker 投递维护任务；处理派发补偿、超时及幂等删除。
- 未指定来源的源码浏览仍按活跃构建路由；阶段1必须显式选择 version_id 或 build_id。静态 RepoMap 按文件/符号分页，不提前实现 PageRank。

### 任务
1. 建立全部核心表 Models 与 Alembic 迁移（含 `purpose`、`sparse_config`、`source_spans`、`client_request_id` 与 `uq_active_index_job_per_build` 部分唯一索引）。
2. 实现 GitHub URL 校验、`git ls-remote` SHA 解析、不可变源码快照检出（移除 `.git/`）及包根（含 `src/` 布局）自动探测。
3. 实现可靠异步任务协议：分离未派发补偿（`enqueued_at IS NULL`）与已入队排队等待（`enqueued_at IS NOT NULL`，严禁误杀繁忙排队任务）、Worker CAS 抢占、阶段心跳与超时回收、Compare-And-Commit 原子条件激活（评估构建永不激活为线上构建，旧 `build_no` 不倒覆盖新构建）。
4. 实现 Tree-sitter 解析器与三级容错 Chunker（AST 语句 -> 逻辑行 -> 超长单行 Token 窗口，预留头部预算确保 `search_text <= CODE_CHUNK_MAX_TOKENS`，准确记录 `source_spans`）。
5. 实现仓库与版本/构建管理 API、`/tree`、`/files/content` 与静态初版 `/repo-map`。

### 验收条件
- 单元测试覆盖解析行号、包根限定名、三级超长单行兜底与 `search_text` 长度硬断言。
- 集成测试覆盖：重复投递幂等、未入队派发退避补偿与 Worker 繁忙正常排队不误杀、杀 Worker 超时回收、并发新旧构建条件激活、评估构建不串线、以及提交前窗口 TOCTOU 竞态回滚拦截。

### Agent Task 1
```text
请先读取 PROGRESS.md 确认 Phase 0 已验收并查看交接备注，再根据 RepoLens 项目规格（v1.3）执行 Phase 1：双层版本模型（含 SERVING/EVALUATION 隔离）、可靠异步任务（含未入队补偿与正常排队保护分离、CAS 抢占及 Compare-And-Commit 防竞态激活）与三级容错 AST 解析切分（记录精确 source_spans）。补齐完整单元与故障注入集成测试，更新 PROGRESS.md（置 Phase 1 为 WAITING_HUMAN_REVIEW）、docs/handbook/00 与 01 手册，生成 docs/walkthroughs/phase_1_guide.md 后停止。
```

---

## Phase 2：实测 `avg_len` 混合检索、Reranker 与 20 题早期评测集

### 目标
打通独立构建 Collection（服务端独立 IDF + 客户端语料实测 `avg_len` 固化）的混合索引与精排检索，并前移建立 20 道人工核验 Mini Dev 评测集跑通早期检索基线（G0 / G1 / G2 检索侧）。

### 任务
1. 实现 `ChatModelProvider`、`EmbeddingProvider`、`SparseEncoder`（构建时统计真实 `corpus_avg_len` 固化至 `sparse_config`，严格区分 `embed` 与 `query_embed`）与 `RerankerProvider`。
2. 为每个 `index_build` 创建独立 Qdrant Collection，跑通编码、批量写入、数量一致性校验与 Compare-And-Commit 条件激活；在 `DELETE` 与回收清理中落实幂等 `delete_collection_if_exists`。
3. 实现 Qdrant `Prefetch + RRF` 混合检索、Reranker 精排及 `POST /api/v1/search`。
4. 实现评估专用 Fixed-size Chunker 构建分支（`purpose='EVALUATION', chunk_strategy='fixed'`）与切分无关检索评测器（`File / Symbol / Span Recall@10`, `MRR@10`）。
5. 配合完成 **20 道 Mini Dev 题** 核验，实测对比 G0 / G1 / G2 检索指标，并将选定的基准仓库 URL 与锁定 Commit SHA 登记至 `PROGRESS.md`。

### Agent Task 2
```text
请先读取 PROGRESS.md 确认 Phase 1 状态与交接备注，再根据 RepoLens 项目规格（v1.3）执行 Phase 2：模型 Provider、实测 avg_len 固化配置的混合检索、Reranker 与 20 题 Mini Dev 检索评估。
严格落实构建级 corpus_avg_len 统计写入 sparse_config、区分 embed() 与 query_embed()、以及 EVALUATION 构建永不污染线上 active_build_id。完成后更新 PROGRESS.md（记录锁定的基准仓库 Commit SHA 及检索基线记录）、更新 docs/handbook/02 手册，生成 docs/walkthroughs/phase_2_guide.md 后停止。
```

---

## Phase 3：作用域感知 Code Graph、PageRank RepoMap 与多段区间 Context Builder

### 目标
实现带局部遮蔽防护的跨文件代码关系图、PageRank RepoMap、受限图扩展与前置裁剪的多段 `source_spans` `Context Builder`，并在 20 题 Mini Dev 集上验证 G3 图扩展收益。

### 任务
1. 实现 `scope_analyzer.py` 与 `relation_extractor.py`：检查参数/局部变量遮蔽，支持根包、`src/` 布局与一层 `__init__.py` 重导出，按分级规则写入 `resolution_method` 与 `heuristic_weight`。
2. 实现符号与关系查询 API（含分页 `RELATION_PAGE_LIMIT=20`）。
3. 实现 NetworkX PageRank / Personalized PageRank RepoMap（控制 `1500` Token 预算）。
4. 实现按意图驱动的 1 跳受限 Graph Expansion 与前置 `Context Builder`（生成带短编号 `E1..Ek` 和精确连续区间列表 `source_spans` 的 `ContextPack`，受 `8000` Token 硬预算约束）。
5. 在 20 题 Mini Dev 集上对比 G2 vs G3 跨文件证据召回变化，并抽样检查图边准确率。

### Agent Task 3
```text
请先读取 PROGRESS.md 确认 Phase 2 状态与交接备注，再根据 RepoLens 项目规格（v1.3）执行 Phase 3：作用域防遮蔽代码关系图、PageRank RepoMap、受限图扩展与多段 source_spans 前置 Context Builder。
必须覆盖参数/局部变量遮蔽测试、__init__.py 重导出测试、关系分页预算以及非连续摘要/类头拼接片段的精确 source_spans 映射测试。完成后更新 PROGRESS.md、docs/handbook/01 手册，生成 docs/walkthroughs/phase_3_guide.md 后停止。
```

---

## Phase 4：LangGraph Agent、多段区间引用校验、幂等消息恢复与最小前端闭环

### 目标
实现“先组装 ContextPack 再评估充分性”的 LangGraph Agent、基于 `source_spans` 的防空洞引用校验、以 `chat_messages` 为单一权威源的幂等恢复与 SSE 收敛协议，并前移构建最小聊天与引用预览页面跑通端到端闭环。

### 任务
1. 封装 8 个带单次输出预算（`TOOL_OUTPUT_MAX_TOKENS=2000`）与 `build_id` 锁定的只读工具。
2. 实现 LangGraph 工作流（每轮从 `COMPLETED chat_messages` 恢复历史，`CONTEXT_BUILDER -> EVIDENCE_ASSESSMENT` 顺序，单轮运行粒度 Checkpointer `thread_id`，相同调用签名去重，迭代/工具次数与 `90s` 硬超时控制）。
3. 实现 `[Ei:start-end]` 针对 `Ei.source_spans` 的连续子区间归属校验与服务端权威元数据回填。
4. 实现 `client_request_id` 请求幂等重放、Redis 会话互斥锁（`409 Conflict`）、“先提交 PG 事务再发 `final_answer`”收敛协议与断连保护。
5. 实现前端最小闭环页（Minimal Chat + Citation Click Source Preview）与后端 `scripts/dump_trace.py`。

### Agent Task 4
```text
请先读取 PROGRESS.md 确认 Phase 3 状态与交接备注，再根据 RepoLens 项目规格（v1.3）执行 Phase 4：LangGraph Agent、多段 source_spans 引用强校验、chat_messages 权威幂等恢复协议与最小前端闭环。
重点落实：从 COMPLETED chat_messages 恢复历史、client_request_id 重试幂等重放、先落库后发 final_answer、拦截落入未展示方法体空洞的错引，以及最小前端问答引用预览闭环和 dump_trace.py。完成后更新 PROGRESS.md、docs/handbook/03 手册，生成 docs/walkthroughs/phase_4_guide.md 后停止。
```

---

## Phase 5：完整 Next.js 产品工作台与全栈体验打磨

### 目标
在 Phase 4 已验证核心问答闭环的基础上，补全完整的多面板产品工作台、索引构建生命周期管理界面与各类异常交互。

### 任务
1. 完善 Repository Dashboard（导入表单、版本与 `index_build` 状态展示、阶段进度轮询、`Reindex` 触发与仓库删除）。
2. 完善三栏 Repository Workspace（File Tree 浏览、PageRank RepoMap 视图、多会话切换、`BUILD_ARCHIVED` 会话升级提示）。
3. 完善 Code Viewer & Evidence Inspector（Shiki/CodeMirror 语法高亮、点击引用平滑滚动与目标行高亮、图扩展关系来源徽标展示）。
4. 通过 `next build` 严格类型校验与 Docker Compose 全栈端到端回归测试。

### Agent Task 5
```text
请先读取 PROGRESS.md 确认 Phase 4 状态与交接备注，再根据 RepoLens 项目规格（v1.3）执行 Phase 5：完整 Next.js 产品工作台与全栈交互打磨。
在 Phase 4 最小闭环基础上升级完整的 Dashboard、File Tree、RepoMap 面板、多会话管理、Code Viewer 行高亮与异常状态反馈，完成全栈 Docker Compose 联调。完成后更新 PROGRESS.md 与相关手册，生成 docs/walkthroughs/phase_5_guide.md 后停止。
```

---

## Phase 6：可观测性（Langfuse）、100 题基准评测、五组单变量消融与交付打磨

### 目标
接入可选 Langfuse 追踪，扩充定稿 100 道人工核验评测集，跑完 G0 ~ G4 五组严格单变量受控消融实验（统一引用校验流水线并单列校验前后对比）与 100 条图边精确率抽检，完成全套面试手册终审。

### 任务
1. 实现 `LANGFUSE_ENABLED` 开关控制的链路追踪接入。
2. 协助扩充并完成 **100 道人工核验评测集**（含 `key_facts`，70 Dev / 30 Holdout）定稿与 Schema 冻结校验。
3. 运行 **G0 / G1 / G2 / G3 / G4 五组受控对照实验**（固定相同模型、`temperature=0`、提示词、`8000` 上下文预算与相同 `Citation Verification` 规则，同步统计校验前后引用有效率）及 **100 条代码图边抽样准确率评估**。
4. 编写详实的 `docs/handbook/04_evaluation_and_ablation.md`（真实量化指标对比表、分题型拆解、Bad Case 根因分类、P50/P95 延迟与 Token 成本剖析）。
5. 终审收口 `README.md`、`PROGRESS.md`、`docs/handbook/00~04` 全套面试手册与 `docs/walkthroughs/phase_6_guide.md`。

### Agent Task 6
```text
请先读取 PROGRESS.md 确认 Phase 5 状态与交接备注，再根据 RepoLens 项目规格（v1.3）执行 Phase 6：Langfuse 接入、100 题基准评测、G0~G4 五组严格单变量消融实验与最终面试交付包。
严禁编造实验指标或用未经开发者核验的自动生成题目冒充 Holdout 正式结果；五组对比必须统一启用相同的 Citation Verification 以纯净隔离多步检索收益，并单独报告校验前/后引用有效率。完成后更新 PROGRESS.md、终审 docs/handbook/00~04 全套手册并生成 docs/walkthroughs/phase_6_guide.md 后停止。
```

---

# 14. 跨模型协作、进度台账与《阶段导读指南》规范

## 14.1 开发与测试铁律

1. 每次严格只执行一个阶段；修改代码后必须依次跑通 Unit Tests -> Integration Tests -> Ruff -> Pyright（以及前端阶段对应的 `tsc` / `next build`）。
2. 严禁删测试、降断言或塞入假数据；任何真实 API 小样本 Smoke 测试执行完毕后必须自动清理临时 Collection 与测试数据。

## 14.2 跨模型无缝交接协议（`AGENTS.md` + `PROGRESS.md`）

为保证在开发周期内任意切换不同厂商模型（GPT/Codex、Gemini、Claude）或开启新会话窗口都能零信息损耗接力，强制执行以下状态台账协议：

1. **根目录 `AGENTS.md`（统一引导入口，控制在 30 行内）**：
   - 指明权威实施规格文档路径、代码与测试红线，并强制规定：**任何 AI Agent 开始任何编码动作前，必须先读取 `PROGRESS.md` 对齐当前阶段与交接上下文**。
2. **根目录 `PROGRESS.md`（工程推进唯一状态台账）**：
   - **状态枚举**：`NOT_STARTED` -> `IN_PROGRESS` -> `WAITING_HUMAN_REVIEW`（AI 完成编码自测后置为此状态并停机）-> `ACCEPTED`（开发者人工走查通过后置为此状态，或由开发者在下阶段启动指令中授权晋升为 `ACCEPTED`）。
   - **固定包含四个标准区块**：
     ```markdown
     # RepoLens 项目推进与跨模型交接台账

     ## 1. 阶段进度总表
     | 阶段 | 名称 | 状态 | 最近更新日期 | Git Commit SHA | 阶段导读指南 |
     | :--- | :--- | :--- | :--- | :--- | :--- |
     | Phase 0 | 工程初始化与基础设施 | ACCEPTED / WAITING_HUMAN_REVIEW / ... | YYYY-MM-DD | `xxxxxxx` | `docs/walkthroughs/phase_0_guide.md` |
     | Phase 1 | 双层存储、可靠任务与解析切分 | NOT_STARTED | - | - | - |
     ...

     ## 2. 已固化的运行与验证命令（接手必看）
     - 基础设施启动：`...`
     - 后端单元/集成测试与静态检查：`...`
     - 前端类型检查与构建：`...`

     ## 3. 已锁定的全局实验基准
     - 基础设施镜像版本（PG / Qdrant / Redis）：`...`
     - 基准评测仓库 1（URL + 40 位 Commit SHA）：`...`
     - 基准评测仓库 2（URL + 40 位 Commit SHA）：`...`

     ## 4. 最近阶段交接备注（Handoff Notes & Known Issues）
     - **已完成关键约定**：记录本阶段具体落地的模块边界、配置细节或与默认示例的细微差异。
     - **遗留待办 / 下阶段衔接提醒**：明确告知下一个接手模型需要注意的前置接口或边界点。
     ```
3. **门禁约束**：未经开发者确认上一阶段通过，任何新会话模型不得跨过 `WAITING_HUMAN_REVIEW` 擅自开始下一阶段开发。

## 14.3 双层面试文档同步规则

每完成一个阶段，AI 除更新 `PROGRESS.md` 外，必须同步完成两项面向开发者的文档动作：
1. **更新对应功能域手册（`docs/handbook/00~04_*.md`）**：保持全局终态设计、接口契约与最新代码完全一致（旧说法若已演进直接修正，不留过时描述）。
2. **自动生成本阶段专属导读指南（`docs/walkthroughs/phase_X_guide.md`）**：供开发者在 15~20 分钟内高效消化本阶段核心实现并准备面试表达。
3. **强制相对路径超链接**：`docs/handbook/`、`docs/walkthroughs/`、`PROGRESS.md` 与 `README.md` 中所有引用的源码、配置与文档文件，**必须全部使用基于当前 Markdown 文件位置的相对路径超链接**（例如 `[health.py](../../backend/app/api/v1/health.py#L69-L90)`），确保在本地 IDE 与 GitHub 上均能一键点击跳转。

## 14.4 `docs/walkthroughs/phase_X_guide.md` 强制生成模板

每个阶段的导读文件必须严格包含以下四个板块（基于刚刚写出的真实代码与行号，禁止空泛套话）：

```markdown
# Phase X 走查与面试通关指南

## 1. 15 分钟核心代码导读路线（抓 20% 关键逻辑）
- **必读核心片段 1**：[filename.py](../../backend/app/path/to/filename.py#Lxx-Lyy)（函数/类名 `xxx`）
  - 作用与输入输出：...
  - 重点关注哪几行逻辑：...
- **必读核心片段 2**：...
- **可跳过的样板文件**：列出本阶段仅做常规 CRUD / DTO 胶水的相对路径链接文件，节省审阅精力。

## 2. 真实运行链路快照（Trace Snapshot）
- 给出一条本阶段实测命令及真实输入 -> 关键中间数据结构 -> 最终输出摘要（Phase 4 起附 `dump_trace.py` 生成的真实入模 Prompt 观察要点）。

## 3. 本阶段“三问卡片”（Why / Boundary / Failure）
- **Why（核心设计取舍）**：为什么这样设计而不是替代方案？（结合本阶段代码锚点说明）
- **Boundary（能力边界与已知天花板）**：什么极端代码/规模下会退化？系统如何诚实标记（如 `UNRESOLVED` 或分页截断）？
- **Failure（异常与容错闭环）**：外部依赖超时、进程崩溃、并发冲突或模型胡说时，哪几行代码负责兜底？

## 4. 面试官递进追问自测题（合上代码开口练）
列出 3~5 道针对本阶段实现的深挖追问题（题目正文不直接紧贴答案，将参考回答要点折叠在文末 `<details>` 标签内，供开发者先自行思考作答再核对）。
```

## 14.5 阶段完成终端汇报检查点

每阶段结束时输出简明验收摘要（已完成项、变更文件、执行命令与测试结果、`PROGRESS.md` 更新情况、以及指引开发者打开阅读的 `phase_X_guide.md` 路径），然后**立即停止等待人工 Review 与模拟问答**。

---

# 15. 环境变量与部署配置

`.env.example` 至少包含：

```env
# Application
APP_ENV=development
APP_DEBUG=true
APP_HOST=0.0.0.0
APP_PORT=8000

# Snapshot Storage & Ingestion Limits
REPO_STORAGE_DIR=/data/repos
GIT_CLONE_TIMEOUT=120
MAX_REPO_SIZE_MB=200
MAX_FILES_PER_REPO=2000
MAX_FILE_SIZE_BYTES=524288
MAX_JOB_DISPATCH_ATTEMPTS=3
JOB_REDISPATCH_INTERVAL_SECONDS=300
JOB_MAX_QUEUE_WAIT_SECONDS=3600
JOB_STALE_TIMEOUT_SECONDS=600

# PostgreSQL
DATABASE_URL=postgresql+asyncpg://repolens:repolens@postgres:5432/repolens

# Qdrant
QDRANT_URL=http://qdrant:6333
QDRANT_API_KEY=
QDRANT_COLLECTION_PREFIX=repolens_build_

# Redis & Celery
REDIS_URL=redis://redis:6379/0
CELERY_BROKER_URL=redis://redis:6379/1
CELERY_RESULT_BACKEND=redis://redis:6379/2
SESSION_LOCK_TTL_SECONDS=120

# Chat LLM (OpenAI-compatible)
LLM_BASE_URL=
LLM_API_KEY=
LLM_MODEL=
LLM_TIMEOUT=60

# Dense Embedding (OpenAI-compatible)
EMBEDDING_BASE_URL=
EMBEDDING_API_KEY=
EMBEDDING_MODEL=Qwen/Qwen3-Embedding-0.6B
EMBEDDING_DIM=1024
EMBEDDING_BATCH_SIZE=32

# Reranker (/v1/rerank compatible)
RERANKER_ENABLED=true
RERANKER_BASE_URL=
RERANKER_API_KEY=
RERANKER_MODEL=Qwen/Qwen3-Reranker-0.6B
RERANKER_TIMEOUT=60

# Chunking & Retrieval
CODE_CHUNK_MAX_TOKENS=1200
HEADER_RESERVED_TOKENS=200
CODE_CHUNK_OVERLAP_TOKENS=100
DENSE_TOP_K=30
BM25_TOP_K=30
FUSION_TOP_K=20
RERANKER_TOP_N=10

# Code Graph & RepoMap
GRAPH_MAX_DEPTH=1
GRAPH_MAX_NEIGHBORS=10
GRAPH_MAX_SEEDS=3
RELATION_PAGE_LIMIT=20
REPO_MAP_TOKEN_BUDGET=1500

# Agent & End-to-End Budgets
AGENT_MAX_ITERATIONS=3
AGENT_MAX_TOOL_CALLS=8
AGENT_RUN_TIMEOUT_SECONDS=90
TOOL_OUTPUT_MAX_TOKENS=2000
CONTEXT_TOKEN_BUDGET=8000
CONTEXT_MAX_CHUNKS=12

# Observability (Optional)
LANGFUSE_ENABLED=false
LANGFUSE_PUBLIC_KEY=
LANGFUSE_SECRET_KEY=
LANGFUSE_HOST=https://cloud.langfuse.com

# Frontend
FRONTEND_ORIGIN=http://localhost:3000
NEXT_PUBLIC_API_BASE_URL=http://localhost:8000/api/v1
```

---

# 16. 安全与可靠性要求

1. 严格白名单验证 GitHub 公共 HTTPS URL，阻断 `file://`、`ssh://` 及内网地址（SSRF 防护）。
2. Git 子进程一律参数列表调用，设置 `GIT_TERMINAL_PROMPT=0`，检出后立即移除 `.git/`，全程严禁执行被索引仓库内任何代码或脚本。
3. 强制校验仓库体积、文件总数、单文件大小与 `Path.resolve().is_relative_to(snapshot_root)` 路径防逃逸。
4. 所有检索与工具调用内部锁死会话绑定的 `build_id`。
5. 仓库源码与文档一律视为不可信数据，使用结构化分隔标签包裹上下文并明确防提示词注入指令。
6. 同一会话通过 Redis 租约锁阻止并发流冲突；日志全程自动脱敏 API Key。

---

# 17. 最终交付标准

| 交付物 | 要求 |
| :--- | :--- |
| 完整源代码 | 按功能域清晰组织的 Backend + Worker + Frontend，Lint/Type/Test 全绿 |
| 数据库迁移与编排 | Alembic 迁移 + Docker Compose 一键启动 |
| 跨模型进度与规则入口 | 根目录 `AGENTS.md` + `PROGRESS.md`（完整记录 Phase 0~6 推进轨迹、锁定基准与实测命令） |
| 双层面试文档库 | `docs/handbook/00~04` 五份权威模块手册 + `docs/walkthroughs/phase_0~6` 七份阶段走查单 |
| 评测集与消融报告 | 20 题早期开发集 + 100 题正式核验集 + G0~G4 五组受控消融实验 + 100 条图边准确率抽检 |
| 演示与提交历史 | 完整端到端演示录屏 + 按阶段整洁组织的 Git Commits |

---

# 18. 官方技术文档

| 技术 | 官方文档 |
| :--- | :--- |
| FastAPI | https://fastapi.tiangolo.com/ |
| SQLAlchemy 2.0 | https://docs.sqlalchemy.org/en/20/ |
| Next.js App Router | https://nextjs.org/docs |
| LangGraph & Persistence | https://docs.langchain.com/oss/python/langgraph/overview |
| py-tree-sitter | https://tree-sitter.github.io/py-tree-sitter/ |
| Qdrant Hybrid & Sparse IDF | https://qdrant.tech/documentation/concepts/hybrid-queries/ |
| FastEmbed BM25 | https://github.com/qdrant/fastembed |
| Celery Tasks & Workers | https://docs.celeryq.dev/en/stable/ |
| Langfuse | https://langfuse.com/docs |

---

# 19. 项目最终定位

RepoLens 的核心技术贡献定位于：

**Version-isolated Structure-aware Code Indexing + Scope-aware Graph Context Expansion + Budgeted & Citation-verified Multi-step Agent。**

通过切分无关的标准评测集与 **G0 ~ G4 五组严格单变量受控消融实验**（统一启用相同的多段区间引用强校验流水线），逐层量化回答：
1. **G0 -> G1**：AST 结构化切分相比固定窗口切分改善了多少符号与代码段召回；
2. **G1 -> G2**：构建内独立 IDF 与实测 `avg_len` 的 Sparse BM25 + Dense RRF + Reranker 改善了多少精确定位；
3. **G2 -> G3**：作用域防遮蔽的代码关系图与 PageRank RepoMap 改善了多少跨文件上下文召回；
4. **G3 -> G4**：前置上下文预算约束的 LangGraph 多步检索规划在复杂多跳问题上带来了多少净收益，以及多段区间 `source_spans` 引用校验拦截了多少越界/空洞错引。

这份文档是 RepoLens **v1.3** 契约冻结基线。所有后续变更须先评估对数据生命周期、评测可比性与安全边界的影响后再修订本文件。
