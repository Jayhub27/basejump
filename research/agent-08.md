# Agent 08 — Defining "Realtime" Measurably + Repeatable Benchmark

**Date:** 2026-12-16
**Target system:** Skydive Linux at `http://127.0.0.1:4180` with Brave CDP on `http://127.0.0.1:9223` (git `91827a2`)
**Benchmark script:** `/tmp/opencode/rd/agent-08/bench.py`
**Constraint honored:** no project files modified, no services restarted, no real agent task submitted (all probes read-only or short synthetic endpoints; opencode probes use `--archived` sessions in an isolated cwd).

---

## 1. What "realtime" means for Skydive (measurable goals)

"Realtime" here is not "the model is fast". It is a set of **user-perceived latency budgets** across five loops: mirror, first action, subsequent steps, voice, and interrupt. Each is defined so it can be measured with a repeatable script, independent of any single task.

| # | Metric | Definition (how measured) | Target (improved realtime build) |
|---|--------|----------------------------|----------------------------------|
| 1 | **Mirror frame rate** (`sse.frame_fps`) | Rate of SSE `frame` events (each event makes the UI fetch `/api/screen.jpg`), i.e. 1 / median inter-frame interval, while active. | **>= 10 fps** (10–15 fps) |
| 2 | **First visual frame** (`first_visual_frame_ms`) | SSE connect → first `frame` event received + `/api/screen.jpg` fetched. | **< 150 ms** |
| 3 | **First *fresh* visual frame** (`first_fresh_visual_frame_ms`) | Connect → first newly captured frame (`frame` with server `ts` <= 500 ms old) + JPEG fetched. Catches stale-cache "instant" frames. | **< 150 ms** |
| 4 | **Capture cost** (`cdp.screenshot_p50/p95_ms`) | Direct Playwright/CDP `page.screenshot(type=jpeg, quality=70)` on the target page at 1408×777 (what `computer.py` uses). Must support the frame-rate budget. | **p50 <= 60 ms, p95 <= 100 ms** |
| 5 | **Time-to-first-action** (`derived.ttfa_ms`) | Simple goal → first browser action. Derived from components (no live task): 2 pre-decision captures + `page_info` + full opencode decision (prompt+JPEG) + click execution (240 ms sleep). | **< 2500 ms** |
| 6 | **Perceived step after first** (`derived.perceived_step_ms`) | Model decision → action executed → action visible in the UI mirror. Components: action exec (click 240 ms sleep) + post-action capture + `page_info` + JPEG fetch. | **<= 500 ms** |
| 7 | **Voice end-of-speech → text** (`voice.eos_to_text_ms`) | Last speech sample → transcript displayed/submitted: app.js VAD silence window (currently 950 ms) + 70 ms tick (avg 35 ms) + `POST /api/transcribe` (ffmpeg + CrispASR + API overhead). | **< 700 ms** |
| 8 | **Transcribe endpoint** (`voice.transcribe_p50_ms`) | `POST /api/transcribe` p50 for a short spoken command (generated via `/api/tts`). | **<= 450 ms** |
| 9 | **Stop** (`api.stop_idle_p95_ms` proxy; active path TBD) | `POST /api/stop` → UI back to idle. Script times the idle no-op lower bound; active stop must be tested separately with a live-task hook. | **< 250 ms** |
| 10 | **Planner decision** (`opencode.full_image_p50_ms`) | `opencode run -m opencode-go/deepseek-v4.1-flash-fast` with full Skydive-style prompt + screenshot, wall time p50 (archived session). | **<= 1500 ms** |
| 11 | **Local API health** (`api.state_p95_ms`, `api.health_p50_ms`) | FastAPI local control plane latency under benchmark load. | state **<= 50 ms**, health **<= 250 ms** |
| 12 | **No UI regressions** (`ui.regression_all_passed`) | Console `/` contains mirror/orb/approval bar and loads app.js; app.js has EventSource wiring; `/lab/` 200; `/api/screen.jpg` is valid JPEG; `/api/state` shape intact; SSE initial events include state+logs+frame. | **all checks pass** |

The benchmark itself evaluates these thresholds (linear-interpolated p50/p95, numpy convention) and prints `PASS`/`FAIL` per row, so "improved realtime" is a concrete, re-runnable gate rather than a vibe.

---

## 2. How to run the benchmark

