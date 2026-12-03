"""Offline adapter tests for the plugin entry module.

The plugin host is not installed in the standalone repository CI, so this test
installs a minimal ``mohobot.api`` stub before importing the entry module. The
stub is restored afterwards to keep the rest of the suite isolated.
"""

from __future__ import annotations

import asyncio
import base64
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


class _Sent:
    status = "sent"


class FakeWS:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def send_group_msg(self, bot, chat, message, source="") -> None:
        self.calls.append(("group", bot, chat, message, source))

    async def send_private_msg(self, bot, chat, message, source="") -> None:
        self.calls.append(("private", bot, chat, message, source))

    async def send_message_with_status(self, bot, kind, chat, message, *, source=""):
        self.calls.append((kind, bot, chat, message, source))
        return _Sent()


class FailingWS:
    async def send_group_msg(self, *args, **kwargs) -> None:
        raise RuntimeError("transport down")

    async def send_private_msg(self, *args, **kwargs) -> None:
        raise RuntimeError("transport down")


class StatusWS:
    class Result:
        def __init__(self, status):
            self.status = status

    def __init__(self, status):
        self.status = status
        self.calls = []

    async def send_message_with_status(self, bot, kind, chat, message, *, source):
        self.calls.append((bot, kind, chat, message, source))
        return self.Result(self.status)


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
    assert asyncio.run(plugin._send(("bot", "group", "123"), "hello")) == "sent"
    assert asyncio.run(plugin._send(("bot", "private", "456"), "hi")) == "sent"
    ws.send_message_with_status = None
    assert asyncio.run(plugin._send(("bot", "private", "legacy"), "old")) == "unknown"
    assert ws.calls == [
        ("group", "bot", "123", "hello", "plugin:omnidraw"),
        ("private", "bot", "456", "hi", "plugin:omnidraw"),
        ("private", "bot", "legacy", "old", "plugin:omnidraw"),
    ]


def test_send_status_distinguishes_blocked_failed_and_unknown():
    plugin = _plugin()
    for status in ("blocked", "failed", "unknown"):
        ws = StatusWS(status)
        plugin._ws = ws
        assert asyncio.run(plugin._send(("bot", "group", "1"), "x")) == status
        assert len(ws.calls) == 1


def test_send_reports_transport_failure():
    plugin = _plugin()
    plugin._ws = FailingWS()
    assert asyncio.run(plugin._send(("bot", "group", "1"), "x")) == "failed"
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


def test_video_fallback_and_quota_depend_on_submission_outcome(monkeypatch):
    async def run(outcome):
        plugin = _plugin({
            "poll_interval": 1,
            "daily_limit": 1,
            "nodes": [
                {"name": "primary", "kind": "video", "url": "https://primary.example/v1/videos", "model": "m"},
                {"name": "backup", "kind": "video", "url": "https://backup.example/v1/videos", "model": "m"},
            ],
            "chain_video": "primary,backup",
        })
        plugin.session = object()
        plugin._ws = FakeWS()
        plugin._supervisor = types.SimpleNamespace(
            stopping=False, create_task=lambda job, **kw: asyncio.create_task(job, name=kw["name"]),
        )
        calls = []

        async def fake_generate(session, node, mode, prompt, refs, options):
            calls.append(node.name)
            if outcome == "rejected":
                raise adapter.ProviderError("rejected")
            raise adapter.VideoSubmissionError("check task-1", task_id="task-1", accepted=outcome == "accepted")

        monkeypatch.setattr(adapter, "generate", fake_generate)
        assert "加入队列" in await plugin._draw("100", ("bot", "private", "100"), "video", "animate", ())
        result = await next(iter(plugin.video_tasks))
        if outcome == "rejected":
            assert calls == ["primary", "backup"]
            assert result == adapter.FAILED
            assert plugin._reserve("100")[0] is True
        else:
            assert calls == ["primary"]
            assert "task-1" in result
            assert plugin._reserve("100")[0] is False

    for outcome in ("accepted", "uncertain", "rejected"):
        asyncio.run(run(outcome))


