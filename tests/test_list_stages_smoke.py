"""list_stages 序列化冒烟测试（回归保护）。

背景：此前在 /api/stages 响应里新增反思闭环字段（iteration / reflection_history /
reflection_stale / reflection_stalled / fix_mode / confirm_exemptions），引用了
stage_config 的 6 个常量，却漏掉对应 import，导致每个已认证请求在 list_stages 第 527 行
抛 `NameError: name 'ITERATION_KEY' is not defined` → 500（阶段面板整体加载失败）。
整套 pytest 此前未覆盖该 HTTP 路由，故漏网。

本测试用 `requirement_id=None` 直接打到序列化路径（跳过 _require_requirement_access、
且整条路径不触 DB），断言不再 500，且每个阶段都带反思闭环字段——一旦再次漏 import 会立刻 500 复现。
"""

import pytest
from fastapi.testclient import TestClient

try:
    from forge import server as _srv
    _HAVE_SERVER = True
except Exception:  # 模块级初始化需要本地 DB 时跳过（不阻断其余测试）
    _HAVE_SERVER = False


pytestmark = pytest.mark.skipif(not _HAVE_SERVER, reason="forge.server 模块初始化需要本地 SurrealDB")


@pytest.fixture
def client(monkeypatch):
    # 绕过鉴权：任何会话令牌都返回虚拟用户（仅验证序列化路径，与登录无关）
    monkeypatch.setattr(_srv, "_session_cache_get", lambda token: {"id": "u1", "name": "t", "role": "owner"})
    c = TestClient(_srv.app)
    # 带一个非空 Bearer 头，触发中间件走 _session_cache_get（否则 token 为空直接 401）
    c.headers.update({"Authorization": "Bearer faketoken"})
    return c


def test_list_stages_no_requirement_serializes_without_500(client):
    # 无 requirement_id：跳过访问校验与 DB 调用，直达各阶段状态序列化（原 NameError 发生处）
    r = client.get("/api/stages")
    assert r.status_code != 500, f"list_stages 不应 500：{r.text[:500]}"
    assert r.status_code == 200, r.text
    data = r.json()
    assert isinstance(data, dict) and "stages" in data
    stages = data["stages"]
    assert isinstance(stages, list) and len(stages) > 0
    # 反思闭环字段必须存在（即便为空），证明序列化完整执行未抛 NameError
    for st in stages:
        assert "iteration" in st
        assert "reflection_history" in st
        assert "reflection_stale" in st
        assert "reflection_stalled" in st
        assert "fix_mode" in st
        assert "confirm_exemptions" in st
        # P0：写码阶段附带的构建副本状态字段（无 requirement_id 时为 None，不能缺键）
        assert "build_sandbox" in st and st["build_sandbox"] is None
