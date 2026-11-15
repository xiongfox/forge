# 安全策略

## 报告漏洞

请**不要**通过公开 issue 披露安全问题。将细节发送至维护者邮箱（在仓库主页配置），
或使用 GitHub 的私密漏洞报告（Security → Report a vulnerability）。我们会在确认后
尽快回复并给出修复计划。

## 支持版本

| 版本 | 支持 |
|---|---|
| 0.2.x | ✅ |

## 安全模型与已知边界

forge 定位为**内网/本机产研工作台**，默认配置面向可信环境：

- **认证**：`forge/auth.py` 使用 PBKDF2-SHA256（10 万次迭代）+ 随机盐 + 恒定时间比对；
  会话令牌为 `secrets.token_urlsafe(32)`，存 `sessions` 表，可注销。
- **密钥**：供应商密钥通过 `.env` 的 `FORGE_LLM_KEY` 注入，仓库只保留 `${VAR}` 占位；
  `.env` 已被 `.gitignore` 排除。**切勿**把密钥写入 `providers.yaml` 字面量或提交历史。
- **上传/路径**：附件与记录 id 经过 `safe_rid` / 文件名白名单校验，防注入与路径穿越。
- **人在回路**：阶段产出需人工确认后才解锁下游；驳回可回退。
- **LLM 网关**：默认经本地 LiteLLM 代理，且代理以**开放模式**运行（不做自身授权，无 `master_key`），
  仅适用于本机 / 内网可信边界；**切勿**将代理直接暴露到公网。如需公网访问，应单独部署带鉴权的
  LiteLLM 实例，并关闭 `allow_client_side_credentials`。
- **默认凭据**：首次启动若 `users` 表为空，会用环境变量 `FORGE_ADMIN_USER` / `FORGE_ADMIN_PASSWORD`
  （默认 `admin` / `admin123`）种子一个管理员；SurrealDB 默认 `root` / `root`。两者均为公开弱口令，
  暴露到不可信网络前**必须**通过环境变量改为强口令（见下方加固清单第 1 条）。未改时服务端每次启动都会告警。

## 部署到不可信网络的加固清单

1. 将 LiteLLM 代理始终置于本机 / 内网可信边界（默认开放模式、无 `master_key`，不得直接暴露到公网）；
   如确需公网访问，单独部署带鉴权的 LiteLLM 实例并关闭其 `allow_client_side_credentials`；
   通过 `FORGE_ADMIN_PASSWORD` / `SURREAL_PASS` 将默认 `admin123` / `root` 弱口令改为强口令。
2. 登录接口已内置**单 worker 进程内**失败限流与锁定（键为「用户名|客户端IP」，窗口内超限即拒）。
   多 worker / 多实例部署时各进程独立计数，需在反向代理层补充分布式限流。
3. 使用 HTTPS 终止（反向代理），限制 CORS 来源。
4. 轮换 `FORGE_LLM_KEY`，最小权限授予上游网关。
5. 定期备份 `data/`（SurrealDB）并限制文件权限。
