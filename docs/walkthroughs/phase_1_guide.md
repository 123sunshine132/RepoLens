# Phase 1 走查与面试通关指南

## 1. 15 分钟核心代码导读路线（抓 20% 关键逻辑）

- **前5分钟：[locked_job](../../backend/app/indexing/lifecycle.py#L21-L41)、[claim](../../backend/app/indexing/lifecycle.py#L54-L68) 与 [_finish](../../backend/app/indexing/lifecycle.py#L90-L129)**。理解输入 job_id/worker_id，如何在统一锁顺序下抢占、检查资格并提交状态；重点看 READY 验证、EVALUATION 和 build_no 条件。
- **中间5分钟：[run](../../backend/app/indexing/pipeline.py#L18-L155) 与 [checkout](../../backend/app/ingestion/github_loader.py#L170-L209)**。追踪 URL/SHA 如何成为不可变快照，再成为 build_id 绑定的文件、符号和切片；重点看 publish 回调、落库前围栏和 PARSED 终态。
- **最后5分钟：[parse](../../backend/app/parser/python_parser.py#L24-L99) 与 [chunk_source](../../backend/app/indexing/chunker.py#L58-L223)**。理解装饰器起点、UTF-8 字节与行号、AST 到单行的三级兜底，以及 source_spans 如何表达概览中的空洞。
- **可跳过的样板文件**：[models.py](../../backend/app/db/models.py) 中普通映射字段、[repositories.py](../../backend/app/api/v1/repositories.py) 中列表和响应转换；需要核对契约时再读。

## 2. 真实运行链路快照（Trace Snapshot）

实测命令：`python3 infra/verify_phase1_runtime.py`，脚本为 [verify_phase1_runtime.py](../../infra/verify_phase1_runtime.py)。

真实输入：公共仓库 `https://github.com/pallets/markupsafe`，解析 Commit `4e111271b1494995708a9e878a10829b5e10c7ba`。

第一轮真实运行标识：repository `76eefd46-222b-4863-ad49-bf804e0bcf48`，version `c16a9956-2fd7-4b22-bb28-1b7606bb1fc1`，build `6878f9e4-918d-4952-ba79-cbdeed92a858`，job `e65f10f2-8818-453d-bd6c-cc32cb84b95a`。这些是已自动清理的验收数据，不是可持续查询的演示记录。

数据流：规范化 URL → 完整 SHA → QUEUED 任务 → RUNNING/Worker 归属 → 过滤后的共享快照 → 16个 files → 128个 symbols → 受 Token 限制的 code_chunks → SUCCESS/PARSED。

实测源码树包含16个文件，`bench.py` 前10行可预览；同 SHA 重复导入复用 build；EVALUATION 重建同样完成为 PARSED；active_build_id 始终为空。删除请求后巡检自动清理测试仓库。

## 3. 本阶段“三问卡片”（Why / Boundary / Failure）

第二轮 Review 明确 [源码选择](../../backend/app/api/v1/repositories.py) 的状态码语义：显式指定但不属于当前仓库或不存在的来源返回404 NOT_FOUND；未指定来源且没有活跃构建才返回409 SOURCE_SELECTION_REQUIRED。数据流和仓库隔离边界不变。

Review 后，[pipeline.py](../../backend/app/indexing/pipeline.py) 将逐符号 flush 改为父先子后的批量 INSERT，并将文件完成进度/心跳合入写库事务。四表锁及独立心跳保留；大仓库锁竞争仍需真实基准验证，不以猜测修改围栏协议。[根目录类型检查配置](../../pyrightconfig.json) 已覆盖 infra，避免只检查 backend 漏掉验收脚本导入问题。

- **Why**：源码版本为什么与索引构建分离？同一 Commit 的快照可复用，解析器/模型升级只增加新 build，旧证据不会被覆盖。阶段1新增 PARSED 避免把“解析完成”误称为“检索可用”。代码依据为 [models.py](../../backend/app/db/models.py) 与 [_finish](../../backend/app/indexing/lifecycle.py#L90-L129)。
- **Boundary**：当前是 Python/Markdown 索引准备阶段；不支持私有仓库、自定义 Python 包搜索路径、语义类型推断或图关系解析。Token 计数使用固定预算编码器；单行窗口需要字节元数据，不能把片段扩展成整行证据。依据为 [parse](../../backend/app/parser/python_parser.py#L24-L99) 与 [chunk_source](../../backend/app/indexing/chunker.py#L58-L223)。
- **Failure**：Broker 不可用由 [recovery_action](../../backend/app/indexing/lifecycle.py#L142-L164) 分离补偿；繁忙排队不因重投次数误杀。Worker 失联先剥夺资格，再清理；删除先围栏、后外部清理。最终提交再次检查资格，真实向量点数不符时整笔事务回滚。依据为 [tick](../../backend/worker/maintenance.py#L71-L110)、[cleanup_repository](../../backend/worker/maintenance.py#L53-L68)、[finish](../../backend/app/indexing/lifecycle.py#L195-L214)。

## 4. 面试官递进追问自测题（合上代码开口练）

1. 为什么“已经入队但未消费”和“尚未成功入队”不能共用重试失败上限？
2. 同一任务被两个 Worker 收到时，谁能处理？抢占前后崩溃分别如何恢复？
3. 旧构建晚完成、评估构建完成、删除恰好发生在最终提交前，分别如何处理？
4. 为什么概览只有 start_line/end_line 不够？超长单行又为什么需要字节范围？
5. 为什么阶段1成功后没有 active_build_id？阶段2应如何接续而不重新克隆源码？

<details>
<summary>参考回答要点（先口述，再展开）</summary>

1. enqueued_at 区分派发失败和正常等待；前者有限退避，后者低频同 job_id 补投及独立长超时。
2. 统一行锁顺序加条件 UPDATE 只允许一个身份转 RUNNING；抢占前通过补投恢复，抢占后通过心跳超时 FAILED，避免僵尸重新激活。
3. build_no 单调激活；EVALUATION 只就绪不激活；仓库/版本锁和最终任务身份检查保证 TOCTOU 回滚。
4. 外包范围含未展示方法体空洞；source_spans 只记录实际展示行，单行片段还需 UTF-8 字节边界。
5. PARSED 尚无真实向量。阶段2为已有 PARSED 构建新建向量任务，扩展相应抢占入口并读取 PG 切片；经真实建库、点数和模型配置校验后才能提交 READY。

</details>
