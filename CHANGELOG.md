# 变更记录

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 与语义化版本。

## [Unreleased]

### Added
- 开源基建：`LICENSE`（MIT）、`pyproject.toml`、`requirements.txt`、`.env.example`。
- 容器化：`Dockerfile`、`webui/Dockerfile` + `nginx.conf`（SSE 反代）、`docker-compose.yml` 骨架。
- CI：`.github/workflows/ci.yml`（pytest + 前端构建 + 非阻塞 ruff）。
- 文档：`CONTRIBUTING.md`、`SECURITY.md`、`CHANGELOG.md`、`scripts/legacy/README.md`。
- `FORGE_PROXY_URL` 环境变量：可覆盖后端默认 LLM 代理地址（缺省行为不变）。

### Changed
- 一次性脚本（`migrate_*` / `verify_*`）归档到 `scripts/legacy/`，工程根恢复整洁。
- `run_forge.py` 增加 `main()`，支持 `forge` console script 入口（行为不变）。

### Removed
- 清理 18 个 4 字节随机临时文件与 `final_draft.json`（已取消 git 跟踪）。

## [0.2.0] - 2026-10

### Added
- 六阶段确认门管道、stale 传导、多代码库绑定。
- 跨系统交互契约台账（方向/证据铁律、三级归并、悬空过滤）。
- 章节契约门禁（research/plan/design/review/test）。
- 决策确认后反思局部重验。
- 需求状态跨系统聚合修复（已确认或有草稿 = 进行中）。
