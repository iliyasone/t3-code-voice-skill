#!/usr/bin/env python3
"""Voice an agent reply in T3 Code.

Reads the reply text from stdin (or, with --last, the previous reply from this
Claude Code session's transcript), reads it aloud and prints a small HTML player
to stdout for the html_render tool.

Voices, in order of preference:
1. A ChatGPT Read Aloud voice from the local arbor-tts service
   (github.com/iliyasone/arbor-chatgpt-voice). When it fails, the script asks a
   T3 webhook (URL in ~/.config/t3-voice/repair-webhook) to start a thread that
   repairs it, at most once per REPAIR_COOLDOWN.
2. The free Google Translate voice.

The audio is stored as an MP3 behind an 8-byte PNG signature with a .png name:
html_render only inlines local files that look like images, and the player
strips the signature again before playback.
"""

import hashlib
import hmac
import json
import os
import re
import socket
import sys
import time

REPAIR_WEBHOOK_FILE = os.path.expanduser("~/.config/t3-voice/repair-webhook")
REPAIR_COOLDOWN = 3 * 3600  # one repair thread at a time is enough; it may take a while
OUT_DIR = os.path.expanduser("~/.cache/t3-voice")
STATS_FILE = os.path.expanduser("~/.local/share/t3-voice/events.jsonl")
NOTES = []  # status lines for the agent, printed as an HTML comment after the player
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
VALID_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")


def config(name, default=""):
    """One value from ~/.config/t3-voice/<name>, or the default when the file is missing."""
    try:
        with open(os.path.expanduser(f"~/.config/t3-voice/{name}")) as f:
            return f.read().strip()
    except OSError:
        return default


# A machine without its own arbor-tts reaches another machine's one through a public URL and a key.
ARBOR_URL = os.environ.get("ARBOR_TTS_URL") or config("arbor-url", "http://127.0.0.1:8811/v1/audio/speech")
ARBOR_KEY = config("arbor-key")
GOOGLE_TTS_URL = "https://translate.google.com/translate_tts"
GOOGLE_MAX_CHARS = 190  # translate_tts rejects requests over ~200 characters
GOOGLE_TEMPO = 1.25  # Ilias listens to the Google voice sped up; ffmpeg applies it (translate_tts ignores ttsspeed)
def last_reply():
    """Final text of the previous completed turn in this Claude Code session."""
    import glob

    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not session:
        sys.exit("--last needs CLAUDE_CODE_SESSION_ID (Claude Code only); pipe the text instead")
    paths = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session}.jsonl"))
    if not paths:
        sys.exit(f"transcript for session {session} not found")
    turns, current = [], []
    for line in open(paths[0]):
        entry = json.loads(line)
        if entry.get("isSidechain"):
            continue
        content = (entry.get("message") or {}).get("content")
        if entry.get("type") == "user":
            is_prompt = isinstance(content, str) or (
                isinstance(content, list) and any(b.get("type") == "text" for b in content)
            )
            if is_prompt and not entry.get("isMeta"):
                turns.append(current)
                current = []
        elif entry.get("type") == "assistant" and isinstance(content, list):
            for block in content:
                if block.get("type") == "tool_use":
                    current = []  # only text after the last tool call is the final reply
                elif block.get("type") == "text" and block["text"].strip():
                    current.append(block["text"])
    turns.append(current)
    # The last turn is the one asking to speak; the reply before it is the target.
    for texts in reversed(turns[:-1]):
        if texts:
            return "\n\n".join(texts)
    sys.exit("no previous reply found in the transcript")


PATH = re.compile(r"(?<![\w/])[~.]{0,2}/?(?:[\w.@+-]+/)+[\w.@+-]*(?::\d+(?:-\d+)?)?")


def is_path(token):
    """File paths are noise when heard: /abs, ~/x, ./x, a/b/c, or dir/file.ext."""
    return bool(
        re.match(r"[~./]", token)
        or token.count("/") >= 2
        or re.search(r"\.\w{1,5}(?::\d+(?:-\d+)?)?$", token)
    )


def drop_path(match):
    token = match.group(0)
    core = token.rstrip(".")  # a path can end a sentence; keep the full stop
    return " " + token[len(core):] if is_path(core) else token


