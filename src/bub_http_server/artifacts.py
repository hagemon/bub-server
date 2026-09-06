from __future__ import annotations

import json
import mimetypes
import re
import shutil
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from .scope import HttpSessionScope

ARTIFACT_ID_PATTERN = re.compile(r"^art_[0-9a-f]{32}$")


class ArtifactNotFound(FileNotFoundError):
    pass


@dataclass(frozen=True)
class OutputFileState:
    size: int
    modified_ns: int


@dataclass(frozen=True)
class PublishedArtifact:
    artifact_id: str
    name: str
    mime_type: str
    size: int
    source_path: str
    created_at: str

    def public_dict(self, session_id: str) -> dict[str, str | int]:
        return {
            "artifact_id": self.artifact_id,
            "name": self.name,
            "mime_type": self.mime_type,
            "size": self.size,
            "download_url": f"/v1/sessions/{session_id}/artifacts/{self.artifact_id}/download",
        }


@dataclass(frozen=True)
class StoredArtifact:
    metadata: PublishedArtifact
    content_path: Path


class LocalArtifactRepository:
    """Publish immutable copies of user-visible workspace outputs."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()

    def snapshot(self, workspace: Path) -> dict[str, OutputFileState]:
        output_root = workspace / "outputs"
        if not output_root.is_dir():
            return {}

        snapshot: dict[str, OutputFileState] = {}
        for path in output_root.rglob("*"):
            if path.is_symlink() or not path.is_file() or _is_hidden(path.relative_to(output_root)):
                continue
            stat = path.stat()
            snapshot[path.relative_to(output_root).as_posix()] = OutputFileState(
                size=stat.st_size,
                modified_ns=stat.st_mtime_ns,
            )
        return snapshot

    def publish_changes(
        self,
        scope: HttpSessionScope,
        workspace: Path,
        before: dict[str, OutputFileState],
        *,
        max_files: int,
        max_bytes: int,
    ) -> list[PublishedArtifact]:
        output_root = (workspace / "outputs").resolve()
        after = self.snapshot(workspace)
        changed = [path for path, state in after.items() if before.get(path) != state]
        if len(changed) > max_files:
            raise ValueError(f"A response may publish at most {max_files} artifacts")

        total_size = sum(after[path].size for path in changed)
        if total_size > max_bytes:
            raise ValueError(f"Published artifacts exceed the {max_bytes}-byte limit")

        published: list[PublishedArtifact] = []
        for relative_path in sorted(changed):
            source = (output_root / relative_path).resolve()
            if not source.is_relative_to(output_root) or source.is_symlink() or not source.is_file():
                continue
            published.append(self.publish(scope, source, source_path=f"outputs/{relative_path}"))
        return published

    def publish(self, scope: HttpSessionScope, source: Path, *, source_path: str) -> PublishedArtifact:
        artifact_id = f"art_{uuid.uuid4().hex}"
        artifact_dir = self._session_path(scope) / artifact_id
        artifact_dir.mkdir(parents=True, exist_ok=False)
        try:
            content_path = artifact_dir / "content"
            shutil.copyfile(source, content_path)
            metadata = PublishedArtifact(
                artifact_id=artifact_id,
                name=source.name,
                mime_type=mimetypes.guess_type(source.name)[0] or "application/octet-stream",
                size=content_path.stat().st_size,
                source_path=source_path,
                created_at=datetime.now(UTC).isoformat(),
            )
            (artifact_dir / "metadata.json").write_text(
                json.dumps(asdict(metadata), ensure_ascii=False),
                encoding="utf-8",
            )
            return metadata
        except Exception:
            shutil.rmtree(artifact_dir, ignore_errors=True)
            raise

    def get(self, scope: HttpSessionScope, artifact_id: str) -> StoredArtifact:
        if ARTIFACT_ID_PATTERN.fullmatch(artifact_id) is None:
            raise ArtifactNotFound(artifact_id)
        artifact_dir = self._session_path(scope) / artifact_id
        try:
            values = json.loads((artifact_dir / "metadata.json").read_text(encoding="utf-8"))
            metadata = PublishedArtifact(**values)
        except (FileNotFoundError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ArtifactNotFound(artifact_id) from exc
        content_path = artifact_dir / "content"
        if metadata.artifact_id != artifact_id or not content_path.is_file():
            raise ArtifactNotFound(artifact_id)
        return StoredArtifact(metadata=metadata, content_path=content_path)

    def delete_session(self, scope: HttpSessionScope) -> None:
        path = self._session_path(scope)
        if path.exists():
            shutil.rmtree(path)

    def session_path(self, scope: HttpSessionScope) -> Path:
        if scope.user_key:
            return self.root / scope.user_key / scope.session_id
        return self.root / scope.session_id

    _session_path = session_path


def _is_hidden(path: Path) -> bool:
    return any(part.startswith(".") for part in path.parts)
