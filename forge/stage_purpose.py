"""阶段「用途/是否写码」判定的**唯一纯函数**。

历史问题：阶段类型 `kind` 同时承担了「用什么执行器」（doc / multi_doc / claude_code）
和「这是不是构建阶段」两个职责，导致 `kind == "claude_code"` 被复制到多处当构建判据。
但 `kind` 本质是执行器类型，而「是否写码」是阶段用途——两者正交：自定义流程里一个
`kind=doc` 的阶段只要声明 `writes_code: true` 同样是构建阶段，应受同样的回归门禁约束。

判据（只依赖 stage 定义，不依赖具体阶段 id、不依赖执行模式）：
  1. 显式 `writes_code` 优先（阶段定义的用途声明）；
  2. 未声明时按 `kind == "claude_code"` 兜底（兼容历史配置：claude_code 阶段直改代码）。

注意：本函数判的是「用途」，与 `execution_mode`（self / shell，见 prompts_service
的 default mode 推导）无关。不要用本函数去推导执行模式——执行模式有独立的多层覆盖。
"""


def stage_writes_code(stage) -> bool:
    """该阶段的产出是否改动代码（构建/写码类）。"""
    if not isinstance(stage, dict):
        return False
    if stage.get("writes_code") is not None:
        return bool(stage.get("writes_code"))
    return (stage.get("kind") or "") == "claude_code"
