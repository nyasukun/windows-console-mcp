#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")"
uv_exec=$(command -v uv || true)
exec "${uv_exec:-$HOME/.local/bin/uv}" run --locked --project ../mcp python setup.py "$@"
