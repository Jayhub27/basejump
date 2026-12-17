"""Manager for the optional transparent X11 screen overlay helper process."""
from __future__ import annotations

import json
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

from desktop import build_desktop_env

ROOT = Path(__file__).resolve().parent
DAEMON = ROOT / "overlay_daemon.py"


class ScreenOverlay:
    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.lock = threading.RLock()
        self._failed_until = 0.0

    def available(self) -> bool:
        return DAEMON.is_file()

    def _alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> bool:
        with self.lock:
            if self._alive():
                return True
            if not self.available() or time.monotonic() < self._failed_until:
                return False
            env = build_desktop_env()
            env["PYTHONUNBUFFERED"] = "1"
            try:
                proc = subprocess.Popen(
                    [sys.executable, str(DAEMON)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=env, start_new_session=True, text=True, bufsize=1,
                )
            except Exception:
                self._failed_until = time.monotonic() + 15.0
                return False
            ready = False
            try:
                fd = proc.stdout.fileno() if proc.stdout else -1
                if fd >= 0:
                    r, _, _ = select.select([fd], [], [], 2.5)
                    if r:
                        line = proc.stdout.readline().strip()
                        ready = line == "READY"
            except Exception:
                ready = False
            if not ready or proc.poll() is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
                self.proc = None
                self._failed_until = time.monotonic() + 15.0
                return False
            self.proc = proc
            return True

    def _send(self, obj: dict) -> bool:
        if not self.start():
            return False
        try:
            assert self.proc is not None and self.proc.stdin is not None
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            return True
        except Exception:
            try:
                if self.proc is not None:
                    self.proc.kill()
            except Exception:
                pass
            self.proc = None
            return False

    def show(self, elements: list[dict], fg: str = "#eaf3ff", bg: str = "#0b1020", duration_ms: int = 8000) -> bool:
        if not elements:
            return self.clear()
        with self.lock:
            return self._send({
                "cmd": "show", "elements": elements,
                "fg": fg, "bg": bg,
                "duration_ms": max(1000, min(60000, int(duration_ms))),
            })

    def clear(self) -> bool:
        with self.lock:
            if not self._alive():
                return True
            return self._send({"cmd": "clear"})

    def stop(self):
        with self.lock:
            proc = self.proc
            self.proc = None
            if proc is not None and proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                        proc.stdin.flush()
                    proc.wait(timeout=0.6)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
