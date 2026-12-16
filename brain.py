"""Vision planner backed by DeepSeek V4.1 Flash (fast) through OpenCode Go.
Calls the local `opencode run` CLI with the latest real browser screenshot attached,
and asks for one strict JSON decision containing a short batch of browser actions."""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path

DEFAULT_MODEL = "opencode-go/deepseek-v4.1-flash-fast"
ALLOWED_ACTIONS = {
    "click", "double_click", "right_click", "move", "drag", "scroll",
    "type", "key", "wait", "navigate", "go_back", "reload",
}
MAX_ACTIONS = 6


class BrainError(RuntimeError):
    pass


class BrainCancelled(RuntimeError):
    pass


def build_prompt(goal: str, url: str, title: str, width: int, height: int,
                 history: list[str], lab_base: str) -> str:
    hist = "\n".join(f"- {h}" for h in history[-12:]) if history else "(none yet)"
    return f"""You are Skydive, a real computer-use agent controlling a real Brave browser window on Linux.
You can SEE the attached screenshot of the current page. Image size: {width} x {height} pixels.
All click/drag/scroll coordinates MUST be pixel coordinates in THIS screenshot (origin top-left).

USER GOAL:
{goal}

CURRENT PAGE: {url}
PAGE TITLE: {title}

WHAT HAS HAPPENED SO FAR:
{hist}

LOCAL LAB APPS (use these when the user mentions 2048, Mail, Notes, or Lab):
- Lab home: {lab_base}/lab/
- 2048 game: {lab_base}/lab/2048.html  (click "New Game" then use arrow keys)
- Local Mail: {lab_base}/lab/mail.html  (click Compose, pick a contact chip or type a recipient, fill Subject and Message, click Send)
- Local Notes: {lab_base}/lab/notes.html  (fill title/body, click Save Note)
Other websites are allowed too (use navigate with a full http/https URL).

ACTIONS you can put in "actions" (execute in order, max {MAX_ACTIONS} per reply):
- {{"type":"click","x":123,"y":456}}           left click
- {{"type":"double_click","x":123,"y":456}}    double click
- {{"type":"move","x":123,"y":456}}            hover
- {{"type":"drag","x1":100,"y1":100,"x2":400,"y2":300}}   drag
- {{"type":"scroll","x":600,"y":400,"dy":420}} scroll (positive dy = down)
- {{"type":"type","text":"hello"}}             type text into the focused field (click the field first)
- {{"type":"key","key":"Enter"}}               press a key (Enter, Tab, Escape, Backspace, ArrowLeft, ArrowRight, ArrowUp, ArrowDown, Control+A, Control+L, etc.)
- {{"type":"navigate","url":"https://..."}}    open a URL in this tab
- {{"type":"wait","ms":800}}                   wait briefly
Click a field before typing. To replace existing text in a field: click the field, key Control+A, then type. Press Tab or click the next field to move on.

REPLY FORMAT: reply with ONLY one JSON object, no markdown fences and no extra text.
While working:
{{"thought":"one short sentence","actions":[{{"type":"click","x":10,"y":20}}, ...]}}
When the goal is complete:
{{"done":true,"summary":"one short sentence reporting what was done (include key visible facts like scores or confirmation text)"}}

RULES:
- Do not use any tools, shell, or external knowledge of the page's DOM. Decide only from the screenshot and history.
- On an unfamiliar page, use 1-2 actions and look again. For repeated keys (e.g. arrow moves in 2048) you may batch up to {MAX_ACTIONS} key actions.
- After navigating to a new page, stop there and wait for the next screenshot (do not batch keys with navigate).
- If a click does not seem to change anything, adjust coordinates using the latest screenshot.
- If a high-impact button like Send is pending user approval, never click it again automatically; the system handles approvals.
- Finish with done=true as soon as the goal is achieved (or if it is truly impossible and explain why in the summary)."""


