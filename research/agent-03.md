# Agent 03 — Making Skydive Voice Feel Realtime

Date: 2026-12-16 · Scope: read-only R&D on `~/Documents/skydive-linux` (no services restarted, no project files changed).

## 1. Current path (what costs time)

`public/static/app.js` (`beginRecLoop` / `transcribeAndHandle`) + `server.py` (`/api/transcribe`):

1. `setInterval(..., 70)` computes RMS on an `AnalyserNode`; needs ~3 above-threshold frames (60 ms) to start speech, then **950 ms of silence** (`now - lastSpeechAt > 950`) to stop.
2. `MediaRecorder` stops, `onstop` fires, WebM blob is uploaded to `/api/transcribe` (~30–80 ms + recorder stop delay).
3. Server writes the upload, spawns **ffmpeg** (`webm -> 16k mono pcm_s16le wav`), calls `ensure_crisp()` (HTTP GET `/health` every request), then POSTs the WAV to CrispASR `/inference` (single shared worker, `-t 2`).
4. Response text is parsed; UI updates; next `beginRecLoop()` is scheduled 180 ms later. The stream/`AudioContext` are torn down on every `stopListening()`, and only re-acquired on next start.
5. TTS: `speakText()` refuses to run while `listening` is true, plays a non-streamed WAV fetched from `/api/tts` (Piper Python process + model reload per call: measured 1.19–1.37 s for one short sentence), has no barge-in. Approvals require waiting for the full VAD+STT cycle; there is no auto-listen on `waiting_approval`.

## 2. Local speech stack findings

- Running process: `crispasr --server -m ~/.kimaki/models/cohere-transcribe-2-nano-q8_0.gguf --host 127.0.0.1 --port 29990 -l en -t 2` (pid 355998, **2 vCPU** Intel i7-10700F, 14 GB RAM).
- Server routes: `GET /health`, `GET /v1/models`, `POST /inference` (legacy multipart form-data; what `stt.py` and `server.py` use) and OpenAI-style `POST /v1/audio/transcriptions`. Both work; **`/inference` was slightly faster** in tests (use it). Root returns `{"error":"not found. Use POST /v1/audio/transcriptions"}`. `POST /v1/realtime` → 404.
- `/inference` JSON response (Cohere v2): `{backend, duration, text, segments:[{t0,t1,text,tokens:[{text,confidence}]}]}`. `server.py` drops `segments` (per-token confidence) — useful for hallucination gating (see §5).
- Server accepts **WebM and 48 kHz WAV directly** (internal ffmpeg decode/resample), but that is slower than 16 kHz mono PCM WAV (measured below). Browser should send 16 kHz mono PCM WAV and the FastAPI layer should forward it untouched.
- **Single worker, serialized**: 2 concurrent `/inference` calls of a 1.6 s clip returned `[658 ms, 1477 ms]` — the second waits for the first. Do **not** fire interim decodes in parallel with the final decode on this server.
- **Streaming/partials**:
  - Current server has WebSocket streaming disabled (started without `--ws-port`; `--ws-port PORT` exists, `-1` off, `0` = port+1) and `/v1/realtime` 404.
  - Backend table (`--list-backends`): streaming incremental sessions are for nemotron/qwen3/vibevoice-streaming; **Cohere has no incremental session**. Only Cohere GGUF is installed locally.
  - CLI generic streaming **does work with Cohere** (re-decodes the growing buffer at each step): `crispasr ... --stream --stream-json --stream-step 500 --stream-final-on-silence-ms 300 -np` fed raw s16le 16 kHz PCM emitted:
    ```
    {"type":"partial","utterance_id":1,"text":"Open the","t0":0.000,"t1":0.500}
    {"type":"partial","utterance_id":1,"text":"Open the lab.","t0":0.000,"t1":1.000}
    {"type":"partial","utterance_id":1,"text":"Open the Lab Mail app.","t0":0.000,"t1":1.451}
    {"type":"final","utterance_id":1,"text":"Open the Lab Mail app.","t0":0.000,"t1":1.451}
    ```
    Because every step re-encodes all audio so far, it is ~N× cost on 2 cores and would contend with the final request. Use only as an optional UI preview (Phase 3, throttled and/or with `--server-workers 2`) — not required for the main latency win.
