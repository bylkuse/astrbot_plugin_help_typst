"""Load production configuration and analyzers with only AstrBot boundaries replaced."""

import importlib.util
import json
import logging
import sys
import types
import unittest
from enum import Enum
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "_help_typst_domain_tests"


class CommandFilter:
    def __init__(self, name):
        self.command_name = name


class StarHandlerMetadata(types.SimpleNamespace):
    pass


def _load_production_modules():
    modules = {}
    for name, path in [(PACKAGE, ROOT), (f"{PACKAGE}.core", ROOT / "core")]:
        module = types.ModuleType(name)
        module.__path__ = [str(path)]
        modules[name] = module

    event_type = Enum(
        "EventType",
        [
            "OnAstrBotLoadedEvent",
            "OnPlatformLoadedEvent",
            "AdapterMessageEvent",
            "OnLLMRequestEvent",
            "OnLLMResponseEvent",
            "OnDecoratingResultEvent",
            "OnAfterMessageSentEvent",
            "OnCallingFuncToolEvent",
        ],
    )
    boundaries = {
        "astrbot.api": {
            "AstrBotConfig": dict,
            "logger": logging.getLogger("help_typst_domain_tests"),
        },
        "astrbot.api.star": {"Context": object},
        "astrbot.core.star.star_handler": {
            "EventType": event_type,
            "StarHandlerMetadata": StarHandlerMetadata,
            "star_handlers_registry": [],
        },
        "astrbot.core.agent.mcp_client": {"MCPTool": type("MCPTool", (), {})},
        "astrbot.core.star.filter.command": {"CommandFilter": CommandFilter},
    }
    for suffix, names in {
        "command_group": ["CommandGroupFilter"],
        "permission": ["PermissionTypeFilter"],
        "regex": ["RegexFilter"],
        "event_message_type": ["EventMessageType", "EventMessageTypeFilter"],
        "platform_adapter_type": ["PlatformAdapterType", "PlatformAdapterTypeFilter"],
    }.items():
        boundaries[f"astrbot.core.star.filter.{suffix}"] = {
            name: type(name, (), {}) for name in names
        }
    for name, attributes in boundaries.items():
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        modules[name] = module

    loaded = []
    with patch.dict(sys.modules, modules):
        for name, path in [
            (f"{PACKAGE}.domain", ROOT / "domain" / "__init__.py"),
            (f"{PACKAGE}.core.analyzer", ROOT / "core" / "analyzer.py"),
        ]:
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            loaded.append(module)
    return loaded


domain, analyzer = _load_production_modules()


class ConfigurationTests(unittest.TestCase):
    def test_rendering_defaults_match_configuration_schema(self):
        config = domain.TypstPluginConfig.load({})
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        for name, setting in schema["rendering"]["items"].items():
            with self.subTest(setting=name):
                self.assertEqual(getattr(config.rendering, name), setting["default"])

    def test_three_and_six_digit_colors_are_accepted(self):
        for color in ["#AbC", "#12aB9F"]:
            with self.subTest(color=color):
                config = domain.TypstPluginConfig.load(
                    {
                        "appearance": {
                            "active_preset": "custom",
                            "presets": [{"preset_name": "custom", "page_fill": color}],
                        }
                    }
                )
                self.assertEqual(
                    config.appearance.get_active_colors()["page_fill"], color
                )

    def test_color_with_trailing_newline_uses_default(self):
        config = domain.TypstPluginConfig.load(
            {
                "appearance": {
                    "active_preset": "custom",
                    "presets": [{"preset_name": "custom", "page_fill": "#fff\n"}],
                }
            }
        )
        with self.assertLogs("help_typst_domain_tests", level="WARNING"):
            colors = config.appearance.get_active_colors()
        self.assertEqual(
            colors["page_fill"], domain.DefaultCFG.DEFAULT_COLORS["page_fill"]
        )


class CommandAnalysisTests(unittest.TestCase):
    def analyze(self, module_path, commands):
        metadata = types.SimpleNamespace(
            name="foo",
            module_path=module_path,
            activated=True,
            version=None,
            desc=None,
            display_name=None,
        )
        context = types.SimpleNamespace(get_all_stars=lambda: [metadata])
        handlers = [
            StarHandlerMetadata(
                handler_module_path=module,
                handler_name=name,
                desc="",
                event_filters=[CommandFilter(name)],
            )
            for module, name in commands
        ]
        instance = analyzer.CommandAnalyzer(context, domain.TypstPluginConfig.load({}))
        with patch.object(analyzer, "star_handlers_registry", handlers):
            return instance.analyze_hierarchy()

    def test_missing_metadata_remains_empty_in_rendered_models(self):
        plugins = self.analyze("plugins.foo", [("plugins.foo", "example")])
        self.assertEqual(len(plugins), 1)
        self.assertEqual(plugins[0].version, "")
        self.assertEqual(plugins[0].desc, "")

    def test_module_fallback_collects_children_without_matching_similar_names(self):
        plugins = self.analyze(
            "plugins.foo",
            [
                ("plugins.foobar", "wrong"),
                ("plugins.foo.one", "first"),
                ("plugins.foo.two", "second"),
            ],
        )
        self.assertEqual(len(plugins), 1)
        self.assertEqual([node.name for node in plugins[0].nodes], ["first", "second"])

    def test_module_fallback_supports_parent_module(self):
        plugins = self.analyze(
            "plugins.foo.main",
            [("plugins.fo", "wrong"), ("plugins.foo", "parent")],
        )
        self.assertEqual(len(plugins), 1)
        self.assertEqual([node.name for node in plugins[0].nodes], ["parent"])


if __name__ == "__main__":
    unittest.main()
