import asyncio
import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from helpers import ROOT, make_renderer, process, provide_data, renderer, worker
from PIL import Image


class RendererTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="typst-render-tests-")
        self.directory = Path(self.temporary.name)
        self.instances = []
        self.children = []
        self.worker_patch = patch.object(
            process, "WORKER_PATH", ROOT / "tests" / "fixtures" / "render_worker.py"
        )
        self.worker_patch.start()
        original_start = asyncio.create_subprocess_exec

        async def track_start(*args, **kwargs):
            child = await original_start(*args, **kwargs)
            self.children.append(child)
            return child

        self.start_patch = patch.object(
            process.asyncio, "create_subprocess_exec", side_effect=track_start
        )
        self.start_patch.start()

    async def asyncTearDown(self):
        for instance in self.instances:
            await instance.close()
        self.start_patch.stop()
        self.worker_patch.stop()
        self.assertTrue(all(child.returncode is not None for child in self.children))
        self.temporary.cleanup()

    def instance(self, concurrency=2, timeout=5):
        instance = make_renderer(self.directory, concurrency, timeout)
        self.instances.append(instance)
        return instance

    async def wait_until(self, condition, timeout=5):
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            if asyncio.get_running_loop().time() > deadline:
                self.fail("condition did not become true")
            await asyncio.sleep(0.01)

    def provider(self, **payload):
        def provide(path):
            path.write_text(json.dumps(payload), encoding="utf-8")
            return 1

        return provide

    def assert_no_render_files(self, stem=None):
        paths = self.directory.glob(f"{stem}*" if stem else "*")
        self.assertEqual(
            [p.name for p in paths if p.suffix in {".png", ".webp", ".json"}], []
        )

    async def test_searches_and_static_modes_share_concurrency_limit(self):
        instance = self.instance(concurrency=2, timeout=1.5)
        release = self.directory / "release"
        requests = [
            asyncio.create_task(
                instance.render(self.provider(release=str(release)), mode, query)
            )
            for mode, query in [
                ("command", "x"),
                ("event", "x"),
                ("command", None),
                ("event", None),
            ]
        ]
        await self.wait_until(lambda: len(list(self.directory.glob("*.started"))) == 2)
        await asyncio.sleep(0.1)
        self.assertEqual(len(self.children), 2)
        self.assertTrue(all(child.returncode is None for child in self.children))
        release.touch()
        results = await asyncio.gather(*requests)
        self.assertTrue(all(result and not error for result, error in results))
        intervals = []
        for started in self.directory.glob("*.started"):
            intervals.append((float(started.read_text()), 1))
            intervals.append((float(started.with_suffix(".finished").read_text()), -1))
        running = peak = 0
        for _, delta in sorted(intervals):
            running += delta
            peak = max(peak, running)
        self.assertEqual(peak, 2)

    async def test_queue_wait_does_not_spend_compile_timeout(self):
        instance = self.instance(concurrency=1, timeout=0.05)
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def compile_once(task, timeout):
            nonlocal calls
            calls += 1
            self.assertEqual(timeout, 0.05)
            if calls == 1:
                entered.set()
                await release.wait()
            image = Path(task.output_png_path).with_suffix(".webp")
            Image.new("RGB", (16, 16)).save(image, "WEBP")
            return [str(image)]

        with patch.object(renderer, "run_render_process", side_effect=compile_once):
            first = asyncio.create_task(instance.render(provide_data, "command", "x"))
            await entered.wait()
            second = asyncio.create_task(instance.render(provide_data, "command", "y"))
            await asyncio.sleep(0.1)
            self.assertEqual(calls, 1)
            self.assertFalse(second.done())
            release.set()
            results = await asyncio.gather(first, second)
        self.assertTrue(all(result and not error for result, error in results))

    async def test_timeout_terminates_worker_and_removes_partial_outputs(self):
        instance = self.instance(timeout=0.4)
        started = time.perf_counter()
        result, error = await instance.render(self.provider(delay=10), "command", "x")
        self.assertIsNone(result)
        self.assertIn("编译超时", error)
        self.assertLess(time.perf_counter() - started, 2)
        self.assertTrue(self.children)
        self.assertIsNotNone(self.children[0].returncode)
        self.assert_no_render_files()
        self.assertFalse(list(self.directory.glob("*.finished")))
        result, error = await instance.render(provide_data, "command", "next")
        self.assertIsNotNone(result, error)

    async def test_cancellation_reaps_before_releasing_slot_and_keeps_loop_responsive(
        self,
    ):
        instance = self.instance(concurrency=1)
        first = asyncio.create_task(
            instance.render(self.provider(delay=10), "command", "first")
        )
        await self.wait_until(lambda: bool(list(self.directory.glob("*.started"))))
        second = asyncio.create_task(instance.render(provide_data, "command", "second"))
        original_reap = process._reap_process
        reaping = asyncio.Event()
        permit_reap = asyncio.Event()

        async def delayed_reap(*args):
            reaping.set()
            await permit_reap.wait()
            await original_reap(*args)

        with patch.object(process, "_reap_process", side_effect=delayed_reap):
            first.cancel()
            await reaping.wait()
            first.cancel()  # 重复取消不能中断进程回收。
            ticks = 0
            for _ in range(5):
                await asyncio.sleep(0.02)
                ticks += 1
            self.assertEqual(ticks, 5)
            self.assertEqual(len(self.children), 1)
            self.assertFalse(first.done())
            permit_reap.set()
            with self.assertRaises(asyncio.CancelledError):
                await first
        self.assertIsNotNone(self.children[0].returncode)
        result, error = await second
        self.assertIsNotNone(result, error)
        self.assertEqual(len(self.children), 2)

    async def test_cancel_while_starting_cannot_orphan_child(self):
        instance = self.instance()
        original_start = asyncio.create_subprocess_exec
        spawned = asyncio.Event()
        return_process = asyncio.Event()

        async def delayed_start(*args, **kwargs):
            child = await original_start(*args, **kwargs)
            spawned.set()
            await return_process.wait()
            return child

        with patch.object(
            process.asyncio, "create_subprocess_exec", side_effect=delayed_start
        ):
            request = asyncio.create_task(
                instance.render(self.provider(delay=10), "command", "startup")
            )
            await spawned.wait()
            request.cancel()
            await asyncio.sleep(0.03)
            request.cancel()
            return_process.set()
            with self.assertRaises(asyncio.CancelledError):
                await request
        self.assertIsNotNone(self.children[0].returncode)
        self.assert_no_render_files()

    async def test_cancel_queued_request_does_not_start_another_process(self):
        instance = self.instance(concurrency=1)
        release = self.directory / "release"
        first = asyncio.create_task(
            instance.render(self.provider(release=str(release)), "command", "first")
        )
        await self.wait_until(lambda: bool(list(self.directory.glob("*.started"))))
        second = asyncio.create_task(instance.render(provide_data, "command", "queued"))
        await asyncio.sleep(0.05)
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        self.assertEqual(len(self.children), 1)
        release.touch()
        result, error = await first
        self.assertIsNotNone(result, error)

    async def test_last_shared_waiter_cancellation_reaps_real_child(self):
        instance = self.instance()
        provider = self.provider(delay=10)
        first = asyncio.create_task(instance.render(provider, "command", "shared"))
        await self.wait_until(lambda: bool(list(self.directory.glob("*.started"))))
        second = asyncio.create_task(instance.render(provider, "command", "shared"))
        await self.wait_until(
            lambda: next(iter(instance._flights.values())).waiters == 2
        )
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertIsNone(self.children[0].returncode)
        self.assertEqual(len(self.children), 1)
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        self.assertIsNotNone(self.children[0].returncode)
        self.assertFalse(instance._flights)
        self.assert_no_render_files()

    async def test_startup_failure_cleans_files_and_releases_slot(self):
        instance = self.instance(concurrency=1)
        with patch.object(process, "WORKER_PATH", self.directory / "missing_worker.py"):
            with self.assertLogs("help_typst_tests", level="ERROR"):
                result, error = await instance.render(
                    provide_data, "command", "missing"
                )
        self.assertIsNone(result)
        self.assertIn("异常退出", error)
        self.assert_no_render_files()
        result, error = await instance.render(provide_data, "command", "next")
        self.assertIsNotNone(result, error)

    async def test_timeout_during_startup_still_reaps_child(self):
        instance = self.instance(timeout=0.05)
        original_start = asyncio.create_subprocess_exec

        async def slow_start(*args, **kwargs):
            child = await original_start(*args, **kwargs)
            await asyncio.sleep(0.1)
            return child

        with patch.object(
            process.asyncio, "create_subprocess_exec", side_effect=slow_start
        ):
            result, error = await instance.render(
                provide_data, "command", "startup-timeout"
            )
        self.assertIsNone(result)
        self.assertIn("编译超时", error)
        self.assertIsNotNone(self.children[0].returncode)
        self.assert_no_render_files()

    async def test_reaper_escalates_to_kill_if_terminate_does_not_exit(self):
        class StubbornProcess:
            returncode = None
            terminated = False
            killed = False

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True
                self.returncode = -9

            async def wait(self):
                if self.returncode is None:
                    await asyncio.Event().wait()
                return self.returncode

        child = StubbornProcess()
        startup = asyncio.get_running_loop().create_future()
        startup.set_result(child)
        communication = asyncio.create_task(asyncio.sleep(0))
        with patch.object(process, "TERMINATE_GRACE", 0.01):
            await process._reap_process(startup, communication)
        self.assertTrue(child.terminated)
        self.assertTrue(child.killed)
        self.assertTrue(communication.done())

    async def test_static_timeout_cleans_partial_files_without_publishing_cache(self):
        instance = self.instance(timeout=0.4)
        result, error = await instance.render(self.provider(delay=10), "command")
        self.assertIsNone(result)
        self.assertIn("编译超时", error)
        self.assert_no_render_files()
        self.assertFalse(
            list((self.directory / "render_cache").glob("*/manifest.json"))
        )

    async def test_static_cancellation_cannot_delete_different_request_output(self):
        instance = self.instance()
        first = asyncio.create_task(instance.render(self.provider(delay=10), "command"))
        await self.wait_until(lambda: bool(list(self.directory.glob("*.started"))))
        second = asyncio.create_task(instance.render(provide_data, "command"))
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        result, error = await second
        self.assertIsNotNone(result, error)
        self.assertTrue(Path(result.images[0]).exists())
        self.assertEqual(len(list(instance._cache.root.glob("*/manifest.json"))), 1)

    async def test_cache_hit_skips_process(self):
        instance = self.instance()
        first, error = await instance.render(provide_data, "command")
        self.assertIsNotNone(first, error)
        count = len(self.children)
        with patch.object(
            renderer, "run_render_process", side_effect=AssertionError("cache miss")
        ):
            second, error = await instance.render(provide_data, "command")
        self.assertIsNotNone(second, error)
        self.assertNotEqual(first.images, second.images)
        self.assertEqual(
            Path(first.images[0]).read_bytes(), Path(second.images[0]).read_bytes()
        )
        self.assertEqual(len(self.children), count)

    async def test_close_cancels_active_and_queued_requests(self):
        instance = self.instance(concurrency=1)
        first = asyncio.create_task(
            instance.render(self.provider(delay=10), "command", "active")
        )
        await self.wait_until(lambda: bool(list(self.directory.glob("*.started"))))
        second = asyncio.create_task(instance.render(provide_data, "command", "queued"))
        await asyncio.sleep(0.05)
        await instance.close()
        self.assertTrue(first.cancelled())
        self.assertTrue(second.cancelled())
        self.assertIsNotNone(self.children[0].returncode)
        self.assert_no_render_files()
        result, error = await instance.render(provide_data, "command", "new")
        self.assertIsNone(result)
        self.assertIn("关闭", error)

    async def test_late_analysis_cannot_overwrite_new_request(self):
        instance = self.instance()
        instance.cfg.rendering.timeout_analysis = 0.05
        release = threading.Event()

        def slow_analysis(path):
            release.wait(5)
            path.write_text('{"old": true}', encoding="utf-8")
            return 1

        try:
            result, error = await instance.render(slow_analysis, "command")
            self.assertIsNone(result)
            self.assertIn("分析超时", error)
            result, error = await instance.render(provide_data, "command")
            self.assertIsNotNone(result, error)
        finally:
            release.set()
        await self.wait_until(lambda: not instance._analysis_tasks)
        await asyncio.sleep(0)
        with patch.object(
            renderer, "run_render_process", side_effect=AssertionError("stale cache")
        ):
            cached, error = await instance.render(provide_data, "command")
        self.assertIsNotNone(cached, error)
        self.assertFalse(list(self.directory.glob("temp_analysis_*.json")))

    async def test_worker_crash_and_invalid_protocol_are_reported(self):
        instance = self.instance()
        for action, expected in [
            ("crash", "controlled worker crash"),
            ("invalid", "JSON"),
        ]:
            with self.subTest(action=action):
                with self.assertLogs("help_typst_tests", level="ERROR"):
                    result, error = await instance.render(
                        self.provider(action=action), "command", action
                    )
                self.assertIsNone(result)
                self.assertIn(expected, error)
                self.assert_no_render_files()

    async def test_os_spawn_failure_reports_error_without_process_leak(self):
        instance = self.instance()
        with patch.object(
            process.asyncio,
            "create_subprocess_exec",
            side_effect=OSError("cannot spawn"),
        ):
            with self.assertLogs("help_typst_tests", level="ERROR"):
                result, error = await instance.render(
                    provide_data, "command", "failure"
                )
        self.assertIsNone(result)
        self.assertIn("cannot spawn", error)
        self.assertEqual(self.children, [])
        self.assert_no_render_files()

    async def test_real_worker_success_split_and_typst_error(self):
        template = self.directory / "small.typ"
        template.write_text(
            "#set page(width: 80pt, height: 120pt)\nHello Typst", encoding="utf-8"
        )
        task = worker.RenderTask(
            template_path=str(template),
            font_paths=[],
            json_str="{}",
            output_png_path=str(self.directory / "real.png"),
            output_dir=str(self.directory),
            timestamp="test",
            query=None,
            webp_limit=100,
            split_height=60,
            ppi=72,
        )
        with patch.object(process, "WORKER_PATH", ROOT / "core" / "worker.py"):
            images = await process.run_render_process(task, 10)
            self.assertEqual(len(images), 2)
            for path in images:
                with Image.open(path) as image:
                    self.assertLessEqual(image.height, 60)
                    image.verify()
            invalid = self.directory / "bad.typ"
            invalid.write_text("#unknown_function()", encoding="utf-8")
            failure = await process.run_render_process(
                replace(task, template_path=str(invalid)), 10
            )
            self.assertTrue(failure[0].startswith("ERROR:"))


if __name__ == "__main__":
    unittest.main()