```bash
# Full run (~35–50 s, includes 4 short archived opencode probe calls)
python3 /tmp/opencode/rd/agent-08/bench.py

# Quick run (~20 s): no model calls; skips CLI + derived TTFA/step metrics
python3 /tmp/opencode/rd/agent-08/bench.py --quick

# No LLM calls at all, but keep voice/CDP/SSE:
python3 /tmp/opencode/rd/agent-08/bench.py --skip-cli

# Individual switches: --skip-voice --skip-cdp --sse-only --sse-seconds 12 --poll-seconds 8
# Output: JSON to /tmp/opencode/rd/agent-08/bench-latest.json (override with --out path)
```

What each phase does:

1. **Endpoints + UI checks** — 10 requests each to `/api/health`, `/api/state`, `/`, `/lab/`, `/api/screen.jpg`, `/static/app.js`; 5 idle `POST /api/stop` calls; validates console/lab HTML, JPEG magic, state shape.
2. **CDP direct probes** — a second Playwright client connects over CDP to the existing Brave (never closes/navigates it, only calls `pw.stop()` to disconnect). Picks the non-UI page (same filter as `computer.py`). Times `connect_over_cdp`, `page.title()`, `page.evaluate`, 5× `page.screenshot(jpeg, quality=70)`, plus diagnostic CDP `Page.captureScreenshot` with `optimizeForSpeed=true` at q70/q50. Saves the last frame to `/tmp/opencode/rd/agent-08/shot.jpg`.
3. **SSE + mirror polling** — opens `/api/events` like the console. Records initial event order, latency to first `frame`, cached-frame age (`time.time() - server_ts`), latency to first fresh frame, and steady-state frame intervals/fps. Polls `/api/screen.jpg` in a tight loop (~50 req/s, 10 ms sleep) for 8 s to measure serve latency, bytes, and distinct-frame rate. SSE stays connected during polling because the idle poller only runs when `agent.bus.count > 0`.
4. **Voice** — generates a short spoken command via `POST /api/tts` (2×), submits the WAV to `POST /api/transcribe` (2×), and independently reproduces the server's internals (local `ffmpeg` → 16 kHz mono s16 WAV; direct `POST :29990/inference` to CrispASR) to break down where the ms go. Computes `eos_to_text_ms = 950 + 35 + transcribe_p50`.
5. **opencode CLI** — `opencode --version` ×3; then `opencode run --archived -m opencode-go/deepseek-v4.1-flash-fast --format json` in isolated cwd `/tmp/opencode/rd/agent-08/oc-cwd`: (a) tiny prompt, (b) full Skydive-style prompt without image, (c) full prompt with `--file shot.jpg` ×2. Streams stdout lines to record spawn→first JSON event→first text→exit and token/cost metadata. `--archived` keeps probe sessions out of session lists; no project directory or UI state is touched.
6. **Derived composites + threshold evaluation** — fills the `flat` section used by the threshold list, writes JSON, prints summary + PASS/FAIL.

Outputs from this R&D session: `run1.json`, `run2.json`, `run3-quick.json`, `run4.json`, `bench-latest.json` and their `.txt` logs in `/tmp/opencode/rd/agent-08/`.

---

## 3. Baseline results

Shared 2-vCPU VM. System load was high during measurement (other R&D agents running): **loadavg 12.0 (run 1), 6.7 (run 2), 3.7 (run 3 quick), 4.2 (run 4)**. CPU contention visibly inflates capture/STT/planner tails; ranges are given below. Run 1 used the script's initial nearest-rank p50 (min for n=2); runs 2–4 use linear-interpolated p50.

### 3.1 Headline table (ms unless noted)

