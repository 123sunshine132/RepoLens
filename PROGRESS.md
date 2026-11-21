# RepoLens 项目推进与跨模型交接台账

## 1. 阶段进度总表

| 阶段 | 名称 | 状态 | 最近更新日期 | Git Commit SHA | 阶段导读指南 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Phase 0 | 工程初始化与基础设施 | `ACCEPTED` | 2026-11-15 | `见 git log` | [phase_0_guide.md](docs/walkthroughs/phase_0_guide.md) |
| Phase 1 | 双层存储、可靠任务与解析切分 | `ACCEPTED` | 2026-11-15 | `见 git log` | [phase_1_guide.md](docs/walkthroughs/phase_1_guide.md) |
| Phase 2 | 混合检索、Reranker 与 20 题早期评测 | `ACCEPTED` | 2026-11-21 | `见 git log` | [phase_2_guide.md](docs/walkthroughs/phase_2_guide.md) |
| Phase 3 | 作用域 Code Graph、RepoMap 与 Context Builder | `NOT_STARTED` | - | - | - |
| Phase 4 | LangGraph Agent、强校验、SSE 与最小闭环 | `NOT_STARTED` | - | - | - |
| Phase 5 | 完整 Next.js 产品工作台与全栈打磨 | `NOT_STARTED` | - | - | - |
| Phase 6 | Langfuse、100 题评测、G0~G4 消融与交付 | `NOT_STARTED` | - | - | - |

## 2. 已固化的运行与验证命令（接手必看）

