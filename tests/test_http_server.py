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
from bub.hooks.interception import LlmCallRequest
from bub.streaming import StreamEvent
from bub.turn import TurnResult
from pydantic import SecretStr

from bub_http_server.artifacts import LocalArtifactRepository
from bub_http_server.channel import HttpChannel, _inbound_message
from bub_http_server.plugin import DIRECT_RESPONSE_STATE_KEY, HttpServerPlugin
from bub_http_server.scope import DEFAULT_USER_ID, USER_ID_HEADER, HttpSessionScope
from bub_http_server.settings import HttpServerSettings
from bub_http_server.workspace import HttpWorkspace


def _scope(session_id: str = "demo", user_id: str = DEFAULT_USER_ID) -> HttpSessionScope:
    return HttpSessionScope.for_user(user_id, session_id)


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
        "default_user_id": DEFAULT_USER_ID,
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
            if inbound.content == "generate":
                scope = HttpSessionScope.from_native_session_id(session_id)
                output = self.channel._workspace.session_path(scope) / "outputs" / "report.txt"
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text("generated report", encoding="utf-8")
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
    artifacts = LocalArtifactRepository(tmp_path / "http-server-artifacts")
    channel = HttpChannel(
        noop,
        framework=MagicMock(),
        settings=_settings(**(settings_overrides or {})),
        workspace=workspace,
        artifacts=artifacts,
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
    client, _, framework, workspace = await _client(tmp_path)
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
            "artifacts": [],
        }
        assert len(framework.messages) == 1
        assert framework.messages[0].session_id == "http:demo"
        assert framework.messages[0].context == {
            "_runtime_workspace": str(workspace.session_path(_scope())),
            "_runtime_workspace_id": "http:demo",
        }
        assert framework.messages[0].context_str == ""
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_configured_default_user_is_used_when_header_is_missing(tmp_path: Path) -> None:
    client, _, framework, workspace = await _client(
        tmp_path,
        settings_overrides={"default_user_id": "configured-user"},
    )
    scope = _scope(user_id="configured-user")
    try:
        response = await client.post(
            "/v1/sessions/demo/messages",
            json={"content": "hello", "stream": False},
        )

        assert response.status == 200
        assert framework.messages[-1].session_id == scope.native_session_id
        assert workspace.session_path(scope).is_dir()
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
async def test_generated_outputs_are_published_and_downloadable(tmp_path: Path) -> None:
    client, _, _, workspace = await _client(tmp_path)
    try:
        response = await client.post(
            "/v1/sessions/demo/messages",
            json={"content": "generate", "stream": False},
        )

        assert response.status == 200
        payload = await response.json()
        assert len(payload["artifacts"]) == 1
        artifact = payload["artifacts"][0]
        assert artifact["name"] == "report.txt"
        assert artifact["mime_type"] == "text/plain"
        assert artifact["size"] == len(b"generated report")
        assert artifact["download_url"].endswith(f"/{artifact['artifact_id']}/download")

        download = await client.get(artifact["download_url"])
        assert download.status == 200
        assert await download.read() == b"generated report"
        assert download.headers["Content-Type"].startswith("text/plain")
        assert "attachment" in download.headers["Content-Disposition"]

        output = workspace.session_path(_scope()) / "outputs" / "report.txt"
        output.write_text("changed later", encoding="utf-8")
        second_download = await client.get(artifact["download_url"])
        assert await second_download.read() == b"generated report"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_artifacts_are_scoped_by_user_and_removed_with_session(tmp_path: Path) -> None:
    client, _, _, _ = await _client(tmp_path)
    alice = {USER_ID_HEADER: "alice"}
    bob = {USER_ID_HEADER: "bob"}
    try:
        response = await client.post(
            "/v1/sessions/shared/messages",
            json={"content": "generate", "stream": False},
            headers=alice,
        )
        artifact_url = (await response.json())["artifacts"][0]["download_url"]

        assert (await client.get(artifact_url, headers=alice)).status == 200
        assert (await client.get(artifact_url, headers=bob)).status == 404

        deleted = await client.delete("/v1/sessions/shared", headers=alice)
        assert deleted.status == 200
        assert (await client.get(artifact_url, headers=alice)).status == 404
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
        assert framework.max_active_by_session[_scope().native_session_id] == 1

        framework.release_holds.set()
        responses = await asyncio.gather(first, second)
        assert [response.status for response in responses] == [200, 200]
        assert framework.hold_count == 2
        assert framework.max_active_by_session[_scope().native_session_id] == 1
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
        assert framework.active_by_session[_scope("one").native_session_id] == 1
        assert framework.active_by_session[_scope("two").native_session_id] == 1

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
        assert (workspace.session_path(_scope()) / uploaded["files"][0]["path"]).read_bytes() == b"notes"

        download = await client.get(f"/v1/sessions/demo/files/{uploaded['files'][0]['file_id']}/download")
        assert download.status == 200
        assert await download.read() == b"notes"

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
async def test_same_public_session_is_scoped_to_its_user(tmp_path: Path) -> None:
    client, _, framework, workspace = await _client(tmp_path)
    alice = {USER_ID_HEADER: "alice"}
    bob = {USER_ID_HEADER: "bob"}
    try:
        form = FormData()
        form.add_field("file", b"alice-only", filename="private.txt")
        upload = await client.post("/v1/sessions/shared/files", data=form, headers=alice)
        assert upload.status == 201
        file_id = (await upload.json())["files"][0]["file_id"]

        hidden = await client.post(
            "/v1/sessions/shared/messages",
            json={"content": "read", "file_ids": [file_id], "stream": False},
            headers=bob,
        )
        visible = await client.post(
            "/v1/sessions/shared/messages",
            json={"content": "read", "file_ids": [file_id], "stream": False},
            headers=alice,
        )

        assert hidden.status == 404
        assert visible.status == 200
        alice_workspace = workspace.session_path(_scope("shared", "alice"))
        bob_workspace = workspace.session_path(_scope("shared", "bob"))
        assert alice_workspace != bob_workspace
        assert list(bob_workspace.rglob("private.txt")) == []
        assert framework.messages[-1].session_id == _scope("shared", "alice").native_session_id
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
        incoming = workspace.session_path(_scope()) / ".incoming"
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
        workspace.session_path(_scope()).joinpath("artifact.txt").write_text("data", encoding="utf-8")
        response = await client.delete("/v1/sessions/demo")
        assert response.status == 200
        assert await response.json() == {"session_id": "demo", "deleted": True}
        assert framework.commands == [
            (_scope().native_session_id, ",quit"),
            (_scope().native_session_id, ",tape.reset"),
        ]
        assert not workspace.session_path(_scope(), create=False).exists()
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
        bad_user = await client.post(
            "/v1/sessions/demo/messages",
            json={"content": "hello", "stream": False},
            headers={USER_ID_HEADER: "x" * 257},
        )
        assert [
            malformed.status,
            missing.status,
            command.status,
            bad_session.status,
            bad_files.status,
            bad_user.status,
        ] == [
            400,
            400,
            400,
            400,
            400,
            400,
        ]
    finally:
        await client.close()


