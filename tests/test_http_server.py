from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from bub import configure
from bub.channels.message import ChannelMessage
from bub.streaming import StreamEvent
from bub.turn import TurnResult
from pydantic import SecretStr

from bub_http_server.channel import HttpChannel, _inbound_message
from bub_http_server.plugin import DIRECT_RESPONSE_STATE_KEY, HttpServerPlugin
from bub_http_server.settings import HttpServerSettings
from bub_http_server.workspace import HttpWorkspace


@pytest.fixture(autouse=True)
def _reset_config(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yml"
    config_file.write_text("", encoding="utf-8")
    configure._global_config.clear()
    configure._config_data.clear()
    configure.load(config_file)


def _settings(**overrides: object) -> HttpServerSettings:
    values: dict[str, object] = {
        "enabled": True,
        "host": "127.0.0.1",
        "port": 0,
        "request_timeout_seconds": 2.0,
        "api_key": None,
        "workspace_root": None,
        "max_upload_bytes": 1024 * 1024,
        "max_files_per_upload": 8,
    }
    values.update(overrides)
    return HttpServerSettings.model_construct(**values)


class _FakeFramework:
    def __init__(self, channel: HttpChannel) -> None:
        self.channel = channel
        self.messages: list[ChannelMessage] = []
        self.commands: list[tuple[str, str]] = []
        self.active_by_session: defaultdict[str, int] = defaultdict(int)
        self.max_active_by_session: defaultdict[str, int] = defaultdict(int)
        self.hold_entered = asyncio.Event()
        self.hold_count = 0
        self.release_holds = asyncio.Event()

    async def process_inbound(self, inbound: ChannelMessage, stream_output: bool = False) -> TurnResult:
        assert stream_output is True
        self.messages.append(inbound)
        session_id = inbound.session_id
        self.active_by_session[session_id] += 1
        self.max_active_by_session[session_id] = max(
            self.max_active_by_session[session_id],
            self.active_by_session[session_id],
        )
        try:
            if inbound.content == "hold":
                self.hold_count += 1
                self.hold_entered.set()
                await self.release_holds.wait()
            if inbound.content.startswith(","):
                self.commands.append((session_id, inbound.content))
                inbound.kind = "command"
                output = "ok"
            else:
                output = "Hello"

            async def events():
                yield StreamEvent("text", {"delta": output})
                yield StreamEvent("tool_call", {"tool_calls": [{"function": {"name": "demo"}}]})
                yield StreamEvent("tool_result", {"tool_results": [{"ok": True}]})
                yield StreamEvent("usage", {"total_tokens": 3})
                yield StreamEvent(
                    "final",
                    {
                        "text": output,
                        "tool_calls": [{"function": {"name": "demo"}}],
                        "tool_results": [{"ok": True}],
                        "usage": {"total_tokens": 3},
                        "ok": True,
                    },
                )

            parts: list[str] = []
            async for event in self.channel.stream_events(inbound, events()):
                if event.kind == "text":
                    parts.append(str(event.data.get("delta", "")))

            outbound = ChannelMessage(
                session_id=session_id,
                channel="http",
                chat_id=inbound.chat_id,
                content="".join(parts),
                kind=inbound.kind,
            )
            return TurnResult(
                session_id=session_id,
                prompt=inbound.content,
                model_output="".join(parts),
                outbounds=[outbound],
                state={"session_id": session_id},
            )
        finally:
            self.active_by_session[session_id] -= 1


async def _client(
    tmp_path: Path,
    *,
    settings_overrides: dict[str, object] | None = None,
) -> tuple[TestClient, HttpChannel, _FakeFramework, HttpWorkspace]:
    async def noop(message: ChannelMessage) -> None:
        del message

    workspace = HttpWorkspace(tmp_path / "http-server-workspace")
    channel = HttpChannel(
        noop,
        framework=MagicMock(),
        settings=_settings(**(settings_overrides or {})),
        workspace=workspace,
    )
    framework = _FakeFramework(channel)
    channel._framework = framework
    client = TestClient(TestServer(channel._build_app()))
    await client.start_server()
    return client, channel, framework, workspace


@pytest.mark.asyncio
async def test_healthz_is_public(tmp_path: Path) -> None:
    client, _, _, _ = await _client(
        tmp_path,
        settings_overrides={"api_key": SecretStr("secret")},
    )
    try:
        response = await client.get("/healthz")
        assert response.status == 200
        assert await response.json() == {"status": "ok"}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_json_request_maps_to_one_native_bub_turn(tmp_path: Path) -> None:
    client, _, framework, _ = await _client(tmp_path)
    try:
        response = await client.post(
            "/v1/sessions/demo/messages",
            json={"content": "hello", "stream": False, "context": {"model": "ignored"}},
        )
        assert response.status == 200
        assert await response.json() == {
            "session_id": "demo",
            "content": "Hello",
            "kind": "normal",
            "tool_calls": [{"function": {"name": "demo"}}],
            "tool_results": [{"ok": True}],
            "usage": {"total_tokens": 3},
        }
        assert len(framework.messages) == 1
        assert framework.messages[0].session_id == "http:demo"
        assert framework.messages[0].context == {}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_sse_request_forwards_native_stream_events(tmp_path: Path) -> None:
    client, _, _, _ = await _client(tmp_path)
    try:
        response = await client.post(
            "/v1/sessions/demo/messages",
            json={"content": "hello", "stream": True},
        )
        assert response.status == 200
        body = await response.text()
        frames = [
            json.loads(line.removeprefix("data: ").strip()) for line in body.splitlines() if line.startswith("data: {")
        ]
        assert frames[0]["type"] == "response.started"
        assert any(frame["type"] == "response.output_text.delta" for frame in frames)
        assert any(frame["type"] == "response.tool_call" for frame in frames)
        assert any(frame["type"] == "response.tool_result" for frame in frames)
        assert frames[-1]["type"] == "response.completed"
        assert body.strip().endswith("data: [DONE]")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_same_session_requests_run_serially_and_lock_is_released(tmp_path: Path) -> None:
    client, channel, framework, _ = await _client(tmp_path)
    try:
        first = asyncio.create_task(
            client.post("/v1/sessions/demo/messages", json={"content": "hold", "stream": False})
        )
        await asyncio.wait_for(framework.hold_entered.wait(), timeout=1)
        second = asyncio.create_task(
            client.post("/v1/sessions/demo/messages", json={"content": "hold", "stream": False})
        )
        await asyncio.sleep(0.05)

        assert framework.hold_count == 1
        assert framework.max_active_by_session["http:demo"] == 1

        framework.release_holds.set()
        responses = await asyncio.gather(first, second)
        assert [response.status for response in responses] == [200, 200]
        assert framework.hold_count == 2
        assert framework.max_active_by_session["http:demo"] == 1
        assert channel._session_locks._locks == {}
    finally:
        framework.release_holds.set()
        await client.close()


@pytest.mark.asyncio
async def test_different_sessions_may_run_concurrently(tmp_path: Path) -> None:
    client, _, framework, _ = await _client(tmp_path)
    try:
        requests = [
            asyncio.create_task(
                client.post(f"/v1/sessions/{session}/messages", json={"content": "hold", "stream": False})
            )
            for session in ("one", "two")
        ]
        async with asyncio.timeout(1):
            while framework.hold_count < 2:
                await asyncio.sleep(0)
        assert framework.active_by_session["http:one"] == 1
        assert framework.active_by_session["http:two"] == 1

        framework.release_holds.set()
        responses = await asyncio.gather(*requests)
        assert [response.status for response in responses] == [200, 200]
    finally:
        framework.release_holds.set()
        await client.close()


@pytest.mark.asyncio
async def test_upload_and_reference_files_in_same_session(tmp_path: Path) -> None:
    client, _, framework, workspace = await _client(tmp_path)
    try:
        form = FormData()
        form.add_field("file", b"notes", filename="../notes.txt", content_type="text/plain")
        form.add_field("file", b"image", filename="photo.png", content_type="image/png")
        upload = await client.post("/v1/sessions/demo/files", data=form)
        assert upload.status == 201
        uploaded = await upload.json()
        assert uploaded["session_id"] == "demo"
        assert [item["filename"] for item in uploaded["files"]] == ["notes.txt", "photo.png"]
        assert (workspace.session_path("demo") / uploaded["files"][0]["path"]).read_bytes() == b"notes"

        file_ids = [item["file_id"] for item in uploaded["files"]]
        response = await client.post(
            "/v1/sessions/demo/messages",
            json={"content": "read these", "file_ids": file_ids, "stream": False},
        )
        assert response.status == 200
        inbound = framework.messages[-1]
        assert "<attachments>" in inbound.content
        assert uploaded["files"][0]["path"] in inbound.content
        assert len(inbound.media) == 1
        assert await inbound.media[0].data_fetcher() == b"image"  # type: ignore[misc]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_file_id_is_scoped_to_its_session(tmp_path: Path) -> None:
    client, _, _, _ = await _client(tmp_path)
    try:
        form = FormData()
        form.add_field("file", b"private", filename="private.txt")
        upload = await client.post("/v1/sessions/one/files", data=form)
        file_id = (await upload.json())["files"][0]["file_id"]
        response = await client.post(
            "/v1/sessions/two/messages",
            json={"content": "read", "file_ids": [file_id], "stream": False},
        )
        assert response.status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_oversized_upload_leaves_no_partial_file(tmp_path: Path) -> None:
    client, _, _, workspace = await _client(
        tmp_path,
        settings_overrides={"max_upload_bytes": 4},
    )
    try:
        form = FormData()
        form.add_field("file", b"12345", filename="large.txt")
        response = await client.post("/v1/sessions/demo/files", data=form)
        incoming = workspace.session_path("demo") / ".incoming"
        assert response.status == 413
        assert list(incoming.iterdir()) == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_auth_is_optional_and_accepts_bearer_or_x_api_key(tmp_path: Path) -> None:
    client, _, _, _ = await _client(
        tmp_path,
        settings_overrides={"api_key": SecretStr("secret")},
    )
    try:
        missing = await client.post(
            "/v1/sessions/demo/messages",
            json={"content": "hello", "stream": False},
        )
        wrong = await client.delete(
            "/v1/sessions/demo",
            headers={"Authorization": "Bearer wrong"},
        )
        bearer = await client.post(
            "/v1/sessions/demo/messages",
            json={"content": "hello", "stream": False},
            headers={"Authorization": "Bearer secret"},
        )
        api_key = await client.delete(
            "/v1/sessions/demo",
            headers={"X-API-Key": "secret"},
        )
        assert missing.status == 401
        assert wrong.status == 401
        assert bearer.status == 200
        assert api_key.status == 200
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_delete_uses_native_cleanup_and_removes_workspace(tmp_path: Path) -> None:
    client, _, framework, workspace = await _client(tmp_path)
    try:
        workspace.session_path("demo").joinpath("artifact.txt").write_text("data", encoding="utf-8")
        response = await client.delete("/v1/sessions/demo")
        assert response.status == 200
        assert await response.json() == {"session_id": "demo", "deleted": True}
        assert framework.commands == [
            ("http:demo", ",quit"),
            ("http:demo", ",tape.reset"),
        ]
        assert not workspace.session_path("demo", create=False).exists()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_request_validation_and_public_commands(tmp_path: Path) -> None:
    client, _, _, _ = await _client(tmp_path)
    try:
        malformed = await client.post(
            "/v1/sessions/demo/messages",
            data="{",
            headers={"Content-Type": "application/json"},
        )
        missing = await client.post("/v1/sessions/demo/messages", json={"stream": False})
        command = await client.post(
            "/v1/sessions/demo/messages",
            json={"content": "  ,model something", "stream": False},
        )
        bad_session = await client.post(
            "/v1/sessions/bad%2Fid/messages",
            json={"content": "hello", "stream": False},
        )
        bad_files = await client.post(
            "/v1/sessions/demo/messages",
            json={"content": "hello", "file_ids": "one", "stream": False},
        )
        assert [malformed.status, missing.status, command.status, bad_session.status, bad_files.status] == [
            400,
            400,
            400,
            400,
            400,
        ]
    finally:
        await client.close()


def test_settings_accept_yaml_keys_and_http_server_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from_yaml = HttpServerSettings.model_validate(
        {
            "api-key": "yaml-key",
            "request-timeout-seconds": 12,
            "max-upload-bytes": 1234,
        }
    )
    assert from_yaml.api_key_value == "yaml-key"
    assert from_yaml.request_timeout_seconds == 12
    assert from_yaml.max_upload_bytes == 1234

    monkeypatch.setenv("HTTP_SERVER_PORT", "9876")
    monkeypatch.setenv("HTTP_SERVER_API_KEY", "env-key")
    from_env = HttpServerSettings()
    assert from_env.port == 9876
    assert from_env.api_key_value == "env-key"


def test_http_messages_use_their_session_workspace(tmp_path: Path) -> None:
    plugin = HttpServerPlugin.__new__(HttpServerPlugin)
    plugin.workspace = HttpWorkspace(tmp_path / "http-server-workspace")
    message = ChannelMessage(session_id="http:demo", channel="http", content="hello")

    state = plugin.load_state(message, "http:demo")

    assert state == {
        "_runtime_workspace": str(tmp_path / "http-server-workspace" / "demo"),
        DIRECT_RESPONSE_STATE_KEY: True,
    }
    assert Path(state["_runtime_workspace"]).is_dir()


def test_http_transport_metadata_is_not_model_context() -> None:
    message = _inbound_message("demo", "hello")

    assert message.session_id == "http:demo"
    assert message.channel == "http"
    assert message.chat_id != "default"
    assert message.context == {}
    assert message.context_str == ""


def test_http_system_prompt_declares_transport_neutral_direct_delivery() -> None:
    plugin = HttpServerPlugin.__new__(HttpServerPlugin)

    direct_prompt = plugin.system_prompt("hello", {DIRECT_RESPONSE_STATE_KEY: True})

    assert "normal assistant response" in direct_prompt
    assert "communication-channel" in direct_prompt
    assert "http" not in direct_prompt.lower()
    assert plugin.system_prompt("hello", {}) == ""
