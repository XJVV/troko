#!/usr/bin/env bash
set -u
cd "$(dirname "$0")/.."
status=0
for pkg in troko-agent mcp-vitaos mcp-pc-control mcp-browser mcp-integrations; do
  echo "== $pkg =="
  if [[ ! -x "$pkg/.venv/bin/pytest" ]]; then
    echo "ERROR: falta $pkg/.venv/bin/pytest. Instala las dependencias de desarrollo del paquete antes de ejecutar la suite."
    echo "  (cd $pkg && python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]')"
    if [[ "$pkg" == "mcp-browser" ]]; then
      echo "  Después instala Chromium: $pkg/.venv/bin/playwright install chromium"
    fi
    status=1
    continue
  fi
  (cd "$pkg" && .venv/bin/pytest -q) || status=1
done
exit "$status"
