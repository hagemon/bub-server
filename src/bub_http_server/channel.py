from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import uuid
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote

from aiohttp import web
from aiohttp.multipart import BodyPartReader
from bub.channels.base import Channel
from bub.channels.contracts import MessageHandler
from bub.channels.message import ChannelMessage, MediaItem
from bub.envelope import content_of, field_of
from bub.errors import BubError, ErrorKind
from bub.streaming import StreamEvent
from bub.turn import TurnResult
from loguru import logger

from .artifacts import (
    ARTIFACT_ID_PATTERN,
    ArtifactNotFound,
    LocalArtifactRepository,
    OutputFileState,
    PublishedArtifact,
)
from .file_backend import FileBackend, LocalFileBackend
from .scope import (
    DEFAULT_USER_ID,
    USER_ID_HEADER,
    HttpSessionScope,
    InvalidSessionId,
    InvalidUserId,
    validate_session_id,
)
from .settings import HttpServerSettings
from .workspace import FILE_ID_PATTERN, FileNotFoundInSession, HttpWorkspace, StoredFile

if TYPE_CHECKING:
    from bub.framework import BubFramework


@dataclass
class PendingRequest:
    mode: Literal["json", "sse"]
    stream_queue: asyncio.Queue[dict[str, Any] | None] | None = None
    final_stream_event: dict[str, Any] | None = None
    artifacts: list[PublishedArtifact] | None = None


class SessionLocks:
    """Serialize turns for one session while allowing different sessions to overlap."""

    def __init__(self) -> None:
        self._guard = asyncio.Lock()
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    @contextlib.asynccontextmanager
    async def acquire(self, session_id: str) -> AsyncGenerator[None, None]:
        async with self._guard:
            lock, users = self._locks.get(session_id, (asyncio.Lock(), 0))
            self._locks[session_id] = (lock, users + 1)

        try:
            async with lock:
                yield
        finally:
            async with self._guard:
                current_lock, users = self._locks[session_id]
                if users == 1:
                    self._locks.pop(session_id, None)
                else:
                    self._locks[session_id] = (current_lock, users - 1)


