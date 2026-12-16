"""Real browser computer: controls a dedicated Brave window over the Chrome DevTools Protocol.
Every screenshot is real pixels; every click/key/type is real browser input."""
from __future__ import annotations

import asyncio
import io
import os
import re
import time
from typing import Any
from urllib.parse import urlparse

from PIL import Image
from playwright.async_api import async_playwright

LAB_BASE = os.environ.get("SKYDIVE_LAB_BASE", "http://127.0.0.1:4180").rstrip("/")
CDP_URL = os.environ.get("SKYDIVE_CDP_URL", "http://127.0.0.1:9223").rstrip("/")

UI_ORIGIN = LAB_BASE
RISK_RE = re.compile(
    r"^(send\b|send now\b|pay\b|buy\b|purchase\b|delete\b|remove\b|confirm\b|submit\b|"
    r"order\b|transfer\b|place order\b|checkout\b|check out\b|publish\b|post\b|tweet\b|"
    r"donate\b|subscribe\b|log in\b|sign in\b|book now\b|book\b|schedule\b|reply\s*&\s*send\b|save\s*&\s*send\b)",
    re.I,
)

KEY_NAMES = {
    "return": "Enter", "esc": "Escape", "del": "Delete", "ins": "Insert",
    "ctrl": "Control", "cmd": "Meta", "command": "Meta", "option": "Alt",
    "spacebar": "Space", "space": "Space", "enter": "Enter", "tab": "Tab",
    "backspace": "Backspace", "delete": "Delete", "escape": "Escape",
    "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
    "arrowup": "ArrowUp", "arrowdown": "ArrowDown", "arrowleft": "ArrowLeft", "arrowright": "ArrowRight",
    "pageup": "PageUp", "pagedown": "PageDown", "home": "Home", "end": "End",
}


def normalize_key(raw: str) -> str:
    raw = str(raw or "").strip()
    if not raw:
        return "Enter"
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    out = []
    for i, part in enumerate(parts):
        low = part.lower()
        is_last = i == len(parts) - 1
        if low in KEY_NAMES:
            out.append(KEY_NAMES[low])
        elif is_last and len(part) == 1:
            out.append(part.upper() if part.isalpha() else part)
        elif len(part) == 1:
            out.append(part.upper() if part.isalpha() else part)
        else:
            out.append(part)
    return "+".join(out)


def normalize_url(raw: str) -> str | None:
    url = str(raw or "").strip().strip('"').strip("'")
    if not url:
        return None
    if url.startswith("//"):
        url = "https:" + url
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url):
        url = "https://" + url
    scheme = url.split(":", 1)[0].lower()
    if scheme not in ("http", "https"):
        return None
    return url


def safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(round(float(v)))
    except Exception:
        return default


