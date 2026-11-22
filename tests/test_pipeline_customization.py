"""需求级管道定制回归：顺序（M1）/ 启停（M2）/ 自定义阶段（M3）。

核心底线：未做任何定制时，`effective_pipeline` 必须与 `stage_orchestrator.stage_order`
逐项一致（回归 469 passed 已证明消费方切换无副作用），本文件锁住定制后的行为。
"""

import copy

import pytest

from conftest import REQ, MemoryForgeDB, make_orchestrator


class PipelineDB(MemoryForgeDB):
    """内存版覆盖层 / 自定义阶段存储，语义对齐 db_prompts.PromptsRepoMixin。"""

    def __init__(self):
        super().__init__()
        self.overrides = {}     # (req, stage) -> dict
        self.custom = {}        # (req, stage) -> dict

    async def list_stage_overrides(self, requirement_id):
        return {sid: copy.deepcopy(ov)
                for (rid, sid), ov in self.overrides.items() if rid == requirement_id}

    async def save_stage_override(self, requirement_id, stage_id, patch):
        key = (requirement_id, stage_id)
        merged = dict(self.overrides.get(key) or {})
        for k, v in patch.items():
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
        merged["requirement_id"] = requirement_id
        merged["stage_id"] = stage_id
        if len(merged) <= 2:
            self.overrides.pop(key, None)
        else:
            self.overrides[key] = merged
        return dict(merged)

    async def delete_stage_override(self, requirement_id, stage_id):
        self.overrides.pop((requirement_id, stage_id), None)

    async def list_custom_stages(self, requirement_id):
        return [copy.deepcopy(d) for (rid, _), d in self.custom.items()
                if rid == requirement_id]

    async def list_all_custom_stages(self):
        return [copy.deepcopy(d) for d in self.custom.values()]

    async def get_custom_stage(self, requirement_id, stage_id):
        d = self.custom.get((requirement_id, stage_id))
        return copy.deepcopy(d) if d else None

    async def save_custom_stage(self, requirement_id, defn):
        data = dict(defn)
        data["requirement_id"] = requirement_id
        data["stage_id"] = data["id"]
        self.custom[(requirement_id, data["id"])] = data
        return dict(data)

    async def delete_custom_stage(self, requirement_id, stage_id):
        self.custom.pop((requirement_id, stage_id), None)


def make_orch(linear: bool = True):
    """构造测试用 orchestrator（内存桩）。

    **依赖没有默认值**：未声明上游 = 独立节点（`needs` 缺省即空）。历史用例几乎
    全部基于「顺序执行」的流程语义，所以这里默认把每个阶段的上游显式写成「它之前的
    全部阶段」（等价于改造前的线性默认），让老断言继续有效。

    专测「初始各阶段互不依赖」的用例传 `linear=False`，那才是真正的默认状态。
    """
    orch = make_orchestrator()
    pdb = PipelineDB()
    orch.forge_db = pdb
    orch.state.forge_db = pdb
    if linear:
        for i, sid in enumerate(CATALOG_ORDER):
            if i == 0:
                continue
            pdb.overrides[(REQ, sid)] = {
                "requirement_id": REQ, "stage_id": sid,
                "needs": list(CATALOG_ORDER[:i]),
            }
    return orch, pdb


CATALOG_ORDER = ["research", "plan", "design", "build", "review", "test"]


def compliance_def(**kw):
    d = {
        "id": "compliance",
        "name": "合规审查",
        "label": "合规审查",
        "order": 4.5,
        "kind": "doc",
        "execution_mode": "self",
        "provider": "ollama",
        "model": "chat",
        "prompt": "你是合规审查员。需求：{requirement_content}",
        "acceptance": ["逐条给出合规结论"],
        "input_doc_types": ["design"],
        "doc_type": "compliance",
    }
    d.update(kw)
    return d


# ---------------------------------------------------------------------------
# M1：顺序定制
# ---------------------------------------------------------------------------
async def test_default_pipeline_equals_catalog_order():
    """未定制 = catalog 原序（回归底线）。"""
    orch, _ = make_orch()
    eff = await orch.effective_pipeline(REQ)
    assert eff["order"] == CATALOG_ORDER
    assert eff["disabled"] == []
    assert eff["custom"] == []
    # 无 requirement_id 的全局场景同样回落 catalog
    assert (await orch.effective_pipeline())["order"] == CATALOG_ORDER


