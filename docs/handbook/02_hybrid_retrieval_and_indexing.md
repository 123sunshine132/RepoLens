# 02 混合检索与向量构建

## 构建生命周期

导入请求默认创建 `FULL` 任务。Worker 在 PostgreSQL 写入文件、符号和代码切片，再将切片写入构建独占的 Qdrant Collection。显式传入 `parse_only: true` 可让任务停在 `PARSED`。再次按同一提交发起默认导入时，旧 `PARSED` 构建会保留 `build_id` 并创建 `VECTOR_ONLY` 任务，直接读取既有切片。并发续接共享同一活动任务。 [导入与续接](../../backend/app/api/v1/repositories.py#L74) · [任务分流](../../backend/app/indexing/pipeline.py#L28)

`locked_job` 按仓库、版本、构建、任务的顺序持锁。向量写入前检查 Worker 租约。最终事务比较 PostgreSQL 切片数和 Qdrant 精确点数，通过后才将构建标记为 `READY`。服务构建只有在构建序号更新时才会切换 `active_build_id`。`EVALUATION` 构建可以显式搜索，线上指针始终保留已有值。取消在仓库、版本、构建锁下将构建置为 `CANCELLED`，并批量取消该构建的活动任务。Worker 遇到 `Fenced` 会立即尝试清理终态构建的 Collection，巡检继续兜底并保留取消状态。 [锁顺序](../../backend/app/indexing/lifecycle.py#L21) · [取消](../../backend/app/api/v1/repositories.py#L220) · [Worker 清理](../../backend/app/indexing/pipeline.py#L28) · [巡检](../../backend/worker/maintenance.py#L31)

`FULL` 将解析和向量化进度分到前后两段。`VECTOR_ONLY` 从 1% 开始，向量批次写入成功后更新进度和心跳，校验通过才到 100%。新写入的 Payload 包含 `repo_id`、`version_id`、`is_test`、`symbol_name`，`file_path` 与既有 `path` 使用同一值。 [进度与 Payload](../../backend/app/indexing/vectors.py#L22-L115) · [精确点数校验](../../backend/app/indexing/lifecycle.py#L91)

## Dense、BM25 与精排

- Dense 通过 OpenAI 兼容 Embedding API 编码。Provider 自动按 `EMBEDDING_BATCH_SIZE` 分批，并校验向量维数、条数、索引和有限数值。百炼 `text-embedding-v4` 当前采用默认 1024 维，批量 10。 [Embedding Provider](../../backend/app/providers/remote.py#L108) · [百炼接口说明](https://help.aliyun.com/zh/model-studio/embedding-interfaces-compatible-with-openai)
- BM25 v2 保留完整标识符并加上蛇形、驼峰和私有标识符的拆词，先划分相邻的 ASCII 和非 ASCII 词段。`avg_len` 按 FastEmbed 实际过滤规则统计，独立下划线和超长词元不计数。新构建保存 `repolens_identifiers_v2`，已有 v1 构建查询沿用各自的词元处理。文档用 `embed()`，查询用 `query_embed()`，Qdrant 在构建 Collection 内施加 IDF。 [预处理与语料配置](../../backend/app/providers/sparse.py#L26) · [按构建配置取编码器](../../backend/app/providers/sparse.py#L88)
- 混合模式默认 Dense 30、BM25 30、RRF 20、精排前 10。`DENSE_TOP_K`、`BM25_TOP_K`、`FUSION_TOP_K`、`RERANKER_TOP_N` 均可在 `.env` 配置。关闭精排后按融合顺序取前 `RERANKER_TOP_N` 条。HTTP 保留各路排名，内部混合调用可通过 `include_debug=False` 省去独立排名查询。 [配置](../../backend/app/core/config.py#L56-L59) · [召回](../../backend/app/retrieval/hybrid.py#L86) · [检索编排](../../backend/app/retrieval/hybrid.py#L161)
- 精排缺配置返回 HTTP 503，上游失败或响应无效返回 HTTP 502。百炼使用完整的 `/reranks` 地址，使用 API 前缀时默认拼接 `/rerank`。远程 Embedding 和精排会对 429、5xx 和网络异常做带抖动的指数退避，日志记录服务名、状态和尝试次数。 [模型请求](../../backend/app/providers/remote.py#L66) · [精排 Provider](../../backend/app/providers/remote.py#L156)
- Chat Provider 封装了 LangChain ChatOpenAI 的工具调用、结构化输出和流式调用，`generate()` 和 `stream()` 的默认温度均为 0.0。向量构建与搜索使用 Embedding 和按需开启的精排配置。 [Chat Provider](../../backend/app/providers/remote.py#L22)

## 搜索调用

```bash
curl -fsS http://127.0.0.1:18000/api/v1/search \
  -H 'Content-Type: application/json' \
  -d '{"build_id":"替换为 READY 构建 ID","query":"客户端如何处理重定向？","mode":"hybrid"}'
```

`mode` 缺省为 `hybrid`。指定 `dense` 时只走稠密召回。响应的 `dense`、`sparse`、`fused`、`reranked` 保存各路排名和对应分数。`results` 提供实际代码、文件路径、符号及 `source_spans`，行区间采用从 1 开始的闭区间。仅显式指定的 `READY` 构建可搜索，未就绪返回 HTTP 409。 [HTTP 路由](../../backend/app/api/v1/search.py#L10) · [请求与响应](../../backend/app/retrieval/hybrid.py#L22-L61)

## 检索基线

G0 使用固定窗口 Dense，G1 使用 AST Dense，G2 使用同一 AST 构建的 Dense、BM25、RRF 和精排。固定窗口以 1200 个 token 为窗口、100 个 token 为重叠，源字节偏移对应 UTF-8 完整字符。20 题在 Typer 和 HTTPX 的锁定提交上维护。16 道可答题汇总 File、Symbol、Span Recall@10 和 MRR@10，4 道无答案题单独记录召回现象。 [固定窗口](../../backend/app/indexing/chunker.py#L60) · [题集](../evaluations/phase2_questions.json) · [计分](../../infra/verify_phase2_runtime.py#L139)

`make verify-phase2` 默认读取 `~/projects/repolens-benchmark-source/{typer,httpx}` 下的锁定源码。可用 `python3 infra/verify_phase2_runtime.py --source-root 路径 --annotations-only` 仅核对题目。脚本会为缺失的源码检出打印克隆和锁定提交命令。Compose 后端及模型可用时，评测先准备版本快照，再为每个仓库创建两份新评估索引并调用真实端点。评估构建保存在当前栈，清理时仅可在可丢弃全部相关构建的独立评测栈删除对应仓库。 [源码核对](../../infra/verify_phase2_runtime.py#L71) · [评测调度](../../infra/verify_phase2_runtime.py#L177)

2026-11-20 Review 复测用 BM25 v2 新建四个评估索引，并核验每个索引的精确点数与 Payload。评测使用百炼 `text-embedding-v4`（1024 维，批量 10）和 `qwen3-rerank`。三个组别在 16 道可答题上的实测指标如下。 [实测报告](../evaluations/phase2_baseline.json) · [走查记录](../walkthroughs/phase_2_guide.md)

| 组别 | File Recall@10 | Symbol Recall@10 | Span Recall@10 | MRR@10 |
| --- | ---: | ---: | ---: | ---: |
| G0 固定窗口 Dense | 87.50% | 81.25% | 81.25% | 0.221007 |
| G1 AST Dense | 93.75% | 79.17% | 79.17% | 0.579241 |
| G2 AST 混合 + 精排 | 100.00% | 93.75% | 93.75% | 0.864583 |
