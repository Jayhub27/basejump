#!/usr/bin/env python3
"""Resident local Piper TTS worker for Skydive Linux.

Loads the voice model once, then synthesizes newline-delimited JSON requests
from stdin. Each response is one JSON line containing base64 WAV audio.
No network access; stdout is reserved for protocol messages.
"""
import base64
import io
import json
import sys
import traceback
import wave

from piper import PiperVoice


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: tts_worker.py <model.onnx>")
    model_path = sys.argv[1]
    try:
        voice = PiperVoice.load(model_path)
    except Exception as exc:
        print(json.dumps({"ready": False, "error": str(exc)}), flush=True)
        raise SystemExit(1)
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            text = str(req.get("text") or "").strip()[:600]
            if not text:
                raise ValueError("empty text")
            buf = io.BytesIO()
            with wave.open(buf, "wb") as handle:
                voice.synthesize_wav(text, handle)
            data = buf.getvalue()
            print(json.dumps({
                "id": req_id, "ok": True,
                "audio": base64.b64encode(data).decode("ascii"),
            }), flush=True)
        except Exception as exc:
            print(json.dumps({
                "id": req_id, "ok": False,
                "error": str(exc).splitlines()[0][:240] if str(exc) else exc.__class__.__name__,
            }), flush=True)
            traceback.print_exc(file=sys.stderr)


if __name__ == "__main__":
    main()
