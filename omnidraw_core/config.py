"""Typed, dependency-free configuration models for the OmniDraw plugin.

The models deliberately keep credentials optional and disable remote nodes and
optimizers unless explicitly configured. ``from_dict`` methods tolerate common
JSON representation mistakes while returning bounded, predictable values.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from typing import Any, Mapping


def _mapping(value: Any) -> Mapping[str, Any]:
    """Return a mapping or an empty mapping for malformed JSON values."""
    return value if isinstance(value, Mapping) else {}


def _text(value: Any, default: str = "", *, limit: int = 4096) -> str:
    """Normalize a string-like value without accepting arbitrary objects."""
    if not isinstance(value, str):
        return default
    return value.strip()[:limit]


def _bool(value: Any, default: bool = False) -> bool:
    """Parse JSON booleans and familiar textual/numeric representations."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "1", "on"}:
            return True
        if normalized in {"false", "no", "0", "off"}:
            return False
    return default


def _number(value: Any, default: int, *, minimum: int = 0, maximum: int = 2**31 - 1) -> int:
    """Convert finite numeric values to a clamped integer."""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number):
        return default
    return max(minimum, min(maximum, int(number)))


def _real(value: Any, default: float, *, minimum: float = 0.0, maximum: float = 2**31 - 1) -> float:
    """Convert finite numeric input to a bounded float."""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number):
        return default
    return max(minimum, min(maximum, number))


def _object(value: Any) -> Mapping[str, Any]:
    """Decode a JSON object string, returning an empty mapping on failure."""
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            return {}
        if isinstance(decoded, Mapping):
            return decoded
    return {}


