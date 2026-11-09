# 贡献指南

感谢参与 forge。本文说明本地开发、测试与提交约定。

## 环境要求

- Python ≥ 3.10（CI 用 3.11）
- Node.js 22（见 `webui/.nvmrc`）
- SurrealDB（可选：无 DB 时后端自动降级到本地文件 `data/stage_states/`）

## 本地运行

```bash
# 后端
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # 填入 FORGE_LLM_KEY 等
python run_forge.py         # :8011

# 前端
cd webui && npm ci && npm run dev   # :5173
```

或使用容器：`docker compose up --build`（见 README §4.1）。

## 测试

```bash
pytest -q                  # 全量
pytest tests/test_ledger_direction.py -q
```

- 测试默认使用内存桩（`tests/conftest.py` 的 `MemoryStore`），**不需要**真实 SurrealDB。
- 新增逻辑请补充对应单测；涉及状态机/门禁的改动必须附带回归用例。

## 代码结构

| 目录 | 职责 |
|---|---|
| `forge/api/` | FastAPI 路由（按域拆分：requirements / stages / confirm / review / ledger / providers / users） |
| `forge/stage_*.py` | 阶段编排、产出、门禁、台账、反思（Mixin 组合进 `StageOrchestrator`） |
| `forge/llm_client.py` | 多供应商 OpenAI 兼容流式调用 |
| `config/*.yaml` | 阶段定义、角色系统提示词、供应商注册表 |
| `webui/src/` | React + Vite 三栏看板 |

## 提交约定

- 提交信息使用 `<type>(<scope>): <subject>`（如 `fix(confirm): 章节门禁误判`）。
- 一个 PR 只做一件事；高风险重构（如拆模块）请单独 PR，并保证 CI 绿。
- 不要提交 `.env`、日志、`data/` 运行时数据或本地草稿。

## 开源合规

- 新增第三方代码/技能时，必须在 PR 中说明来源与许可证，并在 `NOTICE`（如有）登记。
- 不要在代码或测试里写真实密钥；测试用占位值。
