# P1-D 完整拆分方案：StageOrchestrator god class 拆分

> **状态：已闭环（落地结构与原方案不同，意图达成）**
> 原方案规划「`stages/` 阶段策略注册表」拆分，实际落地改为 **Mixin 组合** 方式：
> `stage_orchestrator.py` 从 2763 行降至 **687 行**，拆出
> `stage_config / gate / prompts / content / repo / research / pending / sections / review / runners / reflection / ledger`
> 共 11 个关注点 Mixin（对外公开 API 经 `server.py` 校验零改动）。
> 评审初衷——消除 god class、降低回归面——已达成；原 §2 的 `stages/` 布局不再执行（以 Mixin 替代，等价且更轻）。本计划视为**已关闭**。

> 目标：把 `forge/stage_orchestrator.py`（2763 行 / 单类 / 11+ 关注点）拆成「按阶段策略 + 按关注点服务」的可导航结构，**对外 API 零破坏、运行行为零改变**（纯搬移 + 组合，不重写逻辑）。

---

## 1. 现状与硬约束

### 1.1 唯一外部依赖（不可破坏的契约）
`server.py` 第 35 行：
```python
from .stage_orchestrator import StageOrchestrator, UpstreamPendingError
```
且 `orchestrator = StageOrchestrator()` 为全局单例，`server.py` 通过它调用的方法（即对外公开 API）：

| 方法 | 用途 |
|---|---|
| `check_gate(req, sid, states)` | 运行前上游确认门 |
| `extract_pending_items(text)` ★ | 解析未确认事项（静态） |
| `extract_confirmed_items(text)` ★ | 解析已确认事项（静态） |
| `review_scope_stage_items(req)` | 评审范围项 |
| `allows_confirm_without_run(stage)` ★ | 是否允许未运行直接确认（静态） |
| `run_stage(...)` | 阶段运行主入口（生成器） |
| `confirm_stage(req, sid, by, allow)` | 人工确认 |
| `confirm_pending_item(req, stage, item, ...)` | 确认某待确认项 |
| `mark_downstream_stale(req, sid)` | 标记下游过期 |
| `get_stage_prompts(sid, req)` | 取阶段提示词 |
| `get_stage(sid)` | 取阶段配置 |
| `collect_review_scope(req, with_diff)` | 采集评审范围 |
| `resolve_review_scope_items(req, collecteds)` | 解析评审范围待确认 |
| `extract_static_findings(content)` | 提取静态发现 |
| `run_finding_fix(req, finding)` | 跑单条发现修复 |
| `mark_all_stages_stale(req, source)` | 全量标记过期 |

（★ 为静态方法，前端/路由直接 `orchestrator.xxx(...)` 调用。）

### 1.2 关键架构事实
- **阶段分发按 `kind` 而非 `stage_id`**：`run_stage` 内部 `if kind == "doc" / "multi_doc" / "shell" / "claude_code"` 四个分支，对应 `_run_doc / _run_multi_doc / _run_shell_stage / _run_build_self`。
- 真正的「阶段专属逻辑」只有三处：
  - **research**：可行性硬判定（已实现 → 结论必为已实现，强制覆盖 banner）。
  - **review**：运行前评审范围采集/确认门 + 静态发现 + 单条修复。
  - **build**：统一工作区聚合 + 注入技能 + CLI 改码。
- plan / design / test 目前**无阶段专属代码**，完全复用 doc / multi_doc 运行器。
- 因此「严格每阶段一文件」会造出 3 个空模块；正确做法是 **关注点服务模块（共享机制）+ 阶段策略模块（research/review/build 实体，plan/design/test 用通用策略）**。

---

## 2. 目标文件布局