async def test_roles_override_merges_into_effective_stage():
    """执行角色覆盖（阶段模板播种写入）合并进生效阶段定义；空列表 = 未设置，不覆盖。

    运行侧 resolve_persona / 提示词渲染读 effective 阶段 dict 的 roles——合并点
    只在 effective_pipeline 一处（单一判据源），不得在 runners / render 各判一套。
    """
    orch, pdb = make_orch()
    base_roles = list(orch.stages["research"].get("roles") or [])
    new_roles = ["general_doc_writer"] if base_roles != ["general_doc_writer"] else ["product_designer"]

    await pdb.save_stage_override(REQ, "research", {"roles": new_roles})
    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["research"]["roles"] == new_roles

    # 空列表 = 未设置 → 沿用 catalog 默认
    await pdb.save_stage_override(REQ, "research", {"roles": []})
    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["research"]["roles"] == base_roles

    # 清除覆盖 → 恢复 catalog 默认
    await pdb.save_stage_override(REQ, "research", {"roles": None})
    eff = await orch.effective_pipeline(REQ)
    assert eff["stages"]["research"]["roles"] == base_roles


async def test_order_override_reorders_and_restores():
    """需求级 order 覆盖可改变顺序；清除覆盖后恢复原序。"""
    orch, pdb = make_orch()
    await pdb.save_stage_override(REQ, "plan", {"order": 0.5})
    eff = await orch.effective_pipeline(REQ)
    assert eff["order"][0] == "plan"
    assert eff["order"][1:] == ["research", "design", "build", "review", "test"]

    await pdb.save_stage_override(REQ, "plan", {"order": None})
    assert (await orch.effective_pipeline(REQ))["order"] == CATALOG_ORDER


async def test_effective_stage_order_returns_definitions():
    orch, pdb = make_orch()
    await pdb.save_stage_override(REQ, "test", {"order": 1.5})
    defs = await orch.effective_stage_order(REQ)
    assert [d["id"] for d in defs] == [
        "research", "test", "plan", "design", "build", "review"]
    assert all(isinstance(d, dict) and "name" in d for d in defs)


# ---------------------------------------------------------------------------
# M2：阶段启停 + 门禁透明跳过
# ---------------------------------------------------------------------------
async def test_disabled_stage_removed_from_pipeline():
    orch, pdb = make_orch()
    await pdb.save_stage_override(REQ, "research", {"enabled": False})
    eff = await orch.effective_pipeline(REQ)
    assert "research" not in eff["order"]
    assert "research" not in eff["stages"]
    assert eff["disabled"] == ["research"]
    assert eff["order"] == CATALOG_ORDER[1:]


async def test_check_gate_blocks_normal_upstream():
    """未停用时，plan 依赖 research 未确认 → 仍拦截（既有门禁不退化）。"""
    orch, _ = make_orch()
    states = await orch.state.list_states_for_system(REQ)
    gate = await orch.check_gate(REQ, "plan", states)
    assert gate["ok"] is False
    assert gate["missing"] == ["research"]


async def test_check_gate_skips_disabled_upstream():
    """需求不需要调研：research 停用 → plan 可直接运行（透明跳过）。"""
    orch, pdb = make_orch()
    await pdb.save_stage_override(REQ, "research", {"enabled": False})
    eff = await orch.effective_pipeline(REQ)
    states = await orch.state.list_states_for_system(REQ)
    gate = await orch.check_gate(REQ, "plan", states, pipeline=eff)
    assert gate["ok"] is True
    assert gate["missing"] == []


async def test_upstream_pending_skips_disabled():
    orch, pdb = make_orch()
    orch.state.put("research", "",
                   "## 待确认事项\n- [ ] 待拍板的口径问题\n  - 建议：采用 A 方案",
                   status="draft")
    # 未停用：上游待确认项会被收集
    assert "research" in await orch.get_upstream_pending(REQ, "plan")
    # 停用后：透明跳过
    await pdb.save_stage_override(REQ, "research", {"enabled": False})
    assert await orch.get_upstream_pending(REQ, "plan") == {}


