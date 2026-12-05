"""运行环节的「声明行号索引」：注入侧直接把行号算好（2026-12-02）。

用户要求：「运行环节，凡是涉及到代码引用，都需要把行号算出来」。

在此之前，行号只能抄「关键源码」片段的 `L<n>:`，而片段受预算限制只覆盖少数文件；
引用到片段之外的文件就必然缺行号 → 门禁打回 → 带反馈重跑 → 还是同一个错。本组用例锁住：

1. `parse_outline` / `compact`：接口方法、常量、类声明行都要能取到；纯 getter/setter 的
   DTO 只给类声明（38 个 getter 对写契约没有增量，却会吃掉预算）；
2. `_repo_summary` 注入两段语义分明——「可引用（带 `←` 行号）」与「仅证明存在（不可引用）」，
   且跨系统 RPC 接口优先占位（实测反例：`*RpcDto` 会挤掉 `IAssTaskRpcService`）；
3. **闭环**：照注入的行号写出证据，必须能过门禁——否则「算出来」没有意义。
"""

from pathlib import Path

from forge.ledger.evidence import fabricated_code_lines, reset_index_cache
from forge.ledger.outline import compact, parse_outline, reset_outline_cache
from forge.stage_repo import StageRepoMixin, _evidence_rank

IFACE = "svc/src/main/java/com/x/service/ITaskRpcService.java"
DTO = "svc/src/main/java/com/x/dto/TaskCallBackRespDto.java"
CONST = "svc/src/main/java/com/x/constant/TaskConstant.java"


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / IFACE).parent.mkdir(parents=True, exist_ok=True)
    (root / IFACE).write_text(
        "package com.x.service;\n"
        "\n"
        "import com.x.dto.TaskCallBackRespDto;\n"
        "\n"
        "/**\n"
        " * 任务回调\n"
        " */\n"
        "public interface ITaskRpcService {\n"
        "    ResponseModel addTask(String name);\n"
        "    ResponseModel queryTask(String id);\n"
        "    ResponseModel cancelTask(String id);\n"
        "    ResponseModel taskCallBack(TaskCallBackRespDto dto);\n"
        "}\n",
        encoding="utf-8")
    (root / DTO).parent.mkdir(parents=True, exist_ok=True)
    (root / DTO).write_text(
        "package com.x.dto;\n"
        "\n"
        "public class TaskCallBackRespDto {\n"
        "    private String uuid;\n"
        "    public String getUuid() { return uuid; }\n"
        "    public void setUuid(String uuid) { this.uuid = uuid; }\n"
        "}\n",
        encoding="utf-8")
    (root / CONST).parent.mkdir(parents=True, exist_ok=True)
    (root / CONST).write_text(
        "package com.x.constant;\n"
        "\n"
        "public class TaskConstant {\n"
        "    public static final String TASK_RESULT_TOPIC = \"task.result\";\n"
        "}\n",
        encoding="utf-8")
    # 几个同系统实现类（最低优先级）：预算紧张时它们会掉到「仅证明存在」那一段，
    # 用来验证两段式语义确实分流，而不是全都堆在可引用段里。
    for i in range(3):
        impl = root / f"svc/src/main/java/com/x/impl/Plan{i}ServiceImpl.java"
        impl.parent.mkdir(parents=True, exist_ok=True)
        impl.write_text(
            f"package com.x.impl;\n\npublic class Plan{i}ServiceImpl {{\n"
            f"    public void run{i}() {{ }}\n}}\n",
            encoding="utf-8")
    reset_index_cache()
    reset_outline_cache()
    return root


# ---------------- 1. 大纲提取 ----------------

def test_outline_keeps_all_interface_methods_and_consts(tmp_path):
    root = _repo(tmp_path)
    line = compact(__import__("forge.ledger.outline", fromlist=["file_outline"])
                   .file_outline(root / IFACE))
    # 第 4 个方法也必须出现：只列前 N 个会把最常被引用的回调方法藏起来
    assert "taskCallBack:12" in line
    assert "cancelTask:11" in line

    const_line = compact(__import__("forge.ledger.outline", fromlist=["file_outline"])
                         .file_outline(root / CONST))
    assert "TASK_RESULT_TOPIC:4" in const_line