```
forge/
├── stage_orchestrator.py   ← 瘦身为「协调器/门面」（~250 行）：__init__ 组合 + run_stage 薄分发 + 公开方法委托
├── stage_config.py         ← 配置/阶段元数据（sdlc 加载、get_stage、阶段常量）
├── stage_gate.py           ← 确认门/确认/stale（check_gate、confirm_stage、mark_*_stale、UpstreamPendingError）
├── stage_prompts.py        ← 提示词解析与 LLM 选型
├── stage_content.py        ← 需求/代码库内容聚合（research/plan/design/test/review 共用）
├── stage_repo.py           ← 仓库扫描纯函数（research 可行性判定专用）
├── stage_pending.py        ← 待确认事项解析与确认（extract_*/strip_*/_pending_from_inputs/get_own_pending/confirm_pending_item）
├── stage_references.py     ← 已完成（需求点 1/2 引用块）——保持不变
├── stage_runners.py        ← 通用阶段运行引擎（doc/multi_doc/shell 运行器 + 渲染/技能/usage 工具）
└── stages/                 ← 按阶段策略（呼应「按 research/plan/design/build/test/review 拆子模块」）
    ├── __init__.py         ← 阶段注册表 {stage_id: StageStrategy}
    ├── base.py             ← StageStrategy ABC + GenericStage（无特殊钩子）
    ├── research.py         ← ResearchStage：post_run 注入可行性 banner
    ├── review.py           ← ReviewStage：pre_run 评审范围采集/确认门 + 范围/发现/修复逻辑
    ├── build.py            ← BuildStage：_run_build_self + 工作区工具
    ├── plan.py             ← PlanStage(GenericStage)
    ├── design.py           ← DesignStage(GenericStage)
    └── test.py             ← TestStage(GenericStage)
```

> plan/design/test 现阶段仅继承 `GenericStage`（无钩子），保留为轻量模块以满足「按阶段」对称性，未来阶段专属逻辑可就地扩展。

---

## 3. 方法迁移清单（精确搬移表）

### 3.1 `stage_config.py`
- 模块常量 `RESEARCH_STAGE_ID`、`BUILD_STAGE_ID`（原 94–95）
- `_load_sdlc`（142）、`get_stage`（149）
- （`seed` / `stages` / `stage_order` 作为实例属性，由协调器持有并传入）

### 3.2 `stage_gate.py`
- `UpstreamPendingError` 类（98，定义在此，协调器 re-export）
- `check_gate`（155）、`allows_confirm_without_run`★（176）、`get_upstream_pending`（184）、`confirm_stage`（205）
- `mark_downstream_stale`（907）、`mark_all_stages_stale`（926）

### 3.3 `stage_prompts.py`
- `_prompt_tpl`（288）、`_prompt_source_label`★（318）、`_effective_llm`（326）、`_effective_mode`（348）
- `_effective_acceptance`（395）、`_effective_skills`（406）、`get_stage_prompts`（420）、`_default_prompt`（471）

### 3.4 `stage_content.py`
- `_requirement_content`（480）、`_codebase_str`（486）、`_multi_codebase_guidance`（536）、`_confirmed_inputs`（952）

### 3.5 `stage_repo.py`（research 可行性判定专用纯函数）
- `_requirement_tokens`★（715）、`_class_role`★（729）、`_walk_feature`★（753）、`_repo_summary`（789）

### 3.6 `stage_research.py`（策略模块）
- `_realized_detection`（580）、`_realized_implementation`（625）、`_realized_verdict`（655）
- `_verdict_realized`★（669）、`_prepend_verdict_banner`★（684）
- 对外暴露 `ResearchStage`（`post_run` 在 full 顶部强制覆盖可行性 banner，等价于原 `run_stage` 2090–2096）

### 3.7 `stage_pending.py`
- `extract_pending_items`★（1009）、`extract_confirmed_items`★（1103）、`strip_pending_section`★（1187）
- `_pending_from_inputs`（1221）、`get_own_pending`（1249）、`confirm_pending_item`（1660，通用非 review 专属）

### 3.8 `stage_runners.py`（通用运行引擎）
- 模块常量 `SHELL_CLIS`（原 346）、`_MERMAID_GUIDANCE`（原 1816）
- `_acc_usage`★（83）、`_strip_frontmatter`★（1748）、`_render`★（1802）、`_render_run_chunk`（1852）、`_record_token_usage`（1834）
- `_stage_skills_context`（1758）
- `_run_doc`（2122）、`_run_multi_doc`（2158）、`_run_shell_stage`（2244）、`_run_shell_stream`（2601）
- 入口 `dispatch(stage, kind, ...)`：按 kind 调上述四个运行器，沿用现有 chunk 类型处理与 `buf` 累积逻辑

### 3.9 `stages/`（阶段策略）
- **review.py**：`collect_review_scope`（1275）、`review_scope_stage_items`（1298）、`resolve_review_scope_items`（1311）、`_apply_confirmed_scope_overrides`（1338）、`extract_static_findings`（1378）、`_parse_findings_json`（1423）、`_finding_fix_prompt`（1463）、`_capture_scope_diff`（1494）、`run_finding_fix`（1550）、`confirm_review_scope_item`（1628）；`ReviewStage.pre_run` 承载原 `run_stage` 1928–1999 的评审范围采集/确认门大块。
- **build.py**：`_run_build_self`（2491）、`_build_unified_workspace`（2506）、`_cleanup_workspace`（2549）、`_inject_build_skills`（2556）、`_build_cli_command`（2579）；`BuildStage` 复用 `stage_runners` 的 shell 引擎执行 `_run_build_self`。
- **research.py / plan.py / design.py / test.py**：见 §2 / §6。

