# Attribution

Audiobook Studio is built by KonkTheBonk with software and assets from the
projects below. Thank you to their authors and contributors.

Original Audiobook Studio code uses [AGPL-3.0-or-later](LICENSING.md). Each third-party
component retains its own terms; this page does not relicense it. The
[legal directory](Legal/README.md) holds licence copies and source information.

## Bundled application code and assets

| Component | Authors / source | Licence and notices |
|---|---|---|
| Qwen3-TTS inference code | [Alibaba Qwen team](https://github.com/QwenLM/Qwen3-TTS), Hugging Face contributors; supplied through [TTS Audio Suite](https://github.com/diodiogod/TTS-Audio-Suite) | [Apache-2.0](Legal/licenses/upstream/qwen3-tts/LICENSE); preserve per-file notices. Intermediary changes are documented in [source information](Legal/SOURCES.md). |
| Breeze inference code | [BreezeBlue](https://github.com/breezeblue-ai/breeze-tts), with credited Sesame and Hugging Face code | [Apache-2.0](Legal/licenses/upstream/breeze-code/LICENSE). This is the code licence, not the model/output licence. |
| CAMPPlus / 3D-Speaker code | [3D-Speaker contributors](https://github.com/modelscope/3D-Speaker), copyright 2023 in bundled headers | [Apache-2.0](Legal/licenses/Apache-2.0.txt); headers retained in Breeze and Seed-VC copies. |
| Seed-VC | [Plachta and contributors](https://github.com/Plachtaa/seed-vc) | [GPL-3.0](Legal/licenses/upstream/seed-vc/LICENSE); nested components retain their notices. The local rmvpe.py change is marked in the file. |
| llama.cpp / GGML | [Georgi Gerganov and contributors](https://github.com/ggml-org/llama.cpp) | [MIT](Legal/licenses/upstream/llama-cpp/LICENSE), [authors](Legal/licenses/upstream/llama-cpp/AUTHORS). |
| Inter fonts | [The Inter Project Authors](https://github.com/rsms/inter) | [SIL OFL 1.1 and copyright](Legal/licenses/Inter-OFL.txt). |
| JetBrains Mono fonts | [The JetBrains Mono Project Authors](https://github.com/JetBrains/JetBrainsMono) | [SIL OFL 1.1 and copyright](Legal/licenses/JetBrainsMono-OFL.txt). |

## Nested code credits

- [TTS Audio Suite](https://github.com/diodiogod/TTS-Audio-Suite): [MIT licence and copyright](Legal/licenses/upstream/tts-audio-suite/LICENSE). Fifteen of sixteen compared Qwen Python files, including the extra decoder, match revision `49538a481c1d69b642ef87846e3894b82d0686cb`; this is a comparison baseline, not a recovered copying date.
- [EnCodec](https://github.com/facebookresearch/encodec): Meta Platforms and affiliates, [MIT](Legal/licenses/upstream/encodec/LICENSE). Phil Wang's vector-quantization MIT notice also remains in the copied source.
- [BigVGAN](https://github.com/NVIDIA/BigVGAN): NVIDIA Corporation, [MIT](Legal/licenses/upstream/bigvgan/LICENSE), with its [included component notices](Legal/licenses/upstream/bigvgan/incl_licenses/). These credit HiFi-GAN, anti-aliasing and other incorporated work; per-file notices are retained.

## Packaged dependencies

Studio uses [EbookLib](https://github.com/aerkalov/ebooklib)
([AGPL](Legal/licenses/AGPL-3.0.txt), [authors](Legal/licenses/EbookLib-AUTHORS.txt)),
[Parselmouth / Praat](https://github.com/YannickJadoul/Parselmouth) (GPL),
[lightnovel-crawler](https://github.com/dipu-bd/lightnovel-crawler), and other Python
packages. System tools include FFmpeg, Calibre, Pandoc, Poppler and Firefox.
Model servers include PyTorch, Transformers and their dependencies, with NVIDIA
or AMD libraries depending on the selected image. Those libraries are not all
licensed under the application's AGPL.

Each release image provides `/app/Legal/README.md`, component attribution,
licence copies and an index of package-supplied notices. Existing notices remain
in their installed locations, such as `/usr/share/doc`, Python package directories,
Conda package directories and ROCm's documentation tree. The generated inventory
describes that image; the development lockfiles alone do not describe everything
distributed in it.

The desktop uses [Electron](https://github.com/electron/electron) and Chromium.
Their supplied `LICENSE.electron.txt` and `LICENSES.chromium.html` remain beside
the desktop runtime. The desktop's legal directory includes its original-code
licence and attribution. Build tools that contribute no material to the output
are not listed as bundled dependencies merely because we use them to build.

## Optional models and reference audio

Model weights are downloaded separately. Their authors, pinned revisions and
declared terms are recorded in `servers/models.lock.json` and explained in
[model terms](Legal/MODEL_TERMS.md). Model terms can differ from the inference
code's licence. In particular, Breeze has separate non-commercial terms; selecting
it does not make those terms part of the application's AGPL.

The Breeze reference WAVs in `lib/breeze_sex_reference/` are Breeze TTS 2 output.
They are not covered by the original-code grant; their terms are in
[that folder's README](lib/breeze_sex_reference/README.md).

## Source and scope

See [source information](Legal/SOURCES.md) for upstream revisions and the source
provided with a release. Per-file copyright and licence notices remain authoritative.
This page is a maintained attribution index, not a declaration that unfinished
provenance, native-library, model or GPU redistribution questions have been resolved.
