# Agent 06 — Model routing & local acceleration strategies for realtime computer use

Scope: read `brain.py`, `agent.py`, `computer.py` in `~/Documents/skydive-linux`; inventory local models/runtimes and OpenCode Go vision models; run short, read-only feasibility probes. No project files were modified besides this report. No services were stopped/restarted; nothing was downloaded; no new services were configured. Cloud probes reused the existing `opencode` login (9 short calls total, negligible spend). Scratch artifacts from probes: `/tmp/opencode/agent06/`.

Machine: 2 vCPU, no GPU, 14 GB RAM, ~3.5 GB free disk, shared host (load average was ~9–12 during probes because other workloads/agents were active; timings are therefore conservative but reflect the real deployment box).

---

## 1. Current architecture (what is on the critical path)

- `agent.py` loop per step: `computer.screenshot()` (Playwright CDP JPEG q74) → `page_info()` → save `/tmp/opencode/skydive_step.jpg` → `brain.decide()` → up to 6 actions via `computer.execute()` → `_sync_frame()` after each action.
- `brain.py`: `Brain._invoke()` spawns a fresh `~/.opencode/bin/opencode run -m <model> --format json --file <shot> <full prompt>` for **every decision**. Default model `opencode-go/deepseek-v4.1-flash-fast`; prompt contains goal, URL/title, last 12 history lines, lab URLs, action schema, strict single-JSON-object reply requirement. Output is parsed tolerantly (`strip_to_json`/`normalize_decision`).
- `computer.py`: real Playwright-over-CDP browser control. Already queries the DOM via `page.evaluate(...)` for risk assessment (`elementFromPoint`, labels). `assess_risk()` + `agent.py` approval future gate high-impact labels before click/Enter.
- No streaming, no persistent model session, no DOM/text state sent to the model today, no caching. Screenshot is ~55 KB / 1408×777 JPEG q74.

Implication: the per-step cost is dominated by `opencode run` spawn + cloud VLM round-trip (~1–7 s observed), not by local browser I/O (~0.15 s screenshot, ~10 ms DOM).

---

## 2. Inventory (installed/runnable locally, nothing new acquired)

### Local model weights
- `~/.tos-analyzer/models/qwen2.5-1.5b-instruct-q4_k_m.gguf` — 1.1 GB, text-only.
- `~/.tos-analyzer/models/qwen2.5-3b-instruct-q4_k_m.gguf` — 2.0 GB, text-only.
- Ollama (`/usr/local/bin/ollama`, server running): `qwen2.5:1.5b` (986 MB, 100% CPU, 4096 ctx). No other Ollama models.
- `~/.kimaki/models/`: `cohere-transcribe-2-nano-q8_0.gguf` (ASR), `piper/en_US-lessac-medium.onnx` (TTS), audio ONNX models (`silero_vad`, `yamnet`, `campplus`, `wespeaker`, `smart-turn`, `backchannel`) — **no OCR or vision models**.
- `~/.cache/hyperframes/tts/models/kokoro-v1.0.onnx` (TTS). Hugging Face cache only has `kyutai/pocket-tts-without-voice-cloning` (TTS). 
- No VLM weights anywhere locally (no Qwen-VL, Moondream, SmolVLM, Florence, etc.).

### Runtimes / libraries / binaries
- Python 3 with: `llama_cpp_python 0.2.56`, `ollama 0.1.7`, `onnxruntime 1.32.0`, `numpy`, `pillow 10.2`, `playwright 1.60.0`, `kokoro-onnx`. **Not installed:** `torch`, `transformers`, `cv2`, `easyocr`, `pytesseract`, `rapidocr_onnxruntime`, `paddleocr`, `sherpa_onnx`, `rapidfuzz`, `pyatspi`.
- Node v22. Local vendored OCR asset: `~/Documents/live-captions/vendor/tesseract/` — `tesseract.js 7.0.0` (worker, WASM SIMD LSTM core, `lang/eng.traineddata.gz`, 8.6 MB total). This is the only OCR-capable local asset found.
- System binaries: no `tesseract`, no `easyocr`, no ImageMagick (`convert`/`magick`), no `xdotool`/`ydotool`, no `scrot`/`import`, no system `chromium`/`chrome` (Brave snap is the browser). `ffmpeg` exists in `~/.local/bin`; poppler-utils and at-spi2 libraries are installed (no pyatspi bindings in system Python; native Wayland capture is blocked per README). No `llama-server`/`llama-cli`/`llamafile` binary found.
- `opencode` v2.4.4 with `opencode-go` provider authenticated (`~/.local/share/opencode/auth.json`). 413 models in `opencode models`; `opencode-go` exposes a subset listed below.

