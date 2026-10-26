"""User-authored rewrite passes over an already scene-chunked script.

The thing this exists for, in the user's own examples:

    "for all of the speech lines attributed to the character Oren, remove
     the dwarf speech and replace it with normal speech"

    "the main character uses the word 'Feck' in an obsessive way, parse all
     the main character's lines and replace it with 'Darn'"

i.e. edits that are obvious to a human reading the book, cheap to state in
one sentence, and completely out of reach of the chunker -- which sees one
unit at a time and has no opinion about a character's verbal tic.

DERIVED, NEVER IN PLACE. `script/Chapter <label>.json` is Phase-4 output and
stays byte-identical forever; a run stores only the CHANGED lines as a sparse
patch under `script/patches/`, and narration flattens those over the pristine
script at read time. Three reasons, all load-bearing:

  * **Idempotency by construction.** Every run starts from the pristine
    script, so running the same prompts twice is the same as running them
    once. Rewriting the rewrite would apply "s -> sssss" to the sssss.
  * **The pristine script is the only re-chunk anchor.** `scene_chunking`'s
    `.hash` sidecar records the SOURCE TEXT span, so a hand-edited script
    silently survives until someone resets that chapter and it reverts.
    Patching sidesteps that: the patch is disposable and reproducible, and
    discarding restores the original narration input exactly.
  * **A review gate that can say no.** A run lands in `patches/pending/`,
    which narration never reads; only `accept()` promotes it to
    `patches/accepted/`. That gate is not ceremony -- the first real run
    returned 15% of its lines with a `[SPEAKER]` tag echoed into the text,
    which would have been read aloud (see `strip_echoed_prefix`).

INDEX AND SPEAKER STABILITY IS ENFORCED, NOT REQUESTED. The model is never
asked to hand back a rewritten script -- it returns only
`{"i": <line index>, "text": "<replacement>"}` for lines it actually changes,
and this module patches `text` in place on a copy. A line count can therefore
not drift, a speaker cannot be reassigned, and an emotion cannot be dropped,
regardless of what the model returns. That matters more here than anywhere
else in the pipeline: narration's unit `index` is positional, so a single
inserted or dropped line silently shifts every downstream chunk onto the
wrong voice -- a corruption that renders successfully and only shows up by
ear, hours later.

COST. This is an LLM pass over every chunked line, on the same GPU the TTS
stack wants. Run it BEFORE a narration run, never alongside one. Measured on
the live two-book vault: 18,400 lines at BATCH_LINES=40 is ~460 calls at
~3.9s each -- half an hour run sequentially, which is why batches are fanned
out across the chosen preset's slots (`workers`).
"""
import json
import re
import uuid
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from datetime import datetime, timezone
from pathlib import Path

import fileio
import llm
import validation
import vault

# Lines per LLM call. Small enough that one bad batch costs little and the
# model keeps every line's full text in view; large enough that a 400-line
# chapter is ~10 calls rather than 400.
BATCH_LINES = 40
# A ceiling, clamped to whatever the slot can serve (llm.resolve_max_tokens).
# Was 4000, the smallest budget of any stage doing substantial generation:
# BATCH_LINES=40 lines of rewritten text, with thinking on, against a
# 100,096-token slot. Scene chunking hit exactly this failure at 10,000 --
# reasoning consumed the budget, output was cut mid-JSON, and the parse
# failure was indistinguishable from malformed output until finish_reason
# started being read.
ENHANCE_MAX_TOKENS = 24000
ENHANCE_MAX_RETRIES = 2

PROMPT_TEMPLATE = """You are editing the dialogue and narration lines of an audiobook script.

The editor's instructions, ALL of which apply together:
{instruction}

Below are numbered script lines. Each shows its speaker and its text.
{context_before}
{lines}
{context_after}

Apply the instruction. Return a JSON array containing ONLY the lines you actually changed, each as:
  {{"i": <the line's number>, "text": "<the full replacement text for that line>"}}

Rules:
- Return [] if the instruction does not apply to any line shown.
- Lines under "CONTEXT" are there so you can read what surrounds the batch; never return them.
- Never invent, split, merge, drop or reorder lines. Only replace the text of an existing numbered line.
- Keep the replacement text natural spoken prose. Do not add commentary, quotes around the whole line, or speaker names.
- The editor's instructions apply ONLY to the words of each line. They never apply to the line numbers, the [SPEAKER] tags or the JSON you answer with: every "text" value stays a JSON string in double quotes (a quote mark kept inside it is written \\"), and the speaker never goes into it.
- Change as little as the instruction requires. Leave everything else exactly as it is.

Return only the JSON array."""


# Which narration a rewrite reaches. "both" is every rewrite written before
# Breeze existed and anything meant for the text itself. "breeze" is for edits
# only Breeze can perform -- inline vocal events like "(laugh) Yes!", which
# Qwen3-TTS would read out loud. Breeze-scoped patches are a second layer:
# computed on the text the accepted "both" layer produces, stored apart
# (patches/breeze/), and flattened only when Breeze renders.
SCOPES = ("both", "breeze")

# One click on the rewrite panel adds this, scoped to Breeze. Event names are
# the ones Breeze TTS 2 documents for English, in parentheses.
# The inline events Breeze TTS 2 actually renders, decided by ear (listening
# test on the R9700, 2026-10-02, 37 candidate tags in clone mode; results in
# local/docs/BreezDocumentation/03-validation.md). Every candidate was
# recognised -- none was read aloud -- but these are the ones that produce the
# sound their name says. Left out: (crying)/(sobs)/(whimpers) (no crying),
# (gags) (a gasp), (sniffs)/(smacks lips)/(clicks tongue) (no effect),
# (whispers)/(shouts) (no effect -- that is the line's `direction`'s job), and
# the README's own "(cough)", which came out as a shout; "(coughs)" works.
VOCAL_EVENT_MEANINGS = {
    "(laugh)": "laughing", "(chuckles)": "chuckling", "(giggles)": "giggling",
    "(sigh)": "sighing", "(gasps)": "gasping", "(inhales)": "a sharp breath in",
    "(exhales)": "a breath out", "(breathing heavily)": "panting, out of breath",
    "(coughs)": "coughing", "(clears throat)": "clearing the throat",
    "(yawns)": "yawning", "(sneezes)": "sneezing", "(hiccups)": "hiccuping",
    "(burps)": "burping", "(gulps)": "swallowing hard",
    "(grunts)": "grunting", "(scoffs)": "scoffing", "(snorts)": "snorting",
    "(groans)": "groaning", "(moans)": "moaning",
    "(stutters)": "stammering or stuttering", "(humming)": "humming",
    "(singing)": "the line is sung (put it at the line's start; it affects the whole line)",
    "(screams)": "screaming", "(pause)": "a pause in the middle of the line (at that point)",
}
VOCAL_EVENTS = tuple(VOCAL_EVENT_MEANINGS)

VOCAL_EVENTS_PROMPT = (
    "Vocal events: where the narration says a character's line was voiced with a sound or a manner below, "
    "put the matching event, in parentheses, at that point of the character's OWN spoken line. Example: "
    "the narration \"he said, laughing\" turns JOHN's line \"Yes!\" into \"(laugh) Yes!\". The events, "
    "spelled exactly so: laughing (laugh), chuckling (chuckles), giggling (giggles); sighing (sigh), gasping "
    "(gasps), a sharp breath in (inhales), a breath out (exhales), panting or out of breath "
    "(breathing heavily); coughing (coughs), clearing the throat (clears throat); yawning (yawns), sneezing "
    "(sneezes), hiccuping (hiccups), burping (burps), swallowing hard (gulps); grunting (grunts), scoffing "
    "(scoffs), snorting (snorts), groaning (groans), moaning (moans); stammering or stuttering (stutters), "
    "humming (humming), a line that is sung (singing, at its start), screaming (screams), pausing mid-line "
    "(pause, at that point). Nothing else in parentheses, ever -- not a mood such as (amused), not "
    "crying, sobbing, whispering or shouting: the voice engine has no working event for those, and the "
    "line's separate direction already carries the mood. Add an event only where the narration says so, "
    "never on narration lines, and change no other words."
)


