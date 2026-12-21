# 00. 系统架构与数据生命周期

本文档描述当前仓库实现的整体服务拓扑、双层版本隔离模型、异步索引任务可靠性设计以及只读源码访问边界。

## 1. 整体服务拓扑

RepoLens 采用前后端分离与异步索引 Worker 架构（容器编排见 [docker-compose.yml](../../infra/docker-compose.yml)）：

- **FastAPI Backend**（[main.py](../../backend/app/main.py)）：对外提供 `/api/v1/*` REST 接口（健康检查、仓库与构建生命周期、源码只读浏览、混合检索、符号与关系查询、PageRank RepoMap）；共享源码快照卷 `repo_snapshots` 以 **只读（`:ro`）** 挂载，从文件系统权限层面防止在线请求篡改快照。
- **Celery Worker**（[celery_app.py](../../backend/worker/celery_app.py)、[tasks.py](../../backend/worker/tasks.py)）：承担 Git 浅检出、Tree-sitter AST 解析、代码切分、跨文件关系抽取、Embedding / BM25 编码与 Qdrant 写入；对 `repo_snapshots` 持有读写（`:rw`）权限，检出过滤后立即删除 `.git/`。
- **Maintenance 巡检进程**（[maintenance.py](../../backend/worker/maintenance.py)）：复用后端镜像的独立常驻进程，每 15 秒执行一次补偿派发、失联任务回收与延迟外部资源清理，通过 PostgreSQL 会话 advisory lock 保证单实例运行。
- **Next.js Frontend**（[page.tsx](../../frontend/src/app/page.tsx)）：当前提供后端与基础设施健康状态看板（调用 `GET /api/v1/health`）；仓库导入、索引查询、检索与代码浏览均通过 FastAPI REST API 或 Swagger（`/docs`）完成。
- **PostgreSQL 16**：仓库、源码版本、构建元数据、文件、符号、切片与关系图的唯一权威存储（Source of Truth）。
- **Qdrant**：仅存储按索引构建隔离的稠密 + 稀疏向量集合，不作为元数据权威源。
- **Redis 7**：承担 Celery Broker 与 Result Backend。

## 2. 配置、日志脱敏与统一异常

- **配置管理**（[config.py](../../backend/app/core/config.py)）：基于 Pydantic v2 `BaseSettings` 从环境变量读取配置，通过 `get_settings()` 提供缓存单例。
- **结构化脱敏日志**（[logging.py](../../backend/app/core/logging.py)）：使用 `structlog` 输出 JSON 日志，处理器 `_redact_sensitive_values` 自动将 `api_key`、`secret`、`token`、`password` 等敏感字段替换为 `***REDACTED***`。
- **统一错误信封**（[exceptions.py](../../backend/app/core/exceptions.py)）：所有 `AppError`、Pydantic 参数校验失败（422）、`HTTPException` 及未捕获异常（500）统一返回 `{"error": {"code", "message", "details"}}`；`_serialize_error_details` 将 Pydantic 校验上下文中的异常对象安全序列化为字符串，避免 422 误变为 500，未知异常屏蔽内部堆栈。
- **并发健康探针**（[health.py](../../backend/app/api/v1/health.py)）：`get_health` 通过 `asyncio.gather` 并发探测 PostgreSQL、Qdrant、Redis 与快照存储目录可读性；任一依赖异常时返回 HTTP `503` 与 `status: "degraded"`，错误详情仅暴露异常类名。

## 3. 双层版本隔离与构建生命周期

全部 11 张核心表定义在 [models.py](../../backend/app/db/models.py)，通过 Alembic 迁移管理（见 `backend/app/db/migrations/`）。

- **源码快照层（`repository_versions`）**：以 `(repository_id, commit_sha)` 唯一标识一次不可变的源码检出；快照就绪后落盘目录不再修改，可被多次构建复用。
- **索引构建层（`index_builds`）**：绑定某个 `version_id`，记录递增构建号 `build_no`、用途 `purpose`（`SERVING` / `EVALUATION`）、`parser_version`、`chunk_strategy`（`ast` / `fixed`）、专属 `qdrant_collection`、模型名称与维度，以及 `sparse_config`。

任务与构建状态流转（见 [repositories.py](../../backend/app/api/v1/repositories.py) 与 [pipeline.py](../../backend/app/indexing/pipeline.py)）：

1. **默认完整导入（`parse_only=false`）**：创建 `FULL` 任务，依次完成克隆/过滤、AST 解析与关系抽取、切分、Embedding/BM25 编码与 Qdrant 写入，精确点数校验通过后进入 `READY`（任务 `SUCCESS`）。
2. **仅解析导入（`parse_only=true`）**：创建 `PARSE_ONLY` 任务，仅落库文件、符号、切片与关系边后停在 `PARSED`（任务 `SUCCESS`），不激活 `active_build_id`，也不允许向量检索。
3. **断点续接（`VECTOR_ONLY`）**：再次对同一 Commit 发起默认导入时，已有 `PARSED` 服务构建保留原 `build_id`，创建 `VECTOR_ONLY` 任务直接读取 PostgreSQL 切片完成向量化并推进至 `READY`。并发续接共享同一活动任务（由 `uq_active_index_job_per_build` 部分唯一索引保障）。
4. **重复导入与重建**：`POST /api/v1/repositories` 在 `force_reindex=false` 时复用已有的 `PENDING / BUILDING / PARSED / READY` 服务构建（返回 `reused: true`，已有活动或完成任务时直接返回对应 `job_id` 或空值）。`POST /api/v1/repositories/{repo_id}/versions/{version_id}/reindex` 用于新建构建（支持 `purpose: "EVALUATION"` 与 `chunk_strategy: "fixed"`，其中固定窗口仅允许用于 `EVALUATION` 构建）。

