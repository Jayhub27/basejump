"""Real browser computer: controls a dedicated Brave window over the Chrome DevTools Protocol.
Every screenshot is real pixels; every click/key/type is real browser input.
Includes a CDP screencast stream for >=10 fps mirror updates and live observation."""
from __future__ import annotations

import asyncio
import base64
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
STREAM_QUALITY = int(os.environ.get("SKYDIVE_STREAM_QUALITY", "65"))
STREAM_FPS = max(1, min(30, int(os.environ.get("SKYDIVE_STREAM_FPS", "15"))))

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


# Runs in the target page after an input to wait for the DOM to settle instead of sleeping blindly.
QUIET_JS = """async ({minMs, quietMs, timeoutMs}) => {
  const start = performance.now();
  let last = start;
  let muts = 0;
  let obs = null;
  try {
    obs = new MutationObserver((list) => { muts += list.length; last = performance.now(); });
    obs.observe(document.documentElement || document, {
      subtree: true, childList: true, characterData: true, attributes: true,
      attributeFilter: ['class','style','disabled','hidden','aria-expanded','aria-selected','aria-checked','aria-hidden','value']
    });
  } catch (e) {}
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  while (true) {
    const now = performance.now();
    if (now - start >= minMs && now - last >= quietMs) break;
    if (now - start >= timeoutMs) break;
    await sleep(14);
  }
  try { obs && obs.disconnect(); } catch (e) {}
  return {ms: Math.round(performance.now() - start), muts: muts};
}"""

# One fast evaluate returns URL/title + a compact interactive-element map with viewport coordinates.
OBSERVE_JS = """() => {
  const vw = window.innerWidth, vh = window.innerHeight;
  const clean = (s) => String(s || '').replace(/\\s+/g, ' ').trim();
  const sel = 'a[href],button,input,textarea,select,summary,[role="button"],[role="link"],[role="checkbox"],[role="radio"],[role="tab"],[role="menuitem"],[contenteditable="true"],[onclick],[tabindex]:not([tabindex="-1"])';
  const out = [];
  const seen = new Set();
  let nodes = [];
  try { nodes = Array.from(document.querySelectorAll(sel)); } catch (e) {}
  for (const el of nodes) {
    if (out.length >= 55) break;
    if (!el || seen.has(el)) continue;
    seen.add(el);
    try {
      const cs = getComputedStyle(el);
      if (!cs || cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') < 0.05) continue;
      if (el.closest('[aria-hidden="true"]')) continue;
      if (el.disabled && el.tagName !== 'DIV') { /* still list disabled buttons */ }
      const r = el.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) continue;
      const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
      if (cx < 0 || cy < 0 || cx > vw || cy > vh) continue;
      const tag = (el.tagName || '').toLowerCase();
      let role = (el.getAttribute('role') || '').toLowerCase();
      let kind = tag;
      if (tag === 'input') kind = 'input[' + (el.getAttribute('type') || 'text').toLowerCase() + ']';
      else if (role) kind = role;
      else if (tag === 'a') kind = 'link';
      else if (el.getAttribute('contenteditable') === 'true') kind = 'editable';
      let label = clean(
        el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('title') ||
        el.getAttribute('alt') || el.innerText || (tag === 'input' ? el.value : '') ||
        el.getAttribute('name') || el.id || ''
      );
      if (!label && tag === 'input' && (el.type === 'checkbox' || el.type === 'radio')) label = el.name || 'checkbox';
      if (!label) label = '(unlabeled)';
      if (label.length > 64) label = label.slice(0, 61) + '...';
      const item = {
        kind,
        label,
        x: Math.round(cx), y: Math.round(cy),
        w: Math.round(r.width), h: Math.round(r.height)
      };
      if (el.disabled) item.disabled = true;
      if (tag === 'input' && (el.type === 'checkbox' || el.type === 'radio')) item.checked = !!el.checked;
      if (tag === 'select') { try { const o = el.options[el.selectedIndex]; if (o) item.selected = clean(o.text).slice(0, 32); } catch (e) {} }
      if (tag === 'input' || tag === 'textarea') {
        try { const val = clean(el.value || ''); if (val) item.value = val.slice(0, 80); } catch (e) {}
      } else if (el.getAttribute('contenteditable') === 'true') {
        try { const val = clean(el.innerText || ''); if (val) item.value = val.slice(0, 80); } catch (e) {}
      }
      out.push(item);
    } catch (e) {}
  }
  const active = document.activeElement;
  let focus = null;
  if (active && active !== document.body) {
    try {
      focus = {
        kind: (active.tagName || '').toLowerCase(),
        label: clean(active.getAttribute('aria-label') || active.getAttribute('placeholder') || active.getAttribute('name') || active.id || '').slice(0, 40),
        editable: !!(active.matches && active.matches('input,textarea,select,[contenteditable="true"]'))
      };
      if (focus.editable) {
        try {
          const fv = clean(('value' in active ? active.value : active.innerText) || '');
          if (fv) focus.value = fv.slice(0, 80);
        } catch (e) {}
      }
    } catch (e) {}
  }
  return {
    url: location.href,
    title: document.title || '',
    viewport: {w: vw, h: vh},
    scroll: {x: Math.round(window.scrollX || 0), y: Math.round(window.scrollY || 0)},
    focus,
    elements: out
  };
}"""


