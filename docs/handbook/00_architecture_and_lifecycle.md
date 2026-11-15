# 00. 系统架构与数据生命周期手册

> 本文档随项目阶段持续演进，作为 RepoLens 全局架构、数据生命周期与可靠性设计的权威参考。

## 1. 整体服务拓扑

RepoLens 采用前后端分离 + 异步索引 Worker 架构（容器编排见 [docker-compose.yml](../../infra/docker-compose.yml)），各组件职责边界如下：

- **Next.js Frontend ([frontend/](../../frontend/src/app/page.tsx))**：App Router + TypeScript，负责仓库管理面板、文件树/RepoMap 浏览、SSE 流式问答与源码高亮查看。
- **FastAPI Backend ([main.py](../../backend/app/main.py))**：
  - 统一对外暴露 `/api/v1/*` REST 与 SSE 接口；
  - 挂载共享源码快照卷 `repo_snapshots` 为 **只读（`:ro`）**，从物理权限上保证在线问答绝不篡改快照。
- **Celery Worker ([celery_app.py](../../backend/worker/celery_app.py))**：
  - 负责重型异步任务（Git 浅检出、Tree-sitter 解析、Chunking、Embedding/BM25 编码与 Qdrant 写入）；
  - 挂载 `repo_snapshots` 为读写（`:rw`），检出并过滤后立即移除 `.git/`。
- **PostgreSQL 16**：所有结构化元数据、代码图边与已完成对话消息的唯一权威存储（Source of Truth）。
- **Qdrant**：仅负责按构建版本隔离的稠密 + 稀疏向量检索，不作为元数据权威源。
- **Redis 7**：同时承担 Celery Broker/Backend 与在线会话并发互斥锁（`session_lock:{session_id}`）。

## 2. 配置、日志与统一异常规范（Phase 0 已落地）

