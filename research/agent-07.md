# Agent 07 — `RealtimeAgent`: an event-driven continuous loop for Skydive Linux

**Scope:** architecture and migration plan for replacing the sequential `observe → think → act`
loop in `agent.py` with a continuously running, event-driven `RealtimeAgent` that preserves the
existing HTTP/SSE/UI contract and safety behaviour while adding:

- latest-frame-wins continuous perception with monotonic frame generation and timestamps,
- a planner slot that can be cancelled/replaced (process-group kill) and stream deltas,
- guarded action execution that never dispatches stale actions,
- task steering, interrupt/replace, and fast Stop,
- approval/risk gating bound to the live page, with stale-approval auto-dismissal,
- coalesced UI broadcasting (SSE + mirror image fetch),
- explicit failure recovery, watchdogs and adaptive idle cadence,
- extension seams for streaming ASR (voice barge-in), streaming model tokens and speculative planning.

No running service was restarted, stopped or modified. This R&D pass wrote only this report into
the project; the standalone prototype lives in `/tmp/opencode/rd/agent-07/`.

---

## 1. What the current loop does (and why it is not realtime)

Facts taken from `agent.py`, `brain.py`, `computer.py`, `server.py`, `public/static/app.js`,
`public/static/style.css`, `README.md`:

| Area | Current implementation | Consequence for a realtime loop |
| --- | --- | --- |
| Loop | `Agent._run_task` (`agent.py:274`) is a single sequential `for step in range(1, max_steps+1)`: `_sync_frame` → `brain.decide` → execute each action in order → `_sync_frame` after each action → `sleep(0.12)`. | Nothing else runs during a 1–2 s planner call except Stop; no steering, no background observation during planning, no overlap between UI publish and next planner call. |
| Task control | `submit_task` rejects while `self.running` with 409 "Skydive is busy. Press Stop first, then try again."; `stop()` sets `cancel_requested`, resolves approval future `False`, calls `brain.cancel()`, waits up to 5 s for `_task`. | Only Stop exists. A new instruction while busy is rejected. A Stop during an action wait waits for the action to finish. |
| Planner | `Brain.decide` spawns `opencode run -m … --file /tmp/opencode/skydive_step.jpg` via `_invoke`, waits for process completion, parses strict JSON; `decide` retries unparseable output once (2 attempts). `Brain._proc` is a single slot; `Brain.cancel()` terminates it with 1.5 s wait then kill. | Single fixed screenshot path can race with a cancelled/restarted planner still reading it. Shared `_proc` prevents concurrent/speculative calls. No token streaming; all-or-nothing decision. Action `type` values are not validated against `ALLOWED_ACTIONS` in `normalize_decision`. |
| Executor | `Computer.execute` runs under a single `asyncio.Lock`, with fixed post-action `asyncio.sleep` (click 0.24 s, double 0.28, right 0.22, move 0.15, drag 0.25, scroll 0.28, type 0.15, key 0.2, navigate +0.85 s after DOMContentLoaded, etc.). Returns plain result/error strings rather than raising. | Lock is held across sleeps/navigation, so screenshots queue behind actions/navigation. No cancellation checkpoints inside an action. All actions in a batch were computed from one old screenshot and are executed blindly. |
| Physics of a plan | `brain.py:build_prompt` asks for up to 6 actions from one screenshot; prompt gently says "On an unfamiliar page, use 1-2 actions and look again". `_run_task` executes every action in the list until the list ends; history appends `Step {step}: {desc} -> {result}`; max 24 kept, prompt sends last 12. Only after the whole list does a new screenshot + planner run occur. | A batch such as `click Compose → click (x,y) → type` can click stale coordinates if the first click opens a dialog/navigates. There is no mid-plan freshness check, no URL/navigation check, no target-binding check and no plan invalidation when the page changes mid-plan. |
| Frames | `Agent.latest_frame` bytes + `frame_ts` float; `_sync_frame` takes screenshot then calls `page_info()` separately, updates state if changed, publishes SSE `frame` with only `ts,width,height`; `app.js` then creates `new Image()` fetching `/api/screen.jpg?ts=…`. No gen counter, no immutability, no lock around latest-frame write. | Page URL/title can disagree with pixels if navigation happens between screenshot and `page_info`. Frame generation cannot be ordered or deduplicated; two mirror fetches can resolve out of order and regress the visible image (`setMirrorFrame` has no busy/monotonic guard). |
| Broadcast / SSE | `Broadcaster` = set of `asyncio.Queue(maxsize=300)`; `publish` drops the oldest event per client when full. SSE `/api/events` sends initial `state`, `logs`, optional `frame(ts)`, then waits `q.get()` with 12 s keepalive. `/api/screen.jpg` serves `latest_frame`. | Frames are signalled then fetched separately (mismatch window). Mixed event classes mean a burst of frames/tokens can evict logs/state. No coalescing of latest state/frame. |
| Idle | `server.py:frame_poller` sleeps 1.3 s and calls `agent.capture_idle_frame()` only if `agent.bus.count > 0 and not agent.running`; startup `_startup_frame` waits 1.2 s then calls `prepare_home()` with up to 20 retries of 1 s. | Idle cadence is fixed; no capture at all without SSE clients (fine), but subscribe does not trigger an immediate fresh frame. `lifespan` finally only cancels the poller; there is no `agent.shutdown()` for background tasks/planner processes. |
| Approval | `_request_approval` creates a single `_approval_future`, sets `status="waiting_approval"`, `pending={id,text,detail,label}`, updates state to waiting. `resolve_approval(approve)` resolves the future; `_run_task` then executes the action regardless of elapsed time/page state. `assess_risk` uses `document.elementFromPoint` / active form submit + `RISK_RE` only for `click`, `double_click`, `right_click`, `key` Enter/Space, catching exceptions as safe (`False`). `server.py /api/command` routes approve/deny/stop regexes while pending. | Approval blocks inside the task. Page may change while waiting; approval remains valid for stale coordinates. Old `/api/approval` body has no pending id (only safe because one pending exists, but new UI should send id). Risk heuristic remains label-based (unchanged, documented limitation). |
| UI | `app.js`: `appState` merged with `Object.assign`; `statusLabel` maps only `idle,thinking,acting,waiting_approval,stopping`; `isBusy(st)=st!=="idle"` disables send/suggestions and hides input hints while busy; Space toggles listening; VAD tick 70 ms, stops recorder after 950 ms silence; `transcribeAndHandle` posts `/api/transcribe` then `/api/command`; TTS plays a single WAV; `speakText` returns early if `listening` or `ttsPlaying`; `ttsPlaying` is actually cleared as soon as `audio.play()` resolves, not at `ended`, and there is no pause/cancel path. | UI only knows the five wire statuses; any new internal phases must project onto them. Enabling steering requires allowing input while busy (`mode:"steer"`). Barge-in requires TTS cancel + audio lifecycle fixes. |

**Baseline timing constants in code:** VAD silence 950 ms + 70 ms tick; click settle 240 ms; drag 250 ms; key 200 ms; type 150 ms; navigate settle 850 ms after DOMContentLoaded; `capture_idle_frame` 1.3 s; brain timeout 65 s (README: typical decision 1–2 s); README's one observed voice run took ~4.2 s from clicking orb to sentence result. The budgets in §9 are targets, not measured claims; §10 lists instrumentation required to verify them.

---

## 2. Design goals, invariants, non-goals

### Goals

1. **Continuously responsive:** while a task runs, Stop/steer/approval take effect at event-loop
   speed; planner I/O and executor I/O never block state handling.
2. **Latest-frame-wins perception:** at most one capture in flight; consumers always read an immutable
   `Frame` with monotonic `gen`, wall `ts`, monotonic `mono`, consistent URL/title and a visual
   signature; no unbounded frame queue.
3. **No stale actions:** an action is dispatched only if the goal epoch, plan, fresh frame, page URL
   and (for clicks) target binding still match at dispatch time. Page changes mid-plan split the plan
   and trigger re-observation rather than blind execution.
4. **Safety preserved exactly:** same risk heuristic, same approval UI/statuses/messages, Stop always
   works, approval never auto-approves, denied/stopped/error/done semantics preserved.
5. **Compatibility first:** existing endpoints, request/response shapes, SSE event shapes, state keys
   and wire statuses continue to work with the current `app.js` unchanged.
6. **Extension seams:** streaming model tokens, streaming ASR/voice barge-in and speculative planning
   plug in as additional events/slots without changing the core state machine.

### Non-goals (explicitly unchanged / out of scope for this pass)

- Browser-only target and CDP controller remain; native Linux app control is out of scope.
- Risk detection stays the same label-based DOM heuristic (`assess_risk`, `RISK_RE`); we reuse its
  `elementFromPoint` logic as a safety target-binding probe, not as model perception. Prompt still
  says the model must rely on screenshots/history, not DOM.
- No change to local lab apps, mail persistence, TTS voice files, transcription model, or model
  selection.
- Speculative **execution** of unvalidated partial actions is rejected for safety; speculative
  *planning* is an optional slot that only feeds the same guard pipeline.

### Core invariants

- **I1 Single state owner:** only the orchestrator task mutates `state`, `task`, `plan`, `pending`,
  `history`, `logs`. All I/O tasks report results via events tagged with their call/op id.
- **I2 Epoch monotonicity:** every task start, steer, interrupt and stop increments `goal_epoch`.
  Any event/result/task tagged with an older epoch is ignored for control decisions.
- **I3 Call id fencing:** planner op id, capture request id, risk probe id, action op id, approval id
  are unique increasing integers; late completions from cancelled tasks can never mutate state.
- **I4 Latest-frame-wins:** frame byte buffers are never mutated; only one capture runs at a time;
  queued capture requests collapse to one desired capture; dropped frames increment counters.
- **I5 No blind dispatch:** each atomic action dispatch is preceded by the guards in §5.
- **I6 Approval is action-bound:** approval applies to one `(pending_id, goal_epoch, action_fingerprint,
  page_url, target_binding)`. If the page URL or bound target changes while waiting, the pending
  approval is dismissed before it can execute; late Approve calls are rejected (409).
- **I7 Stop never lies:** once Stop is accepted, no new action/plan is dispatched. An atomic action
  already dispatched finishes (or its post-input settle/navigation wait is cancelled safely) and its
  true outcome is logged before `idle`.

---

## 3. Target architecture

### 3.1 Component diagram

```mermaid
flowchart LR
  subgraph ui[Browser UI · public/index.html + app.js + style.css]
    cmd[Command bar / suggestions / orb<br/>voice capture VAD]
    sseClient[EventSource handler<br/>state · log · frame · token · speak_cancel]
    mirror[Mirror loader<br/>latest-wins, monotonic gen]
    audio[Audio element<br/>TTS playback + barge-in pause]
    mic[Continuous mic option<br/>barge-in / streaming ASR client]
  end

  subgraph http[FastAPI · server.py]
    api[POST /api/command · /api/stop<br/>/api/approval · /api/settings · /api/reset]
    sse[GET /api/events<br/>SSE generator]
    jpg[GET /api/screen.jpg]
    voice[POST /api/transcribe · /api/tts<br/>future WS /api/voice/stream]
    health[GET /api/health · /api/state<br/>optional /api/metrics]
  end

  subgraph core[RealtimeAgent · realtime.py]
    inbox[(inbox: asyncio.Queue<br/>Submit/Steer/Interrupt/Stop/Approval/OpDone)]
    orch[Orchestrator task<br/>state machine, guards, history]
    planner[PlannerSlot<br/>BrainCall task, cancel pgid, delta hook]
    exec[Executor ops<br/>one atomic Computer.execute at a time]
    prep[Prep ops<br/>fresh capture · risk probe · target binding]
    approval[ApprovalGate state<br/>pending id + live-page monitor]
  end

  subgraph perception[Perception]
    frames[FrameBroker task<br/>single-flight latest-wins · gen/ts/thumb · ring 12]
    idle[Idle cadence scheduler<br/>idle/planning/acting/waiting_approval]
    computer[Computer · computer.py<br/>Playwright over CDP · risk probe · execute]
  end

  subgraph out[Output]
    bus[UiBroadcaster<br/>CoalescingQueue per client<br/>state/frame/token slots + control lane]
    speak[Speak scheduler / TTS]
  end

  braincall[brain.py<br/>BrainCall · OpenCode Go CLI<br/>delta hook · process-group cancel]
  brave[Skydive Computer Brave · CDP 9223]

  cmd --> api --> inbox
  mic --> voice --> api
  api --> approval
  sse --> bus
  sseClient --> sse
  sse --> bus
  jpg --> frames
  mirror --> jpg
  audio --> speak
  inbox --> orch
  orch --> planner --> braincall
  planner --> orch
  orch --> prep --> computer
  orch --> exec --> computer
  orch --> approval
  computer --> frames --> bus
  frames --> orch
  frames --> jpg
  frames --> idle
  orch --> bus
  bus --> sse
  orch --> speak --> bus
  computer <--> brave
```

### 3.2 Orchestrator state machine

Wire statuses stay exactly the existing five values (`idle`, `thinking`, `acting`,
`waiting_approval`, `stopping`) so `app.js`'s `statusLabel`, `isBusy`, CSS classes and orb logic need
no changes. Internal sub-activity is exposed additively as `state.phase` (old UI ignores it).

```mermaid
stateDiagram-v2
  [*] --> idle
  idle --> thinking: Submit (new task_id++, goal_epoch++)
  idle --> idle: Submit empty or busy -> 400/409, Stop no-op

  thinking --> acting: PlannerDecided(actions) + guards ok
  thinking --> idle: PlannerDecided(done) -> finalize(done)
  thinking --> thinking: PlannerFailed(transient, retries left) / retry backoff
  thinking --> thinking: Steer (goal_epoch++, cancel planner, replan)
  thinking --> idle: PlannerFailed(exhausted) -> finalize(error)
  thinking --> stopping: Stop (cancel planner/approval/plan)
  thinking --> thinking: stale plan -> replan (bounded)
  thinking --> stopping: Interrupt drains old task

  acting --> acting: ActionDone + next continuation/bound action allowed
  acting --> thinking: ActionDone + plan ended/boundary (replan on fresh frame)
  acting --> thinking: guard abort (url/drift) -> replan
  acting --> waiting_approval: RiskProbe(risky) -> pending approval
  acting --> thinking: Steer (cancel plan, defer planner if action in flight)
  acting --> stopping: Stop / Interrupt (finish atomic action first)

  waiting_approval --> acting: ApprovalDecision(approve, binding+url still valid) -> revalidate -> execute
  waiting_approval --> idle: ApprovalDecision(deny) -> finalize(denied)
  waiting_approval --> thinking: approval stale (URL/target changed) -> dismiss + replan
  waiting_approval --> thinking: Steer (supersede approval, no denial finish)
  waiting_approval --> stopping: Stop (supersede approval, finalize stopped)
  waiting_approval --> stopping: Interrupt (supersede, start new task after drain)
  waiting_approval --> waiting_approval: monitor captures every 500ms (no mismatch)

  stopping --> idle: no action in flight -> finalize(stopped)
  stopping --> idle: ActionDone/aborted -> finalize(stopped) or begin Interrupt new task

  idle --> thinking: Interrupt while idle = Submit
```

