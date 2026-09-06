# bub-http-server

[中文](README.zh-CN.md)

A minimal HTTP/SSE provider for running Bub with isolated user sessions.

## What It Provides

- Synchronous and streaming message APIs backed by Bub's native session and Tape model.
- Per-user, per-session workspaces with serialized execution inside each session.
- Session-scoped file uploads and downloads.
- Downloadable artifacts generated under the workspace's `outputs/` directory.
- Session deletion with workspace, upload, artifact, and Tape cleanup.
- Optional administrator API-key authentication.

## Installation

File handling defaults to existing local repositories. Optional backends are discovered through the `bub_http_server.file_backends` Python entry point (`factory(framework)`, returning `None` when disabled). HTTP does not import backend packages or change Bub core. Only one backend can be enabled. See `src/bub_http_server/file_backend.py` for the protocol.

With the OpenDAL backend enabled, the same HTTP download URLs read the configured data source. Uploads and immutable deliveries persist before success; session deletion removes remote files and local cache. Without it, existing local workspace/artifact behavior remains.

```bash
uv pip install "git+https://github.com/hagemon/bub-http-server.git"
```

## Configuration

`~/.bub/config.yml`:

```yaml
http-server:
  enabled: true
  host: 127.0.0.1
  port: 8080
  api-key: change-me              # Optional; authentication is disabled when omitted.
  default-user-id: default        # Used when X-Bub-User-ID is omitted.
  request-timeout-seconds: 300
  workspace-root: ~/.bub/http-server-workspace
  artifact-root: ~/.bub/http-server-artifacts
  max-upload-bytes: 33554432
  max-files-per-upload: 8
  max-artifact-bytes: 67108864
  max-artifacts-per-response: 20
```

Environment variables override the YAML values:

```bash
HTTP_SERVER_ENABLED=true \
HTTP_SERVER_HOST=127.0.0.1 \
HTTP_SERVER_PORT=8080 \
HTTP_SERVER_API_KEY=change-me \
HTTP_SERVER_DEFAULT_USER_ID=default \
HTTP_SERVER_REQUEST_TIMEOUT_SECONDS=300 \
HTTP_SERVER_WORKSPACE_ROOT=~/.bub/http-server-workspace \
HTTP_SERVER_ARTIFACT_ROOT=~/.bub/http-server-artifacts \
HTTP_SERVER_MAX_UPLOAD_BYTES=33554432 \
HTTP_SERVER_MAX_FILES_PER_UPLOAD=8 \
HTTP_SERVER_MAX_ARTIFACT_BYTES=67108864 \
HTTP_SERVER_MAX_ARTIFACTS_PER_RESPONSE=20 \
uv run bub gateway --enable-channel http
```

## Usage

Start Bub with the `http` channel enabled:

```bash
uv run bub gateway --enable-channel http
```

Pass the user namespace in `X-Bub-User-ID`. Requests without this header use `default-user-id`. This header isolates sessions, Tapes, workspaces, uploads, and artifacts; `api-key` remains a single administrator key for the server.

## API

### Health

```bash
curl http://127.0.0.1:8080/healthz
```

<details>
<summary>Expected response</summary>

```json
{"status":"ok"}
```

</details>

### Upload files

```bash
curl -X POST http://127.0.0.1:8080/v1/sessions/{session_id}/files \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}' \
  -F 'file=@./notes.txt'
```

<details>
<summary>Expected response</summary>

```json
{
  "session_id": "{session_id}",
  "files": [
    {
      "file_id": "file_0123456789abcdef0123456789abcdef",
      "filename": "notes.txt",
      "mime_type": "text/plain",
      "size": 42,
      "path": "attachments/file_0123456789abcdef0123456789abcdef/notes.txt"
    }
  ]
}
```

</details>

An uploaded file can be downloaded by its session-scoped file ID:

```bash
curl http://127.0.0.1:8080/v1/sessions/{session_id}/files/{file_id}/download \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}' \
  --output ./file
```

### Send a message

```bash
curl -X POST http://127.0.0.1:8080/v1/sessions/{session_id}/messages \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}' \
  -H 'Content-Type: application/json' \
  -d '{"content":"Summarize the attachment","file_ids":["file_0123456789abcdef0123456789abcdef"],"stream":false}'
```

<details>
<summary>Expected response</summary>

```json
{
  "session_id": "{session_id}",
  "content": "The attachment contains ...",
  "kind": "normal",
  "tool_calls": [],
  "tool_results": [],
  "usage": {"total_tokens": 120},
  "artifacts": []
}
```

</details>

### Stream a message

```bash
curl -N -X POST http://127.0.0.1:8080/v1/sessions/{session_id}/messages \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}' \
  -H 'Content-Type: application/json' \
  -d '{"content":"Hello","stream":true}'
```

<details>
<summary>Expected response</summary>

```text
data: {"type":"response.started","request_id":"...","session_id":"{session_id}"}

data: {"type":"response.output_text.delta","delta":"Hello"}

data: {"type":"response.completed","request_id":"...","session_id":"{session_id}","content":"Hello ...","kind":"normal","tool_calls":[],"tool_results":[],"usage":{"total_tokens":20},"artifacts":[],"ok":true}

data: [DONE]
```

</details>

Generated files intended for the user should be saved under `outputs/`. New or changed files are returned as `artifacts`; their source files remain in the session workspace for later turns.

### Download a generated file

```bash
curl http://127.0.0.1:8080/v1/sessions/{session_id}/artifacts/{artifact_id}/download \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}' \
  --output ./artifact
```

### Delete a session

```bash
curl -X DELETE http://127.0.0.1:8080/v1/sessions/{session_id} \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}'
```

<details>
<summary>Expected response</summary>

```json
{"session_id":"{session_id}","deleted":true}
```

</details>

## Testing

Run the unit tests without starting the server:

```bash
uv run pytest tests/test_http_server.py
```

The E2E test requires an already-running server on the same filesystem and covers:

1. Sends a message as Alice and checks the response.
2. Uploads the DOCX and XLSX fixtures as Alice and verifies their copies in her workspace.
3. Checks that Bob cannot see Alice's files under the same public session ID.
4. Checks that Alice can list both filenames from her workspace.
5. Deletes Alice's session and verifies that only her workspace is removed.
6. Asks Alice to generate a text artifact in a separate session, then downloads and validates it.
7. Verifies that Bob cannot download Alice's generated artifact.

```bash
HTTP_SERVER_E2E_BASE_URL=http://127.0.0.1:8080 \
HTTP_SERVER_API_KEY=change-me \
HTTP_SERVER_WORKSPACE_ROOT=~/.bub/http-server-workspace \
./tests/e2e_script.sh
```

All variables are optional. Omit `HTTP_SERVER_API_KEY` when authentication is disabled. `HTTP_SERVER_WORKSPACE_ROOT` must match the running server. Extra arguments are forwarded to pytest.
