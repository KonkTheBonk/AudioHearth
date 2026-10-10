# Next batch — spec (2026-10-10)

Four changes, all decided with the user, to build in the cloud while the main machine is away. Each is
self-contained; build them in the order below, one commit each. A fifth topic (the narrator) is recorded at the
end for discussion only — **do not build it**.

Baseline: `main` at release 0.4.1 (`18d77ef`). Releases (container images, the update channel) are made on the
main machine, never from the cloud: work on a branch, push it, and the user merges and releases.

---

## 0. What a cloud session needs to know about this repo

`CLAUDE.md` at the repo root has the full architecture notes. Read it first. It mentions plan files under
`local/`, which are not in the repository; this spec carries what this batch needs from them. Here is the part that
matters most for this batch.

- **Layout.** `lib/` is a flat module directory, not a package: everything imports by bare name
  (`import narration`). `web/server.py` is one large FastAPI app whose endpoints are thin; the logic is in `lib/`.
  `web/static/v2/` is the default UI: vanilla JS ES modules, no build step. `web/static/app.js` is the classic UI
  at `/v2`; keep it working, though it gets less attention. `AI Prompts/` holds every LLM prompt as a plain file
  (`llm.load_prompt`).
- **Setup.** `python -m venv .venv && .venv/bin/pip install -e .` (deps only).
- **Tests.** There is no framework. Each `tests/test_*.py` is executable and self-contained, and its `__main__`
  block scans `globals()` for `test_*` functions, so a new test function is picked up by adding it. Run one with
  `.venv/bin/python tests/test_x.py`, or all of them with
  `for t in tests/test_*.py; do .venv/bin/python "$t" || echo "FAILED $t"; done`. **The exit code is the only
  reliable signal**: the healthy summary line contains the word "failure".
- **Run tests in a clean environment**:
  `env -u AUDIOBOOK_STATE_DIR -u AUDIOBOOK_PROJECT -u AUDIOBOOK_PROJECTS_ROOT .venv/bin/python …`. A test that
  touches audio paths or server state must pin its own temp `AUDIOBOOK_PROJECT` / `AUDIOBOOK_STATE_DIR`. Copy the
  helpers in `tests/test_breeze_narration.py` (`_project()`) and `tests/test_rewrite_safety.py`.
- **No model servers in the cloud.** Stub every LLM and TTS call: `llm.chat_with_retry`, `cluster_aliases`,
  `consolidate_character`, `breeze_tts.*`, as the existing tests do. A test that needs a real server is a bug.
- **Invariants:**
  - **Unit labels are recomputed from the chapter list, never stored.**
    `character_modeling.merge_short_chapters()` groups chapters into extraction units ("Book 1 43-44"), and
    scripts, notes, patches, narration and clips are all named after those labels. Changing how labels are built
    re-labels finished books and strands their files. A new rule may only change grouping *going forward*;
    existing books must keep every label.
  - **Vault data is test material: never hand-correct it.** If the pipeline can't produce the right result unaided,
    fix the generator.
  - **Prompts stay generic.** Never add a rule tailored to one book or character; add general reasoning instead.
  - **A voice is addressed by the character's name.** The path `<book>/main_characters/<name>/neutral.wav` is also
    the registry name and is part of every narration chunk's hash. Renaming a character strands its voice and
    re-renders their lines.
- **Commits** end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. `web/data/` and `local/` must
  never be committed. Update `PIPELINE.md` (public, short) whenever a step's behaviour changes.

---

## 1. Crawl append must not reopen a finished unit

**Problem (seen live).** A web-serial book gets a new chapter. `merge_short_chapters` groups chapters until a group
reaches `MIN_EXTRACTION_WORDS` (2000), and a **trailing group still under that merges backwards** into the previous
unit. One new 1,797-word chapter therefore turned the finished unit `Book 1 43-44` into `Book 1 43-45`, and the
crawl's rename (`crawler.relabel_map` → `series_migration.apply_label_map`) moved its files to the new label. The
unit's text changed, so:
- chunking redid all three chapters (22 sequential LLM calls, ~24 min);
- extraction will redo the unit;
- narration reuse found 0 of 409 chunks;
- the accepted rewrites and vocal events **were not moved at all** (bug 1b).

The next chapter would flip the label again.