Notes:

- `thinking` covers observing/revalidating/streaming substeps (`phase` ∈ `observing`,
  `planning`, `revalidating`, `awaiting_approval_revalidation`, etc.).
- A steer that arrives while an action is already dispatched keeps `status="thinking"` (UI stops
  showing Working and shows Thinking), bumps `goal_epoch`, cancels the planner and drops the old
  plan, and starts the new planner only after the atomic action completes and the post-action frame
  is captured. History remains truthful and includes that action's outcome.
- An interrupt while busy is Stop + immediate new task. Old task is not logged as `Stopped.` to
  avoid noisy double finalization; log the new user goal and optionally system "Interrupting current
  task for a new goal.". `task_id` increments for the new task and `step`/history reset.
- `denied` is only emitted for an actual user denial (Approve bar Cancel / voice deny). Steer/stop/
  stale dismissal supersede the pending approval with no denial summary and no `speak`.

### 3.3 Concurrency model: tasks, queues, channels

| Primitive | Owner / creation | Lifetime | Queue / wake-up | Backpressure rule |
| --- | --- | --- | --- | --- |
| `orchestrator` | one `asyncio.Task` created in `RealtimeAgent.startup()` | process / until `shutdown()` | `inbox: asyncio.Queue` (unbounded internal events; external commands go through `handle_*` which coalesce before enqueue where appropriate) | Internal events bounded by I/O concurrency (≤1 planner, ≤1 speculative, ≤1 action, ≤1 prep op per op slot); external HTTP handlers await a reply future. Steer coalescing: latest steer supersedes unhandled previous steer. |
| `FrameBroker` worker | one task created in `startup()` | process | `asyncio.Event` wake-up + desired-capture slot (no frame queue) | Single-flight capture; new requests overwrite `desired.{reason,quality,priority}`; one in-flight capture max; latest frame stored in frozen slot; ring buffer `deque(maxlen=12)`. |
| `PlannerSlot` active call | task per planner call, owned by orchestrator (`_planner_task`) | one plan decision | result via `PlannerDecided`/`PlannerFailed` events posted to inbox; `on_delta` coalesced callback → inbox `PlannerDelta` | At most 1 active planner; steer/stop cancels via `BrainCall.cancel()` (process group); cancelled call events ignored by call id/epoch. |
| `PlannerSlot` speculative (optional) | at most 1 task, disabled by default (`SKYDIVE_SPECULATIVE_PLAN=0`) | one speculative decision | same events, marked `speculative=True` | Never runs concurrently with an active planner unless explicitly enabled; invalidated result discarded silently without UI/log; counts toward concurrency limit when enabled. |
| `Executor` op | one task per atomic action, op id `act:{n}` | one action | result via `ActionDone` event | Only one action in flight; never cancelled mid-input after dispatch (I7); navigation wait cancelable; action hard timeout wrapper. |
| `Prep` ops | short tasks for basis capture, fresh pre-action capture, drift check, risk/target probe | ≤ few hundred ms | result via `OpDone` | At most one of each kind active; latest request wins; timers/timeouts produce `FrameUnavailable`/`ProbeFailed` events. |
| `UiBroadcaster` | no task; per-client `ClientChannel` | per SSE connection | `ClientChannel` (`put_nowait` from publisher, `get()` awaited by SSE generator) | `state`/`frame`/`plan_delta` are single-slot latest-wins; control events bounded 300, drop oldest; slow clients skip stale frames/states automatically. |
| `Idle scheduler` | timer logic inside `FrameBroker.run()` | process | timer deadlines vs wake event; computes next due from `mode_fn()` and `clients_fn()` | Idle only captures when SSE clients exist; default 1.3 s preserved. |
| `Watchdogs` | orchestrator checks + `asyncio.wait_for` wrappers | per op | timeout events | Planner 65 s via Brain; action wrapper 45 s; prep/capture critical path 2–3 s; repeated stale aborts bounded; orchestrator exception guard. |

### 3.4 Core data types and interfaces

```python
# realtime.py (new module) — proposed interfaces

@dataclass(frozen=True)
class Frame:
    gen: int                 # monotonic capture counter, never resets, starts at 1
    ts: float                # time.time(), used for UI cache-buster/URL & state visibility
    mono: float              # time.monotonic(), used for all freshness/age math
    jpeg: bytes              # immutable JPEG bytes
    width: int
    height: int
    quality: int
    url: str                 # page_info captured around the screenshot (consistent with pixels)
    title: str
    thumb: bytes             # 64x36 grayscale bytes (2304 B) for drift/visual checks
    trigger: str             # startup|idle|basis|keepalive|pre_action|post_action|post_approval|approval_monitor|request
    task_id: int
    goal_epoch: int

THUMB_W, THUMB_H = 64, 36
GRID_COLS, GRID_ROWS = 8, 4       # 32 cells
CELL_DELTA = 18.0                 # mean abs delta per cell that marks it changed
DRIFT_RATIO = 0.25                # >= 25% cells changed  -> visual drift
FRESH_MS = 250                    # max frame age accepted for action dispatch
BASIS_MAX_AGE_MS = 200            # planner basis frame freshness before launch

class FrameBroker:
    latest: Frame | None
    def request(self, reason: str, quality: int = 70, *, priority: bool = False) -> None: ...
    async def wait_fresh(self, *, max_age_ms: int = FRESH_MS,
                         not_before_mono: float | None = None,
                         reason: str = "fresh", timeout_s: float = 2.0) -> Frame: ...
    async def capture_now(self, reason: str, quality: int = 72, timeout_s: float = 3.0) -> Frame: ...
    def pause_for_action(self, paused: bool) -> None: ...
    def get(self, gen: int | None = None) -> Frame | None: ...     # ring lookup, falls back to latest
    async def run(self) -> None: ...                               # started by RealtimeAgent.startup()
    def close(self) -> None: ...

    @staticmethod
    def drift(a: Frame, b: Frame) -> float: ...                    # changed cell ratio
    @staticmethod
    def url_changed(a: Frame, b: Frame) -> bool: ...               # normalized url comparison

class ClientChannel:                 # duck-types the queue API used by server.events()
    def put_nowait(self, event: dict) -> None: ...
    async def get(self) -> dict: ...
    def qsize(self) -> int: ...

class UiBroadcaster:                 # replaces Broadcaster internals; same publish/subscribe names
    def subscribe(self) -> ClientChannel: ...
    def unsubscribe(self, q: ClientChannel) -> None: ...
    def publish(self, event: dict) -> None: ...                    # type-aware coalescing
    @property
    def count(self) -> int: ...
    def publish_token(self, call_id: int, text: str, *, final: bool = False) -> None: ...
    def cancel_speech(self, reason: str) -> None: ...               # -> {"type":"speak_cancel","reason":reason}

@dataclass(frozen=True)
class Plan:
    plan_id: int
    task_id: int
    epoch: int                       # goal_epoch at creation
    actions: list[dict]              # normalized, <= MAX_ACTIONS
    bindings: list[TargetBinding | None]   # parallel to actions, probed on live page at plan time
    basis_gen: int
    basis_visual: bytes              # basis frame thumb
    basis_url: str
    cursor: int = 0
    terminated: bool = False         # set after navigate/go_back/reload/scroll/drag

@dataclass(frozen=True)
class TargetBinding:
    kind: str                        # "interactive" | "plain" | "none"
    text: str                        # normalized label/aria/title text used for risk + binding
    tag: str
    sig: str                         # stable descriptor: tag|role|text|id-ish (no coordinates)
    url: str
    # only interactive bindings with non-empty text permit batch-coordinate continuation

@dataclass(frozen=True)
class PendingApproval:
    id: str                          # 8 hex, existing pending.id shape preserved
    task_id: int
    epoch: int
    plan_id: int
    cursor: int
    action_fingerprint: str          # type + canonical coords/text/url hash len 16
    label: str                       # existing human label, e.g. click "Send"
    url: str
    binding: TargetBinding | None
    x: int | None
    y: int | None
    frame_gen: int
    created_mono: float

class BrainCall:                     # in brain.py
    call_id: int
    task: asyncio.Task[dict]         # resolves to normalized decision or raises BrainError
    latency_ms: int
    async def cancel(self, grace_s: float = 0.15) -> None: ...     # killpg TERM -> KILL

class Brain:
    def start_decide(self, goal: str, shot_path: str, width: int, height: int,
                     url: str, title: str, history: list[str], lab_base: str,
                     *, updates: list[str] | None = None,
                     on_delta: Callable[[str], None] | None = None) -> BrainCall: ...
    async def decide(...) -> dict: ...   # unchanged signature, implemented via start_decide
    async def cancel(self) -> None: ...  # compatibility: cancel all active calls
```

Event union delivered to the orchestrator inbox (all events carry monotonic timestamp optionally):

```python
Submit(goal, source, reply_future)
Steer(text, source, reply_future)
Interrupt(goal, source, reply_future)
Stop(reason, reply_future)
ApprovalDecision(pending_id: str | None, approve: bool, reply_future)
SettingsChanged(approval_enabled?, tts_enabled?, max_steps?)   # can be applied synchronously via method too
ResetRequested(reply_future)
BasisReady(op_id, frame | None, error)            # also used for FreshFrame / PostActionFrame / PostApprovalFrame
ProbeReady(op_id, binding | None, risky: bool, label: str, error)
PlannerDelta(call_id, text, speculative: bool)
PlannerDecided(call_id, decision, latency_ms, speculative: bool)
PlannerFailed(call_id, message, transient: bool, speculative: bool)
ActionDone(op_id, plan_id, cursor, result: str, error: str | None)
ApprovalStale(pending_id, reason)                 # from approval monitor / live capture
ClientCountChanged?                               # optional; broker reads bus.count directly
```

All I/O tasks are spawned through one helper so late completions are fenced automatically:

```python
def _spawn(self, kind: str, coro) -> str:
    self._op_seq += 1
    op_id = f"{kind}:{self._op_seq}"
    tok = CancelToken(self.goal_epoch)
    task = asyncio.create_task(coro)
    self._ops[op_id] = (task, tok)
    task.add_done_callback(lambda t, k=kind, oid=op_id: self._on_op_done(k, oid, t))
    return op_id

def _on_op_done(self, kind: str, op_id: str, task: asyncio.Task):
    if task.cancelled():
        return
    exc = task.exception()
    # post planned op result event to inbox; never mutate state here
    self._post(self._op_result_event(kind, op_id, task.result() if exc is None else exc))
```

---

## 4. Component specifications

### 4.1 FrameBroker — latest-frame-wins perception

**Capture job (`_capture_once(quality, trigger)`)**

1. Do not start if `action_paused` and trigger is a background cadence (`idle`, `keepalive`,
   `approval_monitor` may still pause? approval has no action in flight; gate only while executor
   is actively dispatching/holding the computer lock). `pre_action`, `post_action`, `basis`, `request`
   are honored after in-flight action completes.
2. Call new `Computer.capture_frame(quality)`:
   - under `Computer.lock`: read `url_before = page.url`, screenshot JPEG (timeout 20 s as today),
     read `page_info` (`url`, `title`); if URL changed between before and after screenshot, retry once
     after `min(80 ms, ...)`; if still unstable, attach the post URL (frame is newest pixels).
   - returns `(jpeg, info, width, height)` — keeps screenshot pixels and page metadata consistent,
     fixing the current `_sync_frame` race where `page_info()` runs after screenshot without
     rechecking URL.
3. In FrameBroker (not holding a lock that blocks orchestrator): compute thumbnail with Pillow
   `Image.open(BytesIO(jpeg)).convert("L").resize((64, 36), Image.BILINEAR)`; encode raw 2304 bytes.
4. Increment `self._gen += 1` **only after a successful capture**; construct immutable `Frame` with
   `ts=time.time()`, `mono=time.monotonic()`, current `task_id`/`goal_epoch` snapshot, `trigger`.
5. Replace `self.latest`, append to `ring` (`deque(maxlen=12)`, ~0.6–2.4 MB worst-case JPEG bytes),
   resolve all `wait_fresh` waiters whose `not_before_mono`/`max_age_ms` conditions are satisfied.
6. Clear `clients_fn()` check? Publishing to broadcaster happens for every successful frame while
   `bus.count > 0` using `{"type": "frame", "ts": frame.ts, "gen": frame.gen, "width": frame.width,
   "height": frame.height}`. Even when no clients, latest/ring are updated when a capture was requested
   by the task (task needs frames). Idle captures are skipped when `bus.count == 0`.
7. On capture exception: do not increment gen, do not replace latest; record `last_error` and
   `error_streak`; wake critical-path waiters with `FrameUnavailable` after their timeout; idle
   capture failures back off exponentially (`min(5.0, 0.25 * 2**streak)` s) and log a single `warn`
   through orchestrator/bus per streak transition (not per attempt) to avoid log spam.

**Request coalescing**

`request()` writes a single desired-capture struct. Rules:
- quality = `max(existing_desired_quality, requested_quality)` when reasons merge; trigger precedence
  `request/critical > post_action > pre_action/basis > post_approval > approval_monitor > keepalive > idle`.
- if a capture is already in flight, set `again = True` with latest desired; when it finishes start
  one more capture only if desired was requested after the in-flight capture started (never queue
  more than 1 pending capture). Dropped/merged requests increment `frames_coalesced` metric.
- `wait_fresh(max_age_ms, not_before_mono)`: if `latest` satisfies age and `not_before_mono`,
  return immediately; else register waiter future, request a `priority=True` capture, await with
  timeout; caller receives the frame object (never a mutable reference to bytes that can change).

**Timestamps and generation**

- `Frame.gen` is monotonic per process; never resets, even after `prepare_home`/reset. Frames are
  totally ordered by gen; consumers must compare gen, not wall clock.
- `Frame.ts` (wall) is for UI URLs/`frame_ts` compatibility (`/api/screen.jpg?ts=…`). `Frame.mono`
  (monotonic) is the only field used for freshness/drift/age decisions.
- `state["page"]` updates are pushed only when a frame's consistent `(url,title)` differs from
  current `state.page`; updates originate from orchestrator handling frame/capture events or from
  FrameBroker callback posting `PageChanged` (see §8 for ownership). This avoids page/title flapping
  during navigation and guarantees the page info shown with a frame belongs to that frame.

**Visual drift helper**

```python
def drift(a: Frame, b: Frame) -> float:
    # 8 columns x 4 rows over 64x36 thumb; mean |Δ| per cell >= 18 -> cell changed
    changed = 0
    cw, ch = THUMB_W // 8, THUMB_H // 4          # 8 x 9 pixels per cell
    for gy in range(4):
        for gx in range(8):
            delta = mean(abs(a.thumb[i] - b.thumb[i]) for cell pixels)
            changed += delta >= CELL_DELTA
    return changed / 32.0
# stale if drift(latest, basis) >= DRIFT_RATIO or url_changed(latest, basis)
```

Prototype calibration (`queue_demo.py`): caret blink 0.000, small timer 0.000, short text line
0.125, half-page scroll 0.250, modal dim+dialog 1.000. Thresholds are conservative against
animations; they only compare frames across a planning window where the agent itself performed no
actions. For safety, URL change alone is always stale even if pixels look identical (SPA hash/route
without repaint would re-plan, never act on old coordinates).

