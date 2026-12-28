# How the pipeline works

This explains what each step does, what it leaves on disk, and the few rules that everything else depends on. Setup and requirements are in the [README](README.md). The code comments carry the measurements behind individual decisions.

## The shape of it

A book goes through six steps:

1. its text becomes a chapter list;
2. the chapters become a cast and a script;
3. the cast becomes voices;
4. on the Qwen backend only, the voices become emotion packs;
5. the script becomes chapter audio;
6. the chapter audio becomes an audiobook.

Every step can be run, stopped and run again. A run picks up whatever is missing or out of date, and leaves the rest alone.

```
book file / serial URL
   │  1 Import          text + chapter list (+ chapters you chose to skip)
   ▼
units of ~2,000–10,000 words
   │  2 Text processing per-chapter character notes → one cast → one script per unit
   ▼
cast + scripts
   │  3 Voice           one designed voice per main character, archetype voices for the rest
   │  4 Emotion packs   Qwen only: 15 emotional registers per main character
   ▼
voices
   │  5 Recording booth every script line rendered, one wav per unit
   ▼
chapter audio
   │  6 Export          pacing, chapter marks, .m4b or one file per chapter
```

## Ground rules

These rules apply across every step. Most of the behaviour that looks odd from the outside follows from one of them.

**State is files, and work is keyed by content.**
- There is no database. Each step writes files into the project folder and checks its own files to decide what is left to do.
- Those checks compare **hashes of content**, never positions or "done" flags. Examples:
  - a unit's extraction is valid while its source text hashes the same;
  - a narrated clip is reused while its text, voice, seed and delivery hash the same.
- So an edit redoes exactly what it touched. That holds even when it shifts everything after it, and even when the change came from an earlier step.

**Units, and labels that are computed, never stored.**
- The LLM steps don't work on the book's chapters directly. They work on **units**:
  - short chapters are merged until a unit reaches ~2,000 words;
  - chapters over ~10,000 words are split at paragraph breaks.
- A unit's label is built from the chapters it spans: `7`, `1-3`, `13.02` for a piece of chapter 13, and `Book 2 4-5` in a series. Notes folders, scripts, narration manifests and chapter wavs are all named after it.
- Labels are recomputed from the chapter list every time. Anything that changes how chapters group therefore renames units, and leaves behind every file named after the old labels.
- So the code that groups chapters is deliberately stable:
  - a series groups each book on its own;
  - appending chapters never reopens a unit that already has work: new chapters start a unit of their own, even one under ~2,000 words. Only a tail with no work yet still grows;
  - skipping chapters only re-cuts the units that contain a skipped chapter.

**Every model answer is checked for meaning, not just shape.** Each LLM step validates its output against what the answer has to mean: a speaker who exists in the chapter, a direction that describes delivery rather than identity, a voice description that names one fixed sound. A failed answer is retried; one that keeps failing is reported. Where a wrong answer would be silent, the step declines rather than guesses:
- a wrong speaker renders cleanly and is only wrong to the ear;
- a wrong voice match is the same;
- so these steps leave a line unresolved rather than risk it.

**Reports before edits.** Steps that could change what you made are proposals until you accept them:
- the text check;
- speaker resolution;
- rewrite passes;
- the noise check.

Generated data is never corrected by hand. If a step produced something wrong, the step gets fixed and re-run.

## A project on disk

One project is one folder, holding one book. Text work is shared, and each audio backend has its own tree:

```
<project>/
  <project>.absp                    the manifest: settings, backend choice, seeds in use
  Data/
    Source_Data/                    <book>.txt, <book>.chapters.json, _uploads/, covers/
    LLM_Data/
      Chapter <label>/<Name>.md     Phase A: one note per character per unit
      Characters/<Name>.md          Phase B: one page per character
      characters.json               the cast, as data
      script/Chapter <label>.json   the script; patches/ holds accepted rewrites
      pacing.json
    TTS_Data/
      Qwen/     Voices/  Clips/  Narration/
      Breeze2/  Voices/  Clips/  Narration/
    Output/Qwen/, Output/Breeze2/   finished exports
    Logs/
```

