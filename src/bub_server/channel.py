from __future__ import annotations

import asyncio
import contextlib
import json
import mimetypes
import uuid
from collections.abc import AsyncGenerator, AsyncIterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from aiohttp import web
from bub.channels.base import Channel
from bub.channels.message import ChannelMessage, MediaItem
from bub.types import MessageHandler, TurnResult
from loguru import logger
from republic import StreamEvent

from .adapters import AttachmentInput, is_image_attachment
from .session_store import SessionStore, StoredFile
from .settings import ServerSettings

if TYPE_CHECKING:
    from bub.framework import BubFramework


@dataclass
class PendingRequest:
    mode: Literal["json", "sse"]
    future: asyncio.Future[ChannelMessage] | None = None
    stream_queue: asyncio.Queue[dict[str, Any]] | None = None
    final_outbound: ChannelMessage | None = None
    final_stream_event: dict[str, Any] | None = None


class ServerChannel(Channel):
    name = "server"

    def __init__(
        self,
        on_receive: MessageHandler,
        *,
        framework: BubFramework,
        settings: ServerSettings,
        store: SessionStore,
    ) -> None:
        self._on_receive = on_receive
        self._framework = framework
        self._settings = settings
        self._store = store
        self._pending_requests: dict[str, PendingRequest] = {}
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._locks = SessionLockManager()

    @property
    def enabled(self) -> bool:
        return self._settings.enabled

    async def start(self, stop_event: asyncio.Event) -> None:
        del stop_event
        self._app = self._build_app()
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=self._settings.host, port=self._settings.port)
        await self._site.start()
        logger.info("server.start host={} port={}", self._settings.host, self._settings.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None
        for pending in self._pending_requests.values():
            future = pending.future
            if future is not None and not future.done():
                future.cancel()
        self._pending_requests.clear()
        logger.info("server.stopped")

    async def send(self, message: ChannelMessage) -> None:
        pending = self._pending_requests.get(message.chat_id)
        if pending is None:
            logger.warning("server.send dropped response chat_id={}", message.chat_id)
            return
        pending.final_outbound = message
        future = pending.future
        if future is not None and not future.done():
            future.set_result(message)

    def stream_events(self, message: ChannelMessage, stream: AsyncIterable[StreamEvent]) -> AsyncIterable[StreamEvent]:
        pending = self._pending_requests.get(message.chat_id)
        if pending is None:
            return stream

        async def iterator() -> AsyncGenerator[StreamEvent, None]:
            async for event in stream:
                if event.kind == "final":
                    pending.final_stream_event = dict(event.data)
                elif pending.mode == "sse" and pending.stream_queue is not None and (payload := _stream_event_payload(event)):
                    await pending.stream_queue.put(payload)
                yield event

        return iterator()

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.add_routes(
            [
                web.get("/healthz", self._healthz),
                web.post("/v1/sessions", self._create_session),
                web.get("/v1/sessions/{session_id}", self._get_session),
                web.delete("/v1/sessions/{session_id}", self._delete_session),
                web.post("/v1/sessions/{session_id}/files", self._upload_file),
                web.post("/v1/sessions/{session_id}/messages", self._post_message),
            ]
        )
        return app

    async def _healthz(self, request: web.Request) -> web.Response:
        del request
        return web.json_response({"status": "ok"})

    async def _create_session(self, request: web.Request) -> web.Response:
        payload = await self._read_json(request)
        account_id = _account_id(payload)
        source_session_id = _optional_string(payload, "source_session_id")
        record, created = self._store.create_session(
            account_id,
            _optional_string(payload, "session_id"),
            source_session_id=source_session_id,
        )
        status = 201 if created else 200
        return web.json_response(_session_payload(record, created=created), status=status)

    async def _get_session(self, request: web.Request) -> web.Response:
        account_id = _account_id(request.query)
        session_id = request.match_info["session_id"]
        record = self._store.get_session(account_id, session_id)
        if record is None:
            raise web.HTTPNotFound(text=f"Unknown session '{session_id}' for user '{account_id}'")
        return web.json_response(_session_payload(record, created=False))

    async def _delete_session(self, request: web.Request) -> web.Response:
        account_id = _account_id(request.query)
        session_id = request.match_info["session_id"]
        record = self._store.delete_session(account_id, session_id)
        if record is None:
            raise web.HTTPNotFound(text=f"Unknown session '{session_id}' for user '{account_id}'")
        return web.json_response({"deleted": True, "session_id": session_id})

    async def _upload_file(self, request: web.Request) -> web.Response:
        account_id, values, uploads = await self._read_multipart(request)
        if not uploads:
            raise web.HTTPBadRequest(text="At least one file field is required")

        session_id = request.match_info["session_id"]
        _, created = self._store.ensure_session(account_id, session_id)
        files = []
        for upload in uploads:
            stored = self._store.add_file(
                account_id,
                session_id,
                filename=upload["filename"],
                mime_type=upload["mime_type"],
                data=upload["data"],
            )
            files.append(_file_payload(stored))

        return web.json_response(
            {
                "session_id": session_id,
                "session_created": created,
                "files": files,
                "user_id": account_id,
                "tenant_id": values.get("tenant_id", account_id),
            },
            status=201,
        )

    async def _post_message(self, request: web.Request) -> web.StreamResponse | web.Response:
        payload = await self._read_json(request)
        account_id = _account_id(payload)
        session_id = request.match_info["session_id"]
        content = _optional_string(payload, "content") or _optional_string(payload, "message") or ""
        file_ids = payload.get("file_ids") or []

        if not isinstance(file_ids, list) or any(not isinstance(item, str) or not item.strip() for item in file_ids):
            raise web.HTTPBadRequest(text="'file_ids' must be a list of non-empty strings")
        if not content.strip() and not file_ids:
            raise web.HTTPBadRequest(text="Either 'content' or 'file_ids' is required")

        stream = _optional_bool(payload, "stream")
        if stream is None:
            stream = True

        session, created = self._store.ensure_session(account_id, session_id)
        try:
            stored_files = self._store.get_files(account_id, session_id, file_ids)
        except KeyError as exc:
            raise web.HTTPNotFound(text=str(exc)) from exc

        attachments = [
            AttachmentInput(
                file_id=item.file_id,
                filename=item.filename,
                mime_type=item.mime_type,
                path=item.path,
                size=item.size,
            )
            for item in stored_files
        ]

        request_id = uuid.uuid4().hex
        image_media_by_file_id = {
            item.file_id: _media_item(item) for item in attachments if is_image_attachment(item)
        }
        inbound = ChannelMessage(
            session_id=session.internal_session_id,
            channel=self.name,
            chat_id=request_id,
            content=content,
            media=list(image_media_by_file_id.values()),
            context={},
        )
        inbound.account_id = account_id
        inbound.public_session_id = session.public_session_id
        inbound.workspace_path = str(session.workspace_path)
        inbound.attachments = attachments
        inbound.image_media_by_file_id = image_media_by_file_id
        inbound.context.pop("channel", None)
        inbound.context.pop("chat_id", None)

        if stream:
            return await self._stream_message_response(
                request=request,
                inbound=inbound,
                session_created=created,
            )

        pending = PendingRequest(mode="json")
        self._pending_requests[request_id] = pending
        try:
            async with self._locks.acquire(inbound.session_id):
                result = await self._run_turn(inbound, pending)
        except SessionBusyError as exc:
            raise web.HTTPConflict(text=str(exc)) from exc
        except TimeoutError as exc:
            raise web.HTTPGatewayTimeout(text="Timed out waiting for Bub response") from exc
        except Exception as exc:
            message = _stream_error_message(pending, exc)
            raise web.HTTPInternalServerError(text=message) from exc
        finally:
            self._pending_requests.pop(request_id, None)

        outbound = pending.final_outbound
        if outbound is None:
            outbound = ChannelMessage(
                session_id=inbound.session_id,
                channel="server",
                chat_id=inbound.chat_id,
                content=result.model_output,
            )
        status = 500 if outbound.kind == "error" else 200
        final_stream_event = pending.final_stream_event or {}
        return web.json_response(
            {
                "session_id": session.public_session_id,
                "session_created": created,
                "content": outbound.content,
                "kind": outbound.kind,
                "tool_calls": final_stream_event.get("tool_calls", []),
                "tool_results": final_stream_event.get("tool_results", []),
                "usage": final_stream_event.get("usage"),
            },
            status=status,
        )

    async def _stream_message_response(
        self,
        *,
        request: web.Request,
        inbound: ChannelMessage,
        session_created: bool,
    ) -> web.StreamResponse:
        pending = PendingRequest(mode="sse", stream_queue=asyncio.Queue())
        self._pending_requests[inbound.chat_id] = pending
        response: web.StreamResponse | None = None
        task: asyncio.Task[TurnResult] | None = None
        try:
            async with self._locks.acquire(inbound.session_id):
                response = web.StreamResponse(
                    status=200,
                    headers={
                        "Content-Type": "text/event-stream",
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                    },
                )
                await response.prepare(request)
                await self._write_sse(
                    response,
                    {
                        "type": "response.started",
                        "request_id": inbound.chat_id,
                        "session_id": inbound.public_session_id,
                        "session_created": session_created,
                    },
                )
                task = asyncio.create_task(self._run_turn(inbound, pending))

                stream_queue = pending.stream_queue
                assert stream_queue is not None
                while True:
                    if task.done() and stream_queue.empty():
                        break
                    try:
                        event_payload = await asyncio.wait_for(stream_queue.get(), timeout=0.1)
                    except TimeoutError:
                        continue
                    await self._write_sse(response, event_payload)

                result = await task
                await self._write_sse(
                    response,
                    _completed_payload(
                        request_id=inbound.chat_id,
                        session_id=inbound.public_session_id,
                        session_created=session_created,
                        result=result,
                        pending=pending,
                    ),
                )
                await self._write_done(response)
                return response
        except SessionBusyError:
            raise
        except TimeoutError:
            if response is None:
                raise web.HTTPGatewayTimeout(text="Timed out waiting for Bub response") from None
            await self._write_sse(
                response,
                {
                    "type": "response.failed",
                    "request_id": inbound.chat_id,
                    "session_id": inbound.public_session_id,
                    "error": {"message": "Timed out waiting for Bub response"},
                },
            )
            await self._write_done(response)
            return response
        except Exception as exc:
            if response is None:
                raise web.HTTPInternalServerError(text=str(exc)) from exc
            await self._write_sse(
                response,
                {
                    "type": "response.failed",
                    "request_id": inbound.chat_id,
                    "session_id": inbound.public_session_id,
                    "error": {"message": _stream_error_message(pending, exc)},
                },
            )
            await self._write_done(response)
            return response
        finally:
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            self._pending_requests.pop(inbound.chat_id, None)

    @staticmethod
    async def _write_sse(response: web.StreamResponse, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False, default=str)
        await response.write(f"data: {data}\n\n".encode())

    async def _run_turn(self, inbound: ChannelMessage, pending: PendingRequest) -> TurnResult:
        del pending
        return await asyncio.wait_for(
            self._framework.process_inbound(inbound, stream_output=True),
            timeout=self._settings.request_timeout_seconds,
        )

    @classmethod
    async def _write_done(cls, response: web.StreamResponse) -> None:
        await response.write(b"data: [DONE]\n\n")
        with contextlib.suppress(ConnectionResetError, RuntimeError):
            await response.write_eof()

    async def _read_json(self, request: web.Request) -> dict[str, Any]:
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="Expected application/json")
        payload = await request.json()
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="JSON body must be an object")
        return payload

    async def _read_multipart(self, request: web.Request) -> tuple[str, dict[str, str], list[dict[str, Any]]]:
        if not request.content_type.startswith("multipart/"):
            raise web.HTTPUnsupportedMediaType(text="Expected multipart/form-data")

        reader = await request.multipart()
        values: dict[str, str] = {}
        uploads: list[dict[str, Any]] = []
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.filename:
                uploads.append(
                    {
                        "filename": Path(part.filename).name,
                        "mime_type": part.headers.get("Content-Type", "application/octet-stream"),
                        "data": await part.read(decode=False),
                    }
                )
            else:
                values[part.name or ""] = await part.text()
        return _account_id(values), values, uploads


