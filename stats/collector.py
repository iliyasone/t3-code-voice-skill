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
META_TTL = 180 * 86400
MAX_SPEAK_BYTES = 262_144
VALID_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
EVENTS = {"shown", "play", "pause", "ended", "leave", "blocked", "rate"}
PLAY_EVENTS = {"play", "pause", "ended", "leave"}
FIELDS = {"id", "e", "at", "d", "rate", "dev", "by", "fresh", "thread"}

_log_lock = threading.Lock()
_synth_guard = threading.Lock()
_active_jobs = {}
_reply_ckey = {}
_reply_meta = {}
_reply_thread = {}
_thread_last_play = {}
_reply_at = {}
_last_rate = 1

PLAYER_JS = (
    '(()=>{'
    'const sc=document.currentScript,I=(sc&&sc.dataset&&sc.dataset.id)||"";'
    'const speakBase=(sc&&sc.src?sc.src.split("?")[0]:"");'
    'if(!I||!speakBase)return;'
    'const statsUrl=speakBase.replace(/\\/speak$/,"/stats");'
    'const css="#p{display:flex;align-items:center;gap:10px;height:44px;padding-right:44px;font:13px var(--font-sans)}"'
    '+"#p button{position:relative;overflow:hidden;flex:none;display:inline-flex;align-items:center;gap:6px;height:32px;"'
    '+"border:1px solid var(--border);border-radius:16px;background:var(--secondary);color:var(--secondary-foreground);"'
    '+"font:inherit;cursor:pointer;padding:0 12px}#p button:disabled{cursor:wait}#r{min-width:52px;justify-content:center}"'
    '+"#g.ld::before{content:\\"\\";position:absolute;inset:0;width:0%;background:color-mix(in srgb,var(--primary) 18%,transparent);"'
    '+"animation:ld var(--d,20s) cubic-bezier(.15,.75,.3,1) var(--o,0s) forwards;pointer-events:none}#g>*{position:relative}"'
    '+"@keyframes ld{from{width:0%}to{width:92%}}"'
    '+"#s{flex:1;min-width:40px;accent-color:var(--primary)}#t{flex:none;color:var(--muted-foreground);font-variant-numeric:tabular-nums}"'
    '+"#p.c #s,#p.c #r{display:none}"'
    '+".sp{width:12px;height:12px;border:1.5px solid currentColor;border-top-color:transparent;border-radius:50%;animation:sp 2.6s linear infinite}"'
    '+"@keyframes sp{to{transform:rotate(360deg)}}";'
    'const st=document.createElement("style");st.textContent=css;'
    'const p=document.createElement("div");p.id="p";p.className="c";'
    'p.innerHTML="<button id=g>▶&#xFE0E;</button><input id=s type=range min=0 max=1 step=any value=0><span id=t></span><button id=r>1×</button>";'
    'const a=document.createElement("audio");a.id="a";a.preload="metadata";'
    'const mount=()=>{const h=document.head||document.documentElement;if(!h.contains(st))h.appendChild(st);'
    'const b=document.body||document.documentElement.appendChild(document.createElement("body"));'
    'if(!b.contains(p)){b.appendChild(p);b.appendChild(a)}};'
    'if(document.body)mount();else addEventListener("DOMContentLoaded",mount,{once:true});'
    'const g=p.querySelector("#g"),s=p.querySelector("#s"),t=p.querySelector("#t"),r=p.querySelector("#r");'
    'const RU=/^ru\\b/i.test((navigator.languages&&navigator.languages[0])||navigator.language||"");'
    'const W=RU?{p:"Прослушать",r:"Продолжить",l:"Озвучиваю…",d:"Загружаю…",e:"Повторить"}:{p:"Listen",r:"Resume",l:"Generating…",d:"Loading…",e:"Retry"};'
    'const SIL="data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA";'
    'let ready=false,inflight=null,want=false,needSynth=false,srvReady=false,statsDone=false,known=false,shownSent=false;'
    'let audioSig="",H="",M0=Date.now(),F=true,est=20,tm=0,bt=0,wt=0,synthAt=0,k=0,pos=0,U="user";'
    'const R=[1,1.25,1.5,1.75,2],f=x=>(x/60|0)+":"+String(x%60|0).padStart(2,"0");'
    'const rate=()=>{a.defaultPlaybackRate=a.playbackRate=R[k];r.textContent=R[k]+"×"};rate();'
    'const idle=()=>{g.disabled=false;g.innerHTML="<span>▶&#xFE0E; "+(pos?W.r+" · "+f(pos):W.p)+"</span>"};idle();'
    'const L=(e,x)=>{try{navigator.sendBeacon(statsUrl,JSON.stringify({id:I,e,at:Math.round(a.currentTime*10)/10,'
    'd:Math.round((a.duration||0)*10)/10,rate:R[k],dev:/Mobi|Android/i.test(navigator.userAgent)?"phone":"desktop",'
    '...(H?{thread:H}:{}),...x}))}catch(_){}};'
    'r.onclick=()=>{k=(k+1)%R.length;rate();L("rate")};'
    'const go=()=>{if(pos&&a.readyState){a.currentTime=pos;pos=0}};'
    'const endWait=()=>{clearTimeout(bt);bt=0;clearTimeout(wt);wt=0;clearInterval(tm);tm=0;'
    'g.className="";g.style.removeProperty("--o");g.style.removeProperty("--d")};'
    'const showBar=(t0,rst)=>{if(g.className==="ld"&&!rst)return;'
    'const el=Math.max(0,(Date.now()-t0)/1000);'
    'if(rst&&g.className==="ld"){g.className="";void g.offsetWidth}'
    'g.style.setProperty("--d",est+"s");g.style.setProperty("--o",(-el).toFixed(2)+"s");g.className="ld"};'
    'const startWait=(t0,dl)=>{clearTimeout(bt);bt=0;clearTimeout(wt);wt=0;clearInterval(tm);tm=0;g.disabled=true;'
    'if(dl){const sw=g.className==="ld",d=()=>{if(want&&!ready){g.innerHTML="<span class=sp></span><span>"+W.d+"</span>";t.textContent=""}};'
    'g.className="";sw?d():wt=setTimeout(d,120);return}'
    'showBar(t0,true);g.innerHTML="<span class=sp></span><span>"+W.l+"</span>";'
    'const tick=()=>{t.textContent=f(Math.max(0,(Date.now()-synthAt)/1000))};tick();tm=setInterval(tick,1000)};'
    'const playReady=()=>{const run=()=>{rate();'
    'if(pos&&!a.readyState)return new Promise(res=>a.addEventListener("loadedmetadata",res,{once:true})).then(()=>{go();return a.play().catch(idle)});'
    'go();return a.play().catch(idle)};'
    'return statsDone||!p.className?run():Promise.race([statsP,new Promise(res=>setTimeout(res,800))]).then(run)};'
    'const getAudio=()=>fetch(speakBase+"?id="+encodeURIComponent(I)+"&s="+encodeURIComponent(audioSig)).then(x=>{if(x.ok)return x.blob();if(x.status===404)return null;throw 0});'
    'const loadAudio=(t0,synth)=>{if(ready||!audioSig)return;if(inflight){if(synth)needSynth=true;return inflight}'
    'if(t0&&!synthAt)synthAt=t0;needSynth=!!synth;'
    'if(!want&&t0){clearTimeout(bt);bt=setTimeout(()=>{if(!ready&&inflight&&!srvReady)showBar(synthAt)},150)}'
    'inflight=getAudio().then(b=>{if(b)return b;if(!needSynth&&!want)return null;'
    'if(!synthAt)synthAt=Date.now();if(want)startWait(synthAt,false);else showBar(synthAt);'
    'return fetch(speakBase+"?ensure=1",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id:I,s:audioSig})})'
    '.then(x=>{if(!x.ok)throw 0;return getAudio().then(b2=>{if(!b2)throw 0;return b2})})})'
    '.then(b=>{inflight=null;endWait();if(!b){idle();return}a.src=URL.createObjectURL(b);ready=true;rate();'
    'if(want){want=false;g.disabled=false;return playReady()}idle()})'
    '.catch(()=>{inflight=null;endWait();if(want){want=false;t.textContent="";g.disabled=false;g.textContent="▶\\uFE0E "+W.e}});'
    'return inflight};'
    'const fetchStats=(n)=>fetch(statsUrl+"?id="+encodeURIComponent(I)).then(x=>x.json()).then(x=>{'
    'if(!x.known&&n<12){return new Promise(res=>setTimeout(res,Math.min(1000,250+n*120))).then(()=>fetchStats(n+1))}'
    'statsDone=true;known=!!x.known;srvReady=!!x.ready;'
    'if(x.s)audioSig=x.s;if(x.thread)H=x.thread;'
    'if(x.made){M0=x.made;F=Date.now()-M0<12e4}'
    'if(x.chars)est=Math.min(90,Math.round(16+x.chars/75));'
    'k=Math.max(0,R.indexOf(x.rate));rate();'
    'if(x.at>1&&p.className){pos=x.at;if(!want)idle();if(ready)go()}'
    'if(known&&!shownSent){shownSent=true;L("shown",{fresh:F})}'
    'if(!ready&&known&&audioSig){'
    'if(x.ready){if(want&&g.className==="ld")startWait(0,true);if(want||x.at>1||Date.now()-M0<18e5)loadAudio(0,false)}'
    'else if(typeof x.synth_ago==="number"){const t0=Date.now()-x.synth_ago*1000,dr=!synthAt||Math.abs(t0-synthAt)>1500;'
    'if(dr)synthAt=t0;if(want){if(dr||g.className!=="ld")startWait(synthAt,false);loadAudio(synthAt,true)}'
    'else{if(dr&&g.className==="ld")showBar(synthAt,true);loadAudio(synthAt,false)}}'
    'else if(want){if(!synthAt)synthAt=Date.now();startWait(synthAt,false);loadAudio(synthAt,true)}'
    'else if(F&&x.queued){synthAt=Math.min(Date.now(),M0);loadAudio(synthAt,false)}}'
    'else if(!known&&want){endWait();want=false;t.textContent="";g.disabled=false;g.textContent="▶\\uFE0E "+W.e}'
    '}).catch(()=>{statsDone=true;if(want){endWait();want=false;t.textContent="";g.disabled=false;g.textContent="▶\\uFE0E "+W.e}});'
    'let statsP=fetchStats(0);'
    'const playClick=()=>{if(ready)return a.paused?playReady():a.pause();if(want)return;want=true;'
    'a.src=SIL;a.play().then(()=>{if(!ready)a.pause()}).catch(()=>{});'
    'if(!statsDone){synthAt=synthAt||Date.now();startWait(synthAt,false);return}'
    'if(!known||!audioSig){statsDone=false;synthAt=Date.now();startWait(synthAt,false);statsP=fetchStats(0);return}'
    'const dl=srvReady,t0=synthAt||(F?Math.min(Date.now(),M0):Date.now());'
    'if(!dl)synthAt=t0;startWait(t0,dl);loadAudio(dl?0:t0,true)};'
    'g.onclick=playClick;'
    'a.onplay=()=>{if(!ready)return;L("play",{by:U});U="user";p.className="";g.textContent="❚❚"};'
    'a.onpause=()=>{if(!ready)return;L("pause");g.textContent="▶\\uFE0E"};addEventListener("pagehide",()=>!ready||a.paused||L("leave"));'
    'a.onloadedmetadata=a.ontimeupdate=()=>{if(!ready)return;go();s.max=a.duration||1;s.value=a.currentTime;'
    't.textContent=p.className?f(a.duration||0):f(a.currentTime)+" / "+f(a.duration||0)};s.oninput=()=>{if(ready)a.currentTime=+s.value};'
    'const M=navigator.mediaSession;if(M){M.setActionHandler("play",playClick);M.setActionHandler("pause",()=>ready&&a.pause());'
    'M.setActionHandler("stop",()=>{if(!ready)return;a.pause();a.currentTime=0})}a.onended=()=>{if(!ready)return;L("ended");a.currentTime=0;a.pause()};'
    '})();'
).encode()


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
    now = time.time()
    cutoff = now - CACHE_TTL
    for old in glob.glob(os.path.join(CACHE_DIR, "*.mp3")):
        try:
            if os.path.getmtime(old) < cutoff:
                os.remove(old)
        except OSError:
            pass
    meta_cutoff = now - META_TTL
    for old in glob.glob(os.path.join(CACHE_DIR, "*.json")):
        try:
            if os.path.getmtime(old) < meta_cutoff:
                os.remove(old)
        except OSError:
            pass


