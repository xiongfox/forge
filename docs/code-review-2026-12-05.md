# forge 代码审查报告（2026-12-05）

> 审查方式：静态审查 + 红线合规抽查 + 全量测试验证。仅列问题与建议，未改动任何代码。

## 一、验证口径（实测）

| 项目 | 结果 |
|---|---|
| 后端 pytest | **2156 passed / 1 skipped**（35.3s，较旧基线 1928 持续增长） |
| 前端 tsc --noEmit | **0 错误** |
| 前端 vitest | **81 files / 589 passed**（较旧基线 78/551 增长） |

## 二、红线合规抽查（12 项全过）

| 红线 | 抽查点 | 结论 |
|---|---|---|
| R8 异步禁直调同步子进程 | runners_verify / review_service / proxy_runtime / stage_orchestrator | ⚠️ 大体合规，**发现 1 处违规**（见 P1-1） |
| R9 密钥 | config/providers.yaml | ✅ 全部 `${ENV}` 或空串，无明文 |
| R14 执行面零直连 DB | forge_agent/ 全目录 | ✅ 无 surrealdb import、无凭据 |
| R17 判据不按阶段 id 硬编码 | verdict_policy | ✅ 策略在 sdlc.yaml（2 处），代码无 id 硬编码 |
| R18 执行器看门狗 | watchdog.py | ✅ wall 1800s + idle 600s |
| R22 仓库判据 | `git rev-parse` 全库检索 | ✅ 仅出现在注释与守卫测试，实现统一走 `is_git_root` |
| R23 容器镜像 md | .dockerignore | ✅ `*.md` + `!config/**/*.md` 白名单，且注释即文档 |
| R25 事务冲突重试 | store/db_core.py `_exec` | ✅ 冲突识别 + 指数退避独立预算 |
| R26 范围声明过滤 | pending_extract.py | ✅ `is_scope_only_item` 在 derive 处丢弃 |
| R16 媒体引用 | webui `<img>` 全库检索 | ✅ 仅 MarkdownView 走 fetch→blob，无裸 src |
| R2 后端 reload | 全库 `reload=` 检索 | ✅ 无命中 |
| R24 阶段级并行 | runners_shell / stage_orchestrator | ✅ 构建校验走 to_thread（360/982 行） |

## 三、问题清单

### P1-1【红线 8 违规】async 内直调同步 git 子进程

- **位置**：`forge/review_service.py:465`（`run_finding_fix`，async generator）
- **现象**：`scope = self._capture(link_mapping, finding_file)` 直调 `capture_scope_diff`（staticmethod，纯同步），内部对每个改动文件串行跑 2~3 条 `subprocess.run`（单条 timeout 60s/120s）。事件循环被阻塞期间，**同进程内所有 SSE 流、HTTP 请求全部停摆**。
- **连带**：`forge/stage_review.py:78` 的覆写入口 `_capture_scope_diff` 走同一接口，同样受阻。
- **建议**：改为 `scope = await asyncio.to_thread(self._capture, link_mapping, finding_file)`；覆写入口若改为 async 需同步调整 `review_service.py:87` 的默认回调包装。

### P1-2【最高优先级】git 仓库 0 提交，12 万行代码无版本控制

- **现象**：`main` 分支无任何 commit，43 个顶层条目全部 untracked。CHANGELOG 已备好开源基建（MIT LICENSE、CI、pyproject），但代码本体没有任何提交保护——误删/磁盘故障不可恢复，开源白名单同步（`workspace_opensource/forge`）也缺乏基线可比对。
- **建议**：立即完成首次 commit。`.gitignore` 已就绪（能挡 data/、.env*、*.log、requirements/、.tmp/），但需先处理 P2-1 的残留文件，避免带进历史。

### P2-1 根目录 33 个运行残留，且部分不在 .gitignore 覆盖范围

- **清单**：`draft*.json` ×13、`c9842a1a__*.json` ×3、`demo01__plan.json`、`probe_file.txt`、`diag_plan_override.py`（根目录副本）、临时目录 `0q_p9qhf` / `y8gi6_gd` / `o2n6_0hw`、`.coverage`、`snap-afterlogin.yaml`（登录页 Playwright 快照）。
- **更正（2026-12-05 落地时核实）**：`draft*.json` / `*__*.json` / `probe_file.txt` / 8 字符随机目录**均已被 .gitignore 覆盖**（审查时只读了文件前 30 行，漏看了后半段）；实际仅缺 `.coverage`，已补。
- **处置（已执行）**：17 个残留文件移入 `.tmp/residue-backup-2026-12-05/`（备份式移动，未删除，可随时恢复）；`.coverage` 加入 .gitignore。

### P2-2 `runners_verify` 的 shell=True 注入面与挂死风险

- **位置**：`forge/runners/runners_verify.py:165`（build）、`:304`（test）
- **现象**：`subprocess.run(cmd, shell=True, cwd=repo_path, ...)`，cmd 从绑定仓库的 package.json / Makefile 等探测拼接。虽在信任边界内（Build 阶段本就允许 CLI 改码），但有两点可收紧：
  1. **无文档化信任边界**：恶意/被污染的绑定仓库可通过构造文件名或脚本内容注入 shell。建议在函数 docstring 显式声明「执行仓库自带命令 = 信任该仓库」，与 sandbox 策略（executor_guard）对齐或声明豁免理由。
  2. **无进程组终止**：BUILD_VERIFY_TIMEOUT 到点后 `subprocess.run` 只杀直接子进程，npm/make 派生的孙进程可能挂死占住 worker。建议参照 watchdog 的 `start_new_session=True` + 杀整组方案，或改用 Popen + 超时后 killpg。

### P3-1 复杂度热点（结构债，非紧急）

| 文件 | 行数 | 建议 |
|---|---|---|
| `webui/src/lib/api.ts` | 2715 | 按资源域拆分（requirement / stage / ledger / media / provider） |
| `webui/src/components/StageCard.tsx` | 1777 | gate 区块、步骤条、产出区可拆子组件 |
| `forge/stage_reflection.py` | 1356 | 提示词组装 / 判定解析 / 落库三段可分 |
| `forge/runners/runners_shell.py` | 1231 | Mixin 已按阶段组合，继续守住薄转发纪律即可 |

### P3-2 ruff 仍为 non-blocking

`ci.yml` 已注明存量未清理、后续收紧。建议定一个截止点（如某次 commit 后转 blocking），避免长期搁置。

## 四、值得保持的亮点

- **测试密度与守卫**：2156 后端用例 + 架构守卫（`test_architecture.py`：分层方向 / shim / MRO 快照）+ 安全守卫（`test_config_security.py`：明文密钥拦截），35s 跑完，反馈成本低。
- **auth 零依赖实现规范**：pbkdf2-sha256 10 万次迭代 + 随机盐 + `hmac.compare_digest` 恒定时间比对（`forge/auth.py`），注释解释了取舍。
- **注释即决策记录**：关键疑难点（is_git_root 的 702 文件实测案例、dockerignore 裸 `*.md` 事故、sandbox-exec 在 macOS 15 的行为）都在代码注释里留了依据，可维护性高。

## 五、建议动作顺序

1. 清理 P2-1 残留 + 补 .gitignore → 首次 git commit（P1-2）
2. 修 P1-1 一行改动（to_thread）+ 补一个「事件循环不被阻塞」的回归断言
3. P2-2 两项收紧（docstring 声明信任边界 + 进程组终止）
4. P3 择机推进
