# Phase 2 走查与面试通关指南

## 1. 15 分钟核心代码导读路线

1. 从 `import_repository` 跟踪一次 `PARSED` 构建的续接。确认 `build_id` 保持不变，活动任务唯一，并检查 `run` 如何按任务类型跳过快照解析。 [导入与续接](../../backend/app/api/v1/repositories.py#L74) · [任务分流](../../backend/app/indexing/pipeline.py#L28)
2. 看 `corpus_config` 如何统计词元，接着看 `index_vectors` 如何创建 Collection、分批写入并检查租约。最后核对 `_finish` 精确点数和激活规则。 [词元统计](../../backend/app/providers/sparse.py#L39) · [写入](../../backend/app/indexing/vectors.py#L22) · [提交](../../backend/app/indexing/lifecycle.py#L91)
3. 看 `retrieve` 的两路 Prefetch 与 RRF，再追踪 `fetch_evidence` 如何从 PostgreSQL 回填 `source_spans`。检查 `include_debug` 怎样控制独立排名查询。 [召回](../../backend/app/retrieval/hybrid.py#L86) · [代码证据](../../backend/app/retrieval/hybrid.py#L130)
4. 顺着仓库、版本和构建的锁顺序追踪并发续接与取消，再看巡检如何处理已取消构建的孤立任务。 [取消](../../backend/app/api/v1/repositories.py#L220) · [巡检](../../backend/worker/maintenance.py#L31)

## 2. 真实运行链路快照

`make verify-phase2` 先核验 20 题的文件、符号和证据行，等待仓库快照就绪，为每个仓库创建固定窗口和 AST 评估构建。输入是问题、构建 ID 和模式。中间结果包括两路候选及融合候选，输出为精排后的代码证据和各路排名。 [运行入口](../../infra/verify_phase2_runtime.py#L177) · [评测输入](../evaluations/phase2_questions.json)

首次 Phase 2 实测用 MarkupSafe 提交 `4e111271b1494995708a9e878a10829b5e10c7ba` 验证续接。初始解析任务结束于 `PARSED`。第二次导入返回同一构建和新任务，完成后构建变为 `READY` 并激活。查询 `Where is the escape function defined and how does it handle Markup?` 返回 Dense 30 条、BM25 30 条、RRF 20 条和精排 10 条。首条证据为 `src/markupsafe/__init__.py` 的 `markupsafe.escape`，`source_spans=[[24,45]]`。随后新建的服务构建成功更新指针，验收仓库已清理。

2026-11-20 Review 用 BM25 v2 重建 Typer 和 HTTPX 的四个评估索引，20 题均完成三组实测。以下指标汇总 16 道可答题。 [完整实测报告](../evaluations/phase2_baseline.json)

| 组别 | File Recall@10 | Symbol Recall@10 | Span Recall@10 | MRR@10 |
| --- | ---: | ---: | ---: | ---: |
| G0 固定窗口 Dense | 87.50% | 81.25% | 81.25% | 0.221007 |
| G1 AST Dense | 93.75% | 79.17% | 79.17% | 0.579241 |
| G2 AST 混合 + 精排 | 100.00% | 93.75% | 93.75% | 0.864583 |

四道无答案题单列。它们仍会收到候选代码片段，四题均未计入召回率和 MRR。

- `typer-09` 的 G2 首条证据来自 `typer/_completion_shared.py`。
- `typer-10` 的 G2 首条证据来自 `typer/cli.py`。
- `httpx-09` 的 G2 首条证据来自 `docs/index.md`。
- `httpx-10` 的 G2 首条证据来自 `docs/index.md`。

## 3. 本阶段“三问卡片”

- **Why**　每个构建独占一个 Collection，BM25 的 IDF 统计与代码快照保持同一作用域。连续构建之间的索引可独立验证及清理。 [构建集合](../../backend/app/indexing/vectors.py#L55)
- **Boundary**　命名歧义、跨文件调用链和库外无答案问题都可能召回看似相关的代码。搜索结果保留代码证据和排名，评测按源码区间判断覆盖。 [覆盖计分](../../infra/verify_phase2_runtime.py#L139)
- **Failure**　取消和超时先使 Worker 租约失效。向量化中途失去租约的 Worker 会立即尝试清理半成品，最终激活要求有效租约和精确点数。启用精排的搜索在上游失败时返回明确的错误字段。 [Worker 清理](../../backend/app/indexing/pipeline.py#L49-L50) · [租约和提交](../../backend/app/indexing/lifecycle.py#L44) · [远程错误](../../backend/app/providers/remote.py#L66)

## 4. 面试官递进追问自测题

1. 一个 Phase 1 旧任务与续接任务同时被投递时，为什么不会重复索引？
2. 文档和查询分别使用 BM25 的哪种编码？独立集合与真实 `avg_len` 各自解决什么问题？
3. 如果较新的服务构建先完成，较旧构建随后通过点数检查，线上指针会如何变化？
4. 一个类摘要的 `source_spans` 中间出现空行区间时，怎样判断实际覆盖率？

<details>
<summary>参考回答</summary>

1. 续接任务只领取 `PARSED` 构建。旧任务已成功，重复领取会被状态约束挡下。同一构建只允许一个排队或运行的任务。
2. 文档用 `embed()` 计算 TF 和长度归一化，查询用 `query_embed()`。独立集合给出构建内 IDF，`avg_len` 给文档权重提供构建语料的长度基准。
3. 旧构建仍可变为 `READY`，服务指针保留已激活的更高构建序号。评估构建始终保留原指针。
4. 对实际返回的行集合取并集，再和标注区间求交集。空洞和重叠都按真实行覆盖处理。

</details>