### OpenCode Go vision/text candidates (from `~/.cache/opencode/models.json`, costs USD per 1M tokens)

| Model (`opencode-go/...`) | Inputs | Cost in/out | Notes |
|---|---|---|---|
| `deepseek-v4.1-flash-fast` (current) | text, image | 0.30 / 1.20 | reasoning=true, 1M ctx; named "Flash 1214 Fast" |
| `deepseek-v4.1-flash` | text, image | 0.15 / 0.60 | reasoning=true; non-fast variant |
| `gpt-6-luna` | text, image, pdf | 0.10 / 0.50 | reasoning=true; 1.05M ctx, 128k out |
| `glm-5.3-flash` | text, image, video | 0.15 / 0.50 | reasoning=true |
| `hy4-flash` | text, image | 0.07 / 0.281 | reasoning=true |
| `mimo-v2.6-flash` | text, image, audio, video | 0.14 / 0.28 | reasoning=true |
| `minimax-m3.1-flash` | text, image, video | 0.15 / 0.60 | reasoning=true |
| `qwen3.8-flash` | text, image, video | 0.15 / 0.47 | reasoning=true |
| `claude-haiku-5-5` | text, image, pdf | 0.10 / 0.50 | reasoning=true |
| `gemini-4-argon` | text, image, video, audio, pdf | **4.00 / 20.00** | **Only Gemini in `opencode-go`; flagship, not flash-class** |

There is **no Gemini Flash model in `opencode-go`**. (`opencode models` also lists non-Go models such as `opencode/gemini-3.5-flash-lite`, `opencode/gemini-3.8-flash`, but those are a different provider/plan and were not probed or priced here.) Free Go models exist (`muse-ember-1.1-free`, `subq-savant-1.4-free`, etc.) but are not appropriate as a reliability-critical default without evaluation.

---

## 3. Probe results

### (a) Direct cloud vision models — latency & JSON/vision validity

Method: same 1408×777 screenshot `/tmp/opencode/agent06/lab_home.jpg` of the Skydive Lab home page, same short prompt: "GOAL: Open the 2048 game. Reply with ONLY one JSON object `{thought, actions:[{type:'click',x,y}]}` or `{done,summary}`." Wall time includes `opencode run` spawn + session + cloud call, matching `brain.py`'s real path. Two trials for the top 3, one trial for others. All calls exited 0 and returned exactly one parseable JSON object.

| Model | Trial 1 (ms) | Trial 2 (ms) | Output click (x,y) | Valid JSON / schema | Notes |
|---|---:|---:|---|---|---|
| `opencode-go/deepseek-v4.1-flash-fast` | 7380 | **1082** | (371,527) / (373,528) | yes / yes | Hit "Open 2048" button on 2048 card; fast when queue is warm |
| `opencode-go/gpt-6-luna` | 1739 | **1535** | (370,528) / (370,528) | yes / yes | Most consistent; hit button both trials; 3× cheaper input than current |
| `opencode-go/glm-5.3-flash` | 2907 | 4260 | (285,528) / (377,527) | yes / yes | First click on left side of the same card link (still inside the `<a>` hit area); not clearly faster |
| `opencode-go/hy4-flash` | 6007 | — | (376,528) | yes / yes | Hit button; slow in this trial despite lowest price |
| `opencode-go/deepseek-v4.1-flash` | 6464 | — | (370,528) | yes / yes | Hit button but slow in this trial; non-fast variant |
| `opencode-go/gemini-4-argon` | not probed | — | — | — | $4/$20 per M — flagship, not a fast/cheap candidate |
| text-only `deepseek-v4.1-flash-fast` ("reply OK") | **845** | — | — | n/a | Measures `opencode run` CLI/session overhead: ~0.85 s even with no image |

Observations:
- All tested Go vision models understood the screenshot and returned valid schema-constrained JSON. Coordinate accuracy on this simple page is good for all (the whole card is a link, so several points are valid); `gpt-6-luna` and `deepseek-v4.1-flash-fast` hit the button label center consistently.
- A large part of latency (~0.8 s) is **CLI spawn/session overhead**, not vision inference. Trial variance (1.08 s vs 7.38 s for the same model) is high on this shared host; do not rank models from a single call. `gpt-6-luna` had the tightest spread (1.54–1.74 s) and was accurate in both trials.
- This probe used one easy screen and one action. It proves vision+JSON compatibility, not multi-step task accuracy (form filling, stale coordinates, modal overlays). A proper swap should be validated on the existing 2048 + Mail + Notes scenarios.

