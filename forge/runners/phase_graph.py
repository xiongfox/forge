"""multi_doc 子阶段的依赖图与并行调度（自研 / 执行器两条运行路径共用）。

## 为什么需要它

改造前 design / review / test 的子阶段是「严格串行 for 循环」：后置子阶段能引用
任意前置产出，但彼此没有并发。问题是 review 的「静态审查 / 业务逻辑审查」本质
互不依赖，却要排队跑，总耗时等于两者之和。

## 语义约定（向后兼容优先）

- **默认串行保序**：子阶段未声明 `needs` 时，依赖「此前声明的全部子阶段」。
  这与旧串行累积语义完全一致（后置可引用任意前置），因此存量阶段定义无需改动。
- **显式并行**：`needs: []` 表示无前置依赖，可与同级子阶段并发。
- **依赖只能指向前置**：`needs` 里的 role 必须是声明在它之前的子阶段。
  由此 DAG 由构造保证，不需要环检测（也避免「前向引用」把落稿顺序搞乱）。

## 正文落稿顺序 vs 过程事件

这是并行改造里最容易踩的坑：多个子阶段同时产出时，若正文事件按「谁先完成谁先写」
直接进草稿，文档段落会乱序、被撕成碎片。

因此调度器把事件分成两类：

- **过程事件**（notice / thought / tool / usage / error 等 dict）：即时透传，允许交错。
  界面上看到「两个子阶段都在动」正是并行的价值。
- **正文事件**（str，或 `{"type": "content"}`）：只在「轮到自己」时写入草稿。

「轮到自己」= 声明顺序上的所有前置子阶段都已结束。串行路径下队头子阶段始终可以
边生成边落稿，体验与改造前完全一致；并行路径下非队头的子阶段先把正文缓存在内存，
轮到它时一次性补写。

## 错误隔离

单个子阶段异常只标记该子阶段未完成并继续同级 / 后续子阶段（与改造前的
「一个子阶段失败不连累整阶段」一致）。仅 `PhaseFatalError` 视为配置级错误，
会取消其余分支并向上抛，避免把一个配置错误伪装成「产出偏薄」。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

# 默认并发上限：本地单卡 ollama 一次只能跑一个模型，开太多只是排队；
# 执行器（CLI 子进程）与代理路径才真正吃到并发收益。按需在阶段上覆写 max_parallel。
DEFAULT_MAX_PARALLEL = 3
# 子阶段产出「偏薄」阈值（字），与改造前保持一致
MIN_PHASE_CHARS = 30


class PhaseGraphError(ValueError):
    """子阶段依赖声明非法（缺 role / role 重复 / needs 指向非法目标）。"""


class PhaseFatalError(RuntimeError):
    """子阶段配置级致命错误：不应被当作「该子阶段未完成」静默继续。"""


def normalize_phases(phases: Sequence[dict]) -> List[dict]:
    """补全每个子阶段的依赖集并做静态校验。

    返回 `[{role, label, needs:[role...], index}]`：
    - `needs` 显式给出（含 `[]`）→ 采用，校验目标必须是前置已声明的 role；
    - `needs` 缺省 → 依赖此前声明的全部子阶段（= 旧串行语义）。
    """
    nodes: List[dict] = []
    seen: List[str] = []
    for i, ph in enumerate(phases or []):
        if not isinstance(ph, dict):
            raise PhaseGraphError(f"第 {i + 1} 个子阶段格式不正确（须为对象）")
        role = str(ph.get("role") or "").strip()
        if not role:
            raise PhaseGraphError(f"第 {i + 1} 个子阶段缺少 role")
        if role in seen:
            raise PhaseGraphError(f"子阶段 role '{role}' 重复")

        if "needs" in ph and ph["needs"] is not None:
            raw = ph["needs"]
            if isinstance(raw, str):
                # 常见手误：写成 "needs: code_analyst"（字符串按下标拆成字符）
                raise PhaseGraphError(
                    f"子阶段「{role}」的 needs 须为列表（如 needs: [code_analyst]）")
            if not isinstance(raw, (list, tuple)):
                raise PhaseGraphError(f"子阶段「{role}」的 needs 须为列表")
            needs = [str(x).strip() for x in raw if str(x).strip()]
            unknown = [n for n in needs if n not in seen]
            if unknown:
                raise PhaseGraphError(
                    f"子阶段「{role}」的 needs 引用了不存在或未前置的子阶段："
                    f"{'、'.join(unknown)}（依赖只能指向声明在它之前的子阶段）")
        else:
            needs = list(seen)

        # 去重但保持声明顺序，避免重复依赖影响等待判定
        nodes.append({
            "role": role,
            "label": str(ph.get("label") or role),
            "needs": list(dict.fromkeys(needs)),
            "index": i,
        })
        seen.append(role)
    return nodes


def _is_content(item: Any) -> bool:
    """正文事件：裸字符串（执行器路径）或 {"type": "content"}（自研路径）。"""
    if isinstance(item, str):
        return True
    return isinstance(item, dict) and item.get("type", "content") == "content"


def _content_text(item: Any) -> str:
    return item if isinstance(item, str) else str(item.get("text") or "")


def _default_header(label: str) -> dict:
    return {"type": "content", "text": f"\n## {label}\n"}


async def run_phase_graph(
    stage: dict,
    phases: Sequence[dict],
    execute: Callable[[dict, Dict[str, str], Callable[[Any], None]], Any],
    *,
    max_parallel: Optional[int] = None,
    postprocess: Optional[Callable[[str], str]] = None,
    header_format: Optional[Callable[[str], Any]] = None,
) -> AsyncIterator[Any]:
    """按依赖图并发执行子阶段，正文按声明顺序落稿。

    参数：
    - `execute(node, ctx, emit) -> str`：单个子阶段的执行体（各运行器实现）。
      `node` 是 :func:`normalize_phases` 的元素；`ctx` 是其依赖子阶段已完成的正文
      （供 `{phase.<role>}` 渲染）；`emit` 用于把过程事件 / 正文回传调度器。
      返回值是该子阶段正文（也可只靠 emit 累积）。
    - `postprocess`：写入 `ctx` 前对正文的加工（如把待确认章节转成已确认决策块），
      不影响已写入草稿的原文。
    - `header_format`：章节标题事件形态。自研路径用 dict content，执行器路径用裸字符串。

    产出的事件顺序：过程事件即时；正文严格按 `phases` 声明顺序。
    """
    nodes = normalize_phases(phases)
    stage_id = stage.get("id") or "stage"
    if not nodes:
        return

    make_header = header_format or _default_header
    post = postprocess or (lambda t: t)
    cap = int(max_parallel or stage.get("max_parallel") or DEFAULT_MAX_PARALLEL)
    cap = max(1, min(cap, len(nodes)))

    queue: asyncio.Queue = asyncio.Queue()
    ctx_out: Dict[str, str] = {}
    done_roles: set = set()
    tasks: Dict[str, asyncio.Task] = {}
    started = [False] * len(nodes)
    # 每个子阶段的落稿状态
    state: List[dict] = [{
        "finished": False,
        "opened": False,        # 章节标题是否已发出（= 允许边生成边落稿）
        "parts": [],            # 尚未落稿的正文片段（未 open 时缓冲）
        "text": "",             # 已累计正文（用于 ctx 与偏薄判定）
    } for _ in nodes]
    incomplete: List[str] = []
    cursor = 0                  # 下一个允许落稿的子阶段下标

    def emit_for(idx: int) -> Callable[[Any], None]:
        def _emit(item: Any) -> None:
            queue.put_nowait(("ev", idx, item))
        return _emit

    async def worker(node: dict) -> None:
        idx = node["index"]
        dep_ctx = {r: ctx_out[r] for r in node["needs"] if r in ctx_out}
        try:
            text = await execute(node, dep_ctx, emit_for(idx))
            queue.put_nowait(("done", idx, text))
        except asyncio.CancelledError:
            raise
        except PhaseFatalError as e:
            queue.put_nowait(("fatal", idx, e))
        except Exception as e:  # noqa: BLE001 - 单子阶段失败不应中断整阶段
            queue.put_nowait(("err", idx, e))

    def flush_payload(parts: List[Any]) -> Any:
        """把缓冲的正文片段合成一个落稿事件，形状跟随原事件（str 或 dict）。"""
        if not parts:
            return None
        if all(isinstance(p, str) for p in parts):
            return "".join(parts)
        text = "".join(_content_text(p) for p in parts)
        return {"type": "content", "text": text}

    def advance() -> List[Any]:
        """把「已结束且轮到自己」的连续子阶段依次落稿，返回待发事件。"""
        nonlocal cursor
        out: List[Any] = []
        while cursor < len(nodes) and state[cursor]["finished"]:
            st = state[cursor]
            node = nodes[cursor]
            if not st["opened"]:
                # 整个子阶段都没能边生成边落稿（并行被压后）：标题 + 全文一起补写
                out.append(make_header(node["label"]))
                payload = flush_payload(st["parts"])
                if payload is not None:
                    out.append(payload)
                st["opened"] = True
                st["parts"] = []
            cursor += 1
        return out

    try:
        while True:
            # 1) 尽量启动就绪子阶段（依赖全部完成且未超并发上限）
            for node in nodes:
                idx = node["index"]
                if started[idx] or len(tasks) >= cap:
                    continue
                if not all(dep in done_roles for dep in node["needs"]):
                    continue
                started[idx] = True
                # 队头：立刻发标题，之后正文可以边生成边落稿（串行路径 = 旧体验）
                if idx == cursor:
                    state[idx]["opened"] = True
                    yield make_header(node["label"])
                tasks[node["role"]] = asyncio.create_task(worker(node))

            if not tasks:
                # 没有运行中的任务：要么全部结束，要么依赖成环（构造上不会发生）
                if cursor >= len(nodes):
                    break
                pending = [n["role"] for n in nodes if not started[n["index"]]]
                raise PhaseGraphError(
                    f"阶段 `{stage_id}` 的子阶段依赖无法满足：{'、'.join(pending)}")

            kind, idx, payload = await queue.get()
            node = nodes[idx]
            st = state[idx]

            if kind == "ev":
                if _is_content(payload):
                    text = _content_text(payload)
                    st["text"] += text
                    if st["opened"]:
                        yield payload
                    else:
                        st["parts"].append(payload)
                else:
                    yield payload
                continue

            if kind == "fatal":
                raise payload

            if kind == "err":
                exc = payload
                logger.error("子阶段 %s 调用失败: %s", node["role"], exc, exc_info=exc)
                st["finished"] = True
                done_roles.add(node["role"])
                # 失败子阶段无产出可引用：显式写空串，避免下游 {phase.x} 残留占位符
                ctx_out[node["role"]] = ""
                tasks.pop(node["role"], None)
                incomplete.append(node["label"])
                yield {"type": "notice", "text":
                       f"\n⚠️ 子阶段 `{node['label']}` 调用失败：{exc}"
                       "（该子阶段未完成，继续后续子阶段）\n"}
                for ev in advance():
                    yield ev
                continue

            # kind == "done"
            text = st["text"] or (payload if isinstance(payload, str) else "") or ""
            st["finished"] = True
            done_roles.add(node["role"])
            ctx_out[node["role"]] = post(text)
            tasks.pop(node["role"], None)
            n_chars = len(text.strip())
            if n_chars < MIN_PHASE_CHARS:
                incomplete.append(node["label"])
                yield {"type": "notice", "text":
                       f"\n⚠️ 子阶段 `{node['label']}` 产出偏薄（{n_chars} 字），"
                       "视为未完成，请重点审阅并可重跑该子阶段。\n"}
            else:
                yield {"type": "notice", "text":
                       f"\n✅ 子阶段 `{node['label']}` 完成（{n_chars} 字）\n"}
            for ev in advance():
                yield ev

        # 阶段级收口：与改造前一致，偏薄 / 失败统一提示
        if incomplete:
            yield {"type": "notice", "text":
                   f"\n⚠️ 阶段 `{stage_id}` 存在未完成的子阶段（{'、'.join(incomplete)}），"
                   "已生成草稿供审阅；请确认内容后点击「确认」，或重跑这些子阶段以获得更完整产出。\n"}
        else:
            yield {"type": "notice", "text": f"\n✅ 阶段 `{stage_id}` 全部子阶段完成。\n"}
    finally:
        # 取消（用户中断 / 上游异常）或正常结束时，回收所有在跑的子阶段任务
        for t in list(tasks.values()):
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks.values(), return_exceptions=True)
