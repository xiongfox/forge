"""证据索引缓存的失效：构建改码 / 绑定变更后必须重扫，不能拿旧清单定罪。

为什么单测这个：`_INDEX_CACHE` 是**进程级**缓存（缓存「仓库里有哪些文件」），后端常驻，
而 build 会新增文件。不失效时，构建后重跑 research / 台账准入核验会把**新建的真实文件**
判成「臆造路径」——一次静默误杀，且只有重启 8011 才恢复。
"""

import pytest

from forge.ledger.evidence import (
    invalidate_bindings,
    reset_index_cache,
    verify_evidence,
)


@pytest.fixture(autouse=True)
def _clean_cache():
    reset_index_cache()
    yield
    reset_index_cache()


def _repo(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "OrderService.java").write_text("class OrderService {}\n")
    return root


def test_new_file_is_invisible_until_index_invalidated(tmp_path):
    """复现事故形态：构建新建文件 →（不失效时）核验判成臆造 → 失效后恢复可核验。"""
    root = _repo(tmp_path)
    binds = [{"id": "cb1", "local_path": str(root)}]

    assert verify_evidence(["src/OrderService.java"], binds)["missing"] == []

    # 模拟 build 阶段新增文件（索引已建，缓存不含它）
    (root / "src" / "RefundListener.java").write_text("class RefundListener {}\n")
    ev = ["src/RefundListener.java"]
    assert "src/RefundListener.java" in verify_evidence(ev, binds)["missing"]

    cleared = invalidate_bindings(binds)
    assert cleared >= 1
    assert verify_evidence(ev, binds)["missing"] == []


def test_invalidate_only_targets_given_bindings(tmp_path):
    """按绑定清缓存：只清传入的 root，别的仓库索引仍然命中（少 walk 一次）。"""
    a = _repo(tmp_path / "a")
    b = _repo(tmp_path / "b")
    binds_a = [{"id": "a", "local_path": str(a)}]
    binds_b = [{"id": "b", "local_path": str(b)}]

    assert verify_evidence(["src/OrderService.java"], binds_a)["checked"] is True
    assert verify_evidence(["src/OrderService.java"], binds_b)["checked"] is True

    assert invalidate_bindings(binds_a) >= 1

    # b 的索引没被清：仍然“看得见”它自己那份旧清单（这里用路径变体验证它没被清掉）
    (b / "src" / "Later.java").write_text("class Later {}\n")
    assert "src/Later.java" in verify_evidence(["src/Later.java"], binds_b)["missing"]
    invalidate_bindings(binds_b)
    assert verify_evidence(["src/Later.java"], binds_b)["missing"] == []


def test_invalidate_without_bindings_clears_everything(tmp_path):
    """绑定还没 clone / 增删绑定后路径未知：保守全清（返回 -1 表示全清）。"""
    root = _repo(tmp_path)
    binds = [{"id": "cb1", "local_path": str(root)}]
    verify_evidence(["src/OrderService.java"], binds)
    assert invalidate_bindings(None) == -1
    (root / "src" / "Added.java").write_text("class Added {}\n")
    assert verify_evidence(["src/Added.java"], binds)["missing"] == []


def test_uncloned_binding_does_not_crash_invalidation():
    """绑定没给本地路径（未 clone）：不崩，返回 0（已全清）。"""
    assert invalidate_bindings([{"id": "cb1", "local_path": ""}]) == 0
