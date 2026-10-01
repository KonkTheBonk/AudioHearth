# Configuration

## Projects

A project is **one self-contained folder**. Everything about a book lives inside it and nothing outside it is referenced:

```
<projects root>/
  <project>/
    <project>.absp        settings, used seeds, source metadata (JSON)
    <book>/               everything about one book, named after the book itself
        <book>.txt        source text, chapter/volume maps, the original epub or pdf
        Chapter …/        Phase A notes
        Characters/       consolidated cast pages
        script/           chunked scripts and accepted rewrite patches
        narration/        manifests and assembled chapter audio
        export/           the finished .m4b
    voices/               reference clips     — bind-mounted into the TTS containers at /voices
    audio/                rendered chunks     — bind-mounted into the TTS containers at /output
```

Managed from **Step 1 → Project**: *New project*, *Load project*, *Archive*, *Restore*. There is no save button — every stage writes through to disk as it goes.

**The name you give at New Project names the folder on disk, and nothing else.** Everything inside is named after the book you import, so the two need not match — a project called `SpaceCrusade` holding *The High Crusade* is fine, and a second book added later becomes a sibling folder rather than a collision.

### What the manifest records

Enough to reproduce a render, which is the point of the whole file: open a
series a year later and generate volume 4 the way volumes 1–3 were generated,
rather than with whatever the shipped defaults have become.

- **`stages`** — the model and reasoning effort each stage ran with (`verify`,
  `cook`, `enrich`, `chunk`, `resolve`, `enhance`). Written when a stage
  **runs**, not when a dropdown moves, so it describes the artifacts on disk
  rather than somebody's last click. Step 1–5's controls are restored from it
  on load. Model *names* only — endpoint addresses are machine-level
  (`endpoints.json`), and a project restored on another machine must not drag
  the old one's URLs along.
- **`cast_tiering`** — `min_chars` / `min_chapters`. These are tuned by ear
  against a live cast, and before they were stored anywhere a page reload
  silently reverted them to the shipped 3000/2 and re-tiered the book.
- **`narration.min_chunk_chars`** — the chunk floor. The one setting that
  invalidates a finished render: the chunk hash is
  `text|voice|seed|temperature`, so a different floor produces different text
  for the same lines and re-synthesizes the book.
  `AUDIOBOOK_MIN_CHUNK_CHARS` still wins, so a deliberate experiment is not
  overridden by what the project remembers.
- **`used_seeds`**, **`source`**, schema version and timestamps.

Pacing (`pacing.json`) and the rewrite prompts (`enhancement_prompts.json`)
stay as their own files at the project root. They are already inside the
project and travel with it; duplicating them into the manifest would give each
of them two homes.

`GET /api/projects/settings` returns all of it; `PATCH` edits the two that are
*chosen* rather than run — the tiering thresholds and the chunk floor.
Per-stage model and effort are deliberately not editable there: they are a
record of what ran, and letting them be typed in turns that record back into a
claim.

`.absp` is ordinary JSON; the extension exists so a file picker can filter for it and so it is never confused with the dozen other `.json` files a project carries. Discovery globs `*.absp` one level under the projects root, and the canonical name comes from **inside** the file, so renaming the folder or the manifest breaks nothing.

**Loading a project restarts the TTS containers.** `ai-tts/voices` and `ai-tts/output` are symlinks into the loaded project, and podman resolves a bind-mount source when the container is *created* — so a running container keeps the old one until it is recreated. That is why switching is refused (409) while any job is running: the restart would kill it mid-render.

- `$AUDIOBOOK_PROJECTS_ROOT` → the saved `projects_root` → `/mnt/SteamSSD` decides where *New project* offers to create.
- `$AUDIOBOOK_PROJECT` overrides the loaded project for one process — useful for a CLI script or a test that must not touch the running install's config.

### Archiving

*Archive* writes the whole project to one `.tar` with the audio stored as FLAC — about 53% of the original on real clips, measured over 5.9 GB of this pipeline's output. No format options are offered: FLAC is the only lever that matters, and gzip or xz over already-FLAC data buys another ~2% for between 2 and 31 extra minutes. Encoding runs across eight workers, which is the difference between roughly 34 minutes and 5 for a finished book.

*Restore* unpacks and decodes back to wav. It does **not** load the result — restoring and switching are different decisions, and only switching restarts the containers.

Write archives **outside** the projects root: one sitting beside the projects would be listed as a project, swept into the next archive, and deleted by anything that cleans a project folder.

### Migrating an existing install

An install created before this layout has its book spread over four places — the vault, `web/data/`, `ai-tts/voices/<book>/` and `ai-tts/output/narration/<book>/`. Step 1 shows what would move and offers to do it once.

Nothing is regenerated and nothing is deleted. The two TTS trees are shared between books, so they are *renamed aside* (`voices.pre-project-<stamp>`) rather than emptied — this book's subtree is moved out of the backup into the project, and every other book stays there awaiting its own migration. That is also what makes the whole thing reversible by hand.