| Metric | Target | Run 1 (load 12.0) | Run 2 (load 6.7) | Run 4 (load 4.2) | Baseline verdict |
|---|---|---:|---:|---:|---|
| `/api/health` p50 | <= 250 | 59.5 | 99.2 | 127.3 | PASS |
| `/api/state` p50 / p95 | p95 <= 50 | 0.81 / 4.2 | 4.07 / 10.0 | 0.89 / 10.7 | PASS |
| `/api/screen.jpg` serve p50 / p95 | — | 0.69 / 1.19 | 4.18 / 8.46 | 1.09 / 4.2 | fast (serves cached JPEG) |
| `POST /api/stop` idle p50 / p95 | p95 < 250 | 1.12 / 1.62 | 7.98 / 12.28 | 1.97 / 3.71 | PASS (lower bound only) |
| CDP connect (new Playwright client) | — | 487.1 | 108.6 | 99.8 | one-time |
| `page.title()` / `page.evaluate` p50 | — | 3.6 / 4.7 | 6.4 / 5.8 | 6.2 / 9.1 | fast (title max 579 ms outlier once) |
| **CDP `page.screenshot` q70 p50 / p95** | **p50 <= 60, p95 <= 100** | **300.5 / 326.8** | **227.2 / 270.0** | **163.4 / 284.0** | **FAIL** |
| CDP `captureScreenshot(optimizeForSpeed)` q70 / q50 p50 | diagnostic | 104.6 / 111.5 | 172.3 / 141.4 | 103.4 / 97.6 | faster but still ~100 ms |
| **SSE frame rate** | **>= 10 fps** | **0.70 fps** | **0.64 fps** | **0.71 fps** | **FAIL** (interval p50 1.40–1.55 s) |
| First visual frame (cached) | < 150 | 135.2 | 64.5 | 101.2 | PASS, but cached frame stale |
| Age of initial cached frame on connect | freshness | ~10,744 s (from stale ts delta) | 94.9 s | 58.9 s | stale |
| **First *fresh* visual frame** | **< 150** | not measured (expected ~1.4 s + capture) | **404.6** | **1415.5** | **FAIL** (phase-dependent) |
| Polled `/api/screen.jpg` latency p50 / p95 | — | 3.7 / 14.5 | 3.65 / 14.2 | 2.99 / 11.4 | ~50 req/s sustainable; serve OK |
| Polled distinct content fps (static page) | diagnostic | 0.12 | 0.62 | 0.37 | lower bound; identical JPEG bytes on static page |
| `/api/tts` p50 | — | 1203.3 | 1290.8 | 865.7 | 0.87–1.29 s (cold Piper + Python per call) |
| **`/api/transcribe` p50 (min–max)** | **<= 450** | 703.7* (704–1107) | 2081.7 (1556–2608) | 1103.0 (967–1239) | **FAIL** |
| ↳ ffmpeg convert p50 | — | 19.6 | 44.2 | 15.1 | small |
| ↳ CrispASR `/inference` p50 | — | 524.4 | 1346.7 | 950.0 | largest voice cost; 525 ms when least loaded (run 3 quick) |
| ↳ API/transport overhead (mean) | — | 299.1 | 690.8 | 138.0 | upload + threadpool + health probe + contention |
| **Voice EOS→text (derived)** | **< 700** | 1688.7* | 3066.7 | 2088.0 | **FAIL** (VAD silence alone = 950 ms) |
| opencode `--version` p50 | — | 196.3 | 234.9 | 221.3 | ~0.2 s process spawn floor |
| opencode tiny prompt total | — | 3865.9 | 950.1 | 1246.4 | noisy: cold/queueing + model |
| opencode full prompt, no image total | — | 1464.7 | 2070.4 | 2568.1 | similar to image path |
| **opencode full prompt + screenshot p50** (runs) | **<= 1500** | 1484.9* (1620, 1485) | 1669.3 (1464, 1874) | 1823.1 (2572, 1075) | **borderline FAIL** (1.07–2.57 s) |
| **Derived TTFA (simple goal)** | **< 2500** | 2348.0* | 2391.5 | 2417.3 | **borderline PASS p50; tail fails** |
| **Derived perceived step after first** | **<= 500** | 559.8* | 492.7 | 425.6 | **borderline** (492–560 ms; varies with capture p50) |
| Tracked opencode probe tokens (input) | — | 7.8k–9.4k | 3.4k–9.4k | 3.6k–4.3k | opencode system/tool prompt dominates; tiny prompt is not tiny |
| **UI regression checks (7/7)** | all pass | PASS | PASS | PASS | PASS |

\* Run 1 stored values used the old nearest-rank p50; with the current linear p50 convention its `/api/transcribe` p50 is 905 ms (EOS→text 1890 ms), opencode full-image p50 is 1552.7 ms, derived TTFA 2415.8 ms, perceived step 627.6 ms. Raw sample files are kept in `/tmp/opencode/rd/agent-08/run1.json`.

Run 3 quick (load 3.7, no CLI) confirmed the cleanest single-sample numbers: screenshot p50 115 ms/p95 138 ms (optimized q50 55.8 ms), transcribe p50 738.7 ms (server-reported 745/726 ms; CrispASR 525 ms, ffmpeg 23 ms, overhead 190 ms), TTS 1012 ms, SSE 0.72 fps, first fresh frame 291 ms, initial cached frame 91 s old.