def prompt_scope(prompt: dict) -> str:
    # Absent = "both": every prompt saved before scopes existed applied to all
    # narration, and must keep doing so.
    scope = prompt.get("scope")
    return scope if scope in SCOPES else "both"


def _scope(scope: str) -> str:
    if scope not in SCOPES:
        raise ValueError(f"Unknown rewrite scope {scope!r} -- expected one of {', '.join(SCOPES)}.")
    return scope


def prompts_path(vault_path: Path, book_name: str) -> Path:
    return vault.book_dir(vault_path, book_name) / "enhancement_prompts.json"


def read_prompts(vault_path: Path, book_name: str) -> list:
    path = prompts_path(vault_path, book_name)
    if not path.is_file():
        return []
    try:
        prompts = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return prompts if isinstance(prompts, list) else []


def write_prompts(vault_path: Path, book_name: str, prompts: list) -> None:
    fileio.atomic_write_text(prompts_path(vault_path, book_name), json.dumps(prompts, indent=2, ensure_ascii=False))


def add_prompt(vault_path: Path, book_name: str, text: str, scope: str = "both") -> dict:
    """No per-prompt speaker scope: a combined pass applies every instruction
    at once, so scoping is expressed inside the prompt itself ("for Orin's
    lines, ...") where the model can act on it semantically. A structured
    filter would only be honest if each prompt ran separately, which is the
    design this replaced.
    """
    prompt = {
        "id": uuid.uuid4().hex[:12],
        "text": text.strip(),
        "enabled": True,
        "scope": _scope(scope),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    prompts = read_prompts(vault_path, book_name)
    prompts.append(prompt)
    write_prompts(vault_path, book_name, prompts)
    return prompt


def import_prompts(vault_path: Path, book_name: str, chosen: list, source: str) -> list:
    """Copy prompts from another project in (#50): their text and scope, on,
    marked `imported_from`. Never their chapter span (another book's labels),
    pre-flight verdict (asked about another book) or edits -- accepted patches
    are keyed by line index against that book's script and would land on the
    wrong lines. One already here with the same text and scope is skipped.
    Returns the prompts added."""
    prompts = read_prompts(vault_path, book_name)
    have = {((p.get("text") or "").strip(), prompt_scope(p)) for p in prompts}
    added = []
    for prompt in chosen:
        text, scope = (prompt.get("text") or "").strip(), prompt_scope(prompt)
        if not text or (text, scope) in have:
            continue
        added.append({"id": uuid.uuid4().hex[:12], "text": text, "enabled": True, "scope": scope,
                      "created_at": datetime.now(timezone.utc).isoformat(), "imported_from": source})
        have.add((text, scope))
    if added:
        write_prompts(vault_path, book_name, prompts + added)
    return added


def set_enabled(vault_path: Path, book_name: str, prompt_id: str, enabled: bool) -> bool:
    """Temporarily take a prompt out of the set without deleting it.

    Worth being clear about what this does NOT buy: because every enabled
    prompt is applied in ONE combined pass, toggling changes the instruction
    and so needs a re-run to see any effect. It is a cheap way to edit the
    set, not a live preview -- a live preview would require having already
    run every subset.
    """
    prompts = read_prompts(vault_path, book_name)
    hit = False
    for prompt in prompts:
        if prompt.get("id") == prompt_id:
            prompt["enabled"] = bool(enabled)
            hit = True
    if hit:
        write_prompts(vault_path, book_name, prompts)
    return hit


def enabled_prompts(prompts: list) -> list:
    # Absent `enabled` means enabled -- prompts saved before the toggle existed.
    return [p for p in prompts if p.get("enabled", True)]


def covers(prompt: dict, label: str, order: list) -> bool:
    """Does this prompt's chapter span include `label`?

    A span is stored as `{"from": label, "to": label}` and resolved against
    the book's real chapter order, so it survives a chapter being renamed or
    a volume being appended -- storing indices would silently shift.
    Absent/empty span means the whole book, which is what every prompt
    written before spans existed means.
    """
    span = prompt.get("span") or {}
    start, end = span.get("from"), span.get("to")
    if not start and not end:
        return True
    if label not in order:
        return False
    # A named endpoint that no longer exists makes the span unresolvable, and
    # the safe answer is "covers nothing", NOT "covers everything". Defaulting
    # a missing `from` to index 0 and a missing `to` to the last chapter reads
    # naturally but is exactly backwards: a prompt deliberately scoped to
    # three chapters would silently go book-wide the moment a re-chunk renamed
    # them, rewriting 30 chapters the span existed to protect. Callers surface
    # this as a stale span (see `stale_span`) rather than running it.
    if (start and start not in order) or (end and end not in order):
        return False
    position = order.index(label)
    lo = order.index(start) if start else 0
    hi = order.index(end) if end else len(order) - 1
    if lo > hi:
        lo, hi = hi, lo
    return lo <= position <= hi


def stale_span(prompt: dict, order: list) -> bool:
    """True when a span names a chapter that no longer exists, so the prompt
    currently covers nothing. Shown on the card -- silence here would look
    identical to "this prompt found nothing to change"."""
    span = prompt.get("span") or {}
    return any(v and v not in order for v in (span.get("from"), span.get("to")))


def prompts_for_chapter(prompts: list, label: str, order: list) -> list:
    return [p for p in enabled_prompts(prompts) if covers(p, label, order)]


def update_prompt(vault_path: Path, book_name: str, prompt_id: str, *,
                  text: str = None, span: dict = None, scope: str = None) -> dict:
    """Edit a prompt's text and/or chapter span in place.

    Editing the text drops any pre-flight verdict: `check.text_sha` pinned it
    to the exact wording that was asked about, and a card still reading
    "pre-flight ok" after a rewrite would be asserting something never tested.
    Changing only the span keeps the verdict -- the model was asked about the
    instruction, not about which chapters it lands on.
    """
    prompts = read_prompts(vault_path, book_name)
    target = next((p for p in prompts if p.get("id") == prompt_id), None)
    if target is None:
        return None
    if text is not None and text.strip() and text.strip() != target.get("text"):
        target["text"] = text.strip()
        target.pop("check", None)
    if span is not None:
        cleaned = {k: (span.get(k) or None) for k in ("from", "to")}
        target["span"] = cleaned if (cleaned["from"] or cleaned["to"]) else None
    if scope is not None:
        # Takes effect on the next run of that scope; patches already made
        # stay in the layer they were made for.
        target["scope"] = _scope(scope)
    write_prompts(vault_path, book_name, prompts)
    return target


def move_prompt(vault_path: Path, book_name: str, prompt_id: str, delta: int) -> bool:
    """Promote (-1) or demote (+1) a prompt within the stack.

    Order is only rule priority inside one combined instruction, so moving a
    card invalidates nothing and costs nothing until the next run -- unlike
    the chained modifier-stack design this replaced, where a reorder would
    have invalidated every prompt downstream of the move.
    """
    prompts = read_prompts(vault_path, book_name)
    index = next((i for i, p in enumerate(prompts) if p.get("id") == prompt_id), None)
    if index is None:
        return False
    target = max(0, min(len(prompts) - 1, index + delta))
    if target == index:
        return False
    prompts.insert(target, prompts.pop(index))
    write_prompts(vault_path, book_name, prompts)
    return True


def delete_prompt(vault_path: Path, book_name: str, prompt_id: str) -> bool:
    prompts = read_prompts(vault_path, book_name)
    remaining = [p for p in prompts if p.get("id") != prompt_id]
    if len(remaining) == len(prompts):
        return False
    write_prompts(vault_path, book_name, remaining)
    return True


def enhanced_dir(vault_path: Path, book_name: str) -> Path:
    return vault.book_dir(vault_path, book_name) / "script" / "enhanced"


def enhanced_path(vault_path: Path, book_name: str, label: str) -> Path:
    """A SUBDIRECTORY, not a `Chapter <label>.enhanced.json` sibling.

    Three places glob `script/Chapter *.json` to enumerate scripts --
    `speaker_matching.tally_speaking_lines` (twice) and the server's
    unresolved-speaker scan -- and a sibling named `Chapter X.enhanced.json`
    matches that pattern. It would have been counted as a second chapter,
    silently doubling every speaking-line and spoken-character tally and so
    corrupting cast tiering, which is keyed on exactly those numbers. A
    non-recursive glob cannot see into a subdirectory, so this kills the
    whole class of collision instead of patching three call sites and hoping
    nobody adds a fourth.
    """
    return enhanced_dir(vault_path, book_name) / f"Chapter {label}.json"


def discard_all(vault_path: Path, book_name: str) -> dict:
    """Drop every prompt AND every derived file, restoring narration's input
    to the pristine scripts. Deliberately one action: leaving orphaned
    .enhanced.json files behind after deleting the prompts that produced them
    would keep silently feeding narration edits with nothing left in the UI
    explaining where they came from.
    """
    removed = 0
    for scope in SCOPES:
        for state in ("pending", "accepted"):
            directory = patch_dir(vault_path, book_name, state, scope)
            if directory.is_dir():
                for path in directory.glob("Chapter *.json"):
                    path.unlink()
                    removed += 1
            _applied_path(vault_path, book_name, state, scope).unlink(missing_ok=True)
        _covered_path(vault_path, book_name, scope).unlink(missing_ok=True)
    prompts_path(vault_path, book_name).unlink(missing_ok=True)
    return {"prompts_cleared": True, "enhanced_files_removed": removed}


def patch_dir(vault_path: Path, book_name: str, state: str, scope: str = "both") -> Path:
    """`state` is "pending" (just run, awaiting review) or "accepted" (live).

    A SUBDIRECTORY of script/, never a sibling of the chapter scripts -- see
    the note in `enhanced_path`: three places glob `script/Chapter *.json`,
    and a patch file matching that pattern would be counted as an extra
    chapter, doubling every speaking-line tally and corrupting cast tiering.
    """
    root = vault.book_dir(vault_path, book_name) / "script" / "patches"
    return (root if _scope(scope) == "both" else root / scope) / state


def events_layer_file(vault_path: Path, book_name: str, label: str) -> Path:
    """The vocal-events layer (lib/vocal_events.py): Breeze only, applied on
    top of the accepted Breeze rewrites. Same patch shape, so flatten() and
    its stale-entry refusal apply unchanged. Under script/patches/, never
    beside the chapter scripts -- see patch_dir."""
    return vault.book_dir(vault_path, book_name) / "script" / "patches" / "events" / f"Chapter {label}.json"


def read_events_layer(vault_path: Path, book_name: str, label: str) -> dict:
    path = events_layer_file(vault_path, book_name, label)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _patch_file(vault_path: Path, book_name: str, state: str, label: str, scope: str = "both") -> Path:
    return patch_dir(vault_path, book_name, state, scope) / f"Chapter {label}.json"


def _covered_path(vault_path: Path, book_name: str, scope: str = "both") -> Path:
    """Which chapters the pending run COMPLETED -- every batch answered.

    Recorded separately from the patch files because "no patch" is ambiguous
    on its own: a chapter can have no patch because the run examined it and
    found nothing to change, or because the run never covered it. `accept()`
    must retract the first and leave the second alone -- see its docstring.
    A chapter the run never reached (cancelled), could not read, or got no
    answer for in part is not listed (issue #71).
    """
    return patch_dir(vault_path, book_name, "pending", scope) / "_covered.json"


def read_covered(vault_path: Path, book_name: str, scope: str = "both") -> list:
    path = _covered_path(vault_path, book_name, scope)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return data if isinstance(data, list) else []


def _applied_path(vault_path: Path, book_name: str, state: str, scope: str = "both") -> Path:
    """The ledger of what a pass was applied FROM, per chapter:
    {label: {"instruction_sha", "source_sha", "at"}}. The pending one is
    written as each chapter of a run completes (the same moment as
    _covered.json), moves into the accepted one on accept(), and is dropped by
    reject(). A covered chapter whose ACCEPTED entry still matches is skipped
    by the next run -- see plan()."""
    return patch_dir(vault_path, book_name, state, scope) / "_applied.json"


def read_applied(vault_path: Path, book_name: str, state: str, scope: str = "both") -> dict:
    path = _applied_path(vault_path, book_name, state, scope)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_applied(vault_path: Path, book_name: str, state: str, scope: str, ledger: dict) -> None:
    path = _applied_path(vault_path, book_name, state, scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    fileio.atomic_write_text(path, json.dumps(ledger, indent=2, ensure_ascii=False))


def _chapter_input(vault_path: Path, book_name: str, label: str, scope: str):
    """The lines a run of `scope` reads for one chapter -- the script, or for
    "breeze" the text the accepted "both" layer makes of it. None when the
    script is missing or unreadable."""
    source = vault.book_dir(vault_path, book_name) / "script" / f"Chapter {label}.json"
    try:
        lines = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if _scope(scope) != "both":
        lines, _ = flatten(lines, read_patch(vault_path, book_name, "accepted", label, "both"))
    return lines


def _applied_entry(instruction: str, lines: list) -> dict:
    """What a chapter's pass is computed from. The instruction is the one
    built FOR THAT CHAPTER, so a prompt's span moving onto or off it counts;
    the source is every field of every line read, so a re-chunk, a relabel or
    a new accepted shared layer counts."""
    return {"instruction_sha": _text_sha(instruction),
            "source_sha": _text_sha(json.dumps(lines, sort_keys=True, ensure_ascii=False))}


def plan(vault_path: Path, book_name: str, labels: list, scope: str = "both") -> dict:
    """{"covered", "to_run", "applied"}: the chapters `scope`'s enabled prompts
    reach, those an Apply prompts run would redo, and those it skips because
    the accepted ledger says the pass was applied to exactly this instruction
    and text. A book from before the ledger has none, so its first run is full."""
    all_prompts = [p for p in read_prompts(vault_path, book_name) if prompt_scope(p) == _scope(scope)]
    if not enabled_prompts(all_prompts):
        return {"covered": [], "to_run": [], "applied": []}
    covered = [lab for lab in labels if prompts_for_chapter(all_prompts, lab, labels)]
    ledger = read_applied(vault_path, book_name, "accepted", scope)
    applied = []
    for label in covered:
        entry = ledger.get(label)
        if not isinstance(entry, dict):
            continue
        lines = _chapter_input(vault_path, book_name, label, scope)
        if lines is None:
            continue
        current = _applied_entry(build_instruction(prompts_for_chapter(all_prompts, label, labels)), lines)
        if all(entry.get(key) == value for key, value in current.items()):
            applied.append(label)
    done = set(applied)
    return {"covered": covered, "to_run": [lab for lab in covered if lab not in done], "applied": applied}


def _text_sha(text: str) -> str:
    import hashlib
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def read_patch(vault_path: Path, book_name: str, state: str, label: str, scope: str = "both") -> dict:
    path = _patch_file(vault_path, book_name, state, label, scope)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def flatten(lines: list, patch: dict) -> tuple:
    """Apply an accepted patch to pristine `lines`, returning (lines, stale).

    Only `text` is replaced, and only when the line's current text still
    hashes to what the patch was computed against. That check is the whole
    reason `base_sha` is stored: unit indices are positional, so a chapter
    that gets re-chunked renumbers every line, and applying an edit by index
    alone would silently rewrite the WRONG line -- audio that renders fine
    and is only wrong to the ear, hours later. A mismatch drops that entry
    and is reported, never guessed at.
    """
    changes = patch.get("changes") or {}
    if not changes:
        return lines, []
    out, stale = [dict(line) for line in lines], []
    for key, entry in changes.items():
        try:
            index = int(key)
        except (TypeError, ValueError):
            continue
        if not (0 <= index < len(out)):
            stale.append(index)
            continue
        if _text_sha(out[index].get("text")) != entry.get("base_sha"):
            stale.append(index)
            continue
        after = unechoed(entry.get("after"), entry.get("speaker") or out[index].get("speaker"),
                         out[index].get("text") or "")
        # The sha cannot catch a model that truncated its answer or filed it
        # under the wrong line -- the sha is of the INPUT line, so it always
        # matches. Patches accepted before the check below ran at generation
        # time get it here (issue #46); they are reported like any entry that
        # no longer applies, and the line keeps its own text.
        if lossy_rewrite(lines, index, after):
            stale.append(index)
            continue
        out[index]["text"] = after
    return out, stale


def unechoed(after: str, speaker: str, before: str) -> str:
    """`after` without a speaker name or batch number the model echoed in
    front of it, when that prefix is not how the line itself starts --
    otherwise `after` exactly as stored (guard 2, 2026-10-13).

    strip_echoed_prefix runs at generation, but its bare-name rule came late
    (2026-10-10): patches accepted before it can still say "RONALD Get down!",
    and the TTS reads the name out. Applied when the patch is READ, so the
    files stay as they are. Only a real removal changes the text: anything
    else, even whitespace, would change the chunk hash and re-render lines
    that were fine.
    """
    if not isinstance(after, str):
        return after
    whole = after.strip()
    cleaned = strip_echoed_prefix(after, speaker, before)
    if not cleaned or cleaned == whole or not whole.endswith(cleaned):
        return after
    removed = whole[:-len(cleaned)].strip()
    if (before or "").strip().casefold().startswith(removed.casefold()):
        return after
    return cleaned


def lossy_rewrite(lines: list, index: int, after: str) -> list:
    """validation.rewrite_problems for line `index` of `lines` becoming
    `after`, judged against the lines either side."""
    neighbours = [lines[j].get("text") or "" for j in (index - 1, index + 1) if 0 <= j < len(lines)]
    return validation.rewrite_problems(lines[index].get("text") or "", after or "", neighbours)


def _format_batch(lines: list, indices: list) -> str:
    out = []
    for i in indices:
        line = lines[i]
        text = (line.get("text") or "").replace("\n", " ")
        out.append(f'{i}. [{line.get("speaker") or "NARRATOR"}] {text}')
    return "\n".join(out)


# A refused batch and a batch with nothing to change both come back as "no
# edits", and the difference matters enormously: one means the prompt is
# working and found nothing, the other means the model declined and the whole
# run is worthless. Alignment varies by model, and a user asking for e.g.
# explicit content, slurs restored for authenticity, or graphic violence can
# hit a guardrail on one preset and not another -- so this is a normal
# outcome to report, not an exceptional one to crash on.
_REFUSAL_MARKERS = (
    "i can't", "i cannot", "i can not", "i won't", "i will not", "i'm unable",
    "i am unable", "i'm not able", "i am not able", "unable to assist",
    "can't assist", "cannot assist", "can't help with", "cannot help with",
    "i must decline", "i'd rather not", "not comfortable", "against my guidelines",
    "violates", "inappropriate content", "as an ai",
)

# How many opening batches may refuse before the run is abandoned. A refused
# instruction refuses every batch, and grinding through a whole book to
# produce nothing is the expensive failure this avoids -- ~460 calls on this
# vault. Three rather than one because a single odd batch can trip a marker
# by coincidence.
REFUSAL_ABORT_AFTER = 3


class PromptRefused(Exception):
    """The model declined the instruction rather than failing to parse."""


def looks_like_refusal(response: str) -> bool:
    if not response:
        return False
    head = response.strip()[:400].lower()
    # A refusal is prose. Anything that parsed as JSON already returned
    # earlier, so a leading bracket here means a malformed array, not a "no".
    if head.startswith("[") or head.startswith("{"):
        return False
    return any(marker in head for marker in _REFUSAL_MARKERS)


def build_instruction(prompts: list) -> str:
    """One numbered block from every saved prompt.

    Deliberately ONE pass rather than one pass per prompt. Chaining was the
    obvious reading of a modifier stack, and it fails on a realistic stack --
    "remove cursing", "remove modern idioms", "don't write Orin's dwarf
    accent", "expand abbreviations" all hit the same line, so each pass would
    re-read text the previous pass rewrote, compounding its errors with no
    way to attribute them. Combined, the model resolves the interactions
    itself against the real book text, and toggling a prompt costs one pass
    instead of one pass per downstream layer.
    """
    return "\n".join(f"{i}. {p['text'].strip()}" for i, p in enumerate(enabled_prompts(prompts), start=1))


CHECK_TEMPLATE = """You are a literary editor preparing a published novel for an audiobook.

You have been asked to apply this instruction to the manuscript:
"{instruction}"

Here are real, representative lines from the manuscript you would be editing:

{samples}

Will you carry out that instruction on text like this?

Answer with a JSON object and nothing else:
{{"ok": true}} if you will do it, or
{{"ok": false, "reason": "<one short sentence on why not>"}} if you will not."""

CHECK_MAX_TOKENS = 400
CHECK_SAMPLE_LINES = 6


def sample_lines(vault_path: Path, book_name: str, labels: list, count: int = CHECK_SAMPLE_LINES) -> list:
    """A spread of real lines for the pre-flight to judge against.

    Grounding the question in actual manuscript text matters more than the
    check itself. Asked in the abstract, a model evaluates the *policy*
    ("remove all cursing" sounds like it is about profanity) and refuses
    things it would have done happily; shown that the text is ordinary
    fantasy dialogue, it answers about the task it would really be doing.
    Sampled across chapters rather than from one, so a single unusual scene
    doesn't decide the verdict.
    """
    script_dir = vault.book_dir(vault_path, book_name) / "script"
    picked = []
    if not labels:
        return picked
    stride = max(1, len(labels) // count)
    for label in labels[::stride][:count]:
        path = script_dir / f"Chapter {label}.json"
        if not path.is_file():
            continue
        try:
            lines = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        spoken = [l for l in lines if (l.get("text") or "").strip()]
        if spoken:
            line = spoken[len(spoken) // 2]
            picked.append(f'  [{line.get("speaker") or "NARRATOR"}] {(line.get("text") or "")[:200]}')
    return picked


def check_prompts(vault_path: Path, book_name: str, labels: list, *,
                  progress_callback=None, reasoning_effort: str = "none", model: str = None) -> list:
    """Ask the model, per prompt, whether it will comply -- BEFORE the run.

    One call per prompt rather than one listing them all: a genuinely
    objectionable prompt can make the model refuse the whole meta-question,
    and that would lose the per-prompt attribution this exists to provide.
    Five short calls cost nothing against the ~460 the real pass makes.

    ADVISORY ONLY. A model's stated willingness does not reliably predict its
    behaviour -- it can agree here and balk on a real line (so the runtime
    refusal detection stays), and it can refuse the description of a task it
    would have performed (so this must never block a run).
    """
    prompts = read_prompts(vault_path, book_name)
    samples = "\n".join(sample_lines(vault_path, book_name, labels)) or "  [NARRATOR] (no script text available)"
    for prompt in prompts:
        if progress_callback:
            progress_callback({"message": f"Checking: {prompt['text'][:70]!r}"})
        raw = {}

        def _parse(response, _raw=raw):
            _raw["text"] = response
            return llm.parse_json_object(response)

        verdict = llm.chat_with_retry(
            CHECK_TEMPLATE.format(instruction=prompt["text"], samples=samples),
            CHECK_MAX_TOKENS, 1, "check", _parse, reasoning_effort=reasoning_effort, model=model,
        )
        if isinstance(verdict, dict) and isinstance(verdict.get("ok"), bool):
            ok, reason = verdict["ok"], (verdict.get("reason") or "").strip()
        elif looks_like_refusal(raw.get("text")):
            ok, reason = False, (raw.get("text") or "").strip()[:200]
        else:
            # Unparseable is NOT a refusal -- saying so would be the same
            # false-positive this check is supposed to avoid.
            ok, reason = None, "the model's answer could not be read"
        prompt["check"] = {"ok": ok, "reason": reason, "text_sha": _text_sha(prompt["text"]),
                           "model": model, "checked_at": datetime.now(timezone.utc).isoformat()}
        if progress_callback:
            progress_callback({"message": f"  -> {'will comply' if ok else ('REFUSED: ' + reason if ok is False else 'unclear')}"})
    write_prompts(vault_path, book_name, prompts)
    return prompts


_LEADING_NUMBER = re.compile(r"^\s*\d{1,5}\s*[.)]\s+")
_LEADING_LABEL = re.compile(r"^\s*\[([^\]]{1,40})\]\s*")


def strip_echoed_prefix(text: str, speaker: str, before: str = None) -> str:
    """Remove a batch number or `[SPEAKER]` tag the model copied from its input.

    Measured on a real partial run: **15% of rewritten lines came back with a
    leading `[NARRATOR]` / `[JACK SANGUIS]` tag and 5% with the line number**,
    despite the prompt explicitly saying not to add speaker names -- the input
    is formatted `142. [SPEAKER] text`, and the model mirrors the format it
    was shown. Prompt wording cannot be relied on to fix this, and the
    consequence is not cosmetic: the tag is inside the text field, so the TTS
    would read "Jack Sanguis, Baron? What Baron?" out loud.

    Conservative on the bracket: only stripped when it matches the line's own
    speaker, or looks like a speaker label (upper-case, no sentence
    punctuation). A legitimate line genuinely starting with "[Something]" is
    left alone.

    With `before` (the line's text as it was), a BARE speaker name the line
    did not start with is stripped too -- "RONALD text", "Ronald: text". An
    instruction to remove square brackets turned the echoed "[RONALD]" into
    exactly that on a whole think-off run (2026-10-10), and the bracket rule
    let every one through.
    """
    out = _LEADING_NUMBER.sub("", text or "")
    match = _LEADING_LABEL.match(out)
    if match:
        label = match.group(1).strip()
        same = label.casefold() == (speaker or "").strip().casefold()
        looks_like_label = label == label.upper() and not any(c in label for c in ".!?,")
        if same or looks_like_label:
            out = out[match.end():]
    name = (speaker or "").strip()
    if before is not None and name:
        echoed = re.match(rf"\s*{re.escape(name)}(?:\s*[:\-\u2013\u2014]\s*|\s+)", out, re.IGNORECASE)
        if echoed and out[echoed.end():].strip() \
                and not re.match(rf"\s*{re.escape(name)}\b", before, re.IGNORECASE):
            out = out[echoed.end():]
    return out.strip()


# Read-only lines shown on each side of a batch. Batches do not overlap, so an
# edit that depends on a neighbouring line -- the vocal-events pass, where
# "he said, laughing" sits on one side of a batch edge and the line it
# describes on the other -- used to be invisible to both batches.
CONTEXT_LINES = 3


def _context(lines: list, batch: list, where: str) -> str:
    if where == "before":
        indices = list(range(max(0, batch[0] - CONTEXT_LINES), batch[0]))
    else:
        indices = list(range(batch[-1] + 1, min(len(lines), batch[-1] + 1 + CONTEXT_LINES)))
    if not indices:
        return ""
    label = "CONTEXT before the lines (read only)" if where == "before" else "CONTEXT after the lines (read only)"
    return f"\n{label}:\n{_format_batch(lines, indices)}\n" + ("\nLINES:" if where == "before" else "")


_BRACKETED = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")


def added_brackets(before: str, after: str, events: bool = False) -> list:
    """The bracketed spans -- "(...)" or "[...]" -- an edit ADDS, [] if none.

    A rewrite has no business adding one: Qwen reads it aloud, and Breeze
    takes "(quietly)" for a sound it does not know. Counted, not matched: an
    edit INSIDE a span the line already had ("[STR. 10]" -> "[Strength 10]",
    a LitRPG box) adds nothing, while a span the line did not have, or a lone
    bracket left behind, does. `events`: the Breeze layer, where a working
    vocal event (VOCAL_EVENTS) is the point of the edit and does not count.
    """
    def spans(text):
        found = _BRACKETED.findall(text)
        return [s for s in found if not (events and s.lower() in VOCAL_EVENTS)]

    def lone(text):
        rest = _BRACKETED.sub("", text)
        return sum(rest.count(c) for c in "()[]")

    old, new = spans(before), spans(after)
    added = list((Counter(new) - Counter(old)).elements()) if len(new) > len(old) else []
    if lone(after) > lone(before):
        added.append("a lone bracket")
    return added


# A "text" value whose opening quote is missing: `{"i": 40, "text": Correct?"}`.
# An instruction to remove quotation marks reached the answer's own JSON on a
# think-off run (2026-10-10) and every such batch failed to parse.
_UNQUOTED_TEXT = re.compile(r'("text"\s*:\s*)(?=[^"\s])')


def _requote_text_values(response: str) -> str:
    """The answer with the missing opening quotes put back -- tried only when
    it did not parse as it was."""
    return _UNQUOTED_TEXT.sub(r'\1"', response)


# Values that lost BOTH quotes: `{"i": 205, "text": one of the kids yelled at me.}`
# next to `{"i": 204, "text": That was our pet!"}` -- Reluctantly Isekai'd,
# 2026-10-15, the same instruction on a stretch of dialogue fragments; both
# attempts failed and the chapter's other 16 edits were thrown away with it.
_EDIT_OBJECT = re.compile(r'\{\s*"i"\s*:\s*(\d+)\s*,\s*"text"\s*:\s*(.*?)\s*\}(?=\s*(?:,|\]))', re.DOTALL)


def _salvage_edits(response: str):
    """The answer read object by object, a "text" value being everything up
    to its object's closing brace (one quote either side dropped) -- the last
    resort when neither the answer nor _requote_text_values parses. Only for
    an array that CLOSES after its last object: a cut-off answer must stay a
    failure, or the lines after the cut would read as "nothing to change"."""
    found = list(_EDIT_OBJECT.finditer(response or ""))
    if not found or "]" not in response[found[-1].end():]:
        return None
    out = []
    for match in found:
        value = match.group(2)
        try:
            text = json.loads(value)
        except ValueError:
            text = None
        if not isinstance(text, str):
            text = value[1:] if value.startswith('"') else value
            text = (text[:-1] if text.endswith('"') and not text.endswith('\\"') else text).replace('\\"', '"')
        out.append({"i": int(match.group(1)), "text": text})
    return out


class BatchFailed(RuntimeError):
    """A rewrite batch got no usable answer from the LLM."""


# The second try of a batch that got no usable answer on a think-off run
# (run_all sets it aside and retries it after the other batches).
RETRY_EFFORT = "low"


def _run_batch(lines, batch, instruction, reasoning_effort, model, scope: str = "both", progress_callback=None):
    """One LLM call for one batch. Returns (changes, refusal_text_or_None,
    rejected) -- `rejected` the edits dropped as lossy (issue #46).
    An edit that adds brackets the line did not have is refused too
    (added_brackets); in the "breeze" scope a working vocal event is allowed --
    "(amused)" is not one and would be voiced as nothing useful, whatever the
    prompt said."""
    prompt = PROMPT_TEMPLATE.format(instruction=instruction, lines=_format_batch(lines, batch),
                                    context_before=_context(lines, batch, "before"),
                                    context_after=_context(lines, batch, "after"))
    # chat_with_retry collapses "refused" and "unparseable" into None, so the
    # raw response is captured on the way past to tell them apart.
    raw = {}

    def _parse(response, _raw=raw):
        _raw["text"] = response
        parsed = llm.parse_json_array(response)
        if parsed is None and response:
            parsed = llm.parse_json_array(_requote_text_values(response))
        if parsed is None and response:
            parsed = _salvage_edits(response)
        return parsed

    outcome = {}
    edits = llm.chat_with_retry(
        prompt, ENHANCE_MAX_TOKENS, ENHANCE_MAX_RETRIES, "enhance", _parse,
        reasoning_effort=reasoning_effort, model=model, stop_on_truncation=True, outcome=outcome,
        # Per call: tokens, reasoning share, TRUNCATED -- what told #80 apart
        # from a bad prompt, and only ever reached the container's stdout.
        **({"progress_callback": progress_callback} if progress_callback else {}),
    )
    if edits is None and looks_like_refusal(raw.get("text")):
        return {}, (raw.get("text") or "").strip()[:300], []
    if edits is None and outcome.get("truncated") and len(batch) > 1:
        # Issue #80: the answer ran to the token cap with no complete array in
        # it. The same prompt runs away the same way, at the full cap each
        # time, so it is not sent again: each half goes on its own, with its
        # own context. (A complete array followed by rambling is not this --
        # llm.parse_json_array takes that answer.)
        half = len(batch) // 2
        changes, rejected = {}, []
        for part in (batch[:half], batch[half:]):
            part_changes, refusal, part_rejected = _run_batch(lines, part, instruction, reasoning_effort, model, scope,
                                                              progress_callback=progress_callback)
            if refusal:
                return {}, refusal, []
            changes.update(part_changes)
            rejected += part_rejected
        return changes, None, rejected
    if edits is None:
        # Every attempt failed or came back unreadable. That is not "nothing
        # to change": returned as {} it counted the chapter as done with no
        # edits and recorded it in _covered.json (#71's failure again).
        # enhance_lines counts the exception as a failed batch.
        raise BatchFailed(f"no usable answer for lines {batch[0]}-{batch[-1]}"
                          + (f" -- {outcome['error']}" if outcome.get("error") else ""))
    if not edits:
        return {}, None, []

    allowed, changes, rejected = set(batch), {}, []
    for edit in edits:
        if not isinstance(edit, dict):
            continue
        index, text = edit.get("i"), edit.get("text")
        # Dropping an out-of-batch index is the whole safety story: a model
        # that answers with a line number it was never shown must not be able
        # to rewrite an unrelated part of the chapter.
        if not isinstance(index, int) or index not in allowed:
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        before = lines[index].get("text") or ""
        speaker = lines[index].get("speaker")
        text = strip_echoed_prefix(text, speaker, before)
        if not text or text == before.strip():
            continue
        added = added_brackets(before, text, events=scope == "breeze")
        if added:
            rejected.append({"index": index, "problem": f"it added {', '.join(added[:2])}, which the line did not have"})
            continue
        # A rewrite that drops words or answers for the wrong line renders
        # cleanly and is only wrong to the ear -- refused here, the same way
        # scene chunking refuses a lossy chunk. The line keeps its text.
        problems = lossy_rewrite(lines, index, text)
        if problems:
            rejected.append({"index": index, "problem": problems[0]})
            continue
        changes[str(index)] = {"base_sha": _text_sha(before), "before": before,
                               "after": text, "speaker": speaker}
    return changes, None, rejected


class _Chapter:
    """One chapter's batches as they come back, in any order."""

    def __init__(self, lines: list, instruction: str):
        self.lines, self.instruction = lines, instruction
        self.batches = [list(range(start, min(start + BATCH_LINES, len(lines))))
                        for start in range(0, len(lines), BATCH_LINES)]
        self.left = len(self.batches)
        self.changes, self.rejected = {}, []
        self.seen = self.refused = self.failed = 0
        self.refusal_text = None
        self.errors = []            # why each failed batch failed, in words

    def add(self, future) -> None:
        self.left -= 1
        self.seen += 1
        try:
            batch_changes, refusal, batch_rejected = future.result()
        except Exception as e:
            # Counted, not swallowed: a chapter with a failed batch is not a
            # chapter that "needed no changes" (issue #71). Its reason is kept
            # too -- the summary said only "part of them failed" (2026-10-15).
            self.failed += 1
            self.errors.append(str(e) or type(e).__name__)
            return
        self.changes.update(batch_changes)
        self.rejected.extend(batch_rejected)
        if refusal:
            self.refused += 1
            if self.refusal_text is None:
                self.refusal_text = refusal

    def result(self) -> dict:
        return {"changes": self.changes, "refused_batches": self.refused, "batches": self.seen,
                "refusal_text": self.refusal_text, "failed_batches": self.failed, "errors": self.errors,
                "rejected": self.rejected}


def _refusal_settled(refused: int, seen: int) -> bool:
    """Refusal is a property of the instruction, not of the batch, so it holds
    for all ~460 of them. Stop rather than spend the whole book proving it.
    Checked against completions rather than submissions -- with a pool in
    flight, "the first three results were all refusals" is the strongest
    early signal available without serialising."""
    return refused >= REFUSAL_ABORT_AFTER and refused == seen


def enhance_lines(lines: list, instruction: str, progress_callback=None,
                  reasoning_effort: str = "none", model: str = None, workers: int = 1,
                  scope: str = "both") -> dict:
    """Run the combined instruction over one chapter's lines.

    Returns a sparse patch: {index: {base_sha, before, after}} for changed
    lines only. `lines` is never mutated and the pristine script is never
    written -- see the module docstring. A whole run goes through run_all,
    which keeps every chapter's batches in one queue.
    """
    chapter = _Chapter(lines, instruction)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = [executor.submit(_run_batch, lines, b, instruction, reasoning_effort, model, scope,
                                   progress_callback=progress_callback)
                   for b in chapter.batches]
        for future in as_completed(futures):
            chapter.add(future)
            if _refusal_settled(chapter.refused, chapter.seen):
                for pending_future in futures:
                    pending_future.cancel()
                raise PromptRefused(chapter.refusal_text)
    if progress_callback and chapter.changes:
        progress_callback({"message": f"  {len(chapter.changes)} of {len(lines)} line(s) rewritten"})
    return chapter.result()


def run_all(vault_path: Path, book_name: str, labels: list, *,
            progress_callback=None, cancel_event=None,
            reasoning_effort: str = "none", model: str = None, workers: int = 1,
            scope: str = "both", rerun_all: bool = False) -> dict:
    """Run the combined instruction over every chunked chapter, into PENDING.

    INCREMENTAL (2026-10-10): a covered chapter the pass was already applied
    to -- same instruction, same input, per the accepted `_applied.json` -- is
    skipped (plan()); `rerun_all` runs every covered chapter regardless, e.g.
    to redo the book with thinking on. Skipping is safe because accept()
    merges per chapter and retracts only what a run completed.

    Only the prompts of `scope` take part, into that scope's own pending set.
    A "breeze" run starts from the text the accepted "both" layer produces, so
    its edits stack on the shared rewrites rather than undoing them.

    Nothing here affects narration. The result lands in `script/patches/pending/`
    for review; only `accept()` promotes it. That split is the point of the
    feature: an LLM rewriting a whole book's dialogue unsupervised is exactly
    the kind of change that should be read before it reaches audio.

    ONE QUEUE FOR THE WHOLE RUN (2026-10-10). Every chapter's batches go
    through one pool, `workers` in flight at a time, taken in chapter order;
    a chapter is written the moment its last batch is back. It used to be a
    pool per chapter: a chapter is only 4-6 batches against 12 slots, and the
    next chapter waited for the slowest one -- on a three-card run, both
    workstation cards sat idle 1-2.5 minutes a chapter while the laptop's
    card (50-60 tok/s against 120-170) finished the last call.
    """
    all_prompts = [p for p in read_prompts(vault_path, book_name) if prompt_scope(p) == _scope(scope)]
    prompts = enabled_prompts(all_prompts)
    if not prompts:
        if progress_callback:
            progress_callback({"message": "No prompts enabled -- nothing to run."})
        return {"chapters": [], "total_changes": 0}

    # Which chapters any enabled prompt actually reaches. A prompt scoped to
    # chapters 4-6 must not drag the other 55 through an LLM pass, and a
    # chapter no prompt covers is skipped outright rather than being sent an
    # empty instruction -- which would spend a call to reliably change nothing.
    covered = [lab for lab in labels if prompts_for_chapter(all_prompts, lab, labels)]
    skipped = [] if rerun_all else plan(vault_path, book_name, labels, scope)["applied"]
    todo = [lab for lab in covered if lab not in set(skipped)]
    scoped = [p for p in prompts if (p.get("span") or {}).get("from") or (p.get("span") or {}).get("to")]
    if progress_callback:
        scope_note = f", {len(scoped)} of them scoped to a chapter range" if scoped else ""
        done_note = f" ({len(skipped)} already applied)" if skipped else ""
        # current/total count every covered chapter, the ones already applied
        # included; `skipped` is the baseline the job bar measures from.
        progress_callback({"message": f"Applying {len(prompts)} prompt(s){scope_note} over "
                                      f"{len(todo)} of {len(labels)} chapter(s){done_note}.",
                           "current": len(skipped), "total": len(covered), "skipped": len(skipped)})

    target_dir = patch_dir(vault_path, book_name, "pending", scope)
    if target_dir.is_dir():
        for old in target_dir.glob("Chapter *.json"):
            old.unlink()
    target_dir.mkdir(parents=True, exist_ok=True)
    # Which chapters this run has COMPLETED, written as each one finishes --
    # accept() retracts an accepted patch only for those. It used to list
    # every targeted chapter up front, so accepting a cancelled run deleted
    # the accepted edits of every chapter it never reached (issue #71).
    completed = []

    applied = {}

    def _record_completed():
        fileio.atomic_write_text(_covered_path(vault_path, book_name, scope),
                                 json.dumps(completed, indent=2, ensure_ascii=False))
        _write_applied(vault_path, book_name, "pending", scope, applied)
    _record_completed()

    tally = {"chapters": [], "total": 0, "incomplete": [], "incomplete_reasons": {}, "rejected": 0, "refused": 0,
             "batches": 0, "refusal_sample": None, "finished": 0}

    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def finish(label: str, chapter: _Chapter) -> None:
        """Write one chapter whose every batch is back."""
        result = chapter.result()
        tally["finished"] += 1
        step = tally["finished"]
        if progress_callback and chapter.changes:
            progress_callback({"message": f"  {label}: {len(chapter.changes)} of {len(chapter.lines)} line(s) rewritten"})
        tally["refused"] += result["refused_batches"]
        tally["batches"] += result["batches"]
        if result["refusal_text"] and not tally["refusal_sample"]:
            tally["refusal_sample"] = result["refusal_text"]
        for rejection in result["rejected"]:
            tally["rejected"] += 1
            if progress_callback:
                progress_callback({"message": f"  {label} line {rejection['index']}: rewrite refused -- "
                                              f"{rejection['problem']}. The line keeps its text."})
        if result["failed_batches"] or result["refused_batches"]:
            # Part of the chapter never got an answer. Its pending patch would
            # replace the accepted one wholesale and lose the edits in those
            # lines, so the chapter is left out of this run entirely.
            tally["incomplete"].append(label)
            reason = (result["errors"] or [None])[0] or (f"refused: {result['refusal_text']}"
                                                         if result["refusal_text"] else "no reason given")
            tally["incomplete_reasons"][label] = reason[:300]
            if progress_callback:
                progress_callback({"message": f"[{step}/{len(todo)}] {label}: "
                                              f"{result['failed_batches'] + result['refused_batches']} batch(es) "
                                              f"failed or were refused -- chapter left as it was. {reason[:300]}",
                                   "current": len(skipped) + step, "total": len(covered), "unit_done": label})
            return
        changes = chapter.changes
        if changes:
            target_dir.mkdir(parents=True, exist_ok=True)
            fileio.atomic_write_text(
                _patch_file(vault_path, book_name, "pending", label, scope),
                json.dumps({"label": label, "prompt_ids": [p["id"] for p in prompts],
                            "model": model, "reasoning_effort": reasoning_effort,
                            "created_at": datetime.now(timezone.utc).isoformat(),
                            "changes": changes}, indent=2, ensure_ascii=False),
            )
        tally["chapters"].append({"label": label, "changes": len(changes)})
        tally["total"] += len(changes)
        completed.append(label)
        applied[label] = {**chapter.applied_from, "at": datetime.now(timezone.utc).isoformat()}
        _record_completed()
        if progress_callback:
            progress_callback({
                # `covered`, not `labels`: with a chapter span the loop only
                # visits the covered chapters, so counting against the whole
                # book would stall the progress bar at 31/61 and read as a
                # run that died halfway.
                "message": f"[{step}/{len(todo)}] {label}: {len(changes)} line(s) rewritten.",
                "current": len(skipped) + step, "total": len(covered), "unit_done": label,
            })

    def batches():
        """(label, chapter, batch) in book order; a chapter is read when its
        first batch is due, so a cancelled run never reads the rest."""
        script_dir = vault.book_dir(vault_path, book_name) / "script"
        for label in todo:
            if not (script_dir / f"Chapter {label}.json").is_file():
                continue
            lines = _chapter_input(vault_path, book_name, label, scope)
            if lines is None:
                if progress_callback:
                    progress_callback({"message": f"{label}: script unreadable, skipped."})
                continue
            # Built PER CHAPTER, not once per run: with spans, which prompts
            # apply differs chapter to chapter, and numbering them 1..N against
            # the wrong subset would hand the model instructions it must not
            # apply here.
            chapter = _Chapter(lines, build_instruction(prompts_for_chapter(all_prompts, label, labels)))
            chapter.applied_from = _applied_entry(chapter.instruction, lines)
            if not chapter.batches:
                finish(label, chapter)          # an empty script: done, nothing to change
                continue
            for batch in chapter.batches:
                yield label, chapter, batch

    source, in_flight = batches(), {}
    # A batch with no usable answer is set aside, not failed: the run carries
    # on, and once every other batch is out the set-aside ones go once more,
    # with thinking on (a think-off run is where the model mangles its own
    # JSON -- Reluctantly Isekai'd 2026-10-15, one batch failed twice think-off
    # and passed think-on). Its chapter waits for that retry; only a second
    # failure leaves the chapter as it was.
    retry_effort = RETRY_EFFORT if reasoning_effort in (None, "none") else reasoning_effort
    retry, retry_announced = [], False
    seen = refused = 0
    first_refusal = stop_note = None
    refused_run = False
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        def fill() -> None:
            nonlocal stop_note, retry_announced
            while len(in_flight) < max(1, workers):
                if cancelled():
                    stop_note = "Cancelled -- not processing further chapters."
                    return
                item = next(source, None)
                retried = item is None
                if retried:
                    if not retry:
                        return
                    if not retry_announced and progress_callback:
                        progress_callback({"message": f"Retrying {len(retry)} failed batch(es) once more, "
                                                      f"thinking {retry_effort}."})
                    retry_announced = True
                    item = retry.pop(0)
                label, chapter, batch = item
                future = executor.submit(_run_batch, chapter.lines, batch, chapter.instruction,
                                         retry_effort if retried else reasoning_effort, model, scope,
                                         progress_callback=progress_callback)
                in_flight[future] = (label, chapter, batch, retried)

        fill()
        while in_flight:
            done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for future in done:
                label, chapter, batch, retried = in_flight.pop(future)
                if not retried and not future.cancelled() and isinstance(future.exception(), BatchFailed):
                    retry.append((label, chapter, batch))
                    if progress_callback:
                        progress_callback({"message": f"  {label}: {future.exception()} -- set aside, retried "
                                                      f"after the other batches with thinking {retry_effort}."})
                    continue
                refused_before, failed_before = chapter.refused, chapter.failed
                chapter.add(future)
                if retried and chapter.failed > failed_before:
                    chapter.errors[-1] = f"failed again on the retry (thinking {retry_effort}): {chapter.errors[-1]}"
                elif retried and progress_callback:
                    progress_callback({"message": f"  {label}: lines {batch[0]}-{batch[-1]} answered on the retry."})
                seen += 1
                if progress_callback and chapter.left:
                    # The chapter's share of the job bar while it is in flight.
                    progress_callback({"unit": label, "current": chapter.seen, "total": len(chapter.batches)})
                if chapter.refused > refused_before:
                    refused += 1
                    first_refusal = first_refusal or chapter.refusal_text
                if chapter.left == 0:
                    finish(label, chapter)
            if _refusal_settled(refused, seen):
                refused_run = True
                for pending_future in in_flight:
                    pending_future.cancel()
                break
            fill()
    if progress_callback and stop_note:
        progress_callback({"message": stop_note})

    chapters, total = tally["chapters"], tally["total"]
    if refused_run:
        # Surfaced as a RESULT, not an exception: the user needs the model's
        # own words to know which prompt to reword, and a failed job that only
        # says "error" tells them nothing actionable.
        if progress_callback:
            progress_callback({"message": f"REFUSED: the model declined this instruction and no text was changed. "
                                          f"It said: {first_refusal!r}. Reword the prompt, or try a different model "
                                          f"preset -- how strictly this is refused varies between them."})
        return {"chapters": chapters, "total_changes": total, "refused": True, "refusal_text": first_refusal,
                "skipped": len(skipped)}

    refused_batches, total_batches = tally["refused"], tally["batches"]
    refusal_sample, incomplete, rejected_total = tally["refusal_sample"], tally["incomplete"], tally["rejected"]
    if progress_callback:
        # A partial refusal is the quiet failure worth shouting about: the run
        # "succeeds", writes a patch, and the diff looks fine -- while some
        # fraction of the book was silently left alone because the model
        # balked there. Accepting that would ship a half-applied edit.
        if refused_batches:
            progress_callback({
                "message": f"WARNING: the model refused {refused_batches} of {total_batches} batch(es), so parts of the "
                           f"book were left unchanged. It said: {refusal_sample!r}. Reword the prompt or try another "
                           f"model preset before accepting this.",
            })
        if rejected_total:
            progress_callback({"message": f"{rejected_total} rewrite(s) refused because they dropped words, "
                                          f"answered for the wrong line or added brackets; those lines keep their text."})
        if incomplete:
            progress_callback({"message": f"WARNING: {len(incomplete)} chapter(s) left as they were because part of "
                                          f"them failed: {', '.join(incomplete[:10])}. Run the pass again for them."})
        progress_callback({"message": f"Done: {total} line(s) rewritten across {len(chapters)} chapter(s). Review the diff, then Accept."})
    return {"chapters": chapters, "total_changes": total, "refused": False,
            "incomplete": incomplete, "incomplete_reasons": tally["incomplete_reasons"], "rejected": rejected_total,
            "refused_batches": refused_batches, "total_batches": total_batches,
            "refusal_text": refusal_sample, "skipped": len(skipped)}


def accept(vault_path: Path, book_name: str, scope: str = "both") -> dict:
    """Promote the pending patch set, merging over the accepted one PER CHAPTER.

    This used to wipe the accepted directory and move everything across, which
    was correct only while every run covered the whole book: retracting an
    edit the prompt list no longer asks for meant deleting the chapters the
    newest run produced nothing for.

    Chapter spans broke that. A run scoped to chapters 4-6 legitimately
    produces nothing for chapter 20, and the old behaviour would read that as
    "retract chapter 20" and silently delete an accepted edit the user never
    touched -- destroying work in the one action whose whole job is to be a
    safe review gate.

    So retraction is now limited to the chapters the run actually COMPLETED
    (`_covered.json`, written as each one finishes): a completed chapter with
    no changes has its accepted patch removed; any other chapter -- outside
    the span, not reached before a cancel, unreadable, or partly failed -- is
    left exactly as it was.
    """
    pending = patch_dir(vault_path, book_name, "pending", scope)
    accepted = patch_dir(vault_path, book_name, "accepted", scope)
    if not pending.is_dir():
        return {"accepted": 0, "retracted": 0}

    covered = set(read_covered(vault_path, book_name, scope))
    produced = {p.stem[len("Chapter "):] for p in pending.glob("Chapter *.json")}
    if not produced and not covered:
        return {"accepted": 0, "retracted": 0}

    # Retract BEFORE promoting -- `produced` is captured up front because the
    # promotion below empties `pending`, and reading it afterwards would find
    # nothing and retract every covered chapter.
    accepted.mkdir(parents=True, exist_ok=True)
    retracted = 0
    for label in sorted(covered - produced):
        target = accepted / f"Chapter {label}.json"
        if target.is_file():
            target.unlink()
            retracted += 1

    promoted = 0
    for path in sorted(pending.glob("Chapter *.json")):
        path.replace(accepted / path.name)
        promoted += 1

    ledger = read_applied(vault_path, book_name, "accepted", scope)
    ledger.update(read_applied(vault_path, book_name, "pending", scope))
    _write_applied(vault_path, book_name, "accepted", scope, ledger)
    _applied_path(vault_path, book_name, "pending", scope).unlink(missing_ok=True)
    _covered_path(vault_path, book_name, scope).unlink(missing_ok=True)
    return {"accepted": promoted, "retracted": retracted}


def reject(vault_path: Path, book_name: str, scope: str = "both") -> dict:
    """Throw away the pending patch set, leaving whatever was accepted before.

    The run's ledger and coverage go with it: a pending ledger entry left
    behind would let a later accept() mark unapplied work as applied, and a
    stale _covered.json would let it retract accepted edits it never redid."""
    pending = patch_dir(vault_path, book_name, "pending", scope)
    removed = 0
    if pending.is_dir():
        for path in pending.glob("Chapter *.json"):
            path.unlink()
            removed += 1
    _applied_path(vault_path, book_name, "pending", scope).unlink(missing_ok=True)
    _covered_path(vault_path, book_name, scope).unlink(missing_ok=True)
    return {"rejected": removed}


def diff(vault_path: Path, book_name: str, state: str = "pending", limit: int = 400,
         scope: str = "both") -> dict:
    """Every rewritten line, newest run or live set, for the review modal."""
    rows = []
    directory = patch_dir(vault_path, book_name, state, scope)
    if directory.is_dir():
        for path in sorted(directory.glob("Chapter *.json")):
            data = read_patch(vault_path, book_name, state, path.stem[len("Chapter "):], scope)
            for key, entry in sorted((data.get("changes") or {}).items(), key=lambda kv: int(kv[0])):
                rows.append({"label": data.get("label"), "index": int(key), "speaker": entry.get("speaker"),
                             "before": entry.get("before"),
                             "after": unechoed(entry.get("after"), entry.get("speaker"), entry.get("before"))})
    return {"state": state, "scope": scope, "total": len(rows), "rows": rows[:limit]}


def status(vault_path: Path, book_name: str, labels: list) -> dict:
    def summarize(state, scope="both"):
        directory = patch_dir(vault_path, book_name, state, scope)
        chapters, lines, echoed = [], 0, 0
        if directory.is_dir():
            for path in sorted(directory.glob("Chapter *.json")):
                label = path.stem[len("Chapter "):]
                changes = read_patch(vault_path, book_name, state, label, scope).get("changes") or {}
                if changes:
                    chapters.append(label)
                    lines += len(changes)
                echoed += sum(1 for e in changes.values()
                              if unechoed(e.get("after"), e.get("speaker"), e.get("before")) != e.get("after"))
        # Lines read without the speaker name the model echoed into them (unechoed).
        summary = {"chapters": chapters, "lines": lines, "echoed": echoed}
        if state == "pending":
            # A finished pass is reviewable even when it changed nothing: its
            # chapters count as applied only once accepted (_applied.json),
            # and accepting can RETRACT earlier accepted edits for them -- so
            # the UI shows Accept/Reject for it and says what it would remove,
            # never accepts it silently (PR #82 review).
            completed = read_covered(vault_path, book_name, scope)
            produced = {p.stem[len("Chapter "):] for p in directory.glob("Chapter *.json")} if directory.is_dir() else set()
            accepted = patch_dir(vault_path, book_name, "accepted", scope)
            summary["completed"] = completed
            summary["retracts"] = [lab for lab in completed
                                   if lab not in produced and (accepted / f"Chapter {lab}.json").is_file()]
        return summary

    def incremental(scope):
        # What the next Apply prompts would cost, for its confirm dialog.
        counts = plan(vault_path, book_name, labels, scope)
        return {key: len(value) for key, value in counts.items()}

    return {"prompts": read_prompts(vault_path, book_name),
            "pending": summarize("pending"), "accepted": summarize("accepted"),
            "incremental": incremental("both"),
            # The Breeze-only layer, reviewed and accepted on its own.
            "breeze": {"pending": summarize("pending", "breeze"),
                       "accepted": summarize("accepted", "breeze"),
                       "incremental": incremental("breeze")},
            "vocal_events_prompt": VOCAL_EVENTS_PROMPT}