def test_settings_accept_yaml_keys_and_http_server_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from_yaml = HttpServerSettings.model_validate(
        {
            "api-key": "yaml-key",
            "default-user-id": "yaml-user",
            "artifact-root": str(tmp_path / "artifacts"),
            "request-timeout-seconds": 12,
            "max-upload-bytes": 1234,
            "max-artifact-bytes": 5678,
        }
    )
    assert from_yaml.api_key_value == "yaml-key"
    assert from_yaml.default_user_id == "yaml-user"
    assert from_yaml.artifact_path == tmp_path / "artifacts"
    assert from_yaml.request_timeout_seconds == 12
    assert from_yaml.max_upload_bytes == 1234
    assert from_yaml.max_artifact_bytes == 5678

    monkeypatch.setenv("HTTP_SERVER_PORT", "9876")
    monkeypatch.setenv("HTTP_SERVER_API_KEY", "env-key")
    monkeypatch.setenv("HTTP_SERVER_DEFAULT_USER_ID", "env-user")
    monkeypatch.setenv("HTTP_SERVER_ARTIFACT_ROOT", str(tmp_path / "env-artifacts"))
    from_env = HttpServerSettings()
    assert from_env.port == 9876
    assert from_env.api_key_value == "env-key"
    assert from_env.default_user_id == "env-user"
    assert from_env.artifact_path == tmp_path / "env-artifacts"


def test_http_messages_use_their_session_workspace(tmp_path: Path) -> None:
    plugin = HttpServerPlugin.__new__(HttpServerPlugin)
    plugin.workspace = HttpWorkspace(tmp_path / "http-server-workspace")
    scope = _scope()
    message = ChannelMessage(session_id=scope.native_session_id, channel="http", content="hello")

    state = plugin.load_state(message, scope.native_session_id)

    assert state is not None
    allowed_skills = state.pop("allowed_skills")
    assert isinstance(allowed_skills, list)
    assert "telegram" not in allowed_skills
    assert state == {
        "_runtime_workspace": str(tmp_path / "http-server-workspace" / scope.user_key / "demo"),
        DIRECT_RESPONSE_STATE_KEY: True,
    }
    assert Path(state["_runtime_workspace"]).is_dir()


def test_http_transport_metadata_is_not_model_context() -> None:
    scope = _scope()
    message = _inbound_message(scope, "hello")

    assert message.session_id == scope.native_session_id
    assert message.channel == "http"
    assert message.chat_id != "default"
    assert message.context == {}
    assert message.context_str == ""


def test_http_system_prompt_declares_transport_neutral_direct_delivery() -> None:
    plugin = HttpServerPlugin.__new__(HttpServerPlugin)

    direct_prompt = plugin.system_prompt("hello", {DIRECT_RESPONSE_STATE_KEY: True})

    assert "normal assistant response" in direct_prompt
    assert "http" not in direct_prompt.lower()
    assert plugin.system_prompt("hello", {}) == ""


def test_http_llm_request_replaces_channel_delivery_contract(tmp_path: Path) -> None:
    plugin = HttpServerPlugin.__new__(HttpServerPlugin)
    request = LlmCallRequest(
        run_id="run-1",
        model="test:model",
        messages=[
            {
                "role": "system",
                "content": """\
<response_instruct>
Your plain/direct reply will be ignored. You MUST send messages via channel.
</response_instruct>
<available_skills>
- telegram: send a Telegram message
- skill-creator: create skills
</available_skills>
""",
            },
            {"role": "user", "content": "hi"},
        ],
    )
    state: dict = {
        DIRECT_RESPONSE_STATE_KEY: True,
        "_runtime_workspace": str(tmp_path),
    }

    rewritten = plugin.before_llm_call(request, state)

    assert isinstance(rewritten, LlmCallRequest)
    system_prompt = str(rewritten.messages[0]["content"])
    assert "normal assistant response" in system_prompt
    assert "plain/direct reply will be ignored" not in system_prompt
    assert "telegram" not in system_prompt
    assert rewritten.messages[1] == request.messages[1]


def test_non_http_llm_request_is_unchanged() -> None:
    plugin = HttpServerPlugin.__new__(HttpServerPlugin)
    request = LlmCallRequest(run_id="run-1", model="test:model", messages=[])

    assert plugin.before_llm_call(request, {}) is None
