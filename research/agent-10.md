# Agent 10 — Perceived realtime UX for Skydive Linux

**Scope:** make Skydive *feel* instantaneous even when cloud decisions take ~0.5–2 s. Read-only review of `public/index.html`, `public/static/app.js`, `public/static/style.css`, `server.py`, `agent.py` (+ `brain.py`, `computer.py` for pipeline details). No project files were modified; services on `:4180` and CDP `:9223` were only read from.

**Verified mockup (standalone, no project changes):**
- `/tmp/opencode/rd/agent-10/mockup.html` — open with `?scene=working|stream|approval|voice`, add `&debug=1`, `&still=1` for deterministic stills.
- `/tmp/opencode/rd/agent-10/mockup.css` — all new CSS in this report; `base.css` is a copy of the current `style.css` (font path adjusted).
- `/tmp/opencode/rd/agent-10/shots/` — `{working,stream,approval,voice,debug}-{1280x720,1440x900}.png` rendered from the real lab apps (2048, Mail) at source `1408×777`.
- Measured at both sizes: zero console errors, zero activity-feed overflow in the working/stream/approval/voice scenes, decision deck clears the cards by 5 px.

---

## 0. TL;DR

The current console is honest but **serializes feedback behind latency**. Nothing visible happens when you press Enter (send button is disabled, no optimistic row), nothing streams during a 0.5–2 s decision (thought is logged only after the full JSON arrives), the mirror is refreshed only after each action or every 1.3 s when idle, the input refuses commands while busy ("press Stop first"), and listening gives no sign that the mic hears you until a full utterance has been uploaded and transcribed. Approval and suggestions also overlap the card footers at 1280×720.

The upgrades below add **instant local acknowledgement**, **streaming cloud output**, **optimistic action overlays anchored to real coordinates**, and a **single bottom "decision deck"** that grows upward for approval and voice rows instead of covering the cards.

| Priority | Upgrade | Why it matters | Effort |
|---|---|---|---|
| **P0** | Decision-deck dock: approval row + voice row live **inside** the dock | Fixes 720p overlap; gives approval/voice a stable home in the tutorial | S/S |
| **P0** | Live steering: Enter steers while busy, Esc stops, optimistic steer chip, `/api/steer` | Removes the dead-input / Stop-first wall; users can redirect mid-task | S/M |
| **P0** | Task strip + step timeline + per-step latency chips | Turns a flat log into readable progress with visible time | M/S |
| **P0** | Mirror Tier 1: preload + `decode()`, A/B crossfade, latest-wins, skeleton/blur-up, stale chip, 8–10 fps active cadence | Fixes frozen/blank mirror and smooths page changes | M/S–M |
| **P0** | Voice fast feedback: in-dock waveform + interim transcript + "transcribing" shimmer + TTS barge-in pause | User sees the mic is hearing them within ~100 ms instead of after full STT | M/S–M |
| **P1** | Streaming thoughts/actions/summary from `brain.py` -> Activity + orb thought tape | First readable output at TTFT (~0.3–0.7 s) instead of 0.5–2 s+ | M–L/S–M |
| **P1** | Optimistic cursor/ripple overlay, gated pin, in-mirror action captions | Masks execute + screenshot + next-decision latency; makes risk target visible | M (needs P0 contracts) |
| **P1** | Timing debug toggle, debug strip, mirror fps/age chip | Makes the pipeline measurable without cluttering the default look | S |
| **P1** | Optimistic submit, SSE resync, focus/keyboard/reduced-motion a11y pass | Graceful failure, no duplicate submits, accessible + keyboard-complete | M |
| **P2** | CDP `Page.startScreencast` -> binary WS 15–20 fps adaptive + per-frame action confirmation; streamed plan previews | True 15–20 fps under load; confirmed-vs-optimistic marker states | M–L/M |

---

## 1. What the current UI does (measured) and why it feels slow

### 1.1 Pipeline facts from the code

| Area | Current behaviour | Where | Perceived problem |
|---|---|---|---|
| Decision | `Brain._invoke` awaits `proc.communicate()` then parses JSONL; `decide()` validates JSON after the whole reply | `brain.py:184–262` | Zero output during the ~0.5–2 s decision; "Thinking…" is static |
| Thought/action logs | `agent.log("thought", …)` and `agent.log("action", …)` only run after `decide()` returns; `detail` (decision ms) is stored but `appendLog` never renders `item.detail` | `agent.py:289–326`, `app.js:154–168` | Latency exists in data but is invisible; raw flat list, no steps |
| Frames | Idle: `frame_poller` every **1.3 s**; active: one `_sync_frame` after each action + post-action sleeps 150–280 ms + `page.screenshot` (~100 ms measured) | `server.py:135–142`, `agent.py:148–160, 278, 331–335`, `computer.py:149–153, 284–353` | Mirror sits still during thinking; updates late and abruptly |
| Mirror element | One `<img id="mirror">`; JS preloads `new Image()`, on `onload` sets `img.src = url` (a second fetch/decode path), `object-fit: contain`; ready only fades in once | `app.js:177–189`, `style.css:129–131` | No skeleton, no blur-up, no frame ordering, no stale indicator; can flash/tear on slow frames |
| Command while busy | `cmd-send.disabled = busy`; placeholder says "press Stop to interrupt"; `/api/command` returns **409** "Skydive is busy. Press Stop first" | `app.js:88–90, 274–285`, `server.py:213–237`, `agent.py:219–220` | The user's natural "actually, also…" hits a wall; Stop is destructive (whole task dies) |
| Stop button | Shown in dock and orb pill only; no keyboard shortcut | `app.js:303–305, 324–331` | Esc does nothing; tutorial must click Stop |
| Voice capture | MediaRecorder loop, 950 ms silence -> upload full WebM -> ffmpeg -> Cohere batch -> submit; only RMS for VAD; no level UI, no interim text; `speakText` can keep playing while mic starts; `startListening` doesn't pause TTS | `app.js:237–253, 339–476`, `server.py:303–325` | Looks dead while listening; user repeats themselves; double-talk with TTS |
| Approval | Floating `.approval-bar` fixed at `bottom: 82px` (≈56 px tall, top ≈582 at 720p) with Cancel/Approve only | `app.js:119–151`, `style.css:218–228`, `agent.py:190–205` | Overlaps card footers at 720p (cards end at 614); no countdown, timeout, voice hint, hotkeys, or focus handling; if user never answers, task hangs forever |
| Suggestions | 29 px chips at `bottom: 81px` (top 610 at 720p) — already graze cards at 614 | `style.css:198–202` | A 42 px voice strip in that slot overlapped the footers by 17 px in our first mockup -> moved into the dock |
| Chrome / status | `status-chip` rewrites text on every state; orb pill static ("Thinking…"); intro card stays visible even once a task runs; `latency_ms` in state unused | `app.js:53–117`, `index.html:90–96` | Wasted vertical space, no elapsed time, no narrative |
| Reconnect | `window.online` calls `connectEvents()` again without closing the previous `EventSource`; no state/log resync on reopen; `#activity` has `aria-live="polite"` over the whole list | `app.js:97, 193–202, 483–485` | Duplicate streams after reconnect; token streams would spam screen readers |
| Keyboard bugs | Global `Space` handler only ignores `input, textarea, contenteditable`; pressing Space on a focused button (e.g. Approve) also toggles listening | `app.js:324–331` | Accidental recordings; contributes to approval mis-clicks |

### 1.2 Measured numbers (live machine, 2026-12-15)

- Source mirror screenshot: **1408×777** JPEG (aspect 1.8121).
- Playwright `page.screenshot` over CDP 9223 to the real Brave window, median of 6:

| JPEG quality | Median | Min–max | Avg size |
|---|---|---|---|
| 40 | 105 ms | 82–192 ms | ~35 KB |
| 55 | 102 ms | 96–111 ms | ~41 KB |
| 70 | 112 ms | 84–146 ms | ~49 KB |
| 74 | 95 ms | 51–140 ms | ~53 KB |

  **Implication:** sequential `page.screenshot` calls top out around **8–10 fps** and contend with `Computer.lock` during actions. 15–20 fps needs CDP `Page.startScreencast` (frames pushed on real page change) or lower-resolution capture; smooth *overlay* animation runs at 60 fps regardless because it is CSS transforms on top of a 10 fps mirror. 8–10 fps mirror + 60 fps overlay already reads as "live video" at 720p, especially since identical frames during thinking are useless — what must feel alive during thinking is the UI chrome, not duplicate pixels.

### 1.3 Current layout geometry (at 1280×720 and 1440×900)

| Box | 1280×720 | 1440×900 |
|---|---|---|
| Side card | 410×488 at (848,126) | 464×668 at (954,126) |
| Mirror view | 809×400 at (23,173) | 915×580 at (23,173) |
| Mirror **plane** (source fit) | 725×400 centered -> **42 px pillarbox** each side | 915×505 centered -> **37.5 px letterbox** top/bottom |
| Dock (today) | 940×56 at y 649–705 | 940×56 at y 829–885 |
| Gap cards -> dock | 35 px (614 -> 649) | 35 px (794 -> 829) |
| Task strip (new) | 51 px | 51 px |
| Activity viewport | 341 px (head 46 + foot 48) | 536 px |
| Expanded decision deck (new) | 940×**89** at y 619–708 -> **5 px below cards (614)** | 89 px at y 799–888 -> 5 px below cards (794) |

These numbers matter: at 720p the side panel has only **341 px** for the feed and only **35 px** of free space between cards and dock, so approval/voice rows must live *inside* the expanded dock, not float above it.

---

## 2. Target layout and coordinate model

### 2.1 Bottom "decision deck" dock

One fixed 940 px dock at bottom center. Three states, all verified in the mockup (both viewports):

1. **Idle / busy, no overlay (56 px, y 649–705 at 720p).** Row: mic button, input, hint (`↵ steer` `Esc stop` only while busy), send button (turns into violet steer glyph while busy), `■ Stop` (only while busy). Placeholder while busy: `Steer or add to the task…`; while waiting approval: `Steer Skydive, or type approve / cancel…`; idle unchanged.
2. **Voice row visible (89 px, y 619–708).** A 34 px `.voice-live` row sits above the input row inside the dock: 5-bar waveform, `YOU` label, interim transcript (stable prefix + dim unstable tail) with caret, right-side keycap hint (`Space stop · Esc cancel`). Suggestions are hidden while listening (same slot).
3. **Approval row visible (89 px).** A 34 px amber `.approval-bar` row sits above the input row: warning glyph, title (`Click “Send” to Andrew Hanly?`), inline subline (`Skydive Mail · auto-cancels in 47s if unanswered`), voice hint (`say “approve” or “cancel”`), `N Cancel` / `Y Approve` buttons with keycaps, 28 px countdown ring (`47s`). When the user starts listening while approval is pending, the voice row is **not** stacked a third time — the approval row’s voice hint slot becomes the waveform + live interim word (`approve`) so the deck never exceeds 89 px.

Why inside the dock: it keeps every primary control in one bottom band (great for a 720p tutorial where the eye follows the dock), never covers the mirror footer, page URL, or the side panel’s privacy note, and naturally supports the mute “Stop” button staying available. Alternative (floating bar) would need to raise above y≈575 and cover the mirror bottom or activity feed.

```css
/* mockup.css — see file for full styles */
.command-dock { height: auto; min-height: 56px; flex-wrap: wrap; align-content: center; row-gap: 3px; padding: 6px 8px; }
.command-dock.has-row { bottom: 12px; }                 /* 89px deck top = 619 at 720p, 799 at 900p */
.dock-row { display: flex; align-items: center; gap: 4px; width: 100%; height: 38px; flex: none; }
.approval-bar {
  position: static; width: 100%; height: 34px; display: flex; align-items: center; gap: 8px;
  padding: 0 6px 0 7px; border-radius: 11px; background: rgba(251,191,36,.085);
  border: 1px solid rgba(251,191,36,.3); animation: popIn .18s ease-out;
}
.ap-title { font-size: 12px; font-weight: 650; }
.ap-text small { font-size: 10px; color: #a6b3ce; }
.ap-voice { font-size: 10px; padding: 4px 7px; border-radius: 8px; }
.approval-bar .btn { height: 26px; padding: 0 8px; font-size: 11px; }
.voice-live {
  position: static; width: 100%; height: 34px; display: flex; align-items: center; gap: 9px;
  padding: 0 9px 0 10px; border-radius: 11px; background: rgba(56,110,255,.11);
  border: 1px solid rgba(120,170,255,.24);
}
```

```html
<form id="command-dock" class="command-dock">
  <div id="approval-bar" class="approval-bar hidden" role="dialog" aria-modal="false"
       aria-labelledby="ap-title" aria-describedby="ap-sub" tabindex="-1"></div>
  <div id="voice-live" class="voice-live hidden" role="status" aria-live="polite">…wave + interim…</div>
  <div class="dock-row">…mic, input, hint, send, stop…</div>
</form>
```

### 2.2 Mirror plane + normalized overlay coordinates

The mirror is pillarboxed at 1280×720 and letterboxed at 1440×900, so overlays **must not** use percentages of `#mirror-view`. Fit a `.mirror-plane` box to the source aspect (1408×777, taken from the `frame` event, not hardcoded), put the image + overlay inside it, and express markers as `%` of source pixels: `left = x / src_w * 100%`, `top = y / src_h * 100%`. No JS recalculation is needed on resize beyond the plane box. Verified: in the approval mockup, Send at source `(991.8, 612)` landed on the real Send button at both 1280×720 (plane 725×400 at `(65,173)`) and 1440×900 (plane 915×505 at `(23,211)`).