## 4. 并发锁、围栏保护与乱序激活防护

状态变更集中收口在 [lifecycle.py](../../backend/app/indexing/lifecycle.py) 与 [maintenance.py](../../backend/worker/maintenance.py)：

- **统一加锁顺序**：`locked_job` 始终按 `repository -> version -> build -> job` 顺序获取行锁（`FOR UPDATE`），避免不同操作交叉加锁引发死锁。
- **幂等抢占**：`claim` 在行锁内执行带 `WHERE status='QUEUED'` 条件的 `UPDATE ... RETURNING`，仅允许一个 Worker 成功抢占并校验构建状态与期望任务类型匹配。
- **进度、心跳与围栏**：`run` 在阶段切换及文件处理过程中更新进度，并维持周期性心跳；每次写入证据、发布快照及写入向量批次前均经 `assert_active` 核对仓库状态、构建状态、任务状态和 `worker_id`。
- **精确点数校验与提交前竞态保护**：`_finish` 提交 `READY` 前真实查询 Qdrant `count(exact=True)`，确认非空且与 PostgreSQL `code_chunks` 行数完全一致，否则整笔事务回滚；若删除、取消或心跳超时发生在校验与提交之间，事务直接被围栏拒绝（`Fenced`），由 `finish` 或巡检清理专属 Collection。
- **乱序完成与评测隔离**：`SERVING` 构建仅在 `version.active_build_id` 为空或当前活跃构建的 `build_no` 更小时才切换指针，较旧构建晚完成仍可成为 `READY` 但不会覆盖新活跃构建。`EVALUATION` 构建可显式传入 `build_id` 检索，**永不修改 `active_build_id`**。相关竞态边界由 [test_lifecycle.py](../../backend/tests/integration/test_lifecycle.py) 中的 `test_out_of_order_serving_and_evaluation`、`test_delete_between_check_and_commit_rolls_back` 和 `test_vector_count_mismatch_rolls_back` 覆盖。
- **派发补偿与失联回收**：`recovery_action` 区分“未成功入队”（按 `30 * 2^dispatch_attempts` 秒退避，最多 3 次）和“已入队但繁忙未消费”（每 300 秒补投一次，不受派发失败上限影响，3600 秒才判定排队超时）；Worker 心跳超过 600 秒未更新时先标记任务与构建 `FAILED`，再清理 Collection。

## 5. 删除语义与只读源码访问

- **异步删除围栏**：`DELETE /api/v1/repositories/{repo_id}` 先提交仓库 `DELETING` 状态并取消活动任务，返回 `202`；快照发布同样受仓库行锁保护，防止已删除仓库被旧 Worker 重建目录。`cleanup_repository` 随后幂等清理 Qdrant Collection、快照目录与数据库级联记录；外部存储暂不可用时保持 `DELETING`，下轮巡检继续重试。
- **显式来源校验**：`tree`、`files/content`、`repo-map` 与符号关系接口共用 `resolve_source`（[repositories.py](../../backend/app/api/v1/repositories.py)）。显式传入不存在或跨仓库的 `build_id` / `version_id` 返回 `404 NOT_FOUND`；未指定来源且该仓库无活跃构建时返回 `409 SOURCE_SELECTION_REQUIRED`。文件路径经过 `safe_path`（[github_loader.py](../../backend/app/ingestion/github_loader.py)）防止目录逃逸与符号链接读取。相关用例见 [test_source_api.py](../../backend/tests/integration/test_source_api.py)。

## 6. 写入取舍与已知边界

- 解析阶段按文件批量插入符号（预分配 UUID 并保持父先子后顺序），并将文件完成后的进度、心跳与证据写入合入同一事务，避免逐符号 flush。
- 为保持删除围栏和心跳一致，目前仍保留按文件加四表锁的协议。千文件级大仓库下可能产生锁竞争，当前未做该规模的吞吐基准，后续优化应先测量锁等待与往返耗时再调整批处理策略。
- 当前仅支持公共 GitHub 仓库的 UTF-8 Python / Markdown 文件；非 UTF-8 文件登记为 `FAILED` 并保留原快照，不伪造解析结果。
- 集成测试必须使用独立的测试数据库（通过 `DATABASE_URL` 指向），避免常驻 `maintenance` 进程消费故障测试产生的队列记录。真实部署与权限隔离冒烟脚本为 [verify_phase0_runtime.py](../../infra/verify_phase0_runtime.py) 与 [verify_phase1_runtime.py](../../infra/verify_phase1_runtime.py)。
