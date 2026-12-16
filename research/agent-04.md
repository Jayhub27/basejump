# R&D 04 — Hiding Model & I/O Latency with Speculative / Parallel Planning and Streaming Execution

Scope: make Skydive Linux *feel* realtime on top of the current sequential loop
(`agent.py` screenshot → `brain.decide` via `opencode run` → execute ≤6 actions → repeat).
No services were stopped/restarted and no project files other than this report were changed.
Simulation: `/tmp/opencode/rd/agent-04/sim.py` (seeded, 20k trials/scenario).

---

## 0. TL;DR

1. **The single biggest, zero-risk win is a persistent planner session.** Measured on this
   machine: fresh `opencode run` with a screenshot = **1553 ms**; continuing the same session
   with the next screenshot = **829 ms** (~-720 ms/step). Of that 829 ms, ~600 ms elapses
   *before* `step_start` (CLI spawn + prefill), only ~190 ms is model generation.
2. **Capture-ahead + quiescence waits + removing duplicate captures** cut a 1-action step from
   **2.9 s → 1.35 s p50**, and a 6-key batch step from **1.0 s → 0.38 s p50**. No speculative
   execution required; purely scheduling + replacing fixed `sleep()`s in `Computer.execute`
   with DOM-quiescence waits.
3. **Speculative next-turn planning** is only as good as the execution time it overlaps.
   It shines when the batch is long (typing, 12-key batches) or when the model call gets
   shorter: same-view 12-key batches → **step 115 ms, cross-turn gap 218 ms p50**.
   For short batches (one click + type) the model call still dominates: gap ≈ 700 ms.
4. **Fast-path macros / router + verified plan cache** give **TTFA 45 ms, step 111 ms p50**,
   whole Lab Mail compose+send in ~1.0 s with zero model calls — while every action still
   passes through `assess_risk` and the approval gate.
5. **Honest <500 ms claim:**
   - Cold free-form **text** command from idle floors at **~0.95 s TTFA** (830 ms model + frame)
     without further work. The path below 500 ms is the **OpenCode server HTTP API** (removes
     ~600 ms CLI spawn; assume ~400 ms calls) + a **screencast frame cache** → TTFA ~0.49 s
     and mutate-turn gap ~0.51 s. This is the #1 follow-up probe.
   - Cold **voice** commands get under 500 ms by pre-warming the planner on partial ASR
     during speech (plan already ready when final transcript lands).
   - Every turn after the first, and every batch/typing/same-view turn, drops well below
     500 ms via adaptive batching + speculation.
6. **Recommended build order:** (1) persistent session + remove duplicate captures + quiescence
   waits; (2) capture-ahead turn pipeline with frame-world versioning; (3) adaptive batching +
   speculation for same_view turns; (4) fast-path router/macros for Lab apps; (5) voice partial
   pre-warm. Probe the OpenCode server API in parallel.

---

## 1. What was measured (2026-12-15, live probes)

| Probe | Result |
|---|---|
| CDP `page.screenshot(jpeg, q=74)` ×5 | 136.6, 90.5, 209.1, 157.1, 131.8 ms (≈55 KB) |
| `page_info()` (url + title) ×5 | 7.3, 30.2, 4.0, 15.2, 6.8 ms |
| In-page DOM text hash (`evaluate`) ×10 | 3.2–23.3 ms (≈7 ms typical) |
| `assess_risk()` DOM probe ×3 | 13.2, 3.9, 3.2 ms |
| `opencode run` fresh session, no image (tiny reply) | 919 ms (first call after service start: 4096 ms) |
| `opencode run` fresh session + screenshot | 1553 ms; events: `step_start` @964, `text` @1502 |
| `opencode run --session <id>` + screenshot | 829 ms; events: `step_start` @603, `text` @789 |
| `opencode run --session <id>`, tiny text-only reply | 1198 ms; `step_start` @1046, `text` @1071 (first continuation sample) |
| `--format json` event shape | only 3 events (`step_start`, one complete `text`, `step_finish`); **no token deltas** |

Variance across the few samples is material (continued session 829–1198 ms; use p50 ≈ 830 ms,
p90 ≈ 1200 ms in the simulation; fresh-with-image p50 ≈ 1550 ms, p90 ≈ 2500 ms).

Implications:
- **Intra-call streaming parse is dead.** The CLI emits the complete JSON in a single `text`
  event at the end. "Parse actions while streaming" gives nothing unless we later switch to a
  token-streaming transport (OpenCode server API). Streaming investment should go to
  *pipelining across turns* instead.
- **Persistent session is confirmed to work and is ~2× faster.** `sessionID` appears on the
  first JSON event (`step_start`), so it can be captured without extra calls.
- `opencode serve --service` is listening locally on `127.0.0.1:49374` (PID 3223). The gap
  between `step_start` (603 ms) and `text` (789 ms) means most of the continued-session latency
  is process spawn / HTTP setup, not model compute. A direct HTTP client is worth a probe.

### Simulation assumptions (not yet measured)
- Quiescence settles replacing fixed sleeps: click 55–95 ms (was 240), key 30–60 (was 200),
  type 35–70 + 1.2 ms/char (was 150), navigate 180–350 (was 850).
- Speculation acceptance `p_ok = 0.85` for conservative same-view batches (sensitivity checked
  0.5–1.0: step changes only ~5%).
