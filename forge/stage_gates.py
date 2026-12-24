"""阶段运行前置门禁链（审查清单第 3 条）。

`run_stage` 里原本散落着 7 个「算一算 → if 不通过就 yield 事件并 return」的前置块，
彼此没有显式顺序声明，只能靠代码出现的位置推断。本模块把它们改为**有序列表 +
独立判定对象**：

* 每道门禁实现 ``check(ctx) -> Optional[dict]``：返回 dict 即拦截（该 dict 就是
  要发给前端的结构化事件），返回 ``None`` 表示放行；门禁之间互不调用。
* ``GATE_CHAIN`` 是唯一顺序声明；``checkpoint`` 让编排器在原有的三个位置分段执行，
  从而**逐字保持**事件顺序与提前 return 语义（pipeline / prerun / exec）。
* 门禁只回答「拦不拦」，不做正文改写、不碰落库——那两段分别是
  ``_apply_post_run_transforms`` 与 ``_finalize_stage_draft``。

新增门禁只需：写一个 ``check`` 函数 + 在 ``GATE_CHAIN`` 里登记一行，无需再动
`run_stage` 的主流程。
"""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .code_review import format_code_changes, format_code_changes_multi
from .cli_executors import get_executor, uses_gateway
from .executor_models import probe_executor_login

logger = logging.getLogger(__name__)

# 三个执行检查点，顺序与旧 run_stage 中门禁块出现的顺序一一对应。
CHECKPOINT_PIPELINE = "pipeline"   # 解析有效管道之后、注入修复反馈之前
CHECKPOINT_PRERUN = "prerun"       # 修复反馈注入之后、解析 LLM / 执行模式之前
CHECKPOINT_EXEC = "exec"           # 代理探活 + 评审范围（真正拉起执行器之前）


@dataclass
class GateContext:
    """一道门禁判定所需的全部输入，以及需要回写给编排器的产出。

    `orc` 是编排器实例（门禁经它调用已有的自研 / 台账 / 待确认方法，不在本模块
    复制任何判定逻辑）；其余字段按检查点逐步填充。
    """

    orc: Any
    requirement_id: str
    stage_id: str
    codebase_id: Optional[str] = None
    eff: Optional[Dict[str, Any]] = None
    stage: Optional[Dict[str, Any]] = None
    # exec 检查点中 review_scope 门禁的产出，放行后由编排器注入提示词。
    code_changes: str = ""
    review_scope_note: str = ""
    # 解析执行模式后由编排器回填（exec 检查点使用）：登录态门禁只对
    # 「shell + native（不走网关）执行器」生效——自研 / 网关模式不依赖 CLI 账号。
    stage_mode: str = "self"
    shell_cli: str = ""


@dataclass(frozen=True)
class StageGate:
    """一道独立门禁。

    name:       唯一标识，用于日志与测试对账；
    checkpoint: 所属执行检查点；
    check:      async (ctx) -> Optional[dict]；dict = 拦截事件，None = 放行。
    """

    name: str
    checkpoint: str
    check: Callable[[GateContext], Awaitable[Optional[Dict[str, Any]]]]


# ---------------------------------------------------------------- pipeline --

async def _stage_in_pipeline(ctx: GateContext) -> Optional[Dict[str, Any]]:
    """阶段必须存在于当前需求的有效管道中（已停用 / 不存在直接拦）。"""
    if ctx.stage_id not in ctx.eff["stages"]:
        return {"type": "banner", "text":
                f"⛔ 阶段 `{ctx.stage_id}` 不在当前需求的有效管道中（已停用或不存在）。"
                "请到「流程定制」中启用该阶段。"}
    return None