- **Silence hallucination**: a 1.5 s pure-silence WAV returned HTTP 200 with `"So, this is the first time."`, tokens confidence ≈ 0.057, while real speech tokens were 0.973–0.999. Server has no built-in speech gate without client VAD; add a confidence gate server-side.

## 3. Benchmarks (measured 2026-12-15/16, localhost, machine under light load; medians unless noted)

Clips made with `/api/tts` (Piper, 22.05 kHz): phrase1 `"Open the lab mail app."` = 1.45 s; phrase2 `"Okay, I will click the send button and approve the message now."` = 3.94 s; `p2short` = first 1.60 s; converted with `~/.local/bin/ffmpeg`.

### CrispASR `/inference` latency by payload

| Input | Duration | Median server latency | Notes |
|---|---|---|---|
| `p1.wav` (16k mono s16, 46 KB) | 1.45 s | **389 ms** (later run 582 ms; ~390–660 ms) | optimal format |
| `p2short.wav` (16k mono) | 1.60 s | **463–573 ms** | |
| `p2.wav` (16k mono) | 3.94 s | **1132 ms** (1249 ms on `/v1/audio/transcriptions`) | ~0.29 s per audio s |
| `p1.wav` + 1.0 s silence (`2.45 s`) | 2.45 s | 724 ms | trailing silence is fully decoded |
| `p1.wav` + 2.5 s silence | 3.95 s | 2283 ms (noisy 1527–3465) | confirms linear scaling, no server-side trim |
| `p1_48k.wav` | 1.45 s | 646 ms (+257 ms) | avoid 48 k |
| `p1.webm` (opus 32k, 6.5 KB) | 1.45 s | 754 ms (+365 ms) | direct WebM accepted but slower |
| `p2.webm` | 3.94 s | 1511 ms (+~380 ms) | |

Response text was correct in all speech cases; `text` is top-level plus `segments/tokens` confidences.

### ffmpeg overhead (7 runs each)

| Conversion | Median | Range |
|---|---|---|
| `p1.webm -> 16k wav` | 18.1 ms | 10.5–35.5 ms |
| `p2.webm -> 16k wav` | 21.7 ms | 18.1–47.2 ms |
| 22.05k wav -> 16k wav | 19.2 ms | 9.0–33.0 ms |
| 48k wav -> 16k wav | 30.5 ms | 14.9–38.8 ms |

ffmpeg subprocess is only ~20 ms — not the main bottleneck, but it disappears entirely if the browser emits a 16 kHz mono WAV.

### Full current `/api/transcribe` (upload → text)

| Upload | Median | Runs | Transcript |
|---|---|---|---|
| `p1.webm` | **712 ms** | 890, 552, 712 | correct |
| `p2.webm` | **1387 ms** | 1207, 1387, 2048 | correct |
| `p1.wav` | 872 ms | 791, 872, 873 | correct |

Add the browser-side VAD wait currently (~950 ms + ~35 ms poll avg + recorder stop) to get **speech-end to text ≈ 1.65–1.85 s** for a 1.45 s command, and **~2.3–2.5 s** for the 3.94 s sentence.

### TTS reference
`/api/tts` Piper with one sentence: 1.19–1.37 s wall (Python spawn + ONNX load each call). `scripts/tts_piper.py` reloads the model per request; keeping a warm streaming Piper worker (the `PiperTTS` class in `voice-agent/local/tts.py` already streams chunks) is an easy separate win for first-audio time.

## 4. Latency budget and estimate (speech-end → text)

Proposed path: AudioWorklet 16 kHz PCM capture, adaptive energy VAD with **300–350 ms silence** + 200 ms pre-roll, trim tail to last-speech+120 ms, build 16k WAV in-browser, upload directly to `/api/transcribe` (server skips ffmpeg and temp files).

Model: STT latency ≈ 0.30 × sent_audio_seconds (plus ~0.05–0.15 s jitter/load). For phrase1 with 300 ms silence + 120 ms tail, sent audio ≈ 1.55 s → STT ~0.45–0.60 s.

| Scenario | Speech-end → text now | After Phase 1 (WAV+VAD 320 ms+trim+PTT) |
|---|---|---|
| 1.45 s command | ~1.65–1.85 s | **~0.75–0.90 s**; PTT release **~0.45–0.60 s** |
| 1.6 s ("approve") | ~1.7–1.9 s | **~0.75–0.95 s**; approval-state silence 250 ms → ~0.70–0.85 s |
| 3.94 s sentence | ~2.3–2.5 s | **~1.40–1.75 s** (still linear in audio length; ~0.3× duration) |

