"""按渲染输入寻址的磁盘缓存；同步文件操作由调度器放在线程中执行。"""

import hashlib
import json
import math
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import typst
from PIL import Image
from PIL import __version__ as pillow_version

CACHE_VERSION = 1


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "blake2s").hexdigest()


class RenderFingerprint:
    """复用未变化文件的内容摘要，避免每次命中都重新读取大字体。"""

    def __init__(self, template: Path, font_dirs: list[Path]):
        self.template = template
        self.font_dirs = font_dirs
        self._lock = threading.Lock()
        self._digests: dict[Path, tuple[tuple[int, int, int], str]] = {}

    def build(
        self, content: str, mode: str, query: str | None, config: dict[str, Any]
    ) -> str:
        roots = [
            self.template.parent,
            self.template.parent.parent / "resources",
            *self.font_dirs,
        ]
        files = {self.template.resolve(), Path(__file__).with_name("worker.py")}
        files.add(Path(__file__).resolve().parents[1] / "utils" / "image.py")
        for root in roots:
            if root.is_dir():
                files.update(
                    path.resolve() for path in root.rglob("*") if path.is_file()
                )

        with self._lock:
            current = {}
            for path in sorted(files):
                stat = path.stat()
                signature = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                previous = self._digests.get(path)
                digest = (
                    previous[1]
                    if previous and previous[0] == signature
                    else _digest(path)
                )
                current[path] = (signature, digest)
            self._digests = current

            payload = {
                "version": CACHE_VERSION,
                "mode": mode,
                "query": query or None,
                "data": content,
                "config": config,
                "template": str(self.template.resolve()),
                "font_dirs": [str(path.resolve()) for path in self.font_dirs],
                "files": [(str(path), value[1]) for path, value in current.items()],
                "typst": typst.__version__,
                "pillow": pillow_version,
            }
            stable = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            return hashlib.blake2s(stable.encode("utf-8")).hexdigest()


@dataclass
class CachedImage:
    name: str
    size: int
    digest: str


@dataclass
class CacheEntry:
    key: str
    mode: str
    is_search: bool
    created_at: float
    accessed_at: float
    images: list[CachedImage]


