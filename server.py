"""Basejump — FastAPI server: UI, lab apps, SSE stream, local speech, local TTS, local mail store."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import subprocess
import time
import uuid
import wave
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from agent import Agent, STREAM_FPS
from brain import MODEL_CATALOG, refresh_model_catalog

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / "public"
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
HOME = Path.home()
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "4180"))
CDP_URL = os.environ.get("SKYDIVE_CDP_URL", "http://127.0.0.1:9223").rstrip("/")
FFMPEG = os.environ.get("FFMPEG") or str(HOME / ".local/bin/ffmpeg")
CRISP_BIN = os.environ.get("CRISPASR_BIN") or str(HOME / ".kimaki/bin/crispasr/crispasr")
COHERE_MODEL = os.environ.get("COHERE_MODEL") or str(HOME / ".kimaki/models/cohere-transcribe-2-nano-q8_0.gguf")
CRISP_PORT = int(os.environ.get("SKYDIVE_STT_PORT", "29990"))
PIPER_PY = os.environ.get("PIPER_PY") or str(HOME / ".kimaki/projects/kimaki/voice-agent/local/.venv/bin/python")
PIPER_MODEL = os.environ.get("PIPER_MODEL") or str(HOME / ".kimaki/models/piper/en_US-lessac-medium.onnx")
PIPER_SCRIPT = ROOT / "scripts/tts_piper.py"
TTS_WORKER_SCRIPT = ROOT / "scripts/tts_worker.py"
TMP = Path("/tmp/opencode/skydive-linux")
TMP.mkdir(parents=True, exist_ok=True)
MAIL_FILE = DATA / "mail.json"
if not FFMPEG or not Path(FFMPEG).exists():
    FFMPEG = "ffmpeg"

agent = Agent()


# ---------- local speech helpers (run in threadpool) ----------
_HTTP = httpx.Client(
    timeout=httpx.Timeout(180.0, connect=2.0),
    limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
)
_crisp_ready_at = 0.0


def _crisp_healthy(fresh: bool = False) -> bool:
    global _crisp_ready_at
    now = time.monotonic()
    if not fresh and now - _crisp_ready_at < 3.0:
        return True
    try:
        r = _HTTP.get(f"http://127.0.0.1:{CRISP_PORT}/health", timeout=0.8)
        if r.status_code == 200:
            _crisp_ready_at = now
            return True
    except Exception:
        pass
    return False


def ensure_crisp(timeout_s: float = 70.0) -> bool:
    if _crisp_healthy(fresh=True):
        return True
    if not (Path(CRISP_BIN).is_file() and Path(COHERE_MODEL).is_file()):
        return False
    subprocess.Popen(
        [CRISP_BIN, "--server", "-m", COHERE_MODEL, "--host", "127.0.0.1", "--port", str(CRISP_PORT), "-l", "en", "-t", "2"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(0.25)
        if _crisp_healthy(fresh=True):
            return True
    return False


def _is_pcm16k_wav(raw: bytes) -> bool:
    if len(raw) < 44 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return False
    try:
        with wave.open(io.BytesIO(raw), "rb") as w:
            return (w.getnchannels() == 1 and w.getsampwidth() == 2
                    and w.getframerate() == 16000 and w.getnframes() > 0)
    except Exception:
        return False


def _crisp_infer(wav_bytes: bytes) -> tuple[dict | None, str]:
    global _crisp_ready_at
    if not _crisp_healthy():
        if not ensure_crisp():
            return None, "Local speech recognizer is not available (missing CrispASR/Cohere files)."
    for attempt in range(2):
        try:
            r = _HTTP.post(
                f"http://127.0.0.1:{CRISP_PORT}/inference",
                files={"file": ("utterance.wav", wav_bytes, "audio/wav")},
                data={"language": "en", "response_format": "json"},
                timeout=180.0,
            )
            if r.status_code == 200:
                _crisp_ready_at = time.monotonic()
                return r.json(), ""
            err = f"Speech recognizer HTTP {r.status_code}"
        except Exception as exc:
            err = str(exc)
        # Server may have gone away; try bringing it back once.
        _crisp_ready_at = 0.0
        if attempt == 0 and ensure_crisp():
            continue
        return None, err
    return None, "Speech recognizer failed"


def transcribe_bytes_blocking(raw: bytes) -> tuple[str | None, str, dict]:
    """Transcribe browser audio. 16 kHz mono s16 WAV is forwarded untouched (no ffmpeg/temp files);
    other formats (WebM/m4a/other WAV) still fall back to ffmpeg for backwards compatibility."""
    info: dict = {}
    try:
        if _is_pcm16k_wav(raw):
            wav_bytes = raw
            info["path"] = "wav_direct"
        else:
            stem = f'upload-{uuid.uuid4().hex}'
            raw_path = TMP / f"{stem}.upload"
            wav_path = TMP / f"{stem}.wav"
            raw_path.write_bytes(raw)
            try:
                conv = subprocess.run(
                    [FFMPEG, "-v", "error", "-y", "-i", str(raw_path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path)],
                    capture_output=True, text=True, timeout=45,
                )
                if conv.returncode != 0:
                    return None, f"Could not decode audio: {(conv.stderr or '')[:200]}", info
                wav_bytes = wav_path.read_bytes()
                info["path"] = "ffmpeg"
            finally:
                for pp in (raw_path, wav_path):
                    try:
                        pp.unlink()
                    except Exception:
                        pass
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as w:
                info["audio_ms"] = int(round(w.getnframes() / float(w.getframerate()) * 1000))
        except Exception:
            pass
        t0 = time.perf_counter()
        data, err = _crisp_infer(wav_bytes)
        info["stt_ms"] = int((time.perf_counter() - t0) * 1000)
        if data is None:
            return None, err, info
        text = str(data.get("text") or "").strip()
        toks = [t for seg in (data.get("segments") or []) for t in (seg.get("tokens") or [])]
        confs = [float(t.get("confidence", 1.0)) for t in toks
                 if str(t.get("text", "")).strip() not in ("", ",", ".", "!", "?", ";" , ":")]
        conf = (sum(confs) / len(confs)) if confs else 1.0
        info["confidence"] = round(conf, 3)
        if text and conf < 0.35:
            info["rejected"] = "low_confidence"
            return "", "", info
        return text, "", info
    except Exception as exc:
        return None, str(exc), info


def tts_blocking(text: str) -> tuple[bytes | None, str]:
    if not (Path(PIPER_PY).is_file() and Path(PIPER_MODEL).is_file() and PIPER_SCRIPT.is_file()):
        return None, "Local Piper voice files not found."
    out = TMP / f"tts-{uuid.uuid4().hex}.wav"
    try:
        proc = subprocess.run(
            [PIPER_PY, str(PIPER_SCRIPT), PIPER_MODEL, str(out)],
            input=text, text=True, capture_output=True, timeout=40,
        )
        if proc.returncode != 0 or not out.exists():
            return None, f"Piper failed: {(proc.stderr or '')[:160]}"
        data = out.read_bytes()
        return data, ""
    except Exception as exc:
        return None, str(exc)
    finally:
        try:
            out.unlink()
        except Exception:
            pass


class TTSWorker:
    """Resident Piper process: loads the voice model once so replies start fast."""
    def __init__(self):
        self.proc = None
        self.ready = False
        self.lock = asyncio.Lock()
        self._seq = 0

    def _available(self) -> bool:
        return Path(PIPER_PY).is_file() and Path(PIPER_MODEL).is_file() and TTS_WORKER_SCRIPT.is_file()

    async def _kill(self):
        self.ready = False
        proc = self.proc
        self.proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.4)
            except Exception:
                pass

    async def _start(self):
        if not self._available():
            raise RuntimeError("Local Piper TTS files not found.")
        self.proc = await asyncio.create_subprocess_exec(
            PIPER_PY, str(TTS_WORKER_SCRIPT), PIPER_MODEL,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=12 * 1024 * 1024,
        )
        line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=30.0)
        if not line:
            raise RuntimeError("TTS worker did not start.")
        try:
            info = json.loads(line.decode("utf-8", "replace"))
        except Exception as exc:
            raise RuntimeError(f"TTS worker invalid handshake: {exc}")
        if not info.get("ready"):
            raise RuntimeError(str(info.get("error") or "TTS worker failed to load voice."))
        self.ready = True

    async def warm(self):
        if not self._available():
            return
        async with self.lock:
            if not self.ready or self.proc is None or self.proc.returncode is not None:
                try:
                    await self._start()
                except Exception:
                    await self._kill()

    async def synthesize(self, text: str) -> bytes:
        if not self._available():
            raise RuntimeError("Local Piper TTS files not found.")
        async with self.lock:
            last_err = "TTS failed"
            for attempt in range(2):
                try:
                    if not self.ready or self.proc is None or self.proc.returncode is not None:
                        await self._start()
                    self._seq += 1
                    self.proc.stdin.write((json.dumps({"id": self._seq, "text": text}) + "\n").encode("utf-8"))
                    await self.proc.stdin.drain()
                    line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=40.0)
                    if not line:
                        raise RuntimeError("TTS worker exited unexpectedly.")
                    obj = json.loads(line.decode("utf-8", "replace"))
                    if obj.get("ok") and obj.get("audio"):
                        return base64.b64decode(obj["audio"])
                    last_err = str(obj.get("error") or "TTS synthesis failed")
                    await self._kill()
                except Exception as exc:
                    last_err = str(exc) or exc.__class__.__name__
                    await self._kill()
            raise RuntimeError(last_err)


tts_worker = TTSWorker()
_tts_cache: dict[str, bytes] = {}
_TTS_CACHE_MAX = 32


def _tts_cache_get(text: str) -> bytes | None:
    data = _tts_cache.get(text)
    if data is not None:
        _tts_cache.pop(text)
        _tts_cache[text] = data  # LRU: newest at the end
    return data


def _tts_cache_put(text: str, data: bytes):
    _tts_cache.pop(text, None)
    _tts_cache[text] = data
    while len(_tts_cache) > _TTS_CACHE_MAX:
        _tts_cache.pop(next(iter(_tts_cache)))


# ---------- mail local persistence ----------
def _load_mail() -> list[dict]:
    try:
        data = json.loads(MAIL_FILE.read_text())
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_mail(items: list[dict]):
    MAIL_FILE.write_text(json.dumps(items[-200:], indent=2, ensure_ascii=False))


# ---------- app lifecycle ----------
async def frame_poller():
    """Browser: screencast watchdog + fallback. Desktop app mode: refresh mirror on change."""
    while True:
        await asyncio.sleep(0.3)
        try:
            if getattr(agent, "mode", "browser") == "desktop":
                if agent.bus.count > 0 and not agent.running:
                    await agent.refresh_desktop_frame()
                continue
            if not agent.computer._screencast_running:
                ok = await agent.ensure_screencast()
                if ok:
                    continue
            if not agent.computer._screencast_running and agent.bus.count > 0 and not agent.running:
                await agent.capture_idle_frame(publish=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    await agent.startup()
    poller = asyncio.create_task(frame_poller())
    # Warm the local STT server in the background if the files are present.
    if Path(CRISP_BIN).is_file() and Path(COHERE_MODEL).is_file() and not _crisp_healthy():
        asyncio.create_task(run_in_threadpool(ensure_crisp))
    # Warm the Piper voice worker in the background (resident, no per-reply model load).
    asyncio.create_task(tts_worker.warm())
    # Refresh model catalog prices/capabilities from OpenCode Go in the background (falls back to static catalog).
    asyncio.create_task(refresh_model_catalog())
    try:
        yield
    finally:
        poller.cancel()
        try:
            await agent.computer.stop_screencast()
        except Exception:
            pass
        try:
            await agent.brain.aclose()
        except Exception:
            pass
        try:
            agent.screen_overlay.stop()
        except Exception:
            pass
        await tts_worker._kill()


app = FastAPI(title="Basejump", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(PUBLIC / "static")), name="static")
app.mount("/lab", StaticFiles(directory=str(PUBLIC / "lab"), html=True), name="lab")


@app.middleware("http")
async def no_cache_ui_assets(request: Request, call_next):
    """Keep the local console, lab apps and static assets fresh after edits/restarts."""
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/lab") or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def sse(event: dict) -> str:
    return "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"


@app.get("/")
async def index():
    return FileResponse(str(PUBLIC / "index.html"), headers={"Cache-Control": "no-store"})


@app.get("/api/events")
async def events(request: Request):
    async def gen():
        q = agent.bus.subscribe()
        try:
            yield sse({"type": "state", "state": agent.snapshot()})
            yield sse({"type": "logs", "logs": agent.logs[-120:]})
            if agent.latest_frame is not None:
                yield sse({"type": "frame", "ts": agent.frame_ts})
            # Push a freshly captured frame right after connect so a new viewer never stares at a stale image.
            if not agent.running:
                asyncio.create_task(agent.push_fresh_frame())
            while True:
                if await request.is_disconnected():
                    break
                try:
                    evt = await asyncio.wait_for(q.get(), timeout=12.0)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield sse(evt)
        except asyncio.CancelledError:
            raise
        finally:
            agent.bus.unsubscribe(q)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.get("/api/screen.jpg")
async def screen_jpg(request: Request):
    if agent.latest_frame is None:
        return Response(status_code=404)
    if request.query_params.get("ts"):
        # Every frame URL is unique (?ts=...), so let the browser reuse the decoded bytes once.
        headers = {"Cache-Control": "public, max-age=3600, immutable"}
    else:
        headers = {"Cache-Control": "no-store, max-age=0"}
    return Response(content=agent.latest_frame, media_type="image/jpeg", headers=headers)


@app.get("/api/stream-stats")
async def stream_stats():
    c = agent.computer
    return JSONResponse({
        "screencast_running": bool(c._screencast_running),
        "screencast_frames": c.screencast_frames,
        "screencast_error": c.screencast_error,
        "frame_seq": c.latest_shot_seq,
        "frame_ts": c.latest_shot_ts,
        "frame_size": list(agent.frame_size) if agent.frame_size else None,
        "mode": agent.mode,
        "desktop_app": (agent.desktop_app or {}).get("key"),
        "desktop_window": agent.desktop_window.get("title") if isinstance(agent.desktop_window, dict) else None,
        "fps_target": STREAM_FPS,
        "action_timings": c.action_timings[-20:],
        "last_settle_ms": c.last_settle_ms,
    }, headers={"Cache-Control": "no-store"})


@app.get("/api/models")
async def get_models():
    return JSONResponse({
        "models": MODEL_CATALOG,
        "currency": "USD",
        "price_unit": "per 1M tokens",
        "source": "OpenCode Go model catalog",
    }, headers={"Cache-Control": "no-store"})


@app.get("/api/state")
async def get_state():
    return JSONResponse({"state": agent.snapshot(), "logs": agent.logs[-120:]}, headers={"Cache-Control": "no-store"})


@app.post("/api/command")
async def post_command(request: Request):
    body = await request.json()
    text = str(body.get("text") or "").strip()
    source = str(body.get("source") or "text")
    if not text:
        return JSONResponse({"ok": False, "message": "Say or type a command first."}, status_code=400)
    low = text.lower().strip()
    pending = agent.state.get("pending") if agent.running else None
    if pending:
        if re.match(r"^(approve|approved|yes|yeah|go ahead|okay|ok|do it|allow|confirm|send it|proceed)\b", low):
            if agent.resolve_approval(True):
                return JSONResponse({"ok": True, "result": "approved", "message": "Approved."})
        if re.match(r"^(deny|denied|cancel|no|nope|reject|rejected|don'?t|do not)\b", low):
            if agent.resolve_approval(False):
                return JSONResponse({"ok": True, "result": "denied", "message": "Cancelled."})
        if re.search(r"\b(stop|abort|halt)\b", low):
            await agent.stop()
            return JSONResponse({"ok": True, "result": "stopped", "message": "Stopped."})
        return JSONResponse({"ok": False, "message": "Basejump is waiting for approval. Click Approve or Cancel, or say “approve” / “cancel”."}, status_code=409)
    if re.match(r"^(stop|cancel|abort|halt)( now| please)?[.!]*$", low):
        await agent.stop()
        return JSONResponse({"ok": True, "result": "stopped", "message": "Stopped."})
    ok, msg = await agent.submit_task(text, source=source)
    return JSONResponse({"ok": ok, "message": msg, "result": msg if msg in ("started", "steered") else ""},
                        status_code=200 if ok else 409)


@app.post("/api/stop")
async def post_stop():
    await agent.stop()
    return JSONResponse({"ok": True})


@app.post("/api/approval")
async def post_approval(request: Request):
    body = await request.json()
    approve = bool(body.get("approve"))
    if agent.resolve_approval(approve):
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "message": "Nothing is waiting for approval."}, status_code=409)


@app.post("/api/settings")
async def post_settings(request: Request):
    body = await request.json()
    settings = {}
    for key in ("approval_enabled", "tts_enabled", "max_steps", "mouse_speed", "overlay_bg", "overlay_fg", "model", "code_model"):
        if key in body:
            settings[key] = body[key]
    snap = agent.set_settings(
        approval_enabled=settings.get("approval_enabled"),
        tts_enabled=settings.get("tts_enabled"),
        max_steps=settings.get("max_steps"),
        mouse_speed=settings.get("mouse_speed"),
        overlay_bg=settings.get("overlay_bg"),
        overlay_fg=settings.get("overlay_fg"),
        model=settings.get("model"),
        code_model=settings.get("code_model"),
    )
    return JSONResponse({"ok": True, "state": snap})


@app.post("/api/reset")
async def post_reset():
    ok, msg = await agent.reset_computer()
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 409)


# ---------- lab mail persistence ----------
@app.get("/api/mail/sent")
async def mail_sent():
    return JSONResponse(_load_mail(), headers={"Cache-Control": "no-store"})


@app.post("/api/mail/send")
async def mail_send(request: Request):
    body = await request.json()
    to = str(body.get("to") or "").strip()[:240]
    subject = str(body.get("subject") or "").strip()[:240]
    text = str(body.get("body") or "").strip()[:4000]
    if not to or not subject:
        return JSONResponse({"ok": False, "message": "Recipient and subject are required."}, status_code=400)
    items = _load_mail()
    items.append({
        "id": uuid.uuid4().hex[:10],
        "to": to,
        "subject": subject,
        "body": text,
        "time": time.strftime("%I:%M %p").lstrip("0"),
    })
    _save_mail(items)
    return JSONResponse({"ok": True, "sent": items})


# ---------- local voice input / output ----------
@app.post("/api/transcribe")
async def transcribe(audio: UploadFile = File(...)):
    started = time.time()
    raw = await audio.read()
    if len(raw) > 40 * 1024 * 1024:
        return JSONResponse({"ok": False, "error": "Audio clip too large (max 40 MB)."}, status_code=413)
    text, err, info = await run_in_threadpool(transcribe_bytes_blocking, raw)
    if text is None:
        return JSONResponse({"ok": False, "error": err or "Transcription failed."}, status_code=503)
    if not text:
        detail = "low confidence (heard only noise)" if info.get("rejected") == "low_confidence" else "no speech detected"
        return JSONResponse({"ok": False, "error": f"I didn’t catch any words ({detail}) — try again.", "confidence": info.get("confidence")}, status_code=422)
    return JSONResponse({"ok": True, "text": text, "latency_ms": int((time.time() - started) * 1000), **info})


@app.post("/api/tts")
async def tts(request: Request):
    body = await request.json()
    text = str(body.get("text") or "").strip()[:520]
    if not text:
        return JSONResponse({"ok": False, "error": "Missing text."}, status_code=400)
    cached = _tts_cache_get(text)
    if cached is not None:
        return Response(content=cached, media_type="audio/wav", headers={"Cache-Control": "no-store", "X-TTS-Cache": "hit"})
    started = time.perf_counter()
    data = None
    err = ""
    try:
        data = await tts_worker.synthesize(text)
    except Exception as exc:
        err = str(exc)
        data, err = await run_in_threadpool(tts_blocking, text)
    if data is None:
        return JSONResponse({"ok": False, "error": err or "TTS failed."}, status_code=503)
    _tts_cache_put(text, data)
    ms = int((time.perf_counter() - started) * 1000)
    return Response(content=data, media_type="audio/wav", headers={
        "Cache-Control": "no-store", "X-TTS-Cache": "miss", "X-TTS-Ms": str(ms),
    })


_health_probe = {"at": 0.0, "cdp": False, "crisp": False}


def _check_cdp() -> bool:
    try:
        r = httpx.get(f"{CDP_URL}/json/version", timeout=0.8)
        return r.status_code == 200
    except Exception:
        return False


@app.get("/api/health")
async def health():
    # Probe external local daemons at most every 2s so the endpoint stays fast under UI reloads.
    now = time.monotonic()
    if now - _health_probe["at"] > 2.0:
        crisp, cdp = await asyncio.gather(
            run_in_threadpool(_crisp_healthy),
            run_in_threadpool(_check_cdp),
        )
        _health_probe.update({"at": now, "cdp": bool(cdp), "crisp": bool(crisp)})
    crisp = _health_probe["crisp"]
    cdp = _health_probe["cdp"]
    tts_ready = Path(PIPER_PY).is_file() and Path(PIPER_MODEL).is_file() and PIPER_SCRIPT.is_file()
    return {
        "ok": True,
        "cdp": {"url": CDP_URL, "connected": cdp, "agent_connected": bool(agent.computer.browser is not None and agent.computer.browser.is_connected()) if agent.computer.browser is not None else False},
        "stt": {"url": f"http://127.0.0.1:{CRISP_PORT}", "ready": crisp or (Path(CRISP_BIN).is_file() and Path(COHERE_MODEL).is_file())},
        "tts": {"ready": tts_ready, "resident": bool(tts_worker.ready)},
        "planner": {
            "model": agent.brain.model, "engine": "OpenCode Go",
            "persistent": bool(agent.brain.persistent),
            "direct": bool(agent.brain.direct_enabled and agent.brain.direct.available),
            "direct_model": agent.brain.direct_model,
            "code_model": getattr(agent.brain, "code_model_id", getattr(agent.brain, "code_model", "")),
            "last_transport": agent.brain.last_transport,
            "direct_error": agent.brain.last_direct_error,
        },
        "stream": {"screencast": bool(agent.computer._screencast_running), "frames": agent.computer.screencast_frames, "fps_target": STREAM_FPS, "error": agent.computer.screencast_error},
        "desktop": {
            "available": bool(agent.desktop.available()),
            "mode": agent.mode,
            "app": (agent.desktop_app or {}).get("key"),
            "window": agent.desktop_window.get("title") if isinstance(agent.desktop_window, dict) else None,
        },
        "lab_base": os.environ.get("SKYDIVE_LAB_BASE", f"http://{HOST}:{PORT}"),
    }


if __name__ == "__main__":
    import uvicorn
    # Bound graceful shutdown so lingering SSE connections cannot keep old server/TTS workers alive.
    uvicorn.run(app, host=HOST, port=PORT, log_level="info", access_log=False, timeout_graceful_shutdown=2)
