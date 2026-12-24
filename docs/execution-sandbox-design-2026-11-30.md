# forge 执行层沙箱设计（2026-11-30，方案稿 · 未实施）

> 本文是基于现有代码事实的设计方案，不含已落地改动。所有「现状」结论都可在标注的文件行处复核。
> 姊妹文档：`control-execution-split-plan-2026-11-19.md`（控制面 / 执行面拆分）、
> `critical-architecture-review-2026-11-21.md`。

---

## 0. 一句话结论

forge 需要的不是「一个沙箱」，而是**按「用途 × 生效执行模式」派生的四层边界**。容器只承担其中两层（资源、网络），
而且它**不能替代**最关键的那一层（写盘边界）。因此设计顺序必须是
**目录 → 能力 → 容器 → 留痕**，反过来做（先上容器）会得到「看起来隔离了，实际仍能改原件」的假安全。

---

## 1. 要防的四类事故（都有代码证据，不是假想威胁）

| # | 事故 | 现有证据 | 后果 |
|---|---|---|---|
| A | 模型改坏真实仓库 | `review_service.py:416` 取真实 `local_path` → `:437` symlink 直通原件 → `:447` 工具集含无限制 `Bash` | 一次前端点击即可在原件上执行任意 shell；事后只报 `scope_ok`，不回滚 |
| B | 执行模型写的脚本 | `runners_verify.py:159`（build）/`:298`（test）`subprocess.run(cmd, shell=True, cwd=repo_path)`，命令由仓库里的 `package.json` / `Makefile` 探测 | 构建阶段写出恶意 / 崩溃脚本，验证阶段就会执行它，且不经 `build_guard_kwargs`、不在执行器进程组内 |
| C | 失控进程 / 无限出网 | `executor_guard.py` 的 `RLIMIT_*` 默认关（`FORGE_EXEC_GUARD` 未设），macOS Seatbelt 实测不可用 | 死循环 / 内存暴涨拖垮整机；无出网限制时工作区代码可被上传 |
| D | 隔离状态不可查 | `runners_shell.py:267-270` 降级只发 SSE `notice`；`build_sandbox._save_manifest` 不写 `skipped` | 刷新页面即丢失「这次其实没隔离」的事实，与项目「降级必须可见」相冲突 |

设计目标因此是四句话：**改不到原件、跑不了任意脚本、失控有上限、降级可查证**。

---

## 2. 六个决定性事实（这些事实决定设计形状）

1. **唯一执行点是 `forge_agent`。** 无论 self 还是 shell，阶段都在节点进程内由 `StageOrchestrator` 驱动
   （`forge_agent/runner.py:166`、`:430`）。→ 容器化目标是**节点进程**，不是控制面。
2. **执行模式是动态解析的，任何阶段都可能是 shell。** `execution_mode` 不是阶段固有能力，而是
   `effective_mode()` 的结果：**调用参数 > 需求覆盖 > 阶段定义 > 默认（`kind: claude_code` → shell）**
   （`prompts_service.py:181-213`）；验收侧还有独立的四层链路 `effective_reviewer()`
   （需求 `reviewer_*` > 阶段 `acceptance_llm` > 全局 `reflection_reviewer` > 跟随执行方案，`:215-328`）。
   默认配置里只有 `build` 是 shell，但阶段模板与需求都可以把 research/design 改成 shell——
   此时它们**真的有子进程、真的拿到只读工具**（`_prepare_readonly_workspace` 存在就是为此）。
   → **能力不能按阶段 id 查表**，必须按「本次生效的模式 + 阶段声明的用途」派生；否则方案本身就违反了
   「编排判据不得依赖具体阶段 id」和「阶段可自定义」这两条既有设计。
3. **执行器是第三方 CLI。** `cli_executors.py` 定义 5 个：`claude`/`codebuddy`/`trae`/`dsh` + 自研。
   其中 `codebuddy` 的安装提示指向 macOS 应用内部路径（`:346-348`）——**容器内不可用**，这个事实必须写进方案而不是绕过。
