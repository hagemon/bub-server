from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import bub
from bub import BubFramework, ensure_config, hookimpl
from bub.channels.message import MediaItem
from bub.envelope import content_of, field_of
from bub.types import Envelope, MessageHandler, State

from .adapters import (
    AttachmentInput,
    AttachmentRouter,
    is_image_attachment,
    is_inline_text_attachment,
    read_inline_text,
)
from .channel import ServerChannel
from .session_store import SessionStore
from .settings import ServerSettings

SERVER_SYSTEM_PROMPT = """\
<server_response_contract>
This request comes from a plain HTTP API.
The runtime will deliver your final answer automatically.
Do not mention Bub, plugins, channels, skills, `$server`, internal routing, or how responses are sent.
Do not narrate internal planning such as "let me check how to send the response".
Answer the user's request directly.
Tool usage is internal. If tools are needed, use them normally, but do not explain transport details to the user.
</server_response_contract>
"""


class ServerPlugin:
    def __init__(self, framework: BubFramework) -> None:
        self.framework = framework
        self.settings = ensure_config(ServerSettings)
        self.router = AttachmentRouter(self.settings.services)
        self.store = SessionStore(database_path=self._database_path(), workspace_root=self._workspace_root())
        self._channel: ServerChannel | None = None

    @hookimpl
    def provide_channels(self, message_handler: MessageHandler) -> list[ServerChannel]:
        return [self._get_channel(message_handler)]

    @hookimpl
    def load_state(self, message: Envelope, session_id: str) -> State | None:
        if field_of(message, "channel") != "server":
            return None
        account_id = field_of(message, "account_id")
        workspace_path = field_of(message, "workspace_path")
        public_session_id = field_of(message, "public_session_id")
        state: State = {
            "session_id": session_id,
        }
        if isinstance(account_id, str) and account_id:
            state["account_id"] = account_id
        if isinstance(public_session_id, str) and public_session_id:
            state["public_session_id"] = public_session_id
        if isinstance(workspace_path, str) and workspace_path:
            state["_runtime_workspace"] = workspace_path
        state["server_transport"] = "http"
        return state

    @hookimpl
    def system_prompt(self, prompt: str | list[dict], state: State) -> str:
        del prompt
        if state.get("server_transport") != "http":
            return ""
        return SERVER_SYSTEM_PROMPT

    @hookimpl
    async def build_prompt(self, message: Envelope, session_id: str, state: State) -> str | list[dict] | None:
        del session_id, state
        if field_of(message, "channel") != "server":
            return None

        attachments = cast("list[AttachmentInput]", field_of(message, "attachments", []))
        if not attachments:
            return None

        custom_text_blocks: list[str] = []
        prompt_parts: list[dict[str, Any]] = []
        default_images: list[MediaItem] = []
        image_media_by_file_id = cast("dict[str, MediaItem]", field_of(message, "image_media_by_file_id", {}))
        needs_custom_prompt = False

        for attachment in attachments:
            service = self.router.match(attachment)
            if service is not None:
                needs_custom_prompt = True
                result = await self.router.process(attachment)
                if result.text.strip():
                    custom_text_blocks.append(f"[Attached file: {attachment.filename}]\n{result.text}")
                prompt_parts.extend(result.prompt_parts)
                continue

            if is_inline_text_attachment(attachment):
                needs_custom_prompt = True
                custom_text_blocks.append(f"[Attached file: {attachment.filename}]\n{read_inline_text(attachment)}")
                continue

            if is_image_attachment(attachment):
                media = image_media_by_file_id.get(attachment.file_id)
                if media is not None:
                    default_images.append(media)
                continue

            raise ValueError(
                f"Unsupported attachment '{attachment.filename}'. Configure a matching server service for this format."
            )

        if not needs_custom_prompt:
            return None

        text = _base_prompt_text(message)
        if custom_text_blocks:
            text = text + "\n\n" + "\n\n".join(custom_text_blocks)

        prompt: list[dict[str, Any]] = [{"type": "text", "text": text}]
        prompt.extend(prompt_parts)
        for media in default_images:
            data_url = await media.get_url()
            if data_url:
                prompt.append({"type": "image_url", "image_url": {"url": data_url}})
        return prompt if len(prompt) > 1 else text

    def _get_channel(self, message_handler: MessageHandler) -> ServerChannel:
        if self._channel is None:
            self._channel = ServerChannel(
                message_handler,
                framework=self.framework,
                settings=self.settings,
                store=self.store,
            )
        return self._channel

    def _database_path(self) -> Path:
        configured = self.settings.database_path
        if configured:
            return Path(configured).expanduser().resolve()
        return (bub.home / "server" / "server.db").resolve()

    def _workspace_root(self) -> Path:
        configured = self.settings.workspace_root
        if configured:
            return Path(configured).expanduser().resolve()
        return (bub.home / "server" / "workspaces").resolve()


def _base_prompt_text(message: Envelope) -> str:
    content = content_of(message)
    context = field_of(message, "context_str")
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    context_prefix = f"{context}\n---Date: {now}---\n" if context else ""
    return f"{context_prefix}{content}"
