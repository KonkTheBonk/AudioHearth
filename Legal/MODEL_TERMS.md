# Model terms

Model weights are downloaded separately from the application. Their terms may
be different from the inference code's licence. The pinned models, revisions
and declared licence labels are recorded in [the model manifest](../servers/models.lock.json).
Those labels are an index; the publisher's applicable terms govern the model.

## Breeze

Breeze inference code uses Apache-2.0, but Breeze-TTS-2 model weights have a
separate agreement that restricts commercial use, including generated audio.
Read [the pinned model agreement](licenses/models/BreezeBlue--Breeze-TTS-2/LICENSE)
before choosing Breeze. This collected agreement is version 1.1, dated
1 September 2026, at revision 799624c0b4a1daa8db6d28bbd9850043c0270734.
It includes additional conditions and an indemnification clause; the short
non-commercial description does not replace the full agreement.

The reference recordings in `lib/breeze_sex_reference/` were generated with
Breeze TTS 2 and are not covered by the original-code AGPL grant. They are
Output under the agreement above, shared as illustrative samples for
non-commercial use; see [their README](../lib/breeze_sex_reference/README.md).

## Other models

Qwen, CAMPPlus, Gemma GGUF/MTP, Seed-VC, ASTRAL, HuBERT, RMVPE, BigVGAN and Whisper
must each be considered at the selected revision. Model and quantizer authorship,
applicable terms and source links are recorded in the manifests and collected
provenance. Do not treat an inference-code licence as proof of a model licence.

The software licence does not grant rights to someone else's books, recordings
or voice. Model terms and any rights in input/output content remain separate.
The licence-packaging update does not change model behaviour or represent that
all model terms and provenance questions have been resolved.