- **配置管理**（[config.py](../../backend/app/core/config.py)）：基于 Pydantic v2 `BaseSettings` 从环境变量加载配置，并通过 `@lru_cache` 提供全局单例 `get_settings()`。
- **日志脱敏**（[logging.py](../../backend/app/core/logging.py)）：使用 `structlog` 输出 JSON 结构化日志，处理器 `_redact_sensitive_values` 自动识别并脱敏 `api_key / secret / token / password` 字段为 `***REDACTED***`，防止密钥泄漏进日志。
- **统一错误信封**（[exceptions.py](../../backend/app/core/exceptions.py#L9-L86)）：所有 `AppError`、Pydantic 参数校验失败（422）、`HTTPException` 及未捕获异常（500）均统一返回 `{"error": {"code": ..., "message": ..., "details": ...}}`；通过 `_serialize_error_details` 将 Pydantic `ctx` 中可能携带的 `ValueError` 等异常对象安全转为字符串，避免参数错误因序列化失败退化为 500，同时对未知异常屏蔽内部堆栈。
- **健康探针**（[health.py](../../backend/app/api/v1/health.py#L76-L101)）：`GET /api/v1/health` 通过 `asyncio.gather` 并发探测 PostgreSQL (`SELECT 1`)、Qdrant (`/healthz`)、Redis (`PING`) 与共享快照目录可读性；任一依赖不可用时返回 HTTP `503` 与 `status: "degraded"`。


## 3. Phase 1 当前已落地的数据生命周期

全部11张核心表见 [models.py](../../backend/app/db/models.py)。源码版本以 `(repository_id, commit_sha)` 唯一；每次索引构建独立记录用途、配置与 Collection 名。创建任务与分配递增构建号均在仓库、版本行锁保护下完成；模型注册与实际 Alembic 迁移已验证往返和一致性。

开发者确认新增 `PARSED`：阶段1真实链路为 `PENDING → BUILDING → PARSED`，解析任务为 `QUEUED → RUNNING → SUCCESS`。`PARSED` 只表示 PG 文件、符号、切片产物已落库；绝不修改 `active_build_id`，不代表可以检索。未来向量化接续仍需创建新任务并接入阶段2管线。关系表和对话表仅建 Schema，尚无阶段3/4业务行为。

### 事务、抢占与最终提交

- [locked_job](../../backend/app/indexing/lifecycle.py#L21-L41) 统一按仓库、版本、构建、任务顺序加行锁；[claim](../../backend/app/indexing/lifecycle.py#L54-L68) 再执行 `WHERE status='QUEUED'` 的条件 UPDATE 并检查返回主键。重复消息和已取消任务不会重复处理。
- [run](../../backend/app/indexing/pipeline.py#L18-L155) 在阶段切换、每个文件前后更新进度，另有10秒独立心跳覆盖克隆等长操作。每次证据写入及快照原子发布前重新检查 Worker 身份、任务状态和删除围栏。
- [_finish](../../backend/app/indexing/lifecycle.py#L90-L129) 在相同锁协议下提交终态。正式 READY 分支真实请求 Qdrant 精确点数，并与 PG 切片数量匹配；不接受调用方传入的“校验通过”标志。评估构建不激活；SERVING 仅允许较大构建号替换活跃构建。该分支由真实存储测试覆盖，阶段1实际导入只走 PARSED。
- [finish](../../backend/app/indexing/lifecycle.py#L195-L214) 捕获已失效构建的最终提交并清理其专属 Collection；外部清理失败交由巡检重试。

### 派发与恢复

[recovery_action](../../backend/app/indexing/lifecycle.py#L142-L164) 将未入队补偿与正常排队分开：未成功入队按 `30 * 2^dispatch_attempts` 秒退避，最多3次；成功入队的任务仅在300秒未消费时补投，不受派发失败次数上限影响，3600秒后才算排队超时。Worker 心跳600秒未更新时，先提交任务与构建 FAILED，之后才清理 Collection。

[tick](../../backend/worker/maintenance.py#L71-L110) 是每15秒运行的独立进程，复用后端镜像；PG 会话 advisory lock 保证同一时刻只有一个巡检实例。Broker 不可用时巡检仍可运行。外部清理失败保留状态，下轮幂等重试。部署见 [docker-compose.yml](../../infra/docker-compose.yml)。

### 删除与只读浏览

[repositories.py](../../backend/app/api/v1/repositories.py) 的删除请求先提交 DELETING 和取消围栏，返回202；[cleanup_repository](../../backend/worker/maintenance.py#L53-L68) 清理 Collection、快照，最后级联删除 PG 数据。快照发布同样受仓库行锁保护，防止删除后旧 Worker 重建源码目录。Backend 仍只读挂载快照；Worker 和维护进程可写。

源码浏览支持 `version_id`、`build_id`；默认只选择已有活跃构建的版本。阶段1没有活跃构建，必须显式选择来源。文件读取经 [safe_path](../../backend/app/ingestion/github_loader.py#L103-L109) 校验，构建与版本归属必须一致。静态 RepoMap 分页输出文件、符号层级；PageRank 属于阶段3。

## 4. 验证与当前边界

真实故障与事务测试见 [test_lifecycle.py](../../backend/tests/integration/test_lifecycle.py)，并发导入和源码接口测试见 [test_source_api.py](../../backend/tests/integration/test_source_api.py)；真实公共仓库验收入口为 [verify_phase1_runtime.py](../../infra/verify_phase1_runtime.py)。测试库应使用独立 DATABASE_URL，避免常驻巡检消费故障测试中的队列记录。

当前不构建向量、不提供检索或聊天。源码仅支持 Python/Markdown、UTF-8；非 UTF-8 文件登记 FAILED 并保留原始快照，不伪造解析结果。仓库大小检查包括检出前 Git 对象体积和过滤时文件总量，并非网络传输层的硬配额。删除是最终一致的，外部存储不可用时保持 DELETING 并重试。


## 5. Phase 1 Review 修订

[解析流水线](../../backend/app/indexing/pipeline.py) 在文件记录落库后，使用预分配 UUID、父节点先于子节点的顺序批量插入符号，避免逐符号 flush。文件完成后的 processed_files、progress、heartbeat_at 与证据落库在同一事务提交，减少一次四表锁事务。数据模型、解析输出及取消围栏均不变；嵌套定义父子外键由 [集成测试](../../backend/tests/integration/test_source_api.py) 验证。

保留每文件写入和独立心跳的统一锁顺序。千文件规模下可能出现锁竞争，当前没有该规模的耗时或吞吐基准，不能量化宣称加速。后续应先测数据库往返数、锁等待及总耗时，再决定是否批处理文件或调整心跳锁；不可绕过删除和超时围栏。

[根目录 Pyright 配置](../../pyrightconfig.json) 和 [CI](../../.github/workflows/ci.yml) 现同时覆盖 backend 与 infra。[阶段1验收脚本](../../infra/verify_phase1_runtime.py) 按自身文件位置加载阶段0共用工具，不依赖当前工作目录或临时 sys.path 修改。


### 显式源码选择的错误语义（第二轮 Review）

[resolve_source](../../backend/app/api/v1/repositories.py) 在仓库归属约束下查找版本。显式 build_id 指向其他仓库，或显式 version_id 不存在/属于其他仓库时，返回404 NOT_FOUND；只有未显式指定来源且没有活跃版本时返回409 SOURCE_SELECTION_REQUIRED。tree、files/content、repo-map 共用此逻辑，均在读取快照前拒绝跨仓库请求。[接口集成测试](../../backend/tests/integration/test_source_api.py) 参数化覆盖三种错误来源及三个入口，同时断言原有未选择来源的409保持不变。