4. **执行面零直连 DB。** `forge_agent/` 不持凭据，读=快照下发、写=outbox 上行（`test_execution_plane_no_db.py` 守护）。
   → 容器只需出网两处：**控制面** 与 **LLM 网关**（+ 抓取），不需要数据库网络。
5. **目录可确定性。** 需求锁保证同需求串行，所以 `(需求, 阶段, 子阶段, 系统)` 能唯一确定一个目录。
   这是「一个卷 + 需求维度」可行的前提；反之若允许并发同需求，就必须回到随机目录。
6. **长任务与容器生命周期要对齐。** wall 1800s / idle 600s（`watchdog.py`）。
   → 容器必须**常驻**且支持 drain；若按任务起容器，冷启动 + CLI 登录态代价会直接吃掉首字延迟。

---

## 3. 总体设计：四层 + 一条主线

```
L4 留痕    sandbox 态落库 · 越界对比 · apply 审计           ← 隔离必须可查
L3 容器    一个节点一个容器：cgroup 限额 · 网络出口 · 常驻   ← 只解决「资源 + 网络」
L2 能力    用途×模式 → 读/写/网/工具（唯一派生，可覆盖但只收紧）  ← 核心，不可外包给部署
L1 目录    一个工作区根 + 需求维度子目录（容器内外同构）      ← 隔离的骨架
主线：真实仓库只能由 apply 一个动作写入
```

主线是整套设计里唯一不可协商的约束：**任何阶段的任何工具都不直接持有真实仓库的写句柄**。

---

## 4. L1 工作区层：一个根，需求维度

新增 `forge/workspace.py`（约 120 行），作为**所有可写路径的唯一来源**：

```
FORGE_WORKSPACE_ROOT（默认 <tmp>/forge_ws；容器内 /workspace）
└── requirements/<req_slug>/
    ├── build/<cb>/      git worktree 构建副本（确认后合入）
    ├── ws/<cb|all>/     统一工作区（symlink + CLAUDE.md）
    ├── ro/<cb|all>/     doc 阶段只读视图（进场清空）
    ├── scratch/<stage>_<role>_<cb>/   执行器子阶段 scratch
    ├── tmp/             patch / last-message 等临时文件
    └── home/            可选：CLI 的 HOME（默认关）
```

改造点（现有六处全部走 `tempfile.gettempdir()`）：

| 现位置 | 现状 | 改为 |
|---|---|---|
| `build_sandbox.py:41` | `SANDBOX_ROOT = <tmp>/forge_sandbox` | `workspace.requirement_dir(req, "build")` |
| `runners_workspace.py:27` | `<tmp>/forge_workspace_<req>_<cb>` | `requirement_dir(req, "ws", cb)` |
| `runners_workspace.py` 只读区 | `mkdtemp(prefix="forge_ro_")` | `reset_dir(requirement_dir(req, "ro", cb))` |
| `common.py:166` | `mkdtemp(prefix="forge_shell_...")` | `requirement_dir(req, "scratch", ...)`（需加 `requirement_id` 参数） |
| `runners_shell.py` doc 分支 | `mkdtemp` / `mkstemp` | `requirement_dir(req, "tmp")` |
| `stage_reflection.py` review scratch | `mkdtemp` | `requirement_dir(req, "scratch", "reflect")` |

必须同时处理的三个副作用：

1. **随机 → 确定性**：同 key 每次派生同一路径，进场先清空。依据是需求锁串行；代价是 SIGKILL 残留会被
   下次清掉而非绕过（如实记录，不假装能恢复 —— 与硬约束「运行态只收敛不续跑」一致）。
2. **slug 防穿越**：`req_slug` 只允许 `[A-Za-z0-9._-]`，且派生结果必须 `resolve()` 后仍在根内。
3. **旧副本不迁移**：`data/build_sandboxes/*.json` 里记的是旧 `/var/folders/...` 路径，升级后 apply 会报「副本不存在」。
   → 方案默认「接受丢副本、重跑构建」，迁移脚本列为可选。

---

## 5. L2 能力层：由「用途 × 生效模式」派生（本方案的核心）

**问题有两层，第二层更严重。**

第一层是表达分散：`agents.yaml` 的 `allowed_tools`、`cli_executors.py` 的 `readonly_tools`、
`review_service.py:447` 写死的工具列表——同一件事三处表达，最危险的那处（采纳修复）谁都没管。

