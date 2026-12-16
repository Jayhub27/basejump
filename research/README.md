# Skydive Linux — R&D reports

Ten parallel R&D subagents investigated how to make Skydive Linux feel realtime. Each report is a point-in-time snapshot (written 2026-12-16 against the initial `91827a2` build) with measured benchmarks, prototypes and implementation guidance. Some recommendations were implemented afterwards; `README.md` in the project root describes the shipped behavior and current measurements. The largest wins implemented from these reports are listed at the end.

| # | Report | Focus | Headline finding |
| --- | --- | --- | --- |
| 01 | [agent-01.md](agent-01.md) | OpenCode Go fast transport | Direct streaming POST to OpenCode Go's OpenAI-compatible endpoint removes ~0.6–2 s of CLI/agent-bootstrap overhead; GPT-6 Luna compact multimodal prompt hit ~0.86 s median. |
| 02 | [agent-02.md](agent-02.md) | CDP screencast mirror | `Page.startScreencast` is damage-driven (~0 idle frames; ~35–42 fps during motion) vs a 0.7 fps screenshot poller; keep native viewport dimensions if feeding the planner coordinates; ack immediately and conflate to a latest-frame slot. Raw WebSocket is ~10 ms faster than Playwright's CDP session (optional upgrade). |
| 03 | [agent-03.md](agent-03.md) | Streaming/low-latency voice | Browser AudioWorklet 16 kHz PCM + ~320 ms adaptive VAD + 200 ms pre-roll + in-browser WAV cuts end-of-speech latency dramatically vs 950 ms silence + WebM/ffmpeg/recorder teardown; add push-to-talk, TTS barge-in and approval auto-listen. |
| 04 | [agent-04.md](agent-04.md) | Speculative/parallel planning | Persistent planner session, capture-ahead and DOM-quiescence waits cut a step from ~2.9 s to ~1.35 s in simulation; speculative next-turn planning adds gains mainly for long batches; 500 ms hard floor requires direct model transport and/or voice pre-warm. |
| 05 | [agent-05.md](agent-05.md) | DOM hybrid instant grounding | A 4–9 ms custom numbered DOM map (42–157 tokens) enables local click/fill/key/navigate primitives and verified macro flows; 2048 fast path ~466 ms, Mail draft to approval ~950 ms, 31/31 precision on 53 curated instructions with fallback to VLM. |
| 06 | [agent-06.md](agent-06.md) | Local/edge model routing | Local LLMs are not viable on this 2-vCPU VM (~4.4 tok/s text-only); the reflex layer should be CDP DOM/AX maps + deterministic macros, with cloud VLM for open-ended planning. |
| 07 | [agent-07.md](agent-07.md) | Realtime agent loop architecture | Full event-driven `RealtimeAgent` design: latest-frame-wins `FrameBroker`, cancellable `BrainCall`, live-bound approval target, goal-epoch fencing, single-flight action executor, coalescing broadcaster, watchdogs. Prototype simulation covers happy path through stale approval and Stop. |
| 08 | [agent-08.md](agent-08.md) | Latency benchmarks & targets | Defines measurable realtime budgets and a repeatable read-only benchmark: >=10 fps mirror, fresh frame <150 ms, TTFA <2.5 s, perceived step <500 ms, voice EOS→text <700 ms, active Stop <250 ms. Baseline exposed the 1.3 s poller, per-step screenshots and 950 ms VAD. |
| 09 | [agent-09.md](agent-09.md) | Safety at realtime speed | Current risk gate is label-based and approvals are not bound to state; proposes fresh <10 ms DOM/label/type/context classifier, fail-closed unknown gate, state-stamped approval binding, stale-plan invalidation, Stop fencing and audit logging for safe streaming/speculation. |
| 10 | [agent-10.md](agent-10.md) | Realtime UX & perceived latency | Defines the console's realtime feel: live mirror smoothness, click ripples/optimistic markers, decision-deck approval/voice rows, latency chips, steering, interim voice preview, debug timing toggle, accessibility and 720p/900p layout constraints. |

## What the shipped build implements from these reports

- **Screencast mirror** with latest-frame buffer, immediate CDP acks, SSE notifications, single-flight UI fetch coalescing, fresh-frame push on connect, idle-zero frames, and fallback poller (reports 02, 08).
- **Direct streaming planner** (OpenCode Go chat completions, GPT-6 Luna, early JSON parse, per-task session header) with persistent-session CLI fallback (reports 01, 04).
- **DOM observation map**, quiescence settling, `insert_text` for long text, mid-batch URL-change guard, and capture/frame reuse (reports 04, 05).
- **Local reflex router and curated 2048/Mail Lab macros** with real inputs, approval gate, live verification and planner fallback (reports 04, 05, 06).
- **Low-latency voice**: AudioWorklet PCM capture, adaptive VAD with pre-roll/tail trim, in-browser WAV direct to CrispASR, confidence gate, hold-Space push-to-talk, TTS barge-in, approval auto-listen, resident Piper worker and cache (reports 03, 07, 10).
- **Instant cancellation/Stop** with direct stream/task cancellation and immediate idle publication, plus cached health checks (reports 07, 08).
- **UI feedback**: mirror frame animation, action ripple at real click coordinates, transport/latency detail chips, dynamic model label, generic cloud privacy note (report 10).

## Ideas from the reports intentionally left for future work

- Speculative next-turn planning and execution pipelining (report 04/07); safe version requires world-version stamps and accept-rate gating.
- Raw stdlib WebSocket CDP transport instead of the Playwright CDP session for higher mirror fps/lower CPU (report 02).
- Streaming partial ASR preview / interim transcript and continuation-aware endpointing (report 03).
- Broader local intent parser coverage beyond curated Lab flows (report 05, parser prototype).
- Bound/state-stamped approvals, fail-closed risk classifier, audit log and cross-origin hardening (report 09).
- Decision-deck approval UI with countdown auto-cancel, `/api/steer` / tag queue, token-streaming thoughts, waveform and timing debug overlay (report 10).
- Full event-driven `RealtimeAgent` inbox with drift/thumbnail validation and speculative frame broker (report 07).

## Notes

- Reports are snapshots of their investigation time; some benchmark baselines refer to the original `91827a2` build. See the root [README](../README.md#verified-runs-2026-12-16-updated-build) for post-implementation numbers.
- No credentials are included in these reports. Prototype scripts mentioned in the reports live in `/tmp/opencode/rd/` on the build VM and are not part of the repository.
