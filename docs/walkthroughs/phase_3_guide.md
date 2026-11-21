# Phase 3 走查与面试通关指南

## 1. 15 分钟核心代码导读路线（抓 20% 关键逻辑）

- **必读核心片段 1**：[scope_analyzer.py](../../backend/app/parser/scope_analyzer.py#L296-L464)（`build_file_scopes`）与 [relation_extractor.py](../../backend/app/parser/relation_extractor.py#L790-L827)（`resolve_name_in_scope`）
  - 作用与输入输出：为每个文件内的符号构造按由近到远排序的外层函数闭包链 `enclosing_scope_ids`（跳过类体）与本层遮蔽集 `own_shadowed_names`，按 Python LEGB 顺序逐层解析，既确保较近导入/定义覆盖较远绑定，又防止局部/模块赋值覆盖导入后误判为确定调用。
  - 重点关注：`lexical_scope_chain` 如何在多层闭包中由近到远查找，以及 `rebound = params | local_bindings` 先清退同作用域局部导入与嵌套定义的顺序。
- **必读核心片段 2**：[relation_extractor.py](../../backend/app/parser/relation_extractor.py#L673-L737)（`compute_class_mro` 与 `lookup_inherited_method`）、[relation_extractor.py](../../backend/app/parser/relation_extractor.py#L865-L987)（`resolve_dotted_expr`）及 [relation_extractor.py](../../backend/app/parser/relation_extractor.py#L1077-L1274)（`resolve_call`）
  - 作用与输入输出：完成 `src/` 包根、点分模块导入与同名别名保护、目标模块导出名重绑定检查、一层 `__init__.py` 重导出、未重绑定的 `self` 和 `cls` 接收者匹配、基于 Python C3 MRO 的多继承方法解析（静态基类不全时保守保留 `UNRESOLVED`），以及六档分级打标与 `TESTS` 边派生。
  - 重点关注：`compute_class_mro` 对 `C(A, B)`（`A(ABase)`）和菱形继承的 C3 线性化，以及多继承含未解析基类时返回 `([class_id], False)` 的不确定保护。
- 同名模块定义和导入按绑定顺序解析。`match` 捕获与 `nonlocal` 写入会影响接收者判定。内置 `super` 的显式参数决定从 C3 链的哪个类之后查找。[模块绑定](../../backend/app/parser/relation_extractor.py#L362-L407) · [作用域采集](../../backend/app/parser/scope_analyzer.py#L201-L347) · [super 解析](../../backend/app/parser/relation_extractor.py#L1046-L1074)
- **必读核心片段 3**：[repo_map.py](../../backend/app/code_graph/repo_map.py#L67-L259)（`_pagerank_power_iteration`、`compute_pagerank_scores`、`render_budgeted_repo_map` 与 `token_budget` 服务端钳位）
  - 作用与输入输出：基于 `NetworkX DiGraph` 运行加权全局 PageRank 与 `focus_symbols` 个性化 PageRank，接口与服务层双层钳位至 `<= 1500` Token。
- **必读核心片段 4**：[graph_search.py](../../backend/app/code_graph/graph_search.py#L395-L537)（`expand_from_seeds`）、[context_builder.py](../../backend/app/retrieval/context_builder.py#L174-L405)（`_render_line_span_part` 与在线预算 `build_context_pack`）与 [hybrid.py](../../backend/app/retrieval/hybrid.py#L353-L447)（同源 `baseline_context_pack` vs `context_pack` 与 `max_context_chunks` 服务端钳位）
  - 作用与输入输出：按意图受限 1 跳扩展（最多 3 种子、10 邻居），按照搜索的测试文件筛选条件过滤邻居，再在线按优先级装配 `ContextPack`（请求参数只能收紧，硬上限 `<= 8000` Tokens、`<= 12` Chunks），合并相邻块若会超出整包预算则保留原核心块与精确 `source_spans`，绝不挤掉原有精排证据。
- 方法上下文由 [load_method_class_headers](../../backend/app/retrieval/hybrid.py#L224-L271) 从快照找到实际类声明头。[build_context_pack](../../backend/app/retrieval/context_builder.py#L248-L310) 从 `fixed_window` 取原始字节片段，并保留同一行内字节区间不同的窗口。
- **可跳过的样板文件**：[symbols.py](../../backend/app/api/v1/symbols.py) 中分页 REST 路由转发、[graph_search.py](../../backend/app/code_graph/graph_search.py#L112-L226) 中符号搜索/计数 SQL 拼装。

## 2. 真实运行链路快照（Trace Snapshot）

实测命令：`python3 infra/verify_phase3_runtime.py --reuse-builds`（脚本见 [verify_phase3_runtime.py](../../infra/verify_phase3_runtime.py#L1355)），完整结果归档于 [phase3_g2_vs_g3.json](../evaluations/phase3_g2_vs_g3.json)。

- **真实建图规模（`parser_version = v1.3-phase3.5`）**
  - `fastapi/typer`（`38cbb1f4…`，build `e9365a6f-4fd6-4ead-8862-ab02d8bce767`）有 1,870 条文件导入和 6,171 条符号边。全局 RepoMap 用量为 1,479 / 1,500 Tokens，传入 10,000 Token 预算时用量为 1,479 / 1,500。
  - `encode/httpx`（`26d48e06…`，build `bee35b3c-fdd4-41de-84d7-2ab3c50f7d72`）有 434 条文件导入和 4,611 条符号边。全局 RepoMap 用量为 1,488 / 1,500 Tokens，传入 10,000 Token 预算时用量为 1,488 / 1,500。
  - 两仓共有 10,782 条符号边。解析方法分布为 `EXPLICIT_IMPORT` 6,299、`SHADOWED_OR_DYNAMIC` 2,443、`LOCAL_LEXICAL` 825、`INIT_REEXPORT` 681、`UNIQUE_GLOBAL_HEURISTIC` 398、`SELF_METHOD` 113、`INHERITED_CANDIDATE` 23。
- 对两仓分层抽查 50 条图边。核验基于锁定源码的 Python AST、符号表与 C3 MRO，结果为 **47 条正确、0 条错误、3 条无法静态确认**，已核验样本准确率 47/47（100.00%），静态确认覆盖率 47/50（94.00%）。`RESOLVED` 样本有 39 条正确、0 条错误、0 条无法确认，`CANDIDATE` 样本分别为 8、0、3 条。[图边抽检](../evaluations/phase3_g2_vs_g3.json#L89)
- 20 道 Mini Dev 题中有 16 道可答。每次 `/search` 调用复用同一批命中和同一套 `ContextBuilder` 形成 G2、G3 对照。

| 对照口径 | 组别 | File Recall | Symbol Recall | Span Recall | MRR | 说明 |
| :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| 严格 Top-10（`top_k=10`） | `G2_context_at_10` | 100.00% | 93.75% | 93.75% | 0.864583 | 精排命中 |
| 严格 Top-10（`top_k=10`） | `G3_context_at_10` | 100.00% | 93.75% | 93.75% | 0.864583 | 同源精排命中和图邻居，按前 10 条计分 |
| 限槽 Top-10（`top_k=6, max_chunks=10`） | `G2_core6_at_10` | 96.88% | 90.62% | 90.62% | 0.864583 | 6 条精排命中 |
| 限槽 Top-10（`top_k=6, max_chunks=10`） | `G3_core6_graph_at_10` | 96.88% | 96.88% | 90.62% | 0.864583 | 精排命中和图邻居 |
| 完整证据包（最多 12 块、8,000 Tokens） | `G3_full_pack` | 100.00% | 100.00% | 93.75% | 0.864583 | 平均 11.56 块和 5,279.3 Tokens |

- 跨文件 4 题的严格 Top-10 文件、符号、行区间召回率，G2 为 100.00% / 100.00% / 100.00%，G3 为 100.00% / 100.00% / 100.00%。限槽 Top-10 下，G2 为 87.50% / 87.50% / 87.50%，G3 为 87.50% / 87.50% / 87.50%。
- 按 `rendered_map` 在 1,500 Token 预算下实际展示的文件计分，全局到个性化 RepoMap 的整体覆盖率为 62.50% → 96.88%，跨文件 4 题为 50.00% → 87.50%。每题的个性化 RepoMap 用量为 1,470 至 1,499 Tokens。

## 3. 本阶段“三问卡片”（Why / Boundary / Failure）

- **Why（核心设计取舍）**：
  - 为什么用静态作用域防遮蔽 + 分级启发式权重，而不把 Pyright/LSP 塞进索引流水线？因为目标仓库环境各异且严禁执行仓库代码，完整类型推断在无第三方依赖环境中反而误报且极慢；分级标记 `RESOLVED / CANDIDATE / UNRESOLVED` 既保证高置信度跨文件链路（如 `INIT_REEXPORT`），又向后续 Agent 诚实暴露动态调用的不确定性（见 [relation_extractor.py](../../backend/app/parser/relation_extractor.py#L1077-L1274)）。
  - 为什么在 `repo_map.py` 中对 `NetworkX DiGraph` 实现纯 Python 幂迭代 PageRank 而非引入 `scipy`？避免把上百 MB 的 SciPy 二进制依赖打进生产容器，在数千节点代码图上毫秒级收敛且数学结果等价（见 [repo_map.py](../../backend/app/code_graph/repo_map.py#L67-L110)）。
- **Boundary（能力边界与已知天花板）**：
  - 不做多层间接 `__init__.py` 链式重导出、不做变量类型推断（例如 `obj = get_client(); obj.send()` 若 `send` 非全仓唯一公开方法，诚实落入 `UNRESOLVED / SHADOWED_OR_DYNAMIC`）。
  - 关系接口硬分页上限为 `RELATION_PAGE_LIMIT = 20`，超出返回 `truncated = true`；RepoMap 硬上限 `1500` Tokens，超出设置 `truncated = true`。
  - `ContextBuilder` 采用按优先级在线预算装配并在合并相邻单段时校验整包 `<= budget` 与单块 `<= min(1200, budget // 2)`，合并超限时立即回退保留原核心片段与精确 `source_spans`，防止低优先级图邻居挤掉任何核心证据（见 [context_builder.py](../../backend/app/retrieval/context_builder.py#L311-L356)）。
- **Failure（异常与容错闭环）**：
  - 跨文件边写入在 [pipeline.py](../../backend/app/indexing/pipeline.py#L215-L265) 中处于 `locked_job` + `assert_active` 围栏内，且按每批 `1000` 行分批 `INSERT` 避免大仓库触发 PostgreSQL 参数数上限。
  - 若 `ContextPack` 遇到缺少快照卷文件，[context_builder.py](../../backend/app/retrieval/context_builder.py#L129-L147) 退回按已有 `source_spans` 行号回填；方法前置类头绝不把中间省略行混入 `source_spans`，且超长单行 `line_span_part` 严格保留原字节片段（见 [_render_line_span_part](../../backend/app/retrieval/context_builder.py#L174-L202)），为 Phase 4 防空洞引用校验提供严格不变量。

## 4. 面试官递进追问自测题（合上代码开口练）

1. 如果函数参数名和同文件顶层函数同名（`def foo(bar): bar()`），不做词法遮蔽检查会导致什么后果？你的 `scope_analyzer` 覆盖了哪些遮蔽来源，为什么类体作用域不能沿闭包传递进方法？
2. 为什么方法切片前置所属类声明头时，不能简单把 `start_line` 改小成类起始行，而必须维护 `source_spans = [[class_start, class_end], [method_start, method_end]]`？
3. 受限图扩展为什么要放在 Reranker 核心命中之后，并按意图（`CALL_FLOW` vs `IMPACT_ANALYSIS` vs `TEST_DISCOVERY`）区分边优先级？
4. 在 `ContextBuilder` 合并同文件相邻代码块时，如果直接先全量合并再做 Token 预算裁剪，会出现什么隐蔽 Bug？你是如何防住的？

<details>
<summary>参考回答要点（先口述，再展开）</summary>

1. 不做遮蔽检查会把对参数/局部回调 `bar()` 的调用误连到顶层同名函数 `bar`，污染 Callers/Impact Analysis 并把无关代码扩进上下文。`scope_analyzer` 覆盖形参、局部赋值、增强赋值、海象运算符、`for`/`with`/`except`/推导式变量以及外层嵌套函数闭包变量；Python 中类体命名空间在类创建完成后不参与方法体的词法闭包查找，因此方法不继承类体局部绑定。
2. 类定义头和方法体之间通常隔着大量其他方法。如果把外包范围当成单一闭区间 `[class_start, method_end]`，Phase 4 的引用校验就会误放行“引用中间未展示方法体空洞”的幻觉行号；多段 `source_spans` 精确记录实际可见的连续行段，彻底堵死空洞错引。
3. 静态图边存在启发式噪声且高扇出符号邻居极多，放在 Reranker 核心命中之后装配并受 `max_seeds=3 / max_neighbors=10` 限制，确保图扩展只做补充不挤占核心证据；不同问题意图需要的方向完全相反（调用链看 outgoing `CALLS`，影响分析看 incoming `CALLS/REFERENCES/TESTS`）。
4. 若低优先级的相邻图邻居（如大段 `L4-L19`）在预算检查前直接与核心命中（`L20-L21`）合并成超大块，合并后可能整体超出紧张的 Token 预算，导致连核心命中一起被丢弃。限制合并后块大小不超过 `min(1200, budget // 2)` 可彻底避免“大邻居拖垮核心块”。

</details>
