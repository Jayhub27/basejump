# Agent 01 — Fastest model transport for Skydive Linux

**Status:** research complete, no project files changed.  
**Scope:** OpenCode Go transport/auth, prompt and image optimization, streaming, persistent sessions, model choice.  
**Date:** 2026-12-16  
**Benchmark scripts:** `/tmp/opencode/rd/agent-01/` (`bench.py`, `bench_persist.py`, `cli_bench.py`, `ws_bench.js`, `ws_multi.js`).

---

## TL;DR — prioritized recommendation

1. **Replace the per-decision `opencode run` subprocess with a direct HTTP streaming call to OpenCode Go**, using `gpt-6-luna` and a compact vision prompt.
   - Endpoint: `POST https://opencode.ai/inference/go/openai/v1/chat/completions`
   - Auth: existing `~/.local/share/opencode/auth.json` → `["opencode"]["key"]` (`oc_…`), sent as `Authorization: Bearer <key>`.
   - Required extra headers: `x-opencode-session` (stable per task) and a truthful custom `User-Agent`. Without a custom UA, Cloudflare returns `403 error code: 1010`; without the session header, Go returns `400 MissingSessionID`.
   - Use `stream: true`, `stream_options: {"include_usage": true}`, `max_tokens: 120–160`, `temperature: 0`.
   - Expected: **median ~0.86 s** time-to-final-JSON, **~0.73 s** to first content token, **~0.40 s** TTFB on a warm `httpx.AsyncClient`; p95 in the main 5-run set was ~1.2 s (occasional provider-load outliers reached 1.5–1.9 s). This replaces the current **~1.3–2.5 s** CLI path (observed 0.90–3.83 s, with occasional tool-call second turns).
2. **Keep the existing CLI as fallback only**, not in the hot path. The CLI adds process startup, local server/session bootstrap, MCP/tool schemas, and an agent loop; it also occasionally chooses a tool call and spends a whole extra model turn.
3. **Do not disable reasoning for GPT-6 Luna.** `reasoning_effort: "none"` was faster to first token in some runs but produced multiple JSON objects and malformed decisions in 2/3 calls. Default reasoning produced one valid object in every compact-prompt run.
4. **Use `gpt-6-luna` as primary**, `deepseek-v4.1-flash-fast` with `reasoning_effort: "low"` as the speed/privacy fallback. GPT-6 was both faster and cheaper per decision in these tests; DeepSeek Flash has 0-day retention if screenshot privacy is the priority.
5. **Optional later optimization:** persistent OpenAI Responses **WebSocket** transport (`wss://…/responses`) gave a median ~0.77 s total and ~0.36 s first event, but the server closed the socket after ~3 responses in every test, requiring reconnect/pool logic. The HTTP SSE path is simpler and nearly as fast; do it first.
6. **Do not route the planner through the local OpenCode service.** It works (`127.0.0.1:49374`, Basic auth), but it carries the full OpenCode agent context: one exported session showed **11,275 cache-write tokens** vs **1,473 prompt tokens** for the direct compact call, plus tools and session lifecycle. It is useful for debugging/timings, not for minimum latency.

---

## 1. What is currently happening

`brain.py` invokes:

```text
~/.opencode/bin/opencode run \
  -m opencode-go/deepseek-v4.1-flash-fast \
  --format json --title skydive-linux-step \
  --file /tmp/opencode/skydive_step.jpg <prompt>
```

That means every decision pays for:

- spawning the OpenCode CLI process,
- connecting to the background OpenCode service (`127.0.0.1:49374`),
- creating a new session (new session per step, as observed),
- loading/bootstrapping the agent, instructions, tools/MCP schemas,
- reading the screenshot file and attaching it,
- one or more model turns,
- parsing JSON events from the CLI.

The model call itself is not the bottleneck. In one measured CLI session the server-side assistant message reported:

```json
"time": {
  "created":   1797404810326,
  "firstToken":1797404811083,
  "streamed":  1797404811397,
  "completed": 1797404811402
}
```

That is **757 ms to first token** and **1.32 s to complete** server-side; the CLI wall time was ~1.45 s. Cold CLI runs were much worse (1.6–6.9 s) because of process/server/MCP bootstrap. Removing the CLI removes that tax.

