"""执行快照构建：一致性 / 不泄漏路径 / 版本指纹。

快照是「一次运行看到的世界」的唯一副本。这里守三件事：
1. `local_path` 绝不出现（B4：路径不上行）；
2. 同一任务多次取快照得到**同一个** execution_id（否则重试会变成两次执行）；
3. 配置读不到时 config_version 为 None，而不是编一个「看起来正常」的值。
"""

from pathlib import Path

import pytest

from forge.agent_snapshot import build_snapshot, compute_config_version, execution_id_for
from forge.store.common import review_scope_rid

REQ = "requirements:req1"
CB = "requirement_codebases:cb1"


class FakeDB:
    def __init__(self):
        self.states = {
            ("requirement_research", ""): {
                "stage_id": "requirement_research", "status": "confirmed",
                "confirmed_content": "调研结论", "requirement_id": REQ},
            ("product_design", "cb1"): {
                "stage_id": "product_design", "status": "draft",
                "draft_content": "草稿", "requirement_id": REQ, "codebase_id": "cb1"},
        }
        self.scope_reads = []

    async def get_requirement(self, rid):
        if rid != REQ:
            return None
        return {"id": REQ, "name": "需求一", "content": "正文"}

    async def list_codebase_bindings(self, rid):
        return [{"id": CB, "name": "订单系统", "git_url": "g", "branch": "main",
                 "local_path": "/Users/me/work/oms"}]

    async def list_stage_overrides(self, rid):
        return {"product_design": {"provider": "p1"}}

    async def list_custom_stages(self, rid):
        return [{"id": "diag_probe"}]

    async def list_stage_templates(self):
        return [{"stage_id": "product_design", "prompt": "x"}]

    async def list_stage_states(self, rid):
        return dict(self.states)

    async def get_review_findings(self, rid):
        return {"content_hash": "h1", "findings": [{"id": "f1"}]}

    async def get_review_scope_state(self, rid, codebase_id=None):
        self.scope_reads.append(codebase_id)
        return {"confirmed": True} if codebase_id is None else None

    async def list_roles(self):
        return [
            {"role_id": "general_doc_writer", "label": "通用文档",
             "system_prompt": "你是通用文档撰写者", "allowed_tools": [], "version": 2},
            {"role_id": "dev_engineer", "label": "开发工程师",
             "system_prompt": "", "allowed_tools": ["Bash"], "version": 1},
        ]


async def test_snapshot_shape_and_path_stripping():
    db = FakeDB()
    task = {"task_id": "t1", "type": "stage_run", "requirement_id": REQ,
            "stage": "product_design", "codebase_id": "cb1", "attempt_no": "a1"}

    snap = await build_snapshot(db, task)

    assert snap["execution_id"] == "a1"
    assert snap["requirement_id"] == REQ
    assert snap["stage"] == "product_design"
    assert snap["codebase_id"] == "cb1"
    # 路径不上行：整个快照序列化后不应出现本机目录
    assert "/Users/" not in str(snap)
    # 状态以列表下发（JSON 不能有 tuple key），且两条都在
    assert {s["stage_id"] for s in snap["states"]} == {"requirement_research", "product_design"}
    assert snap["inputs"]["confirmed_stages"] == ["requirement_research"]
    assert snap["inputs"]["state_count"] == 2
    assert snap["overrides"]["product_design"]["provider"] == "p1"
    assert snap["templates"]["product_design"]["stage_id"] == "product_design"
    # 评审范围：无系统 + 每个已绑定系统各取一次（否则本地会误判「范围未确认」）
    assert set(db.scope_reads) == {None, CB}
    assert review_scope_rid(REQ, None) in snap["review"]["scope"]


async def test_execution_id_is_stable_across_calls():
    db = FakeDB()
    task = {"task_id": "t1", "requirement_id": REQ, "stage": "product_design",
            "attempt_no": "a1"}
    a = await build_snapshot(db, task)
    b = await build_snapshot(db, task)
    assert a["execution_id"] == b["execution_id"] == execution_id_for(task)
    # 快照时间会变，这正是「同一执行、不同时刻取快照」该有的样子
    assert a["snapshot_at"] <= b["snapshot_at"]