```js
function fitPlane(plane, view, srcW, srcH) {
  const s = Math.min(view.clientWidth / srcW, view.clientHeight / srcH);
  plane.style.width  = `${srcW * s}px`;
  plane.style.height = `${srcH * s}px`;      // centered via left/top 50% + translate(-50%,-50%)
}
const pct = (v, src) => `${(v / src) * 100}%`; // marker.left = pct(action.x, action.src_w)
```

```css
.mirror-plane { position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%); overflow: hidden; }
.mirror-plane #mirror { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: fill; opacity: 1; }
.mirror-overlay { position: absolute; inset: 0; pointer-events: none; z-index: 3; }
```

**Coordinate pitfall:** the planner receives the decision-time screenshot size and returns coordinates in that pixel space; `computer.execute` clicks in CSS pixels (equal at DPR 1 on this setup). If the window changes size between steps, a new frame size breaks old coordinates. Action/log events must therefore carry `src_w`/`src_h` from the decision-time frame; overlays only render when `src_w/src_h` matches the displayed plane’s aspect within ~1%, otherwise re-normalize or skip the overlay (keep the activity row/caption).

### 2.3 Side panel composition

- **Idle:** card head, intro card (only while no user task has run this session or feed is empty), activity feed, privacy footer. Suggestions remain at bottom 81 px.
- **Busy:** intro card collapses (`body.busy .intro-card { display: none; }`), replaced by a 51 px **task strip** under the card head: row 1 = goal (1-line ellipsis) + total elapsed `0:06`; row 2 = phase stepper `SEE — THINK — ACT` (or `APPROVE` when gated, amber tone) + `Step 2 of 20 max`; a 2 px indeterminate sweep along the bottom edge (not a fake % bar — tasks end before `max_steps`). During approval the strip gets `.tone-amber`: `SEE — THINK — APPROVE`.
- **Feed:** vertical step groups with step header (number chip, `Step N`, phase chip, right-aligned latency chips `✦ 1.42s` `➤ 0.2s`), and rows inside a left hairline rail (thought, action, result). Queued steering chip sits pinned at the top of the feed. Done summary is a full-width green card with `Σ 6.2s` chip. Feedback scrolls itself (stick-to-bottom rule in §3.4).
- **Density:** at 1280×720 the feed shows one completed expanded step (3 rows ≈ 110 px), one steer chip, and one active step (thought + action ≈ 110 px) with zero overflow once rows are compact (`padding: 4px 7px`, `gap: 3px`, `height: 24px` headers). As tasks grow, older completed steps should auto-collapse to a one-line summary (`1 ✓ click (370, 527) · 1.7s`) that expands on click — a P1 detail for long tasks; the mockup shows the expanded style for clarity.

---

## 3. Upgrade specifications (interaction + CSS + JS)

### 3.1 Smooth 10–20 fps live mirror with skeleton / blur-up

**What to build**

- **Frame transport tiers**
  - *Tier 1 (P0, fits current SSE + FastAPI):* server keeps a tiny ring buffer of the last 4–6 JPEG frames keyed by monotonic `seq`; `frame` SSE events carry `{ts, seq, width, height, url:"/api/frame/<seq>.jpg", capture_ms, source, action_id?}`. Client prefetches `url` (does not rely on `/api/screen.jpg?ts=` which always returns the *latest* frame, so the client can receive a newer frame than the event advertises and show out-of-order content).
  - *Tier 2 (P2, for 15–20 fps):* `Page.startScreencast` through a Playwright CDP session on the target page (`format:"jpeg", quality:55, maxWidth:1408, everyNthFrame:3`), ack each frame with `Page.screencastFrameAck`, coalesce under back-pressure (keep ≤ 1 unacked frame; drop/merge older), publish binary JPEG over `WS /ws/frames` (meta text message + binary frame, client acks). Screencast is event-driven: static pages emit nothing, so idle costs zero bandwidth; send an `alive` heartbeat every 2 s so the client can distinguish "no visual change" from "stalled".
  - *Cadence policy (Tier 1):* while a task is active, capture at ~8–10 fps (`quality=55`, skip if `computer.lock.locked()` to avoid competing with actions; capture time ~100 ms so the effective cap is ~8 fps); idle with at least one client at 1–2 fps; stop capture when no SSE/WS clients or all clients report hidden (`document.hidden`). Drop the cadence to 2 fps while `waiting_approval` (pixels barely change; overlay/timer carry the motion). Note: base64-in-SSE is workable at localhost but interleaves 40 KB blobs with token deltas — keep frames on their own URL/WS.
- **Client presentation (`presentFrame(ev)`):**
  - Two stacked `<img>` layers inside `.mirror-plane` (A/B). Prefetch a new frame with `new Image()`; await `img.decode()`; place as back layer; flip `.front` to trigger a 140 ms linear opacity crossfade; drop when done. If source dimensions change, update plane fit.
  - **Latest-wins:** if a frame arrives while another is decoding/displaying, keep only the newest pending `{seq,url}`; ignore `seq <= shownSeq`.
  - **Skeleton & blur-up:** before the first frame, show a dark branded skeleton with a slow diagonal sweep and three placeholder bars (not just a spinner). On the first real frame, the `.mirror-view.ready` state runs a one-time 520 ms blur-up (`filter: blur(14px) brightness(.92) scale(1.03)` -> sharp). Do **not** re-run blur-up on every frame; subsequent frames are sharp crossfades. Respect reduced motion (instant swap).
  - **Stale & reconnect states:** while active, if `now - lastFrameAt > 600 ms` (idle: > 4 s), add `.stale` to `#mirror-view`: top-right chip "Waiting for the next frame…" + 1 px amber inset border; keep the last frame visible (no spinner). After 8 s, add a soft blurred veil + "Reconnecting to mirror…" with a Retry button. On SSE `error`, show the stale chip immediately and mark `#live-dot.off`; on reconnect, clear only after the first decoded frame.
  - **Performance:** keep `decode()` off the main thread (browser-native), never append/remove DOM per frame; use `will-change: opacity` on layers only while loaded. Pause decoding when `document.hidden`; on `visibilitychange` resume with a fresh frame request.
- **Debug metrics** (shown only with Timing on): `12.4 fps · age 84 ms · 1408×777 · q55`.

```js
// latest-wins A/B frame swap
let shownSeq = -1, pending = null, busy = false, lastAt = 0;
function onFrameEvent(ev) {
  if (ev.seq != null && ev.seq <= shownSeq) return;
  pending = ev; drain();
}
async function drain() {
  if (busy || !pending) return;
  busy = true; const ev = pending; pending = null;
  const img = new Image();
  img.src = ev.url || `/api/frame/${ev.seq}.jpg`;
  try { await img.decode(); } catch { busy = false; return; }
  const plane = document.getElementById('mirror-plane');
  if (ev.width && ev.height && (plane.dataset.sw !== String(ev.width) || plane.dataset.sh !== String(ev.height))) {
    plane.dataset.sw = ev.width; plane.dataset.sh = ev.height; fitPlane(plane, document.getElementById('mirror-view'), ev.width, ev.height);
  }
  const back = plane.querySelector('.frame.back'), front = plane.querySelector('.frame.front');
  back.src = img.src; back.classList.add('front'); front.classList.remove('front');
  shownSeq = Math.max(shownSeq, ev.seq ?? 0); lastAt = performance.now();
  document.getElementById('mirror-view').classList.remove('stale');
  document.getElementById('mirror-view').classList.add('ready');
  busy = false; drain();
}
setInterval(() => {                       // stale detection
  const v = document.getElementById('mirror-view');
  if (!v.classList.contains('ready')) return;
  const limit = document.body.classList.contains('busy') ? 600 : 4000;
  v.classList.toggle('stale', performance.now() - lastAt > limit);
}, 200);
```

```css
.frame { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: fill; opacity: 0; transition: opacity .14s linear; }
.frame.front { opacity: 1; }
.mirror-skeleton {
  position: absolute; inset: 0; z-index: 1; overflow: hidden;
  background:
    radial-gradient(60% 46% at 30% 28%, rgba(86,140,255,.22), transparent 70%),
    radial-gradient(52% 42% at 76% 70%, rgba(94,96,255,.16), transparent 72%),
    linear-gradient(135deg, #0a1122 0%, #0d1630 48%, #091020 100%);
  transition: opacity .32s ease .08s, visibility 0s linear .4s;
}
.mirror-skeleton::before {
  content: ""; position: absolute; inset: -20%; opacity: .55;
  background: linear-gradient(100deg, transparent 34%, rgba(150,190,255,.16) 50%, transparent 66%);
  animation: skeletonSweep 1.35s linear infinite;
}
@keyframes skeletonSweep { from { transform: translateX(-42%); } to { transform: translateX(42%); } }
.mirror-view.ready .mirror-skeleton { opacity: 0; visibility: hidden; pointer-events: none; }
.mirror-view.ready .mirror-plane .frame.front { animation: mirrorBlurUp .52s cubic-bezier(.2,.7,.2,1) both; }
@keyframes mirrorBlurUp {
  0% { filter: blur(14px) brightness(.92) saturate(1.08); transform: scale(1.03); opacity: .55; }
  100% { filter: none; transform: none; opacity: 1; }
}
```

> The blur-up keyframe must run only on the **first** frame. In production, put the animation class on a one-off `.intro-blur` element/layer, not on `.frame.front` (otherwise every A/B flip would re-blur). The mockup uses a single image and is safe.

### 3.2 Optimistic cursor / click ripple / action markers at real coordinates

**When markers fire:** on the SSE `action` event (emitted by the backend immediately before `execute()`), not after `decide()` alone and never speculatively for unparsed JSON. Because the event reaches the browser in ~5–20 ms while `execute()` + post-action sleep + screenshot + next frame take ~250–500 ms, the ripple animates **before** the real pixels change — that is what makes it feel causal and instant. Once a frame or `action_done` event confirms the action, the marker transitions from pending to confirmed.

**Specs**

- **Cursor ghost:** 16 px radial blue/white dot with a 2 px dark ring (so it reads on both the white lab apps and dark sites) that glides to the target over 180 ms `cubic-bezier(.22,.8,.25,1)`; hidden on idle; dimmed (`.dim`) while gated. Not the OS cursor and never intercepts pointer events (`pointer-events:none`, `aria-hidden="true"`).
- **Step badge:** 18 px pill (`2`) offset +11/+8 px from the cursor; tabular numerals; keeps the eye linked to the timeline.
- **Click ripple:** two concentric rings expanding `scale(.35) -> 2.7` (final ≈ 49 px) over 620 ms with a 130 ms stagger + 9 px white core fading over 420 ms; blue on normal actions. In our 1280×720 still the frozen mid-state showed ~26 px/41 px rings perfectly legible over the 2048 button.
- **Drag:** rail line from `(x1,y1)` to `(x2,y2)` with a traveling dot (350 ms) + release ripple. **Scroll:** three chevrons at `(x,y)` fading in the `dy` direction. **Move:** cursor glide only, no ripple. **Type:** a small glass typing pill anchored near the last cursor position (or bottom-center if none) showing `typing “I can hear you now — can you hear me?”` with a blinking text caret; no fake keystrokes on the page. **Key:** keycap chip (e.g. `↑`, `Enter`) near the last cursor point + subtle press scale. **Navigate/go_back/reload:** a 2 px blue sweep across the top edge of the plane + URL chip; no cursor event.
- **Batch actions (up to 6):** coalesce cursor glides (if a new target arrives mid-glide, retarget the anchor; CSS transition handles it), pool ≤ 6 ripple nodes in the overlay (create/reuse, remove on `animationend`), never queue animations behind one another.
- **Gated pin (approval):** when `pending.action` has coordinates, draw a 44 px amber dashed pulsing ring + badge at the target, plus a label pill `◈ Send · waiting for your approval` 38 px above it, with the same SUPPORTING caption in the mirror bottom-right (`STEP 3 click (992, 612) · paused for approval`). It must not replace the text in the approval row/activity — it is an anchor. For coordinate-less actions (e.g. `press Enter on "Send"`), omit the pin and show only the gated row + caption.
- **In-mirror caption pill (bottom-right of plane):** `STEP 2 | click (879, 227) · New Game` during/after an action; stays while the action is the latest, fades after 1.8 s of idle, replaced on the next action. (Bottom-left keeps the existing "Real pixels · real clicks…" hint.)
- **Confirmation & failure:** `action_done`/frame with `action_id` flips the caption chip to a tiny ✓ (or simply stops the "executing…" hint in the activity row). If result starts with `"Error"` / `action_done.ok === false`, ripple rings turn red (`#ff6b76`) with a small ✕ badge and vanish after 1 s; activity row/chip turns red with the first line of the error.
- **Reduced motion:** no glide/ripple; cursor appears at the target, a static 1 px ring flashes 250 ms with no scale, gated pin is static dashed ring; caption text unchanged.

