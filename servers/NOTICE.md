# Third-party code and models in the model servers

| component | where | licence | source |
|---|---|---|---|
| Qwen3-TTS inference package (`qwen_tts`) | `qwen3-tts/server/qwen_tts/` (vendored; exact intermediary provenance under review) | Apache-2.0 | Alibaba Qwen team, via the `tts_audio_suite` ComfyUI node's bundled copy; upstream commit not recorded |
| Seed-VC | `seed-vc/server/vendor/` (vendored; local change: `modules/rmvpe.py` skips MIOpen on ROCm) | **GPL-3.0** (`seed-vc/server/vendor/LICENSE`) | github.com/Plachtaa/seed-vc; original copy commit not recorded; verified comparison baseline `51383efd921027683c89e5348211d93ff12ac2a8` |
| Breeze TTS 2 inference code | `breeze-tts/server/vendor/` (vendored) | Apache-2.0 (`breeze-tts/LICENSE`) | github.com/breezeblue-ai/breeze-tts @ `e2c5ac2f` |
| llama.cpp | upstream images, not in this repo | MIT | github.com/ggml-org/llama.cpp, build b11028 (`972d2313b`) |

The seed-vc images contain GPL-3.0 code. Required corresponding source includes the covered
code, modifications and relevant build material for the actual distributed version. The
`seed-vc/` folder is part of that source; it does not account for every dependency in an image.
See the [legal collection](../Legal/README.md) and [source information](../Legal/SOURCES.md).

## Models (downloaded at setup, never in an image) -- `models.lock.json` has the revisions

| model | licence |
|---|---|
| Qwen/Qwen3-TTS-12Hz-1.7B-{Base,CustomVoice,VoiceDesign} | Apache-2.0 |
| BreezeBlue/Breeze-TTS-2 | Breeze's own licence: **everything rendered with it is non-commercial** |
| funasr/campplus | Apache-2.0 |
| unsloth/gemma-4-12B-it-qat-GGUF (model + MTP draft) | Apache-2.0 (as stated on the repo) |
| Plachta/Seed-VC, Plachta/ASTRAL-quantization | GPL-3.0 |
| facebook/hubert-large-ll60k, openai/whisper-small | Apache-2.0 |
| nvidia/bigvgan_v2_22khz_80band_256x, nvidia/bigvgan_v2_44khz_128band_512x, lj1995/VoiceConversionWebUI (rmvpe) | MIT |
