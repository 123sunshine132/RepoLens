# RepoLens

面向公共 GitHub Python 仓库的结构感知代码检索与代码图服务。通过 Tree-sitter AST 结构化切分、按构建隔离的 Dense + Sparse BM25 混合检索、作用域感知代码关系图（Code Graph）、个性化 PageRank RepoMap 与受预算约束的 `ContextPack` 装配，为代码理解和后续 Agent 问答提供可定位到文件、符号与精确行段的源码证据。

> 当前仓库版本聚焦后端索引流水线、混合检索、代码关系图、上下文装配与离线评测基线。Web 前端目前为基础设施健康状态看板，仓库导入、检索与代码浏览均通过 FastAPI REST API 或 Swagger（`/docs`）完成。

## 一个可核对的检索示例

以下为已录制的基线评测样本（来源：[phase2_baseline.json](docs/evaluations/phase2_baseline.json) 与 [phase3_g2_vs_g3.json](docs/evaluations/phase3_g2_vs_g3.json)），目标仓库为 `encode/httpx`，锁定提交 `26d48e0634e6ee9cdc0533996db289ce4b430177`。

查询（`httpx-03`）：

> `HTTPX 处理 301、302 与 303 重定向时，各自何时把原始方法改成 GET？`

混合检索 + 精排（`mode: "hybrid"`，G2）返回 Top-3 证据（各路召回计数：`dense=30, sparse=30, fused=20, reranked=10`）：

| 排名 | 文件路径 | 符号（`qualified_name`） | `source_spans` |
| ---: | :--- | :--- | :--- |
| 1 | `httpx/_client.py` | `httpx._client.BaseClient._redirect_method` | `[[494, 515]]` |
| 2 | `httpx/_models.py` | `httpx._models.Response.has_redirect_location` | `[[771, 792]]` |
| 3 | `httpx/_client.py` | `httpx._client.BaseClient._redirect_stream` | `[[573, 582]]` |

同一问题在固定窗口 Dense（G0）下的首条命中为 `tests/client/test_redirects.py`（`MRR@10 = 0.125`）；AST Dense（G1）与 AST 混合精排（G2）均将 `BaseClient._redirect_method` 排在第 1 位（`MRR@10 = 1.0`）。

在跨文件问题 `httpx-08`（`HTTPX 如何解析相对 Location？重定向目的 URL 在哪里接入 urllib.parse.urljoin？`）上，G2 的 Top-2 分别命中 `httpx._client.BaseClient._redirect_url`（`[[517, 544]]`）与 `httpx._urls.URL.join`（`[[354, 366]]`），`MRR@10 = 1.0`；开启图扩展（G3）后额外补充 5 条邻居证据，个性化 RepoMap 展示覆盖率从全局的 `0.5` 升至 `1.0`。

## 快速开始

### 1. 配置环境变量

复制模板并填入模型服务参数（请勿提交真实密钥）：

```bash
cp .env.example .env
```

当前版本的索引构建与搜索链路需要以下配置：

- **Embedding（必填）**：`EMBEDDING_BASE_URL`、`EMBEDDING_API_KEY`、`EMBEDDING_MODEL`、`EMBEDDING_DIM`、`EMBEDDING_BATCH_SIZE`（OpenAI 兼容接口）。
- **Reranker（可选）**：设置 `RERANKER_ENABLED=true` 时需配置 `RERANKER_BASE_URL`、`RERANKER_API_KEY`、`RERANKER_MODEL`（支持 API 前缀或完整 `/rerank`、`/reranks` 地址）；若设为 `false`，混合检索按 RRF 融合顺序返回前 `RERANKER_TOP_N` 条结果。
- 模板中预留的 `LLM_*`、`AGENT_*`、`LANGFUSE_*` 等变量目前暂未被运行时链路消费，可保持默认。

### 2. 启动服务并检查健康状态

```bash
docker compose -f infra/docker-compose.yml up -d --build
```

默认端口（可在 `.env` 中通过 `BACKEND_HOST_PORT` / `FRONTEND_HOST_PORT` 覆盖）：

- 健康检查：`curl -fsS http://localhost:8000/api/v1/health`
- Swagger UI：`http://localhost:8000/docs`
- 健康看板前端：`http://localhost:3000`

### 3. 导入仓库并轮询构建状态

仓库导入与索引管理通过 REST API 完成：

```bash
curl -fsS -X POST http://localhost:8000/api/v1/repositories \
  -H 'Content-Type: application/json' \
  -d '{"git_url":"https://github.com/encode/httpx","ref":"26d48e0634e6ee9cdc0533996db289ce4b430177"}'
```

响应会返回 `repository_id`、`version_id`、`build_id`、`job_id`、`commit_sha`、`status` 与 `reused`。

