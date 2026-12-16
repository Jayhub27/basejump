# Skydive Linux

A **working computer-use agent for Linux**, built in the spirit of OpenAI's Skydive demo: a blue orb listens to you, a vision model sees a real browser window, and it actually moves the mouse, presses keys and types to get the task done.

This is not the scripted desktop simulation from `~/Documents/skydive`. It is a real agent loop on a **real Brave browser window**:

| Piece | What it really does |
| --- | --- |
| Eyes | Playwright connects over the Chrome DevTools Protocol to a dedicated Brave instance (`127.0.0.1:9223`) and takes real page screenshots on every step. The UI shows the same live feed. |
| Brain | **DeepSeek V4.1 Flash (fast)** through **OpenCode Go**, invoked with the local `opencode run` CLI using your existing OpenCode login. Each step sends the current screenshot + goal + short action history and gets back strict JSON: a thought plus up to 6 real actions, or `done` with a summary. |
| Hands | Real Playwright mouse/keyboard input over CDP: click, double-click, right-click, hover, drag, scroll, type, key presses (arrows, Enter, Tab, Ctrl+A, …), navigate, back, reload. |
| Ears | Microphone utterance → local Cohere Transcribe 2 Nano GGUF via CrispASR (reusing the Kimaki local voice stack). Voice-activity detection auto-sends each spoken sentence. Typing works too. |
| Mouth | Optional spoken final summaries via local Piper `en_US-lessac-medium` (same local voice files as the Kimaki voice agent). Toggle **Speak replies** in the UI. |
| Memory / guardrails | Short action history per task, 20-step default limit, live mirror + activity feed over SSE, **approval gate before high-impact clicks** (Send / Pay / Buy / Delete / Confirm / Submit / Post / …), and a Stop button that kills the in-flight model call and action loop. |

## Video tutorial

A ~1m36s narrated video tutorial with real footage is in [`docs/tutorial/skydive-linux-tutorial.mp4`](docs/tutorial/skydive-linux-tutorial.mp4), with the full script/timeline in [`docs/tutorial/tutorial-script.md`](docs/tutorial/tutorial-script.md).

## Launch

```bash
cd ~/Documents/skydive-linux
./start.sh
```

What `start.sh` does:
1. Starts the **Skydive Computer** Brave window if it is not already running, with a dedicated profile and CDP on `127.0.0.1:9223`. This is a separate window from your normal browsing profile.
2. Starts the Skydive server on **http://127.0.0.1:4180** (detached, logs in `logs/server.log`).
3. Opens the Skydive console in your normal browser (skip with `SKYDIVE_NO_OPEN=1`). If it does not open automatically, visit http://127.0.0.1:4180.

`./stop.sh` stops the server and the dedicated Brave window.

### Host requirements

Developed and tested on Ubuntu 24.04 with GNOME 46 (Wayland) and the Brave snap on a CPU-only VM. To run it on another Linux machine you need:

- Python 3 with `fastapi`, `uvicorn`, `python-multipart`, `playwright` (Python package), `Pillow`, `httpx` and `numpy`
- Brave (or Chromium-compatible browser) reachable through `BRAVE_BIN`; `scripts/ensure_brave.sh` launches it with a dedicated profile and CDP on port 9223
- `ffmpeg` (override with `FFMPEG`; defaults to `~/.local/bin/ffmpeg`)
- OpenCode CLI logged in (`~/.opencode/bin/opencode`, override with `OPENCODE_BIN`) with access to `opencode-go/deepseek-v4.1-flash-fast` (or set `SKYDIVE_MODEL` to another OpenCode Go vision-capable model)
- Optional local voice: CrispASR (`~/.kimaki/bin/crispasr/crispasr`) + Cohere Transcribe 2 Nano GGUF (`~/.kimaki/models/cohere-transcribe-2-nano-q8_0.gguf`), Piper voice + Python environment (`PIPER_PY`, `PIPER_MODEL`) — all paths can be overridden with env vars; typed commands and the agent still work without voice
- Linux desktop session with a display for the dedicated Brave window (on the dev VM the script picks up `/run/user/$UID/wayland-0` automatically)

On startup the backend resets the dedicated Skydive Computer browser to exactly one tab on the Lab home page (any restored/leftover tabs are closed) so the agent never acts on an unexpected tab.

