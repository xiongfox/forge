"""research 阶段的代码事实判定（试点：组合式服务，不再是 Mixin）。

## 为什么拆出来

`StageResearchMixin` 原本是 12 个 Mixin 之一，方法体里靠 `self.state.forge_db` 取绑定、
靠 `self._walk_feature` 扫仓库——依赖是**隐式**的：读代码得先知道这套 Mixin 组合长什么样，
写测试得先构造一个能跑 `__init__` 的编排器。

这里把同一份逻辑写成普通类，两个依赖从构造函数进来：

```python
svc = ResearchService(db=fake_db, walk_feature=fake_walk)
lines, roles, hit = await svc.realized_detection("req:1")
```

好处是具体的：这个服务不需要 DB、不需要 LLM、不需要编排器，测试直接给两个桩就能跑全部分支
（见 `tests/test_research_service.py`）。

## 迁移方式

`StageResearchMixin` 保留为**薄转发层**，方法名与签名一字不改，因此 `stage_orchestrator` /
`runners_doc` / `runners_shell` 的调用点无需改动。这是有意的：

- 现在拿到的是「实现可独立测试 + 依赖显式」，而不是一次大爆炸式改名；
- 等其余关注点也搬完后，转发层可以整块删除，调用方那时再一次性改成注入服务。

## 判据来源

「已存在实现」是否覆盖需求主体编排链路的三角判据（调度任务 / 编排服务 / 数据转换器）
是**业务规则**。该三角只描述**入站拉取**链路；出站履约 / 推送类需求命中它时不得锁定
档位——方向门禁统一在 `_direction_conflict`，prompt 注入在这里判定，不要在两处各判一套。

## 为什么没有 `realized_verdict`（2026-11-22）

曾有一个「系统预判档位」纯函数 `realized_verdict`，M1 最小 loop 改造删掉
`prepend_verdict_banner`（正则强制改写结论）后，它就**不再被任何生产路径调用**——
只剩方法体与测试桩。真模型验证（`docs/assertion-loop-verification-2026-11-21.md`）
进一步表明：弱模型在方向冲突上不可靠、`_core_roles_present` 只看角色不看业务对象，
「系统预判档位」这个抽象本身既多余又有盲区。故整体删除，不留死代码。
档位判断统一交给模型基于代码事实自行判定 + R2 断言级自查核对。
"""

import re
from pathlib import Path
from typing import Any, Callable, List, Optional, Set

from .repo_state import local_dir
from .stage_constants import _BRANCH_STOP


def _default_walk_feature():
    """默认仓库扫描实现（延迟导入，避免服务层在 import 期就拉进 repo 模块）。"""
    from .stage_repo import StageRepoMixin

    return StageRepoMixin._walk_feature


# 主体编排链路的三个角色：三者齐备才锁定「已实现（主体已实现）」
CORE_ORCHESTRATION_ROLES = (
    "调度任务（定时入口）",
    "编排服务（拉取→分类→转换→落库）",
    "数据转换器",
)


def _core_roles_present(roles) -> bool:
    """已存在实现是否覆盖需求主体编排链路（三角判据，内置默认角色）。

    服务实例请用 `self._core_roles_present`（尊重配置覆盖）。"""
    return all(r in roles for r in CORE_ORCHESTRATION_ROLES)


# 出站履约 / 推送类需求的意图信号。与「从外部拉取渠道订单同步入站」动作方向相反。
_OUTBOUND_INTENT_MARKERS = (
    "履约", "配送单", "生产履约", "推送", "下发", "出站", "推给", "同步至", "同步到",
)
# 入站拉取链路的角色信号（CORE_ORCHESTRATION_ROLES 的「编排服务（拉取→…）」即属此类）
_INBOUND_ROLE_MARKERS = ("拉取", "同步入站", "渠道订单同步")


def _direction_conflict(requirement_text: str, roles) -> bool:
    """需求要求出站履约 / 推送、但命中链路是入站拉取型 → 不得锁定「已实现」。

    真实事故：需求要求把配送单推给外部渠道做生产履约，系统却拿历史「渠道订单同步」
    （定时拉取 → 同步 → 转换 → 落库）的三角角色锁定「已实现」，还逐字注入
    「必须锁定档位」的强制结论，模型只能照抄，重启重跑也不会变。

    这里是**保守解锁**：只撤销系统强制，不反向强判「可实现」；最终档位由模型按
    prompt 正文《「已实现」判定强制规则》的语义等价门禁自行判定。
    """
    if not requirement_text or not _core_roles_present(roles):
        return False
    outbound = any(k in requirement_text for k in _OUTBOUND_INTENT_MARKERS)
    inbound_chain = any(
        any(m in r for m in _INBOUND_ROLE_MARKERS) for r in roles
    )
    return outbound and inbound_chain


