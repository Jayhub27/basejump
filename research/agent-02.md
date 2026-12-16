# R&D 02 — Real-time browser perception/mirror via CDP `Page.startScreencast`

Prototypes, measurements, and an implementation-ready plan for replacing the 1.3 s idle screenshot poller and per-action mirror grabs in Skydive Linux with a damage-driven CDP screencast that feeds both the browser UI and a latest-frame buffer for the agent.

Prototype scripts (scratch, not project files): `/tmp/opencode/rd/agent-02/`
- `raw_cdp.py` — dependency-free RFC6455 WebSocket + CDP client (stdlib only; this environment has **no** `websockets` / `wsproto`).
- `screencast_bench.py` / `results_phase1.json` — config sweep via Playwright CDP session.
- `part2.py` / `results_part2.json` — Playwright-session vs raw-WS transport, CPU breakdown, typing, ack backpressure, idle/quiet, step-change latency, screenshot cost.
- `part3.py` / `results_part3.json` — `everyNthFrame` throttling + more resolutions/sizes.
- `idle_check.py` / `results_idle.json` — clean idle-only measurements.
- `transport_server.py` + `transport_bench.py` / `results_transport.json` — FastAPI→UI transport benchmarks and uvicorn WebSocket probe.

Target at test time: Brave 159 (snap), CDP `http://127.0.0.1:9223`, page `http://127.0.0.1:4180/lab/`, viewport `1408×777`, DPR 1. Target page was restored/cleaned and verified unchanged after all runs.

---

## TL;DR — recommended pipeline

1. **Run one `Page.startScreencast` per target page over a raw WebSocket directly to the page target** (`ws://127.0.0.1:9223/devtools/page/<targetId>`), not through Playwright's CDP session. It is ~10 ms lower latency, ~4× lower client/CPU overhead, and needs no new Python package (stdlib `asyncio` streams + RFC6455; reference client is `raw_cdp.py`).
2. **Config:** `format="jpeg"`, `quality=65`, `maxWidth=960`, `maxHeight=600`, `everyNthFrame=1` for the UI mirror. On this page that produces a **960×530 JPEG ≈ 25.3 KB** per frame. Make all four env-tunable.
3. **Ack every frame immediately** on receipt (`Page.screencastFrameAck {sessionId}`), overwrite a single `latest_frame` slot, increment `frame_seq`, then publish a **tiny SSE `frame` notification** `{type:"frame", seq, ts, width, height}`. Never delay the ack on SSE delivery or on any consumer: delaying acks collapsed throughput to ~8–18 fps and raised capture→receive latency to ~263 ms.
4. **Frames can feed the agent loop too** (latest-frame buffer, zero extra capture), with a coordinate caveat: a scaled 960×530 frame no longer matches CSS pixel coordinates (1408×777). Either (a) keep `computer.screenshot()` for brain decision images (mirror-only mode, default; p50 102 ms per screenshot stays as-is), or (b) run the screencast at full resolution (`maxWidth/maxHeight` omitted → 1408×777 ≈ 47 KB, q65) and let `_sync_frame` return the fresh buffered frame (drop-in 1:1 coordinates on this DPR-1 setup), falling back to `screenshot()` when the buffer is stale or the stream is unhealthy.
5. **Transport to UI:** keep existing **SSE (text-only) + separate GET `/api/screen.jpg?seq=N`**; add single-flight coalescing in `app.js`. It handled 25 fps with 24.9 KB/frame on the wire, 5.1 Mbps, 2.2 ms p50 event→JPEG, and 2.3% client CPU. **Uvicorn 0.24 cannot serve WebSockets here**: `websockets` and `wsproto` are both absent, and a raw upgrade probe got `HTTP/1.1 404 Not Found` plus uvicorn's warning `No supported WebSocket library detected. Please use "pip install 'uvicorn[standard]'"...`. HTTP streaming is plenty on loopback.
6. **Idle is free, motion is not:** static page → only the initial frame arrives (0 frames over 5–8 s), Brave tree CPU ~0.6% (vs 0.0% without screencast), vs the current poller burning a 102 ms screenshot + 54 KB encode every 1.3 s whenever a UI is connected. While a heavily animated page runs continuously, the Brave tree uses ~70–95% of one core at 35–42 fps (baseline animation without screencast: 21.9%), so throttle via `everyNthFrame`/size if needed.
7. **Fallback:** if raw WS connect, `Page.startScreencast`, first-frame timeout (~2.5 s), or `Page.screencastVisibilityChanged {visible:false}` fails, mark screencast unhealthy and let the existing `frame_poller` screenshot path keep serving the identical SSE + `/api/screen.jpg` contract. UI needs no change.

---

## 1. Exact CDP protocol, calls, events, ack flow

