# Setup

## The three services

The pipeline talks to three HTTP services. None of them is bundled — each is a separate deployment you point this at, and each address is editable at runtime from **Step 1 → Advanced → model servers** (no restart, takes effect on the next request).

| service | default address | what it does | needed for |
|---|---|---|---|
| LLM | `http://localhost:8080/v1` | OpenAI-compatible chat completions | stages 1–2 and rewrite passes |
| TTS | `http://localhost:8090` | Qwen3-TTS: voice design and synthesis | stages 3, 5 |
| seed-vc | `http://localhost:8091` | voice conversion (timbre transfer) | stage 4 |

The LLM endpoint is a plain OpenAI-compatible API, so llama.cpp's server, ollama, vLLM or anything equivalent will work. The other two are specific services with their own APIs.

seed-vc is often deliberately down — it is only needed while building emotion packs, and it is heavy. The UI reports it as unavailable rather than failing.

**seed-vc needs `SEEDVC_ENABLE_F0=1`** to honour pitch conditioning, which is what stage 4 depends on. It is off by default because the F0 stack is several GB of extra weights and VRAM. Set it in a file the container runtime reads (a `.env` beside the compose file), not in your shell: a shell-only value is lost the moment the container is recreated, and the symptom is a stage that starts rejecting requests it accepted yesterday, with nothing having changed in this repo. The app reports which mode the running container is in.

## Sizing the LLM server against *your* GPU

**The numbers in this repo are measurements from one 16GB card. Do not copy them.** What transfers is the method, because the failure they prevent is silent.

The trap: in llama.cpp, `ctx-size` is the **total** KV allocation and is divided across `parallel` slots. A preset advertising 100000 context with `parallel=5` gives any single request 20000 tokens. A character-extraction prompt that needs 20,706 tokens then fails before generating anything — and it fails as a truncation, not an error.

So size on **tokens per slot**, not the headline number:

1. Find your longest real prompt. For this pipeline that is Phase A extraction: one merged chapter's text plus the running character index, which grows as the cast does. Measure it, don't estimate it.
2. Pick `ctx-size / parallel` comfortably above that — including room for the completion, not just the prompt.
3. Then raise `parallel` only as far as VRAM allows. Slot count dominates VRAM far more than per-slot context does: on the reference machine, 8 slots × 4096 used *more* memory than 4 slots × 8192.
4. Confirm what actually loaded. llama.cpp prints `n_slots` and `n_ctx_slot` at startup; trust that over the config file.

On the reference 16GB card this landed at 3 slots × 50176 tokens, using ~12.8GB. On 12GB the slot count comes down first — this workload is memory-bandwidth-bound, so fewer slots costs less aggregate throughput than you would expect, while an undersized slot costs you whole failed units.

Two model roles are configured in `lib/llm.py`:

- `DEFAULT_MODEL` — many small parallel calls (chapter verification, per-chapter extraction, scene chunking)
- `BIG_CONTEXT_MODEL` — single-shot calls that must see the whole book's notes at once (alias clustering, consolidation). Currently the same preset as `DEFAULT_MODEL`: measured on a 255k-word book, the largest of these prompts is ~6.7k tokens, leaving ~49k of a 60k slot for the answer. Point it at a dedicated `parallel = 1` preset if a long series outgrows that.

Slot sizes are read from the server: llama.cpp's router reports each preset's `--ctx-size` and `--parallel` in `/models`, and `chat_with_retry` clamps every stage's output ceiling to what the slot can actually serve. The config file below is only a fallback for a server that doesn't report them.

Speculative decoding (MTP) was worth roughly a 1.8× wall-clock win here at no measurable quality cost, and ~2× on the big-context role. Whether it pays on your hardware depends on your draft model and card.

## Environment variables

All optional; every one has a working default.

### Paths

| variable | default | notes |
|---|---|---|
| `AUDIOBOOK_PROJECTS_ROOT` | the UI's saved `projects_root`, else `/mnt/SteamSSD` | where New Project offers to create |
| `AUDIOBOOK_PROJECT` | the UI's saved `current_project` | the loaded project, for one process — for a CLI script or a test that must not touch the running install |
| `AUDIOBOOK_VAULT` | the loaded project's parent, else the UI's saved `vault_path`, else `~/AudioBookVault` | where character notes, scripts and audio are written |
| `AUDIOBOOK_TTS_ROOT` | `/mnt/SteamSSD/ai-tts` | the TTS deployment, holding the compose file and both bind-mount symlinks |
| `AUDIOBOOK_TTS_VOICES` | `/mnt/SteamSSD/ai-tts/voices` | the TTS deployment's voices directory — a symlink into the loaded project. Also where `.seed_registry.json` and `.archetype_seed_overrides.json` live, which is why they move together |
| `AUDIOBOOK_TTS_OUTPUT` | `/mnt/SteamSSD/ai-tts/output` | where the TTS server writes generated audio — likewise a symlink into the loaded project |
| `AUDIOBOOK_LLM_COMPOSE_DIR` | `/mnt/SteamSSD/ai-stack` | the compose project the Start/Stop LLM controls act on |
| `AUDIOBOOK_LLAMA_CONFIG` | `/mnt/SteamSSD/ai-stack/models/config-all.ini` | fallback only: slot counts come from the server's `/models` when it reports them |
| `AUDIOBOOK_ENDPOINTS` | `endpoints.json` in the project root | where backend addresses are stored |

The TTS defaults point at the author's layout; set them to yours. Resolution order for the vault is env → the UI's saved config → `~/AudioBookVault`, so setting it in the UI is enough and the CLI scripts will agree.

### Backend addresses

`AUDIOBOOK_LLM_URL`, `AUDIOBOOK_TTS_URL`, `AUDIOBOOK_SEED_VC_URL` pin a service's address from the environment. When set they win over the UI, and the UI shows that field as read-only rather than accepting an edit it would ignore — useful for a deployment where the address is not a user preference.

### Access control

See [configuration.md](configuration.md). `AUDIOBOOK_READ_ONLY`, `AUDIOBOOK_PASSWORD`, `AUDIOBOOK_LINK_TOKEN`, `AUDIOBOOK_PUBLIC_HOST`, `AUDIOBOOK_ALLOWED_ROOTS`, `AUDIOBOOK_RESTRICT_PATHS`, `AUDIOBOOK_ACCESS_LOG`.

## First run

1. Start the LLM and TTS services (seed-vc can wait until stage 4).
2. Launch the server with `./run.sh` (from anywhere — it resolves its own root), then open Step 1 → Advanced → model servers. Hit **Test** on each; it distinguishes "nothing answered" from "something answered but it isn't this service."
3. Create a project under **Project** — name it, pick where it lives. That folder becomes the whole book: text, notes, voices, audio.
4. Drop in a book.

The resource panel shows live VRAM and which model each service currently holds — worth watching on the first run, because the pipeline unloads and swaps models between stages deliberately, and that is the main thing that will surprise you about the timings.

**Handing the GPUs to TTS.** Every TTS stage (voice design, emotion packs, narration) starts by unloading *every* resident LLM through the router's `POST /models/unload` — not just this pipeline's presets, because on a pooled multi-GPU LLM every model spans the card TTS renders on. It waits for answers already in flight to finish first and raises rather than cutting one off. That unload is deliberate: an LLM idle timer long enough for interactive use (hours) would otherwise hold the card for the whole TTS stage.
