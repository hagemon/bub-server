# bub-http-server

[中文](README.zh-CN.md)

`bub-http-server` is a minimal HTTP/SSE provider that runs Bub with an isolated Tape and workspace for each session.

## Configuration and startup

`~/.bub/config.yml`:

```yaml
http-server:
  enabled: true
  host: 127.0.0.1
  port: 8080
  api-key: change-me              # Optional; authentication is disabled when omitted.
  request-timeout-seconds: 300
  workspace-root: ~/.bub/http-server-workspace
  max-upload-bytes: 33554432
  max-files-per-upload: 8
```

```bash
uv run bub gateway --enable-channel http
```

Environment variables override the YAML values:

```bash
HTTP_SERVER_ENABLED=true \
HTTP_SERVER_HOST=127.0.0.1 \
HTTP_SERVER_PORT=8080 \
HTTP_SERVER_API_KEY=change-me \
HTTP_SERVER_REQUEST_TIMEOUT_SECONDS=300 \
HTTP_SERVER_WORKSPACE_ROOT=~/.bub/http-server-workspace \
HTTP_SERVER_MAX_UPLOAD_BYTES=33554432 \
HTTP_SERVER_MAX_FILES_PER_UPLOAD=8 \
uv run bub gateway --enable-channel http
```

## Single-user API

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

### Send a message

```bash
curl -X POST http://127.0.0.1:8080/v1/sessions/{session_id}/messages \
  -H 'Authorization: Bearer change-me' \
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
  "usage": {"total_tokens": 120}
}
```

</details>

### Stream a message

```bash
curl -N -X POST http://127.0.0.1:8080/v1/sessions/{session_id}/messages \
  -H 'Authorization: Bearer change-me' \
  -H 'Content-Type: application/json' \
  -d '{"content":"Hello","stream":true}'
```

<details>
<summary>Expected response</summary>

```text
data: {"type":"response.started","request_id":"...","session_id":"{session_id}"}

data: {"type":"response.output_text.delta","delta":"Hello"}

data: {"type":"response.completed","request_id":"...","session_id":"{session_id}","content":"Hello ...","kind":"normal","tool_calls":[],"tool_results":[],"usage":{"total_tokens":20},"ok":true}

data: [DONE]
```

</details>

### Delete a session

```bash
curl -X DELETE http://127.0.0.1:8080/v1/sessions/{session_id} \
  -H 'Authorization: Bearer change-me'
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

The E2E test requires an already-running server on the same filesystem. It:

1. Sends a message to a new session and checks the response.
2. Uploads the DOCX and XLSX fixtures and verifies their copies in the session workspace.
3. Continues the session and checks that Bub can list both filenames without reading their contents.
4. Deletes the session and verifies that its workspace is removed.

```bash
RUN_HTTP_SERVER_E2E=1 \
HTTP_SERVER_E2E_BASE_URL=http://127.0.0.1:8080 \
HTTP_SERVER_API_KEY=change-me \
HTTP_SERVER_WORKSPACE_ROOT=~/.bub/http-server-workspace \
uv run pytest tests/test_e2e.py -v
```

Omit `HTTP_SERVER_API_KEY` when authentication is disabled. `HTTP_SERVER_WORKSPACE_ROOT` must match the root used by the running server.
