#!/usr/bin/env bash
# Run the simulated stack without Docker or Prometheus (no root needed).
#   ./run_local.sh start | stop | status
# API_HOST=0.0.0.0 exposes the dashboard to the network; default is localhost only.
set -euo pipefail
cd "$(dirname "$0")"
API_HOST=${API_HOST:-127.0.0.1}
API_PORT=${API_PORT:-8080}
COLLECTOR_PORT=${COLLECTOR_PORT:-9105}
PY=.venv/bin/python
mkdir -p logs run

start() {
  if [ ! -x "$PY" ]; then
    python3 -m venv .venv
    "$PY" -m pip install -q --upgrade pip
    "$PY" -m pip install -q -e ".[dev]"
  fi
  export IOTRACE_COLLECTOR_URL="http://127.0.0.1:${COLLECTOR_PORT}/metrics"
  setsid nohup "$PY" -m iotrace.collector --simulate --host 127.0.0.1 --port "$COLLECTOR_PORT" \
    > logs/collector.log 2>&1 < /dev/null &
  echo $! > run/collector.pid
  setsid nohup "$PY" -m iotrace.api --host "$API_HOST" --port "$API_PORT" \
    > logs/api.log 2>&1 < /dev/null &
  echo $! > run/api.pid
  echo "collector pid $(cat run/collector.pid), api pid $(cat run/api.pid)"
  echo "dashboard: http://${API_HOST}:${API_PORT}/"
}

stop() {
  for p in run/*.pid; do [ -f "$p" ] && kill "$(cat "$p")" 2>/dev/null || true; rm -f "$p"; done
  echo stopped
}

status() {
  for p in run/*.pid; do
    [ -f "$p" ] || continue
    if kill -0 "$(cat "$p")" 2>/dev/null; then echo "$(basename "$p" .pid): running ($(cat "$p"))"
    else echo "$(basename "$p" .pid): dead"; fi
  done
}

"${1:-start}"
