# 变更记录

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 与语义化版本。

## [Unreleased]

### Added
- **外部依赖引用不再被判臆造（跨语言）**（`ledger/evidence.py:is_external_symbol` /
  `repo_defined_names` + `facts/verify.py` / `facts/cites.py` / `verify_evidence`）：真实评审
  报告里 `Collections.emptyList()` / `JSON.parseObject()` / `BeanCopyUtil.copy()` 被当成
  「类名在绑定代码库中不存在」拦确认——JDK、第三方库、仓库 import 过的内部框架 jar 在本地
  仓库本就没有源码文件，检索不到是常态。现在判据语言无关、不限于 Java：
  - **内置表**分语言覆盖 Java、Python（builtins / stdlib / 常见第三方包与类）、JS/TS（node
    内置 / 浏览器全局 / hooks / 框架）、Go、Rust、C#、PHP、Ruby、C/C++；
  - **仓库依赖证据**（按 root 缓存，随 `invalidate_bindings` 失效）：解析 Java/Kotlin/Scala/
    Groovy `import`（含 `as`）、Python `import a as b` / `from a.b import X as Y`（别名、
    小写模块名；相对导入与仓库内已有模块算本地）、JS/TS `import/require/动态 import/export
    from`（含 `{ a as b }`、`node:`、相对路径与 `@/` 别名过滤）、Go `import`（含别名、go.mod
    本模块前缀算本地）、Rust `use`（`crate/self/super` 算本地）、C# `using`（含别名 /
    global using）、PHP `use`、Ruby `require`、C/C++ `#include`；另读 `package.json` /
    `requirements*.txt` / `pyproject.toml` / `go.mod` / `Cargo.toml` 声明的依赖；
  - **仓库使用证据**：源码里实际出现过的 `Xxx.method` / `new Xxx`（通配符导入、同包类、
    框架全局注入）即使没有显式 import 也算外部依赖，不依赖静态清单穷举；
  - **本地定义识别**（`repo_defined_names`）：扫描各语言源码里真实定义的类型 / 函数（Python
    类埋在 snake_case 文件、TS 一个文件多个 export、Go 同包多文件）——类名不等于文件名时
    不再被误杀；`verify_doc_references` / `verify_cites` / `verify_evidence` 均以
    「文件词干 ∪ 源码定义」为本地存在口径，本地已有同名定义时绝不走外部豁免；
  - 记 `counts.external` / `res.external` 明细，不判假、也不进覆盖率分母（覆盖率 = listed /
    (listed + fresh_true + fabricated)）；虚构项目类仍照常判假，本地类 + 假成员仍照常拦；
  - 形态层（`cites.py`）与台账证据核验（`verify_evidence`）同口径豁免，不再逼外部依赖补
    「仓库内相对路径 / 行号」；给外部依赖**编造**仓库内路径 / 行号仍按假路径处理；
  - 提示词清单尾注同步说明「各语言标准库 / 第三方依赖符号正常引用即可」；前端 409 弹窗
    文案改为「外部依赖引用 N 条（各语言标准库 / 第三方包或仓库 import/require 过的内部框架…）」。
- **评审范围参数可编辑**（`review_service.py` / `api/review.py` / `stage_review.py` +
  前端 `StageCard.tsx` / `App.tsx` / `api/review.ts`）：静态审查的「审查范围」时间窗与
  匹配关键词此前只读（改值只能走待确认事项逐项填自定义值，不易发现），现在评审卡片新增
  「审查范围参数」面板，两行均可行内编辑：
  - 保存即写入确认状态（与逐项确认 / 运行门禁同源）：该项记为人工确认，重跑评审按新值
    重新采集（时间窗 / 关键字 override 既有机制），静态审查报告的范围表随之反映新值；
  - 留空保存 = 清除自定义值、回到自动建议值（此前留空重确认会残留旧自定义值，一并修正）；
  - **签名按生效值派生**：自动值的 until=「今天」天天变，签名若按自动值算，用户钉住的
    窗口第二天就会因签名漂移被整包重置、重跑静默回退自动值；confirm 写入后同步重算签名；
  - 时间窗格式在服务端校验（`YYYY-MM-DD ~ YYYY-MM-DD`），非法输入 400 而非静默忽略；
  - `GET /review-scope` 面板数据改返回生效值（多库保序，失败库排后）。
  回归：`tests/test_review_scope_edit.py` 5 例（编辑生效 / 钉住窗口活过 until 漂移 /
  留空清除 / 格式校验 / 未知 scope_key）。
- **执行器未登录检测与登录引导**（`forge/executor_login.py` 新增 + `executor_models.py` /
  `stage_gates.py` / `runners/runners_shell.py` / 前端 `CliModelSelect.tsx`）：
  codebuddy 依赖本机 Bash 终端登录（`codebuddy` → `/login`，headless 无法弹登录界面），
  且未登录时 `-p` **退出码仍是 0**，报错只在 stderr / JSON 事件里。现在三层统一用同一份判据
  （`looks_like_login_error` / `looks_like_authenticated_probe` / `login_guidance`）：
  - API `GET /api/executors/{cli}/models` 返回 `auth: {logged_in, probe, guidance, error}`
    （用无效哨兵模型 `__probe__` 发一次 `-p` 探测：未登录报 Authentication required；已登录报
    模型不存在 + 账号可用列表；只缓存「已登录」正向结果）；模型下拉旁显示「⛔ 未登录 · 在终端
    运行 `codebuddy` 后输入 `/login` 完成登录」，title 给出完整步骤；
  - exec 门禁新增 `executor_login`（仅 `stage_mode=shell` + native + 描述符声明 `auth_probe`）：
    未登录直接以 `executor_login_required` 拦截（计入门禁拦截而非失败率），sse 收到后提示登录步骤；
    探测无法判定（超时 / 输出无法识别）一律放行，不误拦；
  - 运行期兜底：流式事件 / 文本 / stderr 命中登录提示 → 不把报错当正文、不判 parse_miss，
    yield fatal `error`（`reason=upstream_error`，`login_required=True`）+ 登录引导。
- **阶段级超时覆盖**（`runners_shell.py` + 阶段定义 `exec_timeout` / `idle_timeout`）：
  三层优先级 阶段定义 > `FORGE_EXECUTOR_*` env > 默认；build（挂 5 个技能、要装依赖编译）
  配 3600/900，全局 1800s 不再是它的硬上限。
- **build 章节契约**（`config/sdlc.yaml` required_sections + `config/stage_content/build.prompt.md`）：
  「构建变更说明」「验证结果」两章——六个内置阶段中此前唯一没有章节门禁的，执行器正文
  完全自由发挥。⚠️ 存量 build 草稿缺这两章的会被章节门禁拦确认：走缺章自愈重跑，或按
  提示补章后确认。
