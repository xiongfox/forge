"""StageRunnersMixin 组合根：5 个并列 mixin 组合为原单一类，行为与调用点不变。"""

from .runners_render import RunnersRenderMixin
from .runners_doc import RunnersDocMixin
from .runners_workspace import RunnersWorkspaceMixin
from .runners_verify import RunnersVerifyMixin
from .runners_shell import RunnersShellMixin


class StageRunnersMixin(RunnersRenderMixin, RunnersDocMixin, RunnersWorkspaceMixin, RunnersVerifyMixin, RunnersShellMixin):
    """兼容原 `stage_runners.StageRunnersMixin` 的对外名字。"""

    pass
