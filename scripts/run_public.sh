#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$ROOT/data/public-live"
mkdir -p "$RUNTIME_DIR"

# Stop any prior instance started by this script
if [[ -f "$RUNTIME_DIR/pids" ]]; then
  while read -r pid; do
    [[ -n "$pid" ]] && kill "$pid" 2>/dev/null || true
  done < "$RUNTIME_DIR/pids"
  rm -f "$RUNTIME_DIR/pids"
  sleep 1
fi

PORT="${INTERCOMPUTE_PORT:-8090}"
DB_PATH="${INTERCOMPUTE_DB:-$ROOT/data/live-demo.sqlite}"
RENTERS="${INTERCOMPUTE_RENTERS:-{\"student\":\"demo-pass-1\",\"alice\":\"demo-pass-2\"}}"
WORKERS="${INTERCOMPUTE_WORKERS:-{\"laptop-a\":\"tok-a-12345\",\"laptop-b\":\"tok-b-67890\"}}"
BLENDER_BIN="${INTERCOMPUTE_BLENDER:-$ROOT/data/tools/blender-4.5.3-linux-x64/blender}"
CLOUDFLARED_BIN="${CLOUDFLARED_BIN:-$ROOT/data/lan-demo/cloudflared}"

if [[ ! -x "$CLOUDFLARED_BIN" ]]; then
  CLOUDFLARED_BIN="$(command -v cloudflared)"
fi

cd "$ROOT"

setsid -f env \
  INTERCOMPUTE_DB="$DB_PATH" \
  INTERCOMPUTE_RENTERS="$RENTERS" \
  INTERCOMPUTE_WORKERS="$WORKERS" \
  INTERCOMPUTE_REQUIRE_ATTESTATION=1 \
  INTERCOMPUTE_BIND=127.0.0.1 \
  INTERCOMPUTE_PORT="$PORT" \
  "$ROOT/.venv/bin/python" "$ROOT/server.py" \
  >"$RUNTIME_DIR/coordinator.log" 2>&1 < /dev/null
COORD_PID=$(pgrep -n -f "$ROOT/server.py" || true)

: >"$RUNTIME_DIR/tunnel.log"
setsid -f "$CLOUDFLARED_BIN" tunnel --no-autoupdate --protocol http2 --url "http://127.0.0.1:$PORT" \
  >"$RUNTIME_DIR/tunnel.log" 2>&1 < /dev/null
TUNNEL_PID=$(pgrep -n -f "url http://127.0.0.1:$PORT" || true)

PUBLIC_URL=""
REGISTERED=""
for _ in $(seq 1 30); do
  PUBLIC_URL="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$RUNTIME_DIR/tunnel.log" | head -n1 || true)"
  REGISTERED="$(grep -F 'Registered tunnel connection' "$RUNTIME_DIR/tunnel.log" | head -n1 || true)"
  if [[ -n "$PUBLIC_URL" && -n "$REGISTERED" ]]; then
    break
  fi
  sleep 1
done

if [[ -z "$PUBLIC_URL" ]]; then
  echo "Failed to obtain trycloudflare.com URL. Check $RUNTIME_DIR/tunnel.log" >&2
  exit 1
fi

# Wait before querying system DNS so the local/campus resolver does not cache an early NXDOMAIN.
sleep 10
curl -fsS --doh-url https://1.1.1.1/dns-query --retry 8 --retry-delay 2 --retry-all-errors "$PUBLIC_URL/api/health" >/dev/null || true
curl -fsS --retry 10 --retry-delay 3 --retry-all-errors "$PUBLIC_URL/api/health" >/dev/null

WORKER_ARGS=(--native --url "$PUBLIC_URL")
if [[ -x "$BLENDER_BIN" ]]; then
  WORKER_ARGS+=(--blender "$BLENDER_BIN")
fi

setsid -f env INTERCOMPUTE_WORKER_TOKEN="tok-a-12345" \
  "$ROOT/.venv/bin/python" "$ROOT/worker.py" "${WORKER_ARGS[@]}" \
  >"$RUNTIME_DIR/worker.log" 2>&1 < /dev/null
WORKER_PID=$(pgrep -n -f "$ROOT/worker.py" || true)

setsid -f "$ROOT/.venv/bin/python" "$ROOT/provider.py" \
  >"$RUNTIME_DIR/provider.log" 2>&1 < /dev/null
PROVIDER_PID=$(pgrep -n -f "$ROOT/provider.py" || true)

printf "%s\n%s\n%s\n%s\n" "$COORD_PID" "$TUNNEL_PID" "$WORKER_PID" "$PROVIDER_PID" > "$RUNTIME_DIR/pids"

PROVIDER_URL=""
for _ in $(seq 1 15); do
  PROVIDER_URL="$(grep -oE 'http://127\.0\.0\.1:[0-9]+/#[^"[:space:]]+' "$RUNTIME_DIR/provider.log" | head -n1 || true)"
  if [[ -n "$PROVIDER_URL" ]]; then
    break
  fi
  sleep 0.5
done

sleep 2
HEALTH="$(curl -fsS "$PUBLIC_URL/api/health")"

echo "PUBLIC_URL=$PUBLIC_URL"
echo "PROVIDER_URL=$PROVIDER_URL"
echo "HEALTH=$HEALTH"