### Attach/discovery
- Playwright CDP session (verified): from `ctx.new_cdp_session(page)` call `Target.getTargetInfo` → `targetInfo.targetId = "3DC9DB726A7FF64061DECED09F82B3D7"`, then page WS URL is `ws://127.0.0.1:9223/devtools/page/<targetId>`. `Target.getTargetInfo` and `Browser.getWindowForTarget` both worked on the page CDP session.
- Alternative: `GET http://127.0.0.1:9223/json/list` → entry `{type:"page", url, id, webSocketDebuggerUrl}`. At test time there is exactly one real page target.
- Playwright's page CDP session works too, but routes every frame event through the Node driver (see §3).

### Start
```json
→ {"id":1,"method":"Page.startScreencast","params":{
     "format":"jpeg","quality":65,"maxWidth":960,"maxHeight":600,"everyNthFrame":1}}
← {"id":1,"result":{}}
```
- `format`: `"jpeg"` (reject `"png"`: 5.4× larger, 137.8 KB/frame, 23.6 Mbps at 20 fps).
- `quality`: 0–100, tested 55/60/65/72/75. 65 is a good mirror default; 55 saves ~12% bytes (22.2 vs 25.3 KB).
- `maxWidth`/`maxHeight`: bounding box preserving aspect. For 1408×777:
  - 960×600 → **960×530**
  - 1280×800 → **1280×706**
  - 1024×576 → **1024×565**
  - 800×500 → **800×467**
  - omitted → **1408×777** (no scaling)
- `everyNthFrame`: 1 = every compositor frame candidate; 2/3/4 throttles emitted/encoded frames.
- Event immediately at start: `Page.screencastVisibilityChanged {"visible": true}` (do not treat as a frame; it has no `sessionId`).

### Frame event
```json
← {"method":"Page.screencastFrame","params":{
     "data":"<base64 JPEG>",
     "sessionId":1,
     "metadata":{
       "offsetTop":0,"pageScaleFactor":1,
       "deviceWidth":1408,"deviceHeight":777,
       "scrollOffsetX":0,"scrollOffsetY":0,
       "timestamp":1797404700.942805,
       "monotonicTimestamp":23856.867256
     }}}
```
**Gotcha:** `metadata.deviceWidth/deviceHeight` is the **original page viewport** (1408×777), not the encoded JPEG dimensions. The JPEG payload is the scaled frame (e.g. 960×530). Verified by decoding the first frame with PIL: `format=JPEG size=(960, 530) bytes=25264` for `maxWidth=960,maxHeight=600`. Read actual dimensions by decoding/PIL once and cache per viewport change, or compute from the bbox; UI uses `object-fit: contain`, so it is fine, but do not use metadata for image pixel geometry when feeding the agent.

`metadata.monotonicTimestamp` and `metadata.timestamp` are aligned to Python's `time.perf_counter()` / `time.time()` on this machine (both differed by the same offset in probes), so capture→receive latency is directly `recv_perf - monotonicTimestamp`.

### Ack flow (critical)
```json
→ {"id":N,"method":"Page.screencastFrameAck","params":{"sessionId":1}}
← {"id":N,"result":{}}
```
- Send on **every** `Page.screencastFrame`, immediately, before any slow work/consumer await. Do not wait for browser paint, SSE flush, UI fetch, or agent step.
- Chromium keeps only a small number of unacked frames in flight (~2–3). In the first probe, sending no acks stalled at 3 frames. Delaying acks 120 ms via raw WS produced **7.7 fps**, active **8.8 fps**, avg kb 25.3, capture→receive **p50 262.8 ms / p95 293 ms** at 960×600 q65. Delaying acks 40 ms via Playwright: 28.2 active fps; 120 ms: 17.9 active fps, p50 62 ms. **Ack immediately; drop/overwrite stale frames in the latest-frame buffer instead of backpressuring Chromium.**
- Reference architecture: a reader task parses WS frames and pushes CDP events to an `asyncio.Queue`; a screencast task pops `Page.screencastFrame`, base64-decodes (~C speed), updates latest-frame buffer, increments seq, publishes SSE via `put_nowait`, and awaits `Page.screencastFrameAck` (RTT 0.3–1.3 ms raw WS). Because the reader task is separate, awaits on ack don't stall socket reads.

### Stop/cleanup
- `Page.stopScreencast` then close WS; on process shutdown call it in a `finally` with timeout.
- Verified closing the CDP WebSocket without calling `stopScreencast` also cleaned up (a second WS saw 0 unprompted frames over 1.5 s of page animation). Do both for hygiene.
- One screencast stream per page target; guard so only one controller task exists. Existing Playwright action connection and raw-WS screencast connection coexist without conflict (verified: Playwright keyboard/evaluate/screenshot worked while raw WS streamed frames).

---

## 2. Measured results

