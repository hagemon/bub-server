from __future__ import annotations

import fnmatch
import importlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".json",
    ".csv",
    ".tsv",
    ".yaml",
    ".yml",
    ".xml",
    ".html",
}
TEXT_MIME_TYPES = {
    "application/json",
    "application/xml",
    "text/csv",
    "text/markdown",
    "text/plain",
    "text/tab-separated-values",
}


class ServiceConfig(BaseModel):
    name: str
    adapter: str
    formats: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class AttachmentInput:
    file_id: str
    filename: str
    mime_type: str
    path: Path
    size: int

    @property
    def extension(self) -> str:
        return self.path.suffix.lower()


@dataclass(frozen=True)
class AttachmentResult:
    text: str = ""
    prompt_parts: list[dict[str, Any]] = field(default_factory=list)


class AttachmentAdapter(ABC):
    @abstractmethod
    async def process(
        self,
        attachment: AttachmentInput,
        *,
        service_name: str,
        settings: dict[str, Any],
    ) -> AttachmentResult:
        """Process one attachment via a configured third-party service."""


class AttachmentRouter:
    def __init__(self, services: list[ServiceConfig] | None = None) -> None:
        self._services = services or []
        self._adapter_cache: dict[str, AttachmentAdapter] = {}

    def match(self, attachment: AttachmentInput) -> ServiceConfig | None:
        for service in self._services:
            if any(_matches_format(pattern, attachment) for pattern in service.formats):
                return service
        return None

    async def process(self, attachment: AttachmentInput) -> AttachmentResult:
        service = self.match(attachment)
        if service is None:
            raise LookupError(f"No service matched '{attachment.filename}' ({attachment.mime_type or 'unknown'})")
        adapter = self._load_adapter(service.adapter)
        return await adapter.process(attachment, service_name=service.name, settings=service.config)

    def _load_adapter(self, dotted_path: str) -> AttachmentAdapter:
        cached = self._adapter_cache.get(dotted_path)
        if cached is not None:
            return cached

        target = _import_object(dotted_path)
        if isinstance(target, AttachmentAdapter):
            adapter = target
        elif isinstance(target, type) and issubclass(target, AttachmentAdapter):
            adapter = target()
        else:
            raise TypeError(f"Adapter '{dotted_path}' must resolve to AttachmentAdapter or subclass")

        self._adapter_cache[dotted_path] = adapter
        return adapter


def is_image_attachment(attachment: AttachmentInput) -> bool:
    return attachment.mime_type.casefold().startswith("image/")


def is_inline_text_attachment(attachment: AttachmentInput) -> bool:
    mime = attachment.mime_type.casefold()
    return mime.startswith("text/") or mime in TEXT_MIME_TYPES or attachment.extension in TEXT_EXTENSIONS


def read_inline_text(attachment: AttachmentInput) -> str:
    return attachment.path.read_text(encoding="utf-8", errors="replace")


def _matches_format(pattern: str, attachment: AttachmentInput) -> bool:
    normalized = pattern.strip().casefold()
    if not normalized:
        return False
    if normalized.startswith("."):
        return attachment.extension == normalized
    mime_type = attachment.mime_type.casefold()
    if "/" in normalized:
        return fnmatch.fnmatch(mime_type, normalized)
    return attachment.filename.casefold().endswith(normalized)


def _import_object(dotted_path: str) -> Any:
    if ":" in dotted_path:
        module_name, _, attr_name = dotted_path.partition(":")
    else:
        module_name, _, attr_name = dotted_path.rpartition(".")
    if not module_name or not attr_name:
        raise ValueError(f"Invalid adapter path '{dotted_path}'")
    module = importlib.import_module(module_name)
    return getattr(module, attr_name)
