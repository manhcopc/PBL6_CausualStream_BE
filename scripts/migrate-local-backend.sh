#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
set -a
. ./.env.local-deploy
set +a
exec .venv/bin/python -m alembic upgrade head
