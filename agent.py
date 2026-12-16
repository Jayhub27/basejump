"""Skydive Linux orchestrator: runs observe -> think -> act loops on the real browser,
streams frames/state to the UI over SSE, and pauses for approval before high-impact actions."""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from pathlib import Path

from brain import Brain, BrainCancelled, BrainError
from computer import Computer, LAB_BASE

SHOT_PATH = Path("/tmp/opencode/skydive_step.jpg")
MAX_LOGS = 160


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
            "model": self.brain.model,
            "latency_ms": 0,
            "updated_at": time.time(),
        }
        self._idle_capture_busy = False

    # ---------- state + logs ----------
    def snapshot(self) -> dict:
        s = dict(self.state)
        s["pending"] = dict(s["pending"]) if s.get("pending") else None
        s["page"] = dict(s.get("page") or {})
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

    # ---------- frames ----------
    def _publish_frame(self, jpeg: bytes | None = None, publish: bool = True):
        if jpeg is not None:
            self.latest_frame = jpeg
            self.frame_ts = time.time()
            try:
                self.frame_size = Computer.image_size(jpeg)
            except Exception:
                pass
        if self.latest_frame is None:
            return
        if publish:
            self.bus.publish({
                "type": "frame",
                "ts": self.frame_ts,
                "width": self.frame_size[0] if self.frame_size else 0,
                "height": self.frame_size[1] if self.frame_size else 0,
            })

    async def _sync_frame(self, quality: int = 72, publish: bool = True) -> tuple[bytes, dict]:
        jpeg = await self.computer.screenshot(quality=quality)
        self.latest_frame = jpeg
        self.frame_ts = time.time()
        try:
            self.frame_size = Computer.image_size(jpeg)
        except Exception:
            pass
        info = await self.computer.page_info()
        if info != self.state.get("page"):
            self.set_state(page=info)
        if publish:
            self.bus.publish({
                "type": "frame",
                "ts": self.frame_ts,
                "width": self.frame_size[0] if self.frame_size else 0,
                "height": self.frame_size[1] if self.frame_size else 0,
            })
        return jpeg, info

    async def capture_idle_frame(self, publish: bool = True):
        """Refresh the live mirror when nobody is driving a task."""
        if self.running or self._idle_capture_busy:
            return
        if not self.bus.clients and not publish:
            return
        self._idle_capture_busy = True
        try:
            await self._sync_frame(quality=70, publish=publish)
        except Exception:
            pass
        finally:
            self._idle_capture_busy = False

    # ---------- startup ----------
    async def startup(self):
        try:
            await self.computer.connect()
            info = await self.computer.page_info()
            self.set_state(page={"url": info.get("url", ""), "title": info.get("title", "")})
            self.log("system", "Skydive Linux ready. I can see and control the real Brave window on this machine.")
        except Exception as exc:
            self.log("warn", f"Waiting for the Skydive Computer browser ({str(exc).splitlines()[0][:120]}). Is the Brave window running on port 9223?")
        asyncio.create_task(self._startup_frame())

    async def _startup_frame(self):
        # Runs after uvicorn is accepting connections. Start every Skydive session on the local Lab
        # home so the agent always begins from a known page, and refresh the mirror.
        await asyncio.sleep(1.2)
        for _ in range(20):
            try:
                info = await self.computer.prepare_home()
                self.set_state(page={"url": info.get("url", ""), "title": info.get("title", "")})
                try:
                    await self._sync_frame(quality=70, publish=True)
                except Exception:
                    pass
                return
            except Exception:
                await asyncio.sleep(1.0)

    # ---------- approval ----------
    async def _request_approval(self, label: str, action: dict) -> bool:
        loop = asyncio.get_running_loop()
        f = loop.create_future()
        self._approval_future = f
        pending = {
            "id": uuid.uuid4().hex[:8],
            "text": f"Allow Skydive to {label}?",
            "detail": "Ask before high-impact actions is on. Approve to run this action, or Cancel to stop.",
            "label": label,
        }
        self.log("approval", f"Waiting for your approval to {label}")
        self.set_state(status="waiting_approval", pending=pending, action=label, thought="")
        try:
            return await f
        finally:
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
            return False, "Skydive is busy. Press Stop first, then try again."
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
        if not self.running and self._task is None:
            return
        self.cancel_requested = True
        self.set_state(status="stopping")
        if self._approval_future is not None and not self._approval_future.done():
            self._approval_future.set_result(False)
        try:
            await self.brain.cancel()
        except Exception:
            pass
        task = self._task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except Exception:
                pass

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

    async def _run_task(self, goal: str, task_id: int):
        history: list[str] = []
        max_steps = int(self.state.get("max_steps") or 20)
        try:
            jpeg, info = await self._sync_frame(quality=74, publish=True)
            for step in range(1, max_steps + 1):
                if self.cancel_requested:
                    raise BrainCancelled()
                info = await self.computer.page_info()
                if info != self.state.get("page"):
                    self.set_state(page=info)
                jpeg, info = await self._sync_frame(quality=74, publish=True)
                width, height = Computer.image_size(jpeg)
                shot_path = self._save_shot(jpeg)
                self.set_state(step=step, status="thinking", action="", thought="")
                decision = await self.brain.decide(
                    goal, shot_path, width, height, info.get("url", ""), info.get("title", ""), history, LAB_BASE,
                )
                if self.cancel_requested:
                    raise BrainCancelled()
                self.state["latency_ms"] = self.brain.last_latency_ms
                thought = decision.get("thought") or ""
                if thought:
                    self.log("thought", thought, detail=f"{self.brain.last_latency_ms} ms")
                    self.set_state(thought=thought)
                if decision.get("done"):
                    summary = decision.get("summary") or "Done."
                    self._finish_task(summary, success=True, kind="done")
                    return
                actions = decision.get("actions") or []
                for action in actions:
                    if self.cancel_requested:
                        raise BrainCancelled()
                    desc = Computer.describe_action(action)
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
                            return
                        self.log("approval", f"Approved: {label}")
                        self.set_state(pending=None, status="acting")
                    self.set_state(status="acting", action=desc)
                    self.log("action", desc)
                    result = await self.computer.execute(action, step=step)
                    self.log("result", result)
                    history.append(f"Step {step}: {desc} -> {result}")
                    if len(history) > 24:
                        history = history[-24:]
                    # Capture the new real screen after each action so the user sees progress.
                    try:
                        await self._sync_frame(quality=72, publish=True)
                    except Exception:
                        pass
                await asyncio.sleep(0.12)
            summary = f"Stopped after {max_steps} steps. Tell me to continue if you want me to keep going."
            self._finish_task(summary, success=False, kind="limit")
        except BrainCancelled:
            self._finish_task("Stopped.", success=False, kind="stopped")
        except asyncio.CancelledError:
            self._finish_task("Stopped.", success=False, kind="stopped")
        except Exception as exc:
            if self.cancel_requested:
                self._finish_task("Stopped.", success=False, kind="stopped")
            else:
                msg = str(exc).splitlines()[0][:240] if str(exc) else exc.__class__.__name__
                self.log("error", f"{type(exc).__name__}: {msg}")
                self._finish_task(f"I hit an error: {msg}", success=False, kind="error")
        finally:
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
            return False, "Skydive is busy. Press Stop first."
        try:
            info = await self.computer.prepare_home()
            self.set_state(page={"url": info.get("url", ""), "title": info.get("title", "")})
            self.log("system", "Opened the Skydive Lab home page.")
            try:
                await asyncio.wait_for(self._sync_frame(quality=72, publish=True), timeout=8)
            except Exception:
                pass
            return True, "Lab opened"
        except Exception as exc:
            return False, f"Could not reach Skydive Computer: {str(exc).splitlines()[0][:140]}"