The model servers see the active backend's `Voices/` and `Clips/`. A clip's path under `Voices/` is its name on the server, so **a voice is registered by existing on disk**. Switching projects remounts those folders, which is why it waits for any running job to finish. A project made before this layout moves into it, by rename, the next time it is loaded; nothing re-renders.

## 1. Import

- **Sources.**
  - A file: epub, mobi, pdf, rtf or txt. Epub uses its own table of contents; everything else goes through a heading detector, which falls back to even sections for a book without headings.
  - A web address, through lightnovel-crawler. The site already knows its chapter boundaries, so no detection runs.
- **Text check.** It flags what a narrator shouldn't read aloud: web addresses, markup, page numbers, PDF watermarks, a table of contents. Nothing is removed until you tick it, and cleanup is only offered before anything has been built on the text, since a later edit would shift every offset.
- **Skipping chapters.**
  - Untick chapters you have already read and no later step sees them.
  - Units are grouped over the full chapter list first, and the skipped chapters are taken out afterwards. So skipping never renames a unit that contains no skipped chapter.
  - Work done on a unit before it was hidden stays on disk and returns when the chapter is ticked again.
- **Series and serials.**
  - A series adds each book to the same project. Units never span two books.
  - A serial's "Check for updates" appends new chapters, and refreshes chapters the author edited one at a time. Earlier offsets never move, so finished work stays valid. When a unit is relabelled anyway (an edited chapter crosses the minimum), every file named after it moves with it, accepted rewrites and vocal events included.
- **The audio backend** (Qwen or Breeze) is chosen here and decides which tree steps 3–6 work in.

## 2. Text processing

**Phase A: who is in each unit.**
- Each unit is read on its own and yields one note per character: name and aliases, sex, age, accent and how they speak.
- A running index of everyone found so far goes into each call, so later units recognise earlier characters. In a series it holds the characters of the unit's own book and the books beside it, plus the main cast from any book, so it stops growing with every book added.
- Units run in parallel across every LLM worker; a unit whose answer fails is retried rather than stalling the rest.

**The established cast is frozen.** Every character already in the cast keeps its name, voice, sex and age through any re-extraction.
- Its notes are assigned to it first, without the model: notes its page already lists, and notes whose name or alias is unambiguously its own.
- A run only grows a frozen character: new names become aliases, and chapters and description are added. It is never renamed, merged or dropped.
- What a run would have changed beyond that is a **proposal** on the Cast tab: a sex or age that would cast differently -- another age group, not the same age reworded (applying it re-casts the voice), two characters that look like one person, or a new character that looks like an existing one. Apply, Merge or Dismiss; a dismissed proposal stays dismissed, however a later run words it. An age/sex disagreement you settled in the review stays settled when chapters are added.
- "Re-derive from text" unfreezes one character's age, sex and description for the next extraction only.

**Phase B1: one person, many names.**
- A single call over the notes left over (every note, on a first run) clusters aliases: "the captain", "Torin" and "Torin 'Ek Thun" become one character.
- It is the one step that needs the whole book in one context.

**Phase B2: one profile per character.** Each cluster's notes are reconciled into one profile: sex, age, accent only where the text gives evidence, a voice description, and the chapters the character appears in.

**The Narrator, treated as a character (optional, off by default).** Off, the Narrator is a fixed, neutral profile and its lines lean neutral. On ("Treat as a character" on the Narrator card), the extraction job ends with a narrator step, which "Analyse now" also runs on its own:
- Each unit's narration (dialogue removed, sampled) is read for its point of view, who "I" is, whether it is told looking back or as it happens, and its tone. First versus third person is checked against the first-person pronouns outside the quotes.
- Code decides the book's mode from those readings; one call writes the teller's sex and age (a narrator looking back tells it at their later age) and a voice description. There is one narrator voice per book; a book with several POV characters carries them in the directions.
- An unvoiced Narrator takes it and is cast again by Enrich. A voiced one gets a proposal: applying it drops the design, so Enrich re-casts it and the voice is regenerated on the Voices step.
- Chunking adds the unit's narration to every chunk's context. Chapters chunked before get it only through **Redo narrator directions**, which rewrites the direction of NARRATOR lines and nothing else, so only those lines re-render.