async def _untrusted_bindings(ctx: GateContext) -> Optional[Dict[str, Any]]:
    """绑定分支 ≠ 本地检出分支 → 拒绝运行（放在确认门之前）。"""
    untrusted = await ctx.orc._untrusted_bindings(ctx.requirement_id, ctx.codebase_id)
    if untrusted:
        detail = "、".join(
            f"{u.get('name') or u.get('id')}（检出 {u.get('local_branch') or '游离 HEAD'}"
            f" ≠ 绑定 {u.get('bound_branch') or '未指定'}）"
            for u in untrusted)
        return {
            "type": "binding_untrusted",
            "stage": ctx.stage_id,
            "bindings": untrusted,
            "message": (
                f"⛔ 代码可信门禁：{detail}。"
                "本次要读的是绑定分支的代码，但工作区检出的不是它——"
                "此状态下产出的调研 / 设计 / 契约结论不可信。"
                "请先切换到绑定分支（或修正需求里绑定的分支名）后重试。"
            ),
        }
    return None


async def _confirm_gate(ctx: GateContext) -> Optional[Dict[str, Any]]:
    """确认门：只看同一系统上游是否已确认（多系统互不阻塞）。"""
    gate = await ctx.orc.check_gate(ctx.requirement_id, ctx.stage_id,
                                    codebase_id=ctx.codebase_id, pipeline=ctx.eff)
    if not gate["ok"]:
        return {"type": "banner", "text":
                f"⛔ 确认门拦截：阶段 `{ctx.stage_id}` 依赖的未完成 / 未确认上游："
                f"{gate['missing']}。请先确认上游阶段。"}
    return None


# ----------------------------------------------------------------- prerun --

async def _pending_from_inputs(ctx: GateContext) -> Optional[Dict[str, Any]]:
    """上游已确认产出里的「待确认事项」必须先勾除。"""
    pending = await ctx.orc._pending_from_inputs(
        ctx.requirement_id, ctx.stage, ctx.codebase_id)
    if pending:
        return {
            "type": "blocked_pending",
            "stage": ctx.stage_id,
            "count": len(pending),
            "message": (
                f"⛔ 待确认事项门禁：检测到上游存在 {len(pending)} 项未确认事项，"
                "须先在对应阶段产出中确认 / 勾除（将 `- [ ]` 改为 `- [x]` 或删除该条目）后，"
                "再运行本阶段。"
            ),
            "items": pending,
        }
    return None


async def _own_pending(ctx: GateContext) -> Optional[Dict[str, Any]]:
    """本阶段产出尚有未勾选决策项时禁止「运行 / 重新运行」。"""
    own_pending = await ctx.orc.get_own_pending(
        ctx.requirement_id, ctx.stage_id, ctx.codebase_id)
    if own_pending:
        foreign = sum(1 for it in own_pending if it.get("codebase_id"))
        foreign_note = (
            f"（其中 {foreign} 项来自其它代码库绑定——该阶段待确认决策按需求级归属，"
            "换绑定运行无法绕过，须回到来源绑定或在此直接确认）"
            if foreign else ""
        )
        return {
            "type": "own_pending_blocked",
            "stage": ctx.stage_id,
            "count": len(own_pending),
            "message": (
                f"⛔ 待确认事项门禁：{ctx.stage.get('name', ctx.stage_id)} 产出尚有 "
                f"{len(own_pending)} 项未经人工确认的决策（含模型预勾选或自述已确认的条目，"
                f"须人工复核），请在卡片逐项确认后再运行或重新运行本阶段。{foreign_note}"
            ),
            "items": own_pending,
        }
    return None


