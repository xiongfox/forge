#!/usr/bin/env bash
# forge 一键停止脚本（start.sh 的反向操作）
#
# 停止对象（顺序与 start.sh 的启动顺序相反）：
#   agent    本地执行节点 python -m forge_agent.__main__（含它拉起的执行器子进程）
#   web      前端 Vite 开发服务器（默认 :5173）
#   backend  forge 后端 run_forge.py（默认 :8011）
#   litellm  LiteLLM 代理 run_litellm.py（默认 :4000，--reload 模式下另有 worker 子进程）
#   db       SurrealDB surreal start（默认 :8001，数据目录 data/）
#
# 用法：
#   bash stop.sh                  # 停止全套
#   bash stop.sh agent backend    # 只停指定组件（可组合）
#   bash stop.sh status           # 只查看谁在跑，不改动任何进程
#   bash stop.sh --dry-run        # 只打印将要终止的 pid，不实际终止
#   bash stop.sh --force          # 跳过优雅等待，直接 SIGKILL（等价 STOP_TIMEOUT=0）
#   STOP_TIMEOUT=15 bash stop.sh  # 优雅等待秒数（默认 10，超时后才 SIGKILL）
#
# 端口覆盖：SURREAL_PORT（8001）/ LITELLM_PORT（4000）/ FORGE_PORT（8011）/ WEB_PORT（5173）
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi
# 故意不加 -e：某个组件停不掉不应中断其它组件的清理，最终以退出码统一交代。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SELF="$$"
SELF_PARENT="${PPID:-0}"

SURREAL_PORT="${SURREAL_PORT:-8001}"
LITELLM_PORT="${LITELLM_PORT:-4000}"
FORGE_PORT="${FORGE_PORT:-8011}"
WEB_PORT="${WEB_PORT:-5173}"
STOP_TIMEOUT="${STOP_TIMEOUT:-10}"
case "${STOP_TIMEOUT}" in ''|*[!0-9]*) STOP_TIMEOUT=10 ;; esac

# 停止顺序：执行节点 → 前端 → 后端 → 网关 → 数据库
ORDER="agent web backend litellm db"

usage() {
  awk 'NR==1{next} /^#/{sub(/^# ?/, ""); print; next} {exit}' "$0"
}

comp_label() {
  case "$1" in
    agent)   echo "执行节点 forge-agent" ;;
    web)     echo "前端 Vite (:${WEB_PORT})" ;;
    backend) echo "forge 后端 (:${FORGE_PORT})" ;;
    litellm) echo "LiteLLM 代理 (:${LITELLM_PORT})" ;;
    db)      echo "SurrealDB (:${SURREAL_PORT})" ;;
    *)       echo "$1" ;;
  esac
}

comp_port() {
  case "$1" in
    backend) echo "${FORGE_PORT}" ;;
    web)     echo "${WEB_PORT}" ;;
    litellm) echo "${LITELLM_PORT}" ;;
    db)      echo "${SURREAL_PORT}" ;;
    *)       echo "" ;;
  esac
}

# 每行一个 ERE（pgrep -f 匹配完整命令行）。前端必须带工程路径，
# 否则本机其它项目的 vite 会被一起杀掉。
comp_patterns() {
  case "$1" in
    agent)
      echo 'forge_agent\.__main__'
      echo 'forge_agent\.bootstrap_local'
      ;;
    backend) echo 'run_forge\.py' ;;
    web)     echo "${ROOT}/webui/node_modules/.*vite" ;;
    litellm) echo 'run_litellm\.py' ;;
    db)      echo 'surreal start' ;;
  esac
}

# 规范化组件别名
comp_canon() {
  case "$1" in
    agent|node|executor)           echo agent ;;
    web|frontend|ui|vite)          echo web ;;
    backend|back|api|server)       echo backend ;;
    litellm|llm|gateway|proxy)     echo litellm ;;
    db|surrealdb|surreal)          echo db ;;
    *)                             echo "" ;;
  esac
}

# 只取「监听」该端口的进程：lsof -t 默认会把「连向」该端口的客户端进程也带出来，
# 直接 kill 会误杀（例如正连着 8011 的 curl / 浏览器标签）。
_port_pids() {
  lsof -nP -ti "tcp:$1" -sTCP:LISTEN 2>/dev/null || true
}