def format_dom_map(snap: dict | None, limit: int = 44) -> str:
    """Compact human/LLM-readable rendering of Computer.observe() elements."""
    if not snap:
        return ""
    els = snap.get("elements") or []
    lines = []
    for el in els[:limit]:
        label = str(el.get("label") or "").replace("\n", " ")[:56]
        extra = []
        if el.get("disabled"):
            extra.append("disabled")
        if "checked" in el:
            extra.append("checked" if el.get("checked") else "unchecked")
        if el.get("selected"):
            extra.append(f'selected="{el.get("selected")}"')
        val = str(el.get("value") or "").replace("\n", " ")[:64]
        if val and val != label:
            extra.append(f'value="{val}"')
        suffix = (" [" + ", ".join(extra) + "]") if extra else ""
        lines.append(
            f'- {el.get("kind") or "el"} "{label}" @({safe_int(el.get("x"))},{safe_int(el.get("y"))}) '
            f'{safe_int(el.get("w"))}x{safe_int(el.get("h"))}{suffix}'
        )
    if not lines:
        return "(no clearly visible interactive elements in the viewport)"
    more = f"\n(+{len(els) - limit} more not shown)" if len(els) > limit else ""
    return "\n".join(lines) + more


def format_tabs(tabs: list[dict] | None) -> str:
    """Compact numbered browser-tab list injected into planner prompts."""
    tabs = tabs or []
    if not tabs:
        return "(one active tab)"
    lines = []
    for t in tabs[:12]:
        title = str(t.get("title") or "").replace("\n", " ")[:64] or str(t.get("url") or "Untitled")
        url = str(t.get("url") or "")[:140]
        active = "  [ACTIVE]" if t.get("active") else ""
        lines.append(f'- [tab {t.get("index")}] "{title}" — {url}{active}')
    if len(tabs) > 12:
        lines.append(f"(+{len(tabs) - 12} more tabs)")
    return "\n".join(lines)


