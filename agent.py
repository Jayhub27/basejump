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
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

from brain import Brain, BrainCancelled, BrainError
from computer import Computer, LAB_BASE, format_dom_map, format_tabs
from desktop import Desktop, find_app_spec, infer_app_goal, match_app_goal, match_close_app_goal
from fastpath import plan_fast_task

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
            "latency_ms": 0,
            "updated_at": time.time(),
        }

    # ---------- state + logs ----------
    def snapshot(self) -> dict:
        s = dict(self.state)
        s["pending"] = dict(s["pending"]) if s.get("pending") else None
        s["page"] = dict(s.get("page") or {})
        s["tabs"] = [dict(t) for t in (s.get("tabs") or [])]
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
                        info = {"url": "", "title": ""}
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
                    self.log("error", f"Could not open {app['name']}: {err}")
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
                self.log("error", f"Could not open {app['name']}: {err}")
                self._finish_task(f"Could not open {app['name']}: {err}", success=False, kind="error")
                return True
            self.log("result", f'Focused {app["name"]} window.')
        self.brain.begin_task(goal)
        jpeg, info, dom, size = await self._desktop_observe(publish=True)

        for step in range(1, max_steps + 1):
            if self.cancel_requested:
                raise BrainCancelled()
            width, height = size if size else Computer.image_size(jpeg)
            shot_path = self._save_shot(jpeg)
            self.set_state(step=step, status="thinking", action="", thought="")
            decision = await self.brain.decide(
                goal, shot_path, width, height, info.get("url", ""), info.get("title", ""),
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
            return False, "Basejump is busy. Press Stop first, then try again."
        self.cancel_requested = False
        self._finished = False
        self.running = True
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
        self.set_state(status="acting", action=desc)
        self.log("action", desc)
        result = await self.computer.execute(action, step=step)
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
            # ---- pure close/quit native app goal ----
            close_intent = match_close_app_goal(goal)
            if close_intent is not None:
                await self._run_close_app(close_intent)
                return
            # ---- native desktop app goals (Files, Terminal, Text Editor, Calculator, ...) ----
            app_intent = match_app_goal(goal)
            browser_request = self._is_browser_request(goal)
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
            fast_plan = plan_fast_task(goal, LAB_BASE)
            if fast_plan:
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
                    goal, shot_path, width, height, info.get("url", ""), info.get("title", ""),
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
            if self._task is current_task:
                self._task = None
            if not self._finished:
                self._finish_task("Task ended.", success=False, kind="error")

    # ---------- settings / reset ----------
    def set_settings(self, approval_enabled=None, tts_enabled=None, max_steps=None):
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