### 3.10 协调器保留的薄委托
- 引用注入三连（`_requirement_references_block` 966 / `_doc_references_block` 979 / `_append_references` 990）已是到 `stage_references` 的委托，原样保留为协调器 3 行薄壳。
- `run_stage`（1864）瘦身为 §5 描述的协调骨架。
- 所有 §1.1 公开方法以**显式薄委托**形式保留（如 `confirm_stage` → `self.gate.confirm_stage(...)`），保证 `server.py` 零改动。

---

## 4. 协调器（门面）设计

### 4.1 `__init__`（组合而非继承）
```python
class StageOrchestrator:
    def __init__(self, agents_config=None, sdlc_config=None, state_store=None, provider=None):
        # 1) 共享资源先建
        self.llm = LLMClient(self.agents_config, provider=provider)
        self.forge_db = ForgeDB()
        self.state = state_store or StageStateStore(forge_db=self.forge_db)
        # 2) 配置
        self.config = StageConfig(sdlc_config)            # 持有 seed/stages/stage_order
        # 3) 关注点服务（注入共享资源）
        self.gate = StageGate(self.state, self.config)
        self.prompts = StagePrompts(self.state, self.forge_db, self.config, self.llm)
        self.content = StageContent(self.state, self.forge_db)
        self.pending = StagePending(self.state)
        self.research = StageResearch(self.forge_db)
        self.repo = StageRepo()
        self.runners = StageRunners(self.llm, self.state, self.config, self.content,
                                   self.prompts, self.pending, self.research, self.repo)
        # 4) 阶段策略注册表
        self.stage_registry = build_stage_registry(self.state, self.forge_db, self.runners, self.research, self.pending)
```

### 4.2 `run_stage` 瘦身为协调骨架
1. **共享前置**：`gate.check_gate` → 拦截；`pending._pending_from_inputs` → blocked_pending；`pending.get_own_pending` → own_pending_blocked；`prompts.effective_llm / effective_mode` 解析供应商与模式。
2. **阶段专属 pre**：`strategy = self.stage_registry[stage_id]`；`extra = await strategy.pre_run(...)`（review 在此采集评审范围/确认门 → 原 1928–1999；其余阶段无操作）。
3. **按 kind 派发**：`async for chunk in self.runners.dispatch(stage, kind, provider, model, shell_cli, code_changes=extra.code_changes): yield chunk`，`full` 由 dispatch 返回 / 累积。
4. **阶段专属 post**：`full = await strategy.post_run(full, ...)`（research 在此注入可行性 banner → 原 2090–2096；其余无操作）。
5. **共享收尾**：沿用现有 `try/finally` 的 `save_draft` + `_record_token_usage` + 迭代版本号逻辑（行为不变）。

### 4.3 公开 API 委托（示例）
```python
async def check_gate(self, *a, **k):     return await self.gate.check_gate(*a, **k)
async def confirm_stage(self, *a, **k):  return await self.gate.confirm_stage(*a, **k)
async def get_stage_prompts(self, *a, **k): return await self.prompts.get_stage_prompts(*a, **k)
def get_stage(self, sid):                return self.config.get_stage(sid)
def extract_pending_items(self, t):      return StagePending.extract_pending_items(t)   # 静态
# ...其余 12 个同理
```
`UpstreamPendingError` 与 `RESEARCH_STAGE_ID` / `BUILD_STAGE_ID` 在协调器顶部 `from .stage_gate import ...` / `from .stage_config import ...` 后 re-export，供 `server.py` 与内部引用。

---

## 5. 阶段策略（呼应「按 research/plan/design/build/test/review」）

`stages/base.py`：
```python
class StageStrategy(ABC):
    def __init__(self, deps): self.deps = deps
    async def pre_run(self, ctx) -> "Extra":  return Extra()          # 默认无操作
    async def post_run(self, full, ctx) -> str: return full           # 默认无操作

class GenericStage(StageStrategy):
    """plan/design/test 等无专属逻辑的阶段直接使用。"""
```
- `ResearchStage.post_run`：调用 `self.deps.research.realized_verdict(req)`，若系统判定已实现且模型未给出，强制 `_prepend_verdict_banner`。
- `ReviewStage.pre_run`：搬移原 `run_stage` 1928–1999（collect_review_scope → resolve → 确认门拦截 → 格式化 `code_changes` / `review_scope_note`）；其范围/发现/修复方法本体在 `stages/review.py`。
- `BuildStage`：持有 build 专属工作区工具，`run_stage` 派发 `claude_code` kind 时由 `stage_runners` 调用 `BuildStage.run_build_self`。