Raw data: `/tmp/opencode/agent06/cloud_probes.json`, `/tmp/opencode/agent06/cloud_probes_round2.json`.

### (b) Local small text models (Qwen2.5 1.5B/3B via Ollama / llama.cpp)

- Ollama `qwen2.5:1.5b` probe (tiny prompt, 10 output tokens, existing JSON): **5.82 s total**, load 1.76 s, prompt eval 1.65 s, decode 2.28 s = **~4.4 tok/s**, valid JSON.
- Second Ollama probe (compact DOM screen map, JSON mode, `num_predict=48`, `num_ctx=1024`, 40 s HTTP timeout): **timed out (>40 s)** (`rc=124`). Model unloaded afterwards.
- Direct `llama_cpp` probe on `qwen2.5-1.5b-instruct-q4_k_m.gguf` (241 prompt tokens, 24 output tokens): load 28 s, generation stalled for ~2.9 h wall-clock before returning (host was heavily oversubscribed; some of that was harness wall-clock oddity, but the process was unusable). Output was also wrong schema: `{"actions":["navigate","click"]}` with no coordinates. Treated as a failure for interactive use.
- `qwen2.5-3b` was not probed after the 1.5B stall; expect ≥2× slower than 1.5B (~2 tok/s observed conditions, maybe 4–7 tok/s on an idle 2 vCPU box). Both local GGUFs are **text-only** — they cannot replace a VLM on pixels at all.
- Rough estimates (observed vs optimistic idle-box):
  - Qwen2.5-1.5B Q4, 50–80 token JSON reply: **~12–20 s observed**; 4–10 s optimistic idle. Cold start adds 1.8–28 s.
  - Qwen2.5-3B Q4: **~25–40 s observed**; 8–20 s optimistic idle.
  - A minimal 5–10 token constrained choice (pick element index) would still be ~2.5–5 s cold/loaded here, slower than a warm cloud VLM call and far slower than DOM rules.
- Verdict: **not viable for the interactive reflex layer on this 2 vCPU shared box**, and irrelevant for pixel VLM. Keep the GGUF weights as offline experimentation/fallback only; do not wire them into `reflex` or `deliberate` paths. If ever revisited: use GBNF/JSON grammar, tiny outputs (element index only), preloaded server, and a dedicated idle CPU budget.

### (c) Lightweight local vision / OCR / screen-diff / browser accessibility

Measured read-only against the live Skydive page (1408×777):

| Technique | Latency (avg) | Result / quality |
|---|---:|---|
| Playwright `page.screenshot(jpeg, q=74)` | **152 ms** (110 ms raw CDP) | 54.9 KB; real pixels, includes render |
| CDP DOM interactive map via `page.evaluate` (links, buttons, inputs, text, center x/y from `getBoundingClientRect`, visibility filtered) | **9 ms** (5–19 ms) | Clean: 3 lab cards with exact text and centers; would also expose 2048 `#new-game` button, score/moves/status, Mail fields/chips/Send, Notes fields |
| CDP `Accessibility.getFullAXTree` | **17 ms** | 89 nodes; roles/names (heading, link), no coordinates |
| PIL pixel diff / `getbbox` on 1408×777 RGB | **21 ms** | Detects changed region; useful for change confirmation/hash |
| `tesseract.js` 7.0.0 WASM (local vendored eng model) | init 1.18 s + **OCR 2.30 s** | Confidence 88, but noisy/incomplete text ("2048 @ a", "AA simple local notebook", missing title and some layout); ~250× slower than DOM map |
| Native desktop capture / OCR binaries (tesseract, easyocr, ImageMagick, xdotool) | — | Not installed; Wayland capture blocked per README |

- No OCR ONNX models exist locally (only audio ONNX), and `onnxruntime` has nothing vision-related to run without downloads (off-limits).
- **Key finding:** the browser target makes OCR unnecessary. CDP DOM extraction gives exact text, roles, element bounds, page state, and form values in ~10 ms, with zero downloads. `computer.py` already uses CDP/DOM for risk checks, so the plumbing exists. Browser-visible state for 2048/Mail/Notes is DOM-based (2048 tiles are DOM elements with `#score`, `#best`, `#moves`, `#status`, `#new-game`; Mail has `#compose-btn`, contact chips, `#to`, `#subject`, `#body`, `#send-btn`).
- Caveat: the current `brain.py` prompt forbids using the DOM ("Decide only from the screenshot and history"), which is a self-imposed evaluation rule, not a technical limit. Pixel VLM should remain for visual verification/canvas-like pages/unfamiliar layouts, but DOM text is a free high-precision grounding channel.