def strip_to_json(text: str):
    """Return the first valid JSON object found in model text."""
    if not text:
        return None
    t = text.strip()
    fences = re.findall(r"```(?:json)?\s*(.*?)```", t, flags=re.S | re.I)
    candidates = [m.strip() for m in fences] + [t]
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    # brace scanning that respects quoted strings
    for start in [m.start() for m in re.finditer(r"\{", t)]:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(t)):
            ch = t[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    frag = t[start:i + 1]
                    try:
                        obj = json.loads(frag)
                        if isinstance(obj, dict):
                            return obj
                    except Exception:
                        pass
                    break
    return None


def normalize_decision(raw_obj) -> dict | None:
    if not isinstance(raw_obj, dict):
        return None
    thought = str(raw_obj.get("thought") or raw_obj.get("reason") or "").strip()[:600]
    if raw_obj.get("done") is True:
        summary = str(raw_obj.get("summary") or raw_obj.get("say") or "Done.").strip()[:500]
        return {"done": True, "summary": summary or "Done.", "thought": thought}
    actions = raw_obj.get("actions")
    if actions is None and "action" in raw_obj:
        if isinstance(raw_obj.get("action"), dict):
            actions = [raw_obj.get("action")]
        elif isinstance(raw_obj.get("action"), list):
            actions = raw_obj.get("action")
    if actions is None and isinstance(raw_obj.get("type"), str):
        actions = [raw_obj]
    if not isinstance(actions, list):
        return None
    clean = []
    for a in actions:
        if not isinstance(a, dict) or not isinstance(a.get("type"), str):
            continue
        a = dict(a)
        a["type"] = a["type"].strip().lower().replace(" ", "_")
        if a["type"] == "done":
            continue
        clean.append(a)
        if len(clean) >= MAX_ACTIONS:
            break
    if not clean:
        if raw_obj.get("summary"):
            return {"done": True, "summary": str(raw_obj.get("summary"))[:500], "thought": thought}
        return None
    return {"done": False, "thought": thought, "actions": clean}


class Brain:
    def __init__(self, model: str | None = None, opencode_bin: str | None = None, timeout: float = 65.0):
        self.model = model or os.environ.get("SKYDIVE_MODEL") or DEFAULT_MODEL
        self.opencode = opencode_bin or os.environ.get("OPENCODE_BIN") or str(Path.home() / ".opencode/bin/opencode")
        self.timeout = float(os.environ.get("SKYDIVE_BRAIN_TIMEOUT", timeout))
        self.cwd = Path(os.environ.get("SKYDIVE_BRAIN_CWD", "/tmp/opencode/skydive-brain"))
        self.cwd.mkdir(parents=True, exist_ok=True)
        self._proc: asyncio.subprocess.Process | None = None
        self.last_latency_ms = 0

    async def cancel(self):
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    async def _invoke(self, prompt: str, shot_path: str) -> str:
        env = os.environ.copy()
        env["PATH"] = f"{Path.home()}/.local/bin:{Path.home()}/.opencode/bin:{env.get('PATH', '')}"
        cmd = [
            self.opencode, "run",
            "-m", self.model,
            "--format", "json",
            "--title", "skydive-linux-step",
            "--file", shot_path,
            prompt,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(self.cwd), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        self._proc = proc
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            raise BrainError(f"planner timed out after {int(self.timeout)}s")
        except asyncio.CancelledError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            raise
        finally:
            if self._proc is proc:
                self._proc = None
        out = stdout.decode("utf-8", "replace")
        err = stderr.decode("utf-8", "replace")
        text_parts, error_parts = [], []
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            typ = obj.get("type")
            part = obj.get("part") or {}
            if typ == "text":
                text_parts.append(str(part.get("text") or ""))
            elif typ == "error":
                msg = part.get("message") or part.get("error") or "planner error"
                if isinstance(msg, dict):
                    msg = msg.get("data", {}).get("message") if isinstance(msg.get("data"), dict) else str(msg)
                error_parts.append(str(msg))
        text = "\n".join(text_parts).strip()
        if not text:
            # CLI can fail before emitting JSON events (auth, quota, etc.)
            tail = (err or out).strip().splitlines()[-3:]
            detail = " | ".join(error_parts) if error_parts else " | ".join(tail)
            raise BrainError(f"OpenCode Go returned no text: {detail[:300]}")
        return text

    async def decide(self, goal: str, shot_path: str, width: int, height: int,
                     url: str, title: str, history: list[str], lab_base: str) -> dict:
        prompt = build_prompt(goal, url, title, width, height, history, lab_base)
        error_note = ""
        started = time.monotonic()
        for attempt in range(2):
            full_prompt = prompt if not error_note else (
                "Your previous reply could not be parsed. Reply with ONLY a valid JSON object matching the required format.\n\n"
                + prompt
            )
            text = await self._invoke(full_prompt, shot_path)
            decision = normalize_decision(strip_to_json(text))
            if decision is not None:
                self.last_latency_ms = int((time.monotonic() - started) * 1000)
                return decision
            error_note = f"unparseable output: {text[:160]}"
        raise BrainError("planner did not return valid JSON")