async def test_downstream_ids_equals_legacy_slice_when_default():
    """未定制时反向依赖图与旧的「order 索引切片」完全等价。"""
    orch, _ = make_orch()
    eff = await orch.effective_pipeline(REQ)
    for i, sid in enumerate(CATALOG_ORDER):
        assert orch.downstream_ids(eff["stages"], eff["order"], sid) == CATALOG_ORDER[i + 1:]


async def test_downstream_graph_excludes_disabled():
    orch, pdb = make_orch()
    await pdb.save_stage_override(REQ, "design", {"enabled": False})
    eff = await orch.effective_pipeline(REQ)
    down = orch.downstream_ids(eff["stages"], eff["order"], "plan")
    assert "design" not in down
    # build 依赖 design（已停用），但经 review/test 的传递依赖仍应被找到
    assert "review" in down and "test" in down


async def test_mark_downstream_stale_skips_disabled_stage():
    """停用阶段的已有产出不会被重跑上游标脏。"""
    orch, pdb = make_orch()
    orch.state.put("design", "", "旧设计稿", status="confirmed")
    orch.state.put("review", "", "旧评审稿", status="confirmed")
    await pdb.save_stage_override(REQ, "design", {"enabled": False})
    await orch.mark_downstream_stale(REQ, "plan")
    assert not (await orch.state.get_state(REQ, "design", None)).get("stale")
    assert (await orch.state.get_state(REQ, "review", None)).get("stale") is True


# ---------------------------------------------------------------------------
# M3：自定义阶段
# ---------------------------------------------------------------------------
def test_validate_custom_stage_id_and_conflicts():
    orch, _ = make_orch()
    ok, err, _ = orch.validate_custom_stage(compliance_def(id="Bad-ID"), REQ)
    assert not ok and "id" in err
    ok, err, _ = orch.validate_custom_stage(compliance_def(id="research"), REQ)
    assert not ok and "冲突" in err
    ok, err, _ = orch.validate_custom_stage(
        compliance_def(), "requirements:other",
        all_custom=[compliance_def(requirement_id="requirements:third")])
    assert not ok and "全局唯一" in err


def test_validate_custom_stage_fields():
    orch, _ = make_orch()
    ok, err, _ = orch.validate_custom_stage(compliance_def(acceptance=[]), REQ)
    assert not ok and "验收标准" in err
    ok, err, _ = orch.validate_custom_stage(compliance_def(kind="unknown"), REQ)
    assert not ok and "kind" in err
    ok, _, d = orch.validate_custom_stage(
        compliance_def(kind="claude_code", execution_mode="self"), REQ,
        provider_names={"ollama"})
    assert ok and d["execution_mode"] == "shell" and d["shell_cli"] == "claude"
    ok, err, _ = orch.validate_custom_stage(
        compliance_def(provider="not_registered"), REQ, provider_names={"ollama"})
    assert not ok and "注册表" in err


def test_validate_custom_doc_stage_normalizes_roles_on_write():
    """doc 阶段落库即写入合法 role，不再把 [] 存下去等运行期兜底。"""
    from forge.doc_roles import DEFAULT_DOC_ROLE

    orch, _ = make_orch()
    # UI 已下线 roles 输入 → 请求体不带 roles
    ok, err, d = orch.validate_custom_stage(compliance_def(), REQ)
    assert ok, err
    assert d["roles"] == [DEFAULT_DOC_ROLE]

    # 显式给了空 roles 同样收敛
    ok, err, d = orch.validate_custom_stage(compliance_def(roles=[]), REQ)
    assert ok, err
    assert d["roles"] == [DEFAULT_DOC_ROLE]

    # 给了合法角色则保留
    ok, err, d = orch.validate_custom_stage(
        compliance_def(roles=["requirement_researcher"]), REQ)
    assert ok, err
    assert d["roles"] == ["requirement_researcher"]


