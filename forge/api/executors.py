"""forge · 执行器清单 API。

前端「执行方式」下拉此前写死 `self / claude` 两项。执行器增到 5 个后必须由后端下发，
否则每加一个 CLI 都要改前端、且无法展示「本机是否已安装」——用户选了未安装的 CLI，
要到阶段跑起来才看到一行 FileNotFoundError。

返回体除描述信息外带 `installed` / `executable`（探测结果），前端据此把未安装项置灰
并直接给出安装命令（`install_hint`），把「配错才发现」提前到「选的时候就看见」。
"""

from fastapi import APIRouter

from ..cli_executors import describe_all

router = APIRouter(tags=["executors"])


@router.get("/api/executors")
async def api_executors():
    """列出全部外部 CLI 执行器及本机安装状态（自研模式不在其中，它是内置路径）。"""
    executors = describe_all()
    return {
        "executors": executors,
        "default": next((e["id"] for e in executors if e["id"] == "claude"), ""),
        # 「自研」不是 CLI，但前端下拉要统一渲染，故一并给出标签，避免前端硬编码文案
        "self_label": "自研（内置模型）",
    }
