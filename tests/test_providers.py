"""Offline protocol and transport-safety tests for OmniDraw providers."""
from __future__ import annotations

import asyncio
import base64
import gzip
import json
import struct
import sys
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp
import pytest

from omnidraw_core import providers
from omnidraw_core.config import NodeConfig
from omnidraw_core.providers import Media, ProviderError


# Small structurally valid one-pixel PNG and GIF fixtures; no network/files.
def _png() -> bytes:
    signature = b"\x89PNG\r\n\x1a\n"
    def chunk(kind: bytes, payload: bytes) -> bytes:
        body = kind + payload
        return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    return signature + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b"")


_GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")


def _json(payload: Any) -> bytes:
    return json.dumps(payload).encode()


class FakeContent:
    def __init__(self, raw: bytes):
        self.raw = raw

    async def iter_chunked(self, size: int):
        for offset in range(0, len(self.raw), max(size // 2, 1)):
            yield self.raw[offset : offset + max(size // 2, 1)]


class FakeResponse:
    def __init__(self, raw: bytes, status: int = 200, headers: dict[str, str] | None = None):
        self.status = status
        self.headers = headers or {"Content-Length": str(len(raw))}
        self.content = FakeContent(raw)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


@dataclass
class FakeSession:
    responses: list[FakeResponse]
    calls: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def request(self, method: str, url: str, **kwargs: Any):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError("unexpected HTTP request")
        return self.responses.pop(0)


@dataclass
class Node:
    kind: str = "openai_image"
    url: str = "https://provider.example/v1"
    key: str = "secret-test-key"
    model: str = "image-model"
    timeout: float = 10.0
    poll_url: str | None = None
    poll_interval: float = 0.05
    result_hosts: frozenset[str] = frozenset()


def _session(*payloads: Any) -> FakeSession:
    return FakeSession([FakeResponse(_json(item)) for item in payloads])


def test_new_session_has_verified_public_resolver_and_no_proxy_or_cookies():
    async def run():
        session = providers.new_session()
        try:
            assert session.trust_env is False
            assert session.auto_decompress is False
            assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
            assert session.connector.use_dns_cache is False
            assert session.connector._resolver.__class__.__name__ == "_PublicResolver"
            assert session.connector._resolver._delegate is not None
        finally:
            await session.close()

    asyncio.run(run())


def test_real_unapproved_session_is_rejected():
    async def run():
        async with aiohttp.ClientSession() as session:
            with pytest.raises(ProviderError, match="new_session"):
                await providers.fetch_image(session, "https://images.example/a.png", ["images.example"])

    asyncio.run(run())


def test_resolver_rejects_mixed_public_and_private_dns_results():
    class Resolver:
        async def resolve(self, _host: str, _port: int, _family: int):
            return [
                {"host": "8.8.8.8"},
                {"host": "127.0.0.1"},
            ]

        async def close(self):
            pass

    async def run():
        resolver = providers._PublicResolver()
        resolver._delegate = Resolver()
        with pytest.raises(OSError, match="non-global"):
            await resolver.resolve("mixed.example", 443)
        await resolver.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "url",
    [
        "http://provider.example/v1",
        "https://user:pass@provider.example/v1",
        "https://127.0.0.1/v1",
        "https://2130706433/v1",
        "https://provider.example:444/v1",
        "https://provider.example/v1#fragment",
        "https://provider.example\\@attacker.example/v1",
    ],
)
def test_invalid_provider_url_is_rejected_before_io(url: str):
    async def run():
        session = FakeSession([])
        with pytest.raises(ProviderError):
            await providers.fetch_image(session, url, ["provider.example"])
        assert not session.calls

    asyncio.run(run())


def test_openai_generation_derives_images_path_and_validates_gif():
    async def run():
        session = _session({"data": [{"b64_json": base64.b64encode(_GIF).decode()}]})
        node = Node(url="https://provider.example/v1/chat/completions", model="gpt-image-2.6-flare")
        media = await providers.generate(session, node, "gif", "a pixel", [], {"size": "1024x1024", "ignored": "drop"})
        assert media == Media("image", _GIF, "gif", "gpt-image-2.6-flare")
        method, url, kwargs = session.calls[0]
        assert (method, url) == ("POST", "https://provider.example/v1/images/generations")
        assert kwargs["allow_redirects"] is False
        assert kwargs["json"]["size"] == "1024x1024"
        assert "ignored" not in kwargs["json"]
        assert kwargs["headers"]["Authorization"] == "Bearer secret-test-key"

    asyncio.run(run())


def test_openai_edit_upload_is_multipart_and_maps_path():
    async def run():
        session = _session({"data": [{"b64_json": base64.b64encode(_png()).decode()}]})
        node = Node(url="https://provider.example/v1")
        media = await providers.generate(session, node, "edit", "edit this", [_png()], {})
        assert media.extension == "png"
        method, url, kwargs = session.calls[0]
        assert (method, url) == ("POST", "https://provider.example/v1/images/edits")
        assert kwargs["data"] is not None
        assert "json" not in kwargs

    asyncio.run(run())


def test_openai_explicit_generations_with_references_keeps_json_image_fields():
    async def run():
        session = _session({"data": [{"b64_json": base64.b64encode(_png()).decode()}]})
        node = Node(url="https://provider.example/v1/images/generations")
        media = await providers.generate(session, node, "edit", "edit this", [_png()], {})
        assert media.extension == "png"
        method, url, kwargs = session.calls[0]
        # Relays often implement only the generations route; do not rewrite it.
        assert (method, url) == ("POST", "https://provider.example/v1/images/generations")
        assert "data" not in kwargs
        body = kwargs["json"]
        assert body["image"].startswith("data:image/png;base64,")
        assert body["n"] == 1

    asyncio.run(run())


def test_openai_image_aspect_ratio_converts_to_size_only_without_explicit_size():
    async def run():
        session = _session({"data": [{"b64_json": base64.b64encode(_png()).decode()}]})
        node = Node()
        await providers.generate(session, node, "image", "paint", [], {"aspect_ratio": "16:9"})
        body = session.calls[0][2]["json"]
        assert body["size"] == "1024x576"
        assert "aspect_ratio" not in body

        session = _session({"data": [{"b64_json": base64.b64encode(_png()).decode()}]})
        await providers.generate(session, node, "image", "paint", [], {"aspect_ratio": "16:9", "size": "512x512"})
        body = session.calls[0][2]["json"]
        assert body["size"] == "512x512"
        assert "aspect_ratio" not in body

    asyncio.run(run())


def test_openai_chat_modalities_are_opt_in_per_node():
    async def run():
        payload = {"choices": [{"message": {"content": [{"type": "image_url", "image_url": {"url": "https://cdn.example/a.png"}}]}}]}
        plain = FakeSession([FakeResponse(_json(payload)), FakeResponse(_png())])
        await providers.generate(plain, Node(kind="openai_chat", result_hosts=frozenset({"cdn.example"})), "image", "paint", [], {})
        assert "modalities" not in plain.calls[0][2]["json"]

        opted_in = FakeSession([FakeResponse(_json(payload)), FakeResponse(_png())])
        node = NodeConfig.from_dict({
            "name": "chat", "kind": "openai_chat",
            "url": "https://provider.example/v1", "model": "chat-model",
            "modalities": ["image", "text"], "result_hosts": ["cdn.example"],
        })
        await providers.generate(opted_in, node, "image", "paint", [], {})
        assert opted_in.calls[0][2]["json"]["modalities"] == ["image", "text"]

    asyncio.run(run())


def test_generated_image_url_uses_exact_allowlist_and_sends_no_key():
    async def run():
        session = _session(
            {"data": [{"url": "https://cdn.example/image.png"}]},
        )
        session.responses.append(FakeResponse(_png()))
        node = Node(result_hosts=frozenset({"cdn.example"}))
        media = await providers.generate(session, node, "image", "a pixel", [], {})
        assert media.data == _png()
        assert session.calls[1][0] == "GET"
        assert session.calls[1][2]["headers"] == {}
        assert all("Authorization" not in call[2]["headers"] for call in session.calls[1:])

    asyncio.run(run())


def test_generated_image_url_disallowed_hostname_does_not_fetch():
    async def run():
        session = _session({"data": [{"url": "https://evil.example/image.png"}]})
        with pytest.raises(ProviderError, match="disallowed"):
            await providers.generate(session, Node(), "image", "a pixel", [], {})
        assert len(session.calls) == 1

    asyncio.run(run())


def test_redirect_and_http_error_are_sanitized():
    async def run():
        redirect = FakeSession([FakeResponse(b"leaked body", 302, {"Location": "https://evil.example"})])
        with pytest.raises(ProviderError, match="redirects") as exc:
            await providers.fetch_image(redirect, "https://images.example/x.png", ["images.example"])
        assert "leaked" not in str(exc.value)

        failure = FakeSession([FakeResponse(b"private key text", 500)])
        with pytest.raises(ProviderError) as exc:
            await providers.fetch_image(failure, "https://images.example/x.png", ["images.example"])
        assert "private" not in str(exc.value)

    asyncio.run(run())


def test_fetch_requires_exact_host_allowlist_and_valid_image_signature():
    async def run():
        with pytest.raises(ProviderError, match="host"):
            await providers.fetch_image(FakeSession([]), "https://images.example/x.png", ["example"])
        fake = FakeSession([FakeResponse(b"<svg><script>x</script></svg>")])
        with pytest.raises(ProviderError, match="unsupported"):
            await providers.fetch_image(fake, "https://images.example/x.svg", ["images.example"])

    asyncio.run(run())


def test_compressed_json_is_bounded_and_decoded():
    async def run():
        compressed = gzip.compress(_json({"data": [{"b64_json": base64.b64encode(_png()).decode()}]}))
        response = FakeResponse(compressed, headers={"Content-Length": str(len(compressed)), "Content-Encoding": "gzip"})
        session = FakeSession([response])
        status, raw, headers = await providers._request(session, "POST", "https://provider.example/v1", timeout=5)
        assert status == 200
        assert json.loads(raw)["data"]
        assert headers["Content-Encoding"] == "identity"

    asyncio.run(run())


def test_gzip_decompression_bomb_is_stopped_at_output_bound():
    bomb = gzip.compress(b"x" * 100_000)
    with pytest.raises(ProviderError, match="too large"):
        providers._decode_http_body(bomb, {"Content-Encoding": "gzip"}, 1024)


def test_openai_chat_extracts_base64_image_and_encodes_references():
    async def run():
        session = _session({"choices": [{"message": {"content": [
            {"type": "text", "text": "done"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(_png()).decode()}},
        ]}}]})
        node = Node(kind="openai_chat", url="https://provider.example/v1")
        media = await providers.generate(session, node, "edit", "modify", [_png()], {})
        assert media.data == _png()
        message = session.calls[0][2]["json"]["messages"][0]["content"]
        assert message[0]["image_url"]["url"].startswith("data:image/png;base64,")
        assert session.calls[0][1] == "https://provider.example/v1/chat/completions"

    asyncio.run(run())


def test_openai_chat_accepts_chat_completions_images_array_url():
    async def run():
        session = _session(
            {"choices": [{"message": {"images": [{"image_url": {"url": "https://provider.example/x.png"}}]}}]},
        )
        session.responses.append(FakeResponse(_png()))
        media = await providers.generate(session, Node(kind="openai_chat"), "image", "a pixel", [], {})
        assert media.data == _png()

    asyncio.run(run())


def test_gemini_native_inline_data_and_generate_content_contract():
    async def run():
        session = _session({"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(_png()).decode()}},
        ]}}]})
        node = Node(kind="gemini_official", url="https://generativelanguage.example/v1/models/image:generateContent")
        media = await providers.generate(session, node, "image", "paint", [_png()], {"aspect_ratio": "1:1"})
        assert media.data == _png()
        method, url, kwargs = session.calls[0]
        assert method == "POST" and url == node.url
        assert kwargs["json"]["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/png"
        assert kwargs["json"]["generationConfig"]["imageConfig"] == {"aspectRatio": "1:1"}
        assert kwargs["headers"]["x-goog-api-key"] == node.key

    asyncio.run(run())


def test_custom_endpoint_contract_and_image_response():
    async def run():
        session = _session({"media": {"kind": "image", "data": base64.b64encode(_png()).decode(), "mime_type": "image/png"}})
        node = Node(kind="custom_endpoint", url="https://custom.example/omni")
        media = await providers.generate(session, node, "image", "paint", [_png()], {"quality": "high"})
        assert media.data == _png()
        body = session.calls[0][2]["json"]
        assert body["action"] == "generate"
        assert body["references"] == [{"mime_type": "image/png", "data": base64.b64encode(_png()).decode()}]

    asyncio.run(run())


def test_video_submit_poll_and_content_are_same_provider():
    async def run():
        session = FakeSession([
            FakeResponse(_json({"id": "job/1", "status": "queued"})),
            FakeResponse(_json({"id": "job/1", "status": "completed"})),
            FakeResponse(_png_video_fixture()),
        ])
        node = Node(kind="video", url="https://video.example/v1/videos", poll_interval=0.05)
        media = await providers.generate(session, node, "video", "animate", [], {})
        assert media.kind == "video" and media.extension == "mp4"
        assert [call[0] for call in session.calls] == ["POST", "GET", "GET"]
        request = session.calls[0][2]
        assert request["headers"]["Content-Type"] == "application/json"
        assert request["json"] == {"model": "image-model", "prompt": "animate", "mode": "text"}
        assert "data" not in request
        assert session.calls[1][1] == "https://video.example/v1/videos/job%2F1"
        assert session.calls[2][1] == "https://video.example/v1/videos/job%2F1/content"
        assert session.calls[2][2]["headers"]["Authorization"] == "Bearer secret-test-key"

    asyncio.run(run())


def _png_video_fixture() -> bytes:
    # Minimal bounded MP4 ftyp box; protocol tests intentionally do not decode.
    return struct.pack(">I4s4s4s", 16, b"ftyp", b"isom", b"isom")


def test_video_json_submission_includes_reference_mode_images_and_options():
    async def run():
        session = FakeSession([
            FakeResponse(_json({"id": "job1", "status": "queued"})),
            FakeResponse(_json({"data": {"status": "SUCCESS", "metadata": {"video_url": "https://video.example/out.mp4"}}})),
            FakeResponse(_png_video_fixture()),
        ])
        node = Node(kind="video", url="https://video.example/v1/videos", poll_interval=0.05)
        media = await providers.generate(session, node, "video", "animate", [_png()], {"seconds": 4})
        assert media.kind == "video"
        request = session.calls[0][2]
        assert request["json"] == {
            "model": "image-model",
            "prompt": "animate",
            "mode": "reference",
            "images": [f"data:image/png;base64,{base64.b64encode(_png()).decode('ascii')}"],
            "seconds": 4,
        }
        assert "data" not in request
        assert session.calls[1][1] == "https://video.example/v1/videos/job1"
        assert session.calls[2][1] == "https://video.example/out.mp4"
        assert "Authorization" not in session.calls[2][2]["headers"]

    asyncio.run(run())


@pytest.mark.parametrize("references", [[], [_png()]], ids=["text", "reference"])
def test_video_explicit_multipart_compatibility_and_nested_task_aliases(references):
    async def run():
        session = FakeSession([
            FakeResponse(_json({"data": {"task_id": "job1", "status": "SUBMITTED"}})),
            FakeResponse(_json({"metadata": {"state": "COMPLETED", "data": {"output": "https://video.example/out.mp4"}}})),
            FakeResponse(_png_video_fixture()),
        ])
        node = NodeConfig.from_dict({
            "name": "legacy",
            "kind": "video",
            "url": "https://video.example/v1/videos",
            "model": "video-model",
            "video_protocol": "multipart",
            "poll_interval": 0.05,
        })
        media = await providers.generate(session, node, "video", "animate", references, {"seconds": 5})
        assert media.kind == "video"
        request = session.calls[0][2]
        assert "json" not in request
        form = request["data"]
        assert form.headers["Content-Type"].startswith("multipart/form-data; boundary=")

        class Buffer:
            data = bytearray()

            async def write(self, data):
                self.data.extend(data)

        buffer = Buffer()
        await form.write(buffer)
        assert b'name="model"\r\n\r\nvideo-model\r\n' in buffer.data
        assert b'name="prompt"\r\n\r\nanimate\r\n' in buffer.data
        assert b'name="seconds"\r\n\r\n5\r\n' in buffer.data
        assert (b'name="input_reference"' in buffer.data) == bool(references)
        if references:
            assert references[0] in buffer.data
        assert node.video_protocol == "multipart"
        assert session.calls[1][1] == "https://video.example/v1/videos/job1"
        assert session.calls[2][1] == "https://video.example/out.mp4"

    asyncio.run(run())


def test_video_nested_media_url_wins_over_top_level_content_url():
    async def run():
        session = FakeSession([
            FakeResponse(_json({"id": "job1", "status": "queued"})),
            FakeResponse(_json({
                "status": "SUCCESS",
                "content_url": "https://video.example/v1/videos/job1/content",
                "metadata": {"url": "https://video.example/out.mp4"},
            })),
            FakeResponse(_png_video_fixture()),
        ])
        node = Node(kind="video", url="https://video.example/v1/videos", poll_interval=0.05)
        media = await providers.generate(session, node, "video", "go", [], {})
        assert media.kind == "video"
        assert session.calls[2][1] == "https://video.example/out.mp4"
        assert "Authorization" not in session.calls[2][2]["headers"]

    asyncio.run(run())


def test_video_generations_endpoint_keeps_poll_and_content_paths():
    async def run():
        session = FakeSession([
            FakeResponse(_json({"id": "job1", "status": "queued"})),
            FakeResponse(_json({"status": "completed"})),
            FakeResponse(_png_video_fixture()),
        ])
        node = Node(kind="video", url="https://video.example/v1/videos/generations", poll_interval=0.05)
        media = await providers.generate(session, node, "video", "go", [], {})
        assert media.kind == "video"
        assert session.calls[1][1] == "https://video.example/v1/videos/generations/job1"
        assert session.calls[2][1] == "https://video.example/v1/videos/generations/job1/content"

    asyncio.run(run())


def test_video_poll_tolerates_transient_failures_but_gives_up_after_three():
    async def run():
        recovered = FakeSession([
            FakeResponse(_json({"id": "job1", "status": "queued"})),
            FakeResponse(b"{}", status=500),
            FakeResponse(_json({"status": "completed"})),
            FakeResponse(_png_video_fixture()),
        ])
        node = Node(kind="video", url="https://video.example/v1/videos", poll_interval=0.05)
        assert (await providers.generate(recovered, node, "video", "go", [], {})).kind == "video"
        assert [call[1] for call in recovered.calls].count("https://video.example/v1/videos/job1") == 2

        broken = FakeSession([
            FakeResponse(_json({"id": "job1", "status": "queued"})),
            FakeResponse(b"{}", status=500),
            FakeResponse(b"{}", status=500),
            FakeResponse(b"{}", status=500),
        ])
        with pytest.raises(providers.VideoSubmissionError, match="follow-up failed") as failed:
            await providers.generate(broken, node, "video", "go", [], {})
        assert failed.value.accepted is True
        assert failed.value.task_id == "job1"

    asyncio.run(run())


@pytest.mark.parametrize("status, uncertain", [(400, False), (401, False), (408, True), (409, True), (503, True)])
@pytest.mark.parametrize("protocol", ["json", "multipart"])
def test_video_post_failure_classifies_rejection_vs_uncertainty(status, uncertain, protocol):
    async def run():
        session = FakeSession([FakeResponse(b"{}", status=status)])
        node = Node(kind="video", url="https://video.example/v1/videos")
        node.video_protocol = protocol
        with pytest.raises(ProviderError) as failure:
            await providers.generate(session, node, "video", "animate", [], {})
        assert isinstance(failure.value, providers.VideoSubmissionError) is uncertain
        if uncertain:
            assert failure.value.accepted is False
        assert [call[0] for call in session.calls] == ["POST"]

    asyncio.run(run())


@pytest.mark.parametrize("ratio, expected", [("inf:inf", ""), ("nan:1", ""), ("1e308:1e308", "1024x1024"), ("1e308:1e-308", "1024x16")])
def test_image_aspect_ratio_handles_nonfinite_and_extreme_inputs(ratio, expected):
    assert providers._aspect_ratio_to_size(ratio) == expected


def test_video_accepted_task_poll_failure_stops_before_any_fallback_submission():
    async def run():
        primary = FakeSession([
            FakeResponse(_json({"id": "paid-primary", "status": "queued"})),
            FakeResponse(b"{}", status=500),
            FakeResponse(b"{}", status=500),
            FakeResponse(b"{}", status=500),
        ])
        node = Node(kind="video", url="https://primary.example/v1/videos", poll_interval=0.05)
        with pytest.raises(providers.VideoSubmissionError) as captured:
            await providers.generate(primary, node, "video", "animate", [], {})
        assert captured.value.accepted is True
        assert captured.value.task_id == "paid-primary"
        assert [call[0] for call in primary.calls].count("POST") == 1
        assert [call[0] for call in primary.calls].count("GET") == 3

        # The adapter treats VideoSubmissionError as terminal instead of trying
        # the next node; direct provider test proves the original POST remains unique.
        assert "fallback was stopped" in str(captured.value)

    asyncio.run(run())


def test_video_deadline_expiry_does_not_issue_an_extra_poll_request(monkeypatch):
    clock = {"now": 0.0}

    async def fake_sleep(delay):
        clock["now"] += delay

    monkeypatch.setattr(providers.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(providers.asyncio, "sleep", fake_sleep)

    async def run():
        session = FakeSession([FakeResponse(_json({"id": "job1", "status": "queued"}))])
        node = Node(kind="video", url="https://video.example/v1/videos", poll_interval=2.0)
        node.poll_timeout = 1.0
        with pytest.raises(providers.VideoSubmissionError, match="polling timed out"):
            await providers.generate(session, node, "video", "animate", [], {})
        assert [call[0] for call in session.calls] == ["POST"]

    asyncio.run(run())


def test_video_rejects_cross_host_content_and_invalid_poll_template():
    async def run():
        session = FakeSession([
            FakeResponse(_json({"id": "job1", "status": "queued"})),
            FakeResponse(_json({"id": "job1", "status": "completed", "content_url": "https://evil.example/video"})),
        ])
        node = Node(kind="video", url="https://video.example/v1/videos", poll_interval=0.05)
        with pytest.raises(providers.VideoSubmissionError) as captured:
            await providers.generate(session, node, "video", "animate", [], {})
        assert captured.value.accepted is True
        assert captured.value.task_id == "job1"

        for poll_url in ("https://evil.example/status/{id}", "https://video.example/status"):
            bad = Node(kind="video", url=node.url, poll_url=poll_url)
            bad_session = FakeSession([])
            with pytest.raises(ProviderError, match="poll"):
                await providers.generate(bad_session, bad, "video", "animate", [], {})
            assert not bad_session.calls

    asyncio.run(run())


def test_optimize_openai_compatible_chat_and_video_fallback():
    async def run():
        session = _session({"choices": [{"message": {"content": "a sharper prompt"}}]})
        result = await providers.optimize(session, Node(kind="openai_chat"), "a prompt")
        assert result == "a sharper prompt"
        assert session.calls[0][1] == "https://provider.example/v1/chat/completions"

        video_node = Node(kind="video")
        assert await providers.optimize(FakeSession([]), video_node, "keep me") == "keep me"

    asyncio.run(run())


def test_reference_validation_and_untrusted_options_are_bounded():
    async def run():
        for bad_ref in (b"not-an-image", b"<svg><rect/></svg>", b""):
            with pytest.raises(ProviderError):
                await providers.generate(FakeSession([]), Node(), "edit", "prompt", [bad_ref], {})
        with pytest.raises(ProviderError, match="options"):
            await providers.generate(FakeSession([]), Node(), "image", "prompt", [], {"size": ["not scalar"]})
        with pytest.raises(ProviderError, match="prompt"):
            await providers.generate(FakeSession([]), Node(), "image", " ", [], {})

    asyncio.run(run())


def test_compressed_content_is_signature_checked_after_decompression():
    async def run():
        compressed = gzip.compress(_png())
        session = FakeSession([FakeResponse(compressed, headers={"Content-Length": str(len(compressed)), "Content-Encoding": "gzip"})])
        result = await providers.fetch_image(session, "https://images.example/a.png", ["images.example"])
        assert result == _png()

    asyncio.run(run())


def test_video_accepts_task_id_alias_and_direct_media_url():
    async def run():
        session = FakeSession([
            FakeResponse(_json({"task_id": "job1", "status": "completed", "url": "https://video.example/out.mp4"})),
            FakeResponse(_png_video_fixture()),
        ])
        node = Node(kind="video", url="https://video.example/v1/videos", poll_interval=0.05)
        media = await providers.generate(session, node, "video", "go", [], {})
        assert media.kind == "video" and media.extension == "mp4"
        assert [call[0] for call in session.calls] == ["POST", "GET"]
        assert session.calls[1][1] == "https://video.example/out.mp4"

    asyncio.run(run())


def test_video_completed_submit_without_id_downloads_direct_url():
    async def run():
        session = FakeSession([
            FakeResponse(_json({"status": "completed", "download_url": "https://video.example/out.mp4"})),
            FakeResponse(_png_video_fixture()),
        ])
        node = Node(kind="video", url="https://video.example/v1/videos", poll_interval=0.05)
        media = await providers.generate(session, node, "video", "go", [], {})
        assert media.kind == "video" and media.extension == "mp4"
        assert [call[0] for call in session.calls] == ["POST", "GET"]

    asyncio.run(run())


def test_large_base64_image_response_is_not_capped_by_control_json_limit():
    async def run():
        # Real image APIs commonly inline several MiB of base64 JSON; the
        # 2 MiB control-plane JSON bound must not reject them.
        large = _png() + b"\x00" * (2 * 1024 * 1024)
        session = _session({"data": [{"b64_json": base64.b64encode(large).decode()}]})
        media = await providers.generate(session, Node(), "image", "large", [], {})
        assert media.data == large and media.extension == "png"

    asyncio.run(run())


def test_video_poll_and_content_preserve_base_query():
    async def run():
        session = FakeSession([
            FakeResponse(_json({"id": "job1", "status": "queued"})),
            FakeResponse(_json({"id": "job1", "status": "completed"})),
            FakeResponse(_png_video_fixture()),
        ])
        node = Node(
            kind="video",
            url="https://video.example/v1/videos?api-version=2024",
            poll_interval=0.05,
        )
        media = await providers.generate(session, node, "video", "go", [], {})
        assert media.kind == "video"
        assert session.calls[1][1] == "https://video.example/v1/videos/job1?api-version=2024"
        assert session.calls[2][1] == "https://video.example/v1/videos/job1/content?api-version=2024"

    asyncio.run(run())


def _png_with_text_chunk(payload: bytes) -> bytes:
    """Insert a tEXt chunk right after IHDR (well inside the first 512 bytes)."""
    body = b"tEXt" + payload
    chunk = struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    base = _png()
    return base[:33] + chunk + base[33:]


def test_png_with_embedded_svg_like_metadata_is_not_rejected_as_svg():
    async def run():
        # Some image APIs (e.g. gpt-image) embed SVG watermark metadata inside a
        # valid PNG; that must not make the raster payload look like an SVG.
        png = _png_with_text_chunk(b'Comment\x00<svg width="716" height="716"></svg>')
        assert png.index(b"<svg") < 512
        session = _session({"data": [{"b64_json": base64.b64encode(png).decode()}]})
        media = await providers.generate(session, Node(), "image", "a pixel", [], {})
        assert media.extension == "png" and media.data == png

    asyncio.run(run())


def test_textual_svg_payloads_are_still_rejected():
    assert providers._media_signature(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>') is None
    assert providers._media_signature(b'  <?xml version="1.0"?><svg></svg>') is None
    assert providers._media_signature(b"\xef\xbb\xbf<svg></svg>") is None


def test_openai_image_blank_b64_json_falls_back_to_url():
    async def run():
        for placeholder in ("", "   "):
            session = _session({"data": [{"b64_json": placeholder, "url": "https://cdn.example/out.png"}]})
            session.responses.append(FakeResponse(_png()))
            node = Node(result_hosts=frozenset({"cdn.example"}))
            media = await providers.generate(session, node, "image", "a pixel", [], {})
            assert media.data == _png()
            assert [call[0] for call in session.calls] == ["POST", "GET"]
            assert session.calls[1][1] == "https://cdn.example/out.png"

    asyncio.run(run())


def test_openai_image_non_string_b64_json_is_rejected():
    async def run():
        session = _session({"data": [{"b64_json": 123, "url": "https://cdn.example/out.png"}]})
        with pytest.raises(ProviderError, match="embedded"):
            await providers.generate(session, Node(), "image", "a pixel", [], {})

    asyncio.run(run())


def test_openai_chat_blank_base64_falls_back_to_url():
    async def run():
        session = _session({"choices": [{"message": {"images": [
            {"b64_json": "", "url": "https://cdn.example/out.png"},
        ]}}]})
        session.responses.append(FakeResponse(_png()))
        node = Node(kind="openai_chat", result_hosts=frozenset({"cdn.example"}))
        media = await providers.generate(session, node, "image", "a pixel", [], {})
        assert media.data == _png()

    asyncio.run(run())


@pytest.mark.parametrize("shape", ["url", "markdown", "text_part", "data_uri", "images_url", "images_string"])
def test_parity_chat_accepts_text_and_image_response_shapes(shape):
    async def run():
        url = "https://provider.example/out.png"
        data_uri = "data:image/png;base64," + base64.b64encode(_png()).decode()
        message = {
            "url": {"content": url},
            "markdown": {"content": f"完成：![result]({url})"},
            "text_part": {"content": [{"type": "text", "text": f"![result]({url})"}]},
            "data_uri": {"content": data_uri},
            "images_url": {"images": [{"url": url}]},
            "images_string": {"images": [url]},
        }[shape]
        session = _session({"choices": [{"message": message}]})
        if shape != "data_uri":
            session.responses.append(FakeResponse(_png()))
        media = await providers.generate(session, Node(kind="openai_chat"), "image", "paint", [], {})
        assert media.data == _png()
        assert len(session.calls) == (1 if shape == "data_uri" else 2)
        if len(session.calls) == 2:
            assert session.calls[1][2]["headers"] == {}

    asyncio.run(run())


@pytest.mark.parametrize("text_shape", ["document_url", "reference_url", "markdown", "data_uri", "ordinary_text"])
@pytest.mark.parametrize("image_shape", ["image_url", "b64_json", "url"])
def test_chat_structured_image_precedes_text_links(text_shape, image_shape):
    async def run():
        generated = _png_with_text_chunk(b"Comment\x00generated-result")
        source = _png_with_text_chunk(b"Comment\x00original-reference")
        encoded = base64.b64encode(generated).decode()
        reference_uri = "data:image/png;base64," + base64.b64encode(source).decode()
        text = {
            "document_url": "https://docs.example/help",
            "reference_url": "Original reference: https://provider.example/source.png",
            "markdown": "Reference: ![source](https://provider.example/source.png)",
            "data_uri": reference_uri,
            "ordinary_text": "Here is the generated image.",
        }[text_shape]
        image = {
            "image_url": {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}},
            "b64_json": {"type": "output_image", "b64_json": encoded},
            "url": {"type": "image", "url": "/generated.png"},
        }[image_shape]
        session = _session({"choices": [{"message": {"content": [
            {"type": "text", "text": text}, image,
        ]}}]})
        session.responses.append(FakeResponse(generated if image_shape == "url" else source))
        media = await providers.generate(session, Node(kind="openai_chat"), "image", "paint", [], {})
        assert media.data == generated
        assert [call[0] for call in session.calls] == (["POST", "GET"] if image_shape == "url" else ["POST"])
        if image_shape == "url":
            assert session.calls[1][1] == "https://provider.example/generated.png"
            assert session.calls[1][2]["headers"] == {}

    asyncio.run(run())


@pytest.mark.parametrize("location", ["message_images", "payload_images", "nested_image", "nested_images"])
@pytest.mark.parametrize("image_shape", ["object", "string"])
def test_chat_explicit_image_fields_precede_content_links(location, image_shape):
    async def run():
        generated = _png_with_text_chunk(b"Comment\x00generated-result")
        uri = "data:image/png;base64," + base64.b64encode(generated).decode()
        image = {"image_url": {"url": uri}} if image_shape == "object" else uri
        message = {"content": "https://docs.example/help"}
        payload = {"choices": [{"message": message}]}
        if location == "message_images":
            message["images"] = [image]
        elif location == "payload_images":
            payload["images"] = [image]
        elif location == "nested_image":
            message["content"] = {"text": message["content"], "image": image}
        else:
            message["content"] = {"text": message["content"], "images": [image]}
        session = _session(payload)
        media = await providers.generate(session, Node(kind="openai_chat"), "image", "paint", [], {})
        assert media.data == generated
        assert [call[0] for call in session.calls] == ["POST"]

    asyncio.run(run())


@pytest.mark.parametrize("invalid_image", [
    {"type": "image_url", "image_url": {"url": "https://untrusted.example/out.png"}},
    {"type": "output_image", "b64_json": "not-valid-base64"},
])
def test_chat_invalid_structured_image_does_not_fall_back_to_text(invalid_image):
    async def run():
        session = _session({"choices": [{"message": {"content": [
            {"type": "text", "text": "https://provider.example/reference.png"}, invalid_image,
        ]}}]})
        session.responses.append(FakeResponse(_png()))
        with pytest.raises(ProviderError):
            await providers.generate(session, Node(kind="openai_chat"), "image", "paint", [], {})
        assert [call[0] for call in session.calls] == ["POST"]

    asyncio.run(run())


@pytest.mark.parametrize("limit", ["array", "depth", "visited"])
def test_chat_text_fallback_respects_structured_search_limits(limit):
    async def run():
        generated = _png_with_text_chunk(b"Comment\x00generated-result")
        source = _png_with_text_chunk(b"Comment\x00text-fallback")
        uri = "data:image/png;base64," + base64.b64encode(generated).decode()
        image = {"type": "image_url", "image_url": {"url": uri}}
        fallback = {"type": "text", "text": "data:image/png;base64," + base64.b64encode(source).decode()}
        if limit == "array":
            content = [fallback, *([None] * 127), image]
        elif limit == "depth":
            nested = image
            for _ in range(9):
                nested = {"content": nested}
            content = [fallback, nested]
        else:
            content = [fallback, *({"content": [None] * 128} for _ in range(4)), image]
        session = _session({"choices": [{"message": {"content": content}}]})
        media = await providers.generate(session, Node(kind="openai_chat"), "image", "paint", [], {})
        assert media.data == source
        assert [call[0] for call in session.calls] == ["POST"]

    asyncio.run(run())


def test_chat_keeps_first_structured_image_before_later_text_links():
    async def run():
        generated = _png_with_text_chunk(b"Comment\x00first-generated-result")
        uri = "data:image/png;base64," + base64.b64encode(generated).decode()
        session = _session({"choices": [{"message": {"content": [
            {"type": "image_url", "image_url": {"url": uri}},
            {"type": "text", "text": "https://docs.example/help"},
            {"type": "image", "url": "https://provider.example/second.png"},
        ]}}]})
        media = await providers.generate(session, Node(kind="openai_chat"), "image", "paint", [], {})
        assert media.data == generated
        assert [call[0] for call in session.calls] == ["POST"]

    asyncio.run(run())


def test_parity_chat_reference_order_and_image_options():
    async def run():
        session = _session({"choices": [{"message": {"images": [
            {"b64_json": base64.b64encode(_png()).decode()},
        ]}}]})
        await providers.generate(session, Node(kind="openai_chat"), "edit", "paint", [_png()], {
            "size": "1024x1536", "aspect_ratio": "2:3", "image_size": "2K", "quality": "high",
            "max_output_tokens": 100,
        })
        body = session.calls[0][2]["json"]
        content = body["messages"][0]["content"]
        assert content[0]["type"] == "image_url"
        assert content[-1] == {"type": "text", "text": "paint"}
        assert body["size"] == "1024x1536"
        assert body["aspect_ratio"] == "2:3"
        assert body["image_size"] == "2K" and body["quality"] == "high"
        assert body["max_tokens"] == 100
        assert "max_output_tokens" not in body

    asyncio.run(run())


@pytest.mark.parametrize("kind, payload", [
    ("openai_image", {"data": [{"url": "/files/out.png"}]}),
    ("openai_chat", {"choices": [{"message": {"images": [{"url": "/files/out.png"}]}}]}),
])
def test_parity_relative_image_results_are_resolved_then_checked(kind, payload):
    async def run():
        session = _session(payload)
        session.responses.append(FakeResponse(_png()))
        media = await providers.generate(session, Node(kind=kind), "image", "paint", [], {})
        assert media.data == _png()
        assert session.calls[1][1] == "https://provider.example/files/out.png"
        assert session.calls[1][2]["headers"] == {}

    asyncio.run(run())


@pytest.mark.parametrize("base, expected", [
    ("https://gemini.example", "https://gemini.example/v1beta/models/image-model:generateContent"),
    ("https://gemini.example/v1", "https://gemini.example/v1/models/image-model:generateContent"),
    ("https://gemini.example/proxy/v1beta?region=test", "https://gemini.example/proxy/v1beta/models/image-model:generateContent?region=test"),
    ("https://gemini.example/proxy/models", "https://gemini.example/proxy/models/image-model:generateContent"),
    ("https://gemini.example/v1/models/pinned", "https://gemini.example/v1/models/pinned:generateContent"),
    ("https://gemini.example/v1/models/pinned:generateContent?region=test", "https://gemini.example/v1/models/pinned:generateContent?region=test"),
])
def test_parity_gemini_resolves_native_endpoint(base, expected):
    async def run():
        session = _session({"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(_png()).decode()}},
        ]}}]})
        media = await providers.generate(session, Node(kind="gemini_official", url=base), "image", "paint", [], {})
        assert session.calls[0][1] == expected
        assert media.model == ("pinned" if "/pinned" in expected else "image-model")
        assert session.calls[0][2]["headers"]["x-goog-api-key"] == "secret-test-key"

    asyncio.run(run())


