# 01. 源码解析、结构化切分与作用域代码关系图

本文档说明 RepoLens 如何安全获取源码快照、基于 Tree-sitter 执行结构化符号解析与三级切分，以及构建作用域感知的 Python 代码关系图、PageRank RepoMap 与受预算约束的 `ContextPack`。

## 1. 快照获取与模块映射

- `checkout`（[github_loader.py](../../backend/app/ingestion/github_loader.py)）将公共 GitHub 仓库的完整 Commit SHA 检出至临时目录，校验 `HEAD`、删除 `.git/`，过滤后原子发布到共享快照卷。Git 调用使用参数列表并禁用交互与钩子，全程不执行目标仓库代码。
- `selected_files` 遵循 `.gitignore` 规则，过滤不支持的文件类型、敏感目录、二进制文件与符号链接，并施加仓库体积、文件数量和单文件字节上限。
- `module_name` 同时兼容仓库根目录和标准 `src/` 布局（例如 `src/pkg/client.py -> pkg.client`、`pkg/__init__.py -> pkg`）。

## 2. Tree-sitter 符号抽取

`parse`（[python_parser.py](../../backend/app/parser/python_parser.py)）以 UTF-8 字节与相对路径为输入，提取 `module`、`class`、`function`、`method` 及嵌套定义：

- 父子符号在解析阶段以列表索引关联，落库时（`parse_snapshot`，[pipeline.py](../../backend/app/indexing/pipeline.py)）转为预分配 UUID 外键。
- 装饰器纳入符号范围，签名区间取自声明起点到方法体之前，Docstring 保留原始字符串表达式而不求值。
- 行号统一为 1-based 闭区间，字节偏移按 UTF-8 字节计算；当节点终点落在下一行第 0 列时自动回退结束行。存在局部语法错误时保留可恢复符号并标记 `PARTIAL_ERROR`。

## 3. 三级切分与 `source_spans` 映射

`chunk_source`（[chunker.py](../../backend/app/indexing/chunker.py)）处理函数、方法、类概览、模块概览与 Markdown。类概览和模块概览仅拼接实际展示的声明、导入和全局表达式，被省略的方法体不会写入 `source_spans`；方法切片将所属类声明头放入受限结构头。

默认单块 `search_text` 上限为 1,200 Tokens（结构头预留 200、正文 1,000、逻辑行重叠 100），使用版本化 `cl100k_base_v1` 计数（词表随镜像打包并校验哈希，见 [assets/README.md](../../backend/assets/README.md)）：

1. 完整函数/方法可容纳于正文预算时保持完整。
2. 超限时按完整 AST 顶层语句分组为 `function_part`。
3. 单条语句仍超限时按原始物理行滑窗生成 `statement_part`，避免重格式化导致行号漂移。
4. 单行超限时按 UTF-8 字符边界切分为 `line_span_part`，在 `metadata` 中记录行内字节起止范围；纯字面量物理行最多保留 4 片并标记 `is_truncated_literal`。

## 4. 作用域防遮蔽与跨文件关系抽取

在全仓 AST 符号落库后，`ast` 策略构建会运行跨文件关系抽取（[scope_analyzer.py](../../backend/app/parser/scope_analyzer.py) 与 [relation_extractor.py](../../backend/app/parser/relation_extractor.py)）：