def test_validate_custom_multi_doc_roles_not_touched():
    """multi_doc 的 roles 不参与执行（角色来自 phases[].role），前移不得误伤。"""
    orch, _ = make_orch()
    phases = [{"role": "compliance_checker", "prompt": "逐条核对 {requirement_content}"}]
    ok, err, d = orch.validate_custom_stage(
        compliance_def(kind="multi_doc", roles=[], phases=phases), REQ)
    assert ok, err
    # 仍是空：multi_doc 不写默认 doc 角色
    assert d["roles"] == []
    assert d["phases"][0]["role"] == "compliance_checker"


def test_validate_custom_doc_persona_override():
    """doc 阶段人格覆盖：strip + 保留内部换行；空白视为未设置；过长拒绝。"""
    from forge.pipeline_service import PERSONA_OVERRIDE_MAX_CHARS

    orch, _ = make_orch()
    ok, err, d = orch.validate_custom_stage(
        compliance_def(persona_override="  你是专属助手\n第 2 行  "), REQ)
    assert ok, err
    assert d["persona_override"] == "你是专属助手\n第 2 行"

    # 纯空白 → 不落库
    ok, _, d = orch.validate_custom_stage(compliance_def(persona_override="   "), REQ)
    assert ok and "persona_override" not in d

    # 过长 → 拒绝
    ok, err, _ = orch.validate_custom_stage(
        compliance_def(persona_override="x" * (PERSONA_OVERRIDE_MAX_CHARS + 1)), REQ)
    assert not ok and "人格过长" in err


def test_validate_multi_doc_drops_persona_override():
    """multi_doc / shell 不消费人格覆盖，落库前清掉避免误导。"""
    orch, _ = make_orch()
    phases = [{"role": "compliance_checker", "prompt": "逐条核对 {requirement_content}"}]
    ok, err, d = orch.validate_custom_stage(
        compliance_def(kind="multi_doc", phases=phases, persona_override="不应保留"), REQ)
    assert ok, err
    assert "persona_override" not in d


def test_dependency_cycle_detected():
    orch, _ = make_orch()
    stages = {
        "a": {"input_doc_types": ["b"]},
        "b": {"input_doc_types": ["a"]},
    }
    ok, err = orch.validate_dependency_graph(stages)
    assert not ok and "环" in err
    assert orch.validate_dependency_graph({"a": {"input_doc_types": ["b"]}, "b": {}})[0]


async def test_custom_stage_in_pipeline_and_get_stage():
    """注入自定义阶段 → 出现在有效顺序指定位置，且同步 get_stage 可命中。"""
    orch, pdb = make_orch()
    defn = compliance_def()
    await pdb.save_custom_stage(REQ, defn)
    eff = await orch.effective_pipeline(REQ)
    assert eff["order"] == [
        "research", "plan", "design", "build", "compliance", "review", "test"]
    assert eff["custom"] == ["compliance"]
    assert orch.get_stage("compliance")["name"] == "合规审查"
    assert eff["stages"]["compliance"]["acceptance"] == ["逐条给出合规结论"]


async def test_custom_stage_can_be_disabled():
    orch, pdb = make_orch()
    await pdb.save_custom_stage(REQ, compliance_def())
    await pdb.save_stage_override(REQ, "compliance", {"enabled": False})
    eff = await orch.effective_pipeline(REQ)
    assert "compliance" not in eff["order"]
    assert "compliance" in eff["custom"]      # 定义仍在，可随时恢复
    assert "compliance" in eff["disabled"]


async def test_custom_stage_order_override():
    orch, pdb = make_orch()
    await pdb.save_custom_stage(REQ, compliance_def(order=4.5))
    await pdb.save_stage_override(REQ, "compliance", {"order": 0.5})
    eff = await orch.effective_pipeline(REQ)
    assert eff["order"][0] == "compliance"


