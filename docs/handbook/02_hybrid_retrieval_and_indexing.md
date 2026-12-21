# 02. 混合检索、向量构建与评测基线

本文档说明按构建隔离的向量索引流程、Dense + Sparse BM25 混合检索与精排策略、HTTP 搜索接口以及锁定基准上的 G0–G3 对比数据。

## 1. 索引构建与向量写入

- 导入请求默认创建 `FULL` 任务，在 PostgreSQL 写入文件、符号、关系与切片后，将切片写入构建独占的 Qdrant Collection。传入 `parse_only: true` 时停在 `PARSED`；再次按同一提交发起默认导入会保留 `build_id` 并创建 `VECTOR_ONLY` 任务直接复用既有切片（见 [repositories.py](../../backend/app/api/v1/repositories.py) 与 [pipeline.py](../../backend/app/indexing/pipeline.py)）。
- **构建独占 Collection**：每个 `index_build` 使用独立的 Qdrant Collection（`repolens_build_{uuid_hex}`），使 BM25 的 IDF 统计严格作用域化在当前构建内，避免跨仓库混写导致 IDF 漂移，同时支持按构建独立验证与清理。
- **进度、租约与 Payload**（`index_vectors`，[vectors.py](../../backend/app/indexing/vectors.py)）：每个向量批次写入前检查 Worker 租约，写入后更新进度与心跳；遇到 `Fenced` 时 Worker 立即尝试清理半成品 Collection，巡检进程负责兜底清理。点 Payload 记录 `repo_id`、`version_id`、`is_test`、`symbol_name` 与 `file_path`（与 `path` 一致）。最终提交由 `_finish`（[lifecycle.py](../../backend/app/indexing/lifecycle.py)）核验 PostgreSQL 切片数与 Qdrant 精确点数一致后才置为 `READY`。

## 2. Dense、BM25 与精排策略

- **Dense Embedding**（`EmbeddingProvider`，[remote.py](../../backend/app/providers/remote.py)）：对接 OpenAI 兼容 API，按 `EMBEDDING_BATCH_SIZE` 自动分批，校验返回维数、条数、索引顺序与有限数值。基线评测采用 `text-embedding-v4`（1,024 维）。
- **Sparse BM25**（[sparse.py](../../backend/app/providers/sparse.py)）：
  - 分词版本 `repolens_identifiers_v2` 保留完整标识符，同时补充 `snake_case`、`camelCase` 与私有标识符拆词，并先划分相邻 ASCII 与非 ASCII 词段。
  - 针对 FastEmbed 在客户端侧使用 `avg_len` 计算长度归一化的行为，构建时通过 `corpus_config` 预先按 FastEmbed 实际过滤规则（忽略独立下划线与超长词元）统计真实语料平均长度 `avg_len`，连同分词器版本写入 `index_builds.sparse_config` 供构建与查询双端加载；已有旧版本构建查询时通过 `encoder_for` 沿用各自保存的配置。
  - 文档侧使用 `embed()`、查询侧使用 `query_embed()`，由 Qdrant 在构建 Collection 内施加 `IDF`。
- **混合召回与 RRF / Reranker**（`retrieve`、`search_build`，[hybrid.py](../../backend/app/retrieval/hybrid.py)）：
  - 默认 `DENSE_TOP_K=30`、`BM25_TOP_K=30`、`FUSION_TOP_K=20`、`RERANKER_TOP_N=10`，均可在 `.env` 中覆盖（[config.py](../../backend/app/core/config.py)）。
  - 关闭精排（`RERANKER_ENABLED=false`）时按 RRF 融合顺序截取前 `RERANKER_TOP_N` 条。
  - 开启精排但缺配置返回 HTTP `503`，上游失败或响应无效返回 HTTP `502`；`RerankerProvider` 支持 API 前缀（自动拼接 `/rerank`）或完整 `/reranks` 地址。
  - 远程 Embedding 与精排对 `429`、`5xx` 与网络异常执行带抖动的指数退避有限重试。
- `ChatModelProvider`（[remote.py](../../backend/app/providers/remote.py)）已提供 OpenAI 兼容 Chat 封装，当前仓库版本的构建与搜索链路仅依赖 Embedding 与按需开启的 Reranker。

## 3. 搜索接口

默认 Compose 端口映射为 `8000`（可通过 `.env` 中的 `BACKEND_HOST_PORT` 调整）：

```bash
curl -fsS http://localhost:8000/api/v1/search \
  -H 'Content-Type: application/json' \
  -d '{"build_id":"<READY_BUILD_ID>","query":"HTTPX 如何处理 301/302/303 重定向？","mode":"hybrid"}'
```

