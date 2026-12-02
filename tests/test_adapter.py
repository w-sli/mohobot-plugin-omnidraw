"""Offline adapter tests for the plugin entry module.

The plugin host is not installed in the standalone repository CI, so this test
installs a minimal ``mohobot.api`` stub before importing the entry module. The
stub is restored afterwards to keep the rest of the suite isolated.
"""

from __future__ import annotations

import asyncio
from datetime import date
import importlib.util
from pathlib import Path
import sys
import types


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_ORIGINAL_MODULES = {
    name: sys.modules[name] for name in ("mohobot", "mohobot.api") if name in sys.modules
}


class _StubLogger:
    def __init__(self) -> None:
        self.records: list[str] = []

    def _record(self, message, *args) -> None:
        self.records.append(str(message).format(*args))

    def info(self, message, *args) -> None:
        self._record(message, *args)

    def warning(self, message, *args) -> None:
        self._record(message, *args)


def _extract_plain_text(message) -> str:
    if isinstance(message, str):
        return message
    parts: list[str] = []
    for segment in message or ():
        if isinstance(segment, dict) and segment.get("type") == "text":
            parts.append(str((segment.get("data") or {}).get("text", "")))
    return "".join(parts)


def _extract_image_urls(message) -> list[str]:
    urls: list[str] = []
    for segment in message or ():
        if isinstance(segment, dict) and segment.get("type") == "image":
            url = (segment.get("data") or {}).get("url")
            if url:
                urls.append(str(url))
    return urls


class _StubRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def register(self, tool) -> None:
        self.tools[tool.schema["function"]["name"]] = tool


class _StubLLMTool:
    def __init__(self, schema, handler, context_aware=False) -> None:
        self.schema = schema
        self.handler = handler
        self.context_aware = context_aware


def _tool_schema(name, description, properties, required):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


def _install_host_stub() -> _StubLogger:
    logger = _StubLogger()
    package = types.ModuleType("mohobot")
    api = types.ModuleType("mohobot.api")
    api.LLMTool = _StubLLMTool
    api.registry = _StubRegistry()
    api.tool_schema = _tool_schema
    api.logger = logger
    api.extract_plain_text = _extract_plain_text
    api.extract_image_urls = _extract_image_urls
    package.api = api
    sys.modules["mohobot"] = package
    sys.modules["mohobot.api"] = api
    return logger


_LOGGER = _install_host_stub()


def _load_adapter():
    name = "mohobot_plugin_omnidraw_adapter"
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "main.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


adapter = _load_adapter()


def tearDownModule() -> None:  # noqa: N802 - unittest module hook name
    for name in ("mohobot_plugin_omnidraw_adapter", "mohobot.api", "mohobot"):
        sys.modules.pop(name, None)
    sys.modules.update(_ORIGINAL_MODULES)


class FakeEvent:
    def __init__(self, user_id=1001, group_id=None, message=None) -> None:
        self.user_id = user_id
        self.group_id = group_id
        self.message = message if message is not None else []


class FakeWS:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def send_group_msg(self, bot, chat, message, source="") -> None:
        self.calls.append(("group", bot, chat, message, source))

    async def send_private_msg(self, bot, chat, message, source="") -> None:
        self.calls.append(("private", bot, chat, message, source))


class FailingWS:
    async def send_group_msg(self, *args, **kwargs) -> None:
        raise RuntimeError("transport down")

    async def send_private_msg(self, *args, **kwargs) -> None:
        raise RuntimeError("transport down")


def _plugin(config=None):
    plugin = adapter.Plugin()
    plugin.config = adapter.PluginConfig.from_dict(config or {})
    return plugin


def test_allowed_honours_blocklist_allowlist_and_admins():
    plugin = _plugin({"usable_users": ["1"], "blocked_users": ["2"]})
    try:
        assert plugin._allowed("1")
        assert not plugin._allowed("2")  # blocklist wins over allowlist
        assert not plugin._allowed("3")  # not in usable_users

        adapter.Plugin._admins = frozenset({"9"})
        assert plugin._allowed("9")  # admins bypass usable_users
    finally:
        adapter.Plugin._admins = frozenset()

    plugin.config = adapter.PluginConfig.from_dict({"blocked_users": ["2"]})
    assert not plugin._allowed("2")