**Cadence / idle detection**

`FrameBroker.run()` computes next capture deadline from `mode_fn()` (orchestrator's current wire
status/phase) and `bus.count`:

| Mode | Trigger source | Cadence | Notes |
| --- | --- | --- | --- |
| startup | `_startup_frame` behavior preserved | wait 1.2 s, `prepare_home` 20×1 s retries, immediate frame | same user-visible behavior/logs |
| idle, clients > 0 | timer | 1.3 s default (`SKYDIVE_IDLE_POLL_S`, env override; compatibility) | first subscriber wakes an immediate capture if latest age > 500 ms; keeps live mirror feel |
| idle, clients == 0 | none | no periodic capture | CPU saver; `/api/screen.jpg` still serves latest/ring or 404 |
| planning | basis capture + optional keep-alive | basis fresh (`<=200 ms` age or capture); keep-alive at 1 fps while planner runs (only if clients) | new frames allow drift visibility and drift check at result; latest-wins; keep-alive never blocks planner result handling |
| acting | executed action completion | one `post_action` capture immediately after each action lock release (`priority`) | no background captures while action in flight (`pause_for_action(True)` gate); ensures action→pixels latency small |
| waiting_approval | periodic monitor | every 500 ms | keeps mirror live and drives approval drift monitor (URL / target binding comparison) |
| stopping | paused | no background; wait for in-flight action completion/post capture | avoids queueing behind lock during teardown |
| future streaming perception | client-pushed frames or sub-agent | hook: `FrameBroker.submit_external_stream(frame_like)` not implemented in phase 1 | design keeps FrameBroker as sole frame slot owner |

`mode_fn` is called at wake time; `bus.count` checked directly. No periodic capture is ever created
per SSE client; one broker serves all clients. `capture_idle_frame(publish=True)` remains as a thin
compatibility method on the agent that calls `frames.request("idle", quality=70)` only when idle and
not busy (or returns immediately when running).

### 4.2 UiBroadcaster — coalescing queues and SSE compatibility

Replace `Broadcaster`'s per-client plain queue with `ClientChannel` + type-aware `publish`:

```python
class ClientChannel:
    def __init__(self, control_max: int = 300):
        self._control = deque()          # log, logs, speak, speak_cancel, custom control
        self._state = None               # latest state event only
        self._frame = None               # latest frame event only
        self._delta = None               # latest plan_delta/token event only
        self._event = asyncio.Event()

    def put_nowait(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "state":       self._state = ev
        elif t == "frame":     self._frame = ev
        elif t == "plan_delta": self._delta = ev
        else:
            if len(self._control) >= self._control_max:
                self._control.popleft()           # drop oldest control (matches old semantics)
            self._control.append(ev)
        self._event.set()

    async def get(self) -> dict:
        while True:
            ev = self._pop()                      # state > plan_delta > frame > control FIFO
            if ev is not None:
                return ev
            self._event.clear()
            if self._has_items():
                continue
            await self._event.wait()
```

Detailed rules:

- **State slot:** publishing a new `state` replaces any unsent state event (client only ever needs the
  latest full state snapshot). `state` events remain full snapshots; no diffing invented.
- **Frame slot:** only one frame notice queued; newest gen replaces old; SSE publishers do not emit
  frame events faster than `MIN_FRAME_NOTICE_MS = 100` (10 fps max; cadence rarely exceeds 2–5 fps).
  Frame bytes are not embedded in SSE (preserves protocol); client fetches `/api/screen.jpg?gen=…`.
- **Token slot:** `PlannerDelta` events coalesced at 50 ms (20 Hz) into `{"type":"plan_delta",
  "call_id": …, "text": accumulated_partial_or_latest_chunk, "done": false}`; a final event with
  `done:true` flushes. Old `app.js` ignores unknown `plan_delta` (switch default). Inbound delta
  handler never logs per token.
- **Control lane:** `log`, `logs`, `speak`, `speak_cancel` FIFO, bounded 300, drop oldest when full
  (same as current queue). `logs` initial replay only emitted on connect. Frame bursts cannot evict
  log/speak events anymore because they live in a separate slot.
- **Priority in `get()`:** `state`, then `plan_delta`, then `frame`, then `control`. Since each call
  returns one event and slot events arrive at bounded rate (state ≤ transition rate, frame ≤ 10/s,
  delta ≤ 20/s), control receives turns between frames/deltas. If a burst of states occurs, old
  unsent ones already coalesced. This keeps status/orb responsive during action frames.
- **Initial SSE handshake** (`server.py:events`): preserve exact sequence and yield dicts:
  1. `{"type":"state","state":agent.snapshot()}`
  2. `{"type":"logs","logs":agent.logs[-120:]}`
  3. if `agent.latest_frame`/frame exists: `{"type":"frame","ts":frame.ts,"gen":frame.gen,
     "width":frame.width,"height":frame.height}` (old client uses `ts`; extra keys additive)
  Keep 12 s keepalive `": keep-alive\n\n"` and `q.get()` wait_for pattern. Because `ClientChannel.get()`
  pops before returning and cancellation happens only while awaiting `_event.wait()`, a cancelled
  `wait_for(q.get(), 12)` cannot lose an unreturned event. Test this specifically.
- **Unsubscribe:** SSE generator finally calls `bus.unsubscribe(q)`; discarded channel is garbage
  collected. If `bus.count` drops to 0, FrameBroker idle cadence stops automatically on next wake.

**Mirror endpoint `/api/screen.jpg`**

- Response remains `image/jpeg`, `Cache-Control: no-store, max-age=0`. 404 if no frame yet.
- Add query `?gen=<n>` optional: if gen matches ring, return those exact bytes; else fall back to
  latest frame bytes. Add response headers `X-Frame-Gen`, `X-Frame-Ts` (additive, old clients ignore).
- If `If-None-Match: "g<gen>"` matches the served frame, optionally return 304? Keep simple: no 304
  required; no-store means browser/Image always fetches, localhost cost small. Do not add ETag if it
  would confuse old Image caching. Headers suffice.
- `/api/state` and `/api/health` can add `frame_gen`/`engine`; existing keys unchanged.
- Legacy attributes on agent preserved by properties: `agent.latest_frame -> frames.get()?.jpeg`,
  `agent.frame_ts -> frames.get()?.ts`, `agent.frame_size -> (w,h)`. (`latest_frame` updated on frame
  capture; `_publish_frame` is internalized.)

### 4.3 PlannerSlot — cancellation, streaming tokens, speculative hook

**Brain changes (`brain.py`)**

- Replace single `self._proc` with per-call process tracking. `BrainCall` starts
  `asyncio.create_subprocess_exec(..., start_new_session=True)` so it owns a process group.
- `BrainCall.cancel(grace_s=0.15)`:
  1. `os.killpg(proc.pid, signal.SIGTERM)` (fallback `proc.terminate()` if group missing); mark call
     cancelled synchronously so callbacks/result handlers ignore it immediately.
  2. await `proc.wait()` up to `grace_s`; if still running `os.killpg(proc.pid, signal.SIGKILL)`;
     await exit; cancel/cleanup reader tasks.
  Target: process group gone in ≤ 150–250 ms p95 (prototype assumes 120 ms).
- `BrainCall` results: parse NDJSON lines incrementally from stdout (`readline` loop) instead of
  `proc.communicate()` so text events can be forwarded through `on_delta`. Drain stderr concurrently
  into a bounded buffer (avoid pipe deadlock; current `communicate` drained both). Enforce total
  timeout with `asyncio.timeout(self.timeout)` around the call; on timeout kill process group and
  raise `BrainError(f"planner timed out after {int(self.timeout)}s")` (same message text preserved).
  `asyncio.CancelledError` kills group then re-raises.
- `on_delta(text)` called for each `type=="text"` event `part.text` (and optionally best-effort partial
  extraction of `"thought":"…"` from accumulated text for early UI display; clearly marked partial,
  never used for plan/action logic). If CLI emits only whole text parts, deltas may arrive near end;
  the hook is forward-compatible with true token streaming APIs.
- `start_decide(...)` accepts optional `updates: list[str]` (steer notes) and `on_delta`. `decide(...)`
  keeps signature and retries unparseable JSON once (same 2-attempt semantics and error note text)
  implemented by calling `_run_call` twice; parse retry kills/awaits prior process group cleanly.
  `cancel()` compatibility cancels all active calls (active + speculative).
- `normalize_decision`: keep return shape and limits (`MAX_ACTIONS=6`, thought ≤600, summary ≤500);
  additionally filter actions whose `type` not in `ALLOWED_ACTIONS` (currently only `type` is
  checked) so invalid actions never reach risk/exec probes; still accept single-action forms and
  `"done"` as today. `build_prompt` adds optional `USER UPDATES` block and a short batching note
  ("Clicking a new control may change the page; prefer repeatable keys or controls already visible;
  new UI that appears after a click will be re-observed automatically."). Keep prompt length/format
  and strict JSON reply contract unchanged.

**Planner call lifecycle**

- Orchestrator spawns planner only in `PLANNING` subphase with a fresh basis frame:
  `basis = await_fresh_frame(max_age_ms=BASIS_MAX_AGE_MS, reason="basis")` (implemented as a prep op
  event; no blocking inside orchestrator loop). Unique screenshot path per call:
  `SHOT_DIR / f"step-{task_id}-{plan_id}-{basis.gen}.jpg"`; `SHOT_PATH=/tmp/opencode/skydive_step.jpg`
  remains as a best-effort debug copy updated after write on the new unique path (avoids old
  cancelled subprocess reading a rewritten shared path). Prune files older than the last 4 calls
  after planner exit/cancel; delete call's unique file after planner finishes unless
  `SKYDIVE_KEEP_SHOTS=1`. Memory/disk bounded.
- Planner call record: `call_id` (monotonic), `plan_id`, `task_id`, `goal_epoch`, `basis_gen`,
  `basis_visual`, `basis_url`, `speculative: bool`, `retries`.
- `on_delta` callback → `UiBroadcaster.publish_token`/state? Deltas go directly through a coalescing
  poster bound to `(call_id, goal_epoch)`; orchestrator validates epoch before publishing or
  broadcaster is called from orchestrator handling `PlannerDelta` events. Simpler: `on_delta`
  enqueues `PlannerDelta` into inbox; orchestrator checks call_id/epoch and publishes coalesced
  `plan_delta` event at ≤20 Hz (drops if call stale). No log/state writes per token.
- `PlannerDecided` handler guards:
  1. `call_id == self._planner_call.id`, `phase == PLANNING`, `event.epoch == goal_epoch`. Else drop
     silently (stale/cancelled).
  2. Drift check: if `latest` frame is newer than basis, compute `url_changed(latest, basis)` or
     `drift(latest, basis) >= DRIFT_RATIO` → log `system` "Screen changed before acting — re-checking."
     (or warn? see §7 log style), increment `stale_aborts`, clear plan, if
     `stale_aborts_without_action >= MAX_STALE_ABORTS(4)` finalize error "The page kept changing
     before I could act."; else spawn fresh basis planner (new plan_id, step increments planner launch).
  3. If `done`: finalize `kind="done"` with summary (existing log/speak rules, speak only if
     `tts_enabled`). Clear active planner.
  4. Else validate/normalize actions, probe target bindings for coordinate actions via a single
     `Computer.probe_targets(actions)` call (one CDP evaluate returning descriptors for all coords
     under lock; timeout ~80 ms; failure → bindings None), build `Plan`, set phase ACTING, call
     `_advance_plan()`.
- **Speculative planning hook (optional, default off):** `PlannerSlot` maintains
  `active_call` and `spec_call`. A future policy can start `spec_call` with `speculative=True` from
  an anticipated basis (for example after the final action of a plan, the same trigger as normal
  planning; or later from streaming model partials). Rules: never more than one non-speculative
  call; one speculative call at a time; accepted only when its `(task_id, goal_epoch, plan_id
  generation, basis_gen)` equals current state and its drift check passes against current latest
  frame; otherwise its result is dropped silently with metric `speculative_discarded`. Speculative
  result never executes actions directly; it enters the same guard pipeline as a normal plan. For
  phase 1 implementation the flag stays off so latency/behaviour stay predictable; prototype includes
  the event distinction in interfaces.

### 4.4 Action executor and plan horizon (dispatch guards)

One atomic action at a time. `_advance_plan()` is called after plan creation, after each
`ActionDone` + fresh post-action frame, and after approval resolution. It does not await I/O; it
either dispatches an op or changes phase/state. The key guard logic:

```python
COMMIT_TYPES = {"click", "double_click", "right_click", "drag", "scroll",
                "navigate", "go_back", "reload"}
CONTINUATION_TYPES = {"type", "wait", "move"}           # keys allowed only if not Enter/Space
NAV_TYPES = {"navigate", "go_back", "reload"}

def _plan_verdict(self, plan: Plan) -> tuple[str, str]:
    # returns ("ok", reason) | ("boundary", reason) | ("abort", reason)
    if plan is None or plan.epoch != self.goal_epoch:
        return "abort", "epoch_changed"
    if plan.cursor >= len(plan.actions):
        return "boundary", "plan_done"
    if self.page_url != plan.basis_url:                 # live URL check (from latest capture/state)
        return "abort", "url_changed"
    if plan.terminated:
        return "boundary", "plan_terminated"
    if plan.cursor == 0:
        return "ok", "first_action"
    prev, action = plan.actions[plan.cursor - 1], plan.actions[plan.cursor]
    if prev["type"] in NAV_TYPES or prev["type"] in {"scroll", "drag"}:
        return "boundary", "commit_boundary"
    if is_enter_or_space_key(prev):
        return "boundary", "submit_key_boundary"       # re-observe after Enter/Space before more actions
    if action["type"] in CONTINUATION_TYPES or is_non_submit_key(action):
        return "ok", "continuation"
    if action["type"] in {"click", "double_click", "right_click"}:
        binding = plan.bindings[plan.cursor]
        if binding and binding.kind == "interactive" and binding.text:
            return "ok", "bound_click_candidate"       # live re-probe required before dispatch
        return "boundary", "target_unbound"
    return "boundary", "commit_boundary"               # drag/scroll/nav/key-submit as non-first
```

Dispatch sequence for the next action:

1. **Plan verdict** as above. If `abort`: clear plan, log system/warn stale note, phase THINKING,
   schedule fresh planner (step increments planner launch). If `boundary`: clear plan, phase THINKING,
   schedule planner using the existing fresh post-action frame (no stale trailing actions are
   executed; if reason is `target_unbound`/`commit_boundary` this is expected plan splitting, keep
   log quiet for `plan_done`/`commit_boundary`/`plan_terminated`, log `system` for unexpected looks
   like target mismatch only when coordinate target check fails later). If `ok`: continue.
2. **Pre-dispatch freshness/revalidation** (op `prep:pre_action`):
   - For `cursor == 0` or `bound_click_candidate`: await/require fresh frame captured after the last
     action settled and age ≤ `FRESH_MS` (`wait_fresh(reason="pre_action")`). If capture fails:
     retry as FrameBroker critical path; after 3 consecutive prep failures in a task finalize error.
   - Compare fresh frame to plan basis:
     - `url_changed(fresh, basis)` or `drift(fresh, basis) >= DRIFT_RATIO` → abort plan
       (`drift_at_dispatch`/`url_changed`), replan from the fresh frame.
     - This catches SPA redirects, ads/late loads, external user actions, or any change during the
       1–2 s planning window before the first action executes. It is intentionally discarded and
       re-planned rather than risk executing wrong coordinates.
   - For `bound_click_candidate` (`cursor > 0`): re-probe live target at coordinates and require
     `binding_now.sig == plan.bindings[cursor].sig` and `binding_now.kind == "interactive"`; else
     drop remaining coordinate action, log system "Target moved or changed mid-plan — re-checking
     before the next click.", replan from fresh frame. (Continuation actions `type`, non-submit
     `key`, `wait`, `move` skip the extra fresh capture when a post-action frame already exists,
     keeping click→type and click→arrow-key batch latency low; they still require URL unchanged
     and epoch unchanged.)
