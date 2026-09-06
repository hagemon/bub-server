from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from bub import BubFramework, ensure_config, hookimpl
from bub.channels.contracts import MessageHandler
from bub.channels.message import ChannelMessage
from bub.envelope import field_of
from bub.hooks.interception import LlmCallRequest
from bub.skills import SkillMetadata, discover_skills, render_skills_prompt
from bub.turn import TurnState
from bub.utils import workspace_from_state

from .artifacts import LocalArtifactRepository
from .channel import HttpChannel
from .file_backend import load_file_backend
from .scope import HttpSessionScope
from .settings import HttpServerSettings
from .workspace import HttpWorkspace

DIRECT_RESPONSE_STATE_KEY = "_runtime_direct_response"
DIRECT_RESPONSE_PROMPT = """\
<response_instruct>
Respond to the user with a normal assistant response. The response is delivered automatically.
Save files intended for the user under the `outputs` directory.
</response_instruct>
"""
RESPONSE_INSTRUCT_RE = re.compile(r"\s*<response_instruct>.*?</response_instruct>", re.DOTALL)
AVAILABLE_SKILLS_RE = re.compile(r"\s*<available_skills>.*?</available_skills>", re.DOTALL)
SKILL_HINT_RE = re.compile(r"\$([A-Za-z0-9_.-]+)")


def _is_channel_skill(skill: SkillMetadata) -> bool:
    metadata = skill.metadata.get("metadata")
    return isinstance(metadata, dict) and bool(metadata.get("channel"))


def _direct_response_skills(workspace: Path) -> list[SkillMetadata]:
    return [skill for skill in discover_skills(workspace) if not _is_channel_skill(skill)]


def _last_user_text(messages: list[dict]) -> str:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
    return ""


def _direct_system_prompt(content: str, request: LlmCallRequest, state: TurnState) -> str:
    workspace = workspace_from_state(state)
    skills = _direct_response_skills(workspace)
    hinted = {name.casefold() for name in SKILL_HINT_RE.findall(_last_user_text(request.messages))}
    skills_prompt = render_skills_prompt(skills, expanded_skills=hinted)
    base = AVAILABLE_SKILLS_RE.sub("", RESPONSE_INSTRUCT_RE.sub("", content)).strip()
    return "\n\n".join(block for block in (DIRECT_RESPONSE_PROMPT.strip(), base, skills_prompt) if block)


class HttpServerPlugin:
    def __init__(self, framework: BubFramework) -> None:
        self.framework = framework
        self.settings = ensure_config(HttpServerSettings)
        self.workspace = HttpWorkspace(self.settings.workspace_path)
        self.artifacts = LocalArtifactRepository(self.settings.artifact_path)
        self._channel: HttpChannel | None = None

    @hookimpl
    def load_state(self, message: ChannelMessage, session_id: str) -> TurnState | None:
        if field_of(message, "channel") != "http" or not session_id.startswith("http:"):
            return None
        workspace = self.workspace.session_path(HttpSessionScope.from_native_session_id(session_id))
        return {
            "_runtime_workspace": str(workspace),
            DIRECT_RESPONSE_STATE_KEY: True,
            "allowed_skills": [skill.name.casefold() for skill in _direct_response_skills(workspace)],
        }

    @hookimpl
    def system_prompt(self, prompt: str | list[dict], state: TurnState) -> str:
        del prompt
        if state.get(DIRECT_RESPONSE_STATE_KEY) is not True:
            return ""
        return DIRECT_RESPONSE_PROMPT

    @hookimpl
    def before_llm_call(self, request: LlmCallRequest, state: TurnState) -> LlmCallRequest | None:
        if state.get(DIRECT_RESPONSE_STATE_KEY) is not True:
            return None

        messages = [dict(message) for message in request.messages]
        for index, message in enumerate(messages):
            if message.get("role") != "system" or not isinstance(message.get("content"), str):
                continue
            messages[index] = {
                **message,
                "content": _direct_system_prompt(str(message["content"]), request, state),
            }
            break
        return replace(request, messages=messages)

    @hookimpl
    def provide_channels(self, message_handler: MessageHandler) -> list[HttpChannel]:
        if self._channel is None:
            self._channel = HttpChannel(
                message_handler,
                framework=self.framework,
                settings=self.settings,
                workspace=self.workspace,
                artifacts=self.artifacts,
                file_backend=load_file_backend(self.framework),
            )
        return [self._channel]
