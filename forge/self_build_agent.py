"""自研构建（self 模式）的工具调用循环：模型 ↔ 工作区工具多轮往返直到给出最终文档。

为什么需要它
------------
self 模式此前走 `_run_doc` 单次调用，只产出《构建方案》文字、**不修改代码库**；
用户要求 build 的 self 模式也要能真正改码。执行器（shell）模式的能力来自外部 CLI
的 agent loop，这里用 forge 自带 LLM + `chat_with_tools`（OpenAI 兼容 function calling）
+ `self_build_tools.WorkspaceTools` 复刻一个最小闭环：

    模型决定调用工具 → openai 侧执行（读写文件 / 搜索 / 跑命令）→ 结果回填 →
    模型继续推理 …… 直到不再调用工具，把最后一条消息作为阶段产出文档。

异步生成器只产出事件字典（notice / thought / usage / content / error），与 `_run_doc`
的消费约定一致；LLM 调用通过 `chat` 回调注入，便于用桩做单测。
"""

import asyncio
from typing import Any, AsyncIterator, Callable, List, Optional

from .llm_client import estimate_messages_tokens

# 单次构建最多允许的工具往返轮数（弱模型可能在 read/replace 之间反复试探，留足余量）
MAX_ROUNDS = 30

# 单次 LLM 调用的等待期间心跳间隔（秒）：非流式调用完成前没有任何事件，前端会以为卡死。
_HEARTBEAT_SECONDS = 15.0

# 单轮 LLM 调用超时上限（秒）。关思考后单轮通常 10-60s；慢模型大输出最多放宽到数分钟，
# 超过就判明确失败并释放连接，而不是无限挂起（2026-12-21：qwen3 思考模式曾一轮挂 13.5 分钟）。
_ROUND_TIMEOUT = 600.0

# 单条工具结果回填给模型时的最大字符数（完整结果仍展示在控制台 notice 截断版里）
_TOOL_RESULT_MAX_CHARS = 8000


def self_build_tool_guide(repo_names: List[str], sandboxed: bool) -> str:
    """自研构建追加在阶段提示词之后的「工具使用说明」（路径约定 / 工作纪律 / 收尾要求）。"""
    names = [n for n in (repo_names or []) if n]
    repos = "、".join(f"`./{n}`" for n in names) or "（未挂载代码库）"
    example = names[0] if names else "repo"
    where = (
        "工作区目录是 git worktree 隔离副本：改动只落在副本，人工确认构建后才快进合入原分支"
        if sandboxed else
        "工作区目录通过符号链接映射真实代码库：工具改动会直接写回真实代码库"
    )
    return f"""# 自研执行模式（self）· 工具使用说明

本次不使用外部 CLI 执行器，由你通过下列工具**直接修改代码**。
工作区根目录下的代码库目录：{repos}；{where}。
所有工具路径一律使用**相对工作区根**的形式（例如 `./{example}/src/...`），不要写机器绝对路径。

可用工具：
- `list_files`：列出目录结构（先了解仓库布局）
- `read_file`：按行读取文件（大文件用 start_line / end_line 分段）
- `search_code`：按正则搜索代码（先定位再改）
- `write_file`：新建或整文件覆盖
- `replace_in_file`：精确替换文件中的一段原文（old 必须与文件原文逐字一致且唯一）
- `delete_file`：删除文件
- `run_command`：在工作区内执行命令（编译 / 测试 / 构建，默认超时 120s）

工作要求：
1. 技术方案全文在工作区根目录的 `./DESIGN.md`（提示词里只有章节目录摘要）：改码前
   先用 `read_file` 分段读取你要改的章节原文，再动手看代码。
2. 先读相关代码再动手：改文件前用 `read_file` / `search_code` 确认原文，不要凭记忆改。
3. 改完尽量用 `run_command` 做编译 / 测试验证（优先仓库已有命令，如 `mvn -q -DskipTests compile`、`npm test` 等）；失败要修正后重试，不要编造「验证通过」。
4. 只改与技术方案相关的文件；禁止访问 `.git` 目录；不得修改工作区以外的任何路径。
5. 全部改完且验证完成后，**停止调用工具**，在最后一条消息里直接输出最终文档（Markdown，必须包含 `## 构建变更说明` 与 `## 验证结果` 两节：逐文件列出改动目的，如实记录验证命令与结果）。
"""