class Computer:
    def __init__(self):
        self._pw = None
        self.browser = None
        self.context = None
        self.page = None
        self.lock = asyncio.Lock()
        self.mouse_speed = "normal"
        self._mouse_xy = None
        # ---- screencast / live frame stream ----
        self._frame_cb = None
        self._screencast_cdp = None
        self._screencast_page = None
        self._screencast_running = False
        self._screencast_lock = asyncio.Lock()
        self._obs_cdp = None
        self._frame_event = asyncio.Event()
        self.latest_shot: bytes | None = None
        self.latest_shot_ts: float = 0.0
        self.latest_shot_size: tuple[int, int] | None = None
        self.latest_shot_seq: int = 0
        self.screencast_frames: int = 0
        self.screencast_started_at: float = 0.0
        self.screencast_error: str = ""
        self.last_settle_ms: int = 0
        self.last_settle_muts: int = 0
        self.action_timings: list[dict] = []

    @property
    def lab_home(self) -> str:
        return f"{LAB_BASE}/lab/"

    def set_frame_callback(self, cb):
        self._frame_cb = cb

    @staticmethod
    def _is_ui_page(page) -> bool:
        """The Basejump console (served at / or /index.html) must never be mistaken for the target page.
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

    def _reset_stream_refs(self):
        self._screencast_cdp = None
        self._screencast_page = None
        self._screencast_running = False
        self._obs_cdp = None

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
            self._reset_stream_refs()
            try:
                if self._pw is not None:
                    await asyncio.wait_for(self._pw.stop(), timeout=3)
            except Exception:
                pass
            self._pw = self.browser = self.context = self.page = None
        self._reset_stream_refs()
        self._pw = await async_playwright().start()
        try:
            self.browser = await self._pw.chromium.connect_over_cdp(CDP_URL, timeout=8000)
        except Exception:
            # Never leak a Playwright driver process when the browser is unresponsive.
            try:
                await asyncio.wait_for(self._pw.stop(), timeout=2)
            except Exception:
                pass
            self._pw = self.browser = self.context = self.page = None
            self._reset_stream_refs()
            raise
        if not self.browser.contexts:
            raise RuntimeError("Brave is connected but has no browser context")
        self.context = self.browser.contexts[0]
        self.page = self._pick_page()
        if self.page is None:
            self.page = await self.context.new_page()
        return self.page

    # ---------- CDP screencast (real-time mirror + latest observation) ----------
    async def start_screencast(self) -> bool:
        async with self._screencast_lock:
            async with self.lock:
                try:
                    page = await self._ensure_locked()
                    if (self._screencast_running and self._screencast_cdp is not None
                            and self._screencast_page is page and not self._screencast_page.is_closed()):
                        return True
                    old = self._screencast_cdp
                    if old is not None:
                        try:
                            await asyncio.wait_for(old.send("Page.stopScreencast"), timeout=1.0)
                        except Exception:
                            pass
                        try:
                            await asyncio.wait_for(old.detach(), timeout=1.0)
                        except Exception:
                            pass
                    cdp = await self.context.new_cdp_session(page)
                    self._screencast_cdp = cdp
                    self._screencast_page = page

                    def on_frame(params):
                        self._on_screencast_frame(params, cdp)

                    cdp.on("Page.screencastFrame", on_frame)
                    await cdp.send("Page.enable")
                    await cdp.send("Page.startScreencast", {
                        "format": "jpeg", "quality": STREAM_QUALITY, "everyNthFrame": 1,
                    })
                    self._screencast_running = True
                    self.screencast_started_at = time.time()
                    self.screencast_error = ""
                    return True
                except Exception as exc:
                    self._screencast_running = False
                    self.screencast_error = (str(exc).splitlines()[0][:200] if str(exc) else exc.__class__.__name__)
                    self._screencast_cdp = None
                    self._screencast_page = None
                    return False

    async def stop_screencast(self):
        async with self._screencast_lock:
            cdp = self._screencast_cdp
            self._screencast_cdp = None
            self._screencast_page = None
            self._screencast_running = False
            if cdp is not None:
                try:
                    await asyncio.wait_for(cdp.send("Page.stopScreencast"), timeout=1.0)
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(cdp.detach(), timeout=1.0)
                except Exception:
                    pass

    def _on_screencast_frame(self, params: dict, cdp=None):
        try:
            if cdp is not None and cdp is not self._screencast_cdp:
                return  # ignore late frames from a previous tab/target
            sid = params.get("sessionId")
            cdp = self._screencast_cdp
            if cdp is not None and sid is not None:
                try:
                    asyncio.get_running_loop().create_task(self._ack_screencast(cdp, sid))
                except Exception:
                    pass
            raw = params.get("data") or ""
            if not raw:
                return
            jpeg = base64.b64decode(raw)
            if not jpeg:
                return
            ts = time.time()
            try:
                with Image.open(io.BytesIO(jpeg)) as im:
                    size = im.size
            except Exception:
                size = self.latest_shot_size
            self.latest_shot = jpeg
            self.latest_shot_ts = ts
            self.latest_shot_size = size
            self.latest_shot_seq += 1
            self.screencast_frames += 1
            self._frame_event.set()
            cb = self._frame_cb
            if cb is not None:
                try:
                    cb(jpeg, ts, size)
                except Exception:
                    pass
        except Exception as exc:
            self.screencast_error = (str(exc).splitlines()[0][:200] if str(exc) else exc.__class__.__name__)

    async def _ack_screencast(self, cdp, session_id):
        try:
            await cdp.send("Page.screencastFrameAck", {"sessionId": session_id})
        except Exception:
            pass

    def latest_stream_frame(self) -> tuple[bytes | None, float, int, tuple[int, int] | None]:
        return self.latest_shot, self.latest_shot_ts, self.latest_shot_seq, self.latest_shot_size

    async def wait_stream_frame(self, after_seq: int, timeout: float = 0.35) -> tuple[bytes | None, float, int]:
        """Wait briefly for a screencast frame newer than after_seq (latest-wins, never raises)."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self.latest_shot is not None and self.latest_shot_seq > after_seq:
                return self.latest_shot, self.latest_shot_ts, self.latest_shot_seq
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.latest_shot, self.latest_shot_ts, self.latest_shot_seq
            self._frame_event.clear()
            if self.latest_shot is not None and self.latest_shot_seq > after_seq:
                return self.latest_shot, self.latest_shot_ts, self.latest_shot_seq
            try:
                await asyncio.wait_for(self._frame_event.wait(), timeout=min(remaining, 0.12))
            except asyncio.TimeoutError:
                pass

    # ---------- screenshots / observation ----------
    async def screenshot(self, quality: int = 72) -> bytes:
        async with self.lock:
            page = await self._ensure_locked()
            # CDP captureScreenshot with optimizeForSpeed is much faster than Playwright's default.
            try:
                if self._obs_cdp is None:
                    self._obs_cdp = await self.context.new_cdp_session(page)
                res = await asyncio.wait_for(self._obs_cdp.send("Page.captureScreenshot", {
                    "format": "jpeg", "quality": int(quality), "optimizeForSpeed": True, "fromSurface": True,
                }), timeout=10)
                raw = base64.b64decode((res or {}).get("data") or "")
                if raw:
                    return raw
            except Exception:
                self._obs_cdp = None
            data = await page.screenshot(type="jpeg", quality=quality, timeout=20000)
            return bytes(data)

    @staticmethod
    def image_size(jpeg: bytes) -> tuple[int, int]:
        with Image.open(io.BytesIO(jpeg)) as im:
            return im.size

    async def page_info(self) -> dict:
        async with self.lock:
            page = await self._ensure_locked()
            try:
                info = await asyncio.wait_for(page.evaluate("() => ({url: location.href, title: document.title || ''})"), timeout=2.5)
                if isinstance(info, dict):
                    return {"url": str(info.get("url") or page.url), "title": str(info.get("title") or "")}
            except Exception:
                pass
            url, title = page.url, ""
            try:
                title = await asyncio.wait_for(page.title(), timeout=2)
            except Exception:
                pass
            return {"url": url, "title": title}

    async def observe(self) -> dict:
        """URL/title + compact interactive-element map + focus/scroll in one fast evaluate."""
        async with self.lock:
            page = await self._ensure_locked()
            try:
                snap = await asyncio.wait_for(page.evaluate(OBSERVE_JS), timeout=3.0)
                if not isinstance(snap, dict):
                    snap = {}
            except Exception:
                snap = {}
            if not snap.get("url"):
                snap["url"] = page.url
            if "elements" not in snap:
                snap["elements"] = []
            return snap

    async def dom_map(self) -> dict:
        return await self.observe()

    async def _settle(self, page, min_ms: int = 35, quiet_ms: int = 60, timeout_ms: int = 450) -> int | None:
        params = {"minMs": min_ms, "quietMs": quiet_ms, "timeoutMs": timeout_ms}
        try:
            res = await page.evaluate(QUIET_JS, params)
            if isinstance(res, dict):
                self.last_settle_ms = safe_int(res.get("ms"))
                self.last_settle_muts = safe_int(res.get("muts"))
            else:
                self.last_settle_ms = safe_int(res)
                self.last_settle_muts = 0
            return self.last_settle_ms
        except Exception:
            # Likely a navigation destroyed the execution context: wait for the new document to load.
            self.last_settle_muts = 1
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=4000)
            except Exception:
                pass
            try:
                res = await page.evaluate(QUIET_JS, {
                    "minMs": max(min_ms, 45), "quietMs": max(quiet_ms, 80), "timeoutMs": max(timeout_ms, 800),
                })
                if isinstance(res, dict):
                    self.last_settle_ms = safe_int(res.get("ms"))
                    self.last_settle_muts = max(1, safe_int(res.get("muts")))
                else:
                    self.last_settle_ms = safe_int(res)
                    self.last_settle_muts = 1
                return self.last_settle_ms
            except Exception:
                await asyncio.sleep(0.06)
                return None

    async def prepare_home(self):
        """Reset the dedicated target browser to exactly one page: Basejump Lab home.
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
            await self._settle(page, min_ms=40, quiet_ms=65, timeout_ms=800)
            try:
                info = await page.evaluate("() => ({url: location.href, title: document.title || ''})")
                return {"url": str(info.get("url") or page.url), "title": str(info.get("title") or "Basejump Lab — Local Computer")}
            except Exception:
                return {"url": page.url, "title": "Basejump Lab — Local Computer"}

    async def open_lab_home(self):
        return await self.prepare_home()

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
        if t == "new_tab":
            return f"open new tab {action.get('url', '')}".strip()
        if t == "switch_tab":
            sel = action.get("index", action.get("tab", action.get("title") or action.get("url") or action.get("match") or ""))
            return f"switch to tab {sel}"
        if t == "close_tab":
            sel = action.get("index", action.get("tab", action.get("title") or action.get("url") or action.get("match") or ""))
            return f"close tab {sel}".strip()
        if t == "list_tabs":
            return "list open tabs"
        if t == "wait":
            return f"wait {safe_int(action.get('ms'), 500)} ms"
        if t in ("annotate", "overlay"):
            txt = str(action.get("text") or "").strip()
            shp = str(action.get("shape") or "").strip()
            if shp and txt:
                return f'annotate {shp}: "{txt[:60]}"'
            if txt:
                return f'annotate "{txt[:60]}"'
            if shp:
                return f"annotate {shp}"
            return "annotate overlay"
        return f"{t} {str(action)[:60]}"

    # ---------- browser tabs ----------
    def _tab_pages_locked(self) -> list:
        if not self.context:
            return []
        out = []
        for p in self.context.pages:
            try:
                if p.is_closed():
                    continue
                url = p.url or ""
                if self._is_ui_page(p) or url.startswith("devtools://") or url.startswith("chrome-extension://"):
                    continue
                out.append(p)
            except Exception:
                continue
        return out

    async def _tab_title(self, page) -> str:
        title = ""
        try:
            title = await asyncio.wait_for(page.title(), timeout=1.0)
        except Exception:
            title = ""
        if not title:
            try:
                u = urlparse(page.url or "")
                title = u.netloc or page.url or "New Tab"
            except Exception:
                title = "New Tab"
        return title

    async def list_tabs(self) -> list[dict]:
        """Return the real tabs open in the controlled Brave window, numbered 1..N."""
        async with self.lock:
            await self._ensure_locked()
            pages = self._tab_pages_locked()
            tabs = []
            for i, p in enumerate(pages, 1):
                title = await self._tab_title(p)
                tabs.append({
                    "index": i, "title": title, "url": p.url or "",
                    "active": p is self.page,
                })
            return tabs

    async def _resolve_tab_locked(self, page, pages: list, action: dict):
        """Resolve a tab by 1-based index or title/url substring. Returns (page, 1-based index, title)."""
        raw_rel = None
        for key in ("relative", "direction"):
            if action.get(key):
                raw_rel = str(action.get(key)).strip().lower()
                break
        if raw_rel:
            if not pages:
                return None, 0, ""
            cur = pages.index(page) if page in pages else 0
            if raw_rel in ("next", "forward", "right"):
                idx0 = (cur + 1) % len(pages)
            elif raw_rel in ("prev", "previous", "back", "left"):
                idx0 = (cur - 1) % len(pages)
            elif raw_rel in ("last", "final", "end"):
                idx0 = len(pages) - 1
            elif raw_rel in ("first", "start"):
                idx0 = 0
            else:
                return None, 0, ""
            tgt = pages[idx0]
            return tgt, idx0 + 1, await self._tab_title(tgt)
        raw_idx = None
        for key in ("index", "tab", "tab_index", "number", "id"):
            if key in action and action.get(key) not in (None, ""):
                raw_idx = action.get(key)
                break
        if raw_idx is not None:
            try:
                idx = int(str(raw_idx).strip().lower().replace("#", "").replace("tab", "").strip())
                if 1 <= idx <= len(pages):
                    p = pages[idx - 1]
                    return p, idx, await self._tab_title(p)
                return None, 0, ""
            except Exception:
                pass
        query = None
        for key in ("title", "title_contains", "url", "url_contains", "match", "name", "query", "tab_title"):
            val = action.get(key)
            if val:
                query = str(val).strip().lower()
                break
        if query:
            q_bits = [q.strip() for q in query.split("|") if q.strip()] or [query]
            for i, p in enumerate(pages, 1):
                title = await self._tab_title(p)
                hay = f"{title} {p.url or ''}".lower()
                if any(q in hay for q in q_bits):
                    return p, i, title
            return None, 0, ""
        # No selector: current active tab.
        if page in pages:
            return page, pages.index(page) + 1, await self._tab_title(page)
        return None, 0, ""

    async def _reset_obs_cdp_locked(self):
        old = self._obs_cdp
        self._obs_cdp = None
        if old is not None:
            try:
                await asyncio.wait_for(old.detach(), timeout=1.0)
            except Exception:
                pass

    async def _capture_active_for_stream(self):
        """Push one fresh screenshot of the active tab to the mirror callback immediately."""
        page = self.page
        if page is None or page.is_closed():
            return
        try:
            data = await asyncio.wait_for(page.screenshot(type="jpeg", quality=STREAM_QUALITY, timeout=10000), timeout=10)
            jpeg = bytes(data)
            if not jpeg:
                return
            ts = time.time()
            try:
                size = self.image_size(jpeg)
            except Exception:
                size = self.latest_shot_size
            self.latest_shot = jpeg
            self.latest_shot_ts = ts
            self.latest_shot_size = size
            self.latest_shot_seq += 1
            self._frame_event.set()
            cb = self._frame_cb
            if cb is not None:
                try:
                    cb(jpeg, ts, size)
                except Exception:
                    pass
        except Exception:
            pass

    async def _execute_tab_action(self, action: dict) -> str:
        atype = str(action.get("type") or "").lower()
        seq_before = self.latest_shot_seq
        restart_needed = False
        result = "Done."
        async with self.lock:
            try:
                page = await self._ensure_locked()
                pages = self._tab_pages_locked()
                if not pages and page is not None:
                    pages = [page]
                if atype == "list_tabs":
                    parts = []
                    for i, p in enumerate(pages, 1):
                        title = await self._tab_title(p)
                        mark = " (active)" if p is self.page else ""
                        parts.append(f'[{i}] "{title}" {p.url}{mark}')
                    return "Open tabs: " + " | ".join(parts)
                if atype == "new_tab":
                    raw_url = str(action.get("url") or action.get("href") or "").strip()
                    if raw_url:
                        url = normalize_url(raw_url)
                        if not url:
                            return "Error: new_tab requires an http(s) URL."
                    else:
                        url = "about:blank"
                    newpage = await self.context.new_page()
                    try:
                        if url == "about:blank":
                            await newpage.goto(url, wait_until="domcontentloaded", timeout=10000)
                        else:
                            await newpage.goto(url, wait_until="domcontentloaded", timeout=30000)
                        await self._settle(newpage, 40, 65, 800)
                    except Exception as exc:
                        msg = str(exc).splitlines()[0][:140] if str(exc) else exc.__class__.__name__
                        # Keep the new tab open even if the URL failed, like a browser would.
                    self.page = newpage
                    await self._reset_obs_cdp_locked()
                    try:
                        await newpage.bring_to_front()
                    except Exception:
                        pass
                    pages2 = self._tab_pages_locked()
                    idx = pages2.index(newpage) + 1 if newpage in pages2 else len(pages2)
                    title = await self._tab_title(newpage)
                    restart_needed = True
                    result = f'Opened new tab {idx}: "{title}" ({newpage.url}). {len(pages2)} tab(s) open.'
                if atype == "switch_tab":
                    target, idx, title = await self._resolve_tab_locked(page, pages, action)
                    if target is None:
                        summary = "; ".join(f'[{i}] {await self._tab_title(p)}' for i, p in enumerate(pages, 1))
                        return f"Error: could not find that tab. Open tabs: {summary}"
                    if target is self.page:
                        return (f'Tab {idx} is already active: "{title}" ({target.url}). '
                                f'No switch was needed — do NOT call switch_tab again; reply done=true or act on this tab.')
                    try:
                        await target.bring_to_front()
                    except Exception:
                        pass
                    self.page = target
                    await self._reset_obs_cdp_locked()
                    try:
                        await self._settle(target, 15, 35, 220)
                    except Exception:
                        pass
                    restart_needed = True
                    result = f'Switched to tab {idx}: "{title}" ({target.url}).'
                if atype == "close_tab":
                    has_selector = any(k in action and action.get(k) not in (None, "") for k in ("index", "tab", "tab_index", "number", "id", "title", "title_contains", "url", "url_contains", "match", "name", "query"))
                    target, idx, title = await self._resolve_tab_locked(page, pages, action)
                    if target is None and not has_selector:
                        target, idx, title = page, pages.index(page) + 1, await self._tab_title(page)
                    if target is None:
                        return "Error: could not find the tab to close."
                    if len(pages) <= 1:
                        return "Error: cannot close the only open tab."
                    target_url = target.url or ""
                    was_active = (target is self.page)
                    remaining = [p for p in pages if p is not target]
                    next_page = None
                    if was_active:
                        next_page = remaining[min(max(idx - 1, 0), len(remaining) - 1)]
                    try:
                        await target.close()
                    except Exception as exc:
                        msg = str(exc).splitlines()[0][:120] if str(exc) else "close failed"
                        return f"Error closing tab {idx}: {msg}"
                    if was_active:
                        self.page = next_page
                        await self._reset_obs_cdp_locked()
                        try:
                            if next_page is not None:
                                await next_page.bring_to_front()
                                await self._settle(next_page, 15, 35, 220)
                        except Exception:
                            pass
                    pages2 = self._tab_pages_locked()
                    if not pages2:
                        self.page = await self.context.new_page()
                    elif self.page not in pages2 or self.page.is_closed():
                        self.page = pages2[0]
                    active_title = await self._tab_title(self.page)
                    restart_needed = True
                    result = f'Closed tab {idx}: "{title}" ({target_url}). Active tab: "{active_title}" ({self.page.url}).'
                if atype not in ("new_tab", "switch_tab", "close_tab"):
                    return f"Error: unknown tab action '{atype}'."
            except Exception as exc:
                msg = str(exc).splitlines()[0][:180] if str(exc) else exc.__class__.__name__
                return f"Error executing tab action {atype}: {msg}"
        if restart_needed:
            try:
                await self.start_screencast()
            except Exception:
                pass
            try:
                await self._capture_active_for_stream()
            except Exception:
                pass
        return result

    async def locate_selector(self, selector: str, text: str | None = None, exact: bool = False) -> dict | None:
        """Resolve a CSS selector (and optional label text) to a real clickable center."""
        async with self.lock:
            try:
                page = await self._ensure_locked()
                return await asyncio.wait_for(page.evaluate(
                    """({selector, text, exact}) => {
                      const clean = (s) => String(s || '').replace(/\\s+/g, ' ').trim();
                      let nodes = [];
                      try { nodes = Array.from(document.querySelectorAll(selector)); } catch (e) { return null; }
                      const want = text ? clean(text).toLowerCase() : '';
                      const getLabel = (el) => clean(el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('title') || el.innerText || el.value || el.getAttribute('name') || el.id || '');
                      let matches = [];
                      for (const el of nodes) {
                        if (!el || el.closest('[aria-hidden="true"]')) continue;
                        const cs = getComputedStyle(el);
                        if (!cs || cs.display === 'none' || cs.visibility === 'hidden') continue;
                        const r = el.getBoundingClientRect();
                        if (r.width < 2 || r.height < 2) continue;
                        const label = getLabel(el);
                        const low = label.toLowerCase();
                        if (want && !(exact ? low === want : (low === want || low.includes(want)))) continue;
                        matches.push({el, r, label});
                      }
                      if (!matches.length) return null;
                      matches.sort((a, b) => (b.r.width * b.r.height) - (a.r.width * a.r.height));
                      const {el, r, label} = matches[matches.length > 1 && want ? matches.length - 1 : 0];
                      return {
                        x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
                        w: Math.round(r.width), h: Math.round(r.height),
                        label: label.slice(0, 80), disabled: !!el.disabled,
                      };
                    }""",
                    {"selector": selector, "text": text, "exact": exact},
                ), timeout=3.0)
            except Exception:
                return None

    async def evaluate_js(self, expression: str, arg=None):
        async with self.lock:
            page = await self._ensure_locked()
            try:
                if arg is None:
                    return await asyncio.wait_for(page.evaluate(expression), timeout=3.0)
                return await asyncio.wait_for(page.evaluate(expression, arg), timeout=3.0)
            except Exception:
                return None

    async def wait_until_js(self, predicate: str, timeout_ms: int = 1500, interval_ms: int = 35) -> bool:
        deadline = time.monotonic() + max(0.05, timeout_ms / 1000.0)
        while True:
            val = await self.evaluate_js(predicate)
            if val:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(max(0.015, interval_ms / 1000.0))

    async def _move_mouse(self, page, x: int, y: int):
        """Slow mode animates the CDP pointer in visible steps so hover/focus changes are trackable."""
        if str(getattr(self, "mouse_speed", "normal")).lower() != "slow":
            return
        start = self._mouse_xy
        if start is None:
            start = (max(0, x - 150), max(0, y - 85))
        sx, sy = start
        steps = 16
        for i in range(1, steps + 1):
            await page.mouse.move(sx + (x - sx) * i / steps, sy + (y - sy) * i / steps)
            if i < steps:
                await asyncio.sleep(0.018)
        self._mouse_xy = (x, y)

    async def execute(self, action: dict, step: int = 0) -> str:
        """Execute one action with condition-based DOM settling (no long fixed sleeps)."""
        atype = str(action.get("type") or "").lower()
        if atype in ("list_tabs", "new_tab", "switch_tab", "close_tab"):
            return await self._execute_tab_action(action)
        t0 = time.perf_counter()
        seq_at_start = self.latest_shot_seq
        async with self.lock:
            try:
                page = await self._ensure_locked()
                if atype == "click":
                    cx, cy = safe_int(action.get("x")), safe_int(action.get("y"))
                    await self._move_mouse(page, cx, cy)
                    await page.mouse.click(cx, cy, button=str(action.get("button") or "left"))
                    self._mouse_xy = (cx, cy)
                    ms = await self._settle(page, 20, 45, 350)
                    result = f"Clicked at ({cx}, {cy})."
                elif atype == "double_click":
                    cx, cy = safe_int(action.get("x")), safe_int(action.get("y"))
                    await self._move_mouse(page, cx, cy)
                    await page.mouse.dblclick(cx, cy)
                    self._mouse_xy = (cx, cy)
                    ms = await self._settle(page, 20, 45, 350)
                    result = f"Double-clicked at ({cx}, {cy})."
                elif atype == "right_click":
                    cx, cy = safe_int(action.get("x")), safe_int(action.get("y"))
                    await self._move_mouse(page, cx, cy)
                    await page.mouse.click(cx, cy, button="right")
                    self._mouse_xy = (cx, cy)
                    ms = await self._settle(page, 20, 40, 300)
                    result = f"Right-clicked at ({cx}, {cy})."
                elif atype == "move":
                    cx, cy = safe_int(action.get("x")), safe_int(action.get("y"))
                    await self._move_mouse(page, cx, cy)
                    if str(getattr(self, "mouse_speed", "normal")).lower() != "slow":
                        await page.mouse.move(cx, cy, steps=4 if str(getattr(self, "mouse_speed", "normal")).lower() == "normal" else 1)
                    self._mouse_xy = (cx, cy)
                    ms = await self._settle(page, 15, 30, 160)
                    result = f"Moved mouse to ({cx}, {cy})."
                elif atype == "drag":
                    x1, y1 = safe_int(action.get("x1")), safe_int(action.get("y1"))
                    x2, y2 = safe_int(action.get("x2")), safe_int(action.get("y2"))
                    await self._move_mouse(page, x1, y1)
                    if str(getattr(self, "mouse_speed", "normal")).lower() != "slow":
                        await page.mouse.move(x1, y1)
                    await page.mouse.down()
                    await page.mouse.move(x2, y2, steps=16)
                    await page.mouse.up()
                    self._mouse_xy = (x2, y2)
                    ms = await self._settle(page, 25, 50, 360)
                    result = f"Dragged from ({x1}, {y1}) to ({x2}, {y2})."
                elif atype == "scroll":
                    x, y = safe_int(action.get("x"), 600), safe_int(action.get("y"), 380)
                    dy = float(action.get("dy", 400))
                    await page.mouse.move(x, y)
                    await page.mouse.wheel(0, dy)
                    ms = await self._settle(page, 30, 55, 400)
                    result = f"Scrolled {'down' if dy >= 0 else 'up'} {abs(int(dy))} px at ({x}, {y})."
                elif atype == "type":
                    text = str(action.get("text") or "")
                    if text:
                        if len(text) > 12:
                            # One real CDP Input.insertText event (fires input handlers) instead of
                            # hundreds of per-key round trips for long messages / checklists.
                            await page.keyboard.insert_text(text)
                        else:
                            await page.keyboard.type(text)
                    ms = await self._settle(page, 20, 40, 320)
                    result = f'Typed "{text[:80]}".'
                elif atype == "key":
                    key = normalize_key(action.get("key", ""))
                    await page.keyboard.press(key)
                    ms = await self._settle(page, 15, 35, 300)
                    result = f"Pressed {key}."
                elif atype == "wait":
                    ms_wait = max(50, min(15000, safe_int(action.get("ms"), 600)))
                    await asyncio.sleep(ms_wait / 1000.0)
                    ms = ms_wait
                    result = f"Waited {ms_wait} ms."
                elif atype == "navigate":
                    url = normalize_url(action.get("url", ""))
                    if not url:
                        return "Error: navigate requires an http(s) URL."
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                        ms = await self._settle(page, 40, 70, 900)
                        result = f"Opened {page.url}."
                    except Exception as exc:
                        ms = await self._settle(page, 30, 55, 400)
                        result = f"Navigation problem for {url}: {str(exc).splitlines()[0][:160]}"
                elif atype == "go_back":
                    before_url = page.url
                    try:
                        await page.evaluate("() => { setTimeout(() => history.back(), 0); }")
                    except Exception:
                        try:
                            await page.go_back(wait_until="commit", timeout=2500)
                        except Exception:
                            pass
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and page.url == before_url:
                        await asyncio.sleep(0.03)
                    ms = await self._settle(page, 40, 65, 850)
                    if page.url != before_url:
                        result = f"Went back to {page.url}."
                    else:
                        result = f"Stayed on {page.url} (no previous page)."
                elif atype == "reload":
                    try:
                        await page.evaluate("() => { window.__sd_reload_marker = 1; setTimeout(() => location.reload(), 0); }")
                    except Exception:
                        pass
                    deadline = time.monotonic() + 2.5
                    await asyncio.sleep(0.05)
                    while time.monotonic() < deadline:
                        try:
                            marker = await page.evaluate("() => window.__sd_reload_marker || 0")
                        except Exception:
                            marker = 0  # navigation destroyed the context: reload committed
                        if not marker:
                            break
                        await asyncio.sleep(0.03)
                    ms = await self._settle(page, 40, 65, 850)
                    result = f"Reloaded {page.url}."
                else:
                    return f"Error: unknown action type '{atype}'."
                # If the action mutated the page, make sure the next observation frame is not stale.
                try:
                    if atype != "wait" and self.last_settle_muts > 0:
                        seq_before = seq_at_start
                        if self.latest_shot_seq <= seq_before and self._screencast_running:
                            await self.wait_stream_frame(seq_before, timeout=0.09)
                except Exception:
                    pass
                dur = int((time.perf_counter() - t0) * 1000)
                self.action_timings.append({"type": atype, "ms": dur, "settle_ms": ms if ms is not None else -1, "muts": self.last_settle_muts})
                if len(self.action_timings) > 60:
                    self.action_timings = self.action_timings[-60:]
                return result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                msg = str(exc).splitlines()[0][:180] if str(exc) else exc.__class__.__name__
                return f"Error executing {atype}: {msg}"
