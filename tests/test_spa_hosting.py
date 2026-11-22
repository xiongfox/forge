"""同源托管回归：唯一的客户端是 webui SPA，旧的单文件看板不再存在。

锁死三件事：
1. `/` 与 `/board` 返回同一份 SPA 入口（不是第二套界面）；
2. `/assets/*` 无需登录即可拿到构建产物（否则页面白屏）；
3. 未构建时给 503 提示，而不是 500 / FileNotFoundError。
"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

try:
    from forge import server as srv
except Exception:  # 模块级初始化依赖本地 DB 时跳过（与 test_api_no_store_cache 同口径）
    srv = None

pytestmark = pytest.mark.skipif(srv is None, reason="forge.server 模块初始化需要本地 SurrealDB")

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def dist(monkeypatch, tmp_path):
    d = tmp_path / "dist"
    (d / "assets").mkdir(parents=True)
    (d / "index.html").write_text("<html><body><div id='root'>spa</div></body></html>", encoding="utf-8")
    (d / "assets" / "app.js").write_text("console.log('spa')", encoding="utf-8")
    monkeypatch.setattr(srv, "SPA_DIR", d)
    # mount 在导入期就绑定了目录；测试里同步改挂载点的目录，避免依赖真实 dist 是否存在
    for route in srv.app.routes:
        if getattr(route, "path", "") == "/assets":
            route.app.directory = str(d / "assets")
            # StaticFiles 查找走 all_directories（初始化时缓存），只改 directory 不够
            route.app.all_directories = [str(d / "assets")]
    return d


def test_no_legacy_board_file_or_routes():
    assert not (ROOT / "web" / "board.html").exists()
    src = (ROOT / "forge" / "server.py").read_text(encoding="utf-8")
    assert "WEB_DIR" not in src
    assert "SPA_DIR" in src


def test_root_and_board_serve_same_spa(dist):
    client = TestClient(srv.app)
    root = client.get("/")
    board = client.get("/board")
    assert root.status_code == 200
    assert board.status_code == 200
    assert "spa" in root.text
    assert root.text == board.text


def test_assets_are_public(dist):
    client = TestClient(srv.app)
    r = client.get("/assets/app.js")
    assert r.status_code == 200
    assert "console.log" in r.text


def test_missing_build_gives_actionable_503(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "SPA_DIR", tmp_path / "never-built")
    r = TestClient(srv.app).get("/")
    assert r.status_code == 503
    assert "npm run build" in r.text