class HttpChannel(Channel):
    """HTTP request/response interface backed by one Bub turn per request."""

    name = "http"

    def __init__(
        self,
        on_receive: MessageHandler,
        *,
        framework: BubFramework,
        settings: HttpServerSettings,
        workspace: HttpWorkspace,
        artifacts: LocalArtifactRepository,
        file_backend: FileBackend | None = None,
    ) -> None:
        # HTTP requests need to await their own TurnResult, so they invoke Bub's
        # public turn API directly instead of entering ChannelManager's async inbox.
        del on_receive
        self._framework = framework
        self._settings = settings
        self._workspace = workspace
        self._artifacts = artifacts
        self._file_backend = file_backend or LocalFileBackend()
        self._pending_requests: dict[str, PendingRequest] = {}
        self._session_locks = SessionLocks()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    @property
    def enabled(self) -> bool:
        return self._settings.enabled

    async def start(self, stop_event: asyncio.Event) -> None:
        del stop_event
        self._runner = web.AppRunner(self._build_app())
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=self._settings.host, port=self._settings.port)
        await self._site.start()
        logger.info("http_server.start host={} port={}", self._settings.host, self._settings.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None
        self._pending_requests.clear()
        logger.info("http_server.stopped")

    async def send(self, message: ChannelMessage) -> None:
        # process_inbound returns the same outbound in TurnResult. HTTP handlers
        # serialize that result directly, so routed delivery has nothing else to do.
        del message

    def stream_events(self, message: ChannelMessage, stream: AsyncIterable[StreamEvent]) -> AsyncIterable[StreamEvent]:
        pending = self._pending_requests.get(message.chat_id)
        if pending is None:
            return stream

        async def iterator() -> AsyncGenerator[StreamEvent, None]:
            async for event in stream:
                if event.kind == "final":
                    pending.final_stream_event = dict(event.data)
                elif pending.mode == "sse" and pending.stream_queue is not None:
                    payload = _stream_event_payload(event)
                    if payload is not None:
                        await pending.stream_queue.put(payload)
                yield event

        return iterator()

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._authenticate])
        app.add_routes(
            [
                web.get("/healthz", self._healthz),
                web.post("/v1/sessions/{session_id}/files", self._upload_files),
                web.get(
                    "/v1/sessions/{session_id}/files/{file_id}/download",
                    self._download_file,
                ),
                web.post("/v1/sessions/{session_id}/messages", self._post_message),
                web.get(
                    "/v1/sessions/{session_id}/artifacts/{artifact_id}/download",
                    self._download_artifact,
                ),
                web.delete("/v1/sessions/{session_id}", self._reset_session),
            ]
        )
        return app

    @web.middleware
    async def _authenticate(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        api_key = self._settings.api_key_value
        if request.path == "/healthz" or api_key is None:
            return await handler(request)

        authorization = request.headers.get("Authorization", "")
        scheme, separator, credentials = authorization.partition(" ")
        bearer = credentials if separator and scheme.lower() == "bearer" else ""
        supplied = bearer or request.headers.get("X-API-Key", "")
        if not supplied or not secrets.compare_digest(supplied, api_key):
            raise web.HTTPUnauthorized(
                text="Invalid API key",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await handler(request)

    async def _healthz(self, request: web.Request) -> web.Response:
        del request
        return web.json_response({"status": "ok"})

    async def _post_message(self, request: web.Request) -> web.StreamResponse | web.Response:
        payload = await self._read_json(request)
        scope = _request_scope(request, self._settings.default_user_id)
        content = _optional_string(payload, "content") or _optional_string(payload, "message")
        if content is None:
            raise web.HTTPBadRequest(text="'content' is required")
        if content.lstrip().startswith(","):
            raise web.HTTPBadRequest(text="Bub commands are not available through HTTP")

        file_ids = _file_ids(payload)
        stream = _optional_bool(payload, "stream")
        async with self._session_locks.acquire(scope.native_session_id):
            for file_id in file_ids:
                if not FILE_ID_PATTERN.fullmatch(file_id):
                    raise web.HTTPNotFound(text="File not found in session")
            await self._file_backend.prepare(
                scope.native_session_id,
                self._workspace.session_path(scope),
                [f"attachments/{file_id}/" for file_id in file_ids],
            )
            files = self._resolve_files(scope, file_ids)
            inbound = _inbound_message(scope, _content_with_files(content, files))
            inbound.media = _image_media(files, self._workspace.session_path(scope))
            output_snapshot = self._artifacts.snapshot(self._workspace.session_path(scope))
            if stream is False:
                return await self._json_response(scope, inbound, output_snapshot)
            return await self._sse_response(request, scope, inbound, output_snapshot)

    async def _upload_files(self, request: web.Request) -> web.Response:
        scope = _request_scope(request, self._settings.default_user_id)
        if not request.content_type.startswith("multipart/"):
            raise web.HTTPUnsupportedMediaType(text="Expected multipart/form-data")

        async with self._session_locks.acquire(scope.native_session_id):
            await self._file_backend.prepare(scope.native_session_id, self._workspace.session_path(scope), [])
            try:
                reader = await request.multipart()
            except ValueError as exc:
                raise web.HTTPBadRequest(text="Malformed multipart body") from exc

            staged: list[tuple[Path, str, str, int]] = []
            incoming_paths: list[Path] = []
            total_size = 0
            try:
                while part := await reader.next():
                    if not isinstance(part, BodyPartReader) or not part.filename:
                        raise web.HTTPBadRequest(text="Each multipart part must be a file")
                    if len(staged) >= self._settings.max_files_per_upload:
                        raise web.HTTPRequestEntityTooLarge(
                            max_size=self._settings.max_files_per_upload,
                            actual_size=len(staged) + 1,
                            text="Too many files",
                        )
                    incoming = self._workspace.incoming_path(scope)
                    incoming_paths.append(incoming)
                    file_size = 0
                    with incoming.open("xb") as output:
                        while chunk := await part.read_chunk(64 * 1024):
                            file_size += len(chunk)
                            total_size += len(chunk)
                            if total_size > self._settings.max_upload_bytes:
                                raise web.HTTPRequestEntityTooLarge(
                                    max_size=self._settings.max_upload_bytes,
                                    actual_size=total_size,
                                )
                            output.write(chunk)
                    staged.append(
                        (
                            incoming,
                            part.filename,
                            part.headers.get("Content-Type", "application/octet-stream"),
                            file_size,
                        )
                    )

                if not staged:
                    raise web.HTTPBadRequest(text="At least one file is required")
                uploaded = [
                    self._workspace.store(
                        scope,
                        incoming_path=incoming,
                        filename=filename,
                        mime_type=mime_type,
                        size=file_size,
                    )
                    for incoming, filename, mime_type, file_size in staged
                ]
            finally:
                for incoming in incoming_paths:
                    incoming.unlink(missing_ok=True)

            await self._file_backend.put_files(
                scope.native_session_id,
                "workspace",
                self._workspace.session_path(scope),
                [path for item in uploaded for path in [item.path, f"attachments/{item.file_id}/metadata.json"]],
            )
            return web.json_response(
                {
                    "session_id": scope.session_id,
                    "files": [item.public_dict() for item in uploaded],
                },
                status=201,
            )

    async def _download_file(self, request: web.Request) -> web.StreamResponse:
        scope = _request_scope(request, self._settings.default_user_id)
        file_id = request.match_info["file_id"]
        if not FILE_ID_PATTERN.fullmatch(file_id):
            raise web.HTTPNotFound(text="File not found in session")
        async with self._session_locks.acquire(scope.native_session_id):
            root = self._workspace.session_path(scope)
            try:
                await self._file_backend.restore_files(
                    scope.native_session_id, "workspace", root, [f"attachments/{file_id}/metadata.json"]
                )
                stored = self._workspace.get_files(scope, [file_id], require_content=False)[0]
                await self._file_backend.restore_files(scope.native_session_id, "workspace", root, [stored.path])
                self._resolve_files(scope, [file_id])
            except FileNotFoundError as exc:
                raise web.HTTPNotFound(text="File not found in session") from exc
            response = web.FileResponse(
                root / stored.path,
                headers={
                    "Content-Type": stored.mime_type,
                    "Content-Disposition": _content_disposition(stored.filename),
                    "X-Content-Type-Options": "nosniff",
                },
            )
            return response

    async def _download_artifact(self, request: web.Request) -> web.StreamResponse:
        scope = _request_scope(request, self._settings.default_user_id)
        artifact_id = request.match_info["artifact_id"]
        if not ARTIFACT_ID_PATTERN.fullmatch(artifact_id):
            raise web.HTTPNotFound(text="Artifact not found in session")
        async with self._session_locks.acquire(scope.native_session_id):
            try:
                await self._file_backend.restore_files(
                    scope.native_session_id,
                    "artifacts",
                    self._artifacts.session_path(scope),
                    [f"{artifact_id}/content", f"{artifact_id}/metadata.json"],
                )
                artifact = self._artifacts.get(scope, artifact_id)
            except (ArtifactNotFound, FileNotFoundError) as exc:
                raise web.HTTPNotFound(text="Artifact not found in session") from exc
            response = web.FileResponse(
                artifact.content_path,
                headers={
                    "Content-Type": artifact.metadata.mime_type,
                    "Content-Disposition": _content_disposition(artifact.metadata.name),
                    "X-Content-Type-Options": "nosniff",
                },
            )
            return response

    async def _reset_session(self, request: web.Request) -> web.Response:
        scope = _request_scope(request, self._settings.default_user_id)
        async with self._session_locks.acquire(scope.native_session_id):
            await self._run_json_turn(_inbound_message(scope, ",quit"))
            await self._run_json_turn(_inbound_message(scope, ",tape.reset"))
            await self._file_backend.delete_session(scope.native_session_id)
            self._workspace.delete_session(scope)
            self._artifacts.delete_session(scope)
        return web.json_response({"session_id": scope.session_id, "deleted": True})

    def _resolve_files(self, scope: HttpSessionScope, file_ids: list[str]) -> list[StoredFile]:
        try:
            return self._workspace.get_files(scope, file_ids)
        except FileNotFoundInSession as exc:
            raise web.HTTPNotFound(text=f"File not found in session: {exc.args[0]}") from exc

    async def _json_response(
        self,
        scope: HttpSessionScope,
        inbound: ChannelMessage,
        output_snapshot: dict[str, OutputFileState],
    ) -> web.Response:
        result, pending = await self._run_json_turn(inbound)
        pending.artifacts = await self._publish_outputs(scope, output_snapshot)
        return web.json_response(_result_payload(inbound, result, pending))

    async def _run_json_turn(self, inbound: ChannelMessage) -> tuple[TurnResult, PendingRequest]:
        pending = PendingRequest(mode="json")
        self._pending_requests[inbound.chat_id] = pending
        try:
            result = await self._run_turn(inbound)
        except TimeoutError as exc:
            raise web.HTTPGatewayTimeout(text="Timed out waiting for Bub response") from exc
        except BubError as exc:
            raise _http_error(exc) from exc
        except web.HTTPException:
            raise
        except Exception as exc:
            logger.exception("http_server.turn failed session_id={}", inbound.session_id)
            raise web.HTTPInternalServerError(text="Bub request failed") from exc
        finally:
            self._pending_requests.pop(inbound.chat_id, None)
        return result, pending

    async def _sse_response(
        self,
        request: web.Request,
        scope: HttpSessionScope,
        inbound: ChannelMessage,
        output_snapshot: dict[str, OutputFileState],
    ) -> web.StreamResponse:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=64)
        pending = PendingRequest(mode="sse", stream_queue=queue)
        self._pending_requests[inbound.chat_id] = pending
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        task: asyncio.Task[TurnResult] | None = None
        try:
            await response.prepare(request)
            await self._write_sse(
                response,
                {
                    "type": "response.started",
                    "request_id": inbound.chat_id,
                    "session_id": _public_id(inbound.session_id),
                },
            )
            task = asyncio.create_task(self._run_turn_and_signal(inbound, queue))
            while (payload := await queue.get()) is not None:
                await self._write_sse(response, payload)

            result = await task
            pending.artifacts = await self._publish_outputs(scope, output_snapshot)
            await self._write_sse(response, _completed_payload(inbound, result, pending))
        except ConnectionResetError:
            logger.info("http_server.client disconnected session_id={}", inbound.session_id)
        except Exception as exc:
            await self._try_write_sse(
                response,
                {
                    "type": "response.failed",
                    "request_id": inbound.chat_id,
                    "session_id": _public_id(inbound.session_id),
                    "error": {"message": _error_message(exc)},
                },
            )
        finally:
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            self._pending_requests.pop(inbound.chat_id, None)
            await self._write_done(response)
        return response

    async def _publish_outputs(
        self,
        scope: HttpSessionScope,
        output_snapshot: dict[str, OutputFileState],
    ) -> list[PublishedArtifact]:
        published = self._artifacts.publish_changes(
            scope,
            self._workspace.session_path(scope),
            output_snapshot,
            max_files=self._settings.max_artifacts_per_response,
            max_bytes=self._settings.max_artifact_bytes,
        )
        await self._file_backend.put_files(
            scope.native_session_id,
            "artifacts",
            self._artifacts.session_path(scope),
            [
                path
                for item in published
                for path in [f"{item.artifact_id}/content", f"{item.artifact_id}/metadata.json"]
            ],
        )
        return published

    async def _run_turn_and_signal(
        self,
        inbound: ChannelMessage,
        queue: asyncio.Queue[dict[str, Any] | None],
    ) -> TurnResult:
        try:
            return await self._run_turn(inbound)
        finally:
            await queue.put(None)

    async def _run_turn(self, inbound: ChannelMessage) -> TurnResult:
        scope = HttpSessionScope.from_native_session_id(inbound.session_id)
        inbound.context["_runtime_workspace"] = str(self._workspace.session_path(scope))
        inbound.context["_runtime_workspace_id"] = scope.native_session_id
        return await asyncio.wait_for(
            self._framework.process_inbound(inbound, stream_output=True),
            timeout=self._settings.request_timeout_seconds,
        )

    @staticmethod
    async def _write_sse(response: web.StreamResponse, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False, default=str)
        await response.write(f"data: {data}\n\n".encode())

    @classmethod
    async def _try_write_sse(cls, response: web.StreamResponse, payload: dict[str, Any]) -> None:
        with contextlib.suppress(ConnectionResetError, RuntimeError):
            await cls._write_sse(response, payload)

    @staticmethod
    async def _write_done(response: web.StreamResponse) -> None:
        with contextlib.suppress(ConnectionResetError, RuntimeError):
            await response.write(b"data: [DONE]\n\n")
            await response.write_eof()

    @staticmethod
    async def _read_json(request: web.Request) -> dict[str, Any]:
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="Expected application/json")
        try:
            payload = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise web.HTTPBadRequest(text="Malformed JSON body") from exc
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="JSON body must be an object")
        return payload


