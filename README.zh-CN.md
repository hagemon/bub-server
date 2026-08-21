# bub-http-server

[English](README.md)

`bub-http-server` 是一个最小化的 HTTP/SSE provider，为每个 session 运行拥有独立 Tape 和 workspace 的 Bub。

## 配置与启动

`~/.bub/config.yml`：

```yaml
http-server:
  enabled: true
  host: 127.0.0.1
  port: 8080
  api-key: change-me              # 可选；省略时不校验身份。
  request-timeout-seconds: 300
  workspace-root: ~/.bub/http-server-workspace
  max-upload-bytes: 33554432
  max-files-per-upload: 8
```

```bash
uv run bub gateway --enable-channel http
```

环境变量会覆盖 YAML 配置：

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

## 单用户 API

### 健康检查

```bash
curl http://127.0.0.1:8080/healthz
```

<details>
<summary>预期输出</summary>

```json
{"status":"ok"}
```

</details>

### 上传文件

```bash
curl -X POST http://127.0.0.1:8080/v1/sessions/{session_id}/files \
  -H 'Authorization: Bearer change-me' \
  -F 'file=@./notes.txt'
```

<details>
<summary>预期输出</summary>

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

### 发送消息

```bash
curl -X POST http://127.0.0.1:8080/v1/sessions/{session_id}/messages \
  -H 'Authorization: Bearer change-me' \
  -H 'Content-Type: application/json' \
  -d '{"content":"总结附件","file_ids":["file_0123456789abcdef0123456789abcdef"],"stream":false}'
```

<details>
<summary>预期输出</summary>

```json
{
  "session_id": "{session_id}",
  "content": "附件内容是……",
  "kind": "normal",
  "tool_calls": [],
  "tool_results": [],
  "usage": {"total_tokens": 120}
}
```

</details>

### 流式发送消息

```bash
curl -N -X POST http://127.0.0.1:8080/v1/sessions/{session_id}/messages \
  -H 'Authorization: Bearer change-me' \
  -H 'Content-Type: application/json' \
  -d '{"content":"你好","stream":true}'
```

<details>
<summary>预期输出</summary>

```text
data: {"type":"response.started","request_id":"...","session_id":"{session_id}"}

data: {"type":"response.output_text.delta","delta":"你好"}

data: {"type":"response.completed","request_id":"...","session_id":"{session_id}","content":"你好……","kind":"normal","tool_calls":[],"tool_results":[],"usage":{"total_tokens":20},"ok":true}

data: [DONE]
```

</details>

### 删除 session

```bash
curl -X DELETE http://127.0.0.1:8080/v1/sessions/{session_id} \
  -H 'Authorization: Bearer change-me'
```

<details>
<summary>预期输出</summary>

```json
{"session_id":"{session_id}","deleted":true}
```

</details>

## 测试

单元测试不需要启动服务：

```bash
uv run pytest tests/test_http_server.py
```

E2E 测试要求服务已经启动，并且测试进程与服务共享文件系统。测试流程为：

1. 向新 session 发送消息并检查响应。
2. 上传 DOCX 和 XLSX fixture，检查它们已复制到该 session 的 workspace。
3. 继续该 session，让 Bub 在不读取文件内容的情况下列出文件名，并检查回答包含两个文件。
4. 删除 session，并检查对应 workspace 已被删除。

```bash
RUN_HTTP_SERVER_E2E=1 \
HTTP_SERVER_E2E_BASE_URL=http://127.0.0.1:8080 \
HTTP_SERVER_API_KEY=change-me \
HTTP_SERVER_WORKSPACE_ROOT=~/.bub/http-server-workspace \
uv run pytest tests/test_e2e.py -v
```

服务未启用鉴权时可以省略 `HTTP_SERVER_API_KEY`。`HTTP_SERVER_WORKSPACE_ROOT` 必须与运行中的服务保持一致。