def speakable(md):
    """Strip Markdown markup, code blocks, URLs and file paths; other words stay untouched."""
    text = re.sub(r"```.*?```", " ", md, flags=re.S)
    text = re.sub(r"<[^>\n]+>", " ", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = PATH.sub(drop_path, text)
    lines = []
    for line in text.splitlines():
        if re.fullmatch(r"\s*\|?[\s:|-]+\|?\s*", line) and "-" in line:
            continue  # table separator row
        line = re.sub(r"^\s*(#{1,6}|>+|[-*+])\s+", "", line)
        line = re.sub(r"\s*\|\s*", ", ", line.strip().strip("|").strip())
        line = re.sub(r"(\*\*|__|\*|`|~~)", "", line)
        # Tidy punctuation left behind by removed paths: "файл: , скрипт: ." -> "файл, скрипт."
        line = re.sub(r"\((?:\s*(?:см|see)\.?)?\s*\)", " ", line)
        line = re.sub(r"\s+([,.;:!?])", r"\1", line)
        line = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", line)
        line = re.sub(r"[,;:]+(?=\s*[.!?]|$)", "", line)
        line = re.sub(r"^[\s,.;:—–-]+", "", line).strip()
        if re.search(r"\w", line):
            lines.append(line if re.search(r"[.!?…:;,]$", line) else line + ".")
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def chatgpt(text, voice):
    """ChatGPT Read Aloud voice from the local arbor-tts service; it writes numbers out as words first."""
    import http.client
    import urllib.error
    import urllib.request

    body = {"input": text, "voice": voice, "spell_numbers": True}
    headers = {"Content-Type": "application/json", "User-Agent": "t3-voice"}  # Cloudflare blocks Python-urllib
    if ARBOR_KEY:
        headers["Authorization"] = f"Bearer {ARBOR_KEY}"
    request = urllib.request.Request(ARBOR_URL, json.dumps(body).encode(), headers)
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                audio = response.read()
            break
        except http.client.IncompleteRead as error:  # ChatGPT reset the audio stream midway; usually one-off
            if attempt:
                raise SystemExit(f"arbor-tts failed: {error}")
        except urllib.error.URLError as error:
            if not attempt and isinstance(error.reason, ConnectionRefusedError):
                time.sleep(3)
                continue
            raise SystemExit(f"arbor-tts failed: {error}")
        except (http.client.HTTPException, TimeoutError) as error:
            raise SystemExit(f"arbor-tts failed: {error}")
    if not audio:
        raise SystemExit("arbor-tts returned no audio")
    return audio


def google_pieces(text):
    """Split at sentence ends, then at commas and spaces, into pieces Google Translate accepts."""
    pieces, current = [], ""
    for part in re.split(r"(?<=[.!?…,;:])\s+", text):
        while len(part) > GOOGLE_MAX_CHARS:
            cut = part.rfind(" ", 0, GOOGLE_MAX_CHARS)
            cut = cut if cut > 0 else GOOGLE_MAX_CHARS
            if current:
                pieces.append(current)
                current = ""
            pieces.append(part[:cut])
            part = part[cut:].strip()
        if current and len(current) + len(part) + 1 > GOOGLE_MAX_CHARS:
            pieces.append(current)
            current = ""
        current = f"{current} {part}".strip()
    return pieces + [current] if current else pieces


def google(text):
    """Free Google Translate voice: the fallback when the ChatGPT voice fails."""
    import concurrent.futures
    import subprocess
    import urllib.error
    import urllib.parse
    import urllib.request

    def fetch(piece):
        lang = "ru" if re.search(r"[а-яё]", piece, re.I) else "en"
        query = urllib.parse.urlencode({"ie": "UTF-8", "client": "tw-ob", "tl": lang, "q": piece})
        request = urllib.request.Request(f"{GOOGLE_TTS_URL}?{query}", headers={"User-Agent": "Mozilla/5.0"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return response.read()
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt == 2:
                    raise SystemExit(f"Google Translate TTS failed: {error}")
                time.sleep(0.5)

    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        audio = b"".join(pool.map(fetch, google_pieces(text)))
    try:
        slowed = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-filter:a", f"atempo={GOOGLE_TEMPO}", "-f", "mp3", "pipe:1"],
            input=audio, capture_output=True, check=True, timeout=120,
        ).stdout
        return slowed or audio
    except (OSError, subprocess.SubprocessError):
        return audio


def request_repair(error, fallback, notes=None):
    """Start a T3 thread that repairs the ChatGPT voice, unless one was started recently."""
    import http.client
    import urllib.error
    import urllib.request

    stamp = f"{OUT_DIR}/repair-requested"
    if os.path.exists(stamp) and time.time() - os.path.getmtime(stamp) < REPAIR_COOLDOWN:
        return
    try:
        with open(REPAIR_WEBHOOK_FILE) as f:
            url = f.read().strip()
        body = {"error": error, "fallback": fallback, "time": time.strftime("%Y-%m-%d %H:%M:%S %Z")}
        # The relay sits behind Cloudflare, which answers 403 (error 1010) to the Python-urllib User-Agent.
        headers = {"Content-Type": "application/json", "User-Agent": "t3-voice/1"}
        request = urllib.request.Request(url, json.dumps(body).encode(), headers)
        urllib.request.urlopen(request, timeout=15).close()
    except (OSError, urllib.error.URLError, http.client.HTTPException) as e:
        if notes is not None:
            notes.append(f"could not request a repair: {e}")
        return
    os.makedirs(OUT_DIR, exist_ok=True)
    open(stamp, "w").close()
    if notes is not None:
        notes.append("started a repair thread")


def synthesize(text, voice, notes=None):
    """Synthesize MP3 audio via arbor-tts, falling back to Google Translate and triggering repair on failure."""
    try:
        return chatgpt(text, voice), f"chatgpt/{voice}"
    except SystemExit as error:
        failure = str(error)
        if notes is not None:
            notes.append(f"{failure}; using Google Translate")
        request_repair(failure, "Google Translate", notes)
        try:
            return google(text), "google (fallback)"
        except SystemExit as google_error:
            raise SystemExit(f"t3-voice: {failure}; Google Translate failed too: {google_error}")


def stats_url():
    """Public address of the listening-stats collector (stats/collector.py), or "" to send nothing."""
    return config("stats-url")


def post_local_speak(query, payload_bytes):
    """Fast loopback POST to local stats/collector.py (~1 ms) without SSL/urllib startup overhead."""
    if os.environ.get("T3_VOICE_NO_LOCAL") == "1" or config("local-speak", "1") == "0":
        return False
    port = int(os.environ.get("T3_VOICE_STATS_PORT") or config("local-port", "8812"))
    req = (
        f"POST /speak?{query} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(payload_bytes)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode() + payload_bytes
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5) as sock:
            sock.settimeout(1.5)
            sock.sendall(req)
            status_line = b""
            while b"\r\n" not in status_line and len(status_line) < 256:
                chunk = sock.recv(256)
                if not chunk:
                    break
                status_line += chunk
        parts = status_line.split(b"\r\n", 1)[0].split(b" ", 2)
        return len(parts) >= 2 and parts[1].startswith(b"2")
    except OSError:
        return False


def kickoff_speak(url, body, query="async=1"):
    """Register the reply and start synthesis in the background (202); prefers local collector."""
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    if post_local_speak(query, payload):
        return True
    import http.client
    import urllib.error
    import urllib.request

    sep = "&" if "?" in url else "?"
    request = urllib.request.Request(
        f"{url}{sep}{query}",
        payload,
        {"Content-Type": "application/json", "User-Agent": "t3-voice"},
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            response.read()
        return True
    except (OSError, urllib.error.URLError, http.client.HTTPException) as error:
        NOTES.append(f"background kickoff failed ({error}); player will synthesize when opened")
        return False


def speak_url():
    """Public address of the on-demand synthesis endpoint (stats/collector.py), or "" when absent."""
    url = config("speak-url")
    if url:
        return url
    stats = stats_url()
    return stats[:-6] + "/speak" if stats.endswith("/stats") else ""


def sign_request(reply_id, voice, text, key=None):
    """HMAC-SHA256 over (reply_id, voice, text) so the player can request synthesis without holding the key."""
    secret = (ARBOR_KEY if key is None else key).encode()
    return hmac.new(secret, f"{reply_id}\n{voice}\n{text}".encode(), hashlib.sha256).hexdigest()


def sign_audio(reply_id, key=None):
    """HMAC-SHA256 over reply_id so the player can fetch cached MP3 via a cacheable GET."""
    secret = (ARBOR_KEY if key is None else key).encode()
    return hmac.new(secret, f"audio\n{reply_id}".encode(), hashlib.sha256).hexdigest()[:32]


def script_json(value):
    """JSON safe to embed inside an inline <script> tag."""
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def log_reply(reply_id, voice, autoplay, karaoke, engine, text, preloaded=True):
    """One line per voiced reply; the player's events join it by id in stats/report.py."""
    if os.environ.get("CLAUDECODE"):
        agent = "claude"
    elif os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or os.environ.get("T3_ACP_MCP_NODE"):
        agent = "antigravity"
    else:
        agent = "codex"
    record = {
        "id": reply_id, "e": "made", "time": time.time(), "autoplay": autoplay, "preloaded": preloaded,
        "voice": voice, "engine": engine, "text": text,
        "agent": agent,
        "thread": os.environ.get("T3CODE_THREAD_ID"), "karaoke": karaoke,
    }
    try:
        os.makedirs(os.path.dirname(STATS_FILE), exist_ok=True)
        with open(STATS_FILE, "a") as f:
            f.write(json.dumps(record) + "\n")
    except OSError as error:
        NOTES.append(f"could not log the reply: {error}")


PLAYER = (
    # Own controls instead of <audio controls>: T3's full-screen button covers the native speed menu.
    # The right 44px stay empty for that button. Until the first play it is one quiet "Listen" pill;
    # seek and speed appear once it plays. Labels follow the viewer's browser language (navigator.language).
    # Without --preload the audio is synthesized on the first press via the signed /speak endpoint.
    '<style>#p{display:flex;align-items:center;gap:10px;height:44px;padding-right:44px;font:13px var(--font-sans)}'
    '#p button{position:relative;overflow:hidden;flex:none;display:inline-flex;align-items:center;gap:6px;height:32px;'
    'border:1px solid var(--border);border-radius:16px;background:var(--secondary);color:var(--secondary-foreground);'
    'font:inherit;cursor:pointer;padding:0 12px}#p button:disabled{cursor:wait}#r{min-width:52px;justify-content:center}'
    '#g.ld::before{content:"";position:absolute;inset:0;width:0%;background:color-mix(in srgb,var(--primary) 18%,transparent);'
    'animation:ld var(--d,20s) cubic-bezier(.15,.75,.3,1) var(--o,0s) forwards;pointer-events:none}#g>*{position:relative}'
    '@keyframes ld{from{width:0%}to{width:92%}}'
    '#s{flex:1;min-width:40px;accent-color:var(--primary)}#t{flex:none;color:var(--muted-foreground);font-variant-numeric:tabular-nums}'
    '#p.c #s,#p.c #r{display:none}'
    '.sp{width:12px;height:12px;border:1.5px solid currentColor;border-top-color:transparent;border-radius:50%;animation:sp 2.6s linear infinite}'
    '@keyframes sp{to{transform:rotate(360deg)}}</style>'
    '<div id=p class=c><button id=g>▶&#xFE0E;</button><input id=s type=range min=0 max=1 step=any value=0>'
    '<span id=t></span><button id=r>1×</button></div><audio id=a preload=metadata></audio><script>'
    'const RU=/^ru\\b/i.test((navigator.languages&&navigator.languages[0])||navigator.language||"");'
    'const W=RU?{p:"Прослушать",r:"Продолжить",l:"Озвучиваю…",d:"Загружаю…",e:"Повторить"}:{p:"Listen",r:"Resume",l:"Generating…",d:"Loading…",e:"Retry"};'
    'const S="__PATH__",O=__ONDEMAND__;'
    'const SIL="data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA";'
    'let ready=false,inflight=null,want=false,needSynth=false,srvReady=false,statsDone=false,tm=0,bt=0,wt=0,synthAt=0;'
    'if(S){const b=atob(S.slice(S.indexOf(",")+1));'
    'a.src=URL.createObjectURL(new Blob([Uint8Array.from(b,c=>c.charCodeAt(0)).slice(8)],{type:"audio/mpeg"}));ready=true}'
    'const R=[1,1.25,1.5,1.75,2],f=x=>(x/60|0)+":"+String(x%60|0).padStart(2,"0");'
    'let k=0,pos=0;const rate=()=>{a.defaultPlaybackRate=a.playbackRate=R[k];r.textContent=R[k]+"×"};rate();'
    'const idle=()=>{g.disabled=false;g.innerHTML="<span>▶&#xFE0E; "+(pos?W.r+" · "+f(pos):W.p)+"</span>"};idle();'
    # Listening statistics: each event goes to the collector as a beacon (no reply needed, no CORS preflight).
    'const E="__STATS__",I="__ID__",H="__THREAD__",M0=__MADE__,F=Date.now()-M0<12e4;let U="user";'
    'const L=(e,x)=>{if(E)try{navigator.sendBeacon(E,JSON.stringify({id:I,e,at:Math.round(a.currentTime*10)/10,'
    'd:Math.round((a.duration||0)*10)/10,rate:R[k],dev:/Mobi|Android/i.test(navigator.userAgent)?"phone":"desktop",'
    '...(H?{thread:H}:{}),...x}))}catch(_){}};'
    'r.onclick=()=>{k=(k+1)%R.length;rate();L("rate")};'
    # The frame has an opaque origin and no JS storage, so the collector remembers playback state while
    # the browser HTTP disk cache stores audio fetched via GET /speak across chat closes and restarts.
    'const go=()=>{if(pos&&a.readyState){a.currentTime=pos;pos=0}};'
    'const est=O?Math.min(90,Math.round(16+O.b.text.length/75)):20;'
    'const endWait=()=>{clearTimeout(bt);bt=0;clearTimeout(wt);wt=0;clearInterval(tm);tm=0;'
    'g.className="";g.style.removeProperty("--o");g.style.removeProperty("--d")};'
    'const showBar=(t0,rst)=>{if(!O)return;if(g.className==="ld"&&!rst)return;'
    'const el=Math.max(0,(Date.now()-t0)/1000);'
    'if(rst&&g.className==="ld"){g.className="";void g.offsetWidth}'
    'g.style.setProperty("--d",est+"s");g.style.setProperty("--o",(-el).toFixed(2)+"s");g.className="ld"};'
    'const startWait=(t0,dl)=>{clearTimeout(bt);bt=0;clearTimeout(wt);wt=0;clearInterval(tm);tm=0;g.disabled=true;'
    'if(dl){const sw=g.className==="ld",d=()=>{if(want&&!ready){g.innerHTML="<span class=sp></span><span>"+W.d+"</span>";t.textContent=""}};'
    'g.className="";sw?d():wt=setTimeout(d,120);return}'
    'showBar(t0,true);g.innerHTML="<span class=sp></span><span>"+W.l+"</span>";'
    'const tick=()=>{t.textContent=f(Math.max(0,(Date.now()-synthAt)/1000))};tick();tm=setInterval(tick,1000)};'
    'const playReady=()=>{const run=()=>{rate();'
    'if(pos&&!a.readyState)return new Promise(r=>a.addEventListener("loadedmetadata",r,{once:true})).then(()=>{go();return a.play().catch(idle)});'
    'go();return a.play().catch(idle)};'
    'return statsDone||!p.className?run():Promise.race([statsP,new Promise(r=>setTimeout(r,800))]).then(run)};'
    'const getAudio=()=>fetch(O.g).then(x=>{if(x.ok)return x.blob();if(x.status===404)return null;throw 0});'
    'const loadAudio=(t0,synth)=>{if(ready||!O)return;if(inflight){if(synth)needSynth=true;return inflight}'
    'if(t0&&!synthAt)synthAt=t0;needSynth=!!synth;'
    'if(!want&&t0){clearTimeout(bt);bt=setTimeout(()=>{if(!ready&&inflight&&!srvReady)showBar(synthAt)},150)}'
    'inflight=getAudio().then(b=>{if(b)return b;if(!needSynth&&!want)return null;'
    'if(!synthAt)synthAt=Date.now();if(want)startWait(synthAt,false);else showBar(synthAt);'
    'return fetch(O.u+(O.u.includes("?")?"&":"?")+"ensure=1",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(O.b)})'
    '.then(x=>{if(!x.ok)throw 0;return getAudio().then(b2=>{if(!b2)throw 0;return b2})})})'
    '.then(b=>{inflight=null;endWait();if(!b){idle();return}a.src=URL.createObjectURL(b);ready=true;rate();'
    'if(want){want=false;g.disabled=false;return playReady()}idle()})'
    '.catch(()=>{inflight=null;endWait();if(want){want=false;t.textContent="";g.disabled=false;g.textContent="▶\\uFE0E "+W.e}});'
    'return inflight};'
    'const statsP=E?fetch(E+"?id="+I).then(x=>x.json()).then(x=>{statsDone=true;srvReady=!!x.ready;'
    'k=Math.max(0,R.indexOf(x.rate));rate();'
    'if(x.at>1&&p.className){pos=x.at;if(!want)idle();if(ready)go()}'
    'if(!ready&&O){if(x.ready){if(want&&g.className==="ld")startWait(0,true);if(want||x.at>1||Date.now()-M0<18e5)loadAudio(0,false)}'
    'else if(typeof x.synth_ago==="number"){const t0=Date.now()-x.synth_ago*1000,dr=!synthAt||Math.abs(t0-synthAt)>1500;'
    'if(dr)synthAt=t0;if(want){if(dr||g.className!=="ld")startWait(synthAt,false)}'
    'else{if(dr&&g.className==="ld")showBar(synthAt,true);loadAudio(synthAt,false)}}}'
    '}).catch(()=>{statsDone=true}):(statsDone=true,Promise.resolve());'
    'const playClick=()=>{if(ready)return a.paused?playReady():a.pause();if(want||!O)return;want=true;'
    'const dl=srvReady||(!statsDone&&!F);'
    'const t0=synthAt||(F&&O.q?Math.min(Date.now(),M0):Date.now());'
    'if(!dl)synthAt=t0;startWait(t0,dl);'
    'a.src=SIL;a.play().then(()=>{if(!ready)a.pause()}).catch(()=>{});loadAudio(dl?0:t0,true)};'
    'g.onclick=playClick;'
    'a.onplay=()=>{if(!ready)return;L("play",{by:U});U="user";p.className="";g.textContent="❚❚"};'
    'a.onpause=()=>{if(!ready)return;L("pause");g.textContent="▶\\uFE0E"};addEventListener("pagehide",()=>!ready||a.paused||L("leave"));'
    'a.onloadedmetadata=a.ontimeupdate=()=>{if(!ready)return;go();s.max=a.duration||1;s.value=a.currentTime;'
    't.textContent=p.className?f(a.duration||0):f(a.currentTime)+" / "+f(a.duration||0)};s.oninput=()=>{if(ready)a.currentTime=+s.value};'
    # Media keys and a "play/pause" gesture reach the reply through the app's media session; at the end it
    # rewinds and stays paused, so the session (and the gesture) survives to play it again.
    'const M=navigator.mediaSession;if(M){M.setActionHandler("play",playClick);M.setActionHandler("pause",()=>ready&&a.pause());'
    'M.setActionHandler("stop",()=>{if(!ready)return;a.pause();a.currentTime=0})}a.onended=()=>{if(!ready)return;L("ended");a.currentTime=0;a.pause()};L("shown",{fresh:F});'
    # Fresh non-preloaded replies prefetch right after the button mounts (joining the server's background job or hitting browser disk cache).
    '!ready&&F&&O&&O.q&&(synthAt=Math.min(Date.now(),M0),loadAudio(synthAt,false));'
    # Only an --autoplay reply starts by itself, and only when freshly made, not when the thread is reopened.
    '__AUTOPLAY__&&ready&&F&&(U="auto",a.play().catch(()=>{U="user";L("blocked")}))</script>'
)


def inline_html(md):
    import html

    out = html.escape(md, quote=False)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", out)
    out = re.sub(r"(?<![\w*])\*([^*]+)\*(?![\w*])", r"<i>\1</i>", out)
    return re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", r'<a href="\2">\1</a>', out)


def sentence_spans(md, spoken):
    """A block's sentences as HTML; each one read aloud becomes a span and adds its words to `spoken`."""
    parts = []
    for piece in re.split(r"(?<=[.!?…:;])\s+(?=[A-ZА-ЯЁ«\[`*\d])", md.strip()):
        words = speakable(piece)
        if words:
            parts.append(f"<span class=s data-i={len(spoken)}>{inline_html(piece)}</span>")
            spoken.append(words)
        else:
            parts.append(inline_html(piece))
    return " ".join(parts)


def karaoke_body(md):
    """The reply's Markdown (paragraphs, headings, lists, code blocks) as HTML, and the sentences to read."""
    import html

    spoken, out, lines, i = [], [], md.strip().splitlines(), 0
    item = re.compile(r"\s*(?:[-*+]|\d+\.)\s+(.*)")
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            j = i + 1
            while j < len(lines) and not lines[j].startswith("```"):
                j += 1
            out.append("<pre>" + html.escape("\n".join(lines[i + 1:j])) + "</pre>")
            i = j + 1
        elif m := re.match(r"(#{1,6})\s+(.*)", line):
            out.append(f"<h{len(m[1]) + 1}>{sentence_spans(m[2], spoken)}</h{len(m[1]) + 1}>")
            i += 1
        elif item.match(line):
            tag = "ol" if re.match(r"\s*\d+\.", line) else "ul"
            items = []
            while i < len(lines) and (m := item.match(lines[i])):
                items.append(f"<li>{sentence_spans(m[1], spoken)}</li>")
                i += 1
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
        elif line.strip():
            j = i
            while j < len(lines) and lines[j].strip() and not re.match(r"```|#{1,6}\s", lines[j]) and not item.match(lines[j]):
                j += 1
            out.append(f"<p>{sentence_spans(' '.join(lines[i:j]), spoken)}</p>")
            i = j
        else:
            i += 1
    return "".join(out), spoken


def sentence_starts(spoken, audio):
    """Start second of each sentence: the time expected from its length, moved to the nearest pause in the audio."""
    import subprocess

    log = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", "pipe:0", "-af", "silencedetect=noise=-38dB:d=0.18", "-f", "null", "-"],
        input=audio, capture_output=True,
    ).stderr.decode()
    gaps = list(zip(*([float(x) for x in re.findall(rf"silence_{k}: ([\d.]+)", log)] for k in ("start", "end"))))
    clock = re.findall(r"time=(\d+):(\d+):([\d.]+)", log)
    duration = max((int(h) * 3600 + int(m) * 60 + float(s) for h, m, s in clock), default=0)
    times, at, left = [0.0], 0.0, sum(len(s) for s in spoken)
    for sentence in spoken[:-1]:
        length = len(sentence) * (duration - at) / left
        guess = at + length
        near = [g for g in gaps if g[0] > at + 0.3 and abs(g[0] - guess) < max(1.5, length * 0.45)]
        if near:  # a longer pause is more likely a sentence end
            gap = min(near, key=lambda g: abs(g[0] - guess) - 3 * (g[1] - g[0]))
            guess = gap[1] - 0.05
            gaps = [g for g in gaps if g[0] > gap[0]]
        at, left = guess, left - len(sentence)
        times.append(round(at, 2))
    return times


KARAOKE = (
    # --karaoke: the whole reply sits under the player, and the sentence being read is highlighted.
    # A click on a sentence plays from it. Links to local files do not open from a frame.
    '<style>#b{font:14px/1.65 var(--font-sans);overflow-wrap:anywhere}#b p{margin:.6em 0}'
    '#b ul,#b ol{margin:.6em 0;padding-left:1.4em}#b li{margin:.25em 0}'
    '#b code,#b pre{font:12.5px var(--font-mono);background:var(--code-background);border-radius:4px;padding:1px 4px}'
    '#b pre{padding:10px;overflow-x:auto}#b a{color:var(--primary)}'
    '.s{cursor:pointer;border-radius:3px;transition:background .15s;box-decoration-break:clone;-webkit-box-decoration-break:clone}'
    '.s.on{background:color-mix(in srgb,var(--primary) 22%,transparent)}</style>'
    '__PLAYER__<div id=b>__BODY__</div><script>const T=__TIMES__,Q=[...document.querySelectorAll(".s")];'
    'const mark=()=>{let n=-1;if(!p.className&&a.currentTime)for(let i=0;i<T.length&&T[i]<=a.currentTime+.05;i++)n=i;'
    'Q.forEach(q=>q.classList.toggle("on",+q.dataset.i===n))};'
    '["timeupdate","seeked","ended"].forEach(e=>a.addEventListener(e,mark));'
    'Q.forEach(q=>q.onclick=e=>{if(e.target.closest("a")||String(getSelection()))return;a.currentTime=T[+q.dataset.i];a.play()})</script>'
)


def parse_args(argv):
    opts = {"last": False, "preload": False, "autoplay": False, "karaoke": False, "voice": "sol", "id": ""}
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            print("usage: speak.py [--voice NAME] [--id ID] [--last] [--preload] [--autoplay] [--karaoke]")
            sys.exit(0)
        elif arg == "--last":
            opts["last"] = True
        elif arg == "--preload":
            opts["preload"] = True
        elif arg == "--autoplay":
            opts["autoplay"] = True
        elif arg == "--karaoke":
            opts["karaoke"] = True
        elif arg == "--voice" and i + 1 < len(argv):
            i += 1
            opts["voice"] = argv[i]
        elif arg.startswith("--voice="):
            opts["voice"] = arg.split("=", 1)[1]
        elif arg == "--id" and i + 1 < len(argv):
            i += 1
            opts["id"] = argv[i]
        elif arg.startswith("--id="):
            opts["id"] = arg.split("=", 1)[1]
        else:
            sys.exit(f"t3-voice: unknown argument: {arg}")
        i += 1
    return opts


def main():
    started = time.time()
    opts = parse_args(sys.argv[1:])
    voice = opts["voice"]
    use_last = opts["last"]
    autoplay = opts["autoplay"]
    karaoke = opts["karaoke"]
    given_id = opts["id"]
    if given_id and not VALID_ID.fullmatch(given_id):
        sys.exit("t3-voice: --id must be 8-64 chars of [A-Za-z0-9_-]")

    reply = last_reply() if use_last else sys.stdin.read()
    if karaoke:
        body, spoken = karaoke_body(reply)
        text = " ".join(spoken)
    else:
        text = speakable(reply)
    if not text:
        sys.exit("nothing to speak")

    reply_id = given_id or os.urandom(6).hex()
    thread_id = re.sub(r"[^A-Za-z0-9_.:-]", "", os.environ.get("T3CODE_THREAD_ID") or "")[:128]
    lazy_url = speak_url()
    preload = opts["preload"] or autoplay or karaoke or not (ARBOR_KEY and lazy_url)

    if preload:
        import glob

        os.makedirs(OUT_DIR, exist_ok=True)
        audio, engine = synthesize(text, voice, NOTES)
        for old in glob.glob(f"{OUT_DIR}/*.png"):
            if time.time() - os.path.getmtime(old) > 7 * 86400:
                os.remove(old)
        path = f"{OUT_DIR}/{reply_id}.png"
        with open(path, "wb") as f:
            f.write(PNG_SIGNATURE + audio)
        ondemand = "null"
        NOTES.append(f"{engine}, {len(text)} chars, {len(audio) // 1024} KiB, synthesized in {time.time() - started:.1f}s")
    else:
        audio, engine, path = b"", "async", ""
        sig = sign_request(reply_id, voice, text)
        made_ms = int(time.time() * 1000)
        body = {"id": reply_id, "voice": voice, "text": text, "sig": sig, "thread": thread_id, "made": made_ms}
        delegated = thread_id.startswith("thread:delegated-task:")
        registered = kickoff_speak(lazy_url, body, query="register=1" if delegated else "async=1")
        state = "registered (delegated)" if (delegated and registered) else ("queued" if registered else "on-demand")
        elapsed = time.time() - started
        NOTES.append(f"async ({voice}), {len(text)} chars, {state} in {elapsed:.2f}s")

        if registered:
            log_reply(reply_id, voice, autoplay, karaoke, engine, text, preloaded=False)
            session = os.environ.get("CLAUDE_CODE_SESSION_ID")
            if session and not use_last:
                os.makedirs(OUT_DIR, exist_ok=True)
                with open(f"{OUT_DIR}/pending-{session}.md", "w") as f:
                    f.write(reply)
            if given_id:
                print(f"t3-voice: {NOTES[-1]}")
                return
            sep = "&" if "?" in lazy_url else "?"
            print(f'<script src="{lazy_url}{sep}player=1" data-id="{reply_id}"></script>')
            notes = "\n".join(NOTES).replace("--", "—")
            print(f"<!-- t3-voice: {notes} -->")
            return

        if given_id:
            sys.exit(f"t3-voice: failed to register reply {reply_id} with collector")

        sep = "&" if "?" in lazy_url else "?"
        audio_url = f"{lazy_url}{sep}id={reply_id}&s={sign_audio(reply_id)}"
        ondemand = script_json({"u": lazy_url, "g": audio_url, "q": 0, "b": {"id": reply_id, "voice": voice, "text": text, "sig": sig}})

    player = PLAYER.replace("__AUTOPLAY__", str(int(autoplay)))
    player = player.replace("__ID__", reply_id).replace("__THREAD__", thread_id)
    player = player.replace("__STATS__", stats_url()).replace("__ONDEMAND__", ondemand)
    if karaoke:
        times = json.dumps(sentence_starts(spoken, audio))
        player = KARAOKE.replace("__BODY__", body).replace("__PLAYER__", player).replace("__TIMES__", times)
    log_reply(reply_id, voice, autoplay, karaoke, engine, text, preloaded=preload)
    # Agents tended to write the final message anew after voicing it, sometimes in another language.
    if karaoke:
        NOTES.append("the reply is in the player; send one short line as the final message.")
    elif not use_last:
        NOTES.append(f"send exactly this as the final message, same words and language:\n{reply.strip()}")
        # hooks/voice-reply-match.py compares the final message of this Claude Code session with it.
        session = os.environ.get("CLAUDE_CODE_SESSION_ID")
        if session:
            os.makedirs(OUT_DIR, exist_ok=True)
            with open(f"{OUT_DIR}/pending-{session}.md", "w") as f:
                f.write(reply)
    # Codex hands stderr to the agent mixed into stdout, and the agent passes all of it to html_render,
    # so the notes go into an HTML comment: the agent reads them, the page does not show them.
    notes = "\n".join(NOTES).replace("--", "—")
    print(player.replace("__PATH__", path).replace("__MADE__", str(int(time.time() * 1000))))
    print(f"<!-- t3-voice:\n{notes}\n-->")

if __name__ == "__main__":
    main()
