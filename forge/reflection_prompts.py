"""反思提示词组装：system prompt 纪律、产出章节抽取、反思提示词/修复反馈块/控制台渲染。

由 stage_reflection.py 机械拆分而来；方法体零改写。
"""

import re

from typing import Dict, Any, List, Optional

from .stage_constants import is_pending_heading, is_confirmed_heading
from .stage_sections import validate_required_sections
from .pending_text import split_confirmed_by_source

# 独立评审纪律（strict_evidence 开启时追加到 system prompt）。
#
# 生产级清单红线：禁止「生成者自评」。即便裁判模型与生成模型相同，也必须切断
# 「作者自述 → 直接放行」的捷径——否则反思会退化为对产出文字的复述，失去验收价值。
# 具体做法：把「作者自我评价」明确排除在证据之外，要求 met=true 必须有可定位依据；
# 唯一豁免是【人工逐项确认的结论】——用户逐条点过确认的才算，作者自己在产出里写的
# `- [x]` 同样属自述，不享受该豁免（否则作者一行自声明即可让自己的验收项通过）。
_STRICT_EVIDENCE_DISCIPLINE = (
    "\n\n# 独立评审纪律（本次强制，违反即视为评审无效）\n"
    "- 你与产出作者**不共享上下文**：正文里的**自我评价**（如「已完成」「已覆盖」"
    "「符合要求」「已实现」「已支持」）**不构成证据**，不得据此判定 met=true；\n"
    "- 每条 met=true 必须在 comment 中给出产出里**可定位**的具体依据"
    "（章节标题 / 表格行 / 清单条目 / 代码或命令输出）；无法定位到具体内容时，"
    "必须判 met=false，并在 comment 中注明「无法定位依据」；\n"
    "- 唯一豁免：依据来自【人工逐项确认的结论】时，可直接引用该确认项（那是用户逐条"
    "拍板的既定事实），无需重复定位其正文；【模型自声明的已确认事项】**不享受**该豁免，"
    "它必须按上面的规则在正文里定位依据；\n"
    "- 不得因产出篇幅长、措辞专业、结构完整而放宽实质判定；判定只看「标准是否真被满足」。"
)


def _reflection_system_prompt(strict_evidence: bool = True) -> str:
    """组装反思评审员的 system prompt（严格证据纪律可按配置关闭）。"""
    return _REFLECTION_SYSTEM + (_STRICT_EVIDENCE_DISCIPLINE if strict_evidence else "")


def _extract_sections(full: str, is_match, max_chars: Optional[int] = 1800) -> str:
    """从阶段产出中抽取所有标题命中 `is_match(title)` 的章节区块（标题行 + 其下内容，直到下一个
    Markdown 标题为止），供反思评审员聚焦文档**自声明的事实**。

    `is_match` 传 `is_pending_heading` / `is_confirmed_heading`（章节性质判据唯一入口，
    标题先归一剥括注再匹配，避免「设计约束（来自已确认决策）」被当成已确认章节）。

    multi_doc 阶段（如设计阶段）的多个子阶段都会产出同类章节（例如 system_architect
    的后端决策、frontend_prototype 的前端结论），因此这里**抽取全部**区块而非仅首个，
    否则会漏掉某些子阶段的声明。
    """
    if not full:
        return ""
    lines = full.splitlines()
    blocks: list = []
    cur = None
    cur_level = 0  # 当前区块起始标题的 # 级数
    for ln in lines:
        hm = re.match(r"^(#{1,6})\s+(.*)$", ln)
        if hm:
            level = len(hm.group(1))
            title = hm.group(2)
            if is_match(title):
                # 命中目标章节标题：结束上一区块，开启新区块
                if cur is not None:
                    blocks.append("\n".join(cur).strip())
                cur = [ln]
                cur_level = level
                continue
            # 非目标标题：仅当级数 <= 区块起始级数时才结束当前区块
            # （更深一级的子标题如「### 9.1」属于本区块，须保留其内容）
            if cur is not None and level <= cur_level:
                blocks.append("\n".join(cur).strip())
                cur = None
                cur_level = 0
            if cur is not None:
                cur.append(ln)
            continue
        if cur is not None:
            cur.append(ln)
    if cur is not None:
        blocks.append("\n".join(cur).strip())
    blocks = [b for b in blocks if b]
    if not blocks:
        return ""
    text = "\n\n".join(blocks).strip()
    if max_chars and len(text) > max_chars:
        text = text[:max_chars] + "\n…(已截断)"
    return text


