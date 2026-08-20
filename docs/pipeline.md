# The pipeline

Every stage is resumable. Work is keyed by **content hash**, not by position or by a stored "done" flag, so re-running a stage skips what hasn't changed and redoes what has — including when the change came from something upstream.

Everything lands in one directory tree under the configured vault:

```
<vault>/<book>/
  Characters.md                    rolling index (stage 2, Phase A)
  Characters/<Name>.md             one consolidated page per character (Phase B)
  characters.json                  the machine-readable cast
  Chapter <label>/<Name>.md        per-chapter observations, before consolidation
  script/Chapter <label>.json      the script: speaker + text + emotion per line
  narration/Chapter <label>.wav    finished chapter audio
  narration/Chapter <label>.manifest.json
```

`<label>` identifies an extraction unit — one chapter, several merged short ones (`1.02-2.01`), or a slice of an oversized one (`13.01`). In a multi-book project it carries a volume prefix: `B1 1.01`, `B2 3.02-4.01`.

## 1. Import

The file is converted to plain text. Epub uses its native table of contents when it has one; everything else goes through a regex heading detector, falling back to fixed-size sections when a book has no chapter headings at all.

Then a **text check** scans for things a TTS model would read out loud: web addresses, email addresses, leftover HTML tags and entities, non-breaking spaces, invisible characters, words hyphenated across a line break, page numbers stranded on their own line, and repeating page headers/footers from a watermarked PDF. It reports; it never edits without an explicit tick, because "remove every URL" is right for a scanned footer and wrong for a book that quotes one in dialogue.

Cleanup is only offered **before** anything has been derived from the text — once characters or audio exist, editing would shift every offset they were built against.

## 2. Text processing

**Phase A** reads each unit and extracts the characters in it, writing one note per character per chapter. A rolling index of everyone found so far is fed into each call, so later chapters recognise earlier characters instead of inventing duplicates.

**Phase B1** takes every note at once and clusters aliases — "the captain", "Torin", "Torin 'Ek Thun" becoming one person. This is a single LLM call over the whole book, which is why it needs the big-context model role.

**Phase B2** consolidates each cluster into one profile: name, aliases, age, sex, a voice description, and which chapters they appear in.

**Scene chunking** then converts prose into a script — a JSON array of lines, each with a speaker, the text as the author wrote it, an overall emotion, and per-sentence emotion tags. Chunks are processed in order with a rolling tail of context so dialogue attribution survives across boundaries.

**Cast tiering** splits the result: characters with enough spoken lines *and* enough chapter spread get their own generated voice; everyone else is routed to a shared pool of archetype voices matched on age and sex. A one-line walk-on doesn't need its own actor, and giving it one costs a voice slot that a real character needs.

## 3. Voice

Each main-cast profile is enriched into TTS voice-design parameters — age bucket, pitch, vocal characteristics, and occasionally an articulation quirk — then rendered into a **neutral anchor** clip. Each character gets a permanent seed, recorded project-wide so no two characters are ever handed the same one.

A pairwise speaker-embedding check flags characters who came out sounding alike. That matters more than it sounds: a cast tends to contain many middle-aged men, and demographic buckets alone do not separate them.

## 4. Emotion packs

Rather than generating every emotion for every character, one shared **performance pool** is recorded per sex, and seed-vc transfers each character's timbre onto it. One actor's delivery becomes every character's delivery, in their own voice.

The setting that decides whether this works is pitch conditioning: without it, emotional pitch range collapses and the ordering can even invert, so furious comes out lower-pitched than neutral.

## 5. Recording booth

Script lines are merged into chunks, each chunk resolved to a speaker, a voice and an emotion, then synthesized in batches grouped by voice.

Points worth knowing:

- **Reuse is content-keyed.** A chunk's identity is a hash of its text, voice, seed and temperature. Edit one line and only the chunks containing it regenerate — even though the edit shifted every chunk boundary after it.
- **Runaway detection.** Autoregressive TTS occasionally loops. Each clip's duration is checked against what its text implies; over-long clips are retried, then regenerated after a model reload, then split.
- **Batching is cross-chapter** when work is sparse. Rendering three scattered chunks in each of twelve chapters as twelve batches of three is far slower than one pooled pass, because per-call overhead dominates at small batch sizes.

Chapter audio is loudness-normalized (RMS with a peak ceiling, ACX-style targets) and concatenated.

## 6. Mastering & export

Normalization is done. Silence trimming, pause calibration, cross-chapter assembly and the export format are open.

---

## Rewrite passes

Between chunking and narration, plain-English instructions can be applied to the script text — "normalize dialect spellings for audiobook narration", "replace abbreviations like m'lord with the spoken form".

- All enabled prompts are concatenated into **one** pass, not chained, so toggling one off doesn't invalidate the others.
- A **pre-flight check** asks the model whether it will comply with each instruction before running, so a refusal surfaces as "prompt 3 was declined" rather than as silently unchanged text.
- Results arrive as a reviewable diff. Accepting stores a patch alongside the pristine script rather than overwriting it, and narration reads the flattened result.
- Only the chunks whose text actually changed are re-narrated.

The original `script/Chapter <label>.json` is never modified.