The local service uses the provider setting `transport: "websocket"` for OpenCode Go, so the CLI path is already using a lower-overhead transport internally; but it pays for the full agent context and session machinery. Direct HTTP is the practical clean path.

---

## 2. Measured latency

All times are wall-clock from the client immediately before the HTTP request / process spawn. Benchmark image: `/tmp/opencode/rd/agent-01/sample.jpg`, a real 1408×777 Skydive Notes screenshot (25 KB). Goal: “Create a new note titled Groceries with body Milk and eggs, then save it.” Correct first action was a click around `(122, 93)`.

Provider load varied during testing (other R&D agents were running), so ranges and medians are shown; treat cold-start outliers separately.

| Path | Model / prompt | n | TTFB | First content | First valid JSON | Total | Notes |
|---|---|---:|---:|---:|---:|---:|---|
| CLI one-shot (current) | `deepseek-v4.1-flash-fast`, full `build_prompt` | 3 | — | 0.85–3.80 s | — | **0.90–3.83 s** (median 1.86 s) | One run invoked a tool and needed a second model turn (3.83 s). |
| CLI one-shot | `gpt-6-luna`, full prompt | 3 | — | 1.24–1.32 s | — | **1.29–1.38 s** (median 1.33 s) | Stable, but still process/session overhead. |
| CLI persistent `--session` | `gpt-6-luna`, full prompt | 2 | — | 1.50–1.65 s | — | **1.63–2.30 s** | Reusing an OpenCode session did not remove CLI/server startup; one run duplicated the text part. |
| **Direct HTTP SSE** | **`gpt-6-luna`, compact prompt** | **5** | **0.34–0.54 s** | **0.60–1.15 s** | **0.72–1.15 s** | **0.76–1.19 s** (median **0.86 s**) | Persistent `httpx.AsyncClient`; cached prompt in these runs. |
| Direct HTTP SSE, new image | `gpt-6-luna`, compact | 3 | — | — | — | **0.80–1.33 s** | First call with a different screenshot is ~0.81 s; no cache needed for speed. |
| Direct HTTP non-stream | `gpt-6-luna`, compact | 3 | 1.13–1.53 s | — | 1.13–1.53 s | **1.13–1.53 s** | Streaming is faster **and** lets us parse early. |
| Direct HTTP SSE | `deepseek-v4.1-flash-fast`, compact, `reasoning_effort:"low"` | 3 | — | 0.55–4.62 s | — | **0.55–4.72 s** (warm 0.55–0.62 s) | Fast when warm; first call had a 4.7 s cold spike. |
| Direct HTTP SSE | `deepseek-v4.1-flash-fast`, compact, default | 4 | — | — | — | **0.67–2.80 s** (median ~1.00 s) | More reasoning and more variance than GPT-6. |
| **Persistent WebSocket** | `gpt-6-luna`, compact | 3 | — | 0.53–0.94 s | 0.65–0.94 s | **0.68–0.94 s** (median **0.77 s**) | Connection open 0.10–0.36 s; first event 0.28–0.43 s. Server closed after ~3 responses. |
| Local OpenCode session | `gpt-6-luna`, compact image | 1 | — | 0.76 s (server) | — | 1.32 s server-side | Full agent/tool context; CLI wall ~1.45 s. Not recommended for hot path. |

Important: direct HTTP timings **exclude screenshot capture and JPEG encode** (which the current loop pays anyway). They also exclude writing `skydive_step.jpg` and CLI file attachment. End-to-end improvement will therefore be larger than the model-only table suggests.

### Model screen (same image/prompt, direct SSE, 2 calls each unless noted)

| Model | Total (2 calls) | Comment |
|---|---:|---|
| **`gpt-6-luna`** | **0.83–1.02 s** | Fastest consistent; correct click; cheapest per call despite more image tokens. |
| `glm-5.3-flash` | 1.58–2.58 s | Correct, but ~2× slower. |
| `minimax-m3.1-flash` | 1.81–2.10 s | Correct; heavy reasoning tokens. |
| `claude-haiku-5-5` | 1.42–1.83 s | Correct; 30-day retention; more expensive output. |
| `qwen3.8-flash` | 2.73–3.39 s | Correct; slower. |
| `mimo-v2.6-flash` | 3.54–5.08 s | Slow. |
| `hy4-flash` | 3.52–4.57 s | Slow. |
| `deepseek-v4.1-flash` (base) | 5.03–5.24 s | Much slower than the `-fast` SKU. |
| `gemini-4-argon` | 3.73–4.89 s | Slow, and returned `y=119` instead of ~93 in this test. |
| `deepseek-v4.1-flash-fast` (low effort) | 0.55–0.62 s warm, 4.72 s first | Fastest warm, but unacceptable cold spike and less consistent. |

