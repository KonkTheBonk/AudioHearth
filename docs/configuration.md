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

Some endpoints carry a cross-origin guard that blocks a form POST from another page in your browser. It **returns early when no `Origin` header is present**, because a same-origin request may or may not send one. It is a browser-CSRF guard and nothing else — it is not a defence against a non-browser client, and it is not a substitute for the read-only flag or a credential.

## Chunking and cast tuning

- `AUDIOBOOK_MIN_CHUNK_CHARS` — floor for merging script lines into synthesis chunks.
- Cast tiering thresholds (spoken characters and chapter spread) are set in the UI, per book. They are a judgement about your book, not a constant: tune them by looking at which characters change tier, which the panel previews before you apply it.

## Prompts

The nine prompts the pipeline sends live in `AI Prompts/` and are viewable at **Step 2 → Advanced → LLM prompts**, with the placeholders each one fills and which stage sends it.

They are read-only in the UI. They are loaded into module constants at import, so an edit needs a restart; placeholders are substituted with `str.replace`, so a mistyped one fails silently rather than raising; and restoring a default means having a pristine copy — which is what version control now provides.