- Model distributions: fresh triangular(1200, 1550, 2500); continued triangular(600, 830, 1200).

---

## 2. Technique evaluation

| # | Technique | Expected gain | Verdict | Main risk / guard |
|---|---|---|---|---|
| T1 | Persistent planner session per task (delta turns) | −720 ms every step after the first | **Do first** | context growth → rotate every ~10 turns; tool-capable agent → restrict tools + reject tool events |
| T2 | Remove duplicate screenshots (top-of-loop + end-of-action + after every action); only capture the final post-batch frame | −150 to −700 ms/step | **Do first** | UI mirror must stay live → decouple mirror frames from observation frames |
| T3 | DOM quiescence waits replacing fixed sleeps in `Computer.execute` | −150 to −600 ms/action (navigate −500) | **Do first** | pages that intentionally animate/never settle → max timeout, fall back to fixed wait |
| T4 | Capture-ahead: launch next model call the instant post-batch frame is captured | hides frame capture + UI/log work; removes inter-step sleep | **Do first** | none structural |
| T5 | Speculative next-turn plan for same-view batches (validate & reuse/discard) | hides up to `batch_duration` of the model call; big on long same-view batches | **Phase 2** | stale plans if page changed → validator; wasted calls → auto-disable below accept rate |
| T6 | Adaptive batch size (6 → 12 for familiar/same-view; 1–2 on unfamiliar) | amortizes model call over more actions; step p50 213 → 115 ms | **Phase 2** | wrong first action wastes rest of batch → watcher aborts batch on unexpected state |
| T7 | Fast-path router + Lab macros + verified plan cache | TTFA 45 ms, step ~110 ms, zero model calls | **Phase 2/3** | page change / coordinate drift → live descriptor match, abort to VLM; never bypass approval |
| T8 | Background screen-diff / DOM-mutation watcher | fresh idle frame (saves pre-submit shot), staleness detection, batch checkpoint, early break on miss | **Phase 2** | CDP contention → MutationObserver counter is 3–20 ms per poll, use instead of screenshots |
| T9 | Voice: partial ASR + intent extraction/pre-warm before end of speech | TTFA after speech ≈ ASR-final + 50 ms instead of 950 ms VAD + ASR + 950 ms model | **Phase 3** | misrecognition → pre-warm only; optimistic prefix only for whitelisted non-risky intents, default off |
| T10 | Direct OpenCode server HTTP API (replace CLI spawn) | possibly −350 to −600 ms per call | **Probe next** | undocumented API, session/locking semantics; keep CLI fallback |
| T11 | Streaming/intra-call action pipelining | 0 with `--format json` CLI (single text event) | **Skip for now** | revisit only with token-streaming server API |
| T12 | Predicted-frame rendering / simulated post-state screenshots | not needed; low trust | **Skip** | hallucinated pixels break coordinate grounding |

