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

SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
FILE_ID_PATTERN = re.compile(r"^file_[0-9a-f]{32}$")


class InvalidSessionId(ValueError):
    pass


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
    """Own the per-session files received through HTTP."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()

    def session_path(self, session_id: str, *, create: bool = True) -> Path:
        validate_session_id(session_id)
        path = self.root / session_id
        if create:
            path.mkdir(parents=True, exist_ok=True)
        return path

    def incoming_path(self, session_id: str) -> Path:
        directory = self.session_path(session_id) / ".incoming"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{uuid.uuid4().hex}.part"

    def store(
        self,
        session_id: str,
        *,
        incoming_path: Path,
        filename: str,
        mime_type: str,
        size: int,
    ) -> StoredFile:
        file_id = f"file_{uuid.uuid4().hex}"
        safe_filename = _safe_filename(filename)
        relative_path = Path("attachments") / file_id / safe_filename
        destination = self.session_path(session_id) / relative_path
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

    def get_files(self, session_id: str, file_ids: list[str]) -> list[StoredFile]:
        session_path = self.session_path(session_id)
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
                or not (session_path / expected_path).is_file()
            ):
                raise FileNotFoundInSession(file_id)
            files.append(stored)
        return files

    def delete_session(self, session_id: str) -> None:
        path = self.session_path(session_id, create=False)
        if path.exists():
            shutil.rmtree(path)


def validate_session_id(session_id: str) -> None:
    if session_id in {".", ".."} or SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise InvalidSessionId(session_id)


def _safe_filename(filename: str) -> str:
    basename = Path(unquote(filename).replace("\\", "/")).name
    cleaned = "".join(char if char.isprintable() and char not in '/\\:<>|?*"' else "_" for char in basename)
    cleaned = cleaned.strip(" .")
    return cleaned[:255] or "file"
