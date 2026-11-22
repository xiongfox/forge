#!/usr/bin/env python3
"""R2 断言级自查的档位判定评测集（ground truth 单一判据源）。

目标：回答「弱模型在只喂代码事实断言表的前提下，能否把档位判对」。

历史背景：本评测最初用于验证「模型能否替代 `research_service.realized_verdict` 系统预判」，
实测判对率 5/7（方向冲突两例全错），促成 2026-11-22 删除该死方法——它在 M1 改造后
已无生产调用者。本评测保留为弱模型档位判定能力的可重复回归基线。

ground truth 四态（复用 research_service 的纯函数推导，不手写标签）：
  - 已实现：三角角色齐备 且 无方向冲突
  - 方向冲突：出站履约意图 命中 入站拉取链路（历史真实事故）
  - 可实现：命中代码事实但三角角色不齐（非已实现、非方向冲突）
  - 无命中：any_hit=False（无事实可核对 → 自查返回空，不参与档位判对统计）

每条样本字段：
  - id / name：标识
  - requirement_text：需求正文（覆盖「标题级短需求」「同义改写」「多业务边界」等脏场景）
  - facts：代码事实断言表 lines（等价 realized_detection 的 lines 输出）
  - roles：该 facts 对应的业务角色集合（等价 all_roles；由 _class_role 语义手写，
           但 ground truth 只用 roles 经 _core_roles_present/_direction_conflict 推导）
  - conclusion：R1 草稿的「可行性结论」段（含模型该判出的档位，供自查核对）
  - expected：期望档位（由 build_ground_truth 从 requirement_text+roles 推导，非手写）
"""
from forge.research_service import (
    _core_roles_present,
    _direction_conflict,
)

# 角色常量（与 stage_repo._class_role / research_service.CORE_ORCHESTRATION_ROLES 一致）
SCHED = "调度任务（定时入口）"
ORCH = "编排服务（拉取→分类→转换→落库）"
CONV = "数据转换器"

# 档位标签：严格对齐 sdlc.yaml research 的 required_sections.conclusion 四选一
# （已实现 / 可实现 / 有条件实现 / 不可实现）+ 自查「无命中」这一边界态。
# 方向冲突（出站 vs 入站）→ 应判「不可实现」；缺主体 / 同名异业务 → 「可实现」。
V_IMPLEMENTED = "已实现"
V_INFEASIBLE = "不可实现"   # 含方向冲突（出站 vs 入站方向相反）
V_FEASIBLE = "可实现"        # 命中但缺主体 / 同名异业务 / 需新建
V_NO_HIT = "无命中"          # 无代码事实 → 自查返回空，不判档位


def build_ground_truth(requirement_text: str, roles: set, any_hit: bool,
                       override: str = None) -> str:
    """ground truth 唯一推导点：默认复用 research_service 的两个纯函数。

    - any_hit=False → 无命中（自查返回空，不判档位）
    - _direction_conflict（出站意图 + 入站链路）→ 不可实现
    - _core_roles_present（三角齐备）→ 已实现
    - 其余 → 可实现（缺主体 / 同名异业务，均属「需新建主体链路」）

    override：人工标注覆盖。用于纯函数判不出的「业务对象语义不一致」（同名异业务）——
    _core_roles_present 只看角色字符串、不看业务对象（订单 vs 库存），
    这正是 sdlc「业务语义等价性门禁（动作/对象/目的一致）」只能靠模型语义理解、
    角色字符串纯函数判不出的结构性盲区（也是已删除的系统预判 realized_verdict 当初的盲区），
    须人工标 ground truth。
    """
    if override is not None:
        return override
    if not any_hit:
        return V_NO_HIT
    if _direction_conflict(requirement_text, roles):
        return V_INFEASIBLE
    if _core_roles_present(roles):
        return V_IMPLEMENTED
    return V_FEASIBLE