`-fast` is part of the **model ID**, not a CLI flag: `deepseek-v4.1-flash-fast` is the throughput-oriented SKU; `deepseek-v4.1-flash` is cheaper per token but was ~5 s in these tests.

### Prompt/image effects

| Condition | Prompt tokens | Observed total | Conclusion |
|---|---:|---:|---|
| GPT-6, 1408×777, compact prompt | 1,473 | 0.83–1.19 s (typ.) | Default choice. |
| GPT-6, 1408×777, full `build_prompt` | 2,122 | 0.93–0.98 s warm; 2.49 s cold; occasional multi-object | Compact is cheaper and more reliable. |
| GPT-6, 1408×777, minimal prompt | 1,465 | 0.82–1.30 s | Only 8 tokens less than compact; not worth reduced context. |
| GPT-6, 1024×565, q55/q75 | 844 | 0.84–1.29 s | 43% fewer image tokens; no consistent latency win, but cost/bandwidth win. |
| GPT-6, 704×388, q55 | 495 | 0.76–0.83 s | 66% fewer tokens; slightly better total; usable for coarse UI, risk for small targets. |
| GPT-6, 1408×777, q45/q55/q85 | 1,473 | 0.8–1.9 s spread | Same token count; no reliable quality effect on latency. Use q55–70 for smaller upload/encode. |
| DeepSeek fast, 1408×777, compact | 848 | 0.55–4.7 s | Different vision tokenizer; fewer tokens, but cold-spike risk. |
| CLI/OpenCode agent session | **11,275 cache-write tokens** | 1.3–3.8 s | ~7.7× the direct prompt context; tools and agent instructions dominate. |

**Image-quality takeaway:** dimensions matter for token count; JPEG quality mostly matters for bytes/encode/upload, not model tokens. Use q55–70. Do not downscale without updating the prompt’s stated dimensions and scaling returned coordinates back to the browser’s real pixels.

---

## 3. Direct OpenCode Go API contract (tested)

### Auth

Read the existing key without exposing it:

```python
import json
from pathlib import Path

key = json.loads(
    (Path.home() / ".local/share/opencode/auth.json").read_text()
)["opencode"]["key"]          # value is personal API key, starts oc_
```

The key is static in `auth.json`; there is no OAuth refresh step needed for this path. `OPENCODE_API_KEY` can be used as an environment fallback, but it is not currently set on this machine. For orientation without exposing values: `auth.json` top-level keys are `google`, `openrouter`, `cloudflare-workers-ai`, and `opencode`; Go uses `opencode.key`. `account.json` has active google/openrouter accounts only, so do not look there for the Go credential.

### Request

```http
POST https://opencode.ai/inference/go/openai/v1/chat/completions
Authorization: Bearer <OPENCODE_API_KEY>
Content-Type: application/json
User-Agent: skydive-linux/1.0
x-opencode-session: skydive-<stable-task-id>
# optional, not required in testing:
# x-opencode-org-id: <workspace id from /api/config>
```

```json
{
  "model": "gpt-6-luna",
  "messages": [
    {
      "role": "user",
      "content": [
        {"type": "text", "text": "<compact prompt>"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,<...>"}}
      ]
    }
  ],
  "max_tokens": 140,
  "temperature": 0,
  "stream": true,
  "stream_options": {"include_usage": true}
}
```

Notes:

- `x-opencode-session` is **required** for chat traffic. Missing it returns:
  `400 {"type":"error","error":{"type":"MissingSessionID", ...}}`
  Any stable string works; use one per Skydive task so routing/caching has affinity.
