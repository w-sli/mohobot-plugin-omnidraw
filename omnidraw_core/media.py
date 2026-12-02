"""Bounded media sniffing, data-URL parsing, and confined atomic writes.

Only common raster-image and video container signatures are accepted. SVG is
intentionally unsupported because it can contain active content. This module
uses only the Python standard library and never trusts a filename or a claimed
MIME type in place of inspecting the payload.
"""

from __future__ import annotations

import base64
import binascii
import os
from pathlib import Path
import tempfile
from urllib.parse import unquote_to_bytes

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 80 * 1024 * 1024

# MIME type -> conventional extension. Extensions are returned without a dot.
MIME_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "video/mp4": "mp4",
    "video/webm": "webm",
}
_SAFE_EXTENSIONS = frozenset(MIME_EXTENSIONS.values())


def safe_extension(value: str, default: str = "bin") -> str:
    """Return a non-executable extension for a supported MIME value.

    The result never includes a leading dot. Unknown MIME values and unsafe
    filename-like input return ``default``; callers should still validate the
    payload before using the extension.
    """
    if not isinstance(value, str):
        return default
    normalized = value.strip().lower()
    extension = MIME_EXTENSIONS.get(normalized)
    if extension:
        return extension
    candidate = normalized[1:] if normalized.startswith(".") else normalized
    if candidate in _SAFE_EXTENSIONS:
        return candidate
    return default


_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


class MediaValidationError(ValueError):
    """Raised when media is malformed, unsupported, or exceeds its size limit."""


