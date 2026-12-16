"""Skydive Linux — FastAPI server: UI, lab apps, SSE stream, local speech, local TTS, local mail store."""
from __future__ import annotations

import asyncio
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

from agent import Agent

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
TMP = Path("/tmp/opencode/skydive-linux")
TMP.mkdir(parents=True, exist_ok=True)
MAIL_FILE = DATA / "mail.json"
if not FFMPEG or not Path(FFMPEG).exists():
    FFMPEG = "ffmpeg"

agent = Agent()


# ---------- local speech helpers (run in threadpool) ----------
def _crisp_healthy() -> bool:
    try:
        r = httpx.get(f"http://127.0.0.1:{CRISP_PORT}/health", timeout=0.8)
        return r.status_code == 200
    except Exception:
        return False


def ensure_crisp(timeout_s: float = 70.0) -> bool:
    if _crisp_healthy():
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
        if _crisp_healthy():
            return True
        time.sleep(0.35)
    return False


def transcribe_audio_blocking(raw_path: str, wav_path: str) -> tuple[str | None, str]:
    try:
        conv = subprocess.run(
            [FFMPEG, "-v", "error", "-y", "-i", raw_path, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav_path],
            capture_output=True, text=True, timeout=45,
        )
        if conv.returncode != 0:
            return None, f"Could not decode audio: {(conv.stderr or '')[:200]}"
        if not ensure_crisp():
            return None, "Local speech recognizer is not available (missing CrispASR/Cohere files)."
        with open(wav_path, "rb") as f:
            r = httpx.post(
                f"http://127.0.0.1:{CRISP_PORT}/inference",
                files={"file": ("utterance.wav", f, "audio/wav")},
                data={"language": "en", "response_format": "json"},
                timeout=180.0,
            )
        if r.status_code != 200:
            return None, f"Speech recognizer HTTP {r.status_code}"
        data = r.json()
        return str(data.get("text") or "").strip(), ""
    except Exception as exc:
        return None, str(exc)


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
    while True:
        await asyncio.sleep(1.3)
        try:
            if agent.bus.count > 0 and not agent.running:
                await agent.capture_idle_frame(publish=True)
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    await agent.startup()
    poller = asyncio.create_task(frame_poller())
    # Warm the local STT server in the background if the files are present.
    if Path(CRISP_BIN).is_file() and Path(COHERE_MODEL).is_file() and not _crisp_healthy():
        asyncio.create_task(run_in_threadpool(ensure_crisp))
    try:
        yield
    finally:
        poller.cancel()


app = FastAPI(title="Skydive Linux", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(PUBLIC / "static")), name="static")
app.mount("/lab", StaticFiles(directory=str(PUBLIC / "lab"), html=True), name="lab")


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
async def screen_jpg():
    if agent.latest_frame is None:
        return Response(status_code=404)
    return Response(content=agent.latest_frame, media_type="image/jpeg", headers={"Cache-Control": "no-store, max-age=0"})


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
        return JSONResponse({"ok": False, "message": "Skydive is waiting for approval. Click Approve or Cancel, or say “approve” / “cancel”."}, status_code=409)
    if re.match(r"^(stop|cancel|abort|halt)( now| please)?[.!]*$", low):
        await agent.stop()
        return JSONResponse({"ok": True, "result": "stopped", "message": "Stopped."})
    ok, msg = await agent.submit_task(text, source=source)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 409)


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
    for key in ("approval_enabled", "tts_enabled", "max_steps"):
        if key in body:
            settings[key] = body[key]
    snap = agent.set_settings(
        approval_enabled=settings.get("approval_enabled"),
        tts_enabled=settings.get("tts_enabled"),
        max_steps=settings.get("max_steps"),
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
    stem = f"upload-{uuid.uuid4().hex}"
    raw_path = TMP / f"{stem}.upload"
    wav_path = TMP / f"{stem}.wav"
    raw_path.write_bytes(raw)
    try:
        text, err = await run_in_threadpool(transcribe_audio_blocking, str(raw_path), str(wav_path))
        if text is None:
            return JSONResponse({"ok": False, "error": err or "Transcription failed."}, status_code=503)
        if not text:
            return JSONResponse({"ok": False, "error": "I didn’t hear any words — try again closer to the microphone."}, status_code=422)
        return JSONResponse({"ok": True, "text": text, "latency_ms": int((time.time() - started) * 1000)})
    finally:
        for p in (raw_path, wav_path):
            try:
                p.unlink()
            except Exception:
                pass


@app.post("/api/tts")
async def tts(request: Request):
    body = await request.json()
    text = str(body.get("text") or "").strip()[:520]
    if not text:
        return JSONResponse({"ok": False, "error": "Missing text."}, status_code=400)
    data, err = await run_in_threadpool(tts_blocking, text)
    if data is None:
        return JSONResponse({"ok": False, "error": err}, status_code=503)
    return Response(content=data, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@app.get("/api/health")
async def health():
    def check_cdp():
        try:
            r = httpx.get(f"{CDP_URL}/json/version", timeout=0.8)
            return r.status_code == 200
        except Exception:
            return False
    crisp = await run_in_threadpool(_crisp_healthy)
    cdp = await run_in_threadpool(check_cdp)
    tts_ready = Path(PIPER_PY).is_file() and Path(PIPER_MODEL).is_file() and PIPER_SCRIPT.is_file()
    return {
        "ok": True,
        "cdp": {"url": CDP_URL, "connected": cdp, "agent_connected": bool(agent.computer.browser is not None and agent.computer.browser.is_connected()) if agent.computer.browser is not None else False},
        "stt": {"url": f"http://127.0.0.1:{CRISP_PORT}", "ready": crisp or (Path(CRISP_BIN).is_file() and Path(COHERE_MODEL).is_file())},
        "tts": {"ready": tts_ready},
        "planner": {"model": agent.brain.model, "engine": "OpenCode Go"},
        "lab_base": os.environ.get("SKYDIVE_LAB_BASE", f"http://{HOST}:{PORT}"),
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT, log_level="info", access_log=False)
