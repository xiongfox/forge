"""代码引用的形态与代码块出处（`forge/facts/cites.py`）。

用户口径（2026-12-06）：产出文档里凡引用代码，必须能定位到 文件 / 相对路径 / 行号；
贴出的代码块必须真是那个文件那一段。本文件锁三件事：

1. **引用语境才算引用**：叙述里裸提类名不判（否则每份文档都得变成代码清单）；
2. **缺路径 / 缺行号 / 绝对路径一律不合格**；
3. **代码块**：无出处、文件不存在、行号越界、贴错位置（含行号偏移）分别可辨。
"""

from pathlib import Path

from forge.facts.cites import scan_fences, verify_cites


def _repo(tmp_path: Path, files: dict) -> dict:
    root = tmp_path / "order"
    for rel, body in files.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(body, encoding="utf-8")
    root.mkdir(parents=True, exist_ok=True)
    return {"id": "codebase:order", "name": "订单系统", "local_path": str(root)}


SRC = "svc/src/main/java/com/x/order/client/PayClient.java"

BODY = (
    "package com.x.order.client;\n"      # 1
    "\n"                                  # 2
    "@FeignClient(name = \"t-payment\")\n"  # 3
    "public interface PayClient {\n"      # 4
    "    Response deduct(String orderNo);\n"   # 5
    "}\n"                                 # 6
)


def _kinds(res):
    return sorted(x["kind"] for x in res["issues"])


# ---------------------------------------------------------------------------
# 行内引用形态
# ---------------------------------------------------------------------------

def test_complete_reference_passes():
    body = f"扣款入口见 `{SRC}:5(PayClient.deduct)`。"
    res = verify_cites(body, [])
    assert res["checked"] is True and res["issues"] == [], res["issues"]


def test_path_without_line_is_incomplete():
    """真文件 + 没行号 = 不可定位。旧判据把它算「核到」，正是要补的缺口。"""
    res = verify_cites(f"扣款入口见 `{SRC}`。", [])
    assert _kinds(res) == ["no_line"]


def test_bare_symbol_in_evidence_segment_needs_path():
    """`证据：` 段里的裸类名是「引用」不是「提及」——没有路径读者无法定位。"""
    res = verify_cites("证据：PayClient", [])
    assert _kinds(res) == ["no_path"]


def test_bare_symbol_line_without_path_needs_path():
    res = verify_cites("PayClient:5", [])
    assert _kinds(res) == ["no_path"]


def test_external_class_in_evidence_segment_needs_no_path():
    """`证据：Collections.emptyList()` 是 JDK 类：本地仓库没有它的文件，不能逼着补相对路径。"""
    res = verify_cites("证据：Collections.emptyList()、StrUtil.isBlank(x)", [])
    assert res["checked"] is True and res["issues"] == [], res["issues"]
    # 非外部类（虚构项目类）在证据段里仍必须给路径
    fake = verify_cites("证据：GhostService", [])
    assert _kinds(fake) == ["no_path"]


def test_plain_mention_is_not_judged():
    """叙述里的裸类名不算引用：判它会让每份文档都被打回。"""
    res = verify_cites("订单服务（OrderService）由支付侧提供，本阶段不涉及实现。", [])
    assert res["issues"] == []


def test_file_name_only_is_not_a_detailed_path():
    res = verify_cites("扣款入口见 `PayClient.java:5`。", [])
    assert _kinds(res) == ["no_path"]


def test_absolute_path_is_rejected():
    res = verify_cites("见 `/home/dev/work/repo/PayClient.java:5`。", [])
    assert _kinds(res) == ["abs_path"]


def test_empty_text_is_not_checked():
    """正文为空不判——`checked=False` 时调用方不得据此拦截。"""
    res = verify_cites("   ", [])
    assert res["checked"] is False and res["issues"] == []


# ---------------------------------------------------------------------------
# 存在性与行号：仓库读得到就核，**不依赖清单是否物化**
# ---------------------------------------------------------------------------

def test_missing_file_is_caught_without_facts(tmp_path):
    """清单为空（新需求 / 未物化）时，`path:999` 这类一眼可证伪的写法仍必须被核到。"""
    binds = [_repo(tmp_path, {SRC: BODY})]
    res = verify_cites(f"见 `svc/src/main/java/com/x/order/GhostService.java:3`。", binds)
    assert _kinds(res) == ["file_missing"]


def test_line_out_of_range_is_caught(tmp_path):
    binds = [_repo(tmp_path, {SRC: BODY})]
    res = verify_cites(f"见 `{SRC}:999(deduct)`。", binds)
    assert _kinds(res) == ["line_out_of_range"]


def test_symbol_not_found_at_line_is_caught(tmp_path):
    """行号在范围内，但该行附近没有引用里写的符号 —— 行号对不上这段代码。"""
    binds = [_repo(tmp_path, {SRC: BODY})]
    res = verify_cites(f"见 `{SRC}:1(deduct)`。", binds)
    assert _kinds(res) == ["symbol_not_found"]


def test_correct_line_and_symbol_passes(tmp_path):
    binds = [_repo(tmp_path, {SRC: BODY})]
    assert verify_cites(f"见 `{SRC}:5(deduct)`。", binds)["issues"] == []


