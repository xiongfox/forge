"""兼容层：待确认章节处理已拆分到 `forge.pending` 包，此处保留原导入路径。"""

from .pending import *  # noqa: F401,F403
from .pending import __all__  # noqa: F401