- A custom UA is **required**. Default `Python-urllib`/generic SDK UA gets Cloudflare `403 error code: 1010`. `skydive-linux-research/0.1` worked; use a real project UA in production.
- `x-opencode-org-id` is optional; a request without it succeeded. OpenCode sends the workspace ID from `/api/config`; include it if you want to match OpenCode’s routing exactly, but do not hard-code it.
- `stream_options.include_usage` is optional for the decision but useful for telemetry/cost. The final SSE chunk carries `usage`.
- `max_tokens` works; `max_completion_tokens` was not needed in these tests.
- A generic HTTP client must reuse connections; creating a new client per step pays another TCP/TLS setup (~40–100 ms in these runs).

### Streaming response

Standard OpenAI SSE:

```text
data: {"id":"chatcmpl-...","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}

data: {"id":"chatcmpl-...","choices":[{"index":0,"delta":{"content":"{\"thought\":"},"finish_reason":null}]}

...

data: {"id":"chatcmpl-...","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{...}}

data: [DONE]
```

Read only:

- `choices[0].delta.content` — the JSON decision.
- `choices[0].finish_reason` — `stop` / `length`.
- `usage` — final chunk (if requested).
- DeepSeek fast may emit `delta.reasoning_content`; ignore it for action parsing.
- GPT-6 Luna reports `usage.completion_tokens_details.reasoning_tokens` but does not stream reasoning text in this setup.

### Tested error modes

| Situation | Observed |
|---|---|
| Missing `x-opencode-session` | `400`, `MissingSessionID`, request not routed. |
| Generic/default Python UA | Cloudflare `403 error code: 1010`; no JSON body. |
| Missing/invalid key | 401 (Go docs); do not retry blindly. |
| No Go entitlement / privacy region block | 403 `EntitlementError` (Go docs); check workspace privacy/regions. |
| Valid request, no header org id | 200; org header optional. |
| `reasoning_effort:"none"` on GPT-6 | 200, but often multiple JSON objects; not safe. |

---

## 4. Minimal Python async client

This is implementation-ready for `brain.py`; replace the CLI invocation in the hot path, keep the old `_invoke` as fallback.