Check status any time:

```bash
curl -s http://127.0.0.1:4180/api/health | python3 -m json.tool
```

## Use

- **Click the blue orb** (top center, or the mic button in the bottom bar, or press `Space`) and speak. The first sentence is auto-cropped after a pause, transcribed locally and sent as a goal. Click the orb/stop square again to stop listening.
- **Or type** a goal into the bottom bar and press Enter.
- **Or click a suggestion** below the mirror: 2048 moves, a local Mail draft + send, a Notes checklist, or a Wikipedia lookup.
- The **Live computer** card shows the real Brave window Skydive is controlling, with the current URL/title below. **↺ Lab home** resets the target browser to the Skydive Lab start page.
- **Activity** shows the agent’s thoughts, actions, results and final answer, with step count and live status.
- **Ask before risky actions** (default on): before clicking short labels like `Send`, `Pay`, `Delete`, `Confirm`, `Submit`, `Place order`, etc. (or pressing Enter in a form that submits one), the task pauses. An amber bar appears with **Cancel** / **Approve**; you can also say “approve” or “cancel”. Cancel stops the task before that click and leaves the page as-is.
- **Speak replies**: final summaries are read aloud through the local Piper voice. Turn off for silence.
- **■ Stop**: immediately stops the current task. Works even while the model call or approval wait is in progress.

Voice/typed commands can also answer an approval prompt: while waiting, `approve` / `go ahead` / `yes` approves, `cancel` / `no` declines, and `stop` stops the task.

### Local Lab apps (real web apps inside the real browser)

The dedicated Brave starts on `http://127.0.0.1:4180/lab/`. These are local web apps with real state, not scripted agent animations:

| App | URL | What the agent can really do |
| --- | --- | --- |
| Lab home | `/lab/` | Three big cards; the agent can click any card or type a URL / ask for any website. |
| 2048 | `/lab/2048.html` | Real playable 2048 game. Click **New Game**, send arrow keys, tiles slide/merge, score and moves update, game-over overlay, best score in localStorage. |
| Mail | `/lab/mail.html` | Real local inbox/compose/outbox UI. Click **Compose**, click a contact chip (Andrew Hanly/Kim/Miller) or type a recipient, fill Subject and Message, click **Send**. Validates fields, posts to the local backend, persists to `data/mail.json`, updates the Outbox list and shows a confirmation toast. Nothing external is sent. |
| Notes | `/lab/notes.html` | Real local notes editor: New note, title + body, **Save Note**, notes list, localStorage persistence. |
| Any website | model `navigate` | The agent can also open external http/https sites in the same Brave window. |

## How the computer-use loop works

```mermaid
flowchart LR
  subgraph ui[Skydive console · 127.0.0.1:4180]
    orb[Blue orb + VAD voice capture]
    input[Text input + suggestions]
    mirror[Live computer mirror]
    activity[Activity feed + approval bar]
    player[Local audio playback]
  end
  subgraph backend[FastAPI server · server.py]
    api[Command · stop · approval · settings APIs]
    sse[SSE event stream + idle frame poller]
    voice[Transcribe + TTS endpoints]
    agent[agent.py · observe → think → act loop]
  end
  subgraph real[Real Linux desktop]
    brave[Skydive Computer · Brave window<br/>CDP 127.0.0.1:9223]
  end
  subgraph models[Models]
    ds[DeepSeek V4.1 Flash fast<br/>OpenCode Go vision + reasoning]
    cohere[Cohere Transcribe 2 Nano<br/>local GGUF · CrispASR 127.0.0.1:29990]
    piper[Piper en_US-lessac-medium<br/>local voice]
  end
  orb -->|WebM utterance| api --> voice --> cohere
  voice -->|text| api
  input --> api
  api --> agent
  agent -->|real screenshot| ds
  ds -->|JSON actions or done| agent
  agent -->|Playwright mouse + keyboard| brave
  brave -->|real screenshots| agent
  agent --> sse
  sse -->|frames, state, logs| mirror
  sse -->|logs, approval| activity
  agent -->|speak event| player
  player -->|POST /api/tts| piper
```

Per task, `agent.py` runs:

1. Refresh the real screenshot + page URL/title, publish a frame to the UI, save the JPEG to `/tmp/opencode/skydive_step.jpg`.
2. `brain.py` calls `opencode run -m opencode-go/deepseek-v4.1-flash-fast --format json --file <shot> <prompt>` with the goal, current page, last 12 history entries and strict JSON action schema. The prompt tells the model it may only rely on the screenshot and history, not tools or the DOM.
3. If the reply is `done`, log the summary, mark idle, and publish a local TTS `speak` event.
4. Otherwise execute up to 6 actions in order via `computer.py` (Playwright). After each action, log its result into history and refresh the frame so the UI shows progress. `navigate` goes to a full http/https URL and waits for DOM content.
5. Before each click/double-click or Enter/Space key, `assess_risk` inspects the element under the point for a short action label matching the high-impact regex. If matched and approval is enabled, `_request_approval` sets `waiting_approval`, shows the approval bar, and awaits Approve/Cancel (or a voice/text “approve”/“cancel”). Approved actions run; Cancel ends the task before the action.
6. Repeat until done, max steps, cancel, or error. In parallel, an idle frame poller refreshes the mirror every ~1.3s while no task is running.

### Configuration

| Env var | Default | Meaning |
| --- | --- | --- |
| `PORT` | `4180` | Skydive server/UI port. |
| `SKYDIVE_CDP_URL` | `http://127.0.0.1:9223` | CDP endpoint of the real browser Skydive controls. |
| `SKYDIVE_MODEL` | `opencode-go/deepseek-v4.1-flash-fast` | OpenCode Go model used by `brain.py`. |
| `SKYDIVE_MAX_STEPS` | `20` | Task step limit (also adjustable in UI state via `/api/settings`). |
| `SKYDIVE_BRAIN_TIMEOUT` | `65` | Seconds per OpenCode Go decision before an error. |
| `SKYDIVE_NO_OPEN` | unset | Set to `1` so `start.sh` does not try to open the UI in a browser. |
| `BRAVE_BIN` | `/snap/bin/brave` | Browser binary for the Skydive Computer window. |
| `FFMPEG`, `CRISPASR_BIN`, `COHERE_MODEL`, `PIPER_PY`, `PIPER_MODEL` | paths already on this machine | Overrides for local voice components. |

## Verified in real runs

All of these were executed against the running app during the build:

- **2048 via vision + real keys**: goal “Open 2048, click New Game, then make four arrow-key moves: left, down, left, right. Then finish and report the score.” The model clicked the Lab 2048 card, clicked New Game, pressed ArrowLeft/Down/Left/Right, and finished with *“Clicked New Game, then pressed Left, Down, Left, Right in 2048; the board shows 4 moves and a score of 4 (best 4).”* 7 steps, ~20 s.
- **Mail compose + real approval gate**: goal to write to Andrew Hanly with subject “Skydive” and the sentence “I can hear you now — can you hear me?” then Send. The model clicked Compose, picked the Andrew Hanly contact chip, typed subject and body via real keystrokes, clicked Send — the backend paused for approval exactly once (`Allow Skydive to click "Send"?`). After approval it clicked Send, finished in 5 steps/~13 s, and `data/mail.json` contained the real message as shown in the mirror’s Outbox.
- **UI end-to-end with approval bar**: the same Mail task run from the UI suggestion card. The console went Ready → Working/Thinking → Waiting for approval (approval bar visible, mirror showing the real filled compose form) → Approved → Done, with the final Outbox message and zero console errors; the full run took ~19 s.
- **UI typed command + Cancel**: typed a Mail task into the real command bar, pressed Enter, waited for the approval bar, clicked **Cancel**. The task ended immediately (`Stopped before click "Send" — waiting for your approval.`), no mail file was created, and the UI returned to Ready.
- **Voice input in the real UI**: headless Chromium microphone fed a spoken WAV (“Open Notes and write a short note”). Clicking the orb switched to Listening, local Cohere returned the sentence in ~4.2 s, and the backend received that goal from the voice path; Stop returned the UI to Ready. No text was typed.
- **Local speech helpers**: `/api/tts` returned Piper PCM WAV; lab 2048/Mail/Notes flows were independently driven with Playwright and produced real score/moves, persisted mail, and saved notes.
- **Clean start/stop**: `./stop.sh` closes ports 4180/9223; `SKYDIVE_NO_OPEN=1 ./start.sh` relaunches the dedicated Brave CDP window and server; `/api/health` reports CDP connected, STT ready, TTS ready, planner `opencode-go/deepseek-v4.1-flash-fast`; the target page opens on Skydive Lab.