**Merging characters by hand.** The merged-away names become aliases of the result, and their clusters and pages are folded into it (pages set aside, not deleted), so the next extraction keeps them one person. The voiced character is kept by default; a kept character with no voice takes a merged-away one's (seed, Breeze design and clips), which re-renders its lines.

**Scene chunking: prose into a script.**
- Each unit becomes a JSON list of lines. Each line carries the speaker, the text exactly as written, an overall emotion, per-sentence emotion tags, and a short **direction** describing delivery ("clipped and tense, softening at the end").
- Chunks run in order with a three-line tail of the previous chunk, so a conversation keeps its speakers across a boundary.
- A zero-length control line marks each real chapter start inside a unit. It is never narrated; export uses it for chapter marks.

**Who is speaking.**
- Script labels are matched to the cast in tiers: exact name, whole-word containment, then fuzzy.
- Anything looser than exact must name someone known to be present in that chapter.
- **Speaker resolution** is a second pass over the lines still unplaced:
  - one call per line, with the full cast and ~2,400 characters of script on each side;
  - it is a dry run by default, and applying it is a separate step;
  - a line it can't place is left for you rather than guessed: the wrong character's voice is hard to spot. Until someone gets it, or it is given a stand-in voice, it is skipped in the audio.
  - A name you merge into a character, or give to one here, stays with that character even if another one is also called that.
- A label that is a pronoun or a bare title ("SHE", "SIR") never gets a fallback voice of its own -- it stands for a different person line by line -- so only this per-line pass can place its lines. A first-person "I" is read by the Narrator.

**Changing the script without changing the book.**
- **Rewrite passes** are plain-English instructions ("say m'lord as my lord") applied as a diff you review. Prompts written for another project can be imported one by one (the instruction only, for the whole book; their edits stay with that book).
- Accepted edits are stored as patches beside the untouched script, and only the lines they change are re-narrated.
- A pass can be scoped to Breeze only.
- Apply prompts redoes only the chapters that changed since the pass was accepted: a new script, a different prompt text or range, or, for Breeze, a new accepted shared layer. The confirm dialog says how many. "Re-run every chapter" redoes them all.
- The whole book's 40-line batches go through one queue across every LLM card; a chapter's patch is written when its last batch returns. The instructions apply to each line's words only: a speaker name the model echoes into a line, or a JSON quote it drops, is undone in code.
- A batch that gets no usable answer doesn't hold the run up: it is set aside and tried once more, with thinking on, after every other batch. Only if that fails too is its chapter left as it was (a chapter is never half-applied), and the summary says why.
- An edit that drops words, answers for the wrong line, or adds brackets the line didn't have is refused, and the line keeps its text. Qwen would read added brackets aloud. The Breeze-only scope may add the known vocal events, nothing else in brackets.
- **Vocal events** are a Breeze-only pass, run after the rewrites (the sounds are placed on the rewritten text). It writes short performable sounds, "(laughing)" or "(sighs)", onto the line they belong to. Each chapter opens as a diff of the script against what Breeze reads, every layer applied. **Remove all vocal events** takes every one out again, those the text names included; the rewrites stay.
  - Sounds the narration names ("he said, laughing") are always added. A per-book density (Off, Few, Normal, More, Extreme) sets how many the model may guess where the text names none. Lowering it picks again from what the model already proposed; raising it past what a chapter was asked for needs a run, which keeps the events already there.
  - A rewrite accepted afterwards changes some lines: only those lines are asked about again, and every other event stays as it was. A re-chunked chapter is redone whole.
- **Extend to Breeze** fills in the Breeze-only directions for lines that have none (scripts chunked before directions existed, and narration older chunking left undirected), and casts the Breeze voices. It never touches the text, the speakers or the Qwen fields.

## 3. Voice

**Who gets a voice.**
- **Cast tiering** keeps a character in the main cast only with enough spoken text *and* enough chapters (both set per project).
- Everyone else shares a pool of 13 **archetype** voices, matched on sex and age.
- A walk-on with one line doesn't need its own voice, and giving it one wastes a slot that a real character needs.

**What the voice is designed from.**
- **Enrich** runs the prompt of the project's audio engine; each engine has its own.
  - **Qwen:** an age bucket, pitch, timbre and an optional speech quirk, assembled into Qwen's fixed-format description.
  - **Breeze casting:** a short description in the form Breeze's own voice-design benchmark uses -- sex and age first, the sound in the text's own defining words, a resting manner, a role last -- written by the model and checked against the fields it returns.
