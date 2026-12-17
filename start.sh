#!/usr/bin/env bash
# Launch Basejump: local server (127.0.0.1:4180) + real dedicated Brave window (CDP 127.0.0.1:9223).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
# Optional local configuration written by install.sh / the user (never committed).
if [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT/.env"
  set +a
fi
export PATH="$HOME/.local/bin:$HOME/.opencode/bin:$HOME/.bun/bin:$PATH"
export PORT="${PORT:-4180}"
mkdir -p data logs
PYTHON="$ROOT/.venv/bin/python"
if [ ! -x "$PYTHON" ] || ! "$PYTHON" -c 'import fastapi, uvicorn' >/dev/null 2>&1; then
  PYTHON="python3"
fi

if curl -sf --max-time 1 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
  echo "Basejump is already running at http://127.0.0.1:${PORT}"
else
  ./scripts/ensure_brave.sh
  setsid env PATH="$PATH" PORT="$PORT" "$PYTHON" server.py > logs/server.log 2>&1 < /dev/null &
  echo $! > logs/server.pid
  ready=0
  for _ in $(seq 1 120); do
    if curl -sf --max-time 1 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then ready=1; break; fi
    sleep 0.25
  done
  if [ "$ready" != "1" ]; then
    echo "ERROR: Basejump server did not become ready. See logs/server.log" >&2
    tail -20 logs/server.log >&2 || true
    exit 1
  fi
  echo "Basejump running at http://127.0.0.1:${PORT}"
fi

# Open the Basejump console in the user's normal browser (skip with SKYDIVE_NO_OPEN=1).
if [ -z "${SKYDIVE_NO_OPEN:-}" ]; then
  UID_NUM="$(id -u)"
  RT_DIR="${XDG_RUNTIME_DIR:-/run/user/${UID_NUM}}"
  if [ -S "${RT_DIR}/wayland-0" ] || [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; then
    (
      export XDG_RUNTIME_DIR="$RT_DIR"
      export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${RT_DIR}/bus}"
      [ -S "${RT_DIR}/wayland-0" ] && export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
      setsid xdg-open "http://127.0.0.1:${PORT}" >/dev/null 2>&1 < /dev/null &
    ) || true
  fi
fi