```css
.cursor-anchor { position: absolute; left: 0; top: 0; width: 0; height: 0; z-index: 5;
  transition: left .18s cubic-bezier(.22,.8,.25,1), top .18s cubic-bezier(.22,.8,.25,1); }
.ghost-cursor { position: absolute; left: -8px; top: -8px; width: 16px; height: 16px; border-radius: 50%;
  background: radial-gradient(circle at 34% 30%, #fff 0%, #b7dcff 42%, #4f8dff 78%, #2c5fe0 100%);
  box-shadow: 0 0 0 2px rgba(5,9,19,.78), 0 0 0 5px rgba(100,165,255,.2), 0 0 16px rgba(96,160,255,.9); }
.step-badge { position: absolute; left: 11px; top: 8px; min-width: 18px; height: 18px; padding: 0 5px; border-radius: 999px;
  display: inline-flex; align-items: center; justify-content: center;
  background: rgba(8,14,30,.92); border: 1px solid rgba(120,170,255,.55); color: #d9e8ff;
  font-size: 10.5px; font-weight: 750; font-variant-numeric: tabular-nums; }
.ripple { position: absolute; width: 18px; height: 18px; margin: -9px 0 0 -9px; border-radius: 50%; z-index: 4; }
.ripple::before, .ripple::after { content: ""; position: absolute; inset: 0; border-radius: 50%;
  border: 2px solid rgba(130,188,255,.95); box-shadow: 0 0 14px rgba(84,152,255,.55);
  animation: rippleOut .62s cubic-bezier(.2,.7,.3,1) forwards; }
.ripple::after { border-color: rgba(255,255,255,.92); animation-delay: .13s; }
.ripple .core { position: absolute; left: 50%; top: 50%; width: 9px; height: 9px; margin: -4.5px 0 0 -4.5px;
  border-radius: 50%; background: #fff; box-shadow: 0 0 16px rgba(130,190,255,.95); animation: coreFade .42s ease-out forwards; }
@keyframes rippleOut { from { transform: scale(.35); opacity: .95; } to { transform: scale(2.7); opacity: 0; } }
@keyframes coreFade { 0% { opacity: 1; transform: scale(.6); } 45% { opacity: 1; transform: scale(1.25); } 100% { opacity: 0; transform: scale(1.5); } }
.gated-pin { position: absolute; width: 44px; height: 44px; margin: -22px 0 0 -22px; border-radius: 50%; z-index: 4;
  border: 2px dashed rgba(251,191,36,.95); background: rgba(251,191,36,.13);
  box-shadow: 0 0 0 5px rgba(251,191,36,.12), 0 0 24px rgba(251,191,36,.38); animation: gatedPulse 1.5s ease-in-out infinite; }
.action-caption { position: absolute; right: 10px; bottom: 10px; z-index: 6; display: inline-flex; align-items: center; gap: 7px;
  padding: 4px 10px 4px 6px; border-radius: 999px; background: rgba(6,11,23,.82); border: 1px solid rgba(100,160,255,.32);
  color: #d6e7ff; font-size: 10.5px; font-weight: 600; backdrop-filter: blur(10px); white-space: nowrap; font-variant-numeric: tabular-nums; }
```

```js
// overlay controller (pooled nodes; all positions are % of the plane)
function overlayAction(a, srcW, srcH) {
  const anchor = ensureCursor();                          // one #cursor-anchor with cursor + step-badge
  anchor.style.left = pct(a.x, srcW); anchor.style.top = pct(a.y, srcH);
  anchor.querySelector('.step-badge').textContent = a.step;
  if (a.type === 'click' || a.type === 'double_click' || a.type === 'right_click') {
    const r = ripplePool.acquire(); r.style.left = pct(a.x, srcW); r.style.top = pct(a.y, srcH);
    r.classList.toggle('double', a.type === 'double_click'); // second ring delayed +90ms
    setTimeout(() => ripplePool.release(r), 780);
  }
  // drag/scroll/type/key/navigate -> dedicated anchor classes, see specs above
}
```

### 3.3 Streaming thought/action tokens into Activity

**Principle:** stream *clean user-facing fields* (the `thought`, `summary`, and optionally a draft `actions` preview) extracted incrementally from the planner’s JSON — never raw model JSON or hidden reasoning tokens.

**Backend**
- `Brain._invoke` currently blocks on `proc.communicate()`. Change it to read `proc.stdout` line-by-line (`asyncio.StreamReader.readline`) while draining stderr concurrently; for each OpenCode `{"type":"text","part":{...}}` line, accumulate text per part/ID and emit only the new suffix (some event streams send cumulative part text — compute deltas, don’t assume chunks).
- Feed the suffix through an incremental **JSON field extractor** state machine: skip whitespace/`{`; find `"thought"` / `"summary"` keys; once the opening quote is seen, decode JSON string escapes (`\" \\ \/ \b \f \n \r \t`, `\uXXXX` incl. surrogate pairs split across chunks) and emit decoded text as `channel:"thought"` deltas; optionally parse the `"actions"` array incrementally into coarse `{type, x, y}` drafts for a non-authoritative "Drafting next action · click (879, 227)" chip (`channel:"plan"`), only if `type` and numbers are complete. Buffer escapes; never emit malformed partial escapes.
- Throttle publishing in `agent.py`: batch deltas to **~50 ms or ≥ 12 chars** (≈ 15–25 SSE events/s max) as `stream` events; first delta timestamp gives `ttft_ms`; on `decide()` returning, publish `stream_end` with full text, `latency_ms`, `ttft_ms`. If the JSON never yields a `"thought"` key (e.g. `{"actions":…}` first) or the planner retries due to unparseable output, publish `stream_end {discarded:true}` and let the normal final `log` item appear.
- Steering that restarts an in-flight decision (§3.5) also discards the old stream (`discarded:true`) and starts a new `stream_id` at the same step.
- Data contract and examples are in §4.1/§4.3.

**Client (Activity)**
- On `step_start` (or first `stream` for a step), create the active step group immediately with a thought row in `.streaming` state: shimmer placeholder `Looking at the screen…` + ticking elapsed ms chip (`✦ 0.4s`). When the first `stream` delta arrives, replace the placeholder text in place (`textContent += delta` on a text node; no `innerHTML` re-parse) and show the caret (`<span class="stream-caret">`). On `stream_end`, remove the caret, freeze the row, attach final `✦ 1.42s` chip in the step header. Never append a second "thought" row for the same decision — the final `log` item with the same `stream_id` only updates metadata.
- Auto-scroll only while "stuck to bottom" (user is within 24 px of the bottom); otherwise show a small `↓ Latest` pill; when the user scrolls back to bottom, resume sticking. Scroll in `requestAnimationFrame`, not per token.
- **Orb thought tape:** while `status === "thinking"` and a thought stream is active, the orb pill shows `Thinking · “<tail of thought>…”` (last ~48 chars, whole label capped ~64 chars), updated at most every 120 ms (≈ 8 Hz) so it reads smoothly at 24 fps video. Falls back to `Thinking…` before first delta.
- **Streaming summary:** stream `summary` into the orb subtitle/done row when `done` tokens arrive so the final answer starts appearing before the JSON closes.
- **Motion/accessibility:** caret blink 0.9 s; reduced motion = no caret animation + no shimmer gradient (use static lighter text). Streaming rows are not inside an `aria-live` region; a visually hidden announcer receives only finalized semantic events (§3.9).
- **Debug:** when Timing is on, show `ttft 0.46s · stream 1.42s` as metadata that does not change line wrapping (see pitfall §6).

```css
.stream-caret { display: inline-block; width: 2px; height: 1em; margin-left: 2px; vertical-align: -2px;
  border-radius: 1px; background: #c9b8ff; animation: caretBlink .9s steps(2, start) infinite; }
@keyframes caretBlink { 50% { opacity: 0; } }
.log-item.streaming { background: rgba(167,139,250,.06); }
.log-item.preview { align-items: center; padding: 4px 8px; background: rgba(56,189,248,.04);
  border: 1px dashed rgba(56,189,248,.22); }
.shimmer-text { background: linear-gradient(90deg, #7fb2d8 0%, #e8f6ff 50%, #7fb2d8 100%);
  background-size: 200% 100%; -webkit-background-clip: text; background-clip: text; color: transparent;
  animation: shimmerText 1.6s linear infinite; }
@keyframes shimmerText { to { background-position: -200% 0; } }
```

### 3.4 Live task progress / timeline and per-step latency chips

**Task strip (busy only, 51 px, under side-card head)**

- Row 1: goal text (12 px/600, single line, ellipsis, full text in `title`), right-aligned elapsed `0:07` (11 px/650, tabular numerals, client timer started from `state.task_started_at` and re-synced on each `state` event so it survives reconnect).
- Row 2: phase stepper `SEE — THINK — ACT` (or `… — APPROVE` amber when waiting) with done phases in green and the active phase as a glowing dot + label; right side `Step 2 of 20 max`.
- 2 px indeterminate sweep line along the bottom edge; amber and slower (2.6 s) while waiting approval so the strip itself signals "paused on you". Use `role="progressbar"` without `aria-valuenow` (indeterminate) and `aria-label="Skydive is working on the task"`.
- When done/stopped: strip hides; the feed’s green done card keeps the summary + `Σ total` chip; status chip returns to `Ready`; intro stays collapsed for the session.

**Step timeline**

- Each step is a `<section class="step-group done|active|gated">` with a 24 px header: 18 px step number chip, `Step N`, uppercase phase chip (`THINKING`, `ACTING`, `DONE`, `NEEDS APPROVAL`), right-aligned latency chips. Rail below contains `.log-item` rows (reuse existing `.thought/.action/.result/.gated` styles, compacted).
- **Latency chips** (semantic icons reused from the log: `✦` thought, `➤` action, `Σ` total): `✦ 1.42s` for decision latency, `➤ 0.26s` for execution, live ticking `➤ 0.2s` while acting, `⏳ 0:12` wait timer while gated, `Σ 6.2s` task total on the done card. Color thresholds: fast `< 0.8 s` green-tinted value; normal `0.8–2.5 s` neutral light; slow `> 2.5 s` amber value. Always show the number and icon; color is secondary. Proposed definitions: `think_ms = brain.last_latency_ms` (decision incl. retries) and `ttft_ms` from first `stream` delta; `act_ms = execute()` duration; `capture_ms = _sync_frame()` after action. Step total = think + act + capture (sum of actions in batch). These come from `ms` blocks on log items and live events (§4.1).
- **Row content:** action rows format `click (879, 227)` in tabular numerals plus an optional short hint (button label when known from risk assessment/target text, else empty) separated by a dim dot; result rows keep plain text; gated rows show `click (992, 612) · Send · paused before high-impact action`. Keep existing kind icons/colors so the current visual language is preserved.
- **Collapse older steps (P1, long tasks):** once a new step starts, previous expanded `.step-group.done` may collapse to a single 26 px line `[1] ✓ click (370, 527) · 1.7s ▸` (click/Enter toggles); keep the latest completed step expanded. Not required in the mockup, recommended for 20-step tasks at 720p.
- **Live stepping:** on `step_start`/`state.step` change, the previous step header flips `ACTING -> DONE` and stops ticking chips; the new active group is inserted with header + "Looking at the screen…" row. `phase` from state drives the stepper and chip; phases: `observe` (frame + page info, brief), `think` (decision/streaming), `act` (executing actions), `approve` (gated), `settle` (post-action frame). Keep legacy `status` values (`idle|thinking|acting|waiting_approval|stopping`) for compatibility and add `phase` alongside.
- **Debug mode:** add the 22 px `.debug-strip` under the task strip: `step 2 · decide 1.42s · exec 0.26s · capture 0.11s · ttft 0.46s · 12.4 fps`, and per-row metadata in a non-wrapping slot (see §3.8).

```css
.task-strip { position: relative; flex: none; padding: 8px 13px 10px; border-bottom: 1px solid var(--line-soft);
  background: linear-gradient(180deg, rgba(56,110,255,.10), rgba(56,110,255,.025)); overflow: hidden; }
.task-strip.tone-amber { background: linear-gradient(180deg, rgba(251,191,36,.085), rgba(251,191,36,.02)); }
.ts-top { display: flex; align-items: baseline; gap: 10px; }
.ts-goal { flex: 1; min-width: 0; font-size: 12px; font-weight: 600; color: #eaf2ff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ts-elapsed { flex: none; font-size: 11px; font-weight: 650; color: #bfd2f5; font-variant-numeric: tabular-nums; }
.ts-bottom { margin-top: 5px; display: flex; align-items: center; gap: 10px; }
.ts-phases { display: flex; align-items: center; gap: 5px; font-size: 9.5px; font-weight: 700; letter-spacing: .06em;
  text-transform: uppercase; color: #6f82a6; white-space: nowrap; }
.ts-phase.done { color: #8fe0bd; } .ts-phase.active { color: #dbe8ff; }
.ts-phase.active::before { content: ""; display: inline-block; width: 5px; height: 5px; border-radius: 50%;
  background: #7db6ff; box-shadow: 0 0 7px rgba(110,170,255,.95); margin-right: 4px; vertical-align: 1px; animation: blink 1.1s infinite; }
.ts-count { margin-left: auto; font-size: 10px; font-weight: 600; color: #8195b9; font-variant-numeric: tabular-nums; }
.ts-progress { position: absolute; left: 0; right: 0; bottom: 0; height: 2px; overflow: hidden; background: rgba(120,150,220,.08); }
.ts-progress::after { content: ""; position: absolute; top: 0; bottom: 0; width: 38%;
  background: linear-gradient(90deg, transparent, #6aa6ff 40%, #a6d4ff 60%, transparent);
  animation: tsSweep 1.65s cubic-bezier(.4,.1,.3,.9) infinite; }
@keyframes tsSweep { from { left: -42%; } to { left: 104%; } }

.step-group { border-radius: 12px; padding: 1px 2px 2px; }
.step-group.active { background: rgba(56,110,255,.055); box-shadow: inset 0 0 0 1px rgba(100,150,255,.13); }
.step-group.gated  { background: rgba(251,191,36,.055); box-shadow: inset 0 0 0 1px rgba(251,191,36,.15); }
.step-head { display: flex; align-items: center; gap: 6px; height: 24px; padding: 0 5px; }
.step-no { width: 18px; height: 18px; flex: none; border-radius: 6px; display: grid; place-items: center;
  font-size: 10.5px; font-weight: 750; background: rgba(255,255,255,.08); color: #c6d6f2; font-variant-numeric: tabular-nums; }
.step-group.active .step-no { background: rgba(79,141,255,.3); color: #e6f0ff; }
.step-group.done   .step-no { background: rgba(74,222,159,.18); color: #8ef0c9; }
.step-group.gated  .step-no { background: rgba(251,191,36,.24); color: #ffe4a6; }
.phase-chip { font-size: 9px; font-weight: 750; letter-spacing: .06em; text-transform: uppercase; padding: 2px 6px;
  border-radius: 999px; background: rgba(255,255,255,.06); color: #96a9cc; border: 1px solid var(--line-soft); white-space: nowrap; }
.phase-chip.thinking { color: #cfc0ff; background: rgba(167,139,250,.14); border-color: rgba(167,139,250,.24); }
.phase-chip.acting   { color: #93dcff; background: rgba(56,189,248,.13); border-color: rgba(56,189,248,.24); }
.phase-chip.done     { color: #8fe8c6; background: rgba(74,222,159,.12); border-color: rgba(74,222,159,.22); }
.phase-chip.gated    { color: #ffda8c; background: rgba(251,191,36,.13); border-color: rgba(251,191,36,.24); }
.step-chips { margin-left: auto; display: flex; align-items: center; gap: 4px; }
.ms-chip { display: inline-flex; align-items: center; gap: 3px; height: 18px; padding: 0 5px; border-radius: 6px;
  background: rgba(255,255,255,.05); border: 1px solid var(--line-soft); font-size: 9.5px; font-weight: 600;
  color: #9fb1d0; font-variant-numeric: tabular-nums; white-space: nowrap; }
.ms-chip b { font-weight: 750; color: #d7e5ff; }
.ms-chip.fast b { color: #a6ecd0; } .ms-chip.slow b { color: #ffd58a; }
.step-rail { position: relative; margin: 0 4px 0 13px; padding-left: 11px; display: flex; flex-direction: column; gap: 3px; }
.step-rail::before { content: ""; position: absolute; left: 0; top: 2px; bottom: 6px; width: 1px; background: rgba(145,170,225,.16); }
.step-rail .log-item { padding: 4px 7px; border-radius: 9px; }
.step-rail .log-item .log-text { font-size: 11.5px; line-height: 1.4; }
body.busy .intro-card { display: none; }
```

