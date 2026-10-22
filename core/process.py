"""异步管理一次性渲染进程（Python ≥3.12）。"""

import asyncio
import json
import subprocess
import sys
from asyncio.subprocess import Process
from collections.abc import Awaitable
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path

from .worker import RenderTask

WORKER_PATH = Path(__file__).with_name("worker.py")
TERMINATE_GRACE = 0.5


async def finish_cleanup[T](awaitable: Awaitable[T]) -> T:
    """重复取消也必须先完成回收，再传播取消。"""
    cleanup = asyncio.ensure_future(awaitable)
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    result = cleanup.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _reap_process(
    startup: asyncio.Task[Process],
    communication: asyncio.Task[tuple[bytes, bytes]] | None,
) -> None:
    try:
        process = await startup
    except Exception:
        # 启动失败时没有进程需要回收，原异常由调用方处理。
        return

    if communication is None:
        communication = asyncio.create_task(process.communicate())

    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            async with asyncio.timeout(TERMINATE_GRACE):
                await process.wait()
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    else:
        await process.wait()

    # communicate 持续读取管道，避免取消后丢弃读任务或留下句柄。
    await asyncio.gather(communication, return_exceptions=True)


async def run_render_process(task: RenderTask, timeout: float) -> list[str]:
    """超时涵盖进程启动、编译和图片处理；返回前确保进程已退出。"""
    payload = json.dumps(asdict(task), ensure_ascii=True).encode("utf-8")
    options: dict[str, int] = {}
    if sys.platform == "win32":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW

    startup = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            str(WORKER_PATH),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **options,
        )
    )
    communication: asyncio.Task[tuple[bytes, bytes]] | None = None
    try:
        async with asyncio.timeout(timeout):
            # shield 使启动中的取消仍能取得 Process 对象并终止它。
            process = await asyncio.shield(startup)
            communication = asyncio.create_task(process.communicate(payload))
            stdout, stderr = await asyncio.shield(communication)
        if process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()[-4000:]
            raise RuntimeError(f"渲染子进程异常退出 ({process.returncode}): {detail}")
        try:
            images = json.loads(stdout)
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("渲染子进程返回了无效的 JSON 结果") from exc
        if not isinstance(images, list) or not all(isinstance(p, str) for p in images):
            raise RuntimeError("渲染子进程返回了无效的图片列表")
        return images
    finally:
        await finish_cleanup(_reap_process(startup, communication))
