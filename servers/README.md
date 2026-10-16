# Model servers

The model servers AudioHearth talks to over HTTP, one image per server and GPU vendor. Until 2026-10-07 this was
a separate repository (`ai-tts`, no remote) on one disk; it was brought in with its history (`git log -- servers/`).
The live stack on the development machine still runs from `/mnt/SteamSSD/ai-tts` until the setup step
(local/Install_Plan.md) replaces it -- make server changes HERE, not there.

| server | images (CUDA / ROCm) | port | what it does |
|---|---|---|---|
| `qwen3-tts/` | `Containerfile` / `Containerfile.rocm` | 8090 | Qwen3-TTS: voice design, cloning, narration |
| `seed-vc/` | `Containerfile` / `Containerfile.rocm` | 8091 | emotion packs (voice conversion) |
| `breeze-tts/` | `Containerfile` / `Containerfile.rocm` | 7860 | Breeze TTS 2: design, directed cloning, CAMPPlus similarity |
| LLM | upstream llama.cpp b11028, by digest | 8080 | Gemma 4 12B QAT + MTP draft, router mode (`llm/presets-*.ini`) |

`docker-compose.yaml` is the development machine's stack (both GPUs); the setup step will generate a compose file per
machine instead. `compose.studio.yaml` runs the web app's container (stage A).

## One books folder, every project (2026-10-07)

Started with `PROJECTS_DIR` (the books folder, mounted once -- e.g. `-v <books>:/projects -e PROJECTS_DIR=/projects`),
each server serves every project in it: a request carries `project` (the project folder's path under the books
folder) and reads and writes `<project>/Data/TTS_Data/<Qwen|Breeze2>/{Voices,Clips}`. Switching projects needs no
restart. Without `project` a request uses the fixed `/voices` and `/output` mounts, as before. `server/project_roots.py`
is the same file in all three servers (each is its own build context; tests/test_server_projects.py checks they match).
Written files come back with `rel`, their path under the output folder. Qwen's clone-prompt cache is keyed by voices
folder AND name -- two projects use the same registry names for different voices. Checked on the R9700 against a copy
of Zenith and a second project: lists, design, clone, batch, conversion and similarity stay inside the named
project; a project outside the books folder, or another project's voice, is refused. The app sends `project`
automatically (projects.server_project, tts.with_project).

## Build inputs are pinned

- **Base images by digest** -- the exact bases the working images of 2026-10-01/02 were built on.
- **Python packages:** `requirements.txt` says what is wanted; `requirements.lock.txt` (CUDA) and
  `requirements.rocm.lock.txt` (ROCm) are constraints listing every package in the working image, read from it with
  `pip list`. Regenerate them from a rebuilt image that has been verified, never by hand.
- **The ROCm torch layer** (shared prefix, byte-identical in the three `Containerfile.rocm`) installs an exact list with
  `--no-deps`. AMD's index (`whl-next`) publishes no hashes and may drop old wheels: the pushed image digest is what
  keeps a build reproducible.
- **apt packages are not pinned.** The base digest fixes the distribution release; Debian point updates still move
  `apt-get install` slightly. Accepted.
- **LLM:** stock `ghcr.io/ggml-org/llama.cpp` `server-cuda13-b11028` and `server-rocm-b11028` by digest. They replace
  ai-stack's `llama-combined:11028` (the ROCm image with b11028's CUDA backend copied in -- the same code). Checked
  2026-10-07 with the live presets: router mode, model id, and the same 1,700-token answer token for token, with
  identical MTP draft acceptance and speed (4070 ~149 tok/s, R9700 ~109 tok/s on both images). CUDA 13 needs NVIDIA
  driver >= 580.