## Paths

**With a project loaded there is nothing to set.** The project supplies every path, and Step 1 → Paths shows where each thing actually lives rather than offering fields that would do nothing.

The two editable fields are the **pre-project** setting, and they appear only while no project is loaded. They still matter in exactly two places:

- an install that has not migrated yet runs entirely off them;
- the migration reads the stored **output directory** to find the book text in `web/data/`.

- **Vault** — where character notes, scripts and audio are written. Resolved as `$AUDIOBOOK_VAULT` → the loaded project's parent → the vault saved in the UI → `~/AudioBookVault` (`lib/vault.py`).
- **Output directory** — the project folder when one is loaded, otherwise `web/data/`. A book's own text, chapter maps and upload live one level in, under `<project>/<book>/`.

Both are normalized before being saved, as are the project endpoints' paths: resolved to an absolute path, which is what catches `/allowed/../etc` and a symlink pointing out of the tree.

Whether they are also **restricted to an allowlist** depends on how the server is reachable. The allowlist applies when `AUDIOBOOK_READ_ONLY`, `AUDIOBOOK_PASSWORD` or `AUDIOBOOK_LINK_TOKEN` is set — that is, whenever someone who is not sitting at the machine can reach the app, which is exactly when stopping them walking the disk matters. On a purely local run it does not apply, matching every other control in `access.py`, all of which are off by default. `AUDIOBOOK_RESTRICT_PATHS=1` turns it back on for a local run that wants it.

The allowlist used to be unconditional, and locally it cost more than it bought: it protected nothing an operator could not already do by editing `web/config.json` in a text editor, while the roots are derived from wherever the *currently loaded* project sits — so a project kept beside the projects root rather than inside it became unreachable by the folder picker **and** undiscoverable by the project list, with no way out of either from the UI.

When it does apply, the default allows the repo, the configured projects root, and the parent of whichever location is currently in force — the loaded project's, or the pre-project pair when there is none. It deliberately does **not** keep the pre-project paths once a project is loaded: they are inert then, and leaving them in would keep whatever location the install used to point at permanently writable with nothing reading it. `AUDIOBOOK_ALLOWED_ROOTS` (colon-separated) replaces the whole list.

One thing this gave up: the vault path is the tree that "reset this book" deletes under, and on a local run the allowlist is no longer a second pair of eyes on a mistyped one. Normalization and the reset's own confirmation still apply, but a wrong path saved locally is now accepted at save time.

## Seeds

Two questions with two different scopes, in two places (`lib/seed_registry.py`):

- **Bad seeds** — a seed that renders male however the instruct is worded does that on every machine, so it is a property of the model. `bad_seeds.json` at the repo root is tracked and shipped; `web/bad_seeds.local.json` is gitignored and holds what this machine discovered. Reads union both. Writes only ever touch the local file, so a generation run never dirties the working tree and a pull never conflicts — promoting a local finding into the shipped list stays a deliberate act.
- **Used seeds** — only unique within one cast, so they live in `<project>.absp`. Two projects may safely reuse a seed.

Both only gate *automatic* suggestion. A seed typed by hand always proceeds.

## Model server addresses

**Step 1 → Advanced → model servers** edits where each of the three services lives. Changes take effect on the next request; a job already running keeps the address it started with.

Each row has a **Test** button that reports "nothing answered" separately from "something answered, but it isn't this service" — a typo and a wrong port need different fixes.

Resolution order per service: an explicit argument in code → `AUDIOBOOK_LLM_URL` / `AUDIOBOOK_TTS_URL` / `AUDIOBOOK_SEED_VC_URL` → the saved config → the built-in default. An address pinned by environment shows as read-only in the UI rather than accepting an edit it would ignore.

Addresses are stored as a **list** per service. For the **LLM, every enabled backend is used**: backends that serve the same model id form a pool, and each call goes to the one with the most free slots (`lib/llm.py`, "backend pool"). The reference setup runs one Gemma 12B per GPU — ai-tts's `llm-4070` (`:8092`) and `llm-r9700` (`:8093`), five slots each — plus ai-stack's model-router (`:8080`) so the larger models stay selectable per stage. TTS and seed-vc use only their first enabled entry. The settings panel edits the first address and keeps the rest.

The one-card instances bypass model-router's VRAM guard, so the pipeline does that job itself: before a model loads it unloads whatever else is resident (waiting for any answer in flight on the router), and when its last job ends it unloads its own instances. It cannot stop an OpenCode or Open WebUI request loading a model through the router *during* a text stage — avoid that mid-run.

## Exposing the UI

**The application has no authentication of its own.** Every endpoint is reachable by anyone who can reach the port. That is fine on `127.0.0.1` and survivable on a private LAN; it is not fine on a public URL.