def test_parity_gemini_parameters_and_final_image():
    async def run():
        final = _png_with_text_chunk(b"Comment\x00final")
        session = _session({"candidates": [{"content": {"parts": [
            {"thought": True, "inlineData": {"mimeType": "image/png", "data": base64.b64encode(_png()).decode()}},
            {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(final).decode()}},
        ]}}]})
        media = await providers.generate(session, Node(kind="gemini_official"), "image", "paint", [], {
            "top_p": 0.8, "top_k": 20, "max_output_tokens": 100, "seed": 42,
            "size": "1024x576", "image_size": "2k",
        })
        config = session.calls[0][2]["json"]["generationConfig"]
        assert config["topP"] == 0.8 and config["topK"] == 20
        assert config["maxOutputTokens"] == 100 and config["seed"] == 42
        assert "top_p" not in config and "top_k" not in config
        assert config["imageConfig"] == {"aspectRatio": "16:9", "imageSize": "2K"}
        assert media.data == final

    asyncio.run(run())


def test_parity_gif_defaults_and_reference_edits_endpoint():
    async def run():
        for refs in ([], [_png()]):
            session = _session({"data": [{"b64_json": base64.b64encode(_GIF).decode()}]})
            node = Node(url="https://provider.example/v1/images/generations?api-version=test", model="gpt-image-2.6-flare")
            media = await providers.generate(session, node, "gif", "wave", refs, {})
            assert media.extension == "gif"
            _, url, kwargs = session.calls[0]
            if refs:
                assert url == "https://provider.example/v1/images/edits?api-version=test"
                fields = {str(item[0]["name"]): item[2] for item in kwargs["data"]._fields}
                assert fields["output_format"] == "gif"
                assert fields["size"] == "auto" and fields["frame_count"] == "9"
                assert fields["frame_duration_ms"] == "200"
                assert "json" not in kwargs
            else:
                assert kwargs["json"]["output_format"] == "gif"
                assert kwargs["json"]["size"] == "auto"
                assert kwargs["json"]["frame_count"] == 9
                assert kwargs["json"]["frame_duration_ms"] == 200

    asyncio.run(run())