class Computer:
    def __init__(self):
        self._pw = None
        self.browser = None
        self.context = None
        self.page = None
        self.lock = asyncio.Lock()

    @property
    def lab_home(self) -> str:
        return f"{LAB_BASE}/lab/"

    @staticmethod
    def _is_ui_page(page) -> bool:
        """The Skydive console (served at / or /index.html) must never be mistaken for the target page.
        Lab apps share the same origin under /lab/, so they must remain valid targets."""
        try:
            u = urlparse(page.url or "")
            base = urlparse(LAB_BASE)
            if f"{u.scheme}://{u.netloc}" != f"{base.scheme}://{base.netloc}":
                return False
            return u.path in ("", "/", "/index.html")
        except Exception:
            return False

    def _pick_page(self):
        if not self.context:
            return None
        pages = [p for p in self.context.pages if not p.is_closed()]
        candidates = [
            p for p in pages
            if not self._is_ui_page(p) and not p.url.startswith("devtools://") and not p.url.startswith("chrome-extension://")
        ]
        if self.page is not None and not self.page.is_closed() and self.page in candidates:
            return self.page
        return candidates[-1] if candidates else (pages[-1] if pages else None)

    async def connect(self):
        """Connect over CDP (or reuse an existing connection). Returns the active page."""
        async with self.lock:
            return await self._ensure_locked()

    async def _ensure_locked(self):
        if self.browser is not None:
            try:
                if self.browser.is_connected():
                    self.page = self._pick_page()
                    if self.page is None and self.context is not None:
                        self.page = await self.context.new_page()
                    if self.page is not None:
                        return self.page
            except Exception:
                pass
            # Drop the stale connection without closing the real browser.
            try:
                if self._pw is not None:
                    await asyncio.wait_for(self._pw.stop(), timeout=3)
            except Exception:
                pass
            self._pw = self.browser = self.context = self.page = None
        self._pw = await async_playwright().start()
        self.browser = await self._pw.chromium.connect_over_cdp(CDP_URL, timeout=15000)
        if not self.browser.contexts:
            raise RuntimeError("Brave is connected but has no browser context")
        self.context = self.browser.contexts[0]
        self.page = self._pick_page()
        if self.page is None:
            self.page = await self.context.new_page()
        return self.page

    async def screenshot(self, quality: int = 72) -> bytes:
        async with self.lock:
            page = await self._ensure_locked()
            data = await page.screenshot(type="jpeg", quality=quality, timeout=20000)
            return bytes(data)

    @staticmethod
    def image_size(jpeg: bytes) -> tuple[int, int]:
        with Image.open(io.BytesIO(jpeg)) as im:
            return im.size

    async def page_info(self) -> dict:
        async with self.lock:
            page = await self._ensure_locked()
            url, title = page.url, ""
            try:
                title = await asyncio.wait_for(page.title(), timeout=3)
            except Exception:
                pass
            return {"url": url, "title": title}

    async def open_lab_home(self):
        async with self.lock:
            page = await self._ensure_locked()
            await page.goto(self.lab_home, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(0.7)
            return {"url": page.url, "title": "Skydive Lab — Local Computer"}

    async def prepare_home(self):
        """Reset the dedicated target browser to exactly one page: Skydive Lab home.
        Closes any restored/leftover tabs so the agent never acts on an unexpected tab."""
        async with self.lock:
            page = await self._ensure_locked()
            for other in list(self.context.pages):
                if other is page or other.is_closed():
                    continue
                try:
                    await asyncio.wait_for(other.close(), timeout=4)
                except Exception:
                    pass
            self.page = page
            await page.goto(self.lab_home, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(0.7)
            return {"url": page.url, "title": "Skydive Lab — Local Computer"}

    async def assess_risk(self, action: dict) -> tuple[bool, str]:
        """Inspect the page around the target of an action to decide whether it is high-impact."""
        atype = str(action.get("type") or "").lower()
        if atype not in ("click", "double_click", "right_click", "key"):
            return False, ""
        async with self.lock:
            try:
                page = await self._ensure_locked()
                if atype == "key":
                    key = normalize_key(action.get("key", ""))
                    if not any(k in key for k in ("Enter", "Space")):
                        return False, ""
                    info = await page.evaluate(
                        """() => {
                          const el = document.activeElement;
                          if (!el) return null;
                          const btn = el.closest('form')?.querySelector('button[type=submit],input[type=submit],button:not([type])');
                          return {
                            tag: el.tagName,
                            own: ((el.innerText || el.value || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '')).trim().slice(0, 120),
                            btn: btn ? ((btn.innerText || btn.value || '') + ' ' + (btn.getAttribute('aria-label') || '')).trim().slice(0, 120) : ''
                          };
                        }"""
                    )
                    if not info:
                        return False, ""
                    own, btn = info.get("own", "").strip(), info.get("btn", "").strip()
                    if info.get("tag") in ("BUTTON", "A") and len(own) <= 48 and RISK_RE.search(own):
                        return True, f'press {key} on "{own[:60]}"'
                    if btn and len(btn) <= 60 and RISK_RE.search(btn):
                        return True, f'press {key} (submits "{btn[:60]}")'
                    return False, ""
                x, y = safe_int(action.get("x"), -1), safe_int(action.get("y"), -1)
                info = await page.evaluate(
                    """([x, y]) => {
                      const el = document.elementFromPoint(x, y);
                      if (!el) return null;
                      const getText = (n) => ((n.innerText || n.value || '') + ' ' + (n.getAttribute('aria-label') || '') + ' ' + (n.getAttribute('title') || '') + ' ' + (n.getAttribute('alt') || '')).replace(/\\s+/g, ' ').trim();
                      let interactive = null;
                      let n = el;
                      for (let i = 0; i < 5 && n; i++) {
                        if (n.tagName === 'BUTTON' || n.tagName === 'A' || n.getAttribute('role') === 'button' || n.getAttribute('role') === 'link' || (n.tagName === 'INPUT' && ['submit', 'button'].includes((n.type || '').toLowerCase()))) { interactive = n; break; }
                        n = n.parentElement;
                      }
                      if (interactive) return { kind: 'interactive', text: getText(interactive).slice(0, 160) };
                      return { kind: 'plain', text: ((el.innerText || el.value || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '')).replace(/\\s+/g, ' ').trim().slice(0, 80) };
                    }""",
                    [x, y],
                )
                if not info:
                    return False, ""
                text = info.get("text", "").strip()
                # Only short action labels count. Long anchor cards (e.g. a whole app card whose
                # description mentions "send") must not look like high-impact buttons.
                limit = 48 if info.get("kind") == "interactive" else 32
                if len(text) <= limit and RISK_RE.search(text.lstrip(" →↗➤✈…")):
                    return True, f'click "{text[:60]}"'
                return False, ""
            except Exception:
                return False, ""

    @staticmethod
    def describe_action(action: dict) -> str:
        t = str(action.get("type") or "").lower()
        if t in ("click", "double_click", "right_click"):
            return f"{t.replace('_', ' ')} ({safe_int(action.get('x'))}, {safe_int(action.get('y'))})"
        if t == "move":
            return f"move mouse to ({safe_int(action.get('x'))}, {safe_int(action.get('y'))})"
        if t == "drag":
            return f"drag ({safe_int(action.get('x1'))}, {safe_int(action.get('y1'))}) → ({safe_int(action.get('x2'))}, {safe_int(action.get('y2'))})"
        if t == "scroll":
            return f"scroll {safe_int(action.get('dy'))}px at ({safe_int(action.get('x'))}, {safe_int(action.get('y'))})"
        if t == "type":
            text = str(action.get("text") or "")
            shown = text if len(text) <= 70 else text[:67] + "…"
            return f'type "{shown}"'
        if t == "key":
            return f"press {normalize_key(action.get('key', ''))}"
        if t == "navigate":
            return f"open {action.get('url', '')}"
        if t == "wait":
            return f"wait {safe_int(action.get('ms'), 500)} ms"
        return f"{t} {str(action)[:60]}"

    async def execute(self, action: dict, step: int = 0) -> str:
        """Execute one action and return a short plain-English result for the model history."""
        atype = str(action.get("type") or "").lower()
        async with self.lock:
            try:
                page = await self._ensure_locked()
                if atype == "click":
                    await page.mouse.click(safe_int(action.get("x")), safe_int(action.get("y")), button=str(action.get("button") or "left"))
                    await asyncio.sleep(0.24)
                    return f"Clicked at ({safe_int(action.get('x'))}, {safe_int(action.get('y'))})."
                if atype == "double_click":
                    await page.mouse.dblclick(safe_int(action.get("x")), safe_int(action.get("y")))
                    await asyncio.sleep(0.28)
                    return f"Double-clicked at ({safe_int(action.get('x'))}, {safe_int(action.get('y'))})."
                if atype == "right_click":
                    await page.mouse.click(safe_int(action.get("x")), safe_int(action.get("y")), button="right")
                    await asyncio.sleep(0.22)
                    return f"Right-clicked at ({safe_int(action.get('x'))}, {safe_int(action.get('y'))})."
                if atype == "move":
                    await page.mouse.move(safe_int(action.get("x")), safe_int(action.get("y")), steps=4)
                    await asyncio.sleep(0.15)
                    return f"Moved mouse to ({safe_int(action.get('x'))}, {safe_int(action.get('y'))})."
                if atype == "drag":
                    x1, y1 = safe_int(action.get("x1")), safe_int(action.get("y1"))
                    x2, y2 = safe_int(action.get("x2")), safe_int(action.get("y2"))
                    await page.mouse.move(x1, y1)
                    await page.mouse.down()
                    await page.mouse.move(x2, y2, steps=16)
                    await page.mouse.up()
                    await asyncio.sleep(0.25)
                    return f"Dragged from ({x1}, {y1}) to ({x2}, {y2})."
                if atype == "scroll":
                    x, y = safe_int(action.get("x"), 600), safe_int(action.get("y"), 380)
                    dy = float(action.get("dy", 400))
                    await page.mouse.move(x, y)
                    await page.mouse.wheel(0, dy)
                    await asyncio.sleep(0.28)
                    return f"Scrolled {'down' if dy >= 0 else 'up'} {abs(int(dy))} px at ({x}, {y})."
                if atype == "type":
                    text = str(action.get("text") or "")
                    if text:
                        await page.keyboard.type(text)
                        await asyncio.sleep(0.15)
                    return f'Typed "{text[:80]}".'
                if atype == "key":
                    key = normalize_key(action.get("key", ""))
                    await page.keyboard.press(key)
                    await asyncio.sleep(0.2)
                    return f"Pressed {key}."
                if atype == "wait":
                    ms = max(50, min(15000, safe_int(action.get("ms"), 600)))
                    await asyncio.sleep(ms / 1000.0)
                    return f"Waited {ms} ms."
                if atype == "navigate":
                    url = normalize_url(action.get("url", ""))
                    if not url:
                        return "Error: navigate requires an http(s) URL."
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                        await asyncio.sleep(0.85)
                        return f"Opened {page.url}."
                    except Exception as exc:
                        await asyncio.sleep(0.4)
                        return f"Navigation problem for {url}: {str(exc).splitlines()[0][:160]}"
                if atype == "go_back":
                    await page.go_back(wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(0.55)
                    return f"Went back to {page.url}."
                if atype == "reload":
                    await page.reload(wait_until="domcontentloaded", timeout=20000)
                    await asyncio.sleep(0.55)
                    return f"Reloaded {page.url}."
                return f"Error: unknown action type '{atype}'."
            except Exception as exc:
                msg = str(exc).splitlines()[0][:180] if str(exc) else exc.__class__.__name__
                return f"Error executing {atype}: {msg}"
