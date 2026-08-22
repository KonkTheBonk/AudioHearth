# Configuration

## Paths

Set from **Step 1 → Paths**, or from the environment.

- **Vault** — where character notes, scripts and audio are written. Resolved as `$AUDIOBOOK_VAULT` → the vault saved in the UI → `~/AudioBookVault` (`lib/vault.py`). Setting it in the UI is enough; the CLI scripts read the same source.
- **Output directory** — converted book text, chapter maps and uploads. Defaults to `web/data/`.

Both are validated against an allowlist of roots before being saved. The default allows the home directory and the project; `AUDIOBOOK_ALLOWED_ROOTS` (colon-separated) changes it. This matters because the vault path is the tree that "reset this book" deletes under — an unvalidated value there turns a settings field into arbitrary deletion.

## Model server addresses

**Step 1 → Advanced → model servers** edits where each of the three services lives. Changes take effect on the next request; a job already running keeps the address it started with.

Each row has a **Test** button that reports "nothing answered" separately from "something answered, but it isn't this service" — a typo and a wrong port need different fixes.

Resolution order per service: an explicit argument in code → `AUDIOBOOK_LLM_URL` / `AUDIOBOOK_TTS_URL` / `AUDIOBOOK_SEED_VC_URL` → the saved config → the built-in default. An address pinned by environment shows as read-only in the UI rather than accepting an edit it would ignore.

Addresses are stored as a **list** per service, of which the first enabled one is used. That is deliberate groundwork for running several backends at once (two machines sharing one queue); the scheduler for it does not exist yet, and the UI says so.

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