3. **Risk gate** (if `state["approval_enabled"]` truthy and action type in
   `{"click","double_click","right_click","key"}`): op `prep:risk_probe` calls refactored
   `Computer.probe_target(action)` once (same DOM evaluate as `assess_risk`, returns binding + label
   + risk decision using existing `RISK_RE` and length limits). `assess_risk(action)` remains as a
   wrapper returning `(risky, label)` for compatibility. If risky → enter WAITING_APPROVAL with
   `PendingApproval` bound to current plan/action/url/binding/fresh frame (see §4.5). If not risky →
   dispatch execution.
4. **Execution** (op `act:{n}`): set `status="acting"`, `action=desc` (via single combined state
   update to avoid the double state publish currently done for approval), log `action` desc before
   calling `Computer.execute(action, step=self.step, cancel=token)`; update history
   after `ActionDone` with the exact existing format `Step {step}: {desc} -> {result}`, trim 24;
   log `result`; trigger `post_action` capture (`priority=True`, after executor gate opens). On
   capture complete, orchestrator updates page info/frame UI and calls `_advance_plan()` (or starts
   planner if plan ended). UI post-action frame is also broadcast when capture completes (SSE frame
   event + mirror fetch).
   - `Computer.execute` changes: keep return strings **byte-for-byte** compatible; add optional
     keyword-only `cancel: CancelToken | None = None` and `on_progress: Callable[[str], None] | None`.
     Use `_sleep_cancellable(seconds, cancel)` for all post-action sleeps (checks token every ~30 ms
     or awaits `token.event` with timeout; default None behaves exactly as `asyncio.sleep`). Check
     token before input dispatch; do not interrupt input dispatch once `mouse.click`/`keyboard.press`
     started (wrap input section with `asyncio.shield` or simply no cancel points inside; it finishes
     its ≤300 ms atomic call). For `drag`, ensure `mouse.up()` in `finally` if an error/cancel occurs
     after `mouse.down()`. For `navigate`/`reload`/`go_back`, allow cancelling the *wait* on stable
     page (e.g., race `page.goto` task against cancel → if cancel requested, leave navigation to
     finish/stop and return "Navigation interrupted.") but never issue new input; post-action capture
     retries until page settles. Existing per-action Playwright timeouts remain; orchestrator adds a
     45 s wrapper timeout to `execute` to guarantee a crashed Playwright call cannot hang the task.
   - Executor gate: set `frames.pause_for_action(True)` just before dispatch; clear after `execute`
     returns (including exceptions/finally) and request `post_action` capture immediately. Because
     `Computer.lock` already serializes with in-flight capture, worst-case action start waits at most
     one capture (~150 ms) or `quiesce(timeout=0.08)` can be used before dispatch to avoid lock
     contention; capture will not start new background jobs while gate closed.
5. **Plan completion/boundary:** after plan's last action `ActionDone`, history updated and
   post-action frame arrives; clear plan (already done) and start planner directly with that fresh
   frame as basis if age ≤ 200 ms else `wait_fresh`. Step increments per planner launch; if
   `step > max_steps` finalize limit with exact existing summary
   `Stopped after {max_steps} steps. Tell me to continue if you want me to keep going.` kind `limit`.

### 4.5 Risk gate and approval state

Preserve UI shapes and messages exactly:

```python
pending = {
    "id": uuid.uuid4().hex[:8],
    "text": f"Allow Skydive to {label}?",
    "detail": "Ask before high-impact actions is on. Approve to run this action, or Cancel to stop.",
    "label": label,
}
```

- Entering WAITING_APPROVAL: increment `pending_id`; record `PendingApproval`; log `approval`
  `Waiting for your approval to {label}`; set status `waiting_approval`, `pending=pending`,
  `action=label`, `thought=""` in one state update; publish state; start 500 ms monitor cadence in
  FrameBroker mode (already driven by mode_fn) and register `ApprovalGate` snapshot
  `(url, binding, coords, frame_gen)`.
- **Monitor / live-page invalidation:** each new frame while `waiting_approval` (or a lightweight
  probe timer every 500 ms) checks:
  - `page_url != pending.url` → stale;
  - if action is coordinate click/dbl/right: probe live descriptor at `(x,y)`; if
    `pending.binding is not None and live.sig != pending.binding.sig` → stale; if probe fails
    (page crashed/navigating) → don't auto-execute, mark stale if URL changed or probe errors twice
    in a row.
  - On stale: generate `ApprovalStale(pending_id, reason)` → orchestrator clears `pending`, logs
    `system` "Page changed while waiting for approval — dismissed stale approval and re-checking.",
    sets status `thinking`, resolves old approval reply waiter with superseded/None, drops plan,
    schedules fresh planner. Any later `/api/approval` (old or new UI) hits no pending → 409
    "Nothing is waiting for approval." Old pending id specifically gets 409 stale message.
  - While waiting, STOP/STEER/INTERRUPT supersede pending approval similarly (no deny log, no
    `denied` finalize, pending cleared from state immediately).
- **Resolve approval:** `resolve_approval(approve, pending_id=None) -> (ok, message)`:
  - no pending → `(False, "Nothing is waiting for approval.")`.
  - provided `pending_id` mismatch → `(False, "That approval is no longer pending.")`.
  - if `approve=false`: clear plan/pending; finalize `kind="denied"`, summary exactly
    `Stopped before {label} — waiting for your approval.` (warn log, no speak because kind not in
    speak set? Current `_finish_task` speaks unless kind in ("stopped","error") — check: denied
    currently DOES publish speak because condition `kind not in ("stopped", "error")` includes denied
    and summary non-empty! Wait current code line 266: `if summary and self.state.get("tts_enabled")
    and kind not in ("stopped", "error"): bus.publish speak summary`. So denied speaks
    "Stopped before click Send — waiting for your approval." Preserve existing behavior or note?
    Preserve to be compatible; do not silently change. Mention in compatibility contract.)
  - if `approve=true`: revalidate before dispatch on live page: run fresh frame capture
    (`post_approval`, drift check vs pending snapshot/frame? At minimum binding + URL + fresh frame
    drift vs pre-approval snapshot) and live target binding probe; if mismatch/URL changed/drift →
    treat as stale (dismiss + replan), do **not** execute the approved action. Else log `approval`
    `Approved: {label}`, clear pending (state `pending=None`), set status `acting`/execute via
    executor with current `action` desc/`_advance_plan` continuing at `pending.cursor` (the plan's
    cursor was not advanced past the pending action). Do not publish a separate `status="waiting_approval"`
    transition if stale.
- Risk detection stays label-based and best-effort (existing limitation documented in README);
  refactor `assess_risk` DOM evaluate into `probe_target` so the same code yields
  `TargetBinding` + risk label, avoiding duplicated JS snippets. Probe failures still fail-safe to
  `risky=False` exactly as current code does; monitor treats probe instability conservatively only
  for coordinate binds (URL check still works).
- Old `/api/approval {"approve": true}` without `id` continues to resolve the current pending
  approval (so old `app.js` works unchanged). New `app.js` sends `{"approve": ..., "id": pending.id}`.
  Residual race for old clients (clicking an old bar after a new pending replaced it within the
  same task) is bounded: pending replacement requires a stale→replan→1–2 s planner→risk cycle, and
  old state update hides the bar; document as accepted compatibility tradeoff until UI always sends id.
- `/api/command` routing while pending (in `agent.handle_text_command` / server) keeps existing
  regexes and messages: approve regex → resolve true; deny regex → resolve false; stop word → stop;
  otherwise 409 "Skydive is waiting for approval. Click Approve or Cancel, or say “approve” /
  “cancel”." Explicit new `mode:"steer"|"interrupt"` body bypasses pending 409 and supersedes
  approval intentionally; old clients never send `mode`.

### 4.6 Task control: submit, steering, interrupt, stop

All control methods on `RealtimeAgent` validate/coalesce then enqueue an event with a reply future;
the orchestrator fulfills the future synchronously when it handles the event, preserving existing
return tuples/status codes.

- **submit_task(text, source) -> (ok, msg)**
  - empty → `(False, "Tell me what to do on the computer.")`.
  - `phase != idle` → `(False, "Skydive is busy. Press Stop first, then try again.")` (exact).
  - else new `TaskState(task_id += 1, goal=text, source=source, history=[], step=0,
    max_steps=snapshot(state.max_steps), steer_notes=[], goal_epoch += 1, stale_aborts=0,
    planner_retries=0, action_timeout_count=0)`.
  - log `user` text detail=source; status `thinking` with reset fields `goal, task_id, step=0,
    thought="", action="", pending=None, latency_ms=0`; schedule basis capture/planner; return
    `(True, "started")`. Notify broadcaster `cancel_speech("new_goal")`? Only new speech events
    conflict; adding `speak_cancel` on new task/steer is additive safe (old UI ignores); pre-existing
    TTS may continue in old UI until new UI handles event; harmless.
- **steer(text, source) -> (ok, msg)** (new; used by `POST /api/command {"mode":"steer"}` and voice
  barge-in; if idle, behaves like submit returning `"started"`; while busy returns `result:"steered"`):
  - `goal_epoch += 1`; append `text` to `task.steer_notes` (wire `state.goal` becomes
    `f"{original}\nUpdate: {text}"`? Simpler: keep `state.goal` = latest effective instruction;
    preserve original separately internal `task.goal`; prompt gets original + list of updates so
    model sees chronology). For UI/debug, set `state.goal` to latest combined short text (app.js does
    not render goal, so safe). Log `user` text with `detail=f"steer:{source}"` (uses existing kind
    `user`, no new icon needed).
  - **Synchronously invalidate control:** cancel active planner call (`BrainCall.cancel()`, kill
    pgid); clear `plan`, drop any pending/prep ops via tokens, supersede pending approval (clear
    `state.pending=None` and monitor binding; no denial finish), increment `plan_id`.
  - `state` updates: status `thinking`, action "", thought "", pending None; reset planner retry
    counters; do not reset `step`/history/task_id (steering refines same task).
  - If executor action is in flight: set `replan_after_action=True`; when `ActionDone` + post-action
    frame arrive, append truthful history, log result/abort old plan, and start planner from the
    fresh frame. Do not start planner concurrently with action because its basis would be stale.
  - If no action in flight: start planner immediately after fresh basis (`<=200 ms`).
  - Multiple steers while planner starting coalesce: if previous steer is still pending in inbox /
    planner basis capture not yet launched, merge notes and only one planner launches; each new
    steer still cancels any spawned planner call.
  - Return `(True, "steered")`; server response `{"ok": true, "result": "steered", "message": "Updated."}`.
- **interrupt(goal, source) -> (ok, msg)** (`POST /api/command {"mode":"interrupt"}`):
  - While idle = submit.
  - While busy: `goal_epoch += 1`; cancel planner; supersede approval; clear plan; mark
    `interrupt_pending = (goal, source)`; log optional `system` "Interrupting current task.".
  - If no action in flight: finalize old task without "Stopped."? Transition straight to new task:
    set old task inactive, increment new `task_id` in submit, status `thinking`, reset step/history,
    log user new goal, start planner; ensure single state transitions and old task never calls
    `_finalize_stopped` after. Implementation: handle in orchestrator `_begin_new_task` directly rather
    than `finalize + submit` to avoid double speak; if action in flight set `finish_after_action =
    "interrupt"` and status `stopping`; `ActionDone` handling executes the replacement immediately.
  - Return `(True, "interrupted")` / response `{"ok": true, "result": "interrupted", ...}`.
- **stop() -> None** (existing POST `/api/stop`, Stop keywords):
  - If idle: immediate return (no state change/log; current behavior keeps `stop()` no-op if
    not running/task).
  - Else: `goal_epoch += 1`; set `cancel_requested`-equivalent flag in TaskState; cancel active
    (and speculative) planner calls (process group kill scheduled immediately); supersede pending
    approval; clear plan/prep ops (cancel tokens; futures "Cancelled"); set status `stopping`,
    `pending=None`; if no executor action in flight → finalize `kind="stopped"`, summary `"Stopped."`,
    success False (log system "Stopped.", no speak). If action in flight: set
    `finish_after_action="stopped"`; `ActionDone`/post-capture handler finalizes stopped; stop reply
    future resolves on finalize. `server.stop` awaits reply with timeout 1.5–2 s then returns HTTP ok
    (UI state already `stopping` via SSE; prevents HTTP hanging on slow navigation while keeping
    new submit 409 busy until truly idle). Preserve `cancel_requested` attr? No external code reads
    it; documented compatibility table.
- **handle_text_command(text, source, mode=None)**: centralize `/api/command` logic currently in
  `server.py:post_command` (pending approval routing, stop regex
  `^(stop|cancel|abort|halt)( now| please)?[.!]*$`, empty check, busy behavior, explicit
  `mode=="steer"|"interrupt"` handling). Keep exact regexes/messages. Server becomes thin JSON/status
  mapping. Approve/deny regexes must run before stop ("cancel" deny regex vs stop? Current pending
  block order: approve regex, deny regex, then `\b(stop|abort|halt)\b`; preserve exactly! Note
  "cancel" while pending denies; while not pending "cancel" matches stop regex; keep).
- **Settings:** `set_settings(approval_enabled, tts_enabled, max_steps)` can remain synchronous on
  agent state (called from server handler same loop) and publish coalesced state; orchestrator reads
  `approval_enabled` live during risk gate like current code, `tts_enabled` at finalize, and
  `max_steps` snapshot at submit (current `_run_task` reads once at start). `tts_enabled` toggled off
  may publish no speak.

### 4.7 Reset and startup/shutdown mapping

- `startup()`: connect computer, set page state from page_info (existing log ready or warn waiting
  for CDP text preserved), start FrameBroker + orchestrator if not started, schedule `_startup_frame`
  preserving 1.2 s delay and 20×1 s `prepare_home()` retries + frame capture; after home info set,
  request immediate capture (`startup`/`request`) instead of direct `_sync_frame`; wake/idle scheduler.
  `reset_computer()` while idle (`phase==idle`, not busy): call `prepare_home()` (unchanged error
  message), log system "Opened the Skydive Lab home page.", request immediate capture with timeout
  ~8 s similar existing wait_for, set page state from info, return same tuples. Frame generation
  continues monotonic; no task/epoch changes needed because idle.