- A description names one fixed sound: "when angry, he…" is rejected, because no TTS model can act on a condition. On Breeze, emotional states (sobbing, whispering) and music words (song-like, melodic -- Breeze sings the line) are rejected too.
- **Breeze:** each casting sees the voices already cast in the character's sex and age group, and sets this one apart; an accent the text does not give is invented only then, and marked as invented.
- A Breeze design records its version. When the casting changes, older designs and the voices made from them are redone, and narration waits until no old voice is left, so a book is never voiced by two generations of designs.

**Making the clip.**
- Each character gets a **seed**, recorded in the project so no two characters draw the same one. The seed and the description together give a **neutral anchor** clip.
- On Breeze, one seed gives a different voice on each GPU, so the clip records which server made it, and regenerating goes back to that server.
- Two gates check every anchor:
  - **Sex:** on Qwen, a female voice must sit above ~150 Hz and a male adult below ~200 Hz (teenagers have their own limit). On Breeze, the voice is compared with eight shipped reference voices by speaker embedding, because fast or shouted men easily average above 200 Hz; only when that comparison is unclear does the pitch range decide. A voice that lands on the wrong side is redrawn with a new seed.
  - **Similarity:** a speaker-embedding comparison flags main characters who came out sounding alike. Demographics alone don't separate a cast full of middle-aged men.
- A finished voice can be **imported** from another project or book. Voices are stored by character name, so a renamed character would otherwise lose theirs.

## 4. Emotion packs (Qwen only)

- Qwen clones the clip it is given, so each emotion needs its own reference clip.
- Instead of recording 15 emotions per character, one shared **performance pool** is recorded per sex. seed-vc then converts it onto each character's timbre: one performance becomes every character's, each in their own voice.
- Pitch conditioning (`SEEDVC_ENABLE_F0=1` in the seed-vc container) is what preserves the emotional pitch range. Without it, "furious" can come out lower than "neutral".

Breeze doesn't need this step. It takes the delivery as a text direction when it clones the anchor, so the Breeze backend has no packs at all.

## 5. Recording booth

**What gets rendered.**
- Script lines become TTS units of up to ~250 characters, cut only between words.
  - **Qwen:** each sentence keeps its own emotion tag. Consecutive sentences with the same speaker and emotion merge, even across a line, and each unit clones that speaker's clip for its emotion.
  - **Breeze:** a line with a direction is its own unit, cloned from the speaker's anchor *with* that direction at the project's direction strength (cfg, default 4; higher sounds more emotive). A line without a direction gets a fallback one (a default narration direction for the narrator, a sentence from its emotion tag for a character), and consecutive lines with the same fallback merge into one unit. Nothing renders as a plain clone: undirected, Breeze reads flat. No cfg goes below 2.
- A unit's identity is a hash of what decides its sound: text, voice, seed and temperature, plus direction and cfg on Breeze. Re-running a chapter reuses every clip whose hash still matches.

**How it's rendered.**
- Units go out in batches to **every TTS server that is up**, one thread per GPU, each pulling the next batch.
- A server that runs out of memory restarts itself. The batch waits for the restart, then is split smaller and retried. A server that doesn't come back hands its batch to the others.
- The LLM is unloaded before any TTS step starts, since it shares the GPUs.
- Batch sizes per card are set and measured in **TTS Setup**.

**Runaways.**
- Autoregressive TTS sometimes loops or trails into noise. Each clip's length is checked against what its text can take; a clip that ran into its cap is a runaway.
- Runaways are re-rendered with new seeds. On Breeze, the last resort drops the direction and renders a plain clone.
- On Breeze, a clip that ends in a short burst of noise after the line (a thump, a skip, an invented yelp: a short piece of sound right at the cut, after a dip) is rendered again on another seed, up to two more, and kept as it was if every seed does it.
- Each recovery is written to the project's error log, so a finished render can be checked afterwards for what it worked around.

