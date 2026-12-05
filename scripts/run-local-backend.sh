#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
set -a
. ./.env.local-deploy
set +a
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
