# Meeting Assistant

A desktop meeting copilot with a **local agent** (audio capture, Whisper transcription), a **desktop UI** (Electron), and a **cloud server** (meeting context, transcripts, LLM suggestions).

Raw audio never leaves the user's machine. Only transcribed text is sent to the cloud.

## Architecture

```text
┌──────────────────────── LOCAL (user's machine) ────────────────────────┐
│                                                                        │
│  Microphone ──┐                                                        │
│               ├──► agent/ (Python) ──► Faster-Whisper ──► transcript   │
│  System Audio ┘         │                                              │
│                         │ WebSocket (transcript text only)             │
│                         ▼                                              │
│              desktop/ (Electron) ◄── WebSocket ──► agent/              │
│                                                                        │
└───────────────────────────────┬────────────────────────────────────────┘
                                │
                                ▼
┌──────────────────────── CLOUD ─────────────────────────────────────────┐
│                                                                        │
│  server/ — FastAPI WebSocket                                           │
│       ├── Meeting context (rolling 5-min window + summaries)         │
│       ├── Conversation processing                                      │
│       ├── Transcript persistence                                       │
│       └── Groq LLM ──► structured suggestions                          │
│                                                                        │
└────────────────────────────────────────────────────────────────────────┘
```

## How it works

Transcript latency depends on when the agent closes a segment and whether
Whisper can transcribe faster than speech arrives. Two segmentation modes
ship behind `SEGMENTATION_MODE`:

**`vad` (default, "after")** — 30 ms frames are scored by Silero VAD (bundled with
faster-whisper; no extra dependency) and closed into utterance-sized
segments: 250 ms pre-roll, close after 600 ms of silence (≥250 ms post-pad),
12 s maximum length with a 2 s lookahead for the quietest cut point and 1 s of
overlap carried into the next segment.

```text
mic ──► 30 ms frames ──► Silero VAD ──► segment ──► priority queue
                              │            │             │  (OTHERS first)
                              │            │             ▼
                              │            │        Whisper (beam 1,
                              │            │        same-channel prompt)
                              │            │             │
                              └────────────┴─────────────┴─► SEGMENTS to
                                                             cloud, per
                                                             segment
```

**`chunk` (alternative, "before")** — fixed 30 s windows with 5 s overlap.
A question can be asked at second 0 of a window and waits the full window
before *any* text is sent; Whisper then decodes 35 s of audio in one pass.

```text
mic ──► 30 s window (+5 s overlap) ──► Whisper (beam 5, VAD filter, dedup)
                                          └─► SEGMENTS to cloud
                                            (~20 s average wait)
```

Each segment is transcribed and sent **as soon as it closes**, so the wait is
"until the speaker pauses" instead of "until the 30 s boundary". The server
then merges ~1 s of following speech before generating a suggestion, so a
question and its follow-up reach the LLM in one prompt.

At end of meeting the still-open segment never sees the silence that would
close it, so the agent flushes it explicitly and waits for that transcript
(plus any queued segments, up to 15 s) before ending the meeting. Work that
outlasts the shutdown deadline can be discarded.

Similarly, on **HELP ME** (`Ctrl + Space`), the agent explicitly cuts the
active speech segment without waiting for the 600 ms silence pause, transcribes
it immediately, and gives the worker up to three seconds to send the text
before triggering inference with the available context.

### Measured before/after

`agent/verify_pipeline.py` runs one recording through both modes with the real
production code and the real Whisper model (`base.en`, int8, 12-core CPU), and
reports the numbers below. Source: 130 s of real meeting speech.

| Question end → text ready at cloud | `chunk` (before) | `vad` (after) |
|---|---|---|
| structural wait (mean) | 17.5 s | **3.6 s** |
| + Whisper + send (mean) | 3.9 s | **0.9 s** |
| **= transcript latency (mean)** | **21.4 s** | **4.5 s** |
| transcript latency (worst) | 38.9 s | **8.2 s** |
| Whisper real-time factor | 0.111 | 0.182 |
| transcript words retained | 100% (reference) | 92.2% |

The 92.2% is **decode rendering, not lost speech**: with identical decode
settings on both paths, all 20 differing words fall *inside* audio the VAD
segmenter had already cut (`et cetera` ↔ `etc`, `tie` ↔ `thai`) — 0 words fell
outside a segment's audio span.

VAD mode's RTF is the higher of the two (0.182 vs 0.111) because beam-1
decoding costs more per second of audio than the beam-5 pass with its built-in
VAD filter over a mixed 35 s window. That still wins comfortably: segments are
seconds long rather than half a minute, so the wait to transcribe one drops
from 3.9 s to 0.9 s — far more than the RTF penalty gives back.

The two structural rows are deterministic (they come from the segmenter and
chunk geometry). The Whisper rows depend on the machine and drift ±20 % run to
run — across three verification runs chunk measured 21.4–22.2 s mean and vad
4.5–4.7 s mean.

### Verifying

```powershell
cd agent
venv\Scripts\activate
python test_pipeline.py      # fast asserts (no Whisper/ONNX)
python verify_pipeline.py    # full both-modes measurement, ~2 min
```