class RenderCache:
    def __init__(self, data_dir: Path, search_ttl: float, search_max_entries: int):
        self.data_dir = data_dir
        self.root = data_dir / "render_cache"
        self.search_ttl = max(0.0, search_ttl)
        self.search_max_entries = max(0, search_max_entries)
        self._entries: OrderedDict[str, CacheEntry] = OrderedDict()
        self._lock = threading.Lock()
        self._loaded = False

    @property
    def search_enabled(self) -> bool:
        return self.search_ttl > 0 and self.search_max_entries > 0

    def _load(self) -> None:
        if self._loaded:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        entries = []
        for directory in self.root.iterdir():
            if not directory.is_dir():
                continue
            if directory.name.startswith(".staging_"):
                self._remove_directory(directory)
                continue
            try:
                data = json.loads(
                    (directory / "manifest.json").read_text(encoding="utf-8")
                )
                if not isinstance(data, dict):
                    raise ValueError("缓存清单必须为对象")
                if (
                    data.pop("version") != CACHE_VERSION
                    or data["key"] != directory.name
                ):
                    raise ValueError("缓存版本或目录与清单不一致")
                data["images"] = [CachedImage(**image) for image in data["images"]]
                entry = CacheEntry(**data)
                if not entry.images or not isinstance(entry.is_search, bool):
                    raise ValueError("缓存清单无效")
                if len({image.name for image in entry.images}) != len(entry.images):
                    raise ValueError("缓存图片列表重复")
                if not isinstance(entry.mode, str):
                    raise ValueError("缓存模式无效")
                for image in entry.images:
                    if (
                        Path(image.name).name != image.name
                        or Path(image.name).suffix != ".webp"
                    ):
                        raise ValueError("缓存图片路径无效")
                # 同时检查时间字段，损坏的清单不能阻止其他缓存加载。
                entry.created_at = float(entry.created_at)
                entry.accessed_at = float(entry.accessed_at)
                if not math.isfinite(entry.created_at) or not math.isfinite(
                    entry.accessed_at
                ):
                    raise ValueError("缓存时间无效")
                entries.append(entry)
            except (OSError, ValueError, KeyError, TypeError, OverflowError):
                self._remove_directory(directory)
        for entry in sorted(entries, key=lambda entry: entry.accessed_at):
            self._entries[entry.key] = entry
        self._loaded = True
        self._prune()

    def _remove(self, key: str) -> None:
        self._remove_directory(self.root / key)
        self._entries.pop(key, None)

    def _remove_directory(self, directory: Path) -> None:
        root = self.root.resolve()
        target = directory.resolve()
        if target == root or not target.is_relative_to(root):
            raise ValueError("缓存清理路径越界")
        shutil.rmtree(target, ignore_errors=True)

    def _prune(self) -> None:
        now = time.time()
        static_modes = set()
        # 每个静态模式只保留最新成功的一代。
        for key, entry in reversed(list(self._entries.items())):
            if entry.is_search:
                if not self.search_enabled or now >= entry.created_at + self.search_ttl:
                    self._remove(key)
            elif entry.mode in static_modes:
                self._remove(key)
            else:
                static_modes.add(entry.mode)
        searches = [key for key, entry in self._entries.items() if entry.is_search]
        for key in searches[: max(0, len(searches) - self.search_max_entries)]:
            self._remove(key)

    @staticmethod
    def _write_manifest(directory: Path, entry: CacheEntry) -> None:
        temporary = directory / "manifest.tmp"
        temporary.write_text(
            json.dumps({"version": CACHE_VERSION, **asdict(entry)}, ensure_ascii=False),
            encoding="utf-8",
        )
        temporary.replace(directory / "manifest.json")

    @staticmethod
    def _inspect(path: Path) -> CachedImage:
        with Image.open(path) as image:
            if image.format != "WEBP":
                raise ValueError("缓存输出必须为 WebP")
            # 不在主进程解码整张长图；后续用字节摘要识别缺失或改写。
            image.verify()
        return CachedImage(path.name, path.stat().st_size, _digest(path))

    def _copy_images(
        self, sources: list[Path], delivery_files: list[Path]
    ) -> list[str]:
        request_id = uuid.uuid4().hex
        images = []
        for index, source in enumerate(sources):
            target = self.data_dir / f"temp_delivery_{request_id}_{index}.webp"
            delivery_files.append(target)  # 复制失败时也清理半成品。
            shutil.copyfile(source, target)
            images.append(str(target))
        return images

    def get(self, key: str, delivery_files: list[Path]) -> list[str] | None:
        with self._lock:
            self._load()
            self._prune()
            entry = self._entries.get(key)
            if entry is None:
                return None
            directory = self.root / key
            try:
                for image in entry.images:
                    path = directory / image.name
                    if (
                        path.stat().st_size != image.size
                        or _digest(path) != image.digest
                    ):
                        raise ValueError("缓存图片不完整")
                images = self._copy_images(
                    [directory / image.name for image in entry.images], delivery_files
                )
                entry.accessed_at = time.time()
                self._write_manifest(directory, entry)
                self._entries.move_to_end(key)
                return images
            except (OSError, ValueError):
                self._remove(key)
                for path in delivery_files:
                    path.unlink(missing_ok=True)
                delivery_files.clear()
                return None

    def store(
        self,
        key: str,
        mode: str,
        is_search: bool,
        sources: list[Path],
    ) -> None:
        """先校验整组图片，再发布清单；失败时保留之前成功的静态缓存。"""
        with self._lock:
            self._load()
            inspected = [self._inspect(path) for path in sources]
            if not inspected or len({image.name for image in inspected}) != len(
                inspected
            ):
                raise ValueError("渲染图片列表为空或重复")
            now = time.time()
            entry = CacheEntry(key, mode, is_search, now, now, inspected)
            staging = self.root / f".staging_{uuid.uuid4().hex}"
            staging.mkdir()
            try:
                for source in sources:
                    shutil.copyfile(source, staging / source.name)
                self._write_manifest(staging, entry)
                if (self.root / key).exists():
                    self._remove(key)
                staging.replace(self.root / key)
                self._entries[key] = entry
                self._entries.move_to_end(key)
                self._prune()
            finally:
                self._remove_directory(staging)

    def deliver(self, sources: list[Path], delivery_files: list[Path]) -> list[str]:
        """发送文件与共享编译、缓存淘汰分别管理。"""
        return self._copy_images(sources, delivery_files)

    def validate(self, sources: list[Path]) -> None:
        for source in sources:
            self._inspect(source)

    def cleanup(self) -> None:
        with self._lock:
            self._load()
            self._prune()
