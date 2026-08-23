# Audiobook Studio

Turns an ebook into a fully-voiced, multi-character audiobook using local models only. No cloud services, no per-character voice acting, no API keys.

The problem it solves is casting: a novel has dozens of speaking characters, and giving each one a distinct, consistent voice across a whole book is the part that doesn't scale. This pipeline reads the book, works out who is in it, designs a voice per character, and then narrates every line in the right voice.

It has been run end to end on a two-book series — 61 chapters, ~33 hours of audio, 136 characters, finishing as tagged .m4b files with working chapter navigation.

## How it works

Six stages, each resumable and each inspectable in a web UI:

| stage | what it does |
|---|---|
| **1. Import** | Convert epub/mobi/pdf/rtf/txt to text, detect chapters, and scan for material that shouldn't be read aloud (URLs, stray markup, page numbers, PDF watermarks). |
| **2. Text processing** | Read every chapter with an LLM to extract characters, cluster their aliases across the whole book, and consolidate one profile each. Then split the prose into a *script*: a sequence of lines tagged with speaker and emotion. |
| **3. Voice** | Turn each character profile into TTS voice-design parameters, generate a neutral identity clip per character, and check no two characters sound alike. |
| **4. Emotion packs** | Give every character a full set of emotional registers by converting a shared performance pool onto their own voice with seed-vc, so one actor's delivery becomes every character's delivery in their own timbre. |
| **5. Recording booth** | Synthesize every script line in its speaker's voice at its tagged emotion, normalize, and assemble per-chapter audio. |
| **6. Mastering & export** | Loudness-normalize, trim clip edges and insert pauses sized by context, then package one **.m4b per book** with chapter markers, cover art and metadata. |

Two cross-stage systems sit alongside the six:

- **Rewrite passes** — plain-English instructions ("normalize the dialect spellings for narration") applied to the script as a reviewable diff, so the text can be fixed for the ear without touching the source.
- **QC pass** — one button that re-checks every chapter for the failure modes that are easy to miss by ear: chapters never rendered, chapters rendered from a script that has since changed, failed chunks, skipped lines, edits invalidated by re-chunking. It reports; it never changes anything.

## Requirements

- Linux, Python 3.11+
- An NVIDIA GPU. The pipeline was developed on 16GB; it runs on less, but see [docs/setup.md](docs/setup.md) — the model-server settings that matter are the ones you size against your own VRAM, and the defaults here are **measurements from one machine, not universal recommendations.**
- Three local services, each replaceable and each configurable from the UI:
  - an **OpenAI-compatible LLM server** (llama.cpp, ollama, vLLM, …)
  - a **Qwen3-TTS server** for speech synthesis
  - a **seed-vc server** for voice conversion
- `ffmpeg` on PATH
- An Obsidian vault directory (or any directory — Obsidian is only for browsing the character notes it writes)

## Quickstart

```bash
python -m venv .venv && .venv/bin/pip install -e .
export AUDIOBOOK_VAULT=~/AudioBookVault      # where character notes and audio go
./run.sh
```

`run.sh` works from any directory and passes extra uvicorn flags through —
`./run.sh --reload` while developing, `./run.sh --host 0.0.0.0` to reach it
from another machine on the LAN (read `docs/configuration.md` first: the app
has no authentication of its own). Keep the port at 8000 — the browser origin
guard accepts that port only.

Open <http://localhost:8000>, drop a book on Step 1, and work down the panels. Every stage reports progress live and can be resumed after a restart — a long run is expected to be interrupted.

There is also a CLI (`main.py`) covering stages 1–2, and thin per-stage wrappers in `scripts/voice_pipeline/`.

## Tests

No test dependency — each file runs directly:

```bash
# model output -- what came back, and whether it can be trusted
.venv/bin/python tests/test_validation.py              # semantic gates for every LLM stage
.venv/bin/python tests/test_response_parsing.py        # preambles, truncation, malformed JSON
.venv/bin/python tests/test_output_budget.py           # token budgets derived from the served slot
.venv/bin/python tests/test_model_names.py             # a named preset is actually served
.venv/bin/python tests/test_checkpoint_provenance.py   # never reuse a fallback-produced checkpoint

# identity -- who is speaking, and are they one person or two
.venv/bin/python tests/test_speaker_matching.py        # speaker-label resolution
.venv/bin/python tests/test_alias_clustering.py        # grouping aliases into one character
.venv/bin/python tests/test_alias_classification.py    # names vs. descriptors
.venv/bin/python tests/test_speaker_resolution.py      # second pass over unresolved labels
.venv/bin/python tests/test_speaker_resolution_apply.py # its write path: a dry run writes nothing
.venv/bin/python tests/test_cast_reconciliation.py     # cast vs. the notes it was built from
.venv/bin/python tests/test_cluster_profile_link.py    # a cluster still finds its page after a rename
.venv/bin/python tests/test_narration_presence.py      # narration gates speakers like every other stage

# stale state -- leftovers that look live
.venv/bin/python tests/test_stale_notes.py             # notes from a dead labelling scheme
.venv/bin/python tests/test_stale_scripts.py           # scripts from a dead labelling scheme
.venv/bin/python tests/test_stale_patches.py           # edits invalidated by re-chunking
.venv/bin/python tests/test_code_version.py            # process older than the source on disk
.venv/bin/python tests/test_accepted_flag.py           # per-chapter finished state
.venv/bin/python tests/test_series_migration.py        # chapter-label renaming

# the rest
.venv/bin/python tests/test_unit_boundaries.py         # extraction-unit splitting
.venv/bin/python tests/test_text_hygiene.py            # import-time text checks
.venv/bin/python tests/test_voice_fingerprint.py       # narration reuse vs. voice changes
.venv/bin/python tests/test_voice_packs.py             # importing a finished voice pack
.venv/bin/python tests/test_cancel_partial_unit.py     # a cancelled unit is discarded, not written
.venv/bin/python tests/test_atomic_write_dirs.py       # a write creates the directory it writes into
.venv/bin/python tests/test_export.py                  # m4b packaging and chapter markers
.venv/bin/python tests/test_origin_gate.py             # cross-origin gating
.venv/bin/python tests/test_entrypoints.py             # every script runs from a fresh clone
```

Or all of them:

```bash
for t in tests/test_*.py; do .venv/bin/python "$t" || echo "FAILED $t"; done
```

Every case is a real label, route or reproduced failure from this project rather than a synthetic one, so a regression reads as a concrete story instead of an assertion number.

## Documentation

- **[docs/setup.md](docs/setup.md)** — the three model servers, environment variables, and how to size them against your own hardware
- **[docs/pipeline.md](docs/pipeline.md)** — each stage in detail and exactly what it writes to disk
- **[docs/configuration.md](docs/configuration.md)** — paths, backend addresses, and exposing the UI safely
- **[PROJECT_PLAN.md](PROJECT_PLAN.md)** — the working engineering log: every decision, the measurements behind it, and what's still open

## A note on scope

This is a personal project built around one person's hardware and reading taste, published because the approach may be useful. It is **not** packaged for general use yet: paths assume a Linux layout, the model servers are expected to already exist, and there is no installer. `AI Prompts/` holds the nine prompts the pipeline sends — they are the most portable part of it.

**It has no authentication of its own.** Do not expose it to the internet without reading [docs/configuration.md](docs/configuration.md) first.
