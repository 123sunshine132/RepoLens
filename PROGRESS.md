# RepoLens 项目推进与跨模型交接台账

## 1. 阶段进度总表

| 阶段 | 名称 | 状态 | 最近更新日期 | Git Commit SHA | 阶段导读指南 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Phase 0 | 工程初始化与基础设施 | `ACCEPTED` | 2026-11-15 | `见 git log` | [phase_0_guide.md](docs/walkthroughs/phase_0_guide.md) |
| Phase 1 | 双层存储、可靠任务与解析切分 | `NOT_STARTED` | - | - | - |
| Phase 2 | 混合检索、Reranker 与 20 题早期评测 | `NOT_STARTED` | - | - | - |
| Phase 3 | 作用域 Code Graph、RepoMap 与 Context Builder | `NOT_STARTED` | - | - | - |
| Phase 4 | LangGraph Agent、强校验、SSE 与最小闭环 | `NOT_STARTED` | - | - | - |
| Phase 5 | 完整 Next.js 产品工作台与全栈打磨 | `NOT_STARTED` | - | - | - |
| Phase 6 | Langfuse、100 题评测、G0~G4 消融与交付 | `NOT_STARTED` | - | - | - |

## 2. 已固化的运行与验证命令（接手必看）

- **Docker Compose 配置语法校验**：`docker compose -f infra/docker-compose.yml config -q`
- **Phase 0 容器真实联调与权限隔离一键验收**：`make verify-phase0`（调用 [verify_phase0_runtime.py](infra/verify_phase0_runtime.py)）
- **后端单元测试**：`cd backend && uv run pytest tests/unit -v`
- **后端 Lint 与静态类型检查**：`cd backend && uv run ruff check . && uv run pyright`
- **前端安全审计、类型检查与构建**：`cd frontend && npm audit --audit-level=high && npm run typecheck && npm run build`

## 3. 已锁定的全局实验基准

- **基础设施镜像版本**：`postgres:16-alpine` / `qdrant/qdrant:v1.13.4` / `redis:7-alpine`
- **前端安全基线版本**：`next: 16.4.6` / `react: 19.3.1` / `react-dom: 19.3.1`（`npm audit` 0 漏洞）
- **基准评测仓库 1**：(待 Phase 2 选定并锁定 40 位 Commit SHA)
- **基准评测仓库 2**：(待 Phase 2 选定并锁定 40 位 Commit SHA)

## 4. 最近阶段交接备注（Handoff Notes & Known Issues）

- **Phase 0 已完成实现、Review 修复与真实容器联调**：
  - 权威规格书已归档至 [RepoLens_项目实施规格与分阶段开发计划.md](docs/RepoLens_项目实施规格与分阶段开发计划.md)（v1.3）。
  - **Rootless Docker 已启用**：当前账号 `zqj25` 已通过 `dockerd-rootless-setuptool.sh install` 启用用户级常驻 Rootless Docker（CLI context 为 `rootless`，`systemctl --user status docker.service` 为 `active (running)`）；因本机 `8000` 端口已被其他常驻项目占用，本地未入库的 `.env` 中通过 `BACKEND_HOST_PORT=18000` 映射宿主机端口（默认 [`.env.example`](.env.example) 与 CI 仍保持 `8000`）。
  - **前端安全漏洞修复**：[frontend/package.json](frontend/package.json#L12-L16) 已升级至 `next@16.4.6`、`react@19.3.1`、`react-dom@19.3.1` 并更新 [package-lock.json](frontend/package-lock.json)，`npm audit` 为 **0 漏洞**。
  - **统一异常处理修复**：[exceptions.py](backend/app/core/exceptions.py#L9-L41) 已通过 `_serialize_error_details` 安全序列化 Pydantic `ValueError` 等异常对象，避免 422 参数错误误变为 500，并在 [test_core.py](backend/tests/unit/test_core.py#L31-L86) 补齐回归单测。
  - **生产容器依赖修复**：容器实测发现生产镜像缺少 `celery[redis]` extra 所需的 `packaging` 依赖，已在 [pyproject.toml](backend/pyproject.toml#L18) 修正为 `celery[redis]>=5.4.0` 并更新锁文件 [uv.lock](backend/uv.lock)。
  - **真实 Compose 全栈验收已通过**：执行 `make verify-phase0` 全部 4 步实测通过（① 6 个容器全部健康拉起，`postgres / qdrant / redis / snapshot_storage` 真实探针均为 `ok`，`alembic current` 连通正常，前端 HTTP 200；② Celery `ping.delay().get()` 经 Redis Broker 由 Worker 真实消费返回 `pong`；③ `repo_snapshots` 共享卷验证 `worker(:rw)` 写入成功、`backend(:ro)` 读取成功且写入被 `EROFS` 拦截，Smoke 临时探针文件已自动清理）。
- **下阶段（Phase 1）衔接提醒**：
  - Phase 0 已人工验收通过（`ACCEPTED`），当前暂缓进入 Phase 1，待开发者完成阶段学习并明确授权后再正式开启。
  - Phase 1 的 ORM Models 请统一继承 [base.py](backend/app/db/base.py) 的 `Base`，并在 [env.py](backend/app/db/migrations/env.py) 导入以确保 Alembic 自动发现表结构。
