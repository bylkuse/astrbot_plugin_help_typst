import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import cache, make_renderer, provide_data, renderer
from PIL import Image


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="typst-cache-tests-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.images = []
        for index in range(12):
            path = self.directory / f"part{index + 1}.webp"
            Image.new("RGB", (8, 8), (index, 0, 0)).save(path, "WEBP")
            self.images.append(path)

    def instance(self, ttl=300, capacity=64):
        return cache.RenderCache(self.directory, ttl, capacity)

    def test_manifest_retains_numeric_slice_order_and_rejects_missing_or_corrupt_slice(
        self,
    ):
        instance = self.instance()
        instance.store("key", "command", False, self.images)
        delivered = []
        paths = instance.get("key", delivered)
        self.assertEqual(
            [Path(path).read_bytes() for path in paths],
            [path.read_bytes() for path in self.images],
        )
        for failure in ("missing", "corrupt"):
            with self.subTest(failure=failure):
                instance.store("key", "command", False, self.images)
                target = instance.root / "key" / self.images[9].name
                if failure == "missing":
                    target.unlink()
                else:
                    content = bytearray(target.read_bytes())
                    content[-1] ^= 0xFF
                    target.write_bytes(content)
                self.assertIsNone(instance.get("key", []))
                self.assertFalse((instance.root / "key").exists())

    def test_search_ttl_is_fixed_from_creation_even_after_hits(self):
        instance = self.instance(ttl=10)
        with patch.object(cache.time, "time", return_value=100):
            instance.store("key", "command", True, self.images[:1])
        with patch.object(cache.time, "time", return_value=109):
            self.assertIsNotNone(instance.get("key", []))
        with patch.object(cache.time, "time", return_value=110):
            self.assertIsNone(instance.get("key", []))

    def test_lru_evicts_least_recent_search_and_preserves_delivery_copy(self):
        instance = self.instance(capacity=2)
        instance.store("first", "command", True, self.images[:1])
        instance.store("second", "command", True, self.images[:1])
        delivery = []
        instance.get("first", delivery)
        instance.store("third", "command", True, self.images[:1])
        self.assertIsNone(instance.get("second", []))
        instance.store("fourth", "command", True, self.images[:1])
        self.assertIsNone(instance.get("first", []))
        self.assertTrue(delivery[0].exists())

    def test_persistent_reload_and_malformed_manifest_cleanup(self):
        instance = self.instance()
        instance.store("valid", "command", False, self.images[:1])
        bad_directories = []
        for index, content in enumerate(("{bad", "[]", "null")):
            bad = instance.root / f"bad{index}"
            bad.mkdir()
            (bad / "manifest.json").write_text(content, encoding="utf-8")
            bad_directories.append(bad)
        staging = instance.root / ".staging_interrupted"
        staging.mkdir()
        (staging / "partial").touch()
        overflow = instance.root / "overflow"
        overflow.mkdir()
        manifest = json.loads((instance.root / "valid" / "manifest.json").read_text())
        manifest.update(key="overflow", created_at=10**400)
        (overflow / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        bad_directories.append(overflow)
        reloaded = self.instance()
        self.assertIsNotNone(reloaded.get("valid", []))
        self.assertFalse(any(path.exists() for path in bad_directories))
        self.assertFalse(staging.exists())

    def test_failed_static_refresh_keeps_last_successful_generation(self):
        instance = self.instance()
        instance.store("old", "command", False, self.images[:1])
        invalid = self.directory / "invalid.webp"
        invalid.write_bytes(b"incomplete")
        with self.assertRaises(OSError):
            instance.store("new", "command", False, [invalid])
        self.assertIsNotNone(instance.get("old", []))
        instance.store("new", "command", False, self.images[:1])
        self.assertIsNone(instance.get("old", []))
        self.assertIsNotNone(instance.get("new", []))


class RendererCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="typst-cache-render-tests-")
        self.directory = Path(self.temporary.name)
        self.data = self.directory / "data"
        self.data.mkdir()
        self.templates = self.directory / "templates"
        self.templates.mkdir()
        self.template = self.templates / "base.typ"
        self.template.write_text("initial template", encoding="utf-8")
        self.fonts = self.directory / "fonts"
        self.fonts.mkdir()
        self.font = self.fonts / "font.ttf"
        self.font.write_bytes(b"initial font")
        self.instance = make_renderer(self.data)
        self.instance.template_path = self.template
        self.instance.font_dirs = [self.fonts]
        self.instance._fingerprint = cache.RenderFingerprint(
            self.template, [self.fonts]
        )
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.compiler_patch = patch.object(
            renderer, "run_render_process", side_effect=self.compile
        )
        self.compiler_patch.start()

    async def asyncTearDown(self):
        self.release.set()
        await self.instance.close()
        self.compiler_patch.stop()
        self.temporary.cleanup()

    async def compile(self, task, timeout):
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        path = Path(task.output_png_path).with_suffix(".webp")
        Image.new("RGB", (16, 16), "white").save(path, "WEBP")
        return [str(path)]

    async def wait_for(self, condition):
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.01)

    async def render(self, query="x", mode="command", provider=provide_data):
        result, error = await self.instance.render(provider, mode, query)
        self.assertIsNotNone(result, error)
        return result

    async def test_sequential_search_hits_cache_and_rechecks_live_input(self):
        first = await self.render()
        second = await self.render()
        self.assertEqual(self.calls, 1)
        self.assertNotEqual(first.images, second.images)
        for path in first.temp_files:
            path.unlink()
        self.assertTrue(Path(second.images[0]).exists())
        await self.render(
            provider=lambda path: (path.write_text('{"menu":"changed"}'), 1)[1]
        )
        self.assertEqual(self.calls, 2)

    async def test_mode_and_query_are_part_of_cache_key(self):
        await self.render("x", "command")
        await self.render("X", "command")
        await self.render("x", "event")
        self.assertEqual(self.calls, 3)

    async def test_corrupted_delivery_image_forces_recompile(self):
        await self.render()
        cached = next(self.instance._cache.root.glob("*/*.webp"))
        cached.write_bytes(b"broken")
        await self.render()
        self.assertEqual(self.calls, 2)

    async def test_timeout_reaches_all_shared_waiters_and_later_request_can_retry(self):
        async def expire(*args):
            self.entered.set()
            await self.release.wait()
            raise TimeoutError

        self.release.clear()
        with patch.object(renderer, "run_render_process", side_effect=expire):
            requests = [
                asyncio.create_task(self.instance.render(provide_data, "command", "x"))
                for _ in range(2)
            ]
            await self.wait_for(
                lambda: (
                    bool(self.instance._flights)
                    and next(iter(self.instance._flights.values())).waiters == 2
                )
            )
            self.release.set()
            results = await asyncio.gather(*requests)
        self.assertTrue(
            all(result is None and "编译超时" in error for result, error in results)
        )
        self.assertFalse(self.instance._flights)
        self.assertFalse(list(self.data.glob("temp_*")))
        await self.render()
        self.assertEqual(self.calls, 1)

    async def test_upgrade_removes_legacy_files_only_after_successful_publish(self):
        legacy = [
            self.data / name
            for name in [
                "cache_menu_command.json",
                "cache_menu_command.png",
                "cache_menu_command.webp",
                "cache_menu_command_part1.webp",
            ]
        ]
        for path in legacy:
            path.write_bytes(b"old")
        self.instance.star.data["typst_cache_command"] = {"old": True}
        with patch.object(
            renderer, "run_render_process", side_effect=RuntimeError("failed")
        ):
            with self.assertLogs("help_typst_tests", level="ERROR"):
                result, _ = await self.instance.render(provide_data, "command")
        self.assertIsNone(result)
        self.assertTrue(all(path.exists() for path in legacy))
        self.assertIn("typst_cache_command", self.instance.star.data)
        await self.render(None)
        self.assertFalse(any(path.exists() for path in legacy))
        self.assertNotIn("typst_cache_command", self.instance.star.data)

    async def test_disk_write_failure_still_returns_successful_render(self):
        with patch.object(
            self.instance._cache, "store", side_effect=OSError("disk unavailable")
        ):
            with self.assertLogs("help_typst_tests", level="WARNING"):
                result = await self.render()
        self.assertTrue(Path(result.images[0]).exists())

    async def test_json_cleanup_error_does_not_hide_successful_render(self):
        unlink = Path.unlink

        def unlink_json(path, *args, **kwargs):
            if path.name.startswith("temp_data_"):
                raise PermissionError("controlled cleanup failure")
            return unlink(path, *args, **kwargs)

        with (
            patch.object(Path, "unlink", unlink_json),
            self.assertLogs("help_typst_tests", level="WARNING"),
        ):
            result = await self.render()
        self.assertTrue(Path(result.images[0]).is_file())

    async def test_complete_real_typst_renderer_caches_sliced_outputs(self):
        self.template.write_text(
            "#set page(width: 80pt, height: 120pt)\nHello Typst", encoding="utf-8"
        )
        self.instance.cfg.rendering.webp_limit = 100
        self.instance.cfg.rendering.split_height = 60
        from helpers import process

        with patch.object(
            renderer, "run_render_process", wraps=process.run_render_process
        ) as compile:
            first = await self.render()
            second = await self.render()
        self.assertEqual(compile.call_count, 1)
        self.assertEqual(len(first.images), 2)
        self.assertEqual(len(second.images), 2)
        self.assertEqual(
            [Path(path).read_bytes() for path in first.images],
            [Path(path).read_bytes() for path in second.images],
        )
        manifest = json.loads(
            next(self.instance._cache.root.glob("*/manifest.json")).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(len(manifest["images"]), 2)

    async def test_template_import_font_and_webp_settings_invalidate(self):
        await self.render()
        changes = [
            lambda: self.template.write_text("updated template", encoding="utf-8"),
            lambda: (self.templates / "shared.typ").write_text(
                "new helper", encoding="utf-8"
            ),
            lambda: self.font.write_bytes(b"updated font"),
            lambda: setattr(self.instance.cfg.rendering, "webp_limit", 42),
            lambda: setattr(self.instance.cfg.rendering, "ppi", 100),
            lambda: setattr(self.instance.cfg.rendering, "split_height", 50),
        ]
        for index, change in enumerate(changes, 2):
            change()
            await self.render()
            self.assertEqual(self.calls, index)

    async def test_exact_json_input_is_part_of_key(self):
        def provide(content):
            def provider(path):
                path.write_text(content, encoding="utf-8")
                return 1

            return provider

        await self.render(provider=provide('{"a":1,"b":2}'))
        await self.render(provider=provide('{\n "b": 2, "a": 1\n}'))
        self.assertEqual(self.calls, 2)

    async def test_same_content_concurrency_shares_one_compile_and_cancellation_isolated(
        self,
    ):
        self.release.clear()
        first = asyncio.create_task(self.instance.render(provide_data, "command", "x"))
        await self.entered.wait()
        second = asyncio.create_task(self.instance.render(provide_data, "command", "x"))
        await self.wait_for(
            lambda: next(iter(self.instance._flights.values())).waiters == 2
        )
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertEqual(self.calls, 1)
        self.assertFalse(next(iter(self.instance._flights.values())).task.cancelled())
        self.release.set()
        result, error = await second
        self.assertIsNotNone(result, error)
        self.assertEqual(self.calls, 1)
        self.assertFalse(self.instance._flights)

    async def test_disable_search_cache_still_coalesces_inflight_work(self):
        self.instance._cache.search_ttl = 0
        self.release.clear()
        requests = [
            asyncio.create_task(self.instance.render(provide_data, "command", "x"))
            for _ in range(2)
        ]
        await self.wait_for(
            lambda: (
                bool(self.instance._flights)
                and next(iter(self.instance._flights.values())).waiters == 2
            )
        )
        self.release.set()
        results = await asyncio.gather(*requests)
        self.assertTrue(all(result and not error for result, error in results))
        self.assertEqual(self.calls, 1)
        await self.render()
        self.assertEqual(self.calls, 2)

    async def test_cancel_during_delivery_waits_for_copy_before_cleanup(self):
        started = threading.Event()
        release = threading.Event()
        original = self.instance._cache.deliver

        def deliver(*args):
            started.set()
            release.wait(5)
            return original(*args)

        with patch.object(self.instance._cache, "deliver", side_effect=deliver):
            request = asyncio.create_task(
                self.instance.render(provide_data, "command", "x")
            )
            try:
                await self.wait_for(started.is_set)
                request.cancel()
                await asyncio.sleep(0.03)
                self.assertFalse(request.done())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await request
        self.assertFalse(list(self.data.glob("temp_*")))

    async def test_failed_new_content_does_not_destroy_previous_static_cache(self):
        old = await self.render(None)
        with patch.object(
            renderer,
            "run_render_process",
            side_effect=RuntimeError("controlled failure"),
        ):
            with self.assertLogs("help_typst_tests", level="ERROR"):
                result, error = await self.instance.render(
                    lambda path: (path.write_text('{"new":true}'), 1)[1], "command"
                )
        self.assertIsNone(result)
        self.assertIn("controlled failure", error)
        self.assertTrue(Path(old.images[0]).exists())
        await self.render(None)
        self.assertEqual(self.calls, 1)


if __name__ == "__main__":
    unittest.main()
