"""Offline regression tests for the independent OmniDraw core helpers."""

from __future__ import annotations

import base64
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from omnidraw_core.cache import CacheStore
from omnidraw_core.config import NodeConfig, Persona, PluginConfig
from omnidraw_core.media import (
    MAX_IMAGE_BYTES,
    MAX_VIDEO_BYTES,
    MediaValidationError,
    atomic_write,
    detect_media_type,
    parse_data_url,
    safe_extension,
    validate_media,
)


class ConfigTests(unittest.TestCase):
    def test_defaults_are_safe_and_polling_disabled(self) -> None:
        config = PluginConfig.from_dict(None)
        self.assertEqual(config.nodes, [])
        self.assertFalse(config.optimizer_enabled)
        self.assertEqual(config.polling_interval_seconds, 0)
        self.assertEqual(config.daily_limit, 0)
        self.assertEqual(config.cache_max_mb, 512)

    def test_from_dict_normalizes_collection_shapes_and_limits(self) -> None:
        config = PluginConfig.from_dict(
            {
                "nodes": [
                    {"name": " primary ", "enabled": "true", "timeout": 99999},
                    "bad-node",
                ],
                "chains": {"main": ["node-a", "node-a", 3, None]},
                "personas": {"friendly": {"prompt": " Be nice "}},
                "active_persona": "friendly",
                "allowed_users": ["1001", 1002, "1001", True],
                "blocked_users": "malformed",
                "daily_limit": -99,
                "cache_max_mb": 999999,
                "max_reference_images": "3",
                "optimizer_enabled": "off",
                "polling_interval_seconds": -5,
            }
        )
        self.assertEqual(config.nodes[0], NodeConfig(name="primary", enabled=True, timeout_seconds=900))
        self.assertFalse(config.nodes[1].enabled)
        self.assertEqual(config.chains, {"main": ["node-a", "3"]})
        self.assertEqual(config.personas["friendly"], Persona(name="friendly", prompt="Be nice"))
        self.assertEqual(config.active_persona, "friendly")
        self.assertEqual(config.allowed_users, ["1001", "1002"])
        self.assertEqual(config.blocked_users, [])
        self.assertEqual(config.daily_limit, 0)
        self.assertEqual(config.cache_max_mb, 102400)
        self.assertEqual(config.max_reference_images, 3)
        self.assertFalse(config.optimizer_enabled)
        self.assertEqual(config.polling_interval_seconds, 0)

    def test_invalid_active_persona_cleared_and_round_trip(self) -> None:
        config = PluginConfig.from_dict(
            {"active_persona": "missing", "personas": [{"name": "x", "prompt": "p"}]}
        )
        self.assertEqual(config.active_persona, "")
        self.assertEqual(PluginConfig.from_dict(config.to_dict()), config)

    def test_nested_schema_sections_are_normalized(self) -> None:
        config = PluginConfig.from_dict(
            {
                "nodes": [{"id": "img", "url": "https://example.invalid", "model": "m"}],
                "chain_text2img": "img",
                "personas": [{"id": "p", "base_prompt": "hello", "references": ["a"]}],
                "active_persona": "p",
                "permissions": {"allow": ["1"], "deny": ["2"], "admin_only": "false"},
                "daily": {"limit": 3},
                "cache": {"max_mb": 9, "ttl_hours": 7, "directory": "cache"},
                "optimizer": {"enabled": True, "node": "img"},
                "polling": {"interval": 1.5, "timeout": 12, "max_attempts": 4},
            }
        )
        self.assertEqual(config.nodes[0].id, "img")
        self.assertTrue(config.nodes[0].enabled)
        self.assertEqual(config.chain_text2img, ["img"])
        self.assertEqual(config.personas["p"].base_prompt, "hello")
        self.assertEqual(config.personas["p"].references, ("a",))
        self.assertEqual(config.allowed_users, ["1"])
        self.assertEqual(config.blocked_users, ["2"])
        self.assertFalse(config.admin_only_management)
        self.assertEqual(config.daily_limit, 3)
        self.assertEqual(config.cache_max_mb, 9)
        self.assertEqual(config.cache_ttl_hours, 7)
        self.assertEqual(config.cache_directory, "cache")
        self.assertTrue(config.optimizer_enabled)
        self.assertEqual(config.optimizer_node, "img")
        self.assertEqual(config.polling_interval_seconds, 1.5)
        self.assertEqual(config.polling_timeout_seconds, 12)
        self.assertEqual(config.polling_max_attempts, 4)


