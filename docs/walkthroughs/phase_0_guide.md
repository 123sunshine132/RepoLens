# Phase 0 走查与面试通关指南

## 1. 15 分钟核心代码导读路线（抓 20% 关键逻辑）

- **必读核心片段 1**：[health.py](../../backend/app/api/v1/health.py#L76-L101)（`get_health` 函数）
  - **作用与输入输出**：对外暴露 `GET /api/v1/health`，并发探测四大核心基础设施（PostgreSQL、Qdrant、Redis、共享快照存储目录），返回结构化 `HealthResponse`。
  - **重点关注哪几行逻辑**：`L80-L85` 使用 `asyncio.gather` 并发执行四项异步检查（避免串行超时叠加）；`L92-L94` 当任一核心依赖异常时显式将 HTTP 状态码置为 `503 Service Unavailable`，方便 Docker/K8s 探针与前端准确识别降级状态。
- **必读核心片段 2**：[logging.py](../../backend/app/core/logging.py#L10-L18)（`_redact_sensitive_values` 处理器）与 [exceptions.py](../../backend/app/core/exceptions.py#L9-L86)（`_serialize_error_details` 与 `register_exception_handlers`）
  - **作用与输入输出**：在日志序列化前自动擦除密钥类字段，并将所有异常统一收口为 `{"error": {"code", "message", "details"}}` 信封。
  - **重点关注哪几行逻辑**：[exceptions.py](../../backend/app/core/exceptions.py#L9-L13) 使用 `jsonable_encoder(..., custom_encoder={BaseException: str})` 安全转换 Pydantic 自定义校验器在 `ctx` 中携带的 `ValueError` 对象（防止 422 参数校验错误因 JSON 序列化异常变成 500）；[exceptions.py](../../backend/app/core/exceptions.py#L78-L86) 兜底未知异常时固定返回通用提示，严禁把内部堆栈或数据库连接串暴露给前端。
- **必读核心片段 3**：[docker-compose.yml](../../infra/docker-compose.yml#L63-L96)（`backend` 与 `worker` 的卷挂载权限差异）与 [verify_phase0_runtime.py](../../infra/verify_phase0_runtime.py#L168-L199)（真实权限边界验收脚本）
  - **重点关注**：`backend` 挂载 `repo_snapshots:/data/repos:ro`（只读），而 `worker` 挂载 `:rw`（读写）。
- **可跳过的样板文件**：[layout.tsx](../../frontend/src/app/layout.tsx)、[postcss.config.mjs](../../frontend/postcss.config.mjs)、[script.py.mako](../../backend/app/db/migrations/script.py.mako) 属于常规框架配置，无需逐行精读。

## 2. 真实运行链路快照（Trace Snapshot）

在 Phase 0 实测验收中，通过 `make verify-phase0`（[verify_phase0_runtime.py](../../infra/verify_phase0_runtime.py)）拉起全部 6 个真实 Docker 容器并执行端到端探测：
- **真实容器全绿健康输出（HTTP 200）**：
  ```json
  {
    "status": "ok",
    "version": "0.1.0",
    "environment": "development",
    "components": {
      "postgres": { "status": "ok", "detail": null },
      "qdrant": { "status": "ok", "detail": null },
      "redis": { "status": "ok", "detail": null },
      "snapshot_storage": { "status": "ok", "detail": null }
    }
  }
  ```
- **Celery 真实队列往返与共享卷权限边界输出**：
  ```text
  [PASS] Celery Redis 队列往返验证通过：celery_task_id=ed908877-ec3c-4c76-9253-90f4d20fe210 result=pong
  [PASS] 共享快照卷权限隔离验证通过：worker_write_ok=True backend_read_ok=True backend_write_blocked=True
  Smoke 临时文件已清理：/data/repos/.phase0_smoke_probe.txt
  ```
- **依赖故障降级单测输出（HTTP 503，见 [test_health.py](../../backend/tests/unit/test_health.py)）**：当 PostgreSQL 连接拒绝时，返回 `"status": "degraded"` 且 `"postgres": {"status": "error", "detail": "ConnectionRefusedError"}`，仅返回异常类名而不泄漏连接串与密码。

## 3. 本阶段“三问卡片”（Why / Boundary / Failure）

- **Why（核心设计取舍）**：为什么 `backend` 容器对共享源码快照卷挂载 `:ro`（只读），而不是让 API 和 Worker 都拥有读写权限？
  - **答**：贯彻最小权限原则（配置见 [docker-compose.yml](../../infra/docker-compose.yml#L63-L96)）。源码快照仅在离线索引阶段由 Celery Worker 受控检出并过滤（移除 `.git/` 和敏感文件），在线问答与文件预览服务只读消费快照，从操作系统挂载层面杜绝在线链路意外修改或写入用户仓库目录。
- **Boundary（能力边界与已知天花板）**：
  - 当前 `Health` 检查只校验快照目录是否存在且可读，未检查磁盘剩余空间配额；单机 Docker Compose 共享本地卷模式适用于单节点部署，若未来横向扩展多台 Worker 机器需将 `repo_snapshots` 替换为对象存储（如 S3/MinIO）或网络共享文件系统（NFS）。
- **Failure（异常与容错闭环）**：
  - 如果直接把外部依赖检查写成串行请求，当某个服务网络黑洞超时时会拖慢整个探针；因此 [health.py](../../backend/app/api/v1/health.py#L29-L73) 为每个探针设置独立短超时（3s）并用 `asyncio.gather` 并发执行，捕获异常转为结构化错误字段。

## 4. 面试官递进追问自测题（合上代码开口练）

1. **为什么在架构初始化阶段就刻意把 FastAPI API 服务和 Celery Worker 拆成两个进程，并且共享一个只读/读写分离的卷？**
2. **在后端日志和异常处理设计上，你们是如何防止远程 LLM / Embedding 的 API Key 或数据库密码泄漏到日志或前端响应里的？**
3. **健康检查接口 `/api/v1/health` 为什么在部分组件失败时返回 HTTP 503 而不是统一返回 200 OK？如果检查某项依赖时发生超时，会阻塞其他依赖的检查吗？**

<details>
<summary>参考回答要点（先自己口述一遍，再展开核对）</summary>

1. **进程与权限拆分**：Git 克隆、Tree-sitter 全仓 AST 解析和批量向量化属于 CPU/IO 密集的长耗时任务，放在异步 Celery Worker 中避免阻塞 FastAPI 主事件循环；同时通过 Docker Volume 的 `worker (:rw)` 与 `backend (:ro)` 分离，确保在线服务只能读取不可变源码快照，无法被利用来篡改磁盘文件。
2. **密钥与异常防泄漏**：一方面在 `structlog` 处理器链中注册了正则脱敏钩子 `_redact_sensitive_values`，自动把 `api_key / secret / token / password` 替换为 `***REDACTED***`；另一方面通过 `register_exception_handlers` 统一异常信封，未知 500 异常仅返回固定文案，健康检查也只暴露异常类名（如 `ConnectionRefusedError`）而非完整堆栈或带密码的连接串。
3. **503 状态码与并发探测**：返回 503 可以让容器编排器（Docker/K8s）或网关探针直接通过 HTTP 状态码判断实例未就绪；同时 `get_health` 使用 `asyncio.gather` 并发调用四个探针且各自设置 3 秒超时，单个组件超时不会串行累加阻塞其他检查。

</details>
