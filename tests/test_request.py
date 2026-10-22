import ast
import asyncio
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from helpers import ROOT, renderer


class RequestCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_unload_resource_refresh_runs_off_event_loop(self):
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef))
        terminate = next(
            node for node in plugin.body if getattr(node, "name", None) == "terminate"
        )
        namespace = {"asyncio": asyncio}
        exec(
            compile(ast.Module(body=[terminate], type_ignores=[]), "main.py", "exec"),
            namespace,
        )
        loop_thread = threading.get_ident()
        calls = []

        async def close():
            calls.append("close")

        async def cleanup():
            calls.append("cleanup")

        def refresh():
            self.assertNotEqual(threading.get_ident(), loop_thread)
            calls.append("refresh")

        instance = types.SimpleNamespace(
            renderer=types.SimpleNamespace(close=close),
            _perform_cleanup=cleanup,
            _refresh_resources=refresh,
        )
        await namespace["terminate"](instance)
        self.assertEqual(calls, ["close", "cleanup", "refresh"])

    async def test_cancellation_during_hint_recall_cleans_delivery_files(self):
        # 只替换 AstrBot 消息边界，执行真实请求函数以验证发送副本归属。
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef))
        request = next(
            node
            for node in plugin.body
            if getattr(node, "name", None) == "_handle_request"
        )
        namespace = {"asyncio": asyncio, "Path": Path, "AstrMessageEvent": object}
        exec(
            compile(ast.Module(body=[request], type_ignores=[]), "main.py", "exec"),
            namespace,
        )
        entered = asyncio.Event()
        cleaned = asyncio.Event()
        result = renderer.RenderResult(["delivery.webp"], [Path("delivery.webp")])

        async def recall(*args):
            entered.set()
            await asyncio.Event().wait()

        async def cleanup(files):
            self.assertEqual(files, result.temp_files)
            cleaned.set()

        instance = types.SimpleNamespace(
            plugin_config=types.SimpleNamespace(enable_waiting_message=True),
            hint=Mock(),
            msg=types.SimpleNamespace(
                send_wait=AsyncMock(return_value="message-id"), recall=recall
            ),
            renderer=types.SimpleNamespace(render=AsyncMock(return_value=(result, ""))),
            _cleanup_task=cleanup,
        )
        operation = namespace["_handle_request"](
            instance, object(), object(), "Menu", "command", None
        )
        pending = asyncio.create_task(anext(operation))
        await entered.wait()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        async with asyncio.timeout(1):
            await cleaned.wait()


if __name__ == "__main__":
    unittest.main()