Environment notes: CPU percentages are **percent of one core** (100 = 1 full core) summed over the Brave process tree using `--user-data-dir=.../skydive-profile` (browser, gpu-process, renderer, utility, zygote), via `psutil` deltas. "bench tree" = prototype Python process + children (includes Playwright's Node driver for Playwright runs). Animations use a 200×130 DOM box moved + text updated by `requestAnimationFrame` at ~60 Hz. Single runs on local machine; expect ±15–25% run-to-run noise on fps/CPU. Viewport 1408×777.

### 2.1 Config sweep — raw WebSocket, active animation 3 s (unless noted)

| Config (`format=jpeg`, `everyNthFrame=1` unless noted) | encoded size / KB | frames | fps | Mbps | cap→recv p50/p95 ms | ack p50 ms | Brave CPU% (browser / gpu / renderer) | bench tree CPU% |
|---|---|---|---|---|---|---|---|---|
| **960×600, q65, nth1** (recommended default) | 960×530 / 25.3 | 125 | 38.7 | 8.10 | 33.8 / 78.9 | 0.6 | 76.5 (21.0 / 48.5 / 7.0) | 3.6 |
| 960×600, q65, nth1, 5 s | 25.3 | 193 | 34.4 | 7.17 | 44.4 / 72.3 | 0.9 | 78.6 (21.7 / 48.5 / 8.4) | 3.3 |
| 960×600, q55, nth1 | 22.2 | 136 | 42.4 | 7.75 | 26.0 / 47.6 | 0.7 | 85.4 (21.8 / 54.8 / 8.9) | 3.7 |
| 960×600, q65, nth2 | 25.3 | 67 | 21.9 | 4.61 | 30.8 / 66.3 | 0.8 | 70.3 (12.9 / 48.9 / 8.4) | 3.1 |
| 960×600, q65, nth3 | 25.3 | 46 | 14.9 | 3.15 | 27.2 / 54.9 | 1.2 | 70.5 (8.9 / 54.2 / 7.5) | 2.6 |
| 960×600, q55, nth2 | 22.2 | 58 | 18.9 | 3.49 | 33.7 / 61.8 | 0.4 | 68.2 (11.5 / 49.4 / 7.3) | 2.8 |
| 1024×576, q60, nth2 | 25.3 | 75 | 24.4 | 5.12 | 25.9 / 42.1 | 0.3 | 82.3 (14.5 / 58.7 / 9.1) | 2.8 |
| 800×500, q65, nth1 | 800×467 / 18.1 | 136 | 42.2 | 6.30 | 30.9 / 57.9 | 0.6 | 78.8 (16.8 / 52.0 / 10.0) | 4.0 |
| 1280×800, q65, nth1 | 1280×706 / 38.4 | 112 | 34.4 | 10.90 | 49.2 / 74.0 | 0.6 | 84.9 (27.3 / 50.9 / 6.6) | 3.2 |
| 1408×777 (no max), q65, nth1 | 47.0 | 133 | 41.5 | 16.08 | 37.4 / 58.9 | 1.0 | 94.8 (40.4 / 45.3 / 9.1) | 3.7 |
| 960×600, PNG | 137.8 | 47 (2 s) | 20.4 | 23.58 | — | — | — | — |
| *baseline: no screencast, animation 3 s* | — | — | — | — | — | — | 21.9 (2.0 / 9.9 / 9.9) | 2.0 |

Playwright CDP session sweep (phase 1) gave the same size/latency picture with higher ack RTT (4.5–12.4 ms) and noisier fps (q65 full 26.8 fps, q72 full 26.6, q55 full 35.6, q65 1280×706 22.9, q65 960×600 22.6, 800×467 31.4, png 20.4 fps). Use raw WS for the numbers in the table above.

### 2.2 Idle, typing, step-change latency

| Scenario | Result |
|---|---|
| **Clean idle, raw WS, 960×600 q65, 5 s** | **1 frame total** (initial at ~20 ms), 0 further frames; 25.3 KB; Brave CPU **0.6%** (browser 0.2 / gpu 0.4); baseline idle without screencast 0.0%. |
| Clean idle, Playwright CDP session, 5 s | same: 1 initial frame only, 24.7 KB, Brave 0.6%. |
| Idle 8 s probe | 1 initial frame at 21.3 ms, zero frames after. |
| Typing burst, raw WS 960×600 q65 (Playwright `keyboard.type` 66 chars, delay 22 ms) | 66 frames total; ~63 frames during the ~3.17 s type window (~19.9 fps matching key event rate); avg 27.1 KB; active ~4.4 Mbps; p50 inter-frame 51.5 ms; Brave 42.8% (13.6 / 22.4 / 6.8), bench tree 4.9%. |
| Typing burst, Playwright CDP session same config | 70 frames; active 24.7 fps; 27.1 KB; Brave 49.9%, bench tree 11.4%. |
| Step change (DOM color/text update) → first frame, raw WS 960×600 q65 (4 trials) | change→receive p50 **26.7 ms** (min 8.6, max 28.7); change→metadata capture p50 3.5 ms; capture→receive 20.4 ms. |
| Same via Playwright CDP session | change→receive p50 **32.1 ms** (20.9–38.3); metadata 11.3 ms; capture→receive 21.2 ms. |
| Same with 120 ms **delayed ack** (raw WS) | change→receive p50 25.3 ms, capture→receive p50 18.2 ms for isolated step, but continuous animation/backpressure collapses to 8 fps with ~263 ms latency (see ack-delay row above). |
| Current `page.screenshot(type="jpeg", quality=74)` (5 calls) | p50 **102.3 ms** (86–204 ms), avg **53.8 KB**. This is the latency/CPU the mirror poller currently pays every 1.3 s with a UI connected and every action. |
| Current idle poller interference | When a UI SSE client was connected, the existing 1.3 s `frame_poller` screenshots showed up as extra screencast frames (~1392 ms spacing, 2–4 frames/3 s) and ~5% Brave CPU. In a clean run with no connected UI client, idle is 0 extra frames. **Remove/disable the poller when screencast is healthy**, otherwise it duplicates captures. |

### 2.3 Playwright CDP session vs raw WebSocket (960×600 q65, animation 3 s)

| Transport | fps | cap→recv p50 ms | ack RTT p50 ms | bench tree CPU% | step change→recv p50 ms |
|---|---|---|---|---|---|
| Playwright `ctx.new_cdp_session(page)` | 32.7 | 43.5 | 6.6 | 12.0 (Python 5.8 + Node driver) | 32.1 |
| **Raw WS client (`raw_cdp.py`)** | **38.7** | **33.8** | **0.6** | **3.6** | **26.7** |

Both work; raw WS adds ~150 lines of stdlib code (one file) and avoids Playwright for the hot stream path. Playwright session is an acceptable simpler fallback if adding WebSocket parsing is undesired.

### 2.4 FastAPI → UI transport benchmarks (scratch server at fixed 25 fps, 25.3 KB real JPEG, Python `httpx` client, localhost)

| Mode | fps | wire KB/frame | Mbps | client CPU% | latency p50/p95 ms | notes |
|---|---|---|---|---|---|---|
| **SSE notify + GET `/frame.jpg?seq`** (current UI pattern) | 24.99 | 24.9 | 5.10 | 2.3 | 2.2 / 7.1 | event → JPEG body complete. Tiny SSE stream + separate binary image. Recommended. |
| Long-poll `/next?after=seq` returns next JPEG | 24.98 | 24.9 | 5.09 | 2.7 | 2.8 / 7.6 | simplest server; one outstanding GET per client; UI loop needed; no push/state channel. |
| MJPEG multipart (`multipart/x-mixed-replace`) | 24.69 | 24.7 | 5.01 | 1.0 | gap p50 39.8 / p95 48.9 | lowest client CPU; native `<img src="/api/stream.mjpg">`; no coalescing/backpressure, weaker error hooks; boundary overhead negligible (~70 B/frame). |
| SSE inline base64 JPEG | 25.01 | 33.0 (+33%) | 6.75 | 1.7 | 0.7 / 4.8 | no extra GET, but large lines share SSE with control/state/log events; browser JS must parse + decode base64 on main thread per frame. |
| Chunked length-prefixed binary (`4-byte len + JPEG`) | 24.92 | 24.7 | 5.04 | 1.3 | gap p50 39.0 / p95 48.7 | efficient; needs custom JS `fetch` stream + length parsing + object URL/canvas decode; more code than current `<img>` pattern. |
| WebSocket | — | — | — | — | — | **Unavailable in current env**: raw upgrade to uvicorn 0.24 scratch route returned `HTTP/1.1 404 Not Found` and uvicorn logged `Unsupported upgrade request. No supported WebSocket library detected. Please use "pip install 'uvicorn[standard]'"`. `websockets`/`wsproto` absent. If ever wanted, `pip install websockets` enables uvicorn WS routes; not needed for localhost. |

All working HTTP modes sustain 25 fps easily with ~5 Mbps. **Recommendation: keep SSE text-only for state/logs/frame notifications and `/api/screen.jpg?seq=N` for pixels**, matching existing UI code; add single-flight coalescing client-side. The event stays ~100 bytes; the JPEG GET returns the latest frame (can skip stale seqs naturally if UI lags).

---

## 3. Can screencast frames feed the agent loop (latest-frame buffer) while streaming to UI?

Yes. One screencast stream can populate one latest-frame buffer for both UI and agent at zero extra capture cost:

- On each `Page.screencastFrame`: decode base64 → `jpeg` bytes; update `latest_frame = jpeg`, `frame_seq += 1`, `frame_ts = time.time()`, `frame_size` (actual JPEG dims), publish `{"type":"frame","seq":...,"ts":...,"width":...,"height":...}` via existing `Broadcaster` (`put_nowait`, drop-olds). Ack immediately (order: capture `data`/`sessionId`, send ack or schedule; decode into buffer; publish; none of these wait on UI/agent).
- **Coordinate caveat:** `brain.decide` receives `width, height` of the JPEG and prompt says click/drag/scroll coordinates MUST be pixel coordinates in that screenshot. `computer.execute` feeds those numbers straight into `page.mouse.*` (CSS pixel space; here CSS viewport = 1408×777 and screenshot = 1408×777). A scaled screencast frame (960×530) would misalign clicks unless actions are rescaled by viewport/frame ratio (including drag x1,y1,x2,y2, scroll x,y) before `assess_risk`/`execute`.
- **Safe default (mirror-only):** use 960×600 q65 screencast for UI; keep `_sync_frame()` using `computer.screenshot(quality=74)` for brain inputs. Avoids coordinate/rescaling changes and preserves risk-assessment correctness. Screenshot stays ~102 ms p50, 54 KB per agent step.
- **Optional agent-fed mode (full-res):** set `maxWidth/maxHeight` omitted → frames are 1408×777 ≈ 47 KB q65, same dims as screenshot (DPR 1 here). Then `_sync_frame()` may reuse the latest screencast frame if it is fresh (e.g. `frame_seq` advanced after the action or `time.time() - frame_ts < 0.25 s`) else fall back to `screenshot()`. Saves ~100 ms per capture and avoids duplicate JPEG encodes. Costs: ~16 Mbps and ~95% one Brave core during continuous full-screen animation vs ~8 Mbps / ~76% at 960×530. Keep this behind an env flag (e.g. `SKYDIVE_SCREENCAST_FULL=1`) and note DPR≠1 caveat shared with the existing screenshot pipeline.
- **Important race if mirror-only:** `_sync_frame()` captures a full-res screenshot for the brain while the screencast keeps delivering newer mirror frames. Do **not** blindly assign that screenshot to `latest_frame`/publish it, or the UI can jump backwards. When `screencast_healthy`, `_sync_frame()` should return the screenshot bytes to the agent but leave `agent.latest_frame`/`frame_ts` owned by the screencast. When screencast is unhealthy, keep old behavior (assign + publish).
- Under load/slow UI, always conflate: overwrite `latest_frame`; never queue frame JPEGs in a per-client buffer. The SSE per-client queue already drops oldest on full (maxsize 300) and frames are tiny events.

---

## 4. Bandwidth / CPU tradeoffs and tuning

- Recommended default: **960×600 bbox, q65, jpeg, everyNthFrame=1** → 960×530, 25.3 KB, ~35–42 fps under continuous motion, ~7–8.5 Mbps during motion, **0 Mbps / ~0.6% Brave CPU at idle**, ~44–48% total Brave-core cost on top of baseline animation (gpu-process dominates ~48% of core; browser process ~21% at nth1 due to base64/CDP; renderer ~7%).
- Browser-process CPU scales with frame count/bytes (base64+CDP transport): at 960×600 q65, browser% 21.0 (nth1) → 12.9 (nth2) → 8.9 (nth3). GPU process stays ~48–59% whenever the page itself animates continuously, even with nth2/nth3 (encoding/readback path). So `everyNthFrame=2` is a good throttle if mirror smoothness at ~20 fps is acceptable and UI bandwidth matters (~4.6 Mbps); nth3 gives ~15 fps / 3.15 Mbps.
- `quality 55` cuts bytes ~12% (22.2 KB) and measured similar/slightly higher fps; `quality 65` is a good visual default for a mirror card. `quality 72–75` increases bytes to 52–55 KB full-res, no meaningful latency benefit.
- Resolution: 800×467 q65 = 18.1 KB / 42 fps / ~6.3 Mbps; 1024×576 q60 = 25.3 KB / 24 fps with nth2 / 5.1 Mbps; 1280×706 q65 = 38.4 KB / 34 fps / 10.9 Mbps; 1408×777 q65 = 47 KB / 41.5 fps / 16 Mbps. UI mirror card (~1.62fr of 1500px grid, ≈900px wide) matches 960×530 well.
- PNG is not viable for mirror (138 KB/frame, 23.6 Mbps).
- Keep `screencast_quality` etc. tunable via env: `SKYDIVE_SCREENCAST_QUALITY=65`, `SKYDIVE_SCREENCAST_MAX_W=960`, `SKYDIVE_SCREENCAST_MAX_H=600`, `SKYDIVE_SCREENCAST_NTH=1`, `SKYDIVE_SCREENCAST_FULL=0`.
- Start/stop life cycle: start once in `lifespan`; stop in `finally`. Screencast being damage-driven means no timer CPU when idle. Only run fallback poller when screencast unhealthy; do not run both (measured duplicate frames when both ran).

---

## 5. Fallback if screencast is unavailable

Triggers:
1. Raw WS connect/handshake fails or target WS URL cannot be discovered (e.g. page/context changed).
2. `Page.startScreencast` returns a CDP error.
3. No `Page.screencastFrame` within ~2.5 s of start (static page should still emit one initial frame within ~20–40 ms).
4. Socket closes (page crash/navigation with new target/browser restart).
5. `Page.screencastVisibilityChanged {"visible": false}` persists (window minimized/occluded; Chromium may stop producing frames). Log/keep socket open and optionally fall back after a grace period.

Behavior: set `agent.screencast_healthy = False`; cancel/close the screencast client; reconnection loop retries with backoff (0.5 s → 2 s → 5 s, capped) while `frame_poller()` resumes its old behavior (`if agent.bus.count > 0 and not agent.running: await agent.capture_idle_frame(...)` every ~1.3 s) so the SSE/`/api/screen.jpg` contract and UI keep working unchanged. When a screencast connects and receives its first frame, mark healthy and let poller go quiet again.

Note: `events` initial snapshot should include the latest `frame` with `seq`/`ts`/`width`/`height`; on SSE reconnect the client fetches `/api/screen.jpg?seq=N`. If streaming stops mid-connection, UI live-dot can turn off when no frame event received for ~2 s and `/api/screen.jpg` fails/stalls (optional enhancement).

---

## 6. Concrete implementation changes

### 6.1 `computer.py` — add stdlib raw-WS screencast client + target discovery

Either add a new module `screencast.py` or append to `computer.py` (keeps project's no-new-dependency style). Copy/adapt `/tmp/opencode/rd/agent-02/raw_cdp.py` (stdlib only). Core API:

```python
# constants (top of computer.py)
SCREENCAST_QUALITY = int(os.environ.get("SKYDIVE_SCREENCAST_QUALITY", "65"))
SCREENCAST_MAX_W = int(os.environ.get("SKYDIVE_SCREENCAST_MAX_W", "960"))
SCREENCAST_MAX_H = int(os.environ.get("SKYDIVE_SCREENCAST_MAX_H", "600"))
SCREENCAST_NTH = int(os.environ.get("SKYDIVE_SCREENCAST_NTH", "1"))

# method on Computer
async def target_ws_url(self) -> str:
    """Resolve page target WebSocket URL (reuses Playwright connection briefly)."""
    async with self.lock:
        page = await self._ensure_locked()
        cdp = await self.context.new_cdp_session(page)
        try:
            info = await cdp.send("Target.getTargetInfo")
            target_id = info["targetInfo"]["targetId"]
        finally:
            try: await cdp.detach()
            except Exception: pass
    return re.sub(r"^http", "ws", CDP_URL).rstrip("/") + f"/devtools/page/{target_id}"
```
(Fallback if `Target.getTargetInfo` ever fails: `GET {CDP_URL}/json/list`, pick type=="page" non-devtools/non-extension target, use `webSocketDebuggerUrl`.)

Reference raw CDP client (already tested):
- `RawCDP(ws_url).connect()`: asyncio.open_connection + HTTP upgrade (no `Origin` header); starts `_read_loop`; parses masked/unmasked frames, handles ping/pong, fragmentation, extended lengths (frames > 64 KB).
- `call(method, params)` sends masked JSON text frame, awaits matching `id`; raises on CDP `error`.
- `next_event()` pulls events from `asyncio.Queue`; reader resolves pending futures and queues events; close sends close frame/cancels task.
- All outgoing messages are small (acks/start/stop) so pure-Python masking is negligible; incoming server frames are unmasked.

Screencast runner sketch (in `agent.py` or `computer.py`):
```python
class Screencast:
    def __init__(self, computer, on_frame):
        self.computer = computer; self.on_frame = on_frame
        self.task = None; self.healthy = False; self._stop = False

    def start(self):
        if self.task is None or self.task.done():
            self._stop = False
            self.task = asyncio.create_task(self._run())

    async def stop(self):
        self._stop = True
        if self.task: self.task.cancel(); ... await self.task (suppress CancelledError)

    async def _run(self):
        params = {"format": "jpeg", "quality": SCREENCAST_QUALITY,
                  "maxWidth": SCREENCAST_MAX_W, "maxHeight": SCREENCAST_MAX_H,
                  "everyNthFrame": SCREENCAST_NTH}
        backoff = 0.5
        while not self._stop:
            cdp = None
            try:
                ws_url = await self.computer.target_ws_url()
                cdp = RawCDP(ws_url)
                await cdp.connect()
                await cdp.call("Page.startScreencast", params)
                first = await self._wait_first_frame(cdp, timeout=2.5)  # skip VisibilityChanged
                self.healthy = True; backoff = 0.5
                await self._handle(cdp, first)
                while not self._stop:
                    ev = await cdp.next_event()
                    if ev is None: break
                    if ev.get("method") == "Page.screencastVisibilityChanged":
                        if ev["params"].get("visible") is False: log warning (optional fallback)
                        continue
                    if ev.get("method") == "Page.screencastFrame":
                        await self._handle(cdp, ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.healthy = False
                log_once(f"screencast unavailable: {exc}")
            finally:
                self.healthy = False
                if cdp is not None:
                    try: await asyncio.wait_for(cdp.call("Page.stopScreencast"), 1.0)
                    except Exception: pass
                    await cdp.close()
            if not self._stop:
                await asyncio.sleep(backoff); backoff = min(5.0, backoff * 2)

    async def _handle(self, cdp, ev):
        p = ev["params"]; sid = p.get("sessionId")
        # Ack as early as possible; schedule/await quick CDP roundtrip (~0.5 ms raw WS)
        ack = asyncio.create_task(cdp.call("Page.screencastFrameAck", {"sessionId": sid}))
        try:
            jpeg = base64.b64decode(p.get("data", ""))
        except Exception:
            jpeg = None
        if jpeg:
            self.on_frame(jpeg, p.get("metadata") or {})
        try: await ack
        except Exception: pass
```
Notes: `_handle` sequential await of ack (~0.5 ms); `_read_loop` keeps queueing frames during await. If you want ack with zero await in the hot loop, `await cdp.send_no_wait(...)` (omit awaiting response); measure optional. Never do SSE/UI work inside `_handle`.

### 6.2 `agent.py` — latest-frame buffer, frame events, healthy flag

- `__init__`: add `self.frame_seq = 0`, `self.screencast = None`, `self.screencast_healthy = False`, `self.screencast_fps = 0.0`, `self._sc_frame_times = collections.deque(maxlen=30)`, maybe `self._last_viewport = None`. Keep `latest_frame`, `frame_ts`, `frame_size` (existing UI/events code uses them).
- `on_screencast_frame(jpeg: bytes, meta: dict)`:
```python
self.frame_seq += 1
self.latest_frame = jpeg
self.frame_ts = time.time()
vp = (meta.get("deviceWidth"), meta.get("deviceHeight"))
try:
    if self.frame_size is None or vp != self._last_viewport:
        self.frame_size = Computer.image_size(jpeg)   # PIL once per viewport change: actual JPEG dims
        self._last_viewport = vp
except Exception: pass
self._sc_frame_times.append(self.frame_ts)
# publish tiny SSE notification (existing Broadcaster; non-blocking)
self.bus.publish({
    "type": "frame", "seq": self.frame_seq, "ts": self.frame_ts,
    "width": self.frame_size[0] if self.frame_size else 0,
    "height": self.frame_size[1] if self.frame_size else 0,
})
```
(Optional: compute `screencast_fps` from deque timestamps for `/api/health`.)
- `start_screencast()`: create `self.screencast = Screencast(self.computer, self.on_screencast_frame)`, `.start()`. Called from server lifespan after `agent.startup()` (non-blocking; retries until browser reachable). Add periodic task or reconnect handled inside Screencast. If page changes target (`prepare_home` closes tabs / new page), Screencast will reconnect when its WS closes; also call `ensure_screencast()` after `reset_computer`/`prepare_home` if target changed (check `computer.page` and target ws).
- `stop_screencast()`: await `self.screencast.stop()` (calls `Page.stopScreencast` + closes ws); called in lifespan `finally`.
- `_sync_frame()` (mirror-only default):
```python
jpeg = await self.computer.screenshot(quality=quality)
...
info = await self.computer.page_info()
if info != self.state.get("page"): self.set_state(page=info)
if not self.screencast_healthy:
    self.latest_frame = jpeg; self.frame_ts = time.time()
    try: self.frame_size = Computer.image_size(jpeg)
    except Exception: pass
    if publish:
        self.bus.publish({"type": "frame", "ts": self.frame_ts,
                          "width": self.frame_size[0] if self.frame_size else 0,
                          "height": self.frame_size[1] if self.frame_size else 0})
return jpeg, info
```
(Optional full-res agent mode as described in §3: check `SKYDIVE_SCREENCAST_FULL`, `screencast_healthy`, fresh `frame_seq`, and return `self.latest_frame` with cached `self.frame_size`; skip `computer.screenshot` in that path; fallback to screenshot otherwise.)
- `capture_idle_frame`: leave as fallback only; server poller checks `not agent.screencast_healthy`.
- `_publish_frame` (used by fallback/startup): include `seq` also? If fallback updates latest_frame without incrementing frame_seq, UI keeps working with ts fallback; better have `_publish_frame` increment `self.frame_seq` too so seq is monotonic across modes. Note `on_screencast_frame` increments; `_publish_frame` for screenshot/fallback should also increment (or unify increment in one place). Keep consistent for `/api/events` initial frame.

### 6.3 `server.py`

```python
async def frame_poller():
    while True:
        await asyncio.sleep(1.3)
        try:
            # Only fallback when live screencast is not producing frames.
            if agent.bus.count > 0 and not agent.running and not agent.screencast_healthy:
                await agent.capture_idle_frame(publish=True)
        except Exception:
            pass

@asynccontextmanager
async def lifespan(app: FastAPI):
    await agent.startup()
    agent.start_screencast()                      # non-blocking loop; retries if CDP not up yet
    poller = asyncio.create_task(frame_poller())
    ...
    try:
        yield
    finally:
        poller.cancel()
        try: await agent.stop_screencast()
        finally: pass
```
- In `/api/events` initial frame:
```python
if agent.latest_frame is not None:
    yield sse({"type": "frame", "seq": agent.frame_seq, "ts": agent.frame_ts,
               "width": agent.frame_size[0] if agent.frame_size else 0,
               "height": agent.frame_size[1] if agent.frame_size else 0})
```
- In `/api/screen.jpg`: return latest frame with headers `{"Cache-Control": "no-store, max-age=0", "X-Frame-Seq": str(agent.frame_seq)}`; optionally use `ETag`/`If-None-Match` not needed since URL cache-busted by seq.
- `/api/health`: add `"screencast": {"healthy": agent.screencast_healthy, "seq": agent.frame_seq, "fps": round(agent.screencast_fps, 1), "last_frame_age_ms": int((time.time()-agent.frame_ts)*1000) if agent.frame_ts else None}` useful for tests/ops.
- `agent.startup` should not block on screencast failure; Screencast loop handles retry/fallback.
- Shutdown ordering: stop/cancel screencast before event loop teardown; `Page.stopScreencast` may fail if browser gone → swallow.

### 6.4 `public/static/app.js` — single-flight frame coalescing + seq

Replace `setMirrorFrame(ts)` / `case 'frame'` with coalescing loader so at 25–40 fps only one image preload is in flight, stale frames are dropped, and out-of-order onloads can't overwrite newer frames:

```js
let frameSeq = 0, frameLoading = false, frameQueued = null, lastSeqShown = 0;

function setMirrorFrame(seq) {
  const s = Number(seq) || 0;
  if (s && s <= lastSeqShown) return;
  if (frameLoading) { frameQueued = s; return; }
  loadMirrorFrame(s);
}

function loadMirrorFrame(seq) {
  const img = $('mirror');
  const view = $('mirror-view');
  const url = `/api/screen.jpg?seq=${encodeURIComponent(seq || Date.now())}`;
  const loader = new Image();
  frameLoading = true;
  loader.onload = () => {
    frameLoading = false;
    if ((seq || 0) >= lastSeqShown) {
      lastSeqShown = seq || 0;
      img.src = url;
      view.classList.add('ready');
      $('live-dot')?.classList.remove('off');
    }
    if (frameQueued !== null && frameQueued > lastSeqShown) {
      const next = frameQueued; frameQueued = null; loadMirrorFrame(next);
    } else {
      frameQueued = null;
    }
  };
  loader.onerror = () => {
    frameLoading = false;
    $('live-dot')?.classList.add('off');
    if (frameQueued !== null) { const next = frameQueued; frameQueued = null; loadMirrorFrame(next); }
  };
  loader.src = url;
}
```
In `handleEvent`:
```js
case 'frame':
  frameTs = ev.ts || Date.now();
  frameSeq = ev.seq || frameTs;
  setMirrorFrame(frameSeq);
  break;
```
- Works with old server events (no `seq` → uses ts) and fallback screenshot events.
- Existing `img.src = url` onload pattern reuses the decoded image cache (same URL loaded by `loader`), so no flash/flicker.
- Optional: add `decoding="async"` to `<img id="mirror">` in `public/index.html`; CSS unchanged (`object-fit: contain` handles 960×530 vs 1408×777).
- Keep SSE reconnect handling; after reconnect `/api/events` immediately sends current frame with seq (new seq may be higher than `lastSeqShown`; fine). Consider reset `lastSeqShown = 0` on reconnect if server restarted and seq reset to lower; or use wall-clock `ts` fallback: reset on `es.onopen`.

---

## 7. Risks / verification checklist for implementation

- **Wrong coordinate mapping** if brain is fed scaled frames: keep mirror-only default or full-res no-max config; never mix scaled screencast frame dims with unscaled CSS mouse coords.
- **Ack starvation**: any await/blocking work before ack (e.g., awaiting SSE/DB/HTTP or PIL decode per frame) will collapse fps/latency. Ack first; buffer overwrite; no per-frame queues of JPEG.
- **Duplicate captures**: disable `frame_poller` screenshots when screencast healthy (observed 1.3 s extra frames + CPU); keep poller only as fallback.
- **Stale screenshot overwrite race**: `_sync_frame()` screenshot for agent must not overwrite newer stream frame in `latest_frame`.
- **Shutdown**: always `Page.stopScreencast` + close WS in lifespan finally; closing WS alone also cleaned up in test, but do both.
- **Window occlusion/minimized**: monitor `Page.screencastVisibilityChanged`; if frames stop, fall back and reconnect. (Not explicitly tested by minimizing the dedicated window to avoid disturbing the live setup; behavior noted from CDP protocol.)
- **Target change / server restart**: re-discover targetId / ws URL on reconnect; don't reuse stale target WS URL after tab close.
- **Security**: bind CDP loopback only (already `127.0.0.1:9223`); raw WS sends no `Origin` header (accepted). Do not expose screencast/CDP to LAN.
- Verify after implementing:
  1. `/api/health` shows screencast healthy, seq advancing on page interactions, last_frame_age low.
  2. Idle with UI open: no periodic screenshots; seq static; `/api/screen.jpg` stays same; CPU ~0.6%.
  3. Click/type/navigation via agent: UI updates within ~30–50 ms of change; frames keep flowing after `prepare_home` and after `reset_computer`.
  4. Stop server: no swallowed errors; Brave target still reachable at 9223; restart reconnects screencast.
  5. Simulate screencast failure (bad port/invalid params) → fallback poller serves mirror within ~1.3 s; no UI break.
