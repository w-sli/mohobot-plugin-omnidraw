"""Request option rules shared by command and provider entry points."""
from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any


_GIF_MODELS = ("gpt-image-2.6-sunburst", "gpt-image-2.6-flare")


def is_gif_request(options: Mapping[str, Any]) -> bool:
    value = options.get("output_format")
    return isinstance(value, str) and value.strip().lower() == "gif"


def supports_gif(kind: str, model: str) -> bool:
    # The independent custom contract can return any native raster container.
    if kind == "custom_endpoint":
        return True
    if kind != "openai_image":
        return False
    name = model.strip().lower()
    return any(name == known or (
        name.startswith(known + "-")
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", name[len(known) + 1:]) is not None
    ) for known in _GIF_MODELS)


def _gif_integer(value: Any, key: str, default: int, low: int, high: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"GIF 参数 {key} 必须是 {low}–{high} 的整数。")
    if isinstance(value, str) and not re.fullmatch(r"[0-9]+", value.strip()):
        raise ValueError(f"GIF 参数 {key} 必须是 {low}–{high} 的整数。")
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"GIF 参数 {key} 必须是 {low}–{high} 的整数。") from None
    if number < low or number > high:
        raise ValueError(f"GIF 参数 {key} 必须是 {low}–{high} 的整数。")
    return number


def normalize_options(options: Mapping[str, Any], *, force_gif: bool = False) -> dict[str, Any]:
    """Validate request intent without mutating node or caller-owned settings."""
    if not isinstance(options, Mapping):
        raise ValueError("生成参数必须是对象。")
    result = dict(options)
    count = result.get("n", 1)
    if isinstance(count, bool) or not isinstance(count, (int, str)) or str(count).strip() != "1":
        raise ValueError("当前每次仅支持 1 张成品，请将 n 设为 1；批量生成尚未支持。")
    if not force_gif and not is_gif_request(result):
        return result

    result["output_format"] = "gif"
    result["frame_count"] = _gif_integer(result.get("frame_count"), "frame_count", 9, 2, 16)
    result["frame_duration_ms"] = _gif_integer(result.get("frame_duration_ms"), "frame_duration_ms", 200, 20, 2000)
    for key in ("stream", "partial_images"):
        value = result.pop(key, None)
        if value is not None and str(value).strip().lower() not in {"", "false", "0"}:
            raise ValueError(f"GIF 不支持 {key}。")
    for key in ("mask", "output_compression"):
        if key in result:
            raise ValueError(f"GIF 不支持 {key}。")
    if result.pop("aspect_ratio", None) not in (None, ""):
        raise ValueError("GIF 不支持 aspect_ratio，请使用 size auto 或宽x高。")

    size = result.get("size", "auto")
    if not isinstance(size, str):
        raise ValueError("GIF size 必须是 auto 或宽高均为 16 倍数的正整数尺寸。")
    size = size.strip().lower()
    if size != "auto":
        dimensions = re.fullmatch(r"([0-9]{1,6})x([0-9]{1,6})", size)
        if dimensions is None or any(int(edge) <= 0 or int(edge) % 16 for edge in dimensions.groups()):
            raise ValueError("GIF size 必须是 auto 或宽高均为 16 倍数的正整数尺寸。")
        size = "x".join(str(int(edge)) for edge in dimensions.groups())
    result["size"] = size
    if "complexity" in result:
        complexity = result["complexity"]
        if not isinstance(complexity, str) or complexity.strip().lower() not in {"low", "medium", "high"}:
            raise ValueError("GIF complexity 必须是 low、medium 或 high。")
        result["complexity"] = complexity.strip().lower()
    return result


def merge_node_options(defaults: Any, overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Keep single-request intent ahead of static node defaults."""
    if is_gif_request(overrides):
        return normalize_options(overrides)
    merged = dict(defaults) if isinstance(defaults, Mapping) else {}
    if overrides.get("aspect_ratio") and not overrides.get("size"):
        merged.pop("size", None)
    merged.update(overrides)
    return normalize_options(merged)