def test_pure_getter_dto_reports_class_only():
    ol = parse_outline(
        "public class FooDto {\n"
        "    private String a;\n"
        "    public String getA() { return a; }\n"
        "    public void setA(String a) { this.a = a; }\n"
        "}\n")
    assert "类 FooDto:1" in compact(ol)
    assert "方法" not in compact(ol)


# ---------------- 2. 注入两段语义 ----------------

def test_repo_summary_emits_citable_lines_and_plain_paths(tmp_path):
    root = _repo(tmp_path)
    out = StageRepoMixin._repo_summary(root, tokens=["任务", "回调"], budget_chars=2500)
    assert "可引用文件 + 声明行号索引" in out
    citable = [l for l in out.splitlines() if "←" in l]
    assert citable, "可引用段必须至少给出一条带行号的条目"
    assert any(IFACE in l and "taskCallBack:12" in l for l in citable)
    # 纯路径段必须明确「没有行号、不可引用」，否则模型会拿它当证据
    assert "其余源码路径" in out
    assert "不可引用为证据" in out
    # 分流正确：可引用段与「仅证明存在」段不重叠（按段切片，避免和目录树里的路径混淆）
    lines = out.splitlines()
    i_cite = next(i for i, l in enumerate(lines) if "可引用文件 + 声明行号索引" in l)
    i_plain = next(i for i, l in enumerate(lines) if "其余源码路径" in l)

    def _rels(seg) -> set:
        out_set = set()
        for x in seg:
            if x.startswith("    ") and "←" not in x:
                rel = x.strip()
                if rel.endswith(".java") and not rel.startswith("…"):
                    out_set.add(rel)
        return out_set

    cite_rels = {x.strip().split("  ← ")[0] for x in lines[i_cite:i_plain]
                 if "←" in x and not x.strip().startswith("…")}
    plain_rels = _rels(lines[i_plain:])
    assert plain_rels, "预算紧张时低优先级文件应落到「仅证明存在」段"
    assert not (cite_rels & plain_rels)


def test_rpc_interface_outranks_rpc_dto():
    """`*RpcDto` 名字里带 rpc，但它是 DTO——不能挤掉真正的 RPC 调用点。"""
    assert _evidence_rank("a/com/x/service/ITaskRpcService.java") < \
        _evidence_rank("a/com/x/dto/TaskRpcDto.java")
    assert _evidence_rank("a/com/x/dto/TaskRpcDto.java") == 3
    assert _evidence_rank("a/com/x/listener/Log4jContextListener.java") == 6


# ---------------- 3. 闭环：注入的行号能过门禁 ----------------

def test_injected_line_numbers_pass_the_gate(tmp_path):
    root = _repo(tmp_path)
    out = StageRepoMixin._repo_summary(root, tokens=["任务"], budget_chars=6000)
    # 只从「可引用」段取行号，模拟模型照抄
    ev = []
    for line in out.splitlines():
        if "←" not in line:
            continue
        rel = line.strip().split("  ← ")[0].strip()
        if rel.endswith("ITaskRpcService.java"):
            ev.append(f"{rel}:12(taskCallBack)")
        elif rel.endswith("TaskCallBackRespDto.java"):
            ev.append(f"{rel}:3(TaskCallBackRespDto)")
    assert ev
    assert fabricated_code_lines(ev, [{"local_path": str(root)}],
                                 iface="ITaskRpcService.taskCallBack") == []


def test_without_line_number_still_caught(tmp_path):
    """对照：只给路径（旧产出写法）仍被判缺行号——索引是给行号，不是放宽判据。"""
    root = _repo(tmp_path)
    bad = fabricated_code_lines([IFACE], [{"local_path": str(root)}],
                                iface="ITaskRpcService.taskCallBack")
    assert bad and "缺行号" in bad[0]
