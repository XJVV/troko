#!/usr/bin/env bash
set -u
cd "$(dirname "$0")/.."
status=0
for pkg in troko-agent mcp-vitaos mcp-pc-control; do
  echo "== $pkg =="
  (cd "$pkg" && .venv/bin/pytest -q) || status=1
done
exit $status