def meta_path(reply_id):
    return os.path.join(CACHE_DIR, f"{reply_id}.json")


def save_meta(reply_id, meta):
    write_cache_file(meta_path(reply_id), json.dumps(meta, ensure_ascii=False).encode())
    with _synth_guard:
        if len(_reply_meta) > 2048:
            _reply_meta.clear()
        _reply_meta[reply_id] = meta


def load_meta(reply_id):
    with _synth_guard:
        cached = _reply_meta.get(reply_id)
    if cached is not None:
        return cached
    try:
        with open(meta_path(reply_id)) as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    with _synth_guard:
        if len(_reply_meta) > 2048:
            _reply_meta.clear()
        _reply_meta[reply_id] = meta
    return meta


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
                "known": False,
            }
        if VALID_ID.fullmatch(reply_id):
            ready = os.path.exists(os.path.join(CACHE_DIR, f"{reply_id}.mp3"))
            state["ready"] = ready
            started = None
            if not ready:
                with _synth_guard:
                    ckey = _reply_ckey.get(reply_id)
                    job = _active_jobs.get(ckey) if ckey else None
                    started = job["started"] if job else None
                if started:
                    state["synth_ago"] = round(max(0.0, time.time() - started), 1)
            meta = load_meta(reply_id)
            known = ready or (started is not None) or (meta is not None)
            state["known"] = known
            if meta:
                if meta.get("chars"):
                    state["chars"] = meta["chars"]
                if meta.get("made"):
                    state["made"] = meta["made"]
                if "queued" in meta:
                    state["queued"] = bool(meta["queued"])
                if meta.get("thread"):
                    state["thread"] = meta["thread"]
            if known and ARBOR_KEY:
                state["s"] = sign_audio(reply_id, ARBOR_KEY)
        self.send_json(200, state)

    def handle_speak_get(self, params):
        if params.get("player"):
            self.send_bytes(
                200,
                PLAYER_JS,
                "application/javascript; charset=utf-8",
                {"Cache-Control": "public, max-age=3600"},
            )
            return
        if not ARBOR_KEY:
            self.send_json(503, {"error": "on-demand synthesis is not configured"})
            return
        reply_id = params.get("id", [""])[0]
        sig = params.get("s", [""])[0]
        if not VALID_ID.fullmatch(reply_id) or not sig:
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
                and VALID_ID.fullmatch(str(event.get("id") or ""))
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
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        reply_id = str(data.get("id") or "") if isinstance(data, dict) else ""
        audio_sig = str(data.get("s") or "") if isinstance(data, dict) else ""
        if audio_sig and not data.get("text") and params.get("ensure") == ["1"]:
            if not VALID_ID.fullmatch(reply_id):
                self.send_json(400, {"error": "missing or invalid fields"})
                return
            expected = sign_audio(reply_id, ARBOR_KEY)
            if not hmac.compare_digest(expected, audio_sig):
                self.send_json(403, {"error": "invalid signature"})
                return
            meta = load_meta(reply_id)
            if not meta or not meta.get("voice") or not meta.get("text"):
                self.send_json(404, {"error": "unknown reply id"})
                return
            voice, text = str(meta["voice"]), str(meta["text"])
            ready, job = ensure_job(reply_id, voice, text)
            if job is not None:
                job["done"].wait(timeout=610)
            cache_path = os.path.join(CACHE_DIR, f"{reply_id}.mp3")
            if not os.path.exists(cache_path):
                self.send_json(502, {"error": (job or {}).get("error") or "synthesis failed"})
                return
            self.send_json(200, {"ready": True})
            return

        voice = str(data.get("voice") or "") if isinstance(data, dict) else ""
        text = str(data.get("text") or "") if isinstance(data, dict) else ""
        sig = str(data.get("sig") or "") if isinstance(data, dict) else ""
        if (
            not VALID_ID.fullmatch(reply_id)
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
        thread_id = str(data.get("thread") or "")
        if thread_id and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", thread_id):
            thread_id = ""
        made_ms = data.get("made")
        if not isinstance(made_ms, (int, float)) or made_ms <= 0:
            made_ms = int(time.time() * 1000)
        register_only = params.get("register") == ["1"]
        save_meta(reply_id, {
            "voice": voice,
            "text": text,
            "chars": len(text),
            "thread": thread_id,
            "made": int(made_ms),
            "queued": not register_only,
        })
        if thread_id:
            with _log_lock:
                _reply_thread[reply_id] = thread_id
        if register_only:
            ready = os.path.exists(os.path.join(CACHE_DIR, f"{reply_id}.mp3"))
            self.send_json(202, {"queued": False, "ready": ready, "registered": True, "id": reply_id})
            return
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