@pytest.mark.parametrize("options", [
    {"frame_count": 17}, {"frame_count": "abc"}, {"frame_duration_ms": 19},
    {"size": "1023x1024"}, {"aspect_ratio": "1:1"}, {"complexity": "ultra"},
    {"stream": True}, {"partial_images": 1}, {"mask": "x"}, {"output_compression": 90},
])
def test_parity_invalid_gif_options_fail_before_io(options):
    async def run():
        session = FakeSession([])
        with pytest.raises(ProviderError, match="GIF"):
            await providers.generate(session, Node(model="gpt-image-2.6-flare"), "gif", "wave", [], options)
        assert not session.calls

    asyncio.run(run())


def test_parity_output_format_gif_rejects_static_output_for_image_mode():
    async def run():
        session = _session({"data": [{"b64_json": base64.b64encode(_png()).decode()}]})
        with pytest.raises(ProviderError, match="GIF"):
            await providers.generate(session, Node(model="gpt-image-2.6-flare"), "image", "wave", [], {"output_format": "gif"})

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["openai_image", "openai_chat", "custom_endpoint"])
def test_parity_multiple_outputs_are_rejected_before_io(kind):
    async def run():
        session = FakeSession([])
        with pytest.raises(ProviderError, match="n"):
            await providers.generate(session, Node(kind=kind), "image", "paint", [], {"n": 2})
        assert not session.calls

    asyncio.run(run())