> Production legibility: the mockup’s 9–9.5 px chip labels read well in a lossless 720p still, but H.264 at 720p/24 fps softens them. Bump `phase-chip`/`ms-chip`/keycap text to **10–10.5 px** (chip height 19–20 px) for production; the feed still fits because active + one completed step is ~300 px.

### 3.5 Steering / barge-in input while a task runs (replace Stop-first)

**Interaction**

- While busy, the input stays enabled and focused-capable. The send button swaps `↵` for a violet steer glyph (arrow curving into flow) with `aria-label="Steer Skydive (Enter)"`; dock hint shows `↵ steer` `Esc stop`; placeholder: `Steer or add to the task…` (or `… type approve / cancel…` while approval is pending). Stop stays as the compact red `■ Stop` button with `Esc` shortcut, not the required first step.
- Pressing Enter (or clicking send) while busy calls `POST /api/steer {text, source:"text", client_id}`. Immediately (optimistically, <50 ms) a violet `.steer-chip` appears at the top of the Activity feed: `↪ Steering queued · “Skip checking the score — just make the four moves.” [applies next step] [×]`, and the input clears. On the server event:
  - `status:"queued"` -> keep chip, label `applies next step`;
  - `status:"applied_now"` -> chip flips to green tick `Applied — replanning now` for ~1.6 s, then folds away (a new streaming thought row with the same step header shows "Planning again with your steering…");
  - `status:"applied"` -> on `step_start` for the step that consumed it, chip state shows `Applied · step 3` briefly and folds into that step’s rail as a small `You · steer: …` row (or removes the top chip after 1.5 s — keep the content visible in the step).
  - `status:"cancelled"` -> chip fades out; `status:"rejected"` + `reason` -> chip turns red with reason and restores the text into the input if it is still empty.
  - Clicking `×` calls `DELETE /api/steer/{id}` (only allowed while queued); chip disappears optimistically and error toast on failure.
- Stop vs steering: `■ Stop` and `Esc` still stop the task (and cancel any pending approval). Stop does **not** clear typed-but-unsent input. If the user clicks a suggestion chip while busy, keep suggestions hidden (unchanged); typing is the steering path.
- Ephemeral feedback for immediate apply: toast/subtitle `Steering applied — replanning…` when `applied_now` arrives.

**Server semantics for `/api/steer`** (single busy-path endpoint; handles approval words, stop words, and queueing so voice/text share one route)

| Current state | Input | Result |
|---|---|---|
| `idle` | any | `409 {ok:false, message:"Skydive is idle — send it as a command."}` (client should use `/api/command`) |
| `waiting_approval` | matches approve phrase | resolve approval `True`, `stream/steer` response `{ok:true, result:"approved"}`; resolution recorded `by:"voice"` for voice source else `"text"` |
| `waiting_approval` | matches deny phrase | resolve approval `False`, `{ok:true, result:"denied"}` |
| any busy | matches stop phrase (`stop/abort/halt/cancel` alone or with "now/please"; careful: "cancel the email draft" is steering, only exact short stop intents match — same regexes currently in `server.py:229–235`) | `agent.stop()`, `{ok:true, result:"stopped"}` |
| `thinking` (decision in flight, before actions executed) | anything else | **restart now:** cancel in-flight brain (`brain.cancel()` terminates subprocess), discard partial stream, append steering to `active_directives`, restart `decide` at the same step with steering injected; `{ok:true, result:"steered", steer_id, apply:"now"}`; event `status:"applied_now"`. Cost: one extra model call, but honors "don't click that" before any action runs. |
| `acting` (mid-batch) | anything else | enqueue steering (`max 4`; beyond -> `409 {ok:false, message:"Too many queued steering notes — press Esc to stop."}`); applied at the next `decide` boundary; `{ok:true, result:"steered", steer_id, apply:"next_step"}` |
| `stopping` | anything | `409 {ok:false, message:"Skydive is stopping…"}` |

**Prompt injection:** in `brain.build_prompt`, add a clearly delimited section (only when non-empty):

```
USER STEERING (sent while you were working; newest last — these override the
original goal or earlier plan wherever they conflict; follow all of them):
- [step 2] Skip checking the score — just make the four moves.
```

- Keep an `active_directives: list[str]` on the agent for the whole task (not just one step) so a steering note persists; trim to the last ~6 entries, cap each at 500 chars, normalize newlines. Consume-on-apply only controls the UI "applied" event, not forgetting the directive.
- Treat steering as user text: delimit it, cap length, don't let it masquerade as system instructions (same trust level as the original goal).
- If the task is waiting on approval and the user steers, keep the approval pending; steering is injected into the next decision if they approve, or simply discarded when they deny (publish `status:"cancelled", reason:"approval_denied"`).

```css
.cmd-send.steer { background: linear-gradient(135deg, #4d7dff, #7c63ff); }
.dock-hint { display: none; align-items: center; gap: 4px; flex: none; font-size: 10px; color: #7f92b6; white-space: nowrap; }
body.busy .dock-hint { display: inline-flex; }
kbd { display: inline-flex; align-items: center; justify-content: center; min-width: 16px; height: 16px; padding: 0 4px;
  border-radius: 4px; background: rgba(255,255,255,.07); border: 1px solid rgba(145,170,225,.22); border-bottom-width: 2px;
  color: #bccbe7; font-size: 9.5px; font-weight: 650; line-height: 1; }
.steer-chip { display: flex; align-items: center; gap: 7px; padding: 5px 6px 5px 9px; border-radius: 10px;
  background: rgba(124,108,255,.13); border: 1px solid rgba(142,130,255,.28); color: #d9d3ff; font-size: 11px;
  animation: logIn .2s ease-out; }
.steer-chip .steer-ico { color: #b1a6ff; font-weight: 750; flex: none; }
.steer-chip .steer-text { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.steer-chip .steer-text b { font-weight: 650; color: #f3f0ff; }
.steer-chip .steer-state { flex: none; font-size: 9.5px; font-weight: 650; color: #b3a9ff; background: rgba(124,108,255,.16);
  padding: 2px 6px; border-radius: 999px; white-space: nowrap; }
.steer-chip .steer-x { flex: none; width: 17px; height: 17px; border: none; background: transparent; color: #9d95d6;
  cursor: pointer; border-radius: 50%; font-size: 12px; line-height: 1; display: grid; place-items: center; }
```

### 3.6 Faster listening feedback: waveform, interim transcript, barge-in

**States (single client state machine):** `idle -> requesting_mic (permission prompt) -> listening (level, elapsed, interim, stable tail) -> transcribing (final upload in flight, last interim stays visible, shimmer) -> submitting -> steering | idle`. `mic.busy` today hides the difference between "transcribing" and "waiting to restart recorder"; surface it.

**Immediate feedback (<100 ms)**
- On click/Space, synchronously add `.listening` to `#command-dock` and `body`, switch orb class/pill, hide suggestions, reveal the in-dock `.voice-live` row **before** awaiting `getUserMedia` (so even the permission prompt has a visible "Allow microphone access…" state). Mic button shows a soft red-ring pulse (existing dot animation extended to the button ring); orb glow pulses; pill label `Listening · 0:02` ticking 1 Hz with the existing round stop button.
- **Live level:** reuse the existing `AnalyserNode`. Run a `requestAnimationFrame` meter loop only while listening: compute RMS, smooth (`v = v*0.72 + rms*0.28`) and drive 5 CSS bars via inline `scaleY`/`height` or a CSS var `--level` on the orb glow (`transform: scale(calc(1 + var(--level) * .22))`), plus optionally a subtle dock border brightness. Stop the rAF loop when not listening (don’t keep a 60 fps loop running while idle). The existing 70 ms `setInterval` VAD stays for silence detection, but don’t use it for the visual meter.
- **Live transcript row:** `.voice-live` shows `YOU` + interim text + caret. Render stable prefix in full color and the newest unstable words in dim `.tail` (compute longest common prefix between consecutive partials; replace the tail text, keep prefix untouched to avoid flicker). While waiting for the first partial, show `Listening…` in dim text and the waveform; after speech ends, keep the last interim visible with `.transcribing` shimmer and `Transcribing locally…` appended/right-aligned. On final text, replace with final text for ~300 ms then submit (or submit immediately and turn the row into a "Sent" chip / fade out after command ack).
- **Right-side hint in the row:** `Space stop · Esc cancel` while idle-listening; when busy (steering by voice) the dock hint already covers keys, so show `Esc cancel` only. If approval is pending, keep the approval row visible and swap its `.ap-voice` slot to waveform + `Listening…` + interim; the deck height stays 89 px.

**Interim transcription backend (local only)**
- Do **not** use the browser Web Speech API — Chrome routes it to a vendor service and breaks the "Voice stays local" promise.
- Client keeps the current MediaRecorder loop. While `listening && speechStarted` and a partial request is not in flight, every ~500 ms snapshot the current `mic.chunks` into a Blob and send `POST /api/transcribe/partial` (`audio`, `session_id`, `seq`, optional `duration_ms`). Single-flight per session: skip the tick if a partial is in flight; ignore responses whose `seq` is stale; never start a partial once the final upload has begun; abort in-flight partial fetch with `AbortController` on stop (server may continue finishing it, that’s fine).
- Server route reuses the existing ffmpeg + CrispASR pipeline in the threadpool (no `ensure_crisp` wait per call once healthy; `ensure_crisp` only warms). Partial requests must never surface errors to the user: always `200 {ok:true, seq, session_id, text, final:false, latency_ms}`; if ffmpeg can’t decode an early WebM snapshot or text is empty, return `text:""`. Decode to 16 kHz mono WAV (consider a 3–4 s low-bitrate `-ar 16000 -ac 1` path for partials). Final upload uses the existing `/api/transcribe` (add `session_id`) and is authoritative — its text replaces any interim.
- **Fallback when partial endpoint is unavailable/slow:** hide interim gracefully and keep the row in the "Listening…" / "Heard you — transcribing locally…" states; never leave the user staring at an unchanged pill. Feature-detect once (`partialSupported` flag after first 404/405) to avoid a request every 500 ms.

**Barge-in**
- `startListening()` must immediately duck/stop Skydive’s own voice: `const a = $('tts-audio'); a.pause(); a.currentTime = 0;` bump a `ttsEpoch` and abort any in-flight `/api/tts` fetch (`AbortController`) so a late-resolving speak event cannot start playing over the mic. `speakText()` checks `listening || ttsEpoch !== startEpoch` after every await. Reset `ttsPlaying = false` in `finally` and clear any queued speak.
- Orb click / Space while a task runs starts listening immediately and routes the transcript through `/api/steer` (stop words still stop; other text steers). While idle-listening over a finished task, the transcript goes to `/api/command`. While approval is pending, transcript goes to `/api/steer` which resolves approve/deny phrases by voice.
- Cancel: `Esc` (or clicking the orb again, or the pill stop button) during `listening` ends capture **without** transcribing or submitting. Today clicking orb toggles off then discards the in-progress recording anyway, so no lost behavior; make it explicit and show `Esc cancel` in the row. When in `transcribing`, `Esc` should abort the final upload result (ignore it) rather than submitting after the user cancelled.

