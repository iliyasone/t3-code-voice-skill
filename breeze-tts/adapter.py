"""OpenAI-compatible /v1/audio/speech in front of the Breeze TTS 2 server, for the t3-voice skill.

Breeze's own server takes multipart forms and streams raw 24 kHz PCM, one request at a time, and
has no preset speakers. This adapter takes the JSON body speak.py sends, clones a fixed reference
voice from voices/<name>.wav + voices/<name>.txt, splits long replies at sentence ends, and
returns MP3.
"""

import os
import re
import subprocess
import threading
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

ENGINE_URL = os.environ.get("BREEZE_ENGINE_URL", "http://127.0.0.1:7860")
VOICES_DIR = Path(os.environ.get("BREEZE_VOICES_DIR", Path(__file__).with_name("voices")))
DEFAULT_VOICE = os.environ.get("BREEZE_DEFAULT_VOICE", "juniper")
CHUNK_CHARS = 300  # about 20 s of speech, well under the engine's 1500-token cap
GAP_SECONDS = 0.2
SAMPLE_RATE = 24000
SEED = 42  # a fixed seed keeps delivery consistent between replies

LOCK = threading.Lock()
app = FastAPI()


class Speech(BaseModel):
    input: str
    voice: str = DEFAULT_VOICE
    model: str | None = None
    response_format: str = "mp3"
    instructions: str | None = None


def voices():
    return sorted(p.stem for p in VOICES_DIR.glob("*.wav") if p.with_suffix(".txt").exists())


def reference(name):
    """speak.py sends Qwen speaker names (Ryan, Aiden...); anything that isn't a stored voice uses the default."""
    name = name.lower() if name.lower() in voices() else DEFAULT_VOICE
    wav = VOICES_DIR / f"{name}.wav"
    return wav.read_bytes(), wav.with_suffix(".txt").read_text().strip()


def chunks(text):
    parts, current = [], ""
    for sentence in re.split(r"(?<=[.!?…])\s+", text.strip()):
        while len(sentence) > CHUNK_CHARS:
            cut = sentence.rfind(" ", 0, CHUNK_CHARS)
            cut = cut if cut > 0 else CHUNK_CHARS
            if current:
                parts.append(current)
                current = ""
            parts.append(sentence[:cut])
            sentence = sentence[cut:].strip()
        if current and len(current) + len(sentence) + 1 > CHUNK_CHARS:
            parts.append(current)
            current = ""
        current = f"{current} {sentence}".strip()
    return parts + [current] if current else parts


def synthesize(text, ref_audio, ref_text, instruction=None):
    data = {"text": text, "ref_text": ref_text, "seed": str(SEED)}
    if instruction:  # voice direction: same voice, steered delivery
        data |= {"instruction": instruction, "cfg_scale": "4"}
    for _ in range(60):  # the engine runs one request at a time and answers 409 while busy
        response = httpx.post(
            f"{ENGINE_URL}/v1/audio/speech", data=data,
            files={"ref_audio": ("ref.wav", ref_audio, "audio/wav")}, timeout=600,
        )
        if response.status_code != 409:
            break
        time.sleep(2)
    if response.status_code != 200:
        raise HTTPException(502, f"Breeze engine: HTTP {response.status_code} {response.text[:200]}")
    return response.content


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": "breeze-tts-2", "object": "model"}], "voices": voices()}


@app.post("/v1/audio/speech")
def speech(req: Speech):
    pieces = chunks(req.input)
    if not pieces:
        raise HTTPException(400, "empty input")
    ref_audio, ref_text = reference(req.voice)
    started = time.time()
    gap = b"\0\0" * int(SAMPLE_RATE * GAP_SECONDS)
    with LOCK:
        pcm = gap.join(synthesize(p, ref_audio, ref_text, req.instructions) for p in pieces)
    fmt = "mp3" if req.response_format == "mp3" else "wav"
    audio = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "pipe:0",
         *(["-b:a", "128k"] if fmt == "mp3" else []), "-f", fmt, "pipe:1"],
        input=pcm, capture_output=True, check=True,
    ).stdout
    print(f"{len(req.input)} chars, {len(pieces)} chunks, {time.time() - started:.1f}s", flush=True)
    return Response(audio, media_type="audio/mpeg" if fmt == "mp3" else "audio/wav")


def warm_up():
    """The first generation after the engine starts is several times slower; pay it before a reply waits."""
    for _ in range(120):
        try:
            if httpx.get(f"{ENGINE_URL}/health", timeout=5).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(5)
    try:
        ref_audio, ref_text = reference(DEFAULT_VOICE)
        with LOCK:
            synthesize("Warming up.", ref_audio, ref_text)
        print("warm-up done", flush=True)
    except Exception as error:  # the adapter still serves; the first reply is just slower
        print(f"warm-up failed: {error}", flush=True)


threading.Thread(target=warm_up, daemon=True).start()