If you put it behind a tunnel, use these together:

| variable | effect |
|---|---|
| `AUDIOBOOK_READ_ONLY=1` | Rejects every state-changing verb with 403. **Fail-closed by HTTP method**, not by an endpoint list, so an endpoint added later is covered automatically. The few read-only POSTs are exempted one at a time, deliberately. |
| `AUDIOBOOK_PASSWORD=…` | HTTP Basic Auth in front of everything. Set `AUDIOBOOK_USERNAME` to change the default (`reader`). Only meaningful over HTTPS. |
| `AUDIOBOOK_LINK_TOKEN=…` | Secret-link access: the token travels in the URL, is exchanged for a cookie on first request, and the address bar is cleaned. Built for non-technical listeners giving feedback, where any login prompt loses them. Weaker than a password — links are forwardable — but strictly better than public. |
| `AUDIOBOOK_PUBLIC_HOST=…` | The tunnel's hostname. **Required when tunnelling**: without it the cross-origin guard rejects requests arriving with that Origin. |
| `AUDIOBOOK_ACCESS_LOG=…` | Log visitors to a file. |

Generate a token with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

Ship read-only plus one credential before any URL leaves your machine. `deploy/cloudflared/config.yml.example` is a worked example that puts the writable instance on loopback and exposes only a read-only one.

### What the origin check is and isn't

Every state-changing request (POST/PUT/PATCH/DELETE) is rejected when it carries an `Origin` header that isn't loopback, a private address on the app's port, or the configured `AUDIOBOOK_PUBLIC_HOST` over https. It is enforced in the middleware, so it covers every route including ones added later.

It **passes any request with no `Origin` header at all**, because a same-origin request may or may not send one and a missing header proves nothing. That makes it a browser-CSRF guard and nothing else: a non-browser client simply omits the header. It is **not** an access control and not a substitute for the read-only flag or a credential.

If you tunnel without setting `AUDIOBOOK_PUBLIC_HOST`, every mutating request is rejected — the browser's `Origin` is then the public hostname, which none of the other rules accept.

The guard also accepts private-network origins **only on port 8000**, which is why `run.sh` defaults there and warns when told otherwise: served on another port, GETs keep working while every save returns 403, which presents as a broken UI rather than a misconfigured port. A deliberately read-only instance on a second port (see `deploy/cloudflared/config.yml.example`) is unaffected — it rejects mutating requests anyway.

## Chunking and cast tuning

- `AUDIOBOOK_MIN_CHUNK_CHARS` — floor for merging script lines into synthesis chunks.
- Cast tiering thresholds (spoken characters and chapter spread) are set in the UI, per book. They are a judgement about your book, not a constant: tune them by looking at which characters change tier, which the panel previews before you apply it. Note they are not persisted between projects — a new book starts from the form defaults.
- Both cast tiering and the identity panel read the chunked scripts, so neither can run before scene chunking finishes. They say so rather than offering a control that would refuse.
- The speaker-resolution second pass is worth running *before* cast tiering: it reassigns lines to real characters, and tiering counts exactly those lines.

## Pacing

**Step 6 → Advanced → pacing rules** sets how clips are trimmed and how long the pause is at each kind of transition — same speaker, speaker change, character↔narrator, paragraph break, interruption, trailing off — plus the fade ramp length and the silence threshold used to find where speech actually starts.

Settings are stored **per book** in `<vault>/<book>/pacing.json`, because they are a judgement about a book's prose style rather than a global preference. The shipped defaults were tuned by ear against one series; a book of clipped, interruption-heavy dialogue wants smaller numbers than one written in long paragraphs.

Changing them requires no TTS work — re-assembly reads existing clips from disk, so iterating costs ffmpeg time only.

## Export

**Step 6** exports one `.m4b` per volume. Bitrate defaults to 64 kbps mono, the audiobook convention and comfortably above what a 24 kHz mono source carries. The destination defaults to an `export/` folder beside the narration and accepts a custom path, validated against the same root allowlist as the vault.

Cover art is imported from the ebook when it has one; upload is an override, not the normal path.

Two things are fixed rather than configurable, deliberately:

- **Movie timescale is pinned to 1000.** Left to default it inherits the audio sample rate, and a 24 kHz book gets a `mvhd` timescale of 24000 that some players divide chapter positions by. Nothing is gained by exposing it.
- **Marker positions are measured from the rendered audio**, not from stored values, and a drift check fails the export rather than shipping a file whose navigation disagrees with its audio.

## Prompts

The nine prompts the pipeline sends live in `AI Prompts/` and are viewable at **Step 2 → Advanced → LLM prompts**, with the placeholders each one fills and which stage sends it.

They are read-only in the UI. They are loaded into module constants at import, so an edit needs a restart; placeholders are substituted with `str.replace`, so a mistyped one fails silently rather than raising; and restoring a default means having a pristine copy — which is what version control now provides.
