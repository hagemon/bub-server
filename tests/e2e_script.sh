#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd -- "${script_dir}/.." && pwd)"

export RUN_HTTP_SERVER_E2E=1
export HTTP_SERVER_E2E_BASE_URL="${HTTP_SERVER_E2E_BASE_URL:-http://127.0.0.1:8080}"
export HTTP_SERVER_WORKSPACE_ROOT="${HTTP_SERVER_WORKSPACE_ROOT:-~/.bub/http-server-workspace}"

cd "${project_root}"
uv run pytest tests/test_e2e.py -v "$@"