async def test_default_pipeline_has_no_dependencies_at_all():
    """真正的默认状态：**没有任何依赖**，每个阶段都是独立节点。

    `make_orch(linear=False)` 不预置任何 needs：门禁对谁都放行、下游集合为空。
    """
    orch, _ = make_orch(linear=False)
    eff = await orch.effective_pipeline(REQ)
    assert eff["derived"] is True
    assert eff["order"] == CATALOG_ORDER
    assert all(st["input_doc_types"] == [] for st in eff["stages"].values())
    assert all(st.get("pipeline_derived") is True for st in eff["stages"].values())
    # 没有边 → 谁都没有下游（stale 传导 / 上下文注入也随之不发生）
    assert all(orch.downstream_ids(eff["stages"], eff["order"], sid) == []
               for sid in eff["order"])
    states = await orch.state.list_states_for_system(REQ)
    assert (await orch.check_gate(REQ, "test", states, pipeline=eff))["ok"] is True


async def test_dependencies_follow_explicit_declaration_not_definition():
    """依赖只在编排里声明：定义里写死的上游被忽略，改序后仍以声明为准。"""
    orch, pdb = make_orch()
    await pdb.save_custom_stage(REQ, compliance_def(input_doc_types=["plan", "design"]))
    await pdb.save_stage_override(REQ, "compliance", {"needs": ["build"]})
    eff = await orch.effective_pipeline(REQ)
    assert eff["derived"] is True
    assert eff["order"] == [
        "research", "plan", "design", "build", "compliance", "review", "test"]
    # 定义里写死的 plan/design 一律忽略，只认编排声明里的一条边
    assert eff["stages"]["compliance"]["input_doc_types"] == ["build"]

    states = await orch.state.list_states_for_system(REQ)
    gate = await orch.check_gate(REQ, "compliance", states, pipeline=eff)
    assert gate["ok"] is False and gate["missing"] == ["build"]

    # 把 compliance 提到最前 → 声明的上游 build 反倒在它后面，被收敛掉（顺序即拓扑序）
    await pdb.save_stage_override(REQ, "compliance", {"order": 0.5})
    moved = await orch.effective_pipeline(REQ)
    assert moved["order"][0] == "compliance"
    assert moved["stages"]["compliance"]["input_doc_types"] == []


async def test_disabled_stage_rewires_dependencies():
    """停用 research 后，plan 自动变成首阶段，停用项不再出现在任何依赖链里。"""
    orch, pdb = make_orch()
    await pdb.save_stage_override(REQ, "research", {"enabled": False})
    eff = await orch.effective_pipeline(REQ)
    assert eff["derived"] is True
    assert eff["order"] == CATALOG_ORDER[1:]
    assert eff["stages"]["plan"]["input_doc_types"] == []
    assert eff["stages"]["design"]["input_doc_types"] == ["plan"]
    assert "research" not in eff["stages"]["review"]["input_doc_types"]


async def test_full_scenario_no_research_no_build_plus_custom_stage():
    """用户原始诉求：不要调研 + 不要构建 + 新增合规审查。"""
    orch, pdb = make_orch()
    await pdb.save_stage_override(REQ, "research", {"enabled": False})
    await pdb.save_stage_override(REQ, "build", {"enabled": False})
    await pdb.save_custom_stage(REQ, compliance_def())
    eff = await orch.effective_pipeline(REQ)
    assert eff["order"] == ["plan", "design", "compliance", "review", "test"]
    assert set(eff["disabled"]) == {"research", "build"}
    # 停用 research 后 plan 可运行；停用 build 后 review 的上游不因 build 被拦
    states = await orch.state.list_states_for_system(REQ)
    assert (await orch.check_gate(REQ, "plan", states, pipeline=eff))["ok"] is True
    gate = await orch.check_gate(REQ, "review", states, pipeline=eff)
    assert "build" not in gate["missing"]


async def test_custom_stage_cache_refresh():
    orch, pdb = make_orch()
    await pdb.save_custom_stage(REQ, compliance_def())
    n = await orch.refresh_custom_stages()
    assert n == 1
    assert orch.get_stage("compliance")["id"] == "compliance"
    orch.unregister_custom_stage("compliance")
    with pytest.raises(KeyError):
        orch.get_stage("compliance")


async def test_storage_stub_without_pipeline_methods_is_safe():
    """未升级的存储桩（无覆盖/自定义方法）回落 catalog，不抛异常。"""
    orch = make_orchestrator()   # 使用原始 MemoryForgeDB
    eff = await orch.effective_pipeline(REQ)
    assert eff["order"] == CATALOG_ORDER