### (d) Speculative / draft-verify architecture

Because local LLMs are too slow, the draft should not be a local neural model. Use **DOM-grounded deterministic rules / fuzzy matching** as the fast proposer, with the cloud VLM as the deliberate planner/verifier:

1. **Reflex proposer (~10–30 ms):** extract DOM map + current state hash; match goal/intent (or current subgoal) against accessible labels/placeholder/role using normalization + `difflib` (stdlib) or simple keyword rules; propose action(s) with exact element-center coordinates from rects. Examples: "open 2048" → click center of `a#open-2048`; "click New Game" → `#new-game`; "type subject X into Subject" → click `#subject`, type; "press Left/Down/..." → key actions.
2. **Confidence gate:** accept reflex action only if (a) exactly one visible element matches with good score, (b) no modal/unknown overlay changed the DOM unexpectedly, (c) action is not high-impact (or let the existing approval gate pause it), (d) page state matches expectation from previous step. Otherwise fall back.
3. **Speculative verification by the local side:** execute the candidate action only after cheap state guard; then verify outcome with DOM signature diff and/or screenshot pixel diff (~20–150 ms). If the expected state change did not happen (e.g., click missed, validation error toast appeared, 2048 game over), escalate to cloud VLM with screenshot + history + DOM map.
4. **Cloud deliberate layer (~1.1–1.7 s):** invoke the VLM at task start (plan), after failures/timeouts/unfamiliar pages, for ambiguous visual layout, and before `done`/high-impact steps. Give it both the screenshot and a compact DOM map in the prompt; keep strict JSON validation. This is "local draft → cloud verify/fallback", which captures most of the speculative-decoding win with zero local model cost.
5. **Reverse direction (cloud VLM verifies uncertain local policy)** is also useful selectively: only call the cloud model when local confidence is below threshold or when done=true is proposed (verify completion with fresh screenshot/DOM state). This is speculative only if we're willing to act before cloud confirmation; for high-impact clicks the approval gate remains the final authority.

Expected result: deterministic navigation/form-fill steps drop from ~1.1–1.7 s to ~0.15–0.3 s per action (screenshot+DOM+execute); cloud calls remain for planning/ambiguity. For tasks like 2048 arrow sequences, macro steps can execute locally and cloud uses ~1–2 calls total instead of one per step.

### (e) Caching / semantic memoization

Recommended two-tier cache inside `Brain.decide()` (or in `Agent._run_task` before calling `Brain`):

- **Exact-state cache key:** `(model, goal_normalized, url, page_title, DOM_signature_hash, screenshot_perceptual_hash_or_bytes_hash, history_tail_hash)`.
  - DOM signature: hash of normalized DOM map (element roles/labels/rects/value/state text). More stable than JPEG bytes (screenshot capture timing can vary); can add 64-bit average/perceptual hash of the downscaled screenshot for pixel-level confirmation.
  - Value: validated decision (`actions` or `done`) + timestamp + hit count + last post-action state hash.
  - Safety: never cache `done=true` across different goals; never bypass approval for cached high-impact actions (the approval gate in `agent.py` still runs for every executed action); if a cached action executes and the resulting state hash matches the state where that cached decision was previously tried and failed/looped, delete the entry and call cloud VLM.
- **Semantic/state-action memo:** normalized page signature (origin+path, e.g. `/lab/` or `/lab/2048.html`) + intent ("open 2048", "new game", "compose mail", "send mail") → element-locator template (role/name/id/placeholder), not raw pixel coords. At runtime resolve locator against fresh DOM map to get current center coordinates. This survives layout shifts/window resizing and avoids stale coordinates. Store only after a successful verified attempt.
- **Invalidation/guardrails:** clear cache at task start if goal changes and on any navigation away from page; include attempt count in key to avoid infinite replay; TTL/size cap (e.g., 200 entries in-memory); log cache hits in activity feed for eval. Refuse cache hits on pages whose DOM hash differs beyond tiny threshold or when last action result included "Error"/approval pending.
- **Expected benefit:** DOM extraction ~9 ms + dict lookup <1 ms vs cloud call ~1.1–1.7 s (or 7 s under contention). Even a 30–50% hit rate cuts 5-step tasks by ~3–5 s and API calls by 30–50%; repeated benchmark tasks (2048/Mail/Notes) approach near-zero cloud calls after warm-up. Note 2048's board changes every move, so exact screenshot caching won't hit on successive moves — but semantic macros for "press ArrowLeft/Down/Left/Right" and "new game" will, and exact caching covers pages/forms where state repeats (e.g., reopened compose form, retries, verification snapshots).
- **Semantic cache + privacy:** keys and saved values stay local, no screenshots stored beyond latest temp file; DOM labels sent only if/when cloud fallback is invoked (the current implementation already sends pixels to cloud on every step, so adding DOM text to the fallback prompt is less sensitive than pixels; still mention in privacy notes).

