"""
forge · 评审采集 · 评审范围签名与待确认事项

把采集结果派生为「评审范围签名」（判定已确认范围是否漂移）与「待确认事项」
（与阶段产出中的待确认项同构，供 review 阶段 4 类范围要素展示给用户确认）。
"""

from pathlib import Path
from typing import Any, Dict, List

# review 阶段 id：评审范围门禁（4 个待确认事项）只对该阶段生效
REVIEW_STAGE_ID = "review"

# 评审范围 4 类待确认事项的固定 key（scope_key = "<库序号>:<类别>"，多库时唯一）
_SCOPE_ITEM_KINDS = ("branch", "local_path", "time_range", "keywords")


def review_scope_visible(upstream_missing: List[str] = None) -> bool:
    """看板是否该展示「评审范围 4 要素」= 本系统的上游是否已全部确认。

    为什么要有这个函数（2026-11-17，真实死锁）：判据原本写死在 `api/stages.py` 里——
    `build_status == "confirmed"`。自定义流程可以**没有 build 阶段**（`f50f55f4` 就是
    `research → review` 两阶段），`build_status` 于是恒为 None：

      1. 4 个范围事项永不注入看板 → 评审卡片上根本没有任何地方能确认它们；
      2. 运行门禁（前端 handleRun + 后端 run_stage）照样按「4 项须已确认」拦人；
      3. 用户点「运行」只得到一句「评审范围尚未确认：请先确认 4 项」，而那 4 项无处可见。

    诉求本身（「评审是对上游产出的代码做审查，上游没确认就不该露出范围确认入口」）是对的，
    错的只是拿某个具体阶段 id 当判据。改用「上游门禁已放行」表达同一件事：默认流程里 review
    的上游就是 build（等价），无 build / 停用 build 的流程下自然放开。
    """
    return not (upstream_missing or [])



def review_scope_signature(collecteds: List[Dict[str, Any]]) -> str:
    """评审范围签名：由「本地路径 + 分支 + 时间窗 + 关键词」稳定派生。

    用于判定「已确认的评审范围」是否仍与当前代码库绑定 / 需求名一致：
    任一绑定被改（换分支 / 换本地路径 / 改需求名影响关键词）或时间窗漂移，
    签名即变化 → 已确认状态自动失效，需重新让用户确认。
    """
    parts = []
    for c in collecteds:
        parts.append("|".join([
            str(c.get("repo") or ""),
            str(c.get("branch") or ""),
            str(c.get("since") or ""),
            str(c.get("until") or ""),
            ",".join(c.get("keywords") or []),
        ]))
    return "##".join(sorted(parts))


def build_review_scope_items(collecteds: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把评审范围解析结果转成「待确认事项」，与其它阶段的待确认事项**同构**。

    上游（默认流程里是 build，自定义流程可能是别的）确认后，review 阶段把 4 个范围要素
    作为自身待确认事项展示给用户：
      1. 代码分支            2. 本地代码库地址
      3. 代码时间范围        4. 提交记录匹配关键字
    每个事项都带「建议值」（自动解析结果，用户可直接采纳），时间范围 / 关键字
    两项带 custom_hint，支持用户自定义输入（如需改时间窗 / 增删关键字）。

    多代码库时按库展开（每库 4 项，text 带库名后缀）。返回的 dict 与阶段产出中
    解析出的待确认项字段一致：text / suggestion / impact，另加 scope_key（供前端
    识别「评审范围类」事项与后端路由确认）；自定义提示走 custom_hint（非必填，
    与「需输入」类事项的区别：建议值可一键采纳，也可覆盖）。
    """
    items: List[Dict[str, Any]] = []
    multi = len(collecteds) > 1
    for idx, c in enumerate(collecteds):
        name = c.get("repo_name") or Path(c.get("repo") or "").name or "代码库"
        tag = f"（{name}）" if multi else ""
        since = c.get("since") or "分支最早提交"
        until = c.get("until") or "当前"
        kws = c.get("keywords") or []
        total = c.get("total_commits", 0)
        matched = c.get("matched_commits", 0)
        excluded = c.get("excluded_commits", 0)
        for kind in _SCOPE_ITEM_KINDS:
            custom_hint = ""
            if kind == "branch":
                text, suggestion = f"代码分支{tag}", str(c.get("branch") or "")
                impact = "决定采集哪个分支上的提交记录"
            elif kind == "local_path":
                text, suggestion = f"本地代码库地址{tag}", str(c.get("repo") or "")
                impact = "git 提交与 diff 均从该本地仓库采集"
            elif kind == "time_range":
                text = f"代码时间范围{tag}"
                suggestion = f"{since} ~ {until}（分支最早提交 → 当前）"
                impact = f"窗口内共 {total} 个提交；窗口外的提交不纳入本次评审"
                custom_hint = "如需指定其它时间窗，请填写起止日期（YYYY-MM-DD ~ YYYY-MM-DD）"
            else:  # keywords
                text = f"提交记录匹配关键字{tag}"
                suggestion = (("、".join(kws) if kws else "无（纳入全部提交）")
                              + "（按需求名称自动抽取）")
                impact = (f"仅 commit message 命中关键字的提交纳入评审"
                          f"（窗内 {total} → 命中 {matched}，排除 {excluded}）")
                custom_hint = "如需增删关键字，请填写以「、」分隔的关键字列表"
            items.append({
                "scope_key": f"{idx}:{kind}",
                "text": text,
                "suggestion": suggestion,
                "impact": impact,
                "needs_input": False,
                "input_hint": "",
                "custom_hint": custom_hint,
            })
    return items