async def test_missing_requirement_raises():
    db = FakeDB()
    with pytest.raises(ValueError):
        await build_snapshot(db, {"task_id": "t", "requirement_id": "requirements:ghost",
                                  "attempt_no": "a"})
    with pytest.raises(ValueError):
        await build_snapshot(db, {"task_id": "t", "attempt_no": "a"})


def test_config_version_is_stable_and_sensitive():
    root = Path(__file__).resolve().parents[1] / "config"
    v1 = compute_config_version(root, {"a": 1}, [], {})
    v2 = compute_config_version(root, {"a": 1}, [], {})
    v3 = compute_config_version(root, {"a": 2}, [], {})
    assert v1 == v2 and v1 != v3
    assert v1 and len(v1) == 16


def test_config_version_none_when_config_missing(tmp_path):
    """读不到配置就返回 None——不编版本号。编了会让审计误以为已核对过。"""
    assert compute_config_version(tmp_path, {}, [], {}) is None


def test_config_version_counts_overrides_and_custom_stages():
    """DB 侧的覆盖 / 自定义阶段 / 模板决定提示词正文，必须进指纹。"""
    root = Path(__file__).resolve().parents[1] / "config"
    base = compute_config_version(root, {}, [], {})
    assert compute_config_version(root, {}, [{"id": "x"}], {}) != base
    assert compute_config_version(root, {}, [], {"s": {"p": "1"}}) != base


def test_config_version_counts_roles_not_agents_yaml():
    """角色正文进指纹；agents.yaml 出指纹。

    角色是运行时事实源（`roles` 表），所以「人格改了什么」必须能从版本号看出来。
    反过来，agents.yaml 只是首启种子 + 导出产物：把文件算进指纹会让一次无关的导出
    改变版本号，而真正的人格改动反而漏算。
    """
    from forge.agent_snapshot import _CONFIG_FILES

    assert "agents.yaml" not in _CONFIG_FILES, "agents.yaml 已降级为种子，不应再进指纹"
    root = Path(__file__).resolve().parents[1] / "config"
    base = compute_config_version(root, {}, [], {}, {})
    changed = compute_config_version(
        root, {}, [], {}, {"general_doc_writer": {"system_prompt": "新人格", "version": 2}})
    assert changed != base


async def test_snapshot_carries_roles():
    """角色随快照下发：节点侧因此不读 agents.yaml，也就没有「服务端改了、节点照旧」。"""
    db = FakeDB()
    task = {"task_id": "t1", "requirement_id": REQ, "stage": "product_design",
            "attempt_no": "a1"}
    snap = await build_snapshot(db, task)
    assert snap["roles"]["general_doc_writer"]["system_prompt"] == "你是通用文档撰写者"
    assert snap["roles"]["dev_engineer"]["allowed_tools"] == ["Bash"]


async def test_snapshot_survives_role_read_failure():
    """读角色失败不该让整次运行起不来：退化为空、节点回落本地种子（并告警）。"""
    class NoRolesDB(FakeDB):
        async def list_roles(self):
            raise RuntimeError("db down")

    task = {"task_id": "t1", "requirement_id": REQ, "stage": "product_design",
            "attempt_no": "a1"}
    snap = await build_snapshot(NoRolesDB(), task)
    assert snap["roles"] == {}
    assert snap["config_version"]  # 版本号仍算出来了（sdlc.yaml 读得到）


async def test_snapshot_is_json_serializable_with_record_ids():
    """真实故障回归：SurrealDB 返回的 `id` 是 RecordID 对象，直接进快照会让
    快照接口 500 —— 而快照是开跑的前置，等于整次运行起不来。"""
    import json

    from surrealdb import RecordID

    class RidDB(FakeDB):
        async def list_stage_overrides(self, rid):
            return {"product_design": {"id": RecordID("requirement_stage_overrides", "x"),
                                       "provider": "p1"}}

        async def list_custom_stages(self, rid):
            return [{"id": RecordID("requirement_custom_stages", "y"), "label": "自定义"}]

    task = {"task_id": "t1", "requirement_id": REQ, "stage": "product_design",
            "attempt_no": "a1"}
    snap = await build_snapshot(RidDB(), task)
    # 不抛 TypeError，且 RecordID 归一化为 'table:id' 字符串
    json.dumps(snap, ensure_ascii=False)
    assert snap["overrides"]["product_design"]["id"] == "requirement_stage_overrides:x"
    assert snap["custom_stages"][0]["id"] == "requirement_custom_stages:y"


