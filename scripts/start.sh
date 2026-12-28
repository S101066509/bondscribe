#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"
python3 scripts/configure.py
exec docker compose --env-file .dev/.env up --build -d "$@"