```css
.wave { display: inline-flex; align-items: center; justify-content: center; gap: 2.5px; width: 30px; height: 20px; flex: none; }
.wave i { width: 3px; height: 30%; border-radius: 2px; background: linear-gradient(180deg, #b7dcff, #5f9bff);
  transition: height .08s linear; } /* live mode sets heights from RMS; mockup uses keyframes for stills */
.vl-body { flex: 1; min-width: 0; display: flex; align-items: baseline; gap: 7px; overflow: hidden; white-space: nowrap; }
.vl-you { flex: none; font-size: 9.5px; font-weight: 750; letter-spacing: .07em; text-transform: uppercase; color: #8fc0ff; }
.vl-interim { font-size: 12.5px; font-weight: 520; color: #eef4ff; overflow: hidden; text-overflow: ellipsis; }
.vl-interim .tail { color: #8ea4cb; }
.vl-caret { flex: none; align-self: center; display: inline-block; width: 2px; height: 14px; border-radius: 1px;
  background: #9fc8ff; animation: caretBlink .9s steps(2, start) infinite; }
.command-dock.listening { border-color: rgba(255,100,110,.34); box-shadow: 0 20px 50px rgba(0,0,0,.48), 0 0 0 4px rgba(255,86,102,.055), inset 0 1px 0 rgba(255,255,255,.07); }
.command-dock.listening .cmd-mic { box-shadow: 0 0 0 4px rgba(255,86,102,.1); }
```

```js
// single-flight interim loop (client sketch)
let partialTimer = null, partialBusy = false, partialSeq = 0, sessionId = crypto.randomUUID(), lastPartial = '';
function startPartials() {
  stopPartials();
  partialTimer = setInterval(async () => {
    if (!listening || !mic.speechStarted || mic.busy || partialBusy || !mic.chunks.length) return;
    partialBusy = true; const seq = ++partialSeq; const ac = new AbortController(); partialAbort = ac;
    try {
      const fd = new FormData();
      fd.append('audio', new Blob(mic.chunks, { type: mic.recorder?.mimeType || 'audio/webm' }), 'partial.webm');
      fd.append('session_id', sessionId); fd.append('seq', String(seq));
      const r = await fetch('/api/transcribe/partial', { method: 'POST', body: fd, signal: ac.signal });
      if (!r.ok) { if (r.status === 404 || r.status === 405) partialSupported = false; return; }
      const d = await r.json();
      if (listening && d && d.seq === seq && typeof d.text === 'string' && d.text.trim()) renderInterim(d.text.trim());
    } catch {} finally { partialBusy = false; }
  }, 500);
}
function renderInterim(text) {
  const prev = lastPartial; lastPartial = text;
  let i = 0; const max = Math.min(prev.length, text.length);
  while (i < max && prev.charCodeAt(i) === text.charCodeAt(i)) i++;       // longest common prefix
  const row = document.getElementById('vl-interim');
  row.textContent = text.slice(0, i);
  const tail = document.createElement('span'); tail.className = 'tail'; tail.textContent = text.slice(i);
  row.appendChild(tail);
}
```

### 3.7 Compact approval row with countdown and voice hint

**Spec**

- Lives as the 34 px top row of the decision deck (§2.1), with amber tint (`rgba(251,191,36,.085)` background, `rgba(251,191,36,.3)` border) and `popIn` 180 ms. Contents: 24 px `◈` badge; title `Click “Send” to Andrew Hanly?` (derived from a short human label, e.g. `Click “Send” to {recipient}?` or `Click “Send”?`); inline subline `Skydive Mail · auto-cancels in 47s if unanswered`; voice hint chip with mic glyph + `say “approve” or “cancel”`; buttons `N Cancel` (ghost) and `Y Approve` (primary) with keycaps; 28 px conic ring timer with `47s` in the center. Full width inside the 940 px dock, single line — verified at both target sizes.
- **Countdown semantics = fail-safe auto-cancel, never auto-approve.** When unanswered for `timeout_ms` (default **60 000 ms**, env `SKYDIVE_APPROVAL_TIMEOUT_S`, clamped 15–300 s), the server resolves the pending future as `False`, logs warn `Approval timed out after 60s — stopped before {label}.`, finishes the task as `denied`/timeout (no click, no speech claim of success). Client shows ring depleting from full (`--p = remaining/timeout`) and subline counting down each second; ≤10 s adds `.expiring` (red-tinted border/ring, text color) and announces once via the polite status region ("Approval cancels in 10 seconds"); at 0 buttons disable and row collapses after the `approval_resolved` event. Animation can use CSS `conic-gradient` + mask (mockup) or an SVG circle with `stroke-dashoffset`.
- **Buttons & keyboard:** `Y`/`A` approve, `N` cancel only while approval is pending and focus is not in an editable field or modifier-pressed (`!e.metaKey && !e.ctrlKey && !e.altKey`, `e.target` not `input/textarea/select/[contenteditable]`). No global `Enter` shortcut for Approve. When the approval row appears, do not steal focus from `#cmd-input` if the user is already typing there (they may be typing "approve"); otherwise focus the dialog container (`tabindex="-1"`) so Tab reaches Cancel first; buttons have visible focus rings. After resolution, return focus to `#cmd-input` if focus was inside the bar or on body. Disable both buttons immediately on click; show inline spinner/label change (`Approving…` / `Cancelling…`); on HTTP error re-enable and toast. Send `{approve, id}` to `/api/approval` so a stale click after timeout/voice resolution gets 409 "Nothing is waiting for approval." and the row just closes.
- **Voice hint behavior:** static hint by default; when listening while pending, swap the `.ap-voice` slot to waveform + `Listening…` + interim words. Server resolves `approve`/`cancel` phrases through `/api/steer` (and keeps `/api/command` behavior for compatibility). On resolution, event `approval_resolved {by:"voice"|"ui"|"timeout"|"stop", wait_ms}` drives a transient activity line `Approved by voice · 1.2s` / `Cancelled by you · 3.4s` and a toast (`Approved — clicking Send…`).
- **Gated row/overlay:** add the `NEEDS APPROVAL` step group + gated row in Activity and (when coordinates exist) the amber pin/label on the mirror (§3.2). While waiting, orb pill = `Waiting for your approval`, status chip amber, task strip `tone-amber` with `APPROVE` active and slow sweep, step chip shows `Step 3 / 20`. TTS: optional "Waiting for your approval" is not currently spoken; keep silent or let user ask.
- **Accessibility:** container `role="dialog" aria-modal="false" aria-labelledby="ap-title" aria-describedby="ap-sub" tabindex="-1"`; title uses the real target and page name (`Skydive Mail`) so it is self-contained; subline includes the timeout in text (not only the ring); timer has `role="timer"` and is `aria-live="off"` (don’t announce every second; announce only the 10 s threshold and the resolution); buttons are real `<button>`s with `aria-keyshortcuts="Y"` / `"N"`; keycap labels are visual hints, not the accessible name.

```css
.approval-bar { flex: none; width: 100%; height: 34px; display: flex; align-items: center; gap: 8px;
  padding: 0 6px 0 7px; border-radius: 11px; background: rgba(251,191,36,.085); border: 1px solid rgba(251,191,36,.3);
  animation: popIn .18s ease-out; }
.approval-bar.expiring { border-color: rgba(248,113,113,.46); background: rgba(248,113,113,.075); }
.ap-icon { width: 24px; height: 24px; flex: none; border-radius: 50%; background: rgba(251,191,36,.18); color: #fbbf24;
  display: flex; align-items: center; justify-content: center; font-size: 12px; font-weight: 750; }
.ap-text { flex: 1; min-width: 0; display: flex; align-items: baseline; gap: 7px; line-height: 1; white-space: nowrap; overflow: hidden; }
.ap-title { flex: none; max-width: 47%; font-size: 12px; font-weight: 650; color: #f8f9ff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ap-text small { flex: 1; min-width: 0; font-size: 10px; font-weight: 450; color: #a6b3ce; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ap-voice { display: inline-flex; align-items: center; gap: 4px; flex: none; padding: 4px 7px; border-radius: 8px;
  background: rgba(255,255,255,.045); border: 1px solid var(--line-soft); color: #9fb2d4; font-size: 10px; white-space: nowrap; }
.ap-voice b { color: #e2ecfd; font-weight: 650; }
.ap-actions { display: flex; align-items: center; gap: 5px; flex: none; }
.approval-bar .btn { height: 26px; padding: 0 8px; border-radius: 8px; font-size: 11px; display: inline-flex; align-items: center; gap: 4px; }
.ap-timer { position: relative; flex: none; width: 28px; height: 28px; display: grid; place-items: center; }
.ap-timer .ring { position: absolute; inset: 0; border-radius: 50%;
  background: conic-gradient(#fbbf24 calc(var(--p, .78) * 360deg), rgba(251,191,36,.15) 0);
  -webkit-mask: radial-gradient(farthest-side, transparent calc(100% - 3px), #000 calc(100% - 2.4px));
          mask: radial-gradient(farthest-side, transparent calc(100% - 3px), #000 calc(100% - 2.4px)); }
.ap-timer span { position: relative; font-size: 9.5px; font-weight: 750; color: #ffe2a0; font-variant-numeric: tabular-nums; }
.approval-bar.expiring .ap-timer .ring { background: conic-gradient(#ff6b76 calc(var(--p, .1) * 360deg), rgba(255,107,118,.16) 0); }
```

> Implementation pitfall from the mockup: the live countdown must update only the text node, `--p` variable, and `.expiring` class — never re-render `innerHTML` every second, or buttons lose focus/hover and the popIn animation replays.

### 3.8 Latency / timing debug toggle

**Spec**

- Top bar gains a compact pill toggle `⏱ Timing` (`button.timing-toggle`, `aria-pressed`, persisted in `localStorage["skydive.debug"]`, also enable with `?debug=1`). It sits after `Speak replies`; at 1280×720 the top-right group still clears the centered orb by ~15 px (verified in mockup), and the ≤1180 px media query can shrink/hide the label to a clock icon if needed.
- **Default OFF** so the idle/demo surface stays clean (tutorial aesthetic). State is per-browser only; no backend setting required.
- **When ON:**
  1. `.debug-strip` (22 px) under the task strip: `step 2 · decide 1.42s · exec 0.26s · capture 0.11s · ttft 0.46s · 12.4 fps` (tabular numerals, ellipsis at narrow widths; full values in `title`).
  2. Mirror top-right `.mirror-debug` chip: `12.4 fps · age 84 ms · 1408×777 · q55` (hidden by default; hidden again while `.stale` shows its own chip). Computed from received `frame` events over a 1 s sliding window, `age = now - ev.ts` (same machine clock).
  3. Per-row metadata: also render `item.detail` for old logs, plus `ttft`, `stream`, `exec`, `capture`, `risk`, `optimistic +18ms`, `awaiting real frame` etc. **Use non-wrapping slots:** either append short metadata to the row’s `title` attribute and a right-aligned `.row-ms` column (`margin-left:auto; flex:none`) or a separate second line in a compact mono font — do not inject inline text into the middle of the sentence. In our mockup the inline `.dbg` span changed line wrapping and pushed the feed 57 px past the viewport at 720p; toggling debug must not reflow the conversation. With real non-wrapping columns the active + one completed step still fits or scrolls normally via stick-to-bottom.
  4. Done card / final log shows the paper-trail summary: `Total 8.4s · think 5.1s · act 2.0s · frames 0.7s · first token 0.46s`; voice turns show `stt 0.64s (partial 0.41s) · submit 0.03s`.
  5. Optional (P2): a collapsible `<details class="debug-drawer">` in the side footer listing raw timing JSON for the last task, and `GET /api/state?debug=1`? Not necessary; all data can come from events/logs.
- **Keep color coding semantic** (fast/normal/slow thresholds in §3.4). The toggle title: "Show latency and pipeline timing details".
- **Honesty:** frame-age/fps numbers must be measured, not simulated constants; if frames are event-driven from screencast, show `on change + 2s heartbeat` instead of a misleading idle fps.

```css
.timing-toggle { display: inline-flex; align-items: center; gap: 5px; height: 27px; padding: 0 9px; border-radius: 999px;
  background: rgba(255,255,255,.055); border: 1px solid var(--line); color: #b7c8e6; font-size: 11.5px; font-weight: 600; cursor: pointer; white-space: nowrap; }
.timing-toggle svg { width: 12px; height: 12px; opacity: .85; flex: none; }
.timing-toggle[aria-pressed="true"] { background: rgba(79,141,255,.2); border-color: rgba(110,160,255,.42); color: #dbe9ff; }
.mirror-debug { position: absolute; top: 10px; right: 10px; z-index: 7; display: none; padding: 3px 8px; border-radius: 8px;
  background: rgba(5,9,19,.8); border: 1px solid rgba(120,170,255,.24); color: #a8d8ff; font-size: 9.5px; font-weight: 600;
  font-variant-numeric: tabular-nums; backdrop-filter: blur(10px); white-space: nowrap; }
body.debug-on .mirror-debug { display: block; }
.debug-strip { display: none; flex: none; padding: 5px 13px; border-bottom: 1px solid var(--line-soft);
  background: rgba(4,8,18,.55); font-size: 9.5px; line-height: 1.45; color: #8fb4dd; font-variant-numeric: tabular-nums;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
body.debug-on .debug-strip { display: block; }
```

### 3.9 Graceful state transitions and accessibility

**State machine (explicit, no flicker)**