1. **点分模块导入与一层 `__init__.py` 重导出**：`extract_repository_relations` 解析各包 `__init__.py` 的相对导入与 `__all__`，将 `from pkg import Symbol` 与 `pkg.Symbol` 指向真实源模块及符号，记为 `INIT_REEXPORT`。对 `import pkg.sub` 同时记录实际目标模块路径和顶层根绑定 `pkg`；若同作用域后续出现同名重绑定（如 `import other as pkg`），先清除过期 `pkg.*` 条目，并在解析属性链前确定根名称的最终绑定。模块直接导入、属性访问和一层重导出均检查目标模块中的赋值重绑定，同名定义和导入按绑定顺序解析；条件分支中最终绑定不确定时保留为 `UNRESOLVED`。
2. **由近到远的多层闭包与局部遮蔽防护**：`build_file_scopes` 为每个符号构建按由近到远排列的外层函数闭包链 `enclosing_scope_ids`（跳过类体，因为 Python 类体不参与方法体的词法闭包查找）以及本层遮蔽集 `own_shadowed_names`。覆盖形参、局部赋值、增强赋值、`for`/`with`/`except`/推导式变量、`match` 捕获名称及嵌套函数 `nonlocal` 写入；被遮蔽的绑定直接标为 `UNRESOLVED`（`SHADOWED_OR_DYNAMIC`，权重 `0.0`）。
3. **Python C3 MRO 与六档启发式权重**：内部按 Python C3 线性化顺序解析继承方法与 `super()`（`super()` 从当前类之后查找，`super(Base, self)` 从显式锚点之后查找）。当多继承包含未解析外部基类或层次不一致导致 MRO 不完整时，保守保留为 `UNRESOLVED`：
   - `LOCAL_LEXICAL`（同文件未遮蔽定义或嵌套定义）：`RESOLVED`，`0.95`
   - `EXPLICIT_IMPORT` / `INIT_REEXPORT`（显式导入或一层 `__init__.py` 重导出）：`RESOLVED`，`0.90`
   - `SELF_METHOD`（未重绑定的 `self` / `cls` 方法调用）：`RESOLVED`，`0.85`
   - `INHERITED_CANDIDATE`（沿 C3 MRO 命中的继承方法或 `super`）：`CANDIDATE`，`0.75`
   - `UNIQUE_GLOBAL_HEURISTIC`（全仓唯一公开函数/方法且排除常见内置/容器名）：`CANDIDATE`，`0.45`
   - 其余遮蔽、不完整多继承、重名属性或动态反射调用：`UNRESOLVED` / `SHADOWED_OR_DYNAMIC`，`0.0`
4. **关系类型与分批持久化**：持久化 `file_imports` 及 `symbol_edges` 中的 `IMPORTS_SYMBOL`、`INHERITS`、`CALLS`、`REFERENCES` 与 `TESTS`（测试符号指向生产符号的高置信调用/引用），按 1,000 行分批写入。

**设计取舍**：
- **为何不将 Pyright/LSP 接入索引流水线**：目标仓库依赖各异且严禁执行仓库代码，在缺少第三方依赖的隔离环境中完整类型推断既慢又易误报。采用静态作用域防遮蔽配合分级权重与 `RESOLVED / CANDIDATE / UNRESOLVED` 三态标记，可以在安全、可控的索引耗时下诚实暴露不确定性。
- **已知边界**：不做多层间接 `__init__.py` 链式重导出，也不做变量类型推断（如 `obj = get_client(); obj.send()` 若 `send` 非全仓唯一公开方法，则归入 `UNRESOLVED`）。

## 5. PageRank RepoMap、受限图扩展与 Context Builder

