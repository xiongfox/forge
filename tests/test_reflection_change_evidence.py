"""验收反思 · 代码变更实证注入回归（2026-12-18 build 复盘误判）。

背景：build 阶段重跑后已真实落盘（git 检测 1 新增 + 8 修改），但历史轮次确认过
「写权限被拒绝导致代码未落地」仍被带入产出「已确认事项」，反思又只能拿到正文
与确认项（无 git 变更证据），于是把整段产出判成「代码未落地、均为自声明」，
5 条验收标准被误判未满足。

锁定三件事：
1. `_change_evidence_from_changes` 只认 `checked=True` 的系统检测结果（没检测≠0 变更），
   并按 `per_repo` 归一成证据列表；
2. `_build_reflection_prompt` 把文件清单渲染为「代码变更客观事实」，并明确
   不得凭旧确认文案断言未落地；
3. `_run_reflection_llm` / `_reflect_on_acceptance` / re-reflect 把该证据透传到提示词。
"""

import asyncio

from forge.stage_reflection import ReflectionPromptsMixin
from conftest import make_orchestrator

STAGE = {
    "id": "build",
    "name": "Build · 构建",
    "kind": "claude_code",
    "acceptance": ["已按已确认的技术方案完成代码修改"],
}

CHANGED = {
    "checked": True,
    "added": ["web/vo/TripleMchParamPageVO.java"],
    "modified": ["svc/MerchantInfoManager.java", "front/config.js"],
    "deleted": [],
    "per_repo": [{
        "repo": "支付系统",
        "added": ["web/vo/TripleMchParamPageVO.java"],
        "modified": ["svc/MerchantInfoManager.java", "front/config.js"],
        "deleted": [],
    }],
}

PASS_JSON = (
    '{"overall":"pass","summary":"满足",'
    '"items":[{"criterion":"已按已确认的技术方案完成代码修改","met":true,"comment":"git 检测实际落盘"}],'
    '"suggestions":[]}'
)


class _PromptCapturingLLM:
    def __init__(self, content: str = PASS_JSON):
        self.content = content
        self.calls = []

    async def run_agent_stream(self, role, prompt, provider=None, model=None,
                               system_prompt_override=None, temperature=None):
        self.calls.append({"prompt": prompt, "system": system_prompt_override or ""})
        yield {"type": "content", "text": self.content}


def test_change_evidence_requires_checked_true():
    mixin = ReflectionPromptsMixin()
    assert mixin._change_evidence_from_changes(None) == []
    assert mixin._change_evidence_from_changes({"checked": False, "added": ["a"]}) == []
    # checked=True 但 0 变更也是有效事实（代码确实未落地），不能被丢弃
    ev = mixin._change_evidence_from_changes({"checked": True, "added": [], "modified": [], "deleted": []})
    assert len(ev) == 1 and ev[0]["added"] == [] and ev[0]["modified"] == []


def test_change_evidence_normalizes_per_repo():
    mixin = ReflectionPromptsMixin()
    ev = mixin._change_evidence_from_changes(CHANGED)
    assert ev == [{
        "repo": "支付系统",
        "added": ["web/vo/TripleMchParamPageVO.java"],
        "modified": ["svc/MerchantInfoManager.java", "front/config.js"],
        "deleted": [],
    }]
    # 无 per_repo 时回落顶层清单（repo 留空）
    ev2 = mixin._change_evidence_from_changes({
        "checked": True, "added": ["a"], "modified": [], "deleted": ["b"]})
    assert ev2 == [{"repo": "", "added": ["a"], "modified": [], "deleted": ["b"]}]


def test_reflection_prompt_renders_change_evidence_block():
    mixin = ReflectionPromptsMixin()
    ev = mixin._change_evidence_from_changes(CHANGED)
    prompt = mixin._build_reflection_prompt(
        STAGE, "## 构建变更说明\n已完成", STAGE["acceptance"],
        verifications=None, codebase_count=1, change_evidence=ev)
    assert "代码变更客观事实" in prompt
    assert "代码库：支付系统" in prompt
    assert "新增 1 个 / 修改 2 个 / 删除 0 个" in prompt
    assert "web/vo/TripleMchParamPageVO.java" in prompt
    assert "不得**仅凭历史轮次遗留的确认" in prompt
    # 无证据时不出现该区块（不伪造 0 变更）
    plain = mixin._build_reflection_prompt(
        STAGE, "## 构建变更说明\n已完成", STAGE["acceptance"], codebase_count=1)
    assert "代码变更客观事实" not in plain


def test_run_reflection_llm_injects_change_evidence_into_prompt():
    orch = make_orchestrator()
    orch.llm = _PromptCapturingLLM()
    ev = orch._change_evidence_from_changes(CHANGED)
    data = asyncio.run(orch._run_reflection_llm(
        STAGE, "requirements:r", "## 构建变更说明\n已落盘", STAGE["acceptance"],
        change_evidence=ev))
    prompt = orch.llm.calls[0]["prompt"]
    assert "代码变更客观事实" in prompt
    assert "svc/MerchantInfoManager.java" in prompt
    assert data["overall"] == "pass"


def test_reflect_on_acceptance_forwards_change_evidence():
    orch = make_orchestrator()
    orch.llm = _PromptCapturingLLM()
    ev = orch._change_evidence_from_changes(CHANGED)

    async def _consume():
        out = []
        async for item in orch._reflect_on_acceptance(
                STAGE, "requirements:r", "## 构建变更说明\n已落盘",
                STAGE["acceptance"], "ollama", "chat", change_evidence=ev):
            out.append(item)
        return out

    events = asyncio.run(_consume())
    assert any(e.get("type") == "reflection_result" for e in events)
    assert "代码变更客观事实" in orch.llm.calls[0]["prompt"]
