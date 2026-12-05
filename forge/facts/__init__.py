"""forge · 代码事实清单（需求级虚拟阶段 `code_facts`）。

一句话：**把「上游已经核过的代码引用」冻结成一份可抄的清单，投给下游各阶段**，
让 plan / design / build 写引用时有真路径真行号可抄，也让门禁有唯一依据可判「这句
是不是编的」。

  生产：来源阶段（默认工作流首阶段）产出确认 → 抽正文里的代码引用 → 逐条过
        `ledger/evidence.py` 的存在性 + 行号核验 → 与既有清单归并（`merge_facts`）
  存储：stage_states(需求, "code_facts", None) —— 全局共享槽，零新表
  内容：条目 `{id, system, path, line, symbol, tier, src, state, pinned, snippet}`
        无 Markdown 文档、**无确认面**（它是派生读侧产物，不是待人裁决的约定）
  消费：plan / design / build / review / test 提示词注入 `{code_facts}` 投影块（四层）
  失效：来源产出 + 绑定集 + 策略合成签名（水位线）；签名变了才重算；仓库索引失效
        与台账共用 `evidence.invalidate_bindings` 入口，避免出现两处缓存各清一半
  门禁：阶段级 `facts_mode`（off / consume / strict）——strict 才校正文引用是否
        落在清单或仓库里（P1 接确认门），默认 consume（只注入，不拦）

关键约定（修改本模块前必读）：

1. **清单不是真值源，仓库才是**。清单是「系统当场核过、可以整行照抄」的白名单，
   里面的都必须真；不在里面的**不代表不存在**（可能只是没被引用过）。因此判定
   永远是四态而非两态，且「核不到」要先回落去仓库现查一次，查得到就不算臆造。
2. **不受台账开关与多库判定影响**。单库需求是常态，杜撰引用在单库里同样发生；
   把 facts 挂在 `ledger_enabled` 或 `is_multi_codebase` 上，等于让绝大多数需求裸奔。
3. **编号 `F-<n>` 需求级递增、永不复用**（与台账 ID 的「拓扑派生」不同）：正文里
   已写下的 `[F-7]` 必须永远指向同一件事。引用串位比引用失效危险——失效会被门禁
   发现，串位不会。
4. **判假不抛异常**：仓库读不到、文件过大、索引超限都退化成「这条不进清单」，
   整体返回结构化结果。清单是辅助信息，它出故障不能把阶段运行与确认打挂。
"""

from .common import (
    FACTS_HEADING,
    FACTS_TAIL,
    FACTS_TAIL_ANCHOR,
    STATE_GONE,
    STATE_VERIFIED,
    TIER_CITABLE,
    TIER_CONTRACT,
    TIER_EXISTS,
    TIER_NEW,
    extract_new_decls,
    extract_refs,
    fact_key,
    facts_stamp_of,
    ref_token,
)
from .mixin import CodeFactsMixin
from .render import (
    fact_ref_ids,
    render_facts_projection,
    strip_facts_projection,
)
from .resolve import facts_from_entries, resolve_refs
from .service import CodeFactsService
from .store import (
    bindings_signature,
    content_signature,
    count_by_tier,
    empty_state,
    live_facts,
    merge_facts,
    normalize_fact,
)

__all__ = [
    # 编排入口
    "CodeFactsMixin", "CodeFactsService",
    # 口径常量
    "FACTS_HEADING", "FACTS_TAIL", "FACTS_TAIL_ANCHOR",
    "TIER_CITABLE", "TIER_EXISTS", "TIER_CONTRACT", "TIER_NEW",
    "STATE_VERIFIED", "STATE_GONE",
    # 纯函数（测试与 P1 判定复用）
    "extract_refs", "extract_new_decls", "fact_key", "ref_token",
    "resolve_refs", "facts_from_entries",
    "content_signature", "bindings_signature", "normalize_fact", "merge_facts",
    "live_facts", "count_by_tier", "empty_state",
    "render_facts_projection", "strip_facts_projection", "fact_ref_ids",
]