- `idle -> submitting -> thinking(observe|thinking|acting) <-> waiting_approval -> … -> done|stopped|error -> idle`.
- **Optimistic submit:** on Enter/suggestion click, immediately (before awaiting `/api/command`) append a provisional user row (`pending:true`, slightly translucent + tiny clock glyph, keyed by `client_id`), show the task strip with the goal + `Starting Skydive…` phase and elapsed `0:00`, set status chip `Starting…`, hide suggestions, disable duplicate submit until ack. When the `state`/`log` user event arrives with the matching `client_id` (or first `state` with `task_id` bump), reconcile the provisional row instead of adding a second one; on HTTP error, remove/mark the provisional row red inline with a Retry button and toast the server message, restoring suggestions. This closes the 100–300 ms command POST gap that otherwise feels dead after Enter.
- **Server state is authoritative** for status/step/pending; client-only overlays (optimistic markers, provisional rows, elapsed timers) reconcile or roll back on events. Missing `client_id` from backend (backward compatible) -> reconcile by next `state` where `status != idle` within 500 ms.
- **Busy definition:** `isBusy(status)` as today; while listening, don't hide established activity; the intro card collapses once `logs` contains a user/done item or any task ran in this tab (`sessionStorage` optional).
- **Orb/pill:** update text only when changed (`setText` helper); keep pill DOM mounted and toggle a `.show` class with opacity/translate 160 ms instead of `display:none` when hiding (avoids hard pop at the top of the recording). Orb classes map: `idle`, `listening`, `working` (plus `waiting` modifier for amber pulse when approval pending, optional). Pill copy: thinking with stream `Thinking · “…”`; acting `Working: click (879, 227)`; waiting `Waiting for your approval`; stopping `Stopping…`. Done subtitle shows final summary 5.2 s (already exists) and should start streaming when `summary` tokens arrive.
- **Done/stopped/error:** on `done`, step chip hides, task strip hides, last phase chip flips `DONE`, done card appears + `Σ` chip, orb pill fades, status chip returns `Ready` after ~1.2 s settle (keep final done row highlighted); on `stopped`, append a compact system row `Stopped — nothing else ran.` (if not already) and restore idle immediately; on `error`, keep error row + task strip with red tone until next command so user sees what failed.
- **Reconnect:** keep one `EventSource` reference; on `online`/`onerror` let EventSource auto-reconnect (don't call `connectEvents()` again while `readyState !== 2`; if you do recreate, close the old one first). On `es.onopen` after a reconnect (not first connect), fetch `/api/state` and `/api/logs?limit=160` (or `/api/state` if it includes logs) to resync, rebuild feed idempotently by log item `id` (dedupe), and clear stale/optimistic pending markers. Server SSE `id:` field + `seq` on events/state lets future incremental resume work; snapshot resync is sufficient now.

**Accessibility**

- **Live regions:** remove `aria-live="polite"` from the whole `#activity` list (token deltas would machine-gun screen readers). Set `#activity` `role="log" aria-live="off" aria-label="Skydive activity"`. Add a visually hidden `#sr-announcer` (`role="status" aria-live="polite" aria-atomic="true"`) that gets concise finalized strings: `Thinking, step 2`, `Action: click 879, 227`, `Result: Clicked…`, `Done: …`, `Stopped.`, `Error: …`, `Approval cancels in 10 seconds`. Approval requests use a separate `role="alert"`/assertive announcement (`Skydive needs approval: click Send to Andrew Hanly. Approve or cancel.`) because they block. Interim voice partials stay out of live regions; announce only state transitions (`Listening`, `Transcribing`, `Heard: open the mail app…` once final).
- **Keys:** Space toggles listening only when `e.target` is `body` (or not inside `input, textarea, select, button, a, [role="button"], [contenteditable]`) and no modifiers — fixes the current bug where Space on a focused Approve button also starts listening. `Esc`: cancel listening (and discard capture) if listening; else cancel pending approval? — careful: Esc during approval = Cancel/deny (same as N; safe direction); else if busy = stop task (consistent with terminal agents and the dock hint, even from the input; users who want to blur can click outside — document in tooltip); else blur input. `Enter`: submit/steer; ignore when `e.isComposing` (IME) or `keyCode === 229`; Shift+Enter not needed for single-line input. `Y`/`N` approval only when pending and not typing. Allow `?` help? optional.
- **Reduced motion:** `@media (prefers-reduced-motion: reduce)` disables orb morph/pulse, skeleton sweep (static gradient), blur-up, A/B crossfade (instant swap), cursor glide/ripple (static ring marker + caption), shimmer text (solid color), caret blink (steady caret), wave bar animation (static steady bars driven by level only), indeterminate sweep (static 40% bar), gated pulse, gauge sweep. Keep all informational text and state colors; no feature depends on animation.
- **Focus visible:** add consistent `:focus-visible { outline: 2px solid #8fc1ff; outline-offset: 2px; }` for `.timing-toggle, .cmd-mic, .cmd-send, .stop-btn, .ghost-btn, .suggest, .btn, .steer-x, #orb` (currently only #orb has one).
- **Semantics/labels:** `#mirror` keeps its descriptive `alt`; overlay is `aria-hidden="true"` because the same facts are in the activity log/announcer. Phase changes reflected as text, not just color (chips have words; latency chips have numbers + icon). `#cmd-input` has `aria-label="Command or steering input"` whose label can switch dynamically? Keep stable label + `aria-describedby` hint; placeholder alone isn't a label. Approval dialog labelled by title+subline; buttons real buttons; keycaps wrapped in `aria-hidden="true"` (or `aria-keyshortcuts`).
- **Contrast/size:** muted 10 px notes (`#7082a3`) are borderline at 720p/video; keep essential metadata ≥ 10.5–11 px and raise text contrast where it carries state (countdown, phase chips). Decorative privacy note can stay small. Don’t rely on hue alone for fast/slow latency (number + icon present).
- **The `@media (max-width: 980px)` block** must be updated for the new markup: expanded dock remains 940 px max / `calc(100vw - 28px)` wide, so approval row content should wrap or hide the inline subline below 760 px, voice hint below 640 px, and keep Cancel/Approve/timer visible; suggestions stay hidden while listening/busy. Test 980, 760, 390 px widths even though the target console sizes are 1280×720 and 1440×900.

---

## 4. Backend event contracts (exact JS contracts)

All events are JSON objects over the existing SSE `data:` frames (one object per `data:` line, `ensure_ascii=False`). Timestamps `at`/`ts` are epoch milliseconds (server clock; same machine so client deltas are valid). Existing event types (`state`, `logs`, `log`, `frame`, `speak`) remain; fields are additive.

### 4.1 SSE events

**1) `state` (extended snapshot, also first SSE event and `/api/state`)**

```json
{
  "type": "state",
  "state": {
    "status": "acting",
    "phase": "act",
    "goal": "Open 2048, click New Game, then make four arrow-key moves…",
    "task_id": 7,
    "task_started_at": 1797393006123,
    "step": 2,
    "step_started_at": 1797393007890,
    "step_phase": "acting",
    "max_steps": 20,
    "thought": "The board is open at score 4. I'll click New Game…",
    "action": "click (879, 227)",
    "approval_enabled": true,
    "tts_enabled": true,
    "pending": null,
    "page": { "url": "http://127.0.0.1:4180/lab/2048.html", "title": "Local 2048" },
    "model": "opencode-go/deepseek-v4.1-flash-fast",
    "latency_ms": 1420,
    "steer_queue": [],
    "frame": { "seq": 412, "ts": 1797393008110, "width": 1408, "height": 777 },
    "updated_at": 1797393008112
  }
}
```

- `phase`: one of `"observe" | "think" | "act" | "approve" | "settle"` (absent/"none" when idle); drivers: task strip stepper + phase chips.
- `task_started_at`, `step_started_at`, `step_phase` power elapsed timers and survive reconnect.
- `pending` when waiting: `{ id, title, subtitle, label, text, detail, action, action_id, src_w, src_h, page:{url,title}, voice_hints:{approve:["approve","yes",…],deny:["cancel","no",…]}, created_at, expires_at, timeout_ms }` (keep existing `text`/`detail`/`label` for compatibility; `expires_at = created_at + timeout_ms`).
- `steer_queue`: `[{id, text, source, at}]` (queued, not yet applied).
- `frame`: latest frame meta (seq/ts/size) so a reloading client can render the overlay scale before the first frame event.

**2) `log` / `logs` (extended item schema; reconstructs the full timeline after reload)**

```json
{
  "type": "log",
  "item": {
    "id": "a1b2c3d4e5",
    "time": "22:16:47",
    "at": 1797393007840,
    "kind": "thought",
    "text": "The board is open at score 4. I'll click New Game to reset it…",
    "detail": "1420 ms",
    "task_id": 7,
    "step": 2,
    "phase": "think",
    "stream_id": "d_7_2",
    "ms": { "decide": 1420, "ttft": 460 }
  }
}
```

- New optional fields on any item: `at` (epoch ms), `task_id`, `step`, `phase`, `stream_id`, `ms`, `action_id`, `action`, `src_w`, `src_h`, `ok`, `client_id` (user item echoes the POST `client_id`), `source` (`text|voice|suggestion|steer`).
- `action` item (logged at action start, i.e. still before `execute()`): includes `action_id` (unique per action, e.g. `a_7_2_0`), `action` normalized dict (e.g. `{"type":"click","x":879,"y":227}`), `step`, `src_w`/`src_h`, `frame_seq` (decision screenshot seq), `risky`, `approved`, `at`. `text` stays the human `describe_action` string.
- `result` item: includes `action_id`, `ok` (false if result text starts with `"Error"`), `ms: { exec, capture }`, `at`. (Today `result` has no link to its action; `action_id` is what lets the client confirm/optimistically mark markers.)
- `thought` item: `stream_id` matches the live stream so the client updates the streamed bubble instead of duplicating; `ms: { decide, ttft }`.
- New kind optional: `steer` (text = user steering text, `source:"text"|"voice"`, `step`), `plan` not needed.
- `logs` replay (`ev.logs` on connect) includes these fields; client renders step groups by `step` and orders by array order. Keep `MAX_LOGS` 160 (fine for ~20 steps × 4 rows + notes); consider 240 if batch sizes grow.

**3) `frame` (extended; Tier 1 transport)**

```json
{ "type": "frame", "ts": 1797393008110, "seq": 412, "width": 1408, "height": 777,
  "url": "/api/frame/412.jpg", "capture_ms": 104, "quality": 55,
  "source": "idle|act|think|approval", "action_id": "a_7_2_0", "confirmed_action": "a_7_2_0" }
```

- `seq` strictly monotonic per process (ring buffer `/api/frame/<seq>.jpg` keeps last 4–6 frames; 404 for evicted seqs -> client simply fetches next event). `action_id`/`confirmed_action` optionally names the action whose real result this frame shows (used to settle the optimistic marker + executing hint). `capture_ms` enables honest debug numbers.
- Keep `GET /api/screen.jpg` as-is for compatibility (now returns the latest frame).

**4) `stream` / `stream_end` (new; incremental planner output)**

```json
{ "type": "stream", "id": "d_7_2", "task_id": 7, "step": 2, "channel": "thought",
  "delta": "The board is open at score 4. ", "at": 1797393007400 }
```
```json
{ "type": "stream_end", "id": "d_7_2", "task_id": 7, "step": 2, "channel": "thought",
  "text": "The board is open at score 4. I'll click New Game to reset it, then make the four arrow-key moves.",
  "ttft_ms": 460, "latency_ms": 1420, "discarded": false, "at": 1797393007840 }
```
- `channel`: `"thought" | "summary" | "plan"`. `plan` deltas are draft action previews as compact strings (e.g. `"click (879, 227)"`) arriving as complete fragments, marked non-authoritative (client shows `.log-item.preview` shimmer; cleared on `stream_end`). `discarded:true` (planner retry or steering restart) tells the client to remove the partial bubble silently, no final log duplicate will arrive for that id. Delta batches target ≥50 ms / ≥12 chars; if `id` changes at the same step, discard the old bubble and start a new one.

**5) `action` / `action_done` (new; exact trigger for the overlay)**

```json
{ "type": "action", "id": "a_7_2_0", "task_id": 7, "step": 2, "index": 0, "total": 1,
  "action": { "type": "click", "x": 879, "y": 227 }, "desc": "click (879, 227)",
  "src_w": 1408, "src_h": 777, "frame_seq": 411, "risky": false, "approved": false,
  "at": 1797393008150 }
```
```json
{ "type": "action_done", "id": "a_7_2_0", "task_id": 7, "step": 2, "ok": true,
  "result": "Clicked at (879, 227).", "exec_ms": 262, "capture_ms": 108,
  "frame_seq": 412, "at": 1797393008520 }
```
- Publish `action` immediately before `await computer.execute(...)` (after any approval gate resolves); publish `action_done` after execute + post-action `_sync_frame` (move the action log emission to this point or keep log item + event both; recommend emitting the SSE `action` event at start and the `log(action)` item at start with the same `action_id`, so replay and live agree, then `action_done` after capture). Existing `log` kind `"action"`/`"result"` remain for feed/replay.
- Gated actions: do **not** emit `action` until approved. The UI draws the gated pin from `approval_request.pending.action`, then the normal `action` event fires on approval (ripple starts exactly when execution starts).

**6) `approval_request` / `approval_resolved` (new; complement `state.pending`)**