轮询任务状态（仅当响应包含非空 `job_id` 且构建未就绪时）：

```bash
curl -fsS http://localhost:8000/api/v1/index-jobs/<JOB_ID>
```

状态判断要点：

- **默认完整导入**（`parse_only: false`）执行解析、建图、切片与向量化，成功后返回 `status: "SUCCESS"` 且 `build_status: "READY"`，同时按单调 `build_no` 激活为版本的 `active_build_id`。
- **仅解析导入**（`parse_only: true`）成功后返回 `status: "SUCCESS"` 且 `build_status: "PARSED"`，此时尚未写入向量、不会激活 `active_build_id`，不可用于 `/search`；再次对同一提交发起默认导入会保留原 `build_id` 并创建 `VECTOR_ONLY` 续接任务。
- **已有构建复用**：`reused: true` 时若构建已处于 `READY`（或 `job_id` 为 `null`），可直接使用返回的 `build_id`，无需继续轮询；若返回 `status: "FAILED"` 或 `"CANCELLED"`，应停止轮询并查看 `error_message`。建议在调用脚本中为轮询设置明确超时上限。

可用以下命令按需新建评估构建（`chunk_strategy: "fixed"` 仅允许用于 `EVALUATION` 构建，不会覆盖线上 `active_build_id`）、取消或删除仓库：

- 重建：`POST /api/v1/repositories/{repo_id}/versions/{version_id}/reindex`
- 取消：`POST /api/v1/repositories/{repo_id}/builds/{build_id}/cancel`
- 删除（异步清理）：`DELETE /api/v1/repositories/{repo_id}`

### 4. 检索与代码浏览

```bash
curl -fsS -X POST http://localhost:8000/api/v1/search \
  -H 'Content-Type: application/json' \
  -d '{
    "build_id": "<READY_BUILD_ID>",
    "query": "HTTPX 如何处理 301/302/303 重定向？",
    "mode": "hybrid",
    "build_context": true,
    "expand_graph": true
  }'
```

常用查询接口：

- `mode`: `"hybrid"`（默认，Dense + BM25 + RRF + 可选 Reranker）或 `"dense"`；支持 `top_k`、`include_tests`、`only_tests`、`max_context_chunks`、`intent`。
- 源码树与文件内容：`GET /api/v1/repositories/{repo_id}/tree`、`GET /api/v1/repositories/{repo_id}/files/content?path=...&start_line=1&end_line=40`（需传 `build_id` 或 `version_id`，存在活跃构建时可省略）。
- PageRank RepoMap：`GET /api/v1/repositories/{repo_id}/repo-map?build_id=<BUILD_ID>&token_budget=1500`（可选 `focus_symbols` 启用个性化 PageRank）。
- 符号与关系图分页查询：`GET /api/v1/repositories/{repo_id}/symbols`、`GET /api/v1/repositories/{repo_id}/symbols/{symbol_id}`、`/callers`、`/callees`、`/references`（每页上限 20）。

## 架构概览与设计文档

- **双层隔离与可靠性**：`repository_versions`（不可变源码快照）与 `index_builds`（独立构建产物）解耦；统一四表锁顺序、CAS 任务抢占、心跳租约与删除围栏；FastAPI 只读挂载快照卷，Celery Worker 读写挂载，独立 Maintenance 进程负责补偿与清理。详见 [00_architecture_and_lifecycle.md](docs/handbook/00_architecture_and_lifecycle.md)。
- **解析、代码图与上下文装配**：Tree-sitter 符号抽取与三级切片（函数/语句/UTF-8 行内字节窗口）；有限词法作用域防遮蔽（LEGB 闭包链、`match` / `nonlocal`、点分导入与跨文件重绑定）、Python C3 MRO 与分级置信度权重（不确定路径保守标为 `UNRESOLVED`）；纯 Python 幂迭代 PageRank RepoMap；带合并超预算回退的 `ContextPack` 装配。详见 [01_parsing_and_code_graph.md](docs/handbook/01_parsing_and_code_graph.md)。
- **按构建隔离的混合检索**：每个 `index_build` 独占 Qdrant Collection 以消除跨仓 IDF 污染；`repolens_identifiers_v2` 保留原标识符并拆分蛇形/驼峰词元，按 FastEmbed 过滤规则预计算语料 `avg_len`；Dense + BM25 经 RRF 融合后接入可配置精排。详见 [02_hybrid_retrieval_and_indexing.md](docs/handbook/02_hybrid_retrieval_and_indexing.md)。

## 评测基线

