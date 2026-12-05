# scripts/legacy

历史一次性脚本。**不属于运行时**，仅为保留可追溯的迁移/验证能力而归档。

| 脚本 | 用途 | 备注 |
|---|---|---|
| `migrate_secrets_to_env.py` | 把 `providers.yaml` 的明文密钥迁移到 `.env` + `${FORGE_LLM_KEY}` 插值 | 一次性；已完成迁移后无需再跑 |
| `migrate_separate_confirmed.py` | 把「已确认事项」从待确认章节分离并回填 | 一次性；依赖 SurrealDB |
| `verify_attachments.py` | 附件上传/落盘路径的冒烟验证 | 需要运行中的后端 |
| `verify_p0_injection.py` | `safe_rid` 注入回归 + CRUD 功能回归 | 会写入 `zz_*` 临时数据并清理 |
| `verify_split.py` | 阶段产出按代码库拆分的验证 | 依赖 SurrealDB |

**运行方式**（脚本已自行把工程根加入 `sys.path`，可在任意目录执行）：

```bash
python scripts/legacy/verify_p0_injection.py
```

> 这些脚本是开发期产物，不保证与最新数据模型持续兼容；新功能请写进 `tests/`。