async def _ledger_gate(ctx: GateContext) -> Optional[Dict[str, Any]]:
    """跨系统交互契约台账门禁（未闭环 / 未定稿条目不得进下游设计）。"""
    ledger_gate = await ctx.orc.check_ledger_gate(
        ctx.requirement_id, ctx.stage_id, ctx.codebase_id)
    if not ledger_gate["ok"]:
        cleared = bool(ledger_gate.get("cleared"))
        provisional = bool(ledger_gate.get("provisional"))
        pend = ledger_gate.get("pending_systems") or []
        # 未定稿与「条目未闭环」是两件事，文案与动作都不同：前者要先把那几家的 research
        # 跑完（契约还不成立），后者才去台账逐条确认（契约成立但没拍板）。
        if provisional:
            names = "、".join((s.get("name") or s.get("id") or "") for s in pend)
            message = (f"⛔ 跨系统交互契约尚未定稿：{names} 还没完成"
                       f"{ledger_gate.get('source_stage') or 'research'}调研。"
                       "此刻台账只有单侧依据，下游按它设计等于认可一份对端从未看过的契约——"
                       "请先跑完这些系统的调研并确认，台账会自动定稿。")
        elif cleared:
            message = f"⛔ 跨系统交互契约门禁：{ledger_gate['reason']}"
        else:
            message = (f"⛔ 跨系统交互契约门禁：台账中尚有 "
                       f"{len(ledger_gate['items'])} 条未闭环条目"
                       "（待确认 / 争议），须先在「跨系统交互契约」中逐条确认后再运行本阶段。")
        return {
            "type": "interaction_ledger_blocked",
            "stage": ctx.stage_id,
            "count": len(ledger_gate["items"]),
            "cleared": cleared,
            "provisional": provisional,
            "pending_systems": pend,
            "message": message,
            "items": ledger_gate["items"],
        }
    return None


# ------------------------------------------------------------------- exec --

async def _proxy_probe(ctx: GateContext) -> Optional[Dict[str, Any]]:
    """运行前代理探活（fail-fast）：同步探测必须在线程里跑。"""
    proxy_ok = await asyncio.to_thread(ctx.orc._probe_proxy)
    if not proxy_ok:
        return {"type": "banner", "text":
                "⛔ 本地 LLM 代理（LiteLLM，127.0.0.1:4000）未响应。\n"
                "   请先启动代理：`python run_litellm.py`（或 `bash start.sh`）。\n"
                "   若已启动仍报错，检查 4000 端口是否被占用、或代理日志是否异常"
                "（密钥未配置 / 上游不可达）。"}
    return None


async def _executor_login(ctx: GateContext) -> Optional[Dict[str, Any]]:
    """执行器本机登录态（native 且依赖 CLI 自身账号时）：未登录直接拦下并给出登录步骤。

    只认执行器描述符声明的 `auth_probe`（不按 cli 名字硬编码），且**仅**在
    `stage_mode == "shell"` 且未走网关时探测——自研 / 网关模式不依赖 CLI 账号。
    探测返回 None（超时 / 无法判定）一律放行：宁可让运行期自己报错，也不误拦正常阶段。
    """
    if ctx.stage_mode != "shell" or not ctx.shell_cli:
        return None
    ex = get_executor(ctx.shell_cli)
    if ex.auth_probe == "none" or uses_gateway(ex):
        return None
    exe = ex.resolve_executable()
    if not exe:
        return None
    auth = await probe_executor_login(ex, exe)
    if auth.get("logged_in") is not False:
        return None
    g = auth.get("guidance") or {}
    return {
        "type": "executor_login_required",
        "stage": ctx.stage_id,
        "executor": ex.id,
        "label": ex.label,
        "command": g.get("command") or (ex.bins[0] if ex.bins else ex.id),
        "hint": g.get("hint") or "",
        "steps": g.get("steps") or [],
        "message": g.get("text") or f"⛔ {ex.label} 尚未登录，请先在终端完成登录。",
    }