def test_custom_stage_table_is_req_scoped_for_cleanup():
    """删除需求时自定义阶段定义必须被级联清理，否则会成为孤儿并污染缓存。"""
    from forge.stage_store import StageStateStore
    assert "requirement_custom_stages" in StageStateStore._REQ_SCOPED_TABLES


# ---------------------------------------------------------------------------
# M3 补充：自定义 multi_doc 阶段的 phases（缺它会静默产出空草稿）
# ---------------------------------------------------------------------------
def test_validate_custom_stage_phases_are_required_for_multi_doc():
    """multi_doc 自定义阶段必须带子阶段，且提示词随定义收敛（label 缺省回落 role）。"""
    orch, _ = make_orch()
    base = compliance_def(kind="multi_doc")
    ok, err, _ = orch.validate_custom_stage(dict(base), REQ)
    assert not ok and "至少需要一个子阶段" in err

    phases = [
        {"role": "compliance_checker", "prompt": "逐条核对法条 {requirement_content}"},
        {"role": "legal_reviewer", "label": "法务复核", "prompt": "复核上一子阶段结论"},
    ]
    ok, err, d = orch.validate_custom_stage({**base, "phases": phases}, REQ)
    assert ok, err
    assert d["phases"] == [
        {"role": "compliance_checker", "label": "compliance_checker",
         "prompt": "逐条核对法条 {requirement_content}"},
        {"role": "legal_reviewer", "label": "法务复核", "prompt": "复核上一子阶段结论"},
    ]


def test_validate_custom_stage_rejects_bad_phases():
    """role 非法 / 重复、prompt 为空、元素非对象一律拒；非 multi_doc 清掉 phases。"""
    orch, _ = make_orch()
    base = compliance_def(kind="multi_doc")
    good = {"role": "legal_reviewer", "prompt": "复核"}
    cases = [
        ([{"role": "Bad-Role", "prompt": "x"}], "role 须为"),
        ([good, dict(good)], "重复"),
        ([{"role": "no_prompt"}], "提示词不能为空"),
        (["not-a-dict"], "格式不正确"),
    ]
    for phases, expect in cases:
        ok, err, _ = orch.validate_custom_stage({**base, "phases": phases}, REQ)
        assert not ok and expect in err, (phases, err)

    ok, _, d = orch.validate_custom_stage(
        compliance_def(kind="doc", phases=[good]), REQ)
    assert ok and "phases" not in d


async def test_run_multi_doc_rejects_empty_phases():
    """旧数据兜底：即便绕过创建校验，运行时也不该静默产出空草稿。"""
    orch, _ = make_orch()
    stage = {"id": "legacy_multi", "kind": "multi_doc", "phases": []}
    with pytest.raises(RuntimeError) as e:
        async for _ in orch._run_multi_doc(stage, REQ):
            pass
    assert "未配置 phases" in str(e.value)


# ---------------------------------------------------------------------------
# 运行层收口：策略对称 / 定义校验 / 依赖回落 / 状态重算
# ---------------------------------------------------------------------------
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def test_ledger_source_and_stale_stage_follow_default_workflow():
    """台账来源 / 传导起点不再写死在代码里，由 default_workflow 顺序推导。"""
    from forge.stage_config import resolve_sdlc_config
    cfg = resolve_sdlc_config(ROOT / "config" / "sdlc.yaml")
    assert cfg["ledger_config"]["source_stage"] == CATALOG_ORDER[0]
    assert cfg["ledger_config"]["stale_from_stage"] == CATALOG_ORDER[1]


def test_unknown_kind_shell_is_rejected():
    """kind=shell 曾被白名单放行，但 run_stage 不认识它 → 静默产出空草稿。"""
    from forge.stage_pipeline import VALID_STAGE_KINDS
    orch, _ = make_orch()
    assert "shell" not in VALID_STAGE_KINDS
    ok, err, _ = orch.validate_custom_stage(compliance_def(kind="shell"), REQ)
    assert not ok and "kind" in err