@pytest.mark.parametrize("value", [
    "https://evil.example/out.png", "//evil.example/out.png", "http://provider.example/out.png",
    "https://user:password@provider.example/out.png", "https://127.0.0.1/out.png", "../x\\evil.png",
])
@pytest.mark.parametrize("kind", ["openai_image", "openai_chat"])
def test_parity_relative_result_support_keeps_url_restrictions(kind, value):
    async def run():
        payload = {"data": [{"url": value}]} if kind == "openai_image" else {"choices": [{"message": {"images": [{"url": value}]}}]}
        session = _session(payload)
        with pytest.raises(ProviderError):
            await providers.generate(session, Node(kind=kind), "image", "paint", [], {})
        assert [call[0] for call in session.calls] == ["POST"]

    asyncio.run(run())


@pytest.mark.parametrize("kind,model", [("openai_image", "old-image"), ("openai_chat", "gpt-image-2.6-flare"), ("gemini_official", "gemini-image")])
def test_parity_gif_incapable_nodes_are_rejected_before_io(kind, model):
    async def run():
        session = FakeSession([])
        with pytest.raises(ProviderError, match="GIF"):
            await providers.generate(session, Node(kind=kind, model=model), "gif", "wave", [], {})
        assert session.calls == []

    asyncio.run(run())