- `mode` 默认为 `hybrid`，设为 `dense` 时仅走稠密召回；可选参数包括 `top_k`、`include_tests`、`only_tests`、`expand_graph`、`build_context`、`max_context_chunks` 与 `intent`（[search.py](../../backend/app/api/v1/search.py)、`SearchRequest`）。
- 仅允许检索状态为 `READY` 的构建，否则返回 HTTP `409 BUILD_NOT_READY`。
- 响应包含 `dense`、`sparse`、`fused`、`reranked` 各路排名及 `results`（含 `path`、`qualified_name` 与 1-based 闭区间 `source_spans`）；开启 `build_context` 与 `expand_graph` 时额外返回 `baseline_context_pack`、`graph_expanded` 与 `context_pack`。

## 4. 检索与代码图评测基线

评测题集 [phase2_questions.json](../evaluations/phase2_questions.json) 基于锁定提交的 `fastapi/typer`（`38cbb1f4784f116cfc77c0fff7ecd3cad8aa2275`）与 `encode/httpx`（`26d48e0634e6ee9cdc0533996db289ce4b430177`）共 20 题（16 道可答题计入指标，4 道无答案题单列观察召回结果）。

### 复现入口

- `make verify-phase2`（调用 [verify_phase2_runtime.py](../../infra/verify_phase2_runtime.py)）：可通过 `--source-root <path> --annotations-only` 仅核对题目与源码定义；连接已启动的 Compose 后端时创建固定窗口（1,200 Token 窗口 / 100 Token 重叠，`fixed_chunks`）与 AST 评估构建并输出报告。
- `make verify-phase3`（调用 [verify_phase3_runtime.py](../../infra/verify_phase3_runtime.py)）：基于同一批精排命中运行 G2 vs G3 同口径对照、限槽 Top-10 对照、个性化 RepoMap 覆盖率评测与 50 条图边分层抽检。
- 单元测试见 [test_phase2_retrieval.py](../../backend/tests/unit/test_phase2_retrieval.py)。

### 已录制 G0–G2 检索基线（16 道可答题）

配置：BM25 `repolens_identifiers_v2`、`text-embedding-v4`（1,024 维）、`qwen3-rerank`、`Dense 30 / BM25 30 / RRF 20 / Top-N 10`。完整数据见 [phase2_baseline.json](../evaluations/phase2_baseline.json)。

| 组别 | File Recall@10 | Symbol Recall@10 | Span Recall@10 | MRR@10 |
| :--- | ---: | ---: | ---: | ---: |
| G0 固定窗口 + Dense | 87.50% | 81.25% | 81.25% | 0.221007 |
| G1 AST + Dense | 93.75% | 79.17% | 79.17% | 0.579241 |
| G2 AST + Hybrid + Reranker | 100.00% | 93.75% | 93.75% | 0.864583 |

4 道无答案题（`typer-09`、`typer-10`、`httpx-09`、`httpx-10`）未计入上述均值；纯检索阶段仍会返回相似度最高的候选片段，详见报告明细。

### 已录制 G2 vs G3 同口径对照（16 道可答题）

同一次 `/search` 调用内复用同一批精排命中与同一套 `ContextBuilder`，避免重排波动干扰。完整数据见 [phase3_g2_vs_g3.json](../evaluations/phase3_g2_vs_g3.json)。

| 对照口径 | 组别 | File Recall | Symbol Recall | Span Recall | MRR | 说明 |
| :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| 严格 Top-10（`top_k=10`） | `G2_context_at_10` | 100.00% | 93.75% | 93.75% | 0.864583 | 精排命中 |
| 严格 Top-10（`top_k=10`） | `G3_context_at_10` | 100.00% | 93.75% | 93.75% | 0.864583 | 同源命中 + 图邻居，前 10 条计分 |
| 限槽 Top-10（`top_k=6, max_chunks=10`） | `G2_core6_at_10` | 96.88% | 90.62% | 90.62% | 0.864583 | 6 条核心精排命中 |
| 限槽 Top-10（`top_k=6, max_chunks=10`） | `G3_core6_graph_at_10` | 96.88% | 96.88% | 90.62% | 0.864583 | 6 条核心命中 + 至多 4 条图邻居 |
| 完整证据包（`<=12` 块、`<=8,000` Tokens） | `G3_full_pack` | 100.00% | 100.00% | 93.75% | 0.864583 | 平均 11.56 块 / 5,279.3 Tokens |

说明：在该 20 题小规模基准的 4 道跨文件题上，G2 严格 Top-10 已达到 100% 召回上限（天花板效应），因此严格 Top-10 下 G2 与 G3 持平；在限制核心槽位（`top_k=6`）以及评估 1,500 Token 预算的 RepoMap 展示覆盖率（`62.50% -> 96.88%`）时，代码图扩展与个性化 PageRank 展现出可量化的补充效果。
