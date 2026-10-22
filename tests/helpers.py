"""无 AstrBot 安装时，仅替换框架边界，直接加载生产渲染模块。"""

import importlib.util
import logging
import sys
import types
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "_help_typst_render_tests"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


for name, path in [(PACKAGE, ROOT), (f"{PACKAGE}.core", ROOT / "core")]:
    package = types.ModuleType(name)
    package.__path__ = [str(path)]
    sys.modules[name] = package

image = load_module(f"{PACKAGE}._image", ROOT / "utils" / "image.py")
utils = types.ModuleType(f"{PACKAGE}.utils")
utils.__path__ = [str(ROOT / "utils")]
sys.modules[utils.__name__] = utils
sys.modules[f"{PACKAGE}.utils.image"] = image

domain = types.ModuleType(f"{PACKAGE}.domain")
domain.InternalCFG = types.SimpleNamespace(
    CACHE_FILES={"command": "cache_menu_command", "event": "cache_menu_event"},
)
domain.TypstPluginConfig = object
sys.modules[domain.__name__] = domain

worker = load_module(f"{PACKAGE}.core.worker", ROOT / "core" / "worker.py")
process = load_module(f"{PACKAGE}.core.process", ROOT / "core" / "process.py")
cache = load_module(f"{PACKAGE}.core.cache", ROOT / "core" / "cache.py")

api = types.ModuleType("astrbot.api")
api.logger = logging.getLogger("help_typst_tests")
star_api = types.ModuleType("astrbot.api.star")
star_api.Star = object
with patch.dict(sys.modules, {"astrbot.api": api, "astrbot.api.star": star_api}):
    renderer = load_module(f"{PACKAGE}.core.renderer", ROOT / "core" / "renderer.py")


class MemoryStar:
    def __init__(self):
        self.data = {}

    async def delete_kv_data(self, key):
        self.data.pop(key, None)


def make_renderer(directory, concurrency=2, timeout=5):
    config = types.SimpleNamespace(
        ignored_plugins=set(),
        rendering=types.SimpleNamespace(
            max_concurrent_tasks=concurrency,
            timeout_compile=timeout,
            timeout_analysis=5,
            webp_limit=16383,
            split_height=16000,
            ppi=72.0,
            search_cache_ttl=300.0,
            search_cache_max_entries=64,
        ),
    )
    return renderer.TypstRenderer(
        MemoryStar(), Path(directory), ROOT / "templates" / "base.typ", [], config
    )


def provide_data(path):
    path.write_text('{"menu": "test"}', encoding="utf-8")
    return 1