### 3.2 UI regression checks (all runs pass)

`index_200`, `index_has_mirror_orb_approval`, `index_loads_appjs`, `lab_200`, `screen_jpg_200_jpeg`, `appjs_200_eventsource`, `state_has_status_page` — all `true`; SSE initial events arrive in order `state`, `logs`, `frame`.

---

## 4. Where the milliseconds are spent (dominant bottlenecks)

### 4.1 Mirror: 0.6–0.7 fps because capture is a serial 1.3 s sleep + full screenshot loop

- `server.py:frame_poller()` sleeps **1.3 s** unconditionally, then `capture_idle_frame()` → `_sync_frame()` runs `page.screenshot()` (**115–300 ms p50**, up to 284 ms p95) + `page_info()` (`page.title()` ~4–6 ms p50, occasional 579 ms tail) serially under `Computer.lock`. Result: **1.40–1.55 s median interval = 0.64–0.72 fps**.
- `capture_idle_frame` and the poller require `agent.bus.count > 0` (an SSE subscriber). With no console tab open, no frames are captured at all; when a client finally connects, the SSE snapshot yields the **last cached frame, which was 59–95 s old** in runs 2–4 (~3 h in run 1). The console paints old pixels within ~65–135 ms (`first_visual_frame_ms` PASS), then waits for the next poller tick + capture: **first fresh frame took 291 ms, 405 ms and 1416 ms** depending on where the sleep phase was — FAIL vs <150 ms.
- Static Lab home produced byte-identical JPEGs across captures, so content-hash polling saw only 0–5 distinct frames in 8 s. The SSE frame-event cadence is the authoritative mirror fps.
- UI (`app.js:setMirrorFrame`) creates a new `Image()`, fetches `/api/screen.jpg?ts=...` (with `Cache-Control: no-store`), and on `onload` assigns the same URL to `img.src`, which can trigger a second fetch/decode. It only updates on SSE `frame` events — there is no MJPEG/WebSocket/binary push.
- **10 fps is not reachable by calling `page.screenshot()` once per frame on this VM**: even CDP `Page.captureScreenshot` with `optimizeForSpeed=true` at q50 still costs **56–112 ms** per frame (single-threaded capture, 2 vCPUs, other work). At 10 fps you need browser-pushed frames (`Page.startScreencast` with ack throttling), not request/response screenshots per frame. Idle poller design is the second half of the problem.

### 4.2 Agent step: decision ~1.5–1.8 s, plus duplicated captures and fixed sleeps

- `_run_task` does a `_sync_frame()` **before** entering the loop, then at the top of every step does `page_info()` + **another** `_sync_frame()` + JPEG save before `brain.decide()`. That is **2 screenshots (~2 × 115–300 ms) + 2 page-info calls** on the critical path of every decision.
- `brain._invoke` spawns a fresh `opencode run` CLI process each decision. `--version` alone is **196–235 ms**. Full prompt+screenshot p50 is **1485–1823 ms** across runs, with individual runs from **1075 ms to 2572 ms**; spawn→first JSON event ranged **0.7–1.8 s** (and 3.7 s on the tiny prompt under load). Full text-only prompts are nearly as slow as image prompts, and the attached 51 KB JPEG adds negligible time: the cost is opencode CLI/background-service setup + remote model inference (~1.2–1.5 s floor), not image transfer. A tiny "Reply OK" still sends 3.4k–7.8k input tokens of opencode scaffolding.
- After the model replies, actions execute **serially under `Computer.lock`** with hardcoded sleeps (`click` 0.24 s, `double_click` 0.28 s, `key` 0.20 s, `scroll` 0.28 s, `navigate` 0.85 s, `go_back`/`reload` 0.55 s). Each action in a batch is followed by `_sync_frame()` (~115–300 ms) + `page_info()` before the next action and before the next model call. A 6-action batch therefore spends ~1.5–3 s on sleeps + captures alone, on top of the next ~1.5–1.8 s decision.
- **Derived TTFA** = 2×(screenshot + page_info) + decision + click(240+15 ms) = **2348–2417 ms p50**, just under the 2500 ms target at p50 but **>2.5 s whenever a decision or capture is slow** (e.g. decision 2.57 s or screenshot 300 ms → 2.9–3.3 s). Since the model alone is ~1.1–2.6 s, the duplicated pre-decision capture is pure waste.
- **Derived perceived step** = action exec (255 ms) + post-action screenshot (115–300 ms) + page_info (~6 ms) + JPEG fetch (1–4 ms) = **426–628 ms**, straddling the 500 ms target. On top of that, captures can queue behind any in-flight action under `Computer.lock`, and `_sync_frame` only publishes after both screenshot and `page_info` finish, so the UI frame is gated by `page.title()` too.