---

## 4. Recommended routing

| Layer | Components | Expected latency | Why |
|---|---|---|---|
| **Reflex** (every observation/action, deterministic UI steps) | CDP DOM/AX map (~9–17 ms) + deterministic element locator / fuzzy label match (stdlib `re`, `difflib`) + precomputed locators/macros + exact/semantic decision cache + state-change detection (DOM hash, screenshot diff ~21 ms) + existing approval gate | **~15–50 ms** (observation + decision), ~150–350 ms including screenshot capture when needed | Zero cloud cost; precise text/coords; avoids OCR/LLM entirely. `tesseract.js` is too slow/noisy; local Qwen too slow. |
| **Deliberate** (task start, ambiguous/unfamiliar pages, failures, verification, `done`) | OpenCode Go cloud VLM with screenshot **+ compact DOM map**; default `opencode-go/deepseek-v4.1-flash-fast`, best alternative `opencode-go/gpt-6-luna` (cheaper, 1.5–1.7 s consistent, accurate in probes); keep strict JSON parser and existing approval flow | **~1.1–1.7 s/step warm** (up to ~4–7 s under host contention); ~0.85 s is `opencode` CLI spawn overhead | Cloud VLM is the only component that reliably handles visual reasoning and unseen pages on this box. `glm-5.3-flash` (2.9–4.3 s) and `hy4-flash` (6 s) were slower; `deepseek-v4.1-flash` non-fast (6.5 s) not faster; `gemini-4-argon` is 13–20× price and not a flash substitute; no Gemini Flash in Go. |
| **Not recommended now** | Local Qwen2.5 1.5B/3B GGUF in any interactive path; llama.cpp Python binding; tesseract.js/easyocr-style OCR for browser pages; local pixel VLM (no weights, no GPU, 2 vCPU) | — | Qwen 1.5B: 4.4 tok/s observed, >40 s timeout on JSON screen-map probe, llama.cpp stalled; 3B slower; text-only. OCR 2.3 s and garbled vs DOM 9 ms. No local vision weights and disk only ~3.5 GB free (not downloading anyway). |

### Suggested implementation order (for follow-up, not done here)
1. Add a `page_map()` helper in `computer.py` (read-only `page.evaluate`) returning title/url/visible interactive elements with role/label/placeholder/value/rect-center plus key state text (score/moves/status/toasts/validation errors); hash it for change detection. Unit-test on 2048, Mail, Notes, external page.
2. Add `reflex.py` (or `Brain` fast path): deterministic intent parser + label matcher + confidence score; return `None` on ambiguity so `Brain.decide()` falls through to cloud.
3. Add exact/semantic decision cache with the safety rules above; pass compact DOM map in the cloud prompt as supplementary grounding; keep screenshot attached.
4. A/B benchmark `deepseek-v4.1-flash-fast` vs `gpt-6-luna` on the existing verified 2048 + Mail (+approval) + Notes flows (20+ decisions each, measure JSON validity, coordinate success, step count, median/p95 latency, cost). Pick one default based on task success first, then latency/cost. Consider avoiding fresh `opencode run` spawn per step (persistent session/server or direct OpenCode Go endpoint if auth/key policy permits) to recover ~0.8 s/step.
5. Keep all cloud decisions behind the existing strict JSON validation + risk approval gate; add cache-hit/escalation logging for evaluation.

### Costs / limitations of this research
- 9 short OpenCode Go calls on existing login; 1 Ollama call + 1 timed-out call; 1 llama.cpp call that stalled (no model left running; `ollama ps` empty); 1 tesseract.js call. No downloads, no new services, no paid plans, services untouched.
- Single-page/single-action cloud probes are feasibility checks, not a full task benchmark; host load was high, so absolute latencies are noisy. Local LLM numbers (especially the stalled direct `llama_cpp` run) reflect this shared 2 vCPU environment and should be re-checked only if a dedicated/unloaded CPU budget is available.
