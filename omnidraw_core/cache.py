"""Filesystem cache for bounded OmniDraw media using only the standard library."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import uuid

from .media import MIME_EXTENSIONS, MediaValidationError, atomic_write, validate_media


class CacheStore:
    """Store validated media below a dedicated directory in plugin data.

    Files have generated UUID names; callers never choose cache paths or
    extensions. ``max_mb=0`` disables storing new entries, while
    ``ttl_hours=0`` disables age-based expiry. Cleanup is opportunistic on save
    and can also be requested explicitly. The cache is intended for one plugin
    process; concurrent multi-process writers are not coordinated.
    """

    def __init__(
        self,
        data_dir: str | os.PathLike[str],
        *,
        max_mb: int = 512,
        ttl_hours: int = 24,
        directory_name: str = "omnidraw_cache",
    ) -> None:
        """Initialize a cache rooted under ``data_dir`` with bounded settings."""
        if isinstance(max_mb, bool) or not isinstance(max_mb, int) or max_mb < 0:
            raise ValueError("max_mb must be a non-negative integer")
        if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, int) or ttl_hours < 0:
            raise ValueError("ttl_hours must be a non-negative integer")
        if (
            not isinstance(directory_name, str)
            or directory_name in {".", ".."}
            or not directory_name
            or Path(directory_name).name != directory_name
        ):
            raise ValueError("directory_name must be one safe path component")
        self.data_dir = Path(data_dir).resolve()
        self.root = self.data_dir / directory_name
        self.max_bytes = max_mb * 1024 * 1024
        self.ttl_hours = ttl_hours
        self.root.mkdir(parents=True, exist_ok=True)
        self._safe_root()

    def _safe_root(self) -> Path:
        """Resolve the cache directory and verify it remains inside data_dir."""
        try:
            resolved = self.root.resolve(strict=True)
            resolved.relative_to(self.data_dir)
        except (OSError, ValueError) as exc:
            raise ValueError("cache directory escapes the plugin data directory") from exc
        if not resolved.is_dir():
            raise ValueError("cache root is not a directory")
        return resolved

    def save(self, data: bytes | bytearray | memoryview) -> Path:
        """Validate and save media under a cryptographically random UUID name.

        Returns the saved path. An unsupported, oversized or disabled-cache
        payload raises ``MediaValidationError``; no caller-supplied path is used.
        """
        if self.max_bytes == 0:
            raise MediaValidationError("cache storage is disabled by max_mb=0")
        self._safe_root()
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("cache data must be bytes-like")
        mime = validate_media(data)
        byte_count = memoryview(data).cast("B").nbytes
        if byte_count > self.max_bytes:
            raise MediaValidationError("media exceeds configured cache size limit")
        payload = bytes(data)
        # Make room before writing to avoid a temporary over-quota state that
        # could consume the disk cap even when post-write cleanup would evict it.
        self.cleanup(reserve_bytes=len(payload))
        extension = MIME_EXTENSIONS[mime]
        # UUID4 avoids leaking user/file names and is independent of input.
        filename = f"{uuid.uuid4().hex}.{extension}"
        path = atomic_write(self.root, filename, payload)
        self.cleanup()
        return path

    def cleanup(self, *, reserve_bytes: int = 0) -> int:
        """Remove expired entries and oldest entries needed to fit size limit.

        Returns the number of files removed. Symlinks and directories are never
        followed or deleted. Only regular files directly under the dedicated
        cache directory are considered.
        """
        if isinstance(reserve_bytes, bool) or not isinstance(reserve_bytes, int) or reserve_bytes < 0:
            raise ValueError("reserve_bytes must be a non-negative integer")
        now = datetime.now(timezone.utc).timestamp()
        files: list[tuple[Path, float, int]] = []
        removed = 0
        try:
            root_resolved = self._safe_root()
        except (OSError, ValueError):
            return 0

        for entry in root_resolved.iterdir():
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                stat = entry.stat(follow_symlinks=False)
                if self.ttl_hours and now - stat.st_mtime > self.ttl_hours * 3600:
                    entry.unlink()
                    removed += 1
                    continue
                files.append((entry, stat.st_mtime, stat.st_size))
            except FileNotFoundError:
                continue
            except OSError:
                continue

        total = sum(size for _, _, size in files)
        if self.max_bytes == 0:
            for path, _, _ in files:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
            return removed

        # Deterministic least-recently-modified eviction. Files written most
        # recently are kept; ties use filename order for stable behavior.
        target_size = max(0, self.max_bytes - reserve_bytes)
        for path, _, size in sorted(files, key=lambda item: (item[1], item[0].name)):
            if total <= target_size:
                break
            try:
                path.unlink()
                total -= size
                removed += 1
            except OSError:
                continue
        return removed

    def clear(self) -> int:
        """Remove every regular file directly under the cache root.

        Symlinks and directories are never followed or deleted, and an
        inaccessible root is treated as empty. Returns the file count removed.
        """
        try:
            root = self._safe_root()
        except (OSError, ValueError):
            return 0
        removed = 0
        for entry in root.iterdir():
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                entry.unlink()
                removed += 1
            except OSError:
                continue
        return removed

    def get(self, filename: str) -> Path | None:
        """Return an existing safe cache file by generated basename, or None."""
        if (
            not isinstance(filename, str)
            or Path(filename).name != filename
            or filename in {"", ".", ".."}
            or not re.fullmatch(r"[0-9a-f]{32}\.(?:png|jpg|webp|gif|mp4|webm)", filename)
        ):
            return None
        try:
            root = self._safe_root()
            path = root / filename
            if path.is_symlink() or not path.is_file():
                return None
            path.resolve(strict=True).relative_to(root)
            if self.ttl_hours and datetime.now(timezone.utc).timestamp() - path.stat().st_mtime > self.ttl_hours * 3600:
                path.unlink(missing_ok=True)
                return None
        except (OSError, ValueError):
            return None
        return path

    def remove(self, filename: str) -> bool:
        """Remove one cache entry by safe basename; return whether it existed."""
        path = self.get(filename)
        if path is None:
            return False
        try:
            path.unlink()
            return True
        except OSError:
            return False
