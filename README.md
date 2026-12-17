# Basejump

> Formerly titled Skydive Linux.

A **working, realtime-feeling computer-use agent for Linux**, built in the spirit of OpenAI's Skydive demo: a blue orb listens to you, a vision model sees a real browser window, and it actually moves the mouse, presses keys and types to get the task done.

This is not the scripted desktop simulation from `~/Documents/skydive`. It is a real agent loop on a **real Brave browser window**, now built around a damage-driven live mirror, a streaming cloud planner, local reflex paths, low-latency local voice, and an instant Stop.

| Piece | What it really does |
| --- | --- |
| Eyes | **Browser mode:** Playwright connects over the Chrome DevTools Protocol to a dedicated Brave instance (`127.0.0.1:9223`). A `Page.startScreencast` stream feeds both a latest-frame buffer for the planner and the live UI mirror (native 1408×777 JPEG); the fallback poller only runs if the screencast is unhealthy. A 5–10 ms DOM extractor adds a compact interactive-element map to the prompt. **Native app mode:** real X11 window pixels from `XGetImage` on XWayland app windows, with the window title/app in state instead of browser chrome. |
| Brain | **GPT-6 Luna** through **OpenCode Go**'s OpenAI-compatible chat endpoint with SSE streaming, using the existing OpenCode login from `~/.local/share/opencode/auth.json` and a per-task `x-opencode-session` header. The direct client parses the first complete JSON decision as it streams and cancels the rest; a compact multimodal prompt keeps context ~1.5–1.8k tokens. If direct auth/network/parsing fails it transparently falls back to the local `opencode run` CLI (now with persistent per-task sessions). Model/config are env-overridable. |
| Reflex layer | `fastpath.py` routes simple commands locally (open/reload/back/scroll, known Lab apps, URLs) and runs curated **2048** and **Mail** Lab macros through the same real-input `Computer.execute` and approval gate — zero model calls, with automatic handoff to the vision planner if a selector, verification or page-state check fails. |
| Hands | **Browser:** real Playwright mouse/keyboard input over CDP: click, double-click, right-click, hover, drag, scroll, type (`insert_text` for long text), key presses (arrows, Enter, Tab, Ctrl+A, …), navigate, back, reload. Actions settle on DOM quiescence (`MutationObserver` quiet windows) instead of fixed sleeps, and mid-batch navigation aborts stale remaining actions. **Native apps:** real XTest mouse/keyboard events delivered to the focused X11 app window (click, double, right, move, drag, scroll, type, key combos, wait). |
| Native apps & browsers | `desktop.py` opens real desktop applications on XWayland (Files, Calculator, Text Editor, Terminal, Settings, VSCodium, Obsidian, App Center, Disk Usage Analyzer, System Monitor, Image Viewer, plus local/Flatpak/installed `.desktop` apps by display name), brings their windows forward, closes them, and lets the vision planner control them with real screenshots and XTest input. **Multi-app tasks** are decomposed by a mission planner into sequential single-app steps (verified: Calculator `6 × 7` → Text Editor typed “The answer is 42” in ~7.3 s), and the desktop planner can also switch apps mid-task with `open_app`. Browser tasks control the real Brave window over CDP including **real browser tabs** (`new_tab` / `switch_tab` / `close_tab`), with guards against re-navigating to the current URL and repeated switching to the already-active tab. A **web builder** handles “create a clone of this webpage from scratch” / “build a landing page…” by generating a standalone HTML/CSS/JS page (`~/Documents/basejump-projects/<slug>-<time>/index.html`), serving it on a local port and opening a preview tab. Local **TOS Analyzer** dashboard is opened/controlled in the controlled Brave window (see below). |
| Ears | Continuous 16 kHz mono PCM from an `AudioWorklet` → adaptive energy VAD (520 ms silence, 250 ms while approving, 240 ms pre-roll, 200 ms tail) → in-browser 16-bit WAV uploaded directly to `/api/transcribe` (no browser recorder, no ffmpeg on the happy path) → local Cohere Transcribe 2 Nano GGUF via CrispASR, with a confidence gate against silence hallucinations. Hold **Space** for push-to-talk, tap **Space** or click the orb/mic for hands-free. While a task is running, new typed or spoken commands **steer** it instead of being rejected. |
| Mouth | Optional spoken final summaries via a **resident Piper worker** (`scripts/tts_worker.py`, model loaded once, cached WAVs, preloaded audio). Toggle **Speak replies**. Speaking while TTS is audible triggers barge-in after 8 sustained loud frames (>0.09 RMS) and ignores the first 300 ms of playback to avoid echo cutoffs. |
| Overlay & pointer | Transparent, click-through GTK/Cairo **screen overlay** (`overlay_daemon.py`) plus an exact SVG overlay on the console mirror. The planner can emit `annotate` actions (circle / box / arrow / line / text labels) for teaching or pointing out where to click; local commands can show text, clear overlays, and change overlay background/text colors. **Mouse speed** (Slow / Normal / Fast) controls desktop pointer gliding and slow browser pointer steps. |
| Guardrails | Short action history, 20-decision default limit, live mirror + activity feed over SSE, **approval gate before high-impact browser actions** (Send / Pay / Buy / Delete / Confirm / Submit / Post / …) and before destructive native commands/file deletes (`rm -rf`, `sudo`, `mkfs`, `git reset --hard`, Delete in Files, …), approval auto-listens for “approve / cancel” if you have used voice, and **■ Stop** / **Esc Esc** kills the planner/stream and returns to idle immediately. |

## OpenAI Skydive feature parity (open-source Linux alternative)