- **PageRank RepoMap**（[repo_map.py](../../backend/app/code_graph/repo_map.py)）：基于 `NetworkX DiGraph` 和纯 Python 加权幂迭代（`_pagerank_power_iteration`）计算全局 PageRank 与 `focus_symbols` 驱动的 Personalized PageRank，对非聚焦测试文件施加 `0.35` 展示降权；API 与服务层双层将 `token_budget` 钳位至不超过 `REPO_MAP_TOKEN_BUDGET`（默认 `1,500`）。不引入 `scipy` 是为了避免在生产容器镜像中增加上百 MB 的二进制依赖，纯 Python 幂迭代在常规仓库图规模下即可快速收敛。
- **符号与分页关系 API**（[symbols.py](../../backend/app/api/v1/symbols.py)、[graph_search.py](../../backend/app/code_graph/graph_search.py)）：提供 `/repositories/{repo_id}/symbols`、`/symbols/{symbol_id}` 及 `/callers`、`/callees`、`/references`。`query_symbol_relations` 按 `heuristic_weight DESC, evidence_file_path ASC, start_line ASC` 稳定分页，硬上限 `RELATION_PAGE_LIMIT=20` 并返回 `total_count` 与 `truncated`。
- **受限 1 跳图扩展**（`expand_from_seeds`，[graph_search.py](../../backend/app/code_graph/graph_search.py)）：从最多 `GRAPH_MAX_SEEDS=3` 个核心命中符号出发，按意图方向扩展 1 跳最多 `GRAPH_MAX_NEIGHBORS=10` 个邻居，并在排序截取前应用 `include_tests` / `only_tests` 过滤（`only_tests` 优先）。`search_build`（[hybrid.py](../../backend/app/retrieval/hybrid.py)）支持 `build_context` 与 `max_context_chunks`（钳位至 `<= CONTEXT_MAX_CHUNKS=12`），在 `expand_graph=True` 时基于同一批精排命中同步产出 `baseline_context_pack` 与 `context_pack`，用于同口径 G2/G3 对照。
- **前置多段区间 Context Builder**（`build_context_pack`，[context_builder.py](../../backend/app/retrieval/context_builder.py)）：硬上限 `CONTEXT_TOKEN_BUDGET=8000` Tokens、`CONTEXT_MAX_CHUNKS=12`（请求参数只能收紧）：
  - **方法前置类声明头**：由 `load_method_class_headers`（[hybrid.py](../../backend/app/retrieval/hybrid.py)）从快照定位真实类声明起止行（即使索引起点落在装饰器上也能覆盖类名与多行基类列表），以多段 `source_spans` 表达，绝不把中间省略行混入可见范围。
  - **合并超预算回退**：按优先级在线装配；同文件重叠或相邻片段仅在合并后单块不超过上限且整包仍 `<= budget` 时提交合并。若低优先级图邻居与核心块合并会导致超预算，则回退保留原核心证据与精确 `source_spans`，防止邻居拖垮核心证据。
  - **字节窗口保真**：对超长单行片段 `line_span_part`（`_render_line_span_part`）与固定窗口 `fixed_window`，保留原始局部正文与字节区间，并按字节区间去重，避免同行不同窗口相互吞并。遇到快照缺失时退回 `_format_numbered_fallback`。

## 6. 测试覆盖与核验结果

- **单元测试**（[test_phase3_code_graph.py](../../backend/tests/unit/test_phase3_code_graph.py)）：覆盖词法遮蔽、多层闭包由近到远查找、点分导入同名别名重绑定、跨文件重绑定、接收者（`self` / `cls`）重绑定、`match` 与 `nonlocal` 捕获、C3 MRO 与不完整多继承保护、`super()` 解析、PageRank 预算、超长行 `line_span_part` 字节边界、`fixed_window` 字节映射、紧预算下合并回退保核心证据，以及图边核验器负例回归。
- **集成测试**（[test_phase3_graph_api.py](../../backend/tests/integration/test_phase3_graph_api.py)）：覆盖 PostgreSQL 图边持久化、25 调用方分页截断、RepoMap 超限钳位、`max_context_chunks` 默认/超限/收紧三态、搜索过滤参数与装饰类声明头上下文构建。
- **实测图边核验**：使用 [verify_phase3_runtime.py](../../infra/verify_phase3_runtime.py)（基于锁定源码 Python AST 与符号表进行三态核验）对 `fastapi/typer` 与 `encode/httpx` 分层抽检 50 条边，结果为 **47 条 `CORRECT` / 0 条 `INCORRECT` / 3 条 `UNVERIFIED`**（已核验样本准确率 47/47 = 100%，静态确认率 47/50 = 94%），3 条无法静态确认的边均位于 `UNIQUE_GLOBAL_HEURISTIC`。1,500 Token 预算下，实际展示文件覆盖率从全局 RepoMap 的 62.50% 提升至个性化 RepoMap 的 96.88%（跨文件 4 题由 50.00% 提升至 87.50%）。完整数据见 [phase3_g2_vs_g3.json](../evaluations/phase3_g2_vs_g3.json)。
