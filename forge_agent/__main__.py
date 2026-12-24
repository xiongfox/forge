"""forge-agent 命令行入口。

    forge-agent                 # 常驻：心跳 → 拉任务 → 执行 → 上报，循环
    forge-agent --once          # 跑一轮就退出（排障 / cron）
    forge-agent --task <id>     # 只跑指定任务（该任务须已被本节点认领）
    forge-agent --resend        # 只重传 outbox 里未送达的结果，不领新任务
    forge-agent -v              # 打开 debug 日志（看得到每批事件的上报）

退出码：0 正常；1 配置 / 参数错误；2 存在未送达结果（便于脚本判定）。
"""

import argparse
import asyncio
import logging
import sys
from typing import Optional

from .client import AgentClient, AgentHttpError
from .config import NodeConfig, NodeConfigError
from .runner import pending_outbox, run_task, submit_result

logger = logging.getLogger("forge_agent")

_RETRY_SLEEP = 5.0
# outbox 补发周期。并发多路 worker 时**不能**每轮各自补发：同一份 outbox 文件会被
# 重复上传（服务端幂等接受，但白白放大请求量），故收拢成一条后台循环。
_RESEND_INTERVAL = 30.0
# 运行期心跳看守周期：执行阶段节点不再「认领循环」里，此前整段运行没有任何心跳——
# 租约 1800s 内能跑完是侥幸，跑不完就被判 interrupted；取消信号也送不到。
# 看守循环每 20s 心跳一次（续租）并检查服务端下行取消清单。
_RUN_HEARTBEAT_INTERVAL = 20.0


class _FatalNodeError(RuntimeError):
    """节点级致命错误（令牌被吊销 / 节点被删）：整机停，不是「这一轮失败继续」。"""


async def _run_heartbeat_watch(cfg: NodeConfig, client: AgentClient,
                               running: "asyncio.Task", task_id: str,
                               active_tasks: set) -> None:
    """执行期心跳 + 反向取消看守。

    ① 续租：运行期间没有心跳，租约到期会被服务端判失联（interrupted）；
       心跳上报 `active_task_ids`（本进程真正在跑的任务），避免节点重启后
       服务端继续替死掉的协程续租；
    ② 取消：心跳响应带 cancelled_tasks（服务端已作废且未回执的任务）——命中当前
       任务就回执并 cancel 本地执行（LLM 子进程随 asyncio 取消链终止），
       结果不再落库（服务端已用占位 execution_id 走幂等丢弃）。
    """
    while True:
        await asyncio.sleep(_RUN_HEARTBEAT_INTERVAL)
        try:
            resp = await client.heartbeat(client.capabilities(cfg.repos),
                                          sorted(active_tasks))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 心跳失败不中断执行
            logger.warning("运行期心跳失败（继续）: %s", e)
            continue
        cancelled = {str(t.get("task_id") or "") for t in (resp.get("cancelled_tasks") or [])}
        if task_id and task_id in cancelled:
            logger.warning("收到服务端取消信号，终止本地执行：%s", task_id)
            try:
                await client.cancel_ack(task_id)
            except Exception as e:  # noqa: BLE001 - 回执失败不影响本地终止
                logger.warning("取消回执失败（服务端会随心跳重发）: %s", e)
            running.cancel()
            return


async def _resend_outbox(client: AgentClient) -> int:
    """重传未送达的结果。返回剩余条数。

    为什么单独做：结果上传失败时本地已落盘，若不主动重传，产出入库要等用户重跑，
    而「重跑」会覆盖掉那次成功的执行记录——等于把做过的工作白扔。
    """
    import json

    left = 0
    for path in pending_outbox():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            task_id = str(data.get("task_id") or "")
            payload = data.get("payload") or {}
            await submit_result(client, task_id, payload)
            logger.info("outbox 补发成功：%s", path.name)
        except FileNotFoundError:
            continue
        except Exception as e:
            left += 1
            logger.warning("outbox 补发失败（保留待重试）：%s（%s）", path.name, e)
    return left


