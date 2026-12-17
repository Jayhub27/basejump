#!/usr/bin/env bash
# Stop the Basejump server and the dedicated Basejump Computer Brave instance.
cd "$(dirname "$0")"
if [ -f logs/server.pid ]; then
  kill "$(cat logs/server.pid)" 2>/dev/null || true
  rm -f logs/server.pid
fi
fuser -k "${PORT:-4180}/tcp" 2>/dev/null || true
pkill -f "skydive-profile" 2>/dev/null || true
echo "Basejump stopped."
