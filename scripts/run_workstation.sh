#!/usr/bin/env bash
# Local-only React/Vite frontend with Python FastAPI research engine.
# No external deployment, broker orders, or Redis/Docker service.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
# Process-local fallback for legacy local-date code. No OS timezone change.
# Market logic must still use explicit Asia/Kolkata; source instants stay UTC.
export TZ=Asia/Kolkata
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

info() { printf '\n==> %s\n' "$*"; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Vite serves current source. Explicit setup/check and CI validate the build.
info "Preparing Python and React dependencies"
bash scripts/start.sh prepare
test -x .venv/bin/uvicorn || fail "FastAPI dependencies missing from .venv"
source "$ROOT/scripts/node_runtime.sh"
quantlab_activate_node_runtime "$ROOT" offline ||
  fail "Node/npm toolchain not available after preparation"

API_READY_TIMEOUT_SECONDS="${QUANTLAB_API_READY_TIMEOUT_SECONDS:-120}"
case "$API_READY_TIMEOUT_SECONDS" in
  ''|*[!0-9]*) fail "QUANTLAB_API_READY_TIMEOUT_SECONDS must be 10-600" ;;
esac
if [ "$API_READY_TIMEOUT_SECONDS" -lt 10 ] ||
   [ "$API_READY_TIMEOUT_SECONDS" -gt 600 ]; then
  fail "QUANTLAB_API_READY_TIMEOUT_SECONDS must be 10-600"
fi
# Avoid starting a second recorder or opening a stale server.
.venv/bin/python - <<'PY' || fail "Port 5173 or 8765 is occupied; stop the previous workstation first."
import socket
for port in (5173,8765):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        s.bind(("127.0.0.1",port))
PY

API_PID=""
UI_PID=""
cleanup() {
  trap - EXIT INT TERM
  for pid in "$UI_PID" "$API_PID"; do
    if [ -n "$pid" ]; then kill "$pid" 2>/dev/null || true; fi
  done
  for pid in "$UI_PID" "$API_PID"; do
    if [ -n "$pid" ]; then wait "$pid" 2>/dev/null || true; fi
  done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Both servers start in parallel; never wait for SQLite to serve the shell.
info "Starting React/Vite workspace at http://127.0.0.1:5173"
node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5173 --strictPort &
UI_PID=$!
info "Starting local Python research API in parallel"
# No raw HTTP access logs (local OAuth callbacks can contain secrets).
.venv/bin/uvicorn workstation_api.app:app --host 127.0.0.1 --port 8765 --no-access-log &
API_PID=$!
info "Open http://127.0.0.1:5173 (engine initialization continues independently)"
info "Press Ctrl+C to stop both local servers"
UI_DEADLINE=$((SECONDS+30))
while :; do
  kill -0 "$UI_PID" 2>/dev/null || fail "Vite exited; inspect frontend error above"
  kill -0 "$API_PID" 2>/dev/null || fail "Python API exited; inspect backend error above"
  if curl --fail --silent --max-time 3 http://127.0.0.1:5173/ >/dev/null; then break; fi
  if [ "$SECONDS" -ge "$UI_DEADLINE" ]; then fail "Vite did not start; inspect frontend error above"; fi
  sleep 1
done
if [ "${QUANTLAB_OPEN_BROWSER:-1}" = 1 ] &&
   [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && command -v xdg-open >/dev/null 2>&1; then
  xdg-open http://127.0.0.1:5173 >/dev/null 2>&1 &
fi

API_READY_DEADLINE=$((SECONDS + API_READY_TIMEOUT_SECONDS))
API_LAST_STATUS_AT=$SECONDS
warned=0
while :; do
  kill -0 "$API_PID" 2>/dev/null || fail "Python API exited during startup; check FastAPI logs"
  kill -0 "$UI_PID" 2>/dev/null || fail "Vite exited; check frontend logs"
  if curl --fail --silent --max-time 3 http://127.0.0.1:8765/api/ready >/dev/null; then break; fi
  if [ "$SECONDS" -ge "$API_READY_DEADLINE" ] && [ "$warned" = 0 ]; then
    info "Engine startup is unusually slow; browser remains open. Inspect FastAPI logs for details."
    warned=1
  fi
  if [ $((SECONDS-API_LAST_STATUS_AT)) -ge 15 ]; then
    info "Python API still starting; browser shows initialization status"
    API_LAST_STATUS_AT=$SECONDS
  fi
  sleep 1
done
info "Python API healthy; browser connects automatically"
# Keep both children supervised, even after readiness. Any exit stops the other.
wait -n "$UI_PID" "$API_PID" || fail "A workstation server exited; inspect logs above"
