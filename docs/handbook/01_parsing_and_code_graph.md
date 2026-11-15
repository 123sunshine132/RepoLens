# 01. 源码解析与结构化切分

## 1. 输入与模块边界

[checkout](../../backend/app/ingestion/github_loader.py#L170-L209) 将公共 GitHub 的完整 Commit SHA 检出至临时目录，校验 HEAD、删除 `.git/`、过滤后原子发布。Git 使用参数列表、禁用交互和钩子；不执行目标仓库代码。过滤器 [selected_files](../../backend/app/ingestion/github_loader.py#L112-L158) 遵循忽略规则，移除不支持文件、敏感目录、二进制及符号链接，施加仓库、文件数和单文件限制。快照发布后扫描只读。

[module_name](../../backend/app/ingestion/github_loader.py#L212-L218) 支持仓库根与标准 src 布局：`src/pkg/client.py → pkg.client`、`pkg/__init__.py → pkg`。任意自定义包目录映射、namespace package 搜索路径及跨文件重导出消歧不属于本阶段。

## 2. Tree-sitter 符号抽取

[parse](../../backend/app/parser/python_parser.py#L24-L99) 输入 UTF-8 字节和相对路径，输出符号列表、解析状态与错误摘要。提取 module、class、function、method 及嵌套定义；父符号用列表索引连接，在 [run](../../backend/app/indexing/pipeline.py#L18-L155) 转换为 UUID 外键。装饰器属于符号范围，签名来自 declaration 到 body 的字节区间。Docstring 保存原始字符串表达式，不执行求值。

行号为1-based闭区间，字节为 UTF-8 起止偏移；节点终点落在下一行第0列时，闭区间结束行回退。Tree-sitter 出现局部错误时保留能恢复的符号并标记 PARTIAL_ERROR；错误摘要限制长度。

## 3. 三级切分与证据映射

[chunk_source](../../backend/app/indexing/chunker.py#L58-L223) 负责函数、方法、类概览、模块概览和 Markdown。类/模块概览仅拼接实际展示的声明、导入和全局表达式；省略的函数体绝不出现在 source_spans 中。方法的所属类签名放入受限结构头。

默认最终 search_text 上限1200 Tokens，结构头预留200，正文1000，逻辑行重叠预算100。所有计数采用版本化 `cl100k_base_v1`，是项目统一预算口径，不能声称与 Qwen 模型原生分词完全一致。词表随镜像打包并由 tiktoken 校验哈希，记录见 [README.md](../../backend/assets/README.md)。

1. 完整函数能放入正文预算时保持原样；否则按完整 AST 顶层语句分组为 function_part。
2. 单条语句超限时按原始物理代码行滑窗生成 statement_part，避免重新格式化源码导致行号漂移。
3. 单行仍超限时按 UTF-8 字符边界选择满足 Token 预算的窗口，生成 line_span_part；metadata 记录行内起止字节。明显的纯字面量物理行只保留最多4片并标记 is_truncated_literal，完整文件仍可按快照读取。

最终 search_text 再执行硬断言。source_spans 为实际显示的连续原文行区间；单行局部窗口还必须结合 metadata 字节范围解释，不能把局部内容当成该行全部证据。后续引用校验必须保留这一限制。

## 4. 持久化与后续阶段

[models.py](../../backend/app/db/models.py) 分离 files、symbols、code_chunks；每份证据都绑定 build_id，切片 UUID 将作为阶段2 Qdrant Point ID。阶段1切片只落 PG，构建 PARSED，不创建虚假向量。

符号关系、作用域消歧、一层 __init__ 重导出、PageRank 与 Context Builder 均在阶段3实现。本阶段只建关系表，不输出猜测图边或排名。

## 5. 阅读与验证

单元用例 [test_ingestion_parsing.py](../../backend/tests/unit/test_ingestion_parsing.py) 覆盖装饰器、Unicode 字节、嵌套符号、部分语法错误、src 包根、概览空洞、三级超长切分、最终 Token 上限及字面量截断。端到端持久化及源码接口见 [test_source_api.py](../../backend/tests/integration/test_source_api.py)。