```python
"""Direct OpenCode Go streaming vision client (compact)."""
from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from pathlib import Path

import httpx

AUTH_FILE = Path.home() / ".local/share/opencode/auth.json"
GO_URL = "https://opencode.ai/inference/go/openai/v1/chat/completions"
PRIMARY_MODEL = "gpt-6-luna"
FALLBACK_MODEL = "deepseek-v4.1-flash-fast"


def opencode_key() -> str:
    return json.loads(AUTH_FILE.read_text())["opencode"]["key"]


def build_compact_prompt(goal: str, url: str, title: str, w: int, h: int,
                         history: list[str]) -> str:
    recent = history[-6:]
    hist = "\n".join(f"- {x[:180]}" for x in recent) if recent else "(none yet)"
    return f"""You are Skydive, a browser computer-use agent.
Screenshot: {w}x{h} pixels. Coordinates are pixels from the top-left of THIS screenshot.
Goal: {goal}
Page: {url} — {title}
Recent steps:
{hist}

Reply with EXACTLY ONE JSON object and stop immediately. No markdown, no second object.
Working:  {{"thought":"one short sentence","actions":[{{"type":"click","x":123,"y":456}}]}}
Finished: {{"done":true,"summary":"one short sentence with visible facts"}}
Allowed actions: click, double_click, right_click, move, drag, scroll, type, key,
navigate, wait, go_back, reload. Max 4 actions. Click a field before typing.
Use 1-2 actions and look again on unfamiliar pages."""


class DirectGoPlanner:
    def __init__(self, session_id: str | None = None):
        self.key = opencode_key()
        self.session_id = session_id or f"skydive-{uuid.uuid4().hex}"
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=2.0, read=12.0, write=5.0, pool=2.0),
            limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=300.0),
            headers={
                "Authorization": f"Bearer {self.key}",
                "User-Agent": "skydive-linux/1.0",
                "x-opencode-session": self.session_id,
            },
        )
        self._active = None
        self.last_metrics: dict = {}

    async def aclose(self):
        await self.client.aclose()

    async def cancel(self):
        task = self._active
        if task and not task.done():
            task.cancel()

    async def decide(self, *, goal: str, shot_path: str, width: int, height: int,
                     url: str, title: str, history: list[str]) -> dict:
        prompt = build_compact_prompt(goal, url, title, width, height, history)
        image_b64 = base64.b64encode(Path(shot_path).read_bytes()).decode()
        body = {
            "model": PRIMARY_MODEL,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {
                        "url": "data:image/jpeg;base64," + image_b64
                    }},
                ],
            }],
            "max_tokens": 140,
            "temperature": 0,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        t0 = time.perf_counter()
        ttfb = ttft = first_json = None
        buf: list[str] = []
        usage = None
        finish = None
        self._active = asyncio.current_task()
        try:
            async with self.client.stream("POST", GO_URL, json=body) as resp:
                if resp.status_code != 200:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    raise RuntimeError(f"OpenCode Go HTTP {resp.status_code}: {raw[:300]}")
                async for line in resp.aiter_lines():
                    now = time.perf_counter()
                    if ttfb is None:
                        ttfb = now
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        ev = json.loads(data)
                    except Exception:
                        continue
                    if ev.get("usage"):
                        usage = ev["usage"]
                    for ch in ev.get("choices") or []:
                        if ch.get("finish_reason"):
                            finish = ch["finish_reason"]
                        delta = ch.get("delta") or {}
                        text = delta.get("content")
                        if not text:
                            continue
                        if ttft is None:
                            ttft = now
                        buf.append(text)
                        candidate = "".join(buf).strip()
                        try:
                            obj = json.loads(candidate)
                        except Exception:
                            continue
                        if isinstance(obj, dict):
                            first_json = now
                            # Closing the stream context cancels the tail.
                            # normalize_decision is defined in this module; if this
                            # client is split into another file, import it from brain.
                            decision = normalize_decision(obj)
                            if decision is not None:
                                total = time.perf_counter() - t0
                                self.last_metrics = {
                                    "ttfb_ms": int((ttfb - t0) * 1000),
                                    "ttft_ms": int((ttft - t0) * 1000),
                                    "first_json_ms": int((first_json - t0) * 1000),
                                    "total_ms": int(total * 1000),
                                    "prompt_tokens": (usage or {}).get("prompt_tokens"),
                                    "cached_tokens": ((usage or {}).get("prompt_tokens_details") or {}).get("cached_tokens"),
                                    "finish": finish,
                                }
                                return decision
            raise RuntimeError("planner emitted no valid JSON")
        except asyncio.CancelledError:
            raise
        finally:
            if self._active is asyncio.current_task():
                self._active = None
```

Integration notes:

- Import `normalize_decision` from `brain.py` (same module) or move it to a shared helper to avoid a circular import.
- In `Brain.decide`, call `DirectGoPlanner.decide` first; on `Exception`/timeout, fall back to the existing `_invoke` CLI once.
- Keep `last_latency_ms` = `last_metrics["total_ms"]` so the UI keeps working.
- On Stop, call `await planner.cancel()` as well as the CLI fallback cancel.
- Reuse one planner/httpx client for the process; do not create one per step.
- If using a 1024-wide screenshot, pass the **sent** width/height and scale click/move/drag coordinates back by `original/sent` before executing.

---

## 5. Prompt optimization details

1. **Compact prompt beats the full `build_prompt`.**
   - Full GPT-6 prompt: 2,122 tokens; compact: 1,473; minimal: 1,465.
   - Warm latency is similar, but cold/tail latency is worse with the full prompt, and the full prompt produced occasional multi-object replies.
   - Keep only the few lines that affect the current decision. Lab-app URLs can be a one-line hint, or omitted when the current page is already Lab.

2. **One decision per response.**
   - Add: “Reply with EXACTLY ONE JSON object and stop immediately.”
   - Cap `max_tokens` at 120–160. Observed successful decisions are ~43–50 completion tokens, ~12–20 reasoning tokens.
   - Parse the first complete object and close the stream; this avoids paying for a second object the model may append.

3. **History is cheap text but not free.**
   - Last 6 actions, each truncated to ~180 chars, is enough; current code keeps 24. The model sees the screenshot, so verbose results are redundant.
   - Keep goal/url/title, not the full page text or DOM.

