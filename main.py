"""OmniDraw for the Mohobot public plugin API."""
from __future__ import annotations

import asyncio
import base64
import re
import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from mohobot.api import LLMTool, extract_image_urls, extract_plain_text, logger, registry, tool_schema

from .omnidraw_core.cache import CacheStore
from .omnidraw_core.config import PluginConfig
from .omnidraw_core.media import MediaValidationError, parse_data_url
from .omnidraw_core.options import is_gif_request, merge_node_options, normalize_options, supports_gif
from .omnidraw_core.providers import (
    MAX_REFERENCE_BYTES,
    MAX_REFERENCE_TOTAL,
    ProviderError,
    VideoSubmissionError,
    fetch_image,
    generate,
    new_session,
    optimize,
)

COMMANDS = {"/画": "image", "/draw": "image", "/gif": "gif", "/自拍": "selfie", "/视频": "video", "/video": "video"}
CHAINS = {"image": "text2img", "gif": "gif", "selfie": "selfie", "video": "video"}
CHAIN_ALIASES = {
    "画图": "text2img", "绘图": "text2img", "文生图": "text2img", "图片": "text2img",
    "image": "text2img", "text2img": "text2img",
    "自拍": "selfie", "selfie": "selfie",
    "gif": "gif", "动图": "gif",
    "视频": "video", "video": "video",
    "副脑": "optimizer", "优化": "optimizer", "optimizer": "optimizer",
}
MANAGEMENT = {
    "/人设", "/查看人设", "/切换人设", "/切换链路", "/切换模型",
    "/预设", "/查看预设", "/极速宏", "/添加预设", "/删除预设",
    "/清理缓存", "/万象帮助",
}
OPTION_TYPES = {
    "size": str, "quality": str, "style": str, "background": str,
    "output_format": str, "image_size": str, "aspect_ratio": str, "complexity": str,
    "n": int, "seconds": int, "frame_count": int, "frame_duration_ms": int,
    "seed": int, "top_k": int, "max_output_tokens": int,
    "max_tokens": int, "max_completion_tokens": int,
    "temperature": float, "top_p": float,
    "stream": bool, "partial_images": int, "mask": str, "output_compression": int,
}
OPTION_LIMITS = {
    "n": (1, 10), "seconds": (1, 60), "frame_count": (2, 16),
    "frame_duration_ms": (20, 2000), "seed": (0, 2**31 - 1), "top_k": (1, 200),
    "max_output_tokens": (1, 8192), "temperature": (0.0, 2.0), "top_p": (0.0, 1.0),
}
OPTION_VALUES = {
    "output_format": {"png", "jpeg", "jpg", "webp", "gif"},
}
FAILED = "生成失败，请检查节点配置或稍后重试。"
MODE_COMMANDS = {"image": "/画", "gif": "/gif", "selfie": "/自拍", "video": "/视频"}
VIDEO_DONE_TEXT = "🎬 视频生成完成"


class _SafeFormat(dict):
    """Leave unknown ``{placeholder}`` tokens intact instead of raising."""

    def __missing__(self, key):
        return "{" + key + "}"


HELP_TEXT = (
    "📖 万象画卷（Mohobot）\n"
    "/画 [提示词] [--参数 值]\n"
    "/gif [动作描述] [--frame_count 9 --frame_duration_ms 200]\n"
    "/自拍 [动作/场景] [--参数 值]\n"
    "/视频 [提示词] [--参数 值]\n"
    "/人设、/查看人设 [序号/ID/名称]\n"
    "/切换人设 [序号/ID/名称]\n"
    "/切换链路 [画图/自拍/视频/副脑] [节点ID]\n"
    "/切换模型 [画图/自拍/视频] [序号或名称]\n"
    "/查看预设 [预设名]、/添加预设、/删除预设\n"
    "/清理缓存、/万象帮助\n"
    "提示：带参考图自动图生图；视频需配置大于 0 的轮询间隔。"
)