# ---------------------------------------------------------------------------
# 配置快照留档：只留「决定提示词正文」的那几样
# ---------------------------------------------------------------------------
def test_config_snapshot_record_keeps_only_prompt_inputs():
    from forge.agent_snapshot import config_snapshot_record

    snap = {
        "roles": {"general_doc_writer": {"system_prompt": "人格", "version": 3}},
        "providers": {"default_provider": "p1", "providers": {
            "p1": {"label": "网关", "model_aliases": {"chat": "qwen3:14b"}}}},
        "templates": {"product_design": {"prompt": "x"}},
        "custom_stages": [{"id": "diag_probe"}],
        "overrides": {"product_design": {"provider": "p1"}},
        # 这些随每次运行变化，属于「运行态」不是「配置」，不该进留档
        "states": [{"stage_id": "s", "state": {"draft_content": "正文"}}],
        "requirement": {"content": "需求正文"},
    }
    catalog = {"product_design": {"kind": "doc", "order": 2,
                                 "roles": ["product_designer"], "prompt": "很长"}}
    rec = config_snapshot_record(snap, catalog, "abc123")

    assert rec["version"] == "abc123"
    assert rec["roles"]["general_doc_writer"]["system_prompt"] == "人格"
    # 供应商元数据也留档：要能回答「那次用的是哪家的哪个模型」
    assert rec["providers"]["providers"]["p1"]["model_aliases"] == {"chat": "qwen3:14b"}
    assert rec["stage_templates"] == {"product_design": {"prompt": "x"}}
    assert rec["custom_stages"] == [{"id": "diag_probe"}]
    assert rec["overrides"] == {"product_design": {"provider": "p1"}}
    # 结构只留摘要：kind / order / roles，阶段正文不进（那是模板的事）
    assert rec["stage_catalog"] == {
        "product_design": {"kind": "doc", "order": 2, "roles": ["product_designer"]}}
    assert "states" not in rec and "requirement" not in rec


# ---------------------------------------------------------------------------
# 供应商元数据：随快照下发，但**不带密钥**
# ---------------------------------------------------------------------------
PROVIDER_META = {
    "default_provider": "p1",
    "providers": {
        "p1": {"label": "内网网关", "type": "openai", "litellm_provider": "openai",
               "provider_url": "http://10.0.0.9:8000", "default_model": "qwen3:14b",
               "model_aliases": {"chat": "qwen3:14b"}, "models": ["qwen3:14b"]},
    },
}


async def test_snapshot_carries_provider_metadata():
    db = FakeDB()
    task = {"task_id": "t1", "requirement_id": REQ, "stage": "product_design",
            "attempt_no": "a1"}
    snap = await build_snapshot(db, task, providers=PROVIDER_META)
    assert snap["providers"]["default_provider"] == "p1"
    assert snap["providers"]["providers"]["p1"]["model_aliases"]["chat"] == "qwen3:14b"
    # 没传按「未下发」处理：空字典，节点侧据此回落本地并告警
    assert (await build_snapshot(db, task))["providers"] == {}


def test_config_version_counts_provider_aliases():
    """别名映射决定「chat 落到哪个模型」——换一次映射就是换了一次大脑。

    否则「模型换了、版本号没变」，产出差异事后无法归属。
    """
    root = Path(__file__).resolve().parents[1] / "config"
    base = compute_config_version(root, {}, [], {}, {}, PROVIDER_META)
    moved = {"default_provider": "p1", "providers": {"p1": {
        **PROVIDER_META["providers"]["p1"],
        "model_aliases": {"chat": "qwen3:32b"}}}}
    assert compute_config_version(root, {}, [], {}, {}, moved) != base


def test_config_version_ignores_provider_secrets():
    """指纹只看下发的元数据，所以本机密钥轮换不该让版本号漂移。"""
    import json as _json
    # provider_metadata() 的产物里根本没有 api_key 这个字段：语义上密钥不可能进指纹
    from forge.llm_client import PROVIDER_METADATA_FIELDS
    assert "api_key" not in PROVIDER_METADATA_FIELDS
    assert "base_url" not in PROVIDER_METADATA_FIELDS
    assert "proxy_url" not in PROVIDER_METADATA_FIELDS
    assert _json.dumps(PROVIDER_META).find("sk-") == -1
