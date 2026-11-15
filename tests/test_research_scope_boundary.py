"""研究阶段「未调研系统禁止下结论」的边界约束测试。

背景：按系统推进（filter_ids 只含一个系统）时，上下文里只有该系统的目录树与源码，
但需求天然横跨多个系统。模型无法区分「这个系统里确实没有」和「这个系统的代码我根本
没看到」，于是把「没看到」当成「不存在」。

实测事故（2026-11-15）：只扫支付系统，「需求功能点 ↔ 现有实现对照表」却判定订单系统的
支付方式映射存在缺口需新增；而订单系统里 PaymentWayEnum.YESHANG_CARD_PAY(56) /
PaymentChannelEnum.YESHANG_CARD_PAY(29) / queryYeshangCardByOrderId 早已实现。
照该结论改会造重复枚举。

修复手段是「显式告知边界」：上下文里注入本次调研范围声明 + 提示词里加对偶约束
（已实现优先 ↔ 未调研禁止判缺口）。本文件锁住这三处不再退化。
"""

import asyncio
from pathlib import Path

from forge.stage_content import StageContentMixin
from forge.stage_repo import StageRepoMixin

ROOT = Path(__file__).resolve().parents[1]
RESEARCH_PROMPT = ROOT / "config" / "stage_content" / "research.prompt.md"

PAY = {"id": "cb_pay", "name": "支付系统", "branch": "b_yeshang",
       "local_path": "", "git_url": "git@x"}
ORDER = {"id": "cb_order", "name": "订单系统", "branch": "b_yeshang",
         "local_path": "", "git_url": "git@y"}


def _block(included, excluded):
    return StageContentMixin._scope_boundary_block(included, excluded)


# ----------------------- 范围声明块 -----------------------

def test_no_block_when_every_binding_is_injected():
    """全部绑定库都注入了 → 不存在「未调研系统」，不该出现任何声明（无副作用）。"""
    assert _block([{"id": "a", "name": "支付系统"}], []) == ""


def test_no_block_when_included_empty():
    """filter_ids 指向不存在的绑定时，不能生成一个没有主体的范围声明。"""
    assert _block([], [{"id": "b", "name": "订单系统"}]) == ""


def test_block_names_both_sides_and_forbids_gap_conclusion():
    out = _block([{"id": "a", "name": "支付系统"}],
                 [{"id": "b", "name": "订单系统"}])
    assert "支付系统" in out and "订单系统" in out
    assert "未验证" in out
    # 三条禁令缺一不可：不进对照表判定列、不写缺口措辞、不降级整体结论
    assert "不得写入" in out
    assert "不得表述为" in out
    assert "不得据此把整体可行性结论降级" in out
    # 交互章节必须保留（台账素材来源），只是对端证据要标待确认
    assert "待对端调研确认" in out


# ----------------------- _codebase_str 接线 -----------------------

class _DB:
    def __init__(self, binds):
        self._b = binds

    async def list_codebase_bindings(self, _rid):
        return self._b


class _State:
    def __init__(self, binds):
        self.forge_db = _DB(binds)


class _Runner(StageContentMixin, StageRepoMixin):
    def __init__(self, binds):
        self.state = _State(binds)


def _repo(root: Path, pkg: str, cls: str, keyword: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "README.md").write_text(f"{keyword} 说明\n", encoding="utf-8")
    d = root / pkg
    d.mkdir()
    (d / f"{cls}.java").write_text(
        f"package {pkg};\npublic class {cls} {{\n"
        f"    // {keyword} 关键实现\n    public void run() {{}}\n}}\n",
        encoding="utf-8")
    return root


def _two_system_runner(tmp_path, filter_pay=True):
    pay_dir = _repo(tmp_path / "pay", "yeshang", "YeshangCardPayService", "冶商支付")
    order_dir = _repo(tmp_path / "order", "yeshang", "OrderMoneyPaymentItemService", "冶商订单")
    binds = [
        dict(PAY, local_path=str(pay_dir)),
        dict(ORDER, local_path=str(order_dir)),
    ]
    return _Runner(binds)