def _preview_args(arguments: Any, limit: int = 160) -> str:
    text = arguments if isinstance(arguments, str) else repr(arguments)
    text = " ".join((text or "").split())
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _preview_result(result: str, limit: int = 200) -> str:
    text = " ".join((result or "").split())
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _trim_messages(messages: List[dict], context_limit: Optional[int]) -> None:
    """按上下文上限就地裁剪历史：先压缩旧 tool 输出，再丢弃最早的工具轮次。

    本地 / 小窗口模型（如 ollama 32768）在工具循环里最容易把窗口撑爆：每轮 `read_file`
    少则几千字符，多轮累积后 prefill 骤慢甚至超限被拦。保留首条指令 + 最近两轮工具结果，
    历史结果的截断会在 notice 里明示，不影响当前轮决策。
    """
    if not context_limit:
        return
    budget = int(int(context_limit) * 0.85)
    if estimate_messages_tokens(messages) <= budget:
        return
    tool_idx = [i for i, m in enumerate(messages) if (m or {}).get("role") == "tool"]
    recent = set(tool_idx[-2:])
    for i in tool_idx:
        cap = 1500 if i in recent else 200
        text = messages[i].get("content") or ""
        if len(text) > cap:
            messages[i]["content"] = text[:cap] + "\n…（历史工具输出已省略，如需请重新读取）"
    while estimate_messages_tokens(messages) > budget and len(messages) > 4:
        if messages[2].get("role") != "assistant":
            break
        drop = 1
        while 2 + drop < len(messages) and messages[2 + drop].get("role") == "tool":
            drop += 1
        if len(messages) - drop <= 2:
            break
        del messages[2:2 + drop]


async def _await_chat_round(chat: Callable, messages: List[dict], tools,
                            *, max_tokens: Optional[int], round_no: int,
                            timeout: Optional[float], heartbeat: float,
                            out: dict) -> AsyncIterator[dict]:
    """等待一次 LLM 调用：期间定期产出心跳 notice；超时取消请求并把错误写进 out。

    为什么必须有心跳：`chat_with_tools` 是非流式调用，在它返回之前循环发不出任何事件，
    前端只看到「正在运行」但长时间无输出，视觉上等同于卡死（2026-12-21 实测 13.5 分钟）。
    超时上限则保证异常慢的请求会给出明确失败原因，而不是无限占用工作区与执行节点。
    """
    task = asyncio.ensure_future(chat(messages, tools, max_tokens=max_tokens))
    waited = 0.0
    try:
        while True:
            done, _pending = await asyncio.wait({task}, timeout=heartbeat)
            if task in done:
                break
            waited += heartbeat
            if timeout and waited >= timeout:
                out["error"] = ("timeout", (
                    f"\n❌ 第 {round_no} 轮模型推理超过 {int(timeout)} 秒仍未完成，已中止。\n"
                    "   常见原因：模型开启了思考模式或单轮输出过长——可在供应商配置里关闭思考"
                    "（think: false）、调小 max_tokens，或换用更快的模型。\n"))
                break
            yield {"type": "notice",
                   "text": f"⏳ 第 {round_no} 轮模型仍在推理（已等待约 {int(waited)} 秒）…\n"}
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 —— 取消态下等待收尾，不掩盖上游错误
                pass
    if out.get("error"):
        return
    try:
        out["res"] = task.result()
    except Exception as e:  # noqa: BLE001 —— 转错误事件，不让循环崩
        out["error"] = ("upstream_error", f"\n❌ 第 {round_no} 轮 LLM 调用异常：{e}\n")


