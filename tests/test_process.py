import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import process, worker


class ProcessCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_running_child_does_not_block_event_loop(self):
        with tempfile.TemporaryDirectory(prefix="typst-process-tests-") as directory:
            root = Path(directory)
            script = root / "slow_worker.py"
            ready = root / "ready"
            script.write_text(
                "import json, pathlib, sys, time\n"
                "task = json.load(sys.stdin)\n"
                "pathlib.Path(task['output_dir'], 'ready').touch()\n"
                "time.sleep(10)\n",
                encoding="utf-8",
            )
            task = worker.RenderTask(
                template_path="unused",
                font_paths=[],
                json_str="{}",
                output_png_path=str(root / "output.png"),
                output_dir=str(root),
                timestamp="test",
                query=None,
                webp_limit=16383,
                split_height=16000,
                ppi=72,
            )
            children = []
            original_start = asyncio.create_subprocess_exec

            async def start(*args, **kwargs):
                child = await original_start(*args, **kwargs)
                children.append(child)
                return child

            gaps = []

            async def ticker():
                previous = time.perf_counter()
                while True:
                    await asyncio.sleep(0.01)
                    current = time.perf_counter()
                    gaps.append(current - previous)
                    previous = current

            with (
                patch.object(process, "WORKER_PATH", script),
                patch.object(
                    process.asyncio, "create_subprocess_exec", side_effect=start
                ),
            ):
                request = asyncio.create_task(process.run_render_process(task, 20))
                try:
                    deadline = time.perf_counter() + 5
                    while not ready.exists():
                        self.assertLess(time.perf_counter(), deadline)
                        await asyncio.sleep(0.01)
                    timer = asyncio.create_task(ticker())
                    await asyncio.sleep(0.03)
                    started = time.perf_counter()
                    request.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await request
                    elapsed = time.perf_counter() - started
                    await asyncio.sleep(0.03)
                    timer.cancel()
                    await asyncio.gather(timer, return_exceptions=True)
                    self.assertLess(elapsed, 2)
                    self.assertLess(max(gaps), 0.3)
                    self.assertIsNotNone(children[0].returncode)
                finally:
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