def test_media_delivery_status_does_not_retry_generation(monkeypatch):
    async def run(status):
        plugin = _plugin({
            "daily_limit": 1,
            "nodes": [
                {"name": name, "kind": "openai_image", "url": "https://images.example/v1", "model": "m"}
                for name in ("primary", "backup")
            ],
            "chain_text2img": "primary,backup",
        })
        plugin.session = object()
        plugin._ws = StatusWS(status)
        calls = []

        async def fake_generate(session, node, mode, prompt, refs, options):
            calls.append(node.name)
            return types.SimpleNamespace(kind="image", data=_PNG_1X1, extension="png", model="m")

        monkeypatch.setattr(adapter, "generate", fake_generate)
        result = await plugin._draw("100", ("bot", "private", "100"), "image", "cat", (), announce=False)
        assert calls == ["primary"]
        assert len(plugin._ws.calls) == 1
        if status == "sent":
            assert result is None
        elif status == "unknown":
            assert "未能确认" in result
        else:
            assert "发送失败" in result or "拦截" in result
        assert plugin._reserve("100")[0] is (status in {"failed", "blocked"})

    for status in ("sent", "failed", "blocked", "unknown"):
        asyncio.run(run(status))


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
    result = asyncio.run(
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
    assert isinstance(result, str) and "参考图" in result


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


_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _image_node_config():
    return {
        "nodes": [
            {
                "name": "image",
                "kind": "openai_image",
                "url": "https://api.example.com/v1",
                "api_key": "k",
                "model": "image-model",
            }
        ],
        "chain_text2img": "image",
    }


def test_on_message_prefers_normalized_event_message():
    plugin = _plugin({"usable_users": ["100"]})
    captured = {}

    async def fake_draw(user, destination, mode, prompt, urls):
        captured["urls"] = urls
        return None

    plugin._draw = fake_draw
    data_uri = "data:image/png;base64," + base64.b64encode(_PNG_1X1).decode("ascii")
    event = FakeEvent(
        user_id=100,
        message=[
            {"type": "text", "data": {"text": "/画 a cat"}},
            {"type": "image", "data": {"url": data_uri}},
        ],
    )
    # 宿主归一化只更新 event.message；raw_event 仍是未归一化的旧消息。
    stale_raw = {"message": [{"type": "text", "data": {"text": "/画 a cat"}}]}
    assert asyncio.run(plugin.on_message("bot", event, stale_raw)) == (True, None)
    assert captured["urls"] == (data_uri,)


def test_data_uri_reference_reaches_provider_as_edit():
    plugin = _plugin(_image_node_config())
    plugin.session = object()
    plugin._ws = FakeWS()
    captured = {}

    async def fake_generate(session, node, mode, prompt, refs, options):
        captured["mode"] = mode
        captured["refs"] = refs
        return types.SimpleNamespace(kind="image", data=_PNG_1X1, extension="png")

    original = adapter.generate
    adapter.generate = fake_generate
    try:
        data_uri = "data:image/png;base64," + base64.b64encode(_PNG_1X1).decode("ascii")
        node = plugin.config.nodes[0]
        result = asyncio.run(
            plugin._generate(
                ("bot", "private", "100"),
                "image",
                "a cat",
                (data_uri,),
                plugin.config,
                {"image": node},
                [node],
            )
        )
    finally:
        adapter.generate = original

    assert result is True
    assert captured["mode"] == "edit"
    assert captured["refs"] == [_PNG_1X1]


def test_invalid_data_uri_returns_reference_error():
    plugin = _plugin(_image_node_config())
    plugin.session = object()
    result = asyncio.run(
        plugin._generate(
            ("bot", "private", "100"),
            "image",
            "a cat",
            ("data:image/png;base64,not-valid-base64!!!",),
            plugin.config,
            {},
            [],
        )
    )
    assert isinstance(result, str) and "参考图" in result


def test_parse_options_extracts_known_values_and_keeps_unknown_text():
    prompt, options = adapter.Plugin._parse_options(
        "赛博朋克猫 --size 1024x1536 --quality=high --frame_count 99 --unknown x"
    )
    assert prompt == "赛博朋克猫 --unknown x"
    assert options == {"size": "1024x1536", "quality": "high", "frame_count": 99}


def test_parse_options_rejects_invalid_values_and_keeps_them_in_prompt():
    prompt, options = adapter.Plugin._parse_options("猫 --n abc --output_format bmp")
    assert prompt == "猫 --n abc --output_format bmp"
    assert options == {}


def test_draw_applies_inline_options_and_strips_them_from_prompt():
    plugin = _plugin(_image_node_config())
    plugin.session = object()
    plugin._ws = FakeWS()
    captured = {}

    async def fake_generate(destination, mode, prompt, urls, cfg, nodes, chain, overrides, report=None):
        captured.update(prompt=prompt, overrides=overrides)
        return True

    plugin._generate = fake_generate
    result = asyncio.run(
        plugin._draw(
            "100", ("bot", "private", "100"), "image",
            "赛博朋克猫 --size 512x512 --quality high", (),
        )
    )
    assert result is None
    assert captured["prompt"] == "赛博朋克猫"
    assert captured["overrides"] == {"size": "512x512", "quality": "high"}


def test_manage_lists_and_switches_personas_by_index_name_and_id():
    plugin = _plugin(
        {
            "personas": [
                {"id": "p1", "name": "椰子", "base_prompt": "黑发", "references": []},
                {"id": "p2", "name": "星星", "base_prompt": "银发", "references": []},
            ],
            "active_persona": "p1",
            "presets": [{"name": "胶片", "prompt": "35mm film"}],
            "nodes": [
                {"name": "n1", "kind": "openai_image", "url": "https://api.example.com/v1", "api_key": "k", "model": "m"},
                {"name": "n2", "kind": "openai_image", "url": "https://api.example.com/v1", "api_key": "k", "model": "m"},
            ],
            "chain_text2img": "n1,n2",
            "admin_only_management": True,
        }
    )
    adapter.Plugin._admins = frozenset({"admin"})
    try:
        listing = plugin._manage("/人设", "", "user")
        assert "椰子" in listing and "当前" in listing
        assert "银发" in plugin._manage("/查看人设", "2", "user")
        assert "已切换人设：p2" in plugin._manage("/切换人设", "星星", "admin")
        assert "35mm film" in plugin._manage("/查看预设", "胶片", "user")
        assert "胶片" in plugin._manage("/查看预设", "", "user")
        assert "缓存未启用" in plugin._manage("/清理缓存", "", "admin")
    finally:
        adapter.Plugin._admins = frozenset()


def test_optimizer_chain_switch_changes_actual_optimizer_node():
    plugin = _plugin({
        "optimizer_enabled": True,
        "chain_optimizer": "first",
        "nodes": [
            {"name": "first", "kind": "openai_chat", "url": "https://first.example/v1", "model": "m"},
            {"name": "backup", "kind": "openai_chat", "url": "https://backup.example/v1", "model": "m"},
        ],
        "chain_text2img": "first",
    })
    plugin.session = object()
    plugin._ws = FakeWS()
    adapter.Plugin._admins = frozenset({"admin"})
    captured = []
    original_optimize = adapter.optimize
    original_generate = adapter.generate

    async def fake_optimize(session, node, prompt):
        captured.append(node.name)
        if node.name == "backup":
            raise adapter.ProviderError("test optimizer unavailable")
        return prompt

    async def fake_generate(session, node, mode, prompt, refs, options):
        return types.SimpleNamespace(kind="image", data=_PNG_1X1, extension="png", model=node.name)

    adapter.optimize = fake_optimize
    adapter.generate = fake_generate
    try:
        assert "已将 backup" in plugin._manage("/切换链路", "副脑 backup", "admin")
        result = asyncio.run(plugin._generate(
            ("bot", "private", "100"), "image", "cat", (), plugin.config,
            {node.name: node for node in plugin.config.nodes}, plugin.config.nodes, report={},
        ))
    finally:
        adapter.optimize = original_optimize
        adapter.generate = original_generate
        adapter.Plugin._admins = frozenset()

    assert result is True
    assert captured == ["backup", "first"]


def test_manage_switches_chain_by_chinese_target_and_model_index():
    plugin = _plugin(
        {
            "nodes": [
                {"name": "n1", "kind": "openai_image", "url": "https://api.example.com/v1", "api_key": "k", "model": "m"},
                {"name": "n2", "kind": "openai_image", "url": "https://api.example.com/v1", "api_key": "k", "model": "m"},
            ],
            "chain_text2img": "n1,n2",
        }
    )
    adapter.Plugin._admins = frozenset({"admin"})
    try:
        assert "已将 n2" in plugin._manage("/切换链路", "画图 n2", "admin")
        listing = plugin._manage("/切换模型", "画图", "admin")
        assert "n1" in listing and "n2" in listing
        assert "已将 n1" in plugin._manage("/切换模型", "画图 2", "admin")
        assert "没有管理权限" in plugin._manage("/切换模型", "画图", "user")
    finally:
        adapter.Plugin._admins = frozenset()


def test_switch_rejects_nodes_of_the_wrong_kind():
    plugin = _plugin(
        {
            "nodes": [
                {"name": "n1", "kind": "openai_image", "url": "https://api.example.com/v1", "api_key": "k", "model": "m"},
                {"name": "v1", "kind": "video", "url": "https://api.example.com/v1/videos", "api_key": "k", "model": "m"},
            ],
            "chain_text2img": "n1",
            "chain_video": "v1",
        }
    )
    adapter.Plugin._admins = frozenset({"admin"})
    try:
        assert "视频链路只能" in plugin._manage("/切换链路", "视频 n1", "admin")
        assert "其他链路不能" in plugin._manage("/切换链路", "画图 v1", "admin")
        listing = plugin._manage("/切换模型", "视频", "admin")
        assert "v1" in listing and "n1" not in listing
    finally:
        adapter.Plugin._admins = frozenset()


def test_draw_sends_pending_text_before_generation():
    plugin = _plugin(_image_node_config())
    plugin.session = object()
    ws = FakeWS()
    plugin._ws = ws

    async def fake_generate(destination, mode, prompt, urls, cfg, nodes, chain, overrides, report=None):
        return True

    plugin._generate = fake_generate
    result = asyncio.run(plugin._draw("100", ("bot", "private", "100"), "image", "a cat", ()))
    assert result is None
    assert ws.calls[0][3] == [{"type": "text", "data": {"text": "🎨 收到灵感，正在绘制..."}}]


def test_selfie_pending_text_contains_persona_name():
    plugin = _plugin(
        {
            **_image_node_config(),
            "chain_selfie": "image",
            "personas": [{"id": "p1", "name": "椰子", "base_prompt": "黑发", "references": []}],
            "active_persona": "p1",
        }
    )
    plugin.session = object()
    ws = FakeWS()
    plugin._ws = ws

    async def fake_generate(destination, mode, prompt, urls, cfg, nodes, chain, overrides, report=None):
        return True

    plugin._generate = fake_generate
    asyncio.run(plugin._draw("100", ("bot", "private", "100"), "selfie", "海边", ()))
    text = ws.calls[0][3][0]["data"]["text"]
    assert "椰子" in text and "自拍" in text


def test_pending_text_is_configurable_and_unknown_placeholders_survive():
    plugin = _plugin({"draw_pending_message": "开始 {command}：{prompt} {unknown}"})
    assert plugin._format_pending(plugin.config.draw_pending_message, {"command": "/画", "prompt": "猫"}) == "开始 /画：猫 {unknown}"
    assert adapter.Plugin._format_pending("", {"command": "/画"}) == ""
    assert adapter.Plugin._format_pending("坏模板 {", {}) == "坏模板 {"


def test_generate_attaches_optional_time_and_model_report():
    plugin = _plugin({**_image_node_config(), "show_generation_time": True, "show_request_model": True})
    plugin.session = object()
    ws = FakeWS()
    plugin._ws = ws

    async def fake_generate(session, node, mode, prompt, refs, options):
        return types.SimpleNamespace(kind="image", data=_PNG_1X1, extension="png", model="image-model")

    original = adapter.generate
    adapter.generate = fake_generate
    try:
        report = {}
        node = plugin.config.nodes[0]
        result = asyncio.run(
            plugin._generate(
                ("bot", "private", "100"), "image", "cat", (), plugin.config,
                {"image": node}, [node], None, report,
            )
        )
    finally:
        adapter.generate = original

    assert result is True
    message = ws.calls[0][3]
    assert message[0]["type"] == "text"
    assert "生图耗时" in message[0]["data"]["text"]
    assert "image-model" in message[0]["data"]["text"]
    assert message[1]["type"] == "image"


def test_parity_preset_colon_syntax_and_multiline_expansion(monkeypatch):
    plugin = _plugin({**_image_node_config(), "admin_only_management": False})
    plugin.session = object()
    plugin._ws = FakeWS()
    for separator in (":", "："):
        assert "已保存" in plugin._manage("/添加预设", f"胶片{separator}35mm film portrait --quality high", "100")
        assert plugin.config.presets == {"胶片": "35mm film portrait --quality high"}
    captured = {}

    async def fake_generate(destination, mode, prompt, urls, cfg, nodes, chain, overrides, report=None):
        captured.update(prompt=prompt, options=overrides)
        return True

    monkeypatch.setattr(plugin, "_generate", fake_generate)
    assert asyncio.run(plugin._draw("100", ("bot", "private", "100"), "image", "@胶片\n红裙 --quality low", ())) is None
    assert captured == {"prompt": "35mm film portrait 红裙", "options": {"quality": "low"}}


def test_parity_request_ratio_overrides_default_size(monkeypatch):
    config = _image_node_config()
    config["nodes"][0]["options"] = {"size": "1536x1024", "quality": "high"}
    plugin = _plugin(config)
    plugin.session = object()
    plugin._ws = FakeWS()
    captured = []

    async def fake_generate(session, node, mode, prompt, refs, options):
        captured.append(options)
        return types.SimpleNamespace(kind="image", data=_PNG_1X1, extension="png", model="m")

    monkeypatch.setattr(adapter, "generate", fake_generate)
    for suffix in ("", " --size 512x512"):
        assert asyncio.run(plugin._draw("100", ("bot", "private", "100"), "image", f"cat --aspect_ratio 9:16{suffix}", ())) is None
    assert captured[0] == {"quality": "high", "aspect_ratio": "9:16"}
    assert captured[1] == {"quality": "high", "aspect_ratio": "9:16", "size": "512x512"}


def test_parity_gif_intent_survives_every_image_entry_and_static_fallback(monkeypatch):
    gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")
    for mode in ("gif", "image", "selfie"):
        plugin = _plugin({
            "nodes": [{"name": name, "kind": "openai_image", "url": "https://provider.example/v1", "model": "gpt-image-2.6-flare",
                       "options": {"size": "3840x2160", "quality": "high"}} for name in ("first", "backup")],
            "chain_text2img": "first,backup", "chain_gif": "first,backup", "chain_selfie": "first,backup",
            "chain_optimizer": "first", "optimizer_enabled": True,
            "personas": [{"id": "p", "base_prompt": "固定黑发人设"}], "active_persona": "p",
        })
        plugin.session = object()
        plugin._ws = FakeWS()
        captured = []

        async def forbidden_optimizer(*args):
            raise AssertionError("GIF must bypass the static optimizer")

        async def fake_generate(session, node, provider_mode, prompt, refs, options):
            captured.append((node.name, provider_mode, prompt, options))
            is_first = node.name == "first"
            return types.SimpleNamespace(kind="image", data=_PNG_1X1 if is_first else gif,
                                         extension="png" if is_first else "gif", model=node.model)

        monkeypatch.setattr(adapter, "optimize", forbidden_optimizer)
        monkeypatch.setattr(adapter, "generate", fake_generate)
        suffix = "" if mode == "gif" else " --output_format gif"
        assert asyncio.run(plugin._draw("100", ("bot", "private", "100"), mode, "挥手后回到原姿势" + suffix, (), announce=False)) is None
        assert [item[0] for item in captured] == ["first", "backup"]
        assert all(item[1] == "gif" for item in captured)
        assert all(item[3] == {"output_format": "gif", "size": "auto", "frame_count": 9, "frame_duration_ms": 200} for item in captured)
        assert "挥手后回到原姿势" in captured[-1][2]
        if mode == "selfie":
            assert "固定黑发人设" in captured[-1][2]
        assert len(plugin._ws.calls) == 1
        encoded = plugin._ws.calls[0][3][-1]["data"]["file"].removeprefix("base64://")
        assert base64.b64decode(encoded) == gif


def test_parity_invalid_gif_parameters_and_n_fail_before_generation(monkeypatch):
    plugin = _plugin({**_image_node_config(), "chain_gif": "image", "daily_limit": 1})
    plugin.config.nodes[0].model = "gpt-image-2.6-flare"
    plugin.session = object()
    plugin._ws = FakeWS()

    async def forbidden_generate(*args):
        raise AssertionError("invalid request reached generation")

    monkeypatch.setattr(plugin, "_generate", forbidden_generate)
    for text in ("wave --frame_count 17", "wave --frame_count abc", "wave --frame_duration_ms 19", "wave --size 1023x1024", "wave --aspect_ratio 1:1"):
        result = asyncio.run(plugin._draw("100", ("bot", "private", "100"), "gif", text, ()))
        assert isinstance(result, str) and "GIF" in result
    result = asyncio.run(plugin._draw("100", ("bot", "private", "100"), "image", "cat --n 2", ()))
    assert isinstance(result, str) and "1" in result
    assert plugin.usage == {} and plugin._ws.calls == []


def test_parity_selfie_optimizer_preserves_persona_and_reference_priority(monkeypatch):
    persona_image = _PNG_1X1 + b"persona"
    persona_url = "data:image/png;base64," + base64.b64encode(persona_image).decode()
    plugin = _plugin({
        **_image_node_config(), "chain_selfie": "image", "optimizer_enabled": True, "chain_optimizer": "image",
        "personas": [{"id": "p", "base_prompt": "固定黑发", "negative_prompt": "红发", "references": [persona_url]}],
        "active_persona": "p", "max_reference_images": 8,
    })
    plugin.session = object()
    plugin._ws = FakeWS()
    optimized = []
    captured = {}

    async def fake_optimize(session, node, prompt):
        optimized.append(prompt)
        return "walking on the beach"

    async def fake_generate(session, node, mode, prompt, refs, options):
        captured.update(prompt=prompt, refs=refs)
        return types.SimpleNamespace(kind="image", data=_PNG_1X1, extension="png", model="m")

    monkeypatch.setattr(adapter, "optimize", fake_optimize)
    monkeypatch.setattr(adapter, "generate", fake_generate)
    user_refs = tuple("data:image/png;base64," + base64.b64encode(_PNG_1X1 + bytes([i])).decode() for i in range(8))
    assert asyncio.run(plugin._draw("100", ("bot", "private", "100"), "selfie", "海边散步", user_refs, announce=False)) is None
    assert optimized == ["海边散步"]
    assert "固定黑发" in captured["prompt"] and "红发" in captured["prompt"]
    assert "walking on the beach" in captured["prompt"]
    assert captured["refs"][0] == persona_image and len(captured["refs"]) == 8


def test_parity_reference_limit_matches_transport_hard_limit():
    assert adapter.PluginConfig.from_dict({"max_reference_images": 100}).max_reference_images == 8


def test_parity_tool_uses_gif_validation_without_losing_selfie(monkeypatch):
    plugin = _plugin({
        **_image_node_config(), "llm_tool_enabled": True, "chain_selfie": "image",
        "personas": [{"id": "p", "base_prompt": "fixed identity"}], "active_persona": "p",
    })
    plugin.config.nodes[0].model = "gpt-image-2.6-flare"
    plugin.session = object()
    plugin._ws = FakeWS()
    captured = {}
    gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")

    async def fake_generate(session, node, mode, prompt, refs, options):
        captured.update(mode=mode, prompt=prompt, refs=refs, options=options)
        return types.SimpleNamespace(kind="image", data=gif, extension="gif", model=node.model)

    monkeypatch.setattr(adapter, "generate", fake_generate)
    context = {"bot_id": "bot", "chat_type": "private", "chat_id": "100", "user_id": "100"}
    result = asyncio.run(plugin._tool("wave --output_format gif", "selfie", context))
    assert "发送队列" in result
    assert captured["mode"] == "gif" and "fixed identity" in captured["prompt"]
    assert captured["options"]["output_format"] == "gif"
    assert captured["refs"] == [] and len(plugin._ws.calls) == 1


def test_parity_gif_skips_incapable_chain_nodes(monkeypatch):
    config = _image_node_config()
    config["nodes"].append({"name": "native", "kind": "openai_image", "url": "https://provider.example/v1", "model": "gpt-image-2.6-flare"})
    config["chain_gif"] = "image,native"
    plugin = _plugin(config)
    plugin.session = object()
    plugin._ws = FakeWS()
    calls = []

    async def fake_generate(session, node, mode, prompt, refs, options):
        calls.append(node.name)
        return types.SimpleNamespace(kind="image", data=b"GIF89a", extension="gif", model=node.model)

    monkeypatch.setattr(adapter, "generate", fake_generate)
    assert asyncio.run(plugin._draw("100", ("bot", "private", "100"), "gif", "wave", (), announce=False)) is None
    assert calls == ["native"]


def test_parity_overlong_selfie_preserves_identity_by_refusing_generation(monkeypatch):
    plugin = _plugin({
        **_image_node_config(), "chain_selfie": "image", "daily_limit": 1, "max_prompt_chars": 10,
        "personas": [{"id": "p", "base_prompt": "long fixed identity"}], "active_persona": "p",
    })
    plugin.session = object()
    plugin._ws = FakeWS()

    async def forbidden_generate(*args):
        raise AssertionError("overlong persona reached provider")

    monkeypatch.setattr(adapter, "generate", forbidden_generate)
    result = asyncio.run(plugin._draw("100", ("bot", "private", "100"), "selfie", "wave", (), announce=False))
    assert "合计" in result
    assert plugin.usage == {} and plugin._ws.calls == []


def test_parity_invalid_request_never_fetches_references(monkeypatch):
    plugin = _plugin({**_image_node_config(), "reference_hosts": ["images.example"]})
    plugin.session = object()

    async def forbidden_fetch(*args, **kwargs):
        raise AssertionError("invalid request downloaded a reference")

    monkeypatch.setattr(adapter, "fetch_image", forbidden_fetch)
    result = asyncio.run(plugin._generate(("bot", "private", "100"), "gif", "wave", ("https://images.example/x.png",),
                                         plugin.config, {}, [], {"frame_count": 17}))
    assert "GIF" in result


def test_result_segments_are_off_by_default_and_video_always_captioned():
    plugin = _plugin(_image_node_config())
    assert plugin._result_segments(plugin.config, "image", {"elapsed": 1.2, "model": "m"}) == []

    plugin.config.show_generation_time = True
    image = plugin._result_segments(plugin.config, "image", {"elapsed": 1.25, "model": "m"})
    assert image[0]["data"]["text"] == "⏱️ 生图耗时：1.2s"

    video = plugin._result_segments(plugin.config, "video", {"elapsed": 2.0, "model": "m"})
    assert video[0]["data"]["text"].startswith("🎬 视频生成完成")
    assert "生成耗时" in video[0]["data"]["text"]