第二层是**阶段不是固定角色**。`effective_mode()` 允许调用参数 / 需求覆盖 / 阶段模板把任意阶段切成 shell
（`prompts_service.py:181-213`），验收侧还有独立的 `effective_reviewer()` 四层链路（`:215-328`）。
因此「research 一定没有工具」「build 一定写副本」都不是不变量。**任何按阶段 id 写死权限的设计，
都会在用户改一次执行模式之后静默失效**——这比现在散在三处更难发现，因为它看起来「有设计」。

**设计：声明用途，不声明权限。**

阶段定义新增一个字段（可被阶段模板 / 需求覆盖，走与 `execution_mode` 同一套覆盖链）：

```yaml
sandbox_purpose: doc_read | build_write | adopt_fix | verify_run | apply_merge
```

`purpose` 描述「这次拿产出干什么」，不是「允许做什么」。四维权限由 `sandbox_policy.resolve()` 计算，
**唯一实现，任何阶段不得自己拼**：

```
resolve(purpose, effective_mode, shell_cli, reviewer_mode) -> (mount, write, net, tools)
```

| purpose | self（无子进程） | shell + 只读 CLI 集 | shell + 写 CLI |
|---|---|---|---|
| `doc_read` | 无工具；cwd 为空 scratch；net=网关(+harvest) | 只读视图 `ro/<cb>`；`readonly_tools` | 收窄为只读（覆盖不得放宽） |
| `build_write` | **write=none**（自研没有文件系统，见不变量 3） | 同左列 | 副本 `build/<cb>` rw；edit + `Bash(git diff:*)` |
| `adopt_fix` | write=none | — | 副本 rw；edit + Bash 收窄（P0 缺口在此） |
| `verify_run` | 命令白名单执行（不经模型） | 副本 ro | 副本 ro；命令白名单 |
| `apply_merge` | — | — | 真实仓库 rw；仅 `git merge --ff-only` |

**三条不变量：**

1. **覆盖只能收紧，不能放宽。** `write` 有等级 `none(0) < copy(1) < real(2)`，多层覆盖取 `min`。
   需求把 `build_write` 改成 `doc_read` 合法；把 `doc_read` 改成 `real` 非法（400）。
   理由：放宽属于安全边界，不该成为「用户配置」的一部分。
2. **`write: real` 不由阶段声明产生**，只由 `apply` 这一个动作产生。任何 yaml 都写不出
   「让 build 直接改原件」——这是主线在配置层的体现。
3. **矛盾组合必须可见。** `purpose=build_write` + `mode=self` 意味着自研路径没有文件系统、写不了代码，
   而当前行为是把「文本形式的代码」当成成功产出。方案要求这种组合落 `sandbox.write=none`，
   并在阶段卡片上标「本阶段未实际写盘」——与「不许假装能恢复」同一条纪律。

**收益是可判定**：给定 `(purpose, mode)` 的笛卡尔积，能静态算出「能不能写、写哪里、能出网到哪」。
`test_sandbox_policy.py` 对该笛卡尔积做全表断言，而不是对 6 个阶段 id 断言——后者一加自定义阶段就漏。

### 5.3 需要一并修正的既有假设

正文有多处把「doc 阶段 = self = 无工具」当成不变量写进注释与提示词：

| 位置 | 现有陈述 | 阶段被切成 shell 后 |
|---|---|---|
| `role_service.py:91` | 「design 阶段是 `execution_mode: self`（无工具、无文件系统）」 | 失效；人格若写「我无法访问文件」就与事实矛盾 |
| `media_service.py:5` | 「doc 类阶段默认走 self，模型没有任何工具」 | 只对默认值成立；shell 下它有只读工具 |
| `agents.yaml` 若干人格 | 按「无工具」写的行为约束 | 同上 |

处理方式不是改注释措辞，而是**让校验跟上模式**：`persona_tool_issues` 已有「人格声称能调不存在的工具」的检查，
补一条反向检查——人格断言「无法读取文件」而当前模式是 shell 且授了只读工具时给出**不一致告警**（只告警，不拦门禁）。