Per-turn savings vs today: ~650 ms less silence wait + ~200–300 ms less trailing-silence decode (~900 ms saved), plus no ffmpeg/recorder-stop/jitter (~40–80 ms). To go below ~0.4 s for a 4 s sentence requires a streaming/incremental model (Phase 3/optional) or more CPU cores — Cohere Nano on 2 vCPU is compute-bound at ~3.5× realtime.

## 5. Implementation-ready changes

### 5.1 `public/static/app.js` — continuous WebAudio capture + VAD + PTT + barge-in

Replace the per-turn `MediaRecorder` loop with one persistent capture pipeline. Add a tiny static worklet file `public/static/pcm-worklet.js` (or Blob URL):

```js
// pcm-worklet.js — 16 kHz mono Int16 chunks of 20 ms (320 samples) with RMS
class PcmCapture extends AudioWorkletProcessor {
  constructor() { super(); this.buf = new Int16Array(320); this.n = 0; this.sum = 0; }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (let i = 0; i < ch.length; i++) {
      const v = Math.max(-1, Math.min(1, ch[i]));
      this.buf[this.n] = v < 0 ? v * 0x8000 : v * 0x7fff;
      this.sum += v * v; this.n++;
      if (this.n === 320) {
        const ab = this.buf.buffer;
        const rms = Math.sqrt(this.sum / 320);
        this.port.postMessage({ pcm: ab, rms, ms: currentTime * 1000 }, [ab]);
        this.buf = new Int16Array(320); this.n = 0; this.sum = 0;
      }
    }
    return true;
  }
}
registerProcessor('pcm-capture', PcmCapture);
```

Main thread capture state:

```js
const VAD = {
  threshold: 0.014, noiseFactor: 2.6, onsetFrames: 3,      // 60 ms speech to start
  silenceMs: 320, approvalSilenceMs: 250, pttSilenceMs: 0, // PTT finalizes on release
  preRollMs: 200, tailMs: 120, minSpeechMs: 250, maxMs: 15000,
};
// mic: { stream, ctx, worklet, chunks: [ {pcm:Int16Array,rms,ms} ], ring: [...], speaking, speechStartIdx, lastSpeechMs, busy }
async function ensureMic() {
  if (mic.ctx) { if (mic.ctx.state === 'suspended') await mic.ctx.resume().catch(()=>{}); return true; }
  mic.stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, sampleRate: 16000, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  const AC = window.AudioContext || window.webkitAudioContext;
  mic.ctx = new AC({ sampleRate: 16000, latencyHint: 'interactive' });
  await mic.ctx.audioWorklet.addModule('/static/pcm-worklet.js');
  // Fallback if actual rate != 16000 (rare in Brave/Chromium): resample chunks in JS or use ScriptProcessor.
  const src = mic.ctx.createMediaStreamSource(mic.stream);
  const node = new AudioWorkletNode(mic.ctx, 'pcm-capture');
  node.port.onmessage = (e) => onPcmChunk(e.data.pcm, e.data.rms);
  src.connect(node); // no destination needed
  mic.node = node;
  return true;
}
```

- Keep `mic.ctx`/`mic.stream` alive while the page is open (release only on `pagehide`). First `getUserMedia`/worklet setup ~100–300 ms; later turns ~0 ms.
- `onPcmChunk` pushes `{pcm: new Int16Array(ab), rms}` to a rolling ring of `preRollMs/20` = 10 chunks and runs the VAD at 20 ms cadence (no `setInterval(70)`). Recompute `threshold = Math.max(VAD.threshold, noiseFloor * VAD.noiseFactor)` with EMA on non-speech frames (`noiseFloor = noiseFloor*0.965 + rms*0.035`). On onset (`above >= 3`), start utterance buffer = ring copy + current. On speech frames update `lastSpeechMs`. On `(now - lastSpeechMs) >= activeSilenceMs` (or maxMs), finalize.
- Finalize: slice from start to `lastSpeechMs + tailMs`, convert each Int16Array's `buffer` into one `ArrayBuffer`, build WAV header:
  ```js
  function wav16kBlob(chunks) {
    const total = chunks.reduce((n, c) => n + c.length, 0) * 2;
    const h = new ArrayBuffer(44), v = new DataView(h);
    const w = (o, s) => [...s].forEach((c, i) => v.setUint8(o + i, c.charCodeAt(0)));
    w(0,'RIFF'); v.setUint32(4, 36 + total, true); w(8,'WAVE'); w(12,'fmt ');
    v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
    v.setUint32(24, 16000, true); v.setUint32(28, 32000, true); v.setUint16(32, 2, true);
    v.setUint16(34, 16, true); w(36,'data'); v.setUint32(40, total, true);
    return new Blob([h, ...chunks.map(c => c.buffer)], { type: 'audio/wav' });
  }
  ```
  (`chunks` are 20 ms = 640 bytes each; 4 s audio = 128 KB, built in ~1 ms.)
