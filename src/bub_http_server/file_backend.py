"""Optional file persistence integration. The HTTP API always serves local files.

Backends may populate those files from durable storage and persist deliveries.
Factories are discovered independently of Bub core via Python entry points.
"""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path
from typing import Protocol


class FileBackend(Protocol):
    async def prepare(self, session_id: str, workspace: Path, prefixes: list[str]) -> None: ...
    async def restore_files(self, session_id: str, area: str, root: Path, paths: list[str]) -> None: ...
    async def put_files(self, session_id: str, area: str, root: Path, paths: list[str]) -> None: ...
    async def delete_session(self, session_id: str) -> None: ...
    async def release(self, session_id: str, workspace: Path) -> None: ...


class LocalFileBackend:
    """Existing repositories already store their files durably on this machine."""

    async def prepare(self, session_id: str, workspace: Path, prefixes: list[str]) -> None:
        pass

    async def restore_files(self, session_id: str, area: str, root: Path, paths: list[str]) -> None:
        pass

    async def put_files(self, session_id: str, area: str, root: Path, paths: list[str]) -> None:
        pass

    async def delete_session(self, session_id: str) -> None:
        pass

    async def release(self, session_id: str, workspace: Path) -> None:
        pass


def load_file_backend(framework) -> FileBackend:
    candidates = []
    for entry in entry_points(group="bub_http_server.file_backends"):
        backend = entry.load()(framework)
        if backend is not None:
            candidates.append(backend)
    if len(candidates) > 1:
        raise RuntimeError("Multiple HTTP file backends are enabled; enable only one")
    return candidates[0] if candidates else LocalFileBackend()
