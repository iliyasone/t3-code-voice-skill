---
name: t3-voice
description: always enabled — use for every reply, unless the user explicitly asks not to
---

# t3-voice

Always on: add the voice player to every reply unless the user explicitly asks not to.

Paths, URLs and code blocks are not read aloud, so write files as named links:
`[SKILL.md](/abs/path/SKILL.md)`.

1. Write the reply as usual.
2. When an on-demand `/speak` endpoint is configured (default lazy mode, no
   `--preload`/`--autoplay`/`--karaoke`), pick a fresh unique id (8–32 chars of
   `[A-Za-z0-9_-]`) and issue **two tool calls in parallel in the same turn**:

   - Pipe the exact text into the script with `--id <id>`:

     ```bash
     ~/.agents/skills/t3-voice/speak.py --voice <voice> --id <id> <<'EOF'
     <the reply, verbatim>
     EOF
     ```

   - Call `html_render` with `title` = `🔊`, `height` = `80` (skip
     `html_preview`), and:

     ```html
     <script src="<speak-url>?player=2" data-id="<id>"></script>
     ```

   Alternatively (or when using `--preload`, `--autoplay`, `--karaoke`, or no
   `/speak` endpoint), omit `--id` and pass the script's stdout as `html` to
   `html_render`.
3. Send the same text as your final reply. The player sits above it.

By default (no `--preload`, no `--autoplay`), the script starts synthesis on the
server in the background and returns immediately so you do not block the final
reply; the player loads the audio right after it appears. Add `--preload` only
when you explicitly want to wait for synthesis to finish and embed the audio
before sending the reply. Add `--autoplay` (which implies `--preload`) only when
the user needs to hear the answer right away: they say they are busy or away
from the screen, or ask for a voice answer.

If the script fails, send the reply as text with one line saying the voice
failed.

Voices: Claude Opus `--voice cove`, Claude Fable `--voice ember`, Codex
`--voice arbor`, Gemini `--voice spruce`.
