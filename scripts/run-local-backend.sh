#!/bin/sh
set -eu
# macOS LaunchAgents do not inherit the interactive shell's Homebrew paths.
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
cd "$(dirname "$0")/.."
set -a
. ./.env.local-deploy
set +a
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
