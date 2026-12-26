#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec uv run --script "$ROOT/mwt-sessions.py" "$@"