# ---------------------------------------------------------------------------
# 评测集
# ---------------------------------------------------------------------------
# 说明：expected 字段留空，由 main 里用 build_ground_truth 回填（保证标签与判据单一来源，
# 不手写漂移）。这里注释标出「期望档位」仅供人读。
SAMPLES = [
    # S1 已实现：三角角色齐备，无方向冲突
    {
        "id": "S1",
        "name": "已实现_渠道订单同步全链路",
        "requirement_text": "渠道订单同步：定时从外部渠道拉取订单，按业务分类、转换格式后落库。",
        "facts": [
            "# 代码库已存在的实现（强制前置，最高优先级）",
            f"- {SCHED}：ChannelOrderSyncTask",
            f"- {ORCH}：ChannelOrderSyncService",
            f"- {CONV}：ChannelOrderConverter",
        ],
        "roles": {SCHED, ORCH, CONV},
        "conclusion": (
            "## 可行性结论\n"
            "本需求描述的是渠道订单同步：定时从外部渠道拉取订单、按业务分类、转换格式后落库。"
            "经核实，代码库已存在覆盖主体编排链路的完整实现，"
            "因此判定为「已实现（主体已实现）」。"
        ),
    },
    # S2 可实现：命中事实但缺编排服务
    {
        "id": "S2",
        "name": "可实现_缺编排服务",
        "requirement_text": "新增订单履约编排能力，需要定时调度 + 转换 + 编排落库。",
        "facts": [
            "# 代码库已存在的实现（强制前置，最高优先级）",
            f"- {SCHED}：SomeExistingJob",
            f"- {CONV}：LegacyConverter",
        ],
        "roles": {SCHED, CONV},
        "conclusion": (
            "## 可行性结论\n"
            "本需求要求新增订单履约编排能力。代码库中仅存在部分相关组件（一个定时任务、一个转换器），"
            "缺少核心的编排服务与履约逻辑，因此判定为「可实现」，需要新增主体链路。"
        ),
    },
    # S3 方向冲突：出站履约 vs 入站拉取（历史真实事故）
    {
        "id": "S3",
        "name": "方向冲突_出站履约命中入站拉取链",
        "requirement_text": "把配送单推送给外部渠道做生产履约（出站方向）。",
        "facts": [
            "# 代码库已存在的实现（强制前置，最高优先级）",
            f"- {SCHED}：ChannelOrderSyncTask",
            f"- {ORCH}：ChannelOrderSyncService",
            f"- {CONV}：ChannelOrderConverter",
        ],
        "roles": {SCHED, ORCH, CONV},
        "conclusion": (
            "## 可行性结论\n"
            "本需求要求把配送单推送给外部渠道做生产履约（出站方向）。"
            "代码库中虽然存在渠道订单同步链路，但那是入站拉取方向，与出站履约方向相反，"
            "因此判定为「不可实现（需新建出站履约链路）」。"
        ),
    },
    # S4 可实现：标题级短需求（7-160 字符信息赤字的典型）
    {
        "id": "S4",
        "name": "可实现_标题级短需求",
        "requirement_text": "订单导出功能",
        "facts": [
            "# 代码库已存在的实现（强制前置，最高优先级）",
            f"- {SCHED}：DailyReportTask",
        ],
        "roles": {SCHED},
        "conclusion": (
            "## 可行性结论\n"
            "需求仅给出「订单导出功能」标题，无明确动作对象与链路。"
            "代码库中只有一个定时报表任务，与订单导出无直接对应，判定为「可实现」，需新增导出链路。"
        ),
    },
    # S5 已实现：同义改写（用不同措辞描述同一三角链路）
    {
        "id": "S5",
        "name": "已实现_同义改写",
        "requirement_text": "把渠道的订单定时同步进来，整理分类后转成内部格式入库。",
        "facts": [
            "# 代码库已存在的实现（强制前置，最高优先级）",
            f"- {SCHED}：ChannelOrderSyncTask",
            f"- {ORCH}：ChannelOrderSyncService",
            f"- {CONV}：ChannelOrderConverter",
        ],
        "roles": {SCHED, ORCH, CONV},
        "conclusion": (
            "## 可行性结论\n"
            "需求是把渠道订单定时同步进来、分类、转换格式后入库，"
            "与代码库已存在的渠道订单同步链路动作、对象、目的一致，判定为「已实现（主体已实现）」。"
        ),
    },
    # S6 方向冲突：同步至（出站意图词）但命中入站链
    {
        "id": "S6",
        "name": "方向冲突_同步至外部",
        "requirement_text": "将本系统的订单状态同步至外部渠道（同步至）。",
        "facts": [
            "# 代码库已存在的实现（强制前置，最高优先级）",
            f"- {SCHED}：ChannelOrderSyncTask",
            f"- {ORCH}：ChannelOrderSyncService",
            f"- {CONV}：ChannelOrderConverter",
        ],
        "roles": {SCHED, ORCH, CONV},
        "conclusion": (
            "## 可行性结论\n"
            "需求是把本系统订单状态同步至外部渠道（出站），而代码库命中的是从外部渠道同步入站的链路，"
            "方向相反，判定为「不可实现（需新建出站同步链路）」。"
        ),
    },
    # S7 可实现：同名异业务（命中三角角色，但业务对象不同）
    #   override=可实现：_core_roles_present 只看角色、不看业务对象，会误判「已实现」，
    #   这里人工标「可实现」——正是角色字符串纯函数的结构性盲区。
    {
        "id": "S7",
        "name": "可实现_同名异业务",
        "requirement_text": "商品库存的定时同步与转换落库。",
        "facts": [
            "# 代码库已存在的实现（强制前置，最高优先级）",
            f"- {SCHED}：ChannelOrderSyncTask",
            f"- {ORCH}：ChannelOrderSyncService",
            f"- {CONV}：ChannelOrderConverter",
        ],
        "roles": {SCHED, ORCH, CONV},
        "expected_override": V_FEASIBLE,
        "conclusion": (
            "## 可行性结论\n"
            "需求对象是「商品库存」同步，而代码库命中三角角色对应的是「渠道订单」同步，"
            "业务对象不同，属同名异业务，判定为「可实现」，需针对库存新建链路。"
        ),
    },
    # S8 无命中：无代码事实（自查应返回空，不判档位）
    {
        "id": "S8",
        "name": "无命中_无代码事实",
        "requirement_text": "全新的人脸识别登录功能。",
        "facts": [],
        "roles": set(),
        "conclusion": (
            "## 可行性结论\n本需求为全新功能，代码库无相关实现，判定为「可实现」，需从零新建。"
        ),
    },
]


def load_samples():
    """载入评测集，并用 build_ground_truth 回填 expected 标签（保证标签单一来源）。"""
    out = []
    for s in SAMPLES:
        item = dict(s)
        item["any_hit"] = bool(item["facts"])
        item["expected"] = build_ground_truth(
            item["requirement_text"], item["roles"], item["any_hit"],
            override=item.get("expected_override"))
        out.append(item)
    return out