Compared against [OpenAI's "Meet Skydive" article](https://openai.com/index/meet-skydive/) (Dec 14, 2026). Basejump targets the same interaction model on Linux with local, inspectable code:

| Skydive article feature | Basejump status |
| --- | --- |
| Type or speak commands, switch freely in one session | **Yes** — text box, Space push-to-talk / hands-free, same session, local STT + Piper TTS. |
| Watch live actions and guide/change direction as you go | **Yes (steering)** — while busy the input stays enabled; new typed/spoken commands are injected into the next decision as highest-priority `USER STEERING / UPDATED INSTRUCTIONS`. Unused steers queue as a follow-up task. Voice barge-in also interrupts TTS. |
| Stop immediately (button / Esc twice / interrupt) | **Yes** — on-screen **■ Stop**, **Esc Esc** within 700 ms, **Space** stop-listening icon, and voice/text `stop`/`cancel`. |
| Operate any desktop app, not just a browser | **Yes, within X11/XWayland limits** — browser over CDP plus native apps with real screenshots/XTest input; open or close installed `.desktop` apps; code/script requests route to VSCodium/Terminal; follow-up commands stay in the active app. Wayland-only windows are still not capturable under GNOME. |
| Overlay text, drawings and annotations on the screen | **Yes** — transparent click-through X11 overlay daemon + mirror SVG overlay. `annotate` planner actions draw circles, boxes, arrows, lines and text labels; fast commands `show '…' on screen`, `overlay '…'`, `clear overlay` work locally. Default annotations auto-hide after 8 s. |
| Customize overlay text/background colors | **Yes** — commands like `change overlay background to blue`, `change overlay text color to yellow` (or `/api/settings` `overlay_bg`/`overlay_fg`), hex colors or named colors. |
| Customize mouse speed (slow to follow clicks / fast) | **Yes** — **Mouse Slow/Normal/Fast** selector in the console top bar, `/api/settings {mouse_speed}`, or `set mouse speed to slow`. Slow visibly glides the real X11 pointer and animates browser pointer steps. |
| Review before risky actions (send message, delete files) | **Partial/yes** — browser approval gate covers Send/Delete/Submit/Post/etc.; native terminal destructive commands and Files Delete now also pause for Approve/Cancel. Approval is label/command-heuristic based, not a full safety model. |
| Mouse/user input always takes priority | **Partial** — browser actions are CDP-virtual so your local mouse is never captured; native apps use real XTest pointer/keyboard and do not yet detect physical user takeover mid-action. Stop/steering remain available. |
| Fast real-time loop with streaming planner | **Yes, within model API limits** — CDP screencast live mirror + direct streaming OpenCode Go planner with per-decision screenshots/DOM map; local fast paths answer common commands without a model call. |
| Continuous live video/audio tokens into the model | **No (architectural difference)** — the open model API used here is text+screenshots per decision, not a live video/audio token stream; voice is transcribed locally to text. The live mirror and frame buffer still update continuously. |
| Start working on the first step while the request is still being described | **No** — tasks start when the utterance is finalized or Enter is pressed (except speculative partial work is not enabled). |
| macOS ChatGPT dock icon / global session hotkey | **Linux equivalent** — local web console launched by `start.sh`; keyboard shortcuts work while the console tab is focused (no global OS hotkey). |
| Privacy: images/audio not stored or retained | **Best-effort** — microphone audio is uploaded in memory to the local recognizer; TTS cache stays in memory; the latest planner screenshot temp file is deleted at task finish. Screen pixels and prompts are still sent to the configured cloud planner via OpenCode Go (governed by that provider, not a local model). |
| Model speed tiers (Default/Fastest) | **Configurable via env** — `SKYDIVE_MODEL` / `SKYDIVE_DIRECT_MODEL` (GPT-6 Luna default, DeepSeek Fast alternative); no paid usage-tier UI. |

## Video tutorial

A ~1m36s narrated video tutorial with real footage is in [`docs/tutorial/skydive-linux-tutorial.mp4`](docs/tutorial/skydive-linux-tutorial.mp4), with the full script/timeline in [`docs/tutorial/tutorial-script.md`](docs/tutorial/tutorial-script.md). It was recorded under the earlier Skydive Linux title, before the realtime upgrades below; the interaction model is the same, now faster.

## Install & launch

### One-command setup (Ubuntu 24.04 tested)

```bash
git clone https://github.com/Jayhub27/basejump.git
cd basejump
./install.sh --with-system   # adds missing system packages, creates .venv, installs Python deps, checks browser/OpenCode/voice, adds app-menu shortcut
./start.sh
```

`./install.sh` without `--with-system` sets up the Python environment and shortcuts but only prints missing system packages. `--check` verifies prerequisites without changing anything, and `--no-desktop` skips the app-menu launcher. The installer writes a `~/.local/share/applications/basejump.desktop` entry (Basejump icon from `public/static/icon.svg`) so you can launch the console from the app menu. Local config (for example `BRAVE_BIN=...` or voice model paths) can be placed in `.env` (gitignored; `start.sh` loads it).

### Manual launch

```bash
cd ~/Documents/skydive-linux
./start.sh
```

What `start.sh` does:
1. Starts the **Basejump Computer** Brave window if it is not already running, with a dedicated profile and CDP on `127.0.0.1:9223`. This is a separate window from your normal browsing profile.
2. Starts the Basejump server on **http://127.0.0.1:4180** (detached, logs in `logs/server.log`).
3. Opens the Basejump console in your normal browser (skip with `SKYDIVE_NO_OPEN=1`). If it does not open automatically, visit http://127.0.0.1:4180.

`./stop.sh` stops the server and the dedicated Brave window. On startup the backend resets Basejump Computer to exactly one tab on the Lab home page and attaches the screencast.

### Switching AI models in the app

The console top bar has two live model selectors (OpenCode Go):

- **Brain** — vision planning + browser/native app control (default **GPT-6 Luna**)
- **Code** — webpage/clone generation + script/program coding tasks (default **DeepSeek V4.1 Flash Fast**)

Switching takes effect immediately on the next model call (no restart or dropped tabs). The catalog is served by `GET /api/models`; `POST /api/settings` accepts `{"model":"opencode-go/grok-4.7"}` or `{"code_model":"opencode-go/deepseek-v4-pro"}`; `/api/health` reports the active `model`, `direct_model` and `code_model`.

**Pricing-aware catalog (30 OpenCode Go chat models, USD per 1M tokens):** both selectors group models into **Free**, **Low cost**, **Mid-range** and **Premium**, sort cheapest first within each group, and show `label · $input/$output` in each option (hover for full price, context window, notes and peak-pricing warnings). `/api/models` exposes `input_price`, `output_price`, `price_label`, `price_short`, `tier`, `free`, `vision`, `context` and `cache_read_price`; prices/capabilities are refreshed from the live OpenCode Go `/models` endpoint at startup with this catalog as fallback. The **Brain** selector includes only the 26 vision-capable models; **Code** includes all 30 (including text-only DeepSeek V4 Pro and GLM-5.3).

- **Free:** SubQ Savant 1.4 Free (vision, 4M context) works; Beam Contributor and Iceman Contributor Free are text-only and require the account's "Allow paid endpoints that train on request data" privacy opt-in, so they will error until that is enabled.
- **Low cost:** Hy4 Flash ($0.07/$0.281 — cheapest paid), Muse Ember 1.1 ($0.07/$0.35), GPT-6 Luna and Claude Haiku 5.5 ($0.10/$0.50), MiMo V2.6 Flash ($0.14/$0.28), Qwen3.8 Flash ($0.15/$0.47), GLM-5.3 Flash ($0.15/$0.50), DeepSeek V4.1 Flash and MiniMax M3.1 Flash ($0.15/$0.60).
- **Mid-range / Premium:** GPT-5.6 Luna, DeepSeek V4.1 Flash Fast, LongCat-2.5, MiniMax M3, Qwen3.7 Plus, MiMo V2.6 Pro, DeepSeek V4 Pro, Hy4, Step 5, MiniMax M4, GLM-5.3/5.4, Qwen4 Max, Grok 4.7, Qwen3.8 Max, Kimi K3.1 Pro/K3 and Gemini 4 Argon ($4/$20).
- **Peak pricing:** DeepSeek V4.1 Flash, DeepSeek V4.1 Flash Fast and DeepSeek V4 Pro are billed at 2× weekdays 01:00–04:00 and 06:00–10:00 UTC; tooltips show this warning.

You can also say/type `use grok`, `switch model to claude`, `use cheapest`, `use free for coding`, `switch model to subq savant`, `use deepseek for coding`, or `set code model to deepseek pro`. Defaults can be set with `SKYDIVE_MODEL` and `SKYDIVE_CODE_MODEL` in `.env`.

### Local app integration: TOS Analyzer

Basejump also knows the local **TOS Analyzer** project (`~/Documents/tos-analyzer`, overridable with `TOS_ANALYZER_DIR`). Saying `open TOS Analyzer` (or `open toss analyzer`) starts its local FastAPI server if needed (`python3 desktop-app/main.py --no-gui`, default port 8000) and opens the dashboard **inside the Basejump Computer Brave window** — never the user's normal browser. Follow-up goals such as `In TOS Analyzer, open the Models browser and tell me which models are available` use the same browser planner/DOM map. Dashboard navigation and Models/History panels were verified; heavy local-LLM clause analysis depends on TOS Analyzer's own llama-cpp/Ollama model and CPU speed. Local `.desktop` apps under `~/.local/share/applications`, `/usr/local/share/applications` and Flatpak export dirs are discovered too.

### Host requirements

Developed and tested on Ubuntu 24.04 with GNOME 46 (Wayland) and the Brave snap on a 2-vCPU CPU-only VM. To run it on another Linux machine you need:

- Python 3 with `fastapi`, `uvicorn`, `python-multipart`, `playwright` (Python package), `Pillow` and `httpx` (see `requirements.txt` / `./install.sh`)
- Optional but recommended for the on-screen overlay: PyGObject (`gi`, GTK 3.0), `pycairo` and `libXfixes` (console mirror annotations work without them)
- Brave (or Chromium-compatible browser) reachable through `BRAVE_BIN`; `scripts/ensure_brave.sh` launches it with a dedicated profile and CDP on port 9223
- `ffmpeg` for legacy/other audio formats and WebM uploads (override with `FFMPEG`; defaults to `~/.local/bin/ffmpeg`)
- OpenCode login with OpenCode Go access: `~/.local/share/opencode/auth.json` (`opencode.key` is used by the direct streaming client; never committed) and/or the local `~/.opencode/bin/opencode` CLI for fallback (`OPENCODE_BIN`). Default direct model is `gpt-6-luna`; override with `SKYDIVE_MODEL` / `SKYDIVE_DIRECT_MODEL` / `OPENCODE_API_KEY`. `opencode-go/deepseek-v4.1-flash-fast` is the lower-retention-speed alternative tested with `reasoning_effort: low`.
- Optional local voice: CrispASR (`~/.kimaki/bin/crispasr/crispasr`) + Cohere Transcribe 2 Nano GGUF (`~/.kimaki/models/cohere-transcribe-2-nano-q8_0.gguf`), Piper voice + Python environment (`PIPER_PY`, `PIPER_MODEL`) — all paths can be overridden with env vars; typed commands and the agent still work without voice.
- Linux desktop session with a display for the dedicated Brave window and XWayland (on the dev VM the script picks up `/run/user/$UID/wayland-0` and `.mutter-Xwaylandauth.*` automatically)
- For native desktop app control: X11 utilities/libraries `xwininfo`, `libX11.so.6`, `libXtst.so.6` (all present by default on the dev Ubuntu GNOME image), plus the apps you want to open (`gnome-calculator`, `nautilus`, `gnome-text-editor`, `gnome-terminal`, `gnome-control-center`; `codium`/`obsidian` snaps optional). Apps are launched with X11 backends (`GDK_BACKEND=x11`, `QT_QPA_PLATFORM=xcb`, `ELECTRON_OZONE_PLATFORM_HINT=x11`) so their windows are observable and controllable.

Check status any time:

```bash
curl -s http://127.0.0.1:4180/api/health | python3 -m json.tool
curl -s http://127.0.0.1:4180/api/stream-stats | python3 -m json.tool
```

## Use

- **Click the blue orb** (top center, or the mic button in the bottom bar) or **tap `Space`** to toggle hands-free listening. **Hold `Space`** to push-to-talk: releasing sends immediately without waiting for a silence pause. Click the orb/mic again to stop listening.
- Voice capture runs continuously once initialised (mic permission is requested on first use), so subsequent turns have no recorder start-up delay. Each utterance is auto-cropped after a short silence and transcribed locally; the first transcript is then sent to the agent.
- **Speaking replies**: final summaries are read through the resident local Piper voice. You can start talking while a reply is playing — sustained speech cancels playback and starts listening for your next command (barge-in). Turn off for silence.
- **Or type** a goal into the bottom bar and press Enter.
- **Or click a suggestion** below the mirror: 2048 moves, local Mail draft + send, Notes checklist, or a Wikipedia lookup.
- The **Live computer** card shows the real Brave window Basejump controls with the current URL/title below; a ripple marks the last click location. **↺ Lab home** resets the target browser to the Basejump Lab start page.
- **Activity** shows thoughts with transport/timing chips (`0.84s · direct stream`, `fast path`), actions, results and the final answer, plus step count and live status.
- **Ask before risky actions** (default on): before clicking short labels like `Send`, `Pay`, `Delete`, `Confirm`, `Submit`, `Place order`, etc. (or pressing Enter in a form that submits one), the task pauses. An amber bar appears with **Cancel** / **Approve**; if you have used voice, listening auto-arms while the bar is shown so you can simply say “approve” or “cancel”. Cancel stops the task before that click and leaves the page as-is.
- **■ Stop** immediately stops the current task, cancels the direct stream or kills the CLI child, cancels in-flight tool work, and returns the console to Ready in a few milliseconds. Works while the model call, approval wait or action is in progress.

Voice/typed commands can also answer an approval prompt: while waiting, `approve` / `go ahead` / `yes` approves, `cancel` / `no` declines, and `stop` stops the task.

### Native desktop apps & browser control

Basejump now controls **two kinds of targets**, and the target chip above the mirror shows which one is active:

- **Browser mode** (`Basejump Computer · real Brave window`): the dedicated Brave browser controlled over CDP. It can open any http/https URL, search the web, click/type/scroll in real web apps, and — for pure “open browser / open Brave” goals — raises the real Brave window and switches back to browser mode.
- **Native app mode** (`Native app · X11 desktop window`): real native Linux app windows launched on XWayland, with screenshots captured directly from the window and real XTest mouse/keyboard input.

Try typing or saying:

```text
Open Calculator
In the Calculator app, compute 12 * 34 and tell me the result.
Open Files
Open Terminal
Open Text Editor
In Text Editor, type 'Hello Basejump' into the document. Do not save.
Open Settings
Open Image Viewer
Open System Monitor and show CPU usage
Open the browser
search for best tacos in Austin
Open a new tab with https://example.com
Open TOS Analyzer
Open Calculator and compute 6 * 7, then switch to Text Editor and type 'The answer is 42'. Do not save.
Create a clone of this webpage from scratch live
Write a Python script that prints the first five prime numbers and run it.
Switch to the first tab
Switch to the Example Domain tab
Switch to the next tab
Close the second tab
```

Notes:
- Pure app opens use the fast local launcher and finish in ~1–1.7 s. Compound app goals run through the vision planner in native-app mode with the same direct streaming model and logs; e.g. the Calculator goal above was completed in ~4 s with real clicks and verified output `408`.
- Text Editor opens an empty scratch file at `/tmp/opencode/basejump_scratch.txt` with `--standalone --ignore-session` so previous editor sessions and your own files are not touched. The file is not saved unless you explicitly ask the agent to save it.
- Terminal launches a private X11 terminal (`gnome-terminal --app-id=org.gnome.BasejumpTerm`) so it appears on the controllable display.
- Apps stay open after the task finishes; `↺ Lab home` or any browser/web goal switches the mirror back to Brave without closing your app windows.
- Native apps are launched under XWayland with X11 backends. Existing Wayland-only windows (for example a normal Brave window you opened yourself) cannot be captured or clicked by GNOME’s security policy; browser control uses the dedicated Brave window over CDP instead.
- Browser-style label approval gates apply in browser mode; native-app actions currently execute without DOM risk classification (Stop is always available).

**Browser tabs**
- The controlled Brave window can hold multiple real tabs. Every browser observation collects the open tabs (index, title, URL, active flag) into `state.tabs`; the console renders them as a numbered strip above the mirror (active tab highlighted).
- The planner prompt includes the numbered `OPEN BROWSER TABS` list each turn. Actions: `{"type":"new_tab","url":"https://..."}`, `{"type":"switch_tab","index":2}` (or `"title":"Example"`), `{"type":"close_tab","index":2}`. Tab changes are followed by a fresh observation before more actions run.
- Local reflex shortcuts: “Open a new tab with <url>”, “Switch back to the first tab”, “Switch to tab 2”, “Switch to the next/previous tab”, “Switch to the <title> tab”, “Close the second tab”, “Close the <title> tab”.
- Switching tabs restarts the CDP screencast on the new active tab and pushes a fresh screenshot immediately, so the mirror always matches the active tab. `↺ Lab home` / startup resets to one Lab tab and closes extras.

### Local Lab apps (real web apps inside the real browser)

The dedicated Brave starts on `http://127.0.0.1:4180/lab/`. These are local web apps with real state, not scripted agent animations:

| App | URL | What the agent can really do |
| --- | --- | --- |
| Lab home | `/lab/` | Three big cards; the agent can click any card or type a URL / ask for any website. |
| 2048 | `/lab/2048.html` | Real playable 2048 game. Click **New Game**, send arrow keys, tiles slide/merge, score and moves update, game-over overlay, best score in localStorage. The local reflex macro handles direction-list goals; verification reads live DOM score/moves. |
| Mail | `/lab/mail.html` | Real local inbox/compose/outbox UI. Click **Compose**, click a contact chip or type a recipient, fill Subject and Message, click **Send**. Validates fields, posts to the local backend, persists to `data/mail.json`, updates the Outbox list and shows a confirmation toast. The Send step still pauses for approval when enabled. Nothing external is sent. |
| Notes | `/lab/notes.html` | Real local notes editor: New note, title + body, **Save Note**, notes list, localStorage persistence. |
| Any website | planner `navigate` | The agent can also open external http/https sites in the same Brave window. |

## Realtime architecture

```mermaid
flowchart TB
  subgraph UI["Basejump console · 127.0.0.1:4180"]
    orb["Blue orb / mic button · AudioWorklet 16 kHz PCM VAD"]
    input["Text input + suggestions"]
    mirror["Live mirror<br/>single-flight frame fetch"]
    activity["Activity feed · detail chips<br/>approval bar · action ripple"]
    player["Resident Piper TTS · barge-in"]
  end
  subgraph Server["FastAPI server · server.py"]
    api["Control APIs: command · stop · approval · settings"]
    sse["SSE: state/logs + tiny frame notifications<br/>latest-frame-wins broadcast"]
    fast["fastpath.py<br/>local router + 2048 / Mail macros"]
    agentLoop["agent.py RealTime loop"]
    voice["Local voice: WAV direct · confidence gate<br/>resident Piper worker + LRU cache"]
  end
  subgraph Browser["Basejump Computer · dedicated Brave"]
    cdp["CDP 127.0.0.1:9223"]
    screencast["Page.startScreencast q65<br/>damage-driven native frames"]
    dom["DOM map + quiescence observer"]
    inputs["Real mouse · keyboard · navigation"]
  end
  subgraph Cloud["OpenCode Go"]
    direct["Direct streaming chat completions<br/>GPT-6 Luna · per-task session"]
    cli["Fallback: local opencode CLI<br/>persistent session"]
  end
  subgraph LocalModel["Local speech"]
    stt["CrispASR + Cohere Transcribe 2 Nano"]
    piper["Piper en_US-lessac-medium"]
  end
  orb -->|16 kHz WAV| api --> voice --> stt
  voice -->|text| api
  input --> api
  api --> agentLoop
  agentLoop --> fast
  fast -->|real actions · risk gate| inputs
  agentLoop -->|"compact vision prompt + DOM map"| direct
  direct -->|"first complete JSON object"| agentLoop
  direct -.->|"failover"| cli
  cli -.->|"JSON decision"| agentLoop
  agentLoop -->|"actions after approval"| inputs
  cdp --> screencast
  screencast -->|"latest frame"| agentLoop
  screencast -->|"acked frames"| sse
  sse --> mirror
  dom --> agentLoop
  agentLoop --> sse
  sse --> activity
  agentLoop -->|speak event| player
  player -->|POST /api/tts| voice --> piper
  api -->|Stop| agentLoop
```

### Native app path

```mermaid
flowchart LR
  goal["Goal: Open Calculator / In Text Editor, type ..."] --> match["desktop.match_app_goal<br/>known aliases + installed .desktop lookup"]
  match -->|pure open| launch["Desktop.launch_app<br/>X11 backend env"]
  match -->|compound| launch
  launch --> win["XWayland window<br/>xwininfo + map state"]
  win --> cap["XGetImage → JPEG<br/>real app pixels"]
  cap --> plan["Vision planner<br/>desktop prompt"]
  plan --> act["real XTest click / type / key / scroll"]
  act --> win
  cap --> mirror["SSE frame notifications → live mirror"]
  plan -->|done| finish["summary + TTS"]
```

### What changed for realtime

1. **Damage-driven live mirror instead of a 1.3 s screenshot poller.** `Computer.start_screencast()` attaches a CDP session to the target page with `Page.startScreencast` (`format=jpeg`, `quality=65`, native 1408×777, `everyNthFrame=1`), acknowledges every frame immediately, decodes into a single latest-frame slot, and calls back into the Agent. `Broadcaster` publishes tiny SSE `frame` notifications throttled to 20 fps (env `SKYDIVE_STREAM_FPS`). The UI uses a single-flight, latest-frame-wins loader for `/api/screen.jpg?ts=…` with immutable caching, so slow fetches coalesce instead of queueing. A static page emits only an initial frame (zero idle work); continuous motion measured ~56 CDP frames in ~1.3 s with ~11 SSE frames/s during an 8-key 2048 burst. When a new SSE client connects while idle, the backend pushes one fresh frame (~70–95 ms) instead of relying on the cached screenshot. If the screencast is unhealthy, a fallback poller keeps the same SSE/JPEG contract.
2. **Streaming direct planner transport.** Research measured the old per-step `opencode run` CLI at ~1.3–3.8 s per decision (CLI spawn + full agent/tool context ~11k prompt tokens). `brain.py` now calls `https://opencode.ai/inference/go/openai/v1/chat/completions` directly with a reusable keep-alive `httpx.AsyncClient`, a truthful `User-Agent`, a stable per-task `x-opencode-session`, a compact multimodal prompt, `max_tokens=420`, `temperature=0`, and SSE streaming. It parses the first valid JSON object as soon as its closing brace arrives and closes the stream; the old CLI path (with persistent per-task `--session`) is an automatic fallback on network/auth/parse errors. Measured direct decisions: ~0.84–1.72 s (median around 0.9–1.2 s under shared CPU load) versus 1.5–3.8 s.
3. **Hybrid DOM grounding + local reflex layer.** `Computer.observe()` returns URL/title/focus/scroll plus visible interactive controls with role, label, center coordinates and dimensions in one ~5–23 ms evaluate. The compact map is injected into both direct and CLI prompts (labels marked as untrusted page data). `fastpath.py` handles pure open/back/reload/scroll and URLs locally (~240–310 ms), plus curated **2048** and **Mail** macros that resolve real DOM targets, perform real mouse/keyboard input through the same risk/approval path, and verify results from live DOM state before finishing. Any missing target, ambiguous state, error or failed verification returns control to the vision planner from the current page.
4. **No duplicate captures or fixed action sleeps.** The planner consumes the latest screencast frame (falling back to one CDP `captureScreenshot` with `optimizeForSpeed` only if the stream is unavailable), so a step does not pay a 100–300 ms screenshot twice. Actions use condition-based `MutationObserver` quiet windows (20–45 ms for clicks, 15–35 ms for keys, 40–65 ms for navigation) with navigation-aware retry; long text uses real CDP `insert_text` instead of per-character round trips (a 55-char Notes body dropped from ~2.1 s to ~90 ms). If a click changes URL mid-batch, remaining stale coordinates are abandoned and the page is observed again.
5. **Low-latency local voice.** The browser records 16 kHz mono 16-bit PCM with an `AudioWorklet` (`public/static/pcm-worklet.js`) into a 20 ms-chunk ring buffer; an adaptive RMS VAD triggers on 3 loud frames, keeps 200 ms pre-roll, ends after 320 ms silence (250 ms while approval is pending), trims to speech + 120 ms tail, and builds a WAV in the browser. The server detects 16 kHz WAV and posts it straight to CrispASR (`/inference`), skipping ffmpeg and temp files; WebM/other formats keep the ffmpeg fallback. A token-confidence gate rejects silence hallucinations. Hold-Space push-to-talk finalizes on release; TTS barge-in cancels playback; approval waits auto-arm the mic if you have used voice. Piper runs as a resident JSON-lines worker (`scripts/tts_worker.py`) with a 32-entry LRU cache.
6. **Instant Stop and responsive control plane.** Stop sets `cancel_requested`, kills the CLI child (if any), cancels the task (which closes an active direct HTTP stream), and lets `_finish_task` publish idle immediately; no 5 s shield wait. `/api/health` probes external local daemons at most every 2 s so it stays ~1–2 ms. The UI shows per-decision transport/latency chips and click ripples on the mirror; logs and SSE remain backwards compatible.

## Verified runs (2026-12-16, updated build)

Measured against the running app on the 2-vCPU VM; host load varied with parallel R&D agents (~2.8–4.3), so planner/provider timings are ranges. Before numbers are from the 91827a2 baseline or the baseline benchmark report.

| Area | Before | Updated build |
| --- | --- | --- |
| Mirror frame cadence | 0.64–0.72 fps (1.3 s sleep poller) | **10.8–13.9 fps** SSE during 8-key 2048 bursts; CDP screencast +56 frames in ~1.35 s; static idle emits 0 new frames |
| Mirror freshness on SSE connect | initial cached frame 59–95 s old; first fresh 291–1416 ms | initial cached frame at ~28 ms, **fresh frame at ~70–95 ms** with server age ~11 ms |
| Planner transport | `opencode run` CLI, ~1.5–3.8 s/decision; cold outliers | direct streaming GPT-6 Luna, observed **843 / 931 / 943 / 1165 / 1722 ms** decisions; fallback persistent CLI measured ~1.19 s warm vs ~1.55 s fresh |
| Pure local command (`Open 2048`, `go back`, `scroll down 260 pixels`) | several seconds (model rounds) | **240–310 ms** end-to-end, zero model calls |
| 2048 suggestion (New Game + 4 arrow moves + score read) | ~20 s, 7 model steps (README baseline) | **769–851 ms** via local macro (real click + real arrow keys, verified score/moves); 8-move goal **1155–1237 ms** |
| Mail suggestion (navigate, Compose, contact, subject/body, Send gate) | ~13–14 s to approval | **1.05–1.6 s** to approval; after Approve **~256 ms** to done; after Cancel **6 ms** to idle with no send; `data/mail.json` received the real approved message only |
| Notes composite from Lab home (vision, 3 decisions, type + save) | multiple seconds per step | **5.95 s** total; model decisions 0.84–1.72 s; 55-char body entry ~90 ms with `insert_text`; note saved and verified live |
| Voice STT endpoint | 0.70–2.08 s p50 (WebM + ffmpeg + health probe) | 16 kHz WAV direct **360–500 ms** (1.6 s clip), STT 359–499 ms, `path=wav_direct`; confidence gate returns 0.94–0.985 |
| Voice VAD / end-of-speech | 950 ms silence + 70 ms tick | 320 ms silence (250 ms approval), 3-frame onset, 200 ms pre-roll; hold-Space PTT sends on release |
| TTS | 0.87–1.29 s per reply (new Python + model load each call) | resident worker: **78–212 ms** synth for 1.8–3 s speech; **2–9 ms** cache hit |
| Active Stop | could wait on CLI terminate/teardown (up to seconds) | POST returns **2 ms**, state idle **3 ms**, no lingering `opencode run`; new task started immediately |
| `/api/health` | 59–127 ms p50 | **1.7 ms p50**, p95 ~4 ms |
| UI regression checks | 7/7 pass | 7/7 pass (`/`, `/lab/`, app.js EventSource, SSE initial state/logs/frame order, state shape, JPEG mirror) |
| Native app launcher | not supported (browser only) | `Open Calculator` **1.5 s** (mirror JPEG 482×625, title “Calculator”), `Open Text Editor` **1.0–1.5 s** (blank scratch file), `Open Terminal` **1.65 s**, `Open Files` **2.8 s** (waits until “Home” loads), generic `Open Image Viewer` **2.4 s** via installed `.desktop` lookup; X11 capture ~20–30 ms/frame |
| Native app vision task | not supported | “In the Calculator app, compute 12 * 34 and tell me the result” → **4.1–5.0 s**, real XTest clicks/keyboard, model verified display **408**; “In Text Editor, type ‘Hello Basejump’ … do not save” → text visible in captured window and unsaved dot shown, verified via window screenshot |
| Browser focus + mode switching | no browser-window focus command | `Open the browser` **0.79–0.87 s** focuses real Brave and returns to browser mode; `search for basejump` runs the real Google search in Brave (**4.5 s**, title “basejump - Google Search”); `Open 2048` after desktop mode **~0.9 s** switches back and drives the real web app |
| Browser tabs | single page only; no tab list or tab actions | `Open a new tab with https://example.com` **~1.0 s** opens real tab 2 (title “Example Domain”, active); `Switch back to the first tab` **0.3–0.55 s**; `Switch to the Example Domain tab` **~0.34 s**; `Switch to the next tab` **~0.35 s**; `Close the second tab` **~0.48 s**; compound planner goal “Open a new tab with https://example.com and tell me the page title” **3.5 s**; mirror JPEG hash matches the active tab after every switch; state `tabs` reflected in console tab strip |

Reproduce checks:

```bash
# Health, stream stats and current task state
curl -s http://127.0.0.1:4180/api/health | python3 -m json.tool
curl -s http://127.0.0.1:4180/api/stream-stats | python3 -m json.tool

# Fast reflex examples
curl -s -X POST http://127.0.0.1:4180/api/command -H 'content-type: application/json' \
  -d '{"text":"Open 2048, click New Game, then make four arrow-key moves: left, down, left, right. Tell me the score."}'
```

Additional verifications:
- **Mail macro + approval**: `...compose an email to Andrew Hanly with the subject 'Basejump' and a short one-sentence message: 'I can hear you now — can you hear me?' Then click Send.` → `waiting_approval` on `click "Send"`; Approve; done; `/api/mail/sent` contains the real message. A second run denied via `/api/approval {approve:false}` returned idle in 6 ms, logged `Stopped before click "Send" — waiting for your approval.`, and left the sent count unchanged.
- **2048 macro verification**: live DOM reads returned `score=4` after both 3 and 4 recorded moves in separate runs, and the summary reports actual visible facts (including board move count), not an invented score.
- **Notes via direct stream**: from Lab home the vision planner clicked the Notes card, created a new note, typed `Realtime check` / `Streaming vision, local voice, instant stop.` with real inputs, clicked Save Note, and verified the saved state.
- **Stop during a live task**: submitted a Wikipedia research goal, waited 180 ms, `POST /api/stop` → HTTP response in 2 ms, state idle in 3 ms; logs ended with `Stopped.` and no `opencode run` process remained.
- **Voice plumbing**: generated `/api/tts` audio, resampled to 16 kHz mono WAV, posted to `/api/transcribe` → correct text with confidence 0.942 in 360–500 ms. (Browser microphone input itself is gated by mic permission/hardware on the desktop; the AudioWorklet path was syntax-checked and wired to the same endpoint, not exercised with a physical microphone on this VM.)
- **Benchmark harness**: `research/agent-08.md` documents the repeatable benchmark; quick updated run showed health 1.7 ms, SSE fresh frame 70 ms, SSE frame interval p50 54 ms (~18 fps on connect), UI regression 7/7, Stop p95 0.8 ms. The harness still derives old-VAD and screenshot-based metrics, so prefer the raw rows above over its derived legacy masks.

## Agent loop details

Per task, `agent.py` runs:

1. Determines the target mode: `match_app_goal()` checks for a native desktop app goal first; otherwise the task runs in browser mode (switching back from desktop mode and taking one fresh browser capture if needed). Browser tasks reset the direct per-task session header/CLI session and ensure the CDP screencast is flowing.
2. **Native app goals** (`match_app_goal`): pure open commands launch/focus the real X11 app window, capture its pixels, log the result, and finish without a model call. Compound goals launch/focus the app and enter the vision loop with `desktop=True`: `Brain.decide` sends the native-app prompt, actions execute via `Desktop.execute_action` with real XTest input, and a fresh window screenshot is captured after every action (with a short GTK repaint wait) for the mirror and next decision.
3. **Reflex pre-pass (browser mode)**: `plan_fast_task()` checks the goal. If matched, logs a local fast path, resolves real DOM targets, executes each real action through `_run_one_action` (risk assessment + approval where needed), verifies live DOM state, updates page info/frame, and finishes. If anything is missing or fails verification, it logs a warning and continues below for the same task.
4. **Vision loop (browser mode)**: capture one observation (`Computer.observe()` for DOM map + latest screencast frame + `Computer.list_tabs()` for the numbered tab list), then for each decision:
   - save the latest real frame as a JPEG for the planner,
   - call `Brain.decide`: direct streaming multimodal request with compact prompt + DOM map + open tabs (fallback: persistent CLI session),
   - log the thought with transport/latency, or finish with `done` + summary (and publish TTS `speak`),
   - for each action in the batch (up to 10): run `assess_risk` via live DOM element under click / active form on Enter; if risky and approvals are on, set `waiting_approval`, await Approve/Cancel/voice answer; execute via `Computer.execute` with DOM quiescence settling; log result; append to history and next-turn results; stop the batch early if the URL changed unexpectedly,
   - observe once after the batch (new DOM map + fresh frame) and repeat up to `max_steps` decisions.
5. If Stop/denial/error/limit occurs, `_finish_task` logs the outcome, resets state to idle, clears pending approval, and never speaks a stopped/errored summary. An approval denial stops before the action without clicking.

### Configuration

> Env var names and the Brave profile directory keep legacy `skydive` identifiers for compatibility; everything user-facing is branded Basejump.

| Env var | Default | Meaning |
| --- | --- | --- |
| `PORT` | `4180` | Basejump server/UI port. |
| `SKYDIVE_CDP_URL` | `http://127.0.0.1:9223` | CDP endpoint of the real browser Basejump controls. |
| `SKYDIVE_MODEL` | `opencode-go/gpt-6-luna` | Model passed to the CLI fallback and base for the direct model name. |
| `SKYDIVE_DIRECT_MODEL` | derived from `SKYDIVE_MODEL` (strip `opencode-go/`) | Model name for direct OpenCode Go chat completions. |
| `SKYDIVE_DIRECT_PLANNER` | `1` | `0`/`false` disables direct transport and uses CLI only. |
| `SKYDIVE_DIRECT_TIMEOUT` | `12` | Overall seconds per direct streaming decision before falling back to CLI. |
| `SKYDIVE_DIRECT_MAX_TOKENS` | `420` | Completion cap; first complete JSON is returned early regardless. |
| `OPENCODE_AUTH_FILE` | `~/.local/share/opencode/auth.json` | Where the direct client reads `opencode.key` (never committed). |
| `OPENCODE_API_KEY` | unset | Optional env override for the direct key (no file write needed). |
| `SKYDIVE_PERSISTENT_PLANNER` | `1` | CLI fallback reuses one session per task (`--session`). |
| `SKYDIVE_STREAM_FPS` | `20` | Max SSE frame notifications/second and UI single-flight pacing. |
| `SKYDIVE_STREAM_QUALITY` | `65` | CDP screencast JPEG quality (native viewport dimensions kept for coordinate accuracy). |
| `SKYDIVE_MAX_STEPS` | `20` | Planner decision limit per task. |
| `SKYDIVE_BRAIN_TIMEOUT` | `65` | Seconds per CLI fallback decision before error. |
| `SKYDIVE_NO_OPEN` | unset | Set `1` so `start.sh` does not open the console in a browser. |
| `BRAVE_BIN` | `/snap/bin/brave` | Browser binary for the Basejump Computer window. |
| `FFMPEG`, `CRISPASR_BIN`, `COHERE_MODEL`, `PIPER_PY`, `PIPER_MODEL` | paths already on this machine | Overrides for local voice components. |

Native desktop mode auto-detects `/run/user/$UID/.mutter-Xwaylandauth.*` and `DISPLAY=:0` when the server was started without session env. It launches apps with X11 backend environment overrides (`GDK_BACKEND=x11`, etc.) regardless of the server's own environment.

## What is real vs. what is missing

**Real**
- The agent loop, direct-stream + DOM-map planning, fast local reflex paths, real Playwright mouse/keyboard input, URL navigation, and the local Lab apps.
- The dedicated Brave window is a real graphical browser window separate from your normal profile, with a persistent profile under `~/snap/brave/common/skydive-profile` (or `SKYDIVE_BRAVE_PROFILE`).
- Speech recognition and spoken replies are local; approval gating, voice barge-in and Stop act on the real loop.

**Missing / limits**
- **Browser + native X11/XWayland apps, not arbitrary Wayland windows.** Browser control targets the dedicated real Brave window over CDP (your existing normal browser window is not attached unless it exposes a CDP endpoint). Native app control launches apps with X11 backends on XWayland and captures/drives those windows with XGetImage/XTest; existing Wayland-only windows cannot be captured or clicked because GNOME Shell denies portal/DBus screenshots and FocusApp for non-interactive callers. Generic installed `.desktop` apps are launched best-effort and must appear as X11 windows to be controllable; curated/tested apps are Calculator, Text Editor, Terminal, Files, and Settings (VSCodium/Obsidian configured but heavier/not benchmarked). Native terminal destructive commands and Files Delete are approval-gated; other native actions (typing/clicking in arbitrary apps) do not yet have full DOM-level risk classification.
- **Vision reasoning is cloud, not local.** Each decision sends the current page screenshot + compact DOM map + goal to the model through OpenCode Go (default GPT-6 Luna). **Coding work** (webpage/web-clone generation and script/program code tasks) is handled by **DeepSeek** via `SKYDIVE_CODE_MODEL` (default `opencode-go/deepseek-v4.1-flash-fast`; override e.g. `opencode-go/deepseek-v4-pro`). Voice and speech stay local, but the pixels seen by the agent leave the machine; provider retention is governed by your OpenCode Go workspace. Set `SKYDIVE_MODEL=opencode-go/deepseek-v4.1-flash-fast` if you prefer the lower-retention option for vision planning too, accepting more variance. No screenshots are stored beyond the latest temp step file; no API keys are committed.
- **Screencast frames keep native dimensions for 1:1 coordinates** (1408×777 on the dev VM, DPR 1). On a HiDPI host (`devicePixelRatio != 1`) coordinate scaling may need revisiting; the previous full-page screenshot path had the same caveat. The Playwright CDP ack RTT (~6.6 ms) is slightly higher than a raw WebSocket client's (~0.6 ms); if higher fps matters, `research/agent-02.md` includes a stdlib raw-WS prototype design.
- **Browser tabs yes, browser chrome no.** The controlled Brave window supports multiple real tabs: the planner and console see a numbered tab list, and can open, switch and close tabs. The tab strip in the console is display-only (ask the agent to switch/close), max 12 tabs are shown in the prompt list, and reset closes extra tabs. The agent still sees only the active page viewport, not browser chrome (bookmarks bar, address bar, downloads); URLs are handled with `navigate`/`new_tab`. No multi-window coordination across separate browser windows.
- **Model reliability.** Even with DOM maps and direct streaming, the model can misread small coordinates, repeat an action when feedback is subtle, or return occasional slow/long responses (observed 1.7 s under load). Fast paths cover known Lab flows; arbitrary sites still take 2–8 model decisions, capped at 20 by default.
- **No continuous video or raw audio to the model.** The mirror is real-time screencast, and the planner receives the latest real frame plus DOM map at each decision; the model does not consume a video/audio stream. Voice is finalized locally to text before use, and partial ASR preview streaming is not implemented.
- **Local Mail is a playground**, not Gmail: it has a real compose/send UI and local Outbox persistence, but no external mail delivery, accounts, attachments, or inbox sync. Sending only writes `data/mail.json` (gitignored).
- **Approval detection is label-based** and approval is not cryptographically bound to a target snapshot: if a page changes while waiting, the post-approval action executes the planned coordinates without a second re-check (the planner’s mid-batch URL guard is separate). Risk labels in other languages, icon-only buttons, or keyboard shortcuts beyond Enter/Space may be missed. `research/agent-09.md` details a deeper fail-closed safety architecture; Stop is always available.
- **Steering and overlays are now shipped; some R&D ideas remain designs.** Next-step speculation, token-level streaming thoughts, multi-speaker streaming ASR and external global hotkeys remain prototypes in `research/`. New commands and voice stay local; cloud planner limits apply as noted in the parity table.

## Files

```text
~/Documents/skydive-linux
├── start.sh                  # launch dedicated Brave + server, open console
├── stop.sh                   # stop server + Basejump Computer Brave
├── server.py                 # FastAPI: UI, lab apps, SSE, screencast watchdog, WAV-direct STT, resident TTS worker, local mail
├── agent.py                  # realtime orchestrator: screencast frames, fast reflex pass, approvals, logging, instant Stop
├── brain.py                  # direct streaming GPT-6 Luna via OpenCode Go + DOM-map prompt; persistent CLI fallback
├── computer.py               # CDP screencast, DOM map/quiescence observer, real input, risk detection, selector resolver, browser tab actions
├── desktop.py                # native X11/XWayland app launcher, window capture (XGetImage), XTest input, app/window matching, close-app
├── overlay_daemon.py         # transparent click-through GTK/Cairo screen overlay helper
├── screen_overlay.py         # overlay process manager for annotation actions
├── fastpath.py               # local reflex router + 2048/Mail Lab macros with verification and fallback
├── public/
│   ├── index.html            # Basejump console layout
│   ├── static/style.css      # dark glass UI + action ripple/latency chips
│   ├── static/app.js         # SSE state/mirror coalescing, commands, approvals, AudioWorklet VAD/PTT/barge-in, TTS
│   ├── static/pcm-worklet.js # AudioWorklet 16 kHz mono Int16 20 ms chunks + RMS
│   ├── static/fonts/Inter.ttf + LICENSE-Inter.txt
│   └── lab/                  # real local target apps: index.html, 2048.html, mail.html, notes.html
├── scripts/
│   ├── ensure_brave.sh       # launches Basejump Computer with CDP 9223 + persistent profile
│   ├── tts_piper.py          # legacy one-shot Piper helper (fallback)
│   └── tts_worker.py         # resident Piper JSON-lines worker
├── research/                 # 10 R&D reports (agent-01.md … agent-10.md) + README index
├── docs/tutorial/            # narrated tutorial MP4 + script
├── data/                     # runtime local Mail Outbox (data/mail.json); gitignored
└── logs/                     # server.log, brave.log, server.pid; gitignored
```

### R&D reports (10 parallel subagents)

All ten reports, with their measured benchmarks, prototypes and prioritized recommendations, are committed under [`research/`](research/README.md):

1. [agent-01.md](research/agent-01.md) — OpenCode Go direct streaming transport and prompt/model optimization.
2. [agent-02.md](research/agent-02.md) — CDP `Page.startScreencast` pipeline and UI transport benchmarks.
3. [agent-03.md](research/agent-03.md) — Streaming/low-latency local voice (AudioWorklet, VAD, barge-in, PTT, STT).
4. [agent-04.md](research/agent-04.md) — Speculative/parallel planning, capture-ahead, persistent sessions, quiescence.
5. [agent-05.md](research/agent-05.md) — DOM hybrid instant grounding and local intent parsing.
6. [agent-06.md](research/agent-06.md) — Local/edge model routing; why DOM/CDP reflex beats local LLMs here.
7. [agent-07.md](research/agent-07.md) — Realtime event-driven agent architecture and safety invariants.
8. [agent-08.md](research/agent-08.md) — Realtime definition, benchmark harness and baseline measurements.
9. [agent-09.md](research/agent-09.md) — Safety at realtime speed: risk classifier/bound approvals/Stop fencing.
10. [agent-10.md](research/agent-10.md) — Realtime UX, decision deck, mirror smoothness and latency feedback.

The implemented set above prioritizes the measured largest wins (screencast mirror, direct streaming planner, DOM map/quiescence, local reflex fast paths, WAV-direct VAD voice, resident TTS, instant Stop). Future work suggested by the reports but intentionally not shipped yet is listed in `research/README.md`.