def test_parity_custom_contract_still_accepts_native_gif():
    async def run():
        session = _session({"media": {"kind": "image", "data": base64.b64encode(_GIF).decode(), "mime_type": "image/gif"}})
        node = Node(kind="custom_endpoint", url="https://custom.example/generate")
        media = await providers.generate(session, node, "gif", "wave", [], {})
        assert media.extension == "gif" and media.data == _GIF
        body = session.calls[0][2]["json"]
        assert body["action"] == "generate" and body["mode"] == "gif"
        assert body["options"] == {"output_format": "gif", "frame_count": 9, "frame_duration_ms": 200, "size": "auto"}
        assert session.calls[0][1] == node.url

    asyncio.run(run())


def test_parity_gemini_never_returns_thought_only_image():
    async def run():
        session = _session({"candidates": [{"content": {"parts": [
            {"thought": True, "inlineData": {"mimeType": "image/png", "data": base64.b64encode(_png()).decode()}},
        ]}}]})
        with pytest.raises(ProviderError, match="no image"):
            await providers.generate(session, Node(kind="gemini_official"), "image", "paint", [], {})

    asyncio.run(run())


def test_parity_gemini_explicit_ratio_has_priority_over_size():
    async def run():
        session = _session({"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(_png()).decode()}},
        ]}}]})
        node = Node(kind="gemini_official", url="https://gemini.example/v1beta", model="models/image-model")
        await providers.generate(session, node, "image", "paint", [], {"size": "1024x576", "aspect_ratio": "9:16"})
        assert session.calls[0][1] == "https://gemini.example/v1beta/models/image-model:generateContent"
        assert session.calls[0][2]["json"]["generationConfig"]["imageConfig"] == {"aspectRatio": "9:16"}

    asyncio.run(run())