**1a. Decided behaviour.** When `/api/crawl/apply` (`web/server.py`, `crawl_apply`) appends chapters and the
book's last existing unit already has work done, the first appended chapter is marked as starting a new unit.
"Work done" means a Phase A `.done.json` or a script exists for that unit. `merge_short_chapters` then:
- closes the current group before a marked chapter;
- never merges a trailing group backwards across a mark.

New chapters form their own unit(s), possibly under 2000 words; that's accepted. Labels are still computed, since
the mark is chapter data in `<book>.chapters.json` (e.g. `"unit_start": true`). A book with no marks groups
byte-for-byte as today. `crawler.relabel_map` will normally then be empty for appends; keep it for the cases it
still covers.
- Look at how the per-volume grouping already avoids exactly this across volumes (comment block in
  `merge_short_chapters`).
- Check `crawl_refresh_chapter` and any other path that rewrites chapters.json, so it carries existing marks
  through.
- Tests: an append after a finished unit keeps the old label and gives the new chapter its own unit; an append
  where the last unit has no work still merges as before (so an initial import in batches is unchanged); a book
  with no marks yields identical labels.

**1b. Bug.** `series_migration._stage_renames` renames the notes folder, the script and `.hash`, and narration
manifests, wavs and clips. It misses every rewrite layer:
- `script/patches/accepted/`, `pending/`, `events/`;
- `script/patches/breeze/{accepted,pending}/` (see `script_enhancement.patch_dir`, `events_layer_file`);
- the labels inside `_covered.json`, and the patch files' own `"label"` field;
- item 2's new ledger, once it exists.

Grep `lib/` for every `f"Chapter {label}` path and make the rename cover each one. After a re-chunk these patches
will show as stale edits in QC, which is correct: visible, not silently orphaned. Add a test with one file in each
layer.

---

## 2. Incremental rewrite pass

**Problem.** "Apply prompts" (`/api/enhancements/run` → `script_enhancement.run_all`) reruns every chapter the
enabled prompts cover, even when nothing changed. A whole-book think-on pass costs about an hour, mostly reasoning
tokens.