_short_cmd() {
  local _c _exe _cwd
  _c="$(ps -p "$1" -o command= 2>/dev/null || true)"
  if [ -z "${_c}" ]; then
    # 本机部分环境禁用 ps（Sandbox/Security Center 报 operation not permitted），
    # 退回 lsof 取可执行路径 + 工作目录，保证「杀的是谁」始终可读。
    _exe="$(lsof -a -p "$1" -d txt -Fn 2>/dev/null | sed -n 's/^n//p' | head -1)"
    _cwd="$(lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -1)"
    _c="${_exe##*/}"
    [ -n "${_cwd}" ] && _c="${_c} (cwd ${_cwd})"
  fi
  printf '%s' "${_c:0:120}"
}

# 打印「pid + 命令行」，命令行取不到时只打 pid（不留悬空空格）
_emit_pid() {
  local _pid="$1" _cmd
  _cmd="$(_short_cmd "${_pid}")"
  if [ -n "${_cmd}" ]; then
    printf '        - %s  %s\n' "${_pid}" "${_cmd}"
  else
    printf '        - %s\n' "${_pid}"
  fi
}

_alive() {
  kill -0 "$1" 2>/dev/null
}

# 递归列出子孙进程。必须做的三件事都靠它兜住：
#   1) forge_agent 用 start_new_session=True 拉起执行器（CLI 会再 fork bash/git），
#      只杀父进程会让孙进程继续写工作区；
#   2) LiteLLM --reload 是 uvicorn supervisor 模式，父进程被杀后 worker 仍占着 :4000；
#   3) Vite 会派生 esbuild。
_descendants() {
  local _parent _kid _kids
  for _parent in "$@"; do
    _kids="$(pgrep -P "${_parent}" 2>/dev/null || true)"
    for _kid in ${_kids}; do
      printf '%s\n' "${_kid}"
      _descendants "${_kid}"
    done
  done
}

# 命令行里带组件名、但其实不是该组件的进程（编辑器 / 日志查看 / 搜索）一律跳过。
_skip_cmd() {
  local _cmd="$1" _base
  _base="${_cmd%% *}"
  _base="${_base##*/}"
  case "${_base}" in
    grep|egrep|fgrep|pgrep|pkill|rg|sed|awk|less|more|tail|head|cat|vim|vi|nvim|bat|code|watch)
      return 0 ;;
  esac
  case "${_cmd}" in
    *stop.sh*) return 0 ;;
  esac
  return 1
}

# 输出某组件的 pid 列表：端口监听者 ∪ 命令行匹配者，展开子孙且子孙排在父进程之前。
_collect() {
  local _name="$1" _port _pat _line _pid _cmd _raw _roots _out _seen _d
  _raw=""
  _port="$(comp_port "${_name}")"
  if [ -n "${_port}" ]; then
    for _pid in $(_port_pids "${_port}"); do
      _raw="${_raw}${_pid}"$'\n'
    done
  fi
  while IFS= read -r _pat; do
    [ -z "${_pat}" ] && continue
    while IFS= read -r _line; do
      [ -z "${_line}" ] && continue
      _pid="${_line%% *}"
      _cmd="${_line#* }"
      case "${_pid}" in ''|*[!0-9]*) continue ;; esac
      _skip_cmd "${_cmd}" && continue
      [ "${_pid}" = "${SELF}" ] && continue
      [ "${_pid}" = "${SELF_PARENT}" ] && continue
      _raw="${_raw}${_pid}"$'\n'
    done <<< "$(pgrep -fl "${_pat}" 2>/dev/null || true)"
  done <<< "$(comp_patterns "${_name}")"

  _roots=""
  for _pid in ${_raw}; do
    case " ${_roots} " in *" ${_pid} "*) ;; *) _roots="${_roots} ${_pid}" ;; esac
  done
  _out=""
  for _pid in ${_roots}; do
    for _d in $(_descendants "${_pid}"); do
      _out="${_out}${_d}"$'\n'
    done
    _out="${_out}${_pid}"$'\n'
  done
  _seen=""
  for _pid in ${_out}; do
    case " ${_seen} " in *" ${_pid} "*) continue ;; esac
    _seen="${_seen} ${_pid}"
    printf '%s\n' "${_pid}"
  done
}

_targets() {
  if [ -z "${TARGETS:-}" ]; then echo "${ORDER}"; return; fi
  echo "${TARGETS}"
}

status_mode() {
  local _c _label _port _pids _pid _state
  echo "==> forge 进程状态（${ROOT}）"
  for _c in $( _targets ); do
    _label="$(comp_label "${_c}")"
    _port="$(comp_port "${_c}")"
    _pids="$(_collect "${_c}" | tr '\n' ' ')"
    if [ -z "$(echo ${_pids})" ]; then
      echo "    ${_label}：未运行"
      continue
    fi
    _state="运行中"
    if [ -n "${_port}" ]; then
      if [ -z "$(_port_pids "${_port}" | tr -d '[:space:]')" ]; then
        _state="运行中（端口 ${_port} 未监听）"
      else
        _state="运行中（监听 :${_port}）"
      fi
    fi
    echo "    ${_label}：${_state}"
    for _pid in ${_pids}; do
      _emit_pid "${_pid}"
    done
  done
}

