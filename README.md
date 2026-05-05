# bub-server

`bub-server` is a Bub plugin for multi-user access via HTTP API.

## Install

For a local checkout:

```bash
uv run pip install -e /path/to/bub-server
```

Run this in the same Python environment where `bub` is installed.

From GitHub:

```bash
bub install hagemon/bub-server
```

## Run

If Bub and the plugin are installed in the active environment:

```bash
bub gateway --enable-channel server
```

If you want to choose the port explicitly for one run:

```bash
BUB_SERVER_PORT=9000 bub gateway --enable-channel server
```

If you also want to choose the session workspace root explicitly for one run:

```bash
BUB_SERVER_PORT=9000 \
BUB_SERVER_WORKSPACE_ROOT=/data/bub/workspaces \
bub gateway --enable-channel server
```

If you use Bub's managed plugin project directly:

```bash
uv run --project ~/.bub/bub-project bub gateway --enable-channel server
```

With an explicit port:

```bash
BUB_SERVER_PORT=9000 uv run --project ~/.bub/bub-project bub gateway --enable-channel server
```

Here `~/.bub/bub-project` is Bub's managed plugin project.
When you run `bub install ...`, Bub stores plugin dependencies in that uv project.
Using `uv run --project ~/.bub/bub-project ...` is the most explicit way to run Bub with exactly that managed plugin environment.

`bub gateway` does not currently provide a dedicated `--port` option for `bub-server`.
Use `BUB_SERVER_PORT=...` for an explicit one-off run, or set `server.port` in config for a persistent default.

`bub --workspace ... gateway` controls Bub's own runtime workspace.
It does not replace `bub-server`'s per-user session workspace root.
For HTTP sessions, use `BUB_SERVER_WORKSPACE_ROOT` or `server.workspace_root`.

`tenant_id` is optional on requests. When provided, it must be equal to `user_id`.

## Configuration

By default the server listens on `127.0.0.1:8080`.
By default session workspaces are stored under `~/.bub/server/workspaces/<user_id>/<session_id>`.

You can change the port in config:

```yaml
server:
  host: 127.0.0.1
  port: 9000
  request_timeout_seconds: 300
  workspace_root: /data/bub/workspaces
```

Or with environment variables:

```bash
export BUB_SERVER_HOST=127.0.0.1
export BUB_SERVER_PORT=9000
export BUB_SERVER_WORKSPACE_ROOT=/data/bub/workspaces
bub gateway --enable-channel server
```

The default port is still `8080` if you do not set one.
The default workspace root is still `~/.bub/server/workspaces` if you do not set one.

## API

### Health Check

```bash
curl http://127.0.0.1:9000/healthz
```

### Create A Session

```bash
curl -X POST http://127.0.0.1:9000/v1/sessions \
  -H 'Content-Type: application/json' \
  -d '{
    "user_id": "demo-user",
    "session_id": "demo-session"
  }'
```

### Send A Message

If the session does not exist yet, `bub-server` creates it automatically.
By default this endpoint streams SSE.
Set `"stream": false` if you want a single JSON response instead.

```bash
curl -X POST http://127.0.0.1:9000/v1/sessions/demo-session/messages \
  -H 'Content-Type: application/json' \
  -d '{
    "user_id": "demo-user",
    "content": "Explain this repository in one paragraph.",
    "stream": false
  }'
```

### Stream A Message

This is the default behavior.
Use `curl -N` so the terminal does not buffer SSE output.

```bash
curl -N -X POST http://127.0.0.1:9000/v1/sessions/demo-session/messages \
  -H 'Accept: text/event-stream' \
  -H 'Content-Type: application/json' \
  -d '{
    "user_id": "demo-user",
    "content": "Explain this repository in one paragraph."
  }'
```

Typical frames look like:

```text
data: {"type":"response.started","session_id":"demo-session","session_created":false}

data: {"type":"response.output_text.delta","delta":"Hello"}

data: {"type":"response.tool_call","index":0,"call":{...}}

data: {"type":"response.tool_result","index":0,"result":{...}}

data: {"type":"response.completed","content":"Hello","kind":"normal","ok":true}

data: [DONE]
```

### Upload A File

This endpoint also auto-creates the session if needed.

```bash
curl -X POST http://127.0.0.1:9000/v1/sessions/demo-session/files \
  -F user_id=demo-user \
  -F file=@/path/to/image.png
```

### Send A Message With Uploaded Files

```bash
curl -X POST http://127.0.0.1:9000/v1/sessions/demo-session/messages \
  -H 'Content-Type: application/json' \
  -d '{
    "user_id": "demo-user",
    "content": "Describe the uploaded file.",
    "file_ids": ["<file-id-from-upload-response>"]
  }'
```

### Delete A Session

```bash
curl -X DELETE 'http://127.0.0.1:9000/v1/sessions/demo-session?user_id=demo-user'
```

## Session Behavior

- `POST /v1/sessions/{session_id}/messages` auto-creates the session if it does not exist yet.
- The current workspace path is derived from `workspace_root`, `user_id`, and `session_id`.
- The default layout is `<workspace_root>/<user_id>/<session_id>`.
- `POST /v1/sessions/{session_id}/messages` streams SSE by default.
- Set `stream=false` to get a single JSON response with `content`, `tool_calls`, `tool_results`, and `usage`.
- `DELETE /v1/sessions/{session_id}` deletes the stored session metadata and workspace.
- There is currently no separate API for interrupting an in-flight request.

## Current File Support

- Plain text messages work out of the box.
- Images fall back to Bub's built-in multimodal behavior.
- Text-like files such as `.txt`, `.md`, `.json`, `.csv`, and `text/*` are inlined locally.
- Additional adapter-based file handling is planned for a later version.