- **Phase 2 真实检索基线**：`make verify-phase2`（[运行脚本](infra/verify_phase2_runtime.py#L275)）
- **Docker Compose 配置语法校验**：`docker compose -f infra/docker-compose.yml config -q`
- **Phase 1 真实导入验收**：`make verify-phase1`（[验收脚本](infra/verify_phase1_runtime.py)）
- **Phase 0 容器真实联调与权限隔离一键验收**：`make verify-phase0`（调用 [verify_phase0_runtime.py](infra/verify_phase0_runtime.py)）
- **后端单元测试**：`cd backend && uv run pytest tests/unit -v`
- **后端 Lint 与静态类型检查**：`cd backend && uv run ruff check . && uv run pyright`
- **前端安全审计、类型检查与构建**：`cd frontend && npm audit --audit-level=high && npm run typecheck && npm run build`

## 3. 已锁定的全局实验基准

- **基础设施镜像版本**：`postgres:16-alpine` / `qdrant/qdrant:v1.13.4` / `redis:7-alpine`
- **前端安全基线版本**：`next: 16.4.6` / `react: 19.3.1` / `react-dom: 19.3.1`（`npm audit` 0 漏洞）
- **基准评测仓库 1**：Typer `38cbb1f4784f116cfc77c0fff7ecd3cad8aa2275`
- **基准评测仓库 2**：HTTPX `26d48e0634e6ee9cdc0533996db289ce4b430177`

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
- **Phase 1 至 Phase 2 的接续记录**：
  - Phase 1 已人工验收通过（`ACCEPTED`）。开发者已授权在独立 WSL 工作副本实施 Phase 2。
  - Phase 2 用 VECTOR_ONLY 任务复用 PARSED 的源码快照和 PostgreSQL 切片。Embeddings 和 BM25 写入后，最终事务检查精确点数并提交 READY。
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


- **Phase 2 实测与送审（2026-11-20）**
  - 在 Ubuntu WSL 2 的 `~/projects/repolens` 基于 `3baf6048d3ea2ba0b4f5885c3e68b6ad8b16bc42` 实施。Compose 项目为 `repolens-phase2`，后端端口为 `18000`，依赖安装使用用户级 `uv`。全栈回归使用临时依赖镜像源，正式工作副本保留原构建配置。
  - Phase 0、Phase 1 原版真实回归通过，Phase 2 镜像也通过 `make verify-phase1`。Ruff 通过，Pyright 0 errors，后端 51 项测试通过。Alembic `80b39ecc972d` 为首部修订，`alembic check` 无漂移。
  - MarkupSafe 的旧 PARSED 构建真实续接至 READY，维持同一构建 ID。新增任务和完整构建均通过验收。默认混合搜索实测召回 30/30 条、融合 20 条、精排 10 条，返回源文件、符号与精确行段。最终镜像复核通过。 [混合检索手册](docs/handbook/02_hybrid_retrieval_and_indexing.md) · [走查指南](docs/walkthroughs/phase_2_guide.md)
  - 百炼 `text-embedding-v4` 为 1024 维，批量 10。百炼 `qwen3-rerank` 使用完整的 `/compatible-api/v1/reranks`，取前 10。Typer `38cbb1f4784f116cfc77c0fff7ecd3cad8aa2275`、HTTPX `26d48e0634e6ee9cdc0533996db289ce4b430177` 各实测 10 题。四个评估构建保留既有线上指针。
  - 精确点数为 Typer 固定窗口 703、AST 2391，HTTPX 固定窗口 206、AST 1380。均与各构建的 PostgreSQL 切片数一致。16 道可答题汇总如下。4 道无答案题单独记录。 [锁定题集](docs/evaluations/phase2_questions.json)

| 组别 | File Recall@10 | Symbol Recall@10 | Span Recall@10 | MRR@10 |
| --- | ---: | ---: | ---: | ---: |
| G0 固定窗口 Dense | 87.50% | 81.25% | 81.25% | 0.221 |
| G1 AST Dense | 93.75% | 79.17% | 79.17% | 0.579 |
| G2 AST 混合 + 精排 | 100.00% | 93.75% | 93.75% | 0.865 |


- **Phase 2 工作区迁移（2026-11-20）**
  - D 盘原仓库是唯一开发工作区。Ubuntu WSL 2 从 /mnt/d/1研究生/D实习准备/A_search_agent 进入同一仓库。保留原 Git 历史、本地 README 和 practice 内容。 [工作区规则](AGENTS.md#L9)
  - 从 D 盘完成 uv 锁定同步和后端回归。Ruff、Pyright、Alembic 一致性检查及 51 项测试均通过。Phase 0 运行检查与 Phase 1 真实导入通过。
  - Compose 项目 repolens-phase2 从 D 盘配置启动，复用 PostgreSQL、Qdrant、Redis 和源码快照四个数据卷。四个已有评估构建均为 READY，精确向量点数未变。
  - 在已有 HTTPX AST 构建执行一次真实混合搜索，首条证据为 httpx/_client.py 的 BaseClient._redirect_method 第 494–515 行。20 题报告校验值一致，Phase 2 继续等待人工验收。


- **Phase 2 Review 修复与真实复测（2026-11-20）**
  - 继续在 D 盘唯一工作区实施。取消按仓库、版本、构建三个锁的顺序进行，将所有活动任务一并取消，巡检保留取消状态。写入每个向量批次时更新进度，Worker 失去租约后立即尝试清理半成品。新建点补齐过滤字段，旧构建沿用已保存的分词版本。 [取消](backend/app/api/v1/repositories.py#L220) · [巡检](backend/worker/maintenance.py#L31) · [进度与 Payload](backend/app/indexing/vectors.py#L22-L115)
  - 检索内核抽离至服务层，四项 Top-K 读取环境配置，HTTP 继续返回各路排名。Provider 增加远程重试、批量切分、响应校验及 Chat 流式温度。新 BM25 语料长度遵循 FastEmbed 的实际过滤规则，分词版本为 `repolens_identifiers_v2`。 [检索服务](backend/app/retrieval/hybrid.py#L86) · [远程请求](backend/app/providers/remote.py#L66) · [词元统计](backend/app/providers/sparse.py#L39)
  - 在 `repolens-phase2` 上用百炼 `text-embedding-v4`（1024 维，批量 10）及 `qwen3-rerank` 实测。检索配置为 Dense 30、BM25 30、RRF 20、Top-N 10。四个 v2 评估构建均为 `READY`，精确点数为 Typer 固定窗口 703、AST 2391，HTTPX 固定窗口 206、AST 1380。两个版本的服务指针均保持原值。用旧 HTTPX v1 构建验证真实混合查询成功。 [评测调度](infra/verify_phase2_runtime.py#L177) · [最新实测报告](docs/evaluations/phase2_baseline.json)
  - 20 题完成 G0/G1/G2 三路对照。以下指标汇总 16 道可答题，4 道无答案题的候选保留在报告内。 [题集](docs/evaluations/phase2_questions.json) · [检索手册](docs/handbook/02_hybrid_retrieval_and_indexing.md) · [走查指南](docs/walkthroughs/phase_2_guide.md)
  - WSL 独立库回归 85 项全部通过，Pyright 0 错误，Alembic 无迁移漂移，Git 差异检查通过。前端、后端、Worker 和巡检镜像均已重建，`make verify-phase1` 与 `make verify-phase2` 均通过。根目录原样运行 Ruff 在 `practice/Tree-sitter` 发现 4 处既有问题，排除练习目录后的工程检查与后端 Ruff 均通过。Phase 2 继续等待人工验收。 [单元回归](backend/tests/unit/test_phase2_retrieval.py#L92) · [集成回归](backend/tests/integration/test_source_api.py#L257)

| 组别 | File Recall@10 | Symbol Recall@10 | Span Recall@10 | MRR@10 |
| --- | ---: | ---: | ---: | ---: |
| G0 固定窗口 Dense | 87.50% | 81.25% | 81.25% | 0.221007 |
| G1 AST Dense | 93.75% | 79.17% | 79.17% | 0.579241 |
| G2 AST 混合 + 精排 | 100.00% | 93.75% | 93.75% | 0.864583 |
