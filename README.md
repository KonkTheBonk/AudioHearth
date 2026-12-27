# AudioHearth

Turns an ebook or a web serial into a fully voiced, multi-character audiobook using local models only. No cloud services, no per-character voice acting, no API keys.

| Watch how it works (14 min) | Hear a full result (7 h) |
|---|---|
| [![Tutorial video: turning a book into a full-cast audiobook with AudioHearth](.github/media/video-tutorial.jpg)](https://youtu.be/GyJlTGI56f4) | [![Audiobook video: Treasure Island by R. L. Stevenson, read by a full cast](.github/media/video-audiobook.jpg)](https://youtu.be/1Q0_TQxT_uc) |

*Treasure Island* is in the public domain. The audiobook above had some voices redone in the app after a first listen; the [untouched first version](https://youtu.be/MmI-HLTSfBQ) is there to compare.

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

## Installation

The Linux desktop app includes a setup wizard for Podman or Docker, pinned server images, model downloads, GPU checks and a short job on each chosen model server. Runtime prerequisite installation may require terminal steps. Server images at `docker.io/konkthebonk/audiohearth` are public and normally pull without a registry login. Download the AppImage from the [releases page](https://github.com/KonkTheBonk/AudioHearth/releases): the newest release has it attached. General distribution is being hardened; a completed developer installation does not certify a clean installation on another machine.

Start with the **[installation guide](docs/release/INSTALLATION.md)** for AppImage and source routes, prerequisites, storage selection, and what the wizard automates. Check the **[support and evidence matrix](docs/release/SUPPORT.md)** before choosing hardware. Linux x86_64 is the candidate package target; Windows and macOS have no certified installation route.

For existing installations, use **[recovery and diagnostics](docs/release/RECOVERY.md)** for backups, startup, update failures, interrupted downloads and model verification. Setup checks free space on each disk it writes to, and so does every update. Setup has a **Verify and repair** action for the model files. An interrupted update is retried to the same target, and it is not recorded as installed until its checks pass. A blocked AppImage sandbox is explained, and you choose whether to continue. These are covered by fixture tests. Their packaged and clean-machine acceptance is still pending; see [support](docs/release/SUPPORT.md).

### Run the web server from source

This route needs Linux, Python 3.11+, `ffmpeg` on PATH, and separately configured model servers. In a checkout:

```bash
python -m venv .venv
.venv/bin/pip install -e .
./run.sh
```

Open <http://localhost:8000> and click **New project** in the project menu. The interface is `web/static/v2/`. The old classic interface is off; developers can turn it on at <http://localhost:8000/v2> with `AUDIOBOOK_CLASSIC_UI=1`. Source projects default to `~/AudioBookProjects` unless changed in the UI or with `AUDIOBOOK_PROJECTS_ROOT`. Wizard installs use the selected Books folder, initially `~/Audiobooks`.

`./run.sh --reload` enables development reload. Keep the UI port at 8000. Binding another address with `--host` changes who can reach the server; read the access guidance below before sharing it. This command starts the web server and does not install model servers. Configure their URLs in **Model servers**; source and pinned container manifests live in [`servers/`](servers/README.md). The audio API clients are [`lib/tts.py`](lib/tts.py), [`lib/seed_vc.py`](lib/seed_vc.py), and [`lib/breeze_tts.py`](lib/breeze_tts.py).

There is also a CLI (`main.py`) for steps 1–2 and per-step wrappers in `scripts/voice_pipeline/`.

### Desktop development and local packaging

The desktop toolchain requires Node.js 22 or newer. From the repository root:

```bash
cd desktop
npm ci
npm start
# Optional local AppImage build, without publishing:
npm run dist
```

The AppImage is written under `desktop/dist/`, named `AudioHearth-<version>-<arch>.AppImage`. Source desktop startup can find this checkout and launch `./run.sh`; use **File → Set up this machine…** to enter the wizard when working from a checkout. Keep any existing installation separate from acceptance testing.

The generated installation keeps Studio and model servers in separate Compose projects on a shared network. The host UI is published on loopback port 8000. The Studio container receives a restricted controller socket from the desktop app, rather than a general container-engine socket. Persistent books, models and settings live outside the replaceable images. See the installation guide for their exact locations and the recovery guide before changing folders.

## Tests

Python regressions are standalone scripts; each file runs directly and its docstring says what it covers. The desktop tests use fake engines, temporary folders and local fixture servers, on random ports and never 8000.

```bash
.venv/bin/python tests/test_speaker_matching.py   # one file
(cd desktop && npm test)                          # the desktop suite
.venv/bin/python scripts/run_hardening_tests.py   # the release-hardening gate
```

The gate runs the selected Python fixtures and the desktop suite, each in its own temporary environment, and blocks real sockets and container engines. Any failure, timeout or skip fails it. See [docs/testing/hardening-gate.md](docs/testing/hardening-gate.md). The release helper runs the gate, then every `tests/test_*.py` with a fresh temporary state directory, an empty endpoint file and all four model URLs pointed at `http://fixture.invalid:9`. It keeps the running-job refusal. Do not loop over the historical suite against a live installation with only environment overrides removed: clients then select real localhost services. Audit additional scripts, pin temporary state and project roots, and stub model/worker calls before running them directly.

Trust exit codes. None of these certifies GPU inference, a real container engine or an AppImage. The **[candidate acceptance report template](docs/release/CANDIDATE_ACCEPTANCE.md)** lists the clean-machine, package and recovery checks.

## Documentation

- **[PIPELINE.md](PIPELINE.md)**: pipeline behavior and invariants.
- **[Installation](docs/release/INSTALLATION.md)**: prerequisites, setup and persistent data.
- **[Recovery](docs/release/RECOVERY.md)**: backup, retry and diagnostic procedures.
- **[Support](docs/release/SUPPORT.md)**: implemented paths, evidence and unknowns.
- **[Candidate acceptance](docs/release/CANDIDATE_ACCEPTANCE.md)**: a report to complete for one exact candidate.
- **[AppImage sandbox](docs/appimage-sandbox.md)**: what the launcher checks and what to do when the sandbox is blocked.
- **[Model servers and licences](servers/README.md)** and **[NOTICE](servers/NOTICE.md)**.
- **[Contributing](CONTRIBUTING.md)**: issues are welcome, pull requests are not accepted, forks are encouraged.
- **[Security policy](SECURITY.md)**: how to report a vulnerability privately.
- Every UI step has a "What happens in this step?" panel.

## Scope and sharing

This is a personal project developed around specific hardware and reading preferences. The end-to-end book results above demonstrate the pipeline on that installation; they do not establish support for every driver, GPU or Linux distribution. `AI Prompts/` contains the pipeline prompts.

A local run has access controls disabled by default. The app implements password and secret-link access, plus read-only sharing. For remote sharing, configure `AUDIOBOOK_PASSWORD` or `AUDIOBOOK_LINK_TOKEN`, `AUDIOBOOK_READ_ONLY=1`, and the public hostname/HTTPS deployment described in [`web/access.py`](web/access.py). Browser-origin checks are not authentication. The protected identity/discovery boundary (H5) is not done yet, so record remote-sharing acceptance separately. Keep ordinary installations on loopback.