def _public_session_id(request: web.Request) -> str:
    session_id = request.match_info["session_id"].strip()
    try:
        validate_session_id(session_id)
    except InvalidSessionId as exc:
        raise web.HTTPBadRequest(text="Invalid session id") from exc
    return session_id


def _request_scope(request: web.Request, default_user_id: str = DEFAULT_USER_ID) -> HttpSessionScope:
    user_id = request.headers.get(USER_ID_HEADER, default_user_id)
    try:
        return HttpSessionScope.for_user(user_id, _public_session_id(request))
    except InvalidUserId as exc:
        raise web.HTTPBadRequest(text="Invalid user id") from exc


def _inbound_message(scope: HttpSessionScope, content: str) -> ChannelMessage:
    message = ChannelMessage(
        session_id=scope.native_session_id,
        channel="http",
        chat_id=uuid.uuid4().hex,
        content=content,
    )
    # Channel and request identifiers are transport state for this provider.
    # Keep them on the envelope for Bub's routing, but out of the model prompt.
    message.context.pop("channel", None)
    message.context.pop("chat_id", None)
    return message


def _public_id(session_id: str) -> str:
    return HttpSessionScope.from_native_session_id(session_id).session_id


def _optional_string(values: Mapping[str, Any], key: str) -> str | None:
    raw = values.get(key)
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise web.HTTPBadRequest(text=f"'{key}' must be a string")
    return raw if raw.strip() else None