**采纳修复的修法（最小且必要）**：`review_service.py:416` 改为先走 `prepare_for_build`，
`:437` 的 `_build_workspace` 传入的是副本路径而非真实路径，`:447` 的 `Bash` 收窄为
`["Edit","Read","Grep","Glob","Write","Bash(git diff:*)","Bash(git status:*)"]`。
**这一条不依赖容器，可以先单独落地。**

---

## 6. L3 容器层：一个节点一个容器

### 6.1 形态选择

| 方案 | 结论 |
|---|---|
| 一阶段一容器 | ✗ 冷启动 + CLI 登录态重放，首字延迟不可接受；且阶段间要传产物 |
| 一需求一容器 | ✗ 需求是逻辑维度，节点才是资源维度；节点可并行跑多需求 |
| **一节点一容器（推荐）** | ✓ 常驻、登录态只备一次、cgroup 限额按节点给、需求靠目录隔离 |

### 6.2 镜像（`deploy/executor/Dockerfile`）

```
基础：python:3.11-slim + git + node 22 + curl + ripgrep
执行器：claude（npm 可装，实写）；trae / dsh（安装脚本可查，写进构建参数，失败不阻断构建）
不装：codebuddy（macOS App 内二进制，容器内拿不到 —— 如实写在 README）
用户：非 root（uid/gid 构建期由 ARG 注入，与宿主挂载目录属主对齐，否则 git worktree 直接失败）
入口：python -m forge_agent.__main__
```

镜像里**不预置任何凭据**，登录态二选一：
- 首选：`ANTHROPIC_BASE_URL` + key 指向 LiteLLM 网关（与 `uses_gateway()` 的既有口径一致，无需 OAuth）；
- 备选：只读挂载宿主 `~/.claude` 到容器内独立 HOME（一旦挂载，该 HOME 对容器内所有阶段可读 —— 属已知代价）。

### 6.3 挂载与网络

```yaml
volumes:
  - forge-workspace:/workspace                    # 唯一可写卷：所有产物、副本、scratch
  - ${REPO_OMS}:/workspace/repos/oms:ro           # 源仓库（R1=rw / R2=ro，见 §8）
environment:
  FORGE_WORKSPACE_ROOT: /workspace
  FORGE_SERVER: http://forge:8011                 # 控制面走服务名，不用 127.0.0.1
  FORGE_PROXY_URL: http://litellm:4000/v1
  no_proxy: "forge,litellm,localhost,127.0.0.1"
networks: [forge-net]                             # 默认 bridge，禁 host 网络
security_opt: [no-new-privileges:true]
init: true                                        # 回收僵尸进程（CLI 会 fork）
deploy.resources.limits: {cpus: "4", memory: 8G, pids: 2048}
```

**出网策略必须说清**：媒体抓取（`media_service`）的目标域名不可穷举（各图片 CDN），
所以**不能做域名白名单**。可行的是三层：默认拒绝除 `forge-net` 外的入站；出站经统一代理并按
`url_snapshot.is_fetchable_url()` 的既有黑名单（内网段 / 元数据地址 / 非 http(s)）拦截；
`build` 阶段的包管理出网单独开会话，跑完即关。这是**降低风险**，不是消除 —— 不当成「网络隔离已解决」。

### 6.4 与现有机制的三处对齐

1. **`NodeConfig.repos` 直接写容器内路径**（`/workspace/repos/oms`）。容器化不需要新增 `path_map`，
   因为 `repos` 本来就是「逻辑库 id → 本机路径」，容器里「本机」就是容器。
   ⚠️ 但**设计文档里写的是宿主绝对路径**，`_build_unified_workspace` 的 `alias_mapping` 改写目标也随之变化，
   需保证「文档里出现的路径」与「执行器 cwd 相对路径」一致（沿用现有 alias 机制，不改语义）。
2. **apply / discard 仍由节点执行**（`forge_agent/runner.py:498`，纯 git 操作）。容器化后这两个动作在容器内跑，
   容器就必须能看到**可写的真实仓库** —— 这正是 R1/R2 分歧的落点（§8）。