def _string_list(value: Any, *, max_items: int = 10000) -> list[str]:
    """Normalize a list, JSON list string, or comma-separated string."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            decoded = json.loads(text)
        except (TypeError, ValueError):
            return []
        value = decoded if isinstance(decoded, list) else []
    if not isinstance(value, (list, tuple, set)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if isinstance(item, (str, int)) and not isinstance(item, bool):
            entry = str(item).strip()
            if entry and entry not in seen:
                seen.add(entry)
                result.append(entry)
                if len(result) >= max_items:
                    break
    return result


DEFAULT_DRAW_PENDING_MESSAGE = "🎨 收到灵感，正在绘制..."
DEFAULT_SELFIE_PENDING_MESSAGE = "ℹ️ 正在为「{persona_name}」生成自拍，请稍候..."


@dataclass(slots=True)
class NodeConfig:
    """Configuration for one image-generation service node.

    ``base_url`` and ``model`` are descriptive settings only; this module does
    not perform network requests. Nodes default to disabled and have no
    credentials, so an incomplete configuration cannot accidentally activate
    a service.
    """

    name: str = ""
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    enabled: bool = False
    timeout_seconds: int = 120
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.name

    @property
    def kind(self) -> str:
        return str(self.extra.get("kind", "openai_image"))

    @property
    def url(self) -> str:
        return self.base_url

    @property
    def key(self) -> str:
        return self.api_key

    @property
    def timeout(self) -> float:
        return float(self.timeout_seconds)

    @property
    def video_protocol(self) -> str:
        """Select the video submission wire format (JSON by default)."""
        value = self.extra.get("video_protocol", "json")
        return value.strip().lower() if isinstance(value, str) else "json"

    @property
    def poll_url(self) -> str:
        return str(self.extra.get("poll_url", ""))

    @property
    def poll_interval(self) -> float:
        return float(self.extra.get("poll_interval", self.extra.get("poll_interval_seconds", 2.0)))

    @property
    def poll_timeout(self) -> int:
        return _number(self.extra.get("poll_timeout", 180), 180, minimum=1, maximum=3600)

    @property
    def poll_max_attempts(self) -> int:
        return _number(self.extra.get("poll_max_attempts", 90), 90, minimum=1, maximum=10000)

    @property
    def result_hosts(self) -> tuple[str, ...]:
        value = self.extra.get("result_hosts", ())
        if isinstance(value, (list, tuple, set)):
            return tuple(str(item).strip().lower() for item in value if str(item).strip())
        return ()

    @classmethod
    def from_dict(cls, value: Any) -> "NodeConfig":
        """Build a node from an object or JSON object string."""
        if isinstance(value, str):
            import json
            try:
                decoded = json.loads(value)
            except (TypeError, ValueError):
                decoded = {}
            value = decoded
        data = _mapping(value)
        known = {"name", "id", "kind", "base_url", "url", "api_key", "key", "model", "enabled", "timeout_seconds", "timeout"}
        extra = {str(k): v for k, v in data.items() if isinstance(k, str) and k not in known}
        if "kind" in data:
            extra["kind"] = _text(data.get("kind"), "openai_image", limit=64)
        return cls(
            name=_text(data.get("name", data.get("id")), limit=120),
            base_url=_text(data.get("base_url", data.get("url")), limit=2048),
            api_key=_text(data.get("api_key", data.get("key")), limit=4096),
            model=_text(data.get("model"), limit=256),
            # The published schema omits enabled, so a fully configured node
            # is enabled by default; an explicit false remains authoritative.
            enabled=_bool(
                data.get("enabled"),
                bool(_text(data.get("url", data.get("base_url"))) and _text(data.get("model"))),
            ),
            timeout_seconds=_number(data.get("timeout_seconds", data.get("timeout")), 120, minimum=1, maximum=900),
            extra=extra,
        )


@dataclass(slots=True)
class Persona:
    """A named prompt/persona definition used by generation requests."""

    id: str = field(default="", compare=False, repr=False)
    name: str = ""
    prompt: str = ""
    negative_prompt: str = ""
    description: str = ""
    references: tuple[str, ...] = ()

    @property
    def base_prompt(self) -> str:
        return self.prompt

    @classmethod
    def from_dict(cls, value: Any, *, name: str = "") -> "Persona":
        """Normalize a persona object, optionally taking its key as its name."""
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                value = {}
        data = _mapping(value)
        references_value = data.get("references", [])
        references = tuple(_string_list(references_value, max_items=16))
        identifier = _text(data.get("id", data.get("name", name)), limit=120)
        return cls(
            id=identifier,
            name=_text(data.get("name", identifier), _text(name, limit=120), limit=120),
            prompt=_text(data.get("prompt", data.get("base_prompt", data.get("system_prompt"))), limit=20000),
            negative_prompt=_text(data.get("negative_prompt"), limit=8000),
            description=_text(data.get("description"), limit=2000),
            references=references,
        )


@dataclass(slots=True)
class PluginConfig:
    """Normalized top-level OmniDraw configuration loaded from JSON data."""

    nodes: list[NodeConfig] = field(default_factory=list)
    chains: dict[str, list[str]] = field(default_factory=dict)
    personas: dict[str, Persona] = field(default_factory=dict)
    active_persona: str = ""
    allowed_users: list[str] = field(default_factory=list)
    usable_users: list[str] = field(default_factory=list)
    blocked_users: list[str] = field(default_factory=list)
    admin_only_management: bool = True
    permissions: dict[str, Any] = field(default_factory=dict)
    daily_limit: int = 0
    cache_max_mb: int = 512
    cache_ttl_hours: int = 24
    cache_directory: str = "omnidraw_cache"
    optimizer_enabled: bool = False
    optimizer_node: str = ""
    max_reference_images: int = 8
    max_prompt_chars: int = 4000
    draw_pending_message: str = DEFAULT_DRAW_PENDING_MESSAGE
    selfie_pending_message: str = DEFAULT_SELFIE_PENDING_MESSAGE
    show_generation_time: bool = False
    show_request_model: bool = False
    # Video polling is opt-in; zero avoids starting a polling loop.
    polling_interval_seconds: float = 0.0
    polling_timeout_seconds: int = 180
    polling_max_attempts: int = 90
    reference_hosts: tuple[str, ...] = ()
    llm_tool_enabled: bool = False
    presets: dict[str, str] = field(default_factory=dict)

    @property
    def poll_interval(self) -> float:
        return self.polling_interval_seconds

    @property
    def chain_text2img(self) -> list[str]:
        return list(self.chains.get("text2img", []))

    @property
    def chain_selfie(self) -> list[str]:
        return list(self.chains.get("selfie", []))

    @property
    def chain_gif(self) -> list[str]:
        return list(self.chains.get("gif", []))

    @property
    def chain_video(self) -> list[str]:
        return list(self.chains.get("video", []))

    @classmethod
    def from_dict(cls, value: Any) -> "PluginConfig":
        """Normalize raw JSON-compatible data into safe configuration values.

        Malformed collections become empty. Numeric values are clamped to
        conservative upper bounds; polling stays disabled unless configured.
        Persona definitions may be either a name-to-object mapping or a list of
        objects with a ``name`` field. Chain values are limited to string node
        identifiers, preserving input order while dropping duplicates.
        """
        data = _mapping(value)

        raw_nodes = data.get("nodes", [])
        if isinstance(raw_nodes, str):
            try:
                raw_nodes = json.loads(raw_nodes)
            except (TypeError, ValueError):
                raw_nodes = []
        if not isinstance(raw_nodes, list):
            raw_nodes = []
        nodes = [NodeConfig.from_dict(item) for item in raw_nodes[:500]]

        chains: dict[str, list[str]] = {}
        raw_chains = data.get("chains", {})
        if isinstance(raw_chains, Mapping):
            for raw_name, raw_members in list(raw_chains.items())[:500]:
                name = _text(raw_name, limit=120) if isinstance(raw_name, str) else ""
                members = _string_list(raw_members, max_items=500)
                if name:
                    chains[name] = members
        for chain_name in ("text2img", "selfie", "gif", "video", "optimizer"):
            value = data.get(f"chain_{chain_name}")
            if value is not None:
                chains[chain_name] = _string_list(
                    value.split(",") if isinstance(value, str) else value,
                    max_items=500,
                )

        personas: dict[str, Persona] = {}
        raw_personas = data.get("personas", {})
        if isinstance(raw_personas, str):
            try:
                raw_personas = json.loads(raw_personas)
            except (TypeError, ValueError):
                raw_personas = []
        if isinstance(raw_personas, Mapping):
            for raw_name, raw_persona in list(raw_personas.items())[:500]:
                name = _text(raw_name, limit=120) if isinstance(raw_name, str) else ""
                if name:
                    persona = Persona.from_dict(raw_persona, name=name)
                    personas[persona.id or name] = persona
        elif isinstance(raw_personas, list):
            for raw_persona in raw_personas[:500]:
                persona = Persona.from_dict(raw_persona)
                if persona.id:
                    personas[persona.id] = persona

        active_persona = _text(data.get("active_persona"), limit=120)
        if active_persona not in personas:
            active_persona = ""

        permissions = _object(data.get("permissions"))
        allowed = data.get("allowed_users", permissions.get("allowed_users", permissions.get("allow")))
        usable = data.get("usable_users", permissions.get("usable_users", permissions.get("users")))
        blocked = data.get("blocked_users", permissions.get("blocked_users", permissions.get("deny")))
        admin_only = data.get(
            "admin_only_management",
            permissions.get("admin_only_management", permissions.get("admin_only", True)),
        )
        normalized_permissions = {
            "allowed_users": _string_list(allowed),
            "usable_users": _string_list(usable),
            "blocked_users": _string_list(blocked),
            "admin_only_management": _bool(admin_only, True),
        }
        daily = _object(data.get("daily"))
        cache = _object(data.get("cache"))
        optimizer = _object(data.get("optimizer"))
        polling = _object(data.get("polling"))
        poll_value = data.get(
            "poll_interval",
            data.get("polling_interval_seconds", data.get("poll_interval_seconds", polling.get("interval", 0.0))),
        )
        cache_directory = _text(
            data.get("cache_directory", cache.get("directory", "omnidraw_cache")),
            "omnidraw_cache",
            limit=80,
        )
        if not cache_directory or cache_directory in {".", ".."} or "/" in cache_directory or "\\\\" in cache_directory:
            cache_directory = "omnidraw_cache"
        optimizer_node_value = data.get("optimizer_node", optimizer.get("node", optimizer.get("node_id", "")))
        optimizer_nodes = _string_list(optimizer_node_value.split(",") if isinstance(optimizer_node_value, str) else optimizer_node_value, max_items=500)
        configured_chain = chains.get("optimizer", [])
        if optimizer_nodes and not configured_chain:
            chains["optimizer"] = optimizer_nodes
        optimizer_node = optimizer_nodes[0] if len(optimizer_nodes) == 1 else ""
        reference_hosts = tuple(_string_list(data.get("reference_hosts", data.get("image_hosts", [])), max_items=100))
        raw_presets = data.get("presets", [])
        presets: dict[str, str] = {}
        if isinstance(raw_presets, str):
            try:
                raw_presets = json.loads(raw_presets)
            except (TypeError, ValueError):
                raw_presets = []
        if isinstance(raw_presets, Mapping):
            raw_presets = [{"name": key, "prompt": val} for key, val in raw_presets.items()]
        if isinstance(raw_presets, list):
            for raw_preset in raw_presets[:500]:
                item = _object(raw_preset)
                name = _text(item.get("name"), limit=120)
                prompt_value = _text(item.get("prompt"), limit=100000)
                if name and prompt_value:
                    presets[name] = prompt_value
        return cls(
            nodes=nodes,
            chains=chains,
            personas=personas,
            active_persona=active_persona,
            allowed_users=normalized_permissions["allowed_users"],
            usable_users=normalized_permissions["usable_users"],
            blocked_users=normalized_permissions["blocked_users"],
            admin_only_management=normalized_permissions["admin_only_management"],
            permissions=normalized_permissions,
            daily_limit=_number(
                data.get("daily_limit", daily.get("limit", daily.get("max", 0))),
                0,
                minimum=0,
                maximum=100000,
            ),
            cache_max_mb=_number(
                data.get("cache_max_mb", cache.get("max_mb", cache.get("max_size_mb", 512))),
                512,
                minimum=0,
                maximum=102400,
            ),
            cache_ttl_hours=_number(
                data.get("cache_ttl_hours", cache.get("ttl_hours", cache.get("ttl", 24))),
                24,
                minimum=0,
                maximum=87600,
            ),
            cache_directory=cache_directory,
            optimizer_enabled=_bool(
                data.get("optimizer_enabled", optimizer.get("enabled", False)),
                False,
            ) and bool(chains.get("optimizer") or optimizer_node),
            optimizer_node=optimizer_node,
            max_reference_images=_number(data.get("max_reference_images"), 8, minimum=0, maximum=100),
            max_prompt_chars=_number(data.get("max_prompt_chars"), 4000, minimum=1, maximum=1000000),
            draw_pending_message=_text(data.get("draw_pending_message"), DEFAULT_DRAW_PENDING_MESSAGE, limit=500)
            or DEFAULT_DRAW_PENDING_MESSAGE,
            selfie_pending_message=_text(data.get("selfie_pending_message"), DEFAULT_SELFIE_PENDING_MESSAGE, limit=500)
            or DEFAULT_SELFIE_PENDING_MESSAGE,
            show_generation_time=_bool(data.get("show_generation_time"), False),
            show_request_model=_bool(data.get("show_request_model"), False),
            polling_interval_seconds=_real(poll_value, 0.0, minimum=0.0, maximum=86400.0),
            polling_timeout_seconds=_number(
                data.get("polling_timeout_seconds", polling.get("timeout", 180)),
                180,
                minimum=1,
                maximum=86400,
            ),
            polling_max_attempts=_number(
                data.get("polling_max_attempts", polling.get("max_attempts", 90)),
                90,
                minimum=1,
                maximum=100000,
            ),
            reference_hosts=reference_hosts,
            llm_tool_enabled=_bool(data.get("llm_tool_enabled", data.get("enable_llm_tool", False)), False),
            presets=presets,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this configuration."""
        return {
            "nodes": [
                {
                    "name": node.name,
                    "base_url": node.base_url,
                    "api_key": node.api_key,
                    "model": node.model,
                    "enabled": node.enabled,
                    "timeout_seconds": node.timeout_seconds,
                    **node.extra,
                }
                for node in self.nodes
            ],
            "chains": {name: list(nodes) for name, nodes in self.chains.items()},
            "personas": {
                name: {
                    "id": persona.id or name,
                    "name": persona.name,
                    "prompt": persona.prompt,
                    "negative_prompt": persona.negative_prompt,
                    "description": persona.description,
                    "references": list(persona.references),
                }
                for name, persona in self.personas.items()
            },
            "active_persona": self.active_persona,
            "allowed_users": list(self.allowed_users),
            "usable_users": list(self.usable_users),
            "blocked_users": list(self.blocked_users),
            "admin_only_management": self.admin_only_management,
            "permissions": dict(self.permissions),
            "daily_limit": self.daily_limit,
            "cache_max_mb": self.cache_max_mb,
            "cache_ttl_hours": self.cache_ttl_hours,
            "cache_directory": self.cache_directory,
            "optimizer_enabled": self.optimizer_enabled,
            "optimizer_node": self.optimizer_node,
            "max_reference_images": self.max_reference_images,
            "max_prompt_chars": self.max_prompt_chars,
            "draw_pending_message": self.draw_pending_message,
            "selfie_pending_message": self.selfie_pending_message,
            "show_generation_time": self.show_generation_time,
            "show_request_model": self.show_request_model,
            "poll_interval": self.polling_interval_seconds,
            "polling_interval_seconds": self.polling_interval_seconds,
            "polling_timeout_seconds": self.polling_timeout_seconds,
            "polling_max_attempts": self.polling_max_attempts,
            "reference_hosts": list(self.reference_hosts),
            "llm_tool_enabled": self.llm_tool_enabled,
            "presets": [{"name": name, "prompt": prompt} for name, prompt in self.presets.items()],
        }
