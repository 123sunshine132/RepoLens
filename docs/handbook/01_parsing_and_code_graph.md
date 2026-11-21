# 01. 源码解析、结构化切分与作用域代码关系图

## 1. 输入与模块边界

[checkout](../../backend/app/ingestion/github_loader.py#L170-L209) 将公共 GitHub 的完整 Commit SHA 检出至临时目录，校验 HEAD、删除 `.git/`、过滤后原子发布。Git 使用参数列表、禁用交互和钩子；不执行目标仓库代码。过滤器 [selected_files](../../backend/app/ingestion/github_loader.py#L112-L158) 遵循 `.gitignore` 规则，移除不支持文件、敏感目录、二进制及符号链接，施加仓库、文件数和单文件限制。

[module_name](../../backend/app/ingestion/github_loader.py#L212-L218) 支持仓库根与标准 `src/` 布局：`src/pkg/client.py -> pkg.client`、`pkg/__init__.py -> pkg`。

## 2. Tree-sitter 符号抽取

[parse](../../backend/app/parser/python_parser.py#L24-L99) 输入 UTF-8 字节和相对路径，输出符号列表、解析状态与错误摘要。提取 `module`、`class`、`function`、`method` 及嵌套定义；父符号用列表索引连接，在 [parse_snapshot](../../backend/app/indexing/pipeline.py#L71-L265) 转换为 UUID 外键。装饰器属于符号范围，签名来自 declaration 到 body 的字节区间。Docstring 保存原始字符串表达式，不执行求值。

行号为 1-based 闭区间，字节为 UTF-8 起止偏移；节点终点落在下一行第 0 列时，闭区间结束行回退。Tree-sitter 出现局部错误时保留能恢复的符号并标记 `PARTIAL_ERROR`。

## 3. 三级切分与证据映射

[chunk_source](../../backend/app/indexing/chunker.py#L96-L261) 负责函数、方法、类概览、模块概览和 Markdown。类/模块概览仅拼接实际展示的声明、导入和全局表达式；省略的函数体绝不出现在 `source_spans` 中。方法的所属类签名放入受限结构头。

默认最终 `search_text` 上限 1200 Tokens，结构头预留 200，正文 1000，逻辑行重叠预算 100。所有计数采用版本化 `cl100k_base_v1`（词表随镜像打包并校验哈希，见 [README.md](../../backend/assets/README.md)）：

1. 完整函数能放入正文预算时保持原样；否则按完整 AST 顶层语句分组为 `function_part`。
2. 单条语句超限时按原始物理代码行滑窗生成 `statement_part`，避免重格式化导致行号漂移。
3. 单行仍超限时按 UTF-8 字符边界生成 `line_span_part`，`metadata` 记录行内起止字节；纯字面量物理行最多保留 4 片并标记 `is_truncated_literal`。

## 4. 有限词法作用域防遮蔽与跨文件关系抽取

在 [parse_snapshot](../../backend/app/indexing/pipeline.py#L215-L265) 完成全仓 AST 符号持久化后，对 `ast` 策略构建执行跨文件关系抽取（[scope_analyzer.py](../../backend/app/parser/scope_analyzer.py) 与 [relation_extractor.py](../../backend/app/parser/relation_extractor.py)）：

1. **点分模块导入与一层 `__init__.py` 重导出**：[extract_repository_relations](../../backend/app/parser/relation_extractor.py#L322-L560) 识别各包 `__init__.py` 的相对导入与 `__all__`，将 `from pkg import Symbol` 与 `pkg.Symbol` 直接解析至真实源模块及符号，记为 `INIT_REEXPORT`（权重 `0.90`）。对 `import pkg.sub` 同时保留实际目标模块路径（`file_imports.target_file_id` 与 `IMPORTS_SYMBOL` 指向 `pkg/sub.py`）和 Python 绑定的顶层根名称 `pkg`；若同作用域或模块后续出现同名别名重绑定（如 `import other as pkg`），先清除过期的 `pkg.*` 点分条目，并在 [resolve_dotted_expr](../../backend/app/parser/relation_extractor.py#L865-L987) 中**先确定根名称 `pkg` 的最终绑定**，仅在根名称仍为未起别名的原包导入时才解析多段点分子模块链。模块直接导入、属性访问和一层重导出均检查目标模块的赋值绑定。受影响的调用边保留为 `UNRESOLVED`，文件导入仍记录已知目标。同名模块定义和导入按绑定顺序选择有效目标。条件分支里的同名绑定可能改变结果时，调用保留为 `UNRESOLVED`。
2. **由近到远的多层闭包与局部遮蔽防护**：[build_file_scopes](../../backend/app/parser/scope_analyzer.py#L296-L464) 为每个符号构造按由近到远排序的外层函数闭包链 `enclosing_scope_ids`（跳过类体）与本层遮蔽集 `own_shadowed_names`；[resolve_name_in_scope](../../backend/app/parser/relation_extractor.py#L790-L827) 与 [resolve_dotted_expr](../../backend/app/parser/relation_extractor.py#L865-L987) 严格按 LEGB 由近到远逐层查找，确保较近导入正确遮蔽较远定义、较近定义正确遮蔽较远导入，任何被参数或局部赋值覆盖的绑定均立刻标为 `UNRESOLVED`（`SHADOWED_OR_DYNAMIC`，`heuristic_weight = 0.0`）。`match` 捕获会绑定局部名称。嵌套函数的 `nonlocal` 写入会使对应外层作用域内的绑定失去静态确定性。[捕获与作用域](../../backend/app/parser/scope_analyzer.py#L201-L347)
3. **Python C3 MRO 多继承方法解析与分级启发式权重**：[compute_class_mro](../../backend/app/parser/relation_extractor.py#L673-L737) 按 Python C3 线性化顺序查找继承方法（如 `C(A, B)` 中 `A(ABase)` 优先于 `B`）；当多继承含未解析外部基类或层次不一致导致 MRO 不完整时，保留不确定状态（`UNRESOLVED`），不猜测错误分支。六档分级权重为：
   - `LOCAL_LEXICAL`（同文件未遮蔽定义或嵌套定义）：`RESOLVED`, `0.95`
   - `EXPLICIT_IMPORT` / `INIT_REEXPORT`（显式导入或一层 `__init__.py` 重导出）：`RESOLVED`, `0.90`
   - `SELF_METHOD`（`self.m()` / `cls.m()` 通过未重绑定的方法接收者命中所属类的方法）：`RESOLVED`, `0.85`
   - `INHERITED_CANDIDATE` 沿 C3 MRO 查找继承方法。内置 `super()` 从当前类之后查找，`super(Base, self)` 从已解析的显式锚点之后查找。候选权重为 `0.75`。[super 解析](../../backend/app/parser/relation_extractor.py#L1046-L1074)
   - `UNIQUE_GLOBAL_HEURISTIC`（全仓唯一公开函数/方法且排除常见内置/容器方法名）：`CANDIDATE`, `0.45`
   - 其余遮蔽、不完整多继承、重名属性、动态下标或反射调用：`UNRESOLVED` / `SHADOWED_OR_DYNAMIC`, `0.0`
4. **关系类型**：持久化 `file_imports` 及 `symbol_edges` 中的 `IMPORTS_SYMBOL`、`INHERITS`、`CALLS`、`REFERENCES` 与 `TESTS`（测试符号指向生产符号的高置信调用/引用），按 1000 行分批写入。

## 5. PageRank RepoMap、受限图扩展与前置多段 Context Builder

- **PageRank RepoMap**：[repo_map.py](../../backend/app/code_graph/repo_map.py#L67-L259) 基于 `NetworkX DiGraph` 和纯 Python 加权幂迭代（无需 SciPy）计算全局 PageRank 与 `focus_symbols` 驱动的 Personalized PageRank，对非聚焦测试文件施加 `0.35` 展示降权；接口与服务层双层将 `token_budget` 钳位至 `<= REPO_MAP_TOKEN_BUDGET=1500`（[repositories.py](../../backend/app/api/v1/repositories.py#L351-L381)），请求参数只能收紧不能突破上限。
- **符号与关系查询 API**：[symbols.py](../../backend/app/api/v1/symbols.py) 暴露 `/symbols`、`/symbols/{symbol_id}`、`/callers`、`/callees`、`/references`，由 [query_symbol_relations](../../backend/app/code_graph/graph_search.py#L287-L392) 强制按 `heuristic_weight DESC, evidence_file_path ASC, start_line ASC` 排序分页，硬上限 `RELATION_PAGE_LIMIT=20` 并返回 `total_count` 与 `truncated`。
- **受限 1 跳图扩展与同口径基线**：[expand_from_seeds](../../backend/app/code_graph/graph_search.py#L395-L537) 从最多 `GRAPH_MAX_SEEDS=3` 个高分符号种子按意图权重扩展 1 跳最多 `GRAPH_MAX_NEIGHBORS=10` 个邻居。扩展使用 `/search` 的 `include_tests` 和 `only_tests`，在排序和截取之前按邻居文件过滤，`only_tests` 优先。[search_build](../../backend/app/retrieval/hybrid.py#L284-L447) 支持 `build_context`、`max_context_chunks`（钳位至 `<= CONTEXT_MAX_CHUNKS=12`，只允许收紧）并在 `expand_graph=True` 时基于同一批精排命中同步构造 `baseline_context_pack` 与 `context_pack`，供 G2/G3 同口径对照。
- **前置多段区间 Context Builder**：[build_context_pack](../../backend/app/retrieval/context_builder.py#L205-L405) 按优先级在线预算装配 `ContextPack`（硬上限 `CONTEXT_TOKEN_BUDGET=8000` Tokens、`CONTEXT_MAX_CHUNKS=12`，请求值只允许收紧）：为 `method` 自动前置所属类声明头并记录精确多段 `source_spans`（不跨空洞桥接）；同文件重叠/相邻单段合并仅在整包仍满足 `<= budget` 时提交，合并超预算时保留原核心证据与精确 `source_spans`，绝不因低优先级图邻居挤掉原有核心证据；对超长单行切分片段 `line_span_part`，由 [_render_line_span_part](../../backend/app/retrieval/context_builder.py#L174-L202) 严格保留原始局部正文、`byte_range` 与 `partial_line`。[load_method_class_headers](../../backend/app/retrieval/hybrid.py#L224-L271) 从快照定位多行类声明，即使索引起点落在装饰器上也能覆盖真正的类名与基类。`fixed_window` 保留索引中的原文字节区间和行号，按字节区间去重。

## 6. 实测验证

- 单元与集成回归：[test_phase3_code_graph.py](../../backend/tests/unit/test_phase3_code_graph.py) 覆盖形参/局部赋值/`for`/`with`/多层闭包由近到远查找、局部导入或模块导入被赋值覆盖、点分模块导入 `import pkg.sub` 及同名别名覆盖（`import other as pkg`）、`src/` 与 `__init__.py` 重导出、Python C3 MRO 与不完整多继承不确定保护、PageRank 预算、超长行 `line_span_part` 字节边界保护、`max_chunks` 服务端上限钳位、紧预算下邻居合并回退保核心证据及图边核验器 MRO/接收者负例拒绝；[test_phase3_graph_api.py](../../backend/tests/integration/test_phase3_graph_api.py) 覆盖 PostgreSQL 持久化、25 调用方分页截断、RepoMap 超限钳位与收紧、`max_context_chunks` 默认/超限/收紧三态与 G2/G3 同源对照。
- 四轮回归新增跨文件重绑定、接收者重绑定和固定窗口字节映射单测，同时通过真实 PostgreSQL 图扩展验证搜索过滤与装饰类声明头。[单元回归](../../backend/tests/unit/test_phase3_code_graph.py#L1151) · [集成回归](../../backend/tests/integration/test_phase3_graph_api.py#L318)
- 核验器使用锁定源码的 Python AST 和符号表核对调用表达式、接收者绑定及 `super` 锚点。动态接收者按 `UNVERIFIED` 记录。[图边核验](../../infra/verify_phase3_runtime.py#L748-L819) · [定向回归](../../backend/tests/unit/test_phase3_code_graph.py#L1505)
- 在 `v1.3-phase3.5` 真实评估构建上，Typer 有 1,870 条导入和 6,171 条符号边，HTTPX 有 434 条导入和 4,611 条符号边。锁定源码的 50 条分层图边抽检为 **47 条正确、0 条错误、3 条无法静态确认**，已核验样本准确率 47/47（100.00%），静态确认覆盖率 47/50（94.00%）。1,500 Token 预算下，从全局到个性化 RepoMap 的实际展示文件覆盖率为 62.50% → 96.88%，跨文件 4 题为 50.00% → 87.50%。 [复测脚本](../../infra/verify_phase3_runtime.py#L1355) · [评估报告](../evaluations/phase3_g2_vs_g3.json)
