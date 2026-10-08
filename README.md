# Audiobook Studio

Turns an ebook or a web serial into a fully voiced, multi-character audiobook using local models only. No cloud services, no per-character voice acting, no API keys.

The problem it solves is casting. A novel has dozens of speaking characters, and giving each one a distinct, consistent voice across a whole book is the part that doesn't scale. This pipeline reads the book, works out who is in it, designs a voice per character, and then narrates every line in the right voice, with the right delivery.

It has been run end to end on:

- a two-book series: 61 chapters, ~33 hours of audio and 136 characters, rendered with Qwen3-TTS;
- a web serial: 42 chapters and ~12,900 rendered lines, with Breeze TTS 2.

Both finished as tagged .m4b files with working chapter navigation.

## How it works

Everything happens in a web UI, in six steps. Each step is resumable and can be inspected:

| step | what it does |
|---|---|
| **1. Import** | Load a file (epub, mobi, pdf, rtf, txt) or a web serial's address. Detect chapters and flag material that shouldn't be read aloud: URLs, stray markup, page numbers, PDF watermarks. Untick chapters you have already read and later steps leave them out. Choose the audio backend here. |
| **2. Text processing** | An LLM reads every chapter to extract characters, merges each character's aliases across the book, and writes one profile each. The prose then becomes a *script*: lines tagged with speaker, emotion and a short delivery direction. |
| **3. Voice** | Turn each profile into a voice design and generate a neutral clip per character. Each clip is checked for the right pitch for the character's sex and age, and checked that no two main characters sound alike. Minor characters share a pool of archetype voices. |
| **4. Emotion packs** | *Qwen only.* Give each main character a set of emotional registers by converting a shared performance pool onto their own voice with seed-vc. |
| **5. Recording booth** | Synthesize every script line in its speaker's voice, recover from failed or runaway clips, and assemble one audio file per chapter. |
| **6. Export** | Normalize loudness, trim clip edges and insert pauses sized by context. Package one **.m4b per book**, or one file per chapter, with chapter markers, cover art and metadata. Set the playback speed and preview it before exporting. |

### Two audio backends

The backend is chosen per project, on the Import step. A project can hold work from both: the text work is shared, and each backend keeps its audio in its own folder.

- **Qwen3-TTS + seed-vc.** Voices are designed with Qwen VoiceDesign. Emotion comes from seed-vc emotion packs, and each line is cloned from the right emotion clip.
- **Breeze TTS 2.** Voices are designed from a free-text description, accents included. Each line is cloned with its delivery direction ("clipped and tense, softening at the end"). Short vocal events such as "(laughing)" or "(sigh)" can be written into the text and are performed rather than read aloud. No emotion packs are needed.

**Breeze's licence covers its outputs:** anything it renders is for research and non-commercial use only (BreezeBlue Research and Non-Commercial License). Choosing Breeze means accepting that licence; the app is for personal use.

### Alongside the steps

- **Projects.** One folder holds one book or series: text, notes, voices, audio and exports. Projects can be archived, restored, or deleted for good (the project menu asks for the name typed first).
- **Series and serials.**
  - Add the next book of a series to the same project. Its characters, voices and finished audio are reused.
  - For a web serial, "Check for updates" appends new chapters and refreshes chapters the author has edited. Only the changed parts are redone.
- **Speaker resolution.** A second LLM pass proposes a speaker for lines the script could not attribute. Its proposals are a dry run, and you apply them as a separate step.
- **Rewrite passes.** Plain-English instructions ("normalize the dialect spellings for narration") are applied to the script as a diff you review, so the text can be fixed for the ear without touching the source.
- **QC.**
  - The QC pass re-checks every chapter for failures that are easy to miss by ear: chapters never rendered, rendered from a script that has since changed, failed chunks, skipped lines. It reports and never changes anything.
  - A separate noise check finds clips with faint background noise in their pauses. Optionally it silences those pauses, keeping the originals.
- **Hardware setup.** The LLM, TTS and seed-vc servers can each run on several GPUs at once. The LLM Setup and TTS Setup panels set per card what runs and how much (workers, context size, batch size), and measure what it costs in VRAM.

## Requirements

- Linux, Python 3.11+, and `ffmpeg` on PATH.
- An NVIDIA GPU. It was developed on a 16 GB RTX 4070 Ti SUPER, with an optional second card: an AMD Radeon AI PRO R9700 under ROCm. Batch sizes, worker counts and context sizes are **measurements from that machine, not recommendations**; size them against your own VRAM in the Setup panels.
- Local model servers, each one addressed by URL in `endpoints.json`:
  - an **OpenAI-compatible LLM server** (llama.cpp, ollama, vLLM, …). It was developed against Gemma 4 12B QAT, one copy per card.
  - for the Qwen backend, a **Qwen3-TTS server** and a **seed-vc server**;
  - for the Breeze backend, a **Breeze TTS 2 server**.
- Optional: lightnovel-crawler (`pipx install lightnovel-crawler`, giving `lncrawl` on PATH) for importing by link.

The TTS, seed-vc and Breeze servers are thin HTTP wrappers written for this project and **not published**. The routes this app expects are the ones called in [`lib/tts.py`](lib/tts.py), [`lib/seed_vc.py`](lib/seed_vc.py) and [`lib/breeze_tts.py`](lib/breeze_tts.py).