```json
{ "type": "approval_request", "task_id": 7, "step": 3, "pending": {
    "id": "9f3ac1e2", "title": "Click “Send” to Andrew Hanly?", "subtitle": "Skydive Mail · auto-cancels in 60s if unanswered",
    "label": "click \"Send\"", "text": "Allow Skydive to click \"Send\"?",
    "detail": "Ask before high-impact actions is on. Approve to run this action, or Cancel to stop.",
    "action": { "type": "click", "x": 992, "y": 612 }, "action_id": "a_7_3_0",
    "src_w": 1408, "src_h": 777, "frame_seq": 417,
    "page": { "url": "http://127.0.0.1:4180/lab/mail.html", "title": "Skydive Mail" },
    "voice_hints": { "approve": ["approve", "yes"], "deny": ["cancel", "no"] },
    "created_at": 1797393010000, "timeout_ms": 60000, "expires_at": 1797393070000
} }
```
```json
{ "type": "approval_resolved", "id": "9f3ac1e2", "task_id": 7, "step": 3, "approved": true,
  "by": "voice|ui|timeout|stop", "wait_ms": 1240, "at": 1797393011240 }
```
- Title/subtitle are produced server-side so the UI doesn't parse `label`/`detail`; if `action` has no coordinates (`null` or key-based risk), omit the pin. Backward compatibility: if only `state.pending` arrives (old shape), client falls back to `p.text` + `p.detail` + `/api/approval`, no countdown (shows elapsed waiting), no pin.
- Resolution helper must accept `by` and `id`; reject resolving a mismatched/stale `id` (`409`). Timeout cancels the step (task finishes as denied/timeout, never auto-approve).

**7) `steer` (new; lifecycle of a steering note)**

```json
{ "type": "steer", "id": "s_4c1e9a", "task_id": 7, "step": 2, "text": "Skip checking the score — just make the four moves.",
  "source": "text", "status": "queued", "apply": "next_step", "at": 1797393009000 }
```
- `status`: `"queued"` | `"applied_now"` (thinking restarted; same step) | `"applied"` (consumed by decision at `step`; `step` = step that received it) | `"cancelled"` (`reason`: `"user"|"approval_denied"|"task_stopped"`) | `"rejected"` (`reason`). Also logged as kind `"steer"` item when first accepted so replay shows steering history (applied/cancelled status persisted through the log item text or a later `system` row `Applied steering at step 2.`).

**8) `speak` (existing) — keep `{type:"speak", text}`; add `id` optional.** Plus optionally a tiny `ping` event every ~10 s if Timing mode wants SSE RTT later; not required.

### 4.2 HTTP & WS endpoints

| Endpoint | Request | Response | Notes |
|---|---|---|---|
| `POST /api/steer` **(new)** | `{text, source:"text"|"voice", client_id?, task_id?}` | `200 {ok:true, result:"steered"|"approved"|"denied"|"stopped", steer_id?, apply:"now"|"next_step", message}` or `409 {ok:false, message}` | Single busy-path endpoint (approval phrases, stop phrases, queue/restart). `task_id` mismatch -> 409 ("That task already finished.") so a stale steering POST doesn't hit a new task. Fold existing approval/stop regexes from `post_command` into a shared helper. |
| `DELETE /api/steer/{steer_id}` **(new)** | — | `200 {ok:true}` / `409 {ok:false, message}` if already applied | Only queued notes removable; publishes `steer` `status:"cancelled", reason:"user"`. |
| `POST /api/command` (updated) | `{text, source, client_id?}` | existing `{ok, message}` (200/409/400) + echo `task_id` when started | Idle path. Client uses `/api/command` when idle, `/api/steer` when busy. `client_id` lets the user log row/state event reconcile the optimistic bubble. |
| `POST /api/approval` (updated) | `{approve:boolean, id?}` | existing `{ok:true}` / `409` | Validate `id` against `pending.id`; record `by:"ui"` (or `"voice"` when resolved via steer voice path); triggers `approval_resolved`. |
| `POST /api/transcribe/partial` **(new)** | multipart `audio` (webm snapshot), `session_id`, `seq` | `200 {ok:true, seq, session_id, text, final:false, latency_ms}` | Never errors for bad/undecodable audio (`text:""`); 400 only for missing fields; runs in threadpool; no `ensure_crisp` wait per call once healthy; cap body size (e.g. 8 MB). |
| `POST /api/transcribe` (updated) | existing multipart + `session_id?` | existing `{ok:true, text, latency_ms}` (+ `final:true`) | Authoritative final; same ffmpeg + CrispASR path. Client ignores late partial responses after final starts. |
| `GET /api/frame/{seq}.jpg` **(new)** | path seq | JPEG 200 / 404 if evicted/unknown; `Cache-Control: private, max-age=30, immutable` (or no-store) | Ring buffer last 4–6 frames + latest; avoids "always latest" race of `/api/screen.jpg?ts=`. |
| `GET /api/screen.jpg`, `/api/state`, `/api/logs?` | existing | existing (+ extended fields) | Optionally `/api/state` also returns `logs` (already does) so reconnect resync is one call. |
| `POST /api/mirror` **(new, optional)** | `{fps?: 0–15, quality?: 35–80, paused?: boolean}` | `{ok:true, fps, quality, paused}` | Client-controlled cadence/pause for Tier 1 (single-client local app); or per-connection on WS. |
| `WS /ws/frames` **(new, P2 optional)** | — | text meta `{type:"hello", seq, width, height, fps_cap:15, quality:55}` then per frame: text meta `{type:"frame", seq, ts, width, height, capture_ms, action_id?, confirmed_action?}` + following binary JPEG message; heartbeat text `{type:"alive", ts, last_seq}` | Client -> server text: `{type:"ack", seq}` (coalesce; server keeps ≤1–2 unacked frames), `{type:"want", paused, visible}`. Binary avoids base64 33% overhead and token interleaving. |
| `WS /ws/events` (not needed) | — | — | SSE is fine for low-rate state/log/stream events. |

`GET /api/health` can add `approval_timeout_s` and `screencast: true|false` capability flags if the client wants feature detection.

### 4.3 Brain streaming + agent instrumentation hooks

**`brain.py` — stream extraction**

```python
async def _invoke(self, prompt, shot_path, on_delta=None):
    # ... spawn process as today ...
    # read stdout lines as they arrive; drain stderr concurrently
    parts: dict[str, str] = {}
    streamed_raw = ""
    extractor = JsonFieldExtractor(want=("thought", "summary", "plan"))
    async for raw_line in proc.stdout:
        obj = json.loads(raw_line) if raw_line.startswith(b"{") else None
        if not obj or obj.get("type") != "text":
            continue
        part = obj.get("part") or {}
        pid = str(part.get("id") or "")
        txt = str(part.get("text") or "")
        prev = parts.get(pid, "")
        delta = txt[len(prev):] if txt.startswith(prev) else txt  # cumulative or delta events
        parts[pid] = txt if txt.startswith(prev) else prev + txt
        for channel, clean in extractor.feed(delta):
            if on_delta:
                await on_delta(channel, clean)      # agent batches + publishes `stream`
```

- `JsonFieldExtractor` is a small state machine tracking: outside-object, in-key, in-string-value (with target key), skipping other values; decodes JSON string escapes and only emits decoded characters; for `plan`, a separate lightweight scanner inside `"actions"` emits fragments like `click (879, 227)` when a complete `{"type":..., "x":..., "y":...}` object closes. First emitted `thought` characters mark `ttft`.
- `decide(..., on_delta=None)` passes through; `brain.last_ttft_ms` set. On retry (unparseable first reply) or cancellation, agent emits `stream_end {discarded:true}` for the active id.
- Non-streaming fallback: if the CLI emits no `text` events until completion (or reading fails), behavior degrades to today's final log item — client replaces the skeleton row in place, no duplicate.

**`agent.py` — timings, steering, approval timeout (crucial bits)**

```python
# decide with streaming:
decision_id = f"d_{task_id}_{step}"
stream_state = {"text": "", "ttft_ms": None, "t0": time.monotonic(), "last": 0.0}
async def on_delta(channel, delta):
    now = time.monotonic()
    stream_state["text"] += delta
    if channel == "thought" and stream_state["ttft_ms"] is None:
        stream_state["ttft_ms"] = int((now - stream_state["t0"]) * 1000)
    # batch: flush if >= 50ms since last publish or >= 12 chars buffered (or on channel switch)
    ...
    self.bus.publish({"type":"stream", "id": decision_id, "task_id": task_id, "step": step,
                      "channel": channel, "delta": buf, "at": int(time.time()*1000)})
# after decide(): publish stream_end(..., text=full, ttft_ms, latency_ms) then log("thought", ...) with stream_id/ms

# action timing:
self.set_state(status="acting", phase="act", action=desc)
self.bus.publish({"type":"action", "id": action_id, "task_id": task_id, "step": step,
                  "index": i, "total": len(actions), "action": action, "desc": desc,
                  "src_w": width, "src_h": height, "frame_seq": self.frame_seq,
                  "risky": False, "approved": False, "at": now_ms()})
self.log("action", desc)  # same action_id / action / src_w / src_h / step attached
t0 = time.monotonic()
result = await self.computer.execute(action, step=step)
exec_ms = int((time.monotonic() - t0) * 1000)
t1 = time.monotonic()
jpeg, info = await self._sync_frame(...)   # returns jpeg + info, publishes frame with seq/action_id
capture_ms = int((time.monotonic() - t1) * 1000)
self.log("result", result, ms={"exec": exec_ms, "capture": capture_ms}, action_id=action_id, ok=not result.startswith("Error"))
self.bus.publish({"type":"action_done", "id": action_id, "task_id": task_id, "step": step,
                  "ok": not result.startswith("Error"), "result": result,
                  "exec_ms": exec_ms, "capture_ms": capture_ms, "frame_seq": self.frame_seq, "at": now_ms()})

# approval timeout (never auto-approve):
try:
    approved = await asyncio.wait_for(asyncio.shield(f), timeout=self.approval_timeout_s)
except asyncio.TimeoutError:
    self.resolve_approval(False, by="timeout")
    approved = False
```
- `Agent.resolve_approval(approve, by="ui", pending_id=None)` validates `pending_id` if provided, records `by`/`wait_ms`, publishes `approval_resolved`, and returns bool; `post_approval` passes `by="ui"`; voice/steer path passes `by="voice"`.
- `_request_approval` builds the rich `pending` (title/subtitle derived from `label` + page info, coords from the action + current `frame_size`, `created_at/expires_at/timeout_ms`) and publishes `approval_request` before awaiting.
- Steering: `agent.steer(text, source, client_id=None)` implements the state table in §3.5: enqueue or cancel-brain-and-restart (raise a private `_SteerRestart` inside the thinking wait; the outer loop catches it, re-emits `stream_end discarded`, publishes `steer` `applied_now`, and calls `decide` again with the updated directives, same step). `active_directives` is injected via `brain.build_prompt(..., directives=...)`.
- `frame_seq`: integer incremented in `_sync_frame`/`_publish_frame`; store `self.frame_seq`; ring buffer `collections.OrderedDict`/deque of last 6 `(seq, bytes)`.
- `self.bus` queue maxsize 300 is fine with 10 Hz frames + 20 Hz stream batches; if flooded, it drops oldest — frames are coalescible. Still, run frames on `/api/frame/<seq>.jpg` so SSE only carries tiny metadata.

### 4.4 Client-side event handling map

| Event | Client action |
|---|---|
| SSE open (first) / reconnect | First: wait for `state` + `logs` + `frame`. Reconnect: `fetch('/api/state')`, rebuild feed idempotently (dedupe by `id`), clear pending overlay markers, resync elapsed timers from `task_started_at`/`step_started_at`. |
| `state` | Reconcile status/phase/step/pending/steer_queue; update chrome, orb, dock deck rows, task strip; only write DOM text when changed. |
| `logs` / `log` | Render step groups; reconcile provisional user row via `client_id`; dedupe by `id`; update in-place if `stream_id` matches an existing streaming row. |
| `stream` / `stream_end` | Append delta to keyed streaming bubble via text node; tick ms chip; update orb thought tape (throttle 120 ms); on `stream_end` freeze/remove bubble (`discarded`), attach final chips. |
| `frame` | `onFrameEvent` latest-wins preload+decode+crossfade (§3.1); plane fit on size change; stale timer reset; confirm marker if `confirmed_action`/`action_id`. |
| `action` | Overlay controller (§3.2): cursor glide, ripple/key/type/scroll/navigate visuals, caption pill, step badge; mark matching preview row as executing. |
| `action_done` | Settle marker (`confirmed` or error), update action/result row metadata, remove "executing…". |
| `approval_request` / `approval_resolved` | Show/hide decision-deck approval row with countdown; gated step row + overlay pin; announce; on resolved show transient resolution chip + toast, collapse. |
| `steer` | Create/flip/remove steering chip; add rail row when applied; toast on `applied_now`; reject handling restores input text. |
| `speak` | If TTS enabled and not listening/aborted: fetch audio; barge-in pauses/aborts; optional use streamed `summary` for subtitle earlier. |

---

## 5. Priority order and rollout

### Milestones

1. **M1 — Instant, unblocked, legible (P0, ~1 day):** decision-deck dock (approval row + voice row inside dock); steering (`/api/steer`, optimistic chip, Enter/Esc, placeholder/send swap, keyboard hardening); step timeline + task strip + latency chips + intro collapse (needs enriched log fields + `phase`/timers in state); mirror Tier 1 (ring URL, preload+decode, A/B crossfade, latest-wins, skeleton/blur-up, stale chip, 8–10 fps active cadence); voice fast feedback (dock row, waveform, transcribing state, TTS barge-in, `/api/transcribe/partial`); optimistic submit + reconnect cleanup. *All visible in the mockup; largest jump in perceived speed.*
2. **M2 — Stream and overlay (P1):** brain line streaming + JSON field extractor + `stream`/`stream_end` -> Activity bubbles, orb thought tape, draft action preview; overlay controller from `action`/`action_done` events + gated pin from `approval_request` + captions + confirmation/error states; Timing toggle/debug strip/mirror chip + per-row non-reflow debug metadata; a11y/reduced-motion pass.
3. **M3 — Cinematic smoothness (P2):** CDP `Page.startScreencast` + `WS /ws/frames` binary 15–20 fps with acks/coalescing and visibility pause; per-frame `action_id` settlement; collapsed completed steps; `applied_now` steering restart polish; optional done-summary streaming into TTS pipeline (start TTS once full summary token exists, well before task teardown).