基准题集 [phase2_questions.json](docs/evaluations/phase2_questions.json) 涵盖锁定提交的 `fastapi/typer`（`38cbb1f4784f116cfc77c0fff7ecd3cad8aa2275`）与 `encode/httpx`（`26d48e0634e6ee9cdc0533996db289ce4b430177`）共 20 题（16 道可答题计入指标，4 道无答案题单独记录）。评测模型为 `text-embedding-v4`（1,024 维）与 `qwen3-rerank`，分词版本 `repolens_identifiers_v2`。

### G0–G2 检索基线（16 道可答题）

| 组别 | File Recall@10 | Symbol Recall@10 | Span Recall@10 | MRR@10 |
| :--- | ---: | ---: | ---: | ---: |
| G0 固定窗口 + Dense | 87.50% | 81.25% | 81.25% | 0.221007 |
| G1 AST + Dense | 93.75% | 79.17% | 79.17% | 0.579241 |
| G2 AST + Hybrid + Reranker | 100.00% | 93.75% | 93.75% | 0.864583 |

### G2 vs G3 代码图扩展与 RepoMap（16 道可答题）

| 对照口径 | 组别 | File Recall | Symbol Recall | Span Recall | MRR |
| :--- | :--- | ---: | ---: | ---: | ---: |
| 严格 Top-10（`top_k=10`） | `G2_context_at_10` | 100.00% | 93.75% | 93.75% | 0.864583 |
| 严格 Top-10（`top_k=10`） | `G3_context_at_10` | 100.00% | 93.75% | 93.75% | 0.864583 |
| 限槽 Top-10（`top_k=6, max_chunks=10`） | `G2_core6_at_10` | 96.88% | 90.62% | 90.62% | 0.864583 |
| 限槽 Top-10（`top_k=6, max_chunks=10`） | `G3_core6_graph_at_10` | 96.88% | 96.88% | 90.62% | 0.864583 |
| 完整证据包（`<=12` 块 / `<=8,000` Tokens） | `G3_full_pack` | 100.00% | 100.00% | 93.75% | 0.864583 |

- 1,500 Token 预算下按实际展示文件计分，个性化 RepoMap 较全局 RepoMap 的文件覆盖率从 `62.50%` 提升至 `96.88%`（跨文件 4 题：`50.00% -> 87.50%`）。
- 50 条分层图边三态核验（对照锁定源码 AST 与符号表）：`47 CORRECT / 0 INCORRECT / 3 UNVERIFIED`（已核验准确率 `100.0%`，静态确认率 `94.0%`）；3 条 `UNVERIFIED` 均属 `UNIQUE_GLOBAL_HEURISTIC`。
- 完整报告：[phase2_baseline.json](docs/evaluations/phase2_baseline.json)、[phase3_g2_vs_g3.json](docs/evaluations/phase3_g2_vs_g3.json)。
- 复现命令：`make verify-phase2`、`make verify-phase3`（仅核对题集标注可执行 `python3 infra/verify_phase2_runtime.py --source-root <path> --annotations-only`）。

## 本地开发与测试

- **后端**（`uv` + Python 3.12）：
  ```bash
  cd backend
  uv sync --extra dev
  TIKTOKEN_CACHE_DIR=assets/tiktoken uv run pytest tests/unit
  uv run ruff check .
  uv run pyright --project ../pyrightconfig.json
  ```
- **集成测试与迁移检查**（须使用独立的 PostgreSQL 测试库，避免与常驻维护服务共用）：
  ```bash
  export DATABASE_URL=postgresql+asyncpg://repolens:repolens@localhost:5432/repolens_test
  make backend-integration
  cd backend && uv run alembic check
  ```
- **前端**（Next.js App Router + TypeScript）：
  ```bash
  cd frontend
  npm ci
  npm audit --audit-level=high
  npm run typecheck
  npm run build
  ```
- **容器冒烟验证**：`make verify-phase0`（Compose 联调、Celery 队列与共享卷读写/只读权限隔离）、`make verify-phase1`（使用 `pallets/markupsafe` 验证导入、源码预览与清理，要求目标库尚未导入该仓库）。

## 当前范围与局限

- **语言与仓库范围**：仅支持公共 GitHub 仓库中的 UTF-8 Python 与 Markdown 文件；全程不执行目标仓库代码。
- **静态分析边界**：代码关系图采用有限词法作用域与启发式权重，不做跨函数变量类型推断与多层 `__init__.py` 链式重导出，动态反射和未解析多继承均标记为 `UNRESOLVED`。
- **评测集局限**：当前基线基于 2 个仓库共 20 题；4 道跨文件题在严格 Top-10 下 G2 已达到 100%，尚无法在该规模上充分区分图扩展的收益上限。
- **Web 界面与问答链路**：前端目前仅提供健康检查看板，完整交互工作台与多步 Agent 问答流尚未发布到本分支。
