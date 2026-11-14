# RepoLens — Structure-Aware Codebase RAG Agent

面向 GitHub Python 代码仓库的结构感知 RAG Agent：结合 Tree-sitter AST 结构化切分、按构建隔离的 Dense + Sparse BM25 混合检索、作用域感知代码关系图（Code Graph & PageRank RepoMap）以及基于 LangGraph 的多步证据检索与强绑定引用校验。

## 文档导航

- **实施规格基线（v1.3）**：`docs/RepoLens_项目实施规格与分阶段开发计划.md`
- **项目推进与交接台账**：`PROGRESS.md`
- **系统设计手册（面试复习）**：`docs/handbook/`
- **分阶段代码导读指南**：`docs/walkthroughs/`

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
