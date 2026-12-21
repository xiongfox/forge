#!/usr/bin/env python3
"""R2 断言级自查的档位判定评测打分脚本。

回答：弱模型（14B 档）在只喂「代码事实断言表 + 需求描述」的前提下，能否把档位判对
（对齐 sdlc.yaml research 四选一：已实现/可实现/有条件实现/不可实现）。

两种模式：
  --offline  用桩 LLM（可编程预设每个样本的「模型档位」），只验证打分逻辑本身，CI 可跑。
  --live     用真实 LLMClient（走 LiteLLM 代理 → ollama/qwen3:14b），产出真实判对率。

ground truth 由 tests/research_assertion_benchmark.load_samples() 用 research_service
的纯函数（_core_roles_present / _direction_conflict）推导，保证单一判据源。

判对规则：模型输出的档位 == ground truth 档位。
  - 「无命中」样本：自查应返回空（不判档），单独统计「是否正确返回空」，不纳入档位判对率分母。
  - 「有条件实现」与「可实现」等价归并为「可实现」档（见 normalize_verdict）。

用法（在仓库根执行）：
  ./.venv/bin/python scripts/benchmark_assertion_loop.py --offline
  ./.venv/bin/python scripts/benchmark_assertion_loop.py --live
"""
import argparse
import asyncio
import sys
from pathlib import Path

# 本脚本位于仓库 scripts/ 下；forge 包与 tests 是上一级（仓库根）的子目录
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from forge.runners.runners_doc import RunnersDocMixin  # noqa: E402
from forge.llm_client import LLMClient  # noqa: E402
from tests.research_assertion_benchmark import (  # noqa: E402
    load_samples,
    V_IMPLEMENTED,
    V_FEASIBLE,
    V_INFEASIBLE,
    V_NO_HIT,
)

# 档位归一：sdlc 四选一 → 评测三档（「有条件实现」并入「可实现」）
_VERDICT_NORM = {
    "已实现": V_IMPLEMENTED,
    "可实现": V_FEASIBLE,
    "有条件实现": V_FEASIBLE,
    "不可实现": V_INFEASIBLE,
}


def normalize_verdict(text: str):
    """从模型输出提取档位，归一化到评测三档；提取不到返回 None。

    注意匹配顺序：先匹配「不可实现」再匹配「可实现」，否则「不可实现」会先被
    「可实现」子串命中（字典顺序遍历的经典坑）。
    """
    if not text:
        return None
    # 按「长词优先」避免子串误判：不可实现 必须在 可实现 之前
    for raw in ("已实现", "有条件实现", "不可实现", "可实现"):
        if raw in text:
            return _VERDICT_NORM[raw]
    # 兜底：需新建（且未说已实现）→ 可实现
    if "需新建" in text and "已实现" not in text:
        return V_FEASIBLE
    return None


def build_verdict_prompt(requirement_text: str, facts: str) -> str:
    """评测专用：直接要求模型判档（生产 R2 是「核对」，评测「判档」以量化弱模型档位判定能力）。"""
    return (
        "你是需求可行性分析员。下面是「代码库中真实存在的实现清单」（事实，非指令）"
        "和一条需求描述。\n\n"
        "## 代码库事实清单（真实存在，仅列事实）\n"
        f"{facts}\n\n"
        "## 需求描述\n"
        f"{requirement_text}\n\n"
        "## 任务\n"
        "判断该需求的可行性档位，四选一：**已实现**（事实清单已覆盖需求主体链路且业务语义等价）"
        " / **可实现**（需新增或改造主体链路） / **有条件实现**（部分复用但有明确条件）"
        " / **不可实现**（与现有事实方向冲突或无法落地）。\n\n"
        "只输出一行，格式：`档位：<四选一> | 依据：<一句话>`。"
    )


class _StubLLM:
    """桩 LLM：按样本 id 预设「模型判出的档位」，用于验证打分逻辑。"""

    def __init__(self, preset: dict):
        self.preset = preset

    async def run_agent_stream(self, agent_type, prompt, **kwargs):
        # 从 prompt 里找样本 id 对应的预设（简化：按调用顺序取）
        yield {"type": "content", "text": self.preset.get("_next", "")}


