#!/usr/bin/env bash
# Launch the dedicated "Basejump Computer" Brave window with a local CDP endpoint on 127.0.0.1:9223.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p logs

CDP_PORT="${SKYDIVE_CDP_PORT:-9223}"
if curl -sf --max-time 1 "http://127.0.0.1:${CDP_PORT}/json/version" >/dev/null 2>&1; then
  echo "Basejump Computer is already running on 127.0.0.1:${CDP_PORT}"
  exit 0
fi

UID_NUM="$(id -u)"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/${UID_NUM}}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${XDG_RUNTIME_DIR}/bus}"
if [ -S "${XDG_RUNTIME_DIR}/wayland-0" ]; then
  export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
  export DISPLAY="${DISPLAY:-:0}"
  for f in "${XDG_RUNTIME_DIR}"/.mutter-Xwaylandauth.*; do
    [ -f "$f" ] && export XAUTHORITY="${XAUTHORITY:-$f}"
  done
fi

PROFILE="${SKYDIVE_BRAVE_PROFILE:-$HOME/snap/brave/common/skydive-profile}"
mkdir -p "$PROFILE"
BRAVE_BIN="${BRAVE_BIN:-/snap/bin/brave}"
if [ ! -x "$BRAVE_BIN" ] && [ -x "/snap/brave/current/opt/brave.com/brave/brave" ]; then
  BRAVE_BIN="/snap/brave/current/opt/brave.com/brave/brave"
fi
if [ ! -x "$BRAVE_BIN" ]; then
  echo "ERROR: Brave was not found at $BRAVE_BIN. Set BRAVE_BIN to a Chromium-compatible browser binary." >&2
  exit 1
fi

setsid env XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" DBUS_SESSION_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" \
  ${WAYLAND_DISPLAY:+WAYLAND_DISPLAY="$WAYLAND_DISPLAY"} ${DISPLAY:+DISPLAY="$DISPLAY"} ${XAUTHORITY:+XAUTHORITY="$XAUTHORITY"} \
  "$BRAVE_BIN" --remote-debugging-port="${CDP_PORT}" --remote-debugging-address=127.0.0.1 \
  --user-data-dir="$PROFILE" --no-first-run --no-default-browser-check --disable-sync \
  --disable-features=Translate --window-size=1440,900 about:blank \
  > logs/brave.log 2>&1 < /dev/null &

for _ in $(seq 1 50); do
  if curl -sf --max-time 1 "http://127.0.0.1:${CDP_PORT}/json/version" >/dev/null 2>&1; then
    echo "Basejump Computer started (Brave CDP on 127.0.0.1:${CDP_PORT})."
    exit 0
  fi
  sleep 0.3
done
echo "ERROR: Basejump Computer did not expose CDP on 127.0.0.1:${CDP_PORT}. See logs/brave.log" >&2
exit 1
