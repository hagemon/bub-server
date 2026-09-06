# bub-http-server

[English](README.md)

一个通过 HTTP/SSE 运行 Bub 并隔离用户 session 的最小化 provider。

## 功能

- 基于 Bub 原生 session 和 Tape 模型提供同步与流式消息接口。
- 为每个用户、每个 session 提供独立 workspace，并保证同一 session 内串行执行。
- 提供 session 范围内的文件上传与下载。
- 将 workspace 的 `outputs/` 目录作为可下载生成文件的来源。
- 删除 session 时一并清理 workspace、上传文件、artifact 和 Tape。
- 支持可选的管理员 API key 鉴权。

## 安装

文件处理默认保持本地实现。可选后端通过 Python 的 `bub_http_server.file_backends` entry point 提供工厂 `factory(framework)`；未启用时返回 `None`。HTTP 不导入具体存储插件，也不需要改 Bub core。后端负责准备 workspace、保存/恢复指定文件以及删除 session 数据；只有一个后端可以同时启用。

启用新版 OpenDAL 后，同样的 HTTP URL 会从配置的数据源读取文件，上传与交付文件保存成功后才返回成功。删除会话同时删除远端文件并清理本地缓存。不启用时仍使用现有 workspace/artifact 目录。接口定义见 `src/bub_http_server/file_backend.py`。

```bash
uv pip install "git+https://github.com/hagemon/bub-http-server.git"
```

## 配置

`~/.bub/config.yml`：

```yaml
http-server:
  enabled: true
  host: 127.0.0.1
  port: 8080
  api-key: change-me              # 可选；省略时不校验身份。
  default-user-id: default        # 未传 X-Bub-User-ID 时使用。
  request-timeout-seconds: 300
  workspace-root: ~/.bub/http-server-workspace
  artifact-root: ~/.bub/http-server-artifacts
  max-upload-bytes: 33554432
  max-files-per-upload: 8
  max-artifact-bytes: 67108864
  max-artifacts-per-response: 20
```

环境变量会覆盖 YAML 配置：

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

## 使用

启用 `http` channel 启动 Bub：

```bash
uv run bub gateway --enable-channel http
```

通过 `X-Bub-User-ID` 传递用户命名空间；没有该 Header 时使用 `default-user-id`。该 Header 用于隔离 session、Tape、workspace、上传文件和 artifact；`api-key` 仍然是服务唯一的管理员 key。

## API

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
  -H 'X-Bub-User-ID: {user_id}' \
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

上传文件可通过 session 范围内的文件 ID 下载：

```bash
curl http://127.0.0.1:8080/v1/sessions/{session_id}/files/{file_id}/download \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}' \
  --output ./file
```

### 发送消息

```bash
curl -X POST http://127.0.0.1:8080/v1/sessions/{session_id}/messages \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}' \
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
  "usage": {"total_tokens": 120},
  "artifacts": []
}
```

</details>

### 流式发送消息

```bash
curl -N -X POST http://127.0.0.1:8080/v1/sessions/{session_id}/messages \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}' \
  -H 'Content-Type: application/json' \
  -d '{"content":"你好","stream":true}'
```

<details>
<summary>预期输出</summary>

```text
data: {"type":"response.started","request_id":"...","session_id":"{session_id}"}

data: {"type":"response.output_text.delta","delta":"你好"}

data: {"type":"response.completed","request_id":"...","session_id":"{session_id}","content":"你好……","kind":"normal","tool_calls":[],"tool_results":[],"usage":{"total_tokens":20},"artifacts":[],"ok":true}

data: [DONE]
```

</details>

需要交付给用户的生成文件应保存到 `outputs/` 目录。请求完成后，新增或修改的文件会作为 `artifacts` 返回；源文件继续保留在 session workspace 中，可供后续对话使用。

### 下载生成文件

```bash
curl http://127.0.0.1:8080/v1/sessions/{session_id}/artifacts/{artifact_id}/download \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}' \
  --output ./artifact
```

### 删除 session

```bash
curl -X DELETE http://127.0.0.1:8080/v1/sessions/{session_id} \
  -H 'Authorization: Bearer change-me' \
  -H 'X-Bub-User-ID: {user_id}'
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

E2E 测试要求服务已经启动，并且测试进程与服务共享文件系统，覆盖以下流程：

1. 以 Alice 身份向新 session 发送消息并检查响应。
2. 以 Alice 身份上传 DOCX 和 XLSX fixture，并检查它们已复制到她的 workspace。
3. 在相同公开 session ID 下检查 Bob 无法看到 Alice 的文件。
4. 检查 Alice 可以从自己的 workspace 列出两个文件名。
5. 删除 Alice 的 session，并检查只有她的 workspace 被删除。
6. 在独立 session 中让 Alice 生成文本 artifact，下载并校验内容。
7. 检查 Bob 无法下载 Alice 生成的 artifact。

```bash
HTTP_SERVER_E2E_BASE_URL=http://127.0.0.1:8080 \
HTTP_SERVER_API_KEY=change-me \
HTTP_SERVER_WORKSPACE_ROOT=~/.bub/http-server-workspace \
./tests/e2e_script.sh
```

所有变量均可省略。服务未启用鉴权时可以省略 `HTTP_SERVER_API_KEY`；`HTTP_SERVER_WORKSPACE_ROOT` 必须与运行中的服务一致。额外参数会继续传给 pytest。
