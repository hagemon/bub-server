"""Black-box lifecycle test for an already-running bub-http-server.

Run through the helper script so it is not part of the unit-test suite:

    ./tests/e2e_script.sh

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

from bub_http_server.scope import USER_ID_HEADER, HttpSessionScope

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


def _headers(user_id: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    api_key = os.getenv("HTTP_SERVER_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if user_id:
        headers[USER_ID_HEADER] = user_id
    return headers


def _assert_fixture(path: Path) -> None:
    assert path.is_file(), f"Missing E2E fixture: {path}"
    assert path.stat().st_size > 0, f"Empty E2E fixture: {path}"


async def _json(response: aiohttp.ClientResponse, expected_status: int) -> dict[str, Any]:
    body = await response.text()
    assert response.status == expected_status, f"HTTP {response.status}: {body}"
    payload = await response.json(content_type=None)
    assert isinstance(payload, dict)
    return payload


async def _healthz(client: aiohttp.ClientSession) -> dict[str, Any]:
    url = f"{BASE_URL}/healthz"
    try:
        response = await client.get(url)
    except aiohttp.ClientError as exc:
        pytest.fail(
            f"Unable to reach {url}. Is bub-http-server running? "
            "Start it with 'uv run bub gateway --enable-channel http'. "
            f"Original error: {exc}",
            pytrace=False,
        )
    body = await response.text()
    if response.status != 200:
        pytest.fail(
            f"Health check failed with HTTP {response.status}: {body}. "
            "Is bub-http-server running and configured at HTTP_SERVER_E2E_BASE_URL?",
            pytrace=False,
        )
    payload = await response.json(content_type=None)
    if not isinstance(payload, dict):
        pytest.fail(f"Health check returned a non-object response: {body}", pytrace=False)
    return payload


@pytest.mark.asyncio
async def test_session_workspace_lifecycle() -> None:
    """Exercise conversation, upload, workspace discovery, and deletion."""

    _assert_fixture(DOCX_FIXTURE)
    _assert_fixture(XLSX_FIXTURE)

    session_id = f"e2e-{uuid.uuid4().hex}"
    session_url = f"{BASE_URL}/v1/sessions/{session_id}"
    alice_scope = HttpSessionScope.for_user("alice", session_id)
    bob_scope = HttpSessionScope.for_user("bob", session_id)
    alice_workspace = WORKSPACE_ROOT / alice_scope.user_key / session_id
    bob_workspace = WORKSPACE_ROOT / bob_scope.user_key / session_id
    deleted_users: set[str] = set()
    timeout = aiohttp.ClientTimeout(total=360)

    async with aiohttp.ClientSession(headers=_headers(), timeout=timeout) as client:
        try:
            health = await _healthz(client)
            assert health == {"status": "ok"}

            # 1. A new session can complete a normal Bub turn.
            first = await _json(
                await client.post(
                    f"{session_url}/messages",
                    json={"content": "Reply with exactly E2E-SESSION-READY.", "stream": False},
                    headers=_headers("alice"),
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
            upload = await _json(
                await client.post(f"{session_url}/files", data=form, headers=_headers("alice")),
                201,
            )
            assert upload["session_id"] == session_id
            assert [item["filename"] for item in upload["files"]] == [
                DOCX_FIXTURE.name,
                XLSX_FIXTURE.name,
            ]

            for source, stored in zip((DOCX_FIXTURE, XLSX_FIXTURE), upload["files"], strict=True):
                destination = alice_workspace / stored["path"]
                assert destination.is_file()
                assert destination.read_bytes() == source.read_bytes()

            # 3. Bob cannot see Alice's files in the same public session id.
            bob_file_access = await client.post(
                f"{session_url}/messages",
                json={
                    "content": "List the attached filenames.",
                    "file_ids": [item["file_id"] for item in upload["files"]],
                    "stream": False,
                },
                headers=_headers("bob"),
            )
            bob_file_access_body = await bob_file_access.text()
            assert bob_file_access.status == 404, bob_file_access_body

            bob_listing = await _json(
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
                    headers=_headers("bob"),
                ),
                200,
            )
            bob_answer = str(bob_listing.get("content", ""))
            assert DOCX_FIXTURE.name not in bob_answer
            assert XLSX_FIXTURE.name not in bob_answer
            assert list(bob_workspace.rglob(DOCX_FIXTURE.name)) == []
            assert list(bob_workspace.rglob(XLSX_FIXTURE.name)) == []

            # 4. Alice can discover both files in her own workspace.
            alice_listing = await _json(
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
                    headers=_headers("alice"),
                ),
                200,
            )
            alice_answer = str(alice_listing.get("content", ""))
            assert DOCX_FIXTURE.name in alice_answer
            assert XLSX_FIXTURE.name in alice_answer

            # 5. Deleting Alice's session leaves Bob's separate workspace intact.
            deletion = await _json(await client.delete(session_url, headers=_headers("alice")), 200)
            assert deletion == {"session_id": session_id, "deleted": True}
            assert not alice_workspace.exists()
            assert bob_workspace.exists()
            deleted_users.add("alice")
        finally:
            # Best-effort server-side cleanup without bypassing the API under test.
            for user_id in {"alice", "bob"} - deleted_users:
                with contextlib.suppress(aiohttp.ClientError, TimeoutError):
                    await client.delete(session_url, headers=_headers(user_id))


@pytest.mark.asyncio
async def test_generated_artifact_download_is_user_scoped() -> None:
    """Generate an output, download it as Alice, and deny Bob."""

    session_id = f"e2e-artifact-{uuid.uuid4().hex}"
    session_url = f"{BASE_URL}/v1/sessions/{session_id}"
    filename = "e2e-generated.txt"
    expected_content = f"E2E-ARTIFACT-{uuid.uuid4().hex}"
    timeout = aiohttp.ClientTimeout(total=360)

    async with aiohttp.ClientSession(headers=_headers(), timeout=timeout) as client:
        try:
            await _healthz(client)

            generated = await _json(
                await client.post(
                    f"{session_url}/messages",
                    json={
                        "content": (
                            f"Create the UTF-8 text file outputs/{filename}. "
                            f"Its entire content must be exactly: {expected_content}\n"
                            "You must create the file with a file-writing tool; do not merely describe it."
                        ),
                        "stream": False,
                    },
                    headers=_headers("alice"),
                ),
                200,
            )
            artifacts = generated.get("artifacts")
            assert isinstance(artifacts, list), generated
            artifact = next(
                (item for item in artifacts if isinstance(item, dict) and item.get("name") == filename),
                None,
            )
            assert artifact is not None, generated
            download_url = str(artifact["download_url"])
            assert download_url.startswith(f"/v1/sessions/{session_id}/artifacts/")

            alice_download = await client.get(f"{BASE_URL}{download_url}", headers=_headers("alice"))
            alice_body = await alice_download.read()
            assert alice_download.status == 200, alice_body.decode(errors="replace")
            assert alice_body.decode("utf-8").strip() == expected_content
            assert alice_download.headers["Content-Type"].startswith("text/plain")
            assert "attachment" in alice_download.headers["Content-Disposition"]

            bob_download = await client.get(f"{BASE_URL}{download_url}", headers=_headers("bob"))
            bob_body = await bob_download.text()
            assert bob_download.status == 404, bob_body
        finally:
            with contextlib.suppress(aiohttp.ClientError, TimeoutError):
                await client.delete(session_url, headers=_headers("alice"))
