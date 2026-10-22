import asyncio
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.star import Star

from ..domain import InternalCFG, TypstPluginConfig
from .cache import RenderCache, RenderFingerprint
from .process import finish_cleanup, run_render_process
from .worker import RenderTask


@dataclass
class RenderResult:
    """每次请求独立持有发送文件，不受缓存淘汰或其他请求清理影响。"""

    images: list[str]
    temp_files: list[Path]


type RenderOutcome = tuple[RenderResult | None, str]


@dataclass
class RenderFlight:
    task: asyncio.Task[list[str]]
    stem: str
    files: list[Path]
    waiters: int = 0


class TypstRenderer:
    def __init__(
        self,
        star: Star,
        data_dir: Path,
        template_path: Path,
        font_dirs: list[Path],
        config: TypstPluginConfig,
    ):
        self.star = star
        self.data_dir = data_dir
        self.template_path = template_path
        self.font_dirs = font_dirs
        self.cfg = config
        self._compile_semaphore = asyncio.Semaphore(
            max(1, self.cfg.rendering.max_concurrent_tasks)
        )
        self._closed = False
        self._render_tasks: set[asyncio.Task[RenderOutcome]] = set()
        self._analysis_tasks: set[asyncio.Task[int]] = set()
        self._flights: dict[str, RenderFlight] = {}
        self._cache = RenderCache(
            data_dir,
            config.rendering.search_cache_ttl,
            config.rendering.search_cache_max_entries,
        )
        self._fingerprint = RenderFingerprint(template_path, font_dirs)

    def _get_config_snapshot(self) -> dict[str, Any]:
        # 布局、颜色、字体顺序和黑名单已体现在分析生成的 JSON 中。
        return {
            "ppi": self.cfg.rendering.ppi,
            "webp_limit": self.cfg.rendering.webp_limit,
            "split_height": self.cfg.rendering.split_height,
        }

    async def render(
        self,
        data_provider: Callable[[Path], int],
        mode: str,
        query: str | None = None,
    ) -> RenderOutcome:
        if self._closed:
            return None, "渲染器已关闭"
        # 只跟踪渲染操作，卸载时不等待 AstrBot 外层消息处理任务。
        request = asyncio.create_task(self._render_request(data_provider, mode, query))
        self._render_tasks.add(request)
        try:
            return await request
        finally:
            self._render_tasks.discard(request)

    async def _file_io[T](self, operation: Callable[[], T]) -> T:
        """线程中的文件操作完成后才能清理其文件或释放共享结果。"""
        task = asyncio.create_task(asyncio.to_thread(operation))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await finish_cleanup(asyncio.gather(task, return_exceptions=True))
            raise

    async def _render_request(
        self,
        data_provider: Callable[[Path], int],
        mode: str,
        query: str | None,
    ) -> RenderOutcome:
        json_path = self.data_dir / f"temp_data_{uuid.uuid4().hex}.json"
        delivery_files: list[Path] = []
        try:
            try:
                count = await self._generate_data(data_provider, json_path)
            except TimeoutError:
                return None, "数据分析超时，请检查插件列表是否过长"
            if count == 0:
                return None, "empty"

            content = await self._file_io(lambda: json_path.read_text(encoding="utf-8"))
            config = self._get_config_snapshot()
            key = await self._file_io(
                lambda: self._fingerprint.build(content, mode, query, config)
            )
            flight = self._flights.get(key)
            if flight is None:
                stem = f"temp_render_{uuid.uuid4().hex}"
                files: list[Path] = []
                task = asyncio.create_task(
                    self._build_images(key, mode, query, content, config, stem, files)
                )
                flight = RenderFlight(task, stem, files)
                self._flights[key] = flight
            flight.waiters += 1
            try:
                # 单个请求取消不会连带取消仍有等待者的共享编译。
                sources = await asyncio.shield(flight.task)
                images = await self._file_io(
                    lambda: self._cache.deliver(
                        [Path(path) for path in sources], delivery_files
                    )
                )
                return RenderResult(images, delivery_files), ""
            finally:
                await finish_cleanup(self._release_flight(key, flight))
        except asyncio.CancelledError:
            await finish_cleanup(self._discard_files(delivery_files))
            raise
        except TimeoutError:
            await finish_cleanup(self._discard_files(delivery_files))
            return None, "Typst 编译超时，渲染任务已终止，请降低 PPI 或增加编译超时时间"
        except Exception as exc:
            logger.error(f"[HelpTypst] Render Error: {exc}", exc_info=True)
            await finish_cleanup(self._discard_files(delivery_files))
            return None, f"渲染过程出错: {exc}"
        finally:
            try:
                json_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(f"[HelpTypst] 清理分析文件失败 {json_path}: {exc}")

    async def _build_images(
        self,
        key: str,
        mode: str,
        query: str | None,
        content: str,
        config: dict[str, Any],
        stem: str,
        files: list[Path],
    ) -> list[str]:
        cacheable = not query or self._cache.search_enabled
        if cacheable:
            try:
                images = await self._file_io(lambda: self._cache.get(key, files))
                if images:
                    logger.debug(f"[HelpTypst] 渲染缓存命中: {mode}")
                    return images
            except OSError as exc:
                logger.warning(f"[HelpTypst] 读取渲染缓存失败，重新渲染: {exc}")

        task = RenderTask(
            template_path=str(self.template_path),
            font_paths=[str(path) for path in self.font_dirs],
            json_str=content,
            output_png_path=str(self.data_dir / f"{stem}.png"),
            output_dir=str(self.data_dir),
            timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
            query=query,
            webp_limit=config["webp_limit"],
            split_height=config["split_height"],
            ppi=config["ppi"],
        )
        async with self._compile_semaphore:
            if self._closed:
                raise asyncio.CancelledError
            images = await run_render_process(task, self.cfg.rendering.timeout_compile)
        if images and images[0].startswith("ERROR:"):
            raise RuntimeError(images[0])
        if not images:
            raise RuntimeError("渲染未生成图片文件")
        sources = [Path(path) for path in images]
        if cacheable:
            try:
                await self._file_io(
                    lambda: self._cache.store(key, mode, bool(query), sources)
                )
            except OSError as exc:
                # 缓存写失败不应阻止已经成功的渲染发送。
                logger.warning(f"[HelpTypst] 写入渲染缓存失败: {exc}")
                await self._file_io(lambda: self._cache.validate(sources))
            else:
                if not query:
                    await self._cleanup_legacy_cache(mode)
        else:
            await self._file_io(lambda: self._cache.validate(sources))
        return images

    async def _cleanup_legacy_cache(self, mode: str) -> None:
        """新缓存发布后，移除该模式的旧 PNG、JSON、WebP 与 KV 元数据。"""
        stem = InternalCFG.CACHE_FILES.get(mode)
        if stem:
            paths = [
                self.data_dir / f"{stem}{suffix}"
                for suffix in (".json", ".png", ".webp")
            ]
            paths.extend(self.data_dir.glob(f"{stem}_part*.webp"))
            await self._discard_files(paths)
        try:
            await self.star.delete_kv_data(f"typst_cache_{mode}")
        except Exception as exc:
            logger.warning(f"[HelpTypst] 清理旧缓存元数据失败: {exc}")

    async def _release_flight(self, key: str, flight: RenderFlight) -> None:
        flight.waiters -= 1
        if flight.waiters:
            return
        self._flights.pop(key, None)
        if not flight.task.done():
            flight.task.cancel()
        await finish_cleanup(asyncio.gather(flight.task, return_exceptions=True))
        paths = [*flight.files, *self.data_dir.glob(f"{flight.stem}*")]
        await self._discard_files(paths)

    async def _discard_files(self, paths: list[Path]) -> None:
        def discard() -> None:
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning(f"[HelpTypst] 清理渲染文件失败 {path}: {exc}")

        await self._file_io(discard)

    async def _generate_data(
        self, data_provider: Callable[[Path], int], json_path: Path
    ) -> int:
        # 线程不能强制终止，先写独立文件，成功后才发布到目标路径。
        staged_path = self.data_dir / f"temp_analysis_{uuid.uuid4().hex}.json"
        abandoned = threading.Event()

        def generate() -> int:
            try:
                return data_provider(staged_path)
            finally:
                if abandoned.is_set():
                    try:
                        staged_path.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.warning(f"[HelpTypst] 清理分析临时文件失败: {exc}")

        analysis = asyncio.create_task(asyncio.to_thread(generate))
        self._analysis_tasks.add(analysis)
        analysis.add_done_callback(self._analysis_tasks.discard)
        try:
            async with asyncio.timeout(self.cfg.rendering.timeout_analysis):
                count = await asyncio.shield(analysis)
            if count:
                staged_path.replace(json_path)
            return count
        except BaseException:
            abandoned.set()
            analysis.add_done_callback(
                lambda done: self._discard_analysis_result(done, staged_path)
            )
            raise
        finally:
            if analysis.done():
                staged_path.unlink(missing_ok=True)

    @staticmethod
    def _discard_analysis_result(task: asyncio.Task[int], path: Path) -> None:
        if not task.cancelled():
            task.exception()
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(f"[HelpTypst] 清理分析临时文件失败 {path}: {exc}")

    async def close(self) -> None:
        """卸载时取消请求；最后一个等待者负责终止并回收共享编译。"""
        self._closed = True
        requests = list(self._render_tasks)
        for task in requests:
            task.cancel()
        if requests:
            await finish_cleanup(asyncio.gather(*requests, return_exceptions=True))
        try:
            await self._file_io(self._cache.cleanup)
        except OSError as exc:
            logger.warning(f"[HelpTypst] 清理渲染缓存失败: {exc}")