- **build 引用门禁放宽为 observe**（`config/sdlc.yaml: cite_stage_modes`）：引用门禁跑在
  确认前、沙箱副本的新文件此刻必然不在真实仓库，enforce 会把「如实报告新建了什么」判成
  造假（实测 4 场景复现）；build 的「改动落点与方案一致」由 changed_files + 契约回归兜底。
- **代码引用完整性：全流程严格校验**（`forge/facts/cites.py` 新增 + `gate_service._refs_gate`
  + `policies.code_facts.cite_mode`）。此前「真文件 + 没行号」算核到、纯类名只记提示、
  代码块完全不看，于是产出可以通篇「真路径但无行号」甚至贴一段并不出自该文件的代码而全绿。
  现在凡引用代码必须能定位到 **文件 / 相对路径 / 行号**，且：
  - 行内 `path:line`：文件须存在、行号须在文件行数内、写了 `（符号）` 时该行附近须有它；
    **这层不依赖清单是否物化**（清单为空也会核，`path:999` 不再无人过问）；
  - 只写类名 / 只写文件名 / 本机绝对路径 → `no_path` / `abs_path`；
  - 代码围栏（标了语言）：须在围栏上一行写 `出处：路径:行号` 或首行注释写 `// 路径:行号`，
    且**贴出的首行要与文件该行对得上**；无出处 → `block_uncited`，行号偏了给真行号
    （`block_line_drift`），贴的不是那段 → `block_mismatch`；
  - 强度 `cite_mode`：`enforce`（默认，全阶段拦）/ `observe`（只记入度量）/ `off`，
    可用 `cite_stage_modes` 按阶段放宽（build/test 常含新建文件）；`accept_refs` 仍可带责放行，
    409 明细新增 `cites` / `cite_counts`，文案由 `CITE_KINDS` 单一下发（前端不另写）。
  豁免不变：无注入水位线的存量产出不判（没料 ≠ 造假）；「涉及文件 / 上下文文件」这类
  清单行只要求路径存在、不要求行号；未标语言的围栏按示意 / 伪代码处理。
  提示词侧同步在共用规则里写明写法（`runners/guidance.py:_CODE_CITE_RULE`，doc / shell 共用）。
- 开源基建：`LICENSE`（MIT）、`pyproject.toml`、`requirements.txt`、`.env.example`。
- 容器化：`Dockerfile`、`webui/Dockerfile` + `nginx.conf`（SSE 反代）、`docker-compose.yml` 骨架。
- CI：`.github/workflows/ci.yml`（pytest + 前端构建 + 非阻塞 ruff）。
- 文档：`CONTRIBUTING.md`、`SECURITY.md`、`CHANGELOG.md`、`scripts/legacy/README.md`。
- `FORGE_PROXY_URL` 环境变量：可覆盖后端默认 LLM 代理地址（缺省行为不变）。
- 架构守卫：`tests/test_architecture.py`（分层方向 / shim 引用 / MRO 顺序快照）。
- 安全守卫：`tests/test_config_security.py`（明文密钥、环境变量声明、占位值）。
- 运行态中断标记：`stage_runs.status=interrupted` + 启动收敛 `run_manager.reconcile_orphans()`
  （进程重启后遗留 `running` 标为中断，统计口径单列、不进失败率分母）。
- 运行前置门禁 `binding_untrusted`：代码库检出分支与绑定的分支不一致（含分支缺失 / HEAD 游离）时
  拒绝运行，事件直达前端提示。
- **构建后契约回归核验**（`forge/ledger/regression.py`）：改码阶段确认前，把台账「确认时快照」
  与当前代码事实重算，承诺失效（`regressed`）即拦（`blocked_by=contract_regression`）；
  分支不可信 / 库不可查只报「无从核实」，不据此定罪；「新增待实现」落地记 `implemented`。
  带责放行走 `accept_regression` + 理由，留痕 `contract_regression_ack`。
  API：`GET /api/requirements/{id}/interaction-ledger/regression`。
- **效果度量**（`forge/effect_metrics.py` + `GET /api/effect-metrics`）：阶段一次通过率、
  返工积压率、门禁拦截率、拦截命中率、契约核实率 / 承诺失效率。每个指标带定义、分子分母、
  样本量与 `low_sample`；分母为 0 返回 `null` 而非 0；仅供归因，不进考核。
- **构建隔离（轻量执行器接口）**（`forge/build_sandbox.py`）：Build 在 `git worktree` 副本里
  改码，原检出一行不动；确认时提交并 `merge --ff-only` 回原分支，驳回即丢弃副本。
  提示词里的原始绝对路径被改写到副本目录（防绕过）；非 git / 游离 HEAD 降级为直改并如实提示；
  原分支前进时拒绝强合并（`ff_failed`），副本保留。开关 `FORGE_BUILD_SANDBOX=0`。
  API：`GET/POST /api/requirements/{id}/build-sandbox[/apply|/discard]`。
- **状态收口 `StageContext`**（`forge/stage_context.py`）：此前散落在 5 个 Mixin 里、靠
  `getattr(self, "_x", {})` 懒初始化的运行态统一收口为三类——`RunState`（一次 `run_stage`
  的构建变更 / 构建验证 / 测试验证，经 `contextvars` 绑定，随 run 产生与销毁）、
  `ConfigCache`（自定义阶段索引 / 提示词退化记录，实例级跨 run 复用）、`ledger_locks`
  （按需求分键）。`self.ctx` 由 `StageContextMixin` 懒装配，裸 Mixin 实例（单测）同样可用。
  守卫：`tests/test_architecture.py` 用 AST 扫描旧属性名防回退，
  `tests/test_stage_context.py` 断言并发 run 隔离与作用域回收。
- **验收结论门禁内核**（`forge/stage_verdict.py`）：是否「合格」唯一由 `evaluate_verdict` 判定，
  策略来自阶段定义 `verdict_policy`（不按阶段 id 硬编码）；结论句按**句首锚定**匹配，
  放行必须走 `accept_verdict` + 理由留痕（`verdict_ack`），不存在「模型自述已达标即放行」。
- **公域素材链路**（`forge/media_service.py` / `forge/api/media.py` / `forge/store/db_media.py`
  + `config/skills/media-harvest/SKILL.md`）：运行前检索真实图片并落库，清单随快照下发执行节点；
  产出正文只允许 `![描述（来源：host）](forge-media:<id>)` 一种写法，禁止占位名与本地路径。
  抓取开关只认阶段声明的技能，不在代码里按阶段 id 或用途推断。
- **执行器看门狗**（`forge/runners/watchdog.py`）：wall（总时长）/ idle（无输出）双形态失效
  分开计时、统一归 `timeout` 并以 `reason_detail` 区分；收尾必发终止事件，终止时按进程组清理。
- **契约台账读侧派生**（`forge/ledger/contract.py` / `forge/ledger/discover.py`）：条目结构化
  在读时派生而不落库，漏写反查对端要求是另一个绑定系统，覆盖判定用严格版 `same_iface`；只提示不拦门禁。