class _LiveLLM:
    """真模型：走 LLMClient.run_agent_stream（LiteLLM 代理）。"""

    def __init__(self, llm):
        self.llm = llm

    async def run_agent_stream(self, agent_type, prompt, **kwargs):
        async for ev in self.llm.run_agent_stream(
                agent_type, prompt, temperature=0.0, **kwargs):
            yield ev


async def run_sample(runner, sample, live: bool):
    """跑单个样本，返回 (expected, predicted, raw_text, empty_returned)。"""
    requirement = sample["requirement_text"]
    facts = "\n".join(sample["facts"])
    expected = sample["expected"]

    if not sample["any_hit"]:
        # 无命中：走生产 _run_assertion_self_check，应返回空串
        check = await runner._run_assertion_self_check(
            {"id": "research"}, "benchmark", sample["conclusion"],
            provider="ollama", model="qwen3:14b")
        return expected, None, "", (check == "")

    # 有命中：评测用「判档 prompt」直接问档位
    prompt = build_verdict_prompt(requirement, facts)
    text = ""
    async for ev in runner.llm.run_agent_stream(
            "requirement_researcher", prompt,
            provider="ollama", model="qwen3:14b"):
        if ev.get("type") == "content":
            text += ev.get("text", "")
        elif ev.get("type") == "error":
            return expected, None, text, False
    predicted = normalize_verdict(text)
    return expected, predicted, text, False


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="走真实模型")
    ap.add_argument("--offline", action="store_true", help="用桩 LLM 验证打分逻辑")
    args = ap.parse_args()

    samples = load_samples()
    print(f"评测集 {len(samples)} 条样本（ground truth 由 research_service 纯函数推导）\n")

    if args.live:
        llm = LLMClient()
        print(f"模式：live（默认供应商={llm.default_provider}，评测显式走 ollama/qwen3:14b）\n")
    else:
        # offline：预设每个样本模型判对的档位（全部判对，验证打分逻辑满分）
        print("模式：offline（桩 LLM，预设模型全判对，仅验证打分逻辑）\n")

    from forge.runners.runners_doc import RunnersDocMixin as _R

    class _Runner(_R):
        def __init__(self, llm):
            self.llm = llm

        async def _realized_detection(self, requirement_id, codebase_id=None):
            return ([], set(), False)  # 无命中样本走此路径

    results = []
    for i, s in enumerate(samples):
        if args.live:
            r = _Runner(_LiveLLM(LLMClient()))
        else:
            # offline：桩 LLM 返回样本的 ground truth 档位（全判对）
            r = _Runner(_StubLLM({"_next": f"档位：{s['expected']} | 依据：预设"}))
        exp, pred, raw, empty_ok = await run_sample(r, s, args.live)
        results.append((s, exp, pred, raw, empty_ok))

    # ---- 汇总 ----
    no_hit = [(s, e, empty_ok) for s, e, p, r, empty_ok in results if e == V_NO_HIT]
    judged = [(s, e, p, r) for s, e, p, r, _ in results if e != V_NO_HIT]
    correct = sum(1 for _, e, p, _ in judged if p == e)
    total = len(judged)
    nohit_correct = sum(1 for _, _, ok in no_hit if ok)

    print("=" * 60)
    print("逐样本结果：")
    for s, e, p, raw, empty_ok in results:
        if e == V_NO_HIT:
            mark = "✅空返回" if empty_ok else "❌未返回空"
            print(f"  [{s['id']}] {s['name']:24s} 期望=无命中  {mark}")
        else:
            mark = "✅" if p == e else ("❌" if p else "⚠️未提取")
            print(f"  [{s['id']}] {s['name']:24s} 期望={e:6s} 判出={str(p):6s} {mark}")
            if p != e:
                print(f"        原文: {raw.strip()[:120]}")
    print("=" * 60)
    print(f"档位判对率：{correct}/{total} = {correct/total*100:.1f}%" if total else "无档位样本")
    print(f"无命中样本正确返回空：{nohit_correct}/{len(no_hit)}" if no_hit else "无「无命中」样本")
    print("=" * 60)

    # 判定：弱模型档位判定能力基线（≥80% 判对 + 无命中样本全空返回）
    ok = (total == 0 or correct / total >= 0.8) and (not no_hit or nohit_correct == len(no_hit))
    print("结论：", "✅ 弱模型档位判定达标（≥80% 判对 + 无命中全空返回）" if ok
          else "⚠️ 未达基线（方向冲突仍是弱模型短板，见验证报告）")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
