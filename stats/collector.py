#!/usr/bin/env python3
"""Collect listening events and synthesize audio on demand for the voice player.

The player in each voiced reply sends beacons (shown, play, pause, ended, leave,
blocked, rate) to POST /stats; this server appends them to the same JSON Lines
file where speak.py logs every voiced reply. GET /stats?id=... tells a reopened
player where it stopped and which speed was chosen last.

For replies rendered without --preload, speak.py kicks off synthesis via
POST /speak?async=1 and the player fetches the MP3 via a signed, cacheable
GET /speak?id=<id>&s=<sig> (so Chromium caches it locally on disk across
chat closes and restarts). When not yet cached on the server, the player
triggers POST /speak?ensure=1 and then fetches via GET /speak.
"""

import glob
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "skill"))
from speak import ARBOR_KEY, OUT_DIR, sign_audio, sign_request, synthesize  # noqa: E402

STATS_FILE = os.path.expanduser("~/.local/share/t3-voice/events.jsonl")
CACHE_DIR = os.path.join(OUT_DIR, "ondemand")
CACHE_TTL = 7 * 86400
MAX_SPEAK_BYTES = 262_144
EVENTS = {"shown", "play", "pause", "ended", "leave", "blocked", "rate"}
PLAY_EVENTS = {"play", "pause", "ended", "leave"}
FIELDS = {"id", "e", "at", "d", "rate", "dev", "by", "fresh", "thread"}

_log_lock = threading.Lock()
_synth_guard = threading.Lock()
_active_jobs = {}
_reply_ckey = {}
_reply_thread = {}
_thread_last_play = {}
_reply_at = {}
_last_rate = 1


def update_state(event):
    """Apply one log event to the in-memory playback state (caller holds _log_lock or runs at startup)."""
    global _last_rate
    ev = event.get("e")
    rid = event.get("id")
    tid = event.get("thread")
    if ev == "made" and rid and tid:
        _reply_thread[rid] = tid
    if ev in PLAY_EVENTS:
        tid = tid or _reply_thread.get(rid)
        if tid:
            ts = event.get("time") or 0
            if ts > _thread_last_play.get(tid, 0):
                _thread_last_play[tid] = ts
    if ev in ("rate", "pause", "leave", "ended") and event.get("rate"):
        _last_rate = event["rate"]
    if rid and ev in ("pause", "leave", "ended"):
        _reply_at[rid] = 0 if ev == "ended" else (event.get("at") or 0)


def load_state():
    """Seed in-memory playback state and per-thread activity from the existing log."""
    try:
        with open(STATS_FILE) as f:
            for line in f:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                update_state(event)
    except OSError:
        pass


def append_event(event):
    with _log_lock:
        with open(STATS_FILE, "a") as f:
            f.write(json.dumps(event) + "\n")
        update_state(event)


def prune_cache():
    cutoff = time.time() - CACHE_TTL
    for old in glob.glob(os.path.join(CACHE_DIR, "*.mp3")):
        try:
            if os.path.getmtime(old) < cutoff:
                os.remove(old)
        except OSError:
            pass


def write_cache_file(path, audio):
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "wb") as f:
        f.write(audio)
    os.replace(tmp, path)


def link_or_write_cache(src, dst, audio=None):
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = f"{dst}.{threading.get_ident()}.tmp"
    try:
        os.link(src, tmp)
        os.replace(tmp, dst)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        if audio is None:
            with open(src, "rb") as f:
                audio = f.read()
        write_cache_file(dst, audio)