### 4.3 Voice: 950 ms silence wait before STT even starts; STT itself ~0.7–1.1 s

- `app.js` VAD requires **`now - mic.lastSpeechAt > 950` ms** checked on a **70 ms** interval, so end-of-speech→recording-stop consumes **~985 ms** before any network request — already larger than the entire **<700 ms** goal. After that it builds a WebM/Opus blob, uploads it to `/api/transcribe`, and awaits JSON.
- Server transcribe breakdown: `ffmpeg` subprocess WebM→16 kHz mono s16 WAV **15–44 ms**; `_crisp_healthy()` HTTP GET; CrispASR Cohere-2-Nano `/inference` **525 ms** when least loaded (950–1347 ms under CPU contention); API/transport overhead **138–691 ms** (multipart upload, temp files, threadpool dispatch, health check, and load noise). Endpoint total **0.70–1.10 s** on quiet, **2.08 s** under heavy load. Server-reported `latency_ms` matched: 701/745/726 ms quiet, 1098 ms first call, 1550–2591 ms loaded.
- Derived **EOS→text = 1689–3067 ms** vs <700 ms target. Even with zero VAD wait, the endpoint alone currently misses <=450 ms.
- `/api/tts` spawns a new venv Python + loads Piper per request: **866–1291 ms** before speech audio can start (not gating voice input, but gating spoken replies after `done`). Caching the voice model in a resident process or pre-warming a worker would cut most of this.

### 4.4 Stop: idle endpoint is instant; active Stop is unmeasured and structurally risky

