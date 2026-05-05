from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from bub import configure
from bub.channels.message import ChannelMessage
from bub.types import TurnResult
from republic import StreamEvent

from bub_server.adapters import AttachmentInput, AttachmentRouter, ServiceConfig
from bub_server.channel import ServerChannel
from bub_server.plugin import ServerPlugin
from bub_server.settings import ServerSettings


@pytest.fixture(autouse=True)
def _reset_config(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yml"
    config_file.write_text("", encoding="utf-8")
    configure._global_config.clear()
    configure._config_data.clear()
    configure.load(config_file)


@pytest.mark.asyncio
async def test_message_endpoint_auto_creates_session(tmp_path: Path) -> None:
    settings = ServerSettings.model_construct(
        host="127.0.0.1",
        port=0,
        workspace_root=str(tmp_path / "workspaces"),
        database_path=str(tmp_path / "server.db"),
        request_timeout_seconds=2.0,
    )
    from bub_server.session_store import SessionStore

    async def noop(message: ChannelMessage) -> None:
        del message

    channel = ServerChannel(
        noop,
        framework=MagicMock(),
        settings=settings,
        store=SessionStore(Path(settings.database_path), Path(settings.workspace_root)),
    )
    channel._framework = _FakeFramework(channel)
    server = TestServer(channel._build_app())
    client = TestClient(server)
    await client.start_server()
    try:
        response = await client.post(
            "/v1/sessions/demo/messages",
            json={"user_id": "demo-user", "content": "hello", "stream": False},
        )
        assert response.status == 200
        payload = await response.json()
        assert payload["session_created"] is True
        assert payload["content"] == "Hello"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_upload_endpoint_returns_file_id(tmp_path: Path) -> None:
    settings = ServerSettings.model_construct(
        host="127.0.0.1",
        port=0,
        workspace_root=str(tmp_path / "workspaces"),
        database_path=str(tmp_path / "server.db"),
    )
    from bub_server.session_store import SessionStore

    async def noop(message: ChannelMessage) -> None:
        del message

    channel = ServerChannel(
        noop,
        framework=MagicMock(),
        settings=settings,
        store=SessionStore(Path(settings.database_path), Path(settings.workspace_root)),
    )
    server = TestServer(channel._build_app())
    client = TestClient(server)
    await client.start_server()
    try:
        form = FormData()
        form.add_field("user_id", "demo-user")
        form.add_field("file", b"hello", filename="note.txt", content_type="text/plain")
        response = await client.post("/v1/sessions/demo/files", data=form)
        assert response.status == 201
        payload = await response.json()
        assert payload["session_created"] is True
        assert len(payload["files"]) == 1
        assert payload["files"][0]["filename"] == "note.txt"
    finally:
        await client.close()


def test_router_uses_first_matching_service() -> None:
    router = AttachmentRouter(
        [
            ServiceConfig(name="first", adapter="bub_server.testing:DummyAdapter", formats=[".pdf"]),
            ServiceConfig(name="second", adapter="bub_server.testing:DummyAdapter", formats=[".pdf"]),
        ]
    )
    attachment = AttachmentInput(
        file_id="f1",
        filename="demo.pdf",
        mime_type="application/pdf",
        path=Path("/tmp/demo.pdf"),
        size=1,
    )
    match = router.match(attachment)
    assert match is not None
    assert match.name == "first"


@pytest.mark.asyncio
async def test_plugin_build_prompt_uses_configured_adapter(tmp_path: Path) -> None:
    configure._global_config.clear()
    configure._config_data.clear()
    configure._config_data.update(
        {
            "server": {
                "workspace_root": str(tmp_path / "workspaces"),
                "database_path": str(tmp_path / "server.db"),
                "services": [
                    {
                        "name": "pdf-service",
                        "adapter": "bub_server.testing:DummyAdapter",
                        "formats": [".pdf"],
                    }
                ],
            }
        }
    )

    plugin = ServerPlugin(MagicMock())
    message = ChannelMessage(
        session_id="server:demo-user:demo",
        channel="server",
        chat_id="req-1",
        content="summarize this",
        context={},
    )
    attachment_path = tmp_path / "sample.pdf"
    attachment_path.write_bytes(b"pdf")
    from bub_server.adapters import AttachmentInput

    message.attachments = [
        AttachmentInput(
            file_id="f1",
            filename="sample.pdf",
            mime_type="application/pdf",
            path=attachment_path,
            size=3,
        )
    ]
    prompt = await plugin.build_prompt(message, message.session_id, {})
    encoded = json.dumps(prompt)
    assert "pdf-service:sample.pdf" in encoded


class _FakeRouter:
    def __init__(self, channel: ServerChannel) -> None:
        self._channel = channel

    async def dispatch_output(self, message: ChannelMessage) -> bool:
        await self._channel.send(message)
        return True

    def wrap_stream(self, message: ChannelMessage, stream):
        return self._channel.stream_events(message, stream)

    async def quit(self, session_id: str) -> None:
        del session_id


class _FakeFramework:
    def __init__(self, channel: ServerChannel) -> None:
        self._router = _FakeRouter(channel)

    async def process_inbound(self, inbound: ChannelMessage, stream_output: bool = False) -> TurnResult:
        assert stream_output is True

        async def iterator():
            yield StreamEvent("text", {"delta": "Hello"})
            yield StreamEvent("tool_call", {"index": 0, "call": {"function": {"name": "demo", "arguments": "{}"}}})
            yield StreamEvent("tool_result", {"index": 0, "result": {"ok": True}})
            yield StreamEvent("usage", {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3})
            yield StreamEvent(
                "final",
                {
                    "text": "Hello",
                    "tool_calls": [{"function": {"name": "demo", "arguments": "{}"}}],
                    "tool_results": [{"ok": True}],
                    "usage": {"total_tokens": 3},
                    "ok": True,
                },
            )

        wrapped = self._router.wrap_stream(inbound, iterator())
        parts: list[str] = []
        async for event in wrapped:
            if event.kind == "text":
                parts.append(str(event.data.get("delta", "")))

        outbound = ChannelMessage(
            session_id=inbound.session_id,
            channel="server",
            chat_id=inbound.chat_id,
            content="".join(parts),
        )
        await self._router.dispatch_output(outbound)
        return TurnResult(session_id=inbound.session_id, prompt=inbound.content, model_output="".join(parts), outbounds=[outbound])


@pytest.mark.asyncio
async def test_message_endpoint_streams_sse_events(tmp_path: Path) -> None:
    settings = ServerSettings.model_construct(
        host="127.0.0.1",
        port=0,
        workspace_root=str(tmp_path / "workspaces"),
        database_path=str(tmp_path / "server.db"),
        request_timeout_seconds=2.0,
    )
    from bub_server.session_store import SessionStore

    async def noop(message: ChannelMessage) -> None:
        del message

    channel = ServerChannel(
        noop,
        framework=MagicMock(),
        settings=settings,
        store=SessionStore(Path(settings.database_path), Path(settings.workspace_root)),
    )
    channel._framework = _FakeFramework(channel)
    server = TestServer(channel._build_app())
    client = TestClient(server)
    await client.start_server()
    try:
        response = await client.post(
            "/v1/sessions/demo/messages",
            json={"user_id": "demo-user", "content": "hello", "stream": True},
            headers={"Accept": "text/event-stream"},
        )
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("text/event-stream")
        body = await response.text()
        frames = [
            json.loads(line.removeprefix("data: ").strip())
            for line in body.splitlines()
            if line.startswith("data: {")
        ]
        assert frames[0]["type"] == "response.started"
        assert any(frame["type"] == "response.output_text.delta" and frame["delta"] == "Hello" for frame in frames)
        assert any(frame["type"] == "response.tool_call" for frame in frames)
        assert any(frame["type"] == "response.tool_result" for frame in frames)
        assert any(frame["type"] == "response.usage" for frame in frames)
        assert frames[-1]["type"] == "response.completed"
        assert frames[-1]["content"] == "Hello"
        assert body.strip().endswith("data: [DONE]")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_message_endpoint_json_includes_tool_trace(tmp_path: Path) -> None:
    settings = ServerSettings.model_construct(
        host="127.0.0.1",
        port=0,
        workspace_root=str(tmp_path / "workspaces"),
        database_path=str(tmp_path / "server.db"),
        request_timeout_seconds=2.0,
    )
    from bub_server.session_store import SessionStore

    async def noop(message: ChannelMessage) -> None:
        del message

    channel = ServerChannel(
        noop,
        framework=MagicMock(),
        settings=settings,
        store=SessionStore(Path(settings.database_path), Path(settings.workspace_root)),
    )
    channel._framework = _FakeFramework(channel)
    server = TestServer(channel._build_app())
    client = TestClient(server)
    await client.start_server()
    try:
        response = await client.post(
            "/v1/sessions/demo/messages",
            json={"user_id": "demo-user", "content": "hello", "stream": False},
        )
        assert response.status == 200
        payload = await response.json()
        assert payload["content"] == "Hello"
        assert payload["tool_calls"] == [{"function": {"name": "demo", "arguments": "{}"}}]
        assert payload["tool_results"] == [{"ok": True}]
        assert payload["usage"] == {"total_tokens": 3}
    finally:
        await client.close()
