"""Black-box lifecycle test for an already-running bub-http-server.

Run explicitly so it is not part of the unit-test suite:

    RUN_HTTP_SERVER_E2E=1 uv run pytest tests/test_e2e.py -v

The server and this test must share a filesystem. Override the defaults with
HTTP_SERVER_E2E_BASE_URL, HTTP_SERVER_API_KEY, and
HTTP_SERVER_WORKSPACE_ROOT when needed.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from pathlib import Path
from typing import Any

import aiohttp
import pytest

FIXTURES = Path(__file__).with_name("fixtures")
DOCX_FIXTURE = FIXTURES / "workspace-sample.docx"
XLSX_FIXTURE = FIXTURES / "workspace-sample.xlsx"
BASE_URL = os.getenv("HTTP_SERVER_E2E_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
WORKSPACE_ROOT = Path(os.getenv("HTTP_SERVER_WORKSPACE_ROOT", "~/.bub/http-server-workspace")).expanduser().resolve()
RUN_E2E = os.getenv("RUN_HTTP_SERVER_E2E") == "1"

pytestmark = pytest.mark.skipif(
    not RUN_E2E,
    reason="Set RUN_HTTP_SERVER_E2E=1 to run against an already-started server",
)


def _headers() -> dict[str, str]:
    api_key = os.getenv("HTTP_SERVER_API_KEY")
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _assert_fixture(path: Path) -> None:
    assert path.is_file(), f"Missing E2E fixture: {path}"
    assert path.stat().st_size > 0, f"Empty E2E fixture: {path}"


async def _json(response: aiohttp.ClientResponse, expected_status: int) -> dict[str, Any]:
    body = await response.text()
    assert response.status == expected_status, f"HTTP {response.status}: {body}"
    payload = await response.json(content_type=None)
    assert isinstance(payload, dict)
    return payload


@pytest.mark.asyncio
async def test_session_workspace_lifecycle() -> None:
    """Exercise conversation, upload, workspace discovery, and deletion."""

    _assert_fixture(DOCX_FIXTURE)
    _assert_fixture(XLSX_FIXTURE)

    session_id = f"e2e-{uuid.uuid4().hex}"
    session_url = f"{BASE_URL}/v1/sessions/{session_id}"
    workspace = WORKSPACE_ROOT / session_id
    deleted = False
    timeout = aiohttp.ClientTimeout(total=360)

    async with aiohttp.ClientSession(headers=_headers(), timeout=timeout) as client:
        try:
            health = await _json(await client.get(f"{BASE_URL}/healthz"), 200)
            assert health == {"status": "ok"}

            # 1. A new session can complete a normal Bub turn.
            first = await _json(
                await client.post(
                    f"{session_url}/messages",
                    json={"content": "Reply with exactly E2E-SESSION-READY.", "stream": False},
                ),
                200,
            )
            assert first["session_id"] == session_id
            assert str(first.get("content", "")).strip()

            # 2. Upload both fixtures and verify the server-owned copies on disk.
            form = aiohttp.FormData()
            form.add_field(
                "file",
                DOCX_FIXTURE.read_bytes(),
                filename=DOCX_FIXTURE.name,
                content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            form.add_field(
                "file",
                XLSX_FIXTURE.read_bytes(),
                filename=XLSX_FIXTURE.name,
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            upload = await _json(await client.post(f"{session_url}/files", data=form), 201)
            assert upload["session_id"] == session_id
            assert [item["filename"] for item in upload["files"]] == [
                DOCX_FIXTURE.name,
                XLSX_FIXTURE.name,
            ]

            for source, stored in zip((DOCX_FIXTURE, XLSX_FIXTURE), upload["files"], strict=True):
                destination = workspace / stored["path"]
                assert destination.is_file()
                assert destination.read_bytes() == source.read_bytes()

            # 3. The same Bub session can discover the files from its workspace.
            listing = await _json(
                await client.post(
                    f"{session_url}/messages",
                    json={
                        "content": (
                            "List the filenames in your current workspace recursively. "
                            "Do not open, read, or analyze file contents. "
                            "Return only filenames, one per line."
                        ),
                        "stream": False,
                    },
                ),
                200,
            )
            answer = str(listing.get("content", ""))
            assert DOCX_FIXTURE.name in answer
            assert XLSX_FIXTURE.name in answer

            # 4. Deleting the session resets Bub state and removes its workspace.
            deletion = await _json(await client.delete(session_url), 200)
            assert deletion == {"session_id": session_id, "deleted": True}
            assert not workspace.exists()
            deleted = True
        finally:
            if not deleted:
                # Best-effort server-side cleanup without bypassing the API under test.
                with contextlib.suppress(aiohttp.ClientError, TimeoutError):
                    await client.delete(session_url)
