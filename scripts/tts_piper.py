#!/usr/bin/env python3
"""Local Piper TTS helper used by the Basejump Local backend (no network)."""
import sys
import wave
from piper import PiperVoice

def main():
    model_path, out_path = sys.argv[1], sys.argv[2]
    text = sys.stdin.read().strip()
    if not text:
        raise SystemExit("empty text")
    voice = PiperVoice.load(model_path)
    with wave.open(out_path, "wb") as handle:
        voice.synthesize_wav(text[:600], handle)

if __name__ == "__main__":
    main()