- **Models:** `models.lock.json` lists every file each backend loads -- Hugging Face repo, revision, size, sha256 (or
  git sha1 for small files) -- written from what is on disk by `tools/lock_models.py`. The setup step downloads and
  verifies against it. (seed-vc's BigVGAN 44k entry includes ~3.4 GB that is probably never loaded; unverified.)

## Publishing the images

`tools/images.py` builds, checks and pushes them, and writes `images.json` (what the setup wizard reads):

```bash
python servers/tools/images.py build      # from the committed files; refuses uncommitted build inputs
python servers/tools/images.py check      # every package in the image at its locked version, nothing extra
python servers/tools/images.py push       # docker.io/konkthebonk/audiohearth:<id>-<commit>, digest into images.json
```

One public Docker Hub repository holds every release image, a tag each; `<commit>` is the last commit touching that image's inputs, so
an unchanged server keeps its tag. `images.json` lists each image by digest with its size, port, VRAM estimate, the GPU
architectures it runs on (CUDA: torch's compiled list; ROCm: the `rocm-sdk-device-<gfx>` packages installed --
torch alone lists 25 targets, the libraries carry gfx1201's kernels only), its model ids, and every model from
`models.lock.json`. The llama.cpp release images preserve the pinned upstream runtime and add the project legal/source layer before publication.

Checked 2026-10-08 on the rebuilt images: all seven match their locks exactly; each server starts and answers `/health`
with an EMPTY models folder (Qwen needed its `config.ini` baked in -- it was a host mount); with the models mounted
read-only, the per-project tests pass on both cards (Qwen 11/11, seed-vc 4/4, Breeze 9/9). CUDA archs: sm_70-sm_120
for Qwen and Breeze (torch 2.9.1+cu128), sm_50-sm_90 for seed-vc (torch 2.4.0 -- no RTX 50-series).

## Licences

See [NOTICE.md](NOTICE.md). The seed-vc images contain GPL-3.0 code; Breeze's weights make every output non-commercial.

---

The notes below are the original ai-tts README (written when it served Qwen3-TTS alone). Paths in it refer to the old
`ai-tts/` layout.

# ai-tts — containerized Qwen3-TTS server

Originally a sidecar for what is now [AudioHearth](../README.md), following the
same pattern as the former local `ai-stack`: a long-running container that owns the
model, exposes an HTTP API on localhost, and holds at most one model in VRAM at
a time. The pipeline stays free of torch and talks to it over HTTP through
`lib/tts.py`, exactly as it talks to llama.cpp through `lib/llm.py`.

| | ai-stack | ai-tts |
|---|---|---|
| Serves | Gemma 4 12B (text) | Qwen3-TTS 1.7B (speech) |
| Port | 8080 | **8090** |
| Presets | `models/config.ini` | `config.ini` |
| One model at a time | `--models-max 1` | enforced by the engine |
| Idle unload | `--sleep-idle-seconds 600` | `TTS_IDLE_UNLOAD_SECONDS=600` |
| Client | `ai-audiobook/llm.py` | `ai-audiobook/tts.py` |

## Layout

```
ai-tts/
├── docker-compose.yaml     # podman-compose entry point
├── Containerfile           # pytorch 2.9.1 + cuda 12.8 base
├── config.ini              # model presets (mirrors ai-stack/models/config.ini)
├── requirements.txt
├── server/
│   ├── app.py              # FastAPI routes
│   ├── engine.py           # model load/unload/swap, voice registry
│   └── qwen_tts/           # Alibaba's official inference package (Apache-2.0)
├── models/   -> /models    # model weights (you download these)
├── voices/   -> /voices    # reference voice samples, one per character
└── output/   -> /output    # synthesized clips
```

`server/qwen_tts/` is vendored verbatim from the copy bundled with the
`tts_audio_suite` ComfyUI node, minus its Gradio demo CLI. It is unmodified, so
it can be re-synced from upstream if needed.

## Models

Three presets are declared in `config.ini`; each maps to one generation mode.

| Preset | Endpoint | Purpose | Pipeline stage |
|---|---|---|---|
| `VoiceDesign` | `/v1/voice_design` | Build a voice from a text description | 5 |
| `Base` | `/v1/voice_clone` | Reproduce a voice from a reference clip | 6 |
| `CustomVoice` | `/v1/custom_voice` | 9 built-in preset speakers | fallback pool |

The built-in speakers, for `/v1/custom_voice`: `serena`, `vivian`, `uncle_fu`,
`ryan`, `aiden`, `ono_anna`, `sohee`, `eric`, `dylan`. They're a plausible
backing for the generic fallback pool — a named speaker is perfectly consistent
across calls without needing a reference clip at all, which is exactly what a
minor character needs.

`language` accepts `english`, `chinese`, `german`, `italian`, `portuguese`,
`spanish`, `japanese`, `korean`, `french`, `russian`, or `auto` (case-insensitive;
CustomVoice adds two Chinese dialects).

**VoiceDesign and CustomVoice are already in `models/`**, copied from the ComfyUI
install. They are copies, not moves: ComfyUI remains a separate experimentation
sandbox, and this stack owns its own weights so changes on either side can't
disturb the other. Should they ever need re-copying:

```bash
cp -a ~/VFX_Software/ComfyUI/ComfyUI/models/TTS/Qwen3-TTS-12Hz-1.7B-{VoiceDesign,CustomVoice} /mnt/SteamSSD/ai-tts/models/
```

**Base is not downloaded.** It's the one `generate_voice_clone()` requires, and
without it a character's voice can't be held steady across a book: VoiceDesign
re-samples the voice on every call, so the same description produces a different
speaker each time. ~4.3GB:

```bash
hf download Qwen/Qwen3-TTS-12Hz-1.7B-Base --local-dir /mnt/SteamSSD/ai-tts/models/Qwen3-TTS-12Hz-1.7B-Base
```

(`hf` is the current Hugging Face CLI; on older installs it's `huggingface-cli
download` with the same arguments.)

`GET /v1/models` reports `downloaded: false` for anything missing, so the server
starts fine without Base and says so clearly when asked for it.

## Running

```bash
podman-compose -f /mnt/SteamSSD/ai-tts/docker-compose.yaml up -d --build
```

The first build pulls the ~3GB pytorch base image and installs transformers.
After that, edits to `server/` rebuild in seconds — the dependency layer is
cached above the source copy.

```bash
podman-compose -f /mnt/SteamSSD/ai-tts/docker-compose.yaml logs -f qwen3-tts
```

```bash
curl -s localhost:8090/v1/models | python -m json.tool
```

## VRAM

The card is a 16GB 4070 Ti SUPER, and `ai-stack` wants most of it: the tuned
5-worker MTP preset sits around 13GB. Qwen3-TTS 1.7B in bfloat16 needs roughly
4GB, so **the two stacks cannot both hold a model at once.**

That's what the unload paths are for, and it matches the pipeline's existing
stage discipline. Before starting a TTS stage, unload the LLM (it sleeps on its
own after 600s idle, or hit llama.cpp directly); after finishing, `POST
/v1/unload` here — `tts.unload()` in the client. The 600s idle timer is the
backstop for when that's forgotten, not the primary mechanism.

Both containers can stay *running* the whole time. It's resident weights, not
processes, that collide.

**Sizing note:** batching is the throughput lever, but it is not free on a
16GB card. Measured on a fresh container: `batch=1` sits at ~4.9GB, while
`batch=12` costs 10.5–11.3GB **and stays there** between calls — PyTorch's
caching allocator keeps its high-water mark reserved rather than returning
it. Nothing leaks (repeated calls are flat, and `/v1/unload` correctly drops
back to ~312 MiB), but with the desktop and other services holding ~1.5GB,
batch=12 leaves under ~3GB of headroom and long lines can OOM. Size batches
by combined text length, not item count. See `ai-audiobook/TTS_SETUP.md`
("Batched narration OOM on a 16GB card") for the full measurements.

## API

| Method | Path | Notes |
|---|---|---|
| `GET` | `/health` | liveness + which preset is resident |
| `GET` | `/v1/models` | presets, whether downloaded, whether loaded |
| `POST` | `/v1/unload` | release VRAM now |
| `POST` | `/v1/voice_design` | synthesize with a described voice |
| `POST` | `/v1/voices/design` | design **and register** a reference voice |
| `POST` | `/v1/voice_clone` | synthesize in a registered voice |
| `POST` | `/v1/custom_voice` | synthesize with a built-in speaker |
| `GET` | `/v1/voices` | registered voices + which have cached prompts |
| `POST` | `/v1/voices` | register an existing wav |
| `DELETE` | `/v1/voices/{name}` | remove one |

Interactive docs at <http://localhost:8090/docs>.

### Audio out

Every generation endpoint returns JSON. By default each clip arrives as base64
in `clips[i].audio_b64`. Pass `output_path` instead and the server writes the
wav under `/output` (i.e. `ai-tts/output/` on the host) and returns
`clips[i].path` — the right choice for bulk synthesis, where base64-ing
thousands of clips through JSON is wasted work and the files need to be on disk
anyway. Paths are confined to `/output`; `../` is rejected.

`text` accepts a list on every endpoint for batched generation.

`/v1/voices/design` additionally accepts lists for `name` and `instruct`, so a
whole set of voices can be designed and registered in one call — the three
lists are aligned 1:1 and must be the same length. The response shape changes
with the request: a single design returns a flat `{name, path, duration}`
(unchanged, for backward compatibility), a batch returns `{"items": [...]}`
with one entry per voice. Note that `seed` is applied **once per request**,
before the whole batch generates, so batching is only correct where every item
is meant to share one seed — true for one generic identity's emotion set (all
15 clips share that identity's fixed seed), false for main-cast voices, where
each character needs its own independently-tracked seed.

Verified end-to-end: 30 clips (2 identities × 15 emotions) in 4 calls, each
with a correct `.reference.txt` sidecar and server-side registration.

### Voices

A registered voice is `voices/<NAME>.wav` plus `voices/<NAME>.reference.txt`
holding that clip's exact transcript — the same convention the TTS Audio Suite
ComfyUI node writes, so voices you designed there drop straight in. Copy the
`.wav` and `.reference.txt` (not the `.txt` metadata sidecar) into `voices/`:

```bash
cp ~/VFX_Software/ComfyUI/ComfyUI/models/voices/{NARRATOR,CHADE,BOY}.{wav,reference.txt} /mnt/SteamSSD/ai-tts/voices/
```

The transcript matters. Cloning runs in ICL mode by default, conditioning on
reference text *and* audio together; a wrong or approximate transcript measurably
degrades the clone. Pass `x_vector_only_mode: true` to clone from the speaker
embedding alone if a clip's transcript isn't known — faster, lower fidelity.

Clone prompts are the expensive part of cloning (speech tokenizer + speaker
encoder over the reference clip). The server builds each voice's prompt on first
use and caches it for every later call, so per-line cost is generation only. The
cache is dropped when the model unloads, since the tensors belong to that model
instance.

## Client

From the pipeline, via `ai-audiobook/tts.py`:

```python
import tts

tts.require_model("base")                      # fail early if Base is missing

tts.design_voice(                              # stage 5, once per character
    name="BRANITHAR",
    instruct="Male, deep and resonant, coldly precise with a faint alien cadence.",
    text="I have seen your world from above, and it is smaller than you believe.",
    seed=1234,                                 # pin so it can be reproduced exactly
)

tts.synthesize(                                # stage 6, once per script line
    text="Tell me the truth.",
    voice="BRANITHAR",
    output_path="The High Crusade/ch01/0042.wav",
)

tts.unload()                                   # hand the card back to ai-stack
```

`design_voice` uses VoiceDesign and `synthesize` uses Base, so run stage 5 to
completion before starting stage 6 — interleaving them costs a model swap per
call.


## Licence packaging

Use `python servers/tools/images.py build [ID ...]` for release images. After each
ordinary Containerfile build, the shared step adds the selected `/app/Legal`
bundle, relevant application source archive and an index of notices already
installed in the image. Direct Containerfile builds are intermediate development
images and do not include that final layer. No installed licence files are deleted.
Changes to Legal/, LICENSE, LICENSING.md, ATTRIBUTION.md or the shared builder invalidate
every relevant image's release tag. llama.cpp variants use pinned upstream runtimes
plus this same legal layer. See ../ATTRIBUTION.md for credits.