- `shutdown()` (new): cancel orchestrator task, cancel all BrainCalls/process groups, cancel ops,
  stop FrameBroker (`close()`), fail pending reply futures; called in `server.py` lifespan
  `finally` after poller cancel. On exception during shutdown log to stderr only (no event loop
  assumptions).
- `Bus` count/clients: FrameBroker reads `bus.count`; subscription wakes broker? Add
  `bus.on_subscribe` callback optional to request an immediate idle capture if latest age >500 ms.
  Keep server `frame_poller` removed or turned into a no-op; lifespan no longer needs its own
  poller task because broker owns cadence. If migration wants fallback, `SKYDIVE_LEGACY_POLLER=1`
  keeps old poller and broker idle cadence disabled.

### 4.8 UI broadcast events and wire state (compatibility contract)

State keys (all existing keys/types preserved):

| Key | Behavior |
| --- | --- |
| `status` | Exactly `idle`, `thinking`, `acting`, `waiting_approval`, `stopping`; old UI styling works unchanged. |
| `goal`, `task_id`, `step`, `max_steps`, `thought`, `action`, `approval_enabled`, `tts_enabled`, `pending`, `page{url,title}`, `model`, `latency_ms`, `updated_at` | Same meanings/types. `pending` null or `{id,text,detail,label}`; `page` url/title consistent with latest captured frame; `latency_ms` last successful planner latency in ms as today; `updated_at` wall time. |
| `phase` *(additive)* | Optional internal sub-activity string (`observing|planning|revalidating|executing|awaiting_approval_revalidation|...`); old UI ignores. |
| `plan_id` *(additive)* | Optional int current plan generation for diagnostics. |

SSE event types:

| Event | Change |
| --- | --- |
| `state` | Same `{"type":"state","state":snapshot}`; coalesced latest-wins per client. |
| `logs` / `log` | Same shapes `{"type":"logs","logs":[...]}`, `{"type":"log","item":{id,time,kind,text,detail?}}`. Log kinds restricted to existing palette (`user,thought,action,result,done,error,warn,approval,system`) so old `ICONS` never shows generic bullet for new logs. `MAX_LOGS=160` preserved; replay last 120. |
| `frame` | Same `{"type":"frame","ts":float,"width":int,"height":int}` plus additive `gen:int`. Coalesced latest-wins/emitted ≤10 Hz. Initial subscribe event also has width/height/gen. Old app.js uses `ev.ts`; new app.js uses `ev.gen`. |
| `speak` | Same `{"type":"speak","text":...}`; emitted on finalize when `tts_enabled` and kind not in (`stopped`,`error`) exactly current rule. Optionally add additive `"id":"..."`. |
| `plan_delta` *(new)* | `{"type":"plan_delta","call_id":int,"text":str,"done":bool}` coalesced ≤20 Hz for partial thought/stream display; old app.js ignores. |
| `speak_cancel` *(new)* | `{"type":"speak_cancel","reason":"barge_in|new_goal|steer|stop"}`; emitted on stop/steer/new task/interrupt, and server may publish on barge-in trigger; old app.js ignores; new app.js pauses audio. |

Human-facing message compatibility check-list (must stay exact):

- busy 409: `Skydive is busy. Press Stop first, then try again.`
- empty command 400: `Say or type a command first.`
- approval prompt: `Allow Skydive to {label}?` + existing detail text; log `Waiting for your approval to {label}`.
- denied finalize summary: `Stopped before {label} — waiting for your approval.` (kind `denied`, log `warn`); note speak rule in current `_finish_task` speaks denied summaries because only stopped/error are excluded — preserve existing rule verbatim.
- stopped summary `Stopped.` kind `stopped` (no speak); limit summary unchanged; error `I hit an error: {msg}` kind `error`; done summary kind `done` with speak if enabled.
- approval resolution messages: `Approved.` / `Cancelled.` / `Stopped.`; pending-state 409 message unchanged.
- startup log ready/warn strings unchanged; reset log string unchanged.

---

## 5. How stale actions are prevented (guard catalogue)

| Guard | When checked | Data compared | Action on failure |
| --- | --- | --- | --- |
| **G1 Goal epoch** | Every planner/action/prep result and before dispatch; steer/stop/interrupt increment `goal_epoch` synchronously. | `plan.epoch == task.goal_epoch`, op call ids. | Ignore stale event; never dispatch; dropped plan/approval; new plan only after fresh basis and in-flight action completion. |
| **G2 Fresh planner basis** | Before starting planner. | Latest frame age (`mono`) ≤ 200 ms; else request/wait fresh capture; basis stores `gen,url,thumb`. | Wait/retry capture; critical capture failure after retries → finish error (bounded). |
| **G3 Drift before acting** | On `PlannerDecided` (against newest available frame) and again on pre-action fresh frame before first action. | `url_changed(latest,basis)` OR `drift(latest,basis) >= 0.25` (64×36 thumb, 8×4 grid, cell Δ≥18). | Discard plan stale, log system note, increment `stale_aborts` without action, replan from fresh frame; `>=4` consecutive aborts with no action → finish error "The page kept changing before I could act." |
| **G4 Fresh frame before coordinate/first dispatch** | Prep op before `cursor==0` or bound continuation click. | Capture after previous action completed; age ≤ 250 ms; URL/visual vs basis/drift. | Abort plan and replan; capture failure retries then task error. |
| **G5 Plan horizon** | After every action before next (`_plan_verdict`). | Previous action class/type; URL vs basis; whether plan terminated; action class. | Drop remaining actions at safe boundary, replan on fresh post-action frame; never execute trailing clicks/typing from an old screenshot; after `navigate/go_back/reload/scroll/drag` plan always terminates; `Enter/Space` key (submit-like) ends plan continuation; continuation allowed only `type`, non-submit `key`, `wait`, `move` and only if URL unchanged. |
| **G6 Live target binding** | Plan creation (one batched DOM probe for all coordinate actions) and again before each continuation coordinate click. | `TargetBinding.sig` (tag/role/label text) at `(x,y)`; only interactive non-empty labels are candidate batch continuations. | Binding missing/changed → drop trailing coordinate action before dispatch, log system "Target moved or changed mid-plan — re-checking before the next click.", replan fresh. |
| **G7 Approval binding + live monitor** | Entering WAITING_APPROVAL stores action fingerprint, URL, target binding, frame; monitor every 500 ms / each frame checks URL and live target; approve revalidates fresh frame + binding before dispatch. | `pending.url`, `pending.binding.sig`, fresh frame drift/URL, action fingerprint. | Auto-dismiss pending approval (state `pending=None`, status thinking, log system), drop plan, replan; stale Approve returns 409 and cannot execute. Cross-epoch approval resolution rejected. |
| **G8 Atomic action boundary** | Stop/steer/interrupt during in-flight action. | `executor_task` state, cancel token; epoch bump blocks new dispatch. | In-flight input completes atomically (short click/key/type/drag with mouseup safety); post-action capture + truthful history logged; then stopped/interrupt/steer behavior; no second stale action. Navigation wait cancelable/ended; next basis is post-navigation stable frame. |
| **G9 History truthfulness** | After every executed action. | `Step {step}: {desc} -> {result}` appended; max 24 kept; prompt sends last 12. | Prompt/planning always sees real results; planned-but-dropped actions never appear as executed; model gets fresh current frame + history on replan. |
| **G10 Speculative fencing** | Optional speculative planner result commit. | `(task_id, goal_epoch, plan_generation, basis_gen)` exact match + drift check against latest frame. | Silently discard result/metric; never execute or mutate state/logs. |

**Why visual drift alone is not trusted:** it is only used across a *quiet* window (planning) and
for a fresh capture before first action; during batches a planned click may intentionally change
pixels, so mid-plan guards rely on URL + target bindings + horizon rules instead of comparing to the
old basis. This avoids false aborts from caret blink/typing while still blocking modal/navigation
stale clicks.

**Dynamic pages / heavy animation:** if drift triggers repeatedly with no action executed, bounded
guard (`MAX_STALE_ABORTS=4`) ends with error rather than burning planner calls forever. Keep-alive
frames during planning help detect drift earlier; they never bypass G2/G3.

---

## 6. Backpressure and coalescing rules (consolidated)

| Pipeline | Rule |
| --- | --- |
| Capture requests | Single-flight (`capture_in_flight` bool/lock); desired slot only (latest wins); quality = max desired; trigger priority; at most one follow-up capture ("again") after current completes; drop/merge counters. |
| Frame buffer | One `latest` frozen `Frame`; ring 12 exact gen frames for UI exact fetch; bytes immutable; memory ~12×JPEG (bounded <~3 MB). Consumers never mutate bytes. |
| Frame publish | SSE frame notice coalesced per client (latest slot); global minimum notice interval 100 ms; only publish when `bus.count > 0` for idle/keepalive triggers; task-critical frames always update latest/ring even with no clients. |
| Capture failure | Idle backoff 0.25 s→0.5→1→2→5 s cap; log one warn per streak transition; critical path retries 2 quick times (150 ms/400 ms) then error event; never publish duplicate gen. |
| UI state | Full snapshot per `state` event; per-client slot latest replaces unsent older state; publisher may rate-limit high-frequency fields (phase/token) but transitions always publish immediately. No diff protocol. |
| UI frame mirror | Client loader single-flight; only latest wanted `gen` queued; monotonic display (`if fetchedGen < shownGen ignore`); no overlapping parallel Image fetches; bounded latency by load RTT; old `?ts=` still works. |
| UI token deltas | Slot latest; producer coalesces at 50 ms (20 Hz) accumulating/carrying latest partial; final event flushes; never log per token; old UI ignores event type. |
| Control events (log/speak/logs) | Per-client FIFO cap 300 drop oldest (same as today); logs ring max 160; didn't get evicted by frame/token bursts (separate lanes); `speak`/`speak_cancel` in control lane; if full oldest log dropped first ideally separate sub-cap logs ≤250 and control reliable 50. |
| Approval resolution | Single pending; idempotent by `pending_id`; concurrent Approve clicks resolve once, second gets 409/no-op; steer/stop/deny/stale clear pending and reply futures. |
| Steering input | Latest steer wins while planner starting; coalesce pending steers into `steer_notes`; each steer cancels existing planner; no command queue backlog for goals (submit rejects while busy unless mode). |
| Planner | At most 1 active (plus optional 1 speculative off by default); cancel in-flight on supersede; stale callbacks ignored; one CLI process group per active call; unique screenshot file with cleanup. |
| Executor | Strictly one atomic action at a time; no action queue beyond current `Plan.actions` bounded 6; steering/stop set epochs so queue drains without dispatch; navigation wait cancellation bounded. |
| SSE clients | Each client channel independent; slow client gets coalesced latest state/frame/token and newest logs within cap; no server-side blocking; keepalive 12 s; subscribe count affects idle capture only, never spawns per-client pollers. |

---

## 7. Error handling, failure recovery, watchdogs

| Failure | Detection | Recovery / user-visible result |
| --- | --- | --- |
| Unparseable model JSON | `Brain.decide` parse fails twice (existing 2-attempt loop) | Raises `BrainError("planner did not return valid JSON")` → orchestrator planner failure path → finalize error `I hit an error: planner did not return valid JSON` (after retry policy below). |
| Planner CLI transient failure / timeout | `BrainError` from no text/timeout; classify transient (empty output/timed out) vs non-transient (auth/quota/parse) conservatively; timeouts kill process group. | Up to `PLANNER_RETRIES=1` per plan if no action executed since last decision: schedule retry after 400 ms (cancelable by steer/stop) with same basis if still fresh else fresh capture. Exhausted or error after action → finalize error exact `I hit an error: {msg}`; no speak. Stop/steer cancellation is intentional, no error. |
| Frame capture error / CDP disconnect | `Computer._ensure_locked` reconnect attempt + capture exception/timeouts; `FrameUnavailable` waiter timeouts. | Idle: backoff, log warn once per streak, mirror keeps last frame + live-dot logic unchanged. Task critical path: quick retries 2× (150/400 ms), then planner never launches on stale basis; if 3 consecutive critical capture/prep failures finalize error `I hit an error: Could not capture the browser.`; navigations retry until stable bounded by action timeout. |
| Action returns error string (`Error executing …`, navigation problem, unknown action) | `Computer.execute` catches and returns string (no raise), same as today. | Append exact result to history, log `result`; replan normally so model can adapt. Consecutive `execute` thrown/timeouts count: 3 in a row finalize error. |
| Executor task crash / action timeout | `asyncio.wait_for` 45 s wrapper; task exception observed by op done callback. | Synthesize result string `Error executing {type}: {reason}` into history/log if possible; log error; if task still active and no result, clear executor gate and replan once if budget; repeated crashes finalize error. Release `frames.pause_for_action(False)` in finally; release mouse down if drag managed inside execute. |
| Plan stale abort loop | `stale_aborts` counter increments on G3/G7 stale dismissals when no action executed; reset on any successful action. | `MAX_STALE_ABORTS=4` consecutive stale aborts with no action → finalize `kind="error"` summary `The page kept changing before I could act.`; with actions executed, stale abort simply replans within max_steps. |
| Approval stale / page navigation while waiting | 500 ms monitor + URL/binding probe; approve revalidation. | Auto-dismiss pending, log system note, replan; late approval 409; never execute old action. |
| Brain process crash/cleanup | Call owns process group; timeout/cancel/exit always in finally. | Process group killed (TERM 150 ms→KILL); unique shot cleaned; `self._procs` set updated; shutdown cancels all; no zombies/orphans. |
| Orchestrator unexpected exception | Event-loop try/except around `_handle(ev)`; invariant checks. | Log error internally; if task active finalize `kind="error"` `I hit an error: internal error` (sanitized message ≤240 chars) and cancel active planner/ops/approval; reset to IDLE; keep orchestrator loop alive. Reply futures for pending HTTP command handlers are resolved with an error so they do not hang. |
| FrameBroker worker crashes | Supervisor wrapper around `broker.run()`; done callback logs and restarts with backoff 0.5→2→5 s unless shutting down. | Mirror keeps last frame; task critical capture errors surface normally until broker returns. |
| Stop during action / approval / planner | Stop handler epoch + cancellation; reply future resolves at finalize. | Approval superseded no denial log; planner killed; atomic action finishes or cancellable settle/nav wait aborted, truthful log result, finalize `Stopped.` kind stopped; status `stopping` until truly idle; submit stays 409 until idle. |
| Client disconnect / slow client | SSE generator finally unsubscribes; channel bounded; bus.count drops. | No effect on running task/approval; idle cadence stops when count=0; channel GC; reconnect gets fresh full snapshot state/logs/frame. |
| Startup browser unavailable | `computer.connect` exception in `startup`, `_startup_frame` retries 20×1 s as current. | Keep existing warning log/message and UI connecting state; captures warn/backoff; planner critical capture failure gives normal error if user submits. |
| Settings changed mid-task | approval_enabled live at risk gate; tts_enabled live at finalize; max_steps snapshot at submit. | Existing behavior preserved (max_steps change applies next task). |
| Reset while busy | `reset_computer` detects busy (`phase != idle`). | Returns existing `(False, "Skydive is busy. Press Stop first.")`; HTTP 409 unchanged. |