class MediaTests(unittest.TestCase):
    def test_supported_signatures(self) -> None:
        examples = [
            (b"\x89PNG\r\n\x1a\nrest", "image/png"),
            (b"\xff\xd8\xffrest", "image/jpeg"),
            (b"RIFF\x00\x00\x00\x00WEBPdata", "image/webp"),
            (b"GIF89a", "image/gif"),
            (b"\x00\x00\x00\x18ftypisom", "video/mp4"),
            (b"\x1a\x45\xdf\xa3\x42\x82\x84webm", "video/webm"),
        ]
        for data, expected in examples:
            with self.subTest(expected=expected):
                self.assertEqual(detect_media_type(data), expected)
                self.assertEqual(validate_media(data), expected)

    def test_video_limit_is_80_mib(self) -> None:
        video_header = b"\x00\x00\x00\x18ftypisom"
        self.assertEqual(validate_media(video_header + b"x" * (MAX_VIDEO_BYTES - len(video_header))), "video/mp4")
        with self.assertRaises(MediaValidationError):
            validate_media(video_header + b"x" * (MAX_VIDEO_BYTES + 1 - len(video_header)))

    def test_safe_extensions_are_allowlisted(self) -> None:
        self.assertEqual(safe_extension("image/png"), "png")
        self.assertEqual(safe_extension("video/webm"), "webm")
        self.assertEqual(safe_extension(".gif"), "gif")
        self.assertEqual(safe_extension("image/svg+xml"), "bin")
        self.assertEqual(safe_extension("../../payload.py"), "bin")

    def test_svg_unknown_signature_and_mime_mismatch_are_rejected(self) -> None:
        for data in (b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", b"not media"):
            with self.subTest(data=data[:10]):
                with self.assertRaises(MediaValidationError):
                    detect_media_type(data)
        with self.assertRaises(MediaValidationError):
            validate_media(b"\x89PNG\r\n\x1a\n", "image/jpeg")

    def test_image_limit_and_data_urls(self) -> None:
        with self.assertRaises(MediaValidationError):
            validate_media(b"\x89PNG\r\n\x1a\n" + b"x" * (MAX_IMAGE_BYTES + 1))
        png = b"\x89PNG\r\n\x1a\ncontent"
        url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        self.assertEqual(parse_data_url(url), ("image/png", png))
        self.assertEqual(parse_data_url("data:image/png,%89PNG%0D%0A%1A%0Acontent")[0], "image/png")
        with self.assertRaises(MediaValidationError):
            parse_data_url("data:image/png;base64,not base64!")

    def test_atomic_write_confines_path_and_writes_complete_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "root"
            result = atomic_write(root, "nested/payload.bin", b"complete")
            self.assertEqual(result.read_bytes(), b"complete")
            for escape in ("../outside", str(Path(temp) / "outside"), "nested/../../outside"):
                with self.subTest(escape=escape), self.assertRaises(ValueError):
                    atomic_write(root, escape, b"bad")
            self.assertFalse((Path(temp) / "outside").exists())

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks unavailable")
    def test_atomic_write_rejects_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "root"
            outside = base / "outside"
            root.mkdir()
            outside.mkdir()
            (root / "link").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                atomic_write(root, "link/escape", b"bad")
            self.assertFalse((outside / "escape").exists())


class CacheTests(unittest.TestCase):
    def test_save_generates_uuid_extension_and_get_blocks_traversal(self) -> None:
        png = b"\x89PNG\r\n\x1a\n" + b"test"
        with tempfile.TemporaryDirectory() as temp:
            cache = CacheStore(temp, max_mb=1, ttl_hours=24)
            stored = cache.save(png)
            self.assertRegex(stored.name, r"^[0-9a-f]{32}\.png$")
            self.assertEqual(stored.read_bytes(), png)
            self.assertEqual(cache.get(stored.name), stored)
            self.assertIsNone(cache.get("../secret"))
            self.assertTrue(cache.remove(stored.name))
            self.assertFalse(stored.exists())

    def test_limits_and_ttl_cleanup(self) -> None:
        png = b"\x89PNG\r\n\x1a\n" + b"x"
        with tempfile.TemporaryDirectory() as temp:
            disabled = CacheStore(temp, max_mb=0)
            with self.assertRaises(MediaValidationError):
                disabled.save(png)

        with tempfile.TemporaryDirectory() as temp:
            cache = CacheStore(temp, max_mb=1, ttl_hours=1)
            stale = cache.root / "stale.png"
            stale.write_bytes(png)
            os.utime(stale, (1, 1))
            self.assertEqual(cache.cleanup(), 1)
            self.assertFalse(stale.exists())

    def test_oversized_media_is_not_cached(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            cache = CacheStore(temp, max_mb=1)
            with self.assertRaises(MediaValidationError):
                cache.save(b"\x89PNG\r\n\x1a\n" + b"x" * (MAX_IMAGE_BYTES + 1))
            self.assertEqual(list(cache.root.iterdir()), [])

    def test_cleanup_evicts_oldest_until_reserved_save_fits(self) -> None:
        png = b"\x89PNG\r\n\x1a\n"
        with tempfile.TemporaryDirectory() as temp:
            cache = CacheStore(temp, max_mb=1, ttl_hours=0)
            old = cache.root / "old.png"
            recent = cache.root / "recent.png"
            old.write_bytes(png + b"a" * 450_000)
            recent.write_bytes(png + b"b" * 200_000)
            os.utime(old, (10, 10))
            os.utime(recent, (20, 20))
            cache.cleanup(reserve_bytes=700_000)
            self.assertFalse(old.exists())
            self.assertTrue(recent.exists())
            self.assertLessEqual(sum(item.stat().st_size for item in cache.root.iterdir()), 300_000)

    def test_clear_removes_only_regular_files(self) -> None:
        png = b"\x89PNG\r\n\x1a\n" + b"clear"
        with tempfile.TemporaryDirectory() as temp:
            cache = CacheStore(temp, max_mb=1, ttl_hours=0)
            stored = cache.save(png)
            self.assertIsNotNone(cache.get(stored.name))
            (cache.root / "notes.txt").write_text("keep me", encoding="utf-8")
            (cache.root / "nested").mkdir()
            self.assertEqual(cache.clear(), 2)
            self.assertEqual([entry.name for entry in cache.root.iterdir()], ["nested"])
            self.assertEqual(cache.clear(), 0)

    def test_cache_root_symlink_escape_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            data_dir = base / "data"
            outside = base / "outside"
            data_dir.mkdir()
            outside.mkdir()
            cache_path = data_dir / "escape"
            cache_path.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                CacheStore(data_dir, directory_name="escape")


if __name__ == "__main__":
    unittest.main()