From `server/`, run `python -m unittest -v test_meetings` in the server virtual
environment. It exercises meeting ownership, restart recovery, transcript
storage, and retention using temporary files and a stubbed LLM.
From `desktop/`, run `npm test` to verify the renderer in a hidden Electron window.

`verify_pipeline.py` runs both modes over a test WAV (default:
`recordings/system_*.wav`, which contain meeting speech) and prints per-stage
latency, RTF, a word-level diff and a PASS/WARN/FAIL verdict (`--limit 60` for
a quick run, `--model small` for the production model). Exit code is `1` only
on FAIL.

## Project structure

```text
Meeting_Assistant/
├── agent/               # Local Python — run on user's machine
│   ├── main.py
│   ├── audio_capture.py
│   ├── auth_client.py
│   ├── segmenter.py
│   ├── segment_worker.py
│   ├── transcriber.py
│   ├── transcription_worker.py
│   ├── test_pipeline.py
│   ├── verify_pipeline.py
│   ├── cloud_client.py
│   ├── ui_server.py
│   ├── dedup.py
│   ├── timing_log.py
│   └── requirements.txt
│
├── desktop/             # Electron floating UI
│   ├── main.js
│   ├── renderer.js
│   ├── preload.js
│   ├── index.html
│   ├── style.css
│   └── package.json
│
└── server/              # Cloud backend — deploy separately
    ├── main.py
    ├── users.py
    ├── auth.py
    ├── session.py
    ├── meeting_registry.py
    ├── meeting_context.py
    ├── conversation_processor.py
    ├── llm_client.py
    ├── transcript_store.py
    ├── Dockerfile
    ├── .dockerignore
    └── requirements.txt
```

Each top-level folder is **one thing you run**.

| Folder | What it is | Where it runs |
|---|---|---|
| `agent/` | Capture + Whisper + bridges UI ↔ cloud | User's machine |
| `desktop/` | Floating Electron window | User's machine |
| `server/` | Context, storage, LLM | Cloud |

## Setup

### 1. Cloud server

#### Local Python
```powershell
cd server
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
# Set GROQ_API_KEY in .env
python main.py
```

#### Docker
```powershell
cd server
# Ensure .env is populated with GROQ_API_KEY
docker build -t meeting-assistant-server .
docker run -d -p 8080:8080 --env-file .env --name meeting-server meeting-assistant-server
```

Default WebSocket: `ws://127.0.0.1:8080/ws`

### 2. Local agent