class SessionBusyError(RuntimeError):
    pass


class SessionLockManager:
    def __init__(self) -> None:
        self._guard = asyncio.Lock()
        self._active_sessions: set[str] = set()

    @contextlib.asynccontextmanager
    async def acquire(self, session_id: str) -> AsyncGenerator[None, None]:
        async with self._guard:
            if session_id in self._active_sessions:
                raise SessionBusyError(f"Session '{session_id}' already has an active request")
            self._active_sessions.add(session_id)
        try:
            yield
        finally:
            async with self._guard:
                self._active_sessions.discard(session_id)


def _account_id(values: dict[str, Any]) -> str:
    user_id = _optional_string(values, "user_id")
    if not user_id:
        raise web.HTTPBadRequest(text="'user_id' is required")
    tenant_id = _optional_string(values, "tenant_id")
    if tenant_id and tenant_id != user_id:
        raise web.HTTPBadRequest(text="'tenant_id' must be equal to 'user_id'")
    return user_id


def _optional_string(values: dict[str, Any], key: str) -> str | None:
    raw = values.get(key)
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _optional_bool(values: dict[str, Any], key: str) -> bool | None:
    raw = values.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    normalized = str(raw).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise web.HTTPBadRequest(text=f"'{key}' must be a boolean")


def _session_payload(record, *, created: bool) -> dict[str, Any]:
    return {
        "created": created,
        "session_id": record.public_session_id,
        "internal_session_id": record.internal_session_id,
        "workspace_path": str(record.workspace_path),
        "user_id": record.account_id,
        "tenant_id": record.account_id,
        "source_session_id": record.source_session_id,
        "created_at": record.created_at,
    }