def test_codebase_str_declares_scope_when_only_one_system_selected(tmp_path):
    runner = _two_system_runner(tmp_path)
    out = asyncio.run(runner._codebase_str(
        "requirements:x", "冶商支付需求", filter_ids=["cb_pay"]))

    assert "本次调研的代码库范围" in out
    assert "订单系统" in out           # 未注入系统被点名，模型才知道边界
    assert "未验证" in out
    # 未选中系统的源码不得混入上下文（否则边界声明也救不了「已实现」判定）
    assert "YeshangCardPayService" in out
    assert "OrderMoneyPaymentItemService" not in out


def test_codebase_str_has_no_scope_block_when_all_systems_selected(tmp_path):
    runner = _two_system_runner(tmp_path)
    out = asyncio.run(runner._codebase_str("requirements:x", "冶商支付需求"))
    assert "本次调研的代码库范围" not in out
    assert "YeshangCardPayService" in out
    assert "OrderMoneyPaymentItemService" in out


# ----------------------- 多代码库专项指引 -----------------------

def test_multi_codebase_guidance_forbids_verdict_on_unscanned_system():
    runner = _Runner([PAY, ORDER])
    guidance = asyncio.run(runner._multi_codebase_guidance(
        "requirements:x", filter_ids=["cb_pay"]))
    assert "订单系统" in guidance
    assert "未验证" in guidance
    assert "不得" in guidance
    # 交互章节仍要求写，不能因为「没调研」就把整章删掉
    assert "跨代码库数据交互" in guidance


# ----------------------- 提示词模板锁定 -----------------------

def test_research_prompt_carries_scope_boundary_rule():
    text = RESEARCH_PROMPT.read_text(encoding="utf-8")
    assert "# 调研范围边界" in text, "research 提示词缺失「调研范围边界」规则节"
    assert "未调研" in text
    assert "⚠️ 未验证" in text
    # 必须与「已实现优先」形成对偶，而不是单向鼓励判已实现
    assert "对偶约束" in text
    # 自查方法论：缺口结论必须能指回注入的代码
    assert "是否真的" in text


# ----------------------- 验收项锁定 -----------------------

def _research_acceptance():
    from forge.stage_config import resolve_sdlc_config
    d = resolve_sdlc_config(str(ROOT / "config" / "sdlc.yaml"))
    return d["stages"]["research"]["acceptance"]


def test_research_acceptance_declares_unscanned_system_rule():
    """验收清单里必须有这一条，否则人审与 reflection 都不会检查越界结论。"""
    acc = _research_acceptance()
    assert any("未调研系统" in a for a in acc), "research 验收项缺失「未调研系统不得判缺口」"


def test_scope_acceptance_is_not_single_system_exempted():
    """这条验收项不能被「单系统豁免」跳过。

    `_apply_single_system_exemption` 会把 criterion 命中「跨系统 / 多代码库 / 对端系统」
    等关键词的未满足项判为 N/A。而「只调研了部分系统」恰恰在单系统运行时最容易发生
    （本次事故就是单系统跑支付系统、却判定订单系统缺口），一旦措辞命中豁免词，这条
    验收在最需要它的场景会静默失效。
    """
    from forge.stage_reflection import StageReflectionMixin

    hints = ("跨代码库数据交互", "跨系统交互", "跨系统契约专章", "跨系统数据交互",
             "多代码库", "对端系统", "跨系统契约")
    line = next(a for a in _research_acceptance() if "未调研系统" in a)
    hit = [h for h in hints if h in line]
    assert not hit, f"验收项措辞命中单系统豁免关键词 {hit}，会在单系统运行时被跳过"
    assert callable(StageReflectionMixin._apply_single_system_exemption)
