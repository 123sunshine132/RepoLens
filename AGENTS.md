# RepoLens Multi-Agent Execution Guide

1. **权威规格来源**：本项目唯一权威设计基线为 `docs/RepoLens_项目实施规格与分阶段开发计划.md`（v1.3）。
2. **强制先读台账**：任何模型（GPT/Codex、Gemini、Claude）开始工作前，**必须先读取根目录 `PROGRESS.md`**，确认当前阶段、前置阶段是否已 `ACCEPTED` 以及交接备注（Handoff Notes）。
3. **阶段门禁**：每次严格只执行一个阶段。上一阶段未标记为 `ACCEPTED` 且未获开发者授权前，严禁擅自开启下一阶段；不得提前实现后续阶段业务功能。
4. **测试与质量红线**：修改代码后必须实测运行 `ruff`、`pyright`、`pytest`（前端阶段含 `typecheck` 与 `next build`），严禁删测试、降断言或塞入假数据。
5. **阶段收尾动作**：每阶段完成时必须同步更新 `PROGRESS.md`（置为 `WAITING_HUMAN_REVIEW`）、更新对应 `docs/handbook/00~04_*.md`、并按规格第 14.4 节四板块模板生成 `docs/walkthroughs/phase_X_guide.md`，然后停机等待人工 Review。
6. **文档超链接规范**：编写 `docs/handbook/`、`docs/walkthroughs/`、`PROGRESS.md`、`README.md` 等供阅读的 Markdown 文档时，所有引用的仓库文件或代码位置**必须使用标准相对路径 Markdown 超链接**，涉及具体函数或逻辑片段时精确到行号（例如 `[health.py](../../backend/app/api/v1/health.py#L69-L90)`），禁止只写纯文本路径。
7. **工作区规则**：RepoLens 唯一开发工作区为 D:\1研究生\D实习准备\A_search_agent。在 WSL 中从 /mnt/d/1研究生/D实习准备/A_search_agent 进入同一仓库。所有源码、测试、文档和项目配置的修改，以及 Git 操作，都以该仓库为准。开始任务前先核对仓库根目录。WSL 继续用作开发和测试环境，~/projects/repolens 仅作为本次迁移来源，后续不再用它开发。