- `GET /api/executors?node_id=`：按执行节点心跳上报的能力覆盖 `installed` / `executable`，
  未上报时保留服务端探测值并标注来源，节点本机绝对路径不下发。
- 路由签名守卫 `tests/test_api_route_signatures.py`：AST 扫描所有路由函数，用到 `request`
  却未声明即失败（此类漏写会让端点恒 500，且无测试覆盖）。
- **契约台账准确性 L2：规则表即数据**（`config/contract_rules.yaml` + `forge/ledger/rules.py`）：
  公理（`breaking/warn/unclassified` 三档）与 6 条规则（动词冲突 / 单侧缺维度 / 同步vs异步 /
  幂等键差异 / 字段子集 / 维度取值差异）全部落在 YAML，人可审；同义表（`synonyms`）解「措辞差异
  被当成分歧」的假分歧。唯一消费出口仍是 `verdict.evaluate`（新增 `severity` 分支），
  `contract.entry_contract` 增 `unclassified / absent_dims / findings / severity`。
  配置缺失时内置一份等价默认值，不因缺文件而少判一档。
- **契约台账准确性 L3：归并三档**（`forge/ledger/merge.py`）：魔数阈值换成
  「blocking → 特征加权 → 可解释 → 三档（auto / review / same_key）」，
  `merge_score / merge_explain / merge_review` 写进条目；review 档禁止自动确认、
  歧义进 `changes["possible_duplicate"]`（保留「歧义不合并」）。阈值与权重在 YAML `merge` 段。
- **台账自检 lint**（`forge/ledger/lint.py`）：五类只读事实（重复键 / 孤儿 / 方向矛盾 /
  无证据 / 未裁决冲突）+ 重复率，`GET /interaction-ledger` 随结论下发；**只提示不拦门禁**。
- **跨系统漏写的可操作化**（`forge/ledger/discover.py` + `POST .../unregistered/decisions`）：
  条目带稳定 `key`（不含文件，改名不失效）与 `adopted/ignored` 人工决定，`unresolved_detail`
  给出「对端没识别出来」的明细，`ignored` 单独计数。
- **台账准确性度量四指标**（`effect_metrics.py`）：`ledger_duplicate_rate`、
  `iface_deny_false_rate`、`discover_adopt_rate`、`finding_unclassified_rate`，全部带分子分母，
  分母为 0 返回 `null`、样本 <5 标 `low_sample`。
- **判否能力矩阵**（`forge/ledger/endpoints.py`）：`verify_iface` / `verify_bilateral` 返回
  `capability`（哪个库可判 / 为什么不可判），判否结论不再是一句无法审计的「不存在」。
- 准确性黄金集与变异测试：`tests/accuracy/`（身份 15 例、归并 7 例、规则 9 例 + 15 类变异体
  + 干净样本 0 finding），`scripts/export_ledger_corpus.py` 可脱敏导出真实语料。

### Changed
- **测试阶段门禁改读客观证据 / 修探测假失败 / 计划命令优先执行 / 用例分级去掉硬上限**
  （`stage_verdict.py` / `gate_service.py` / `runners/runners_verify.py` /
  `stage_orchestrator.py` / `runners/runners_doc.py` / `config/sdlc.yaml` /
  `config/stage_content/test.test_architect.prompt.md` / `config/agents.yaml`）：
  - **门禁读证据（`evaluate_verdict(test_check=...)`）**：结论门禁仍以结论章节句首的
    `通过率` 为唯一文本判据，但不再只看文本——真实执行记录存在且 `passed=True` 时，
    「未执行」不再误拦（报告写了未执行但测试客观通过属于保守表述）；反过来有失败记录
    （`failed>0`）却写 `通过率 100%` / `全部通过` 时直接以 `evidence_conflict` 拦下，
    说明文本带「仓库、命令、退出码」明细。`skipped` / `inconclusive` 不参与证据校正
    （「验不了」既不算通过也不算未通过）。`gate_service._verdict_gate` 两处调用点透传
    `test_check`，阻塞条目新增 `evidence` 摘要字段供前端说明。
  - **探测假失败修正**：`_detect_test_command` 只认「真实 test 脚本」（过滤 `no test
    specified` / `exit N` / `true` 占位脚本），无真实脚本且无 jest 配置时返回 None
    （不再回落 `npm test` 把「缺脚本」跑成失败）；`Missing script` / `no test specified`
    与超时、缺工具、缺依赖统一归 `inconclusive`（验不了，非未通过）；Python 命令首词
    统一用 `python3`；未选单一代码库时，按写码阶段 `changed_files.per_repo` 命中集合
    收窄验证范围（空集合或全未命中才回到全库，不会漏跑也少跑无关仓库）。
  - **《自动化测试计划》声明命令，客观 runner 优先执行**：新增
    `parse_plan_test_commands`（只读 `## 自动化执行命令` 章节块：代码块每行 / 列表项与
    表格行内反引号命令，支持 `cd <dir> && cmd` 前缀与「预期退出码 N」，缺省 0；块外
    反引号一律忽略）与 `_plan_commands_for_repo` 归组（无 cwd 的命令属每个绑定仓库；
    带 cwd 只属 cwd 指向的仓库，`_resolve_plan_cwd` 解析仓库内相对子目录并防越权）。
    `_run_test_verification_sync(plan_commands=...)` 计划命令存在时只用计划命令（不再
    叠加探测，`source=plan`），否则回落绑定 `test_command` / 自动探测（`source=probe`）；
    预期退出码命中即通过。test 阶段声明 `objective_verify` 时，若「自动化执行命令」
    所在子阶段（`test_architect`）先于引用 `{test_evidence}` 的子阶段
    （`test_executor_webview`），预跑推迟到后者渲染前（`_verify_refresh_from_plan`
    按计划命令重跑并刷新证据）；计划未给命令则回落探测，桩掉多文档分支时由
    post-run 1b 步兜底。
  - **用例分级取舍**：`test_architect` 人格去掉「不超过 10 个」硬上限，改为按
    P0 / P1 / P2 分级组织（P0 核心链路与规则、P1 关键边界/异常/回归必须覆盖完整，
    P2 可精简；不设固定条数上限、同场景不重复拆条）；通过率只从「执行结果」章节块
    读取（`extract_pass_rates(block)`），不再被计划示例里的百分比污染。
  - 前端与确认接口：409 响应透传 `evidence` 摘要；`ReflectionExemptionDialog`
    为原因码 `evidence_conflict` 补标题「执行记录与报告结论冲突，确认受阻」与说明文案
    （指向阻塞条目里的仓库 / 命令 / 退出码），单测 10 例补 1 例。
  - 测试：新增 `tests/test_test_gate_evidence.py` 22 例；适配
    `tests/test_test_evidence_injection.py`（新增延迟形态 1 例）、
    `tests/test_section_contract_stages.py`（`TEST_OK` 补新章节）、
    `tests/test_runners_baseline.py`（`python3` 断言）。
