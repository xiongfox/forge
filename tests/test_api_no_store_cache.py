"""`/api` 响应必须带 `Cache-Control: no-store`。

背景：uvicorn 默认不给任何响应加缓存头，浏览器对「无缓存头 + 200 的 GET」会走启发式缓存。
台账条目 / 候选池 / 阶段进度这些都是动态状态，一旦命中旧响应，写操作（重置需求 / 合并 /
重建 / 清空）明明已落库，面板却继续显示库里早已不存在的历史快照 —— 实测出现过
「已清空 · 待重建」幽灵态：记录被整阶段删除、接口返回 cleared_at=null，界面仍停在旧数据，
看起来像修复没生效。

这里锁死两条：白名单内的 /api 响应、以及未登录的 401 响应，都必须显式禁止缓存。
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
def client():
    return TestClient(_srv.app)


def test_health_response_is_no_store(client):
    """/api/health 走鉴权白名单，也必须带 no-store（否则健康态同样会被缓存）。"""
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.headers.get("Cache-Control") == "no-store"


def test_unauthenticated_api_response_is_no_store(client):
    """401 也带 no-store：登录后第一次 GET 不该被未登录时的缓存结果顶掉。"""
    r = client.get("/api/requirements")
    assert r.status_code == 401
    assert r.headers.get("Cache-Control") == "no-store"