class ResearchService:
    """research 阶段：扫描绑定代码库，预判定「已实现」结论档位。

    db:          需要 `list_codebase_bindings(requirement_id)`（ForgeDB 或其桩）
    walk_feature: `(path, tokens) -> (feature_files, feature_classes, all_sources)`，
                  缺省用 `StageRepoMixin._walk_feature`
    """

    def __init__(self, db: Any = None,
                 walk_feature: Optional[Callable] = None, *,
                 core_roles: Optional[List[str]] = None,
                 outbound_intent_markers: Optional[List[str]] = None,
                 inbound_role_markers: Optional[List[str]] = None) -> None:
        """业务角色 / 意图信号可由 sdlc.yaml `policies.realized_detection` 覆盖。

        这三个常量原本硬编码在通用层（2026-12-06 评审 P1-9）：换一个业务域部署，
        「调度任务 / 编排服务 / 数据转换器」这套角色名就变成死配置。现改为
        构造参数注入，缺省回落内置默认（零配置行为不变）。
        """
        self._db = db
        self._walk = walk_feature or _default_walk_feature()
        self._core_roles = tuple(core_roles) if core_roles else CORE_ORCHESTRATION_ROLES
        self._outbound_markers = tuple(outbound_intent_markers) if outbound_intent_markers else _OUTBOUND_INTENT_MARKERS
        self._inbound_markers = tuple(inbound_role_markers) if inbound_role_markers else _INBOUND_ROLE_MARKERS

    def _core_roles_present(self, roles) -> bool:
        """三角判据（实例版）：角色清单来自构造参数（可被配置覆盖）。"""
        return all(r in roles for r in self._core_roles)

    def _direction_conflict(self, requirement_text: str, roles) -> bool:
        """链路方向核对（实例版）：出站意图 × 入站角色信号，清单同上可覆盖。"""
        if not requirement_text or not self._core_roles_present(roles):
            return False
        outbound = any(k in requirement_text for k in self._outbound_markers)
        inbound_chain = any(any(m in r for m in self._inbound_markers) for r in roles)
        return outbound and inbound_chain

    async def _requirement_text(self, requirement_id: str) -> str:
        """读需求名 + 正文用于链路方向核对；读不到返回空串（保持旧行为，不阻断调研）。"""
        if self._db is None:
            return ""
        try:
            rec = await self._db.get_requirement(requirement_id)
        except Exception:
            return ""
        if not isinstance(rec, dict):
            return ""
        return f"{rec.get('name') or ''}\n{rec.get('content') or ''}"

    # ---------------- 核心扫描 ----------------

    async def realized_detection(self, requirement_id: str,
                                 codebase_id: str = None):
        """扫描绑定代码库，返回 (lines, all_roles, any_hit)。

        lines     为「已存在实现」清单行（不含强制结论指令）；
        all_roles 为这些类经 _class_role 推断出的业务角色集合；
        any_hit   表示是否命中任何特征实现。
        供「已实现」提示词注入与可行性结论系统预判定共用，避免重复遍历仓库。

        codebase_id：前端选中单一「系统」时传入，仅扫描该代码库（控制代码扫描范围）；
        为 None 时遍历全部绑定（兼容旧行为与「全部」汇总视图）。
        """
        try:
            binds = await self._db.list_codebase_bindings(requirement_id)
        except Exception:
            binds = []
        if codebase_id:
            binds = [b for b in binds if b.get("id") == codebase_id]
        lines = ["# 代码库已存在的实现（强制前置，最高优先级）",
                 "以下类已真实存在于绑定代码库中，属于「已实现」范围。你在给出可行性结论、流程图、",
                 "代码定位时，必须直接使用这些真实类名与真实调度入口，严禁改写为「待新增」或臆造别名："]
        all_roles: Set[str] = set()
        any_hit = False
        if not binds:
            return lines, all_roles, any_hit
        # 特征词：绑定名 / 分支名拆词素（剔除仓库根名通用片段，如 jy-base-oms 的 base/oms）
        tokens: List[str] = []
        for cb in binds:
            _root_name = (cb.get("local_path") or "").rstrip("/").rsplit("/", 1)[-1].lower()
            for src in (cb.get("name"), cb.get("branch")):
                if not src:
                    continue
                for seg in re.split(r"[_\-/.\s]+", str(src)):
                    s = seg.lower()
                    if len(s) >= 3 and s not in _BRANCH_STOP and s not in _root_name:
                        tokens.append(s)
        for cb in binds:
            # local_dir 而非 Path(x or "")：后者在 local_path 为空时得到当前目录，
            # 会把 forge 自己的源码当成该系统的实现来判定（见 repo_state.local_dir）。
            p = local_dir(cb.get("local_path"))
            if p is None:
                continue
            # 三元组：第三项是 all_sources（全仓源码路径），此处只用关键类
            _, feature_classes, _ = self._walk(p, tokens)
            if not feature_classes:
                continue
            any_hit = True
            lines.append(f"- 分支 {cb.get('branch') or '默认'}（{cb.get('name') or ''}）：")
            for rel, role, ext in feature_classes:
                lines.append(f"    · {Path(rel).stem}{ext}（{rel}）：{role}")
                if role:
                    all_roles.add(role)
        return lines, all_roles, any_hit

    # ---------------- 提示词注入 ----------------

    async def realized_implementation(self, requirement_id: str,
                                     codebase_id: str = None) -> str:
        """返回「代码库已存在的实现」摘要文本 + 代码事实提示，用于 research 提示词前置注入
        （约束区最前）。只陈述代码库真实存在的类与角色（**事实**），不命令模型判定某档位
        （2026-11-21 起移除「🔒 系统强制结论」注入）。无绑定 / 无特征包时返回空串。

        codebase_id：仅扫描选中的单一「系统」（与运行时扫描范围一致）。"""
        lines, all_roles, any_hit = await self.realized_detection(
            requirement_id, codebase_id=codebase_id)
        if not any_hit:
            return ""
        text = await self._requirement_text(requirement_id)
        if self._direction_conflict(text, all_roles):
            # 保守解锁：命中入站链路但需求是出站 → 撤销强制档位，交回模型按语义门禁判。
            lines[0] = "# 代码库已存在的实现（链路方向待核对）"
            lines[1] = (
                "以下类真实存在于绑定代码库中，但**业务动作方向未必与本次需求一致**，"
                "不得仅凭同名渠道 / 链路齐全即作为「已实现」依据："
            )
            lines.append("")
            lines.append(
                "> ⚠️ **链路方向一致性告警（必须由你核对）**：上方命中的是"
                "「定时拉取 → 同步 → 转换 → 落库」的**入站**链路，而本需求描述的是"
                "**出站履约 / 推送**类目标，二者业务动作方向相反。"
                "请按提示词正文《「已实现」判定强制规则》的「同名异业务隔离」处理："
                "在对照表单列该历史实现、写明「为何不作为本次已实现依据」，"
                "并如实写出本次真正缺的出站动作 / 对象 / 链路。"
                "本次档位**不由系统锁定**，须由你据实判定。"
            )
            return "\n".join(lines)
        # 事实陈述（非命令）：上方清单已覆盖「主体编排链路」时，只陈述「代码库已存在
        # 覆盖主体链路的真实实现」这一**事实**，不再命令模型「必须锁定档位」。
        # 档位由模型依据事实 + 提示词正文《「已实现」判定强制规则》自行判定。
        # （2026-11-21 改造：原「🔒 系统强制可行性结论（禁止修改档位）」命令式注入在此删除，
        #   改为纯事实陈述——确定性命令会掩盖模型根本没读懂事实的随机性错误，
        #   正确做法是给足事实、让模型自己判，再由断言级自查兜底。）
        if self._core_roles_present(all_roles):
            lines.append("")
            lines.append(
                "> 📋 **代码事实提示**：上方「已存在实现」清单覆盖了需求描述的"
                "**主体编排链路**（真实调度入口 + 编排同步服务 + 数据转换器，通常还含外部接口"
                "客户端 / 通知回调）。这是代码库的客观事实，供你判定可行性档位时参考："
                "若这些实现与需求的动作 / 对象 / 目的经《「已实现」判定强制规则》的"
                "语义等价门禁核对一致，则结论应为「已实现（主体已实现）」；"
                "若经核对不一致（如同名异业务），则如实判「可实现 / 需新建」。"
                "最终档位由你依据事实与门禁自行判定，系统不做强制。"
            )
        return "\n".join(lines)

    # ---------------- 无状态处理 ----------------
    # 说明（2026-11-21 改造）：
    # `verdict_realized`（判断草稿是否已正确表达「已实现」）与 `prepend_verdict_banner`
    # （正则强制改写结论）已随最小 loop 改造删除——它们曾是「确定性错误掩盖随机性错误」的
    # 事后补丁。档位判据现由 R2 断言级自查（`runners_doc._run_assertion_self_check`）承接，
    # 只核对、不改写。
    # 说明（2026-11-22）：`realized_verdict`（系统预判档位）也已删除——它在 M1 改造后
    # 已无生产调用者，仅剩死方法与测试桩。保留的 `_direction_conflict` /
    # `_core_roles_present` 仍被 `realized_implementation` 的提示词注入使用，不是死代码。


__all__ = ["ResearchService", "CORE_ORCHESTRATION_ROLES"]