---

## 8. Exact changes mapped to current files/functions

### New module: `realtime.py` (core, ~450–650 LOC)

Contains `Frame`, `FrameMeta`/thumb helpers, `FrameBroker`, `ClientChannel`, `UiBroadcaster`
(alias `Broadcaster = UiBroadcaster` for any importer), `PendingApproval`, `Plan`, `TargetBinding`,
event dataclasses, `RealtimeAgent` orchestrator + public compatibility methods. Imports `Brain`,
`BrainError`, `BrainCancelled`, `Computer`, `LAB_BASE` from existing modules; does not import FastAPI.
No circular import: `server.py` imports `Agent`/`RealtimeAgent` from `realtime.py` (or via `agent.py`
shim). Optional split later if file grows: `realtime_frames.py` + `realtime.py`; project style is
flat modules, so one file is acceptable initially.

### `agent.py`

| Current symbol | Change |
| --- | --- |
| `Broadcaster` | Moved/replaced by `UiBroadcaster`/`ClientChannel` in `realtime.py`; keep `Broadcaster = UiBroadcaster` alias in `agent.py` if anything imports it. `subscribe/unsubscribe/publish/count` signatures preserved; `publish` coalesces state/frame/plan_delta. |
| `Agent` | After cutover, `Agent = RealtimeAgent` compatibility alias (old class removed or kept behind temporary `LegacyAgent` during phase 1–3). All public methods/attrs preserved: `computer`, `brain`, `bus`, `logs`, `latest_frame` property, `frame_ts` property, `frame_size` property, `state`, `running` property (`phase != idle`), `current_goal`, `snapshot()`, `set_settings()`, `submit_task(text, source)` async tuple, `stop()` async, `resolve_approval(approve, pending_id=None)`, `reset_computer()`, `startup()`, `capture_idle_frame(publish=True)`, `log(kind,text,detail)`. Add `handle_text_command(...)`, `steer(...)`, `interrupt(...)`, `shutdown()`. |
| `snapshot` / `set_state` / `log` | Keep snapshot deep-copying `pending`/`page`; internal `_apply_state(**changes)` mutates state + `updated_at` + publishes coalesced `state`; `set_state` can remain public alias calling same but orchestrator is only caller. `log` same item shape/id/time/kind/text/detail, `MAX_LOGS=160`, publish `log` event. |
| `_publish_frame` / `_sync_frame` / `frame_ts` / `latest_frame` | Replaced by `FrameBroker`; `_sync_frame` deleted; `latest_frame`/`frame_ts` properties forward to broker latest; `_save_shot(jpeg)` preserved path compatibility but called with unique per-call path helper inside planner slot; keep best-effort copy at `SHOT_PATH` for debugging. |
| `capture_idle_frame` | Thin wrapper: if `phase == idle and bus.count > 0`, `frames.request("idle", quality=70)`; `publish` param accepted ignored/delegated for compatibility. |
| `startup` / `_startup_frame` | `startup()` connects computer, logs ready/warn same text, starts orchestrator + broker tasks, schedules `_startup_frame` (same 1.2 s delay, 20×1 s `prepare_home` retries, page state update, immediate capture request). Add `shutdown()`. |
| `_request_approval` / `resolve_approval` / `_approval_future` | Replaced by `ApprovalGate` fields in orchestrator + pending dict/UI state exact; `resolve_approval(approve, pending_id=None)` returns bool for old callers plus internal result tuple for messages; monitor + revalidation added; no single blocking future awaited inside task action loop, orchestrator transitions via events. |
| `submit_task` / `stop` / `cancel_requested` / `_task` | Event-driven control methods with same return/behaviour; `cancel_requested` no longer used internally (epoch + phase replace it); `_task` replaced by orchestrator + op handles; busy 409 message exact; stop semantics improved as §4.6. |
| `_finish_task` | Becomes orchestrator `_finalize(kind, summary, success)` preserving log kind mapping and speak rule exactly (log done/summary, warn denied/limit, error log error line + summary speak? Current error: `_finish_task` logs `error` summary in `_finish_task` plus `_run_task` logs error detail line; preserve both visible logs/messages), status reset `idle` with `action="", pending=None, thought=""`, speak emission condition unchanged, TTS publishes via bus `speak`. Ensure finalize idempotent per task id/epoch. |
| `_run_task` | Removed; logic split into orchestrator event handlers (`Submit`, `_start_planner`, `_on_planner_decided`, `_advance_plan`, `_dispatch_action`, `_on_action_done`, `_on_approval_*`, `_finalize`). Keep history format/trim/prompt parameters/max_steps semantics identical. |
| `set_settings` | Keep signature + clamped `max_steps` 1..60 and snapshot return; publishes state via coalesced broadcaster. |
| `reset_computer` | Keep exact busy check/messages; use `frames.capture_now("request", quality=72)` or request+timeout after `prepare_home`; page state update/log same. |

### `brain.py`

| Current symbol | Change |
| --- | --- |
| `DEFAULT_MODEL`, `ALLOWED_ACTIONS`, `MAX_ACTIONS` | Unchanged (normalize validates against `ALLOWED_ACTIONS` additionally). |
| `build_prompt(...)` | Add optional keyword-only `updates: list[str] | None = None` appended as `USER UPDATES` block; preserve existing arguments/output for old callers. Add short batching hint; no other format changes. |
| `normalize_decision` | Keep return shapes; drop actions whose type not in `ALLOWED_ACTIONS` (and keep "done"/summary fallback behavior). |
| `Brain.__init__` | Replace single `_proc` with `self._calls: set[BrainCall]` (keep `_proc` alias/None if desired); `last_latency_ms` preserved for compatibility; `timeout`, cwd, env unchanged. |
| `Brain._invoke` | Refactor into `_run_call(prompt, shot_path, on_delta, call)` streaming NDJSON stdout + concurrent stderr drain + `asyncio.timeout` + process group (`start_new_session=True`); return text; killpg on timeout/cancel; preserve error detail formatting (`OpenCode Go returned no text: ...`). |
| `Brain.decide` | Keep exact signature/return; implement via `_run_call` with same 2-attempt unparseable retry and `last_latency_ms` update; accepts optional internal hooks only via new `start_decide`. |
| `Brain.cancel` | Cancel all active `BrainCall`s (process groups) with TERM 150 ms→KILL; compatibility for old agent/shutdown. |
| `Brain.start_decide` / `BrainCall` | New streaming/cancellable interface in §3.4; unique call_id; creates task running decide-loop (parse retry) optionally calling `on_delta`; result normalized decision; `cancel(grace_s=0.15)`. |

### `computer.py`

| Current symbol | Change |
| --- | --- |
| `RISK_RE`, `normalize_key`, `normalize_url`, `safe_int`, `LAB_BASE`, `CDP_URL` | Unchanged. `is_enter_or_space_key` helper can live in realtime or computer (`normalize_key` + check). |
| `Computer.lock` | Remains single serialization lock for page operations to keep input/capture safe; FrameBroker single-flight + action gate prevents queue pileups; add capture timeout wrapper at broker/caller so a cancelled waiter doesn't hold lock. Avoid holding lock across long cancellable sleeps? `execute` still holds lock during settle sleeps 150–330 ms as today for compatibility; navigate 850 ms+ load holds it but broker pauses during action and next frame captures after completion. |
| `screenshot`, `page_info` | Keep for compatibility; used inside new `capture_frame`. |
| **`capture_frame(quality)`** *(new)* | Under `self.lock`: `_ensure_locked`, read url before, `page.screenshot(type="jpeg", quality=quality, timeout=20000)`, read page_info; if URL changed between before/after retry once (bounded) else attach consistent info; return `(jpeg_bytes, info, (w,h))` computing size via `image_size`. |
| `assess_risk(action)` | Keep exact signature/behavior; refactor its JS evaluate blocks into `probe_target(action)` + shared builder so no duplicated DOM logic. Returns `(risky, label)` using same `RISK_RE`, length limits, exception → `(False, "")` fail-safe. |
| **`probe_target(action)` / `probe_targets(actions)`** *(new)* | Same DOM evaluate as risk; returns `{kind: interactive|plain, text, tag, role, sig, url, title}` for coordinate actions, or active-element/form submit info for Enter/Space keys; `sig` derived from stable descriptor (tag|role|normalized text|id-ish) not from coordinates; one evaluate call for a list of coords when building plan bindings (reduces CDP round trips). Errors return None rather than raising. |
| **`execute(action, step=0, *, cancel=None, on_progress=None)`** | Preserve return strings and existing behavior/default sleeps exactly. Make sleeps cancellable via helper (`_sleep(seconds, cancel)`) and check cancel before dispatch; keep input dispatch atomic/shielded; wrap drag `mouse.up()` in finally; cancellation during navigation wait returns `"Navigation interrupted."` without throwing; optional `on_progress` notifies stage (optional); unknown/error strings unchanged. No approval logic moves here. |
| `prepare_home`, `open_lab_home`, `connect`, `_pick_page`, `_ensure_locked`, `image_size`, `describe_action` | Unchanged except `prepare_home` callers now request broker frame after reset/startup. Ensure `connect`/`_ensure_locked` callable by broker and startup safely (lock reentrant not needed; all calls acquire lock). |

### `server.py`

| Current symbol | Change |
| --- | --- |
| `from agent import Agent` / `agent = Agent()` | Instantiate `RealtimeAgent` (import from `agent` shim or `realtime`); `agent` remains module singleton exposing old attributes used in endpoints. |
| `frame_poller` | Remove task creation from `lifespan`; delete function or keep as compatibility no-op when broker owns idle cadence. `lifespan`: `await agent.startup()`; create startup STT warm task as today; finally `await agent.shutdown()` (plus cancel leftover tasks), no direct poller.cancel needed. |
| `sse(event)` | Unchanged. |
| `events(request)` | Mostly unchanged: `q = agent.bus.subscribe()` returns `ClientChannel` with same `get()`. Initial frame yield includes full meta: `{"type":"frame","ts":..., "gen":..., "width":..., "height":...}`; guard if frame exists. Keep initial state/logs/frame order, 12 s keepalive, finally unsubscribe. |
| `screen_jpg()` | `gen = request.query_params.get("gen")` optional; `frame = agent.frame_for(gen)` (broker ring lookup → latest); 404 if None; return bytes + headers `X-Frame-Gen`, `X-Frame-Ts`; media type/cache header unchanged. |
| `post_command(request)` | Parse optional `mode = body.get("mode")`; delegate to `agent.handle_text_command(text, source, mode=mode)` returning structured dict; map to JSONResponse/status preserving exact current behavior for old bodies (`ok`, `message`, status 200/400/409, plus `result` on approve/deny/stop and new steered/interrupted). Do not duplicate regex logic in server anymore; keep regexes in agent router. |
| `post_stop()` | `await agent.stop()`; same `{"ok": True}`; internally stop reply wait bounded so HTTP doesn't hang. |
| `post_approval(request)` | Read optional `id = body.get("id")`; result tuple from `agent.resolve_approval(approve, pending_id=id)`; 200 ok or 409 JSON with existing message `"Nothing is waiting for approval."` (or `"That approval is no longer pending."`). |
| `post_settings` | Mostly unchanged: validate keys, call `agent.set_settings(...)`, return `{"ok": True, "state": snap}`. Settings applied through orchestrator/agent state directly (same loop) or event; doc sheet. |
| `post_reset` | Unchanged call/response. |
| `get_state` | Unchanged; snapshot additive keys only. |
| `health()` | Keep all existing keys/values; add additive `"engine": "realtime"`, `"frame_gen": …`, `"planner": {... "active": bool}` optional; STT/TTS/CDP behavior unchanged. |
| lab mail endpoints, transcribe, tts helpers | Unchanged in phase 1/2. Optional phase 5: add WebSocket `/api/voice/stream` (partial transcripts) without modifying existing `/api/transcribe`; optional streaming TTS endpoint additive; keep `/api/tts` WAV response as-is. |

### `public/static/app.js`

| Current symbol/block | Change |
| --- | --- |
| `appState`, `handleEvent` | Keep `Object.assign` merging; additive state fields fine. Handle new event cases: `plan_delta` updates a streaming thought subtitle element (optional, does not append logs); `speak_cancel` interrupts playback. |
| `setMirrorFrame(ts)` | Add latest-wins/coalesced loader: state `wantFrame = {ts, gen}`, `loadedGen`, `frameLoading`; if a load is in flight just store latest want (replace); `onload` display only if `gen/ts` newer than displayed; after load if want changed start next single fetch. URL `/api/screen.jpg?gen=<gen>&ts=<ts>` (fallback ts). Bounded ≤ one HTTP request in flight, no out-of-order regression, no overlapping Image decodes. |
| `handleEvent` `'frame'` | Store `frameGen = ev.gen || ev.ts`; call `setMirrorFrame(ev.ts, ev.gen)`. Optionally reflect live-dot errors unchanged. |
| `statusLabel` / `isBusy` / `updateOrb` / `onStateChange` | Keep wire statuses unchanged; no new CSS status classes needed. Optionally show `appState.phase` nowhere or subtle; keep existing labels. Enable command input/send while busy in updated UI (remove `cmd-send.disabled = busy`, placeholder `"Skydive is working — type to steer or press Stop"`), because submit handler will pick mode. Old UI behavior still valid if untouched. |
| `submitCommand(text, source)` | Accept optional `mode`; body `{text, source, mode}` only when defined. When busy and text is not stop/approve/cancel, updated UI sends `mode: "steer"`; new optional UI action/menu can send `mode:"interrupt"`. Handle response `result === "steered"` with toast/subtitle; old response handling unchanged. Keep error toast messages/first 409 branch. |
| `sendApproval(approve)` | Include `id: appState.pending?.id` in POST `/api/approval` body (optional `pending_id` server accepts); keep disabled/error behavior. |
| `speakText(text)` / TTS state | Fix playback lifecycle: `ttsPlaying` true until `audio.onended` / `pause` / `error`; add `cancelSpeech(reason)` that `pause()`, `currentTime=0`, clears src/URL, resets flag; handle SSE `speak_cancel`; ignore stale `speak` after cancel if event ids added later; keep single-player behavior and `if (!appState.tts_enabled) return`. Do not block speech solely because `listening` in barge-in mode; new toggle/option controls continuous mic. |
| Voice capture (`mic`, `startListening`, `stopListening`, `beginRecLoop`, `transcribeAndHandle`) | Phase 1 compatibility unchanged. Phase 4/5 barge-in additions: continuous `analyser`/mic stream option while task/TTS active; VAD tick optional 30–50 ms; adaptive silence endpoint 350–600 ms configurable; when speech onset detected while `ttsPlaying` or busy: immediately `cancelSpeech("barge_in")` and (optional) POST new `/api/voice/activity` or rely on next command; transcribe utterance; send `mode:"steer"` while busy (stop/cancel spoken words still handled by server router; support "interrupt" phrase/UI mode); partial transcribe via WS only final text submitted, and only safe stop/cancel may act on partial to avoid false approvals. Update placeholder/orb copy; keep Space/mic/orb handlers and `source:"voice"` unchanged. |
| `bindControls`, `init`, suggestions | Keep existing listeners/endpoints; enable command form while busy as above; optionally guard suggestion click still uses isBusy; `online` reconnect handler keep. No breaking changes to approval bar rendering (`renderApproval` keys off pending.id/text; pending id passed to sendApproval). |

