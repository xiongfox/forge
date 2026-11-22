"""`${ENV}` 插值：providers.yaml 密钥 / 地址解析的唯一实现。

背景（F10 遗留债）：`litellm_config_builder` 与 `llm_client` 曾各写一份 `_expand_env`，
只靠注释约定「行为要一致」。两份实现一旦漂移，会出现「代理侧解析出密钥、forge 侧没解析」
这类极难排查的错配——例如代理能转发、forge 侧 `has_api_key` 却是 false。故收口到本模块，
两边各自保留 `_expand_env` 别名，调用点不变。

支持 `${VAR}` 与 `${VAR:-默认值}`。变量未设置且无默认值时解析为空串（与历史行为一致），
并打一条按变量名去重的告警：密钥改走环境变量后，「变量没注入」是新增的高频失效模式，
不该只表现为上游 401。
"""

import logging
import os
import re
from typing import Set

logger = logging.getLogger(__name__)

# 已告警过的变量名：providers.yaml 每次加载都会插值，重复告警没有信息增量。
_MISSING_ENV_WARNED: Set[str] = set()

_PLACEHOLDER = re.compile(r"\$\{([^}]+)\}")


def warn_missing_env(var: str) -> None:
    """同一变量只告警一次，避免日志被配置项按请求刷屏。"""
    if var in _MISSING_ENV_WARNED:
        return
    _MISSING_ENV_WARNED.add(var)
    logger.warning(
        f"环境变量 {var} 未设置：配置中的 ${{{var}}} 将解析为空"
        f"（若该变量承载密钥/地址，对应供应商会鉴权失败或路由缺失）。"
        f"请在 .env 或部署侧注入。"
    )


def expand_env(val):
    """把字符串里的 `${VAR}` / `${VAR:-默认值}` 替换为环境变量值。"""
    if not isinstance(val, str):
        return val

    def repl(m: "re.Match") -> str:
        expr = m.group(1)
        if ":-" in expr:
            var, default = expr.split(":-", 1)
            return os.environ.get(var, default)
        if expr not in os.environ:
            warn_missing_env(expr)
        return os.environ.get(expr, "")

    return _PLACEHOLDER.sub(repl, val)