async def _resend_loop(cfg: NodeConfig) -> None:
    """周期性重传 outbox 里未送达的结果（唯一补发入口，见 _RESEND_INTERVAL）。"""
    while True:
        try:
            async with AgentClient(cfg.server, cfg.token, cfg.node_id) as client:
                left = await _resend_outbox(client)
            if left:
                logger.warning("outbox 仍有 %d 条未送达，%ds 后重试", left, int(_RESEND_INTERVAL))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 补发失败不该打断执行
            logger.warning("outbox 补发失败（继续）：%s", e)
        await asyncio.sleep(_RESEND_INTERVAL)


async def _run_one(cfg: NodeConfig, wait: int, *, resend: bool = True,
                   active_tasks: Optional[set] = None) -> bool:
    """心跳 → 认领 → 执行 → 提交。返回是否真的干了一件活。

    `resend=False` 供并发 worker 使用：补发由 `_resend_loop` 独占，
    否则 N 路 worker 会同时对同一批 outbox 文件发起上传。
    `active_tasks` 是本进程共享的「真正在跑」任务集合，所有心跳据此上报。
    """
    active = active_tasks if active_tasks is not None else set()
    async with AgentClient(cfg.server, cfg.token, cfg.node_id) as client:
        try:
            await client.heartbeat(client.capabilities(cfg.repos), sorted(active))
        except Exception as e:
            # 心跳失败不阻断执行：可能只是服务端短暂抖动，任务仍然可以领
            logger.warning("心跳失败（继续尝试拉任务）: %s", e)

        if resend:
            await _resend_outbox(client)

        task = await client.claim(wait=wait)
        if not task:
            return False

        task_id = task.get("task_id") or ""
        active.add(task_id)
        try:
            logger.info("认领任务 %s type=%s stage=%s requirement=%s",
                        task_id, task.get("type"), task.get("stage"), task.get("requirement_id"))
            # 执行 + 运行期心跳看守：run_task 放进独立 Task，看守循环负责续租与
            # 反向取消（收到取消信号 → cancel 本地执行）。
            run_t = asyncio.create_task(run_task(cfg, client, task))
            hb_t = asyncio.create_task(
                _run_heartbeat_watch(cfg, client, run_t, task_id, active))
            try:
                payload = await run_t
            except asyncio.CancelledError:
                # 取消路径：服务端在 cancel 时已把任务置终态（占位 execution_id），
                # 本地结果不再提交；worker 继续下一轮，不做整机退出。
                logger.warning("任务 %s 已被取消，本地执行终止（结果不落库）", task_id)
                return True
            finally:
                hb_t.cancel()
                try:
                    await hb_t
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            logger.info("任务 %s 执行结束：outcome=%s（写回 %s）",
                        task_id, payload.get("outcome"),
                        {k: v for k, v in (payload.get("writes") or {}).items() if v})

            try:
                out = await submit_result(client, task_id, payload)
                logger.info("结果已提交：%s", out)
            except Exception as e:
                # 结果已在 outbox 落盘：这里不是「执行失败」，是「还没送到」
                logger.error("结果上传失败，已落盘待重传（不代表执行失败）：%s", e)
            return True
        finally:
            # 结果提交完成（或本地取消/异常）后才从活跃清单移除：提交期间仍须续租
            active.discard(task_id)


async def _run_task_by_id(cfg: NodeConfig, task_id: str) -> int:
    async with AgentClient(cfg.server, cfg.token, cfg.node_id) as client:
        # 取快照即校验租约归属：任务没被本节点认领时服务端会 409
        task = {"task_id": task_id}
        try:
            snapshot = await client.snapshot(task_id)
            task.update({
                "type": snapshot.get("type") or "stage_run",
                "requirement_id": snapshot.get("requirement_id"),
                "stage": snapshot.get("stage") or "",
                "codebase_id": snapshot.get("codebase_id") or "",
                "attempt_no": snapshot.get("execution_id"),
                "params": snapshot.get("params") or {},
            })
        except AgentHttpError as e:
            logger.error("取快照失败：%s", e)
            return 1
        payload = await run_task(cfg, client, task, snapshot=snapshot)
        await submit_result(client, task_id, payload)
        return 0


