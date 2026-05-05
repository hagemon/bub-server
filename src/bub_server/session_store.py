from __future__ import annotations

import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True)
class SessionRecord:
    account_id: str
    public_session_id: str
    internal_session_id: str
    workspace_path: Path
    source_session_id: str | None
    created_at: str


@dataclass(frozen=True)
class StoredFile:
    file_id: str
    account_id: str
    public_session_id: str
    filename: str
    mime_type: str
    path: Path
    size: int
    created_at: str


class SessionStore:
    def __init__(self, database_path: Path, workspace_root: Path) -> None:
        self._database_path = database_path.expanduser().resolve()
        self._workspace_root = workspace_root.expanduser().resolve()
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        self._workspace_root.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def ensure_session(
        self,
        account_id: str,
        public_session_id: str,
        *,
        source_session_id: str | None = None,
    ) -> tuple[SessionRecord, bool]:
        existing = self.get_session(account_id, public_session_id)
        if existing is not None:
            return existing, False
        return self.create_session(account_id, public_session_id, source_session_id=source_session_id)

    def create_session(
        self,
        account_id: str,
        public_session_id: str | None = None,
        *,
        source_session_id: str | None = None,
    ) -> tuple[SessionRecord, bool]:
        session_id = public_session_id or uuid.uuid4().hex[:12]
        existing = self.get_session(account_id, session_id)
        if existing is not None:
            return existing, False

        workspace_path = self.workspace_path(account_id, session_id)
        workspace_path.mkdir(parents=True, exist_ok=True)
        internal_session_id = f"server:{account_id}:{session_id}"
        created_at = _utc_now()

        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        account_id,
                        public_session_id,
                        internal_session_id,
                        workspace_path,
                        source_session_id,
                        created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        session_id,
                        internal_session_id,
                        str(workspace_path),
                        source_session_id,
                        created_at,
                    ),
                )
        except sqlite3.IntegrityError:
            existing = self.get_session(account_id, session_id)
            if existing is None:
                raise
            return existing, False

        return (
            SessionRecord(
                account_id=account_id,
                public_session_id=session_id,
                internal_session_id=internal_session_id,
                workspace_path=workspace_path,
                source_session_id=source_session_id,
                created_at=created_at,
            ),
            True,
        )

    def get_session(self, account_id: str, public_session_id: str) -> SessionRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT account_id, public_session_id, internal_session_id, workspace_path, source_session_id, created_at
                FROM sessions
                WHERE account_id = ? AND public_session_id = ?
                """,
                (account_id, public_session_id),
            ).fetchone()
        return _session_from_row(row)

    def delete_session(self, account_id: str, public_session_id: str) -> SessionRecord | None:
        record = self.get_session(account_id, public_session_id)
        if record is None:
            return None
        with self._connect() as conn:
            conn.execute("DELETE FROM session_files WHERE account_id = ? AND public_session_id = ?", (account_id, public_session_id))
            conn.execute("DELETE FROM sessions WHERE account_id = ? AND public_session_id = ?", (account_id, public_session_id))
        shutil.rmtree(record.workspace_path, ignore_errors=True)
        return record

    def add_file(
        self,
        account_id: str,
        public_session_id: str,
        *,
        filename: str,
        mime_type: str,
        data: bytes,
    ) -> StoredFile:
        session, _ = self.ensure_session(account_id, public_session_id)
        file_id = uuid.uuid4().hex[:12]
        safe_name = Path(filename or "upload.bin").name or "upload.bin"
        destination = session.workspace_path / ".uploads" / f"{file_id}_{safe_name}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        created_at = _utc_now()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO session_files (
                    file_id,
                    account_id,
                    public_session_id,
                    filename,
                    mime_type,
                    path,
                    size,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_id,
                    account_id,
                    public_session_id,
                    safe_name,
                    mime_type,
                    str(destination),
                    len(data),
                    created_at,
                ),
            )

        return StoredFile(
            file_id=file_id,
            account_id=account_id,
            public_session_id=public_session_id,
            filename=safe_name,
            mime_type=mime_type,
            path=destination,
            size=len(data),
            created_at=created_at,
        )

    def get_files(self, account_id: str, public_session_id: str, file_ids: list[str]) -> list[StoredFile]:
        if not file_ids:
            return []
        placeholders = ", ".join("?" for _ in file_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT file_id, account_id, public_session_id, filename, mime_type, path, size, created_at
                FROM session_files
                WHERE account_id = ? AND public_session_id = ? AND file_id IN ({placeholders})
                """,
                (account_id, public_session_id, *file_ids),
            ).fetchall()

        files = [_file_from_row(row) for row in rows]
        file_map = {item.file_id: item for item in files}
        missing = [file_id for file_id in file_ids if file_id not in file_map]
        if missing:
            raise KeyError(f"Unknown file ids: {', '.join(missing)}")
        return [file_map[file_id] for file_id in file_ids]

    def workspace_path(self, account_id: str, public_session_id: str) -> Path:
        return (self._workspace_root / account_id / public_session_id).resolve()

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    account_id TEXT NOT NULL,
                    public_session_id TEXT NOT NULL,
                    internal_session_id TEXT NOT NULL UNIQUE,
                    workspace_path TEXT NOT NULL,
                    source_session_id TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (account_id, public_session_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS session_files (
                    file_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    public_session_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    path TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._database_path)
        conn.row_factory = sqlite3.Row
        return conn


def _session_from_row(row: sqlite3.Row | None) -> SessionRecord | None:
    if row is None:
        return None
    return SessionRecord(
        account_id=str(row["account_id"]),
        public_session_id=str(row["public_session_id"]),
        internal_session_id=str(row["internal_session_id"]),
        workspace_path=Path(str(row["workspace_path"])),
        source_session_id=str(row["source_session_id"]) if row["source_session_id"] is not None else None,
        created_at=str(row["created_at"]),
    )


def _file_from_row(row: sqlite3.Row) -> StoredFile:
    return StoredFile(
        file_id=str(row["file_id"]),
        account_id=str(row["account_id"]),
        public_session_id=str(row["public_session_id"]),
        filename=str(row["filename"]),
        mime_type=str(row["mime_type"]),
        path=Path(str(row["path"])),
        size=int(row["size"]),
        created_at=str(row["created_at"]),
    )


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
