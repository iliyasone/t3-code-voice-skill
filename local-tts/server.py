"""OpenAI-compatible /v1/audio/speech server for Qwen3-TTS CustomVoice on an NVIDIA GPU.

The Linux counterpart of mlx-audio for the t3-voice skill (LOCAL_TTS_URL, default
http://127.0.0.1:8813/v1/audio/speech). Run it with `docker compose up -d` in this folder,
or directly: `python server.py` (binds 127.0.0.1:8813).
"""

import os

# The model gets its own cache next to this file: a shared ~/.cache/huggingface can be owned by another user.
os.environ.setdefault("HF_HOME", os.path.join(os.path.dirname(os.path.abspath(__file__)), "hf"))

import io
import re
import subprocess
import threading
import time

import numpy as np
import soundfile as sf
import torch
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from qwen_tts import Qwen3TTSModel

MODEL_ID = os.environ.get("QWEN_TTS_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice")
HOST = os.environ.get("QWEN_TTS_HOST", "127.0.0.1")  # 0.0.0.0 inside Docker; the host port stays on 127.0.0.1
PORT = int(os.environ.get("QWEN_TTS_PORT", "8813"))
CHUNK_CHARS = 350  # long replies are split at sentence ends and synthesized as one batch
BATCH = 2  # peak GPU memory grows with the batch; 2 keeps the server under ~6 GB
RETRIES = 6  # on CUDA OOM, wait for another GPU user to shrink and retry one chunk at a time
GAP_SECONDS = 0.25

# Another GPU user (Ollama, say) can hold nearly all memory for a while; wait until the model fits.
NEED_BYTES = 5 * 1024**3
while torch.cuda.mem_get_info()[0] < NEED_BYTES:
    print(f"waiting for GPU memory: {torch.cuda.mem_get_info()[0] / 1024**3:.1f} GiB free", flush=True)
    time.sleep(30)
model = Qwen3TTSModel.from_pretrained(MODEL_ID, device_map="cuda:0", dtype=torch.bfloat16)
SPEAKERS = {s.lower(): s for s in model.get_supported_speakers()}
LOCK = threading.Lock()
app = FastAPI()


class Speech(BaseModel):
    input: str
    voice: str = "Ryan"
    model: str | None = None
    response_format: str = "mp3"
    instructions: str | None = None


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


def language(text):
    cyrillic = len(re.findall(r"[а-яё]", text, re.I))
    latin = len(re.findall(r"[a-z]", text, re.I))
    return "Russian" if cyrillic > latin else "English"


def generate(batch, speaker, instructions):
    kwargs = {"instruct": [instructions] * len(batch)} if instructions else {}
    return model.generate_custom_voice(
        text=batch, language=[language(p) for p in batch], speaker=[speaker] * len(batch), **kwargs
    )


def synthesize(batch, speaker, instructions):
    """Generate a batch; on CUDA OOM (another program grabbed the GPU) retry chunk by chunk, waiting between tries."""
    try:
        return generate(batch, speaker, instructions)
    except torch.OutOfMemoryError:
        torch.cuda.empty_cache()
    wavs, sr = [], 24000
    for piece in batch:
        for attempt in range(RETRIES):
            try:
                out, sr = generate([piece], speaker, instructions)
                wavs += out
                break
            except torch.OutOfMemoryError:
                torch.cuda.empty_cache()
                print(f"CUDA OOM, retry {attempt + 1}/{RETRIES}", flush=True)
                time.sleep(10)
        else:
            raise HTTPException(503, "GPU memory is taken by another program; try again later")
    return wavs, sr


# Warm up with a full-size batch: PyTorch keeps the peak working memory reserved afterwards,
# so another GPU user that loads later cannot squeeze the server out of memory mid-reply.
generate(["Warm up, this sentence only reserves memory." * (CHUNK_CHARS // 45)] * BATCH, SPEAKERS["ryan"], None)


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": MODEL_ID, "object": "model"}], "speakers": sorted(SPEAKERS.values())}


@app.post("/v1/audio/speech")
def speech(req: Speech):
    speaker = SPEAKERS.get(req.voice.lower())
    if not speaker:
        raise HTTPException(400, f"unknown voice {req.voice!r}; supported: {sorted(SPEAKERS.values())}")
    pieces = chunks(req.input)
    if not pieces:
        raise HTTPException(400, "empty input")
    started = time.time()
    audio, sr = [], 24000
    with LOCK:
        for i in range(0, len(pieces), BATCH):
            wavs, sr = synthesize(pieces[i:i + BATCH], speaker, req.instructions)
            for wav in wavs:
                audio.append(np.asarray(wav, dtype=np.float32))
                audio.append(np.zeros(int(sr * GAP_SECONDS), dtype=np.float32))
    wav_bytes = io.BytesIO()
    sf.write(wav_bytes, np.concatenate(audio), sr, format="WAV")
    data, media = wav_bytes.getvalue(), "audio/wav"
    if req.response_format == "mp3":
        data = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-b:a", "96k", "-f", "mp3", "pipe:1"],
            input=data, capture_output=True, check=True,
        ).stdout
        media = "audio/mpeg"
    print(f"{speaker}: {len(req.input)} chars, {len(pieces)} chunks, {time.time() - started:.1f}s", flush=True)
    return Response(data, media_type=media)


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT)
