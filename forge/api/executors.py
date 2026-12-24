"""forge · 执行器清单 API。

前端「执行方式」下拉此前写死 `self / claude` 两项。执行器增到 5 个后必须由后端下发，
否则每加一个 CLI 都要改前端、且无法展示「本机是否已安装」——用户选了未安装的 CLI，
要到阶段跑起来才看到一行 FileNotFoundError。

返回体除描述信息外带 `installed` / `executable`（探测结果），前端据此把未安装项置灰
并直接给出安装命令（`install_hint`），把「配错才发现」提前到「选的时候就看见」。
"""

from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from .state import db
from ..cli_executors import describe_all
from ..executor_models import list_executor_models

router = APIRouter(tags=["executors"])


@router.get("/api/executors")
async def api_executors(node_id: Optional[str] = Query(None)):
    """列出全部外部 CLI 执行器。

    `installed` 默认探测**服务端进程所在机器**。但 forge 可以是控制面 / 执行面分离部署：
    CLI 装在执行节点上，控制面机器上根本没有。此时传 `node_id`，改用该节点心跳上报的
    `capabilities.cli` 判定，避免下拉显示成「服务端机器有/没有」的误导状态。

    只覆盖 `installed` / `executable`：命令拼装、模型探针等静态描述仍来自注册表。
    节点的本机路径刻意不下发（控制面 UI 不需要，也避免暴露节点目录结构）。
    """
    executors = describe_all()
    source = "server"
    reported: Optional[bool] = None
    if node_id:
        node = await db.get_agent_node(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail=f"节点不存在：{node_id}")
        caps = node.get("capabilities")
        caps = caps if isinstance(caps, dict) else {}
        # 「没有上报」和「上报了空清单」是两回事：前者用 server 探测值兜底，
        # 后者才如实显示该节点一个 CLI 都没有。
        reported = "cli" in caps
        if reported:
            raw = caps.get("cli")
            node_clis = {str(x) for x in raw} if isinstance(raw, list) else set()
            for e in executors:
                e["installed"] = e["id"] in node_clis
                e["executable"] = None
            source = f"node:{node_id}"
        # 节点还没心跳过（capabilities 为空）时保留服务端探测值与来源标注，
        # 不把「没数据」伪装成「该节点一个 CLI 都没有」。
    return {
        "executors": executors,
        "default": next((e["id"] for e in executors if e["id"] == "claude"), ""),
        # 「自研」不是 CLI，但前端下拉要统一渲染，故一并给出标签，避免前端硬编码文案
        "self_label": "自研（内置模型）",
        "capability_source": source,
        "capabilities_reported": reported,
    }


@router.get("/api/executors/{cli}/models")
async def api_executor_models(cli: str, refresh: bool = False):
    """某个执行器可选的**内建模型**清单（前端选中执行器后填充模型下拉）。

    以前端卡片为例：选 codebuddy 后展示的是 CodeBuddy 自己的模型 ID
    （hy4flash-free / minimax-m4 / custom-local:chat…），而不是 forge 的 LiteLLM 别名——
    两者填错一侧 CLI 会直接拒绝，用户看到的是「选了却不生效」。

    清单来源按执行器不同：codebuddy 已登录时优先取账号实际可用模型（source=account，
    哨兵探测报错里返回），未登录回落到 `--help` 候选（source=help）；trae 来自
    `traecli models --json`（source=cli）。

    `refresh=true` 绕过进程内缓存：换账号登录、改了自定义模型后强制重探。
    探测失败一律降级为「空清单 + error/hint」，不让页面因为某个 CLI 版本差异而报 500。
    """
    return await list_executor_models(cli, refresh=refresh)
