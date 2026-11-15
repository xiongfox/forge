"""阶段提示词配置的静态不变量测试（纯配置校验，不依赖 LLM / DB）。

锁住两个曾经真实踩过的坑：

1. **失效的供应商 / 模型引用**：`test` 阶段曾写 `provider: qwen` / `model: qwen-plus`，
   而 `config/providers.yaml` 从未有过 `qwen` 供应商 —— 运行期
   `LLMClient.get_provider('qwen')` 直接抛 `KeyError: 未知供应商`，test 阶段起跑即崩
   （只有前端显式传参时才侥幸不报错）。这里对全阶段做静态校验，让同类错误在 CI 就暴露。

2. **「待确认事项」规范被复制粘贴**：该规范曾在 7 个子提示词里各存一份
   （「待确认事项」提法 21 处、「严禁跨项串内容」5 份副本、「章节分离约定」6 份），
   改一处要改 7 处且措辞已漂移；副本里还混进 4 处字面量 `\\n`（YAML `|` 块里误写转义），
   模型收到的是「反斜杠 + 缩进」拼成的长行。现在统一走 `{pending_format_guide}` 占位符
   （正文见 `forge.stage_runners._PENDING_FORMAT_GUIDE`），本测试保证不会回潮。
"""

from pathlib import Path

import pytest
import yaml

from forge.stage_runners import _PENDING_FORMAT_GUIDE, StageRunnersMixin
from forge.stage_prompts import _SYSTEM_PLACEHOLDERS, StagePromptsMixin
from forge.stage_constants import (
    _PENDING_SUGGEST_RE, _PENDING_IMPACT_RE, _PENDING_INPUT_RE,
    _PENDING_UNCHECKED_RE, _PENDING_CHECKED_RE,
)
from forge.stage_config import resolve_sdlc_config

ROOT = Path(__file__).resolve().parent.parent
PROVIDERS = yaml.safe_load((ROOT / "config" / "providers.yaml").read_text(encoding="utf-8"))
# 走加载器解析而非读原始 YAML：sdlc.yaml 已改为 stage_catalog + default_workflow，
# 提示词正文外置到 config/stage_content/*.md，只有 resolve_sdlc_config 会把正文注入
# stage.prompt / stage.phases[].prompt——本文件校验的正是「运行期真正下发给模型」的模板。
STAGES = list(resolve_sdlc_config(ROOT / "config" / "sdlc.yaml")["stages"].values())

# 收口「待确认事项」的子提示词（其余子阶段刻意不含：如 static_reviewer 明确「不列待确认事项」）
GUIDE_PROMPT_KEYS = [
    ("research", "main"),
    ("plan", "main"),
    ("design", "system_architect"),
    ("design", "frontend_prototype"),
    ("build", "main"),
    ("review", "business_reviewer"),
    ("test", "test_architect"),
]


def _prompt(stage_id: str, key: str) -> str:
    stage = next(s for s in STAGES if s["id"] == stage_id)
    if key == "main":
        return stage.get("prompt") or ""
    return next(p["prompt"] for p in stage.get("phases") or [] if p["role"] == key)


def _all_prompts():
    for s in STAGES:
        if s.get("prompt"):
            yield s["id"], "main", s["prompt"]
        for p in s.get("phases") or []:
            yield s["id"], p["role"], p.get("prompt") or ""


# ---------------------------------------------------------------- 供应商 / 模型引用


def test_every_stage_provider_exists():
    """每个阶段声明的 provider 必须真实存在于 providers.yaml。"""
    known = set(PROVIDERS["providers"])
    bad = [(s["id"], s.get("provider")) for s in STAGES
           if s.get("provider") and s["provider"] not in known]
    assert not bad, f"阶段引用了不存在的供应商（运行期会 KeyError）: {bad}；可用: {sorted(known)}"


def test_every_stage_model_belongs_to_its_provider():
    """阶段声明的 model 必须在该供应商的 models / default_model / 别名里，否则同样跑不通。"""
    bad = []
    for s in STAGES:
        provider, model = s.get("provider"), s.get("model")
        if not provider or not model:
            continue
        conf = PROVIDERS["providers"][provider]
        allowed = set(conf.get("models") or [])
        allowed.add(conf.get("default_model"))
        allowed.update((conf.get("model_aliases") or {}).keys())
        if model not in allowed:
            bad.append((s["id"], provider, model, sorted(a for a in allowed if a)))
    assert not bad, f"阶段声明的模型不属于对应供应商: {bad}"


