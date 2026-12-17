#!/usr/bin/env bash
# Stop the Basejump server and the dedicated Basejump Computer Brave instance.
cd "$(dirname "$0")"
if [ -f logs/server.pid ]; then
  pid="$(cat logs/server.pid)"
  kill "$pid" 2>/dev/null || true
  for _ in $(seq 1 30); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.1
  done
  kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
  rm -f logs/server.pid
fi
fuser -k "${PORT:-4180}/tcp" 2>/dev/null || true
pkill -f "skydive-profile" 2>/dev/null || true
echo "Basejump stopped."