**Assembly.**
- Each clip is loudness-normalized: RMS to −20 dB, the middle of ACX's range, with a limiter holding peaks under −3 dB.
- Clips are trimmed to their speech and joined with pauses (see pacing below) into one wav per unit.
- Re-assembly reads clips from disk and never calls the TTS, so changing the pacing costs seconds per chapter.

## 6. Export

**Pacing.** Butt-splicing clips makes speech run together, so the gap after each clip depends on the transition:

| transition | gap |
|---|---|
| same speaker, mid-paragraph | shortest |
| speaker change | a beat, so a reply reads as a reply |
| character ↔ narrator | longer; listeners lose this boundary most easily |
| paragraph break | long; it makes prose structure audible |
| scene break | longest |
| an interruption | tiny, because it cuts in |
| a line trailing off | long, to let it hang |

A script line with nothing to speak in it (`***`, `* * *`, a lone `…`) is never sent to the TTS: a separator becomes a scene-break pause before the next line, anything else a paragraph pause.

Every value is a per-book setting (`pacing.json`), tuned by ear on one series. Clips get short fades at their edges. Crossfades between clips were rejected, because overlapping two voices smears the boundary pacing exists to make clear.

**Chapter marks follow the book, not the units.**
- The control lines written during chunking give each real chapter's position inside its unit's audio.
- A boundary that can't be placed falls back to the start of the file. It is never guessed, because a mark in the wrong place is worse than a missing one.

**Packaging.**
- One **.m4b per book** (AAC, 64 kbps by default), or **one file per chapter** for a serial. Both carry the same marks, cover and metadata.
- **Speed:** a narration speed (0.5–2×) is applied at export with pitch kept, and chapter marks are scaled to match.
- **Preview:** the Export step plays any finished chapter at the chosen speed before you commit to an hour-long encode.
- Export reads the finished chapter wavs and nothing else, so it can never be the reason the audio changed.
- The MP4 timescale is pinned to 1000. At the default (the 24 kHz sample rate), some players divided every chapter position by 24. "It plays in VLC" is not enough of a check.

## Checking the work

Thirty hours of audio can't be checked by listening. The failures that matter are the quiet ones, so the app looks for them.

| check | what it catches |
|---|---|
| not rendered / incomplete | a unit with no audio, or fewer clips than its script has units |
| failed chunks | units the TTS never produced |
| skipped lines / script coverage | script lines that never reached synthesis |
| stale clips | audio rendered from a script that has since changed |
| stale patch | a rewrite whose line positions no longer match the script |
| stale accept | a chapter marked finished, then changed |
| doubled clips | the same clip twice in one chapter |
| noise at clip ends (Breeze) | a burst after the line, right at the clip's cut; **Repair clip endings** renders those clips again on other seeds and rebuilds only the chapters that changed |

These make up the **QC pass**. It reports and changes nothing.

Alongside it:
- **Noise check.** Some clips carry a faint noise bed in their pauses while others are digitally silent, and the ear catches the switch between them. The check measures each clip's pauses (runs of 80 ms or more well below its speech level). **Denoise** silences the pauses of noisy clips only, ramping inside the pause so speech is untouched, and keeps the originals so it can be undone.
- **Cast reconciliation** compares `characters.json` with the character pages. Both come from one run, so a difference is leftover state.
- **Stale code.** The app warns when the running server is older than the code on disk, because a long job keeps running the version it started with.
- **Finished chapters.** A chapter you marked finished loses that mark if it changes afterwards.

## Models, GPUs and jobs

**LLM.**
- One copy of the model per GPU, each with several workers.
- Every call goes to the card with the fewest calls in flight.
- Workers and context size are set per card in **LLM Setup**. Every call is budgeted against the smallest context, and a step's token limit is a ceiling, never an estimate: most of what the model generates is reasoning.

**Audio servers.**
- Only the active backend's servers run: Qwen3-TTS and seed-vc for a Qwen project, Breeze for a Breeze project.
- Each can run on every GPU, and the 4070's Qwen server is the one that designs voices.
- Containers mount the loaded project's folders, so switching projects stops them and starts them again.

**Jobs.**
- Each long step runs as a background job with a replayable event history, so reloading the page re-attaches to it.
- One job runs per book at a time.
- Cancelling takes effect at the next unit boundary, and a half-finished unit is discarded rather than written.