- Idle `POST /api/stop` → **0.65–8.0 ms p50, 1.6–12.3 ms p95** (no-op, PASS lower bound).
- Active path (`agent.stop()`): sets state `stopping`, calls `brain.cancel()` which `proc.terminate()` then waits **up to 1.5 s** for the opencode child before `kill()`, then awaits `asyncio.wait_for(asyncio.shield(task), timeout=5.0)`. The task may be inside a non-cancellable action sleep (`navigate` 0.85 s, reload/back 0.55 s) or a `page.screenshot`/`page.title` CDP call; cancellation is only checked between actions/after `brain.decide`. The UI Stop fetch awaits `/api/stop` and the console only returns to Ready when SSE pushes `status=idle` after `_finish_task`. So active Stop to UI-idle can exceed 250 ms; a dedicated active-stop test hook is needed for measurement (not run here to avoid tying up the user's app).

### 4.5 Local APIs

- All local endpoints are fast: `/api/state` 0.8–10.7 ms p95, `/` 2–3 ms, `/api/screen.jpg` serve 0.7–4 ms for ~51 KB, `POST /api/stop` idle 1–8 ms.
- `/api/health` is the slowest local endpoint (**59–127 ms p50**) because every call synchronously probes CrispASR `/health` and Brave `/json/version` via `run_in_threadpool`. Cache or make it informational; it is not on the UI hot path.

---

## 5. What an improved "realtime" build should change (ranked by ms saved)

1. **Stream mirror frames instead of 1.3 s polling.** Start a CDP `Page.startScreencast` session on the target page (or a dedicated continuous capture worker using `optimizeForSpeed` + downscaled JPEG as fallback) and publish every browser frame (throttle to 15–20 fps, ack frames to avoid backlog) into a latest-frame slot with a monotonic frame id. Push frames over the existing SSE (or a binary/MJPEG stream) **immediately on client connect** so the first frame is both fast and fresh (<150 ms). Keep frames flowing whenever at least one viewer is connected, independent of whether a task is running; on task steps, the model should consume the same freshest frame instead of taking another screenshot.
2. **Remove duplicate pre-decision captures and unblock `_sync_frame`.** In `_run_task`, one capture should feed both the UI and the planner; don't call `_sync_frame` twice before the first decision. Publish the frame event as soon as the JPEG exists; fetch `page_info` concurrently (or piggyback URL/title from a lightweight CDP evaluate) rather than gating frame publish on `page.title()`. Cuts ~115–600 ms from TTFA and ~0.1–0.3 s from perceived step.
3. **Make the planner a persistent session.** Replace per-step `opencode run` spawns (0.2–0.9 s CLI/service setup each) with a persistent opencode server session or direct streaming API call; stream text and parse the JSON as soon as the closing brace arrives. Overlap the post-action frame capture with the model request. Target decision p50 <= 1.5 s and TTFA p95 < 2.5 s (simple goal).
4. **Replace fixed action sleeps with condition/RAF waits and shorten them.** Click's 240 ms, key's 200 ms and navigate's 850 ms sleeps are arbitrary. Wait for actual compositor/paint quiescence (or a short 60–80 ms settle) and publish the screencast frame as soon as it changes; don't hold the browser lock during unnecessary sleeps. Target perceived step <= 500 ms end-to-end including UI paint.
5. **Voice: cut endpointing and keep STT overhead flat.** Reduce the VAD silence threshold from 950 ms to ~250–300 ms (adaptive noise floor, max wait), record 16 kHz PCM/Opus directly and skip per-request `ffmpeg` (15–44 ms), keep CrispASR warm and remove redundant health checks/temp-file overhead (target transcribe endpoint p50 <= 450 ms, ideally ~300 ms with a smaller/faster decode path or partial streaming). Only then can EOS→text reach <700 ms (e.g., 280 ms endpoint + 300 ms STT + 80 ms transport). Keep Piper resident / cache common replies so spoken summaries begin in <300 ms.
6. **Make Stop genuinely instant.** Return from `/api/stop` without waiting for child teardown; set `idle` immediately (or `stopping` → `idle` within one tick) and propagate a cancellation event that interrupts action waits (`wait_for` on a cancel future instead of bare `asyncio.sleep`) and kills the opencode process group with SIGTERM→short grace→SIGKILL. Add a synthetic slow-step test mode to `bench.py` so active Stop-to-idle is measured against <250 ms.
7. **UI polish & API hygiene.** In `app.js:setMirrorFrame`, avoid the double load (fetch blob → `createObjectURL` → set `img.src` once, or use one `Image` decode and swap); cap concurrent frame fetches (drop stale frames). Cache `/api/health` sub-checks asynchronously. Keep the benchmark's UI regression checks green.

---

## 6. Caveats and limitations

- **No live agent task was run** (by instruction), so TTFA/perceived-step are derived from measured components, and active Stop latency is not measured. The derivation is documented in `bench.py` (`derived.components`) and uses the exact sleeps in `computer.py`/`app.js`. Add an opt-in `--live-task` mode later for ground-truth end-to-end timing with approval-safe synthetic goals.
- **Host load varied 3.7–12.0** on a 2-vCPU VM shared with other agents. Absolute numbers for CPU-heavy paths (screenshot, CrispASR, opencode) are inflated under load; use the quietest run (run 3/4) as the best-case baseline and the spread as variance. The script records `loadavg` in every JSON for this reason.
- **Static page content hashes** undercount polled distinct frames; rely on SSE frame cadence for mirror fps. On an animating target (e.g. 2048 tiles sliding), distinct JPEG hashes will match the SSE cadence.
- **opencode probes** use `--archived` and an isolated cwd so they stay out of session lists and never touch project files. They do consume a few small model calls; use `--skip-cli` or `--quick` for zero-model benchmarking. Probe cost was reported as 0 by the API.
- **Derived TTFA** uses the synthetic full-image probe prompt (~900 chars, ~4–9k input tokens) rather than the full production prompt (~700 tokens + image); latency is dominated by model/CLI, so the difference is small, but treat it as an approximation.

---

## 7. Artifacts

| Path | Purpose |
|---|---|
| `/tmp/opencode/rd/agent-08/bench.py` | Self-contained repeatable benchmark + threshold evaluator |
| `/tmp/opencode/rd/agent-08/bench-latest.json` | Latest full JSON result |
| `/tmp/opencode/rd/agent-08/run1.json`, `run2.json`, `run3-quick.json`, `run4.json` + `.txt` logs | Baseline samples cited above (run1 load 12.0, run2 load 6.7, run3 quick load 3.7, run4 load 4.2) |
| `/tmp/opencode/rd/agent-08/shot.jpg` | Last target screenshot used for the full-image planner probe |
| `/tmp/opencode/rd/agent-08/voice*.wav` | Synthetic TTS/STT probe audio |
| `~/Documents/skydive-linux/research/agent-08.md` | This report |