3. **watchdog 与容器生命周期**：容器 `restart: unless-stopped` 会让 OOM 后的容器自动重启，
   而重启会杀掉正在跑的任务 → 必须让节点在启动时把「上次未完成」的执行标为 `interrupted`
   （现有语义已如此，只需确认容器重启路径也走它）。

---

## 7. L4 留痕层：隔离必须可查

现状只有 SSE `notice`，刷页面即丢。设计：把沙箱事实写进 `stage_runs`（或 `build_sandboxes` manifest）：

```json
"sandbox": {
  "mode": "worktree" | "direct" | "container",
  "path": "/workspace/requirements/<req>/build/oms",
  "base_commit": "abc1234",
  "degraded": false,
  "degraded_reason": null,
  "dirty_at_start": ["M src/A.java", "?? notes.md"]   // 快照文本，不是布尔
}
```

配套两条：
- **越界对比**：run 结束用 `git status --porcelain` 与预期写入集（`changed_files`）比对，
  出现预期外文件时进 `notice` 并在卡片上标「越界写入」——只提示不拦（与台账反查同一尺度：宁漏不误杀）。
- **apply 审计**：记录 `execution_id` / `codebase_id` / `base_commit` / `merged_commit` / 操作人。
  「谁把什么合进了原件」必须是可查询事实。

---

## 8. 五个关键取舍的论证

**① 为什么不按阶段起容器？**
阶段间传递的是文本产物（`draft_content`）与文件副本，起容器只增加冷启动；且 CLI 登录态每次都要重放。
一节点一容器 + 阶段级挂载视图（下文 bwrap）能达到同等隔离强度。

**② 为什么阶段级隔离不能只靠工具白名单？**
`review_service.py:447` 的教训：工具列表是「模型可以做什么」的软约束，`Bash` 一旦进入列表就无边界。
硬边界只能来自文件系统视图（挂载只读 / 只挂副本）。工具白名单是第二道，不是第一道。

**③ 要不要引入 bwrap（阶段级 mount namespace）？**
容器化后宿主就是 Linux，`bwrap` 可用（macOS 上不可用，这也正是容器化带来的净收益）。形态：
`bwrap --ro-bind /workspace/repos /repos --bind /workspace/requirements/<req>/build/<cb> /work --unshare-net ...`。
但它要求每个阶段起一个 bwrap 进程，与「CLI 长驻 + 流式输出」的现有通道要重接。
**建议列 P3**：先靠「挂载点固定 + 目录隔离」拿到 90% 收益，bwrap 只用于 `test`（执行模型脚本）这个最高风险场景。

**④ R1 还是 R2（源仓库可写挂还是只读挂）？**
| | R1 · rw 挂 + worktree 副本 | R2 · ro 挂 + 每需求 clone |
|---|---|---|
| 原件能否被改 | 可能（依赖代码不写错） | 不可能（挂载层拒绝） |
| `apply`（`merge --ff-only` 到原分支） | 原样可用 | **必须改造**：ro 下无法合入，只能导 patch 回宿主应用 |
| 磁盘 | 最省（共享 objects） | `clone --shared` 也省，但需 GC |
| 改动量 | 小 | 大（构建确认链路重做） |

**建议 R1 先上，R2 作为第二阶段**。理由不是工程量，而是**合入语义**：当前流程是「人工确认 → 节点 merge 进原分支」，
R2 会让这一步在容器内不可能完成，必须重新定义「谁执行合入」。在没想清这层之前上 R2，只是把问题推到下一环。

**⑤ 为什么不把控制面也放进同一个容器？**
爆炸半径不同：控制面持 DB 凭据与全部需求数据，执行面跑模型生成的代码。混在一起等于放弃
「执行层可单独重建、单独限额、单独审计」——现有 `plane.py` 的 501 边界就是在守这条线。

---

## 9. 分期落地