Boundary note: `brain.build_prompt` tells the *model* to decide only from screenshots and
history. The *harness* legitimately uses DOM (as `assess_risk` already does) for validation,
quiescence, target descriptors and macro locating. DOM data is never fed to the model as
page understanding; at most the delta prompt states factual outcomes ("focus landed in
Subject", "click did not change the page").

---

## 3. Target architecture

```mermaid
flowchart LR
    subgraph Browser
      W[WorldMonitor<br/>MutationObserver + CDP events<br/>dom_seq, focus, dialogs, url]
      S[Frame source<br/>screenshot or screencast cache]
    end
    subgraph Agent
      TM[TaskMachine<br/>goal, task_id, world_version, cancel]
      CN[Canonical Plan Loop]
      SP[Speculator<br/>same_view batches only]
      EX[BatchExecutor<br/>risk gate → approval → input → quiesce]
      FP[FastPath Router/Macros/Cache]
      PL[PlannerSession<br/>persistent sid, delta turns]
    end
    subgraph Voice
      VP[Partial ASR → intent prewarm]
    end
    W -->|dom_seq / quiet| EX
    W -->|staleness check| TM
    S -->|Frame| TM
    TM --> FP
    FP -->|miss| PL
    VP -->|draft goal| SP
    TM --> CN
    CN --> EX
    CN -.launch next turn early.-> SP
    SP -->|PlanResult tagged spec| CN
    EX -->|Frame after batch| CN
    EX -->|Frame after batch| SP
    PL --- SP
```

### 3.1 Frame, world version, and `WorldMonitor` (`computer.py` + new `watcher.py`)

```python
@dataclass(frozen=True)
class Frame:
    jpeg: bytes
    width: int; height: int
    url: str; title: str
    dom_seq: int          # window.__sd.seq (MutationObserver counter)
    dom_sig: str          # short hash of normalized visible text + interactive descriptors
    phash: int            # 64-bit dHash of screenshot (PIL, resize 9x8, ~5-10 ms)
    world_version: int    # incremented by harness on every executed action
    task_id: int
    ts: float
    shot_path: str        # unique: /tmp/opencode/skydive/step-{task_id}-{step}-{seq}.jpg
```

`WorldMonitor` (one per connected page, installed via `page.add_init_script` so it survives
navigation):

```js
// injected at document start
window.__sd = { seq: 0, last: performance.now() };
new MutationObserver(muts => {
  // ignore our own screenshot/scroll-independent noise: only attributes/class/style/disabled,
  // childList, characterData, value changes
  window.__sd.seq += muts.length;
  window.__sd.last = performance.now();
}).observe(document, {subtree:true, childList:true, characterData:true,
                      attributes:true, attributeFilter:['class','style','disabled','aria-expanded','hidden']});
```

```python
class WorldMonitor:
    async def state(self) -> dict:
        # single evaluate (~4-20 ms): {seq, quiet_ms, focus_tag, editable_focus, dialogs, url, scrollY}
    async def wait_quiet(self, *, min_ms=40, quiet_ms=90, timeout_ms=1500,
                         expect_change=False) -> dict:
        # poll state() every ~35 ms; return when mutations stopped for quiet_ms
        # (and at least min_ms elapsed); if expect_change, require seq delta first
        # then quiet; always returns on timeout (never raises).
    async def target_descriptor(self, x, y) -> dict:
        # elementFromPoint(x,y) -> {label, role, tag, editable, box}  (same probe style as assess_risk)
```

Other monitor duties (cheap, event-driven): Playwright `page.on("framenavigated")`,
`page.on("popup")`, `page.on("dialog")` bump `world_version` and set flags
(`dialog_open`, `popup_opened`) that invalidate any pending plan. JS dialogs are recorded;
existing behavior (no auto-accept) is preserved. Mirror frames for the UI are produced by a
low-rate background capture (2–4 fps when clients connected, quality 55–65) that is separate
from observation frames used for planning.

### 3.2 Persistent `PlannerSession` (`brain.py`)

```python
@dataclass
class PlanResult:
    plan: dict               # normalized decision (+ expect)
    sid: str
    latency_ms: int
    turns_in_session: int
    spec: bool = False
    base_world: int | None = None
    base_frame_phash: int | None = None
    base_url: str | None = None

class PlannerSession:
    """One OpenCode session spanning all turns of one task."""
    def __init__(self, brain: Brain, goal: str, frame: Frame):
        self.sid = None
        self.turns = 0
        self.rules_sent = False
        self.lock = asyncio.Lock()          # exactly one in-flight call per session

    async def plan(self, delta: TurnDelta, *, spec=False, cancel: CancelToken) -> PlanResult: ...
```

Turn protocol:
- **Turn 0 (fresh session):** existing `build_prompt` rules + goal + first screenshot. Capture
  `sid` from `step_start` event. If any tool event (`type` not in {step_start, text, step_finish}
  or a `tool` part) appears → violation: kill, rotate session, retry once with fresh session;
  see tool restriction below.
- **Turn N (continued, `--session <sid>`):** send only the delta (~120–250 tokens + new image):
  ```
  SKYDIVE TURN 4   STEP 4
  NEW SCREENSHOT ATTACHED (step-12-4-7.jpg 1280x720)  url=... title=...
  USER GOAL: <repeat, short>
  LAST TURN: you planned [click(400,210), type("Hi")].
  ACTUAL RESULT: click ok; focus landed in To field; type ok; page unchanged (dom_sig same, url same).
  EXPECTATION CHECK: same_view -> passed.
  RULES REMINDER: reply ONLY one JSON object {thought, expect?, actions?|done, summary?}; no tools.
  ```
- **Session lifecycle:** rotate to a fresh session every `K=10` turns (or when `turns*avg_tokens`
  exceeds a cap, or on parse error twice, or when `--session` errors). Fresh turn pays ~1.55 s
  once; optionally warm-rotate during the last turn of the old session in parallel (separate
  sid, costs one extra small call).
- **Unique shot files:** each turn writes a new filename; delete files older than `K` turns
  after the session rotates so history references don't churn and disk stays small.
- **Tool safety:** OpenCode sessions are agent sessions. Put a restricted agent definition in
  `Brain.cwd/.opencode/agent/skydive-planner.md` (tools disabled) and invoke with
  `--agent skydive-planner` (plus keep the prompt rule as defense in depth, plus event-level
  rejection). Verify once that `-m ... --agent ...` works with the current CLI. Reject any
  turn whose stream contains tool events; never execute a planner-suggested command.
- **Cancellation:** `Brain` keeps a dict of live procs keyed by call id; `PlanCall.cancel()`
  sends `proc.kill()` immediately (no 1.5 s grace) for speculative calls and current call;
  `stop()` awaits exit with ≤200 ms timeout and marks the session dirty so the next task
  starts fresh.

`normalize_decision` gains an optional `expect`:
```python
expect = raw_obj.get("expect")
if isinstance(expect, dict):
    mode = str(expect.get("mode") or "").strip().lower()
    if mode in ("same_view", "mutates", "navigates"):
        out["expect"] = {"mode": mode, "check": str(expect.get("check") or "")[:160]}
```
`expect` is a *hint* for the pipeline; the harness validator never trusts it for safety and
falls back to target-descriptor inference.

Prompt change (batch hint, per page familiarity):
```
BATCH HINT: up to {batch_max} actions. On a familiar page you may batch a whole known
sub-task (e.g. field focus + Ctrl+A + typing). End the batch before any action whose result
you must see. If (and only if) the batch will not change layout or URL (focus, typing,
tabbing, toggling within a form), add "expect":{"mode":"same_view","check":"..."}.
Otherwise use "mutates" or "navigates".
```

### 3.3 Task machine (`agent.py` restructure)

```python
@dataclass
class TurnDelta:
    step: int
    frame: Frame
    results: list[str]           # "click(400,210) 'To' -> ok; quiet 70ms"
    expectation: str             # "same_view: passed" | "mutates: url changed to ..."
    prediction_note: str | None  # only for speculation turns
```

```python
async def _run_task(self, goal, task_id):
    cancel = CancelToken()
    self._cancel = cancel
    await self.monitor.ensure_installed()
    frame = await self.get_observation_frame()          # watcher cache + freshness check
    planner = PlannerSession(self.brain, goal, frame)
    hist = History(limit=24)
    plan = await planner.plan(TurnDelta(0, frame, [], "initial"), spec=False, cancel=cancel)
    step = 0
    while True:
        if cancel.cancelled: raise BrainCancelled()
        if plan.get("done"):
            self._finish_task(plan.get("summary") or "Done.")
            return
        # hard cap on executed actions as today
        batch = Batch(plan["actions"], plan.get("expect"), base_frame=frame)
        outcome = await self.executor.run_batch(batch, planner, delta_factory, cancel)
        # outcome: {frame_after, executed, results, failed, spec_plan|None, spec_rejected}
        step += outcome.executed
        frame = outcome.frame_after
        if outcome.failed:                       # unexpected state / checkpoint missed
            plan = await planner.plan(delta_retry(...), spec=False, cancel=cancel)
            continue
        if outcome.spec_plan and outcome.spec_valid:
            plan = outcome.spec_plan             # already tagged with validated frame
            continue
        plan = await planner.plan(outcome.delta, spec=False, cancel=cancel)
```

Every state mutation still flows through `Computer.execute`; `assess_risk` and
`_request_approval` remain in the batch executor exactly where they are today.

### 3.4 `BatchExecutor` with capture-ahead and speculation

```python
async def run_batch(self, batch, planner, ...):
    frame0 = batch.base_frame
    spec = None
    # --- speculate ONLY for same-view batches ---
    if SPEC_ENABLED and self.spec_ok(frame0) and is_same_view_candidate(batch, frame0):
        # prediction is the CURRENT frame + a note that these actions are about to run
        spec_delta = TurnDelta(
            step=step + len(batch.actions), frame=frame0, results=[],
            expectation="pending", prediction_note=
            f"Assume these planned actions execute successfully and do not change layout/URL: "
            f"{describe(batch.actions)}. Plan the NEXT actions/text for the resulting UI "
            f"(coordinates remain valid; layout unchanged).")
        spec = planner.launch(spec_delta, spec=True, cancel=cancel)  # one in-flight per session
        # note: if an approval gate blocks mid-batch, the prediction stays valid only if
        # validation runs AFTER the whole batch actually executed.

    results, executed = [], 0
    for action in batch.actions:
        audit = await computer.assess_risk(action) if approval_enabled else (False, "")
        if audit.risky:
            # never approve from a speculative plan; prompt only when the action is next
            approved = await self._request_approval(audit.label, action)
            ...
        st = await computer.execute_input(action)        # no fixed sleep
        quiet = await monitor.wait_quiet(expect_change=expects_change(action))
        results.append(f"{describe(action)} -> {st}; quiet {quiet.quiet_ms}ms")
        executed += 1
        if await watcher_says_unexpected(action, quiet):  # e.g. click expected nav but dialog/url
            break                                       # abort batch remainder, re-plan

    # --- single observation capture for the whole batch (capture-ahead) ---
    frame_after = await self.capture_frame()     # screenshot + page_info + dom_sig + phash
    # --- validate / commit speculation ---
    if spec is not None:
        verdict = await self.validate_spec(spec, frame0, frame_after, batch)
        if verdict.ok:
            spec_result = await spec.result(timeout=VALIDATION_GRACE_MS)
            return Outcome(..., frame_after=frame_after, spec_plan=spec_result, delta=...)
        await spec.cancel()
    return Outcome(..., frame_after=frame_after, delta=delta_from(results, frame_after))
```

Why launch the speculative call at the *start* of the batch: if the model call takes `M` and
the batch takes `B`, the next action can start at `max(B, M) + commit` instead of
`B + capture + M`. The win is `min(B, M)`. So speculation pays off in proportion to batch
duration: typing/form batches, 12-key batches, `wait` actions. It does *not* rescue a
one-click turn (B ≈ 90 ms, M ≈ 830 ms → gap ≈ 740 ms).

**Same-view eligibility** (`is_same_view_candidate`) — conservative:
- every action is `type`, `key` (excluding Enter/Space when a form submit is implied? No:
  Enter/Space key is still same-view *unless* it triggers submit; allow only when page is not
  a form? simpler: probe `assess_risk`-like risk; if risky key → not eligible), `wait`, `move`;
- OR `click` whose `target_descriptor(x,y).editable == True` (focus click on an input,
  textarea, select, contenteditable); such a click changes only focus, not layout;
- never for `navigate`, `go_back`, `reload`, `scroll`, `drag`, or clicks on buttons/links;
- never when any action in the batch can trigger approval (risk probe the batch's clicks/keys
  cheaply first, or hit approval → spec simply waits until after approval resolution);
- require `plan.expect.mode == "same_view"` OR descriptor inference; if the model omitted
  `expect`, use descriptor inference for solo type/key batches only.

**Validator** (`validate_spec`) — must pass ALL:
1. `frame_after.url == frame0.url` and no `dialog_open`/`popup_opened` flags.
2. `frame_after.world_version == frame0.world_version + executed` (only our own actions).
3. Layout check: `phash_distance(frame0.phash, frame_after.phash) <= PHASH_TOL` (start `T=8`
   of 64 bits) OR every speculative action that is a coordinate click still resolves to the
   same target descriptor recorded at launch (`target_descriptor(x,y)` label/role/tag equal).
   The label check is the stronger signal: typing in a form moves pixels (caret, text) but
   the "Save Note" / "Subject" target at the same coordinates keeps its label.
4. Focus expectation: if the batch ended with a focus click/type into a field, verify
   `editable_focus` is true and its descriptor label matches.
5. No scroll offset change beyond ±2 px (`scrollY` equal) — scroll changes coordinates.

On failure: cancel the speculative call immediately, discard its result (never log it as a
thought, never announce `done`, never prompt approval), and start a canonical call on
`frame_after`. Track `spec_attempts`, `spec_accepts`; auto-disable speculation for a page
when rolling acceptance < 0.7 over ≥10 attempts (wasted parallel calls cost money/CPU).

**Edge: speculative plan says `done:true`.** Hold it until commit validation passes; if
rejected, the "done" summary is discarded silently.

**Edge: approval pauses the batch for a long time.** Spec result may arrive and sit. After
approval, batch finishes, frame validation still decides. If the user changed the page
manually meanwhile, validation fails (phash/URL/dialog) → discard.

### 3.5 Quiescence-aware `Computer` (`computer.py`)

Split every action into *input* and *settle*; remove the sleeps from inside `execute` or make
them conditional:

```python
async def execute_input(self, action) -> str:   # mouse/key/goto only, no sleep
    ...
async def execute(self, action, step=0, monitor=None) -> str:
    msg = await self.execute_input(action)
    if monitor is not None:
        await monitor.wait_quiet(**_settle_profile(action))
    else:
        await asyncio.sleep(_legacy_sleep(action))   # backward compatible
    return msg
```

Settle profiles (targets to validate):
| Action | Today | Target |
|---|---|---|
| click / right_click / double_click | 220–280 ms | quiet_ms 80–100, min_ms 50, timeout 600 |
| key | 200 ms | quiet_ms 60, min_ms 30, timeout 600 |
| type | 150 ms + typing | quiet_ms 70 after last char, timeout 800 |
| scroll | 280 ms | quiet_ms 100 (scroll changes phash; not spec-eligible), timeout 600 |
| navigate / reload / go_back | 550–850 ms | `goto(wait_until="domcontentloaded")` + quiet_ms 120, timeout 1200 |
| wait | fixed ms | unchanged (eligible for speculation: predicted frame = current) |

Details:
- `Computer.lock` currently wraps the entire action incl. sleeps; move sleeps/quiet waiting
  outside the lock so `WorldMonitor.state()` (separate lightweight `page.evaluate`) and
  mirror capture don't block behind a 240 ms sleep. Use a short input lock only.
- `assess_risk` stays as-is (3–13 ms), still evaluated right before the action.
- Track timing internally (`self.timings.append(...)`) for verification.
- Important: never remove *all* waiting for navigation — `goto` already waits for
  `domcontentloaded`; the extra quiet period catches late DOM paint on local SPA-ish pages.

### 3.6 Adaptive batching

- `BatchPolicy` keyed by `page_key = origin + pathname-template + dom_sig?` (use URL path and
  app name; DOM sig changes too often). Stats stored in memory (+ optional
  `data/batch_stats.json`): actions executed, model calls, `spec_accept`, `first_action_miss`.
- `batch_max`: unfamiliar page → 2; familiar page → 6; familiar AND previous batch was
  accepted same_view → up to 12 (raise `MAX_ACTIONS` for the prompt and
  `normalize_decision` cap, e.g. `MAX_ACTIONS_HARD = 12`; keep 6 default).
- If a `first_action_miss` occurred (watcher saw no expected change or dialog appeared),
  drop to 1–2 for 2 turns.
- Pass `batch_max` in the delta prompt; also ask the model to end a batch right after the
  last action whose result it is confident about (never batch past Send / destructive clicks;
  those always hit the approval gate and the executor checks risk before each action anyway).

### 3.7 Fast path: router, macros, verified plan cache (`fastpath.py`)

Three tiers, all producing *ordinary action dicts* that go through the existing
risk/approval/execute path. Fast path replaces only the planner.

1. **Intent router (regex, ~1 ms).** Whitelisted high-confidence commands:
   - `open|go to <url>` → `navigate`; `go back` → `go_back`; `reload` → `reload`;
     `stop|cancel` already handled in `server.post_command`.
   - Lab apps: `open (2048|mail|notes|lab)` → `navigate LAB_BASE/lab/<app>.html`.
   - `scroll down/up [N]` → `scroll`.
   Result: TTFA = frame freshness (~7 ms) + match + risk + input ≈ **45 ms**; first visible
   effect at ~110 ms.
2. **Curated Lab macros (semantic selector steps).** Declarative steps with live locating:
   ```python
   Macro(name="lab_mail_send", match=r"send (an? )?(e)?mail to (?P<to>\S+).*?(subject (?P<subject>.+?))?(body (?P<body>.+))?$",
         steps=[
           Step("goto", url="{LAB}/lab/mail.html"),
           Step("click", loc=RoleButton("Compose")),
           Step("fill",  loc=Label("To", kind="input"), text="{to}"),
           Step("fill",  loc=Label("Subject"), text="{subject}"),
           Step("fill",  loc=Label("Message"), text="{body}"),
           Step("click", loc=RoleButton("Send")),        # still risk-checked → approval
         ])
   ```
   `locate()` resolves a step to a bounding box via DOM (role/label/text/near-input) right
   before executing → converted to the same `{"type":"click","x":..,"y":..}` or
   `{"type":"type","text":..}` dicts → `assess_risk` → approval → real mouse/keyboard input.
   Any locate failure, label mismatch, unexpected navigation/quiet timeout → abort macro at
   once, log `macro_fallback`, hand the current frame to `PlannerSession` (zero silent retries).
3. **Learned plan cache.** After a successful VLM-driven task, save each executed action with
   the descriptor captured at execution time (`label/role/tag`, page path, slot values) keyed
   by `(origin+path, intent_key)` where `intent_key` is a normalized goal pattern (strip
   slot values, lowercase keywords) or an explicit subgoal. Replay only if:
   - same origin+path, every step relocates and its descriptor matches the recorded one,
   - the original task succeeded and uses ≥1 (prefer ≥2),
   - every step is re-risk-checked live; approval-gated steps still prompt.
   Otherwise fall back. This turns repeated tasks (same flows on arbitrary sites) from ~5–10 s
   into <1.5 s without app-specific code.

### 3.8 Voice partials (`public/static/app.js` + `server.py`)

Current path: 950 ms silence hangover → upload full WebM → ffmpeg → Cohere → `/api/command`
→ screenshot → fresh 1.55 s model call. Total TTFA after speech ends is ~2.5–4 s+.

Proposed:
- **Client:** `recorder.start(350)` (timeslice); every chunk POSTed to `/api/voice/partial`
  with a `voice_id` (at most one upload in flight, drop stale chunks). Keep VAD; reduce
  hangover from 950 ms to ~450 ms once we have partial-text confirmation (config flag
  `VOICE_FAST_VAD=true`, default on after validation). Final `recorder.stop()` still produces
  the complete blob for `/api/transcribe` authoritative text (retain current API).
- **Server:** `VoiceSession` buffer per `voice_id`; cumulative WebM → ffmpeg → 16 kHz WAV →
  CrispASR every ~450–600 ms (dedupe identical transcripts) → returns `{partial, stable, seq}`.
  `stable` = same normalized partial for 2 consecutive chunks.
- **Prewarm (safe, default ON):** when a stable partial matches a Lab macro or free-form
  goal, start `PlannerSession`/fast-path *planning* for the partial text (tagged `draft_id`)
  while the user finishes speaking; show "Heard: …" in the orb. On final transcript:
  - if normalized final ≈ draft (token overlap ≥0.8 or same macro match + same slots) → reuse
    the ready plan (validate against current frame as usual) → first action fires ~50 ms after
    final ASR returns;
  - else discard draft, cancel in-flight call, plan final normally.
- **Optimistic prefix execution (opt-in, `VOICE_OPTIMISTIC=false` by default):** only for
  whitelisted router intents that are non-risky and reversible (navigate to Lab app/URL, go
  back, reload, scroll) once partial is stable and silence ≥400 ms. Never for macros with
  typing, never for approval-gated actions, never when the partial contains negations/edits
  ("no", "wait", "don't", "stop", "actually") — those require the final transcript.
- Voice budget (after speech end, ASR final measured later): with prewarm + fast VAD + partial
  plan ready, TTFA ≈ final-ASR (~300–600 ms, to measure) + macro/plan commit (~50–100 ms).
  With optimistic whitelisted prefix, TTFA ≈ VAD 450 ms + 90 ms ≈ 540 ms — below 500 ms only
  if hangover is trimmed to ~350 ms or server-side streaming VAD is used.

---

## 4. Latency budget (simulation results, p50 / p90)

Scenarios (`sim.py`, exact current-loop structure for baseline; 20k trials):

| Scenario | TTFA p50/p90 | Step p50/p90 | Cross-turn gap p50/p90 | Total p50 | Model calls |
|---|---|---|---|---|---|
| S1 baseline, 5×1-click turns | 2084 / 2523 | 2891 / 3073 | 2185 / 2621 | 14457 | 6 |
| S2 persistent+quiet+capture-ahead, same | **959 / 1164** | 1347 / 1430 | 1057 / 1243 | 6734 | 6 |
| S3 baseline, 2×6-key + 1 key | 2078 / 2516 | 1014 / 1072 | 2183 / 2618 | 13185 | 4 |
| S4 optimized (no spec), same | 953 / 1156 | **382 / 410** | 1057 / 1243 | 4969 | 4 |
| S5 baseline, form fill (4 turns, 7 actions) | 2082 / 2518 | 1859 / 1978 | 2185 / 2617 | 13012 | 5 |
| S6 optimized + spec, same | 957 / 1163 | **705 / 777** | 738 / 1016 | 4938 | 5 |
| S6b optimized without spec, same | 958 / 1161 | 835 / 890 | 1058 / 1244 | 5846 | 5 |
| S7 optimized + spec, 3×6-key turns | 953 / 1158 | **213 / 249** | 531 / 1008 | 3833 | 4 |
| S7b optimized + spec, 3×12-key turns | 953 / 1155 | **115 / 141** | **218 / 1004** | 4132 | 4 |
| S8 fast-path macro, Lab Mail (9 actions) | **45 / 52** | **111 / 116** | 16 / 20 | 999 | 0 |

Notes:
- Baseline S1 TTFA 2.08 s is consistent with the brief's 1.2–2.5 s model range; the improvement
  S1→S2 is mostly persistent session (−720 ms/step) plus dedup captures and quiescence.
- Step latency = total wall time / executed actions (how fast the agent "moves").
- **Speculation validity is confirmed by sensitivity:** at accept rates 0.50→1.00, S6 step
  goes 760→686 ms, gap 897→707 ms. Discards are not catastrophic; they add one call. The
  dominant term is still model latency minus batch duration.
- **Path to <500 ms on short mutate turns** (sensitivity on S2, 5×1-click):
  | Model call | Frame source | TTFA | Cross-turn gap | Step |
  |---|---|---|---|---|
  | continued CLI 830 ms | request screenshot ~140 ms | 957 | 1058 | 1347 |
  | continued CLI 830 ms | screencast frame ~40 ms | 926 | 951 | 1236 |
  | server-API call 400 ms (assumed) | request screenshot | 511 | 618 | 815 |
  | server-API call 400 ms (assumed) | screencast frame | **488** | 513 | 704 |

So <500 ms everywhere requires **either** (a) removing CLI spawn from the call path (probe
next), and/or (b) keeping the model off the critical path via fast path or long same-view
batches with speculation. Neither is guaranteed by speculation alone.

### Where the 500 ms target is met today (per simulation)

| Situation | Metric | Value |
|---|---|---|
| Cold text command matching router / Lab macro | TTFA | ~45–110 ms |
| Cold voice command, partial pre-warm, whitelisted macro | TTFA after speech | ASR final + ~50–100 ms |
| Second turn in a same-view batch flow (6 keys) | Step | 213 ms |
| Second turn in a same-view batch flow (12 keys) | Step / gap | 115 / 218 ms |
| Any Lab Mail / Notes macro step | Step | ~110 ms |
| Cold free-form text, no fast path | TTFA | ~0.95 s (floor; 0.5 s with server API) |
| Short mutate turn (single click needing fresh look) | Gap | ~1.0 s (0.5 s with server API) |

Those last two rows should be stated honestly in docs/UI: the agent responds instantly for
known flows and sustained work, and "thinks" for ~1 s when it must look at a genuinely new
screen.

---

## 5. Edge cases & correctness checklist

**Scheduling / state**
- Every speculative plan carries `(task_id, base_world_version, base_frame.phash, base_url,
  sid)`. Commit only inside the same `task_id` and only after validation.
- `stop()`: set `cancel_requested`, cancel spec task (kill proc), kill canonical proc, resolve
  `_approval_future` False, clear pending spec, finish task once (`_finished` guard already
  exists). A killed speculative call must not emit logs into the new state.
- New task while old cancelled: `submit_task` already rejects while `running`; `finally`
  blocks must reset `_spec=None`, `planner=None`.
- Task step cap: count executed actions, not planned; a spec plan that is discarded adds no
  actions and is not logged as thought.
- Browser page changes while model is thinking (async redirect, toast, autoplay, user
  interaction): at plan return compare current `dom_sig/url/dialog flags` with frame sent.
  If changed materially → discard the decision without executing (re-plan once on fresh frame;
  if it keeps changing, use the quiet-gated frame and proceed). This is a safety fix today,
  not just a speed feature — current code can act on a stale screenshot after 2 s.
- Popups / `alert()` / new tabs: flag and invalidate; keep `prepare_home` single-tab behavior.
- Animations that never quiesce (canvas games, carousels, blinking cursor in input): use
  `dom_sig`/MutationObserver quiet (caret blink is not a DOM mutation; animated GIF/video is
  not either). If timeout hits, proceed with whatever frame we have and log `settle_timeout`.
  For `page.title`-style flapping, ignore title in quiet detection.
- Phash noise: cursor rendering, hover highlight, caret; threshold 8/64 bits plus descriptor
  equality (labels at planned coordinates) prevents false mismatches. When in doubt, reject
  speculation, never reject correct execution.
- Scrolling: any scroll changes coordinates; scroll actions are never speculation-eligible,
  and any `scrollY` delta beyond 2 px invalidates.

**Model / session**
- `--session` errors, model not found, quota errors, unparseable JSON twice → rotate sid and
  retry fresh with full prompt (existing 2-attempt parse loop becomes "1 continuation attempt
  + 1 fresh retry").
- Persistent session with OpenCode agent tools: restrict via dedicated agent config; reject
  tool events; never run the model's tool calls.
- Context growth: rotate every 10 turns or on event-stream size > threshold. Keep only last
  ~24 history lines in delta summaries.
- Session title/archived flags: use `--title skydive-linux-step` and avoid cluttering the
  user's session list (consider `--archived`).
- Speculative call and canonical fallback must not run concurrently on the same session ID;
  kill spec before starting canonical. If kill handshake is slow, rotate to a second session
  for the canonical fallback (costs fresh latency; measure).
- Approval gate: speculative plans never trigger approval prompts or `status=acting` UI.
  When a risky action is reached in a batch, prompt as today; "never click Send again
  automatically" rule stays: after approval is consumed, the action executes once.

**Fast path**
- Selector locate must confirm element visible, enabled, inside viewport, and its live
  descriptor matches expectations; stale cached coordinates are never used without relocating.
- Risk label is always recomputed live at the target; a cached plan can never downgrade a
  risky button into a plain one.
- Macro aborts cleanly mid-way (e.g., Compose opened but To field missing) and hands over to
  the VLM with actual history; no partial-credit assumptions.
- Slot extraction from free text is regex-only and conservative; ambiguous goals fall through
  to the planner rather than guessing.

**Voice**
- Final transcript is authoritative; draft plans are keyed by `voice_id` and expire after
  ~4 s or on `stopListening`.
- STT server serializes requests; partial uploads drop stale chunks (bounded queue, 1 in
  flight). ffmpeg partial decode failures ignored until final.
- Never execute optimistic actions for negations/edits; approval-gated actions never
  optimistic.

**Mirror / UI**
- Mirror frames come from the watcher (~2–4 fps) independent of observation frames; SSE
  frame event carries `ts` already. Don't double-serve model screenshots as mirror frames.
- Latency telemetry: add `timings` to state (`frame_ms`, `plan_ms`, `settle_ms`, `spec:
  reuse|discard|off`, `batch_max`) for the HUD and for validating this report's assumptions.

---

## 6. What to implement first (ordered, each independently shippable)

**Step 1 — Low-risk speedups (est. 1 day, no behavior change):**
1. `PlannerSession` in `brain.py`: capture `sessionID` from first event, reuse via `--session`,
   delta prompt after turn 0, unique shot filenames, rotation every 10 turns, kill-immediately
   cancel, tool-event rejection, restricted agent config in `Brain.cwd`.
2. Remove duplicate captures: delete end-of-action `_sync_frame` and top-of-loop capture;
   capture once after a batch; keep UI mirror via background low-rate capture.
3. `wait_quiet` + settle profiles in `computer.py` (keep legacy sleeps fallback).
   → Expected: S1→S2; single-action step ~2.9 s → ~1.35 s; 6-key batch step ~1.0 s → ~0.38 s.

**Step 2 — Pipeline core (est. 1–2 days):**
1. `WorldMonitor` (MutationObserver injection, dom_seq, focus/editable, dialogs, popups,
   target descriptors, screencast/stream frame cache).
2. `BatchExecutor` with capture-ahead, batch abort on unexpected state, stale-plan guard.
3. Telemetry + `sim.py`-style regression check comparing real `timings` to the budget.
   → Expected: turns start immediately after post-batch frame; remove stale-action hazard.

**Step 3 — Speculation + adaptive batching (est. 1–2 days):**
1. `expect` field in prompt + normalizer; `batch_max` hint from `BatchPolicy`.
2. Same-view classifier + speculative launch + validator + discard/cancel + auto-disable.
3. Allow batch max 12 for familiar same-view flows.
   → Expected: S6/S7/S7b; step 115–213 ms and gap ~218 ms on 12-key flows; validate accept
   rate in telemetry (target ≥0.85).

**Step 4 — Fast path for Lab (est. 1 day):**
1. Router (navigate/go_back/reload/scroll/Lab app open) with TTFA ~45 ms.
2. Lab Mail/Notes macros with selector steps compiled to real coordinate actions, full risk/
   approval gate, abort-to-VLM.
3. Optional learned plan cache after ≥1 successful run.
   → Expected: S8; Lab Mail end-to-end machine time ~1 s + approval wait.

**Step 5 — Voice partials (est. 1–2 days, depends on STT latency measurement):**
partial transcription endpoint, stable-partial pre-warm, trimmed VAD, optional whitelisted
optimistic prefix.

**Parallel next probe (highest upside):** investigate the local OpenCode server HTTP API
(`opencode serve --service` on `127.0.0.1:49374`, session/message endpoints) to replace the
~600 ms CLI spawn per call. If a continued-session call can run at ~350–450 ms over HTTP,
cold TTFA and short-turn gaps cross the 500 ms line without any speculation risk.

---

## 7. Open questions / risks to measure next

- What fraction of the 829 ms continued call is CLI spawn vs server prefill? (Server API probe.)
- Actual quiescence settle times for Lab Mail/Notes/2048 (click/type/navigate) — my targets
  are assumptions; measure with `WorldMonitor.wait_quiet` before/after.
- Continued-session latency growth with context length / number of images; confirm rotation
  threshold (8 vs 10 vs 15).
- Real speculative acceptance rate on Lab forms (typing into To/Subject/Body, tabs, focus
  clicks) and on 2048 key batches (not eligible — board changes; only capture-ahead applies).
- STT final latency and partial cadence through the CrispASR server; stability threshold.
- Whether `--agent` restricted-tool config works with the current CLI while keeping `-m`.
- Cost of speculative discarded calls: cap concurrent speculation to 1 per task, stop
  speculating after 2 consecutive discards or when the task has no visible progress.
