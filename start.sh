#!/usr/bin/env bash
# forge 一键启动脚本
#   - 启动 SurrealDB（数据目录 data/，DB 文件落在 data/surreal）
#   - 启动 LiteLLM 代理（统一 LLM 网关，默认 127.0.0.1:4000）
#   - 启动 forge 后端（默认 :8011）
#   - 启动前端工程（Vite 开发服务器，默认 :5173）
# 用法：  bash start.sh   或   ./start.sh
# 可用环境变量覆盖：LITELLM_PORT（默认 4000）/ LITELLM_HOST（默认 127.0.0.1）/ FORGE_PORT（默认 8011）
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${ROOT}/data"
mkdir -p "${DATA_DIR}"

# 加载本地环境变量（.env 含 FORGE_LLM_KEY 等密钥，已被 .gitignore 排除）。
# set -a 使 source 的变量自动 export，供 run_forge.py / run_litellm.py 继承。
if [ -f "${ROOT}/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "${ROOT}/.env"
  set +a
else
  echo "⚠️ 未找到 ${ROOT}/.env（密钥配置文件）——LLM 网关与供应商鉴权将不可用。"
  echo "   请复制配置模板并填入密钥：cp config/providers.yaml config/providers.yaml.bak 2>/dev/null; 参考 README「密钥配置」。"
fi

LITELLM_PORT="${LITELLM_PORT:-4000}"
LITELLM_HOST="${LITELLM_HOST:-127.0.0.1}"

# 解析 npm：优先 nvm（读取 webui/.nvmrc 切到对应 Node 版本），否则用本机隔离的 managed node。
# 关键：本机 managed node 在 PATH 最前，而 nvm use 仅把版本目录「追加」到 PATH 末尾，
# 直接 `npm` 仍会命中 managed node。故用 `nvm which` 取绝对路径赋值，绕开 PATH 顺序。
if [ -s "$HOME/.nvm/nvm.sh" ]; then
  export NVM_DIR="$HOME/.nvm"
  . "$NVM_DIR/nvm.sh"
  NVM_VER="$(cat "${ROOT}/webui/.nvmrc" 2>/dev/null | tr -d '[:space:]')"
  NVM_VER="${NVM_VER:-22}"
  if nvm use "${NVM_VER}" >/dev/null 2>&1; then
    NVM_BIN="$(dirname "$(nvm which "${NVM_VER}" 2>/dev/null)")"
    NPM="${NVM_BIN}/npm"
  else
    NPM="npm"
  fi
else
  NPM="$(command -v npm 2>/dev/null || echo npm)"
fi
NODE_BIN="$(dirname "${NPM}")"

# 0) 启动前先停掉同机已有的 forge 全套进程（与文末 stop 命令一致）。
#    关键：kill(SIGTERM) 是异步的，旧代理可能还没释放 4000 端口就立刻 start.sh，
#    新代理绑定失败、旧代理继续答 403 的竞态。杀完等待所有端口真正释放再启动。
# 存储引擎：默认 file://（兼容既有 rocksdb 数据）。新部署建议 surrealkv://——
#   SurrealDB 已把 file:// 标记 deprecated，且 rocksdb 每次启动要轮转 LOG 文件
#   （LOG → LOG.old.<ts>）。在 macOS 上，若数据目录里的文件带 com.apple.provenance
#   扩展属性，该轮转会返回 EPERM，表现为「首次能起、之后每次启动都 Operation not permitted」。
#   surrealkv 没有 LOG 轮转，可反复重启。
SURREAL_STORE="${SURREAL_STORE:-file://surreal}"

stop_all() {
  echo "==> 停止已有 forge 进程（若运行中）"
  # pgrep 无匹配时 kill 收空参会报错，故统一 ||true；多模式依次 kill。
  # 'surreal start' 不绑定引擎：file:// / surrealkv:// 起的实例都要能停掉。
  # forge-agent 必须在后端之前停：否则它会在后端已关时继续长轮询、刷错误日志
  for _pat in 'forge_agent.__main__' 'surreal start' 'run_litellm.py' 'run_forge.py' 'vite'; do
    _pids="$(pgrep -f "${_pat}" 2>/dev/null || true)"
    [ -n "${_pids}" ] && kill ${_pids} 2>/dev/null || true
  done
  for _p in 8001 4000 8011 5173; do
    for _ in $(seq 1 20); do
      [ -z "$(lsof -ti tcp:${_p} 2>/dev/null || true)" ] && break
      sleep 0.5
    done
  done
}
stop_all

# 1) 进入 data 目录并启动 SurrealDB（后台运行，日志写入 data/surreal.log）
# P3-1：凭据从环境变量读取，缺省回落 root/root（仅绑 127.0.0.1 风险可控）；
#       导出后供后端 run_forge 继承，与 stage_store.py 保持一致。生产/共享环境务必覆盖为强口令。
SURREAL_USER="${SURREAL_USER:-root}"
SURREAL_PASS="${SURREAL_PASS:-root}"
export SURREAL_USER SURREAL_PASS
echo "==> 启动 SurrealDB（127.0.0.1:8001，数据目录 ${DATA_DIR}/surreal）"
(
  cd "${DATA_DIR}"
  surreal start "${SURREAL_STORE}" -A --user "${SURREAL_USER}" --pass "${SURREAL_PASS}" --bind 127.0.0.1:8001 \
    > "${DATA_DIR}/surreal.log" 2>&1 &
)

# 2) 启动 LiteLLM 代理（统一 LLM 网关：自研路径的 OpenAI 协议 + 执行器路径的
#    Anthropic 协议都经此汇聚，再按 config/litellm_config.yaml 路由到真实后端）
# 就绪探测用带 master key 的 /v1/models（判 HTTP 200）：免 key 访问会走 db 异常处理、
# 在未装 prisma 时返回 500，不能作为就绪依据。
# 为什么不用 /health：它会逐个上游（LAN 网关 / ollama …）做真实健康检查，单次耗时随
# 上游数量与超时累积，远超探测窗口，必然超时 → 每次启动都误报「未就绪」。/v1/models
# 只读路由表、不探上游，是本进程「已能正常应答带鉴权请求」的充分且轻量判据。
# 密钥来源（P0-2 起）：环境变量 FORGE_LLM_KEY（.env 提供），不再从 yaml grep 字面量。
LITELLM_KEY="${FORGE_LLM_KEY:-}"
litellm_health() {
  if [ -z "${LITELLM_KEY}" ]; then echo "no-key"; return; fi
  curl -s -o /dev/null -m 5 -w '%{http_code}' --noproxy '*' \
    -H "Authorization: Bearer ${LITELLM_KEY}" \
    "http://127.0.0.1:${LITELLM_PORT}/v1/models" 2>/dev/null || true
}
echo "==> 启动 LiteLLM 代理（${LITELLM_HOST}:${LITELLM_PORT}，统一 LLM 出口）"
if [ "$(litellm_health)" = "200" ]; then
  # 幂等：重复执行 start.sh 不会双开抢端口
  echo "    :${LITELLM_PORT} 已在运行，跳过启动"
elif [ -z "${LITELLM_KEY}" ]; then
  echo "    ⚠️ 未配置 FORGE_LLM_KEY（.env），跳过代理启动（LLM 相关功能不可用，UI/数据仍可用）"
elif ! "${ROOT}/.venv/bin/python" -c "import litellm" >/dev/null 2>&1; then
  echo "    ⚠️ .venv 未安装 litellm，跳过代理启动（LLM 相关功能不可用，UI/数据仍可用）"
  echo "    安装命令：${ROOT}/.venv/bin/pip install 'litellm[proxy]'"
else
  # run_litellm.py 从环境变量读密钥，并把 config/litellm_config.yaml 中的
  # ${FORGE_LLM_KEY} 占位符物化为运行时配置（.tmp/，gitignored）
  # （勿在脚本里重复写密钥字面量）
  # FORGE_LITELLM_CLEAR_LOCAL_PROXY=1：清除指向 127.0.0.1/localhost 的伪代理，
  # 避免后台进程的 litellm httpx 客户端把发往上游局域网网关（<UPSTREAM_GATEWAY_HOST>:4000）的请求
  # 劫持到不存在的本地代理端口而 403/connection refused。仅清 localhost 代理，误伤企业代理。
  # LITELLM_LOCAL_MODEL_COST_MAP=True：跳过启动时从 raw.githubusercontent.com 拉
  # 「模型价格表」的网络请求。该请求在无外网 / GitHub 不可达的机器上会做 3 次带超时的
  # 重试（实测每次 handshake timeout 数十秒），把代理就绪时间拖到 1~2 分钟——这正是
  # 启动日志里「⚠️ LiteLLM 未就绪」的真正成因（不是探测接口的问题）。置 true 后直接用
  # 包内本地备份，启动提速到秒级；代价只是成本表可能略旧（本项目仅用于成本估算）。
  FORGE_LITELLM_CLEAR_LOCAL_PROXY=1 LITELLM_LOCAL_MODEL_COST_MAP=True \
  "${ROOT}/.venv/bin/python" "${ROOT}/run_litellm.py" \
    --config "${ROOT}/config/litellm_config.yaml" \
    --port "${LITELLM_PORT}" --host "${LITELLM_HOST}" \
    > "${ROOT}/litellm.log" 2>&1 &
  # 就绪探测（最多 ~30s）：不阻断后续组件（forge 调用时才连代理，此处只做状态提示）
  for _ in $(seq 1 60); do
    [ "$(litellm_health)" = "200" ] && break
    sleep 0.5
  done
  if [ "$(litellm_health)" = "200" ]; then
    echo "    LiteLLM 就绪：http://127.0.0.1:${LITELLM_PORT}（日志 ${ROOT}/litellm.log）"
  else
    echo "    ⚠️ LiteLLM 未就绪，请查看日志：${ROOT}/litellm.log"
  fi
fi

# 3) 启动 forge 后端（后台运行，日志写入 forge.log）
# 关键：必须让本地 SurrealDB（ws://127.0.0.1:8001）直连、不走 HTTP 代理，
# 否则 websockets 库会经 ${HTTP_PROXY} 连接 127.0.0.1 被拒（503）。
# 同时保留代理供外网 / 上游 LLM 调用（deepseek 等远程地址仍走代理）。
echo "==> 启动 forge 后端（默认 :8011，本地 DB 直连）"
cd "${ROOT}"
no_proxy="127.0.0.1,localhost" NO_PROXY="127.0.0.1,localhost" \
FORGE_PORT=8011 "${ROOT}/.venv/bin/python" run_forge.py \
  > "${ROOT}/forge.log" 2>&1 &

# 4) 启动前端工程（Vite 开发服务器，后台运行，日志写入 webui.log）
echo "==> 启动前端工程（Vite 开发服务器，默认 :5173，Node $("${NODE_BIN}/node" -v 2>/dev/null || echo 'n/a')）"
cd "${ROOT}/webui"
"${NPM}" run dev > "${ROOT}/webui.log" 2>&1 &

# 5) 本地执行节点自举 + 常驻（前端已全量走任务通道，必须有节点在拉任务，
#    否则点「运行」只会把任务留在 pending、界面毫无动静）。
# bootstrap_local 幂等：已有有效 node.yaml 就复用，不重复登记（重登会让旧令牌失效）。
# 自举失败不能让 start.sh 在 set -e 下静默退出——必须显眼告警，否则又是「点了没反应」。
echo "==> 自举并拉起本地执行节点（forge-agent）"
cd "${ROOT}"
if "${ROOT}/.venv/bin/python" -m forge_agent.bootstrap_local >> "${ROOT}/agent.log" 2>&1; then
  # 节点连本地 8011 同样不能走 HTTP 代理（同后端直连口径）。
  no_proxy="127.0.0.1,localhost" NO_PROXY="127.0.0.1,localhost" \
    "${ROOT}/.venv/bin/python" -m forge_agent.__main__ >> "${ROOT}/agent.log" 2>&1 &
  echo "    ✅ 本地执行节点已拉起，日志：${ROOT}/agent.log"
else
  echo "    ⚠ 本地执行节点自举失败 —— 点「运行」的任务会停在 pending，详见 ${ROOT}/agent.log" >&2
fi

echo "==> 启动完成。"
echo "    SurrealDB 日志  ：${DATA_DIR}/surreal.log"
echo "    LiteLLM 日志   ：${ROOT}/litellm.log"
echo "    forge 后端日志  ：${ROOT}/forge.log"
echo "    前端工程日志    ：${ROOT}/webui.log"
echo "    执行节点日志    ：${ROOT}/agent.log"
echo "    前端访问地址    ：http://127.0.0.1:5173/"
echo "    LiteLLM 网关    ：http://127.0.0.1:${LITELLM_PORT}/"
echo "    停止：kill \$(pgrep -f 'surreal start') \$(pgrep -f run_litellm.py) \$(pgrep -f run_forge.py) \$(pgrep -f 'forge_agent.__main__') \$(pgrep -f 'vite')"