## What is real vs. what is missing

**Real**
- The agent loop, screenshots, mouse/keyboard input, URL navigation and the local lab apps.
- The dedicated Brave window is a real graphical browser window separate from your normal profile, with a persistent profile under `~/snap/brave/common/skydive-profile`.
- Speech recognition and spoken replies are local; approval gating and Stop act on the real loop.

**Missing / limits**
- **Browser-only target.** Skydive controls one dedicated real Brave window through CDP. It does **not** control native GNOME/Wayland apps (Files, terminal emulators, GIMP/Inkscape/Kdenlive, etc.) or your existing browser windows. On this GNOME 46 Wayland machine, direct desktop screenshot and synthetic input are blocked (`org.gnome.Shell.Screenshot` returned “Screenshot is not allowed”, `/dev/uinput` is root-only, and the remote-desktop portal is not usable non-interactively), which is why v1 uses a real CDP-controlled browser window instead of a full desktop bridge. Native-app control would be the next layer (AT-SPI/X11 bridge or a dedicated Linux session).
- **Vision reasoning is cloud, not local.** Each step sends the current page screenshot to DeepSeek via OpenCode Go using your existing OpenCode login. Voice and speech stay local, but the pixels seen by the agent go to OpenCode Go. This differs from the privacy claim in the original video; the UI and README state it explicitly, and no screenshots are stored beyond the latest temp step file. Use local pages only if you don't want remote sites' pixels sent.
- **One active page at a time.** No tab management UI, no multi-window coordination, no browser chrome actions (bookmarks, downloads, extensions). The agent sees the page viewport, not the browser chrome; URLs are handled with `navigate`.
- **Model reliability/latency.** DeepSeek V4.1 Flash fast usually answers in ~1–2 s per decision, but it can misread coordinates, repeat a click when visual feedback is subtle, or miss small text. Tasks can take 5–20 steps; max 20 steps by default. It does heavy visual tasks but is not the 17× real-time system claimed in the video.
- **No streaming video or native audio to the model.** The "continuous" feel comes from fresh screenshots after each action + batch actions; the model does not receive an audio stream or live video. Voice commands are transcribed locally to text before use.
- **Local Mail is a playground**, not Gmail: it has a real compose/send UI and local Outbox persistence, but no external mail delivery, accounts, attachments, or inbox sync. Sending only writes `data/mail.json`.
- **Gmail/third-party account tasks** (logins, CAPTCHAs, payments) are not configured and shouldn't be attempted with secrets in goals; there is no credential store.
- **Approval detection is label-based**, so a risky action inside an icon-only button or a non-English label could be missed; conversely, harmless text starting with a risk word could pause. Stop is always available.
- **UI uses the local OpenCode Go login via CLI**, so it inherits that service's availability/auth; if the CLI auth expires, the agent will log an error until `opencode` is logged in again. No API key is stored in this project.

## Files

```text
~/Documents/skydive-linux
├── start.sh                  # launch dedicated Brave + server, open console
├── stop.sh                   # stop server + Skydive Computer Brave
├── server.py                 # FastAPI: UI, lab apps, SSE, local STT/TTS, local mail API
├── agent.py                  # observe → think → act loop, frames, approvals, logs, TTS events
├── computer.py               # real Playwright-over-CDP controller + risk detection
├── brain.py                  # DeepSeek V4.1 Flash fast via OpenCode Go, strict JSON decisions
├── public/
│   ├── index.html            # Skydive console layout
│   ├── static/style.css      # dark glass UI
│   ├── static/app.js         # SSE state/mirror, commands, approvals, voice VAD, TTS playback
│   ├── static/fonts/Inter.ttf
│   └── lab/                  # real local target apps: index.html, 2048.html, mail.html, notes.html
├── scripts/
│   ├── ensure_brave.sh       # launches Skydive Computer with CDP 9223 + persistent profile
│   └── tts_piper.py          # local Piper helper
├── data/                     # runtime local mail Outbox (data/mail.json); gitignored by convention
└── logs/                     # server.log, brave.log, server.pid
```