# ------------------------------------------------------- 待确认规范：单一事实源


def test_pending_guide_placeholder_is_registered_as_system_placeholder():
    """占位符须登记为系统注入占位符，否则自定义覆盖丢掉它时不会告警 / 不会被补回。"""
    assert "pending_format_guide" in _SYSTEM_PLACEHOLDERS


@pytest.mark.parametrize("stage_id,key", GUIDE_PROMPT_KEYS)
def test_guide_prompts_reference_single_source(stage_id, key):
    """收口子提示词只引用占位符，不再内联通用规范。"""
    text = _prompt(stage_id, key)
    assert "{pending_format_guide}" in text, f"{stage_id}/{key} 未引用统一格式占位符"
    # 通用规范的核心表述不得再出现在模板里（否则就是又复制了一份）
    for dup in ("严禁跨项串内容", "章节分离约定", "必须紧跟一行 `- 建议：…`"):
        assert dup not in text, f"{stage_id}/{key} 仍内联了通用规范片段：{dup}"


def test_no_prompt_contains_literal_backslash_n():
    """YAML `|` 块里的 `\\n` 是字面量（不换行），会把缩进拼成长行喂给模型。"""
    bad = [(sid, key) for sid, key, t in _all_prompts() if "\\n" in t]
    assert not bad, f"提示词含字面量 \\n: {bad}"


def test_guide_constant_has_no_literal_backslash_n():
    assert "\\n" not in _PENDING_FORMAT_GUIDE


def test_acceptance_not_duplicated_as_prompt_text():
    """提示词里不该再出现成段的「待确认事项」格式说明（章节名会由占位符注入）。"""
    # 允许出现「待确认事项」这个词（用于指代），但每个提示词内不应重复讲格式
    for sid, key, text in _all_prompts():
        assert text.count("{pending_format_guide}") <= 1, f"{sid}/{key} 重复引用了占位符"


# ------------------------------------------------- 规范正文与解析器 / 渲染器一致


def test_guide_renders_into_prompt():
    out = StageRunnersMixin._render("A\n{pending_format_guide}\nB",
                                    pending_format_guide=_PENDING_FORMAT_GUIDE)
    assert "{pending_format_guide}" not in out
    assert "## 待确认事项" in out and "## 已确认事项" in out


def test_guide_lines_are_parsable_by_pending_parsers():
    """规范里的示例行必须能被工作台的解析正则识别（否则模型照格式写也解析不出来）。"""
    todo = [ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if "待确认事项".startswith(ln.strip()[:1])]
    assert todo, "规范缺少待确认事项章节"

    # 模板示例行（`- [ ] <…>` / 缩进的 `- 建议：` 等）逐行过正则
    sample_todo = next(ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if ln.strip().startswith("- [ ]"))
    sample_checked = next(ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if ln.strip().startswith("- [x]"))
    sample_suggest = next(ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if "建议：" in ln)
    sample_impact = next(ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if "影响：" in ln)
    sample_input = next(ln for ln in _PENDING_FORMAT_GUIDE.splitlines() if "需输入：" in ln)

    assert _PENDING_UNCHECKED_RE.match(sample_todo), f"未勾选项示例无法解析: {sample_todo!r}"
    assert _PENDING_CHECKED_RE.match(sample_checked), f"已勾选项示例无法解析: {sample_checked!r}"
    assert _PENDING_SUGGEST_RE.match(sample_suggest), f"建议子行无法解析: {sample_suggest!r}"
    assert _PENDING_IMPACT_RE.match(sample_impact), f"影响子行无法解析: {sample_impact!r}"
    assert _PENDING_INPUT_RE.match(sample_input), f"需输入子行无法解析: {sample_input!r}"


def test_override_missing_guide_is_flagged_degraded():
    """需求级 / 全局自定义提示词丢掉占位符时应被判为退化（并可由 patch 补回）。"""
    default = "分析\n{pending_format_guide}\n{codebase}\n"
    custom = "分析\n{codebase}\n"
    health = StagePromptsMixin._prompt_health(default, custom)
    assert health.get("degraded") is True
    assert "pending_format_guide" in (health.get("missing_placeholders") or [])
    # 覆盖齐全时不告警
    assert StagePromptsMixin._prompt_health(default, default) == {}