def _optional_bool(values: Mapping[str, Any], key: str) -> bool | None:
    raw = values.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    raise web.HTTPBadRequest(text=f"'{key}' must be a boolean")


def _file_ids(values: Mapping[str, Any]) -> list[str]:
    raw = values.get("file_ids", [])
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
        raise web.HTTPBadRequest(text="'file_ids' must be an array of strings")
    if len(raw) != len(set(raw)):
        raise web.HTTPBadRequest(text="'file_ids' must not contain duplicates")
    return raw


def _content_with_files(content: str, files: list[StoredFile]) -> str:
    if not files:
        return content
    manifest = [item.public_dict() for item in files]
    return (
        f"{content}\n\n"
        "<attachments>\n"
        "Paths are relative to the current workspace.\n"
        f"{json.dumps(manifest, ensure_ascii=False)}\n"
        "</attachments>"
    )


def _image_media(files: list[StoredFile], session_path: Path) -> list[MediaItem]:
    media: list[MediaItem] = []
    for item in files:
        if not item.mime_type.startswith("image/"):
            continue
        path = session_path / item.path

        async def fetch(path: Path = path) -> bytes:
            return await asyncio.to_thread(path.read_bytes)

        media.append(
            MediaItem(
                type="image",
                mime_type=item.mime_type,
                filename=item.filename,
                data_fetcher=fetch,
            )
        )
    return media