### `public/static/style.css`

No breaking changes required. Existing `.status-chip.<status>` rules cover all projected statuses;
new logs reuse existing `log-item` kinds. Optional additive polish only:

- `.orb-pill` spinner already exists for busy; no new classes needed for `thinking`.
- `.orb-transcript` can host streaming thought text; add optional `.streaming::after { content:"…" }` or caret animation class (e.g., `.orb-subtitle.streaming`).
- Optional style for barge-in state on `.cmd-mic` / `.command-dock.listening` already exists; continuous-listen indicator could reuse `.listening`.
- Approval bar/invalid state not changed; stale dismissal simply removes it via existing `renderApproval`.
- No CSS changes are needed for compatibility; if updated UI enables the command bar while busy, existing styles already render enabled input/send (`cmd-send:disabled` no longer applied).

### `public/index.html`

Unchanged for compatibility. Optional additive controls later: a "Barge-in" toggle / "Interrupt" button; current orb/stop/mic elements already support Space toggle and Stop; no required edits for phases 1–4 unless showing streaming thought in a dedicated element (existing `orb-subtitle` sufficient).

---

## 9. Latency budgets

All budgets are **targets** (mesh with the event-driven design), separate from current code facts.
Where a value depends on hardware/model/provider, it is marked as a budget to verify with the
metrics in §10. Current knowns: README says planner typical ~1–2 s, one voice example ~4.2 s;
code constants give exact settle/sleep/VAD durations. Definitions: *p50/p95* measured from event
timestamps in orchestrator/UI; user approval wait is excluded from machine SLOs; navigation page
load time is network-dependent and excluded from "action→visual feedback" baseline (shell frame
counts).

### Pipeline A — Voice → intent (end-of-speech → committed command event)

| Stage | Current baseline (from code/README) | Budget p50 | Budget p95 | Lever / implementation |
| --- | --- | --- | --- | --- |
| Speech endpoint detection | 950 ms trailing silence + 70 ms VAD tick ≈ up to 1.02 s | 300 ms | 500 ms | Adaptive endpoint 350–400 ms silence + 30 ms tick; streaming ASR endpoint later ~200 ms. |
| Audio finalize + upload (localhost) | MediaRecorder blob → multipart POST `/api/transcribe` (small file) | 20 ms | 60 ms | Keep local WebM; use WS stream phase 5 to avoid blob finalize pause. |
| Decode + STT (`ffmpeg` + local Cohere via CrispASR `/inference`) | Batch inference; README observed ~4.2 s whole run including ~1 s endpoint; 180 s timeout | 350 ms (streaming partial) / 700 ms (optimized batch) | 900 ms (streaming) / 1500 ms (batch) | Stream 100–250 ms chunks to local STT every 300–500 ms; finalize on endpoint with only tail decode; keep `/api/transcribe` fallback. |
| Intent routing (approve/deny/stop/steer/submit regexes + epoch check) | <5 ms local Python regex in server | 5 ms | 15 ms | Move regexes to `RealtimeAgent.handle_text_command`; event enqueue/apply synchronous. |
| Broadcast/state transition (UI reflects Listening→Thinking/Approved) | Local SSE event | 10 ms | 30 ms | Coalesced `ClientChannel`; state slot priority. |
| **Total end-of-speech → committed intent** | Batch roughly ~1.5–4 s+ (observed example ~4.2 s end-to-end) | **450 ms streaming / 900 ms optimized batch** | **1.2 s streaming / 2.2 s batch** | Path to near-instant feel: partial local transcripts; speculative intent only for safe `stop/cancel` keywords, never `approve`. |
| Barge-in: speech onset → TTS silenced | None today (no TTS pause/cancel; `ttsPlaying` lifecycle bug) | 150 ms | 250 ms | 30–50 ms VAD tick, 2–3 frames onset (~90–150 ms) + local audio `pause()` ≤20 ms; server `speak_cancel` broadcast ≤30 ms for other tabs. Door-to-stop can be speculative on partial stop word (~200 ms after onset). |

### Pipeline B — Intent → first action (goal/steer committed → first action dispatched)

| Stage | Current baseline | Budget p50 | Budget p95 | Lever |
| --- | --- | --- | --- | --- |
| Orchestrator event handling, epoch, state transition | Inline sequential code; no separate concept | 5 ms | 15 ms | Pure in-memory event handler. |
| Fresh basis frame (if latest age >200 ms; else 0) | `_sync_frame` screenshot + `page_info` sequential | 0 ms cached / 90 ms capture | 200 ms capture | FrameBroker fresh cache + immediate capture; typical CDP screenshot ~60–150 ms assumed; instrument actual. |
| Planner decision (spawn CLI + model + parse; 1 attempt typical) | README typical 1–2 s; timeout 65 s; 2 parse attempts worst-case | 1800 ms | 3500 ms | Prompt unchanged/strict JSON; streaming hook for tokens; single-flight CLI reuse not available with `opencode run`; retries excluded from SLO. First token target ≤600–900 ms when CLI/stream emits text early. |
| Validate decision + bind guards (normalize, target probe batch) | No guard binding today | 10 ms | 40 ms | One CDP evaluate for all coordinate actions; skip probe when approval disabled and no batch coordinate actions? still cheap. |
| Live risk probe (only click/dbl/right/key, when approval enabled) | `assess_risk` one CDP evaluate under lock | 30 ms | 100 ms | Reuse same probe/binding if possible (single evaluate returns binding + risk label); skip for non-risk action types exactly as current. |
| Pre-action fresh capture (if latest age >250 ms) + drift compare | None today | 0–90 ms | 200 ms | Capture runs concurrently with planner completion where keepalive frames are fresh; compare thumb cheap (<1 ms). |
| Executor quiesce/in-flight capture drain | Lock waits unbounded behind actions/nav | 0 ms (typical) / ≤80 ms | 150 ms | FrameBroker action gate stops new background captures when planner result arrives; single-flight bound. |
| Input dispatch to page (`page.mouse.click`/`keyboard.press`) | Playwright call | 20 ms | 60 ms | Direct dispatch; no extra sleep before input. |
| Approval path (risk action when `approval_enabled`) | Blocking wait inside task; bar appears after state updates | UI bar appears ≤100 ms after risk probe; wait user (excluded); post-approval revalidation + fresh frame ≤120 ms p95 | — | Approval monitor/UI state immediate; revalidate URL + binding + fresh frame; stale → replan instead of execute. |
| **Total intent → first action (non-risky)** | ~1–2 s + observe/decode/overhead sequential; no steering | **~2.0–2.2 s** | **~4.0–4.5 s** | Hard SLO budget 2.5 s p50 / 5.0 s p95 with current cloud planner. Streaming model + speculative next-step planning future target ~1.0–1.5 s p50; video-like 300 ms is not achievable with current cloud CLI round-trip and is explicitly out of scope for phase 1. |
| Steer/stop → old plan neutralized | Stop waits brain.cancel 1.5 s grace, task wait up to 5 s; steer impossible | 50 ms (no new dispatch) / planner kill observed ≤150 ms | 250 ms | Epoch invalidates synchronously (0 ms guard), SIGTERM process group + KILL after 150 ms; approval pending cleared/broadcast ≤30 ms; in-flight atomic click finishes ≤300 ms (excluded from "new plan" but no further old actions). |

### Pipeline C — Action → visual feedback (input dispatched → frame pixels painted in UI)

| Stage | Current baseline | Budget p50 | Budget p95 | Lever |
| --- | --- | --- | --- | --- |
| Optimistic action state/log (pill "Working: click…") | `set_state` + `log` before `execute`, SSE | 15 ms | 40 ms | Coalesced state slot priority; publish before dispatch already done. |
| Action settle / execute duration before lock release | click 240 ms, dbl 280, right 220, move 150, drag 250, scroll 280, type 150, key 200; wait ms; navigate +850 ms after DOMContentLoaded | 240 ms (click/key ~200–240) | 900 ms (drag/dbl/scroll/type long text/navigation shell) | Keep existing settle constants for safety/behavior compatibility; feedback capture triggered immediately at executor completion; no new post-action `sleep(0.12)` needed because post capture itself gives model time; optionally shorten only after A/B tests (not in phase 1). |
| Post-action capture (`post_action`) | Was sequential `_sync_frame` after actions; screenshot+info inconsistent; could queue behind lock | 90 ms | 180 ms | Single-flight priority capture right after lock release; consistent `capture_frame`; `page_info` combined with screenshot; ring latest. |
| Frame publish/SSE notification | Publish dict + queue | 10 ms | 25 ms | Coalesced frame slot; min notice interval 100 ms; no blocking. |
| Mirror image fetch `/api/screen.jpg?gen=` over localhost | Separate `Image()` fetch after event; could race/regress | 15 ms | 40 ms | Exact gen ring lookup; one in-flight loader; `Connection: keep-alive`; no-store header same. |
| Browser decode + paint | Image decode & composite | 25 ms | 60 ms | Latest-wins loader avoids decoding superseded frames; monotonic display. |
| **Total action → pixels (click/key typical)** | click: 240 ms settle + screenshot + SSE + fetch/paint ≈ ~0.45–0.8 s + possible stale image races; navigations +load | **~380–450 ms** | **~800–900 ms** | Matches prototype `action_to_visible_ms` click 405 ms, type 315 ms, with 240/150 ms settle + 90 ms capture + 75 ms UI. |
| Total action → pixels (navigate/back/reload) | +850 ms after DOMContentLoaded + load time + capture | DOMContentLoaded + 0.85 s + 0.15 s + UI ~0.1 s | +1.5 s after load excluding slow network | Navigation atomic; mirror keeps optimistic state immediately; stable-page capture retry bounded. |
| Idle mirror external change visibility | Fixed 1.3 s poll + capture (~0.1 s) + fetch/paint ~0.07 s ≈ ~1.5 s | ≤1.4 s (preserve) | ≤1.7 s | Keep `SKYDIVE_IDLE_POLL_S=1.3` default; immediate capture on subscribe if stale >500 ms; active task modes faster (approval 500 ms, post-action immediate). |

### Pipeline D — Streaming model tokens → UI (extension seam)

| Stage | Budget p50 | Budget p95 | Rule |
| --- | --- | --- | --- |
| CLI NDJSON line read → on_delta callback → inbox `PlannerDelta` | 10 ms | 30 ms | Stream stdout line-by-line; drain stderr concurrently. |
| Token coalescer (50 ms window) → `plan_delta` event | 50 ms | 70 ms | Latest-slot carries accumulated/latest text; ≤20 Hz; drop intermediate updates if slow client. |
| SSE write + DOM text paint | 20 ms | 50 ms | Direct textContent updates, no layout thrash, no log entries per token; speculative partial parsing marked UI-only. |
| **Total token → visible partial text** | **≤90 ms** | **≤150 ms** | Never used to approve or dispatch unvalidated actions; full JSON decision still required before plan creation. |

### Pipeline E — Barge-in end-to-end (speech while task/TTS active → new action)

- TTS silence after speech onset: ≤150–250 ms (above).
- Voice endpoint → committed steer command: ≤450 ms p50 / 1.2 s p95 (streaming ASR) or ~0.9 s / 2.2 s optimized batch.
- Steer command committed → old plan neutralized / planner cancelled: synchronous epoch bump (0 ms new dispatch) + planner process kill ≤250 ms p95; if an atomic action is in flight, its completion ≤300 ms typical (click) before new planner launches.
- Steer committed → first action of steered plan: planner basis capture (0–90 ms) + planner 1.8 s p50 + guards/fresh capture (0–90 ms) + risk probe/input (~50–80 ms) ⇒ ≤2.2 s p50 / 4.5 s p95 (user approval wait excluded; already-running old action adds atomically ≤0.3 s).
- **Speech end → first corrective action (barge-in, no approval):** ~2.5 s p50 / 5.5 s p95 target with phase 1–4; streaming model/plan improvements future ~1.2–1.8 s p50; partial stop keyword can cancel old plan/TTS in ~0.3–0.5 s after speech onset.

### Pipeline F — Startup / reset (for context)

- Startup `prepare_home` delayed 1.2 s + 20×1 s retries preserved; first mirror frame arrives after home + capture (~1.2 s + browser nav ~0.5–1 s + capture 0.1 s). Keep exact behavior; no SLO regression.

---

## 10. Instrumentation to validate budgets

Add internal per-task trace (ring of last 20 traces, exposed additively via `GET /api/metrics` and
optional `SKYDIVE_METRICS_LOG=1` line output; no schema/UI breaking):

- Orchestrator timestamps (`time.monotonic()`): `t_submit`, `t_steer`, `t_stop`,
  `t_basis_requested`, `t_basis_ready`, `t_plan_started`, `t_plan_first_delta`, `t_plan_done`,
  `t_guard_done`, `t_risk_probe_done`, `t_approval_requested`, `t_approval_resolved`,
  `t_action_dispatch`, `t_action_done`, `t_post_frame_ready`, `t_finalize`; counters
  `frames_coalesced`, `plans_aborted_url`, `plans_aborted_drift`, `plans_aborted_binding`,
  `approvals_dismissed_stale`, `planner_cancel_to_exit_ms`, `speculative_discarded`,
  `stale_aborts`, `planner_retries`, `capture_failures`.
- FrameBroker counters: capture duration histogram, capture errors, queue-merged count,
  waiter timeouts.
- UI: optional `navigator.sendBeacon`/fetch timing POST not required for phase 1; can measure
  action→visible from SSE send time + image GET server timing logs; new `frame` event includes
  `gen` and `/api/screen.jpg` response `X-Frame-Gen` allows verifying exact frame latency.
- BrainCall: spawn time, first stdout JSON line time, first text delta time, exit time, kill exit
  latency; STT currently `/api/transcribe` returns `latency_ms`; add endpoint/upload timestamps in
  phase 5 WS partial metrics.

---

## 11. Prototype results (standalone)

Files: `/tmp/opencode/rd/agent-07/sim.py`, `queue_demo.py`, `README.md`. Python 3.12 stdlib only.
They model the orchestrator rules and timing; they are not wired into the project.

`python3 sim.py` summary (virtual clock; capture 90 ms, planner 1600 ms, click settle 240 ms,
type settle 150 ms, risk probe 50 ms, UI paint 75 ms, approval poll 500 ms):

