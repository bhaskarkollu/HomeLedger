#!/usr/bin/env sh
# macOS / Linux wrapper. Usage: ./scripts/setup.sh [--prod|--reset-demo|--status|--down]
set -eu
cd "$(dirname "$0")/.."
exec python3 scripts/setup.py "$@"
