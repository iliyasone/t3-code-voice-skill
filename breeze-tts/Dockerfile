FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg git libsndfile1 sox \
    && rm -rf /var/lib/apt/lists/*

# BreezeBlue's inference code (Apache 2.0), pinned. Eager mode only: no flash-attn build is needed,
# and the fast path (--fast-all) needs ~14 GiB, more than a 12 GB card has.
ARG BREEZE_REPO=https://github.com/breezeblue-ai/breeze-tts
ARG BREEZE_COMMIT=a43d19e718b322e1cb3b2aa66f6d37d7945f4b21
WORKDIR /opt/breeze
RUN git clone "$BREEZE_REPO" . && git checkout "$BREEZE_COMMIT" \
    && pip install --no-cache-dir -r requirements.txt httpx

COPY adapter.py voices/ /opt/adapter/
RUN mkdir -p /opt/adapter/voices && mv /opt/adapter/*.wav /opt/adapter/*.txt /opt/adapter/voices/

ENV PYTHONUNBUFFERED=1 \
    TOKENIZERS_PARALLELISM=false