async def _worker(cfg: NodeConfig, wait: int, idx: int, active_tasks: set) -> None:
    """一路「认领 → 执行 → 提交」循环。多路并发 = 阶段级并行在本机真正落地。

    单循环时 `await run_task` 会把整段执行占住，第二个任务只能等第一个跑完——
    控制面放开「阶段级锁」之后，瓶颈就只剩这里。
    """
    while True:
        try:
            did = await _run_one(cfg, wait, resend=False, active_tasks=active_tasks)
        except AgentHttpError as e:
            if e.status in (401, 403):
                logger.error("节点鉴权失败（令牌被吊销？）：%s", e)
                raise _FatalNodeError(str(e))
            logger.warning("与服务的交互失败（worker %d）：%s", idx, e)
            did = False
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 单轮异常不应拖垮节点
            logger.error("本轮异常（继续，worker %d）：%s", idx, e,
                         exc_info=logging.getLogger().isEnabledFor(logging.DEBUG))
            did = False
        if not did:
            # 空闲才退避；有活就立刻进入下一轮（长轮询本身已经在等了）
            await asyncio.sleep(_RETRY_SLEEP)


async def _serve(cfg: NodeConfig, wait: int) -> int:
    n = max(1, int(getattr(cfg, "max_parallel", 1) or 1))
    logger.info("forge-agent 启动（%s，并发 %d）", cfg.describe(), n)
    active_tasks: set = set()
    # 启动即报空清单：上一轮进程留下的 running 任务与需求锁当场收敛，
    # 不必等心跳/租约超时（进程退出即 interrupted，不假装能续跑）。
    try:
        async with AgentClient(cfg.server, cfg.token, cfg.node_id) as client:
            await client.heartbeat(client.capabilities(cfg.repos), [])
            logger.info("启动心跳已收敛本节点遗留任务（活跃任务 0 条）")
    except Exception as e:  # noqa: BLE001 - 服务端短暂抖动不阻断节点启动
        logger.warning("启动心跳失败（后续心跳继续尝试收敛）: %s", e)
    try:
        await asyncio.gather(
            _resend_loop(cfg),
            *(_worker(cfg, wait, i, active_tasks) for i in range(n)),
        )
    except _FatalNodeError:
        return 1
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="forge-agent",
                                 description="forge 本地执行节点（拉任务 → 执行 → 上报）")
    ap.add_argument("--config", help="节点配置文件路径（默认 ~/.forge/node.yaml）")
    ap.add_argument("--once", action="store_true", help="只跑一轮就退出")
    ap.add_argument("--task", help="只执行指定任务 id（需已被本节点认领）")
    ap.add_argument("--resend", action="store_true", help="只重传 outbox 中未送达的结果")
    ap.add_argument("--wait", type=int, default=None, help="拉任务的最长等待秒数（覆盖配置）")
    ap.add_argument("--max-parallel", type=int, default=None,
                    help="同时执行的任务数（覆盖配置 max_parallel；阶段级并行靠它）")
    ap.add_argument("-v", "--verbose", action="store_true", help="debug 日志")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    try:
        cfg = NodeConfig.load(args.config)
    except NodeConfigError as e:
        logger.error("%s", e)
        return 1

    wait = args.wait if args.wait is not None else cfg.poll_wait
    if args.max_parallel is not None:
        cfg.max_parallel = max(1, args.max_parallel)

    # 执行护栏可见性：节点跑的是 LLM 驱动的 CLI（可写文件 / 起进程），资源限额
    # 关着等于裸奔。本地单人开发可以关，但必须让运维在启动日志里看见这件事。
    try:
        from forge.executor_guard import guard_enabled
        if not guard_enabled():
            logger.warning(
                "⚠️ FORGE_EXEC_GUARD 未开启：执行器子进程无 CPU / 内存 / 输出限额。"
                "多机 / 多人部署请设 FORGE_EXEC_GUARD=1（必要时再开 FORGE_EXEC_SANDBOX=1 沙箱）。")
    except Exception:
        pass

    if args.resend:
        async def _only_resend():
            async with AgentClient(cfg.server, cfg.token, cfg.node_id) as client:
                return await _resend_outbox(client)
        left = asyncio.run(_only_resend())
        logger.info("剩余未送达 %d 条", left)
        return 0 if left == 0 else 2

    if args.task:
        return asyncio.run(_run_task_by_id(cfg, args.task))

    if args.once:
        async def _once():
            did = await _run_one(cfg, wait)
            return 0 if did else 0
        return asyncio.run(_once())

    try:
        return asyncio.run(_serve(cfg, wait))
    except KeyboardInterrupt:
        logger.info("收到中断，退出")
        return 0


if __name__ == "__main__":
    sys.exit(main())