- **测试阶段客观验证前移 + `{test_evidence}` 注入**（`stage_orchestrator.py` /
  `runners/runners_verify.py:format_test_evidence` / `runners_doc.py` / `runners_shell.py` /
  `prompts_service.py` / `config/stage_content/test.test_executor_webview.prompt.md`）：
  原先 `objective_verify` 只在 `_apply_post_run_transforms` 里执行——此时测试架构、测试执行两个
  子阶段都已写完，《测试执行报告》的提示词里没有任何真实执行记录，只能按纪律写「未执行」；
  而结论门禁（`stage_verdict`）又只读报告正文的通过率 → 真跑通也会被拦。
  - `run_stage` 在进入执行分支**之前**先跑 `_list_valid_codebases` + `_run_test_verification_sync`，
    结果写 `ctx.run.test_check` 并用 `format_test_evidence` 渲染后经 `{test_evidence}` 注入
    子阶段提示词（也注入 doc / shell 分支）；`_apply_post_run_transforms` 的 1b 步发现槽位
    已有结果就不再重跑，事件结构不变；
  - 证据文本按四态给出：`✅ 通过` / `❌ 未通过`（含退出码与报错）/ `⚠️ 验不了`（缺工具、缺依赖、
    超时；显式标注「非未通过」）/ `⏭️ 跳过`（未识别到测试命令）；无记录时明确写「未执行，
    不得填写通过率」——沿用红线 6 的三态口径，不把「验不了」说成未通过；
  - 提示词要求有记录时逐条回指记录编号与命令/退出码、通过率按真实结果计算，记录为验不了 /
    跳过 / 无记录时才写「未执行」并说明缺哪类记录，严禁编造；
  - 失败非致命：预跑抛错只记 warning，证据落到「未执行」，不影响阶段产出与保存。
- **执行器选择 codebuddy CLI 时默认使用免费模型 `hy4flash-free`**（`forge/cli_executors.py` +
  `config/executors.yaml`）：codebuddy 默认走 native（`gateway_default=False`）并带
  `native_default_model="hy4flash-free"`——该模型仅在 CodeBuddy 自身账号/端点下可用，不在
  LiteLLM 网关的 providers.yaml 模型清单里。页面未选模型时 `_run_shell_stream` 显式传
  `--model hy4flash-free`、不注入 `CODEBUDDY_BASE_URL`；模型下拉改为探测 CLI 内建清单
  （含 hy4flash-free）。仍可显式覆盖：`executors.yaml` 的 `use_gateway: true` 切回网关、
  `model: <id>` 换模型、`model: ""` 清回 CLI 默认；前端选的 `shell_model` 优先于默认值。
  同步更新 `tests/test_executor_gateway.py` / `test_cli_executors.py` / `test_executor_models.py`。
  ⚠️ native 模式依赖 codebuddy CLI 自身登录态（`codebuddy /login`）；未登录时报
  `Authentication required`。
  **2026-12-17 登录后的实测修正**：`--help` 里列的 `hy4-preview` 被账号侧以
  `model [hy4-preview] service info not found` 拒绝，账号实际支持的是 `hy4flash-free`
  （实测 `codebuddy -p ... --model hy4flash-free` 返回 OK），故默认值改为它。
  `--help` 清单只是产物内置候选、不是账号可用集合：`forge/executor_models.py` 现在把
  默认模型强制并入下拉（`source=default`），提示明确「以运行时提示为准」。
- **阶段模板管理弹窗按职责拆分**：`StageTemplateAdminDialog.tsx` 从 1490 行降到 687 行。
  拆出三个职责模块：`stageTemplateModel.ts`（编辑态类型与纯函数：initEditor/isStageDirty/
  parsePromptSections/换行解析）、`stageTemplateFields.tsx`（4 个受控编辑字段 + FieldHeader）、
  `CustomStagePanel.tsx`（跨需求自定义阶段治理台，自带状态）。均为受控组件 / 纯函数的
  等价移动，行为不变；色阶守卫基线从主文件平移到 fields 文件（棘轮总额不变）。
  `tsc --noEmit` 与 vitest 81 files / 588 全绿。
- **落库前正文改写收敛为显式处理链**：`run_stage` 收尾段散落的 5 步隐式改写（断言核对 /
  待确认-已确认分离 / 自问自答清洗 / 本阶段历史回填 / 跨阶段已确认勾除）连同测试客观验证，
  统一收到 `_apply_post_run_transforms`，执行顺序与异常兜底文案逐字不变（落库语义零变化）。
  每步记录是否真的改动正文，产出 `draft_transforms` 事件（步骤清单 / changed_count /
  原文快照），前端据此提示「已自动处理 N 处」——流式所见与最终落库的差异可解释、可对比。
  新增 `tests/test_draft_transforms.py`。
- **编排器 `run_stage` 按四段解耦**（审查清单第 3 条）：单函数从 708 行降到 412 行。
  - 门禁链：新增 `forge/stage_gates.py`，7 道前置门禁（阶段有效 / 代码可信 / 确认门 /
    上游待确认 / 自身待确认 / 台账 / 代理探活 + 评审范围）改为有序列表 `GATE_CHAIN` 中
    的独立判定对象，按 pipeline / prerun / exec 三个检查点分段执行；新增门禁只登记一行，
    首个拦截即短路，事件文案与优先级逐字不变。评审范围产出经 `GateContext` 回写。
  - 收尾段：`finally` 中 135 行 `if full:` 块抽为 `_finalize_stage_draft` + 只读
    `FinalizeContext` 快照（18 个输入一次取齐）；落库 / 清反馈 / 清缓存 / banner /
    反思自动修复的顺序与异常兜底不变，token 统计与 `ctx.exit` 仍留在 `finally`。
  - 落库前处理此前已抽为 `_apply_post_run_transforms`；执行段仍按 kind 派发到各 runner。
  新增 `tests/test_stage_gate_chain.py` / `tests/test_stage_finalize.py`（结构守护），
  全量 pytest 2363 passed / 1 skipped。Mixin 间经 `self` 互调的架构级解耦不在本次范围。
- **控制面安全边界改为 fail-closed**：`forge/plane.py` 从「命中执行面黑名单才拦、
  未登记默认放行」改为两表 + 默认拒绝——control 角色下 `/api/` 路由必须显式归属
  `EXECUTION_ONLY_RULES`（501 `requires_execution_plane`）或新增的 `CONTROL_SAFE_RULES`
  （放行），都不命中返回 501 `undeclared_plane_capability` 并给出登记指引。中间件改走
  `plane_access_decision`；旧的 `is_execution_blocked` / `execution_block_reason` 语义不变
  保留兼容。对账测试强制每条真实路由恰好归属一张表——新增端点忘登记在测试阶段暴露，
  不再静默可用。
