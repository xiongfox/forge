"""ForgeDB 组合根：核心 + 领域仓储，对外 API 与原单类一致。"""

from .db_core import ForgeDBCore
from .db_requirements import RequirementsRepoMixin
from .db_review import ReviewRepoMixin
from .db_prompts import PromptsRepoMixin
from .db_codebases import CodebasesRepoMixin
from .db_stages import StagesRepoMixin
from .db_users import UsersRepoMixin
from .db_agent import AgentRepoMixin
from .db_revisions import RevisionsRepoMixin
from .db_roles import RolesRepoMixin
from .db_providers import ProvidersRepoMixin
from .db_media import MediaRepoMixin
from .db_metrics import MetricsRepoMixin


class ForgeDB(
    ForgeDBCore,
    RequirementsRepoMixin,
    ReviewRepoMixin,
    PromptsRepoMixin,
    CodebasesRepoMixin,
    StagesRepoMixin,
    UsersRepoMixin,
    AgentRepoMixin,
    RevisionsRepoMixin,
    RolesRepoMixin,
    ProvidersRepoMixin,
    MediaRepoMixin,
    MetricsRepoMixin,
):
    """SurrealDB 数据访问入口（需求 / 评审 / 提示词 / 代码库 / 阶段 / 用户 / Agent / 版本链 / 角色 / 供应商 / 媒体素材 / 度量基线）。"""
    pass