| Scenario | State transitions | Key metrics / guard proof |
| --- | --- | --- |
| `happy_path` | `idle→thinking→acting→thinking→idle` (click+type plan, then done) | intent→first action 1.83 s; action→visible 405 ms click / 315 ms type |
| `stale_nav` | `idle→thinking→acting→thinking(replan:url_changed)→acting→thinking→idle` | after Compose click opens modal/URL changes, trailing click `(300,200)` dropped before dispatch; only re-planned fresh click executes; 2 actions total |
| `target_mismatch` | `idle→thinking→acting→thinking(plan_end:target_unbound_or_changed)→acting→thinking→idle` | same URL/no visual drift but DOM descriptor changes at next coord; trailing click dropped (0 stale dispatches) |
| `steer_during_planning` | `idle→thinking→acting→thinking→idle` (click+type plan of new goal, then done) with planner call 1 cancelled at steer t=500ms | kill logged 120 ms later; old planner result never arrives; new planner basis at 590 ms; first steered action 1.83 s after steer; no old plan action |
| `approval_approve` | `...acting→waiting_approval→acting→thinking→idle` | approval requested 1.83 s; approve at +1.2 s (user time excluded); fresh capture + execute at 3.12 s; action→visible 405 ms |
| `approval_stale` | `...acting→waiting_approval→thinking(approval_stale)→idle` | page changes +700 ms after approval request; monitor detects +300 ms; stale Approve click at +1200 ms rejected (`accepted=False`); zero actions executed |
| `stop_during_planning` | `idle→thinking→idle` at 400 ms | planner cancelled, no action, no speak; stop inside latency budget |
| `interrupt_during_planning` | `idle→thinking→idle(old drained)→thinking(new goal)→acting→thinking→idle` | new goal starts immediately at 500 ms in new task; no old plan action |

`python3 queue_demo.py` verifies:

- Flood of 40 frames + 30 token deltas + 20 control events with slow client → `ClientChannel`
  delivers 1 latest state, 1 latest frame (`gen=40`; frames 1–39 dropped), 1 latest token delta, last
  12 logs in order; slow client got 14 strictly increasing frames for 60 produced, no regression.
- Naive parallel mirror Image loads produced 10 out-of-order display regressions in 19 transitions;
  coalesced single-flight monotonic loader produced 0 regressions (max gen 20).
- Drift thumbnail calibration: caret blink 0.000, small timer 0.000, short text line 0.125 (below
  0.25), half-page scroll 0.250, modal dim+dialog 1.000 (≥0.25 → stale). Confirms thresholds avoid
  animation false positives and catch page-level changes.
- Coalescing constants echoed in output match §6/§8.

---

## 12. Migration steps (shippable increments, compatibility preserved)

Each phase is independently testable; old `agent.py` loop remains functional until phase 4 cutover.
Do not restart running services as part of reading this report; apply when implementing.

### Phase 0 — Instrument baseline (low risk, no behavior change)

1. Add internal timing/metrics marks/side-channel `/api/metrics` (additive) around existing
   `_sync_frame`, `brain.decide`, `computer.execute`, `/api/transcribe`, `/api/command`, SSE frame
   send→image GET; capture real p50/p95 for capture, planner, STT, action→mirror visible.
2. Record a baseline on lab 2048/Mail/Notes/Wikipedia flows and voice sample. Use numbers to tune
   `FRESH_MS`, drift thresholds, endpoint constants before switching engine.

**Exit:** actual stage latencies documented; no UI/API behavior change.

### Phase 1 — FrameBroker + UiBroadcaster behind existing Agent

1. Add `realtime.py` with `Frame`, `FrameBroker`, `ClientChannel`, `UiBroadcaster`, thumb/drift
   helpers; add `Computer.capture_frame`, `probe_target`/`probe_targets` refactor of `assess_risk`.
2. In legacy `Agent`, replace `latest_frame/frame_ts/frame_size/_publish_frame/_sync_frame/
   capture_idle_frame` uses with broker calls (`capture_now`/`wait_fresh/reuse`); remove
   `server.frame_poller` task and rely on broker idle cadence (feature flag
   `SKYDIVE_LEGACY_POLLER=1` fallback if needed); `lifespan` finally calls `agent.shutdown()`.
3. `server.py /api/events`: initial frame includes `gen,width,height`; `screen.jpg` accepts optional
   `gen` and returns `X-Frame-Gen`/`X-Frame-Ts`; `app.js setMirrorFrame` latest-wins/monotonic
   loader; update `/api/state`/`/api/health` additive fields if desired.
4. Keep old loop and all existing action semantics unchanged; it now calls broker for screenshots.

**Exit/acceptance:** existing 2048/Mail/Notes/Wiki flows work identically in old UI; mirror never
regresses across rapid actions (browser test with artificial image fetch delays); idle mirror still
~1.3 s with clients and no busy-poll without clients; SSE reconnect initial frame works; no dropped
state/log/speak under frame flood; broker single-flight counters prove coalescing.

**Rollback:** reinstantiate old frame code path via flag; no protocol breaking.

### Phase 2 — BrainCall streaming, cancellation, unique shots

1. Implement `BrainCall`/`start_decide` streaming NDJSON stdout with concurrent stderr drain and
   total timeout; process group `start_new_session=True`; cancel TERM(150 ms)→KILL; unique per-call
   screenshot path + bounded cleanup + debug copy; validate action types in `normalize_decision`;
   add `updates`/batching hint to `build_prompt` (default call unchanged).
2. Keep `Brain.decide/decide`-compatible signature and error messages/latency; legacy Agent uses
   `start_decide` or compatibility `decide`; verify Stop kills process group promptly with no
   orphan `opencode` children (`ps` check) and no old planner reading rewritten shot path.
3. Wire `on_delta` into a no-op/optional log-free debug sink initially; ensure cancel/timeout
   cleanup deletes temp shot files.

**Exit/acceptance:** kill latency p95 ≤250 ms; planner error messages unchanged; two consecutive
parse attempts still occur for unparseable output; no orphan processes after 20 cancels/timeouts;
stream hook receives text events without changing decision parsing.

### Phase 3 — RealtimeAgent orchestrator, guards, approvals, steering, recovery

1. Implement `RealtimeAgent` state machine in `realtime.py` with event inbox, op fencing, plan
   guards G1–G10, target binding r, approval gate monitor/stale dismissal, steer/interrupt/stop,
   watchdogs, idle cadence, shutdown, compatibility methods/attrs/properties.
2. Refactor `Computer.execute` with `cancel` token (cancellable sleeps, drag mouse-up finally,
   navigation wait cancel handling, input remains atomic) and 45 s orchestrator wrapper; keep result
   strings identical. Preserve risk fail-safe behavior and existing `RISK_RE`/length logic.
3. `server.py`: switch `agent = RealtimeAgent()`; delegate `/api/command` to
   `handle_text_command(text, source, mode)`; keep old bodies/status/messages exact; `/api/approval`
   accepts optional `id`; `/api/stop` same; remove legacy `_run_task` path after parity (keep a
   `LegacyAgent` copy in `agent.py` until acceptance, or environment switch
   `SKYDIVE_AGENT_IMPL=realtime|legacy` during rollout then delete legacy).
4. `agent.py`: convert to compatibility shim (`Agent = RealtimeAgent`, `Broadcaster` alias) or leave
   legacy behind flag; confirm all external references in server/tests.

**Exit/acceptance (run on lab apps + mocked page-change tests):**

- Existing flows pass from UI and API: 2048 arrow batch, Mail compose/send approval approve, cancel
  denial, Notes save, Wikipedia lookup; statuses/logs/speak/approval bar behavior identical with old
  `app.js`.
- Existing contract tests: busy 409 exact message; empty 400; pending approve/deny/stop voice/text
  regexes same; `POST /api/approval {approve:true}` without id still works; state/pending/page keys
  unchanged; `/api/stop` during planner/approval/action returns ok and UI returns Ready; startup
  prepare_home and reset messages unchanged.
- New guard tests: inject external URL change during planning → plan discarded before action; modal
  opening after first click with trailing coordinate click in plan → trailing click dropped and
  replanned; DOM descriptor change same URL → trailing click dropped; drag/scroll/navigate plan
  terminates; approval pending + page changes → bar dismissed, stale Approve 409, no action; approve
  with unchanged page executes; steer during planning/acting/approval kills old plan and no old
  action executes; interrupt starts new task_id without stale action; repeated stale aborts bounded.
- Recovery tests: kill CDP/page mid-capture → recover or error message; headless fake brain that
  times out/returns invalid JSON twice/unparseable; executor exception/timeouts; SSE slow client
  coalescing; shutdown kills planner process group.

### Phase 4 — UI realtime features (old client still compatible)

1. `app.js`: latest-wins mirror loader (phase 1), `plan_delta` streaming thought display,
   `speak_cancel` + fix TTS lifecycle (`ended`/pause/cancel), approval `sendApproval` includes
   `pending.id`, command bar enabled while busy sending `mode:"steer"` (optional "interrupt" action),
   handle `steered/interrupted` responses/toasts.
2. Optional `style.css` tiny additive streaming caret/barge-in class; no status CSS changes.
3. Update README UI section/feature list and env vars (`SKYDIVE_SPECULATIVE_PLAN=0`,
   `SKYDIVE_IDLE_POLL_S=1.3`, etc.) — docs only after implementation.

**Exit:** UI old/new cross-check: new UI shows partial thought ≤150 ms after deltas, steers via
typing while busy, stale approval bar disappears automatically, TTS stops on stop/steer and no
overlap of `speak` events; old cached app.js still operates against new backend.

### Phase 5 — Streaming ASR, voice barge-in, speculative planning (optional extensions)

1. Add WebSocket `/api/voice/stream` alongside existing `/api/transcribe` (batch fallback unchanged);
   client streams chunks + partials; adaptive endpoint 350–600 ms; partial transcripts can trigger
   only safe `stop/cancel` early, final transcript routes steer/approve/deny/submit. Continuous mic
   option with VAD tick 30–50 ms cancels TTS on speech onset ≤150–250 ms and sends steer while busy
   (server text router unchanged semantics).
2. Enable speculative planner slot behind `SKYDIVE_SPECULATIVE_PLAN=1` after benchmarking
   cancellation/extra token cost; validate fencing G10 and ensure dropped results have no UI/log
   side effects; keep default off unless measured benefit.
3. Optional streaming TTS chunked endpoint additive; client audio cancellation semantics unchanged.

**Exit:** voice budget table measured via metrics; barge-in stops TTS on speech onset and redirects
task without stale action; speculative off/on parity tests.

---

## 13. Risks, trade-offs, open questions

- **Planner latency dominates:** with cloud CLI decisions (~1–2 s typical), target "first action"
  cannot approach video-like 300 ms; streaming tokens alone don't reduce *action* latency unless
  model exposes validated partial action JSON early. Speculative planning is included as a fenced
  slot but deliberately off by default to avoid token waste and stale-plan complexity.
- **Replan-per-commit-boundary cost:** dropping trailing actions after commit boundaries/plan
  horizon means some model batches (multiple coordinate clicks on new UI) take extra planner calls
  (~1–2 s each) and steps (max 20). The binding guard allows safe continuation of already-visible
  interactive controls and repeatable keys/types; prompt tuned to batch only those. Trade-off:
  safety over raw action throughput; measured acceptance flows must stay under max_steps (Mail flow
  worst-case with per-click replans still ~6–8 planner launches; verify in Phase 3; max_steps setting
  remains adjustable 1–60).
- **Thumb drift threshold:** 64×36/8×4 grid may miss small but semantically meaningful changes
  (tiny dialog text) or flag heavy animation/video pages repeatedly. URL change is always caught;
  binding guard catches coordinate-target changes; animation-heavy pages hit bounded stale-abort
  error after 4 tries. Consider optional model-provided expectation annotations later, not required
  now.
- **DOM binding guard relies on page DOM probe:** cross-origin iframes/shadow DOM may return plain/
  body descriptors; unavailable bindings simply disallow batch coordinate continuation (fallback
  conservative replan), never allow risky stale click. Failures caught like `assess_risk` today.
- **Risk heuristic unchanged:** label-based detection can miss icon-only/non-English buttons
  (documented limitation); architecture does not worsen it and approval binding prevents stale
  approval clicks. Do not treat DOM probe as visual perception for planning.
- **Approval wait/HTTP disconnect:** pending approval persists if UI closes until Stop/steer/deny or
  page drift; preserves current behavior; could add optional approval timeout setting later (not
  phase 1 to preserve expectations).
- **Old client approval race:** old `app.js` posts approve without pending id; server accepts current
  pending for compatibility; new UI sends id. Short window only if an old pending is replaced by a new
  pending before old bar hides; kept as documented tradeoff.
- **Stop latency during navigation:** navigation wait cancellation returns without undoing navigation
  already initiated; next planner waits for stable fresh frame before acting; Stop still reports
  stopping until executor settles or navigation wait cancels, HTTP stop returns bounded while SSE
  shows stopping→idle.
- **Single-file size:** `realtime.py` may reach ~600+ LOC; if needed split into `frames.py`/
  `engine.py`/`realtime.py` keeping public imports stable; flat style is acceptable initially.
- **Voice streaming STT integration:** local CrispASR server currently batch `/inference` HTTP;
  streaming endpoint/chunking depends on service capabilities; phase 5 starts with client adaptive
  VAD + smaller batch chunks over existing `/api/transcribe` before considering WS/server changes.

---

## 14. Quick reference — exact public compatibility checklist

- [ ] `from agent import Agent` / `Agent()` works; `agent.bus`, `agent.logs`, `agent.state`,
      `agent.latest_frame`, `agent.frame_ts`, `agent.running`, `agent.computer`, `agent.brain`
      available; `server.py` endpoints initialize unchanged.
- [ ] `submit_task(text, source) -> (bool, str)` exact messages; `stop() -> None`; `resolve_approval(approve)`
      returns truthy/falsy like before (plus optional `pending_id`); `set_settings(...)` returns snapshot;
      `reset_computer()` returns `(bool, str)` same messages; `startup()` works from lifespan; new
      `shutdown()` added to lifespan finally.
- [ ] Wire statuses only `idle|thinking|acting|waiting_approval|stopping`; all existing `state` keys
      present and same types; `pending.text/detail/label/id` exact format; `page.url/title`.
- [ ] SSE events: initial `state`, `logs`, optional `frame` (`ts,width,height,gen`); runtime `state`,
      `log`, `frame`, `speak` shapes preserved; new `plan_delta`/`speak_cancel` additive and ignored
      by old `app.js`; keepalive 12 s; queue `get()` timeout-safe.
- [ ] HTTP: `/api/command` (old bodies exact approve/deny/stop/busy/empty semantics; new optional
      `mode`), `/api/stop`, `/api/approval` (optional `id`), `/api/settings`, `/api/reset`,
      `/api/state`, `/api/events`, `/api/screen.jpg` (optional `gen`, additive headers),
      `/api/health` (additive fields), lab/mail/transcribe/tts unchanged.
- [ ] Logs use existing kinds/icons; `MAX_LOGS=160`, replay 120; history format/trim (24/prompt 12)
      preserved; `brain.build_prompt` default output compatible, `normalize_decision` shape preserved;
      `Brain.decide` signature preserved plus `start_decide`/`BrainCall`.
- [ ] `app.js` mirror loader latest-wins/monotonic; TTS cancel/pause + `ended` lifecycle fixed;
      approval posts `id`; new UI steering optional while old disabled-input behavior remains valid.
- [ ] Stop/steer invalidate old plan synchronously; approvals bound and auto-dismissed on page drift;
      no code path dispatches an action without goal epoch + guarded plan + fresh frame/target checks.
