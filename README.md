<img src="assets/icon.svg" width="64" height="64" alt="">

# T3 Code voice skill

An agent skill that makes coding agents in [T3 Code](https://t3.codes) answer
out loud. Every reply comes with a small player voiced by one of ChatGPT's
Read Aloud voices: a quiet "Listen" button above the reply, or, when the
answer is needed right away, a player that starts on its own.

![A voiced agent reply in T3 Code](assets/screenshot.png)

## How it works

The agent writes its reply, pipes the same text into `skill/speak.py`, and
passes the script's output to T3's `html_render` tool. The script:

1. Removes everything that sounds bad when read aloud: Markdown markup, code
   blocks, URLs and file paths.
2. Synthesizes speech. Each agent has its own voice: Claude Opus speaks with
   `cove`, Claude Fable with `ember`, Codex with `arbor`.
3. Saves the MP3 behind a PNG signature with a `.png` name. `html_render`
   inlines only local files that look like images, so this is how the audio
   gets into the page. The player strips the signature before playback.
4. Prints a player with play/pause, seek and playback speed.
   Media keys work too. It plays on its own only with `--autoplay`.

With `--karaoke` the player also shows the whole reply and highlights the
sentence being read; a click on a sentence plays from it. Sentence times are
estimated from sentence lengths and moved to the nearest pause in the audio.

## Voices and fallbacks

- **ChatGPT Read Aloud voices** come from
  [arbor-chatgpt-voice](https://github.com/iliyasone/arbor-chatgpt-voice), a
  local service that exposes them as an OpenAI-compatible `/v1/audio/speech`
  endpoint at `127.0.0.1:8811`. You can point the script at another address
  with `ARBOR_TTS_URL`.
- **Local models** run on your machine, with no account and no network. Any
  server with an OpenAI-compatible `/v1/audio/speech` endpoint works; the
  default is [Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS) 1.7B through
  [mlx-audio](https://github.com/Blaizzy/mlx-audio) on Apple Silicon. On an M5
  it makes speech a bit faster than real time. Each agent's ChatGPT voice maps
  to a Qwen speaker (`cove` → Ryan, `arbor` → Aiden, `ember` → Serena); any
  other `--voice` is passed to the server as is.
- **Google Translate's free voice** takes over when the other voices fail.

Pick the voices to try, in order, in `~/.config/t3-voice/engines` (or the
`T3_VOICE_ENGINES` variable): `chatgpt` (the default), `local`, or both, such
as `local chatgpt`. `LOCAL_TTS_URL` and `LOCAL_TTS_MODEL` point the script at
another server or model, for example Kokoro-FastAPI.

### Set up the local voice on a Mac

```bash
uv venv ~/.agents/mlx-audio/.venv -p 3.12
uv pip install -p ~/.agents/mlx-audio/.venv "mlx-audio[server]"
~/.agents/mlx-audio/.venv/bin/mlx_audio.server --host 127.0.0.1 --port 8813 \
  --allowed-origins http://127.0.0.1
echo local > ~/.config/t3-voice/engines
```

The first request downloads the model (about 4 GB) and loads it. Run the
server as a launchd agent so it stays up.

### Set up the local voice on Linux with an NVIDIA GPU

[`local-tts/`](local-tts) serves the same Qwen3-TTS 1.7B CustomVoice model
with the official `qwen-tts` package on CUDA, behind the same endpoint. It
needs Docker with the NVIDIA Container Toolkit:

```bash
cd local-tts
docker compose up -d --build
echo local > ~/.config/t3-voice/engines
```

The first start downloads the model (about 4 GB) into `local-tts/hf/`. Loading
needs about 4 GB of free GPU memory: if another program holds the GPU, the
server waits until there is room. The container restarts on boot. On an RTX
3060 a short sentence takes 3–7 seconds after warm-up, and requests run one at
a time.

### Higher quality on Linux: Breeze TTS 2

[`breeze-tts/`](breeze-tts) serves [Breeze TTS 2](https://huggingface.co/BreezeBlue/breeze-tts-2)
(3B, English and Chinese) behind the same endpoint. In blind listening tests
on the Artificial Analysis leaderboard it ranks well above Qwen3-TTS. Its
weights are for research and non-commercial use only.

Breeze has no preset speakers, so `voices/` holds a reference clip and its
exact transcript for each voice. The default, `juniper`, was designed from a
text description (an open, upbeat, composed young woman). Every request
clones it, so replies keep one voice whatever `--voice` the script sends. Add
a voice by dropping `<name>.wav` and `<name>.txt` into `voices/`.

```bash
cd breeze-tts
hf download BreezeBlue/breeze-tts-2 --local-dir weights   # ~7 GB
docker compose -f ../local-tts/compose.yaml down          # both don't fit in 12 GB
docker compose up -d --build
```

It runs in eager mode and holds about 8 GB of GPU memory. On an RTX 3060 it
makes speech at about 1.2× real time after warm-up, so a long reply takes a
minute or two. Replies in other languages, such as Russian, fail and fall back
to Google.

## Same words in the voice and the text

Agents sometimes wrote the final message again after voicing it, and then it
drifted: other words, or another language. `hooks/voice-reply-match.py` is a
Claude Code Stop hook: it compares the final message with the voiced text,
ignoring formatting, and if the words differ, it hands the voiced text back to
send unchanged. Register it under `hooks.Stop` in `~/.claude/settings.json`.

## Listening statistics

`speak.py` logs every voiced reply to `~/.local/share/t3-voice/events.jsonl`.
When `~/.config/t3-voice/stats-url` holds a public address of
`stats/collector.py`, the player also reports what happens to it there:
shown, played (by itself or after a press), paused, finished, autoplay
blocked, speed changed. The player has no storage of its own (`html_render`
frames have an opaque origin), so it asks the collector where the reply was
stopped and which speed was chosen last, and a reopened reply resumes from
there. `stats/report.py` turns the log into a table per agent: how often
replies are played and finished, and how often the agent's choice between
autoplay and the quiet button was right.

## Self-repair

When the ChatGPT voice fails, `speak.py` posts the error to the webhook URL
in `~/.config/t3-voice/repair-webhook`, at most once every 3 hours. That URL
belongs to a T3 webhook task (`schedule_task` with `{"type":"webhook"}`), and
the task opens a new thread with a brief on how to repair the voice service.
That thread usually renews an expired ChatGPT session.

## Install

```bash
git clone https://github.com/iliyasone/t3-code-voice-skill
ln -s "$PWD/t3-code-voice-skill/skill" ~/.agents/skills/t3-voice
ln -s ../../.agents/skills/t3-voice ~/.claude/skills/t3-voice   # Claude Code
ln -s ../../.agents/skills/t3-voice ~/.codex/skills/t3-voice    # Codex
```

[SKILL.md](skill/SKILL.md) is written for one person's setup. Adapt it to yours.