main() {
  local _c _label _pids _pid _survivors _waited _fail _port _holder _cmd
  local TERMED="" DRY="${DRY:-0}" _mode="${MODE:-stop}"

  if [ "${_mode}" = "status" ]; then
    status_mode
    return 0
  fi

  echo "==> 停止 forge（${ROOT}）"
  if [ "${DRY}" = "1" ]; then
    echo "    模式：dry-run（只列出，不终止）"
  fi

  # 1) 依序发 SIGTERM（子孙先收到）
  for _c in $( _targets ); do
    _label="$(comp_label "${_c}")"
    _pids="$(_collect "${_c}" | tr '\n' ' ' | sed 's/  */ /g; s/^ //; s/ $//')"
    if [ -z "${_pids}" ]; then
      echo "    ${_label}：未在运行，跳过"
      continue
    fi
    echo "    ${_label}：TERM ${_pids}"
    for _pid in ${_pids}; do
      _emit_pid "${_pid}"
    done
    if [ "${DRY}" = "1" ]; then
      continue
    fi
    for _pid in ${_pids}; do
      kill -TERM "${_pid}" 2>/dev/null || true
    done
    TERMED="${TERMED} ${_pids}"
  done

  if [ "${DRY}" = "1" ]; then
    echo "==> dry-run 结束，未终止任何进程。"
    return 0
  fi

  if [ -z "$(echo ${TERMED:-})" ]; then
    echo "==> 没有需要停止的进程。"
    return 0
  fi

  # 2) 等优雅退出
  echo "==> 等待优雅退出（最多 ${STOP_TIMEOUT}s）"
  _waited=0
  while [ "${_waited}" -lt "$((STOP_TIMEOUT * 2))" ]; do
    _survivors=""
    for _pid in ${TERMED}; do
      if _alive "${_pid}"; then _survivors="${_survivors} ${_pid}"; fi
    done
    [ -z "${_survivors}" ] && break
    sleep 0.5
    _waited=$((_waited + 1))
  done

  # 3) 仍存活则 SIGKILL（LiteLLM supervisor 的 worker、忽略 TERM 的执行器会走到这里）
  if [ -n "${_survivors:-}" ]; then
    echo "==> 兜底 SIGKILL：${_survivors# }"
    for _pid in ${_survivors}; do
      kill -KILL "${_pid}" 2>/dev/null || true
    done
    sleep 1
  fi

  # 4) 校验端口是否真正释放（僵尸/孤儿进程最容易卡在这里）
  _fail=""
  for _c in $( _targets ); do
    _port="$(comp_port "${_c}")"
    [ -z "${_port}" ] && continue
    for _ in $(seq 1 10); do
      [ -z "$(_port_pids "${_port}" | tr -d '[:space:]')" ] && break
      sleep 0.5
    done
    _holder="$(_port_pids "${_port}" | tr '\n' ' ')"
    if [ -n "$(echo ${_holder})" ]; then
      _fail="${_fail}${_port} "
      for _pid in ${_holder}; do
        _cmd="$(_short_cmd "${_pid}")"
        echo "    ⚠️ 端口 ${_port} 仍被占用：pid ${_pid}  ${_cmd}" >&2
      done
    fi
  done

  if [ -n "${_fail}" ]; then
    echo "==> 停止未完成：端口 ${_fail}仍被占用，请手工处理后再重试。" >&2
    return 1
  fi

  echo "==> 已全部停止。"
  echo "    重启：bash ${ROOT}/start.sh"
  return 0
}

# ---- 参数解析 ----
MODE="stop"
DRY=0
TARGETS=""
for _arg in "$@"; do
  case "${_arg}" in
    -h|--help|help)   usage; exit 0 ;;
    status|--status)  MODE="status" ;;
    -n|--dry-run)     DRY=1 ;;
    -f|--force)       STOP_TIMEOUT=0 ;;
    all)              TARGETS="" ;;
    *)
      _canon="$(comp_canon "${_arg}")"
      if [ -z "${_canon}" ]; then
        echo "❌ 未知参数：${_arg}" >&2
        echo "   可用组件：agent | web | backend | litellm | db | all ；或 status / --dry-run / --force" >&2
        exit 2
      fi
      TARGETS="${TARGETS} ${_canon}"
      ;;
  esac
done

main
exit $?
