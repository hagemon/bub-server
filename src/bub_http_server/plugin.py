from __future__ import annotations

from bub import BubFramework, ensure_config, hookimpl
from bub.channels.contracts import MessageHandler
from bub.channels.message import ChannelMessage
from bub.envelope import field_of
from bub.turn import TurnState

from .channel import HttpChannel
from .settings import HttpServerSettings
from .workspace import HttpWorkspace

DIRECT_RESPONSE_STATE_KEY = "_runtime_direct_response"
DIRECT_RESPONSE_PROMPT = """\
<response_instruct>
The final answer for this run is delivered automatically.
Return it as a normal assistant response.
Do not use a communication-channel skill or tool solely to deliver the answer.
These instructions take precedence over general channel-delivery instructions.
</response_instruct>
"""


class HttpServerPlugin:
    def __init__(self, framework: BubFramework) -> None:
        self.framework = framework
        self.settings = ensure_config(HttpServerSettings)
        self.workspace = HttpWorkspace(self.settings.workspace_path)
        self._channel: HttpChannel | None = None

    @hookimpl
    def load_state(self, message: ChannelMessage, session_id: str) -> TurnState | None:
        if field_of(message, "channel") != "http" or not session_id.startswith("http:"):
            return None
        workspace = self.workspace.session_path(session_id.removeprefix("http:"))
        return {
            "_runtime_workspace": str(workspace),
            DIRECT_RESPONSE_STATE_KEY: True,
        }

    @hookimpl
    def system_prompt(self, prompt: str | list[dict], state: TurnState) -> str:
        del prompt
        if state.get(DIRECT_RESPONSE_STATE_KEY) is not True:
            return ""
        return DIRECT_RESPONSE_PROMPT

    @hookimpl
    def provide_channels(self, message_handler: MessageHandler) -> list[HttpChannel]:
        if self._channel is None:
            self._channel = HttpChannel(
                message_handler,
                framework=self.framework,
                settings=self.settings,
                workspace=self.workspace,
            )
        return [self._channel]