def _extract_pending_section(full: str, max_chars: int = 1800) -> str:
    """抽取全部「待确认事项」区块（仅仍待用户拍板的开放决策点），供反思评审员了解
    本阶段**仍待确认**的事项。已闭环结论请走 `_extract_confirmed_section`。"""
    return _extract_sections(full, is_pending_heading, max_chars)


def _extract_confirmed_section(full: str, max_chars: Optional[int] = 1800) -> str:
    """抽取全部「已确认事项」区块原文（**含模型自声明**）。

    只负责取文本，不判来源：`_build_reflection_prompt` 会再把结果交给
    `pending_text.split_confirmed_by_source`，按「人工逐项确认 / 模型自声明」分栏。
    直接把整章当正向证据是本模块 2026-11-30 修掉的漏洞（作者补一行 `- [x]` 即可自证）。
    """
    return _extract_sections(full, is_confirmed_heading, max_chars)

# 反思评审员的 system prompt：用 system_prompt_override 注入，避免依赖 agents.yaml
# 是否注册了对应角色（缺省时 _system_prompt 返回空串，也能正常工作）。
_REFLECTION_SYSTEM = (
    "你是一名严谨的软件产研验收评审员，擅长依据明确的验收标准，对一份阶段产出做"
    "客观、逐条的反思检查。你的判断只依据给定的验收标准、阶段产出本身，以及"
    "**用户在阶段卡片上逐条确认过的结论**——后者是既定事实，可作为判定对应验收标准"
    "已满足的**正向证据**，若验收标准已被某条确认结论覆盖，应判 met=true 并引用该"
    "确认项；产出作者自己写下的「已确认事项」只是**自述**，不是事实，必须回正文核对。"
    "你的判断不臆测缺失内容，也不因表述漂亮而放宽判定。你严格按要求的 JSON"
    "结构输出，不附加多余文字。"
    "若存在【客观验证结果】，那是系统实际执行命令得到的**事实证据**，必须作为判定依据："
    "例如构建/编译未通过时，「本地构建/编译通过」这一验收标准必须判定为 met=false；"
    "自动化测试未通过时，「已执行自动化测试」「通过率达标」等验收标准必须判定为 met=false，"
    "并在反思中明确点出其违反，不得因文字描述漂亮而放宽。"
)

# 整体结论 → 中文标签（供控制台 Markdown 与看板徽章共用口径）
_OVERALL_LABEL = {
    "pass": "通过",
    "partial": "部分满足",
    "fail": "未满足",
    "unknown": "未知",
}