`build_stage_registry()` 返回 `{research: ResearchStage, plan: GenericStage, design: GenericStage, build: BuildStage, test: GenericStage, review: ReviewStage}`。

---

## 6. 迁移执行顺序（增量、每步可验证）

| 步 | 动作 | 验证 |
|---|---|---|
| 0 | `git stash`/分支 `p1d-split` 基线 | `python3 -c "import ast..."` 全绿 |
| 1 | 新建 `stage_config.py`（常量 + `_load_sdlc` + `get_stage`），协调器改引用 | `py_compile` |
| 2 | 新建 `stage_prompts.py`，搬移 8 个方法，协调器委托 | `py_compile` + 冒烟 `get_stage_prompts` |
| 3 | 新建 `stage_content.py` + `stage_repo.py`，搬移内容/扫描方法 | `py_compile` |
| 4 | 新建 `stage_pending.py`，搬移解析/确认方法 | `py_compile` + `extract_pending_items` 单测 |
| 5 | 新建 `stage_gate.py`（含 `UpstreamPendingError`），搬移门禁/确认/stale | `py_compile` + `check_gate`/`confirm_stage` 冒烟 |
| 6 | 新建 `stage_runners.py`（含常量 + 运行器 + 渲染/usage），`dispatch` 入口 | `py_compile` |
| 7 | 新建 `stages/`（base/research/review/build/plan/design/test）+ 注册表 | `py_compile` |
| 8 | 协调器瘦身：`__init__` 组合 + `run_stage` 薄骨架 + 公开方法委托 + re-export | `py_compile` + 全量 `import forge.server` |
| 9 | 端到端冒烟：起 uvicorn，跑 research→plan→design→build→test→review 各一阶段 | 日志无异常，草稿保存正常 |
| 10 | 前端 `npm run build` 确认无类型回归 | 构建通过 |

每步之间**不混入行为修改**，纯搬移；如某步发现隐含耦合（如某方法被多模块引用），先在该步补显式传参/委托，再继续。

---

## 7. 风险与回滚

- **风险 1：跨方法隐含 self 引用**（如 `_run_multi_doc` 调 `self._realized_implementation`、`self._append_references`）。对策：运行器初始化时注入 `research` / `content` / `pending` 依赖，调用改为 `self.deps.research...`。
- **风险 2：静态方法被当实例方法调用**（如 `extract_pending_items` 在门禁/待确认里 `self.xxx`）。对策：统一改为 `StagePending.xxx(...)` 模块级调用或在服务类上保留 `@staticmethod` 并委托。
- **风险 3：`server.py` 直接读 `orchestrator.get_stage(sid).get(...)`**。对策：保留 `get_stage` 薄委托，返回值结构不变。
- **回滚**：每步独立 commit；若端到端冒烟失败，直接 `git revert` 单步或整分支，原单文件仍在历史中。

---

## 8. 验收清单

- [ ] `forge/server.py` 仅 import 与现在一致（`StageOrchestrator, UpstreamPendingError`），**无需改动调用点**。
- [ ] `stage_orchestrator.py` ≤ ~300 行，且只含组合、`run_stage` 骨架、委托、re-export。
- [ ] 新建 7 个关注点模块 + `stages/` 6 个阶段模块，单文件均 ≤ ~450 行。
- [ ] `python3 -m py_compile forge/*.py` 全绿；`python3 -c "import forge.server"` 成功。
- [ ] 端到端：六个阶段各运行一次，草稿保存、确认门、待确认门、评审范围、token 记录均与原行为一致。
- [ ] 前端 `npm run build` 无类型错误。

---

## 9. 结论

本方案用「**关注点服务模块（共享机制）+ 阶段策略模块（research/review/build 实体 + plan/design/test 通用）**」两层的拆分，既兑现了 P1「拆分 god class」与「按 research/plan/design/build/test/review 拆子模块」的意图，又因分发本质是 kind-based 而避免了造空模块；对外 API 通过协调器薄委托零破坏，`server.py` 不动。建议按 §6 的 11 步增量执行，每步可独立验证与回滚。