def _file_payload(stored: StoredFile) -> dict[str, Any]:
    return {
        "file_id": stored.file_id,
        "filename": stored.filename,
        "mime_type": stored.mime_type,
        "size": stored.size,
        "created_at": stored.created_at,
    }


def _media_item(attachment: AttachmentInput) -> MediaItem:
    mime_type = attachment.mime_type or mimetypes.guess_type(attachment.filename)[0] or "application/octet-stream"

    async def data_fetcher() -> bytes:
        return attachment.path.read_bytes()

    return MediaItem(
        type="image",
        mime_type=mime_type,
        filename=attachment.filename,
        data_fetcher=data_fetcher,
    )


def _stream_event_payload(event: StreamEvent) -> dict[str, Any] | None:
    match event.kind:
        case "text":
            return {
                "type": "response.output_text.delta",
                "delta": str(event.data.get("delta", "")),
            }
        case "tool_call":
            return {
                "type": "response.tool_call",
                "index": event.data.get("index"),
                "call": event.data.get("call"),
            }
        case "tool_result":
            return {
                "type": "response.tool_result",
                "index": event.data.get("index"),
                "result": event.data.get("result"),
            }
        case "usage":
            return {
                "type": "response.usage",
                "usage": dict(event.data),
            }
        case "error":
            return {
                "type": "response.error",
                "error": dict(event.data),
            }
        case "final":
            return None
    return None


def _completed_payload(
    *,
    request_id: str,
    session_id: str,
    session_created: bool,
    result: TurnResult,
    pending: PendingRequest,
) -> dict[str, Any]:
    final_stream_event = pending.final_stream_event or {}
    final_outbound = pending.final_outbound
    content = final_outbound.content if final_outbound is not None else result.model_output
    kind = final_outbound.kind if final_outbound is not None else "normal"
    return {
        "type": "response.completed",
        "request_id": request_id,
        "session_id": session_id,
        "session_created": session_created,
        "content": content,
        "kind": kind,
        "ok": bool(final_stream_event.get("ok", kind != "error")),
        "tool_calls": final_stream_event.get("tool_calls", []),
        "tool_results": final_stream_event.get("tool_results", []),
        "usage": final_stream_event.get("usage"),
    }


def _stream_error_message(pending: PendingRequest, error: Exception) -> str:
    if pending.final_outbound is not None and pending.final_outbound.content:
        return pending.final_outbound.content
    return str(error)
