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
