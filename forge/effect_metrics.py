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
- `gate_hit`：拦截后 30 分钟内以其它配置成功重跑的占比（复用 runs_store 的窗口判据）。
  高 = 拦的是真问题且提示可操作；低 = 要么误拦，要么没告诉用户怎么改。
- `stale_rework`：当前「已确认但被上游变更标脏」的阶段占已确认阶段的比例——返工积压，
  不是历史累计（历史累计需要事件日志，本轮没有，不拿估算冒充）。
- `contract_verify`：台账条目里「接口能在代码中核到」的占比，分母只算**可核形态**
  （路径 / topic / 类.方法），识别不出形态的条目不计入，避免把「无从核实」算成失败。
- `contract_regression`：确认过的契约中当前「承诺失效」的条数与占比（构建后回归核验）。
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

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
    rerun_ok = None
    rate = stats.get("rerun_after_intercept_rate")
    if rate is not None and intercepted:
        rerun_ok = round(rate * intercepted)
    return {
        "gate_intercept": _metric(
            "gate_intercept", "门禁拦截率",
            "被拦截运行 /（被拦截 + 真正执行）。只说明拦了多少，**不说明拦得对不对**；"
            "调严阈值即可刷高，不进考核。",
            intercepted, intercepted + executed),
        "gate_hit": _metric(
            "gate_hit", "拦截命中率",
            "拦截后 30 分钟内同（需求, 阶段, 系统）以其它配置成功重跑的占比。高 = 拦的是真问题"
            "且提示可操作；低 = 要么误拦，要么没告诉用户怎么改。",
            int(rerun_ok or 0), intercepted,
            {"window_minutes": 30}),
    }


def contract_metrics(reports: List[Dict[str, Any]]) -> Dict[str, Any]:
    """契约维度：接口可核实率 + 承诺失效率。入参为各需求的回归核验报告。"""
    reports = [r for r in (reports or []) if r]
    checked = sum(int(r.get("checked") or 0) for r in reports)
    regressed = sum(int((r.get("counts") or {}).get("regressed") or 0) for r in reports)
    implemented = sum(int((r.get("counts") or {}).get("implemented") or 0) for r in reports)
    intact = sum(int((r.get("counts") or {}).get("intact") or 0) for r in reports)
    unverifiable = sum(int((r.get("counts") or {}).get("unverifiable") or 0) for r in reports)
    verified = intact + regressed  # 「核到了 / 承诺失效」两类都建立在「当时核到」之上
    return {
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


def _count_by(rows: List[Dict[str, Any]], field: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        key = (r.get(field) or "unknown")
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items()))


def assemble(states: List[Dict[str, Any]], run_stats: Dict[str, Any],
             regression_reports: List[Dict[str, Any]],
             scope: Dict[str, Any] = None) -> Dict[str, Any]:
    """把三组指标拼成一份报告，并带上统一的「怎么读」说明。"""
    metrics: Dict[str, Any] = {}
    metrics.update(run_metrics(run_stats))
    metrics.update(stage_metrics(states))
    metrics.update(contract_metrics(regression_reports))
    low = [m["label"] for m in metrics.values() if m.get("low_sample")]
    return {
        "generated_at": datetime.now().isoformat(),
        "scope": scope or {},
        "metrics": metrics,
        "notes": [
            "所有指标只用已有数据算，分母为 0 时返回 null（不是 0）。",
            "样本 < 5 的指标会标 low_sample——三条运行的 66% 不是结论。",
            "指标用于归因与调参，**不进考核**：拦截率靠调严阈值就能刷高。",
            *([f"样本不足，慎读：{'、'.join(low)}"] if low else []),
        ],
    }
