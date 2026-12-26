#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec uv run --no-project --python '>=3.11' python -c '
import pathlib
import sys
source = pathlib.Path(sys.argv[1])
compile(source.read_bytes(), str(source), "exec")
print("Source compile check passed: " + source.name)
' "$ROOT/mwt-sessions.py"