| 期 | 内容 | 依赖 | 预估改动 |
|---|---|---|---|
| **P0 堵缺口** | 采纳修复走副本 + 工具收窄；验证命令去 `shell=True`；sandbox 态落库（§7） | 无 | ~120 行 + 6 测试 |
| **P1 目录层** | `forge/workspace.py` + 六处改造 + `NodeConfig` 容器内路径 | P0 无关，可并行 | ~260 行 + 10 测试 |
| **P2 容器层** | `deploy/executor/{Dockerfile,compose}` + `.env.example` + 启动文档 | P1（依赖 `/workspace` 布局） | ~180 行配置 |
| **P3 硬化** | bwrap 用于 `test`；R2 只读源仓库评估；旧副本迁移脚本 | P2 | 待评估 |

**P0 必须先行**：它是唯一「不依赖任何部署变化就能消掉事故 A、B」的部分。P2 上线也不能替代它 ——
容器里 `Bash` 照样能改挂载进来的仓库（R1 下）。

### 验收标准（可测）

1. `test_sandbox_policy.py`：6 阶段 × 4 维度全表断言，`write: real` 只出现在 `apply`。
2. 采纳修复后 `git -C <真实仓库> status` 无新增改动（证明走的是副本）。
3. `grep -rn "shell=True" forge/` 只剩明确登记的白名单（或零）。
4. 每次 run 的 `sandbox` 字段非空，降级时 `degraded_reason` 可读。
5. 容器内 `du -sh /workspace/requirements/<id>` 可量、`rm -rf` 可清（一个需求的产物闭合在一个目录）。
6. 容器内 `curl forge:8011/api/health` 通、`curl 169.254.169.254` 被拒（元数据地址）。

---

## 10. 不做的事 / 已知代价

- **不做「网络白名单」**：图片来源不可穷举，只能黑名单 + 代理出口。任何声称「执行层已实现网络隔离」的说法都不成立。
- **不做「一阶段一容器」**：代价是容器内阶段间共享内核（进程可见性），靠 bwrap 缓解而非消除。
- **`codebuddy` 执行器在容器内不可用**：它是 macOS App 内的二进制，只能挂载或用宿主执行。方案不掩盖这条。
- **不迁移旧构建副本**：升级后旧 manifest 里的副本路径失效，需重跑构建。
- **`RLIMIT_*` 不删除但也不指望**：`preexec_fn` 在多线程 FastAPI 进程里本身不安全，容器化后 cgroup 是正解；
  保留它只为兼容本机无容器场景，并在 `sandbox_exec_available()` 为 False 时不静默。
- **不解决「模型判断相关性」**：沙箱管边界，不管内容质量。
- **不冻结执行模式**：阶段仍可自由切 self / shell（这是既有能力，方案不收回）；方案只保证
  「切了之后权限跟着变，且不放宽」。想让某阶段永久只读，应该用 `sandbox_purpose` 收敛，
  而不是禁止用户切换执行器——后者会把「可配置」变成「写死」，方向相反。

---

## 11. 需要拍板的三点

1. **R1 / R2**（§8-④）：影响 `apply` 是否要重做。建议 R1。
2. **镜像内执行器清单**：只 claude（可实写），还是同时给 trae / dsh 的安装方式？`codebuddy` 是否接受「容器内不可用」。
3. **`sandbox_purpose` 落在哪一层**：写在 `sdlc.yaml` 阶段定义里（跟随配置版本、可被阶段模板改），
   还是单独 `config/sandbox.yaml`（与阶段解耦、但多一处要同步）。我倾向第一种——它与
   `execution_mode` 同源，才能保证「模式变了权限跟着变」这一条不被打破。

定完这三点，P0 + P1 可以在互不阻塞的前提下同时开工。

---

## 附：本方案的一次事实修正记录

初稿（同日 14:31 版）写过「6 个阶段里只有 build 会写代码、其余 5 个是 self」，并据此按阶段 id 排了能力矩阵。
这是把**默认配置**当成了**不变量**：`effective_mode()` 允许调用参数 / 需求覆盖 / 阶段模板把任意阶段切成 shell，
验收侧还有独立的 `reviewer_execution_mode`。按 id 写死权限在用户改一次模式后就会静默失效，
且与「编排判据不得依赖具体阶段 id」「阶段可自定义」两条既有设计直接冲突。
本版已改为「用途 × 生效模式」派生 + 覆盖只能收紧，能力矩阵不再出现阶段 id。
