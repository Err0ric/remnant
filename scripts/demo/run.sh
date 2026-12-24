#!/bin/bash
# The demo install: synthetic logs for a fictional company, loaded into a throwaway server
# on http://127.0.0.1:8090 (loopback). `make demo` runs this. The loader makes the demo's
# administrator through the one-time setup link; sign in as "admin" with the password in
# data/demo/state/dev-account.json (generated on every run).
#
#   bash scripts/demo/run.sh            generate, start, load, keep serving (Ctrl+C stops)
#   DEMO_DETACH=1 bash scripts/demo/run.sh   leave the server running and return
#
# Everything lives in data/demo/ (gitignored) and is replaced on every run. Needs uv, and
# the frontend built once (cd frontend && pnpm install && pnpm build) for the web UI.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
DEMO="$ROOT/data/demo"
PORT=${DEMO_PORT:-8090}
URL="http://127.0.0.1:$PORT"

if curl -fsS "$URL/api/auth/state" >/dev/null 2>&1; then
  echo "something already answers on $URL; stop it or set DEMO_PORT" >&2
  exit 1
fi
rm -rf "$DEMO"
mkdir -p "$DEMO/state"
python3 "$ROOT/scripts/demo/generate.py" "$DEMO/logs"
[ -d "$ROOT/frontend/dist" ] || echo "note: frontend/dist is missing, so only the API is served" >&2

cd "$ROOT/backend"
export APP__SERVER__HOST=127.0.0.1 APP__SERVER__PORT=$PORT \
  APP__SERVER__STATIC_DIR="$ROOT/frontend/dist" \
  APP__PATHS__DATA_DIR="$DEMO/state" APP__PATHS__ALLOWED_ROOTS="$DEMO/logs" \
  APP__ENRICHMENT__PLACE_DOCUMENTATION_RANGES=true
# As app-server, with a stand-in Microsoft 365 for the Copilot conversations (m365_fake.py).
uv run python "$ROOT/scripts/demo/m365_fake.py" "$DEMO/logs/m365_connector/copilot.jsonl" >"$DEMO/server.log" 2>&1 &
SERVER=$!
echo "$SERVER" >"$DEMO/server.pid"
if ! uv run python "$ROOT/scripts/demo/load.py" --url "$URL" --logs "$DEMO/logs" --m365-connector; then
  kill "$SERVER" 2>/dev/null || true
  echo "load failed; server log: $DEMO/server.log" >&2
  exit 1
fi
python3 "$ROOT/scripts/demo/report.py" "$DEMO/state" >/dev/null  # a stored Monthly report
echo "demo ready: $URL  (server log: $DEMO/server.log)"
echo "sign in as admin; the password for this run is in $DEMO/state/dev-account.json"
if [ "${DEMO_DETACH:-0}" = 1 ]; then
  exit 0
fi
trap 'kill "$SERVER" 2>/dev/null || true' INT TERM EXIT
wait "$SERVER"
