"""Second pass over speaker labels the first chunking pass could not resolve.

Scene chunking runs with a narrow view: a ~250-word chunk, three lines of
rolling tail, and the chapter's cast. That is enough for almost every line and
structurally insufficient for the ones that fail. Measured over the 81
unresolved lines of a real two-book run:

    41%  a cast name WAS in the 3-line tail the model saw   -> a prompt problem
    56%  a cast name was only in a +/-10 line window        -> a context problem
     4%  no cast name in reach either way

For that 56% no wording could have helped: the model was asked to name someone
it had no way to know. This pass gives those lines what the first pass lacked
-- the whole cast, the descriptors, and lines on BOTH sides.

Looking forward matters as much as looking back. Prose names a speaker after
they speak at least as often as before ("...she said, and Oracle folded her
arms"), and a rolling tail is backward-only by construction.

Deliberately cheap: it runs over the lines that failed, not the book. On that
same run this is 81 lines out of 15,524 -- half a percent -- against the 1,317
calls the first pass needed. It is also the right place to spend expensive
reasoning, since the hard cases are exactly what is left.

The pass may decline. Returning several candidates is not a licence to pick
one: a descriptor that fits two characters plus a guess puts one character's
words in the other's voice, which is worse than leaving the label alone and
is much harder to notice afterwards.
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import fileio
import llm
import speaker_matching

# Script lines shown either side of the unresolved one. Ten is what the
# measurement above was taken at; it is a window over resolved script lines,
# not raw prose, so it covers considerably more of the scene than ten
# sentences would.
CONTEXT_LINES = 10

# A CEILING, not a budget: chat_with_retry clamps it to whatever the slot can
# actually serve after this prompt (llm.resolve_max_tokens). It must be sized
# for generation, and generation here is mostly reasoning -- measured at 89-101%
# of tokens produced on this model at reasoning_effort="low".
#
# This was 4000, which is roughly the answer size for a batch of 12 and
# therefore useless: the first real run spent all 4000 tokens reasoning and
# returned an empty completion, reported as `TRUNCATED: hit the 4000-token
# output cap`. Bounding completion is guessing at a distribution -- reasoning
# length is not a function of the input, so a tight cap does not bound a cost,
# it selects which fraction of the tail fails. Matches CHUNK_MAX_TOKENS.
RESOLVE_MAX_TOKENS = 32000
RESOLVE_MAX_RETRIES = 2

# How many unresolved labels go into one call.
#
# Was 12, on the stated grounds that "the cast block dominates the prompt and
# is identical for every one of them". Measured, that is wrong: the cast block
# is ~1,500 tokens of a ~29,500-token call, about 5%. The occurrences dominate,
# and they are per-label, so a big batch buys almost no amortisation while
# spending the slot -- a 12-label batch left only 26,487 tokens of output
# budget where a smaller one gets the full ceiling.
#
# Six, now that batches run in parallel: the per-call overhead it was supposed
# to amortise is small, more batches simply fill more slots, and one bad call
# takes fewer labels down with it.
BATCH_SIZE = 6

# Occurrences shown per label. This was 3, silently, while the answer was
# applied to ALL of a label's lines -- so a label with six occurrences was
# decided from three.
#
# That is not a hypothetical: "THE STAFF MEMBER" had six lines in one chapter
# and was two people, Jax for the first three and Jonno for the last three. The
# model saw exactly the first three, answered "Jax", and was right about every
# line it was shown. The pass then applied it to three lines of Jonno's
# dialogue it had never presented. The model was not wrong; the question was.
#
# Eight covers the overwhelming majority of labels outright, and anything above
# it is now disclosed in the question rather than hidden, so the model can
# decline instead of generalising from a partial view it cannot see the edge of.
MAX_SAMPLES_PER_LABEL = 8


def collect_unresolved(vault_path: Path, book_name: str, characters: list, labels=None) -> list:
    """Every distinct unresolved speaker label, with the context it needs.

    Grouped by label rather than by line: a label appearing 11 times is one
    question, not 11, and answering it once keeps the character consistent
    across all of them.

    Returns [{"speaker", "count", "units", "samples": [{"unit", "before",
    "line", "after"}]}], commonest label first.
    """
    index = speaker_matching.build_alias_index(characters)
    found = {}
    script_dir = vault_path / book_name / "script"
    for path in sorted(script_dir.glob("Chapter *.json")):
        label = path.stem.replace("Chapter ", "", 1)
        if labels is not None and label not in labels:
            continue
        try:
            lines = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for i, line in enumerate(lines):
            speaker = (line.get("speaker") or "").strip()
            if not speaker or speaker_matching.match_speaker(speaker, index):
                continue
            entry = found.setdefault(speaker, {"speaker": speaker, "count": 0,
                                               "units": set(), "samples": []})
            entry["count"] += 1
            entry["units"].add(label)
            if len(entry["samples"]) < MAX_SAMPLES_PER_LABEL:
                entry["samples"].append({
                    "unit": label,
                    "before": [_render(l) for l in lines[max(0, i - CONTEXT_LINES):i]],
                    "line": _render(line),
                    "after": [_render(l) for l in lines[i + 1:i + 1 + CONTEXT_LINES]],
                })
    for entry in found.values():
        entry["units"] = sorted(entry["units"])
    return sorted(found.values(), key=lambda e: -e["count"])


def _render(line: dict) -> str:
    return f'{line.get("speaker") or "?"}: "{(line.get("text") or "").strip()}"'


def cast_block(characters: list) -> str:
    """The whole cast, names and descriptors kept apart.

    Descriptors are included precisely because a label like "the tiny form" is
    one -- the point of this pass is to intersect several of them with the
    scene, which is impossible if they are hidden or presented as names.
    """
    split = speaker_matching.classify_aliases(characters)
    out = []
    for c in characters:
        buckets = split.get(c.get("name")) or {"names": [], "descriptors": []}
        row = f"- {c.get('name')}"
        if buckets["names"]:
            row += f" (also called: {', '.join(buckets['names'])})"
        if buckets["descriptors"]:
            row += f" [described as: {', '.join(buckets['descriptors'])}]"
        where = c.get("chapters_present") or []
        if where:
            row += f" (appears in {len(where)} chapter(s))"
        out.append(row)
    return "\n".join(out)


def build_question(entry: dict) -> str:
    """One unresolved label, with its samples in context.

    States plainly when the occurrences shown are not all of them. The answer
    is applied to every line carrying this label, so a partial view is a reason
    to decline -- and the model can only weigh that if it is told.
    """
    shown, total = len(entry.get("samples") or []), entry["count"]
    header = f'LABEL: {entry["speaker"]}   ({total} line(s), in {", ".join(entry["units"])})'
    if shown < total:
        header += (f"\n  NOTE: showing {shown} of {total} occurrences. Your answer is applied to ALL "
                   f"{total}. If the ones below are not plainly the same person, answer null.")
    parts = [header]
    for n, sample in enumerate(entry["samples"], 1):
        parts.append(f"\n  occurrence {n}, chapter {sample['unit']}:")
        for line in sample["before"]:
            parts.append(f"    {line}")
        parts.append(f"    >>> {sample['line']}   <-- the line in question")
        for line in sample["after"]:
            parts.append(f"    {line}")
    return "\n".join(parts)


def apply_resolutions(vault_path: Path, book_name: str, resolutions: dict,
                      progress_callback=None, labels=None) -> dict:
    """Rewrite resolved speaker labels in the scripts on disk.

    `resolutions` is {raw label: canonical name}. A label absent from it, or
    mapped to None, is left exactly as it was -- an unresolved label narrates
    through the generic-voice path, which is a known, visible compromise,
    whereas a wrong one is silent.

    `labels` restricts the write to the units that currently exist -- see
    collect_unresolved. Without it a stranded script from an earlier
    labelling scheme gets rewritten too, which is pure waste at best and, if
    that scheme is ever restored, resurrects edits nobody asked for.
    """
    changed = {"lines": 0, "units": []}
    script_dir = vault_path / book_name / "script"
    for path in sorted(script_dir.glob("Chapter *.json")):
        if labels is not None and path.stem.replace("Chapter ", "", 1) not in labels:
            continue
        try:
            lines = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        touched = 0
        for line in lines:
            target = resolutions.get((line.get("speaker") or "").strip())
            if target:
                line["speaker"] = target
                touched += 1
        if touched:
            # The script only. Its `.hash` sidecar records the hash of the
            # SOURCE span, not of this file, so reassigning a speaker leaves
            # the unit correctly marked as chunked and does not trigger a
            # re-chunk. Narration's own content hash does cover the lines, so
            # any chapter already rendered will show as dirty for exactly the
            # lines whose voice changed -- which is right, since they must be
            # re-rendered in the new voice.
            fileio.atomic_write_text(path, json.dumps(lines, indent=2, ensure_ascii=False))
            changed["lines"] += touched
            changed["units"].append(path.stem.replace("Chapter ", "", 1))
            if progress_callback:
                progress_callback({"message": f"  {path.stem}: {touched} line(s) reassigned"})
    return changed


_SYSTEM_PROMPT, _USER_TEMPLATE = (
    part.strip() for part in llm.load_prompt("prompt_to_resolve_speakers").split("---SEPARATOR---", 1)
)


def _validate(response: str):
    """Parse and check the answer before it is allowed to rename anything."""
    payload = llm.parse_json_array(response)
    if payload is None:
        return None
    for item in payload:
        if not isinstance(item, dict) or not str(item.get("label") or "").strip():
            return None
        name = item.get("name")
        if name is not None and not str(name).strip():
            return None
    return payload


def resolve_batch(entries: list, characters: list, model: str = None,
                  reasoning_effort: str = "low", progress_callback=None) -> dict:
    """Ask about one batch of labels. Returns {label: name} for confident hits.

    Anything the model declines, or names a character that is not in the cast,
    is simply absent from the result -- the caller leaves those labels alone.
    A name that does not exist is a hallucination, and accepting it would
    create a speaker matching nothing, which is the failure this pass exists
    to remove.
    """
    if not entries:
        return {}
    prompt = (_USER_TEMPLATE
              .replace("{cast}", cast_block(characters))
              .replace("{questions}", "\n\n".join(build_question(e) for e in entries)))
    answers = llm.chat_with_retry(
        prompt, RESOLVE_MAX_TOKENS, RESOLVE_MAX_RETRIES, "resolve-speakers", _validate,
        system=_SYSTEM_PROMPT, reasoning_effort=reasoning_effort, progress_callback=progress_callback,
        **({"model": model} if model else {}),
    )
    if not answers:
        return {}

    known = {c.get("name") for c in characters}
    asked = {e["speaker"] for e in entries}
    # Where each character was actually found, from Phase A. A resolution that
    # places someone in a chapter they never appear in is wrong regardless of
    # how well it argues, and the argument is exactly what cannot be trusted:
    # observed live, "GIRL" in Book 1 4 was resolved to Jenny on the reasoning
    # that "Marie is identified as the blonde, so the redhead must be Jenny" --
    # no part of which appears in the context the model was shown. Jenny is a
    # real cast member, so the hallucinated-name check passed her; she is only
    # in Book 1 6.01 and 6.02-7.
    where = {c.get("name"): set(c.get("chapters_present") or []) for c in characters}
    units_of = {e["speaker"]: set(e.get("units") or []) for e in entries}
    out = {}
    for item in answers:
        label, name, why = item.get("label"), item.get("name"), (item.get("why") or "").strip()
        if label not in asked:
            continue
        if not name:
            if progress_callback:
                progress_callback({"message": f"  {label}: left unresolved -- {why or 'no decision'}"})
            continue
        if name not in known:
            if progress_callback:
                progress_callback({"message": f"  {label}: ignoring {name!r}, no such character in the cast"})
            continue
        # Only enforced when we know where they appear at all: an empty
        # chapters_present means Phase A recorded nothing, not that they are
        # absent everywhere, and rejecting on that would be reading missing
        # data as evidence.
        seen_in = where.get(name) or set()
        appears = units_of.get(label) or set()
        if seen_in and appears and not (seen_in & appears):
            if progress_callback:
                progress_callback({"message": f"  {label}: ignoring {name!r} -- they do not appear in "
                                              f"{', '.join(sorted(appears))} (cast has them in "
                                              f"{', '.join(sorted(seen_in)[:4])}"
                                              f"{' ...' if len(seen_in) > 4 else ''})"})
            continue
        out[label] = name
        if progress_callback:
            progress_callback({"message": f"  {label} -> {name}  ({why})"})
    return out


def run_pass(vault_path: Path, book_name: str, characters: list, model: str = None,
             reasoning_effort: str = "low", progress_callback=None, cancel_event=None,
             dry_run: bool = False, labels=None, workers: int = None) -> dict:
    """Resolve what the first chunking pass could not, then rewrite the scripts.

    `dry_run` returns the proposed mapping without touching anything, which is
    what a review surface should show before a human accepts it.
    """
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    entries = collect_unresolved(vault_path, book_name, characters, labels=labels)
    if not entries:
        report("No unresolved speakers -- nothing to do.")
        return {"resolved": {}, "unresolved": [], "changed": {"lines": 0, "units": []}}

    total_lines = sum(e["count"] for e in entries)
    report(f"{len(entries)} unresolved label(s) covering {total_lines} line(s); "
           f"asking in batches of {BATCH_SIZE} with the full cast and "
           f"+/-{CONTEXT_LINES} lines of context...", current=0, total=len(entries))

    # Batches run in parallel. Unlike scene chunking -- where chunks within a
    # unit are strictly sequential because each one's rolling tail is the
    # previous one's output -- these are independent: disjoint label sets, the
    # same cast block, no shared state and no ordering. Running them one at a
    # time simply left the other slots idle, visible as an uncontended ~122
    # tok/s on a 5-slot preset where contended work runs at ~57-71.
    batches = [entries[i:i + BATCH_SIZE] for i in range(0, len(entries), BATCH_SIZE)]
    n_workers = max(1, min(workers or 1, len(batches)))
    if n_workers > 1:
        report(f"Running {len(batches)} batch(es) across {n_workers} worker(s).")

    resolved = {}
    lock = threading.Lock()
    considered = 0

    def run_one(batch):
        if cancel_event is not None and cancel_event.is_set():
            return {}
        return resolve_batch(batch, characters, model=model,
                             reasoning_effort=reasoning_effort,
                             progress_callback=progress_callback)

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        futures = {pool.submit(run_one, b): b for b in batches}
        for future in as_completed(futures):
            batch = futures[future]
            try:
                answers = future.result()
            except Exception as e:
                report(f"A batch of {len(batch)} label(s) failed: {type(e).__name__}: {e}")
                answers = {}
            with lock:
                resolved.update(answers)
                considered += len(batch)
                done = considered
            report(f"{done}/{len(entries)} label(s) considered", current=done, total=len(entries))

    still = [e["speaker"] for e in entries if e["speaker"] not in resolved]
    recovered = sum(e["count"] for e in entries if e["speaker"] in resolved)
    report(f"Identified {len(resolved)} of {len(entries)} label(s), recovering {recovered} line(s). "
           f"{len(still)} left for the generic-voice path.")

    changed = ({"lines": 0, "units": []} if dry_run else
               apply_resolutions(vault_path, book_name, resolved, progress_callback,
                                 labels=labels))
    return {"resolved": resolved, "unresolved": still, "changed": changed}