## Quickstart

```bash
python -m venv .venv && .venv/bin/pip install -e .
./run.sh
```

Open <http://localhost:8000> and click **New project** in the project menu at the top left. (The previous interface is still at <http://localhost:8000/v2>; both work on the same projects.) Projects go under `~/AudioBookProjects` unless you choose another folder there (or set `AUDIOBOOK_PROJECTS_ROOT`). Then drop a book on Step 1, or paste a serial's address, and work down the steps. Every step reports progress live and can be resumed after a restart; a long run is expected to be interrupted.

`run.sh` works from any directory and passes extra flags to uvicorn: `./run.sh --reload` while developing, `./run.sh --host 0.0.0.0` to reach it from another machine on the LAN. Keep the port at 8000, because the browser origin guard accepts that port only.

There is also a CLI (`main.py`) covering steps 1–2, and thin per-step wrappers in `scripts/voice_pipeline/`.

### Desktop app

`desktop/` is an Electron window around the same interface, the first step towards an installable app. It needs Node.js 22 or newer:

```bash
cd desktop && npm install
npm start          # run it from this checkout
npm run dist       # build dist/Audiobook-Studio-<version>-x86_64.AppImage
```

On a machine with nothing set up, it opens a **setup wizard**:
1. It finds the graphics cards and says which model servers each one can run.
2. It checks the container engine you pick (Podman or Docker), with the NVIDIA toolkit or the AMD groups as needed. When something is missing, it shows the commands for your distribution; you run them.
3. It installs the server images listed in the release's `images.json`, starts them and checks each one.
4. It downloads the models at their tested versions, after showing their licences.
5. It runs one real job on every server.

It records the finished install in `~/.config/Audiobook Studio/install.json` and starts it from then on.

It uses a server already running on port 8000. Otherwise it starts one, in one of these ways:

- **The install the setup wizard made.**
- **The container stack** (a folder with `compose.studio.yaml`, from `$AUDIOBOOK_STUDIO_STACK` or picked once): `podman-compose up` of the server's container, which then starts the loaded project's model servers itself. Quitting stops both.
- **A checkout's `./run.sh`** (`$AUDIOBOOK_STUDIO_REPO`, the checkout the app sits in, or one picked once), for development.

Quitting stops only what the app started. If a job is still running, it asks whether to leave the server running in the background; opening the app again picks it back up.

### The server as a container image

`deploy/studio/Containerfile` packages the server and every tool it calls (ffmpeg, pandoc, poppler, Calibre, unrar, lightnovel-crawler):

```bash
podman build -f deploy/studio/Containerfile -t localhost/audiobook-studio:dev .
```

The model-server stack the app starts and stops with podman-compose is `tts_root` in `web/config.json` (or `AUDIOBOOK_TTS_ROOT`); with neither, the app manages no stack and only talks to the servers in `endpoints.json`. A project's audio is always read from the project's own folders.

`AUDIOBOOK_STATE_DIR` names the folder holding what the server writes about the machine (`web/config.json`, `endpoints.json`, the local bad-seed lists, logs). It keeps a checkout's layout and defaults to the checkout. This first version runs as `./run.sh` does on the machine it was built for: host network and the host's folders at their own paths. It starts and stops the model servers through the desktop app's controller (`desktop/src/controller.js`), a unix socket that answers for the model servers' compose project only -- the container has no Podman socket and no container engine, and those operations need the desktop app running.

### The model servers

`servers/` holds the model servers the app talks to (Qwen3-TTS, seed-vc, Breeze TTS 2), each with a CUDA and a ROCm image, and the LLM presets for the upstream llama.cpp images. Base images, Python packages and the llama.cpp builds are pinned; `servers/models.lock.json` lists every model file with its source, revision and checksum. Licences: [servers/NOTICE.md](servers/NOTICE.md). Details: [servers/README.md](servers/README.md).

## Tests

There is no test framework or test dependency. Each file is self-contained and runs directly; its docstring says what it covers.

```bash
.venv/bin/python tests/test_speaker_matching.py                               # one file
for t in tests/test_*.py; do .venv/bin/python "$t" || echo "FAILED $t"; done  # all of them
(cd desktop && npm test)                                                       # the desktop app (random ports, never 8000)
```

Trust the exit code, not the output. Every test is built from a real label, route or reproduced failure from this project rather than a synthetic one, so a regression reads as a concrete story instead of an assertion number.

## Documentation

- **[PIPELINE.md](PIPELINE.md)**: how the pipeline works, step by step, and the rules everything else depends on.
- Every step in the UI has a "What happens in this step?" panel.

## A note on scope

This is a personal project, built around one person's hardware and reading taste. It is published because the approach may be useful, and it is **not** packaged for general use:

- paths assume a Linux layout;
- the model servers are expected to already exist;
- there is no installer.

`AI Prompts/` holds the 14 prompts the pipeline sends; they are the most portable part of it.

**It has no authentication of its own.** Do not expose it to the internet without a credential and read-only mode: `AUDIOBOOK_PASSWORD` or `AUDIOBOOK_LINK_TOKEN`, plus `AUDIOBOOK_READ_ONLY=1`. Each one is documented at the top of [`web/access.py`](web/access.py).