- Upload `FormData.append('audio', blob, 'utterance.wav')` to `/api/transcribe`; on response show text, submit command. Keep capture running during `fetch` (drop `mic.busy` gating of the VAD; serialize only the submit with an utterance id; ignore stale fetch results by id). Drop duplicate identical transcripts within 1.2 s / same utterance id to prevent double submits; do not submit partials.
- Update orb label: `Listening…` (with RMS-driven pulse), `Transcribing…` on stop, `Hearing…: <partial>` if Phase 3 preview enabled.
- **PTT (Space hold)**: `keydown` (no repeat) → if not typing, call `pttStart()` (ensure mic + start buffering, stop TTS immediately); `keyup` / window `blur` → `pttEnd()`: finalize immediately without waiting silence (still trim to last speech +100 ms, include 200 ms pre-roll), submit. Keep quick-tap/click on orb/cmd-mic as hands-free toggle; if a Space tap <120 ms toggles hands-free as today. Do not tear down mic on `stopListening`; just gate VAD. Right now `stopListening` sets `recorder.onstop = null` and discards in-flight audio — PTT/finalize must flush instead.
- **Barge-in**: keep the worklet/VAD running while `ttsPlaying` (`audio` element `#tts-audio`). During playback use `bargeThreshold = Math.max(0.05, noiseFloor * 6)` (analogous to Kimaki's `BARGEIN_MULTIPLIER` 2.5 above normal threshold) and require 6 consecutive loud frames (120 ms) above it (or RMS > 0.12 for 60 ms). On trigger: `audio.pause(); audio.currentTime = 0`, abort any pending `/api/tts` fetch via `AbortController`, mark current utterance as a barge-in (do not submit the TTS echo), reset speech state and keep the pre-roll ring so the first 200 ms of the user's phrase is included. Allow `speakText()` while hands-free listening (remove `if (listening) return;`), and rely on AEC + gate; also stop TTS immediately on PTT keydown. Ignore barge-in for the first ~150 ms after `audio.play()` starts and until audio has actually emitted sound (`currentTime > 0.05`) to avoid click/echo false triggers. While TTS is playing, if backend state is `waiting_approval`, barge-in should let "approve"/"cancel" through; while busy it maps to `/api/command` stop handling.
- **Voice approvals**: when SSE `state` enters `status === 'waiting_approval'` and mic permission was already granted, auto-arm listening (set `listening = true` without re-prompting; use `activeSilenceMs = 250`); show subtitle `Say “approve” or “cancel”`. In `submitCommand('voice')` keep the existing `/api/command` fast regex path (`approve|yes|...`, `deny|no|...`, `stop`) — it already resolves immediacy, only round-trip (~10–30 ms) is added after the 0.7–0.85 s speech→text. Also on `waiting_approval` make `speakText` not block approval listening. Optional: pre-arm mic on first user gesture at page load so approval auto-listen is instant.
- **Repeated/streaming sentences**: keep per-utterance `id`; only `/api/command` on final; dedupe consecutive identical text within 1.5 s; if `/api/command` returns 409 because busy, show a clear subtitle (`Skydive is working — say “stop” to interrupt.`) instead of a toast-only error, and optionally keep one `pendingVoiceText` queue flushed when SSE state returns `idle` (user opted queue: display `Queued: …`). For pauses: if Phase 3 partial preview text ends in a continuation word (`and|then|to|the|a|with|please`), extend active silence to 650 ms on that turn; otherwise keep 320 ms. Multi-sentence spoken in one breath is sent as one text string unchanged.

### 5.2 `server.py` — skip ffmpeg/temp files, forward 16k WAV, add confidence gate + timings

In `transcribe_audio_blocking` (or rewrite `/api/transcribe`):

```python
def _is_pcm16k_wav(raw: bytes) -> bool:
    if len(raw) < 44 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return False
    try:
        with wave.open(io.BytesIO(raw), "rb") as w:
            return (w.getnchannels() == 1 and w.getsampwidth() == 2
                    and w.getframerate() == 16000 and w.getnframes() > 0)
    except Exception:
        return False

def transcribe_wav_blocking(wav_bytes: bytes, wav_path: str, input_name: str):
    # Only invoke ffmpeg for non-16k-WAV uploads (webm/other legacy clients)
    if not _is_pcm16k_wav(wav_bytes):
        raw_path = wav_path + ".upload"
        Path(raw_path).write_bytes(wav_bytes)
        conv = subprocess.run([FFMPEG, "-v", "error", "-y", "-i", raw_path, "-vn",
                               "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav_path],
                              capture_output=True, text=True, timeout=45)
        ...
    else:
        Path(wav_path).write_bytes(wav_bytes)
    if not ensure_crisp():
        return None, "Local speech recognizer is not available (missing CrispASR/Cohere files).", {}
    t0 = time.perf_counter()
    r = _crisp_client().post(
        f"http://127.0.0.1:{CRISP_PORT}/inference",
        files={"file": ("utterance.wav", wav_bytes, "audio/wav")},
        data={"language": "en", "response_format": "json"}, timeout=180.0)
    stt_ms = int((time.perf_counter() - t0) * 1000)
    ...
    data = r.json()
    text = str(data.get("text") or "").strip()
    # confidence gate: reject low-confidence silence hallucinations
    toks = [t for seg in (data.get("segments") or []) for t in (seg.get("tokens") or [])]
    confs = [float(t.get("confidence", 1.0)) for t in toks if str(t.get("text","")).strip() not in (",", ".", "!", "?")]
    conf = (sum(confs) / len(confs)) if confs else 1.0
    if text and conf < 0.35:
        return "", "", {"confidence": conf, "stt_ms": stt_ms, "rejected": "low_confidence"}
    return text, "", {"confidence": round(conf, 3), "stt_ms": stt_ms}
```

Notes:
- Better still: avoid writing temp files on the happy path entirely — pass `wav_bytes` straight in the multipart payload and delete `raw_path`/`wav_path` handling for WAV; keep the ffmpeg fallback for WebM/m4a.
- Module-level `httpx.Client(timeout=..., limits=...)` for connection reuse (and cache `_crisp_healthy` for 2–3 s or only call `ensure_crisp()` when the last known check is >5 s old).
- Return extra fields in `/api/transcribe` JSON: `{"ok":true,"text":...,"latency_ms":...,"stt_ms":...,"confidence":...,"audio_ms":...}` (existing clients ignore extras). On rejected low-confidence text return 422 same as empty with the existing "I didn't hear any words" error.
- Silence-only clip now returns 422 instead of hallucinated `"So, this is the first time."`.
- Do not change CrispASR launch flags for Phase 1. (Optional future: `--server-workers 2` costs ~1.2 GB RAM total with model copies, enables parallel partial preview without delaying final.)

### 5.3 Optional Phase 3 — interim partials

- Keep it **UI preview only**; never auto-execute partials.
- Simplest: server-side persistent subprocess wrapper around `crispasr --stream --stream-json --stream-step 500 --stream-final-on-silence-ms 300 --stream-partial-decode-ms 1200 -m <cohere> -l en -t 2 -np` keyed per utterance, or enable `--ws-port 29991` on the CrispASR server next restart and connect a browser/backend WebSocket proxy (`/api/stream`) that forwards PCM and relays `partial`/`final` JSON lines. Manage one utterance at a time; drop partials if a final `/api/transcribe` is in flight (single-worker contention). Throttle partial decodes (≥1000–1500 ms interval) and cap partial-tail seconds if supported in your build options. Display `Hearing…: <text>` via existing `showTranscript(partial, true)`, replace with final text, submit only final. Re-use final events where the CLI already emits `final` after silence to skip the extra server decode; if using `/api/transcribe` final instead, keep the 320 ms VAD final.
- True low-latency streaming would need an incremental-session backend (`nemotron`, `qwen3`, `vibevoice-streaming` are the backends with streaming support in this binary) — not installed; keep Cohere Nano as final recognizer for accuracy.

### 5.4 Optional TTS follow-up (realtime feel of replies)

- Replace per-request Python reload (`scripts/tts_piper.py`) with a warm persistent Piper worker (like `PiperTTS` in `voice-agent/local/tts.py`) or stream `/api/tts` chunks; measured current `/api/tts` 1.19–1.37 s for a short sentence, which dominates perceived reply latency after text arrives. Warm Piper should cut first-audio to ~100–250 ms.
- Keep one `AbortController` per `speakText` so barge-in and newer replies cancel stale TTS fetches (`ttsPlaying` should guard by request id, not just drop new messages).

## 6. Prioritized plan

**P0 — ship first (no service changes, biggest latency drop):**
1. `server.py`: sniff RIFF/WAVE 16 kHz mono s16; forward bytes directly to `/inference` without temp files/ffmpeg; persistent httpx client + health cache; add token-confidence gate (<0.35 mean) returning 422; add `stt_ms`/`confidence` to response. Keep existing ffmpeg fallback for non-WAV clients.
2. `app.js`: AudioWorklet 16 kHz capture; 20 ms RMS energy VAD with adaptive noise floor, 200 ms pre-roll, **320 ms silence** (250 ms while `waiting_approval`), trim to last speech +120 ms tail, build 16 kHz WAV blob locally, POST `utterance.wav`. Keep capture/stream persistent (no teardown between turns); serialize submits by utterance id, don't drop capture while transcribing.
3. **PTT**: hold Space (and optionally hold orb/mic) records + finalizes immediately on release; quick tap/click still toggles hands-free. Flush audio on manual stop.

Expected: speech-end→text ~0.75–0.9 s for 1.45 s commands (from ~1.7–1.85 s), PTT ~0.45–0.6 s, ~1.4–1.75 s for 4 s sentences; no silence hallucinations.

**P1 — conversation quality:**
4. Barge-in during TTS (echoCancellation already on; 120 ms sustained above max(0.05, floor*6) gate; pause/clear `<audio>`, abort TTS fetch, include pre-roll, allow speaking while `listening`).
5. Voice approval flow: auto-listen on `waiting_approval` (if permission already granted), 250 ms endpoint, clear subtitle prompt; ensures `submitCommand` fast path stays first.
6. Duplicate/sentence handling: dedupe repeated transcripts; one follow-up queue or clear busy subtitle; continuation-word pause extension (320→650 ms) when partial/context suggests more is coming.

**P2 — polish / optional:**
7. Warm streaming Piper TTS worker + `/api/tts` first-audio streaming (~1 s perceived reply gain).
8. Partial preview (Throttled CLI `--stream-json` or `--ws-port` on future restart, optional `--server-workers 2`; preview only, final via `/api/transcribe`). Only if UI "Hearing…" preview is desired; do not block P0 on it.
9. Re-measure with the same script (`/tmp/opencode/agent03-bench/bench.py`) and log client-side timings (speechEnd→upload→response) on `/api/transcribe`.

## 7. Verification checklist / targets

- Upload p1.wav to `/api/transcribe` returns `stt_ms` ≈ 0.35–0.65 s and `latency_ms` ≈ 0.40–0.70 s; no ffmpeg invoked for WAV.
- Pure-silence 1.5 s WAV returns 422 (no hallucinated text).
- Speech-end→text in browser console ≤ 0.9 s (p50) for ~1.5 s commands; PTT ≤ 0.6 s; approval state ≤ 0.85 s.
- TTS playback interrupted within ~200 ms of sustained user speech, and barge-in phrase transcribed including first word; no self-trigger from TTS speaker (AEC + gate).
- Mic stays warm across turns (second turn has no `getUserMedia` delay); Space hold finalizes on release; tapping Space/click still toggles hands-free; stopListening mid-speech flushes instead of dropping.
- 2 concurrent browser utterances do not interleave stale transcripts (utterance-id check); duplicate submission suppressed.
