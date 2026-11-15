# RepoLens 项目推进与跨模型交接台账

## 1. 阶段进度总表

| 阶段 | 名称 | 状态 | 最近更新日期 | Git Commit SHA | 阶段导读指南 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Phase 0 | 工程初始化与基础设施 | `ACCEPTED` | 2026-11-15 | `见 git log` | [phase_0_guide.md](docs/walkthroughs/phase_0_guide.md) |
| Phase 1 | 双层存储、可靠任务与解析切分 | `ACCEPTED` | 2026-11-15 | `见 git log` | [phase_1_guide.md](docs/walkthroughs/phase_1_guide.md) |
| Phase 2 | 混合检索、Reranker 与 20 题早期评测 | `NOT_STARTED` | - | - | - |
| Phase 3 | 作用域 Code Graph、RepoMap 与 Context Builder | `NOT_STARTED` | - | - | - |
| Phase 4 | LangGraph Agent、强校验、SSE 与最小闭环 | `NOT_STARTED` | - | - | - |
| Phase 5 | 完整 Next.js 产品工作台与全栈打磨 | `NOT_STARTED` | - | - | - |
| Phase 6 | Langfuse、100 题评测、G0~G4 消融与交付 | `NOT_STARTED` | - | - | - |

## 2. 已固化的运行与验证命令（接手必看）

- **Docker Compose 配置语法校验**：`docker compose -f infra/docker-compose.yml config -q`
- **Phase 1 真实导入验收**：`make verify-phase1`（[验收脚本](infra/verify_phase1_runtime.py)）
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
  - Phase 0 已人工验收通过（`ACCEPTED`）；开发者已授权并完成 Phase 1 实施，现等待人工 Review。
  - Phase 1 的 ORM Models 请统一继承 [base.py](backend/app/db/base.py) 的 `Base`，并在 [env.py](backend/app/db/migrations/env.py) 导入以确保 Alembic 自动发现表结构。

- **Phase 1 完成与验收（2026-11-15）**：
  - 实现全部11张核心表与迁移、GitHub URL/ref/SHA 导入、不可变过滤快照、任务 CAS/心跳/补偿/取消/删除、Tree-sitter 符号及三级切分、源码与仓库管理接口。核心模块见 [models.py](backend/app/db/models.py)、[pipeline.py](backend/app/indexing/pipeline.py)、[lifecycle.py](backend/app/indexing/lifecycle.py)、[chunker.py](backend/app/indexing/chunker.py)。
  - 已确认阶段边界：解析任务 SUCCESS、构建 PARSED，不激活 active_build_id；正式 READY 仍须真实 Qdrant 点数与 PG 一致。EVALUATION 永不激活。规格已同步修订，详见 [阶段1导读](docs/walkthroughs/phase_1_guide.md)。
  - 独立巡检进程每15秒运行，10秒 Worker 心跳；源码卷保持 Backend 只读。Qdrant 客户端固定为1.13.3，与服务端1.13.4兼容。镜像按锁文件安装依赖并自带哈希校验的分词词表。
  - 最终测试：独立 repolens_phase1_test 数据库下 `pytest tests/unit tests/integration -q` 为 **36 passed**；Ruff 全通过、Pyright **0 errors**、`git diff --check` 通过。仅有依赖 TestClient 的弃用提示，不影响结果。
  - Alembic 在独立测试库完成 `upgrade head → downgrade base → upgrade head`，`alembic check` 无结构漂移。测试入口见 [Makefile](Makefile) 和 [CI](.github/workflows/ci.yml)。
  - `make verify-phase0` 与 `make verify-phase1` 最终实测全部通过；MarkupSafe Commit `4e111271b1494995708a9e878a10829b5e10c7ba` 真实处理16个文件、128个符号，SOURCE 预览、重复导入复用及评估隔离均通过，测试仓库与快照自动清理。验收脚本见 [verify_phase1_runtime.py](infra/verify_phase1_runtime.py)。此仓库仅用于 Smoke，不作为阶段2评测基准锁定。
  - 阅读 [生命周期手册](docs/handbook/00_architecture_and_lifecycle.md)、[解析手册](docs/handbook/01_parsing_and_code_graph.md) 和 [Phase 1 走查指南](docs/walkthroughs/phase_1_guide.md)。代码仍在工作区，未自动提交或推送。
- **Phase 2 接续提醒**：
  - Phase 1 已人工验收通过（`ACCEPTED`），当前暂缓进入 Phase 2，待开发者完成阶段学习并明确授权后再正式开启。
  - 可复用 PARSED 的源码快照和 PG 切片；为向量化接续创建新任务时，需扩展对应抢占入口（目前解析任务只抢占 PENDING 构建），不要重新执行解析管线。真实写入 embedding_model/dim、sparse_config 和 corpus_avg_len 后，使用现有最终事务提交 READY。
  - 当前静态 RepoMap 不含 PageRank；关系表、对话表仅建 Schema。UTF-8 字节窗口需保留局部行字节元数据，后续引用校验不能把局部窗口当作完整行。
  - 宿主机后端端口仍为18000；独立测试库保留空表供复测，常驻服务继续使用 repolens 数据库。

- **Phase 1 Review 修复（2026-11-15）**：
  - [验收脚本](infra/verify_phase1_runtime.py) 按 __file__ 加载共用工具；[根目录类型检查配置](pyrightconfig.json) 与 [CI](.github/workflows/ci.yml) 覆盖 backend 和 infra，根目录检查 0 errors。
  - [pipeline.py](backend/app/indexing/pipeline.py) 按文件批量 INSERT 符号，预分配 UUID 并维持父先子后顺序；文件进度/心跳合入同一落库事务，保留文件记录 flush 和四表锁围栏。增强嵌套符号父子关系测试，36项回归通过。
  - 大仓库下的锁竞争仍是待测性能边界，详见 [生命周期手册](docs/handbook/00_architecture_and_lifecycle.md)；不声称未经测量的吞吐提升。项目外 /tmp 目录加载验收脚本正常；重建服务并待后端健康后真实 Smoke 再次通过（16文件、128符号），测试数据自动清理。阶段仍为 WAITING_HUMAN_REVIEW，代码未提交或推送。

- **第二轮 Review：显式源码来源错误语义**：
  - [resolve_source](backend/app/api/v1/repositories.py) 对显式传入但不属于当前仓库或不存在的版本返回404 NOT_FOUND，覆盖跨仓库 build_id；未指定来源且无活跃版本仍为409 SOURCE_SELECTION_REQUIRED。隔离约束与正常读取数据流不变。
  - [接口测试](backend/tests/integration/test_source_api.py) 新增三种错误来源 × 三个入口的9项参数化用例，同时断言409语义保留。完整回归 **45 passed**，Ruff通过，根目录完整Pyright **0 errors**，git diff --check通过。
  - [生命周期手册](docs/handbook/00_architecture_and_lifecycle.md) 与 [阶段导读](docs/walkthroughs/phase_1_guide.md) 已同步；保持 WAITING_HUMAN_REVIEW，不提交或推送。
