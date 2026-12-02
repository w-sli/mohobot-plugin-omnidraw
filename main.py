"""OmniDraw for the Mohobot public plugin API."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from mohobot.api import LLMTool, extract_image_urls, extract_plain_text, logger, registry, tool_schema

from .omnidraw_core.cache import CacheStore
from .omnidraw_core.config import PluginConfig
from .omnidraw_core.providers import (
    MAX_REFERENCE_BYTES,
    MAX_REFERENCE_TOTAL,
    ProviderError,
    fetch_image,
    generate,
    new_session,
    optimize,
)

COMMANDS = {"/画": "image", "/draw": "image", "/gif": "gif", "/自拍": "selfie", "/视频": "video", "/video": "video"}
CHAINS = {"image": "text2img", "gif": "gif", "selfie": "selfie", "video": "video"}
MANAGEMENT = {"/人设", "/切换人设", "/切换链路", "/切换模型", "/预设", "/添加预设", "/删除预设"}
FAILED = "生成失败，请检查节点配置或稍后重试。"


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
        message = raw_event.get("message", event.message)
        words = extract_plain_text(message).split(maxsplit=1)
        if not words:
            return False, None
        command, *args = words
        prompt = args[0] if args else ""
        mode = COMMANDS.get(command)
        if mode is None and command not in MANAGEMENT and command != "/omnidraw":
            return False, None
        user = str(event.user_id)
        if not self._allowed(user):
            return True, "你没有使用万象画卷的权限。"
        if command == "/omnidraw":
            return True, "用法：/画、/gif、/自拍、/视频、/人设、/预设"
        if command in MANAGEMENT:
            return True, self._manage(command, prompt, user)
        if not prompt:
            return True, f"用法：{command} <提示词>"
        group = getattr(event, "group_id", None)
        destination = (bot_id, "group" if group else "private", str(group or user))
        return True, await self._draw(user, destination, mode, prompt, tuple(extract_image_urls(message)))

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
        return await self._draw(user, (bot, kind, chat), mode, prompt.strip(), ()) or "结果已交给聊天发送队列。"

    def _manage(self, command, arg, user):
        cfg = self.config
        if command == "/人设":
            entries = "、".join(f"{key}（{persona.name}）" for key, persona in cfg.personas.items())
            return f"当前人设：{cfg.active_persona or '未选择'}\n可用人设：{entries or '无'}"
        if command == "/预设":
            return "可用预设：" + ("、".join(cfg.presets) or "无")
        if cfg.admin_only_management and user not in self._admins:
            return "没有管理权限。"
        if command == "/切换人设":
            if arg not in cfg.personas:
                return "找不到该人设。"
            cfg.active_persona = arg
            return f"已切换人设：{arg}"
        parts = arg.split(maxsplit=1)
        if command in {"/切换链路", "/切换模型"}:
            if len(parts) != 2 or parts[0] not in CHAINS.values():
                return f"用法：{command} <text2img|selfie|gif|video> <节点ID>"
            chain, node = parts
            if node not in self._nodes(cfg):
                return "找不到已启用的节点。"
            cfg.chains[chain] = [node, *(n for n in cfg.chains.get(chain, ()) if n != node)]
            return f"已将 {node} 设为 {chain} 首选节点。"
        if command == "/添加预设":
            if len(parts) != 2 or len(parts[0]) > 120 or len(parts[1]) > cfg.max_prompt_chars:
                return "用法：/添加预设 <名称> <提示词>"
            cfg.presets[parts[0]] = parts[1]
            return f"已保存预设：{parts[0]}"
        return f"已删除预设：{arg}" if cfg.presets.pop(arg, None) is not None else "找不到该预设。"

    @staticmethod
    def _nodes(cfg):
        return {n.name: n for n in cfg.nodes if n.name and n.enabled and n.url and n.model}

    async def _draw(self, user, destination, mode, prompt, urls):
        cfg = self.config
        if not self.session or not self._ws:
            return "插件服务尚未就绪。"
        if len(prompt) > cfg.max_prompt_chars:
            return f"提示词最多 {cfg.max_prompt_chars} 字。"
        nodes = self._nodes(cfg)
        chain = [nodes[name] for name in cfg.chains.get(CHAINS[mode], ()) if name in nodes]
        if not chain:
            return "请先配置该功能的节点链路。"
        if mode == "video":
            if not cfg.polling_interval_seconds:
                return "请先设置大于 0 的视频轮询间隔。"
            if self._supervisor is None or self._supervisor.stopping or len(self.video_tasks) >= 4:
                return "视频任务暂不可用，请稍后重试。"
        if mode == "selfie" and cfg.active_persona not in cfg.personas:
            return "请先选择人设。"
        preset, _, text = prompt.partition(" ")
        if preset.startswith("@"):
            if preset[1:] not in cfg.presets:
                return "找不到该预设。"
            prompt = f"{cfg.presets[preset[1:]]}\n{text}".strip()
        if mode == "selfie":
            persona = cfg.personas[cfg.active_persona]
            prompt = "\n".join(filter(None, (persona.prompt, prompt)))
            if persona.negative_prompt:
                prompt += f"\n避免：{persona.negative_prompt}"
            urls += persona.references
        allowed, day = self._reserve(user)
        if not allowed:
            return "今日生成次数已用完。"

        started = False

        async def run():
            nonlocal started
            started = True
            sent = False
            try:
                sent = await self._generate(destination, mode, prompt, urls, cfg, nodes, chain)
                if mode == "video" and not sent:
                    await self._send(destination, FAILED)
                return sent
            finally:
                if not sent:
                    self._refund(user, day)

        if mode != "video":
            return None if await run() else FAILED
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

    async def _generate(self, destination, mode, prompt, urls, cfg, nodes, chain):
        async with self.slots:
            session = self.session
            if session is None:
                return False
            refs = []
            remaining = MAX_REFERENCE_TOTAL
            for url in tuple(dict.fromkeys(urls))[:cfg.max_reference_images]:
                if not cfg.reference_hosts or not remaining:
                    return False
                try:
                    data = await fetch_image(
                        session,
                        url,
                        cfg.reference_hosts,
                        max_bytes=min(remaining, MAX_REFERENCE_BYTES),
                    )
                except ProviderError:
                    return False
                refs.append(data)
                remaining -= len(data)
            provider_mode = ("edit" if refs else "image") if mode in {"image", "selfie"} else mode
            prompt = prompt[:cfg.max_prompt_chars]
            if cfg.optimizer_enabled:
                names = [cfg.optimizer_node] if cfg.optimizer_node else cfg.chains.get("optimizer", ())
                for name in names:
                    if name not in nodes:
                        continue
                    try:
                        prompt = (await optimize(session, nodes[name], prompt))[:cfg.max_prompt_chars]
                        break
                    except ProviderError as exc:
                        logger.warning("OmniDraw optimizer failed: {}", exc)
            for node in chain:
                if (mode == "video") != (node.kind == "video"):
                    continue
                raw_options = node.extra.get("options")
                options = dict(raw_options) if isinstance(raw_options, dict) else {}
                if mode == "gif":
                    options["output_format"] = "gif"
                if mode == "video":
                    node = replace(node, extra={**node.extra, "poll_interval": cfg.polling_interval_seconds,
                                                "poll_timeout": cfg.polling_timeout_seconds,
                                                "poll_max_attempts": cfg.polling_max_attempts})
                try:
                    media = await generate(session, node, provider_mode, prompt, refs, options)
                    if mode == "gif" and media.extension != "gif":
                        raise ProviderError("Provider did not return a GIF")
                except ProviderError as exc:
                    logger.warning("OmniDraw node {} failed: {}", node.name, exc)
                    continue
                if self.cache is not None and self.cache.max_bytes:
                    try:
                        self.cache.save(media.data)
                    except (OSError, ValueError):
                        logger.warning("OmniDraw media cache write failed")
                encoded = base64.b64encode(media.data).decode("ascii")
                return await self._send(destination, [{"type": media.kind, "data": {"file": f"base64://{encoded}"}}])
            return False

    async def _send(self, destination, message):
        bot, kind, chat = destination
        send = self._ws.send_group_msg if kind == "group" else self._ws.send_private_msg
        try:
            await send(bot, chat, message, source="plugin:omnidraw")
        except Exception as exc:
            logger.warning("OmniDraw send failed: {}", type(exc).__name__)
            return False
        return True