async def _build_sandbox_pending(ctx: GateContext) -> Optional[Dict[str, Any]]:
    """构建副本待处理：上次构建的隔离副本里还有未合入改动 → 拦下重跑（不记成运行失败）。

    为什么放门禁而不是让它抛异常：抛异常会落到「运行失败：上游阶段异常」的兜底归因，
    用户看到的是「上游有问题」，实际要处理的是本阶段的构建副本（合入绑定分支 / 丢弃副本）。
    判据与 `runners_shell._prepare_build_sandbox` 同一份（`build_sandbox.pending_for_build`），
    只对「写码阶段 + 执行器(shell)模式」生效——自研模式不经 worktree 副本，不拦。
    """
    if ctx.stage_mode != "shell" or not ctx.stage:
        return None
    from .stage_purpose import stage_writes_code
    if not stage_writes_code(ctx.stage):
        return None
    from .build_sandbox import pending_for_build, sandbox_enabled
    if not sandbox_enabled():
        return None
    try:
        binds = await ctx.orc.forge_db.list_codebase_bindings(ctx.requirement_id) or []
    except Exception as e:  # noqa: BLE001 —— 读绑定失败不误拦，交给执行前兜底
        logger.debug("读取代码库绑定失败（构建副本门禁跳过）: %r", e)
        return None
    valid = [cb for cb in binds
             if cb.get("local_path") and Path(cb["local_path"]).exists()]
    if not valid:
        return None
    pending = await asyncio.to_thread(
        pending_for_build, ctx.requirement_id, valid, ctx.codebase_id)
    if not pending:
        return None
    names = "、".join(
        str(p.get("name") or p.get("codebase_id") or "未命名系统") for p in pending)
    return {
        "type": "build_sandbox_pending",
        "stage": ctx.stage_id,
        "pending": pending,
        "message": (
            f"⛔ 构建副本待处理：上次构建的隔离副本中还有未合入的改动（{names}），"
            "本次运行已拦下以免覆盖丢失。请在构建阶段卡片的「构建副本（隔离区）」"
            "点击「合入绑定分支」或「丢弃副本」后再运行；原工程目录未被改动。"
        ),
    }


async def _review_scope(ctx: GateContext) -> Optional[Dict[str, Any]]:
    """评审范围：采集 git 变更并要求逐项确认要素（声明式 `review_scope: true`）。"""
    if ctx.stage.get("review_scope") is not True:
        return None
    # 分支信息来自需求绑定的代码库（requirement_codebases），不再单独维护评审配置
    pairs = await ctx.orc.collect_review_scope(
        ctx.requirement_id, with_diff=True, codebase_id=ctx.codebase_id)
    if not pairs:
        return {
            "type": "review_config_required",
            "stage": ctx.stage_id,
            "missing": ["codebase"],
            "message": ("⛔ 评审需要先绑定代码库并填写本地路径：请在导航条「代码库」中绑定本需求的 "
                        "git 仓库（含本地路径与分支），评审将自动按「整条分支 + 需求名称关键词」"
                        "确定评审范围。"),
        }
    collecteds: list = []
    for b, collected in pairs:
        if not collected.get("ok"):
            return {
                "type": "review_collect_failed",
                "stage": ctx.stage_id,
                "error": collected.get("error"),
                "message": f"⛔ 代码采集失败（{b.get('name') or b['local_path']}）：{collected.get('message')}",
            }
        collecteds.append(collected)
    # 评审范围确认门禁：4 个要素作为 review 阶段自身的待确认事项，须逐项确认
    try:
        scope_items, scope_state = await ctx.orc.resolve_review_scope_items(
            ctx.requirement_id, collecteds, codebase_id=ctx.codebase_id)
    except ValueError as e:
        return {
            "type": "review_collect_failed",
            "stage": ctx.stage_id,
            "error": str(e),
            "message": f"⛔ 自定义评审范围无法生效：{e}。请调整评审范围参数后重试。",
        }
    unconfirmed = [it for it in scope_items if not it.get("confirmed")]
    if unconfirmed:
        return {
            "type": "review_scope_unconfirmed",
            "stage": ctx.stage_id,
            "message": ("⛔ 评审范围待确认：build 已结束，请先在评审卡片确认本次评审范围"
                        "（代码分支 / 本地代码库地址 / 代码时间范围 / 提交记录匹配关键字）后，再运行评审。"),
            "items": unconfirmed,
            "all_items": scope_items,
        }
    # 用用户确认的自定义值覆盖自动解析值，写回 ctx 供编排器注入提示词。
    try:
        # 自定义值会同步触发 git 重采（红线 8：异步路径禁直调同步子进程）
        collecteds = await asyncio.to_thread(
            ctx.orc._apply_confirmed_scope_overrides, collecteds, scope_state)
    except ValueError as e:
        return {
            "type": "review_collect_failed",
            "stage": ctx.stage_id,
            "error": str(e),
            "message": f"⛔ 自定义评审范围无法生效：{e}。请调整评审范围参数后重试。",
        }
    if len(collecteds) == 1:
        collected = collecteds[0]
        ctx.code_changes = format_code_changes(collected)
        ctx.review_scope_note = (
            f"\n# 📦 评审范围：{collected['repo']} @ {collected['branch']}"
            f"（{collected.get('since') or '分支最早提交'} ~ {collected.get('until') or '当前'}）\n"
            f"# 匹配关键词：{', '.join(collected.get('keywords') or []) or '无（纳入全部提交）'}\n"
            f"# 时间窗内 {collected.get('total_commits')} 提交 → 匹配纳入 {collected.get('matched_commits')}"
            f"，排除 {collected.get('excluded_commits')}；"
            f"采集 {collected['commit_count']} 个提交、{collected['file_count']} 个文件变更"
            f"（+{collected['insertions']} / -{collected['deletions']} 行，跨提交累计）"
            + ("\n# ⚠️ diff 体积超限，已按「保留较新提交」截断，评审覆盖范围以实际注入内容为准"
               if collected.get("truncated") else "")
            + "\n\n"
        )
    else:
        ctx.code_changes = format_code_changes_multi(collecteds)
        tot_c = sum(c.get("commit_count", 0) for c in collecteds)
        ctx.review_scope_note = (
            f"\n# 📦 评审范围：{len(collecteds)} 个代码库（整条分支 + 需求名称关键词）\n"
            f"# 共采集 {tot_c} 个提交（详见下方各代码库分区）\n\n"
        )
    return None