def _result_payload(inbound: ChannelMessage, result: TurnResult, pending: PendingRequest) -> dict[str, Any]:
    outbound = result.outbounds[-1] if result.outbounds else None
    final = pending.final_stream_event or {}
    return {
        "session_id": _public_id(inbound.session_id),
        "content": content_of(outbound) if outbound is not None else result.model_output,
        "kind": str(field_of(outbound, "kind", "normal")) if outbound is not None else "normal",
        "tool_calls": final.get("tool_calls", []),
        "tool_results": final.get("tool_results", []),
        "usage": final.get("usage"),
        "artifacts": [item.public_dict(_public_id(inbound.session_id)) for item in pending.artifacts or []],
    }


def _stream_event_payload(event: StreamEvent) -> dict[str, Any] | None:
    match event.kind:
        case "text":
            return {"type": "response.output_text.delta", "delta": str(event.data.get("delta", ""))}
        case "tool_call":
            return {"type": "response.tool_call", **event.data}
        case "tool_result":
            return {"type": "response.tool_result", **event.data}
        case "usage":
            return {"type": "response.usage", "usage": dict(event.data)}
        case "error":
            return {"type": "response.error", "error": dict(event.data)}
        case "final":
            return None
    return None


def _completed_payload(inbound: ChannelMessage, result: TurnResult, pending: PendingRequest) -> dict[str, Any]:
    return {
        "type": "response.completed",
        "request_id": inbound.chat_id,
        **_result_payload(inbound, result, pending),
        "ok": bool((pending.final_stream_event or {}).get("ok", True)),
    }


def _error_message(error: Exception) -> str:
    if isinstance(error, TimeoutError):
        return "Timed out waiting for Bub response"
    if isinstance(error, BubError):
        return str(error.message)
    logger.exception("http_server.streaming turn failed")
    return "Bub request failed"


def _content_disposition(filename: str) -> str:
    fallback = "".join(char if char.isascii() and char.isalnum() else "_" for char in filename) or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


def _http_error(error: BubError) -> web.HTTPException:
    if error.kind is ErrorKind.INVALID_INPUT:
        return web.HTTPBadRequest(text=error.message)
    if error.kind is ErrorKind.NOT_FOUND:
        return web.HTTPNotFound(text=error.message)
    if error.kind is ErrorKind.TEMPORARY:
        return web.HTTPServiceUnavailable(text=error.message)
    if error.kind is ErrorKind.TOOL:
        return web.HTTPForbidden(text=error.message)
    return web.HTTPInternalServerError(text=error.message)
