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

from .client import AgentClient, AgentHttpError
from .config import NodeConfig, NodeConfigError
from .runner import pending_outbox, run_task, submit_result

logger = logging.getLogger("forge_agent")

_RETRY_SLEEP = 5.0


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


async def _run_one(cfg: NodeConfig, wait: int) -> bool:
    """心跳 → 认领 → 执行 → 提交。返回是否真的干了一件活。"""
    async with AgentClient(cfg.server, cfg.token, cfg.node_id) as client:
        try:
            await client.heartbeat(client.capabilities(cfg.repos))
        except Exception as e:
            # 心跳失败不阻断执行：可能只是服务端短暂抖动，任务仍然可以领
            logger.warning("心跳失败（继续尝试拉任务）: %s", e)

        await _resend_outbox(client)

        task = await client.claim(wait=wait)
        if not task:
            return False

        task_id = task.get("task_id") or ""
        logger.info("认领任务 %s type=%s stage=%s requirement=%s",
                    task_id, task.get("type"), task.get("stage"), task.get("requirement_id"))
        payload = await run_task(cfg, client, task)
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


async def _serve(cfg: NodeConfig, wait: int) -> int:
    logger.info("forge-agent 启动（%s）", cfg.describe())
    while True:
        try:
            did = await _run_one(cfg, wait)
        except AgentHttpError as e:
            if e.status in (401, 403):
                logger.error("节点鉴权失败（令牌被吊销？）：%s", e)
                return 1
            logger.warning("与服务的交互失败：%s", e)
            did = False
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("本轮异常（继续）：%s", e, exc_info=logging.getLogger().isEnabledFor(logging.DEBUG))
            did = False
        if not did:
            await asyncio.sleep(_RETRY_SLEEP)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="forge-agent",
                                 description="forge 本地执行节点（拉任务 → 执行 → 上报）")
    ap.add_argument("--config", help="节点配置文件路径（默认 ~/.forge/node.yaml）")
    ap.add_argument("--once", action="store_true", help="只跑一轮就退出")
    ap.add_argument("--task", help="只执行指定任务 id（需已被本节点认领）")
    ap.add_argument("--resend", action="store_true", help="只重传 outbox 中未送达的结果")
    ap.add_argument("--wait", type=int, default=None, help="拉任务的最长等待秒数（覆盖配置）")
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