- **阶段「是否写码」判定收敛为单一源**：新增 `forge/stage_purpose.py::stage_writes_code`
  （显式 `writes_code` 优先、`kind==claude_code` 兜底）。`GateService.stage_writes_code`
  改为转发（不再自带判据），零产出豁免（`stage_orchestrator`）与构建分支（`runners_shell`）
  均改用该判据——自定义写码阶段不再依赖具体 kind。`kind` 仍只表执行器类型，
  `execution_mode` 默认推导（红线）不动；`sdlc.yaml` 头注释去掉非法的 `shell` kind 并
  说明 `writes_code` 用途字段。新增 `tests/test_stage_purpose.py` 守护判据语义与单一源。
- **诊断日志降级 / 误导日志改正**：`stage_orchestrator` 的 7 条 `[diag]` warning 与
  2 条提示词分段 info、`gate-feedback` 容错日志统一降为 DEBUG（f-string 改 lazy `%`），
  `logger.error` 的 zero_output 判定保留；`db_core` 初始化失败文案从「将走文件兜底」
  改为准确的「已配置 DB，不做文件兜底，服务启动中止」（原下一行即 raise）。另给 4 处
  「吞掉异常会掩盖门禁/统计/配置错误」的静默 `except Exception` 补 DEBUG 日志；其余
  `except (TypeError, ValueError)` / `OSError` / 资源清理类为刻意降级，保留不噪音化。
- **门禁拦截事件 / pending 透传字段收敛为单一源**：新增 `forge/gate_events.py`，
  门禁拦截事件闭集（原散落 5 处）与 pending 透传清单（原散落 2 处）统一在此定义，
  `agent_event_view` / `api/agent` / `forge_agent.runner` / `stage_run_manager` /
  `api/confirm` 全部 import 同一份（历史变量名以 alias 保留）。一致性测试从「文本解析后
  比对集合」改为「断言引用同一权威对象」，并新增闭集内容守护。`runs_store` 的
  `PENDING_BLOCKED_TYPES` 语义不同（效果度量归类），保持独立。
- **确认门禁新增「形态」这一档**：`_refs_gate` 原先只在 `facts_mode=strict` 的阶段生效，
  现在由 `code_cite_mode` 独立决定强度，**默认全阶段 enforce**。行为变化：
  ① 任何阶段（含 plan / build / test）的产出里，只写类名或只写文件名的引用会在确认时被拦，
  要按 `路径:行号` 补全；② 贴了语言的代码块必须有出处且首行对得上；
  ③ `code_facts.gate=false` 仍是总闸（关掉后连形态也不判）。想放宽某个阶段：
  `policies.code_facts.cite_stage_modes: {build: observe}`。
- **HTTP 端点身份改为 `(path, verb)` 二元组**：`flow.iface_key` 返回 `(kind, key, verb)`，
  `verb=""` 表示契约没写动词（通配），写了不同动词即**不同端点**。此前只按路径判，
  `POST /pay/pos` 与 `GET /pay/pos` 被记成同一条，`@GetMapping` 也能让 `POST` 契约「核到」——
  运行时 405，台账说没问题。**升版后建议重建台账**（`rebuild_interaction_ledger`）一次性收敛。
- **MQ topic 键不再抹分隔符**：`order.paid` 与 `order_paid` 是两个 topic（宽松键只用于
  候选生成 blocking）。旧台账里被合并过的 topic 条目需重建后重新确认。
- **阶段级真并行（控制面）**：建任务的锁粒度默认从「整需求」改为「按阶段」
  （`api/agent.py`：`LOCK_SCOPES` / `_default_lock_scope` / `_lock_scope_key`）。同一需求的不同
  阶段各持一把锁、可同时运行；同一阶段仍去重（`deduplicated`）且仍互斥（409
  `requirement_locked`）。显式传 `lock_scope="requirement"` 可退回整需求串行（共享产物的任务用）。
  并修掉由此暴露的静默失败：`sse.ts` 曾把非 lock 类 409 当「已在跑」，探测不到任务就静默返回。
- **并行组 / 跨系统扇出改走 Agent 任务通道**：`/api/stage/group/run` 与
  `/api/stage/run/{stage}/fanout` 不再走本地 `run_manager` + `_skip_lock`，改为逐阶段
  `api_create_task(lock_scope="stage")`；`/api/stage/run/{stage}/status`、`/status/all`
  以 Agent 任务为权威（`_task_brief`），旧本地会话仅在任务完全查不到时兜底。前端因此能订阅到
  真实时输出，也守住「控制面不执行」（`plane.py` 的执行面端点不再被并行入口依赖）。
- **执行节点并发**：`forge_agent` 从「认领 → 执行 → 提交」单循环改为 N 路 worker
  （`max_parallel`，默认 2，可用 `--max-parallel` 或 node.yaml 覆盖）；outbox 补发抽成独立
  循环（多 worker 各自补发会重复投递同一份 outbox）；401/403 视为致命并整体退出，其余异常
  只记日志继续拉任务。启动日志交代**钳位后**的生效并发数。
- **页面不停闪烁**：`lib/sse.ts` 新增 `onOpen`（真的开出一条事件流才回调）；`useStageRun`
  的收尾兜底刷新以「本次确实连上过流」为硬前置；`App.tsx` 的后端运行态探测从「问本地 status +
  依赖 `followStage` 身份」改为「问 Agent 任务（`api.getActiveTask`）+ ref + 3s 冷却」。
  此前构成自激环：刷新 → `stages` 变 → `followStage` 身份变 → effect 重跑 → 再刷新。
- **并行进度胶囊**补上 Agent 任务态映射（`pending`/`claimed` → 运行中、`failed`/`interrupted`
  → 失败、`cancelled` → 未运行），否则真并行时胶囊显示「未运行」、「停止全部」入口也不出现。
- **编排面板泳道判据**抽成 `stageView.isParallelLane`：第 0 层按 `needs_declared` 区分
  「用户显式写了 `needs: []`（要第一层并跑）」与「还没排依赖」。`needs` 没有默认依赖，此前
  只认 `layer > 0` 会让泳道在默认管道里永不出现，「并行运行本组」入口点不到。
- **上下文文件引用清单**：绝对路径允许含空格（`facts/common.py`）。仓库目录名带空格时
  （`~/My Projects/repo`）严格正则会在最后一个空格处截断，把绝对路径降级成相对写法，
  整份清单被逐条误判「在绑定的代码库中不存在」。新逻辑仅在严格匹配失败时兜底，既有解析结果不变。