def test_quota_reserves_refunds_and_resets_daily_counter():
    plugin = _plugin({"daily_limit": 2})
    allowed, _ = plugin._reserve("u")
    assert allowed
    assert plugin._reserve("u")[0]
    assert plugin._reserve("u")[0] is False

    plugin._refund("u", plugin.usage_day)
    assert plugin._reserve("u")[0]

    plugin.usage = {"u": 4}
    plugin.usage_day = date(2000, 1, 1)
    assert plugin.usage == {"u": 4}
    allowed, day = plugin._reserve("u")
    assert allowed and day != date(2000, 1, 1)
    assert plugin.usage == {"u": 1}


def test_quota_bypasses_allowed_users_and_admins():
    plugin = _plugin({"daily_limit": 1, "allowed_users": ["vip"]})
    assert plugin._reserve("vip") == (True, None)
    assert plugin._reserve("vip") == (True, None)

    adapter.Plugin._admins = frozenset({"root"})
    try:
        assert plugin._reserve("root") == (True, None)
    finally:
        adapter.Plugin._admins = frozenset()


def test_send_routes_group_and_private_messages():
    plugin = _plugin()
    ws = FakeWS()
    plugin._ws = ws
    assert asyncio.run(plugin._send(("bot", "group", "123"), "hello"))
    assert asyncio.run(plugin._send(("bot", "private", "456"), "hi"))
    assert ws.calls == [
        ("group", "bot", "123", "hello", "plugin:omnidraw"),
        ("private", "bot", "456", "hi", "plugin:omnidraw"),
    ]


def test_send_reports_transport_failure():
    plugin = _plugin()
    plugin._ws = FailingWS()
    assert asyncio.run(plugin._send(("bot", "group", "1"), "x")) is False
    assert any("send failed" in record for record in _LOGGER.records)


def test_on_message_ignores_unrelated_and_denies_unauthorized_users():
    plugin = _plugin({"usable_users": ["100"]})
    plugin.session = object()
    plugin._ws = FakeWS()

    unrelated = FakeEvent(message=[{"type": "text", "data": {"text": "hello"}}])
    assert asyncio.run(plugin.on_message("bot", unrelated, {"message": unrelated.message})) == (False, None)

    denied = FakeEvent(user_id=200, message=[{"type": "text", "data": {"text": "/画 cat"}}])
    handled, reply = asyncio.run(plugin.on_message("bot", denied, {"message": denied.message}))
    assert handled is True and "权限" in reply


def test_on_message_routes_draw_without_network():
    plugin = _plugin({"usable_users": ["100"]})
    plugin.session = object()
    plugin._ws = FakeWS()
    event = FakeEvent(user_id=100, message=[{"type": "text", "data": {"text": "/画 a cat"}}])
    handled, reply = asyncio.run(plugin.on_message("bot", event, {"message": event.message}))
    assert handled is True
    assert "节点链路" in reply


def test_video_requires_positive_poll_interval():
    plugin = _plugin(
        {
            "nodes": [
                {
                    "name": "video",
                    "kind": "video",
                    "url": "https://api.example.com/v1",
                    "api_key": "k",
                    "model": "video-model",
                }
            ],
            "chain_video": "video",
            "poll_interval": 0,
        }
    )
    plugin.session = object()
    plugin._ws = FakeWS()
    reply = asyncio.run(plugin._draw("100", ("bot", "private", "100"), "video", "a cat", ()))
    assert "轮询" in reply


def test_reference_urls_need_host_allowlist():
    plugin = _plugin()
    plugin.session = object()
    sent = asyncio.run(
        plugin._generate(
            ("bot", "private", "100"),
            "image",
            "cat",
            ("https://images.example.com/a.png",),
            plugin.config,
            {},
            [],
        )
    )
    assert sent is False


def test_tool_requires_flag_and_send_context():
    plugin = _plugin({"llm_tool_enabled": False})
    assert "未启用" in asyncio.run(plugin._tool("cat"))

    plugin.config = adapter.PluginConfig.from_dict({"llm_tool_enabled": True, "usable_users": ["1"]})
    assert "缺少" in asyncio.run(plugin._tool("cat", "image", {}))
    assert "无权" in asyncio.run(
        plugin._tool(
            "cat",
            "image",
            {"bot_id": "bot", "chat_type": "private", "chat_id": "999", "user_id": "999"},
        )
    )