def run_synth_job(reply_id, voice, text, ckey, job):
    """Run one deduplicated synthesis job and wake all waiting GET/POST requests."""
    cache_path = os.path.join(CACHE_DIR, f"{reply_id}.mp3")
    content_path = os.path.join(CACHE_DIR, f"c-{ckey}.mp3")
    started = job["started"]
    try:
        audio, engine = synthesize(text, voice)
        write_cache_file(cache_path, audio)
        if not engine.startswith("google"):
            link_or_write_cache(cache_path, content_path, audio)
        with _synth_guard:
            for rid in list(job["ids"]):
                if rid == reply_id:
                    continue
                dst = os.path.join(CACHE_DIR, f"{rid}.mp3")
                if not os.path.exists(dst):
                    if os.path.exists(content_path):
                        link_or_write_cache(content_path, dst, audio)
                    else:
                        write_cache_file(dst, audio)
            job["engine"] = engine
            _active_jobs.pop(ckey, None)
            for rid in job["ids"]:
                if _reply_ckey.get(rid) == ckey:
                    _reply_ckey.pop(rid, None)
            job["done"].set()
        append_event({
            "id": reply_id, "e": "synth", "engine": engine, "voice": voice,
            "ms": int((time.time() - started) * 1000), "time": time.time(),
        })
        prune_cache()
    except (Exception, SystemExit) as error:
        with _synth_guard:
            job["error"] = str(error)
            _active_jobs.pop(ckey, None)
            for rid in job["ids"]:
                if _reply_ckey.get(rid) == ckey:
                    _reply_ckey.pop(rid, None)
            job["done"].set()


def ensure_job(reply_id, voice, text):
    """Return (ready_on_disk, active_job) for a verified /speak request.

    Deduplicates concurrent and repeated synthesis by (voice, text) and registers
    the in-flight job synchronously before starting the background thread so an
    immediate GET /speak joins it with no race window.
    """
    cache_path = os.path.join(CACHE_DIR, f"{reply_id}.mp3")
    ckey = hashlib.sha256(f"{voice}\n{text}".encode()).hexdigest()[:16]
    content_path = os.path.join(CACHE_DIR, f"c-{ckey}.mp3")
    with _synth_guard:
        if os.path.exists(cache_path):
            return True, None
        if os.path.exists(content_path):
            link_or_write_cache(content_path, cache_path)
            return True, None
        job = _active_jobs.get(ckey)
        if job is not None:
            job["ids"].add(reply_id)
            _reply_ckey[reply_id] = ckey
            return False, job
        job = {"done": threading.Event(), "started": time.time(), "ids": {reply_id}, "error": None, "engine": None}
        _active_jobs[ckey] = job
        _reply_ckey[reply_id] = ckey
    threading.Thread(
        target=run_synth_job, args=(reply_id, voice, text, ckey, job), daemon=True
    ).start()
    return False, job