- 「目录是不是 git 仓库」统一判据为 `repo_state.is_git_root()`（目录内直接有 `.git`，
  worktree / submodule 的 `.git` 文件同样认）。`build_sandbox` 与构建变更检测改为共用，
  不再用 `git rev-parse --git-dir`——它答的是「在不在某个仓库里」，绑定子目录会把父仓库
  的全部改动算到自己头上。
- 一次性脚本（`migrate_*` / `verify_*`）归档到 `scripts/legacy/`，工程根恢复整洁。
- `run_forge.py` 增加 `main()`，支持 `forge` console script 入口（行为不变）。
- **架构解耦（第一步）**：纯文本处理下沉到 `forge/pending_text.py`，存储层不再反向依赖业务
  Mixin；内部调用点统一改走 `ledger` / `runners` / `pending` 子包，`stage_ledger` 等三个旧路径
  仅作兼容 shell（带 `DeprecationWarning`）。
- **架构解耦（第二步）**：运行态从实例属性迁到 `StageContext`。由此消除两处隐患——
  ① 同一 codebase 的两个需求并发跑 build 时 `build_check` 互相覆盖（旧实现靠按 codebase
  分槽 + 每轮 `pop` 清槽位规避，仍会互踩）；② 清槽位时机是条靠注释维护的约定。
  现在每次 `run_stage` 拿到独立的 `RunState`，作用域天然干净。`_last_build_result`
  一并从实例属性迁入 `RunState`（此前只写不读，测试据其断言正文提取）。
- **架构解耦（第三步 · 去 Mixin）**：8 个关注点迁出为组合式服务，依赖从构造函数注入，
  原 Mixin 退化为薄转发层、**方法名与签名一字未改**（调用点与测试实例覆盖零改动）。
  - `research` → `forge/research_service.py::ResearchService`（`db` / `walk_feature`），
    新增 `tests/test_research_service.py`（21 例）：两个桩覆盖「无绑定 / 存储报错 / 单系统过滤 /
    特征词剔除 / 三角判据 / 档位锁定 / 横幅纠正」全部分支，不再需要构造编排器。
  - `content` → `forge/content_service.py::ContentService`（`db` / `state` / `llm` / `stages` /
    仓库扫描三件套 / 待确认章节剥离），新增 `tests/test_content_service.py`（28 例）：预算换算、
    范围声明、豁免传导、引用注入（含「需求记录只读一次」计数断言）全部无需 DB / LLM。
    跨系统指引那约 100 行文案改为无参静态方法，可直接校验表头列名与方向判定依据。
  - `config` → `forge/config_service.py::ConfigService`（421 → 348 行，其中 216 行是门禁键常量
    与缺省值表）；`pipeline` → `forge/pipeline_service.py::PipelineService`（653 → 108）；
    `prompts` → `forge/prompts_service.py::PromptsService`（424 → 86）；
    `render` → `forge/render_service.py::RenderService`（219 → 65）；
    `review` → `forge/review_service.py::ReviewService`（499 → 90）；
    `gate` → `forge/gate_service.py::GateService`（756 → 121）。
  - 三种兼容模式（每次踩到都红一片测试，记下来省得重犯）：① **属性代理** ——
    `ledger_config` / `seed` / `stages` / `stage_order` / `reflection_reviewer_config` 改
    `property` + setter 转发到服务，否则「装载结果复制一份挂实例」会让外部直接赋值失效；
    ② **可调用而非服务注入** —— `RenderService` 拿 `skills_resolver` 而非 `PromptsService`，
    否则实例级替换（`orch._effective_skills = fake`）被绕过；③ **现取不缓存** ——
    `_pipeline_service()` 比对 `svc.db is not forge_db` 并重建，测试会换 `orch.forge_db`。
  - `tests/test_architecture.py` 的 `THIN_FORWARDERS` 表冻结 8 个 Mixin 的方法集合并 AST 扫描
    「转发层不得写 `self._x = ...`」；无状态守卫放行 `config` / `pipeline` 两个服务句柄
    （组合根装配出的引用，不是业务状态）。
  - 新增 `tests/test_stage_services.py`（28 例）：四个服务独立构造，不建编排器、不连 DB / LLM。
    覆盖 `ledger_mode` 五层优先级、「`needs` 只认显式声明」、自定义阶段进共享缓存、
    `prompt_health_of` 退化检测、`effective_reviewer` 跟随 / 独立判定、上游阻塞与
    本阶段门禁的文案分流。
- **`${ENV}` 插值收口**到 `forge/env_expand.py`：后端与 LiteLLM 代理共用一份实现，变量未注入时
  打去重告警；启动时对「远程地址 + 空密钥」的供应商点名告警。
- **密钥全部走环境变量**：`providers.yaml` 移除 `sk-` 字面量，改 `${FORGE_LLM_KEY}`；
  deepseek 占位值（`xxxxx` / `test`）改为 `${DEEPSEEK_BASE_URL}` / `${DEEPSEEK_API_KEY}`，
  未配置时按 F6 跳过路由而不是冒充可用供应商。
- README 重写核心机制章节（阶段 DAG / 三道门禁 / 契约台账五步 / 状态与失效传导）。
- `config/sdlc.yaml` 的 build 阶段新增 `writes_code: true`：显式声明「本阶段改代码」，
  回归核验与构建隔离都据此生效（判据看声明与 `kind`，不看阶段 id）。

### Fixed
- **构建合入后符号挪行被误判「清单失效」，确认构建反而把 plan/design/build 标成需重跑**
  （`facts/common.py` / `facts/store.py` / `facts/service.py`）：事实归并键 `fact_key`
  含行号，构建合入后代码位置移动（哪怕只是文件头加注释）会让同一符号换个行号就被判
  「新增+失效」一对假账——实测清单签名与可引用数都没变，却向下游标脏三个阶段。修复：
  新增行号无关同一性 `fact_identity`（有锚点条目按 system+path+symbol 认人、无锚点不参与，
  避免与可引用条目互相顶替），`merge_facts` 精确键未命中时按同一性就近续籍（重载同名按
  行号就近、匹配即消耗防重复认领，续籍保 ID 不发新号），失效判定与报数分离——是否失效看
  同一性、报数按事实条数（删文件时同符号多条锚点都算失去）。回归：
  `test_code_facts_build_sync.py` ⑦ 节 4 例（行号漂移续籍 / 重载减员 / 无锚点不升级 /
  服务级不传导）。
