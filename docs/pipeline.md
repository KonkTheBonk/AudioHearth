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
  pacing.json                      per-book trim/gap settings (stage 6)
  export/<Title>.m4b               the deliverable
  export/cover-v1.jpeg             cover art imported from the ebook
```

`<label>` identifies an extraction unit — one chapter, several merged short ones (`1.02-2.01`), or a slice of an oversized one (`13.01`). In a multi-book project it carries a volume prefix: `B1 1.01`, `B2 3.02-4.01`.

## 1. Import

The file is converted to plain text. Epub uses its native table of contents when it has one; everything else goes through a regex heading detector, falling back to fixed-size sections when a book has no chapter headings at all.

Then a **text check** scans for things a TTS model would read out loud: web addresses, email addresses, leftover HTML tags and entities, non-breaking spaces, invisible characters, words hyphenated across a line break, page numbers stranded on their own line, repeating page headers/footers from a watermarked PDF, and front matter — a table of contents read aloud as a list of chapter names is one of the more jarring things an audiobook can open with. It reports; it never edits without an explicit tick, because "remove every URL" is right for a scanned footer and wrong for a book that quotes one in dialogue.

Cleanup is only offered **before** anything has been derived from the text — once characters or audio exist, editing would shift every offset they were built against.

## 2. Text processing

**Phase A** reads each unit and extracts the characters in it, writing one note per character per chapter. A rolling index of everyone found so far is fed into each call, so later chapters recognise earlier characters instead of inventing duplicates.

**Phase B1** takes every note at once and clusters aliases — "the captain", "Torin", "Torin 'Ek Thun" becoming one person. This is a single LLM call over the whole book, which is why it needs the big-context model role.

**Phase B2** consolidates each cluster into one profile: name, aliases, age, sex, a voice description, and which chapters they appear in.

**Scene chunking** then converts prose into a script — a JSON array of lines, each with a speaker, the text as the author wrote it, an overall emotion, and per-sentence emotion tags. Chunks are processed in order with a rolling tail of context so dialogue attribution survives across boundaries.

**Speaker resolution** is an optional second pass over the labels the chunker could not place. Chunking sees a narrow window — one chunk, three lines of rolling tail, and the chapter's cast — which is enough for almost every line and structurally insufficient for the rest. This pass re-asks about only the failures, giving the model the whole cast and a window of script on *both* sides of the line in question, because prose names a speaker after they speak at least as often as before.

It asks **once per line**, not once per label. Batching a label's occurrences into one question spliced unrelated scenes together, and one answer cannot describe a label covering two speakers — which happens: one placeholder was three lines of one character and three of another inside a single conversation. The window is budgeted in characters rather than lines, because a script line runs from one word to four hundred, so a fixed line count bought a wildly varying amount of evidence.

It proposes rather than writes. A wrong speaker is a silent error — the audio renders cleanly and is only wrong to the ear, hours later — so the pass defaults to a dry run and applying is a separate, deliberate step over the mapping you approved. It also declines: several candidates fitting a descriptor is not a licence to pick one, and a label left unresolved narrates through the generic-voice path, which is visible, rather than in the wrong character's voice, which is not.

**Cast tiering** splits the result: characters with enough spoken lines *and* enough chapter spread get their own generated voice; everyone else is routed to a shared pool of archetype voices matched on age and sex. A one-line walk-on doesn't need its own actor, and giving it one costs a voice slot that a real character needs.

## 3. Voice

Each main-cast profile is enriched into TTS voice-design parameters — age bucket, pitch, vocal characteristics, and occasionally an articulation quirk — then rendered into a **neutral anchor** clip. Each character gets a permanent seed, recorded project-wide so no two characters are ever handed the same one.

A finished voice can also be **imported** rather than generated. A pack — the neutral anchor and all sixteen emotion clips — is a portable object described by its own manifest, so a character can adopt one from elsewhere in the project or from another book entirely. This matters because a pack is addressed on disk by the character's name: rename a character between runs and their finished voice is stranded under the old name, with no way back short of renaming a folder by hand. Importing copies the clips, re-registers them under the new name, and carries the voice seed across so a later regeneration reproduces the same identity instead of drawing a new one.

A pairwise speaker-embedding check flags characters who came out sounding alike. That matters more than it sounds: a cast tends to contain many middle-aged men, and demographic buckets alone do not separate them.

## 4. Emotion packs

Rather than generating every emotion for every character, one shared **performance pool** is recorded per sex, and seed-vc transfers each character's timbre onto it. One actor's delivery becomes every character's delivery, in their own voice.

The setting that decides whether this works is pitch conditioning: without it, emotional pitch range collapses and the ordering can even invert, so furious comes out lower-pitched than neutral. It is opt-in in the seed-vc container (`SEEDVC_ENABLE_F0=1`) because it loads several GB of extra weights — see [setup](setup.md). The app reports whether the running container has it, since the parameters are rejected rather than ignored when it does not.

## 5. Recording booth

Script lines are merged into chunks, each chunk resolved to a speaker, a voice and an emotion, then synthesized in batches grouped by voice.

Points worth knowing:

- **Reuse is content-keyed.** A chunk's identity is a hash of its text, voice, seed and temperature. Edit one line and only the chunks containing it regenerate — even though the edit shifted every chunk boundary after it.
- **Runaway detection.** Autoregressive TTS occasionally loops. Each clip's duration is checked against what its text implies; over-long clips are retried, then regenerated after a model reload, then split.
- **Batching is cross-chapter** when work is sparse. Rendering three scattered chunks in each of twelve chapters as twelve batches of three is far slower than one pooled pass, because per-call overhead dominates at small batch sizes.

Chapter audio is loudness-normalized (RMS with a peak ceiling, ACX-style targets) and concatenated.

## 6. Mastering & export

Three things happen here, in order: pacing, assembly, packaging.

### Pacing

TTS clips arrive with whatever silence the model left at their edges, and butt-splicing them produces speech that runs together and paragraphs that don't land. So each clip is trimmed to its actual speech, then a gap is inserted whose length depends on **what the transition is**:

| transition | why it differs |
|---|---|
| same speaker, mid-paragraph | the shortest gap — continuous narration |
| speaker change | a beat, so a reply reads as a reply |
| character ↔ narrator | longer still; this is the boundary listeners lose most easily |
| paragraph or scene break | the longest — this is what makes prose structure audible |
| one character interrupting another | deliberately tiny, because the whole point is that it cuts in |
| a line trailing off | long, to let it hang |

Every value is a setting, exposed under **Step 6 → Advanced → pacing rules** and stored per book in `pacing.json`. They are defaults tuned by ear against one series, not constants — a book written in clipped, interruption-heavy dialogue wants different numbers than one written in long paragraphs.

Trimming is not free: cutting at a zero crossing still leaves an audible edge, so each clip gets a short fade ramp in and out. Crossfades between clips were considered and rejected — overlapping two different voices smears the speaker boundary, which is the one thing this stage exists to make clearer.

Measured on book 2: ~46 minutes of dead air removed, ~70 minutes of deliberate pause inserted.

Re-assembly reads clips from disk and never calls the TTS, so iterating on pacing costs ffmpeg time only.

### Chapter marks

The book's own chapter boundaries and the pipeline's extraction units are **not the same thing** — the LLM stages merge short chapters and split long ones, so a unit can be `1-3` or `13.02-14.01`. Markers follow the *book*, not the units: during chunking, a zero-length control line is recorded at each real chapter start, carrying the heading. It is never narrated. At export those control lines become the marker positions.

This is why the table of contents can be correct even when the unit boundaries around it are wrong.

### Packaging

One **.m4b per volume** — AAC in an MP4 container via the `ipod` muxer, 64 kbps mono, with chapter markers, cover art and metadata. Cover art is imported from the ebook automatically (EPUB 3 `cover-image`, then EPUB 2 `<meta name="cover">`, then the largest cover-named image), with upload as an override.

Marker positions are measured from the **actual wav durations**, not from anything recorded earlier, so a marker cannot point at a place the audio doesn't have. A drift check compares the summed marker positions against the finished file and fails the export rather than shipping a file whose navigation silently disagrees with its audio.

Export reads finished chapter wavs and nothing else, so it can never be the reason audio changes, and it does not re-normalize — chapters were normalized when assembled, and doing it again would work from already-adjusted material.

**One interop detail worth knowing**, because it cost real time: the MP4 movie timescale defaults to the audio sample rate. At 24 kHz that gives a `mvhd` timescale of 24000, which VLC handles and some players do not — one showed every chapter position divided by 24, compressing a 17-hour book into 43 minutes. The muxer is pinned to `-movie_timescale 1000`. The file is not corrupt either way; players simply disagree about it, so "it works in VLC" is not sufficient verification.

---

## Rewrite passes

Between chunking and narration, plain-English instructions can be applied to the script text — "normalize dialect spellings for audiobook narration", "replace abbreviations like m'lord with the spoken form".

- All enabled prompts are concatenated into **one** pass, not chained, so toggling one off doesn't invalidate the others.
- A **pre-flight check** asks the model whether it will comply with each instruction before running, so a refusal surfaces as "prompt 3 was declined" rather than as silently unchanged text.
- Results arrive as a reviewable diff. Accepting stores a patch alongside the pristine script rather than overwriting it, and narration reads the flattened result.
- Only the chunks whose text actually changed are re-narrated.

The original `script/Chapter <label>.json` is never modified.

---

## Quality control

Thirty-three hours of audio cannot be checked by listening to it. The failure modes that matter are the quiet ones — a chapter that silently never rendered, a chapter whose script changed after it was narrated, a line that was skipped rather than spoken — and none of them announce themselves.

**The QC pass** re-checks every chapter on demand and reports without changing anything:

| check | what it catches |
|---|---|
| not rendered | a chapter with no audio at all |
| incomplete | fewer clips than the script has chunks |
| failed chunks | chunks the TTS never produced |
| skipped lines | script lines that never reached synthesis |
| stale patch | a rewrite-pass edit whose line indices no longer match the script |
| stale accept | a chapter marked finished, then changed |
| stale clips | audio older than the script it came from |
| doubled clips | the same clip appearing twice in one assembly |

Checks are a registry, so adding one is a function plus an entry, not a change to the runner.

**Two checks run outside the QC pass**, because they concern state rather than audio and are cheap enough to run continuously:

*Cast reconciliation* compares `characters.json` against the `Characters/*.md` notes. Phase B2 writes both from the same consolidated profile, so any divergence is leftover state rather than a model failure. A cast entry with no note is an identity carried forward that the current run never re-derived; a note with no cast entry is worse, because Phase B2 looks notes up by filename and will resurrect a stale one the moment a cluster takes its name again. Names differing only by punctuation — a curly versus a straight apostrophe — are reported as one identity split in two.

*Stale-code detection* reports when the running server is older than the source on disk. Python loads a module once, so an edit that lands afterwards is invisible to the process executing it, and a long job started before the edit keeps running the old version with nothing saying so. It is content-addressed, so touching a file or checking out identical bytes stays quiet, and it warns rather than blocking or auto-reloading — restarting on every save would kill the multi-hour jobs it exists to protect.

Two related signals live in the chapter list itself: a **dirty marker** on any chapter whose script has changed since its audio was rendered, and a per-chapter **finished** toggle so a chapter you have actually listened to and accepted is visually separate from one that merely completed. The finished flag is invalidated automatically if the chapter changes afterwards — an accepted flag that survives an edit is worse than no flag.

Clip identity throughout is a **content hash**, never a position. An early version of the doubled-clip check compared clips by index and reported 90 false positives, all of them chapters where a line had been inserted; resolving by content dropped it to zero.