class Plugin:
    """文生图、图生图、GIF、视频与人设自拍。"""

    global_triggers = set(COMMANDS) | MANAGEMENT | {"/omnidraw"}
    _ws = None
    _data_dir = None
    _admins = frozenset()
    _supervisor = None

    @classmethod
    def inject_ws_server(cls, ws_server):
        cls._ws = ws_server

    @classmethod
    def inject_plugin_data_dir(cls, path):
        cls._data_dir = path

    @classmethod
    def inject_admin_ids(cls, ids):
        cls._admins = frozenset(map(str, ids))

    @classmethod
    def inject_task_supervisor(cls, supervisor):
        cls._supervisor = supervisor

    def __init__(self):
        self.plugin_config = {}
        self.config = PluginConfig()
        self.session = None
        self.cache = None
        self.video_tasks = set()
        self.slots = asyncio.Semaphore(4)
        self.usage = {}
        self.usage_day = None

    def on_config_update(self, config):
        self.plugin_config = dict(config or {})
        self.config = PluginConfig.from_dict(self.plugin_config)
        if self._data_dir is not None:
            cache_root = getattr(self.cache, "root", None)
            if self.cache is None or cache_root is None or cache_root.name != self.config.cache_directory:
                self.cache = CacheStore(
                    self._data_dir,
                    max_mb=self.config.cache_max_mb,
                    ttl_hours=self.config.cache_ttl_hours,
                    directory_name=self.config.cache_directory,
                )
                self.cache.cleanup()
            else:
                self.cache.max_bytes = self.config.cache_max_mb * 1024 * 1024
                self.cache.ttl_hours = self.config.cache_ttl_hours

    async def on_startup(self):
        self.on_config_update(self.plugin_config)
        if self._data_dir is not None and self.cache is None:
            self.cache = CacheStore(
                self._data_dir,
                max_mb=self.config.cache_max_mb,
                ttl_hours=self.config.cache_ttl_hours,
                directory_name=self.config.cache_directory,
            )
            self.cache.cleanup()
        if self.config.llm_tool_enabled:
            registry.register(LLMTool(tool_schema(
                "omnidraw_draw", "在当前会话生成并发送图片、自拍、GIF 或视频。",
                {"prompt": {"type": "string"}, "mode": {"type": "string", "enum": list(CHAINS)}},
                ["prompt"],
            ), self._tool, context_aware=True))
        if self.session is None or self.session.closed:
            self.session = new_session()

    async def on_shutdown(self):
        tasks = tuple(self.video_tasks)
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.session is not None:
            await self.session.close()
            self.session = None

    def _allowed(self, user):
        cfg = self.config
        return bool(user and user not in cfg.blocked_users and (
            not cfg.usable_users or user in cfg.usable_users or user in self._admins
        ))

    def _reserve(self, user):
        cfg = self.config
        if not cfg.daily_limit or user in cfg.allowed_users or user in self._admins:
            return True, None
        today = datetime.now(timezone.utc).date()
        if today != self.usage_day:
            self.usage.clear()
            self.usage_day = today
        count = self.usage.get(user, 0)
        if count >= cfg.daily_limit:
            return False, None
        self.usage[user] = count + 1
        return True, today

    def _refund(self, user, day):
        if day is not None and day == self.usage_day:
            count = self.usage.get(user, 0)
            if count <= 1:
                self.usage.pop(user, None)
            else:
                self.usage[user] = count - 1

    async def on_message(self, bot_id, event, raw_event):
        # 优先使用宿主的 event.message: message_handler 会把无 url 的图片段
        # 归一化成 data URI, 也可能按私聊图片限流剥离图片段; raw_event 里的
        # 原始 message 不反映这些处理, 直接使用会漏图或绕过限流。
        message = getattr(event, "message", None)
        if not message and isinstance(raw_event, dict):
            message = raw_event.get("message", [])
        words = extract_plain_text(message).split(maxsplit=1)
        if not words:
            return False, None
        command, *args = words
        prompt = args[0] if args else ""
        # 兼容上游的紧凑写法: /查看预设胶片少女、/查看预设[胶片少女]。
        compact = command
        for prefix in ("/查看预设[", "/查看预设"):
            if compact.startswith(prefix) and compact not in MANAGEMENT:
                rest = compact[len(prefix):].strip()
                if rest.endswith("]") and prefix.endswith("["):
                    rest = rest[:-1]
                prompt = " ".join(part for part in (rest, prompt) if part).strip()
                command = "/查看预设"
                break
        mode = COMMANDS.get(command)
        if mode is None and command not in MANAGEMENT and command != "/omnidraw":
            return False, None
        user = str(event.user_id)
        if not self._allowed(user):
            return True, "你没有使用万象画卷的权限。"
        if command in {"/omnidraw", "/万象帮助"}:
            return True, HELP_TEXT
        if command in MANAGEMENT:
            return True, self._manage(command, prompt, user)
        if not prompt:
            return True, f"用法：{command} <提示词> [--参数 值]"
        group = getattr(event, "group_id", None)
        destination = (bot_id, "group" if group else "private", str(group or user))
        return True, await self._draw(
            user, destination, mode, prompt, tuple(extract_image_urls(message)),
        )

    async def _tool(self, prompt: str, mode: str = "image", context: dict[str, Any] | None = None):
        if not self.config.llm_tool_enabled:
            return "万象画卷工具未启用。"
        if not isinstance(prompt, str) or not prompt.strip() or mode not in tuple(CHAINS):
            return "请提供有效的提示词和媒体类型。"
        context = context or {}
        user = str(context.get("user_id") or "")
        bot = context.get("bot_id")
        kind = context.get("chat_type")
        chat = str(context.get("chat_id") or "")
        if not bot or kind not in ("group", "private") or not user.isdecimal() or not chat.isdecimal():
            return "当前对话缺少发送上下文。"
        if (kind == "private" and chat != user) or not self._allowed(user):
            return "当前用户无权生成。"
        return await self._draw(user, (bot, kind, chat), mode, prompt.strip(), (), announce=False) or "结果已交给聊天发送队列。"

    def _manage(self, command, arg, user):
        cfg = self.config
        if command == "/万象帮助":
            return HELP_TEXT
        if command == "/人设":
            lines = [f"当前人设：{cfg.active_persona or '未选择'}"]
            if cfg.personas:
                for index, (key, persona) in enumerate(cfg.personas.items(), 1):
                    mark = "（当前）" if key == cfg.active_persona else ""
                    refs = f"，参考图 {len(persona.references)} 张" if persona.references else ""
                    lines.append(f"{index}. {key}（{persona.name}）{mark}{refs}")
            else:
                lines.append("可用人设：无")
            return "\n".join(lines)
        if command == "/查看人设":
            selector = arg or cfg.active_persona
            if not selector:
                return "请指定人设，先运行 /人设 查看列表。"
            key = self._find_persona(selector)
            if key is None:
                return "找不到该人设。"
            persona = cfg.personas[key]
            lines = [f"人设：{key}（{persona.name}）", f"基础描述：{persona.prompt or '无'}"]
            if persona.negative_prompt:
                lines.append(f"负面提示词：{persona.negative_prompt}")
            lines.append(f"参考图：{len(persona.references)} 张")
            return "\n".join(lines)
        if command in {"/预设", "/极速宏"}:
            return "可用预设：" + ("、".join(cfg.presets) or "无")
        if command == "/查看预设":
            if not arg:
                return "可用预设：" + ("、".join(cfg.presets) or "无")
            if arg not in cfg.presets:
                return "找不到该预设。"
            return f"预设：{arg}\n提示词：{cfg.presets[arg]}"
        if command == "/清理缓存":
            if cfg.admin_only_management and user not in self._admins:
                return "没有管理权限。"
            if self.cache is None:
                return "缓存未启用。"
            return f"已清理 {self.cache.clear()} 个缓存文件。"
        if cfg.admin_only_management and user not in self._admins:
            return "没有管理权限。"
        if command == "/切换人设":
            key = self._find_persona(arg)
            if key is None:
                return "找不到该人设。"
            cfg.active_persona = key
            return f"已切换人设：{key}（{cfg.personas[key].name}）"
        parts = arg.split(maxsplit=1)
        if command == "/切换链路":
            if len(parts) != 2:
                return "用法：/切换链路 <画图|自拍|gif|视频|副脑> <节点ID>"
            chain = CHAIN_ALIASES.get(parts[0].strip().lower())
            node = parts[1].strip()
            if chain is None:
                return "未知链路目标。"
            nodes = self._nodes(cfg)
            if node not in nodes:
                return "找不到已启用的节点。"
            if (chain == "video") != (nodes[node].kind == "video"):
                return "视频链路只能选择 video 节点，其他链路不能选择 video 节点。"
            cfg.chains[chain] = [node, *(n for n in cfg.chains.get(chain, ()) if n != node)]
            return f"已将 {node} 设为 {chain} 首选节点。"
        if command == "/切换模型":
            if not parts:
                targets = "、".join(dict.fromkeys(CHAINS.values()))
                return f"可用目标：{targets}\n用法：/切换模型 <目标> [序号或名称]"
            chain = CHAIN_ALIASES.get(parts[0].strip().lower())
            if chain is None:
                return "未知链路目标。"
            nodes = self._nodes(cfg)
            active = [
                name for name in cfg.chains.get(chain, ())
                if name in nodes and (chain == "video") == (nodes[name].kind == "video")
            ]
            if len(parts) == 1:
                if not active:
                    return f"{chain} 链路没有可用节点。"
                lines = [f"{chain} 链路节点："]
                lines += [
                    f"{index}. {name}{'（当前首选）' if index == 1 else ''}"
                    for index, name in enumerate(active, 1)
                ]
                return "\n".join(lines)
            selector = parts[1].strip()
            chosen = None
            if selector.isdigit() and 1 <= int(selector) <= len(active):
                chosen = active[int(selector) - 1]
            elif selector in active:
                chosen = selector
            if chosen is None:
                return "找不到该链路节点。"
            cfg.chains[chain] = [chosen, *(n for n in cfg.chains.get(chain, ()) if n != chosen)]
            return f"已将 {chosen} 设为 {chain} 首选节点。"
        if command == "/添加预设":
            colon_form = re.fullmatch(r"([^\s:：]+)\s*[:：]\s*(.+)", arg.strip(), re.DOTALL)
            parts = list(colon_form.groups()) if colon_form else arg.split(maxsplit=1)
            if len(parts) != 2 or not parts[0] or not parts[1].strip() or len(parts[0]) > 120 or len(parts[1]) > cfg.max_prompt_chars:
                return "用法：/添加预设 <名称> <提示词>（也支持 名称:提示词）"
            cfg.presets[parts[0]] = parts[1]
            return f"已保存预设：{parts[0]}"
        if command == "/删除预设":
            return f"已删除预设：{arg}" if cfg.presets.pop(arg, None) is not None else "找不到该预设。"
        return HELP_TEXT

    def _find_persona(self, selector):
        cfg = self.config
        if not selector:
            return None
        if selector in cfg.personas:
            return selector
        for key, persona in cfg.personas.items():
            if selector in {persona.id, persona.name}:
                return key
        if selector.isdigit():
            keys = list(cfg.personas)
            index = int(selector) - 1
            if 0 <= index < len(keys):
                return keys[index]
        return None

    @staticmethod
    def _convert_option(key, value):
        kind = OPTION_TYPES[key]
        if kind is bool:
            text = str(value).strip().lower()
            return {"true": True, "false": False, "1": True, "0": False}.get(text)
        try:
            converted = kind(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if kind is int:
            if key in {"frame_count", "frame_duration_ms", "partial_images"}:
                return converted
            low, high = OPTION_LIMITS.get(key, (1, 1_000_000))
            return max(low, min(high, converted))
        if kind is float:
            if converted != converted or abs(converted) == float("inf"):
                return None
            low, high = OPTION_LIMITS.get(key, (0.0, 1_000.0))
            return max(low, min(high, converted))
        if not converted or len(converted) > 256:
            return None
        allowed = OPTION_VALUES.get(key)
        if allowed and converted.lower() not in allowed:
            return None
        return converted

    @classmethod
    def _parse_options(cls, text):
        """Split trailing ``--key value`` options from a prompt.

        Unknown options and invalid values stay in the prompt instead of being
        silently dropped, matching how a user's literal text is preserved.
        """
        tokens = text.split()
        prompt_parts: list[str] = []
        options: dict[str, Any] = {}
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.startswith("--") and len(token) > 2:
                key, separator, inline = token[2:].partition("=")
                value = inline if separator else None
                consumed = 1
                if value is None and index + 1 < len(tokens) and not tokens[index + 1].startswith("--"):
                    value = tokens[index + 1]
                    consumed = 2
                if key == "stream" and value is None:
                    value = "true"
                converted = None
                if key in OPTION_TYPES and value is not None:
                    converted = cls._convert_option(key, value)
                if key in {"frame_count", "frame_duration_ms"}:
                    options[key] = converted if converted is not None else (value or "")
                    index += consumed
                    continue
                if converted is not None:
                    options[key] = converted
                    index += consumed
                    continue
                # Unknown key or invalid value: keep the literal text instead of
                # silently dropping what the user typed.
                prompt_parts.append(f"{token} {value}" if consumed == 2 else token)
                index += consumed
                continue
            prompt_parts.append(token)
            index += 1
        return " ".join(prompt_parts).strip(), options

    @staticmethod
    def _nodes(cfg):
        return {n.name: n for n in cfg.nodes if n.name and n.enabled and n.url and n.model}

    @classmethod
    def _chain_for(cls, cfg, mode):
        nodes = cls._nodes(cfg)
        chain_name = CHAINS[mode]
        want_video = chain_name == "video"
        return [
            nodes[name] for name in cfg.chains.get(chain_name, ())
            if name in nodes and (nodes[name].kind == "video") == want_video
        ]

    async def _draw(self, user, destination, mode, prompt, urls, overrides=None, *, announce=True):
        cfg = self.config
        if not self.session or not self._ws:
            return "插件服务尚未就绪。"
        if len(prompt) > cfg.max_prompt_chars:
            return f"提示词最多 {cfg.max_prompt_chars} 字。"
        nodes = self._nodes(cfg)
        chain = self._chain_for(cfg, mode)
        if not chain:
            return "请先配置该功能的节点链路。"
        if mode == "video":
            if not cfg.polling_interval_seconds:
                return "请先设置大于 0 的视频轮询间隔。"
            if self._supervisor is None or self._supervisor.stopping or len(self.video_tasks) >= 4:
                return "视频任务暂不可用，请稍后重试。"
        if mode == "selfie" and cfg.active_persona not in cfg.personas:
            return "请先选择人设。"
        parts = prompt.split(maxsplit=1)
        preset = parts[0] if parts else ""
        text = parts[1] if len(parts) > 1 else ""
        if preset.startswith("@"):
            if preset[1:] not in cfg.presets:
                return "找不到该预设。"
            prompt = f"{cfg.presets[preset[1:]]}\n{text}".strip()
        prompt, inline_options = self._parse_options(prompt)
        options = dict(overrides or {})
        options.update(inline_options)
        try:
            options = normalize_options(options, force_gif=mode == "gif")
        except ValueError as exc:
            return str(exc)
        if not prompt:
            return "请提供提示词。"
        if is_gif_request(options):
            chain = [node for node in chain if supports_gif(node.kind, node.model)]
            if not chain:
                return "该链路没有支持原生 GIF 的节点；请配置 gpt-image-2.6-sunburst/flare Images 节点。"
        persona_name = ""
        report: dict[str, Any] = {}
        if mode == "selfie":
            persona = replace(cfg.personas[cfg.active_persona])
            report["persona"] = persona
            persona_name = persona.name or cfg.active_persona
            urls = persona.references + tuple(urls)
        allowed, day = self._reserve(user)
        if not allowed:
            return "今日生成次数已用完。"

        if announce and mode != "video":
            template = cfg.selfie_pending_message if mode == "selfie" else cfg.draw_pending_message
            pending = self._format_pending(
                template,
                {
                    "command": MODE_COMMANDS.get(mode, ""),
                    "prompt": prompt,
                    "ref_count": len(urls),
                    "persona_name": persona_name,
                },
            )
            if pending:
                await self._send(destination, [{"type": "text", "data": {"text": pending}}])

        started = False

        async def run():
            nonlocal started
            started = True
            sent = False
            try:
                result = await self._generate(
                    destination, mode, prompt, urls, cfg, nodes, chain, options, report,
                )
                sent = result is True
                if sent:
                    return True
                reason = result if isinstance(result, str) else FAILED
                if mode == "video" and not report.get("delivery_unknown"):
                    await self._send(destination, reason)
                return reason
            except Exception as exc:  # noqa: BLE001 - 单次失败不应打断消息链
                logger.warning("OmniDraw generation error: {}", type(exc).__name__)
                if mode == "video":
                    await self._send(destination, FAILED)
                return FAILED
            finally:
                if not sent and not report.get("video_submitted") and not report.get("delivery_unknown"):
                    self._refund(user, day)

        if mode != "video":
            result = await run()
            return None if result is True else result
        job = run()
        try:
            task = self._supervisor.create_task(job, name="omnidraw:video", owner="plugins")
        except RuntimeError:
            job.close()
            self._refund(user, day)
            return "视频任务服务正在关闭。"
        self.video_tasks.add(task)

        def settled(done):
            self.video_tasks.discard(done)
            # A task cancelled before its first instruction never enters finally.
            if not started:
                self._refund(user, day)

        task.add_done_callback(settled)
        return "视频任务已加入队列，完成后会发到当前会话。"

    async def _generate(self, destination, mode, prompt, urls, cfg, nodes, chain, overrides=None, report=None) -> bool | str:
        """Return True when media was sent, otherwise a user-facing reason."""
        session = self.session
        if session is None:
            return "插件服务尚未就绪。"
        async with self.slots:
            started_at = time.perf_counter()
            try:
                requested = normalize_options(overrides or {}, force_gif=mode == "gif")
            except ValueError as exc:
                return str(exc)
            gif_requested = is_gif_request(requested)
            refs: list[bytes] = []
            remaining = MAX_REFERENCE_TOTAL
            for url in tuple(dict.fromkeys(urls))[: cfg.max_reference_images]:
                if not remaining:
                    break
                if not isinstance(url, str):
                    continue
                if url.startswith("data:"):
                    # OneBot 实现（或宿主图片归一化）只给 base64 时，
                    # extract_image_urls 返回 data URI，不能再当 HTTPS URL 抓取。
                    try:
                        _mime, data = parse_data_url(url)
                    except (MediaValidationError, ValueError):
                        logger.warning("OmniDraw reference data URL rejected")
                        continue
                    if not data or len(data) > min(remaining, MAX_REFERENCE_BYTES):
                        logger.warning("OmniDraw reference image exceeds the size limit")
                        continue
                elif cfg.reference_hosts:
                    try:
                        data = await fetch_image(
                            session,
                            url,
                            cfg.reference_hosts,
                            max_bytes=min(remaining, MAX_REFERENCE_BYTES),
                        )
                    except ProviderError as exc:
                        logger.warning("OmniDraw reference fetch failed: {}", exc)
                        continue
                else:
                    logger.warning("OmniDraw reference host allowlist is empty")
                    continue
                refs.append(data)
                remaining -= len(data)
            if urls and not refs:
                return "参考图无法读取：请检查图片格式、来源或 reference_hosts 白名单。"
            provider_mode = "gif" if gif_requested else (("edit" if refs else "image") if mode in {"image", "selfie"} else mode)
            prompt = prompt[: cfg.max_prompt_chars]
            if cfg.optimizer_enabled and not gif_requested:
                names = cfg.chains.get("optimizer", ())
                if not names and cfg.optimizer_node:
                    names = [cfg.optimizer_node]
                for name in names:
                    if name not in nodes:
                        continue
                    try:
                        prompt = (await optimize(session, nodes[name], prompt))[: cfg.max_prompt_chars]
                        break
                    except ProviderError as exc:
                        logger.warning("OmniDraw optimizer failed: {}", exc)
            persona = report.get("persona") if report is not None else None
            if mode == "selfie" and persona is not None:
                prompt = "\n".join(filter(None, (persona.prompt, prompt)))
                if persona.negative_prompt:
                    prompt += f"\n避免：{persona.negative_prompt}"
                if len(prompt) > cfg.max_prompt_chars:
                    return f"人设与提示词合计最多 {cfg.max_prompt_chars} 字，请缩短人设或本次描述。"
            for node in chain:
                if (mode == "video") != (node.kind == "video"):
                    continue
                if gif_requested and not supports_gif(node.kind, node.model):
                    continue
                try:
                    options = merge_node_options(node.extra.get("options"), requested)
                except ValueError:
                    logger.warning("OmniDraw node {} has invalid default options", node.name)
                    continue
                if mode == "video":
                    node = replace(node, extra={**node.extra, "poll_interval": cfg.polling_interval_seconds,
                                                "poll_timeout": cfg.polling_timeout_seconds,
                                                "poll_max_attempts": cfg.polling_max_attempts})
                try:
                    media = await generate(session, node, provider_mode, prompt, refs, options)
                    if mode == "video" and report is not None:
                        report["video_submitted"] = True
                    if is_gif_request(options) and media.extension != "gif":
                        raise ProviderError("Provider did not return a GIF")
                except VideoSubmissionError as exc:
                    logger.warning("OmniDraw video task on {} needs recovery: {}", node.name, exc)
                    # Accepted and ambiguous submissions both keep the quota reservation:
                    # the provider may have created a billable task before the response failed.
                    if report is not None:
                        report["video_submitted"] = True
                    return str(exc)
                except ProviderError as exc:
                    logger.warning("OmniDraw node {} failed: {}", node.name, exc)
                    continue
                except Exception as exc:  # noqa: BLE001 - 换下一个节点
                    logger.warning("OmniDraw node {} error: {}", node.name, type(exc).__name__)
                    continue
                if self.cache is not None and self.cache.max_bytes:
                    try:
                        self.cache.save(media.data)
                    except (OSError, ValueError):
                        logger.warning("OmniDraw media cache write failed")
                if report is not None:
                    report["elapsed"] = time.perf_counter() - started_at
                    report["model"] = media.model
                encoded = base64.b64encode(media.data).decode("ascii")
                segments = self._result_segments(cfg, mode, report or {})
                segments.append({"type": media.kind, "data": {"file": f"base64://{encoded}"}})
                delivery = await self._send(destination, segments)
                if delivery == "sent":
                    return True
                if delivery == "unknown":
                    if report is not None:
                        report["delivery_unknown"] = True
                    return "媒体已生成，但宿主未能确认是否送达；请检查会话消息后再决定是否重试。"
                return "生成成功但发送失败，请检查 OneBot 连接后重试。"
            return FAILED

    @staticmethod
    def _format_pending(template, values):
        text = template.strip() if isinstance(template, str) else ""
        if not text:
            return ""
        try:
            return text.format_map(_SafeFormat(values)).strip()
        except (KeyError, IndexError, ValueError):
            return text

    @classmethod
    def _result_segments(cls, cfg, mode, report):
        """Build optional text-report segments sent in the same message as media."""
        elapsed = report.get("elapsed")
        model = report.get("model")
        lines = []
        if cfg.show_generation_time and isinstance(elapsed, (int, float)):
            label = "生成耗时" if mode == "video" else "生图耗时"
            lines.append(f"⏱️ {label}：{max(0.0, float(elapsed)):.1f}s")
        if cfg.show_request_model and isinstance(model, str) and model.strip():
            lines.append(f"🤖 请求模型：{model.strip()}")
        if mode == "video":
            caption = VIDEO_DONE_TEXT
            if lines:
                caption += "\n" + "\n".join(lines)
            return [{"type": "text", "data": {"text": caption}}]
        if not lines:
            return []
        return [{"type": "text", "data": {"text": "\n".join(lines)}}]

    async def _send(self, destination, message):
        bot, kind, chat = destination
        status_send = getattr(self._ws, "send_message_with_status", None)
        if callable(status_send):
            try:
                result = await status_send(bot, kind, chat, message, source="plugin:omnidraw")
            except Exception as exc:
                logger.warning("OmniDraw send failed: {}", type(exc).__name__)
                return "failed"
            status = getattr(result, "status", None)
            if status in {"sent", "failed", "blocked", "unknown"}:
                return status
            return "unknown"
        send = self._ws.send_group_msg if kind == "group" else self._ws.send_private_msg
        try:
            await send(bot, chat, message, source="plugin:omnidraw")
        except Exception as exc:
            logger.warning("OmniDraw send failed: {}", type(exc).__name__)
            return "failed"
        # Legacy hosts do not expose whether a message was actually dispatched.
        return "unknown"