def test_no_repo_does_not_invent_existence_verdict(tmp_path):
    """仓库没绑定时只判形态：不能因为「查不到仓库」就说文件不存在。"""
    res = verify_cites(f"见 `{SRC}:4(create)`。", [])
    assert res["issues"] == []


# ---------------------------------------------------------------------------
# 代码围栏
# ---------------------------------------------------------------------------

def test_fence_requires_outer_citation(tmp_path):
    binds = [_repo(tmp_path, {SRC: BODY})]
    body = (
        "实现如下：\n\n"
        "```java\n"
        "public interface PayClient {\n"
        "    Response deduct(String orderNo);\n"
        "}\n"
        "```\n"
    )
    res = verify_cites(body, binds)
    assert _kinds(res) == ["block_uncited"]


def test_fence_with_outer_citation_and_matching_first_line_passes(tmp_path):
    binds = [_repo(tmp_path, {SRC: BODY})]
    body = (
        f"出处：{SRC}:4\n\n"
        "```java\n"
        "public interface PayClient {\n"
        "    Response deduct(String orderNo);\n"
        "}\n"
        "```\n"
    )
    assert verify_cites(body, binds)["issues"] == []


def test_fence_inner_comment_citation_passes(tmp_path):
    binds = [_repo(tmp_path, {SRC: BODY})]
    body = (
        "```java\n"
        f"// {SRC}:5\n"
        "    Response deduct(String orderNo);\n"
        "```\n"
    )
    assert verify_cites(body, binds)["issues"] == []


def test_fence_line_drift_is_reported_with_real_line(tmp_path):
    """行号偏了几行（挪代码 / 手抄误差）：报偏移并给真行号，而不是笼统说「贴错」。"""
    binds = [_repo(tmp_path, {SRC: BODY})]
    body = (
        f"出处：{SRC}:2\n\n"
        "```java\n"
        "public interface PayClient {\n"
        "```\n"
    )
    res = verify_cites(body, binds, fence_slack=20)
    kinds = _kinds(res)
    assert kinds == ["block_line_drift"], res["issues"]
    assert res["issues"][0]["suggest"] == f"{SRC}:4"


def test_fence_content_mismatch_is_reported(tmp_path):
    """文件真、行号在范围内，但贴出的代码不是这一段 —— 这是最危险的一种「看着像」。"""
    binds = [_repo(tmp_path, {SRC: BODY})]
    body = (
        f"出处：{SRC}:5\n\n"
        "```java\n"
        "public class CompletelyDifferentThing {\n"
        "}\n"
        "```\n"
    )
    assert _kinds(verify_cites(body, binds)) == ["block_mismatch"]


def test_fence_file_missing(tmp_path):
    binds = [_repo(tmp_path, {SRC: BODY})]
    body = (
        "出处：svc/src/main/java/com/x/ghost/GhostClient.java:3\n\n"
        "```java\nclass GhostClient {}\n```\n"
    )
    assert _kinds(verify_cites(body, binds)) == ["block_file_missing"]


def test_fence_line_out_of_range(tmp_path):
    binds = [_repo(tmp_path, {SRC: BODY})]
    body = (
        f"出处：{SRC}:999\n\n"
        "```java\nclass Whatever {}\n```\n"
    )
    assert _kinds(verify_cites(body, binds)) == ["block_line_out_of_range"]


def test_fence_without_language_is_not_judged(tmp_path):
    """未标语言的围栏按示意 / 伪代码处理（提示词里已明确这条约定）。"""
    binds = [_repo(tmp_path, {SRC: BODY})]
    body = "```\npublic interface PayClient {}\n```\n"
    assert verify_cites(body, binds)["issues"] == []


def test_fence_citation_needs_line(tmp_path):
    binds = [_repo(tmp_path, {SRC: BODY})]
    body = (
        f"出处：{SRC}\n\n"
        "```java\npublic interface PayClient {\n```\n"
    )
    assert _kinds(verify_cites(body, binds)) == ["no_line"]


# ---------------------------------------------------------------------------
# 扫描器本身
# ---------------------------------------------------------------------------

def test_scan_fences_skips_pure_bracket_first_line():
    text = "```java\n{\n    int a = 1;\n}\n```\n"
    f = scan_fences(text)[0]
    assert f["lang"] == "java" and f["first"] == "int a = 1;"


def test_scan_fences_reads_inner_comment_as_citation():
    text = "```py\n# pkg/mod/a.py:12\nx = 1\n```\n"
    f = scan_fences(text)[0]
    assert f["decl_path"] == "pkg/mod/a.py" and f["decl_line"] == 12
    assert f["decl_where"] == "inner" and f["first"] == "x = 1"


def test_cite_issues_are_capped_not_silently_dropped(tmp_path):
    """截断要如实报数量，不能静默少列（否则用户以为改完这几条就过了）。"""
    body = "\n".join(f"参见 `a/b/C{i}.java`。" for i in range(20))
    res = verify_cites(body, [], max_flag=5)
    assert len(res["issues"]) == 5 and res["truncated"] == 15