def detect_media_type(data: bytes | bytearray | memoryview) -> str:
    """Detect supported image/video MIME type from the container signature.

    This performs signature-level validation, not full codec/container parsing.
    Call :func:`validate_media` to additionally enforce the relevant size cap.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("media data must be bytes-like")
    try:
        # Byte-cast makes limits and signature offsets unambiguous for typed
        # memoryviews; reject non-contiguous buffers instead of copying them.
        view = memoryview(data).cast("B")
    except (TypeError, ValueError) as exc:
        raise MediaValidationError("media buffer must be contiguous bytes") from exc
    head = view[:16].tobytes()
    for signature, mime in _SIGNATURES:
        if head.startswith(signature):
            return mime
    if len(view) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    # ISO BMFF's ftyp box follows the four-byte size and brand marker. Require
    # a known video-capable major brand to avoid mislabelling arbitrary BMFF
    # formats (for example AVIF or HEIC) as MP4 video.
    if len(view) >= 12 and head[4:8] == b"ftyp":
        major_brand = head[8:12]
        known_brands = {b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V ", b"dash"}
        if major_brand in known_brands or any(
            view[offset : offset + 4].tobytes() in known_brands
            for offset in range(16, min(len(view), 64), 4)
        ):
            return "video/mp4"
        raise MediaValidationError("ISO BMFF media does not use a recognized MP4 video brand")
    # WebM uses EBML too, so require its DocType element rather than accepting
    # every Matroska file with the same generic four-byte EBML signature.
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        ebml_header = view[:4096].tobytes()
        if b"\x42\x82\x84webm" in ebml_header:
            return "video/webm"
        raise MediaValidationError("EBML media is not identified as WebM")
    raise MediaValidationError("unsupported or unrecognized media signature (SVG is not supported)")


def validate_media(
    data: bytes | bytearray | memoryview,
    declared_mime: str | None = None,
) -> str:
    """Validate supported signature, matching optional MIME, and byte limit.

    Returns the detected MIME type. Image payloads are limited to 20 MiB and
    video payloads to 80 MiB. A MIME mismatch is rejected rather than trusted.
    """
    mime = detect_media_type(data)
    if declared_mime is not None and declared_mime.strip().lower() != mime:
        # Accept the common JPEG alias while keeping detection authoritative.
        if not (mime == "image/jpeg" and declared_mime.strip().lower() == "image/jpg"):
            raise MediaValidationError(f"declared MIME {declared_mime!r} does not match detected {mime}")
    max_size = MAX_VIDEO_BYTES if mime.startswith("video/") else MAX_IMAGE_BYTES
    try:
        byte_count = memoryview(data).cast("B").nbytes
    except (TypeError, ValueError) as exc:
        raise MediaValidationError("media buffer must be contiguous bytes") from exc
    if byte_count > max_size:
        raise MediaValidationError(f"{mime} exceeds maximum size of {max_size} bytes")
    return mime


def parse_data_url(data_url: str) -> tuple[str, bytes]:
    """Decode a bounded ``data:`` URL and return ``(detected_mime, payload)``.

    Supports base64 and percent-encoded data URLs. The declared media type, if
    present, must match the payload signature. Encoded-length checks occur
    before decoding to avoid allocating an unbounded attacker-controlled body.
    """
    if not isinstance(data_url, str) or not data_url.startswith("data:"):
        raise MediaValidationError("expected a data URL")
    try:
        header, payload = data_url[5:].split(",", 1)
    except ValueError as exc:
        raise MediaValidationError("malformed data URL") from exc
    parts = header.split(";")
    declared = parts[0].strip().lower() or None
    if declared is not None and "/" not in declared:
        raise MediaValidationError("malformed data URL media type")
    extra_parameters = [part.strip() for part in parts[1:]]
    is_base64 = any(part.lower() == "base64" for part in extra_parameters)
    if sum(part.lower() == "base64" for part in extra_parameters) > 1:
        raise MediaValidationError("duplicate base64 marker")
    if any(part.lower() != "base64" and ("=" not in part or not part.split("=", 1)[0]) for part in extra_parameters):
        raise MediaValidationError("malformed data URL parameter")
    if is_base64:
        # A base64 string needs at most 4/3 of the decoded limit, plus padding.
        encoded_limit = ((MAX_VIDEO_BYTES + 2) // 3) * 4 + 4
        if len(payload) > encoded_limit:
            raise MediaValidationError("encoded data URL exceeds maximum media size")
        try:
            decoded = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise MediaValidationError("invalid base64 data URL payload") from exc
    else:
        # Percent encoding costs three ASCII bytes per payload byte. Bound the
        # UTF-8 byte representation before unquoting, then validate the decoded
        # container and exact decoded length.
        encoded = payload.encode("utf-8")
        if len(encoded) > MAX_VIDEO_BYTES * 3:
            raise MediaValidationError("encoded data URL exceeds maximum media size")
        decoded = unquote_to_bytes(encoded)
    mime = validate_media(decoded, declared)
    return mime, decoded


def atomic_write(root: str | os.PathLike[str], relative_path: str | os.PathLike[str], data: bytes) -> Path:
    """Atomically write bytes beneath ``root`` and return the destination path.

    Absolute paths and traversal are rejected. Parent directories are created
    as needed; symlinked ancestors and an existing symlink destination that
    resolves outside the root are rejected. A temporary sibling plus
    ``os.replace`` prevents readers from observing a partial destination.
    """
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")
    root_path = Path(root).resolve()
    root_path.mkdir(parents=True, exist_ok=True)
    if not root_path.is_dir():
        raise NotADirectoryError(root_path)
    relative = Path(relative_path)
    if relative.is_absolute() or not relative.parts or any(part in {"..", ""} for part in relative.parts):
        raise ValueError("destination must be a non-empty relative path without traversal")
    if any(part == "." for part in relative.parts):
        raise ValueError("destination must not contain dot path components")
    destination = root_path.joinpath(relative)
    # Walk one component at a time: ``mkdir(parents=True)`` could traverse an
    # existing symlink and create directories outside root before rejecting it.
    try:
        resolved_parent = root_path
        for component in relative.parts[:-1]:
            candidate = resolved_parent / component
            if candidate.is_symlink():
                raise ValueError("symlinked destination ancestors are not allowed")
            if candidate.exists():
                if not candidate.is_dir():
                    raise NotADirectoryError(candidate)
            else:
                candidate.mkdir()
            resolved_candidate = candidate.resolve(strict=True)
            resolved_candidate.relative_to(root_path)
            resolved_parent = resolved_candidate
    except (OSError, ValueError) as exc:
        raise ValueError("destination escapes the provided root") from exc
    # Pin the final path to the resolved, checked parent. If a path component
    # is swapped for a symlink after validation, the replacement still targets
    # this in-root directory rather than following the changed lexical path.
    destination = resolved_parent / relative.name
    if destination.exists() or destination.is_symlink():
        try:
            destination.resolve(strict=True).relative_to(root_path)
        except (OSError, ValueError) as exc:
            raise ValueError("destination escapes the provided root") from exc
        if destination.is_dir():
            raise IsADirectoryError(destination)

    fd, temporary_name = tempfile.mkstemp(prefix=".omnidraw-", suffix=".tmp", dir=resolved_parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return destination
