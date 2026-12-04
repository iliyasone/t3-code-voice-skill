#!/usr/bin/env python3
"""Collect listening events and synthesize audio on demand for the voice player.

The player in each voiced reply sends beacons (shown, play, pause, ended, leave,
blocked, rate) to POST /stats; this server appends them to the same JSON Lines
file where speak.py logs every voiced reply. GET /stats?id=... tells a reopened
player where it stopped and which speed was chosen last.

For replies rendered without --preload, the player sends a signed POST /speak
request when the user presses Play. This server verifies the HMAC signature
against ~/.config/t3-voice/arbor-key, serves a cached MP3 if present, or
synthesizes it locally via arbor-tts (with Google Translate fallback).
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
from speak import ARBOR_KEY, OUT_DIR, sign_request, synthesize  # noqa: E402

STATS_FILE = os.path.expanduser("~/.local/share/t3-voice/events.jsonl")
CACHE_DIR = os.path.join(OUT_DIR, "ondemand")
CACHE_TTL = 7 * 86400
MAX_SPEAK_BYTES = 262_144
EVENTS = {"shown", "play", "pause", "ended", "leave", "blocked", "rate"}
PLAY_EVENTS = {"play", "pause", "ended", "leave"}
FIELDS = {"id", "e", "at", "d", "rate", "dev", "by", "fresh", "thread"}

_log_lock = threading.Lock()
_synth_guard = threading.Lock()
_synth_locks = {}
_content_started = {}
_reply_ckey = {}
_reply_thread = {}
_thread_last_play = {}


def load_thread_activity():
    """Seed per-thread last playback times from the existing log."""
    try:
        with open(STATS_FILE) as f:
            for line in f:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                ev = event.get("e")
                rid = event.get("id")
                tid = event.get("thread")
                if ev == "made" and rid and tid:
                    _reply_thread[rid] = tid
                elif ev in PLAY_EVENTS:
                    tid = tid or _reply_thread.get(rid)
                    if tid:
                        ts = event.get("time") or 0
                        if ts > _thread_last_play.get(tid, 0):
                            _thread_last_play[tid] = ts
    except OSError:
        pass


def append_event(event):
    with _log_lock:
        with open(STATS_FILE, "a") as f:
            f.write(json.dumps(event) + "\n")
        if event.get("e") in PLAY_EVENTS:
            tid = event.get("thread") or _reply_thread.get(event.get("id"))
            if tid:
                _thread_last_play[tid] = event["time"]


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


def link_or_write_cache(src, dst, audio):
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
        write_cache_file(dst, audio)


def get_or_synthesize(reply_id, voice, text):
    """Return (audio_bytes, engine, cached) for a verified /speak request.

    Deduplicates concurrent and repeated synthesis by (voice, text) so identical
    replies with different reply_ids reuse one ChatGPT call and one cached MP3.
    """
    cache_path = os.path.join(CACHE_DIR, f"{reply_id}.mp3")
    ckey = hashlib.sha256(f"{voice}\n{text}".encode()).hexdigest()[:16]
    content_path = os.path.join(CACHE_DIR, f"c-{ckey}.mp3")
    with _synth_guard:
        entry = _synth_locks.get(ckey)
        if entry is None:
            entry = [threading.Lock(), 0, set()]
            _synth_locks[ckey] = entry
        entry[1] += 1
        entry[2].add(reply_id)
        _reply_ckey[reply_id] = ckey
    try:
        with entry[0]:
            if os.path.exists(cache_path):
                with open(cache_path, "rb") as f:
                    return f.read(), "cache", True
            if os.path.exists(content_path):
                with open(content_path, "rb") as f:
                    audio = f.read()
                link_or_write_cache(content_path, cache_path, audio)
                return audio, "cache", True
            with _synth_guard:
                _content_started[ckey] = time.time()
            try:
                audio, engine = synthesize(text, voice)
            finally:
                with _synth_guard:
                    _content_started.pop(ckey, None)
            write_cache_file(cache_path, audio)
            if not engine.startswith("google"):
                link_or_write_cache(cache_path, content_path, audio)
            prune_cache()
            return audio, engine, False
    finally:
        with _synth_guard:
            entry[1] -= 1
            if entry[1] == 0:
                _synth_locks.pop(ckey, None)
                for rid in entry[2]:
                    if _reply_ckey.get(rid) == ckey:
                        _reply_ckey.pop(rid, None)


def run_background_synth(reply_id, voice, text):
    """Synthesize in a background thread after POST /speak?async=1 returns 202."""
    started = time.time()
    try:
        _, engine, cached = get_or_synthesize(reply_id, voice, text)
    except SystemExit:
        return
    if not cached:
        append_event({
            "id": reply_id, "e": "synth", "engine": engine, "voice": voice,
            "ms": int((time.time() - started) * 1000), "time": time.time(),
        })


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
        """Return saved player state (?id=) or seconds since last playback in a thread (?thread=)."""
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if "thread" in params:
            tid = params["thread"][0]
            with _log_lock:
                last = _thread_last_play.get(tid)
            self.send_json(200, {"played_ago": round(time.time() - last, 1) if last else None})
            return
        reply_id = params.get("id", [""])[0]
        state = {"at": 0, "rate": 1, "ready": False, "synth_ago": None}
        if re.fullmatch(r"[0-9a-f]{12}", reply_id):
            if os.path.exists(os.path.join(CACHE_DIR, f"{reply_id}.mp3")):
                state["ready"] = True
            else:
                with _synth_guard:
                    ckey = _reply_ckey.get(reply_id)
                    started = _content_started.get(ckey) if ckey else None
                if started:
                    state["synth_ago"] = round(max(0.0, time.time() - started), 1)
        try:
            with open(STATS_FILE) as f:
                for line in f:
                    event = json.loads(line)
                    if event.get("rate") and event["e"] in ("rate", "pause", "leave", "ended"):
                        state["rate"] = event["rate"]
                    if event.get("id") == reply_id and event["e"] in ("pause", "leave", "ended"):
                        state["at"] = 0 if event["e"] == "ended" else event.get("at") or 0
        except (OSError, ValueError):
            pass
        self.send_json(200, state)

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
        if params.get("async") == ["1"]:
            cache_path = os.path.join(CACHE_DIR, f"{reply_id}.mp3")
            if not os.path.exists(cache_path):
                threading.Thread(
                    target=run_background_synth, args=(reply_id, voice, text), daemon=True
                ).start()
            self.send_json(202, {"queued": True, "id": reply_id})
            return
        started = time.time()
        try:
            audio, engine, cached = get_or_synthesize(reply_id, voice, text)
        except SystemExit as error:
            self.send_json(502, {"error": str(error)})
            return
        if not cached:
            append_event({
                "id": reply_id, "e": "synth", "engine": engine, "voice": voice,
                "ms": int((time.time() - started) * 1000), "time": time.time(),
            })
        self.send_bytes(200, audio, "audio/mpeg", {"Cache-Control": f"private, max-age={CACHE_TTL}"})

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    os.makedirs(os.path.dirname(STATS_FILE), exist_ok=True)
    load_thread_activity()
    Server(("127.0.0.1", int(os.environ.get("PORT", 8812))), Handler).serve_forever()