- **构建副本未合入时重跑被误报成「运行失败：上游阶段异常」，提示给的入口又找不到**
  （`gate_events.py` / `build_sandbox.py` / `stage_gates.py` / `agent_event_view.py` /
  `forge_agent/runner.py` / 前端 `runStatus.ts` / `sse.ts` / `useStageRun.ts` / `StageCard.tsx`）：
  上次构建留在隔离副本里的未合入改动，此前在 `runners_shell` 里抛 `PendingSandboxError`，
  落进编排层异常兜底 → `failure_reason=upstream_error`，卡片标题写成「上游阶段异常」，
  用户照着往上游查；提示让去「构建副本」区域点按钮，但该区域在卡片产出区下方，
  不滚下去看不到。
  现在：预检上移为 exec 门禁 `build_sandbox_pending`（与 `prepare_for_build` 共用
  `build_sandbox.pending_for_build` 这一份判据，仅「写码阶段 + shell 模式」生效），
  命中走 `GATE_BLOCK_EVENT_TYPES` 拦截（outcome=blocked，不计入失败率分母），
  事件透传 `pending`（`to_browser_event` 补透传）；拦截记录同时落 `reason_detail`
  人话；前端拦截标题改为「运行被拦截：构建副本待处理」，提示条直接带「处理构建副本」
  按钮，点击滚动定位到卡片上的副本面板（合入主分支 / 丢弃副本）。
  `runners_shell` 里的 `PendingSandboxError` 保留为执行前竞态兜底。
- **「已确认事项」章被引用门禁误判，确认被永久卡死**（`facts/verify.py:mask_exempt_lines` +
  `facts/cites.py:verify_cites`）：真伪层自写的整章豁免正则只认「待确认事项」，漏了
  「已确认事项」；形态层则完全没做决策留痕章遮罩。用户确认过的旧待确认项原文引用了当初
  模型臆造的路径（2026-12-20 实测：`src/main/java/com/pay/AlipayPayCallbackHandler.java:42`，
  决策意见「与本次需求无关」），重跑后由 `reconcile_prior_confirmed` 原样回填进
  `## 已确认事项`，于是「带反馈重跑」每轮都消不掉这条、确认永远被 409 拦住。
  现在两层共用同一遮罩边界 `mask_decision_sections`（章节判据走
  `stage_constants.is_checklist_heading` 唯一入口，含 待确认事项 ∪ 已确认事项 / 已确认决策）；
  决策留痕区不是本阶段对既有代码的断言，一律不判；正文里的假引用照判不变。
- **核不到的引用被两层判据重复上报**（`gate_service._refs_gate`）：文件不存在时，
  真伪层（`verify.py` 的 path_miss_reason「路径在绑定的代码库中不存在」）与形态层
  （`cites.py` ①-b 的 file_missing「引用的文件在绑定代码库里不存在…」）会对**同一个
  token** 各判一次，`_refs_gate` 把两个列表直接拼接 → 豁免面板 / 409 反馈里同一引用
  出现两条、措辞不同（2026-12-20 实测：面板报 4 条，实际独立问题只有 3 个）。现在按
  token 跨层去重，保留真伪层那条（带省略号歧义等区分措辞 + `attach_suggestions` 的
  真实替代）；`refs` / `cites` 结构化明细与模型反馈块同步去重，度量快照各层口径不变。
- **配置漂移：`providers.yaml` 的 ollama 模型清单缺 `qwen3:30b-a3b`**：`config/sdlc.yaml`
  五个内置阶段已声明 `ollama / qwen3:30b-a3b`（`.env` `FORGE_LLM_PROVIDER=ollama`），
  种子清单原先只有 `qwen3:14b`，导致 `test_prompt_config_invariants` 等 3 例静态校验失败。
  补齐种子模型清单，并把两处写死 `vllm/chat` 的校验用例改为从 `sdlc.yaml` / 阶段默认值推导。
- **编排器兜底异常被统计成成功**（`forge/stage_orchestrator.py::run_stage`）：运行器 / 后处理
  中途抛异常时，兜底 `except` 只播 banner、不发 `run_failed`，上层（`StageRunManager._run` /
  `forge_agent.run_stage_task`）收不到 failure → 会话标 `done`、`stage_runs` 记 `outcome=success`
  并进成功率分子（假成功）。现在补发
  `run_failed{failure_reason: "upstream_error", reason_detail: "<异常类型>: <正文>"}`（复用 10 值
  闭集既有码，不新增值；异常类型与正文供 `stage_runs` 定位）；草稿仍不落库，用户可见的
  「阶段执行失败（未保存草稿）」banner 不变。
  `tests/test_stage_banner_events.py::test_catch_all_exception_emits_run_failed` 与
  `tests/test_stage_fanout.py::test_catch_all_exception_marks_session_error_and_run_failed` 守。
- **构建隔离 manifest 并发覆盖**（`forge/build_sandbox.py`）：manifest 是「每需求一个 JSON」的
  无锁 read-modify-write，而多系统 build 并行（api 锁 key=`stage|codebase_id`）。实测两个线程
  并发 prepare 会把先写的一方整条覆盖——该系统的副本记录静默消失，确认时 `apply` 报
  `no_sandbox`，改动**永不合入原分支**。现在全部读改写经 `_MANIFEST_LOCK` 串行化 +
  临时文件 `os.replace` 原子落盘；`prepare_for_build` 在最新清单上合并。
  `tests/test_build_sandbox.py::test_concurrent_prepare_keeps_all_systems` 守。
- **`apply` 把 git 失败当「无改动」并销毁副本**（同文件）：`_out` 失败返回空串与「成功且
  为 0」不可区分，`rev-list` / `git status` 失败会被判 `no_changes` → `worktree remove
  --force` + `branch -D`，已提交的构建改动一并丢失。现在命令失败一律报 `status=error`
  并保留副本；`gate_service` 对 `error` 与 `ff_failed` 同律报错（绝不静默跳过合入继续确认）。
  `tests/test_build_sandbox.py::test_apply_rev_list_failure_preserves_sandbox` 守。
- **`discard` 无条件报成功 + 可删沙箱根之外目录**（同文件）：`shutil.rmtree(ignore_errors)`
  失败也报 `removed=True`，且 manifest 的 `path` 字段损坏时会拿它当删除依据。现在先校验
  路径在 `SANDBOX_ROOT` 下（不在则 `refused` 并保留目标），`removed` 以磁盘真实状态为准。
- **git 中文 / 空格路径被转义**（`forge/runners/runners_verify.py`）：`git status --porcelain`
  默认把非 ASCII / 含空格路径输出成带引号的八进制串，`line[3:]` 直接切出乱码——变更清单、
  代码事实清单、`py_compile` 命令三处连锁失真。改用 `-c core.quotepath=false -z` 按 NUL
  解析（rename/copy 的旧路径是独立段）。同文件补：**未跟踪产物过滤**（node_modules /
  dist / build / __pycache__ 等不算新增代码）；**非 git 绑定 `checked=False`**（此前
  `bool(codebases)` 把「没验过」标成「验过且无变更」，零变更门禁把非 git 绑定的确认拦死
  成死锁）；**Python 探测以 `.py` 变更为主判据**（此前要求顶层标记文件，.py 全在子目录
  的项目被静默漏验）。缺 `node_modules` 导致的验证失败改标 **inconclusive**（验不了 ≠
  未通过，红线 6），前端 `BuildVerifyPanel` / 反思清单同步区分。