def test_required_sections_are_validated_like_catalog_stages():
    """自定义阶段定义在 DB，静态不变量测试覆盖不到，必须在写入时校验。"""
    orch, _ = make_orch()
    good = {"id": "verdict", "match": r"结论|判定", "guidance": "补齐结论章节"}
    cases = [
        ("not-a-list", "须为列表"),
        ([{**good, "id": f"s{i}"} for i in range(6)], "最多 5 项"),
        ([good, good], "重复"),
        ([{"id": "x", "match": r"结论", "guidance": ""}], "缺少 guidance"),
        ([{"id": "x", "match": "[", "guidance": "补"}], "不是合法正则"),
        ([{"id": "x", "table_required": "yes", "guidance": "补"}], "table_required"),
    ]
    for secs, expect in cases:
        ok, err, _ = orch.validate_custom_stage(
            compliance_def(required_sections=secs), REQ)
        assert not ok and expect in err, (secs, err)
    ok, err, d = orch.validate_custom_stage(
        compliance_def(required_sections=[good]), REQ)
    assert ok, err
    assert d["required_sections"][0]["id"] == "verdict"


def test_doc_type_is_read_only_derived_from_id():
    """产出真实按 stage_id 存取，doc_type 只能由 id 派生。"""
    orch, _ = make_orch()
    ok, err, d = orch.validate_custom_stage(
        compliance_def(id="legal_check", doc_type="legacy_name"), REQ)
    assert ok, err
    assert d["doc_type"] == "legal_check"


async def test_stage_policies_reach_custom_stages():
    """台账门禁 / 反思策略不再因「只读 self.stages」对自定义阶段静默失效。"""
    orch, pdb = make_orch()
    defn = {
        **compliance_def(),
        "requirement_id": REQ,
        "require_ledger_confirmed": True,
        "reflection_policy": {"auto_fix": "off", "max_auto_fix": 3,
                              "gate_on_confirm": False},
    }
    await pdb.save_custom_stage(REQ, defn)
    orch.register_custom_stage(defn)
    assert orch.ledger_require_confirmed("compliance") is True
    policy = orch.reflection_policy("compliance")
    assert policy["auto_fix"] == "off" and policy["max_auto_fix"] == 3
    assert policy["gate_on_confirm"] is False
    # 有效定义路径同样生效（check_ledger_gate / check_reflection_gate 走这条）
    eff = await orch.effective_pipeline(REQ)
    stage = eff["stages"]["compliance"]
    assert orch.ledger_require_confirmed("compliance", stage=stage) is True
    assert orch.reflection_policy("compliance", stage=stage)["auto_fix"] == "off"
    # 未声明该字段的自定义阶段仍不受台账门禁
    assert orch.ledger_require_confirmed("undeclared") is False


async def test_effective_stage_never_falls_back_to_catalog_dependencies():
    """停用阶段不能拿到 catalog 里那份「无需求上下文」的兜底依赖。"""
    orch, pdb = make_orch()
    await pdb.save_stage_override(REQ, "plan", {"enabled": False})
    off = await orch.effective_stage(REQ, "plan")
    assert off["input_doc_types"] == [] and off["pipeline_derived"] is True
    design = await orch.effective_stage(REQ, "design")
    assert design["input_doc_types"] == ["research"]


async def test_gate_and_pending_ignore_inactive_stages():
    """check_gate / get_upstream_pending 不再回落 get_stage 的第二份依赖。"""
    orch, pdb = make_orch()
    await pdb.save_stage_override(REQ, "plan", {"enabled": False})
    eff = await orch.effective_pipeline(REQ)
    assert (await orch.check_gate(REQ, "plan", states={}, pipeline=eff))["ok"] is True
    assert await orch.get_upstream_pending(REQ, "plan", pipeline=eff) == {}


async def test_known_stage_ids_covers_custom_stages():
    """启动期孤儿修复白名单必须包含自定义阶段，否则历史状态永久漏修。"""
    orch, pdb = make_orch()
    defn = {**compliance_def(), "requirement_id": REQ}
    await pdb.save_custom_stage(REQ, defn)
    orch.register_custom_stage(defn)
    assert "compliance" in orch.known_stage_ids()
    assert set(CATALOG_ORDER) <= orch.known_stage_ids()


