// 健康探针与门禁结论上报（由 api.ts 机械拆分而来，方法体零改写）。

import { jget } from "./http";
import type {
  GateResults,
} from "./types";

export const healthApi = {
  /** 部署角色探针：/health 在鉴权白名单里，登录前也能读（见 lib/plane.tsx）。 */
  getHealth: () => jget("/health").then((d) => d as { status: string; role?: string }),
  /** 节点上报的门禁结论（三态：有结论 passed / 有阻塞 / 无记录=未验证）。 */
  getGateResults: (requirementId: string) =>
    jget(`/api/agent/gate-results?requirement_id=${encodeURIComponent(requirementId)}`)
      .then((d) => d as GateResults),
};