- **上游门禁 / 前端硬编码 `stage_id == "build"`**（`gate_service.py` + `webui/StageCard.tsx`）：
  后端上游确认门禁、前端变更面板 / 验证面板 / 确认按钮一律按 `stage_writes_code(stage)`
  判（后端经 `GET stages` 下发 `writes_code` 字段），自定义写码阶段声明 `writes_code: true`
  即继承同一套能力（红线 3 / 17）。
- **`accept_refs` 带责放行留痕漏记 `cites`**（`forge/gate_service.py`）：enforce 下形态不全
  同样拦确认，但 `code_facts_ack` 只记 `refs`——事后无法回答「谁在知道有 N 条缺行号的前提下
  确认了」。留痕补 `cites` / `cite_counts`。
- **MQ 契约被整批误杀**（`forge/ledger/endpoints.py`）：`_ready("mq")` 只问「该库有没有
  字符串字面量」，于是源码里**任意**一个 `"x"/>`、`"order not found"`、URL、SQL 片段都能让
  整库变成「topic 可判」，接着契约里每个 topic 都判「代码里不存在」→ 条目当杜撰剔除。
  实测（售后系统 research）：POS 侧一个 `<?xml version="1.0"?>` 让 `topic: order.paid` 判假、
  条目消失、门禁说「少一条交互」。索引现在按**原串形态**收纳（只允许字母数字与 `. _ : -`，
  4–120 字符，且不是多词句子），同时收紧「能否判 topic」的容量判据；
  `tests/test_ledger_iface_verify.py::test_stray_literal_does_not_make_repo_topic_judgeable` 守。
- **并发写回丢产出（有版本、没状态）**（`store/db_core.py`）：阶段级并行后两个系统同时写回
  同一阶段，SurrealDB 对后提交的事务回 `Failed to commit transaction due to a read or write
  conflict. This transaction can be retried`。`_exec` 当时只认连接层错误，冲突直接上抛 →
  控制面 500，而 `_attach_revision` 已先写了版本链 → `stage_states` 里没有指针。表现是某个
  系统的阶段产出在界面上彻底消失（实测：售后服务那条 research 只剩版本链，需求级 pending
  因此只剩订单系统那半份）。现 `_exec` 对事务冲突按指数退避重试（默认 3 次，带抖动），
  连接层重试预算与冲突重试预算相互独立；非冲突异常仍然一次都不多试。
- **「本次未调研某系统代码」被当成待确认项长期挂着**（`pending/pending_extract.py`）：
  按系统推进时每份产出都会写一条范围声明（`scope_boundary_block` 引导的），需求级聚合后
  一直挂在看板上——用户看到的是「明明绑定了该系统，系统却说没调研」（实测：需求同时绑定
  订单与售后服务）。现 `is_scope_only_item` 把纯范围声明从待确认清单里摘掉（覆盖「本次未
  包含 X」与「X 系统代码未注入」两种语序），但**含缺口 / 需新增等结论的条目仍保留**；
  `scope_boundary_block` 同时改为明确禁止把范围声明写成待确认项，只允许写
  「需<对端系统>提供<具体资料>」。
- **容器镜像丢失全部提示词与技能正文**（`.dockerignore`）：此前用裸 `*.md` 排除了所有
  Markdown，而阶段提示词（`config/stage_content/*.prompt.md`，10 份）与技能方法论
  （`config/skills/**/SKILL.md`，37 份 + references）全是 Markdown。镜像能起来、能跑，
  但阶段静默退化成通用提示词，产出质量塌陷且没有任何报错。现改为只排除项目说明类
  Markdown，保留 `config/**/*.md`。
- **启动脚本会误杀本机其它项目的 vite**（`start.sh`）：`stop_all` 内联的 `pgrep -f 'vite'`
  与 `stop.sh` 里收敛过的 `${ROOT}/webui/node_modules/.*vite` 是同一件事的两套实现。
  现统一调用 `stop.sh`，不再维护第二份名单。
- **未填本地路径的绑定被当成「代码就在进程工作目录」**（`content_service.codebase_str` /
  `research_service.realized_detection`）：`Path(x or "")` 在 `x` 为空时等于 `Path(".")`，
  `is_dir()` 恒为 True。两处各写了一遍这个判断，所以一直没被发现；实测会把 4003 字符的
  forge 自身目录树与源码注入需求上下文，`any_hit` 还可能凭无关文件命中。  现统一走
  `repo_state.local_dir()`（与 `local_state` 的 `no_path` 口径同源，先 strip 再判空），
  `sandbox_path` 同类写法一并收紧。三处测试锁住（content / research / repo_state）。
  去 Mixin 时在 `review_service.collect_review_scope` / `run_finding_fix` 发现**第三处**同款
  写法，同一并改掉；`repo_state.local_dir` 另补 `expanduser()`（原实现漏了，带 `~` 的路径会被
  判成不可用）。
- `stage_sections._section_status` 的 `return "ok" if not sec else "ok"`（两分支相同）改为
  `return "ok"`；`extract_section_block` 同一行内调用两次 `_extract_section_block` 改为只调一次。
  顺带给这个此前零覆盖的「缺章自愈」入口补 `tests/test_stage_sections.py`（16 例）。

### Removed
- **根目录一次性产物归位**：`benchmark_assertion_loop.py` 移至 `scripts/`（修正 `ROOT`
  路径推导与验证文档的命令引用），`工作台档案.md` 移至 `docs/`；三份
  `research_d5cb1c27_*.md` 从版本管理移除（工作区已标记删除）。
- **旧的本地执行通道下线**：阶段运行早已全量走 Agent 任务通道，但本机 `StageRunManager`
  会话与单阶段端点仍在维护。现 `POST /api/stage/run/{stage}`、`GET .../stream`、
  `POST .../cancel` 保留路由并标记废弃、返回 410 迁移指引；`GET .../status`、`/status/all`、
  `/cancel/all` 改为只读 / 只操作 Agent 任务表；`api/pipeline` 运行态、`api/stages` /
  `api/metrics` 的 `run_store` 与 `server.py` 启动收敛不再经由 `run_manager`；
  `RequirementLocked` / `lock_message` 迁至 `forge/requirement_lock.py`（生产唯一实现）。
  `forge/stage_run_manager.py` 仅保留为历史单测工具，生产代码不再引用。
- 清理 18 个 4 字节随机临时文件与 `final_draft.json`（已取消 git 跟踪）。

## [0.2.0] - 2026-10

### Added
- 六阶段确认门管道、stale 传导、多代码库绑定。
- 跨系统交互契约台账（方向/证据铁律、三级归并、悬空过滤）。
- 章节契约门禁（research/plan/design/review/test）。
- 决策确认后反思局部重验。
- 需求状态跨系统聚合修复（已确认或有草稿 = 进行中）。
