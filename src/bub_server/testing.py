from __future__ import annotations

from .adapters import AttachmentAdapter, AttachmentInput, AttachmentResult


class DummyAdapter(AttachmentAdapter):
    async def process(
        self,
        attachment: AttachmentInput,
        *,
        service_name: str,
        settings: dict,
    ) -> AttachmentResult:
        del settings
        return AttachmentResult(text=f"{service_name}:{attachment.filename}")
