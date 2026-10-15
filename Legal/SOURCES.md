# Sources and modifications

Original application: https://github.com/KonkTheBonk/Audiobook-Studio

Release licence bundles include an archive of the tracked application source,
with the exact commit recorded in SOURCE_CODE.md. Recipients get that exact
source with the release, without depending on the GitHub repository. Local configuration,
book data, credentials, Git history and separately downloaded models are not
included. The archive is not a source distribution for all third-party binaries.

| Component | Recorded upstream source |
|---|---|
| Breeze code | https://github.com/breezeblue-ai/breeze-tts/tree/e2c5ac2f54fe15daa94237a7dbf31e446660a4c9 |
| Seed-VC | https://github.com/Plachtaa/seed-vc/tree/51383efd921027683c89e5348211d93ff12ac2a8 — comparison baseline; the original copy commit was not recorded. The documented rmvpe.py MIOpen bypass is the only difference in the 64 compared files. |
| Qwen | https://github.com/QwenLM/Qwen3-TTS/tree/022e286b98fbec7e1e916cb940cdf532cd9f488e — comparison baseline, not proof of the historical copy. The copy arrived through TTS Audio Suite and contains differences and an extra optimized decoder. Do not describe it as unmodified upstream. |
| llama.cpp | https://github.com/ggml-org/llama.cpp/tree/972d2313bc0bf0a45f634f77d95c9fb03aeab12c — build b11028. |

Existing per-file authorship and modification notices are retained. Extra licence
texts collected from current upstream revisions do not, on their own, establish
the revision of an older vendored file. Detailed copy comparisons are preserved
in the maintainer's private audit; the relevant public licence provenance is in
[LICENSE_SOURCES.md](LICENSE_SOURCES.md).

## Dependencies in each image

`/app/Legal/INSTALLED_NOTICES.md` points to notices retained in that image.
`/app/Legal/INSTALLED_PACKAGES.json` records package versions and metadata.
`/app/Legal/SOURCE_CODE.md` identifies the application archive and upstream sources.
These are useful records, not a claim that an upstream homepage supplies complete
Corresponding Source for every binary. Exact third-party source archives, patches,
build material, usable delivery methods, native-library attribution and GPU
redistribution/compatibility checks remain part of the public-release work.

The current licence-packaging update does not assert completion of those checks.


Additional Qwen comparison (12 October 2026): fifteen of sixteen local Python files
match TTS Audio Suite revision 49538a481c1d69b642ef87846e3894b82d0686cb, including
optimized_decoder.py. whisper_encoder.py differs. See QWEN_PROVENANCE.json;
the MIT licence supplied by that intermediary is included without replacing the
Qwen Apache or nested EnCodec/Phil Wang notices. ADDITIONAL_PROVENANCE.json records
the exact URLs and hashes for these and the additional BigVGAN/EnCodec texts.