class ReflectionPromptsMixin:
    def _change_evidence_from_changes(
            self, changes: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """把 `changed_files` 结构规范成反思证据列表（按代码库分组）。

        数据来源必须是系统 git 检测结果（运行期 `run.build_changes` 或落库的
        `stage_state.changed_files`），**绝不能**从模型正文自述拼出来——否则又把
        「作者自证」喂回给评审员。`checked` 不为真时返回空列表（没检测过 ≠ 0 变更）。
        """
        if not isinstance(changes, dict) or not changes.get("checked"):
            return []
        repos = changes.get("per_repo")
        if isinstance(repos, list) and repos:
            out: List[Dict[str, Any]] = []
            for r in repos:
                if not isinstance(r, dict):
                    continue
                out.append({
                    "repo": str(r.get("repo") or r.get("name") or ""),
                    "added": list(r.get("added") or []),
                    "modified": list(r.get("modified") or []),
                    "deleted": list(r.get("deleted") or []),
                })
            return out
        return [{
            "repo": "",
            "added": list(changes.get("added") or []),
            "modified": list(changes.get("modified") or []),
            "deleted": list(changes.get("deleted") or []),
        }]

    def _render_change_evidence(
            self, change_evidence: Optional[List[Dict[str, Any]]]) -> str:
        """把 git 变更实证渲染成反思提示词区块（无检测结果时为空串）。"""
        if not change_evidence:
            return ""
        lines: List[str] = []
        for item in change_evidence:
            if not isinstance(item, dict):
                continue
            repo = str(item.get("repo") or "")
            added = [str(x) for x in (item.get("added") or []) if str(x or "").strip()]
            modified = [str(x) for x in (item.get("modified") or []) if str(x or "").strip()]
            deleted = [str(x) for x in (item.get("deleted") or []) if str(x or "").strip()]
            lines.append(f"## 代码库：{repo or '（未命名）'}")
            lines.append(f"- 新增 {len(added)} 个 / 修改 {len(modified)} 个 / 删除 {len(deleted)} 个")
            for label, arr in (("新增", added), ("修改", modified), ("删除", deleted)):
                for p in arr:
                    lines.append(f"  - {label}：{p}")
        if not lines:
            return ""
        return (
            "\n# 代码变更客观事实（由系统对构建工作区执行 git 状态检测得到，属于**不可质疑的事实证据**）\n"
            + "\n".join(lines) + "\n"
            "说明：以上清单由系统 git 检测真实生成，代表本轮构建**已实际落盘**的文件（或经检测确认 "
            "0 变更）。判定「是否完成代码修改」「改动落点与方案是否一致」「是否擅自扩大范围」时，"
            "必须以上述清单与正文逐项对照为依据：清单里有对应文件且正文说明一致即应判 met=true。\n"
            "**不得**仅凭产出里模型自写的「已完成」判 met=true，也**不得**仅凭历史轮次遗留的确认"
            "文案（如旧一轮曾出现的「写权限被拒 / 代码未落地」）断言本轮代码未落地——若本清单显示"
            "确有新增/修改文件，说明权限与落盘问题已不存在，必须以本清单为准逐项核验；只有本清单"
            "显示 0 变更时，才可认定代码未落地。\n\n"
        )

    def _build_reflection_prompt(
        self,
        stage: dict,
        full: str,
        acceptance: List[str],
        verifications: List[Dict[str, Any]] = None,
        codebase_count: int = -1,
        focus_criteria: List[str] = None,
        decision_note: str = "",
        human_items: Optional[List[str]] = None,
        change_evidence: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        stage_name = stage.get("name") or stage.get("id")
        # 局部重验（决策确认后）：只把上一轮「未达标」的标准交给评审员重新判定，
        # 已通过的标准不重判、不受本轮影响；常规运行则判定全部验收标准。
        focus = [str(c).strip() for c in (focus_criteria or []) if str(c).strip()]
        criteria = focus or acceptance
        crit = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(criteria))
        local_block = ""
        if focus:
            local_block = (
                "# 本轮是【局部重验】（只重判上一轮未通过的部分）\n"
                f"本轮**仅**对下列 {len(focus)} 条上一轮验收未通过的验收标准重新判定；"
                "其余标准上一轮已判为满足，本轮**不输出、也不得改判**。\n\n"
            )
        decision_block = ""
        if decision_note:
            decision_block = (
                "# 用户刚闭环的决策（本轮重验新增的事实依据）\n"
                + decision_note.strip() + "\n\n"
                "上一轮判定发生时该决策尚未闭环。请基于这一新事实重新审视每条未达标项："
                "**仅当**该决策确实使对应验收标准得到满足（结论已明确 / 原缺失内容已闭环）时"
                "才改判 met=true，并在 comment 中明确引用该决策；若决策与该标准无关、或仍不足以"
                "使其满足，必须维持 met=false 并说明原因。**严禁**因为用户点了确认就一律放宽判定。\n\n"
            )
        # 章节契约（确定性结构校验）：本阶段声明了 required_sections 时，先把结构项结果算出来，
        # 作为证据注入反思——让 LLM 不再消耗判断力在「有没有这章」上，只对实质内容质量做判定，
        # 模糊度与判定漂移双降（结构项不再随反思波动）。
        section_block = ""
        sections = validate_required_sections(stage, full) if stage.get("required_sections") else []
        if sections:
            slines = []
            for s in sections:
                mark = "✅" if s["ok"] else "❌"
                if s["ok"]:
                    slines.append(f"- {mark} 章节契约[{s['id']}]")
                else:
                    slines.append(f"- {mark} 章节契约[{s['id']}]（缺失：{s['guidance']}）")
            section_block = (
                "# 章节结构项（已由系统确定性校验，请勿重复判定其存在性）\n"
                + "\n".join(slines) + "\n"
                "你只需评审各项的**实质内容质量**（结论对不对、对照全不全、影响评估深不深），"
                "对结构缺失项无需重复判定其存在性——这是由章节契约门禁负责的结构检查，"
                "若结构项缺失，对应验收标准应直接判 met=false 并引用门禁给出的 guidance。\n\n"
            )
        # 已确认事项按**来源**分栏（2026-11-30）：只有人工逐项确认过的条目算正向证据。
        # 模型自己在产出里写的 `- [x]` 只是自我声明——若一并当既定事实，作者补一行
        # 「- [x] 已完成代码分析」就能把硬性验收项判成 met=true（自己给自己判卷）。
        confirmed_text, self_declared_text = split_confirmed_by_source(
            _extract_confirmed_section(full, max_chars=None), human_items or [])
        pending_text = _extract_pending_section(full)
        confirmed_block = (
            "# 本阶段【人工逐项确认的结论】（用户在阶段卡片上**逐条点过确认**的决策，属于"
            "既定事实，可作为判定对应验收标准已满足的**正向证据**——若某条验收标准已被这些"
            "确认结论覆盖，应判 met=true 并引用对应确认项作为依据）\n"
            + (confirmed_text + "\n\n" if confirmed_text
               else "（无：本阶段没有任何「人工逐项确认」记录）\n\n")
        )
        self_declared_block = (
            "# 本阶段【模型自声明的已确认事项】（产出作者自己写在「已确认事项」里的 `- [x]`，"
            "**未经人工逐项确认，不是外部事实**）\n"
            + (self_declared_text + "\n\n" if self_declared_text else "（无）\n\n")
            + "对这一段的要求：**不得仅凭这些自声明把验收标准判为 met=true**。必须回到"
            "【阶段产出】正文核对声明所指的内容是否真实存在、是否足以满足该条标准；"
            "正文里找不到对应内容、或只有结论式断言而无事实支撑时判 met=false，并在 comment "
            "中指出「仅自声明、正文无对应依据」。\n\n"
        )
        pending_block = (
            "# 本阶段【待确认事项】（从产出抽取的「待确认事项」区块；这些是**仍需决策**的"
            "开放点，评审时仅作上下文参考，不影响「已确认范围」的验收判定）\n"
            + (pending_text + "\n\n" if pending_text else "")
        )
        verifications_text = ""
        if verifications:
            vlines = []
            for v in verifications:
                res = "通过 ✅" if v.get("passed") else "未通过 ❌"
                vlines.append(f"- [{v.get('label')}]：{res}")
                if v.get("command"):
                    vlines.append(f"  执行命令：`{v['command']}`")
                if v.get("detail"):
                    vlines.append(f"  输出摘要：\n```\n{v['detail']}\n```")
            verifications_text = (
                "\n# 客观验证结果（由系统实际执行命令得到，属于事实证据，**不可质疑**；"
                "请据此如实判定对应验收项——例如构建/编译未通过时，「本地构建/编译通过」"
                "这一验收标准**必须**判定为 met=false；自动化测试未通过时，「已执行自动化测试」"
                "「通过率达标」等验收标准**必须**判定为 met=false，并在对应验收项的 comment 中"
                "明确点出违反了该标准；不要仅依据文字描述就放宽判定。\n"
                + "\n".join(vlines) + "\n"
            )
        # 单系统豁免规则：绑定 <2 个系统时，「跨代码库数据交互 / 跨系统契约专章」类验收项
        # 前提不成立（不存在系统间交互），明确告知评审员判为 N/A（满足），避免机械地按
        # 「强制项」三字把仅多系统才适用的要求误判为缺失。
        if codebase_count == 1:
            single_block = (
                "\n# 重要·单系统场景豁免规则\n"
                "当前需求**仅绑定了 1 个代码库系统（单系统）**。\n"
                "- 任何以「当绑定多个代码库时」开头、或明确要求「跨代码库数据交互」专章 / "
                "「跨系统交互契约台账」的验收标准，**其前提（存在多个系统之间的交互）不成立**，"
                "在单系统场景下该条**不适用（N/A）**。\n"
                "- 你必须将这些验收标准**判定为 met=true**（视为已满足 / 范围不适用），并在 comment "
                "中注明「不适用（单系统，无跨系统交互）」；**严禁**把它们判为 met=false 或标注为"
                "「缺失强制项 / 违反强制项」。\n"
                "- 单系统只要求聚焦本仓库内跨模块 / 跨服务的调用关系（若产出已覆盖即可判满足）。\n\n"
            )
        elif codebase_count >= 2:
            single_block = (
                "\n# 多系统场景提示\n"
                f"当前需求绑定了 {codebase_count} 个代码库系统（多系统），涉及「跨代码库数据交互」"
                "专章 / 跨系统契约的验收标准**正常适用**，须严格判定其是否满足。\n\n"
            )
        else:
            single_block = ""
        change_block = self._render_change_evidence(change_evidence)
        return (
            local_block + decision_block
            + f"你是「{stage_name}」阶段的验收评审员。请严格依据下列【验收标准】，并**综合结合**"
            f"本阶段产出的【人工逐项确认的结论】【模型自声明的已确认事项】与【待确认事项】，"
            f"对【阶段产出】进行反思检查，"
            f"逐条判定验收标准是否满足。\n\n"
            f"【验收标准】（共 {len(criteria)} 条）\n{crit}\n\n"
            f"【阶段产出】\n<OUTPUT>\n{full}\n</OUTPUT>\n\n"
            f"{section_block}"
            f"{confirmed_block}"
            f"{self_declared_block}"
            f"{pending_block}"
            f"{verifications_text}"
            f"{change_block}"
            f"{single_block}"
            "评审要求：\n"
            "- 对每条验收标准给出 met（true=满足 / false=未满足）与 comment"
            "（满足的依据，或未满足的缺失点 / 反例，尽量具体）；\n"
            "- **comment 必须简练**：单条控制在 100 字以内，只说「结论 + 一处可定位依据」。"
            "不得整段复述产出原文，不得把同一句话换几个连接词反复重写——"
            "一旦出现重复表述，评审结果会被判为无效并丢弃；\n"
            "- **「业务语言纪律」判定特别说明**（下面四条须逐条对照，违反任一档都会误判）：\n"
            "  ① 例外一「代码库现状分析」：允许点名**概念层**的技术栈与框架（如 Java / Spring / "
            "XXL-JOB）以及高层模块 / 服务 / 页面概念（如「支付服务」「订单模块」「收银台页面」）；"
            "但该章节里若出现具体代码标识符（`YeshangCardPayService` / `CompletableFuture` / "
            "`payment.attach` / `optType=11` / `DES` / `MD5` 等），仍属违规，应判 met=false。\n"
            "  ② 例外二「澄清留痕区」（待确认事项 / 已确认事项 / 确认结论）：这三块是决策留痕"
            "而非方案正文，允许「业务表述 + 括号内技术锚点」的写法（如「美团提货券（券类型码 57）」"
            "「优惠金额计算（字段 salePrice）」），**不得据此判违规**；只有整条纯标识符罗列、"
            "完全没有业务表述时才判违规。方案正文（其余各章节）出现同类锚点不适用本例外。\n"
            "  ③ **业务名词不是实现标识符**：「美团提货券」「售后回调」「拆单支付」「扫码核销」"
            "这类券种 / 单据 / 业务动作名称本身就是业务语言，把它们判为违规是典型误判，"
            "**严禁**写入违规清单。\n"
            "  ④ 判 met=false 时，违规证据必须逐条写成「章节号 + 原文片段」，且该片段必须能在"
            "【阶段产出】中逐字找到；只概括「多处违规」而给不出可定位片段的，视为无效判定。\n"
            "- **综合结合「人工逐项确认的结论」做判定**：上面的【人工逐项确认的结论】是用户"
            "逐条点过的决策，若某条验收标准已被这些确认结论覆盖 / 满足（例如已确认「需求不涉及"
            "到前端变动」，则与该前端相关验收项视为已闭环），应判 met=true 并**在 comment 中"
            "引用对应确认项作为依据**，不得因未再单独产出被确认掉的内容而判为未满足；\n"
            "- 范围排除的判定：若「人工逐项确认的结论」里**已明确排除某范围**，与被排除范围"
            "直接相关的验收标准判 met=true（范围已明确、已闭环）；若该排除**只出现在模型自声明"
            "里**，你仍可据此判 met=true，但必须在 comment 中写出正文中支撑该结论的依据"
            "（如代码分析报告显示前端无改动）；正文里找不出依据时判 met=false；\n"
            "- 待确认事项仅作上下文参考，不因为其存在而判验收未满足（除非该待确认项本身就对应"
            "一条未被人工确认结论覆盖、且确属缺失的验收标准）；\n"
            "- 全部满足 → overall=pass；部分满足 → overall=partial；"
            "缺失主体 / 明显不满足 → overall=fail；\n"
            "- summary 用一句话概括整体结论；suggestions 给出最关键的改进建议（无则空数组）。\n\n"
            "只输出一个 JSON 对象，不要输出任何其它文字或 Markdown 代码围栏，结构如下：\n"
            '{"overall":"pass|partial|fail","summary":"...",'
            '"items":[{"criterion":"...","met":true,"comment":"...",'
            '"source":"llm|section_contract|interaction_gate|objective"}],"suggestions":["..."]}\n'
            "其中 items[].source 表示该验收标准属于哪一类判定：\n"
            "- 若它有「确定性检查」可覆盖（必备章节缺失 = section_contract；跨代码库交互专章/"
            "契约缺漏 = interaction_gate；构建/测试客观验证未通过 = objective）→ 填对应值；\n"
            "- 否则（需你做实质质量判断）= llm。后端会据确定性结果兜底归类，你填的值仅作参考。\n"
        )

    # ----------------------------------------------------- 单系统豁免（多系统验收项在单库时不适用）

    def _build_fix_feedback_block(self, reflection: Dict[str, Any], prev_draft: str,
                                 max_prev: int = 8000) -> str:
        """构造「修复性重跑」提示词块：列出上一轮未达标项 + 上一轮产出（PREVIOUS_OUTPUT）。

        设计原则（对照方案修正 3 的经济性）：上一轮产出整体以 <PREVIOUS_OUTPUT> 包裹注入，
        让模型在既有稿上**修订**而非空白重写；超长产出截断到 max_prev 控制 token 成本。
        prev_draft 无内容（首次运行）时退化为空串（不注入反馈）。
        """
        if not reflection:
            return ""
        unmet = [it for it in (reflection.get("items") or []) if not it.get("met")]
        if not unmet:
            return ""
        lines = [
            "# 上一轮验收反思未达标项（本次为修复性迭代）",
            "请在上一轮产出基础上**修订**：逐条闭环以下未达标项，**不得删除已达标章节与其它既有内容**；"
            "每条未达标项必须在修订稿中有可见的对应补齐 / 修正内容。",
        ]
        for i, it in enumerate(unmet, 1):
            comment = f" —— {it.get('comment', '')}" if it.get("comment") else ""
            lines.append(f"{i}. ❌ {it.get('criterion', '')}{comment}")
        lines.append("")
        prev = (prev_draft or "").strip()
        if prev:
            if len(prev) > max_prev:
                prev = prev[:max_prev] + "\n…(已截断)"
            lines.append("# 上一轮阶段产出（请在其基础上修订，保留已达标内容）")
            lines.append("<PREVIOUS_OUTPUT>")
            lines.append(prev)
            lines.append("</PREVIOUS_OUTPUT>")
        return "\n".join(lines)

    # ------------------------------------------- 决策确认后：未达标项局部重验（F8）

    def _render_reflection_md(self, data: Dict[str, Any]) -> str:
        """把结构化反思渲染为控制台展示用的简洁 Markdown。"""
        if not data:
            return ""
        label = _OVERALL_LABEL.get(data.get("overall"), str(data.get("overall") or "未知"))
        lines = [f"\n## 🔍 验收反思（{label}）\n"]
        if data.get("summary"):
            lines.append(f"{data['summary']}\n")
        for it in data.get("items") or []:
            mark = "✅" if it.get("met") else "❌"
            comment = f" —— {it['comment']}" if it.get("comment") else ""
            lines.append(f"- {mark} {it.get('criterion')}{comment}")
        if data.get("narrative"):
            lines.append(f"\n{data['narrative']}\n")
        if data.get("suggestions"):
            lines.append("\n**💡 改进建议：**\n" + "\n".join(f"- {s}" for s in data["suggestions"]))
        # 裁判身份：让用户知道这份结论是「独立裁判」还是「同模型自评」，据此判断可信度。
        rv = data.get("reviewer") or {}
        if rv.get("provider") or rv.get("model"):
            tag = "独立裁判" if rv.get("independent") else "同模型自评"
            lines.append(f"\n> 验收裁判：`{rv.get('provider') or '?'}/{rv.get('model') or '?'}`"
                         f"（{tag}）")
        return "\n".join(lines) + "\n"
