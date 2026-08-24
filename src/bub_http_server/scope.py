from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

USER_ID_HEADER = "X-Bub-User-ID"
DEFAULT_USER_ID = "default"
USER_KEY_PATTERN = re.compile(r"^[0-9a-f]{32}$")
SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class InvalidSessionId(ValueError):
    pass


class InvalidUserId(ValueError):
    pass


def validate_session_id(session_id: str) -> None:
    if session_id in {".", ".."} or SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise InvalidSessionId(session_id)


@dataclass(frozen=True)
class HttpSessionScope:
    user_key: str
    session_id: str

    @classmethod
    def for_user(cls, user_id: str, session_id: str) -> HttpSessionScope:
        normalized_user_id = user_id.strip()
        if (
            not normalized_user_id
            or len(normalized_user_id) > 256
            or any(ord(char) < 32 for char in normalized_user_id)
        ):
            raise InvalidUserId(user_id)
        validate_session_id(session_id)
        if normalized_user_id == DEFAULT_USER_ID:
            return cls(user_key="", session_id=session_id)
        user_key = hashlib.sha256(normalized_user_id.encode("utf-8")).hexdigest()[:32]
        return cls(user_key=user_key, session_id=session_id)

    @classmethod
    def from_native_session_id(cls, native_session_id: str) -> HttpSessionScope:
        prefix, separator, remainder = native_session_id.partition(":")
        if prefix != "http" or not separator:
            raise ValueError("invalid HTTP session id")
        user_key, separator, session_id = remainder.partition(":")
        if not separator:
            validate_session_id(user_key)
            return cls(user_key="", session_id=user_key)
        if USER_KEY_PATTERN.fullmatch(user_key) is None:
            raise ValueError("invalid HTTP session id")
        validate_session_id(session_id)
        return cls(user_key=user_key, session_id=session_id)

    @property
    def native_session_id(self) -> str:
        if not self.user_key:
            return f"http:{self.session_id}"
        return f"http:{self.user_key}:{self.session_id}"
