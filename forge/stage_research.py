"""forge · research 阶段专属逻辑（基于代码事实的可行性预判定）。

以 Mixin 形式提供，由 StageOrchestrator 多重继承组合；依赖的共享实例属性
（self.state）由主类 __init__ 设置，仓库扫描走 StageRepoMixin。
"""

import re
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

from .stage_constants import _BRANCH_STOP


class StageResearchMixin:
    """research 阶段：扫描绑定代码库，预判定「已实现」结论档位。"""

    async def _realized_detection(self, requirement_id: str, codebase_id: str = None):
        """扫描绑定代码库，返回 (lines, all_roles, any_hit)。

        lines    为「已存在实现」清单行（不含强制结论指令）；
        all_roles 为这些类经 _class_role 推断出的业务角色集合；
        any_hit  表示是否命中任何特征实现。
        供「已实现」提示词注入与可行性结论系统预判定共用，避免重复遍历仓库。

        codebase_id：前端选中单一「系统」时传入，仅扫描该代码库（控制代码扫描范围）；
        为 None 时遍历全部绑定（兼容旧行为与「全部」汇总视图）。
        """
        try:
            binds = await self.state.forge_db.list_codebase_bindings(requirement_id)
        except Exception:
            binds = []
        if codebase_id:
            binds = [b for b in binds if b.get("id") == codebase_id]
        lines = ["# 代码库已存在的实现（强制前置，最高优先级）",
                 "以下类已真实存在于绑定代码库中，属于「已实现」范围。你在给出可行性结论、流程图、",
                 "代码定位时，必须直接使用这些真实类名与真实调度入口，严禁改写为「待新增」或臆造别名："]
        all_roles: set = set()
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
            p = Path(cb.get("local_path") or "")
            if not p.is_dir():
                continue
            # 三元组：第三项是 all_sources（全仓源码路径），此处只用关键类
            _, feature_classes, _ = self._walk_feature(p, tokens)
            if not feature_classes:
                continue
            any_hit = True
            lines.append(f"- 分支 {cb.get('branch') or '默认'}（{cb.get('name') or ''}）：")
            for rel, role, ext in feature_classes:
                lines.append(f"    · {Path(rel).stem}{ext}（{rel}）：{role}")
                if role:
                    all_roles.add(role)
        return lines, all_roles, any_hit

    async def _realized_implementation(self, requirement_id: str, codebase_id: str = None) -> str:
        """返回「代码库已存在的实现」摘要文本 + 系统强制结论引导，用于 research 提示词前置注入
        （约束区最前），强制模型采用真实类名、判定「已实现」，避免长 prompt 中 thinking 模型
        把已实现代码误判为待新建或臆造别名。无绑定 / 无特征包时返回空串。

        codebase_id：仅扫描选中的单一「系统」（与运行时扫描范围一致）。"""
        lines, all_roles, any_hit = await self._realized_detection(
            requirement_id, codebase_id=codebase_id)
        if not any_hit:
            return ""
        # 覆盖率引导：若已存在实现覆盖了需求的「主体编排链路」
        # （真实调度入口 + 编排同步服务 + 数据转换器），说明需求主体功能已在代码中落地，
        # 结论档位必须锁定为「已实现（主体已实现）」，剩余缺口只作细化，不得整体降级。
        core_present = (
            "调度任务（定时入口）" in all_roles
            and "编排服务（拉取→分类→转换→落库）" in all_roles
            and "数据转换器" in all_roles
        )
        if core_present:
            lines.append("")
            lines.append(
                "> 🔒 **系统强制可行性结论（最高优先级，禁止修改档位）**：上方「已存在实现」清单已覆盖"
                "需求的**主体编排链路**（真实调度入口 + 编排同步服务 + 数据转换器，通常还含外部接口"
                "客户端 / 通知回调）。这意味着需求主体功能已在代码库落地，本次调研可行性结论"
                "**必须锁定为「已实现（主体已实现）」**。"
                "你必须在下方「1. 可行性结论」的**第一行**一字不差地原样输出：\n"
                "> `判定结果：✅ 已实现（主体已实现）`\n"
                "随后展开理由与对照表。清单中的少量缺口（如枚举扩展 / 出站客户端对接 / 下游联动配置等）"
                "属细化级，只能在「需求功能点 ↔ 现有实现对照表」中标注为「部分实现 / 缺失」，"
                "**严禁**将整体结论改写为「可实现」「有条件实现」或「不可实现」。"
            )
        return "\n".join(lines)

    async def _realized_verdict(self, requirement_id: str, codebase_id: str = None) -> Optional[str]:
        """系统依据代码事实预判定可行性结论档位：当已存在实现覆盖需求主体编排链路时，
        返回锁定的档位「已实现（主体已实现）」；否则返回 None（交由模型据实判断，不强制）。

        codebase_id：仅依据选中单一「系统」的代码事实判定。"""
        _, all_roles, any_hit = await self._realized_detection(
            requirement_id, codebase_id=codebase_id)
        if not any_hit:
            return None
        core_present = (
            "调度任务（定时入口）" in all_roles
            and "编排服务（拉取→分类→转换→落库）" in all_roles
            and "数据转换器" in all_roles
        )
        return "已实现（主体已实现）" if core_present else None

    @staticmethod
    def _verdict_realized(text: str) -> bool:
        """粗略判断草稿的可行性结论是否已被模型正确表达为「已实现」。"""
        # 取「可行性结论」章节（第一章）内容做判定，避免被后文对比讨论干扰。
        m = re.search(r"可行性结论[^\n]*\n(.*?)(?=\n##\s|\Z)", text, re.S)
        sec = m.group(1) if m else text[:1500]
        # 明确的「已实现」结论表述 → 视为正确
        if re.search(r"(判定结果|判定|结论)[：:]\s*\*?✅?\s*已实现|已实现（主体已实现）|主体已实现", sec):
            return True
        # 模型把档位写成其它三档之一 → 视为偏离
        if re.search(r"(判定结果|判定|可行性结论|结论)[：:]\s*\*?(可实现|有条件实现|不可实现)", sec):
            return False
        # 兜底：章节里出现「已实现」字样即视为已正确表达
        return "已实现" in sec

    @staticmethod
    def _prepend_verdict_banner(full: str, verdict: str) -> str:
        """当模型偏离系统判定时，强制把结论纠正为系统权威档位：

        ① 替换正文中模型写错的档位行（首条命中，兼容「判定：可实现」「🟡 有条件实现」等各种前缀），
           消除正文与系统结论的矛盾；
        ② 顶部追加系统权威横幅（覆盖任何残留措辞），确保人工一眼确认正确档位。
        """
        # ① 纠正正文首条错误档位表述（可选 ** + 可选状态 emoji + 可选前缀词 + 档位关键词）
        pat = re.compile(
            r"(?:\*{0,2})?"                     # 前置加粗 **（可能紧贴 emoji/关键词）
            r"(?:[✅🟡🔴🟢⚠️]\s*)?"            # 可选状态 emoji
            r"(?:\*{0,2}\s*)?"                   # 可选加粗 **
            r"(?:判定结果|判定|结论|可行性结论)?"    # 可选前缀词
            r"\s*[：: ]*\*{0,2}\s*"              # 分隔符（：/ : / 空格）
            r"(可实现|有条件实现|不可实现)"          # 档位关键词（捕获）
            r"([^\n]*)"                          # 行内尾随（捕获）
        )
        new_full, n = pat.subn(
            lambda m: "**" + verdict + "**" + m.group(2).rstrip("*"), full, count=1
        )
        # 兜底：消除可能残留的多余星号（如 **** → **）
        new_full = new_full.replace("****", "**").replace("***", "**")
        # ② 顶部权威横幅
        banner = (
            "> 🔒 **系统依据代码事实自动判定（权威，覆盖下文任何措辞）**：本需求可行性结论 = "
            f"**{verdict}** —— 绑定代码库中已存在覆盖需求主体功能的真实实现，"
            "人工确认时请以本系统结论档位为准。\n\n"
        )
        return banner + new_full
