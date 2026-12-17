"""Basejump orchestrator: runs observe -> think -> act loops on the real browser,
streams frames/state/logs to the UI over SSE, and pauses for approval before high-impact actions.

Realtime design:
- CDP screencast streams real frames to the UI and to a latest-frame buffer (no idle screenshot poller when healthy).
- Persistent planner session + DOM element map + quiescence-aware action settling cut step latency.
- Stop cancels the task and kills the planner immediately instead of waiting on teardown.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlparse
import uuid
from pathlib import Path

from brain import Brain, BrainCancelled, BrainError, find_model_choice, MODEL_BY_ID
from computer import Computer, LAB_BASE, format_dom_map, format_tabs, normalize_url
from desktop import Desktop, find_app_spec, find_desktop_app, find_mentioned_apps, infer_app_goal, match_app_goal, match_close_app_goal
from fastpath import plan_fast_task
from screen_overlay import ScreenOverlay

ROOT = Path(__file__).resolve().parent
SHOT_PATH = Path("/tmp/opencode/skydive_step.jpg")
MAX_LOGS = 160
OPEN_BROWSER_RE = re.compile(
    r"^(?:please\s+)?(?:open|launch|start|show(?:\s+me)?|switch\s+to|focus|bring\s+up)\s+"
    r"(?:the\s+|my\s+)?(?:web\s+)?(?:browser|brave)(?:\s+(?:app|application|window|browser))?[.!?]*$",
    re.I,
)
STREAM_FPS = max(1, min(30, int(os.environ.get("SKYDIVE_STREAM_FPS", "20"))))


class Broadcaster:
    def __init__(self):
        self.clients: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q = asyncio.Queue(maxsize=300)
        self.clients.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        self.clients.discard(q)

    def publish(self, event: dict):
        if not self.clients:
            return
        for q in list(self.clients):
            if q.full():
                try:
                    q.get_nowait()
                except Exception:
                    pass
            try:
                q.put_nowait(event)
            except Exception:
                pass

    @property
    def count(self) -> int:
        return len(self.clients)


class Agent:
    def __init__(self):
        self.computer = Computer()
        self.computer.set_frame_callback(self._on_stream_frame)
        self.brain = Brain()
        self.bus = Broadcaster()
        self.logs: list[dict] = []
        self.latest_frame: bytes | None = None
        self.frame_ts: float = 0.0
        self.frame_size: tuple[int, int] | None = None
        self.running = False
        self.cancel_requested = False
        self._task: asyncio.Task | None = None
        self._approval_future: asyncio.Future | None = None
        self._finished = True
        self.current_goal = ""
        self._last_frame_pub = 0.0
        self._fresh_frame_busy = False
        self._idle_capture_busy = False
        # ---- native desktop app mode (X11/XWayland window capture + XTest input) ----
        self.desktop = Desktop()
        self.mode = "browser"
        self.desktop_app: dict | None = None
        self.desktop_window: dict | None = None
        self.desktop_wid: int | None = None
        self._desktop_hash = ""
        self._desktop_refresh_busy = False
        self._tabs_text = "(one active tab)"
        self._preview_procs: list[subprocess.Popen] = []
        self.screen_overlay = ScreenOverlay()
        self.steers: list[str] = []
        self._steers_used = 0
        self._overlay_task: asyncio.Task | None = None
        self._last_overlay_screen: list[dict] = []
        self._last_overlay_until = 0.0
        self.state = {
            "status": "idle",
            "goal": "",
            "task_id": 0,
            "step": 0,
            "max_steps": int(os.environ.get("SKYDIVE_MAX_STEPS", "20")),
            "thought": "",
            "action": "",
            "approval_enabled": True,
            "tts_enabled": True,
            "pending": None,
            "page": {"url": "", "title": ""},
            "tabs": [],
            "mode": "browser",
            "model": self.brain.model,
            "code_model": self.brain.code_model_id,
            "latency_ms": 0,
            "mouse_speed": "normal",
            "overlay_bg": "#0b1020",
            "overlay_fg": "#eaf3ff",
            "overlay": None,
            "updated_at": time.time(),
        }

    # ---------- state + logs ----------
    def snapshot(self) -> dict:
        s = dict(self.state)
        s["pending"] = dict(s["pending"]) if s.get("pending") else None
        s["page"] = dict(s.get("page") or {})
        s["tabs"] = [dict(t) for t in (s.get("tabs") or [])]
        ov = s.get("overlay")
        if isinstance(ov, dict):
            ov = dict(ov)
            ov["elements"] = [dict(e) for e in (ov.get("elements") or [])]
            s["overlay"] = ov
        return s

    def set_state(self, **changes):
        self.state.update(changes)
        self.state["updated_at"] = time.time()
        self.bus.publish({"type": "state", "state": self.snapshot()})

    def log(self, kind: str, text: str, detail: str | None = None) -> dict:
        item = {
            "id": uuid.uuid4().hex[:10],
            "time": time.strftime("%H:%M:%S"),
            "kind": kind,
            "text": text,
        }
        if detail:
            item["detail"] = detail
        self.logs.append(item)
        if len(self.logs) > MAX_LOGS:
            self.logs = self.logs[-MAX_LOGS:]
        self.bus.publish({"type": "log", "item": item})
        return item

    # ---------- live frames (CDP screencast callback lives in Computer) ----------
    def _publish_frame_event(self, ts: float, size, force: bool = False):
        now = time.monotonic()
        if not force and now - self._last_frame_pub < (1.0 / STREAM_FPS):
            return
        self._last_frame_pub = now
        self.bus.publish({
            "type": "frame",
            "ts": ts,
            "width": (size[0] if size else 0),
            "height": (size[1] if size else 0),
        })

    def _on_stream_frame(self, jpeg: bytes, ts: float, size):
        """Called from Computer's CDP screencast handler (fast, synchronous)."""
        if self.mode != "browser":
            return
        self.latest_frame = jpeg
        self.frame_ts = ts
        if size:
            self.frame_size = size
        self._publish_frame_event(ts, self.frame_size, force=False)

    def _store_direct_frame(self, jpeg: bytes, ts: float, size):
        # Never regress the mirror behind a newer streamed frame.
        if ts >= self.frame_ts or self.latest_frame is None:
            self.latest_frame = jpeg
            self.frame_ts = ts
            self.frame_size = size
            return True
        return False

    async def ensure_screencast(self) -> bool:
        if self.computer._screencast_running:
            return True
        before = self.computer.latest_shot_seq
        ok = await self.computer.start_screencast()
        if ok:
            try:
                await self.computer.wait_stream_frame(before, timeout=1.5)
            except Exception:
                pass
        return ok

    async def push_fresh_frame(self, quality: int = 66):
        """For a newly connected UI: capture one current frame immediately."""
        if self._fresh_frame_busy or self.running:
            return
        self._fresh_frame_busy = True
        try:
            if self.mode == "desktop":
                await self._desktop_observe(publish=True)
                return
            if not self.computer._screencast_running and self.bus.count <= 0:
                return
            jpeg = await self.computer.screenshot(quality=quality)
            if not jpeg:
                return
            ts = time.time()
            size = self.computer.image_size(jpeg)
            if self._store_direct_frame(jpeg, ts, size):
                self._publish_frame_event(ts, size, force=True)
        except Exception:
            pass
        finally:
            self._fresh_frame_busy = False

    async def _fallback_sync_frame(self, quality: int = 70, publish: bool = True) -> tuple[bytes, dict] | tuple[None, dict]:
        """Direct screenshot path used only when the screencast is unavailable/initialising."""
        jpeg = await self.computer.screenshot(quality=quality)
        ts = time.time()
        try:
            size = self.computer.image_size(jpeg)
        except Exception:
            size = None
        info = await self.computer.page_info()
        if info != self.state.get("page"):
            self.set_state(page=info)
        # A healthy screencast owns the mirror; don't overwrite its newer frame otherwise.
        if self._store_direct_frame(jpeg, ts, size) and publish:
            if not self.computer._screencast_running:
                self._publish_frame_event(ts, size, force=True)
        return jpeg, info

    async def capture_idle_frame(self, publish: bool = True):
        """Fallback poller path: only runs when CDP screencast is not healthy."""
        if self.running or self._idle_capture_busy:
            return
        if self.computer._screencast_running:
            return
        if not self.bus.clients and not publish:
            return
        self._idle_capture_busy = True
        try:
            await self._fallback_sync_frame(quality=68, publish=publish)
        except Exception:
            pass
        finally:
            self._idle_capture_busy = False

    # ---------- startup ----------
    async def startup(self):
        try:
            await asyncio.to_thread(self.screen_overlay.start)
        except Exception:
            pass
        try:
            await self.computer.connect()
            snap = await self.computer.observe()
            info = {"url": snap.get("url") or "", "title": snap.get("title") or ""}
            self.set_state(page=info)
            self.log("system", "Basejump ready. I can control the real Brave browser and open native desktop apps on this machine.")
            await self.computer.start_screencast()
        except Exception as exc:
            msg = str(exc).splitlines()[0][:120] if str(exc) else exc.__class__.__name__
            self.log("warn", f"Waiting for the Basejump Computer browser ({msg}). Is the Brave window running on port 9223?")
        asyncio.create_task(self._startup_frame())

    async def _startup_frame(self):
        # Runs after uvicorn is accepting connections. Start every Basejump session on the local Lab
        # home so the agent always begins from a known page, and refresh the mirror.
        # SKYDIVE_PRESERVE_TABS=1 keeps the current tabs/page alive (used for backend restarts while the user is active).
        preserve_tabs = os.environ.get("SKYDIVE_PRESERVE_TABS", "") not in ("", "0", "false", "no")
        await asyncio.sleep(1.2)
        for _ in range(20):
            try:
                before = self.computer.latest_shot_seq
                if preserve_tabs:
                    try:
                        await self.computer.connect()
                        info = await self.computer.page_info()
                    except Exception:
                        self.log("warn", "Could not reconnect to Basejump Computer; server stays up. Try a task or restart Brave.")
                        return
                else:
                    info = await self.computer.prepare_home()
                self.set_state(page={"url": info.get("url", ""), "title": info.get("title", "")})
                await self._refresh_tabs()
                if preserve_tabs:
                    self.log("system", "Basejump restarted with your open tabs preserved.")
                if not self.computer._screencast_running:
                    await self.computer.start_screencast()
                jpeg, ts, seq, size = self.computer.latest_stream_frame()
                if self.computer._screencast_running and (jpeg is None or seq <= before):
                    await self.computer.wait_stream_frame(before, timeout=0.45)
                    jpeg, ts, seq, size = self.computer.latest_stream_frame()
                if jpeg is not None and self.computer._screencast_running:
                    self._store_direct_frame(jpeg, ts, size)
                    self._publish_frame_event(ts, size, force=True)
                else:
                    await self._fallback_sync_frame(quality=68, publish=True)
                return
            except Exception:
                await asyncio.sleep(1.0)

    async def _refresh_tabs(self) -> str:
        """Sync the real Brave tab list into state and the next planner prompt."""
        try:
            tabs = await self.computer.list_tabs()
        except Exception:
            tabs = []
        self._tabs_text = format_tabs(tabs)
        if tabs != self.state.get("tabs"):
            self.set_state(tabs=tabs)
        return self._tabs_text

    # ---------- planner observation ----------
    async def _observe_for_planner(self, need_new_after_seq: int | None = None, force_direct: bool = False):
        """One DOM observation + latest real screencast frame (fallback screenshot only if needed)."""
        snap = await self.computer.observe()
        info = {"url": snap.get("url") or "", "title": snap.get("title") or ""}
        if info != self.state.get("page"):
            self.set_state(page=info)
        await self._refresh_tabs()
        dom_text = format_dom_map(snap)
        if force_direct:
            jpeg = await self.computer.screenshot(quality=70)
            size = self.computer.image_size(jpeg)
            ts = time.time()
            self._store_direct_frame(jpeg, ts, size)
            self._publish_frame_event(ts, size, force=True)
            return jpeg, info, dom_text, size
        jpeg, ts, seq, size = self.computer.latest_stream_frame()
        if self.computer._screencast_running:
            if need_new_after_seq is not None and seq <= need_new_after_seq:
                await self.computer.wait_stream_frame(need_new_after_seq, timeout=0.16)
                jpeg, ts, seq, size = self.computer.latest_stream_frame()
            if jpeg is None:
                jpeg = await self.computer.screenshot(quality=70)
                size = self.computer.image_size(jpeg)
                ts = time.time()
                self._store_direct_frame(jpeg, ts, size)
                self._publish_frame_event(ts, size, force=True)
        else:
            # screencast unavailable: fall back to a direct screenshot for the planner + mirror
            jpeg = await self.computer.screenshot(quality=70)
            size = self.computer.image_size(jpeg)
            ts = time.time()
            self._store_direct_frame(jpeg, ts, size)
            self._publish_frame_event(ts, size, force=True)
        return jpeg, info, dom_text, size

    # ---------- native desktop app observation / execution ----------
    def _desktop_page_obj(self, title: str | None = None) -> dict:
        app = self.desktop_app or {}
        return {
            "url": f"app://{app.get('key', 'app')}",
            "title": title or app.get("name") or "Desktop App",
        }

    async def _desktop_capture(self, quality: int = 72, publish: bool = False):
        if not self.desktop_wid:
            return None, self._desktop_page_obj(), None
        # Modal dialogs (Save As, Open, etc.) are separate X11 toplevels; follow the active one.
        try:
            resolved = await asyncio.to_thread(self.desktop.resolve_active_window, self.desktop_app or {}, self.desktop_wid)
            if resolved and resolved != self.desktop_wid:
                info = await asyncio.to_thread(self.desktop.window_info, resolved)
                if info:
                    self.desktop_wid = resolved
                    self.desktop_window = info
                    self._desktop_hash = ""
        except Exception:
            pass
        wid = self.desktop_wid
        try:
            jpg, w, h = await asyncio.to_thread(self.desktop.capture_window, wid, quality)
        except Exception:
            jpg, w, h = None, 0, 0
        info = None
        try:
            info = await asyncio.to_thread(self.desktop.window_info, wid)
        except Exception:
            pass
        title = (info or {}).get("title") or (self.desktop_app or {}).get("name") or "Desktop App"
        page = self._desktop_page_obj(title)
        if page != self.state.get("page") or self.state.get("mode") != "desktop":
            self.set_state(page=page, mode="desktop")
        if jpg:
            ts = time.time()
            size = (w, h)
            self._desktop_hash = hashlib.sha1(jpg).hexdigest()
            if publish:
                self._store_direct_frame(jpg, ts, size)
                self._publish_frame_event(ts, size, force=True)
            return jpg, page, size
        return None, page, None

    async def _desktop_observe(self, publish: bool = True):
        jpg, page, size = await self._desktop_capture(quality=72, publish=publish)
        if jpg is None:
            raise RuntimeError("Could not capture the native app window (it may have been closed).")
        return jpg, page, "", size

    async def refresh_desktop_frame(self):
        """Idle mirror refresher for desktop mode; only publishes when the window content changes."""
        if self.mode != "desktop" or not self.desktop_wid or self._desktop_refresh_busy:
            return
        self._desktop_refresh_busy = True
        try:
            wid = self.desktop_wid
            jpg, w, h = await asyncio.to_thread(self.desktop.capture_window, wid, 66)
            if not jpg:
                return
            hsh = hashlib.sha1(jpg).hexdigest()
            changed = hsh != self._desktop_hash
            if changed or self.latest_frame is None:
                self._desktop_hash = hsh
                ts = time.time()
                size = (w, h)
                self._store_direct_frame(jpg, ts, size)
                self._publish_frame_event(ts, size, force=True)
            info = await asyncio.to_thread(self.desktop.window_info, wid)
            # A concurrent task may have switched back to browser mode while we awaited capture.
            if self.mode != "desktop" or self.desktop_wid != wid:
                return
            title = (info or {}).get("title") or (self.desktop_app or {}).get("name") or "Desktop App"
            page = self._desktop_page_obj(title)
            if page != self.state.get("page") or self.state.get("mode") != "desktop":
                self.set_state(page=page, mode="desktop")
        except Exception:
            pass
        finally:
            self._desktop_refresh_busy = False

    async def _desktop_launch(self, app: dict) -> tuple[bool, str]:
        if not self.desktop.available():
            return False, "Native desktop X11 bridge is not available on this host."
        win, err = await asyncio.to_thread(self.desktop.launch_app, app)
        if not win:
            return False, err or f"Could not open {app.get('name', 'app')}"
        self.desktop_window = win
        self.desktop_wid = win["id"]
        self.desktop_app = app
        self._desktop_hash = ""
        info = await asyncio.to_thread(self.desktop.window_info, win["id"]) or win
        title = info.get("title") or app.get("name") or "Desktop App"
        self.set_state(mode="desktop", page=self._desktop_page_obj(title))
        return True, ""

    def _thought_detail(self, latency: int) -> str:
        transport = getattr(self.brain, "last_transport", "")
        if transport == "direct":
            mode = "direct stream"
        elif transport.startswith("cli-continued") or self.brain.last_session_continuing:
            mode = "continued session"
        else:
            mode = "fresh session"
        return f"{latency} ms · {mode}"

    def _desktop_risk_label(self, action: dict) -> str:
        """Flag destructive terminal typing / file deletions for the approval gate."""
        app_key = str((self.desktop_app or {}).get("key") or "")
        atype = str(action.get("type") or "").lower()
        if app_key in ("terminal", "codium", "vscodium", "text-editor") and atype == "type":
            text = str(action.get("text") or "")
            if re.search(
                r"(?i)(\brm\s+-[a-z]*[rf]|\brm\s+--no-preserve-root|\bsudo\b|\bshutdown\b|\breboot\b|"
                r"\bpoweroff\b|\bdd\s+if=|\bmkfs\b|\bchmod\s+-R\b|\bchown\s+-R\b|"
                r"\bgit\s+reset\s+--hard\b|\bgit\s+clean\s+-[a-z]*f|\bkillall\b|\bpkill\b|"
                r">\s*/dev/sd|\bwipefs\b)",
                text,
            ):
                return "type a destructive command"
        if app_key == "files" and atype == "key":
            if re.search(r"\b(delete|del|backspace)\b", str(action.get("key") or ""), re.I):
                return "press Delete in Files"
        return ""

    async def _run_multi_app_task(self, goal: str, steps: list[dict], max_steps: int):
        """Execute a multi-app mission decomposed into sequential single-app steps."""
        self.brain.begin_task(goal)
        summaries: list[str] = []
        total = len(steps)
        for sidx, step in enumerate(steps, 1):
            if self.cancel_requested:
                raise BrainCancelled()
            app_name = str(step.get("app") or "").strip()
            instruction = str(step.get("instruction") or goal).strip()
            spec = self._resolve_app_name(app_name)
            if spec is None:
                self.log("warn", f"Multi-app step {sidx}/{total}: app '{app_name}' was not found; skipping.")
                summaries.append(f"{app_name}: app not found")
                continue
            self.mode = "desktop"
            self.desktop_app = spec
            self._desktop_hash = ""
            self.set_state(mode="desktop", step=sidx, thought="", action="")
            self.log("system", f"Multi-app step {sidx}/{total} — {spec.get('name')}: {instruction}")
            self.log("thought", f"Step {sidx}/{total}: using {spec.get('name')} — {instruction}", detail="multi-app")
            self.log("action", f'open app "{spec.get("name")}"')
            ok, err = await self._desktop_launch(spec)
            if not ok:
                self.log("error", f"Could not open {spec.get('name')}: {err}")
                summaries.append(f"{spec.get('name')}: could not open ({err})")
                continue
            self.log("result", f'Focused {spec.get("name")} window.')
            self.brain.begin_task(instruction)
            try:
                jpeg, info, dom, size = await self._desktop_observe(publish=True)
            except Exception:
                jpeg, info, dom, size = None, self._desktop_page_obj(spec.get("name")), None, None
            history: list[str] = []
            next_results: list[str] = []
            step_done = False
            step_limit = max(2, min(10, max_steps))
            for substep in range(1, step_limit + 1):
                if self.cancel_requested:
                    raise BrainCancelled()
                if jpeg is None:
                    jpeg, info, dom, size = await self._desktop_observe(publish=True)
                width, height = size if size else Computer.image_size(jpeg)
                shot_path = self._save_shot(jpeg)
                self.set_state(step=substep, status="thinking", action="", thought="")
                decision = await self.brain.decide(
                    instruction, shot_path, width, height, info.get("url", ""), info.get("title", ""),
                    history, LAB_BASE, dom_text="", new_results=next_results, desktop=True,
                )
                if self.cancel_requested:
                    raise BrainCancelled()
                latency = self.brain.last_latency_ms
                self.state["latency_ms"] = latency
                thought = decision.get("thought") or ""
                if thought:
                    self.log("thought", thought, detail=self._thought_detail(latency))
                    self.set_state(thought=thought)
                if decision.get("done"):
                    summary = decision.get("summary") or "Done."
                    self.log("result", f"{spec.get('name')}: {summary}")
                    summaries.append(f"{spec.get('name')}: {summary}")
                    step_done = True
                    break
                actions = decision.get("actions") or []
                if not actions:
                    next_results = ["The planner returned no actions; look again and decide the next step."]
                    jpeg, info, dom, size = await self._desktop_observe(publish=True)
                    continue
                next_results = []
                for action in actions:
                    if self.cancel_requested:
                        raise BrainCancelled()
                    atype = str(action.get("type") or "").lower()
                    desc = Computer.describe_action(action)
                    self.set_state(status="acting", action=desc)
                    self.log("action", desc)
                    if atype in ("annotate", "overlay"):
                        result = await self._handle_overlay_action(action, info, size, True)
                    else:
                        risky_label = self._desktop_risk_label(action)
                        if risky_label and self.state.get("approval_enabled"):
                            self.set_state(status="waiting_approval", action=risky_label)
                            approved = await self._request_approval(risky_label, action)
                            if self.cancel_requested:
                                raise BrainCancelled()
                            if not approved:
                                self._finish_task(f"Stopped before {risky_label} — waiting for your approval.",
                                                  success=False, kind="denied")
                                return
                            self.log("approval", f"Approved: {risky_label}")
                            self.set_state(pending=None, status="acting")
                        result = await asyncio.to_thread(self.desktop.execute_action, self.desktop_wid, action)
                    self.log("result", result)
                    line = f"Step {substep}: {desc} -> {result}"
                    history.append(line)
                    if len(history) > 24:
                        history[:] = history[-24:]
                    next_results.append(line)
                    try:
                        await self._desktop_observe(publish=True)
                    except Exception:
                        pass
                jpeg, info, dom, size = await self._desktop_observe(publish=True)
            if not step_done:
                summaries.append(f"{spec.get('name')}: stopped after {step_limit} steps")
        summary = " | ".join(summaries) if summaries else "Done."
        self._finish_task(summary[:700], success=True, kind="done")

    async def _run_desktop_task(self, goal: str, app_intent: dict, history: list[str],
                                next_results: list[str], max_steps: int) -> bool:
        """Open or focus a native desktop app and complete the goal via real X11 input."""
        app = app_intent["app"]
        keep_current = bool(app_intent.get("keep_current"))
        existing = None
        if keep_current and self.desktop_wid:
            try:
                existing = await asyncio.to_thread(self.desktop.window_info, self.desktop_wid)
            except Exception:
                existing = None
        if existing is None:
            keep_current = False
        self.mode = "desktop"
        self.desktop_app = app
        self._desktop_hash = ""
        if keep_current:
            self.desktop_window = existing
            self._desktop_hash = ""
            self.set_state(mode="desktop", step=0, thought="", action="",
                           page=self._desktop_page_obj(existing.get("title") or app.get("name") or "Desktop App"))
            await asyncio.to_thread(self.desktop.focus_window, existing["id"])
            self.log("thought", f"Continuing in native app {app['name']}.", detail="desktop")
            self.log("result", f'Using {app["name"]} window "{existing.get("title") or app.get("name")}".')
        else:
            self.desktop_window = None
            self.desktop_wid = None
            self.set_state(mode="desktop", step=0, thought="", action="")
            if app_intent.get("pure_open"):
                self.log("thought", f"Fast local path: open native app {app['name']} (no model call).", detail="fast path")
                self.log("action", f'open app "{app["name"]}"')
                t0 = time.perf_counter()
                ok, err = await self._desktop_launch(app)
                if not ok:
                    self._finish_task(f"Could not open {app['name']}: {err}", success=False, kind="error")
                    return True
                jpg, page, dom, size = await self._desktop_observe(publish=True)
                self.log("result", f'Opened {app["name"]} window "{page["title"]}".',
                         detail=f"{int((time.perf_counter() - t0) * 1000)} ms")
                self._finish_task(f"Opened {app['name']}.", success=True, kind="done")
                return True

            self.log("thought", f"Opening native app {app['name']} for this task.", detail="desktop")
            self.log("action", f'open app "{app["name"]}"')
            ok, err = await self._desktop_launch(app)
            if not ok:
                self._finish_task(f"Could not open {app['name']}: {err}", success=False, kind="error")
                return True
            self.log("result", f'Focused {app["name"]} window.')
        self.brain.begin_task(goal)
        jpeg, info, dom, size = await self._desktop_observe(publish=True)
        recent_switches: list[str] = []

        for step in range(1, max_steps + 1):
            if self.cancel_requested:
                raise BrainCancelled()
            width, height = size if size else Computer.image_size(jpeg)
            shot_path = self._save_shot(jpeg)
            self.set_state(step=step, status="thinking", action="", thought="")
            decision = await self.brain.decide(
                self._effective_goal(goal), shot_path, width, height, info.get("url", ""), info.get("title", ""),
                history, LAB_BASE, dom_text="", new_results=next_results, desktop=True,
            )
            if self.cancel_requested:
                raise BrainCancelled()
            latency = self.brain.last_latency_ms
            self.state["latency_ms"] = latency
            thought = decision.get("thought") or ""
            if thought:
                self.log("thought", thought, detail=self._thought_detail(latency))
                self.set_state(thought=thought)
            if decision.get("done"):
                summary = decision.get("summary") or "Done."
                promise = f"{decision.get('thought') or ''} {summary}"
                if not history and (re.search(r"\b(i['’]ll|i will|i'm going to|i am going to|let me|i need to|i should|i must|next,? i)\b", promise, re.I)
                                    or re.search(r"\b(not open yet|need to select|i can't|i cannot|unable to)\b", summary, re.I)):
                    self.log("warn", "Planner only announced an action — asking it to actually perform it.")
                    next_results = ["You ended the task without taking any action. Perform the requested actions now; do not just announce them."]
                    jpeg, info, dom, size = await self._desktop_observe(publish=True)
                    continue
                self._finish_task(summary, success=True, kind="done")
                return True
            actions = decision.get("actions") or []
            if not actions:
                next_results = ["The planner returned no actions; look again and decide the next step."]
                jpeg, info, dom, size = await self._desktop_observe(publish=True)
                continue
            next_results = []
            for action in actions:
                if self.cancel_requested:
                    raise BrainCancelled()
                desc = Computer.describe_action(action)
                self.set_state(status="acting", action=desc)
                self.log("action", desc)
                atype = str(action.get("type") or "").lower()
                if atype in ("annotate", "overlay"):
                    result = await self._handle_overlay_action(action, info, size, True)
                elif atype in ("open_app", "switch_app", "focus_app"):
                    target_name = str(action.get("app") or action.get("name") or action.get("target") or "").strip()
                    spec = self._resolve_app_name(target_name)
                    if spec is None:
                        result = (f"Error: app '{target_name}' not found. Installed examples: Files, Calculator, Text Editor, "
                                  f"Terminal, VSCodium, Settings, App Center, Disk Usage Analyzer, System Monitor, Image Viewer.")
                    else:
                        target_key = str(spec.get("key") or spec.get("name") or target_name)
                        current_key = str((self.desktop_app or {}).get("key") or "")
                        if target_key == current_key:
                            result = f'{spec.get("name")} is already the active app — stay here and take the next action.'
                        elif recent_switches.count(target_key) >= 2:
                            result = (f"Blocked repeated app switch to {spec.get('name')}: you already switched back and forth. "
                                      f"Stop switching apps and finish the remaining work in the current app; use RECENT STEPS to see what is already done.")
                            self.log("warn", result)
                        else:
                            ok2, err2 = await self._desktop_launch(spec)
                            if not ok2:
                                result = f"Error: could not open {spec.get('name')}: {err2}"
                            else:
                                self.desktop_app = spec
                                recent_switches.append(target_key)
                                recent_switches[:] = recent_switches[-6:]
                                try:
                                    jpeg, info, dom, size = await self._desktop_observe(publish=True)
                                except Exception:
                                    pass
                                result = f'Switched to {spec.get("name")} window "{info.get("title") or spec.get("name")}".'
                else:
                    risky_label = self._desktop_risk_label(action)
                    if risky_label and self.state.get("approval_enabled"):
                        self.set_state(status="waiting_approval", action=risky_label)
                        approved = await self._request_approval(risky_label, action)
                        if self.cancel_requested:
                            raise BrainCancelled()
                        if not approved:
                            self._finish_task(f"Stopped before {risky_label} — waiting for your approval.",
                                              success=False, kind="denied")
                            return True
                        self.log("approval", f"Approved: {risky_label}")
                        self.set_state(pending=None, status="acting")
                    result = await asyncio.to_thread(self.desktop.execute_action, self.desktop_wid, action)
                self.log("result", result)
                line = f"Step {step}: {desc} -> {result}"
                history.append(line)
                if len(history) > 24:
                    history[:] = history[-24:]
                next_results.append(line)
                # Publish a fresh real app frame after every action so the mirror stays live.
                try:
                    await self._desktop_observe(publish=True)
                except Exception:
                    pass
            jpeg, info, dom, size = await self._desktop_observe(publish=True)
        summary = f"Stopped after {max_steps} steps. Tell me to continue if you want me to keep going."
        self._finish_task(summary, success=False, kind="limit")
        return True

    # ---------- approval ----------
    async def _request_approval(self, label: str, action: dict) -> bool:
        loop = asyncio.get_running_loop()
        f = loop.create_future()
        self._approval_future = f
        pending = {
            "id": uuid.uuid4().hex[:8],
            "text": f"Allow Basejump to {label}?",
            "detail": "Ask before high-impact actions is on. Approve to run this action, or Cancel to stop.",
            "label": label,
        }
        self.log("approval", f"Waiting for your approval to {label}")
        self.set_state(status="waiting_approval", pending=pending, action=label, thought="")
        try:
            return await f
        finally:
            if self._approval_future is f:
                self._approval_future = None

    def resolve_approval(self, approve: bool) -> bool:
        f = self._approval_future
        if f is not None and not f.done():
            f.set_result(bool(approve))
            return True
        return False

    # ---------- task control ----------
    async def submit_task(self, text: str, source: str = "text") -> tuple[bool, str]:
        text = str(text or "").strip()
        if not text:
            return False, "Tell me what to do on the computer."
        if self.running:
            if self.state.get("status") == "stopping":
                return False, "Basejump is stopping…"
            self.steers.append(text)
            self.log("user", text, detail=(source + " · steer") if source != "steer" else "steer")
            return True, "steered"
        self.cancel_requested = False
        self._finished = False
        self.running = True
        self.steers = []
        self._steers_used = 0
        self.current_goal = text
        self.log("user", text, detail=source)
        task_id = int(self.state.get("task_id", 0)) + 1
        self.set_state(
            status="thinking", goal=text, task_id=task_id, step=0, thought="",
            action="", pending=None, latency_ms=0,
        )
        self._task = asyncio.create_task(self._run_task(text, task_id))
        return True, "started"

    async def stop(self):
        """Cancel quickly: kill the planner, cancel sleeps/CDP awaits, return to idle in <250ms."""
        if not self.running and self._task is None:
            return
        self.cancel_requested = True
        if self.state.get("status") != "stopping":
            self.set_state(status="stopping")
        if self._approval_future is not None and not self._approval_future.done():
            self._approval_future.set_result(False)
        try:
            await self.brain.cancel()
        except Exception:
            pass
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=0.28)
            except Exception:
                pass
        if not self._finished:
            self._finish_task("Stopped.", success=False, kind="stopped")

    def _finish_task(self, summary: str, success: bool = True, kind: str = "done"):
        if self._finished:
            return
        self._finished = True
        self.running = False
        if kind == "stopped":
            self.log("system", "Stopped.")
        elif kind == "error":
            self.log("error", summary)
        elif kind in ("denied", "limit"):
            self.log("warn", summary)
        else:
            self.log("done", summary)
        self.set_state(status="idle", action="", pending=None, thought="")
        try:
            SHOT_PATH.unlink(missing_ok=True)
        except Exception:
            pass
        if summary and self.state.get("tts_enabled") and kind not in ("stopped", "error"):
            self.bus.publish({"type": "speak", "text": summary})

    def _save_shot(self, jpeg: bytes) -> str:
        SHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        SHOT_PATH.write_bytes(jpeg)
        return str(SHOT_PATH)

    async def _run_one_action(self, action: dict, desc: str, step: int,
                              history: list[str], next_results: list[str]) -> bool:
        """Run one real action through risk assessment + approval + logs. Returns False if denied."""
        if self.cancel_requested:
            raise BrainCancelled()
        label = ""
        if self.state.get("approval_enabled"):
            risky, label = await self.computer.assess_risk(action)
        else:
            risky = False
        if risky:
            self.set_state(status="waiting_approval", action=label)
            approved = await self._request_approval(label, action)
            if self.cancel_requested:
                raise BrainCancelled()
            if not approved:
                summary = f"Stopped before {label} — waiting for your approval."
                self._finish_task(summary, success=False, kind="denied")
                return False
            self.log("approval", f"Approved: {label}")
            self.set_state(pending=None, status="acting")
        atype = str(action.get("type") or "").lower()
        # Never re-navigate to the page we are already on; it wastes time and can hang on heavy sites.
        if atype == "navigate":
            target = normalize_url(action.get("url", "")) or str(action.get("url") or "")
            try:
                cur = self.computer.page.url if self.computer.page is not None else ""
            except Exception:
                cur = ""
            if target and cur and target.rstrip("/") == cur.rstrip("/"):
                result = (f"Already on {cur} — navigate skipped. Do NOT choose navigate to this same URL again; "
                          f"interact with the visible page (click a link/thumbnail, type in a field, search, scroll, or finish).")
                self.log("action", desc)
                self.log("warn", result)
                line = f"Step {step}: {desc} -> {result}"
                history.append(line)
                if len(history) > 24:
                    history[:] = history[-24:]
                next_results.append(line)
                return True
        self.set_state(status="acting", action=desc)
        self.log("action", desc)
        if atype in ("new_tab", "switch_tab", "close_tab"):
            action_timeout = 35.0
        elif atype == "navigate":
            action_timeout = 25.0
        else:
            action_timeout = 12.0
        try:
            result = await asyncio.wait_for(self.computer.execute(action, step=step), timeout=action_timeout)
        except asyncio.TimeoutError:
            result = f"Error: {atype or 'action'} timed out after {int(action_timeout)}s."
        self.log("result", result)
        line = f"Step {step}: {desc} -> {result}"
        history.append(line)
        if len(history) > 24:
            history[:] = history[-24:]
        next_results.append(line)
        return True

    async def _resolve_fast_step(self, step: dict) -> list[dict] | None:
        t = str(step.get("type") or "")
        standard = {"click", "double_click", "right_click", "move", "drag", "scroll",
                    "type", "key", "wait", "navigate", "go_back", "reload",
                    "new_tab", "switch_tab", "close_tab", "list_tabs"}
        if t in standard:
            return [dict(step)]
        if t == "click_selector":
            loc = await self.computer.locate_selector(str(step.get("selector") or ""))
            if not loc or loc.get("disabled"):
                return None
            return [{"type": "click", "x": loc["x"], "y": loc["y"]}]
        if t == "click_text":
            loc = await self.computer.locate_selector("button,a,[role=button],[role=link],input[type=submit]", text=str(step.get("text") or ""))
            if not loc or loc.get("disabled"):
                return None
            return [{"type": "click", "x": loc["x"], "y": loc["y"]}]
        if t == "select_contact":
            name = str(step.get("text") or "")
            loc = await self.computer.locate_selector(".contact", text=name)
            if loc and not loc.get("disabled"):
                return [{"type": "click", "x": loc["x"], "y": loc["y"]}]
            field = await self.computer.locate_selector(str(step.get("fallback_selector") or "#to"))
            if not field:
                return None
            return [{"type": "click", "x": field["x"], "y": field["y"]}, {"type": "type", "text": name}]
        if t == "fill_selector":
            field = await self.computer.locate_selector(str(step.get("selector") or ""))
            if not field:
                return None
            return [{"type": "click", "x": field["x"], "y": field["y"]}, {"type": "type", "text": str(step.get("text") or "")}]
        return None

    async def _execute_fast_plan(self, plan: dict, step: int, history: list[str],
                                 next_results: list[str]) -> str:
        """Execute a local fast-path plan with real inputs + normal approval gate.
        Returns 'done', 'stopped' (denied) or 'fallback' (hand off to the vision planner)."""
        seq_start = self.computer.latest_shot_seq
        steps = plan.get("steps") or []
        for si, step_def in enumerate(steps):
            if self.cancel_requested:
                raise BrainCancelled()
            resolved = await self._resolve_fast_step(step_def)
            if not resolved:
                self.log("warn", f"Fast path could not locate a {step_def.get('type')} target — handing to the vision planner.")
                return "fallback"
            expected_nav = str(step_def.get("type") or "") in ("navigate", "go_back", "reload")
            for action in resolved:
                before_url = ""
                try:
                    if self.computer.page is not None and not self.computer.page.is_closed():
                        before_url = self.computer.page.url
                except Exception:
                    pass
                desc = Computer.describe_action(action)
                ok = await self._run_one_action(action, desc, step, history, next_results)
                if not ok:
                    return "stopped"
                if next_results and " -> Error" in next_results[-1]:
                    self.log("warn", "Fast path action failed — handing to the vision planner.")
                    return "fallback"
                if not expected_nav and si < len(steps) - 1:
                    try:
                        after_url = self.computer.page.url if self.computer.page is not None and not self.computer.page.is_closed() else before_url
                    except Exception:
                        after_url = before_url
                    if before_url and after_url and after_url != before_url:
                        note = f"Page changed to {after_url} mid-plan; handing the rest to the vision planner."
                        self.log("warn", note)
                        next_results.append(note)
                        return "fallback"
        vals: dict = {}
        if plan.get("verify_js"):
            key = plan.get("verify_key")
            timeout_ms = int(plan.get("verify_timeout_ms", 900))
            deadline = time.monotonic() + max(0.05, timeout_ms / 1000.0)
            while True:
                res = await self.computer.evaluate_js(plan["verify_js"])
                vals = res if isinstance(res, dict) else {}
                if not key or vals.get(key):
                    break
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.04)
            if key and not vals.get(key):
                extra = f" (page said: {vals.get('error')})" if vals.get("error") else ""
                self.log("warn", f"Fast path could not verify {plan.get('name')}{extra} — handing to the vision planner.")
                return "fallback"
        try:
            if self.computer.latest_shot_seq <= seq_start:
                await self.computer.wait_stream_frame(seq_start, timeout=0.14)
        except Exception:
            pass
        snap = await self.computer.observe()
        info = {"url": snap.get("url") or "", "title": snap.get("title") or ""}
        if info != self.state.get("page"):
            self.set_state(page=info)
        await self._refresh_tabs()
        summary_fn = plan.get("summary_fn")
        if callable(summary_fn):
            summary = str(summary_fn(vals))
        else:
            summary = str(plan.get("summary_value") or "Done.")
        self._finish_task(summary, success=True, kind="done")
        return "done"

    async def _run_close_app(self, intent: dict):
        app = intent["app"]
        name = app.get("name") or "app"
        was_current = bool(self.desktop_app and self.desktop_app.get("key") == app.get("key"))
        self.log("thought", f"Fast local path: close native app {name} (no model call).", detail="fast path")
        self.log("action", f'close app "{name}"')
        t0 = time.perf_counter()
        ok, msg = await asyncio.to_thread(self.desktop.close_app, app)
        if not ok:
            self.log("error", msg)
            self._finish_task(msg, success=False, kind="error")
            return
        self.log("result", msg, detail=f"{int((time.perf_counter() - t0) * 1000)} ms")
        if was_current or self.mode == "desktop":
            if was_current:
                self.mode = "browser"
                self.desktop_window = None
                self.desktop_wid = None
                self.desktop_app = None
                self._desktop_hash = ""
                self.set_state(mode="browser")
                try:
                    await self.ensure_screencast()
                    await self._observe_for_planner(force_direct=True)
                except Exception:
                    pass
        summary = f"{name} is not open." if "was not open" in msg else f"Closed {name}."
        self._finish_task(summary, success=True, kind="done")

    # ---------- steering, overlay annotations, local utility commands ----------
    _OVERLAY_COLORS = {
        "red": "#ff6b76", "orange": "#ffa657", "yellow": "#ffd574", "amber": "#fbbf24",
        "green": "#4ade9f", "emerald": "#34d399", "teal": "#2dd4bf", "cyan": "#67e8f9",
        "blue": "#4f8dff", "sky": "#38bdf8", "indigo": "#818cf8", "purple": "#b794ff",
        "violet": "#a78bfa", "pink": "#ff8ad8", "magenta": "#e879f9", "white": "#f3f7ff",
        "black": "#0b1020", "gray": "#9ca3af", "grey": "#9ca3af", "slate": "#64748b",
    }

    def _parse_ui_color(self, raw: str) -> str | None:
        s = re.sub(r"\s+", " ", str(raw or "").strip().lower())
        s = re.sub(r"^(?:to|as)\s+", "", s).strip(" .!?\"'“”‘’")
        s = re.sub(r"^(?:the\s+)?(?:color|colour)\s+", "", s).strip()
        if s in self._OVERLAY_COLORS:
            return self._OVERLAY_COLORS[s]
        if re.fullmatch(r"#[0-9a-f]{3}(?:[0-9a-f]{3})?", s):
            return s
        return None

    def _effective_goal(self, goal: str) -> str:
        if not self.steers:
            return goal
        self._steers_used = len(self.steers)
        lines = "\n".join(f"- {x}" for x in self.steers[-6:])
        return (f"{goal}\n\nUSER STEERING / UPDATED INSTRUCTIONS (highest priority; adapt immediately "
                f"and follow these over earlier steps):\n{lines}")

    def _normalize_overlay_elements(self, action: dict) -> list[dict]:
        raw_items = action.get("items") if isinstance(action.get("items"), list) else [action]
        out: list[dict] = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            shape = str(it.get("shape") or it.get("kind") or "").strip().lower()
            text = str(it.get("text") or "").strip()[:500]
            if shape in ("ellipse",):
                shape = "circle"
            if shape in ("rect", "rectangle"):
                shape = "box"
            if shape in ("label", "banner", "caption"):
                shape = "text"
            if not shape:
                shape = "text" if text else ""
            if shape not in ("text", "circle", "box", "arrow", "line"):
                continue
            if shape == "text" and not text:
                continue
            el: dict = {"kind": shape}
            if text:
                el["text"] = text
            color = str(it.get("color") or "").strip()
            if re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?", color):
                el["color"] = color
            for k in ("x", "y", "x1", "y1", "x2", "y2"):
                if k in it:
                    try:
                        el[k] = float(it[k])
                    except Exception:
                        pass
            for k in ("radius", "r", "w", "h", "width", "height", "size"):
                if k in it:
                    try:
                        v = int(float(it[k]))
                        if k == "r":
                            el["radius"] = v
                        elif k == "width":
                            el["w"] = v
                        elif k == "height":
                            el["h"] = v
                        else:
                            el[k] = v
                    except Exception:
                        pass
            if shape == "circle":
                el["radius"] = max(8, min(600, int(el.get("radius", 48))))
            elif shape == "box":
                el.setdefault("w", 140)
                el.setdefault("h", 52)
            out.append(el)
        return out

    async def _clear_overlay(self):
        if self._overlay_task is not None and not self._overlay_task.done():
            self._overlay_task.cancel()
        self._overlay_task = None
        self._last_overlay_screen = []
        self._last_overlay_until = 0.0
        try:
            await asyncio.to_thread(self.screen_overlay.clear)
        except Exception:
            pass
        if self.state.get("overlay") is not None:
            self.set_state(overlay=None)

    async def _handle_overlay_action(self, action: dict, info: dict | None, size, desktop_mode: bool) -> str:
        elements = self._normalize_overlay_elements(action)
        if action.get("clear") and not elements:
            await self._clear_overlay()
            return "Cleared overlay."
        if not elements:
            return "Error: annotate needs text, a shape, or an items array."
        if action.get("append") and isinstance(self.state.get("overlay"), dict):
            old = self.state["overlay"].get("elements") or []
            elements = [dict(e) for e in old] + elements
        try:
            duration_ms = int(action.get("duration_ms") or 8000)
        except Exception:
            duration_ms = 8000
        duration_ms = max(1000, min(60000, duration_ms))
        sw, sh = (int(size[0]), int(size[1])) if size else (self.frame_size or (1408, 777))
        ox = oy = 0
        try:
            if desktop_mode:
                win = self.desktop_window
                if not win and self.desktop_wid:
                    win = await asyncio.to_thread(self.desktop.window_info, self.desktop_wid)
                if win:
                    ox, oy = int(win.get("x") or 0), int(win.get("y") or 0)
            else:
                bw = await asyncio.to_thread(self.desktop.find_browser_window)
                if bw:
                    ox = int(bw.get("x") or 0) + max(0, (int(bw.get("w") or sw) - sw) // 2)
                    oy = int(bw.get("y") or 0) + max(0, int(bw.get("h") or sh) - sh - 32)
        except Exception:
            ox = oy = 0
        screen_elements: list[dict] = []
        for el in elements:
            se = dict(el)
            for k in ("x", "x1", "x2"):
                if k in se:
                    se[k] = float(se[k]) + ox
            for k in ("y", "y1", "y2"):
                if k in se:
                    se[k] = float(se[k]) + oy
            screen_elements.append(se)
        fg = self.state.get("overlay_fg") or "#eaf3ff"
        bg = self.state.get("overlay_bg") or "#0b1020"
        token = uuid.uuid4().hex[:8]
        expires_at = time.time() + duration_ms / 1000.0
        self._last_overlay_screen = screen_elements
        self._last_overlay_until = expires_at
        self.set_state(overlay={
            "elements": elements, "fg": fg, "bg": bg,
            "size": [sw, sh], "expires_at": expires_at, "token": token,
        })
        try:
            await asyncio.to_thread(self.screen_overlay.show, screen_elements, fg, bg, duration_ms)
        except Exception:
            pass
        if self._overlay_task is not None and not self._overlay_task.done():
            self._overlay_task.cancel()

        async def clear_later():
            try:
                await asyncio.sleep(duration_ms / 1000.0)
                ov = self.state.get("overlay")
                if isinstance(ov, dict) and ov.get("token") == token:
                    self._last_overlay_screen = []
                    self._last_overlay_until = 0.0
                    self.set_state(overlay=None)
                    try:
                        await asyncio.to_thread(self.screen_overlay.clear)
                    except Exception:
                        pass
            except asyncio.CancelledError:
                pass

        self._overlay_task = asyncio.create_task(clear_later())
        first = elements[0]
        label = first.get("text") or first.get("kind") or "annotation"
        return f"Showed overlay: {str(label)[:80]}"

    async def _local_utility(self, goal: str) -> bool:
        g = re.sub(r"\s+", " ", str(goal or "").strip())
        if not g:
            return False
        model_patterns = [
            (r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:switch|change|set)\s+(?:the\s+)?(?:code|coding)\s+model(?:\s+(?:to|as))?\s+(?P<m>.+?)[.!?]*$", "code"),
            (r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:use|set|switch|change)\s+(?:the\s+)?(?P<m>.+?)\s+(?:for|as)\s+(?:coding|code)(?:\s+(?:model|tasks?))?[.!?]*$", "code"),
            (r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:switch|change|set)\s+(?:the\s+)?(?:vision\s+|planner\s+|agent\s+|ai\s+|main\s+)?model(?:\s+(?:to|as))?\s+(?P<m>.+?)[.!?]*$", "planner"),
            (r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:use|switch\s+to|switch\s+model\s+to|change\s+model\s+to|set\s+model\s+to)\s+(?P<m>.+?)(?:\s+(?:as|for)\s+(?:the\s+)?(?:planner|vision|agent|main)\s+model)?[.!?]*$", "planner"),
        ]
        for pat, kind in model_patterns:
            mm = re.match(pat, g, re.I)
            if not mm:
                continue
            choice = find_model_choice(mm.group("m"))
            if not choice:
                continue
            self.log("thought", f"Fast local path: switch {'code' if kind == 'code' else 'planner'} model to {choice} (no model call).", detail="fast path")
            self.log("action", f"set {'code' if kind == 'code' else 'planner'} model {choice}")
            if kind == "code":
                self.set_settings(code_model=choice)
            else:
                self.set_settings(model=choice)
            info = MODEL_BY_ID.get(choice) or {}
            price = info.get("price_short") or ""
            price_txt = " (Free)" if price == "Free" else (f" (${price[1:]} per 1M)" if price.startswith("$") else "")
            self.log("result", f"{'Code' if kind == 'code' else 'Planner'} model is now {choice}{price_txt}.")
            self._finish_task(f"{'Code' if kind == 'code' else 'Planner'} model set to {info.get('label') or choice.split('/')[-1]}.", success=True, kind="done")
            return True
        m = re.match(
            r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:set|change|make)\s+(?:the\s+)?mouse\s+"
            r"(?:speed|movement)(?:\s+(?:to|as))?\s+(?P<v>slow|slower|normal|medium|fast|faster)[.!?]*$",
            g, re.I,
        )
        if m:
            v = {"slower": "slow", "slow": "slow", "medium": "normal", "normal": "normal",
                 "faster": "fast", "fast": "fast"}[m.group("v").lower()]
            self.log("thought", f"Fast local path: set mouse speed to {v} (no model call).", detail="fast path")
            self.log("action", f"set mouse speed {v}")
            self.set_settings(mouse_speed=v)
            self.log("result", f"Mouse speed is now {v}.")
            self._finish_task(f"Mouse speed set to {v}.", success=True, kind="done")
            return True
        for pat, key in ((r"(?:background|bg)", "bg"), (r"(?:text|foreground|fg)", "fg"), (r"color", "fg")):
            m = re.match(
                rf"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:set|change|make)\s+(?:the\s+)?overlay\s+"
                rf"{pat}(?:\s+(?:color|colour))?(?:\s+(?:to|as))?\s+(?P<color>.+?)[.!?]*$",
                g, re.I,
            )
            if not m:
                m = re.match(
                    rf"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:set|change|make)\s+(?:the\s+)?(?:color|colour)\s+"
                    rf"of\s+(?:the\s+)?overlay\s+{pat}(?:\s+(?:to|as))?\s+(?P<color>.+?)[.!?]*$",
                    g, re.I,
                )
            if m:
                color = self._parse_ui_color(m.group("color"))
                if not color:
                    continue
                self.log("thought", f"Fast local path: set overlay {key} color (no model call).", detail="fast path")
                self.log("action", f"set overlay {key} color {color}")
                if key == "bg":
                    self.set_settings(overlay_bg=color)
                else:
                    self.set_settings(overlay_fg=color)
                ov = self.state.get("overlay")
                if isinstance(ov, dict) and self._last_overlay_screen:
                    ov = dict(ov)
                    ov["fg"] = self.state.get("overlay_fg", ov.get("fg"))
                    ov["bg"] = self.state.get("overlay_bg", ov.get("bg"))
                    self.set_state(overlay=ov)
                    rem = int((self._last_overlay_until - time.time()) * 1000)
                    if rem > 300:
                        try:
                            await asyncio.to_thread(self.screen_overlay.show, self._last_overlay_screen,
                                                    ov["fg"], ov["bg"], rem)
                        except Exception:
                            pass
                self.log("result", f"Overlay {key} color is now {color}.")
                self._finish_task(f"Overlay {key} color set to {color}.", success=True, kind="done")
                return True
        if re.match(r"^(?:please\s+)?(?:clear|hide|remove|close)\s+(?:the\s+)?overlay[.!?]*$", g, re.I):
            self.log("thought", "Fast local path: clear overlay (no model call).", detail="fast path")
            self.log("action", "clear overlay")
            await self._clear_overlay()
            self.log("result", "Cleared overlay.")
            self._finish_task("Cleared overlay.", success=True, kind="done")
            return True
        m = re.match(r"^(?:please\s+)?overlay\s+(?P<text>.+?)[.!?]*$", g, re.I)
        if not m:
            m = re.match(
                r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:show|display|write|put)\s+(?P<text>.+?)\s+"
                r"(?:on|across|over)\s+(?:the\s+|my\s+)?screen[.!?]*$",
                g, re.I,
            )
        if m:
            text = str(m.group("text") or "").strip().strip("'\"“”‘’")
            if text:
                action = {"type": "annotate", "text": text, "duration_ms": 9000}
                self.log("thought", "Fast local path: show text overlay (no model call).", detail="fast path")
                self.log("action", Computer.describe_action(action))
                info = self.state.get("page") or {}
                result = await self._handle_overlay_action(action, info, self.frame_size or (1408, 777),
                                                           self.mode == "desktop")
                self.log("result", result)
                self._finish_task("Shown on screen.", success=True, kind="done")
                return True
        return False

    # ---------- DeepSeek coding tasks ----------
    def _detect_code_language(self, goal: str) -> str:
        low = str(goal or "").lower()
        checks = [
            ("python", r"\bpython(?:3)?\b|\.py\b"),
            ("javascript", r"\bjavascript\b|\bnode(?:\.js)?\b|\.js\b"),
            ("typescript", r"\btypescript\b|\.ts\b"),
            ("bash", r"\bbash\b|\bshell script\b|\.sh\b"),
            ("go", r"\bgolang\b|\bgo\b|\.go\b"),
            ("rust", r"\brust\b|\.rs\b"),
            ("java", r"\bjava\b|\.java\b"),
            ("cpp", r"\bc\+\+\b|\.cpp\b"),
            ("ruby", r"\bruby\b|\.rb\b"),
            ("php", r"\bphp\b|\.php\b"),
        ]
        for lang, pat in checks:
            if re.search(pat, low):
                return lang
        return "python"

    def _is_code_task_goal(self, goal: str) -> bool:
        g = re.sub(r"\s+", " ", str(goal or "").strip())
        low = g.lower()
        if not low:
            return False
        if re.search(r"\b(write|create|make|build|generate|implement|code|develop)\b.*\b(script|program|function|class|cli|tool|snippet|utility|module)\b", low):
            return True
        if re.search(r"\b(write|create|generate|implement|code)\b.*\b(python|javascript|typescript|bash|shell|golang|rust|java|c\+\+|ruby|php)\b", low):
            return True
        return False

    def _code_file_path(self, goal: str, language: str) -> Path:
        ext = {"python": ".py", "javascript": ".js", "typescript": ".ts", "bash": ".sh", "shell": ".sh",
               "go": ".go", "rust": ".rs", "java": ".java", "c": ".c", "cpp": ".cpp", "ruby": ".rb", "php": ".php"}.get(language, ".py")
        allowed_ext = r"(?:py|js|mjs|ts|sh|go|rs|java|c|cpp|rb|php)"
        m = re.search(r"(?:file(?:name)?|as|named|called|save(?:\s+it)?\s+(?:as|to))\s+[\"'“”]?([~\w./-]+\." + allowed_ext + r")[\"'“”]?", goal, re.I)
        if not m:
            m = re.search(r"([~\w./-]+\." + allowed_ext + r")\b", goal, re.I)
        if m:
            raw = os.path.expanduser(m.group(1).strip("\"'“”"))
            p = Path(raw)
            if not p.is_absolute():
                p = Path.home() / "Documents" / "basejump-projects" / "scripts" / p
            try:
                resolved = str(p.resolve())
            except Exception:
                resolved = str(p)
            home_s = str(Path.home())
            if resolved.startswith(home_s) or resolved.startswith("/tmp/"):
                return p
        slug = re.sub(r"[^a-z0-9]+", "-", str(goal or "script").lower()).strip("-")[:42] or "script"
        return Path.home() / "Documents" / "basejump-projects" / "scripts" / f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}{ext}"

    async def _run_code_task(self, goal: str):
        """Generate a source file with the DeepSeek code model, save it, and optionally run it."""
        language = self._detect_code_language(goal)
        path = self._code_file_path(goal, language)
        self.set_state(status="thinking", action=f"writing {language} code", thought="Using the DeepSeek code model…")
        self.log("thought", f"Using the DeepSeek code model ({self.brain.code_model}) to write {language} code.",
                 detail=f"code · {self.brain.code_model}")
        self.log("action", f"generate {language} code -> {path.name}")
        t0 = time.perf_counter()
        try:
            code = await self.brain.generate_code(goal, language)
        except Exception as exc:
            msg = str(exc).splitlines()[0][:220] if str(exc) else exc.__class__.__name__
            self.log("error", f"DeepSeek code generation failed: {msg}")
            self._finish_task(f"Could not generate the code: {msg}", success=False, kind="error")
            return
        ms = int((time.perf_counter() - t0) * 1000)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(code, encoding="utf-8")
            if language in ("bash", "shell", "python"):
                try:
                    path.chmod(0o755)
                except Exception:
                    pass
        except Exception as exc:
            self.log("error", f"Could not save code file: {str(exc)[:180]}")
            self._finish_task(f"Could not save the generated code: {str(exc)[:160]}", success=False, kind="error")
            return
        self.log("result", f"Generated {len(code):,} chars of {language} code in {ms} ms -> {path}",
                 detail=f"{ms} ms · {self.brain.code_model}")
        run = bool(re.search(r"\b(run|execute|exec|test|compile|launch)\b", goal, re.I))
        if not run:
            self._finish_task(f"Wrote {language} code to {path} with DeepSeek ({len(code):,} chars).", success=True, kind="done")
            return
        interp = {"python": ["python3", str(path)], "javascript": ["node", str(path)],
                  "typescript": ["node", str(path)], "bash": ["bash", str(path)], "shell": ["bash", str(path)],
                  "go": ["go", "run", str(path)], "ruby": ["ruby", str(path)], "php": ["php", str(path)]}.get(language)
        if interp is None:
            self._finish_task(f"Wrote {language} code to {path} with DeepSeek (no auto-runner configured for this language).", success=True, kind="done")
            return
        cmd_display = " ".join(interp)
        self.log("action", f"run {cmd_display}")
        t1 = time.perf_counter()
        try:
            proc = await asyncio.create_subprocess_exec(
                *interp, cwd=str(path.parent), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=30.0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except Exception:
                    pass
                self.log("error", f"{cmd_display} timed out after 30s")
                self._finish_task(f"Wrote {path} with DeepSeek, but running it timed out after 30s.", success=False, kind="error")
                return
            out = out_b.decode("utf-8", "replace").strip()
            err = err_b.decode("utf-8", "replace").strip()
            combined = (out + ("\n" + err if err else "")).strip()
            runtime_ms = int((time.perf_counter() - t1) * 1000)
            self.log("result", f"exit {proc.returncode}: {combined[:320] or '(no output)'}", detail=f"{runtime_ms} ms")
            if proc.returncode == 0:
                summary_out = combined[:240] if combined else "completed successfully (no output)"
                self._finish_task(f"Wrote and ran {path} with DeepSeek: {summary_out}", success=True, kind="done")
            else:
                self.log("error", f"Run failed with exit code {proc.returncode}: {combined[:220]}")
                self._finish_task(f"Wrote {path} with DeepSeek, but running it failed (exit {proc.returncode}): {combined[:200]}",
                                  success=False, kind="error")
        except Exception as exc:
            self.log("error", f"Could not run {path}: {str(exc)[:180]}")
            self._finish_task(f"Wrote {path} with DeepSeek, but could not run it: {str(exc)[:160]}", success=False, kind="error")

    # ---------- webpage / web app builder ----------
    def _is_web_build_goal(self, goal: str) -> bool:
        g = re.sub(r"\s+", " ", str(goal or "").strip())
        low = g.lower()
        if not low or re.match(r"^(?:open|go\s+to|visit|navigate\s+to)\b", low):
            return False
        if not re.search(r"\b(web\s*page|web\s*site|web\s*app|landing\s+page|html\s+(?:page|site|app)|"
                         r"(?:clone|recreate|replicate|copy)\s+(?:of\s+)?(?:this|the|that|a)?\s*(?:web\s*page|web\s*site|page|site))\b", low):
            return False
        return bool(re.search(r"\b(create|build|make|clone|recreate|replicate|copy|rebuild|design|code|write|develop)\b", low))

    def _is_ui_url(self, url: str) -> bool:
        try:
            u = urlparse(url or "")
            b = urlparse(LAB_BASE)
            return f"{u.scheme}://{u.netloc}" == f"{b.scheme}://{b.netloc}" and u.path in ("", "/", "/index.html")
        except Exception:
            return False

    async def _run_web_build_task(self, goal: str):
        """Generate a standalone HTML page/clone, save it to a project folder, serve and preview it in a new tab."""
        if self.mode == "desktop":
            self.mode = "browser"
            self.desktop_window = None
            self.desktop_wid = None
            self.desktop_app = None
            self._desktop_hash = ""
            self.set_state(mode="browser")
        await self.ensure_screencast()
        page_url = page_title = page_text = dom_text = ""
        screenshot = None
        use_ref = bool(re.search(r"\b(clone|recreate|replicate|copy|rebuild|this\s+(?:web\s*page|page|site|website)|current\s+(?:page|site|website))\b", goal, re.I))
        try:
            page = await self.computer.connect()
            snap = await self.computer.observe()
            page_url = str(snap.get("url") or getattr(page, "url", "") or "")
            page_title = str(snap.get("title") or "")
            if use_ref and page_url and not self._is_ui_url(page_url):
                dom_text = format_dom_map(snap, limit=40)
                try:
                    page_text = await self.computer.evaluate_js("() => (document.body && document.body.innerText || '').slice(0, 2800)") or ""
                except Exception:
                    page_text = ""
                try:
                    screenshot = self.computer.latest_shot
                    if not screenshot or not self.computer.latest_shot_ts or time.time() - self.computer.latest_shot_ts > 2.0:
                        data = await asyncio.wait_for(page.screenshot(type="jpeg", quality=78, timeout=10000), timeout=12)
                        screenshot = bytes(data)
                except Exception:
                    screenshot = self.computer.latest_shot
        except Exception:
            pass
        if not use_ref:
            page_url = page_title = page_text = dom_text = ""
            screenshot = None
        label = f'clone of "{page_title or page_url}"' if (use_ref and (page_title or page_url)) else "new webpage"
        self.set_state(status="thinking", action=f"building {label}", thought="Writing a standalone HTML/CSS/JS page with the planner…")
        self.log("thought", f"Building a standalone {label} from scratch with DeepSeek ({self.brain.code_model}).",
                 detail=f"web builder · {self.brain.code_model}")
        self.log("action", f"generate HTML ({label})")
        t0 = time.perf_counter()
        try:
            html = await self.brain.generate_html(
                goal, page_url if use_ref else "", page_title if use_ref else "",
                dom_text if use_ref else "", page_text if use_ref else "", screenshot if use_ref else None,
            )
        except Exception as exc:
            msg = str(exc).splitlines()[0][:220] if str(exc) else exc.__class__.__name__
            self.log("error", f"Web builder failed: {msg}")
            self._finish_task(f"Could not build the page: {msg}", success=False, kind="error")
            return
        gen_ms = int((time.perf_counter() - t0) * 1000)
        projects = Path.home() / "Documents" / "basejump-projects"
        slug = re.sub(r"[^a-z0-9]+", "-", (page_title or "site").lower()).strip("-")[:36] or "site"
        folder = projects / f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            index = folder / "index.html"
            index.write_text(html, encoding="utf-8")
        except Exception as exc:
            self.log("error", f"Could not save generated page: {str(exc)[:180]}")
            self._finish_task(f"Could not save the generated page: {str(exc)[:160]}", success=False, kind="error")
            return
        self.log("result", f"Generated {len(html):,} chars of standalone HTML in {gen_ms} ms -> {index}",
                 detail=f"{gen_ms} ms · {self.brain.code_model}")
        # serve the folder locally on a free loopback port
        port = 0
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            proc = await asyncio.to_thread(
                subprocess.Popen,
                [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1", "--directory", str(folder)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._preview_procs.append(proc)
            url = f"http://127.0.0.1:{port}/index.html"
            self.log("action", f"serve preview {url}")
            ready = False
            for _ in range(25):
                try:
                    with urllib.request.urlopen(url, timeout=0.6) as r:
                        if 200 <= int(getattr(r, "status", 200)) < 400:
                            ready = True
                            break
                except Exception:
                    await asyncio.sleep(0.15)
            self.log("result", f"Preview server {'ready' if ready else 'did not respond'} at {url}.")
            self.log("action", f"open preview tab {url}")
            try:
                res = await asyncio.wait_for(self.computer.execute({"type": "new_tab", "url": url}, step=0), timeout=30.0)
            except asyncio.TimeoutError:
                res = "Error: opening preview tab timed out."
            self.log("result", res)
            try:
                await self._observe_for_planner(force_direct=True)
            except Exception:
                pass
            self._finish_task(f"Built {label}: saved {index} and opened preview at {url}.", success=True, kind="done")
        except Exception as exc:
            self.log("error", f"Preview failed: {str(exc)[:180]}")
            self._finish_task(f"Generated page saved to {index}, but preview failed: {str(exc)[:140]}.", success=True, kind="done")

    def _resolve_app_name(self, name: str) -> dict | None:
        low = re.sub(r"\s+", " ", str(name or "").strip().lower())
        if not low:
            return None
        spec = find_app_spec(low)
        if spec:
            return spec
        m = match_app_goal("open " + low)
        if m and m.get("app"):
            return m["app"]
        return find_desktop_app(low)

    # ---------- local app integrations (TOS Analyzer dashboard) ----------
    def _tos_dir(self) -> Path:
        raw = os.environ.get("TOS_ANALYZER_DIR")
        if raw:
            return Path(raw).expanduser()
        d = Path.home() / "Documents" / "tos-analyzer"
        if not (d / "desktop-app" / "main.py").is_file():
            # fall back to the local desktop entry's Exec path if present
            try:
                desktop_file = Path.home() / ".local" / "share" / "applications" / "tos-analyzer.desktop"
                text = desktop_file.read_text(errors="replace")
                m = re.search(r"cd\s+([^\s&]+)\s+&&", text)
                if m:
                    cand = Path(m.group(1)).expanduser()
                    if (cand / "desktop-app" / "main.py").is_file():
                        return cand
            except Exception:
                pass
        return d

    def _tos_port(self, tos_dir: Path) -> int:
        try:
            cfg = json.loads((tos_dir / "config.json").read_text())
            port = int(cfg.get("port", 8000))
            if 1 <= port <= 65535:
                return port
        except Exception:
            pass
        return 8000

    def _tos_goal_kind(self, goal: str) -> str | None:
        g = re.sub(r"\s+", " ", str(goal or "").strip())
        if not re.search(r"\b(?:tos|toss)[\s-]*analyzer\b", g, re.I):
            return None
        if re.match(
            r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:open|launch|start|show(?:\s+me)?|go\s+to|focus|switch\s+to)\s+"
            r"(?:the\s+|my\s+)?(?:tos|toss)[\s-]*analyzer(?:\s+(?:app|application|dashboard|window|website|web\s*app))?[.!?]*$",
            g, re.I,
        ):
            return "open"
        return "task"

    async def _ensure_tos_analyzer(self) -> tuple[bool, str, str]:
        """Start TOS Analyzer's local server if needed; return (ok, dashboard_url, message)."""
        tos_dir = self._tos_dir()
        main_py = tos_dir / "desktop-app" / "main.py"
        if not main_py.is_file():
            return False, "", f"TOS Analyzer project was not found at {tos_dir} (desktop-app/main.py missing)."
        port = self._tos_port(tos_dir)
        url = f"http://127.0.0.1:{port}"
        health = url + "/api/health"

        def healthy() -> bool:
            try:
                with urllib.request.urlopen(health, timeout=1.2) as r:
                    return 200 <= int(getattr(r, "status", 200)) < 300
            except Exception:
                return False

        if await asyncio.to_thread(healthy):
            return True, url, "already running"
        log_path = Path("/tmp/tos-analyzer.log")
        try:
            logf = open(log_path, "ab")
        except Exception:
            logf = subprocess.DEVNULL
        try:
            proc = await asyncio.to_thread(
                subprocess.Popen,
                [sys.executable, str(main_py), "--no-gui"],
                cwd=str(tos_dir), stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception as exc:
            return False, "", f"Could not start TOS Analyzer: {str(exc)[:160]}"
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if await asyncio.to_thread(healthy):
                return True, url, f"started pid {proc.pid}"
            if proc.poll() is not None:
                break
            await asyncio.sleep(0.35)
        tail = ""
        try:
            tail = log_path.read_text(errors="replace")[-240:].replace("\n", " ")
        except Exception:
            pass
        return False, "", f"TOS Analyzer server did not start on {url}. {tail}".strip()

    def _is_browser_request(self, goal: str) -> bool:
        """Whether the goal clearly targets the browser/Lab rather than the active native app."""
        g = re.sub(r"\s+", " ", str(goal or "").strip())
        if not g:
            return False
        if OPEN_BROWSER_RE.match(g):
            return True
        low = g.lower()
        if re.search(r"https?://|\bwww\.", low):
            return True
        if re.search(r"\b(browser|brave|website|web page|webpage|web search|search the web|tab|url|bookmark)\b", low):
            return True
        plan = plan_fast_task(g, LAB_BASE)
        if plan and plan.get("name") in ("open_url", "web_search", "new_tab", "switch_tab", "close_tab", "back", "reload", "lab_2048", "lab_mail"):
            return True
        if re.match(r"^(?:please\s+|can you\s+|could you\s+)?(?:open|go\s+to|go\s+to\s+the|visit|navigate\s+to|show\s+me)\s+", g, re.I):
            # Unknown "open <thing>" targets are browser/navigation unless a native app is inferred.
            if match_app_goal(g) is None and infer_app_goal(g) is None:
                return True
        return False

    async def _run_task(self, goal: str, task_id: int):
        history: list[str] = []
        next_results: list[str] = []
        max_steps = int(self.state.get("max_steps") or 20)
        current_task = asyncio.current_task()
        try:
            if await self._local_utility(goal):
                return
            # ---- pure close/quit native app goal ----
            close_intent = match_close_app_goal(goal)
            if close_intent is not None:
                await self._run_close_app(close_intent)
                return
            # TOS Analyzer is a local web dashboard; open it in the controlled Brave window.
            tos_kind = self._tos_goal_kind(goal)
            if tos_kind is None and self._is_web_build_goal(goal):
                await self._run_web_build_task(goal)
                return
            if tos_kind is None:
                mentioned_apps = find_mentioned_apps(goal)
                if len(mentioned_apps) >= 2:
                    mission = await self.brain.plan_mission(goal, ", ".join(a.get("name", "") for a in mentioned_apps))
                    if mission and len(mission) >= 2:
                        await self._run_multi_app_task(goal, mission, max_steps)
                        return
            # ---- native desktop app goals (Files, Terminal, Text Editor, Calculator, ...) ----
            app_intent = None if tos_kind else match_app_goal(goal)
            browser_request = True if tos_kind else self._is_browser_request(goal)
            if app_intent is None and not browser_request:
                # Stay in the active native app for follow-up requests (e.g. "write a hello world script"
                # after opening VSCodium), instead of snapping back to the Lab browser page.
                if self.mode == "desktop" and self.desktop_wid and self.desktop_app:
                    try:
                        alive = await asyncio.to_thread(self.desktop.window_info, self.desktop_wid)
                    except Exception:
                        alive = None
                    if alive is not None:
                        app_intent = {"app": self.desktop_app, "pure_open": False, "phrase": "",
                                      "keep_current": True}
                if app_intent is None and self._is_code_task_goal(goal):
                    await self._run_code_task(goal)
                    return
                if app_intent is None:
                    inferred = infer_app_goal(goal)
                    if inferred is not None:
                        app_intent = {"app": inferred, "pure_open": False, "phrase": ""}
            if app_intent is not None:
                handled = await self._run_desktop_task(goal, app_intent, history, next_results, max_steps)
                if handled:
                    return

            was_desktop = self.mode == "desktop"
            if was_desktop:
                self.mode = "browser"
                self.desktop_window = None
                self.desktop_wid = None
                self.desktop_app = None
                self._desktop_hash = ""
                self.set_state(mode="browser")
            await self.ensure_screencast()
            self.brain.begin_task(goal)
            tos_prepped = None
            if tos_kind:
                ok, tos_url, tos_msg = await self._ensure_tos_analyzer()
                if not ok:
                    self.log("error", tos_msg)
                    self._finish_task(tos_msg, success=False, kind="error")
                    return
                is_open = tos_kind == "open"
                self.log(
                    "thought",
                    "Fast local path: open TOS Analyzer dashboard in Basejump Computer (no model call)." if is_open
                    else "Opening the TOS Analyzer dashboard in Basejump Computer for this task.",
                    detail="fast path" if is_open else "tos",
                )
                self.log("action", f"open {tos_url}")
                try:
                    result = await asyncio.wait_for(
                        self.computer.execute({"type": "navigate", "url": tos_url}, step=0), timeout=25.0
                    )
                except asyncio.TimeoutError:
                    result = f"Error: opening {tos_url} timed out."
                self.log("result", result)
                if tos_msg:
                    self.log("system", f"TOS Analyzer server: {tos_msg}.")
                jpeg, info, dom, size = await self._observe_for_planner(force_direct=True)
                if is_open:
                    self.log("result", f'TOS Analyzer dashboard is open: "{info.get("title") or "TOS Analyzer"}" ({tos_url}).')
                    self._finish_task(f"Opened TOS Analyzer at {tos_url}.", success=True, kind="done")
                    return
                tos_prepped = (jpeg, info, dom, size)

            # Pure "open browser / Brave" command: bring the real browser window forward.
            if OPEN_BROWSER_RE.match(re.sub(r"\s+", " ", goal.strip())):
                self.log("thought", "Fast local path: show browser window (no model call).", detail="fast path")
                self.log("action", "focus browser window")
                try:
                    win = await asyncio.to_thread(self.desktop.find_browser_window)
                    if win:
                        await asyncio.to_thread(self.desktop.focus_window, win["id"])
                except Exception:
                    pass
                jpeg, info, dom, size = await self._observe_for_planner(force_direct=True)
                self.log("result", f'Browser is showing {info.get("title") or info.get("url") or "the current page"}.')
                self._finish_task("Browser window is ready.", success=True, kind="done")
                return

            # ---- local reflex layer: instant deterministic routes / curated Lab macros ----
            fast_plan = None if tos_kind else plan_fast_task(goal, LAB_BASE)
            if tos_prepped is not None:
                jpeg, info, dom, size = tos_prepped
            elif fast_plan:
                t0 = time.perf_counter()
                self.log("thought", f"Fast local path: {fast_plan.get('name')} (no model call).", detail="fast path")
                status = await self._execute_fast_plan(fast_plan, 1, history, next_results)
                if status == "done" or status == "stopped" or self._finished:
                    return
                # fallback: continue with the vision planner from the live page state
                jpeg, info, dom, size = await self._observe_for_planner(force_direct=was_desktop)
            else:
                jpeg, info, dom, size = await self._observe_for_planner(force_direct=was_desktop)

            for step in range(1, max_steps + 1):
                if self.cancel_requested:
                    raise BrainCancelled()
                width, height = size if size else Computer.image_size(jpeg)
                shot_path = self._save_shot(jpeg)
                self.set_state(step=step, status="thinking", action="", thought="")
                decision = await self.brain.decide(
                    self._effective_goal(goal), shot_path, width, height, info.get("url", ""), info.get("title", ""),
                    history, LAB_BASE, dom_text=dom, new_results=next_results,
                    tabs_text=self._tabs_text,
                )
                if self.cancel_requested:
                    raise BrainCancelled()
                latency = self.brain.last_latency_ms
                self.state["latency_ms"] = latency
                thought = decision.get("thought") or ""
                if thought:
                    transport = getattr(self.brain, "last_transport", "")
                    if transport == "direct":
                        mode = "direct stream"
                    elif transport.startswith("cli-continued") or self.brain.last_session_continuing:
                        mode = "continued session"
                    else:
                        mode = "fresh session"
                    self.log("thought", thought, detail=f"{latency} ms · {mode}")
                    self.set_state(thought=thought)
                if decision.get("done"):
                    summary = decision.get("summary") or "Done."
                    promise = f"{decision.get('thought') or ''} {summary}"
                    if not history and (re.search(r"\b(i['’]ll|i will|i'm going to|i am going to|let me|i need to|i should|i must|next,? i)\b", promise, re.I)
                                        or re.search(r"\b(not open yet|need to select|i can't|i cannot|unable to)\b", summary, re.I)):
                        self.log("warn", "Planner only announced an action — asking it to actually perform it.")
                        next_results = ["You ended the task without taking any action. Perform the requested actions now; do not just announce them."]
                        jpeg, info, dom, size = await self._observe_for_planner(need_new_after_seq=self.computer.latest_shot_seq)
                        continue
                    self._finish_task(summary, success=True, kind="done")
                    return
                actions = decision.get("actions") or []
                if not actions:
                    next_results = ["The planner returned no actions; look again and decide the next step."]
                    jpeg, info, dom, size = await self._observe_for_planner(need_new_after_seq=self.computer.latest_shot_seq)
                    continue
                next_results = []
                seq_before = self.computer.latest_shot_seq
                batch_url = self.computer.page.url if self.computer.page is not None else info.get("url", "")
                planned = len(actions)
                for idx, action in enumerate(actions):
                    if self.cancel_requested:
                        raise BrainCancelled()
                    desc = Computer.describe_action(action)
                    if str(action.get("type") or "").lower() in ("annotate", "overlay"):
                        self.set_state(status="acting", action=desc)
                        self.log("action", desc)
                        result = await self._handle_overlay_action(action, info, size, False)
                        self.log("result", result)
                        line = f"Step {step}: {desc} -> {result}"
                        history.append(line)
                        if len(history) > 24:
                            history[:] = history[-24:]
                        next_results.append(line)
                        continue
                    ok = await self._run_one_action(action, desc, step, history, next_results)
                    if not ok:
                        return
                    # If a click opened a new URL or the planner changed tabs, re-observe before continuing.
                    try:
                        cur_page = self.computer.page
                        cur_url = cur_page.url if cur_page is not None and not cur_page.is_closed() else batch_url
                    except Exception:
                        cur_url = batch_url
                    is_tab_or_nav = str(action.get("type") or "").lower() in ("new_tab", "switch_tab", "close_tab", "navigate", "go_back", "reload")
                    if idx < planned - 1 and ((cur_url and batch_url and cur_url != batch_url) or is_tab_or_nav):
                        note = f"Stopped the remaining {planned - idx - 1} planned action(s) to look at the changed tab/page first."
                        self.log("warn", note)
                        next_results.append(note)
                        break
                if self.cancel_requested:
                    raise BrainCancelled()
                jpeg, info, dom, size = await self._observe_for_planner(need_new_after_seq=seq_before)
            summary = f"Stopped after {max_steps} steps. Tell me to continue if you want me to keep going."
            self._finish_task(summary, success=False, kind="limit")
        except (BrainCancelled, asyncio.CancelledError):
            self._finish_task("Stopped.", success=False, kind="stopped")
        except Exception as exc:
            if self.cancel_requested:
                self._finish_task("Stopped.", success=False, kind="stopped")
            else:
                msg = str(exc).splitlines()[0][:240] if str(exc) else exc.__class__.__name__
                self.log("error", f"{type(exc).__name__}: {msg}")
                self._finish_task(f"I hit an error: {msg}", success=False, kind="error")
        finally:
            leftover = []
            if len(self.steers) > self._steers_used:
                leftover = self.steers[self._steers_used:]
                self._steers_used = len(self.steers)
            if self._task is current_task:
                self._task = None
            if not self._finished:
                self._finish_task("Task ended.", success=False, kind="error")
            if leftover and not self.cancel_requested:
                self.steers = []
                self._steers_used = 0
                asyncio.get_running_loop().create_task(self.submit_task("\n".join(leftover), source="steer"))

    # ---------- settings / reset ----------
    def set_settings(self, approval_enabled=None, tts_enabled=None, max_steps=None,
                     mouse_speed=None, overlay_bg=None, overlay_fg=None,
                     model=None, code_model=None):
        changes = {}
        if approval_enabled is not None:
            changes["approval_enabled"] = bool(approval_enabled)
        if tts_enabled is not None:
            changes["tts_enabled"] = bool(tts_enabled)
        if max_steps is not None:
            try:
                changes["max_steps"] = max(1, min(60, int(max_steps)))
            except Exception:
                pass
        if mouse_speed is not None:
            val = str(mouse_speed).strip().lower()
            val = {"slower": "slow", "slow": "slow", "medium": "normal", "normal": "normal",
                   "faster": "fast", "fast": "fast"}.get(val)
            if val:
                changes["mouse_speed"] = val
                self.computer.mouse_speed = val
                self.desktop.mouse_speed = val
        if overlay_bg is not None:
            c = self._parse_ui_color(str(overlay_bg))
            if c:
                changes["overlay_bg"] = c
        if overlay_fg is not None:
            c = self._parse_ui_color(str(overlay_fg))
            if c:
                changes["overlay_fg"] = c
        def price_suffix(model_id: str) -> str:
            info = MODEL_BY_ID.get(model_id) or {}
            short = info.get("price_short")
            if not short:
                return ""
            return " (Free)" if short == "Free" else f" (${short[1:]} per 1M)" if short.startswith("$") else f" ({short})"

        if model is not None:
            try:
                chosen = find_model_choice(str(model)) or (str(model).strip() if "/" in str(model) else None)
                if chosen:
                    raw = self.brain.set_model(chosen)
                    changes["model"] = raw
                    self.log("system", f"Vision planner model switched to {raw}{price_suffix(raw)}.")
            except Exception as exc:
                self.log("warn", f"Could not switch planner model: {str(exc)[:120]}")
        if code_model is not None:
            try:
                chosen = find_model_choice(str(code_model)) or (str(code_model).strip() if "/" in str(code_model) else None)
                if chosen:
                    raw = self.brain.set_code_model(chosen)
                    changes["code_model"] = raw
                    self.log("system", f"Code model switched to {raw}{price_suffix(raw)}.")
            except Exception as exc:
                self.log("warn", f"Could not switch code model: {str(exc)[:120]}")
        if changes:
            self.set_state(**changes)
        return self.snapshot()

    async def reset_computer(self) -> tuple[bool, str]:
        if self.running:
            return False, "Basejump is busy. Press Stop first."
        try:
            if self.mode == "desktop":
                self.mode = "browser"
                self.desktop_window = None
                self.desktop_wid = None
                self.desktop_app = None
                self._desktop_hash = ""
                self.set_state(mode="browser")
            seq_before = self.computer.latest_shot_seq
            info = await self.computer.prepare_home()
            self.set_state(page={"url": info.get("url", ""), "title": info.get("title", "")})
            await self._refresh_tabs()
            self.log("system", "Opened the Basejump Lab home page.")
            try:
                if not self.computer._screencast_running:
                    await self.computer.start_screencast()
                if self.computer._screencast_running:
                    await self.computer.wait_stream_frame(seq_before, timeout=0.4)
                    jpeg, ts, seq, size = self.computer.latest_stream_frame()
                    if jpeg is not None:
                        self._store_direct_frame(jpeg, ts, size)
                        self._publish_frame_event(ts, size, force=True)
                    else:
                        await self._fallback_sync_frame(quality=68, publish=True)
                else:
                    await asyncio.wait_for(self._fallback_sync_frame(quality=68, publish=True), timeout=5)
            except Exception:
                pass
            return True, "Lab opened"
        except Exception as exc:
            return False, f"Could not reach Basejump Computer: {str(exc).splitlines()[0][:140]}"