class Handler(BaseHTTPRequestHandler):
    def send_cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def send_bytes(self, status, body, content_type, extra=None):
        try:
            self.send_response(status)
            self.send_cors()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, status, data):
        self.send_bytes(status, json.dumps(data).encode(), "application/json", {"Cache-Control": "no-store"})

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_cors()
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_GET(self):
        """Serve cached audio (GET /speak?id=&s=), saved player state (?id=), or thread activity (?thread=)."""
        parsed = urllib.parse.urlsplit(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/speak":
            self.handle_speak_get(params)
            return
        if "thread" in params:
            tid = params["thread"][0]
            with _log_lock:
                last = _thread_last_play.get(tid)
            self.send_json(200, {"played_ago": round(time.time() - last, 1) if last else None})
            return
        reply_id = params.get("id", [""])[0]
        with _log_lock:
            state = {
                "at": _reply_at.get(reply_id, 0),
                "rate": _last_rate,
                "ready": False,
                "synth_ago": None,
            }
        if re.fullmatch(r"[0-9a-f]{12}", reply_id):
            if os.path.exists(os.path.join(CACHE_DIR, f"{reply_id}.mp3")):
                state["ready"] = True
            else:
                with _synth_guard:
                    ckey = _reply_ckey.get(reply_id)
                    job = _active_jobs.get(ckey) if ckey else None
                    started = job["started"] if job else None
                if started:
                    state["synth_ago"] = round(max(0.0, time.time() - started), 1)
        self.send_json(200, state)

    def handle_speak_get(self, params):
        if not ARBOR_KEY:
            self.send_json(503, {"error": "on-demand synthesis is not configured"})
            return
        reply_id = params.get("id", [""])[0]
        sig = params.get("s", [""])[0]
        if not re.fullmatch(r"[0-9a-f]{12}", reply_id) or not sig:
            self.send_json(400, {"error": "missing or invalid fields"})
            return
        expected = sign_audio(reply_id, ARBOR_KEY)
        if not hmac.compare_digest(expected, sig):
            self.send_json(403, {"error": "invalid signature"})
            return
        cache_path = os.path.join(CACHE_DIR, f"{reply_id}.mp3")
        with _synth_guard:
            if os.path.exists(cache_path):
                job = None
            else:
                ckey = _reply_ckey.get(reply_id)
                job = _active_jobs.get(ckey) if ckey else None
        if job is not None:
            job["done"].wait(timeout=610)
        if os.path.exists(cache_path):
            with open(cache_path, "rb") as f:
                audio = f.read()
            self.send_bytes(200, audio, "audio/mpeg", {"Cache-Control": f"private, max-age={CACHE_TTL}, immutable"})
            return
        if job is not None:
            self.send_json(502, {"error": job.get("error") or "synthesis failed"})
            return
        self.send_json(404, {"error": "not cached"})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/speak":
            self.handle_speak()
            return
        self.handle_stats()

    def handle_stats(self):
        length = int(self.headers.get("Content-Length") or 0)
        if 0 < length <= 2048:
            try:
                event = json.loads(self.rfile.read(length))
            except ValueError:
                event = None
            if (
                isinstance(event, dict)
                and event.get("e") in EVENTS
                and re.fullmatch(r"[0-9a-f]{12}", str(event.get("id")))
            ):
                event = {k: v for k, v in event.items() if k in FIELDS}
                if "thread" in event and not (
                    isinstance(event["thread"], str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", event["thread"])
                ):
                    event.pop("thread", None)
                event["time"] = time.time()
                append_event(event)
        try:
            self.send_response(204)
            self.send_cors()
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def handle_speak(self):
        if not ARBOR_KEY:
            self.send_json(503, {"error": "on-demand synthesis is not configured"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if not (0 < length <= MAX_SPEAK_BYTES):
            self.send_json(400, {"error": "invalid payload size"})
            return
        try:
            data = json.loads(self.rfile.read(length))
        except ValueError:
            self.send_json(400, {"error": "invalid json"})
            return
        reply_id = str(data.get("id") or "") if isinstance(data, dict) else ""
        voice = str(data.get("voice") or "") if isinstance(data, dict) else ""
        text = str(data.get("text") or "") if isinstance(data, dict) else ""
        sig = str(data.get("sig") or "") if isinstance(data, dict) else ""
        if (
            not re.fullmatch(r"[0-9a-f]{12}", reply_id)
            or not re.fullmatch(r"[a-z0-9_-]{1,32}", voice)
            or not text.strip()
            or not sig
        ):
            self.send_json(400, {"error": "missing or invalid fields"})
            return
        expected = sign_request(reply_id, voice, text, ARBOR_KEY)
        if not hmac.compare_digest(expected, sig):
            self.send_json(403, {"error": "invalid signature"})
            return
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        ready, job = ensure_job(reply_id, voice, text)
        if params.get("async") == ["1"]:
            self.send_json(202, {"queued": not ready, "ready": ready, "id": reply_id})
            return
        if job is not None:
            job["done"].wait(timeout=610)
        cache_path = os.path.join(CACHE_DIR, f"{reply_id}.mp3")
        if not os.path.exists(cache_path):
            self.send_json(502, {"error": (job or {}).get("error") or "synthesis failed"})
            return
        if params.get("ensure") == ["1"]:
            self.send_json(200, {"ready": True})
            return
        with open(cache_path, "rb") as f:
            audio = f.read()
        self.send_bytes(200, audio, "audio/mpeg", {"Cache-Control": f"private, max-age={CACHE_TTL}, immutable"})

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    os.makedirs(os.path.dirname(STATS_FILE), exist_ok=True)
    load_state()
    Server(("127.0.0.1", int(os.environ.get("PORT", 8812))), Handler).serve_forever()