4. **Do not set `reasoning_effort` for GPT-6 Luna.**
   - Default produced one valid object in all compact-prompt runs.
   - `none` produced 2/3 multi-object replies and no first-object discipline.
   - `low` was similar to default, not consistently faster; leave it unset.
   - If using DeepSeek fast as fallback, `reasoning_effort: "low"` cut warm calls to ~0.55–0.62 s, but first call had a 4.7 s cold spike.

5. **Stable session header.**
   - Use one `skydive-<uuid>` per task (not per step). The session header is required and is used for routing/cache affinity. Creating a new OpenCode session per step, as the CLI does, is unnecessary.

6. **Prompt/image order.**
   - Put the static instructions first, then dynamic goal/history/page, then the image. In these tests, cache hits occurred only when the full prompt+image were identical (`cached_tokens` 1,470/1,473); changing the screenshot produced `cached_tokens: 0`. Plan for cache misses every step. Put text first anyway; it is the correct structure and helps if the provider later supports cross-image prefix caching.

7. **No tools/system prompt.**
   - Direct chat completions sends no OpenCode tool schemas and no agent instructions. The CLI session was ~11,275 tokens of agent context vs 1,473 direct. This is the single biggest context reduction.

---

## 6. Image optimization

- **1408×777** → 1,473 GPT-6 prompt tokens, ~25–50 KB JPEG.
- **1024×565** → 844 tokens (−43%), ~12–15 KB q55–75; recommended default if cost/bandwidth matter.
- **704×388** → 495 tokens (−66%), ~7–9 KB; 0.76–0.83 s observed; best for coarse pages/large targets, risky for small buttons and small text.
- **JPEG quality 45–85 at the same dimensions** did not change token count; latency differences were dominated by provider variance. Use **q55–70** to reduce encode/upload without hurting the model.
- If downscaling:
  - Put the **sent** dimensions in the prompt.
  - Scale returned `x/y/x1/y1/x2/y2` by `original_w/sent_w` and `original_h/sent_h`.
  - Do not scale keyboard, type, navigate, or wait actions.
  - Validate a few steps before enabling globally; a 704-wide screenshot can make small form fields ambiguous.

---

## 7. Streaming: what early parsing buys

- HTTP SSE first content token: ~0.60–1.15 s; first valid JSON: ~0.72–1.15 s; final total: ~0.76–1.19 s.
- Non-stream total: ~1.13–1.53 s. Streaming is **faster end-to-end**, not just earlier.
- Parsing and returning at the first complete JSON object saves ~40–80 ms and prevents extra output tokens. In the current architecture, that means the action can start executing before the provider sends `finish_reason`/usage.
- Do not dispatch partial JSON. Parse only a complete object; use the existing `strip_to_json`/`normalize_decision` validation (action type allowlist, max 6 actions).
- If the model emits two concatenated objects, take the first complete object and close; the existing parser already does that, but early close avoids paying for the second.

---

## 8. CLI and local OpenCode service internals

### CLI

- `opencode run` starts a CLI process that talks to the background service `opencode serve --service --hostname 127.0.0.1` on port **49374**.
- The service is protected by HTTP Basic auth: username `opencode`, password in `~/.config/opencode/service.json` (`password`). The CLI handles this automatically. Do not copy the password into project code or logs.
- The CLI path includes agent selection (`build` by default), tool definitions, MCP server connections, and a new session. Observed events include `step_start`, `text`, `tool_use`, `step_finish`; a `tool_use` run took 3.8 s because it needed a second model turn.
- Persistent `opencode run --session <id>` did not help: 1.63–2.30 s; one run duplicated the text part. The overhead is the process/server/agent path, not session creation alone.

### Local HTTP API (for debugging, not hot path)

Authenticated examples (replace placeholders; never commit the password):

```http
GET  /api/config
GET  /api/model
GET  /api/provider
GET  /api/session
POST /api/session                       {"title":"...","directory":"..."}
POST /api/session/{sessionID}/prompt    {"text":"..."}
GET  /api/session/{sessionID}/message
GET  /api/event                         (SSE)
```

- `POST /api/session/{id}/prompt` returns immediately with a user message; generation is asynchronous. Assistant messages returned by `/api/session/{id}/message` include `time.firstToken`, `time.streamed`, and `time.completed`.
- The exact image attachment shape observed in exported sessions is `files: [{data, mime, source:{type:"inline"}, name}]`; verify before depending on it. The prompt route requires at least `{"text": ...}`.
- The local service is useful for instrumentation (server-side token timing, session export, provider metadata), but it does not let us drop the agent/tool context. The direct Go API is the correct hot path.