# 唯一顺序声明：新增门禁在此登记一行即可，无需改 run_stage 主流程。
# 顺序必须与旧实现中门禁块的出现顺序一致，否则拦截优先级会静默改变。
GATE_CHAIN: tuple = (
    StageGate("stage_in_pipeline", CHECKPOINT_PIPELINE, _stage_in_pipeline),
    StageGate("untrusted_bindings", CHECKPOINT_PIPELINE, _untrusted_bindings),
    StageGate("confirm_gate", CHECKPOINT_PIPELINE, _confirm_gate),
    StageGate("pending_from_inputs", CHECKPOINT_PRERUN, _pending_from_inputs),
    StageGate("own_pending", CHECKPOINT_PRERUN, _own_pending),
    StageGate("ledger_gate", CHECKPOINT_PRERUN, _ledger_gate),
    StageGate("proxy_probe", CHECKPOINT_EXEC, _proxy_probe),
    StageGate("executor_login", CHECKPOINT_EXEC, _executor_login),
    StageGate("build_sandbox_pending", CHECKPOINT_EXEC, _build_sandbox_pending),
    StageGate("review_scope", CHECKPOINT_EXEC, _review_scope),
)


def gates_at(checkpoint: str) -> List[StageGate]:
    """按检查点取出有序门禁列表（顺序即 GATE_CHAIN 中的登记顺序）。"""
    return [g for g in GATE_CHAIN if g.checkpoint == checkpoint]


async def run_checkpoint(ctx: GateContext, checkpoint: str) -> Optional[Dict[str, Any]]:
    """依次执行该检查点的门禁；首个拦截事件即为结果，后续门禁不再执行。"""
    for gate in gates_at(checkpoint):
        event = await gate.check(ctx)
        if event is not None:
            logger.debug("阶段 %s 被门禁 %s 拦截（检查点 %s）",
                         ctx.stage_id, gate.name, checkpoint)
            return event
    return None