```powershell
cd agent
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

The agent runs with sensible defaults (`CLOUD_WS_URL=ws://127.0.0.1:8080/ws`,
`SEGMENTATION_MODE=vad`, timing logs on). Create `agent/.env` only to
override any of the variables listed in the [Environment variables](#environment-variables)
section.

## Running

Start the **cloud server** once, then just start the desktop app. Electron launches the local agent for you.

```powershell
# Terminal 1 — cloud (keep this running)
cd server
venv\Scripts\activate
python main.py

# Terminal 2 — desktop + local agent
cd desktop
npm ci
npm start
```

In the floating window:

1. Sign in or register (the window shows a login overlay on first launch;
   capture stays locked until you are signed in).
2. Wait for **LIVE · Ready**, which confirms the cloud session is authenticated and Whisper is ready.
3. Pick speakers/headphones and a microphone. Use **Test audio**, then speak
   and play system audio to check the **You** and **Others** meters. The test
   only measures levels and skips recording and transcription.
4. Click **Start meeting**.
5. Press **Ctrl + Space** or **HELP ME** when you need a suggestion.
6. Click **Stop meeting** to end capture.

The suggestion card gives the reply priority and shows the question, follow-up,
and key point when available. Use **Copy reply** to copy the answer or **Retry**
after an inference error. **Recent transcript** shows the last 12 local
transcript lines with speaker labels and timestamps, including while offline.
Use **Account** to change your password or sign out.

Electron uses `agent/venv/Scripts/python.exe` if that venv exists. If the agent is already running by itself, set `ELECTRON_SKIP_AGENT=1` before `npm start`.

### Manual agent (optional)

Electron normally generates a fresh local WebSocket token and passes it to its
agent process. For manual starts, set the same private value in
`MEETING_ASSISTANT_UI_TOKEN` for both processes. For example, generate a value
with `python -c "import secrets; print(secrets.token_hex(32))"`, set it in the
agent terminal, then run `python main.py` inside `agent/`. In the desktop
terminal, set that same token and `$env:ELECTRON_SKIP_AGENT='1'`, then run
`npm start` inside `desktop/`. The token is separate from your account password.

## Features

* Local audio capture and Whisper transcription
* VAD segmentation (Silero on onnxruntime) is enabled by default — 30 ms frames become utterance-sized segments for lower suggestion latency; set `SEGMENTATION_MODE=chunk` to use fixed chunks instead
* Utterance-level transcription drops question-end → suggestion latency from ~21 s to ~4.5 s mean (~8 s worst) — see [How it works](#how-it-works)
* Cloud meeting context with rolling summaries
* Meetings are resumable — a dropped connection or a cloud restart continues the same meeting
* Accounts with JWT auth — sign in, create an account, and update passwords directly in the desktop UI
* Auto-suggest ~1 s after an OTHERS question (merges immediately-following speech; 45 s cooldown — a clearly new question overrides it; HELP ME always answers immediately)
* HELP ME audio cut and drain — `Ctrl + Space` closes the open VAD segment and gives transcription up to three seconds before asking the cloud for a suggestion
* UI status: Listening / Thinking / Error
* Device selection and Start/Stop in the floating UI
* Electron can launch the local agent on startup

## Privacy

- Raw audio stays on the user's machine
- Transcription runs locally with Faster-Whisper
- Only transcribed text is sent to the cloud
- Cloud sends text context to Groq for LLM inference
- Use a `wss://` cloud URL outside local development. The agent uses HTTPS for account requests when configured with `wss://`.
- The server appends newly accepted transcript batches to a `.jsonl` journal.
  The `.json` and `.txt` exports are refreshed during capture on incoming
  segments at most every 30 seconds after the initial export, and flushed on
  disconnect or end. Keep the journal with the meeting snapshot for recovery.
- Transcript files are kept indefinitely by default. A positive
  `TRANSCRIPT_RETENTION_SECONDS` enables cleanup of expired closed or orphaned
  transcript file sets. The check runs at server startup and at most hourly
  when meetings are opened. Active and resumable meetings are kept.

## Environment variables

### `server/.env`

| Variable | Description |
|---|---|
| `GROQ_API_KEY` | Groq API key |
| `HOST` | Bind address (default `0.0.0.0`) |
| `PORT` | Port (default `8080`) |
| `MEETING_TTL_SECONDS` | How long an idle meeting stays resumable (default `21600`) |
| `TRANSCRIPT_RETENTION_SECONDS` | Age after which closed or orphaned transcripts can be deleted (default `0`, keeps files) |
| `AUTO_SUGGEST_COOLDOWN` | Seconds between auto-suggestions (default `45`) |
| `AUTO_SUGGEST_WAIT_S` | Merge window before an auto-suggest fires (default `1`) |
| `AUTO_SUGGEST_MAX_WAIT_S` | Cap for extending the window while OTHERS keeps talking (default `3`) |
| `AUTO_SUGGEST_MIN_INTERVAL_S` | Burst guard before a new question may override the cooldown (default `5`) |
| `GROQ_MODEL` | Groq model id (default `openai/gpt-oss-20b`) |
| `SECRET_KEY` | JWT signing key. If unset, one is generated and stored in `server/.secret_key` |
| `DATABASE_URL` | Parsed but **not used yet** — users always live in `server/users.db` (SQLite); Postgres support is not implemented |

### `agent/.env`

| Variable | Description |
|---|---|
| `CLOUD_WS_URL` | Cloud WebSocket URL |
| `WHISPER_MODEL` | Model size (default `small`) |
| `WHISPER_DEVICE` | `cpu` or `cuda` |
| `WHISPER_COMPUTE` | Compute type (default `int8`) |
| `WHISPER_CPU_THREADS` | Whisper CPU threads (default: cores − 2, leaving 1-2 free) |
| `SEGMENTATION_MODE` | `vad` (30 ms frames + Silero segments, transcribed as they close) or `chunk` (fixed 30 s chunks) — default `vad` |
| `VAD_THRESHOLD` | Speech probability to start/continue a segment (default `0.5`) |
| `VAD_SILENCE_MS` | Silence that closes a segment (default `600`) |
| `VAD_PRE_PAD_MS` | Audio kept before detected speech start (default `250`) |
| `VAD_POST_PAD_MS` | Audio kept after the last speech frame (default `250`) |
| `VAD_MAX_SEGMENT_S` | Max segment length before a forced cut (default `12`) |
| `VAD_CUT_LOOKAHEAD_S` | Window searched for the lowest-energy cut point (default `2`) |
| `VAD_OVERLAP_S` | Audio carried into the next segment after a forced cut (default `1`) |
| `SILERO_VAD_PATH` | Optional dir/file override for the Silero ONNX models (default: faster-whisper's bundled assets) |
| `TIMING_LOG` | `1`/`0` — stage timing logs (default `1`) |
| `TIMING_LOG_DIR` | Where timing JSONL/summary files go (default `agent/timings/`) |
| `MEETING_ASSISTANT_UI_TOKEN` | Shared desktop/agent loopback token. Required for manual starts. Electron supplies one when it launches the agent. |

## Current limitations

- Windows WASAPI is the primary audio capture target (cross-platform capture planned for future phases)
- Cloud server is designed for self-hosting (direct Python or Docker container)
- Older meeting snapshots that lack an owner cannot be resumed automatically. Their transcript files remain available on disk, subject to any configured retention period.
- Offline frames live in agent memory until the socket can send them. Quitting while offline discards the in-memory queue.