### OpenCode Go provider metadata

From `/api/config` and `/api/model`:

- Base URL: `https://opencode.ai/inference/go/openai/v1`
- Chat completions: `/chat/completions`
- Provider transport: `websocket` (OpenCode’s own client uses the Responses WebSocket)
- `gpt-6-luna`: vision, reasoning, OpenAI Responses package; input $0.10/M, output $0.50/M, cache read $0.01/M, 30-day retention.
- `deepseek-v4.1-flash-fast`: vision, reasoning variants low/high/max; input $0.30/M, output $1.20/M, cache read $0.006/M, 0-day retention.
- `deepseek-v4.1-flash`: cheaper base SKU, but ~5 s in these tests; not a speed choice.

---

## 9. Optional WebSocket transport

OpenCode already uses an OpenAI Responses WebSocket pool. We tested the same endpoint directly with Node’s `ws` (the `ws` module is available under the cached `@subrouter/opencode` package; no new package installed).

```http
WSS wss://opencode.ai/inference/go/openai/v1/responses
Authorization: Bearer <OPENCODE_API_KEY>
OpenAI-Beta: responses_websockets=2026-02-06
User-Agent: skydive-linux/1.0
x-opencode-session: skydive-<stable-task-id>
```

```json
{
  "type": "response.create",
  "model": "gpt-6-luna",
  "input": [{
    "role": "user",
    "content": [
      {"type": "input_text", "text": "<compact prompt>"},
      {"type": "input_image", "image_url": "data:image/jpeg;base64,<...>"}
    ]
  }],
  "store": false,
  "max_output_tokens": 140
}
```

Observed events: `response.created`, `response.output_text.delta`, `response.output_item.done`, `response.completed`; text at `delta`, response id `resp_ws_…`.

Results:

- First call including connect: 0.82–0.94 s total; first event 0.28–0.43 s; first content 0.53–0.94 s.
- Reused socket: 0.68–0.77 s total (median 0.77 s), ~0.1 s better than HTTP SSE medians.
- The server closed the socket after **~3 `response.create` requests** (close code 1005) in both multi-call tests. A production pool must reconnect/rotate on close; OpenCode’s adapter handles `websocket_connection_limit_reached`.
- `previous_response_id` incremental turns worked for a new image but increased input tokens to 2,977 and showed no latency win. A text-only incremental request got stuck in reasoning and ended incomplete at the token cap. Do not use incremental context for independent browser decisions; send full compact prompt+image per step.
- The WebSocket path requires a Python websocket client or a Node sidecar; the HTTP SSE path is much simpler and already achieves ~0.86 s median. Treat WS as phase 2 only if measured p50 needs another ~100 ms.

---

## 10. Fallback behavior

Recommended state machine:

```mermaid
flowchart TD
  A[Decision needed] --> B[Direct HTTP SSE<br/>gpt-6-luna, compact prompt]
  B -->|valid JSON| C[Return action]
  B -->|timeout / network / 5xx| D[Retry once<br/>new session header]
  D -->|valid JSON| C
  D -->|still failing| E[CLI fallback<br/>existing _invoke]
  B -->|400 MissingSessionID| F[Fix header; fail loudly]
  B -->|401 / 403| G[Auth/entitlement error<br/>try CLI fallback, then surface]
  B -->|429| H[Short backoff, retry once<br/>then DeepSeek fast or CLI]
  B -->|invalid JSON| I[Retry once with strict<br/>one-object suffix; then CLI]
  E -->|success| C
  E -->|failure| J[BrainError; UI error]
```

Rules:

- **Do not retry after user cancellation.** Close the stream/task immediately.
- **401/403:** log the status and a short provider message; fallback CLI may use the same key and fail too, so surface a useful error if it does.
- **429:** sleep ~0.5 s, retry once; then fall back to `deepseek-v4.1-flash-fast` or CLI.
- **Cloudflare 1010:** always set a truthful custom UA; retrying with the same generic UA will not help.
- **Timeout:** use connect 2 s / read 12 s; a 3 s first-token watchdog is enough. The current 65 s planner timeout is far too long for interactive use.
- **Invalid JSON:** one retry with a suffix such as “Your previous reply was not one JSON object. Reply with exactly one object now.”; then CLI.
- **Stream disconnect:** retry once with a fresh session header and full body; then CLI.
- Keep the CLI fallback on a rare path; do not reintroduce it into every step.