async def test_reconcile_pipeline_stale_marks_changed_downstream():
    """停用 design 后 build 的上游集合变化 → 精确标脏，首阶段不受影响。"""
    orch, pdb = make_orch()
    orch.state.put("research", "", "调研产出", status="confirmed")
    orch.state.put("build", "", "构建产出", status="confirmed")
    before = (await orch.effective_pipeline(REQ))["stages"]
    await pdb.save_stage_override(REQ, "design", {"enabled": False})
    n = await orch.reconcile_pipeline_stale(REQ, before)
    states = await orch.state.list_states(REQ)
    assert n == 1
    assert states[("build", "")]["stale"] is True
    assert not states[("research", "")].get("stale")


async def test_build_upstream_design_follows_effective_pipeline():
    """构建依据取自有效管道前驱：design 停用后回落 plan，不再硬取内置 id。"""
    orch, _ = make_orch()
    orch.state.put("research", "", "调研定稿", status="confirmed")
    orch.state.put("plan", "", "规划定稿", status="confirmed")
    orch.state.put("design", "", "设计定稿", status="confirmed")

    eff = await orch.effective_pipeline(REQ)
    assert await orch._build_upstream_design(REQ, eff["stages"]["build"]) == "设计定稿"

    # design 停用：有效管道里 build 的前驱变 [research, plan] → 取 plan
    disabled = dict(eff["stages"]["build"])
    disabled["input_doc_types"] = ["research", "plan"]
    assert await orch._build_upstream_design(REQ, disabled) == "规划定稿"
    # 无已确认上游 → 空串（调用方转成可见错误，不静默跑）
    assert await orch._build_upstream_design(REQ, {"input_doc_types": []}) == ""


async def test_phase_roles_override_binds_agent_not_task():
    """子阶段角色绑定（multi_doc）：生效为 phases[].agent（换人设不换任务）。

    - role 保留原值：提示词存储键 / {phase.*} 占位符锚点 / 依赖图键不变；
    - agent = 绑定的新角色，运行侧 run_agent_stream 读它作人设；
    - catalog 共享引用不得被污染（浅拷贝合并的正确性底线）。
    """
    orch, pdb = make_orch()
    stage = orch.stages["design"]
    assert stage.get("phases"), "design 应为 multi_doc（有子阶段）"
    first = stage["phases"][0]
    key = first["role"]
    new_agent = "general_doc_writer" if key != "general_doc_writer" else "product_designer"

    await pdb.save_stage_override(REQ, "design", {"phase_roles": {key: new_agent}})
    eff = await orch.effective_pipeline(REQ)
    eff_stage = eff["stages"]["design"]
    bound = next(ph for ph in eff_stage["phases"] if ph["role"] == key)
    assert bound["agent"] == new_agent, "人设写入 agent"
    assert bound["role"] == key, "role（提示词键）不变"
    # 未绑定的子阶段不带 agent
    others = [ph for ph in eff_stage["phases"] if ph["role"] != key]
    assert all("agent" not in ph for ph in others)

    # catalog 不被污染：原 stages 里同一子阶段仍无 agent，role 依旧
    assert "agent" not in first
    assert first["role"] == key

    # 空绑定 / 清除覆盖 → 恢复 catalog 原样（无 agent 字段）
    await pdb.save_stage_override(REQ, "design", {"phase_roles": {}})
    eff = await orch.effective_pipeline(REQ)
    assert all("agent" not in ph for ph in eff["stages"]["design"]["phases"])
    await pdb.save_stage_override(REQ, "design", {"phase_roles": None})
    eff = await orch.effective_pipeline(REQ)
    assert all("agent" not in ph for ph in eff["stages"]["design"]["phases"])

    # doc 阶段无 phases：phase_roles 覆盖是 no-op
    await pdb.save_stage_override(REQ, "research", {"phase_roles": {"main": "product_designer"}})
    eff = await orch.effective_pipeline(REQ)
    assert "phases" not in eff["stages"]["research"]
