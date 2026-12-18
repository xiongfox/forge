"""效果度量：用现有数据回答「这套机制值不值」。

为什么要单独做（2026-11-18 中期规划）
------------------------------------
门禁、台账、stale 传导这些机制此前只有「体感」：拦得多不多、拦得对不对、有没有把
不该拦的拦住，全靠使用者印象。没有数就无法回答「值不值」，也无法判断哪条门禁该松、哪条该紧。

设计原则（与 runs_store 的可观测底座一致）
----------------------------------------
1. **只用已有数据，不编数字**：分母为 0 时返回 `None` 而不是 0（0 会被读成「实测为零」）；
2. **每个指标自带定义与样本量**：`definition` 说明怎么算，`sample` 说明有多少行参与，
   `low_sample` 在样本 < 5 时置位——提醒读者别把三条运行的 66% 当结论；
3. **归因用，不进考核**：拦截率靠调严阈值就能刷高，一旦成为目标行为必然跑偏。
   这一点与 `/api/run-metrics` 的口径说明保持一致，两个端点不各说一套。

指标清单
--------
- `stage_first_pass`：已确认阶段中「一次通过」（无修复性迭代、当前未被标脏）的占比。
  高 = 产出质量稳定、门禁没有反复打回；低 = 提示词或上游输入有问题。
- `gate_intercept`：被拦截运行占「拦截 + 真正执行」的比例。只说明拦了多少，不说明拦得对不对。
- `gate_hit`：拦截后按 blocked_type 分桶判命中的占比（复用 runs_store 的分桶判据）：
  budget 类（ctx_exceeded/eta_exceed）= 30min 内换配置重跑成功；pending 类（确认门）
  = 24h 内重跑成功（只代表重跑，不代表确认门真被处理）；env 类（绑定未信任等）
  = 30min 内重跑成功（不限配置）。高 = 拦的是真问题且提示可操作；低 = 要么误拦，
  要么没告诉用户怎么改。
- `stale_rework`：当前「已确认但被上游变更标脏」的阶段占已确认阶段的比例——返工积压，
  不是历史累计（历史累计需要事件日志，本轮没有，不拿估算冒充）。
- `contract_verify`：台账条目里「接口能在代码中核到」的占比，分母只算**可核形态**
  （路径 / topic / 类.方法），识别不出形态的条目不计入，避免把「无从核实」算成失败。
- `contract_regression`：确认过的契约中当前「承诺失效」的条数与占比（构建后回归核验）。
- `ledger_duplicate_rate`：台账重复率（冗余副本 / 条目总数），度量**假阳（记重）**。
- `iface_deny_false_rate`：判否误杀率的下界（人工把「查不到」改成「核到」/ 有留痕的判否）。
- `discover_adopt_rate`：漏写清单采纳率（采纳 / 采纳+忽略），度量**反查的假阴**。
- `finding_unclassified_rate`：规则表盲区率（unclassified / 全部 findings）——诚实的刻度。
- `fact_coverage`：被判定的代码引用中「直接抄自代码事实清单」的占比（分母 = 判定条数）。
- `fact_miss_rate`：同分母下「仓库当场核到、清单里没有」的占比——是清单缺口，不是造假。
- `ref_integrity`：同分母下「命中清单 + 当场核到」的占比 = 1 − 臆造率；带责放行计入分母。
  三者只读已落库的判定快照（清单槽 `ref_checks`），度量端点不为此重扫仓库。
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

from .stage_config import DOC_REFERENCE_ACK_KEY, FACTS_STAGE_ID

# 样本下限：低于此值只提示、不作结论（3 条运行算出的 66% 没有解释力）。
MIN_SAMPLE = 5


def _ratio(num: int, den: int) -> Optional[float]:
    """分母为 0 时返回 None——**不要**返回 0.0，那会被读成「实测为零」。"""
    if not den:
        return None
    return round(num / den, 4)


def _metric(name: str, label: str, definition: str, numerator: int,
            denominator: int, extra: Dict[str, Any] = None) -> Dict[str, Any]:
    out = {
        "name": name,
        "label": label,
        "definition": definition,
        "numerator": numerator,
        "denominator": denominator,
        "sample": denominator,
        "value": _ratio(numerator, denominator),
        "low_sample": denominator < MIN_SAMPLE,
    }
    if extra:
        out.update(extra)
    return out


def stage_metrics(states: List[Dict[str, Any]]) -> Dict[str, Any]:
    """阶段维度：一次通过率 + 返工积压。入参为该需求的全部阶段状态记录。"""
    confirmed = [s for s in (states or [])
                 if (s.get("status") or "") == "confirmed" and s.get("confirmed_content")]
    first_pass = [
        s for s in confirmed
        if int(s.get("iteration") or 0) == 0 and not s.get("stale")
    ]
    stale_backlog = [s for s in confirmed if s.get("stale")]
    return {
        "stage_first_pass": _metric(
            "stage_first_pass", "阶段一次通过率",
            "已确认阶段中「无修复性迭代（iteration=0）且当前未被上游变更标脏」的占比。"
            "低说明产出反复被打回，先查提示词与上游输入，而不是加严门禁。",
            len(first_pass), len(confirmed)),
        "stale_rework": _metric(
            "stale_rework", "返工积压率",
            "已确认但当前被标脏（上游变更 / 契约修订 / 需求变更）的阶段占比——"
            "这是**当前积压**，不是历史累计；历史返工率需要事件日志，本轮不估算。",
            len(stale_backlog), len(confirmed),
            {"stale_from": _count_by(stale_backlog, "stale_from")}),
    }


def run_metrics(stats: Dict[str, Any]) -> Dict[str, Any]:
    """运行维度：直接复用 runs_store.stats 的口径，不再另算一套。"""
    stats = stats or {}
    intercepted = int(stats.get("intercepted") or 0)
    executed = int(stats.get("executed") or 0)
    # 优先用原始命中计数；老数据只有 round 过的 rate，才按 rate×拦截数还原。
    rerun_ok = stats.get("rerun_after_intercept_ok")
    if rerun_ok is None:
        rate = stats.get("rerun_after_intercept_rate")
        rerun_ok = round(rate * intercepted) if rate is not None and intercepted else 0
    return {
        "gate_intercept": _metric(
            "gate_intercept", "门禁拦截率",
            "被拦截运行 /（被拦截 + 真正执行）。只说明拦了多少，**不说明拦得对不对**；"
            "调严阈值即可刷高，不进考核。",
            intercepted, intercepted + executed),
        "gate_hit": _metric(
            "gate_hit", "拦截命中率",
            "拦截后按 blocked_type 分桶判命中：budget 类（预算）30min 内换配置重跑成功；"
            "pending 类（确认门）24h 内重跑成功——只代表重跑，不代表确认门真被处理；"
            "env 类（环境）30min 内重跑成功（不限配置）。高 = 拦的是真问题且提示可操作；"
            "低 = 要么误拦，要么没告诉用户怎么改。",
            int(rerun_ok or 0), intercepted,
            {"window_minutes": "分桶：budget=30 / pending=1440 / env=30",
             "rerun_buckets": stats.get("rerun_after_intercept_buckets") or {}}),
    }


# 基线对比只盯这两个「机制有效性」指标；一次通过率/契约核实率没有前后干预点，
# 混进来只会让对比表变噪音。
_BASELINE_METRICS = ("gate_intercept", "gate_hit")


def _pair(stats: Dict[str, Any]) -> Dict[str, Any]:
    m = run_metrics(stats or {})
    return {k: m[k] for k in _BASELINE_METRICS}


def baseline_comparison(baseline: Optional[Dict[str, Any]],
                        current_stats: Dict[str, Any],
                        since_stats: Dict[str, Any]) -> Dict[str, Any]:
    """把历史累计与「基线以来」并排放，避免拿累计数字冒充改动效果。

    为什么不用两个累计快照相减：基线之前发生的拦截，其成功重跑可能落在基线之后，
    相减会造出分子无分母的畸形比例。这里改为对 `started_at >= baseline_at` 的运行
    记录重算一遍，分母分子始终来自同一批记录，比例不会越界。

    `window_immature`：基线后不足 30 分钟时，最近拦截的观察窗还没闭合，
    `gate_hit` 会偏低——如实标出，不拿半成品当结论。
    """
    if not baseline:
        return {
            "available": False,
            "reason": "尚未设置基线：当前只有历史累计值，无法证明任何改动的效果。"
                      "先调用 POST /api/effect-metrics/baseline 打基线，再在新拦截发生后复查。",
        }
    captured = baseline.get("captured_at")
    immature = False
    if captured:
        try:
            immature = (datetime.now() - datetime.fromisoformat(str(captured))).total_seconds() < 30 * 60
        except (TypeError, ValueError):
            immature = False
    notes = [
        "cumulative_at_baseline / cumulative_now 是两次历史累计快照，"
        "since_baseline 只对基线后启动的运行重算，三者口径相同、样本不同。",
        "样本 < 5 标 low_sample；分母为 0 返回 null（不是 0）。",
        "指标仅用于归因与调参，不进考核。",
    ]
    if immature:
        notes.append("基线设置未满 30 分钟：最近拦截的 30 分钟观察窗尚未闭合，"
                     "since_baseline.gate_hit 会偏低，此时不作结论。")
    notes.append("gate_hit 按拦截类型分桶判命中（budget 换配置/30min；pending 重跑/24h；"
                 "env 重跑/30min）：pending 桶的 24h 观察窗未闭合前，其分桶结论不作数；"
                 "且 pending 桶命中只代表重跑成功，不代表确认门真被处理。")
    return {
        "available": True,
        "baseline_at": captured,
        "scope": baseline.get("scope") or {},
        "cumulative_at_baseline": _pair(baseline.get("stats") or {}),
        "cumulative_now": _pair(current_stats),
        "since_baseline": _pair(since_stats),
        "window_immature": immature,
        "notes": notes,
    }


def contract_metrics(reports: List[Dict[str, Any]],
                     ledger: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """契约维度：可核实率 / 承诺失效率 / 四类台账误差。

    `ledger`（可选）= `{entries: [...], decisions: {key: {...}}}`：给了才算「台账准不准」
    的三个指标（重复 / 判否误杀 / 漏写采纳），不给就只有回归报告那两项。

    为什么单独给：`reports` 是**回归核验报告**（分母 = 当次核过的条数），回答「承诺有没有
    失效」；`entries` 是**台账本身**（分母 = 条目数），回答「这本账写错 / 写重 / 漏写的比例」。
    两者混在一个分母里会让「重复率」被回归覆盖数稀释。
    """
    reports = [r for r in (reports or []) if r]
    checked = sum(int(r.get("checked") or 0) for r in reports)
    regressed = sum(int((r.get("counts") or {}).get("regressed") or 0) for r in reports)
    implemented = sum(int((r.get("counts") or {}).get("implemented") or 0) for r in reports)
    intact = sum(int((r.get("counts") or {}).get("intact") or 0) for r in reports)
    unverifiable = sum(int((r.get("counts") or {}).get("unverifiable") or 0) for r in reports)
    verified = intact + regressed  # 「核到了 / 承诺失效」两类都建立在「当时核到」之上
    out = {
        "contract_verify": _metric(
            "contract_verify", "契约代码核实率",
            "台账已确认条目中「接口能在代码中核到」的占比。分母只算可核形态"
            "（路径 / topic / 类.方法）；识别不出形态的条目不计入——"
            "「无从核实」不是「没实现」。",
            verified, checked),
        "contract_regression": _metric(
            "contract_regression", "承诺失效率",
            "确认过的契约里，当前已核不到的占比（构建后回归核验）。>0 说明实现把已确认的"
            "接口弄丢了，下游若照旧契约施工必然联调失败。",
            regressed, checked,
            {"implemented": implemented, "unverifiable": unverifiable}),
    }
    if ledger is not None:
        out.update(_ledger_accuracy_metrics(ledger))
    return out


def _ledger_accuracy_metrics(ledger: Dict[str, Any]) -> Dict[str, Any]:
    """台账准确性四格里的三格（假阳 / 假阴 / 假分歧），加上规则表盲区刻度。

    数据全部是**已有记录**：条目正文、`verdict_history`（人工编辑时留痕）、
    `discover_decisions`（漏写清单的采纳 / 忽略）。没有新表、不重扫仓库。
    """
    from .ledger.lint import duplicate_rate, finding_counts

    entries = [e for e in (ledger.get("entries") or []) if isinstance(e, dict)]
    dr = duplicate_rate(entries)
    out = {
        # 假阳（记重）：冗余副本 / 条目总数。不重扫、不查库，只按 canonical key 分组
        "ledger_duplicate_rate": _metric(
            "ledger_duplicate_rate", "台账重复率",
            "同一 canonical key（含 HTTP 动词三态）+ 同向系统对下，**冗余副本数** / 条目总数。"
            "用冗余副本而不是条目对数做分子：三条重复按对数是 3 对/3 条 = 100%，会看起来"
            "像全表重复。高 = 归并漏了或调研重复报，先看 lint 的 duplicate_key 明细。",
            dr["numerator"], dr["denominator"],
            {"duplicate_groups": dr["groups"]}),
    }
    # 假阳（判否误杀）：人工把「代码里查不到」改成「核到」的次数 / 留下痕迹的判否次数。
    # 分母只算**业已留痕**的判否（编辑时写入 verdict_history），所以它是「已知判否」的下界，
    # 不是全部判否——如实写进 definition，不拿它冒充全量误杀率。
    hist = [h for e in entries for h in (e.get("verdict_history") or [])
            if isinstance(h, dict) and h.get("from") == "false"]
    fixed = [h for h in hist if h.get("to") == "true"]
    out["iface_deny_false_rate"] = _metric(
        "iface_deny_false_rate", "判否误杀率（有留痕的下界）",
        "人工编辑把「接口在代码中查不到」改成「核到」的次数 / 留下痕迹的判否次数。"
        "分母只覆盖被人工改过的判否（verdict_history），未改过的判否不在此列——"
        "所以它是**下界**，不是全量误杀率；分母为 0 返回 null。",
        len(fixed), len(hist), {"not_edited_denials": "未计入（无人工编辑痕迹）"})
    # 假阴（漏写）：漏写清单的采纳率 = 采纳 /（采纳 + 忽略）。没有决定就没有分母。
    decisions = ledger.get("decisions") or {}
    adopted = sum(1 for v in decisions.values() if (v or {}).get("decision") == "adopted")
    ignored = sum(1 for v in decisions.values() if (v or {}).get("decision") == "ignored")
    out["discover_adopt_rate"] = _metric(
        "discover_adopt_rate", "漏写清单采纳率",
        "代码反查出的「台账未记」交互里，被人**采纳去补录**的占比（采纳 / 采纳+忽略）。"
        "低 = 反查误报多（Feign 服务名落不到绑定系统、topic 占位符等），高 = 真漏写多。"
        "没有做出过任何决定时返回 null——没决定不等于没漏写。",
        adopted, adopted + ignored,
        {"decision_total": len(decisions), "unresolved_peer": "见 unregistered.unresolved_detail"})
    fc = finding_counts(entries)
    out["finding_unclassified_rate"] = _metric(
        "finding_unclassified_rate", "规则表盲区率",
        "两侧说法不同、但没有具体规则命中的占比（unclassified / 全部 findings）。"
        "这个指标高说明规则表还没覆盖真实写法（同义表该补、规则该加），"
        "**比「看起来很准」有用**；它高时不要先加严门禁。",
        fc["counts"]["unclassified"], fc["total"],
        {"by_severity": fc["counts"]})
    return out


def _count_by(rows: List[Dict[str, Any]], field: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        key = (r.get(field) or "unknown")
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------
# 代码事实清单维度（P2-d）
# ---------------------------------------------------------------------------
# 三个指标共用同一分母 = 被判定过的引用条数（`listed + fresh_true + fabricated`）。
# 为什么用「条数」而不是「阶段数」：一个阶段可能只提一句代码、也可能引 30 处，按阶段平均
# 会让前者与后者等权，读出来的比例与真实产出质量脱节。
# 数据只取**已落库**的判定快照（清单槽 `ref_checks`，由引用判定时覆盖式写入）：
# 度量端点不重跑核验——事后重算用的是后来的清单，与当时拦下的那份产出无关。

def _ref_snapshots(states: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """从阶段状态记录里取出各需求的清单判定快照（`stage_id == code_facts` 的共享槽）。"""
    out: List[Dict[str, Any]] = []
    for s in states or []:
        if (s.get("stage_id") or "") != FACTS_STAGE_ID:
            continue
        rows = s.get("ref_checks")
        if isinstance(rows, list):
            out.extend([r for r in rows if isinstance(r, dict)])
    return out


def facts_metrics(states: List[Dict[str, Any]]) -> Dict[str, Any]:
    """清单维度：命中覆盖率 / 清单漏收率 / 引用真实率。入参为阶段状态记录（含清单槽）。"""
    snaps = _ref_snapshots(states)
    listed = sum(int(r.get("listed") or 0) for r in snaps)
    fresh = sum(int(r.get("fresh_true") or 0) for r in snaps)
    fab = sum(int(r.get("fabricated") or 0) for r in snaps)
    miss = sum(int(r.get("fact_miss") or 0) for r in snaps)
    judged = listed + fresh + fab
    acked = sum(1 for s in (states or []) if s.get(DOC_REFERENCE_ACK_KEY))
    return {
        "fact_coverage": _metric(
            "fact_coverage", "引用命中清单率",
            "被判定的代码引用中，直接抄自代码事实清单（路径 + 行号都对上）的占比。"
            "高 = 清单真在起作用；低有两种读法：物化没吃全（看 fact_miss_rate），"
            "或模型绕开清单自己 grep（此时引用照样是真的，但门禁保护不到它）。",
            listed, judged,
            {"stage_checks": len(snaps), "fresh_true": fresh, "fabricated": fab}),
        "fact_miss_rate": _metric(
            "fact_miss_rate", "清单漏收率",
            "被判定的引用中「仓库当场核到、但清单里没有」的占比——这是**清单的缺口**，"
            "不是产出的造假。高 = 该扩源：把这类路径补进清单来源（research 证据段 /"
            "能力缺口对照表 / 构建合入），而不是去加严门禁。",
            miss, judged, {"stage_checks": len(snaps), "fabricated": fab}),
        "ref_integrity": _metric(
            "ref_integrity", "引用真实率",
            "被判定的引用中「清单命中 + 仓库核到」的占比 = 1 − 臆造率。分母只算判得动的"
            "引用（声明新增 / 待核对的行已免责遮罩），所以它衡量的是**未被免责的那部分**"
            "有多诚实；带责放行计入分母，因为用户接受不等于引用变真。",
            listed + fresh, judged,
            {"stage_checks": len(snaps), "fabricated": fab,
             "refs_acknowledged": acked,
             "exempt": sum(int(r.get("exempt") or 0) for r in snaps),
             "suspect": sum(int(r.get("suspect") or 0) for r in snaps)}),
    }


def assemble(states: List[Dict[str, Any]], run_stats: Dict[str, Any],
             regression_reports: List[Dict[str, Any]],
             scope: Dict[str, Any] = None,
             ledger: Dict[str, Any] = None) -> Dict[str, Any]:
    """把四组指标拼成一份报告，并带上统一的「怎么读」说明。

    `ledger` 传入时追加台账准确性三项（重复 / 判否误杀 / 漏写采纳）与规则表盲区率；
    不传时报告与改动前完全一致（离线单测 / 纯运行度量不受影响）。
    """
    metrics: Dict[str, Any] = {}
    metrics.update(run_metrics(run_stats))
    metrics.update(stage_metrics(states))
    metrics.update(contract_metrics(regression_reports, ledger=ledger))
    metrics.update(facts_metrics(states))
    low = [m["label"] for m in metrics.values() if m.get("low_sample")]
    return {
        "generated_at": datetime.now().isoformat(),
        "scope": scope or {},
        "metrics": metrics,
        "notes": [
            "所有指标只用已有数据算，分母为 0 时返回 null（不是 0）。",
            "样本 < 5 的指标会标 low_sample——三条运行的 66% 不是结论。",
            "指标用于归因与调参，**不进考核**：拦截率靠调严阈值就能刷高。",
            "台账三项（重复 / 判否误杀 / 漏写采纳）的分母分别是条目数、有留痕的判否次数、"
            "（采纳+忽略）；没有留痕或没有决定时返回 null——它们量的是**已有留痕**，"
            "不是全量，别把下界当全量。",
            "finding_unclassified_rate 高说明规则表还没覆盖真实写法：先补同义表 / 规则，"
            "不要先加严门禁。",
            "清单三项指标（fact_coverage / fact_miss_rate / ref_integrity）的分母是"
            "「被判定过的引用条数」，只覆盖启用引用判定的阶段产出；没跑过判定的需求"
            "不会把比例拉成 0，而是根本不进分母。",
            *([f"样本不足，慎读：{'、'.join(low)}"] if low else []),
        ],
    }