---

## 11. Integration plan for `brain.py`

1. Add `DirectGoPlanner` (or a `DirectBrain` helper) in `brain.py`.
2. In `Brain.__init__`, create one planner and one `httpx.AsyncClient`; keep the existing CLI fields for fallback.
3. In `Brain.decide`:
   - Build the compact prompt (new `build_compact_prompt`).
   - Call `planner.decide` with the current screenshot path, dimensions, URL, title, and short history.
   - On success, set `last_latency_ms` from `planner.last_metrics["total_ms"]`, return the decision.
   - On failure, log the reason and call the existing `_invoke` once with the full prompt; keep current retry/JSON parsing.
4. In `Brain.cancel`, cancel the direct task and close the active response; also keep the existing CLI terminate path.
5. In `Agent.startup`/shutdown, close the planner client cleanly.
6. Add metrics to the log detail or state: `ttfb_ms`, `ttft_ms`, `first_json_ms`, `total_ms`, `prompt_tokens`, `cached_tokens`, `model`. This makes regressions visible in the UI without changing behavior.
7. Keep the direct path feature-flagged via env, e.g. `SKYDIVE_TRANSPORT=direct|cli` and `SKYDIVE_MODEL=gpt-6-luna`, so it can be reverted instantly.

Suggested env defaults:

```text
SKYDIVE_MODEL=gpt-6-luna
SKYDIVE_TRANSPORT=direct
SKYDIVE_DIRECT_TIMEOUT=12
SKYDIVE_FIRST_TOKEN_TIMEOUT=3
SKYDIVE_IMAGE_WIDTH=1408      # or 1024 for cost/speed
SKYDIVE_IMAGE_QUALITY=65
```

---

## 12. Risks and limitations

- **Small samples / shared machine.** 2–5 calls per condition, with other R&D agents running. Provider-side cold starts and load produced 1.5–4.7 s outliers. Medians are more useful than individual runs.
- **Endpoint contract.** The direct Go API is documented for OpenCode Go and the model metadata confirms the base URL and packages, but the exact chat-completions translation for every model is a provider implementation detail. Keep the CLI fallback; pin the model ID and monitor HTTP status/error bodies.
- **Retention/privacy.** GPT-6 Luna has 30-day retention per the Go privacy table; DeepSeek V4.1 Flash is listed as 0-day (ZDR agreement renewed monthly). Browser screenshots can contain sensitive data. Choose GPT-6 for speed, DeepSeek fast when 0-day retention is required, and document the choice.
- **Coordinate accuracy.** GPT-6 was accurate on the tested Notes button (`x≈119–128`, `y≈93–94` vs a ~122,93 target) and on the Lab home “Open Notes” card (`x≈1030–1039`, `y≈524`). Downscaling to 704 preserved this large-target accuracy but was not tested on small form controls. Validate 1024/704 before making either the default.
- **Prompt caching is not a latency guarantee.** Identical prompt+image repeatedly hit 1,470 cached tokens; changed screenshots showed 0 cached tokens. GPT-6 was still ~0.8 s with cache 0, so do not design around cache hits.
- **No project files changed.** Only this report and `/tmp` benchmark scripts were written. The live Skydive services and browser were not restarted.

---

## 13. Bottom line

The fastest reliable path is **direct HTTP SSE to `gpt-6-luna` with a compact prompt, a reused `httpx.AsyncClient`, a stable `x-opencode-session`, and early JSON parsing**. It removes the CLI/local-agent tax and the OpenCode tool context, cuts the decision to roughly **0.8–0.9 s median** (vs **1.3–2.5 s** today), keeps JSON reliability high, and is cheaper per decision than the current DeepSeek fast setup despite GPT-6’s larger image token count. Keep the CLI as a fallback and revisit the WebSocket pool only if another ~100 ms is worth the extra moving parts.
