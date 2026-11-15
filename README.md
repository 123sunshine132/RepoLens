# RepoLens — Structure-Aware Codebase RAG Agent

面向 GitHub Python 代码仓库的结构感知 RAG Agent：结合 Tree-sitter AST 结构化切分、按构建隔离的 Dense + Sparse BM25 混合检索、作用域感知代码关系图（Code Graph & PageRank RepoMap）以及基于 LangGraph 的多步证据检索与强绑定引用校验。

## 文档导航

- **实施规格基线（v1.3）**：[实施规格](docs/RepoLens_项目实施规格与分阶段开发计划.md)
- **项目推进与交接台账**：[PROGRESS.md](PROGRESS.md)
- **系统设计手册（面试复习）**：[系统设计手册](docs/handbook/)
- **分阶段代码导读指南**：[阶段导读](docs/walkthroughs/)

## 快速启动（Docker Compose）

1. 复制环境变量模板：
   ```bash
   cp .env.example .env
   ```
2. 启动基础设施与前后端服务：
   ```bash
   docker compose -f infra/docker-compose.yml up -d --build
   ```
3. 验证服务健康状态：
   - Backend Health API: `http://localhost:8000/api/v1/health`
   - FastAPI Swagger Docs: `http://localhost:8000/docs`
   - Frontend Dashboard: `http://localhost:3000`

## 本地开发与测试

- **Backend**（`uv` + Python 3.12）：
  ```bash
  cd backend
  uv sync --extra dev
  uv run pytest tests/unit
  uv run ruff check .
  uv run pyright
  ```
- **Frontend**（Next.js App Router + TypeScript）：
  ```bash
  cd frontend
  npm install
  npm run typecheck
  npm run build
  ```


## Phase 1 后端使用

导读见 [Phase 1 指南](docs/walkthroughs/phase_1_guide.md)，契约与限制见 [生命周期手册](docs/handbook/00_architecture_and_lifecycle.md) 和 [解析手册](docs/handbook/01_parsing_and_code_graph.md)。

`POST /api/v1/repositories` 输入 `git_url`、可选 `ref` 与 `force_reindex`，返回 repository_id/version_id/build_id/job_id。轮询 `GET /api/v1/index-jobs/{job_id}`，SUCCESS + PARSED 表示解析完成，尚未向量化。源码树、文件和静态 RepoMap 必须显式传入 build_id 或 version_id；版本选择只用于源码，静态符号映射需显式 build_id。

重新构建：`POST /api/v1/repositories/{repo_id}/versions/{version_id}/reindex`，可传 purpose=SERVING/EVALUATION。取消：`POST /api/v1/repositories/{repo_id}/builds/{build_id}/cancel`。删除返回202，由独立 maintenance 进程完成外部清理。

真实公共仓库验收：`make verify-phase1`，脚本 [verify_phase1_runtime.py](infra/verify_phase1_runtime.py) 自动使用环境端口并清理自身仓库；要求 MarkupSafe 尚未导入。可用 PHASE1_API_URL 覆盖地址。

集成测试先创建独立 PostgreSQL 数据库，例如 repolens_phase1_test；设置 DATABASE_URL 指向该库后运行 `make backend-integration`。禁止让常驻维护服务使用测试库。CI 自动准备 PG/Qdrant 并运行迁移、单元与集成测试。分词词表已随镜像打包，首次宿主机测试可设置 `TIKTOKEN_CACHE_DIR=assets/tiktoken`。