### Perceived latency budget (targets to verify with Timing ON)

| Moment | Target | Mechanism |
|---|---|---|
| Enter / suggestion click -> visible acknowledgment | **≤ 50 ms** | optimistic user row + task strip "Starting…" + button state, before POST resolves |
| Orb click / Space -> listening UI + TTS silenced | **≤ 50 ms** class change; level bars **< 100 ms** after mic stream; TTS paused synchronously | dock `.listening`, voice row, `audio.pause()` |
| Decision starts -> first thought tokens visible | **TTFT 0.3–0.7 s** (vs 0.5–2 s+ waiting for full JSON) | streaming extractor + 50 ms batch |
| Decision parsed -> action overlay starts animating | **≤ 1 frame (16 ms)** after event arrives; ripple visible ~250–400 ms before real pixels update | cursor/ripple overlay on `action` event |
| Frame arrival -> displayed | decode + 140 ms crossfade, age ≤ 150 ms active | preload/`decode()` + latest-wins |
| Speech end -> visual "transcribing"/"Heard you" state | **≤ 80 ms** | immediate state transition, interim text kept |
| First speech word -> interim transcript | **0.4–0.7 s** (partial ffmpeg + Cohere ~150–450 ms + 500 ms tick) | `/api/transcribe/partial` single-flight |
| Speech end -> final transcript + submit | **0.5–0.9 s** after VAD stop (VAD silence 950 ms unchanged; consider 700–800 ms adaptation later) | local Cohere batch + POST |
| Approval event -> row + gated pin visible | **≤ 50 ms** | `approval_request` event, no polling |

---

## 6. Pitfalls and QA checklist

### Layout / coordinates / mirror
- **Never use `#mirror-view` percentages for markers** — at 1280×720 the plane is 725×400 inside an 809×400 view (42 px pillarbox each side); at 1440×900 it is 915×505 inside 915×580 (37.5 px letterbox). Markers must live inside `.mirror-plane` normalized to the source frame size.
- **Source size can change** if the browser window resizes: carry `src_w`/`src_h` on action/approval/pending events and refit the plane from `frame` metadata (not hardcoded 1408×777). Skip/re-anchor markers whose source aspect doesn’t match the displayed frame.
- **`/api/screen.jpg?ts=` ignores `ts`** and always returns the newest frame; prefetching by URL can display a newer frame than the event (ordering bugs, double "new" frames). Use ring-buffer `/api/frame/<seq>.jpg` (or WS meta+bytes).
- **Don’t run captures concurrently with `Computer.lock`** (actions/navigation/screenshots share it). Poll `computer.lock.locked()` and skip; expect effective ~8 fps on Tier 1 (100 ms/screenshot measured). Don’t try to hit 20 fps with sequential `page.screenshot` — use screencast for Tier 2.
- **Blur-up only on the first frame**, never on every A/B swap; no re-mounting `<img>` per frame; cap pending decodes at one; drop frames when hidden.
- **Don’t fake liveliness with blurred duplicate frames or fake progress %** — use honest stale/heartbeat states, elapsed timers, and indeterminate sweeps. In the video, a paused frame plus animated overlay/timeline reads as alive; a frozen UI reads as broken.

### Streaming / Activity
- **Never render raw JSON or hidden reasoning**; extract only `thought` / `summary` / coarse action previews. Handle escape sequences split across chunks (`\uXXXX`) and do not emit half-decoded escapes.
- **Dedupe live stream vs final log**: the `thought` log item must share `stream_id`; the client updates the existing bubble/chips instead of adding a second row. On retry/cancel/steering restart send `stream_end {discarded:true}` so the client removes the partial bubble and starts a new one (`id` change at same step = replace).
- **Throttle everything**: stream deltas ≥ 50 ms / ≥ 12 chars (≤ ~20 events/s); orb thought tape ≤ 8 Hz; elapsed/countdown 1 Hz; auto-scroll in `rAF`; never `innerHTML` on every token (append to a text node; update only changed DOM text).
- **Don’t fight the user’s scroll**: stick-to-bottom only when within ~24 px of the bottom; otherwise show `↓ Latest`. On finalize, don’t re-create the row (flicker/jump) — just remove the caret and set final classes/chips.
- **Debug metadata must not reflow text**: mockup showed inline `.dbg` spans caused extra line wraps and 57 px overflow at 1280×720 when Timing was toggled ON. Use right-aligned non-wrapping columns, separate lines, or `title` attributes, and verify the active-step layout doesn’t jump when toggling Timing.

### Approval / steering / safety
- **Countdown must auto-cancel (deny), never auto-approve.** Label it explicitly ("auto-cancels in 47s if unanswered"). Never enable "Enter approves" globally, never autofocus Approve (focus the dialog or Cancel; Tab order Cancel then Approve). Enter only activates the currently focused button.
- **Y/N shortcuts only when pending and not typing** (ignore in input/textarea/contenteditable/select and with modifiers). Space must not hijack buttons/links (current bug in `app.js:324–331` leaks listening on Space while Approve is focused). Ignore Enter during IME composition (`e.isComposing`).
- **Stale resolution**: include `pending.id` in `/api/approval`; return 409 cleanly if timeout/voice already resolved. Disable buttons on click; update countdown via text node/`--p`/class only (not full `innerHTML` re-render, which kills focus/hover and replays popIn).
- **Key-based risky actions have no click coordinates** — the pin/overlay must be optional; never invent a target dot. Likewise, if the page/layout shifted since the decision frame, the pin is anchored to the decision-time frame coordinates, which is the only honest anchor we have; label includes target text.
- **Steering prompt injection**: delimit + cap length; newest last; “override earlier plan where conflicting”; persist in `active_directives` for subsequent steps. Distinguish "stop" phrases from steering text containing words like "cancel the draft" (use the existing anchored stop regexes for short intents only). Handle `task_id` mismatch; cap queue (4); restart cost on thinking (~1 extra call) is acceptable but discard partial stream cleanly and show "Planning again with your steering…".
- **Stop semantics**: Esc while listening cancels capture (no transcription/submit); Esc while approval pending = Cancel/deny (never approve); Esc while busy = stop task; make hints consistent in dock/voice row/titles.

### Voice
- **Keep STT local**: no Web Speech API/cloud interim tricks. Local partial route must always return 200 with `text:""` on early undecodable WebM snapshots; single-flight partials; abort/ignore after final starts; don't call `ensure_crisp()` warmup per partial.
- **MediaRecorder state races**: existing `stopListening()` sets `listening=false` then `recorder.onstop=null`; new voice row/state must clear `partialTimer`, abort partial fetch, reset interim text, stop rAF meter, remove `.listening` and `.has-row` only when row is hidden (approval may still need `.has-row`). When approval is pending and user starts listening, keep approval row and reuse `.ap-voice` slot (avoid 3-row deck exceeding 89 px and overlapping cards at 720p).
- **Barge-in**: pause + reset `#tts-audio` and abort in-flight `/api/tts` fetch synchronously at listening start; guard every `speakText` await with `listening`/epoch so a late result can’t talk over the mic; guard `ttsPlaying` reset. Don’t run open-mic wake-word during TTS (echo); push-to-talk barge-in (Space/orb) is the reliable path.
- **Don’t auto-submit silence/interim**: only the final `/api/transcribe` response triggers `/api/command`/`/api/steer`. Voices saying "stop" while idle-listening should still go to `/api/command` which handles stop intent; while approval pending goes to `/api/steer` which resolves approve/deny.
- **Long partial text**: `vl-interim` single line with ellipsis; keep stable prefix + dim tail, but cap DOM churn (replace tail node only). Use `aria-live` only for state transitions/final text.

### Accessibility / video
- **Live regions**: `#activity` `aria-live="off"`, hidden `#sr-announcer` for finalized concise messages, approval assertive; streaming text excluded. Ensure `#approval-bar` dialog labels exist and `role="dialog" aria-modal="false"` (not `alertdialog` unless truly modal) with `tabindex="-1"`.
- **Reduced motion**: disable orb morph/pulse, glows?, skeleton shimmer (static), blur-up, crossfades, cursor glide/ripple (static ring + caption), caret blink, wave bars, indeterminate sweep, gated pulse, shimmer text; nothing informational may exist only as motion.
- **Focus rings** on all new controls; restore focus to `#cmd-input` after approval resolves if focus was in the bar/body; don’t steal focus from input when approval appears.
- **Discord / tutorial aesthetics (1280×720, 24 fps H.264):** keep Timing OFF by default; idle screen stays clean (intro, orb, suggestions, mirror). Motion should be smooth, slow, and large enough to survive 24 fps: 180–620 ms animations, 1 Hz counters/elapsed (countdown ring), no 1-frame flashes. Text below ~10 px (current 9.5 px log meta, 9 px phase chips) mushes under H.264 720p — raise chip/keycap labels to ≥ 10–10.5 px and check a recorded frame; if cramped, record the tutorial at 1440×900. Dark radial gradients + large-area shimmer + backdrop blur can band/flicker in H.264 (especially 720p): keep skeleton shimmer transient and low-opacity, prefer small moving elements over full-screen motion, avoid rapid brightness pulsing of the glow. Contrast on white lab pages: the 16 px cursor has a 2 px dark ring + glow, ripple rings are blue with white secondary, caption pill has dark glass background — verified legible on both 2048 and Mail. Color mapping stays consistent: blue = Skydive action/optimistic, violet = thinking/steering, amber = human gate/approval, green = confirmed/done, red = mic-live/stop/errors. Narration beats benefit from visible keycaps (`↵`, `Y/N`, `Esc`) and the decision deck expanding in one place.

### QA checklist
- [ ] 1280×720 and 1440×900: no overflow in working/streaming/approval/voice/error/done states; activity feed scrolls with stick-to-bottom; decision deck clears cards (≥ 5 px gap) when expanded; mirror plane letterboxes correctly and markers land on real targets (verify against `(879, 227)` New Game and `(992, 612)` Send from the source 1408×777 screenshots).
- [ ] 1.5× device pixel ratio and zoomed text (125/150%) — plane percentages still align; chips don’t overlap step header.
- [ ] Slow/stalled frames: skeleton initial -> blur-up once; crossfade frame drops; stale chip at 600 ms active / 4 s idle; reconnect resyncs without duplicate logs/rows or duplicate EventSource.
- [ ] Streaming: first token appears without a second thought row; retry/cancel/steer-restart discards bubble; long thought wraps without layout jump; reduced-motion + screen-reader pass (no token spam; approval/done announced).
- [ ] Steering: Enter while busy creates optimistic chip; queued → applied/cancelled flows; applied_now restarts thinking without duplicate actions; cancel × restores/removes; queue cap message; stale `task_id` rejected; Esc stop still works; typing in input doesn’t trigger Y/N/Space shortcuts; IME Enter ignored.
- [ ] Approval: bar appears within 50 ms of event, countdown updates without losing focus/hover, 10 s warning announced once, timeout auto-cancels (no action executed, task ends cleanly, log explains), approve/cancel by button, Y/N, and voice all publish correct `by`, gated pin hidden for key-only approvals, stale double-click gets 409 handled gracefully.
- [ ] Voice: listening UI before permission resolves; permission denied returns to idle with toast; waveform responds to speech; partials single-flight, ignored after final, endpoint-absent falls back gracefully; final auto-submits to command or steer by state; Esc cancel discards; TTS pauses instantly on mic start and late TTS responses never play; reduced motion caps.
- [ ] Timing ON/OFF: toggle persists, feed doesn’t reflow when toggled, frame fps/age values are measured and stop updating correctly when hidden, debug text truncates cleanly at 1280.
- [ ] Keyboard-only and screen-reader smoke test; `prefers-reduced-motion: reduce`; zero console errors; no duplicate log rows across rapid state events.

---

## 7. Mockup files and reproduction

- `/tmp/opencode/rd/agent-10/mockup.html` + `mockup.css` + `base.css` (+ `fonts/Inter.ttf`, `mirror-2048.jpg`, `mirror-mail.jpg`).
  - Scenes: `?scene=working` (step 2 acting, optimistic cursor + ripple on New Game at `(879, 227)`, latency chips, steer chip, working orb pill), `?scene=stream` (thinking, streaming thought caret, draft action preview, thought tape pill), `?scene=approval` (gated pin on Send at `(992, 612)`, amber strip, countdown ring 47s, voice hint, `Y/N` keycaps, steer placeholder), `?scene=voice` (expanded listening deck, waveform, interim transcript with dim tail, `Listening · 0:02` orb pill, previous done card). Add `&debug=1` for Timing strip + mirror chip; `&still=1` freezes animations/ripples for deterministic stills.
  - Live (non-still) mode animates elapsed timers, countdown, cursor glide + periodic ripple, waveform bars, and the Timing toggle click.
- `/tmp/opencode/rd/agent-10/shots/` — captured at `1280×720` and `1440×900` with headless Brave (Playwright, snap executable) from the real lab pages; layouts were measured programmatically (no overflow; dock clearances as tabulated in §1.3).
- All renderings are mockups for layout/interaction verification only; no files under `~/Documents/skydive-linux` were changed except adding this report.
