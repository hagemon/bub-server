from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

from .scope import HttpSessionScope

FILE_ID_PATTERN = re.compile(r"^file_[0-9a-f]{32}$")


class FileNotFoundInSession(FileNotFoundError):
    pass


@dataclass(frozen=True)
class StoredFile:
    file_id: str
    filename: str
    mime_type: str
    size: int
    path: str
    created_at: str

    def public_dict(self) -> dict[str, str | int]:
        return {
            "file_id": self.file_id,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "size": self.size,
            "path": self.path,
        }


class HttpWorkspace:
    """Own the per-user, per-session files received through HTTP."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()

    def session_path(self, scope: HttpSessionScope, *, create: bool = True) -> Path:
        path = self.root / scope.user_key / scope.session_id if scope.user_key else self.root / scope.session_id
        if create:
            path.mkdir(parents=True, exist_ok=True)
        return path

    def incoming_path(self, scope: HttpSessionScope) -> Path:
        directory = self.session_path(scope) / ".incoming"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{uuid.uuid4().hex}.part"

    def store(
        self,
        scope: HttpSessionScope,
        *,
        incoming_path: Path,
        filename: str,
        mime_type: str,
        size: int,
    ) -> StoredFile:
        file_id = f"file_{uuid.uuid4().hex}"
        safe_filename = _safe_filename(filename)
        relative_path = Path("attachments") / file_id / safe_filename
        destination = self.session_path(scope) / relative_path
        destination.parent.mkdir(parents=True)
        os.replace(incoming_path, destination)

        stored = StoredFile(
            file_id=file_id,
            filename=safe_filename,
            mime_type=mime_type or "application/octet-stream",
            size=size,
            path=relative_path.as_posix(),
            created_at=datetime.now(UTC).isoformat(),
        )
        metadata_path = destination.parent / "metadata.json"
        metadata_path.write_text(json.dumps(asdict(stored), ensure_ascii=False), encoding="utf-8")
        return stored

    def get_files(
        self, scope: HttpSessionScope, file_ids: list[str], *, require_content: bool = True
    ) -> list[StoredFile]:
        session_path = self.session_path(scope)
        files: list[StoredFile] = []
        for file_id in file_ids:
            if not FILE_ID_PATTERN.fullmatch(file_id):
                raise FileNotFoundInSession(file_id)
            metadata_path = session_path / "attachments" / file_id / "metadata.json"
            try:
                values = json.loads(metadata_path.read_text(encoding="utf-8"))
                stored = StoredFile(**values)
            except (FileNotFoundError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise FileNotFoundInSession(file_id) from exc
            expected_path = Path("attachments") / file_id / stored.filename
            if (
                stored.file_id != file_id
                or stored.filename != _safe_filename(stored.filename)
                or stored.path != expected_path.as_posix()
                or not isinstance(stored.mime_type, str)
                or not isinstance(stored.size, int)
                or stored.size < 0
                or (require_content and not (session_path / expected_path).is_file())
            ):
                raise FileNotFoundInSession(file_id)
            files.append(stored)
        return files

    def delete_session(self, scope: HttpSessionScope) -> None:
        path = self.session_path(scope, create=False)
        if path.exists():
            shutil.rmtree(path)


def _safe_filename(filename: str) -> str:
    basename = Path(unquote(filename).replace("\\", "/")).name
    cleaned = "".join(char if char.isprintable() and char not in '/\\:<>|?*"' else "_" for char in basename)
    cleaned = cleaned.strip(" .")
    return cleaned[:255] or "file"
