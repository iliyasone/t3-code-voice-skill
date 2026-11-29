FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libsndfile1 sox \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .

# Model weights live in a volume so the ~3.6 GB download survives rebuilds.
ENV HF_HOME=/data/hf \
    QWEN_TTS_HOST=0.0.0.0 \
    QWEN_TTS_PORT=8813 \
    PYTHONUNBUFFERED=1
VOLUME /data/hf
EXPOSE 8813

HEALTHCHECK --interval=30s --timeout=5s --start-period=10m \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8813/v1/models', timeout=4)"

CMD ["python", "server.py"]