async def run_tool_loop(*, chat: Callable, messages: List[dict], tools: List[dict],
                        tool_runner, max_rounds: int = MAX_ROUNDS,
                        context_limit: Optional[int] = None,
                        round_max_tokens: Optional[int] = None,
                        final_max_tokens: Optional[int] = None,
                        round_timeout: float = _ROUND_TIMEOUT,
                        heartbeat_seconds: float = _HEARTBEAT_SECONDS) -> AsyncIterator[dict]:
    """工具循环主体。

    chat(messages, tools, max_tokens=None) -> awaitable，返回 `LLMClient.chat_with_tools`
    的字典结构。工具轮用 `round_max_tokens` 限制单轮输出（思考关掉后一两句话 / 一个
    tool_call 足够），收尾轮用 `final_max_tokens` 给文档留足额度，避免单轮飙满全局上限
    把一轮拖成十几分钟。
    tool_runner: 具有 `execute(name, arguments) -> str` 的对象（`WorkspaceTools`）。
    产出事件：
      - notice：轮次 / 工具调用 / 工具结果摘要 / 推理心跳（前端 banner 展示，不进草稿）
      - thought：模型推理过程（前端折叠展示，不进草稿）
      - usage：每次 LLM 调用的 token 统计（累计落库）
      - content：最终文档正文（进阶段草稿）
      - error：致命失败（fatal=True，含 reason）
    """
    rounds = max(1, int(max_rounds or MAX_ROUNDS))
    for round_no in range(1, rounds + 1):
        yield {"type": "notice", "text": f"\n🧠 自研构建 · 第 {round_no} 轮推理…\n"}
        _trim_messages(messages, context_limit)
        out: dict = {}
        async for ev in _await_chat_round(
                chat, messages, tools, max_tokens=round_max_tokens, round_no=round_no,
                timeout=round_timeout, heartbeat=heartbeat_seconds, out=out):
            yield ev
        if out.get("error"):
            reason, text = out["error"]
            yield {"type": "error", "fatal": True, "reason": reason, "text": text}
            return
        res = out.get("res") or {}
        if not res.get("ok"):
            yield {"type": "error", "fatal": True,
                   "reason": res.get("fatal_reason") or "upstream_error",
                   "text": res.get("error") or "LLM 调用失败"}
            return
        usage = res.get("usage")
        if isinstance(usage, dict):
            yield {"type": "usage", **usage}
        thought = (res.get("reasoning") or "").strip()
        if thought:
            yield {"type": "thought", "text": thought + "\n"}
        calls = res.get("tool_calls") or []
        content = res.get("content") or ""
        if not calls:
            if content.strip():
                yield {"type": "content", "text": content}
                return
            yield {"type": "error", "fatal": True, "reason": "zero_output",
                   "text": "自研构建模型既未调用工具也未输出正文（空响应），请重跑或更换模型。"}
            return

        # 回填 assistant 的 tool_calls 消息（OpenAI 协议要求紧随 tool 结果之前）
        messages.append({
            "role": "assistant",
            "content": content or "",
            "tool_calls": [
                {"id": c.get("id") or f"call_{i}", "type": "function",
                 "function": {"name": c.get("name") or "",
                              "arguments": c.get("arguments") or "{}"}}
                for i, c in enumerate(calls)
            ],
        })
        for i, c in enumerate(calls):
            name = c.get("name") or ""
            args_raw = c.get("arguments") or "{}"
            yield {"type": "notice",
                   "text": f"🔧 {name}({_preview_args(args_raw)})\n"}
            result = await asyncio.to_thread(tool_runner.execute, name, args_raw)
            result = result if isinstance(result, str) else str(result)
            yield {"type": "notice",
                   "text": f"   ↳ {_preview_result(result)}\n"}
            messages.append({
                "role": "tool",
                "tool_call_id": c.get("id") or f"call_{i}",
                "name": name,
                "content": result[:_TOOL_RESULT_MAX_CHARS],
            })

    # 轮次耗尽：强制收尾（不再给工具），要求模型基于已完成改动输出最终文档
    yield {"type": "notice",
           "text": f"\n⚠️ 工具调用已达最大轮次（{rounds}），要求模型停止改码并输出构建说明…\n"}
    messages.append({
        "role": "user",
        "content": (f"工具调用轮次已用完（{rounds} 轮）。请立即停止调用工具，基于已经完成的改动"
                    "直接输出最终结果文档（Markdown，包含 `## 构建变更说明` 与 `## 验证结果` 两节，"
                    "逐文件说明改动目的，如实记录验证命令与结果；不要编造未执行过的验证）。"),
    })
    _trim_messages(messages, context_limit)
    out = {}
    async for ev in _await_chat_round(
            chat, messages, None, max_tokens=final_max_tokens, round_no=rounds + 1,
            timeout=round_timeout, heartbeat=heartbeat_seconds, out=out):
        yield ev
    if out.get("error"):
        reason, text = out["error"]
        yield {"type": "error", "fatal": True, "reason": reason, "text": text}
        return
    res = out.get("res") or {}
    if not res.get("ok"):
        yield {"type": "error", "fatal": True,
               "reason": res.get("fatal_reason") or "upstream_error",
               "text": res.get("error") or "LLM 调用失败"}
        return
    usage = res.get("usage")
    if isinstance(usage, dict):
        yield {"type": "usage", **usage}
    thought = (res.get("reasoning") or "").strip()
    if thought:
        yield {"type": "thought", "text": thought + "\n"}
    content = res.get("content") or ""
    if content.strip():
        yield {"type": "content", "text": content}
    else:
        yield {"type": "notice",
               "text": "⚠️ 模型在轮次耗尽后未输出构建说明正文；代码改动已保留在工作区，请人工核对。\n"}