def test_parity_gemini_optimizer_uses_same_native_endpoint():
    async def run():
        session = _session({"candidates": [{"content": {"parts": [{"text": "clearer prompt"}]}}]})
        assert await providers.optimize(session, Node(kind="gemini_official", url="https://gemini.example/proxy/v1"), "paint") == "clearer prompt"
        assert session.calls[0][1] == "https://gemini.example/proxy/v1/models/image-model:generateContent"

    asyncio.run(run())


def test_custom_endpoint_blank_data_falls_back_to_url():
    async def run():
        session = _session({"media": {"kind": "image", "data": "", "url": "https://cdn.example/out.png"}})
        session.responses.append(FakeResponse(_png()))
        node = Node(kind="custom_endpoint", url="https://custom.example/omni", result_hosts=frozenset({"cdn.example"}))
        media = await providers.generate(session, node, "image", "paint", [], {})
        assert media.data == _png()
        assert [call[0] for call in session.calls] == ["POST", "GET"]

    asyncio.run(run())


def test_disallowed_result_host_error_points_at_result_hosts():
    async def run():
        session = _session({"data": [{"url": "https://evil.example/x.png"}]})
        with pytest.raises(ProviderError, match="result_hosts"):
            await providers.generate(session, Node(), "image", "a pixel", [], {})

    asyncio.run(run())


def test_result_hosts_extends_instead_of_replacing_provider_host():
    async def run():
        # result_hosts adds trusted CDN-style result hosts; the provider origin
        # itself must remain usable.
        session = _session({"data": [{"url": "https://provider.example/out.png"}]})
        session.responses.append(FakeResponse(_png()))
        node = Node(result_hosts=frozenset({"cdn.example"}))
        media = await providers.generate(session, node, "image", "a pixel", [], {})
        assert media.data == _png()

    asyncio.run(run())