**What already works.** `accept()` is per chapter: it retracts or replaces only the chapters a run actually
finished (`_covered.json`, issue #71) and leaves every other accepted chapter alone. An incremental run fits that.

**Decided behaviour.**
- **A per-chapter ledger of what was applied, per scope** (`both` / `breeze`). Suggested file:
  `script/patches/<scope dir>/_applied.json`, `{label: {"instruction_sha", "source_sha", "at"}}`.
  - `instruction_sha` is the hash of `build_instruction(prompts_for_chapter(...))` for that chapter, so a span
    change counts.
  - `source_sha` is the hash of the lines the run reads: the script, or for `breeze` the flattened accepted
    `both` layer.
  - Written for each chapter a run finishes, including chapters with no changes (they have no patch file).
  - Pending entries move to the accepted ledger on `accept()`, are dropped on `reject()`, and are cleared by
    `discard_all()`.
- **Apply prompts skips** a covered chapter whose accepted ledger entry matches both hashes. It runs everything
  else: chapters never rewritten, chapters whose script changed (re-chunked, relabelled, or with stale edits), and
  chapters whose prompt text or span changed.
- **A "Re-run every chapter" option** (request flag, e.g. `all: true`) restores today's behaviour.
- **The confirm dialog shows the count up front**, e.g. "3 of 32 chapters need this pass (29 already applied)".
  Expose the count in `/api/enhancements` status per scope.
- **Existing books have no ledger yet,** so their first run after the update is a full one. That's accepted; don't
  try to infer a ledger from old patches.
- Keep the single-queue run (`run_all`'s one pool for the whole book) and its cancel and refusal semantics
  (`tests/test_rewrite_safety.py`).

**Tests:**
- a second run with nothing changed submits no batch;
- editing one prompt's text reruns exactly the chapters it covers;
- a changed script reruns that chapter only;
- `all: true` reruns everything;
- reject and discard don't leave a ledger that would skip unapplied work;
- the breeze-scope ledger moves with the both layer.

---

## 3. Job progress bar measures the remaining work

**Problem.** For a resumable stage the bar counts finished units and starts at the units already done, so a single
new chapter shows 90–97% at once. The bar then sits there for the whole chapter and jumps to 100%. Users read that
as a freeze. Chunking is sequential inside a unit (each chunk gets the previous chunk's tail), so one long unit can
take many minutes.

**Where.**
- `web/static/v2/js/jobs.js`, the `source.onmessage` handler. Events with `unit` feed only the detail line; events
  with `current`/`total` set the bar.
- Server side, e.g. `scene_chunking`'s start event: `"current": skipped, "total": len(units)`; per-chunk events
  carry `unit`, `current`, `total`.

**Decided behaviour.**
- The bar measures only the work this run does:
  `(units finished this run + the summed fraction of units in flight) / (units to do this run)`.
  The in-flight fraction comes from each unit's `current/total` events.
- Already-done units are said once in the detail line ("31 already done").
- Have the server state the baseline explicitly (e.g. `"skipped": N` on the start event) rather than the UI
  guessing. Apply to every stage that resumes: Phase A, chunking, the rewrite pass, narration.
- Several units can be in flight at once. Track fractions per `unit` label and drop a unit's entry when it finishes.
- Mirror the change in the classic UI's `runJob` if it's cheap; otherwise leave the classic UI as is.

---

## 4. Freeze accepted characters

**Problem (seen live, twice).** Phase B recomputes the cast from the extraction notes on every run:
- B1 (`cluster_aliases`) clusters every note with no knowledge of the existing cast and is told to pick "the most
  complete name";
- B2 (`consolidate_character`) rewrites any cluster whose notes changed.

The existing cast survives only through after-the-fact guards: `stabilize_canonical_names`, plus the name-keyed
carry-forward in `run_phase_b` (`_merged`). Both failed:
- **Brightblade:** "Jack Sanguis" became "Jax Sanguis" (the reason the guard exists).
- **Reluctantly Isekai'd (2026-10-10):** a duplicate entry "Yula Frostweaver" (supporting, aliases include "Yula")
  existed beside the voiced "Yula" (Breeze seed 1003). Re-clustering put all of Yula's notes in one cluster named
  "Yula Frostweaver". The guard kept that name because it was itself established, and never asked which name owned
  the voice. "Yula" was dropped, her seed and design weren't carried (the carry-forward is keyed by name), and her
  voice folder was orphaned.

Also, `stabilize_canonical_names.has_assets` checks only the Qwen fields (`voice_seed`, `voice_mode`). A Breeze
voice keeps its seed in `breeze.seed` and its clip in the Breeze voices tree.

**Decided rules** (user, 2026-10-10):
1. **Every character already in `characters.json` is frozen.** No opt-in and no migration: existing books are
   covered as they are.
2. **On a frozen character, re-extraction may:**
   - **Name:** never change it. A newly found name (e.g. a surname revealed later) is added as an alias.
   - **Aliases, `chapters_present`, description and arc:** grow them.
   - **Sex and age:** only *propose* a change; never apply it. Applying is what re-casts a voice today
     (`breeze_casting.needs_cast` compares `profile.cast_from`), so it must be the user's decision.
   - **Voice, Breeze design and seed, voice mode, archetype, enrichment fields:** never touch them. Only the
     user's explicit Regenerate or Cast changes these.
   - **Dropping:** never drop a frozen character, even if no notes match it this run.
3. **Assign first, cluster the rest.**
   - A note whose character label or alias matches **exactly one** frozen character's name or alias, compared with
     `validation.normalized_name`, goes straight to that character with no LLM call.
   - Only leftover notes go to B1. A leftover cluster that looks like an existing character becomes a **link
     proposal**; it is never joined silently.
   - B1 never moves a frozen character's notes.
4. **Duplicates are proposed, never merged automatically.**
   - When one label matches two frozen characters (the Yula case: a name on one, an alias on the other), or the LLM
     flags two existing characters as one person, record a "possible duplicate" proposal.
   - The Cast tab's **Merge** keeps the **voiced** character by default, with the user able to choose. It carries
     seed, design and voice, and the other name becomes an alias.
   - `fold_into` (leftover page into a character), and a merge whose kept character has no voice, **adopt the
     absorbed character's voice**: its `breeze` seed and design, and its voice folder (see
     `voice_packs.import_pack`).
   - The UI must say when adopting a voice under a new name re-renders that character's lines, because the voice
     name is part of every chunk's hash.
5. **Escape hatches:**
   - a per-character **Re-derive from text** that unfreezes it for the next extraction only, then clears itself;
   - the existing **Start fresh** (`run_phase_b(force=True)`).

**Where.** `lib/character_modeling.py`:
- `run_phase_b`, ~line 1984: reads `existing_characters` up front, then does B1 checkpoint and reuse, then
  `stabilize_canonical_names`, then the B2 `process()` per cluster with reuse by `member_notes_hash`, then
  `_merged` carry-forward, then a dropped-names warning.
- `stabilize_canonical_names`, `_load_clusters_checkpoint` and `_save_clusters_checkpoint`.
- `fold_into`, `orphan_pages`.

`web/server.py`: the character merge endpoint (search `merge_characters`) and `/api/characters/fold-page`. The UI's
Cast tab is in `web/static/v2/js/pages/text.js`.

**Implementation notes (suggestions, not decisions):**
- **The B1 checkpoint:**
  - Today it is keyed by the whole note-set hash. With assign-first, store each note's assignment, plus the LLM
    clusters for leftovers only, so a run with only new notes re-clusters only the new leftovers.
  - Keep `_hash_notes`'s rule: never add a note field to the hash unconditionally, or every finished book
    re-clusters.
- **B2 for a frozen character:**
  - Consolidation may refresh descriptive fields from its notes. Pin `name`.
  - Where sex or age differ from the frozen values, keep the frozen values and write a proposal.
  - A proposal needs its own storage, e.g. `LLM_Data/cast_proposals.json`, with entries like
    `{"kind": "identity"|"duplicate"|"link", …, "status": "open"|"applied"|"dismissed"}`. The Cast tab lists open
    ones with Apply and Dismiss.
- **`stabilize_canonical_names`** can stay for leftover clusters. Make `has_assets` see Breeze too: `breeze.seed`,
  or a voice clip on disk.
- **New characters behave as today.**

**Tests** (stub `cluster_aliases` and `consolidate_character`):
- **The Yula reproduction:**
  - existing: `Yula` (voiced, `breeze.seed` 1003) and `Yula Frostweaver` (supporting, aliases ["Yula"]);
  - notes labelled "Yula" and "Yula Frostweaver";
  - after Phase B: both entries exist, Yula keeps seed, design and voice, and one open duplicate proposal is
    recorded;
  - a merge that keeps Yula carries everything; a merge that keeps Frostweaver adopts Yula's voice.
- **Jack/Jax:** a frozen "Jack Sanguis" and new notes calling him "Jax Sanguis" with alias "Jack". He stays "Jack
  Sanguis" and gains the alias "Jax Sanguis".
- **Age proposal:** a frozen character whose new notes say a different age keeps its age, gets a proposal, and
  `needs_cast` stays False until the proposal is applied.
- **No notes this run:** a frozen character with no matching notes is kept untouched.
- **Re-derive from text:** unfreezes for exactly one run.

---

## 5. For discussion only — the narrator (do not build)

**Finding.** Measured on one book, the narrator's clips have about 0.5 semitones less pitch movement than
characters' clips, at every clip length (so chunk length is not the cause). There are two causes, both of which
treat the narrator differently from characters:
1. `character_modeling.default_narrator_profile()` hard-codes `"A neutral, calm, resonant narrating voice."`. The
   Narrator is the only character not derived from the text. Breeze casting turns it into "…Stoic narrator", and
   Breeze clones that flat manner into every narrator line.
2. Rule 7 of `AI Prompts/prompt_to_run_on_chunk` says "NARRATOR defaults to 'neutral' throughout". Directions must
   agree with the emotion tags, so 47% of narrator directions say steady, plain, neutral, flat or matter-of-fact
   (23% for characters).

**What the user found.** Redesigning the anchor by hand to an expressive persona made chapter 1 "drastically
better". The book is first-person, so the narration is the protagonist's inner monologue. The user is fine with the
protagonist having a separate narration voice and speaking voice.

**Open questions (user to decide):**
- Who determines point of view and tone: an LLM read of a narration sample, a setting on Import, or both?
- For first person: a separate inner-voice anchor, or the speaking voice with different directions?
- A book whose point of view changes: one narrator, or one per point-of-view character?
- How much should come from the anchor versus from per-line directions?
- Should LitRPG system notifications get their own "system" voice?

---

## Not decided — don't build without asking

- A rewrite safety rule rejecting an edit that adds a bracketed or parenthesized span the line didn't have.
- Applying the echoed-speaker-name check at `flatten` time too, so already-accepted bad lines are cleaned.
